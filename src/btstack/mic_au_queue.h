#ifndef MIC_AU_QUEUE_H
#define MIC_AU_QUEUE_H

#include <stdint.h>
#include <stdbool.h>
#include <string.h>

/* Caller holds the short cross-core state lock for push/take/reset. No heap
 * or decoder work occurs under it. Taken jobs carry a session generation. */
#define MIC_AU_CAPACITY 16u
/* AACP carries an 8-bit AU length. Padding to 256 keeps entries aligned
 * without reserving twice the wire maximum in the Pico's limited SRAM. */
#define MIC_AU_BYTES 256u
typedef struct {
    uint32_t received_us;
    uint32_t generation;
    uint16_t length;
    uint8_t data[MIC_AU_BYTES];
} mic_au_entry;
typedef struct {
    mic_au_entry entries[MIC_AU_CAPACITY];
    uint32_t read, write, generation;
} mic_au_queue;

static inline uint32_t mic_au_count(const mic_au_queue *q) {
    return q->write - q->read;
}
static inline void mic_au_clear(mic_au_queue *q) {
    q->read = q->write;
    q->generation++;
}
static inline bool mic_au_push(mic_au_queue *q, const uint8_t *data,
                               uint16_t length, uint32_t now) {
    if (!data || !length || length > MIC_AU_BYTES ||
        mic_au_count(q) >= MIC_AU_CAPACITY) return false;
    mic_au_entry *entry = &q->entries[q->write % MIC_AU_CAPACITY];
    memcpy(entry->data, data, length);
    entry->length = length;
    entry->received_us = now;
    entry->generation = q->generation;
    q->write++;
    return true;
}
static inline mic_au_entry *mic_au_front(mic_au_queue *q) {
    return mic_au_count(q) ? &q->entries[q->read % MIC_AU_CAPACITY] : NULL;
}
static inline void mic_au_pop(mic_au_queue *q) {
    if (mic_au_count(q)) q->read++;
}
static inline bool mic_au_take(mic_au_queue *q, mic_au_entry *copy) {
    mic_au_entry *entry=mic_au_front(q);
    if(!entry || !copy) return false;
    *copy=*entry;
    mic_au_pop(q);
    return true;
}
#endif
