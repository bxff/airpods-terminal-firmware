// SPDX-License-Identifier: GPL-3.0-only
// Copyright (C) 2026 han-um
// Stream constants derive from librepods (https://github.com/librepods-org/librepods), GPL-3.0.
// Optional Core 1 owns an already allocated decoder. Core 0 only copies AUs
// and publishes session resets. No Bluetooth calls, allocation or logging
// occur on Core 1. Parallel FDK handles remain an experimental configuration.
#include <stdio.h>
#include <string.h>
#include <math.h>
#include <malloc.h>
#include <aacdecoder_lib.h>
#include "pico/time.h"
#include "pico/critical_section.h"
#include "aacp_mic_dec.h"
#include "mic_au_queue.h"
#include "mic_pcm_state.h"
#ifndef TERMINAL_MIC_CORE1_WORKER
#define TERMINAL_MIC_CORE1_WORKER 0
#endif
#if TERMINAL_MIC_CORE1_WORKER
#include "pico/multicore.h"
#include "pico/flash.h"
#include "pico/platform.h"
#include "hardware/sync.h"
#ifndef TERMINAL_MIC_CORE1_STACK_BYTES
#define TERMINAL_MIC_CORE1_STACK_BYTES 12288
#endif
static uint32_t mic_core1_stack[TERMINAL_MIC_CORE1_STACK_BYTES/4]
    __attribute__((section(".mic_worker_stack"),aligned(8)));
enum { MIC_WORKER_STOPPED, MIC_WORKER_PREPARING, MIC_WORKER_WAITING,
       MIC_WORKER_STARTING, MIC_WORKER_RUNNING, MIC_WORKER_CANCELED, MIC_WORKER_PARKED };
static mic_atomic_u32 mic_worker_state;
static mic_atomic_u32 mic_core1_launch_attempted;
static uint32_t mic_flash_irq_state[NUM_CORES];
static bool mic_flash_peer_locked[NUM_CORES];
static volatile bool mic_flash_handshake_active[NUM_CORES];
extern bool __real_best_effort_wfe_or_timeout(absolute_time_t deadline);
bool __wrap_best_effort_wfe_or_timeout(absolute_time_t deadline) {
    /* SDK FIFO pop is inlined into its handshake. Its normal WFE timeout
       relies on an alarm ISR, which cannot run while we mask local IRQs.
       Poll only within our START/END calls; every other wait stays normal. */
    if(mic_flash_handshake_active[get_core_num()]) {
        tight_loop_contents();
        return time_reached(deadline);
    }
    return __real_best_effort_wfe_or_timeout(deadline);
}
extern void usbpods_panic_c(const char *fmt,uint32_t caller,uint32_t arg0) __attribute__((noreturn));
static void __attribute__((noreturn,noinline)) mic_flash_handshake_failure(const char *message) {
    uint32_t origin=(uint32_t)(uintptr_t)__builtin_return_address(0);
    /* A timeout leaves the SDK/peer state ambiguous. Reset both cores with
       an explicit forensic record instead of reusing that lockout state. */
    usbpods_panic_c(message,origin,origin);
}

/* Bare-metal SDK flash safety, with one explicitly known ROM-idle case.
   A fresh boot that never attempts to launch Core 1 may disable only local
   IRQs. Once launch was attempted, even a canceled/late worker requires a
   registered peer victim: readiness failure must never imply XIP safety. */
static bool mic_flash_core_init(bool init) {
    if(!init) return false;
    multicore_lockout_victim_init();
    return true;
}
static int mic_flash_enter(uint32_t timeout_ms) {
    uint core=get_core_num();
    bool peer_required=core!=0 || mic_acquire(&mic_core1_launch_attempted)!=0;
    /* An encoder IRQ can exceed the entire lockout deadline. Keep local
       IRQs disabled for both START and END handshakes; a genuine timeout
       resets both cores because a late peer acknowledgement is ambiguous. */
    mic_flash_irq_state[core]=save_and_disable_interrupts();
    if(mic_flash_peer_locked[core]) {
        restore_interrupts_from_disabled(mic_flash_irq_state[core]);
        mic_flash_handshake_failure("mic flash overlapping handshakes");
    }
    if(peer_required) {
        if(!multicore_lockout_victim_is_initialized(core^1u)) {
            restore_interrupts_from_disabled(mic_flash_irq_state[core]);
            return PICO_ERROR_NOT_PERMITTED;
        }
        mic_flash_handshake_active[core]=true;
        bool started=multicore_lockout_start_timeout_us((uint64_t)timeout_ms*1000u);
        mic_flash_handshake_active[core]=false;
        if(!started) {
            restore_interrupts_from_disabled(mic_flash_irq_state[core]);
            mic_flash_handshake_failure("mic flash START handshake timeout");
        }
        mic_flash_peer_locked[core]=true;
    }
    return PICO_OK;
}
static int mic_flash_exit(uint32_t timeout_ms) {
    uint core=get_core_num();
    if(mic_flash_peer_locked[core]) {
        mic_flash_handshake_active[core]=true;
        bool ended=multicore_lockout_end_timeout_us((uint64_t)timeout_ms*1000u);
        mic_flash_handshake_active[core]=false;
        if(!ended) {
            restore_interrupts_from_disabled(mic_flash_irq_state[core]);
            mic_flash_handshake_failure("mic flash END handshake timeout");
        }
        mic_flash_peer_locked[core]=false;
    }
    restore_interrupts_from_disabled(mic_flash_irq_state[core]);
    return PICO_OK;
}
static flash_safety_helper_t mic_flash_helper={mic_flash_core_init,mic_flash_enter,mic_flash_exit};
flash_safety_helper_t *get_flash_safety_helper(void) { return &mic_flash_helper; }
#endif
static UCHAR aacp_mic_asc[]={0xf8,0xe6,0x30,0x00};
#if defined(TERMINAL_FAST_AUDIO_RAM) && TERMINAL_FAST_AUDIO_RAM
/* The fixed warmed ASC yields mono AAC-ELD/48 kHz/480 samples. The FDK
   output-buffer length prevents writes beyond this scratch allocation. */
#define MIC_PCM_MAX_SAMPLES 480
#else
#define MIC_PCM_MAX_SAMPLES 960
#endif
/* Keep the full 128 ms PCM capacity, including FAST builds. SRAM code is
   funded by the packed playback arena rather than reducing mic buffering. */
#define MIC_RING_SAMPLES 8192u
#define MIC_RING_MASK (MIC_RING_SAMPLES-1u)
static INT_PCM mic_pcm[MIC_PCM_MAX_SAMPLES];
static int16_t mic_ring[MIC_RING_SAMPLES];
static HANDLE_AACDECODER mic_dec;
static mic_au_queue mic_jobs;
static mic_au_entry mic_current_job; /* exactly one decoder owner */
static mic_pcm_state mic_cursor;
static critical_section_t mic_state_lock;
static mic_atomic_u32 mic_state_initialized;
static uint32_t mic_decoder_generation=UINT32_MAX;
uint32_t mic_backlog_ms=64;
uint32_t mic_stale_samples;
static uint32_t mic_ring_overrun;
static uint32_t mic_pcm_source_samples;
static uint32_t mic_job_drops,mic_job_stale,mic_job_highwater;
static uint32_t mic_job_wait_max_us,mic_work_max_us;
typedef struct {
    uint32_t ok_interval,err_interval,dec_us_sum,dec_us_max;
    uint64_t sq_sum;
    uint32_t sq_samples;
    int32_t peak;
    uint32_t ok_total,err_total;
    bool streaminfo_logged,streaminfo_pending;
    int sample_rate,channels,frame_size,aot;
} mic_stats_t;
static mic_stats_t dstat;
static bool state_ready(void) { return mic_acquire(&mic_state_initialized)!=0; }

static bool mic_pcm_write(const int16_t *src,uint32_t count,uint32_t generation,bool source_valid) {
    critical_section_enter_blocking(&mic_state_lock);
    mic_pcm_span span=mic_pcm_write_begin_locked(&mic_cursor,generation,count,MIC_RING_SAMPLES);
    critical_section_exit(&mic_state_lock);
    for(uint32_t i=0;i<span.count;i++) mic_ring[(span.index+i)&MIC_RING_MASK]=src[i];
    /* Release publication is fenced against STOP/reset, including a reset
       between copying samples and publishing the write cursor. */
    critical_section_enter_blocking(&mic_state_lock);
    bool accepted=mic_pcm_write_commit_locked(&mic_cursor,span);
    if(accepted) {
        mic_ring_overrun+=count-span.count;
        if(source_valid) mic_pcm_source_samples+=span.count;
    }
    critical_section_exit(&mic_state_lock);
    return accepted;
}
uint32_t aacp_mic_pcm_capacity_ms(void) { return MIC_RING_SAMPLES/64u; }
uint32_t aacp_mic_pcm_read(int16_t *dst,uint32_t requested) {
    if(!state_ready()) return 0; /* USB can start before decoder boot init */
    uint32_t backlog=mic_backlog_ms;
    if(backlog>aacp_mic_pcm_capacity_ms()) backlog=aacp_mic_pcm_capacity_ms();
    critical_section_enter_blocking(&mic_state_lock);
    mic_pcm_span span=mic_pcm_read_begin_locked(&mic_cursor,requested,backlog*64u,&mic_stale_samples);
    critical_section_exit(&mic_state_lock);
    for(uint32_t i=0;i<span.count;i++) dst[i]=mic_ring[(span.index+i)&MIC_RING_MASK];
    critical_section_enter_blocking(&mic_state_lock);
    bool accepted=mic_pcm_read_commit_locked(&mic_cursor,span);
    critical_section_exit(&mic_state_lock);
    return accepted?span.count:0; /* caller zero-fills a reset racing this read */
}
static void session_reset_locked(void) {
    mic_au_clear(&mic_jobs);
    mic_pcm_state_reset_locked(&mic_cursor,mic_jobs.generation);
    mic_ring_overrun=0;
    mic_pcm_source_samples=0;
}
void aacp_mic_pcm_reset(void) {
    if(!state_ready()) return;
    critical_section_enter_blocking(&mic_state_lock);
    session_reset_locked();
    critical_section_exit(&mic_state_lock);
#if TERMINAL_MIC_CORE1_WORKER
    __sev();
#endif
}
extern char __StackLimit[],end[];
static void dec_report_heap(const char *tag) {
    struct mallinfo mi=mallinfo();
    printf("[DEC] heap %s: region=%u arena=%u inuse=%u free=%u\n",tag,
           (unsigned)(__StackLimit-end),(unsigned)mi.arena,
           (unsigned)mi.uordblks,(unsigned)mi.fordblks);
}
bool aacp_mic_dec_init(void) {
    if(!state_ready()) {
        critical_section_init(&mic_state_lock);
        mic_pcm_state_init(&mic_cursor);
        mic_release(&mic_state_initialized,1);
    }
    if(mic_dec) return true;
    dec_report_heap("before");
    printf("[DEC] aacDecoder_Open ...\n");
    mic_dec=aacDecoder_Open(TT_MP4_RAW,1); /* core 0 plain thread only */
    if(!mic_dec) { printf("[DEC] decoder allocation failed\n"); return false; }
    UCHAR *conf[]={aacp_mic_asc}; UINT size=sizeof(aacp_mic_asc);
    AAC_DECODER_ERROR err=aacDecoder_ConfigRaw(mic_dec,conf,&size);
    if(err!=AAC_DEC_OK) {
        printf("[DEC] decoder configuration failed 0x%x\n",err);
        aacDecoder_Close(mic_dec); mic_dec=NULL; return false;
    }
    dec_report_heap("after");
#if TERMINAL_MIC_CORE1_WORKER
    /* Complete deferred module setup on Core 0 as well. The fixed ASC is
       mono AAC-ELD without SBR/MPS; its CLRHIST path clears existing memory
       (the free/reconfigure CLRHIST branch applies only to USAC). */
    /* ConfigRaw defers channel allocation until a valid AU. This silent AU
       was generated by this FDK at mono 48k/480/SBR0 (matching the exact
       F8 E6 30 00 ASC); the header is followed by AAC fill bytes. Its PCM is
       never published. No temporary encoder allocation is needed here. */
    UCHAR warm[80]; memset(warm,0xa5,sizeof(warm));
    warm[0]=0xa0; warm[1]=0x14; warm[2]=0x0a; warm[3]=0x10;
    UCHAR *warm_data=warm; UINT warm_size=sizeof(warm),warm_valid=warm_size;
    err=aacDecoder_Fill(mic_dec,&warm_data,&warm_size,&warm_valid);
    if(err==AAC_DEC_OK && warm_valid==0)
        err=aacDecoder_DecodeFrame(mic_dec,mic_pcm,MIC_PCM_MAX_SAMPLES,AACDEC_CLRHIST);
    else if(err==AAC_DEC_OK) err=AAC_DEC_NOT_ENOUGH_BITS;
    CStreamInfo *info=aacDecoder_GetStreamInfo(mic_dec);
    if(err!=AAC_DEC_OK || !info || info->aot!=AOT_ER_AAC_ELD ||
       info->numChannels!=1 || info->sampleRate!=48000 || info->frameSize!=480) {
        printf("[DEC] worker decoder warmup failed 0x%x\n",err);
        aacDecoder_Close(mic_dec); mic_dec=NULL; return false;
    }
    dec_report_heap("warmed on core0");
#endif
    printf("[DEC] decoder ready (TT_MP4_RAW, ASC F8 E6 30 00)\n");
    return true;
}
bool aacp_mic_dec_ready(void) { return mic_dec!=NULL; }
void aacp_mic_dec_reset_stats(void) {
    if(!state_ready()) return;
    critical_section_enter_blocking(&mic_state_lock);
    /* Fence the in-flight old job before resetting its counters. START also
       calls PCM reset; its second generation bump is harmless before enqueue. */
    session_reset_locked();
    memset(&dstat,0,sizeof(dstat));
    mic_job_drops=mic_job_stale=mic_job_highwater=0;
    mic_job_wait_max_us=mic_work_max_us=0;
    critical_section_exit(&mic_state_lock);
}
bool aacp_mic_dec_enqueue(const uint8_t *au,uint16_t length) {
    if(!state_ready() || !mic_dec) return false;
    critical_section_enter_blocking(&mic_state_lock);
    bool accepted=mic_au_push(&mic_jobs,au,length,time_us_32());
    if(!accepted) mic_job_drops++;
    uint32_t count=mic_au_count(&mic_jobs);
    if(count>mic_job_highwater) mic_job_highwater=count;
    critical_section_exit(&mic_state_lock);
#if TERMINAL_MIC_CORE1_WORKER
    if(accepted) __sev();
#endif
    return accepted;
}
static bool decoded_frame_valid(const CStreamInfo *info) {
    if(!info || info->numChannels!=1 || info->frameSize<=0 ||
       info->frameSize>MIC_PCM_MAX_SAMPLES) return false;
#if defined(TERMINAL_FAST_AUDIO_RAM) && TERMINAL_FAST_AUDIO_RAM
    return info->aot==AOT_ER_AAC_ELD && info->sampleRate==48000 && info->frameSize==480;
#else
    return true;
#endif
}
static bool decode_job(const mic_au_entry *job) {
    uint32_t started=time_us_32();
    bool first=mic_decoder_generation!=job->generation;
    AAC_DECODER_ERROR err=AAC_DEC_OK;
    if(first) {
        err=aacDecoder_SetParam(mic_dec,AAC_TPDEC_CLEAR_BUFFER,1);
        mic_decoder_generation=job->generation;
    }
    UCHAR *data=(UCHAR*)job->data; UINT length=job->length,valid=length;
    if(err==AAC_DEC_OK) err=aacDecoder_Fill(mic_dec,&data,&length,&valid);
    if(err==AAC_DEC_OK && valid==0)
        err=aacDecoder_DecodeFrame(mic_dec,mic_pcm,MIC_PCM_MAX_SAMPLES,first?AACDEC_CLRHIST:0);
    else if(err==AAC_DEC_OK) err=AAC_DEC_NOT_ENOUGH_BITS;
    uint32_t elapsed=time_us_32()-started;
    CStreamInfo *info=err==AAC_DEC_OK?aacDecoder_GetStreamInfo(mic_dec):NULL;
    bool good=decoded_frame_valid(info);
    uint32_t samples=good?(uint32_t)info->frameSize:480u;
    static const int16_t silence[480]={0};
    uint64_t square=0; int32_t peak=0;
    if(good) for(uint32_t i=0;i<samples;i++) {
        int32_t s=mic_pcm[i];
        square+=(uint64_t)((int64_t)s*s);
        int32_t magnitude=s<0?-s:s;
        if(magnitude>peak) peak=magnitude;
    }
    critical_section_enter_blocking(&mic_state_lock);
    bool current=job->generation==mic_jobs.generation;
    bool expired=(uint32_t)(time_us_32()-job->received_us)>60000u;
    if(current && expired) mic_job_stale++;
    critical_section_exit(&mic_state_lock);
    if(!current || expired) return false;
    if(!mic_pcm_write(good?mic_pcm:silence,samples,job->generation,good)) return false;
    critical_section_enter_blocking(&mic_state_lock);
    if(job->generation==mic_jobs.generation) {
        if(good) {
            dstat.ok_interval++; dstat.ok_total++;
            dstat.dec_us_sum+=elapsed;
            if(elapsed>dstat.dec_us_max) dstat.dec_us_max=elapsed;
            dstat.sq_sum+=square; dstat.sq_samples+=samples;
            if(peak>dstat.peak) dstat.peak=peak;
            if(!dstat.streaminfo_logged) {
                dstat.streaminfo_logged=true; dstat.streaminfo_pending=true;
                dstat.sample_rate=info->sampleRate; dstat.channels=info->numChannels;
                dstat.frame_size=info->frameSize; dstat.aot=info->aot;
            }
        } else { dstat.err_interval++; dstat.err_total++; }
    }
    critical_section_exit(&mic_state_lock);
    return good;
}
static bool decoder_work(unsigned budget) {
    uint32_t started=time_us_32();
    for(unsigned i=0;i<budget;i++) {
        critical_section_enter_blocking(&mic_state_lock);
        bool taken=mic_au_take(&mic_jobs,&mic_current_job);
        uint32_t wait=taken?time_us_32()-mic_current_job.received_us:0;
        if(wait>mic_job_wait_max_us) mic_job_wait_max_us=wait;
        if(taken && wait>60000u) mic_job_stale++;
        critical_section_exit(&mic_state_lock);
        if(!taken) break;
        if(wait<=60000u) decode_job(&mic_current_job);
    }
    uint32_t elapsed=time_us_32()-started;
    critical_section_enter_blocking(&mic_state_lock);
    if(elapsed>mic_work_max_us) mic_work_max_us=elapsed;
    bool pending=mic_au_count(&mic_jobs)!=0;
    critical_section_exit(&mic_state_lock);
    return pending;
}
bool aacp_mic_dec_parallel_ready(void) {
#if TERMINAL_MIC_CORE1_WORKER
    return mic_acquire(&mic_worker_state)==MIC_WORKER_RUNNING;
#else
    return false;
#endif
}
#if TERMINAL_MIC_CORE1_WORKER
static void __no_inline_not_in_flash_func(core1_park)(void) {
    while(true) __wfe(); /* canceled/failed owner never enters the decoder */
}
static bool __no_inline_not_in_flash_func(core1_wait_start)(void) {
    /* Early flash commands run before the decoder is allocated. This entire
       waiting loop lives in SRAM and the only enabled IRQ is the SDK's RAM
       flash-lockout victim. It cannot fetch FDK tables until Core 0 releases
       the worker after completing every early raw flash diagnostic. */
    while(mic_acquire(&mic_worker_state)==MIC_WORKER_WAITING) __wfe();
    uint32_t expected=MIC_WORKER_STARTING;
    return atomic_compare_exchange_strong_explicit(&mic_worker_state,&expected,
            MIC_WORKER_RUNNING,memory_order_acq_rel,memory_order_acquire);
}
static void mic_core1_entry(void) {
#if PICO_RP2350 && !defined(__riscv)
    __asm volatile("msr msplim, %0"::"r"(mic_core1_stack):"memory");
#endif
    bool flash_ready=flash_safe_execute_core_init();
    uint32_t expected=MIC_WORKER_PREPARING;
    uint32_t next=flash_ready?MIC_WORKER_WAITING:MIC_WORKER_PARKED;
    if(!atomic_compare_exchange_strong_explicit(&mic_worker_state,&expected,next,
            memory_order_acq_rel,memory_order_acquire) || next!=MIC_WORKER_WAITING ||
       !core1_wait_start())
        core1_park();
    while(true) {
        if(!decoder_work(1)) __wfe();
    }
}
#endif
bool aacp_mic_dec_prepare_worker(void) {
#if TERMINAL_MIC_CORE1_WORKER
    uint32_t expected=MIC_WORKER_STOPPED;
    if(!atomic_compare_exchange_strong_explicit(&mic_worker_state,&expected,MIC_WORKER_PREPARING,
            memory_order_acq_rel,memory_order_acquire))
        return mic_acquire(&mic_worker_state)==MIC_WORKER_WAITING;
    mic_release(&mic_core1_launch_attempted,1); /* before the SDK/ROM handshake */
    for(unsigned i=0;i<sizeof(mic_core1_stack)/sizeof(mic_core1_stack[0]);i++)
        mic_core1_stack[i]=0xa55a5aa5u;
    multicore_launch_core1_with_stack(mic_core1_entry,mic_core1_stack,sizeof(mic_core1_stack));
    absolute_time_t deadline=make_timeout_time_ms(1000);
    while(mic_acquire(&mic_worker_state)==MIC_WORKER_PREPARING && !time_reached(deadline))
        sleep_us(100);
    expected=MIC_WORKER_PREPARING;
    atomic_compare_exchange_strong_explicit(&mic_worker_state,&expected,MIC_WORKER_CANCELED,
            memory_order_acq_rel,memory_order_acquire);
    return mic_acquire(&mic_worker_state)==MIC_WORKER_WAITING;
#else
    return false;
#endif
}
bool aacp_mic_dec_start_worker(void) {
#if TERMINAL_MIC_CORE1_WORKER
    if(!state_ready() || !mic_dec) return false;
    uint32_t expected=MIC_WORKER_WAITING;
    if(atomic_compare_exchange_strong_explicit(&mic_worker_state,&expected,MIC_WORKER_STARTING,
            memory_order_acq_rel,memory_order_acquire)) {
        __sev();
        absolute_time_t deadline=make_timeout_time_ms(1000);
        while(mic_acquire(&mic_worker_state)==MIC_WORKER_STARTING && !time_reached(deadline))
            sleep_us(100);
        expected=MIC_WORKER_STARTING;
        atomic_compare_exchange_strong_explicit(&mic_worker_state,&expected,MIC_WORKER_CANCELED,
                memory_order_acq_rel,memory_order_acquire);
    }
    bool ready=aacp_mic_dec_parallel_ready();
    printf("[DEC] core1 worker %s state=%lu reserved_stack=%u bytes\n",
           ready?"ready":"unavailable; legacy owner", (unsigned long)mic_acquire(&mic_worker_state),
           (unsigned)sizeof(mic_core1_stack));
    dec_report_heap("worker launched");
    return ready;
#else
    return false;
#endif
}
bool aacp_mic_dec_work(void) {
    if(!state_ready() || !mic_dec) return false;
#if TERMINAL_MIC_CORE1_WORKER
    uint32_t state=mic_acquire(&mic_worker_state);
    if(state==MIC_WORKER_STARTING || state==MIC_WORKER_RUNNING) return false;
#endif
    /* Legacy owner retains the caller's CYW43 serialization. Core 1, if
       canceled before readiness, never touches this decoder instance. */
    critical_section_enter_blocking(&mic_state_lock);
    unsigned budget=mic_au_count(&mic_jobs)>4u?8u:4u;
    critical_section_exit(&mic_state_lock);
    return decoder_work(budget);
}
static uint32_t worker_stack_used(void) {
#if TERMINAL_MIC_CORE1_WORKER
    if(mic_acquire(&mic_worker_state)==MIC_WORKER_STOPPED) return 0;
    /* Observational historical stack use, which may lag a concurrent new
       deepest call (and is not an instantaneous overflow guarantee). Scan
       outside the hot metadata lock or decoder ownership transfer. */
    const volatile uint32_t *stack=mic_core1_stack;
    unsigned untouched=0,words=sizeof(mic_core1_stack)/sizeof(mic_core1_stack[0]);
    while(untouched<words && stack[untouched]==0xa55a5aa5u) untouched++;
    return (words-untouched)*sizeof(mic_core1_stack[0]);
#else
    return 0;
#endif
}
void aacp_mic_dec_queue_report(void) {
    if(!state_ready()) return;
    critical_section_enter_blocking(&mic_state_lock);
    uint32_t queued=mic_au_count(&mic_jobs),high=mic_job_highwater,drops=mic_job_drops;
    uint32_t stale=mic_job_stale,wait=mic_job_wait_max_us,work=mic_work_max_us;
    uint32_t overrun=mic_ring_overrun,source_samples=mic_pcm_source_samples;
    uint32_t decode_errors=dstat.err_total,decoded_frames=dstat.ok_total;
    critical_section_exit(&mic_state_lock);
    uint32_t stack_used=worker_stack_used();
    printf("\n@{\"mic_decode\":{\"queued\":%lu,\"highwater\":%lu,\"drops\":%lu,\"stale\":%lu,\"wait_max_us\":%lu,\"work_max_us\":%lu,\"pcm_overrun_samples\":%lu,\"pcm_source_samples\":%lu,\"decode_errors\":%lu,\"decoded_frames\":%lu,\"parallel_ready\":%u,\"worker_stack_bytes\":%u,\"worker_stack_used_bytes\":%lu}}\n",
           (unsigned long)queued,(unsigned long)high,(unsigned long)drops,
           (unsigned long)stale,(unsigned long)wait,(unsigned long)work,
           (unsigned long)overrun,(unsigned long)source_samples,
           (unsigned long)decode_errors,(unsigned long)decoded_frames,
           aacp_mic_dec_parallel_ready()?1u:0u,
#if TERMINAL_MIC_CORE1_WORKER
           (unsigned)sizeof(mic_core1_stack)
#else
           0u
#endif
           ,(unsigned long)stack_used
    );
}
void aacp_mic_dec_report(void) {
    if(!state_ready()) return;
    critical_section_enter_blocking(&mic_state_lock);
    mic_stats_t snapshot=dstat;
    dstat.ok_interval=dstat.err_interval=dstat.dec_us_sum=dstat.dec_us_max=0;
    dstat.sq_sum=0; dstat.sq_samples=0; dstat.peak=0; dstat.streaminfo_pending=false;
    uint32_t ring=mic_acquire(&mic_cursor.write)-mic_acquire(&mic_cursor.read);
    uint32_t overrun=mic_ring_overrun;
    critical_section_exit(&mic_state_lock);
    if(snapshot.streaminfo_pending)
        printf("[DEC] *** stream info: sampleRate=%d numChannels=%d frameSize=%d aot=%d ***\n",
               snapshot.sample_rate,snapshot.channels,snapshot.frame_size,snapshot.aot);
    uint32_t rms=snapshot.sq_samples?(uint32_t)sqrtf((float)(snapshot.sq_sum/snapshot.sq_samples)):0;
    printf("[DEC] ok/s=%lu err=%lu(total %lu) dec_us avg/max=%lu/%lu rms=%lu peak=%ld ring=%lu%s\n",
           (unsigned long)snapshot.ok_interval,(unsigned long)snapshot.err_interval,
           (unsigned long)snapshot.err_total,
           (unsigned long)(snapshot.ok_interval?snapshot.dec_us_sum/snapshot.ok_interval:0),
           (unsigned long)snapshot.dec_us_max,(unsigned long)rms,(long)snapshot.peak,
           (unsigned long)ring,overrun?" OVERRUN":"");
    aacp_mic_dec_queue_report();
}
