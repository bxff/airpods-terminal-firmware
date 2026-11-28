#ifndef USBPODS_ELD_PACKET_H
#define USBPODS_ELD_PACKET_H
#include <stddef.h>
#include <stdint.h>
#include <stdbool.h>
#include <string.h>

/* FDK's CBR maximum is at least average+8 bits. Reserve that extra byte
 * above a 32 kbit/s, 10 ms AU plus its four-byte Apple header. */
static inline uint32_t eld_packet_bitrate_ceiling(uint16_t budget) {
    return budget >= 45u ? (uint32_t)(budget - 4u) * 800u : 0u;
}
static inline uint32_t eld_packet_cbr_average_ceiling(uint16_t budget) {
    uint32_t peak = eld_packet_bitrate_ceiling(budget);
    return peak ? peak - 800u : 0u;
}

/* Apple's four-byte header delimits COMPLETE AUs; splitting an AU would
 * produce a malformed packet even when both fragments fit the L2CAP MTU. */
static inline bool eld_packet_append(uint8_t *packet, uint16_t *length,
        uint16_t capacity, uint16_t budget, const uint8_t *au,
        uint16_t au_length, uint16_t sequence) {
    if (!au_length || au_length > 0xfff || *length > capacity ||
            *length > budget || (uint32_t)*length + 4u + au_length > capacity ||
            (uint32_t)*length + 4u + au_length > budget) return false;
    uint8_t *h = packet + *length;
    h[0] = 0xb0 | ((sequence >> 8) & 15);
    h[1] = sequence & 255;
    h[2] = 0x10 | ((au_length >> 8) & 15);
    h[3] = au_length & 255;
    memcpy(h + 4, au, au_length);
    *length += 4u + au_length;
    return true;
}

/* Return the largest whole-AU prefix inside the current negotiated budget.
 * Validate the entire staging buffer before any part can be transmitted. */
static inline bool eld_packet_prefix(const uint8_t *packet, uint16_t length,
        uint16_t budget, uint16_t *prefix, uint16_t *frames) {
    uint32_t off = 0;
    uint16_t count = 0, previous = 0;
    *prefix = 0; *frames = 0;
    while (off < length) {
        if (length - off < 4) return false;
        const uint8_t *h = packet + off;
        uint16_t sequence = ((h[0] & 15) << 8) | h[1];
        uint16_t size = ((h[2] & 15) << 8) | h[3];
        if ((h[0] & 0xf0) != 0xb0 || (h[2] & 0xf0) != 0x10 || !size ||
                (count && sequence != ((previous + 1u) & 0xfff))) return false;
        off += 4u + size;
        if (off > length) return false;
        ++count; previous = sequence;
        if (off <= budget) { *prefix = (uint16_t)off; *frames = count; }
    }
    return true;
}

/* Diagnostic only: hash complete AAC AUs, excluding Apple headers. Validate
 * the full chain before touching any AU or filling the caller's array. */
static inline bool eld_packet_au_hashes(const uint8_t *packet, uint16_t length,
        uint32_t hashes[3], uint16_t *count) {
    uint16_t prefix, frames;
    *count = 0;
    if (!length || !eld_packet_prefix(packet,length,length,&prefix,&frames) ||
            frames > 3) return false;
    uint32_t offset = 0;
    for (uint16_t frame = 0; frame < frames; frame++) {
        uint16_t size = ((packet[offset+2] & 15) << 8) | packet[offset+3];
        uint32_t hash = 2166136261u;
        for (uint16_t byte = 0; byte < size; byte++)
            hash = (hash ^ packet[offset+4+byte]) * 16777619u;
        hashes[frame] = hash;
        offset += 4u + size;
    }
    *count = frames;
    return true;
}

static inline bool eld_packet_consume(uint8_t *packet, uint16_t *length,
        uint16_t *frames, uint16_t prefix, uint16_t prefix_frames,
        bool sent) {
    if (!sent || !prefix || prefix > *length || prefix_frames > *frames)
        return false;
    memmove(packet, packet + prefix, *length - prefix);
    *length -= prefix; *frames -= prefix_frames;
    return true;
}
#endif
