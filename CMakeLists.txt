# Generated Cmake Pico project file

cmake_minimum_required(VERSION 3.13)

set(CMAKE_C_STANDARD 11)
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)

# Initialise pico_sdk from installed location
# (note this can come from environment, CMake cache etc)

# == DO NOT EDIT THE FOLLOWING LINES for the Raspberry Pi Pico VS Code Extension to work ==
if(WIN32)
    set(USERHOME $ENV{USERPROFILE})
else()
    set(USERHOME $ENV{HOME})
endif()
set(sdkVersion 2.1.1)
set(toolchainVersion 14_2_Rel1)
set(picotoolVersion 2.1.1)
set(picoVscode ${USERHOME}/.pico-sdk/cmake/pico-vscode.cmake)
if (EXISTS ${picoVscode})
    include(${picoVscode})
endif()
# ====================================================================================
# UNIVERSAL board: ONE binary for Pico 2 W and Waveshare RP2350B-Plus-W.
# src/boards/usbpods_universal.h compiles for the RP2350B GPIO superset and
# defines CYW43_PIN_WL_DYNAMIC, which enables the runtime radio-pin probe in
# main() (Pico pins 23/24/25/29, else Waveshare 36-39). Building with the stock
# `pico2_w` board instead compiles the probe OUT and as RP2350A, producing a
# binary whose radio can never start on the Waveshare â€” so these two lines are
# REQUIRED and must stay ahead of pico_sdk_import/pico_sdk_init.
set(PICO_BOARD_HEADER_DIRS ${CMAKE_CURRENT_LIST_DIR}/src/boards)
set(PICO_BOARD usbpods_universal CACHE STRING "Board type")
set(FAMILY rp2040)
set(BOARD pico_sdk)



# Pull in Raspberry Pi Pico SDK (must be before project)
include(pico_sdk_import.cmake)


project(USBPods_Pico2W C CXX ASM)


# Initialise the Raspberry Pi Pico SDK
pico_sdk_init()

# Check the full patches against the libraries selected by pico_sdk_init().
# A marker can survive after a required hunk is reverted.
find_package(Git REQUIRED)
function(usbpods_require_sdk_patch library_path patch_name)
    set(patch "${CMAKE_CURRENT_SOURCE_DIR}/sdk-patches/${patch_name}")
    set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${patch}")
    file(STRINGS "${patch}" patched_files REGEX "^diff --git a/")
    foreach(file IN LISTS patched_files)
        string(REGEX REPLACE "^diff --git a/(.*) b/.*$" "\\1" file "${file}")
        set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${library_path}/${file}")
    endforeach()

    if(NOT IS_DIRECTORY "${library_path}")
        message(FATAL_ERROR "SDK library for ${patch_name} is missing. See sdk-patches/README.md.")
    endif()
    get_filename_component(library_root "${library_path}" REALPATH BASE_DIR "${CMAKE_CURRENT_SOURCE_DIR}")
    get_filename_component(library_parent "${library_root}" DIRECTORY)
    # An exported library inside an unrelated checkout must use its own root.
    execute_process(
        COMMAND "${CMAKE_COMMAND}" -E env "GIT_CEILING_DIRECTORIES=${library_parent}"
                "${GIT_EXECUTABLE}" apply --reverse --check "${patch}"
        WORKING_DIRECTORY "${library_root}"
        RESULT_VARIABLE patch_status
        ERROR_VARIABLE patch_error)
    if(NOT patch_status STREQUAL "0")
        message(FATAL_ERROR
            "${library_path} is missing required changes from ${patch_name}. "
            "See sdk-patches/README.md.\n${patch_error}")
    endif()
endfunction()
usbpods_require_sdk_patch("${PICO_BTSTACK_PATH}" btstack-usbpods.patch)
usbpods_require_sdk_patch("${PICO_TINYUSB_PATH}" tinyusb-usbpods.patch)


#LDAC https://github.com/EHfive/ldacBT
add_subdirectory(3rd-party/ldacBT)

# ---- LHDC V5 (Savitech) â€” Rust encoder core, built by cargo ---------------
# The crate (3rd-party/lhdcv5, AOSP Rust reimplementation, usbpods no_std
# port) produces a staticlib for the SOFT-FLOAT-ABI target: the pico-sdk
# compiles -mfloat-abi=softfp and an eabihf archive refuses to link.
find_program(CARGO_EXECUTABLE cargo PATHS $ENV{HOME}/.cargo/bin REQUIRED)
set(LHDCV5_DIR ${CMAKE_CURRENT_LIST_DIR}/3rd-party/lhdcv5)
set(LHDCV5_LIB ${LHDCV5_DIR}/target/thumbv8m.main-none-eabi/release/liblhdcv5.a)
file(GLOB_RECURSE LHDCV5_RS_SOURCES ${LHDCV5_DIR}/src/*.rs)
add_custom_command(
    OUTPUT ${LHDCV5_LIB}
    COMMAND ${CARGO_EXECUTABLE} build --release --lib --target thumbv8m.main-none-eabi
    WORKING_DIRECTORY ${LHDCV5_DIR}
    DEPENDS ${LHDCV5_RS_SOURCES} ${LHDCV5_DIR}/Cargo.toml
    COMMENT "cargo: liblhdcv5.a (LHDC V5 Rust encoder, thumbv8m soft-float ABI)")
add_custom_target(lhdcv5_rust DEPENDS ${LHDCV5_LIB})


# FDK-AAC (encoder only)
set(FDK_DIR ${CMAKE_CURRENT_LIST_DIR}/3rd-party/fdk-aac)
set(FDK_BUILD_DIR ${CMAKE_BINARY_DIR}/fdk-aac)


add_subdirectory(${FDK_DIR} ${FDK_BUILD_DIR})
target_compile_definitions(fdk-aac PUBLIC FDK_ARM_ARCH)
option(TERMINAL_FAST_AUDIO_RAM "Experimental SRAM placement of measured hot AAC routines" OFF)
option(TERMINAL_AUDIO_STAGE_TIMING "Temporary AAC/SBR stage timing diagnostics" OFF)
target_compile_definitions(fdk-aac PRIVATE
    FDK_TERMINAL_PICO_BUILD=1
    TERMINAL_FAST_AUDIO_RAM=$<BOOL:${TERMINAL_FAST_AUDIO_RAM}>
    TERMINAL_AUDIO_STAGE_TIMING=$<BOOL:${TERMINAL_AUDIO_STAGE_TIMING}>)


# Add executable.
# The device always exposes TWO USB configurations (UAC2 + UAC1). Hosts pick
# the first by default; this option flips the order so legacy hosts (consoles,
# KVMs) get UAC1 as configuration 1: cmake -B build-uac1 -DUSB_UAC1_FIRST=ON
option(USB_UAC1_FIRST "UAC1 as the default (first) USB configuration" OFF)

# ---- build variant --------------------------------------------------------
# This tree builds the open-source firmware. Optional vendor add-ons may be
# dropped in at private/; when they are absent (the normal case) the build
# simply proceeds without them.
option(USBPODS_LITE "Build the open-source variant" OFF)
if(NOT EXISTS ${CMAKE_CURRENT_LIST_DIR}/private/full.cmake)
    set(USBPODS_LITE ON)
    message(STATUS "usbpods: building the open-source variant")
endif()
if(USBPODS_LITE)
    set(USBPODS_VARIANT_SOURCES      src/lite_stubs.c)
    set(USBPODS_VARIANT_INCLUDE_DIRS "")
    # target-wide: tusb_config.h and the descriptors read it (HAVE_AAC_FDK rule)
    set(USBPODS_VARIANT_DEFINES      USBPODS_LITE=1)
    set(USBPODS_OUT_NAME    USBPods_Pico2W_Lite)
    set(USBPODS_CHANNEL_DIR lite)   # never feeds the dev/production updaters
    message(STATUS "usbpods variant: LITE")
else()
    include(${CMAKE_CURRENT_LIST_DIR}/private/full.cmake)
    message(STATUS "usbpods variant: FULL")
endif()

add_executable(${PROJECT_NAME}
    src/btstack/btstack_aacp.c
    src/btstack/aacp_mic_dec.c
    src/terminal.c
    src/main.c
    src/console.c
    src/settings.c
    src/resamp44.c
    src/pico_w_led.c
    src/btstack/btstack_avdtp_source.c
    src/btstack/codec/codec_sbc.c
    src/btstack/codec/codec_aac.c
    src/btstack/codec/codec_ldac.c
    src/btstack/codec/codec_aaceld.c
    src/btstack/codec/codec_registry.c
    src/btstack/btstack_hci.c
    src/btstack/btstack_hfp_battery.c
    src/tinyusb/uac.c
    src/tinyusb/uac1_device.c
    src/tinyusb/usb_serial.c
    src/tinyusb/usb_descriptors.c
    src/btstack/codec/codec_lhdc.c
    3rd-party/lhdcv5/src/lhdcv5BT_enc.c
    ${USBPODS_VARIANT_SOURCES}
)
set_target_properties(${PROJECT_NAME} PROPERTIES OUTPUT_NAME ${USBPODS_OUT_NAME})
# ---- opt-in Pico 2 W XIP experiment ---------------------------------------
option(TERMINAL_PICO2W_FAST_XIP "Experimental Pico 2 W SDK boot2 flash divider 2" OFF)
if(TERMINAL_PICO2W_FAST_XIP)
    if(NOT PICO_BOARD STREQUAL "pico2_w")
        message(FATAL_ERROR "TERMINAL_PICO2W_FAST_XIP requires PICO_BOARD=pico2_w; other boards retain their flash setup")
    endif()
    # boot2 is a separate executable: firmware target definitions alone do
    # not configure its assembly. Keep bs2_default and other targets intact.
    pico_define_boot_stage2(terminal_pico2w_fast_xip "${PICO_BOOT_STAGE2_DIR}/boot2_w25q080.S")
    target_compile_definitions(terminal_pico2w_fast_xip PRIVATE
        PICO_FLASH_SPI_CLKDIV=2 PICO_FLASH_SPI_RXDELAY=2)
    pico_set_boot_stage2(${PROJECT_NAME} terminal_pico2w_fast_xip)
    # CRT0 runs this setup and copies it to BOOTRAM before main, so both the
    # BOOTSEL restore copy and SDK flash command restore inherit this setup.
    target_compile_definitions(${PROJECT_NAME} PRIVATE
        TERMINAL_PICO2W_FAST_XIP=1
        PICO_EMBED_XIP_SETUP=1 PICO_FLASH_SPI_CLKDIV=2 PICO_FLASH_SPI_RXDELAY=2)
endif()
# ---- end Pico 2 W XIP experiment -----------------------------------------
# Apple SDP identity and the microphone/control channel are independent.
# An Apple identity can invite host behavior we do not implement; AACP works
# with the ordinary Bluetooth identity on the tested AirPods Pro 3.
# Keep the old diagnostic option as the default for identity ONLY. Disabling
# it must no longer remove the microphone.
option(TERMINAL_APPLE_EXTENSIONS "Legacy default for Apple Device ID (not microphone support)" OFF)
option(TERMINAL_APPLE_DEVICE_ID "Advertise Apple Device ID in SDP" ${TERMINAL_APPLE_EXTENSIONS})
option(TERMINAL_AACP_ENABLED "Enable AirPods control and microphone channel" ON)
option(TERMINAL_MIC_CORE1_WORKER "Experimental dedicated Core 1 microphone decoder" OFF)
set(TERMINAL_MIC_CORE1_STACK_BYTES 12288 CACHE STRING "Experimental mic worker SRAM stack reservation")
if(TERMINAL_MIC_CORE1_STACK_BYTES LESS 2048 OR TERMINAL_MIC_CORE1_STACK_BYTES GREATER 12288)
    message(FATAL_ERROR "TERMINAL_MIC_CORE1_STACK_BYTES must be 2048..12288")
endif()
if(TERMINAL_MIC_CORE1_WORKER AND NOT TERMINAL_MIC_CORE1_STACK_BYTES EQUAL 12288)
    message(FATAL_ERROR "The Core 1 mic decoder requires 12288 stack bytes; measured use exceeds 7.5 KiB")
endif()
math(EXPR _TERMINAL_MIC_STACK_REMAINDER "${TERMINAL_MIC_CORE1_STACK_BYTES} % 8")
if(NOT _TERMINAL_MIC_STACK_REMAINDER EQUAL 0)
    message(FATAL_ERROR "TERMINAL_MIC_CORE1_STACK_BYTES must be a multiple of 8")
endif()
target_compile_definitions(${PROJECT_NAME} PRIVATE
    TERMINAL_APPLE_EXTENSIONS=$<BOOL:${TERMINAL_APPLE_EXTENSIONS}>
    TERMINAL_APPLE_DEVICE_ID=$<BOOL:${TERMINAL_APPLE_DEVICE_ID}>
    TERMINAL_AACP_ENABLED=$<BOOL:${TERMINAL_AACP_ENABLED}>
    TERMINAL_MIC_CORE1_WORKER=$<BOOL:${TERMINAL_MIC_CORE1_WORKER}>
    TERMINAL_FAST_AUDIO_RAM=$<BOOL:${TERMINAL_FAST_AUDIO_RAM}>
    TERMINAL_AUDIO_STAGE_TIMING=$<BOOL:${TERMINAL_AUDIO_STAGE_TIMING}>
    TERMINAL_MIC_CORE1_STACK_BYTES=${TERMINAL_MIC_CORE1_STACK_BYTES}
    $<$<BOOL:${TERMINAL_MIC_CORE1_WORKER}>:PICO_FLASH_ASSERT_ON_UNSAFE=0>)
if(TERMINAL_MIC_CORE1_WORKER)
    # The SDK inlines FIFO pop into its lockout handshake at -O3. Intercept
    # its external wait helper only while our own IRQ-masked handshake runs.
    target_link_options(${PROJECT_NAME} PRIVATE "LINKER:--wrap=best_effort_wfe_or_timeout")
endif()

if (USB_UAC1_FIRST)
    target_compile_definitions(${PROJECT_NAME} PRIVATE USB_UAC1_FIRST=1)
endif()
if(USBPODS_VARIANT_DEFINES)
    target_compile_definitions(${PROJECT_NAME} PRIVATE ${USBPODS_VARIANT_DEFINES})
endif()
if(USBPODS_VARIANT_INCLUDE_DIRS)
    target_include_directories(${PROJECT_NAME} PRIVATE ${USBPODS_VARIANT_INCLUDE_DIRS})
endif()


# Including header files directly from project directory
target_include_directories(${PROJECT_NAME} PRIVATE
    ${CMAKE_CURRENT_LIST_DIR}
)


target_include_directories(${PROJECT_NAME} PRIVATE
        3rd-party/ldacBT/libldac/inc
        3rd-party/ldacBT/libldac/abr/inc
        3rd-party/fdk-aac
        3rd-party/lhdcv5/include
)


# Link the Project to extra libraries
target_link_libraries(${PROJECT_NAME}
pico_stdlib
pico_btstack_ble
pico_btstack_classic
pico_btstack_cyw43
pico_cyw43_arch_threadsafe_background
pico_btstack_sbc_encoder
pico_btstack_sbc_decoder
pico_multicore
tinyusb_device
tinyusb_board
pico_bootrom
pico_stdio_uart
fdk-aac
ldacBT_enc
ldacBT_abr
${LHDCV5_LIB}
)

add_dependencies(${PROJECT_NAME} lhdcv5_rust)

target_compile_definitions(${PROJECT_NAME} PRIVATE
    # FDK-AAC available: gates the AAC-LC and AAC-ELD source paths. MUST be
    # target-wide â€” it used to be a #define inside btstack_avdtp_source.c,
    # and the codec split left src/btstack/codec/codec_aac.c blind to it, so
    # the AAC stream endpoint was never created and every AAC-LC headset
    # silently fell back to SBC.
    HAVE_AAC_FDK
    CYW43_LWIP=0
    PICO_FLASH_ASSUME_CORE1_SAFE=$<NOT:$<BOOL:${TERMINAL_MIC_CORE1_WORKER}>>
    # OOM = malloc returns NULL (FDK bails cleanly, relay prints an error)
    # instead of a device-rebooting panic mid-stream.
    PICO_MALLOC_PANIC=0
    # Route every SDK/TinyUSB panic() into the scratch-register forensics
    # (main.c usbpods_panic) â€” stock panic breakpoints into a mute hardfault.
    PICO_PANIC_FUNCTION=usbpods_panic
    # The whole BTstack run loop (incl. FDK ENCODE and the relay's inline
    # AAC DECODE) executes in the cyw43 background IRQ on the core-0 stack.
    # At the old 4 KB (SCRATCH_Y bank) the first LATM decode hardfaulted
    # deterministically (the reason the AAC sink SEP was parked): FDK's
    # CAacDecoder_DecodeFrame carried a ~34.5 KB entry frame from the CCE
    # parse branch's stack locals â€” now excised in our fdk (frame ~1 KB).
    # 24 KB covers IRQ-context decode (BTstack depth + decoder callees)
    # with generous margin while leaving the heap its ~80 KB config-time
    # headroom. Relocated to top of main RAM by memmap_bigstack.ld; main.c
    # arms MSPLIM so any overflow faults loudly instead of chewing heap.
    PICO_STACK_SIZE=0x6000
    # OFF retains the SDK's original scratch-X reservation. ON supplies one
    # stack across the last 4 KiB main SRAM and both scratch banks; avoid an
    # additional SDK stack that the custom launcher never uses.
    PICO_CORE1_STACK_SIZE=$<IF:$<BOOL:${TERMINAL_MIC_CORE1_WORKER}>,0,0x1000>

    # must enable on rp2040 & 330kbps(MQ)
    #LDAC_SOFT_FLOAT=OFF
)



# Core-0 stack at top of main RAM instead of the 4 KB SCRATCH_Y bank
# (see PICO_STACK_SIZE above). Copy of the SDK's rp2350 memmap_default.ld
# with changes marked "usbpods:".
pico_set_linker_script(${PROJECT_NAME} ${CMAKE_CURRENT_LIST_DIR}/src/memmap_bigstack.ld)

# Export binaries like hex, bin, and uf2 files.
# Blocking UART stdio stalls the shared BT/audio core per printed char â€”
# console lives on the non-blocking USB CDC driver (usb_serial.c) instead.
pico_enable_stdio_uart(${PROJECT_NAME} 0)

# Version -> picotool info + latest.json. src/version.h is the source of
# truth unless the variant already provided USBPODS_VERSION_NAME/CODE (then
# the same values are fed to the compiler; version.h's defaults step aside).
if(DEFINED USBPODS_VERSION_NAME AND DEFINED USBPODS_VERSION_CODE)
    set(_V_NAME "${USBPODS_VERSION_NAME}")
    set(_V_CODE "${USBPODS_VERSION_CODE}")
    target_compile_definitions(${PROJECT_NAME} PRIVATE
        USBPODS_VERSION_NAME=\"${_V_NAME}\"
        USBPODS_VERSION_CODE=${_V_CODE})
else()
    file(STRINGS src/version.h _V_NAME REGEX "USBPODS_VERSION_NAME")
    file(STRINGS src/version.h _V_CODE REGEX "USBPODS_VERSION_CODE")
    string(REGEX REPLACE ".*\"(.*)\".*" "\\1" _V_NAME "${_V_NAME}")
    string(REGEX REPLACE ".*CODE +([0-9]+).*" "\\1" _V_CODE "${_V_CODE}")
endif()
if(USBPODS_LITE)
    set(_V_VARIANT "-lite")
else()
    set(_V_VARIANT "")
endif()
pico_set_program_version(${PROJECT_NAME} "${_V_NAME}${_V_VARIANT}+${_V_CODE}")

# web update channel: the page checks latest.json against the device's version
# code. Each channel is an INDEPENDENT update stream â€” opt/dev/ feeds
# dev-webui, opt/production/ feeds webui (see webui-usbpods/README.md). A build
# only ever writes its own channel, so a dev build can never become the
# production update.
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS src/version.h)
set(USBPODS_STAGE_DIR "${CMAKE_CURRENT_LIST_DIR}/opt/${USBPODS_CHANNEL_DIR}")
set(USBPODS_BUILD_MANIFEST "${CMAKE_CURRENT_BINARY_DIR}/usbpods-latest.json")
file(GENERATE OUTPUT "${USBPODS_BUILD_MANIFEST}"
     CONTENT "{\"name\":\"${_V_NAME}\",\"code\":${_V_CODE}}\n")

pico_add_extra_outputs(${PROJECT_NAME})

set(USBPODS_RAW_UF2 "${CMAKE_CURRENT_BINARY_DIR}/${USBPODS_OUT_NAME}.uf2")
set(USBPODS_STAGED_INPUT "${USBPODS_RAW_UF2}")
if(NOT USBPODS_CHANNEL_DIR STREQUAL "lite")
    # Updaters must receive the same settings-safe UF2 as a manual install.
    find_program(NODE_EXECUTABLE node REQUIRED)
    set(USBPODS_PREPARER "${CMAKE_CURRENT_SOURCE_DIR}/tools/prepare-uf2.mjs")
    set(USBPODS_STAGED_INPUT "${CMAKE_CURRENT_BINARY_DIR}/usbpods-update.uf2")
    set_property(TARGET ${PROJECT_NAME} APPEND PROPERTY LINK_DEPENDS
                 "${USBPODS_PREPARER}" "${CMAKE_CURRENT_SOURCE_DIR}/dashboard/uf2.js")
    add_custom_command(TARGET ${PROJECT_NAME} POST_BUILD
        COMMAND "${CMAKE_COMMAND}" -E rm -f "${USBPODS_STAGED_INPUT}"
        COMMAND "${NODE_EXECUTABLE}" "${USBPODS_PREPARER}"
                "${USBPODS_RAW_UF2}" "${USBPODS_STAGED_INPUT}"
        VERBATIM)
endif()

# Stage the UF2 for the web updater. MUST come AFTER pico_add_extra_outputs:
# POST_BUILD commands run in addition order, and the UF2 is itself produced
# by a POST_BUILD step â€” registering the copy earlier shipped every build's
# PREDECESSOR ("the fw version did not change" after a web update).
add_custom_command(TARGET ${PROJECT_NAME} POST_BUILD
    COMMAND "${CMAKE_COMMAND}" -E make_directory "${USBPODS_STAGE_DIR}"
    COMMAND "${CMAKE_COMMAND}" -E copy
            "${USBPODS_STAGED_INPUT}"
            "${USBPODS_STAGE_DIR}/${USBPODS_OUT_NAME}.uf2"
    # Advertise the version only after the UF2 has been staged successfully.
    COMMAND "${CMAKE_COMMAND}" -E copy
            "${USBPODS_BUILD_MANIFEST}" "${USBPODS_STAGE_DIR}/latest.json"
    COMMENT "staging UF2 and manifest in opt/${USBPODS_CHANNEL_DIR}/"
    VERBATIM)

# ...and straight on into the web bundle. opt/ stays as the staging area, but
# the opt/ -> public/ hop used to be a manual `cp` from the README, which is
# how both shipped UF2s ended up matching no build in this tree. Registered
# after the staging copy above because POST_BUILD commands run in addition
# order. `lite` publishes nothing: it feeds no updater.
set(USBPODS_PUBLISHER ${CMAKE_CURRENT_LIST_DIR}/../webui-usbpods/tools/publish-fw.py)
if(NOT USBPODS_CHANNEL_DIR STREQUAL "lite")
    if(EXISTS ${USBPODS_PUBLISHER})
        add_custom_command(TARGET ${PROJECT_NAME} POST_BUILD
            COMMAND python3 ${USBPODS_PUBLISHER}
                    --board pico2w --channel ${USBPODS_CHANNEL_DIR}
                    --from "${USBPODS_STAGE_DIR}"
                    --version-name ${_V_NAME} --version-code ${_V_CODE}
            VERBATIM)
    else()
        message(WARNING "usbpods: webui checkout not found - this UF2 will NOT "
                        "be published (expected ${USBPODS_PUBLISHER})")
    endif()
endif()
