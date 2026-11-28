#ifndef USBPODS_PCM_FRESHNESS_H
#define USBPODS_PCM_FRESHNESS_H
#include <stdint.h>
#include <stdbool.h>
typedef struct { uint32_t since_us; bool pending; } pcm_freshness_t;
static inline void pcm_freshness_clear(volatile pcm_freshness_t *fence) {
    fence->pending = false;
}
static inline void pcm_freshness_arm(volatile pcm_freshness_t *fence, uint32_t now) {
    fence->since_us = now;
    fence->pending = true;
}
/* Slots are only milliseconds old, so signed modular comparison is safe
 * across the 32-bit microsecond-clock wrap. Zero is a valid fence time. */
static inline bool pcm_freshness_accept(volatile pcm_freshness_t *fence, uint32_t slot_us) {
    if (!fence->pending) return true;
    if ((int32_t)(slot_us - fence->since_us) < 0) return false;
    fence->pending = false; /* first fresh slot ends this session boundary */
    return true;
}
#endif
