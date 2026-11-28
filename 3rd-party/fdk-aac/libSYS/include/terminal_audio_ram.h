/* AirPods Terminal integration, 2026-10-13.
 * Optional code placement only: the selected codec arithmetic is unchanged.
 * Pico's linker collects .time_critical sections into the copied SRAM image.
 * Native FDK quality benchmarks and all other builds keep normal placement.
 */
#ifndef FDK_TERMINAL_AUDIO_RAM_H
#define FDK_TERMINAL_AUDIO_RAM_H

#if defined(TERMINAL_FAST_AUDIO_RAM) && TERMINAL_FAST_AUDIO_RAM && \
    defined(FDK_TERMINAL_PICO_BUILD) && FDK_TERMINAL_PICO_BUILD && \
    defined(__arm__) && defined(__GNUC__)
/* Distinct sections preserve the weak COMDAT linkage of inline FFT entries. */
#define FDK_TERMINAL_HOT_RAM(name) __attribute__((section(".time_critical.fdk_audio." #name)))
#else
#define FDK_TERMINAL_HOT_RAM(name)
#endif

#endif
