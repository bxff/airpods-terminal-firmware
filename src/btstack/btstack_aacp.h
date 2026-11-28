// SPDX-License-Identifier: GPL-3.0-only
// Copyright (C) 2026 han-um
// Derived from librepods (https://github.com/librepods-org/librepods), GPL-3.0.
//
// AACP (Apple Accessory Protocol) channel for the AirPods hi-res mic:
// establishes L2CAP PSM 0x1001, runs the init handshake, START/STOPs the
// mic stream, and demuxes type-0x58 audio SDUs into AAC-ELD access units.
//
// Ported from librepods (linux-rust branch) aacp.rs / aacp_audio.rs.
//

#ifndef BTSTACK_AACP_H
#define BTSTACK_AACP_H

#include <stdint.h>
#include <stdbool.h>
#include "btstack.h"

// One-time setup. Call once from btstack_main() after l2cap_init().
void aacp_init(void);

// Initiate the AACP L2CAP connection (PSM 0x1001) to the given AirPods address.
// Call once the A2DP signaling connection to the same device is established.
// A short settle delay is applied internally before the outgoing connect.
void aacp_connect(bd_addr_t addr);

// Tear down the AACP channel if open.
void aacp_disconnect(void);

// True once the channel is open (handshake may still be in flight).
bool aacp_is_connected(void);

// Diagnostic session switch; not persisted. Re-enable, then reconnect A2DP.
void aacp_set_session_enabled(bool enabled);
bool aacp_session_enabled(void);

/* AMP telemetry is metadata only, cumulative modulo 2^32 since aacp_init.
 * The local mic_active flag is not proof of remote AMP acceptance or silence. */
typedef enum {
    AACP_AMP_IDLE, AACP_AMP_START_PENDING, AACP_AMP_START_SENT,
    AACP_AMP_ACTIVE, AACP_AMP_STOP_PENDING, AACP_AMP_STOP_SENT
} aacp_amp_phase_t;
typedef struct {
    uint32_t channel_generation, mic_generation;
    bool remote_hold, ack_pending;
    aacp_amp_phase_t phase;
    uint32_t wire_audio_sdus, wire_audio_bytes, wire_audio_aus, wire_malformed_sdus;
    uint32_t wire_while_inactive_sdus, wire_after_stop_sdus;
    int64_t last_wire_age_ms;
    uint32_t remote_stop_requests, disconnect_confirms, connect_accepts, connect_rejects;
    uint32_t unknown_controls, malformed_controls, acks_sent, ack_send_failures;
    uint32_t off_cleanup_stops_sent;
} aacp_amp_snapshot_t;
void aacp_amp_get_snapshot(aacp_amp_snapshot_t *snapshot);
void aacp_amp_report(void);

// --- Hi-res mic stream ---

// Send the mic START / STOP byte sequences. If the channel is not open yet,
// START is remembered and fired once it is. START also arms the per-second
// RX statistics report; STOP stops it.
void aacp_mic_start(void);
void aacp_mic_stop(void);
bool aacp_mic_restart(void); // same bounded STOP/START recovery used by stall watchdog
void aacp_mic_playback_restored(void); // resume staged recovery after AVDTP START

// True between aacp_mic_start() and aacp_mic_stop()/channel close.
bool aacp_mic_active(void);
bool aacp_mic_wanted(void); /* USB demand permitted by dashboard and routing policy */
// Session-only gate. OFF stops AirPods capture; ON honors retained USB demand.
bool aacp_mic_enabled(void);
void aacp_mic_set_enabled(bool enabled);
void aacp_route_quiesce(bool release_ownership);
void aacp_route_resume(void);

bool aacp_control(uint8_t id, uint8_t value);
/* Requeue this session's latest explicit jitter, or the supplied fallback.
 * Automatic fallback is not recorded as an explicit request. True means
 * accepted on the same current control channel, not a remote acknowledgement. */
bool aacp_reassert_jitter(uint8_t default_ms);
int aacp_mic_conversation_restore(void); // -1 none, 1 enabled, 2 disabled after capture
extern int aacp_control_report[65];
// Raw headset reports: battery order left/right/case; -1 means unreported.
// Ear states are primary/secondary, not fixed left/right (0 ear, 1 out, 2 case).
extern int aacp_battery_report[3][2]; // level, status (1 charging, 2 discharging, 4 disconnected)
extern int aacp_ear_report[2];
extern int aacp_primary_side; // 0 left, 1 right, -1 unknown
extern int aacp_source_report, aacp_source_type; // -1 unknown; source 0 none, 1 Pico, 2 other
extern uint32_t aacp_source_ms;

#endif // BTSTACK_AACP_H
