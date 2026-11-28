# AirPods Terminal

Use AirPods as a USB headset with a Raspberry Pi Pico 2 W. Stereo playback and the AirPods microphone work together.

1. [Download the Pico 2 W firmware](https://github.com/bxff/airpods-terminal-firmware/releases/download/v1.0.12/AirPods-Terminal-1.0.12-pico2_w.uf2). Hold **BOOTSEL** while plugging in the board with a USB data cable. Release it when the **RP2350** drive appears, then copy the UF2 onto the drive. The Pico restarts.
2. Open the [dashboard](https://airpods.musaab.io/) in desktop Chrome or Edge. Select **Connect Pico** and choose its USB serial port.
3. In **Device**, choose an empty slot, put your AirPods in pairing mode and select **Pair New Headset**. Choose **USBPods Lite** as your computer’s sound output and microphone.

[Build and test](BUILD.md) · [Mac/PC handoff](tools/handoff/README.md) · [Releases](https://github.com/bxff/airpods-terminal-firmware/releases) · [Credits](THIRD-PARTY-NOTICES.md)
