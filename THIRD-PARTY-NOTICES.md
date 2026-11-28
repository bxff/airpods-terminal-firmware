# Licensing and acknowledgments

AirPods Terminal is based on [USBPods-Pico2W](https://github.com/wasdwasd0105/USBPods-Pico2W/tree/6286ab1618ec1143d828b1fc377d8e22c449e567). The following acknowledgments and notices accompany the upstream firmware and bundled libraries. The Pico build includes the [Third-Party Modified Version of the Fraunhofer FDK AAC Codec Library for Android](3rd-party/fdk-aac/README.USBPods.md).

## Acknowledgments

This project wouldn't have been possible without the foundational work of:

1. [tinyusb uac2_headset](https://github.com/hathach/tinyusb/tree/master/examples/device/uac2_headset): TinyUSB UAC2 headset demo
2. [a2dp_source_demo](https://github.com/bluekitchen/btstack/blob/master/example/a2dp_source_demo.c): BTstack's A2DP source demo
3. [avdtp_source_test.c](https://github.com/bluekitchen/btstack/tree/v1.5.4/test/pts): BTstack audio tests (SBC, AAC, aptX, LDAC)

## License

Copyright (C) 2023-2026 wasdwasd0105

The USBPods firmware in this repository is licensed under
**GPL-3.0-only** (see [LICENSE.txt](LICENSE.txt)), with an
[additional permission under GPLv3 section 7](LICENSE-EXCEPTIONS.md)
that allows building and distributing binaries linked against the
bundled codec libraries and the Pico SDK stack. Without that exception
a GPL firmware could not legally ship with FDK-AAC inside — read it
before redistributing binaries.

The commercial **USBPods Full** firmware is a separate product by the
same copyright holder and is not covered by this license.

Bundled third-party code keeps its own licenses:

- **BTstack** — comes with the pico-sdk under BlueKitchen's license terms
  for Raspberry Pi silicon
- **TinyUSB** — MIT
- **FDK-AAC** — Fraunhofer FDK AAC Codec Library for Android license
  (`3rd-party/fdk-aac/NOTICE`; GPL-incompatible on its own, covered by
  the linking exception)
- **LHDC V5 encoder** — AOSP-derived Rust reimplementation under the
  [Apache License 2.0](3rd-party/ldacBT/LICENSE). The port includes Kiss FFT
  under the terms reproduced in the [LHDC V5 notice](3rd-party/lhdcv5/NOTICE).

### libldac: https://android.googlesource.com/platform/external/libldac
```
 Copyright (C) 2013 - 2016 Sony Corporation

  Licensed under the Apache License, Version 2.0 (the "License");
  you may not use this file except in compliance with the License.
  You may obtain a copy of the License at

       http://www.apache.org/licenses/LICENSE-2.0

  Unless required by applicable law or agreed to in writing, software
  distributed under the License is distributed on an "AS IS" BASIS,
  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
  See the License for the specific language governing permissions and
  limitations under the License.
```

NOTICE
```
---------------
 Certification
---------------
   Taking the certification process is required to use LDAC in your products.
   For the detail of certification process, see the following URL:
      https://www.sony.net/Products/LDAC/aosp/

```

### ldacBT: https://github.com/EHfive/ldacBT
```
 Copyright 2018-2019 Huang-Huang Bao

  Licensed under the Apache License, Version 2.0 (the "License");
  you may not use this file except in compliance with the License.
  You may obtain a copy of the License at

       http://www.apache.org/licenses/LICENSE-2.0

  Unless required by applicable law or agreed to in writing, software
  distributed under the License is distributed on an "AS IS" BASIS,
  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
  See the License for the specific language governing permissions and
  limitations under the License.
```

### FDK AAC: https://github.com/mstorsjo/fdk-aac
See `3rd-party/fdk-aac/NOTICE` for the Fraunhofer FDK AAC license.
