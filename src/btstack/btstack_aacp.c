// SPDX-License-Identifier: GPL-3.0-only
// Copyright (C) 2026 han-um
// Derived from librepods (https://github.com/librepods-org/librepods), GPL-3.0.
//
// AACP (Apple Accessory Protocol) channel — the AirPods hi-res mic transport.
//
// Opens an outgoing L2CAP channel on PSM 0x1001 over the existing ACL link,
// runs the fixed init sequence (handshake / SET_FEATURE_FLAGS /
// REQUEST_NOTIFICATIONS), then drives the microphone stream: a START opcode
// makes the AirPods push type-0x58 SDUs carrying AAC-ELD access units, which
// are demuxed here and handed to the decoder (aacp_mic_dec.c).
//
// All byte sequences and the 0x58 demux layout are ports of librepods
// (linux-rust branch, GPL-3.0) — see that project's aacp_audio.rs.
//
// LOGGING RULE: these handlers run in the BTstack run loop, where a burst of
// blocking log output has caused A2DP underruns. No per-packet logging on the
// audio path; telemetry is aggregated and printed at most once per second.
//

#include <stdio.h>
#include <string.h>
#include "hardware/sync.h"

#include "btstack.h"
#include "btstack_aacp.h"
#include "aacp_mic_dec.h"
#include "btstack_avdtp_source.h"
#include "route_policy.h"

#define AACP_PSM              0x1001
// Requested local MTU. BTstack clamps this to l2cap_max_mtu() =
// HCI_ACL_PAYLOAD_SIZE - 4 (currently 1691), which is what actually gets
// advertised. Measured audio SDUs top out around 354 bytes, well under that;
// if larger SDUs ever get dropped, raise HCI_ACL_PAYLOAD_SIZE in
// btstack_config.h rather than this constant.
#define AACP_LOCAL_MTU        4096
#define AACP_CONNECT_DELAY_MS 1500   // let A2DP settle before opening the channel
#define AACP_RETRY_DELAY_MS   3000   // delay between connect retries
#define AACP_MAX_ATTEMPTS     3      // initial attempt + retries per A2DP session

// Mic lifecycle: USB demand is gated by the dashboard session switch — main.c calls
// aacp_mic_start()/aacp_mic_stop() when the host opens/closes the recording
// stream. If the host opens the mic before the AACP channel is up (or the
// channel drops mid-capture), the start is remembered and fired as soon as
// the first control packet confirms the channel.

// --- Fixed init byte sequences (verbatim from librepods) ---

// 1) Handshake: 16 bytes sent raw (the 04 00 04 00 data header is part of it).
static const uint8_t aacp_handshake[] = {
    0x00, 0x00, 0x04, 0x00, 0x01, 0x00, 0x02, 0x00,
    0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00
};

// 2) SET_FEATURE_FLAGS (opcode 0x004D): 04 00 04 00 | 4D 00 | FF 00 00 00 00 00 00 00
static const uint8_t aacp_set_feature_flags[] = {
    0x04, 0x00, 0x04, 0x00, 0x4D, 0x00,
    0xFF, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00
};

// 3) REQUEST_NOTIFICATIONS (opcode 0x000F): 04 00 04 00 | 0F 00 | FF FF FF FF
static const uint8_t aacp_request_notifications[] = {
    0x04, 0x00, 0x04, 0x00, 0x0F, 0x00,
    0xFF, 0xFF, 0xFF, 0xFF
};

// --- Mic stream control byte sequences (verbatim from librepods) ---

static const uint8_t aacp_mic_start_bytes[] = {
    0x04, 0x00, 0x04, 0x00, 0x58, 0x00, 0x00, 0x00,
    0x09, 0x00, 0x00, 0x01, 0x82, 0x00, 0x00, 0x00,
    0x04, 0x96, 0x00
};

static const uint8_t aacp_mic_stop_bytes[] = {
    0x04, 0x00, 0x04, 0x00, 0x58, 0x00, 0x00, 0x00,
    0x02, 0x00, 0x03, 0x01
};
static const uint8_t aacp_amp_ack_bytes[] = {4,0,4,0,0x58,0,0,0,2,0,4,1};

/* Serialized by BTstack; terminal snapshots briefly mask the callback IRQ.
 * Generations protect work returning from reentrant transport/decoder calls. */
static aacp_amp_snapshot_t aacp_amp;
static uint32_t aacp_ack_serial, aacp_last_wire_ms;
static bool aacp_wire_seen, aacp_after_stop;
/* One channel-local OFF reconciliation; its token survives disabled USB edges. */
static bool aacp_off_start_sent, aacp_off_stop_seen, aacp_off_armed, aacp_off_pending;
static uint32_t aacp_off_generation, aacp_off_stop_ms;
static void aacp_off_cancel(bool forget_start);
static bool aacp_tx_busy, aacp_tx_deferred, aacp_tx_callback_pending;
static uint32_t aacp_stats_mic_generation, aacp_stats_channel_generation;
static uint32_t aacp_restart_mic_generation, aacp_restart_channel_generation;
static void aacp_request_send(void);
static void aacp_tx_deferred_callback(void *context);
static btstack_context_callback_registration_t aacp_tx_callback = {
    .callback=aacp_tx_deferred_callback, .context=NULL
};

// --- TX queue (ordered; one packet sent per CAN_SEND_NOW event) ---
// Entries copy bounded payloads and retain the intent generation at enqueue.
typedef struct {
    uint8_t data[32];
    uint16_t       len;
    bool route_release; /* automatic release, invalid after explicit return */
    uint32_t mic_generation;
} aacp_pkt_t;

#define AACP_TX_QUEUE_LEN 8
static aacp_pkt_t aacp_tx_queue[AACP_TX_QUEUE_LEN];
static uint8_t    aacp_tx_head = 0;   // next slot to send
static uint8_t    aacp_tx_count = 0;  // pending packets

static uint16_t   aacp_cid       = 0;
static bool       aacp_connected = false;
static bool       aacp_enabled = TERMINAL_AACP_ENABLED != 0;
int aacp_battery_report[3][2] = {{-1,-1},{-1,-1},{-1,-1}};
int aacp_ear_report[2] = {-1,-1};
int aacp_primary_side = -1;
int aacp_source_report=-1, aacp_source_type=-1;
uint32_t aacp_source_ms;
static int aacp_requested_jitter = -1;
static void aacp_reset_device_reports(void) {
    for (unsigned i=0;i<3;i++) aacp_battery_report[i][0]=aacp_battery_report[i][1]=-1;
    aacp_ear_report[0]=aacp_ear_report[1]=-1;
    aacp_primary_side=-1;
    aacp_source_report=aacp_source_type=-1;
    aacp_source_ms=0;
}

// LibrePods battery.hpp / eardetection.hpp wire layout. Validate the entire
// battery packet before publishing; never reinterpret unknown as disconnected.
static void aacp_device_report(const uint8_t *p, uint16_t size) {
    if (size == 8 && p[4] == 6 && p[5] == 0) {
        aacp_ear_report[0]=p[6]; aacp_ear_report[1]=p[7];
    }
    if (size < 7 || p[4] != 4 || p[5] != 0) return;
    unsigned count=p[6];
    if (count > 3 || size != 7+5*count) return;
    for (unsigned i=0;i<count;i++) {
        const uint8_t *b=p+7+5*i;
        if (b[1]!=1 || b[4]!=1 || b[2]>100) return;
    }
    int primary=-1;
    for (unsigned i=0;i<count;i++) {
        const uint8_t *b=p+7+5*i;
        int index=b[0]==4?0:b[0]==2?1:b[0]==8?2:-1;
        if (index<0) continue;
        aacp_battery_report[index][0]=b[2];
        aacp_battery_report[index][1]=b[3];
        if (index<2 && primary<0) primary=index;
    }
    aacp_primary_side=primary;
}
static bd_addr_t  aacp_addr;
static uint8_t    aacp_attempts  = 0;      // connect attempts this A2DP session
static bool       aacp_got_control = false; // first valid AACP control packet seen

/* Keep routing evidence in RAM; never print bursts on the audio hot path.
   Store metadata only (no keys, device names, or microphone payloads). */
typedef struct {
    uint32_t ms;
    uint16_t opcode, size;
    int16_t control, value;
} aacp_event_t;
static aacp_event_t aacp_events[16];
static uint8_t aacp_event_next, aacp_event_count;

static void aacp_record_control(const uint8_t *packet, uint16_t size) {
    aacp_event_t *event = &aacp_events[aacp_event_next];
    event->ms = btstack_run_loop_get_time_ms();
    event->opcode = little_endian_read_16(packet, 4);
    event->size = size;
    event->control = event->opcode == 9 && size >= 11 ? packet[6] : -1;
    event->value = event->control >= 0 ? packet[7] : -1;
    aacp_event_next = (aacp_event_next + 1) % 16;
    if (aacp_event_count < 16) aacp_event_count++;
}

static void aacp_dump_events(void) {
    for (unsigned i = 0; i < aacp_event_count; i++) {
        const aacp_event_t *event = &aacp_events[(aacp_event_next + 16 - aacp_event_count + i) % 16];
        printf("[AACP event] ms=%lu opcode=%04x bytes=%u control=%d value=%d\n",
               (unsigned long)event->ms, event->opcode, event->size,
               event->control, event->value);
    }
    aacp_event_count = aacp_event_next = 0;
}

static btstack_timer_source_t aacp_connect_timer;

// --- Mic stream state ---

// type-0x58 audio SDU layout: 22-byte header, then N x [ts:u32 LE][len:u8][au].
#define TYPE58_HEADER_LEN 22

static bool aacp_mic_running = false;   // START sent, STOP not yet sent
static bool aacp_mic_allowed = true;    // dashboard gate; resets ON at reboot
static bool aacp_mic_want    = false;   // host wants the mic (USB alt 1),
                                        // start deferred until channel is up
static btstack_timer_source_t aacp_mic_stats_timer;    // 1 Hz report
static int aacp_conversation_restore = -1;
static bool aacp_conversation_paused;
static bool aacp_mic_sync_busy, aacp_mic_sync_deferred;
static bool aacp_yield_release_pending;
static bool aacp_release_sent;
static bool aacp_route_resume_pending;
static void aacp_mic_sync(void);
static void aacp_mic_teardown(void);
static bool aacp_mic_restart_pending;
static uint8_t aacp_mic_restart_attempts;
static btstack_timer_source_t aacp_mic_restart_timer;
static bool aacp_close_requested, aacp_close_stop_needed, aacp_close_restore_queued;
static btstack_timer_source_t aacp_close_timer;
static uint32_t aacp_close_deadline;
static void aacp_close_now(void);

// RX statistics — cumulative since START, plus per-interval rates.
static struct {
    uint32_t sdu_total;     // audio SDUs seen
    uint32_t au_total;      // AUs demuxed
    uint32_t sdu_interval;  // audio SDUs this report interval
    uint32_t au_interval;   // AUs this report interval
    uint32_t au_bytes_interval;
    uint16_t au_min, au_max;        // AU size bounds (cumulative)
    uint16_t sdu_max;               // largest audio SDU seen (cumulative)
    uint16_t demux_short;           // SDUs whose trailer didn't parse cleanly
    uint32_t last_sdu_ms;           // for stall observation in the report
} mic_stats;

static void aacp_packet_handler(uint8_t packet_type, uint16_t channel, uint8_t *packet, uint16_t size);

// ------------------------------------------------------------------

void aacp_init(void) {
    aacp_requested_jitter = -1;
    memset(&aacp_amp,0,sizeof(aacp_amp));
    aacp_ack_serial=aacp_last_wire_ms=0;
    aacp_wire_seen=aacp_after_stop=false;
    aacp_off_generation=aacp_off_stop_ms=0;
    aacp_off_start_sent=aacp_off_stop_seen=aacp_off_armed=aacp_off_pending=false;
    aacp_tx_busy=aacp_tx_deferred=aacp_tx_callback_pending=false;
    aacp_reset_device_reports();
    for (unsigned i=0;i<65;i++) aacp_control_report[i]=-1;
    aacp_cid         = 0;
    aacp_connected   = false;
    aacp_tx_head     = 0;
    aacp_tx_count    = 0;
    aacp_mic_running = false;
    aacp_yield_release_pending=false;
    aacp_release_sent=false;
}

static bool aacp_same_channel(uint32_t generation,uint16_t cid) {
    return aacp_amp.channel_generation==generation && aacp_cid==cid && aacp_connected;
}
static void aacp_channel_invalidated(void) {
    aacp_requested_jitter = -1;
    aacp_off_cancel(true);
    aacp_amp.channel_generation++;
    aacp_amp.mic_generation++;
    aacp_amp.phase=AACP_AMP_IDLE;
    aacp_amp.ack_pending=false;
    aacp_ack_serial++;
    aacp_tx_head=aacp_tx_count=0;
    aacp_tx_deferred=false;
}
static void aacp_tx_schedule(void) {
    if (!aacp_cid || !aacp_connected || (!aacp_amp.ack_pending && !aacp_off_pending && !aacp_tx_count && !aacp_mic_sync_deferred)) return;
    if (aacp_tx_busy) { aacp_tx_deferred=true; return; }
    if (aacp_tx_callback_pending) return;
    aacp_tx_callback_pending=true;
    btstack_run_loop_execute_on_main_thread(&aacp_tx_callback);
}
static void aacp_tx_deferred_callback(void *context) {
    UNUSED(context);
    aacp_tx_callback_pending=false;
    aacp_mic_sync_deferred=false;
    aacp_mic_sync();
    aacp_request_send();
}
static void aacp_request_send(void) {
    if (!aacp_cid || !aacp_connected) return;
    if (aacp_tx_busy) { aacp_tx_deferred=true; return; }
    l2cap_request_can_send_now_event(aacp_cid);
}

static void aacp_off_cancel(bool forget_start) {
    aacp_off_generation++;
    aacp_off_stop_seen=aacp_off_armed=aacp_off_pending=false;
    if (forget_start) aacp_off_start_sent=false;
}
static bool aacp_off_allowed(void) {
    return aacp_cid && aacp_connected && aacp_off_start_sent &&
        !aacp_mic_wanted() && !aacp_amp.remote_hold && !aacp_close_requested &&
        a2dp_source_media_allowed();
}
static void aacp_off_trigger(void) {
    if (!aacp_off_armed || !aacp_off_stop_seen || !aacp_off_allowed()) return;
    aacp_off_armed=false; /* consume before any callback-capable transport call */
    aacp_off_pending=true;
    aacp_amp.phase=AACP_AMP_STOP_PENDING;
    aacp_request_send();
}
static void aacp_off_normal_stop_sent(void) {
    if (!aacp_off_allowed() || aacp_off_stop_seen) return;
    aacp_off_stop_seen=aacp_off_armed=true;
    aacp_off_stop_ms=btstack_run_loop_get_time_ms();
}

static void aacp_do_connect(btstack_timer_source_t *ts) {
    UNUSED(ts);
    if (!aacp_enabled || !a2dp_source_media_allowed()) return;
    if (aacp_cid != 0) return;  // already connecting/connected
    aacp_attempts++;
    printf("[AACP] connecting to %s PSM 0x%04x (attempt %u/%u, local mtu %u) ...\n",
           bd_addr_to_str(aacp_addr), AACP_PSM, aacp_attempts, AACP_MAX_ATTEMPTS,
           btstack_min(AACP_LOCAL_MTU, l2cap_max_mtu()));
    uint8_t status = l2cap_create_channel(aacp_packet_handler, aacp_addr, AACP_PSM,
                                          AACP_LOCAL_MTU, &aacp_cid);
    if (status != ERROR_CODE_SUCCESS) {
        printf("[AACP] l2cap_create_channel failed: 0x%02x\n", status);
        aacp_cid = 0;
    }
}

// Re-arm the connect timer for a retry, if attempts remain.
static void aacp_schedule_retry(void) {
    if (!aacp_enabled || !a2dp_source_media_allowed()) return;
    if (aacp_attempts >= AACP_MAX_ATTEMPTS) {
        printf("[AACP] giving up after %u attempts; microphone control unavailable\n", aacp_attempts);
        return;
    }
    printf("[AACP] retrying in %d ms\n", AACP_RETRY_DELAY_MS);
    btstack_run_loop_remove_timer(&aacp_connect_timer);
    btstack_run_loop_set_timer_handler(&aacp_connect_timer, aacp_do_connect);
    btstack_run_loop_set_timer(&aacp_connect_timer, AACP_RETRY_DELAY_MS);
    btstack_run_loop_add_timer(&aacp_connect_timer);
}

void aacp_connect(bd_addr_t addr) {
    if (!aacp_enabled || !a2dp_source_media_allowed()) return;
    if (aacp_close_requested) aacp_close_now();
    if (aacp_cid != 0) {
        printf("[AACP] connect ignored, channel already active (cid 0x%04x)\n", aacp_cid);
        return;
    }
    // Never restore a former headset's preference onto a different device.
    if (memcmp(aacp_addr, addr, sizeof(bd_addr_t))) {
        aacp_conversation_restore=-1;
        aacp_amp.remote_hold=false;
        aacp_amp.mic_generation++;
        aacp_amp.phase=AACP_AMP_IDLE;
    }
    memcpy(aacp_addr, addr, sizeof(bd_addr_t));
    aacp_attempts    = 0;
    aacp_got_control = false;
    printf("[AACP] scheduling connect in %d ms\n", AACP_CONNECT_DELAY_MS);
    btstack_run_loop_remove_timer(&aacp_connect_timer);
    btstack_run_loop_set_timer_handler(&aacp_connect_timer, aacp_do_connect);
    btstack_run_loop_set_timer(&aacp_connect_timer, AACP_CONNECT_DELAY_MS);
    btstack_run_loop_add_timer(&aacp_connect_timer);
}

void aacp_set_session_enabled(bool enabled) {
#if !TERMINAL_AACP_ENABLED
    if (enabled) return;
#endif
    aacp_enabled = enabled;
    if (!enabled) aacp_disconnect();
}

bool aacp_session_enabled(void) { return aacp_enabled; }

static void aacp_close_now(void) {
    uint32_t generation=aacp_amp.channel_generation;
    uint16_t old_cid=aacp_cid;
    bool resume=aacp_route_resume_pending;
    aacp_route_resume_pending=false;
    btstack_run_loop_remove_timer(&aacp_close_timer);
    aacp_close_requested=false;
    btstack_run_loop_remove_timer(&aacp_connect_timer);
    aacp_mic_teardown();
    if (generation!=aacp_amp.channel_generation || old_cid!=aacp_cid) return;
    aacp_yield_release_pending=false;
    aacp_release_sent=false;
    aacp_channel_invalidated();
    aacp_cid       = 0;
    aacp_connected = false;
    aacp_got_control = false;
    aacp_conversation_paused = false;
    aacp_reset_device_reports();
    for (unsigned i=0;i<65;i++) aacp_control_report[i]=-1;
    aacp_tx_head   = 0;
    aacp_tx_count  = 0;
    if (old_cid) l2cap_disconnect(old_cid);
    if (resume) aacp_route_resume();
}

static bool aacp_tx_enqueue(const uint8_t *data, uint16_t len);
static bool aacp_control_raw(uint8_t id, uint8_t value);
static void aacp_close_step(btstack_timer_source_t *ts) {
    if (!aacp_close_requested) return;
    uint32_t generation=aacp_amp.channel_generation;
    uint16_t cid=aacp_cid;
    if (!aacp_connected || (int32_t)(btstack_run_loop_get_time_ms()-aacp_close_deadline)>=0) {
        if (aacp_close_stop_needed || aacp_conversation_restore>=0 || aacp_tx_count || aacp_amp.ack_pending)
            printf("[AACP] close deadline: pending controls not confirmed sent\n");
        aacp_close_now(); return;
    }
    if (aacp_amp.ack_pending) aacp_request_send();
    if (!aacp_close_requested || !aacp_same_channel(generation,cid)) return;
    if (!aacp_tx_count && !aacp_amp.ack_pending) {
        if (aacp_close_stop_needed) {
            aacp_close_stop_needed=false;
            aacp_amp.phase=AACP_AMP_STOP_PENDING;
            aacp_tx_enqueue(aacp_mic_stop_bytes,sizeof(aacp_mic_stop_bytes));
        } else if (aacp_conversation_restore>=0 && !aacp_close_restore_queued) {
            aacp_close_restore_queued=true;
            aacp_control_raw(0x28,(uint8_t)aacp_conversation_restore);
        } else {
            aacp_close_now(); return;
        }
    }
    if (aacp_close_requested && aacp_same_channel(generation,cid)) {
        btstack_run_loop_set_timer(ts,20);
        btstack_run_loop_add_timer(ts);
    }
}
void aacp_disconnect(void) {
    aacp_off_cancel(true);
    btstack_run_loop_remove_timer(&aacp_connect_timer);
    if (aacp_close_requested) return;
    if (!aacp_connected || !aacp_got_control) { aacp_close_now(); return; }
    aacp_close_requested=true;
    aacp_close_stop_needed=aacp_mic_running;
    aacp_close_restore_queued=false;
    aacp_amp.mic_generation++;
    aacp_amp.phase=AACP_AMP_IDLE;
    aacp_mic_teardown();
    aacp_close_deadline=btstack_run_loop_get_time_ms()+500;
    btstack_run_loop_set_timer_handler(&aacp_close_timer,aacp_close_step);
    btstack_run_loop_set_timer(&aacp_close_timer,1);
    btstack_run_loop_add_timer(&aacp_close_timer);
}

bool aacp_is_connected(void) {
    return aacp_connected;
}

// ------------------------------------------------------------------
// TX queue

static bool aacp_tx_enqueue_flags(const uint8_t *data, uint16_t len, bool route_release, int jitter_preference) {
    if (aacp_tx_count >= AACP_TX_QUEUE_LEN) {
        printf("[AACP] TX queue full, dropping %u-byte packet\n", len);
        return false;
    }
    uint8_t slot = (uint8_t)((aacp_tx_head + aacp_tx_count) % AACP_TX_QUEUE_LEN);
    if (len > sizeof(aacp_tx_queue[slot].data)) return false;
    memcpy(aacp_tx_queue[slot].data, data, len);
    aacp_tx_queue[slot].len  = len;
    aacp_tx_queue[slot].route_release=route_release;
    aacp_tx_queue[slot].mic_generation=aacp_amp.mic_generation;
    aacp_tx_count++;
    /* Publication precedes request_send: its synchronous callbacks may queue
       a newer explicit preference, which must remain the latest request. */
    if (jitter_preference >= 0) aacp_requested_jitter = jitter_preference;
    aacp_request_send();
    return true;
}
static bool aacp_tx_enqueue(const uint8_t *data, uint16_t len) {
    return aacp_tx_enqueue_flags(data,len,false,-1);
}

int aacp_control_report[65];

static bool aacp_control_enqueue(uint8_t id, uint8_t value, bool explicit_jitter) {
    uint8_t p[] = {4,0,4,0,9,0,id,value,0,0,0};
    return aacp_tx_enqueue_flags(p,sizeof(p),false,explicit_jitter?value:-1);
}
static bool aacp_control_raw(uint8_t id, uint8_t value) {
    return aacp_control_enqueue(id,value,false);
}
bool aacp_control(uint8_t id, uint8_t value) {
    if (!aacp_connected || !aacp_got_control || aacp_close_requested) return false;
    if (id==6 && value==1 && !a2dp_source_media_allowed()) return false;
    uint32_t channel=aacp_amp.channel_generation;
    uint16_t cid=aacp_cid;
    if (id==0x28 && (value==1 || value==2)) {
        // Keep Conversation Awareness off while recording, but retain an
        // explicit user's new preference for restoration when recording ends.
        bool was_busy=aacp_mic_sync_busy;
        aacp_mic_sync_busy=true;
        bool recording=aacp_mic_wanted();
        bool queued=aacp_control_raw(id,recording?2:value);
        if (queued && aacp_same_channel(channel,cid)) {
            aacp_conversation_restore=recording?value:-1;
            aacp_conversation_paused=recording;
        }
        aacp_mic_sync_busy=was_busy;
        if (!was_busy && aacp_mic_sync_deferred) aacp_tx_schedule();
        return queued;
    }
    bool queued=aacp_control_enqueue(id,value,id==0x0b);
    if (id==0x0b && (!queued || !aacp_same_channel(channel,cid))) return false;
    if (queued && id==0x28 && aacp_same_channel(channel,cid))
        aacp_conversation_restore=-1;
    return queued;
}
bool aacp_reassert_jitter(uint8_t default_ms) {
    if (!aacp_connected || !aacp_got_control || aacp_close_requested) return false;
    uint32_t channel=aacp_amp.channel_generation;
    uint16_t cid=aacp_cid;
    uint8_t ms = aacp_requested_jitter >= 0 ? (uint8_t)aacp_requested_jitter : default_ms;
    /* An automatic fallback must not become an explicit session preference. */
    return aacp_control_raw(0x0b,ms) && aacp_same_channel(channel,cid);
}
int aacp_mic_conversation_restore(void) { return aacp_conversation_restore; }
static void aacp_amp_apply_connect(bool accepted);
static uint8_t aacp_tx_mode; /* 1 START, 2 STOP; valid only during one send */
static uint32_t aacp_tx_mic_generation;
static bool aacp_tx_connect_response_pending, aacp_tx_connect_accepted;
static bool aacp_tx_disconnect_confirm_pending;
static bool aacp_tx_off_cleanup, aacp_tx_off_accept_pending;
static uint32_t aacp_tx_off_generation;

static bool aacp_exact_start(const uint8_t *data,uint16_t len) {
    return len==sizeof(aacp_mic_start_bytes) && !memcmp(data,aacp_mic_start_bytes,len);
}
static bool aacp_exact_stop(const uint8_t *data,uint16_t len) {
    return len==sizeof(aacp_mic_stop_bytes) && !memcmp(data,aacp_mic_stop_bytes,len);
}
static void aacp_handle_can_send_now(void) {
    if (aacp_tx_busy) { aacp_tx_deferred=true; return; }
    if (!aacp_connected || !aacp_cid || (!aacp_amp.ack_pending && !aacp_off_pending && !aacp_tx_count)) return;
    aacp_tx_busy=true;
    aacp_tx_deferred=false;
    uint32_t channel_generation=aacp_amp.channel_generation;
    uint32_t ack_serial=aacp_ack_serial;
    uint16_t cid=aacp_cid;
    bool retry=false;
    aacp_tx_mode=0;
    aacp_tx_off_cleanup=aacp_tx_off_accept_pending=false;
    aacp_tx_connect_response_pending=aacp_tx_disconnect_confirm_pending=false;
    if (aacp_amp.ack_pending) {
        uint32_t serial=aacp_ack_serial;
        aacp_amp.ack_pending=false; /* a reentrant request publishes a NEW slot */
        uint8_t status=l2cap_send(cid,(uint8_t *)aacp_amp_ack_bytes,sizeof(aacp_amp_ack_bytes));
        if (!aacp_same_channel(channel_generation,cid)) goto done;
        if (status==ERROR_CODE_SUCCESS) aacp_amp.acks_sent++;
        else {
            aacp_amp.ack_send_failures++;
            if (serial==aacp_ack_serial) aacp_amp.ack_pending=true;
            retry=true;
            /* Register availability while guarded. If the SDK reports ready
             * synchronously despite an error, do not spin its callback list. */
            l2cap_request_can_send_now_event(cid);
        }
        goto done;
    }
    if (aacp_off_pending) {
        uint32_t token=aacp_off_generation;
        aacp_off_pending=false;
        if (!aacp_off_stop_seen || !aacp_off_allowed()) goto done;
        aacp_tx_off_cleanup=true;
        aacp_tx_off_generation=token;
        aacp_tx_mode=2;
        aacp_tx_mic_generation=aacp_amp.mic_generation;
        aacp_amp.phase=AACP_AMP_STOP_PENDING;
        uint8_t status=l2cap_send(cid,(uint8_t *)aacp_mic_stop_bytes,sizeof(aacp_mic_stop_bytes));
        if (!aacp_same_channel(channel_generation,cid)) goto done;
        if (status==ERROR_CODE_SUCCESS) {
            aacp_amp.off_cleanup_stops_sent++;
            aacp_after_stop=true;
            if (token==aacp_off_generation && aacp_off_allowed()) {
                aacp_amp.phase=aacp_tx_disconnect_confirm_pending?AACP_AMP_IDLE:AACP_AMP_STOP_SENT;
                if (aacp_tx_disconnect_confirm_pending) aacp_off_cancel(true);
            }
        } else if (token==aacp_off_generation && aacp_off_allowed()) {
            aacp_off_pending=true;
            retry=true;
            l2cap_request_can_send_now_event(cid);
        }
        goto done; /* cleanup never changes playback profile or starts capture */
    }
    /* Copy before a send that can replace the channel/queue reentrantly. */
    aacp_pkt_t packet=aacp_tx_queue[aacp_tx_head];
    bool start=aacp_exact_start(packet.data,packet.len);
    bool stop=aacp_exact_stop(packet.data,packet.len);
    bool claim=packet.len==11 && packet.data[4]==9 && packet.data[6]==6 && packet.data[7]==1;
    if (((start || stop) && packet.mic_generation!=aacp_amp.mic_generation) ||
        (start && !aacp_mic_wanted()) ||
        !usbpods_route_tx_allowed(a2dp_source_media_allowed(),start,claim,packet.route_release)) {
        aacp_tx_head=(uint8_t)((aacp_tx_head+1)%AACP_TX_QUEUE_LEN);
        aacp_tx_count--;
        aacp_mic_sync();
        goto done;
    }
    aacp_tx_mode=start?1:stop?2:0;
    aacp_tx_mic_generation=aacp_amp.mic_generation;
    uint8_t status=l2cap_send(cid,packet.data,packet.len);
    if (!aacp_same_channel(channel_generation,cid)) goto done;
    if (status!=ERROR_CODE_SUCCESS) {
        retry=true;
        l2cap_request_can_send_now_event(cid);
        goto done;
    }
    aacp_tx_head=(uint8_t)((aacp_tx_head+1)%AACP_TX_QUEUE_LEN);
    aacp_tx_count--;
    if (packet.route_release) aacp_release_sent=true;
    if (aacp_close_requested && aacp_close_restore_queued && packet.len==11 &&
        packet.data[4]==9 && packet.data[6]==0x28 && packet.data[7]==aacp_conversation_restore)
        aacp_conversation_restore=-1;
    if (stop) {
        aacp_after_stop=true; /* transport evidence, even if intent changed during send */
        aacp_off_normal_stop_sent();
    } else if (start) {
        if (!aacp_amp.remote_hold && !aacp_close_requested) {
            aacp_off_cancel(true);
            aacp_off_start_sent=true;
        }
        if (packet.mic_generation==aacp_amp.mic_generation) aacp_after_stop=false;
    }
    if ((start || stop) && packet.mic_generation==aacp_amp.mic_generation) {
        aacp_amp.phase=start?AACP_AMP_START_SENT:AACP_AMP_STOP_SENT;
        if (start && aacp_tx_connect_response_pending) aacp_amp_apply_connect(aacp_tx_connect_accepted);
        if (stop && aacp_tx_disconnect_confirm_pending) {
            aacp_amp.phase=AACP_AMP_IDLE;
            aacp_off_cancel(true);
        }
        if (!aacp_close_requested && packet.mic_generation==aacp_amp.mic_generation)
            a2dp_source_on_mic_transition();
    }
    if (stop && aacp_tx_off_accept_pending) aacp_off_trigger();
    if (aacp_same_channel(channel_generation,cid)) aacp_mic_sync();
done:
    aacp_tx_mode=0;
    aacp_tx_off_cleanup=false;
    aacp_tx_busy=false;
    if ((!retry || aacp_ack_serial!=ack_serial || aacp_mic_sync_deferred) &&
        (aacp_tx_deferred || aacp_amp.ack_pending || aacp_off_pending || aacp_tx_count || aacp_mic_sync_deferred)) aacp_tx_schedule();
}

static void aacp_queue_init_sequence(void) {
    aacp_tx_enqueue(aacp_handshake,             sizeof(aacp_handshake));
    aacp_tx_enqueue(aacp_set_feature_flags,     sizeof(aacp_set_feature_flags));
    aacp_tx_enqueue(aacp_request_notifications, sizeof(aacp_request_notifications));
}

// ------------------------------------------------------------------
// Mic stream

// 1 Hz statistics report. Two short lines per second — safe log volume.
// Doubles as the stream stall watchdog: no audio SDU for >2000ms while
// capture is active → STOP + START to restart the stream.
void aacp_mic_playback_restored(void) {
    if (!aacp_mic_restart_pending || !aacp_mic_wanted() ||
        aacp_restart_mic_generation!=aacp_amp.mic_generation ||
        aacp_restart_channel_generation!=aacp_amp.channel_generation) return;
    aacp_mic_restart_pending=false;
    btstack_run_loop_remove_timer(&aacp_mic_restart_timer);
    aacp_mic_sync();
}
static void aacp_mic_restart_timeout(btstack_timer_source_t *ts) {
    UNUSED(ts);
    // A missing playback START must not strand an application's USB mic.
    aacp_mic_playback_restored();
}
bool aacp_mic_restart(void) {
    if (!aacp_mic_wanted() || !aacp_mic_running || !aacp_connected ||
        aacp_mic_restart_pending || aacp_tx_count>=AACP_TX_QUEUE_LEN ||
        aacp_mic_restart_attempts>=3) return false;
    aacp_mic_restart_attempts++;
    aacp_amp.mic_generation++;
    aacp_amp.phase=AACP_AMP_STOP_PENDING;
    uint32_t mic=aacp_amp.mic_generation, channel=aacp_amp.channel_generation;
    uint16_t cid=aacp_cid;
    aacp_restart_mic_generation=mic;
    aacp_restart_channel_generation=channel;
    aacp_mic_restart_pending=true;
    if (!aacp_tx_enqueue(aacp_mic_stop_bytes,sizeof(aacp_mic_stop_bytes))) {
        aacp_mic_restart_pending=false;
        return false;
    }
    if (!aacp_same_channel(channel,cid) || mic!=aacp_amp.mic_generation || !aacp_mic_wanted()) return false;
    aacp_mic_teardown();
    if (!aacp_same_channel(channel,cid) || mic!=aacp_amp.mic_generation || !aacp_mic_wanted()) return false;
    aacp_mic_restart_pending=true;
    btstack_run_loop_set_timer_handler(&aacp_mic_restart_timer,aacp_mic_restart_timeout);
    btstack_run_loop_set_timer(&aacp_mic_restart_timer,3000);
    btstack_run_loop_add_timer(&aacp_mic_restart_timer);
    return true;
}
static void aacp_mic_stats_report(btstack_timer_source_t *ts) {
    uint32_t mic=aacp_amp.mic_generation, channel=aacp_amp.channel_generation;
    if (!aacp_mic_running || !aacp_mic_wanted() ||
        mic!=aacp_stats_mic_generation || channel!=aacp_stats_channel_generation) return;
    uint32_t now = btstack_run_loop_get_time_ms();
    // Covers BOTH stall cases: stream died mid-capture AND "START ignored"
    // (no SDU ever arrived — happens when START lands too soon after the
    // AACP handshake, e.g. host opened the mic before/during BT connect;
    // last_sdu_ms is initialized to the START time so the retry kicks in
    // 2s later either way).
    bool stalled = (now - mic_stats.last_sdu_ms) > 2000;
    uint32_t avg = mic_stats.au_interval ? (mic_stats.au_bytes_interval / mic_stats.au_interval) : 0;
    printf("[MIC] sdu/s=%lu au/s=%lu au min/avg/max=%u/%lu/%u sdu_max=%u total_au=%lu%s%s\n",
           (unsigned long) mic_stats.sdu_interval,
           (unsigned long) mic_stats.au_interval,
           mic_stats.au_min == 0xFFFF ? 0 : mic_stats.au_min,
           (unsigned long) avg,
           mic_stats.au_max,
           mic_stats.sdu_max,
           (unsigned long) mic_stats.au_total,
           mic_stats.demux_short ? " DEMUX_SHORT!" : "",
           stalled ? " STALLED>2s" : "");
    aacp_mic_dec_report();
    if (mic!=aacp_amp.mic_generation || channel!=aacp_amp.channel_generation || !aacp_mic_wanted()) return;
    mic_stats.sdu_interval = 0;
    mic_stats.au_interval = 0;
    mic_stats.au_bytes_interval = 0;

    if (stalled) aacp_mic_restart();

    if (aacp_mic_running && aacp_mic_wanted() && mic==aacp_amp.mic_generation &&
        channel==aacp_amp.channel_generation) {
        btstack_run_loop_set_timer(ts, 1000);
        btstack_run_loop_add_timer(ts);
    }
}

static void aacp_mic_try_start(void) {
    if (aacp_mic_running || !aacp_mic_wanted()) return;
    uint32_t mic=aacp_amp.mic_generation, channel=aacp_amp.channel_generation;
    uint16_t cid=aacp_cid;
    aacp_mic_running=true;
    aacp_amp.phase=AACP_AMP_START_PENDING;
    memset(&mic_stats,0,sizeof(mic_stats));
    mic_stats.au_min=0xffff;
    mic_stats.last_sdu_ms=btstack_run_loop_get_time_ms();
    aacp_stats_mic_generation=mic;
    aacp_stats_channel_generation=channel;
    if (!aacp_mic_dec_ready()) printf("[MIC] decoder unavailable; stats only\n");
    aacp_mic_dec_reset_stats();
    aacp_mic_pcm_reset();
    if (!aacp_same_channel(channel,cid) || mic!=aacp_amp.mic_generation || !aacp_mic_wanted()) return;
    if (!aacp_tx_enqueue(aacp_mic_start_bytes,sizeof(aacp_mic_start_bytes))) {
        aacp_mic_running=false;
        aacp_amp.phase=AACP_AMP_IDLE;
        return;
    }
    if (!aacp_same_channel(channel,cid) || mic!=aacp_amp.mic_generation || !aacp_mic_wanted()) return;
    btstack_run_loop_remove_timer(&aacp_mic_stats_timer);
    btstack_run_loop_set_timer_handler(&aacp_mic_stats_timer,aacp_mic_stats_report);
    btstack_run_loop_set_timer(&aacp_mic_stats_timer,1000);
    btstack_run_loop_add_timer(&aacp_mic_stats_timer);
}

static void aacp_mic_try_stop(void) {
    if (!aacp_mic_running) return;
    uint32_t mic=aacp_amp.mic_generation, channel=aacp_amp.channel_generation;
    uint16_t cid=aacp_cid;
    aacp_amp.phase=AACP_AMP_STOP_PENDING;
    if (cid && aacp_connected && !aacp_tx_enqueue(aacp_mic_stop_bytes,sizeof(aacp_mic_stop_bytes))) return;
    if (mic!=aacp_amp.mic_generation || channel!=aacp_amp.channel_generation) return;
    aacp_mic_teardown();
}

// BTstack can deliver CAN_SEND_NOW synchronously from enqueue. The guard
// prevents a recursive second START/STOP before the outer change completes.
static void aacp_mic_sync(void) {
    if (aacp_mic_sync_busy) { aacp_mic_sync_deferred=true; return; }
    if (aacp_mic_restart_pending || aacp_close_requested || !aacp_connected || !aacp_got_control) return;
    aacp_mic_sync_busy=true;
    uint32_t channel=aacp_amp.channel_generation, mic=aacp_amp.mic_generation;
    uint16_t cid=aacp_cid;
    if (aacp_mic_wanted()) {
        if (!aacp_mic_running && !a2dp_source_mic_prepare()) goto done;
        if (!aacp_same_channel(channel,cid) || mic!=aacp_amp.mic_generation) goto done;
        if (!aacp_conversation_paused && aacp_control_report[0x28]==1) {
            if (!aacp_control_raw(0x28,2)) goto done;
            if (!aacp_same_channel(channel,cid)) goto done;
            aacp_conversation_restore=1;
            aacp_conversation_paused=true;
            printf("[MIC] Conversation Awareness paused for recording\n");
        }
        if (mic!=aacp_amp.mic_generation) goto done;
        aacp_mic_try_start();
    } else {
        aacp_mic_try_stop();
        if (!aacp_same_channel(channel,cid) || mic!=aacp_amp.mic_generation) goto done;
        if (!aacp_mic_running && aacp_conversation_restore>=0 &&
            aacp_control_raw(0x28,(uint8_t)aacp_conversation_restore)) {
            if (!aacp_same_channel(channel,cid) || mic!=aacp_amp.mic_generation) goto done;
            printf("[MIC] Conversation Awareness preference restored (%d)\n",aacp_conversation_restore);
            aacp_conversation_restore=-1;
            aacp_conversation_paused=false;
        }
    }
    if (!aacp_same_channel(channel,cid) || mic!=aacp_amp.mic_generation) goto done;
    if (aacp_yield_release_pending) {
        aacp_yield_release_pending=false; /* CAN_SEND_NOW may be synchronous */
        const uint8_t release[]={4,0,4,0,9,0,6,0,0,0,0};
        if (!aacp_tx_enqueue_flags(release,sizeof(release),true,-1)) aacp_yield_release_pending=true;
    }
done:
    aacp_mic_sync_busy=false;
    if (aacp_mic_sync_deferred) aacp_tx_schedule();
}
void aacp_mic_start(void) {
    if (!aacp_mic_want) {
        aacp_mic_want=true;
        if (aacp_mic_allowed && a2dp_source_media_allowed()) aacp_off_cancel(true);
        aacp_amp.mic_generation++;
        aacp_amp.remote_hold=false;
        aacp_amp.phase=AACP_AMP_IDLE;
        aacp_mic_teardown();
    }
    aacp_mic_sync();
}
void aacp_mic_stop(void) {
    if (aacp_mic_want) {
        aacp_mic_want=false;
        aacp_amp.mic_generation++;
        aacp_amp.phase=AACP_AMP_IDLE;
    }
    a2dp_source_mic_cancel_prepare();
    aacp_mic_restart_pending=false;
    btstack_run_loop_remove_timer(&aacp_mic_restart_timer);
    aacp_mic_sync();
}
bool aacp_mic_enabled(void) { return aacp_mic_allowed; }
void aacp_mic_set_enabled(bool enabled) {
    if (aacp_mic_allowed == enabled) return;
    aacp_mic_allowed = enabled;
    aacp_amp.mic_generation++;
    aacp_amp.phase=AACP_AMP_IDLE;
    if (enabled) {
        aacp_off_cancel(true);
        aacp_amp.remote_hold=false;
        aacp_mic_teardown();
    }
    if (!enabled) {
        a2dp_source_mic_cancel_prepare();
        aacp_mic_restart_pending=false;
        btstack_run_loop_remove_timer(&aacp_mic_restart_timer);
        aacp_mic_pcm_reset();
    }
    /* Retain USB demand: ON resumes an already-open recording application.
       Use normal STOP/START reconciliation and its playback-profile repair. */
    aacp_mic_sync();
}

void aacp_route_quiesce(bool release_ownership) {
    aacp_off_cancel(true);
    aacp_amp.mic_generation++;
    aacp_amp.phase=AACP_AMP_IDLE;
    aacp_route_resume_pending=false;
    btstack_run_loop_remove_timer(&aacp_connect_timer);
    aacp_mic_restart_pending=false;
    btstack_run_loop_remove_timer(&aacp_mic_restart_timer);
    btstack_run_loop_remove_timer(&aacp_mic_stats_timer);
    aacp_mic_pcm_reset();
    if (release_ownership) aacp_yield_release_pending=true;
    /* Preserve USB demand; an explicit return will resume the same capture. */
    aacp_mic_sync();
}
void aacp_route_resume(void) {
    if (!a2dp_source_media_allowed()) return;
    if (aacp_close_requested) {
        /* Let the existing STOP/preference cleanup complete before replacing
           its channel. The bounded close deadline also runs this path. */
        aacp_route_resume_pending=true;
        return;
    }
    aacp_yield_release_pending=false;
    if (!aacp_connected) {
        /* AACP may have closed during the handoff while AVRCP/AVDTP stayed
           up. No new AVRCP-open callback will arrive to schedule it for us. */
        if (!aacp_cid && get_a2dp_connected_flag()) {
            const uint8_t *peer=a2dp_source_peer_addr();
            bool nonzero=false, nonff=false;
            for (unsigned i=0;i<6;i++) { nonzero|=peer[i]!=0; nonff|=peer[i]!=0xff; }
            if (nonzero && nonff) aacp_connect((uint8_t *)peer);
        }
        return;
    }
    aacp_mic_sync();
}

bool aacp_mic_active(void) {
    return aacp_mic_running;
}
bool aacp_mic_wanted(void) {
    return aacp_mic_want && aacp_mic_allowed && !aacp_amp.remote_hold && a2dp_source_media_allowed();
}

// Stop timers / clear state without sending anything (channel may be gone).
static void aacp_mic_teardown(void) {
    aacp_mic_running = false;
    aacp_mic_restart_pending=false;
    btstack_run_loop_remove_timer(&aacp_mic_restart_timer);
    btstack_run_loop_remove_timer(&aacp_mic_stats_timer);
    aacp_mic_pcm_reset();
}

/* AMP remote teardown suppresses retained demand, not the playback route. */
static void aacp_amp_remote_stop(bool acknowledge) {
    aacp_off_cancel(true);
    uint32_t channel=aacp_amp.channel_generation;
    uint16_t cid=aacp_cid;
    aacp_amp.mic_generation++;
    uint32_t mic=aacp_amp.mic_generation;
    aacp_amp.remote_hold=true;
    aacp_amp.phase=AACP_AMP_IDLE;
    aacp_close_stop_needed=false;
    aacp_tx_connect_response_pending=aacp_tx_disconnect_confirm_pending=false;
    if (acknowledge) {
        aacp_after_stop=true;
        aacp_ack_serial++;
        aacp_amp.ack_pending=true;
    }
    a2dp_source_mic_cancel_prepare();
    if (aacp_same_channel(channel,cid) && mic==aacp_amp.mic_generation)
        aacp_mic_teardown();
    /* ACK belongs to this channel, independently of a reentrant intent edge. */
    if (acknowledge && aacp_same_channel(channel,cid)) aacp_request_send();
}
static void aacp_amp_apply_connect(bool accepted) {
    if (aacp_amp.phase!=AACP_AMP_START_SENT || !aacp_mic_wanted() || aacp_close_requested) return;
    if (accepted) aacp_amp.phase=AACP_AMP_ACTIVE;
    else aacp_amp_remote_stop(false);
}
/* true means opcode58 was consumed, including malformed controls. Such a
 * packet cannot accidentally confirm generic control readiness/start capture. */
static bool aacp_handle_amp_control(const uint8_t *packet,uint16_t size) {
    static const uint8_t prefix[]={4,0,4,0,0x58,0};
    if (size<sizeof(prefix) || memcmp(packet,prefix,sizeof(prefix))) return false;
    if (size<10 || little_endian_read_16(packet,6)!=0 ||
        little_endian_read_16(packet,8)!=(uint16_t)(size-10) || size<12) {
        aacp_amp.malformed_controls++;
        return true;
    }
    uint16_t length=(uint16_t)(size-10), control=little_endian_read_16(packet,10);
    if ((control==0x101 && length<3) ||
        ((control==0x103 || control==0x104) && length!=2)) {
        aacp_amp.malformed_controls++;
        return true;
    }
    if (control==0x103) {
        aacp_amp.remote_stop_requests++;
        aacp_amp_remote_stop(true);
    } else if (control==0x104) {
        aacp_amp.disconnect_confirms++;
        if (aacp_tx_busy && aacp_tx_mode==2 &&
            (aacp_tx_mic_generation==aacp_amp.mic_generation ||
             (aacp_tx_off_cleanup && aacp_tx_off_generation==aacp_off_generation)) &&
            aacp_amp.phase==AACP_AMP_STOP_PENDING) aacp_tx_disconnect_confirm_pending=true;
        else if (aacp_amp.phase==AACP_AMP_STOP_SENT || aacp_off_stop_seen) {
            if (aacp_amp.phase==AACP_AMP_STOP_SENT || aacp_amp.phase==AACP_AMP_STOP_PENDING)
                aacp_amp.phase=AACP_AMP_IDLE;
            aacp_off_cancel(true);
        } /* unsolicited confirmation cannot erase a live START's evidence */
    } else if (control==0x101) {
        bool accepted=packet[12]!=0;
        if (accepted) {
            aacp_amp.connect_accepts++;
            if (aacp_tx_busy && aacp_tx_mode==2 && aacp_off_allowed())
                aacp_tx_off_accept_pending=true;
            else aacp_off_trigger();
        } else {
            aacp_amp.connect_rejects++;
            if (aacp_off_stop_seen) {
                if (!aacp_mic_wanted() &&
                    (aacp_amp.phase==AACP_AMP_STOP_PENDING || aacp_amp.phase==AACP_AMP_STOP_SENT))
                    aacp_amp.phase=AACP_AMP_IDLE;
                aacp_off_cancel(true);
            }
        }
        if (aacp_tx_busy && aacp_tx_mode==1 &&
            aacp_tx_mic_generation==aacp_amp.mic_generation &&
            aacp_amp.phase==AACP_AMP_START_PENDING) {
            aacp_tx_connect_response_pending=true;
            aacp_tx_connect_accepted=accepted;
        } else aacp_amp_apply_connect(accepted);
    } else aacp_amp.unknown_controls++;
    return true;
}
void aacp_amp_get_snapshot(aacp_amp_snapshot_t *snapshot) {
    uint32_t irq=save_and_disable_interrupts();
    *snapshot=aacp_amp;
    snapshot->last_wire_age_ms=aacp_wire_seen?
        (int64_t)(uint32_t)(btstack_run_loop_get_time_ms()-aacp_last_wire_ms):-1;
    restore_interrupts(irq);
}
void aacp_amp_report(void) {
    aacp_amp_snapshot_t s;
    aacp_amp_get_snapshot(&s);
    printf("\n@{\"amp\":{\"channel_generation\":%lu,\"mic_generation\":%lu,\"remote_hold\":%u,\"phase\":%u,\"ack_pending\":%u,"
           "\"wire_audio_sdus\":%lu,\"wire_audio_bytes\":%lu,\"wire_audio_aus\":%lu,\"wire_malformed_sdus\":%lu,"
           "\"wire_while_inactive_sdus\":%lu,\"wire_after_stop_sdus\":%lu,\"last_wire_age_ms\":%lld,"
           "\"remote_stop_requests\":%lu,\"disconnect_confirms\":%lu,\"connect_accepts\":%lu,\"connect_rejects\":%lu,"
           "\"unknown_controls\":%lu,\"malformed_controls\":%lu,\"acks_sent\":%lu,\"ack_send_failures\":%lu,\"off_cleanup_stops_sent\":%lu}}\n",
           (unsigned long)s.channel_generation,(unsigned long)s.mic_generation,s.remote_hold,(unsigned)s.phase,s.ack_pending,
           (unsigned long)s.wire_audio_sdus,(unsigned long)s.wire_audio_bytes,(unsigned long)s.wire_audio_aus,
           (unsigned long)s.wire_malformed_sdus,(unsigned long)s.wire_while_inactive_sdus,
           (unsigned long)s.wire_after_stop_sdus,(long long)s.last_wire_age_ms,
           (unsigned long)s.remote_stop_requests,(unsigned long)s.disconnect_confirms,
           (unsigned long)s.connect_accepts,(unsigned long)s.connect_rejects,
           (unsigned long)s.unknown_controls,(unsigned long)s.malformed_controls,
           (unsigned long)s.acks_sent,(unsigned long)s.ack_send_failures,(unsigned long)s.off_cleanup_stops_sent);
}

// --- type-0x58 audio SDU handling (port of librepods aacp_audio.rs) ---

// Predicate for 0x58 *audio* frames (subtype 0x0001).
static bool aacp_is_audio_sdu(const uint8_t *sdu, uint16_t size) {
    return size >= 8
        && sdu[0] == 0x04 && sdu[1] == 0
        && sdu[2] == 0x04 && sdu[3] == 0
        && little_endian_read_16(sdu, 4) == 0x0058
        && little_endian_read_16(sdu, 6) == 0x0001;
}

// Walk the sub-frames of one 0x58 audio SDU: 22-byte header, then
// N x [timestamp:u32 LE][au_len:u8][AU bytes]. Each AU goes to the AAC-ELD
// decoder; size statistics feed the 1 Hz report.
static void aacp_handle_audio_sdu(const uint8_t *sdu, uint16_t size) {
    uint32_t mic=aacp_amp.mic_generation, channel=aacp_amp.channel_generation;
    mic_stats.sdu_total++;
    mic_stats.sdu_interval++;
    if (size > mic_stats.sdu_max) mic_stats.sdu_max = size;

    uint16_t off = TYPE58_HEADER_LEN;
    while ((uint32_t) off + 5 <= size) {
        if (mic!=aacp_amp.mic_generation || channel!=aacp_amp.channel_generation ||
            !aacp_mic_running || !aacp_mic_wanted()) return;
        uint8_t au_len = sdu[off + 4];
        uint16_t start = off + 5;
        uint32_t end   = (uint32_t) start + au_len;
        if (end > size) {          // truncated trailer — count and stop
            mic_stats.demux_short++;
            break;
        }
        if (!au_len) { mic_stats.demux_short++; break; }
        mic_stats.last_sdu_ms = btstack_run_loop_get_time_ms();
        aacp_mic_restart_attempts=0;
        aacp_mic_dec_enqueue(&sdu[start], au_len);
        if (mic!=aacp_amp.mic_generation || channel!=aacp_amp.channel_generation) return;
        mic_stats.au_total++;
        mic_stats.au_interval++;
        mic_stats.au_bytes_interval += au_len;
        if (au_len < mic_stats.au_min) mic_stats.au_min = au_len;
        if (au_len > mic_stats.au_max) mic_stats.au_max = au_len;
        off = (uint16_t) end;
    }
}

/* Validate metadata before decode. Even discarded/short SDUs count on wire.
 * A malformed SDU contributes only its completely bounded AU prefix to wire
 * counts; none of that malformed SDU is submitted to the decoder. */
static void aacp_receive_audio(const uint8_t *sdu,uint16_t size) {
    aacp_amp.wire_audio_sdus++;
    aacp_amp.wire_audio_bytes+=size;
    aacp_last_wire_ms=btstack_run_loop_get_time_ms();
    aacp_wire_seen=true;
    bool active=aacp_mic_running && aacp_mic_wanted();
    if (!active) aacp_amp.wire_while_inactive_sdus++;
    if (aacp_after_stop) aacp_amp.wire_after_stop_sdus++;
    bool malformed=size<TYPE58_HEADER_LEN;
    uint32_t offset=TYPE58_HEADER_LEN;
    while (!malformed && offset<size) {
        if (size-offset<5u || !sdu[offset+4] || (uint32_t)sdu[offset+4]>size-offset-5u) {
            malformed=true;
            break;
        }
        offset+=5u+sdu[offset+4];
        aacp_amp.wire_audio_aus++;
    }
    if (malformed) {
        aacp_amp.wire_malformed_sdus++;
        if (active) mic_stats.demux_short++;
        return;
    }
    if (size>TYPE58_HEADER_LEN && aacp_off_stop_seen &&
        (uint32_t)(btstack_run_loop_get_time_ms()-aacp_off_stop_ms)>=250u) aacp_off_trigger();
    if (active) aacp_handle_audio_sdu(sdu,size);
}

// ------------------------------------------------------------------

static void aacp_packet_handler(uint8_t packet_type, uint16_t channel, uint8_t *packet, uint16_t size) {
    UNUSED(channel);
    switch (packet_type) {
        case HCI_EVENT_PACKET:
            switch (hci_event_packet_get_type(packet)) {
                case L2CAP_EVENT_CHANNEL_OPENED: {
                    uint8_t  status = l2cap_event_channel_opened_get_status(packet);
                    uint16_t cid    = l2cap_event_channel_opened_get_local_cid(packet);
                    if (cid!=aacp_cid) {
                        if (!status) l2cap_disconnect(cid);
                        return; /* stale completion cannot replace current session */
                    }
                    bd_addr_t opened_addr;
                    l2cap_event_channel_opened_get_address(packet,opened_addr);
                    if (!status && memcmp(opened_addr,aacp_addr,sizeof(bd_addr_t))) {
                        printf("[AACP] unrelated peer completion ignored\n");
                        l2cap_disconnect(cid);
                        return;
                    }
                    if (status != ERROR_CODE_SUCCESS) {
                        aacp_channel_invalidated();
                        aacp_reset_device_reports();
                        printf("[AACP] channel open FAILED: status 0x%02x\n", status);
                        aacp_cid       = 0;
                        aacp_connected = false;
                        aacp_got_control = false;
    for (unsigned i=0;i<65;i++) aacp_control_report[i]=-1;
                        aacp_schedule_retry();
                        return;
                    }
                    aacp_cid       = cid;
                    if (!aacp_enabled || !a2dp_source_media_allowed()) {
                        l2cap_disconnect(cid);
                        break;
                    }
                    aacp_channel_invalidated();
                    aacp_connected = true;
                    aacp_got_control = false;
                    aacp_conversation_paused = false;
                    aacp_reset_device_reports();
                    printf("[AACP] channel OPEN cid 0x%04x remote_mtu %u — starting handshake\n",
                           cid, l2cap_event_channel_opened_get_remote_mtu(packet));
                    aacp_queue_init_sequence();
                    break;
                }
                case L2CAP_EVENT_CAN_SEND_NOW:
                    if (!aacp_cid || l2cap_event_can_send_now_get_local_cid(packet)!=aacp_cid) break;
                    aacp_handle_can_send_now();
                    break;
                case L2CAP_EVENT_CHANNEL_CLOSED:
                    if (!aacp_cid || l2cap_event_channel_closed_get_local_cid(packet)!=aacp_cid) break;
                    aacp_channel_invalidated();
                    bool resume=aacp_route_resume_pending;
                    aacp_route_resume_pending=false;
                    aacp_reset_device_reports();
                    printf("[AACP] channel CLOSED\n");
                    aacp_dump_events();
                    aacp_cid       = 0;
                    aacp_connected = false;
                    aacp_got_control = false;
                    aacp_conversation_paused = false;
                    aacp_close_requested=false;
                    aacp_yield_release_pending=false;
                    aacp_release_sent=false;
                    btstack_run_loop_remove_timer(&aacp_close_timer);
    for (unsigned i=0;i<65;i++) aacp_control_report[i]=-1;
                    aacp_tx_head   = 0;
                    aacp_tx_count  = 0;
                    aacp_mic_teardown();
                    if (resume) aacp_route_resume();
                    break;
                default:
                    break;
            }
            break;

        case L2CAP_DATA_PACKET:
            if (channel!=aacp_cid || !aacp_connected) break;
            // Audio SDUs first (hot path once the mic runs — stats only, no logs).
            if (aacp_is_audio_sdu(packet, size)) {
                aacp_receive_audio(packet,size);
                break;
            }

            if (aacp_handle_amp_control(packet,size)) break;

            // Control packets: 04 00 04 00 data header + u16le opcode.
            // Not logged per packet — the AirPods send occasional multi-
            // hundred-byte info bursts that must not stall the run loop.
            if (size >= 6 && packet[0] == 0x04 && packet[1] == 0x00 &&
                packet[2] == 0x04 && packet[3] == 0x00) {
                aacp_record_control(packet, size);
                aacp_device_report(packet, size);
                if (usbpods_route_release_request(packet,size))
                    a2dp_source_route_yield("SetOwnershipToFalse request");
                if (size >= 13 && packet[4] == 0x0e && packet[5] == 0) {
                    bd_addr_t local, source;
                    gap_local_bd_addr(local);
                    reverse_bd_addr(packet + 6, source);
                    uint8_t nonzero=0;
                    for (unsigned i=0;i<sizeof(source);i++) nonzero|=source[i];
                    aacp_source_report=!nonzero?0:memcmp(local,source,sizeof(local))==0?1:2;
                    aacp_source_type=packet[12];
                    aacp_source_ms=btstack_run_loop_get_time_ms();
                    printf("[AACP] audio source=%s type=%u ms=%lu\n",
                           aacp_source_report==0?"none":aacp_source_report==1?"Pico":"other",
                           packet[12], (unsigned long)aacp_source_ms);
                    if (aacp_source_report==2 && (packet[12]==1 || packet[12]==2))
                        a2dp_source_route_foreign_active();
                    /* Type 32 can describe our mic-only route. Confirmation
                       ends a pending explicit return; it never clears a yield. */
                    else if (aacp_source_report==1)
                        a2dp_source_route_confirm_local();
                }
                if (size >= 11 && packet[4] == 9 && packet[5] == 0 && packet[6] == 6)
                    printf("[AACP] ownership=%u ms=%lu\n", packet[7],
                           (unsigned long)btstack_run_loop_get_time_ms());
                if (size >= 11 && packet[4]==9 && packet[5]==0 && packet[6]<65) {
                    if (packet[6]==6) {
                        if (packet[7]==1) a2dp_source_route_confirm_local();
                        bool our_release_ack=usbpods_route_release_ack(&aacp_release_sent,packet[7]);
                        if (packet[7]==0 && !our_release_ack && aacp_control_report[6]==1)
                            a2dp_source_route_yield("ownership released by AirPods");
                    }
                    aacp_control_report[packet[6]]=packet[7];
                    if (packet[6]==0x28 && packet[7]==1) aacp_conversation_paused=false;
                }
                if (!aacp_got_control) {
                    aacp_got_control = true;
                    printf("[AACP] control channel confirmed (first packet)\n");
                }
                // Also covers a delayed preference report, queue backpressure,
                // and restoration after reconnecting to the same headset.
                aacp_mic_sync();
            }
            break;

        default:
            break;
    }
}
