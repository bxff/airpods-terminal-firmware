# Build for Raspberry Pi Pico 2 W

The v1.0.12 release includes the prepared UF2 tested on hardware, full project source, third-party notices and SHA-256 checksums. The build embeds a timestamp, so a local rebuild can produce different bytes.

## Toolchain

Install Git, CMake 3.21+, Ninja, Python 3, Arm GNU Toolchain 14.2.Rel1 for arm-none-eabi, Rust via rustup and Node.js 22.13+. Put the Arm toolchain’s bin directory on PATH. Run these commands from this checkout using a dedicated Pico SDK directory.

```sh
git clone --branch 2.1.1 --depth 1 --recurse-submodules https://github.com/raspberrypi/pico-sdk.git ../airpods-pico-sdk
export PICO_SDK_PATH="$(cd ../airpods-pico-sdk && pwd)"
git -C "$PICO_SDK_PATH/lib/btstack" apply "$PWD/sdk-patches/btstack-usbpods.patch"
git -C "$PICO_SDK_PATH/lib/tinyusb" apply "$PWD/sdk-patches/tinyusb-usbpods.patch"
rustup toolchain install 1.88.0
rustup target add --toolchain 1.88.0 thumbv8m.main-none-eabi
export RUSTUP_TOOLCHAIN=1.88.0
cmake --preset pico2w-release
cmake --build --preset pico2w-release
node tools/prepare-uf2.mjs build/USBPods_Pico2W_Lite.uf2 build/AirPods-Terminal-prepared.uf2
```

Use a fresh output name when repeating the preparation step. Flash the prepared file following the [setup instructions](README.md). Check the dashboard footer for firmware 1.0.12. The [SDK patch notes](sdk-patches/README.md) describe the Bluetooth and USB changes.

## Verify

```sh
node tests/test-uf2.mjs
python3 tests/test-handoff.py
python3 tools/test-seek-recovery.py
python3 tools/test-amp-wire.py --self-test
```

For a hardware smoke test, pair an available headset, play a familiar passage, open the USB microphone in a recording app, and play the same passage again. Check the playback codec and bitrate under Audio Status during both runs. If the microphone is missing, select **Device → USB Audio Mode → UAC2 + Microphone** and restart the Pico. For the measured AirPods profile, enable **AAC-ELD** under Codecs, reconnect, and select **320 kbps** under Performance when AAC-ELD is active.

On the qualified 1.0.12 image, Windows held 320 kb/s AAC-ELD with recording closed, open and closed again. Three on-device captures of the same synthetic reference yielded identical encoded playback bytes. The Pico also completed 48 seeks and ten playback reopens. Ear-level equivalence to the Mac and physical range recovery still need listening and range tests. The [handoff guide](tools/handoff/README.md#reproduce-a-hardware-round-trip) covers the separate two-computer test.
