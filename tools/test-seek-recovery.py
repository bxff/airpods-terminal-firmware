"""Actual AACP unit plus complete ELD recovery gate and single-splice timer.
No hardware. Exercises request order, source ownership and full-repair fallback.
"""
from amp_fixture import ROOT, fixture, run

source = (ROOT / 'src/btstack/btstack_avdtp_source.c').read_text()
start = source.index('/* Automatic controls are queue acceptance')
end = source.index('static void avdtp_audio_timeout_handler_inner', start)
helpers = source[start:end]
start = source.index('    /* Post-quiet recovery:')
end = source.index('    uint32_t now = btstack_run_loop_get_time_ms();', start)
recovery = '\nstatic void actual_recovery_tick(void) {\n' + source[start:end] + '\n}\n'

rig = r'''
enum { SRC_REC_SPLICE=1, SRC_REC_FLUSH=2, SRC_REC_JAM=4, SRC_REC_DROP=8, SRC_REC_RETRY=16 };
static uint32_t src_live_splices,src_rec_reasons,src_sync_splice_seen,src_auto_nudges;
static uint32_t src_sync_reassert_ms,src_auto_kick_ms,src_clean_splice_ms,src_started_ms,src_splice_last_ms;
static uint32_t src_profile_generation,src_rec_t0,src_rec_txmark,src_tx_pkts,src_rec_last_reasons,src_auto_kicks;
static uint32_t src_manflush_ms;
static uint8_t src_rec_state,src_rec_escal;
static int cur_codec,src_freeacl_latch;
static bool src_auto_kick_pending,src_auto_kick_enable,is_streaming,game;
static uint8_t game_target;
static struct { uint16_t avdtp_cid; } media_tracker;
typedef struct { uint16_t l2cap_media_cid; } fixture_endpoint_t;
static fixture_endpoint_t endpoint;
static struct { fixture_endpoint_t *local_stream_endpoint; } sc;
static unsigned full_repairs;
bool aap_get_game(void){return game;}
uint8_t aap_game_jitter(void){return game_target;}
uint32_t aap_last_lock_ms(void){return 0;}
static void a2dp_source_apply_eld_rate(void){full_repairs++;}
'''
cases = r'''
static void prepare(void){
 fixture_reset();game=false;game_target=60;clock_ms=14000;
 src_live_splices=2;src_rec_reasons=SRC_REC_SPLICE;src_splice_last_ms=10000;src_started_ms=1000;
 src_sync_splice_seen=src_sync_reassert_ms=src_auto_nudges=src_auto_kick_ms=src_clean_splice_ms=0;
 src_rec_t0=src_rec_txmark=src_tx_pkts=src_rec_last_reasons=src_auto_kicks=src_manflush_ms=0;
 src_auto_kick_pending=src_auto_kick_enable=is_streaming=true;
 src_rec_state=src_rec_escal=0;cur_codec=4;src_freeacl_latch=3;full_repairs=0;
 src_profile_generation=7;media_tracker.avdtp_cid=42;endpoint.l2cap_media_cid=55;sc.local_stream_endpoint=&endpoint;
}
static void tick_at(uint32_t now){clock_ms=now;actual_recovery_tick();}
static void newer_preference(void){assert(aacp_control(11,30));}
static void failed_newer_preference(void){
 while(aacp_tx_count<AACP_TX_QUEUE_LEN)assert(aacp_control_raw(1,1));
 assert(!aacp_control(11,30));
}
static void add_radio_damage(void){src_rec_reasons|=SRC_REC_FLUSH;src_splice_last_ms=clock_ms;}
static void another_seek(void){src_live_splices++;src_splice_last_ms=clock_ms;}
static void replace_channel(void){fixture_event(L2CAP_EVENT_CHANNEL_CLOSED,1);}
static unsigned invalidation;
static bool fresh_source_is_clean;
static void invalidate_source(void){
 switch(invalidation){
 case 0:src_profile_generation++;break;
 case 1:media_tracker.avdtp_cid++;break;
 case 2:endpoint.l2cap_media_cid++;break;
 case 3:src_started_ms++;break;
 case 4:route_allowed=false;break;
 case 5:is_streaming=false;break;
 case 6:cur_codec=2;break;
 default:assert(false);
 }
 // A newer source/session may already have its own real damage pending.
 src_rec_reasons=fresh_source_is_clean?0:SRC_REC_FLUSH;
 src_auto_kick_pending=!fresh_source_is_clean;
}
static void check_target(bool gaming,uint8_t target,uint8_t expected){
 prepare();game=gaming;game_target=target;actual_recovery_tick();fixture_drain();
 assert(controls_sent==1&&sent[0][6]==11&&sent[0][7]==expected);
 assert(!full_repairs&&!src_auto_kick_pending&&!src_rec_reasons&&src_auto_nudges==1);
 assert(src_sync_splice_seen==2&&src_sync_reassert_ms==14000&&!src_auto_kick_ms&&src_clean_splice_ms==14000);
 tick_at(21000);assert(controls_sent==1); // actual independent single-splice timer cannot duplicate
}
int main(void){
 (void)fixture_control;
 check_target(false,60,150);check_target(false,90,150);check_target(true,60,60);check_target(true,90,90);
 // Automatic defaults remain defaults when mode changes on this same channel.
 prepare();actual_recovery_tick();fixture_drain();assert(aacp_requested_jitter==-1&&sent[0][7]==150);
 game=true;src_live_splices++;src_rec_reasons=SRC_REC_SPLICE;src_auto_kick_pending=true;src_splice_last_ms=24000;
 tick_at(28000);fixture_drain();assert(sent[1][7]==60&&aacp_requested_jitter==-1&&src_auto_nudges==2);
 // Accepted explicit preferences override either fallback and reassert doesn't alter them.
 prepare();assert(aacp_control(11,30));fixture_drain();actual_recovery_tick();fixture_drain();
 assert(sent[1][7]==30&&aacp_requested_jitter==30);
 // A reentrant newer successful explicit enqueue wins over its still-returning caller.
 prepare();synchronous=true;send_hook=newer_preference;assert(aacp_control(11,90));fixture_drain();
 assert(aacp_requested_jitter==30&&sent[sent_count-1][7]==30);
 actual_recovery_tick();fixture_drain();assert(sent[sent_count-1][7]==30);
 // A failed newer request is not a preference and cannot erase the accepted older one.
 prepare();synchronous=true;send_hook=failed_newer_preference;assert(aacp_control(11,90));fixture_drain();
 assert(aacp_requested_jitter==90);
 // Queue rejection without callbacks never changes the previous explicit target.
 prepare();assert(aacp_control(11,90));fixture_drain();
 while(aacp_tx_count<AACP_TX_QUEUE_LEN)assert(aacp_control_raw(1,1));
 assert(!aacp_control(11,30)&&aacp_requested_jitter==90);
 // Channel invalidation resets explicit preference even without a report-reset call.
 prepare();assert(aacp_control(11,30));fixture_drain();aacp_channel_invalidated();assert(aacp_requested_jitter==-1);
 aacp_cid=2;aacp_connected=aacp_got_control=true;actual_recovery_tick();fixture_drain();assert(sent[sent_count-1][7]==150);
 // Every mixed or real-loss reason follows the actual old full-repair branch.
 for(unsigned reason=0;reason<32;reason++){
  if (reason == SRC_REC_SPLICE) continue;
  prepare();
  src_rec_reasons=reason;
  actual_recovery_tick();
  assert(!controls_sent&&!src_auto_nudges&&full_repairs==1&&src_auto_kicks==1&&src_rec_state==3);
  assert(src_rec_last_reasons==reason);
 }
 // Ordinary AACP absence/busy/full queue on an unchanged source preserves full repair.
 for(unsigned failure=0;failure<4;failure++){
  prepare();if(failure==0)aacp_got_control=false;
  if(failure==1)aacp_connected=false;
  if(failure==2)aacp_close_requested=true;
  if(failure==3)while(aacp_tx_count<AACP_TX_QUEUE_LEN)assert(aacp_control_raw(1,1));
  actual_recovery_tick();assert(full_repairs==1&&!src_auto_nudges&&src_rec_state==3);
 }
 // AACP replacement alone is an ordinary failed control on this same source.
 prepare();synchronous=true;send_hook=replace_channel;actual_recovery_tick();
 assert(full_repairs==1&&!src_auto_nudges&&aacp_requested_jitter==-1);
 // Source replacement/ownership changes must not publish old request state or repair the new session.
 fresh_source_is_clean=false;
 for(invalidation=0;invalidation<7;invalidation++){
  prepare();synchronous=true;send_hook=invalidate_source;actual_recovery_tick();
  assert(!full_repairs&&!src_auto_nudges&&!src_sync_splice_seen&&!src_sync_reassert_ms&&!src_auto_kick_ms&&!src_clean_splice_ms);
  assert(src_auto_kick_pending&&src_rec_reasons==SRC_REC_FLUSH);
 }
 // Even a clean replacement source cannot fall through into the old single-splice timer.
 fresh_source_is_clean=true;invalidation=0;prepare();src_splice_last_ms=8000;
 synchronous=true;send_hook=invalidate_source;tick_at(16000);
 assert(controls_sent==1&&!src_auto_nudges&&!src_sync_splice_seen&&!src_sync_reassert_ms&&!full_repairs);
 fresh_source_is_clean=false;
 // Fresh RF damage inside enqueue remains pending, with its original full-kick cooldown.
 prepare();synchronous=true;send_hook=add_radio_damage;actual_recovery_tick();
 assert(src_auto_kick_pending&&src_rec_reasons==SRC_REC_FLUSH&&src_auto_nudges==1&&!full_repairs&&!src_auto_kick_ms);
 tick_at(17000);assert(!full_repairs);tick_at(17001);assert(full_repairs==1&&src_rec_last_reasons==SRC_REC_FLUSH);
 // Fresh splice stays pending and isn't consumed by the older accepted control.
 prepare();synchronous=true;send_hook=another_seek;actual_recovery_tick();
 assert(src_auto_kick_pending&&src_rec_reasons==SRC_REC_SPLICE&&src_sync_splice_seen==2&&src_live_splices==3);
 assert(src_auto_nudges==1&&!src_auto_kick_ms&&src_clean_splice_ms==14000);
 // Startup, quiet, cooldown, streaming, codec, enable and ownership gates all retain pending work.
 for(unsigned gate=0;gate<7;gate++){
  prepare();if(gate==0)src_started_ms=10000;if(gate==1)src_splice_last_ms=11000;
  if (gate == 2) src_auto_kick_ms=2000;
  if (gate == 3) is_streaming=false;
  if (gate == 4) cur_codec=2;
  if (gate == 5) src_auto_kick_enable=false;
  if (gate == 6) route_allowed=false;
  actual_recovery_tick();assert(!controls_sent&&!full_repairs&&!src_auto_nudges&&src_auto_kick_pending);
 }
 // A genuine single splice uses the complete independent timer and is counted exactly once.
 prepare();src_live_splices=1;src_auto_kick_pending=false;src_rec_reasons=0;src_splice_last_ms=10000;
 tick_at(16000);fixture_drain();assert(controls_sent==1&&src_auto_nudges==1&&src_sync_splice_seen==1&&!full_repairs);
 tick_at(32000);assert(controls_sent==1&&src_auto_nudges==1);
 // Single-splice failure is retried only at its old bounded cadence, and never counted.
 prepare();src_live_splices=1;src_auto_kick_pending=false;src_rec_reasons=0;aacp_got_control=false;
 tick_at(16000);assert(!controls_sent&&!src_auto_nudges&&src_sync_reassert_ms==16000);
 aacp_got_control=true;tick_at(31000);assert(!controls_sent);tick_at(31001);fixture_drain();assert(controls_sent==1&&src_auto_nudges==1);
 // Source invalidation from that independent timer likewise publishes nothing stale.
 for(invalidation=0;invalidation<7;invalidation++){
  prepare();src_live_splices=1;src_auto_kick_pending=false;src_rec_reasons=0;synchronous=true;send_hook=invalidate_source;
  tick_at(16000);assert(!full_repairs&&!src_auto_nudges&&!src_sync_splice_seen&&!src_sync_reassert_ms);
 }
 // Original health confirmation and escalating retry/backoff are exercised unchanged.
 prepare();src_rec_state=3;src_rec_t0=10000;src_rec_reasons=SRC_REC_FLUSH;src_auto_kick_pending=false;src_tx_pkts=10;
 actual_recovery_tick();assert(src_rec_state==0&&!src_rec_reasons&&!src_rec_escal&&!full_repairs);
 prepare();src_rec_state=3;src_rec_t0=10000;src_rec_reasons=SRC_REC_FLUSH;src_auto_kick_pending=false;src_freeacl_latch=0;
 tick_at(25001);assert(src_rec_state==0&&src_rec_escal==1&&src_auto_kick_pending&&(src_rec_reasons&SRC_REC_RETRY));
 tick_at(30000);assert(!full_repairs);tick_at(30001);assert(full_repairs==1);

 // Later real damage must ignore a preceding clean-control cooldown.
 for(unsigned real_reason=2;real_reason<32;real_reason++){
  prepare();actual_recovery_tick();fixture_drain();
  assert(src_auto_nudges==1&&!src_auto_kick_ms&&src_clean_splice_ms==14000);
  src_rec_reasons=real_reason;src_auto_kick_pending=true;src_splice_last_ms=14001;
  tick_at(17001);assert(!full_repairs); // exactly3s quiet is still guarded
  tick_at(17002);assert(full_repairs==1&&src_rec_last_reasons==real_reason&&src_auto_kick_ms==17002);
 }
 // Separate clean-control clock preserves its existing12-second action pacing.
 prepare();actual_recovery_tick();fixture_drain();
 src_live_splices++;src_rec_reasons=SRC_REC_SPLICE;src_auto_kick_pending=true;src_splice_last_ms=15000;
 tick_at(18001);assert(src_auto_nudges==1&&!full_repairs&&src_auto_kick_pending);
 tick_at(26000);assert(src_auto_nudges==1&&!full_repairs);
 tick_at(26001);fixture_drain();assert(src_auto_nudges==2&&!full_repairs&&!src_auto_kick_ms&&src_clean_splice_ms==26001);
 // Failed/fallback or stale control never starts a clean-control cooldown.
 prepare();aacp_got_control=false;actual_recovery_tick();assert(full_repairs==1&&!src_clean_splice_ms);
 prepare();invalidation=0;synchronous=true;send_hook=invalidate_source;actual_recovery_tick();assert(!src_clean_splice_ms);
 // Full repairs retain their own12-second floor despite a now-separated clock.
 prepare();src_live_splices=src_sync_splice_seen=0;src_rec_reasons=SRC_REC_FLUSH;
 tick_at(14000);assert(full_repairs==1&&src_auto_kick_ms==14000);
 src_tx_pkts++;tick_at(17001);assert(src_rec_state==0);
 src_rec_reasons=SRC_REC_JAM;src_auto_kick_pending=true;src_splice_last_ms=18000;
 tick_at(21001);assert(full_repairs==1&&src_auto_kick_pending);
 tick_at(26000);assert(full_repairs==1);tick_at(26001);assert(full_repairs==2&&src_auto_kick_ms==26001);
 // A later control must preserve a previous actual full-repair timestamp too.
 prepare();src_live_splices=src_sync_splice_seen=0;src_rec_reasons=SRC_REC_FLUSH;
 tick_at(14000);src_tx_pkts++;tick_at(17001);assert(src_rec_state==0);
 src_live_splices=2;src_rec_reasons=SRC_REC_SPLICE;src_auto_kick_pending=true;src_splice_last_ms=20000;
 tick_at(26001);fixture_drain();assert(src_auto_nudges==1&&src_auto_kick_ms==14000&&src_clean_splice_ms==26001);
 src_rec_reasons=SRC_REC_FLUSH;src_auto_kick_pending=true;src_splice_last_ms=26002;
 tick_at(29003);assert(full_repairs==2&&src_auto_kick_ms==29003);
 // Persistent real damage still must go quiet before the first full repair.
 prepare();src_live_splices=src_sync_splice_seen=0;src_rec_reasons=SRC_REC_FLUSH;
 for(uint32_t t=14000;t<=20000;t+=200){src_splice_last_ms=t;tick_at(t);assert(!full_repairs);}
 tick_at(23000);assert(!full_repairs);tick_at(23001);assert(full_repairs==1);
 // Honest failed full repairs retain30/60-second spacing, not3-second storms.
 prepare();src_live_splices=src_sync_splice_seen=0;src_rec_reasons=SRC_REC_FLUSH;src_freeacl_latch=0;
 tick_at(14000);assert(full_repairs==1);tick_at(24001);assert(src_rec_escal==1&&src_auto_kick_pending);
 tick_at(44000);assert(full_repairs==1);tick_at(44001);assert(full_repairs==2);
 tick_at(54002);assert(src_rec_escal==2&&src_auto_kick_pending);
 tick_at(104001);assert(full_repairs==2);tick_at(104002);assert(full_repairs==3);

 // Millisecond wrap keeps unsigned quiet/start/backoff comparisons valid.
 prepare();src_started_ms=UINT32_MAX-100;src_splice_last_ms=UINT32_MAX-100;src_auto_kick_ms=src_clean_splice_ms=UINT32_MAX-1000;
 tick_at(16000);fixture_drain();assert(src_auto_nudges==1&&!full_repairs);
 puts("Actual post-seek gate + AACP: request order/defaults,ownership,reentrancy,full repair,single splice,cooldowns and wrap passed");
 return 0;
}
'''
if __name__ == '__main__':
    run(fixture(rig + helpers + recovery + cases), 'seek-recovery')
