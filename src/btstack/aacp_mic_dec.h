// SPDX-License-Identifier: GPL-3.0-only
// Copyright (C) 2026 han-um
//
// AAC-ELD decoder for the AirPods hi-res mic stream.
//
// Wraps fdk-aac's aacDecoder_* API: TT_MP4_RAW transport, mono, configured
// with the fixed 4-byte AudioSpecificConfig from librepods. Decoded PCM
// lands in a lock-free ring consumed by the USB mic endpoint (uac.c).
//

#ifndef AACP_MIC_DEC_H
#define AACP_MIC_DEC_H

#include <stdint.h>
#include <stdbool.h>

// Open + configure the decoder. MUST be called from plain thread context at
// boot (main()) — never from a BTstack/async callback; the bulk mallocs hang
// there (see aacp_mic_dec.c). Idempotent; the instance persists forever.
bool aacp_mic_dec_init(void);

// True if the decoder was successfully opened at boot.
bool aacp_mic_dec_ready(void);

// Optional experimental worker: park its flash-safe victim in SRAM before
// early settings writes, then allocate/configure/warm the decoder on Core 0.
// Start releases the registered worker after early raw flash diagnostics.
// Decoder readiness is published only after the victim has been registered.
// A timed-out launch can never later acquire the decoder; legacy work remains
// the sole fallback owner. OFF builds return false without launching Core 1.
bool aacp_mic_dec_prepare_worker(void);
bool aacp_mic_dec_start_worker(void);
bool aacp_mic_dec_parallel_ready(void);

// Copy an AU from the BTstack callback to the bounded main-loop queue.
bool aacp_mic_dec_enqueue(const uint8_t *au, uint16_t len);
// Decode four AUs normally, at most eight to catch up an existing backlog.
// The legacy main owner holds CYW43 async-context lock. Returns immediately
// when the ready parallel worker owns decoding; Core 1 never takes that lock.
// Returns true if more work is ready; the main loop skips its sleep then.
bool aacp_mic_dec_work(void);

// Emit the once-per-second "[DEC]" statistics line and reset interval
// counters. Called from the mic stats timer in btstack_aacp.c.
void aacp_mic_dec_report(void);
// Read-only serial telemetry; caller holds the async-context lock.
void aacp_mic_dec_queue_report(void);

// Reset cumulative statistics (called on mic START).
void aacp_mic_dec_reset_stats(void);

// --- Decoded-PCM ring buffer (mono 16-bit @ 64 kHz) ---
// Single producer (decoder owner) / single USB IRQ consumer. Acquire/release
// cursors order sample memory; a short lock fences session publication/reset.

// Pull up to `n` samples into dst; returns the number actually read.
// The USB callback zero-fills any shortfall.
uint32_t aacp_mic_pcm_read(int16_t *dst, uint32_t n);

// Actual ring capacity at the native 64 kHz USB rate (currently 128 ms).
uint32_t aacp_mic_pcm_capacity_ms(void);

// Drop any buffered samples (called on mic START for a clean session).
void aacp_mic_pcm_reset(void);

#endif // AACP_MIC_DEC_H
