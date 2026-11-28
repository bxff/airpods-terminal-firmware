#ifndef USBPODS_MIC_PCM_STATE_H
#define USBPODS_MIC_PCM_STATE_H
#include <stdint.h>
#include <stdbool.h>
#ifdef __cplusplus
#include <atomic>
typedef std::atomic<uint32_t> mic_atomic_u32;
static inline uint32_t mic_acquire(const mic_atomic_u32 *p) { return p->load(std::memory_order_acquire); }
static inline uint32_t mic_relaxed(const mic_atomic_u32 *p) { return p->load(std::memory_order_relaxed); }
static inline void mic_release(mic_atomic_u32 *p, uint32_t v) { p->store(v,std::memory_order_release); }
#else
#include <stdatomic.h>
typedef _Atomic uint32_t mic_atomic_u32;
static inline uint32_t mic_acquire(const mic_atomic_u32 *p) { return atomic_load_explicit(p,memory_order_acquire); }
static inline uint32_t mic_relaxed(const mic_atomic_u32 *p) { return atomic_load_explicit(p,memory_order_relaxed); }
static inline void mic_release(mic_atomic_u32 *p, uint32_t v) { atomic_store_explicit(p,v,memory_order_release); }
#endif

/* One decoder writer and one USB reader. Functions ending in _locked require
   the shared short state lock. Sample copies occur outside that lock. The
   release/acquire index handoff orders sample data across the two M33 cores. */
typedef struct {
    mic_atomic_u32 write, read, generation;
    uint32_t reset_write, consumer_generation;
} mic_pcm_state;
typedef struct { uint32_t index, count, generation; } mic_pcm_span;

static inline void mic_pcm_state_init(mic_pcm_state *s) {
    mic_release(&s->write,0); mic_release(&s->read,0);
    mic_release(&s->generation,0);
    s->reset_write=0; s->consumer_generation=0;
}
static inline void mic_pcm_state_reset_locked(mic_pcm_state *s, uint32_t generation) {
    /* The producer never writes the consumer-owned read cursor. */
    s->reset_write=mic_acquire(&s->write);
    mic_release(&s->generation,generation);
}
static inline mic_pcm_span mic_pcm_write_begin_locked(mic_pcm_state *s,
        uint32_t generation, uint32_t count, uint32_t capacity) {
    mic_pcm_span span={mic_relaxed(&s->write),0,generation};
    if(generation!=mic_acquire(&s->generation)) return span;
    uint32_t used=span.index-mic_acquire(&s->read);
    if(used>capacity) return span;
    uint32_t space=capacity-used;
    span.count=count<space?count:space;
    return span;
}
static inline bool mic_pcm_write_commit_locked(mic_pcm_state *s, mic_pcm_span span) {
    if(span.generation!=mic_acquire(&s->generation) ||
       span.index!=mic_relaxed(&s->write)) return false;
    mic_release(&s->write,span.index+span.count);
    return true;
}
static inline mic_pcm_span mic_pcm_read_begin_locked(mic_pcm_state *s,
        uint32_t requested, uint32_t backlog, uint32_t *stale) {
    mic_pcm_span span={mic_relaxed(&s->read),0,mic_acquire(&s->generation)};
    if(span.generation!=s->consumer_generation) {
        span.index=s->reset_write;
        s->consumer_generation=span.generation;
        mic_release(&s->read,span.index);
    }
    uint32_t available=mic_acquire(&s->write)-span.index;
    if(available>backlog) {
        uint32_t discarded=available-backlog;
        span.index+=discarded; available=backlog;
        *stale+=discarded;
    }
    span.count=requested<available?requested:available;
    return span;
}
static inline bool mic_pcm_read_commit_locked(mic_pcm_state *s, mic_pcm_span span) {
    if(span.generation!=mic_acquire(&s->generation)) return false;
    mic_release(&s->read,span.index+span.count);
    return true;
}
#endif
