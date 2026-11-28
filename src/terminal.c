/* USBPods Terminal: bounded, versioned serial control channel. GPL-3.0-only. */
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <malloc.h>
#include "pico/stdlib.h"
#include "pico/cyw43_arch.h"
#include "hardware/watchdog.h"
#include "terminal.h"
#include "settings.h"
#include "console.h"
#include "version.h"
#include "btstack/btstack_avdtp_source.h"
#include "btstack/aacp_mic_dec.h"
#include "btstack/btstack_aacp.h"
#include "btstack/btstack_hci.h"
#include "tinyusb/uac.h"
static char input[96], pending[96];
static unsigned pos;
static bool receiving, overflow;
static volatile bool ready;
static unsigned reboot_at;
extern bool terminal_flash_check(void);
bool terminal_input(char c) {
    if (!receiving) { if(c!='!') return false; receiving=true; pos=0; overflow=false; return true; }
    if(c=='\r') return true;
    if(c=='\n') {
        if (!ready && !overflow) { input[pos]=0; memcpy(pending,input,pos+1); __compiler_memory_barrier(); ready=true; }
        receiving=false; return true;
    }
    if(pos < sizeof(input)-1) input[pos++]=c; else overflow=true;
    return true;
}
static void status(void) {
    aacp_amp_report();
    printf("\n@{\"host_handoff_api\":1}\n");
    printf("\n@{\"apple_extensions\":%u}\n", (unsigned)TERMINAL_APPLE_EXTENSIONS);
    printf("\n@{\"apple_device_id\":%u,\"aacp_available\":%u}\n",
           (unsigned)TERMINAL_APPLE_DEVICE_ID, (unsigned)TERMINAL_AACP_ENABLED);
    printf("\n@{\"aacp_session_enabled\":%u}\n", aacp_session_enabled());
    printf("\n@{\"mic_conversation_restore\":%d}\n", aacp_mic_conversation_restore());
    printf("\n@{\"route_policy\":{\"yielded\":%u,\"peer_paused\":%u,\"peer_quiet\":%u,\"peer_quiet_reason\":%u,\"manual_hold\":%u,\"peer_return_candidate\":%u,\"media_allowed\":%u,\"return_pending\":%u}}\n",
           a2dp_source_route_yielded(),a2dp_source_peer_paused(),a2dp_source_peer_quiet(),
           a2dp_source_peer_quiet_reason(),a2dp_user_dc_hold(),a2dp_source_peer_return_candidate(),
           a2dp_source_media_allowed(),a2dp_source_route_return_pending());
    printf("\n@{\"routing_source\":{\"source\":%d,\"type\":%d,\"age_ms\":%lu}}\n",
           aacp_source_report,aacp_source_type,(unsigned long)(aacp_source_report<0?0:btstack_run_loop_get_time_ms()-aacp_source_ms));
    printf("\n@{\"pods\":{\"left\":[%d,%d],\"right\":[%d,%d],\"case\":[%d,%d],\"primary_side\":%d,\"ears\":[%d,%d]}}\n",
           aacp_battery_report[0][0],aacp_battery_report[0][1],
           aacp_battery_report[1][0],aacp_battery_report[1][1],
           aacp_battery_report[2][0],aacp_battery_report[2][1],
           aacp_primary_side,aacp_ear_report[0],aacp_ear_report[1]);
    printf("\n@{\"routing_controls\":{\"automatic_connection\":%d,\"owns_connection\":%d,\"allow_auto_connect\":%d}}\n",
           aacp_control_report[0x20], aacp_control_report[0x06], aacp_control_report[0x36]);
    extern void audio_timing_report(void); audio_timing_report();
    a2dp_source_recovery_report();
    a2dp_source_transport_report();
    aacp_mic_dec_queue_report();
    extern uint32_t mic_backlog_ms,mic_stale_samples;
    printf("\n@{\"airpods\":{\"jitter\":%d,\"noise\":%d,\"mic_side\":%d,\"ear_detect\":%d,\"conversation\":%d,\"personal_volume\":%d,\"adaptive_strength\":%d,\"single_anc\":%d,\"swipe\":%d,\"press_speed\":%d,\"hold_speed\":%d},\"mic_backlog\":%lu,\"mic_stale_samples\":%lu,\"mic_backlog_max\":%lu}\n",
    aacp_control_report[11],aacp_control_report[13],aacp_control_report[1],aacp_control_report[10],aacp_control_report[40],aacp_control_report[38],aacp_control_report[46],aacp_control_report[27],aacp_control_report[37],aacp_control_report[23],aacp_control_report[24],(unsigned long)mic_backlog_ms,(unsigned long)mic_stale_samples,(unsigned long)aacp_mic_pcm_capacity_ms());
    user_settings_t *s=settings(); struct mallinfo m=mallinfo();
    extern char end[], __StackLimit[];
    uint32_t heap_region=(uint32_t)(__StackLimit-end);
    printf("\n@{\"memory\":{\"heap_region_bytes\":%lu,\"heap_used_bytes\":%u,\"heap_headroom_bytes\":%lu}}\n",
           (unsigned long)heap_region,(unsigned)m.uordblks,
           (unsigned long)(heap_region>(uint32_t)m.uordblks?heap_region-(uint32_t)m.uordblks:0));
    printf("\n@{\"api\":1,\"version\":\"%s-terminal-dev\",\"connected\":%u,\"playing\":%u,\"codec\":%u,\"kbps\":%lu,\"test_signal\":%u,\"mic_enabled\":%u,\"mic_ready\":%u,\"mic_active\":%u,\"aacp\":%u,\"usbset\":%u,\"slot\":%u,\"eld_rate\":%u,\"game_level\":%u,\"codec_dis\":%u,\"ldac_quality\":%u,\"lhdc_rate\":%u,\"btn_mode\":%u,\"dbg_mode\":%u,\"hfp_en\":%u,\"volume\":%u,\"heap_used\":%u,\"usb_gaps\":%lu,\"usb_gap_max\":%lu,\"flushes\":%lu,\"uptime_ms\":%lu}\n",
        USBPODS_VERSION_NAME,get_a2dp_connected_flag(),a2dp_source_is_playing(),get_cur_codec(),(unsigned long)a2dp_source_live_kbps(),a2dp_source_test_signal_active(),aacp_mic_enabled(),aacp_mic_dec_ready(),aacp_mic_active(),aacp_is_connected(),s->usbset,s->cur_slot,s->eld_rate,s->game_level,s->codec_dis,s->ldac_quality,s->lhdc_rate,s->btn_mode,s->dbg_mode,s->hfp_en,get_bt_volume(),(unsigned)m.uordblks,(unsigned long)usb_rx_gap_events,(unsigned long)usb_rx_max_gap_ms,(unsigned long)usbpods_flush_occurred_count,(unsigned long)to_ms_since_boot(get_absolute_time()));
}
static bool airpods_setting(const char *name,int v) {
    unsigned id=0;
    if(!strcmp(name,"jitter") && (v==30||v==60||v==90||v==150)) id=0x0b;
    else if(!strcmp(name,"noise") && v>=1 && v<=4) id=0x0d;
    else if(!strcmp(name,"mic_side") && v>=0 && v<=2) id=1;
    else if(!strcmp(name,"ear_detect") && v>=1 && v<=2) id=0x0a;
    else if(!strcmp(name,"conversation") && v>=1 && v<=2) id=0x28;
    else if(!strcmp(name,"personal_volume") && v>=1 && v<=2) id=0x26;
    else if(!strcmp(name,"adaptive_strength") && v>=0 && v<=100) id=0x2e;
    else if(!strcmp(name,"single_anc") && v>=1 && v<=2) id=0x1b;
    else if(!strcmp(name,"swipe") && v>=1 && v<=2) id=0x25;
    else if(!strcmp(name,"press_speed") && v>=0 && v<=2) id=0x17;
    else if(!strcmp(name,"hold_speed") && v>=0 && v<=2) id=0x18;
    // Documented AirPods preference; peer report, not queue ACK, verifies it.
    else if(!strcmp(name,"automatic_connection") && v>=1 && v<=2) id=0x20;
    // Explicit diagnostic request only; never repeatedly seize the route.
    else if(!strcmp(name,"routing_owner") && v>=0 && v<=1) id=0x06;
    return id && aacp_control(id,v);
}
static bool setting(const char *name, int v) {
    if (!strcmp(name,"aacp_session") && (v==0 || v==1)) {
        if (v && !TERMINAL_AACP_ENABLED) return false;
        aacp_set_session_enabled(v != 0);
        return true; // Diagnostic only: never write this switch to flash.
    }
    if (!strcmp(name,"test_signal") && (v==0 || v==1)) return a2dp_source_set_test_signal(v!=0);
    if (!strcmp(name,"mic_enabled") && (v==0 || v==1)) {
        aacp_mic_set_enabled(v != 0);
        return true; // A/B comparison switch; no flash write or USB restart.
    }
    user_settings_t *s=settings();
    if(!strcmp(name,"eld_rate") && v>=1 && v<=3) {s->eld_rate=v; a2dp_source_apply_eld_rate();}
    else if(!strcmp(name,"game_level") && v>=1 && v<=2) {s->game_level=v;}
    else if(!strcmp(name,"codec_dis") && v>=0 && v<=60 && !(v&3)) s->codec_dis=v;
    else if(!strcmp(name,"btn_mode") && v>=1 && v<=4) s->btn_mode=v;
    else if(!strcmp(name,"hfp_en") && v>=0 && v<=1) s->hfp_en=v;
    else if(!strcmp(name,"volume") && v>=0 && v<=127) return set_bt_volume_absolute((uint8_t)v);
    else if(!strcmp(name,"usbset") && v>=0 && v<=255) {s->usbset=v; set_usb_sw_gain_pct(s->usb_vol_p1?s->usb_vol_p1-1:100);}
    else if(!strcmp(name,"mic_backlog") && (v==32||v==64||v==128) && v<=aacp_mic_pcm_capacity_ms()) { extern uint32_t mic_backlog_ms; mic_backlog_ms=v; return true; }
    else if(!strcmp(name,"gaming") && v>=0 && v<=1) { extern void aap_set_game(bool on); aap_set_game(v); }
    else return airpods_setting(name,v);
    settings_mark_dirty(); return true;
}
/* Host grants are bound to the saved headset and checked under the same
 * Bluetooth lock as manual controls. They never override manual Disconnect. */
static bool host_route(const char *command) {
    const char *hex;
    bool returning, checking=false;
    if (!strncmp(command,"host_return ",12)) { returning=true; hex=command+12; }
    else if (!strncmp(command,"host_check ",11)) { returning=false; checking=true; hex=command+11; }
    else if (!strncmp(command,"host_yield ",11)) { returning=false; hex=command+11; }
    else return false;
    if (strlen(hex)!=29 || hex[12]!=' ') return false;
    const char *nonce=hex+13;
    for (unsigned i=0;i<16;i++)
        if (!((nonce[i]>='0' && nonce[i]<='9') || (nonce[i]>='a' && nonce[i]<='f'))) return false;
    uint8_t requested[6];
    for (unsigned i=0;i<6;i++) {
        unsigned byte=0;
        for (unsigned j=0;j<2;j++) {
            char ch=hex[2*i+j];
            unsigned digit;
            if (ch>='0' && ch<='9') digit=(unsigned)(ch-'0');
            else if (ch>='a' && ch<='f') digit=(unsigned)(ch-'a')+10;
            else if (ch>='A' && ch<='F') digit=(unsigned)(ch-'A')+10;
            else return false;
            byte=(byte<<4)|digit;
        }
        requested[i]=(uint8_t)byte;
    }
    const uint8_t *saved=(const uint8_t *)get_device_addr();
    bool nonzero=false, nonff=false;
    for (unsigned i=0;i<6;i++) { nonzero|=saved[i]!=0; nonff|=saved[i]!=0xff; }
    bool allowed=nonzero && nonff && !memcmp(saved,requested,6) && !radio_is_absent() &&
                 (!returning || !a2dp_user_dc_hold());
    if (allowed && checking) {
        printf("\n@{\"host_handoff_state\":{\"nonce\":\"%.16s\",\"peer\":\"%.12s\",\"connected\":%s,\"playing\":%s,\"manual_hold\":%s,\"media_allowed\":%s}}\n",
               nonce,hex,get_a2dp_connected_flag()?"true":"false",a2dp_source_is_playing()?"true":"false",
               a2dp_user_dc_hold()?"true":"false",a2dp_source_media_allowed()?"true":"false");
    }
    if (allowed && !checking) {
        if (returning) a2dp_source_connect_explicit();
        else a2dp_source_route_yield("coordinated Mac playback");
    }
    printf("\n@{\"host_handoff_ack\":{\"nonce\":\"%.16s\",\"operation\":\"%s\",\"accepted\":%s}}\n",
           nonce,checking?"check":returning?"return":"yield",allowed?"true":"false");
    return allowed;
}

void terminal_task(void) {
    if(reboot_at && (int32_t)(to_ms_since_boot(get_absolute_time())-reboot_at)>=0) {
        if(settings_flush()) watchdog_reboot(0,0,10);
        reboot_at=0; return;
    }
    if(!ready) return;
    char cmd[96]; memcpy(cmd,pending,sizeof(cmd)); __compiler_memory_barrier(); ready=false;
    bool ok=true;
    if(!radio_is_absent()) async_context_acquire_lock_blocking(cyw43_arch_async_context());
    if(!strcmp(cmd,"status")) status();
    else if(!strncmp(cmd,"host_",5)) ok=host_route(cmd);
    else if(!strcmp(cmd,"flash_check")) ok=terminal_flash_check();
    else if(!strcmp(cmd,"output_capture_arm")) ok=a2dp_source_output_capture_arm();
    else if(!strcmp(cmd,"output_capture_status")) a2dp_source_output_capture_status();
    else if(!strcmp(cmd,"output_capture_release")) a2dp_source_output_capture_release();
    else if(!strncmp(cmd,"output_capture_read ",20)) {
        unsigned offset,bytes;char extra;
        ok=sscanf(cmd+20,"%u %u %c",&offset,&bytes,&extra)==2 && a2dp_source_output_capture_read(offset,bytes);
    }
    else if(!strcmp(cmd,"test_route_yield")) {
        ok=aacp_is_connected();
        if (ok) {
            printf("[test] injecting routing-yield policy; no pairing or peer preference changes\n");
            a2dp_source_route_yield("diagnostic injection");
        }
    }
    else if(!strcmp(cmd,"mic_restart")) ok=aacp_mic_restart();
    else if(!strcmp(cmd,"repair_current")) {
        const uint8_t *addr = (const uint8_t *)get_device_addr();
        bool valid = false;
        for (unsigned i=0; i<6; i++) if (addr[i] != 0 && addr[i] != 0xff) valid = true;
        if (get_a2dp_connected_flag() || !valid) ok=false;
        else {
            // Re-pair this saved headset only; never auto-select nearby devices.
            gap_drop_link_key_for_bd_addr((uint8_t *)addr);
            a2dp_source_connect_explicit();
        }
    }
    else if(!strcmp(cmd,"reboot")) reboot_at=to_ms_since_boot(get_absolute_time())+300;
    else if(!strncmp(cmd,"key ",4) && strlen(cmd)==5 && strchr("cdp12hHRVKCEUXTFYwbqezuk5678D,./[]",cmd[4])) console_key(cmd[4]);
    else if(!strncmp(cmd,"set ",4)) {
        char name[32],extra; int v;
        ok=sscanf(cmd+4,"%31s %d %c",name,&v,&extra)==2 && setting(name,v);
    } else ok=false;
    printf("\n@{\"ack\":%s}\n",ok?"true":"false");
    if(!radio_is_absent()) async_context_release_lock(cyw43_arch_async_context());
}
