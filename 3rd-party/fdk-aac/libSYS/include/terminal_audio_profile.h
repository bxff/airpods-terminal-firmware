/* AirPods Terminal integration, 2026-10-13. Temporary optional stage timing.
 * The observer must use bounded SRAM code: no allocation, locking or logging.
 * SBR spans include QMF and envelope spans; summing all stages double-counts.
 */
#ifndef FDK_TERMINAL_AUDIO_PROFILE_H
#define FDK_TERMINAL_AUDIO_PROFILE_H

enum {
  FDK_TERMINAL_STAGE_SBR=0,
  FDK_TERMINAL_STAGE_QMF,
  FDK_TERMINAL_STAGE_PSY,
  FDK_TERMINAL_STAGE_QC_PREP,
  FDK_TERMINAL_STAGE_QC,
  FDK_TERMINAL_STAGE_BITSTREAM,
  FDK_TERMINAL_STAGE_SBR_ENV1,
  FDK_TERMINAL_STAGE_SBR_ENV2,
  FDK_TERMINAL_STAGE_SBR_ENERGY,
  FDK_TERMINAL_STAGE_SBR_QUOTA,
  FDK_TERMINAL_STAGE_SBR_HF_TONALITY,
  FDK_TERMINAL_STAGE_SBR_TRANSIENT_SPLIT,
  FDK_TERMINAL_STAGE_COUNT
};
enum {
  FDK_TERMINAL_META_QMF_BANDS=0,
  FDK_TERMINAL_META_QMF_SLOTS,
  FDK_TERMINAL_META_AAC_FRAME_LENGTH,
  FDK_TERMINAL_META_COUNT
};

#if defined(TERMINAL_AUDIO_STAGE_TIMING) && TERMINAL_AUDIO_STAGE_TIMING && \
    defined(FDK_TERMINAL_PICO_BUILD) && FDK_TERMINAL_PICO_BUILD && \
    defined(__arm__) && defined(__GNUC__)
#ifdef __cplusplus
extern "C" {
#endif
unsigned int fdk_terminal_profile_time_us(void);
void fdk_terminal_profile_record(unsigned int stage,unsigned int elapsed_us);
void fdk_terminal_profile_metadata(unsigned int key,unsigned int value);
#ifdef __cplusplus
}
#endif
#define FDK_TERMINAL_PROFILE_BEGIN(name) \
  const unsigned int fdk_terminal_start_##name=fdk_terminal_profile_time_us()
#define FDK_TERMINAL_PROFILE_END(name) \
  fdk_terminal_profile_record(FDK_TERMINAL_STAGE_##name, \
      fdk_terminal_profile_time_us()-fdk_terminal_start_##name)
#define FDK_TERMINAL_PROFILE_META(name,value) \
  fdk_terminal_profile_metadata(FDK_TERMINAL_META_##name,(unsigned int)(value))
#else
#define FDK_TERMINAL_PROFILE_BEGIN(name) ((void)0)
#define FDK_TERMINAL_PROFILE_END(name) ((void)0)
#define FDK_TERMINAL_PROFILE_META(name,value) ((void)0)
#endif

#endif
