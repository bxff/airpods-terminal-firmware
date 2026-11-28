"""Native harness for the complete production AACP translation unit.

Only SDK transport/timer/decoder/platform services are mocked. The actual public
header and every state, parser, queue and callback body come from the source.
"""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

ROOT=Path(__file__).resolve().parents[1]
PRE=r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <stdarg.h>
#define UNUSED(x) (void)(x)
#define TERMINAL_AACP_ENABLED 1
#define ERROR_CODE_SUCCESS 0
#define HCI_EVENT_PACKET 1
#define L2CAP_DATA_PACKET 2
#define L2CAP_EVENT_CHANNEL_OPENED 3
#define L2CAP_EVENT_CAN_SEND_NOW 4
#define L2CAP_EVENT_CHANNEL_CLOSED 5
typedef uint8_t bd_addr_t[6];
typedef struct timer {void(*handler)(struct timer*);bool armed;uint32_t due;} btstack_timer_source_t;
typedef struct callback {void(*callback)(void*);void*context;} btstack_context_callback_registration_t;
static uint32_t clock_ms;
static bool route_allowed=true,prepare_allowed=true,irq_masked,synchronous;
static unsigned transitions,canceled,resets,decoder_calls,decoder_bytes,starts_sent,stops_sent,acks_sent,controls_sent;
static unsigned send_calls,send_status,send_depth,max_send_depth;
static unsigned request_calls,disconnect_calls,report_calls;
static uint8_t sent[256][32];static uint16_t sent_len[256],sent_cid[256];static unsigned sent_count;
static char report_buffer[32768];static size_t report_used;
static void(*send_hook)(void),(*decoder_report_hook)(void),(*pcm_reset_hook)(void);
static btstack_context_callback_registration_t *deferred_callback;
static void aacp_handle_can_send_now(void);
static int fixture_printf(const char *format,...) {
 assert(!irq_masked);va_list args;va_start(args,format);
 int n=vsnprintf(report_buffer+report_used,sizeof(report_buffer)-report_used,format,args);va_end(args);
 assert(n>=0 && (size_t)n<sizeof(report_buffer)-report_used);report_used+=(size_t)n;return n;
}
#define printf fixture_printf
static uint32_t save_and_disable_interrupts(void){bool old=irq_masked;irq_masked=true;return old;}
static void restore_interrupts(uint32_t old){assert(irq_masked);irq_masked=old!=0;}
static uint32_t btstack_run_loop_get_time_ms(void){return clock_ms;}
static void btstack_run_loop_remove_timer(btstack_timer_source_t*t){t->armed=false;}
static void btstack_run_loop_set_timer(btstack_timer_source_t*t,unsigned ms){t->due=clock_ms+ms;}
static void btstack_run_loop_set_timer_handler(btstack_timer_source_t*t,void(*f)(btstack_timer_source_t*)){t->handler=f;}
static void btstack_run_loop_add_timer(btstack_timer_source_t*t){t->armed=true;}
static void btstack_run_loop_execute_on_main_thread(btstack_context_callback_registration_t*c){assert(!deferred_callback || deferred_callback==c);deferred_callback=c;}
static void l2cap_request_can_send_now_event(uint16_t cid){assert(cid);request_calls++;if(synchronous)aacp_handle_can_send_now();}
static uint8_t l2cap_send(uint16_t cid,uint8_t*data,uint16_t len){
 assert(cid && len<=32);send_calls++;send_depth++;if(send_depth>max_send_depth)max_send_depth=send_depth;
 uint8_t result=(uint8_t)send_status;
 if(!result){assert(sent_count<256);memcpy(sent[sent_count],data,len);sent_len[sent_count]=len;sent_cid[sent_count++]=cid;
  if(len==19)starts_sent++;else if(len==12 && data[10]==3)stops_sent++;
  else if(len==12 && data[10]==4)acks_sent++;else controls_sent++;}
 if(send_hook){void(*hook)(void)=send_hook;send_hook=NULL;hook();}
 send_depth--;return result;
}
static uint8_t l2cap_create_channel(void(*handler)(uint8_t,uint16_t,uint8_t*,uint16_t),
 const uint8_t*peer,uint16_t psm,uint16_t mtu,uint16_t*cid){(void)handler;(void)peer;(void)psm;(void)mtu;*cid=9;return 0;}
static void l2cap_disconnect(uint16_t cid){assert(cid);disconnect_calls++;}
static unsigned l2cap_max_mtu(void){return 1691;}
#define btstack_min(a,b) ((a)<(b)?(a):(b))
static const char*bd_addr_to_str(const uint8_t*addr){(void)addr;return "redacted";}
static uint16_t little_endian_read_16(const uint8_t*p,unsigned pos){return (uint16_t)(p[pos]|((unsigned)p[pos+1]<<8));}
static uint8_t hci_event_packet_get_type(const uint8_t*p){return p[0];}
static uint8_t l2cap_event_channel_opened_get_status(const uint8_t*p){return p[1];}
static uint16_t l2cap_event_channel_opened_get_local_cid(const uint8_t*p){return little_endian_read_16(p,2);}
static void l2cap_event_channel_opened_get_address(const uint8_t*p,uint8_t*addr){memcpy(addr,p+4,6);}
static unsigned l2cap_event_channel_opened_get_remote_mtu(const uint8_t*p){(void)p;return 1024;}
static uint16_t l2cap_event_can_send_now_get_local_cid(const uint8_t*p){return little_endian_read_16(p,2);}
static uint16_t l2cap_event_channel_closed_get_local_cid(const uint8_t*p){return little_endian_read_16(p,2);}
static void gap_local_bd_addr(uint8_t*addr){for(unsigned i=0;i<6;i++)addr[i]=(uint8_t)(i+1);}
static void reverse_bd_addr(const uint8_t*p,uint8_t*addr){for(unsigned i=0;i<6;i++)addr[i]=p[5-i];}
static bool a2dp_source_media_allowed(void){return route_allowed;}
static bool a2dp_source_mic_prepare(void){return prepare_allowed;}
static void a2dp_source_mic_cancel_prepare(void){canceled++;}
static void a2dp_source_on_mic_transition(void){transitions++;}
static bool get_a2dp_connected_flag(void){return true;}
static const uint8_t*a2dp_source_peer_addr(void){static const uint8_t peer[6]={1,2,3,4,5,6};return peer;}
static void a2dp_source_route_yield(const char*why){(void)why;assert(false);}
static void a2dp_source_route_foreign_active(void){assert(false);}
static void a2dp_source_route_confirm_local(void){}
static bool aacp_mic_dec_ready(void){return true;}
static void aacp_mic_dec_reset_stats(void){}
static void aacp_mic_pcm_reset(void){resets++;if(pcm_reset_hook){void(*hook)(void)=pcm_reset_hook;pcm_reset_hook=NULL;hook();}}
static void aacp_mic_dec_enqueue(const uint8_t*p,uint16_t len){(void)p;decoder_calls++;decoder_bytes+=len;}
static void aacp_mic_dec_report(void){report_calls++;if(decoder_report_hook){void(*hook)(void)=decoder_report_hook;decoder_report_hook=NULL;hook();}}
'''

HELPERS=r'''
static const uint8_t fixture_peer[6]={1,2,3,4,5,6};
static void fixture_drain(void){
 for(unsigned n=0;n<1000;n++){
  if(deferred_callback){btstack_context_callback_registration_t*c=deferred_callback;deferred_callback=NULL;c->callback(c->context);}
  else if(aacp_amp.ack_pending || aacp_off_pending || aacp_tx_count)aacp_handle_can_send_now();
  else return;
 }
 assert(false); /* catches an unbounded refill/retry loop */
}
void fixture_event(uint8_t event,uint16_t cid){uint8_t p[10]={0};p[0]=event;p[2]=(uint8_t)cid;p[3]=(uint8_t)(cid>>8);memcpy(p+4,fixture_peer,6);aacp_packet_handler(HCI_EVENT_PACKET,0,p,sizeof(p));}
static void fixture_control(const uint8_t*payload,uint16_t len){
 uint8_t p[64]={4,0,4,0,0x58,0,0,0,0,0};assert(len<=54);p[8]=(uint8_t)len;p[9]=(uint8_t)(len>>8);memcpy(p+10,payload,len);
 aacp_packet_handler(L2CAP_DATA_PACKET,aacp_cid,p,(uint16_t)(len+10));
}
void fixture_remote_stop(void){static const uint8_t p[]={3,1};fixture_control(p,sizeof(p));}
static void fixture_reset(void){
 deferred_callback=NULL;send_hook=decoder_report_hook=pcm_reset_hook=NULL;
 clock_ms=0;route_allowed=prepare_allowed=true;irq_masked=synchronous=false;
 transitions=canceled=resets=decoder_calls=decoder_bytes=starts_sent=stops_sent=acks_sent=controls_sent=0;
 send_calls=send_status=send_depth=max_send_depth=request_calls=disconnect_calls=report_calls=sent_count=0;
 report_used=0;report_buffer[0]=0;
 aacp_init();aacp_cid=1;aacp_connected=aacp_got_control=true;aacp_enabled=true;
 memcpy(aacp_addr,fixture_peer,6);aacp_mic_allowed=true;aacp_mic_want=false;
 aacp_mic_sync_busy=aacp_mic_sync_deferred=false;aacp_mic_restart_pending=false;
 aacp_mic_restart_attempts=0;aacp_close_requested=aacp_close_stop_needed=aacp_close_restore_queued=false;
 aacp_route_resume_pending=aacp_conversation_paused=false;aacp_conversation_restore=-1;
 aacp_tx_mode=0;aacp_tx_connect_response_pending=aacp_tx_disconnect_confirm_pending=false;
 memset(&aacp_mic_stats_timer,0,sizeof(aacp_mic_stats_timer));
 memset(&aacp_mic_restart_timer,0,sizeof(aacp_mic_restart_timer));
 memset(&aacp_close_timer,0,sizeof(aacp_close_timer));
}
'''

def fixture(main):
    header=(ROOT/'src/btstack/btstack_aacp.h').read_text().replace('#include "btstack.h"','')
    source=(ROOT/'src/btstack/btstack_aacp.c').read_text()
    source=re.sub(r'^#include[^\n]*\n','',source,flags=re.M)
    return PRE+header+'\n#include "route_policy.h"\n'+source+HELPERS+main

def run(code,name='amp-control'):
    env={k.upper():v for k,v in os.environ.items()} if os.name=='nt' else os.environ.copy()
    if os.name=='nt':
        dev=Path('C:/Program Files/Microsoft Visual Studio/2022/Community/Common7/Tools/VsDevCmd.bat')
        result=subprocess.check_output('cmd /d /s /c "'+f'call "{dev}" -arch=x64 -host_arch=x64 >nul && set'+'"',text=True)
        env.update((l.split('=',1)[0].upper(),l.split('=',1)[1]) for l in result.splitlines() if '=' in l and not l.startswith('='))
    with tempfile.TemporaryDirectory(prefix=name+'-',dir=ROOT.parent) as folder:
        folder=Path(folder);test=folder/'test.c';test.write_text(code);binary=folder/('test.exe' if os.name=='nt' else 'test')
        command=[shutil.which('cl',path=env['PATH']),'/nologo','/W4','/WX','/std:c11',str(test),'/I'+str(ROOT/'src/btstack'),'/Fo'+str(folder/'test.obj'),'/Fe'+str(binary)] if os.name=='nt' else ['cc','-std=c11','-Wall','-Wextra','-Werror',str(test),'-I',str(ROOT/'src/btstack'),'-o',str(binary)]
        subprocess.run(command,cwd=folder,env=env,check=True)
        result=subprocess.run([str(binary)],text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        print(result.stdout,end='')
        if result.stderr:print(result.stderr,end='')
        result.check_returncode()
        return result.stdout
