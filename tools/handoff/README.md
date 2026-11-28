# Playback-assisted handoff (opt-in)

Start playback on either computer to request the paired AirPods. The Mac login
agent watches Core Audio on the Mac and the configured USBPods playback endpoint
on Windows. The Pico consumes the audio directly from Windows. The Mac sends
audio directly to the AirPods over its own Bluetooth connection.

Set `prefer_new_playback` to let a fresh player take over from an older stream
that is still running on the other computer. The old stream may continue on its
local output. If a verified Mac takeover interrupted an audible Windows player, the same player can reclaim the AirPods once Mac playback IO stops and the Mac is idle. Closing the Windows session, changing the Mac output, or losing observation clears this return. An idle PC stays idle. Simultaneous starts wait for an unambiguous winner. An open microphone or a Windows track gap cannot initiate a switch.
Before the Bluetooth link is ready, a Mac player may play on the previous
default (often the built-in speakers). After the PC takes over, an unpaused
Mac player can continue there. With the option off, a playing incumbent keeps the route. A manual Pico
Disconnect still requires an explicit Connect.

Mac handoff selects the physical AirPods output and checks that macOS can
change its system volume. When macOS keeps the physical device hidden after
Bluetooth reconnects, the coordinator normally leaves the current default in
place. Selecting the physical AirPods in Sound can publish it again. An optional
Sound selector can make that selection when macOS grants it Accessibility
permission. Older configurations with
`mac_handoff_output` enabled also follow this rule. The previous aggregate
fallback delivered audio but disabled the Mac volume slider and keyboard controls.

It reads playback metadata, not audio samples. It never opens microphone,
render or loopback streams and never pairs or scans. Mac IO activity can remain
active while an app is silent; those apps conservatively block a takeover and
may need an actual stop/start of their output stream. Windows continuing IO session identities remain latched across track gaps;
amplitude silence alone cannot generate another playback request. Zero-peak
active sessions are also treated as uncertain because software meters cannot prove
exclusive streams silent. Test the actual browser/player you use. No claim of
universal media-button/pause detection is made.

## Inspect and configure

The coordinator runs in the Mac user's session. Requirements: Python3, Swift
compiler for installation, existing passwordless noninteractive SSH alias to PC,
and PC Python with pycaw/comtypes/pyserial. The default coordinator uses the
existing SSH connection and needs Bluetooth access to the exact paired device.
Only the optional Sound selector below needs Accessibility permission.

Compile and inspect the Mac helper (these commands do not select a device):

```
swiftc -warnings-as-errors mac_host.swift -o mac-host -framework CoreAudio -framework IOBluetooth
./mac-host self-test
./mac-host list
```

`list` reports paired identities and CoreAudio output UIDs. Configure exact
identities; matching an approximate name is deliberately unsupported. An ACL
connection alone may not create an audio output. The physical AirPods output must become the adjustable default for success.
Copy `pc_host.py` to an app-owned PC directory and run with the existing PC venv:

```
python.exe pc_host.py list
python.exe pc_host.py probe --endpoint "EXACT USBPods render endpoint ID"
```

Create a user-only JSON file from this shape, replacing every placeholder:

```json
{
  "schema": 1,
  "enabled": false,
  "prefer_new_playback": true,
  "address": "AA:BB:CC:DD:EE:FF",
  "mac_output_uid": "EXACT AirPods CoreAudio output UID",
  "mac_helper": "/absolute/path/to/mac-host",
  "ssh_host": "pc",
  "pc_python": "C:/absolute/path/build-env/Scripts/python.exe",
  "pc_probe": "C:/absolute/path/pc_host.py",
  "pc_endpoint": "EXACT USBPods render endpoint ID",
  "port": "COM7"
}
```

The Pico needs `host_handoff_api:1` firmware with paired read-only `host_check`,
`host_return`, and `host_yield` nonce responses. Observer wire schema2 requires
exact identities, held IO identities and uncertainty fields; older/incomplete
observer reports fail closed. Its host commands are bound to the
configured paired address and a fresh nonce. The return command checks manual
hold atomically, so a status/Disconnect race cannot erase a manual hold. An old
generic serial ACK cannot authorize a handoff. Old firmware fails closed.

## First run and service lifecycle

From this directory:

```
python3 coordinator.py doctor --config /absolute/path/config.json
python3 coordinator.py run --dry-run --config /absolute/path/config.json
```

Dry run observes hosts and prints proposed actions; it opens no serial port and
never connects/releases/selects a route. Stop with Ctrl-C. Observer schema2 rejects missing identities, held-session or
uncertainty fields. A grant stays bound to its original requesting source; a
different running app cannot substitute after that source stops. `doctor --serial` is an
explicit short serial status probe; ordinary doctor is metadata-only.

After reviewing dry-run behavior, explicitly set `enabled:true`, then run the
foreground coordinator. It selects AirPods as Mac default output only after a
verified grant and a live physical output. A change to the default during
acquisition cancels the coordinator's selection, including when the AirPods
become the default through Sound or macOS. After selection it verifies the
current default and adjustable system volume. If validation fails, or when
returning to the PC or stopping, it restores the previous output only while the
default still matches the output it installed. After a verified Mac release reply, fresh
observations have up to three seconds to confirm audio release. A disconnected,
unselected route qualifies immediately. An idle Bluetooth control link can also
remain connected: two readings at least one second apart must show the exact
AirPods output absent and unselected, with no new or unknown Mac activity. If an older Mac stream was explicitly displaced, it may continue on the restored speakers. A
visible/selected output resets this confirmation. The helper reports which
evidence permitted return, rechecks the same requesting source throughout, and
never repeats the release while waiting. Probe deadlines fit the remaining
three-second budget. Input, volume, codecs and system-alert
output remain unchanged. This conditional check is not an OS-provided atomic
compare-and-swap against a concurrent click in System Settings.

To install for the current Mac user:

```
python3 coordinator.py install --config /absolute/path/config.json
python3 coordinator.py start
python3 coordinator.py status
python3 coordinator.py stop
python3 coordinator.py uninstall
```

Install copies the coordinator, helpers, verifier, and configuration, compiles
the Mac binary, and writes a user LaunchAgent. Start explicitly loads the
agent using the installed copy of the configuration. Subsequent logins load
the agent. Stop waits for its bounded current helper operation and requests shutdown
through its own lock-bound instance token, even during startup; it never kills an unrelated PID. It restores
only its own still-current output lease and does not change Bluetooth ownership.
Uninstall requires the coordinator stopped and retains configuration/diagnostics.
It removes the managed aggregate only after verifying its exact membership and
that it is idle and unselected. The aggregate can persist in Audio MIDI Setup
between handoffs.
The service has no crash respawn loop; start it again after inspecting an error.
Different --directory values still share one per-user/exact-device live lock.
The default directory is `~/Library/Application Support/AirPods Terminal Handoff`.
`--directory` can isolate a foreground evaluation and its output lease. If you
specify a custom directory at install time, pass the same directory to
`start`, `status`, `stop`, `uninstall` and `verify_playback.py`.

## Optional Sound selector on macOS

The normal handoff uses Core Audio directly. Leave this optional setting absent
if you prefer to pick the AirPods yourself whenever macOS hides the output.
With the setting present, a fresh Mac playback request that receives a paired
Pico yield may bring System Settings to the foreground and select one exact
paired Bluetooth output row. It requires the original player and default
output to remain unchanged at selection time. It verifies the configured
physical AirPods UID and writable system volume before recording a successful
handoff. If Sound has yet to show the exact row, the request expires. The
selector makes one selection attempt per playback request and then relies on
fresh playback to re-arm.

1. From `tools/handoff`, build the dedicated app into a stable location.

   ```sh
   sh build_sound_selector.sh "$HOME/Applications/AirPods Handoff Sound.app"
   ```

   To sign with your own development identity, set `HANDOFF_SIGNING_IDENTITY`
   when you run the build. Keep the bundle in the same location. If you
   rebuild or replace it, check its permission again.
2. In System Settings, go to **Privacy & Security → Accessibility**. Add
   **AirPods Handoff Sound.app** and enable its switch. This grants the dedicated
   app the ability to operate System Settings. The app only attempts to select
   the configured AirPods during a live, verified Mac handoff.
3. Stop the coordinator and add `mac_sound_selector` to its config. Use the
   exact absolute executable path printed by the build, including
   `Contents/MacOS/AirPods Handoff Sound`. Start the service and run `status`.
   The field `sound_selector` must say `trusted` in the service's status.
   The coordinator opens the signed selector through macOS LaunchServices so it
   acts under its own grant. The existing Mac host helper verifies Bluetooth
   peer identity separately. The selector itself needs only Accessibility.
4. Run the hardware round trip below. A successful fallback reports activation
   `sound_selector`. Repeat from a fresh Mac player after stopping the previous
   source. Check the current default, player routing and volume before calling
   the Mac leg successful. Remove `mac_sound_selector` and restart the service
   to disable the fallback. The app's Accessibility permission can then be
   removed in System Settings.

## What blocks an automatic return

- The peer has uncertain activity or cannot be observed freshly. With the default policy a playing peer also blocks the request.
- The Pico reports manual hold, a different saved headset, or unsupported firmware.
- The dashboard releases the Pico control port between commands and status polls. Expanding Device Logger reserves the port for continuous capture. Collapse the logger to allow automatic handoff again. An older dashboard or a separate serial app can still hold the port exclusively. The Windows helper briefly retries a busy open before sending a command.
- After Windows starts a new playback session, initial silence can last more than a second before the first audible samples. Once that same session requests the route, a brief silent meter reading pauses verification for up to 1.5 seconds. A different session, stopped IO or new activity on the other host cancels the request. After the Pico accepts a return, the helper waits within the original handoff deadline without restarting the transfer.
- A helper/SSH request fails or its report is stale, malformed or too large.
- The requesting stream stops, the finite request expires, or both route owners
  appear ambiguous. A retryable grant failure gets at most two attempts; loss of the original
  requesting source, unknown observations or identity changes cancel immediately.
  There is never an endless
  Connect loop. It needs a new playback episode after that budget is spent.

The live status file and service logs contain state transitions and counts,
not microphone samples, media titles or raw serial boot messages. `doctor`
reports exact identities for diagnosis. Do not share that identity output if
you prefer to keep device addresses private.

## Sleep and offline limits

The coordinator lives on the Mac. While the Mac sleeps it cannot observe and
arbitrate a PC return. Pico native boot reconnect/recovery is unchanged, so PC
boot with the Mac asleep still has its previous native behavior. Returning to
an already-quiet Pico after a handoff while the Mac is asleep is not guaranteed;
use existing manual Connect if needed. An unreachable PC similarly blocks new
coordinated Mac claims. Unreachable does not prove silent. Ordinary native OS
switching remains available, including devices outside these two hosts.

Wake/restart primes a new baseline; existing continuous playback does not count
as a new request. Unexpected Mac link loss suppresses that continuing playback
episode; a later observed idle→active edge can try again, without requiring a
permanent manual-resume flag for an ambiguous RF loss.

## Verification

Host-only checks, with no devices/probes:

```
python3 ../../tests/test-handoff.py
python3 ../../tests/test-host-route.py
./mac-host self-test
```

### Reproduce a hardware round trip

1. Start the installed coordinator and check that Windows uses **USBPods** as
   its default playback device. Use a player that follows the system output on
   the Mac. Keep a copy of the same WAV on both hosts. Choose a file long enough
   to cover the full verification window (60 seconds or longer). Collapse **Device Logger** in the updated dashboard. Disconnect older dashboards and close other serial apps.
2. With the AirPods playing on the PC, stop that test player. On the Mac run
   `python3 verify_playback.py mac --seconds 60`. After it prints “Armed”, start
   the WAV in the Mac player. The verifier waits for a **new** acquisition from
   this service instance, independently reads both hosts and checks that Pico
   media is disabled. The Mac must show a running source, the physical AirPods
   selected, and adjustable system volume. Pass `--mac-pid PID` to bind the
   check to a specific player.
3. Stop the Mac player. Arm `python3 verify_playback.py pc --seconds 60` on the
   Mac, then start the same WAV on Windows. Windows Media Player or PowerShell's
   `(New-Object System.Media.SoundPlayer 'C:\path\to\reference.wav').PlaySync()`
   uses the ordinary playback path. Keep it running until the verifier prints
   JSON. A pass needs a Windows source, the Mac off the AirPods route, and
   pair-bound firmware flags for connected, playing and media allowed.
4. Repeat both legs. To test preemption, enable `prefer_new_playback`, leave
   the incumbent playing, and start a new player on the other host. Give the
   incumbent at least one second of established playback before the new start.
   After each grant, watch for an unsolicited switch back from the still-open
   older stream. To test a refusal, use the dashboard's manual Disconnect and
   repeat a fresh PC start. Restore it with the normal Connect action afterward.

To test silently on the Mac, use a WAV full of digital zeroes. Mac demand uses
active IO and therefore detects a silent player. The Windows observer requires
a nonzero peak, so silence does not qualify as a Windows playback start.
For a player that is already running, collect a read-only snapshot with
`mac-host player-route "EXACT physical AirPods output UID" PID`. A result of
`paired_output_only: true` and `other_outputs: 0` means the player's running IO
was assigned exclusively to that AirPods device or its verified aggregate at
that instant. Collect separate readings before and after acquisition to detect
any initial playback on the laptop speakers.

### What each probe establishes

| Observation | What to check |
| --- | --- |
| Playback intent | Windows exposes active, unmuted sessions with measured peaks on the exact USB render endpoint. On the Mac, correlate the process PID and lifetime with running output IO. Core Audio can attribute an aggregate's player to the underlying physical device ID. |
| Mac audio route | Compare the system default UID with the paired output. A hidden Bluetooth device can still resolve by UID, be alive, and expose output streams. For the aggregate, verify the full membership, the active device ID and the live player. A highlighted row in Sound or a successful Bluetooth connection alone is insufficient. |
| Bluetooth transport | For a short Mac test, inspect the Bluetooth daemon's A2DP log for the exact paired peer, the headset's start confirmation, and suspension after stopping. The public aggregate can drive an endpoint that the native picker times out activating. |
| Pico audio route | Read the firmware's pair- and nonce-bound `host_check` after acquisition. An accepted return command precedes actual playback. Polling the serial port during acquisition can itself interfere with the grant. |
| Audio quality or crackle | Use the same reference WAV, repeatable seek positions and mic off/on/off intervals. Compare codec negotiation, packet sequence/timestamps, send gaps and mic units. These measure transport and timing. Perceived playback quality requires a listening comparison or a separate acoustic measurement. |

For a short native transport trace, run this on the Mac immediately after the
playback window. Match the paired peer locally and record elapsed times and
outcomes. Remove device addresses and account or process identifiers from any
shared excerpt.

```sh
/usr/bin/log show --last 90s --style compact --info --predicate 'process == "bluetoothd" AND category == "Server.A2DP" AND (eventMessage CONTAINS "Received confirm" OR eventMessage CONTAINS "Starting A2DP audio" OR eventMessage CONTAINS "suspended stream")'
```

The
[AMP wire test](../test-amp-wire.py) measures microphone audio units across
off/on/off windows. The [seek recovery test](../test-seek-recovery.py) exercises
the production recovery logic with controlled faults. Run
`python3 ../test-amp-wire.py --help` for the live inputs and self-test mode.

### Physical AirPods handoff on 28 November 2026

The background service on a MacBook Pro and Windows PC was tested with Pico firmware 1.0.12. Times begin when the new player starts and include independent verification of its destination. The Mac was authorized for the optional Sound selector.

| Starting state and destination | Observed time | Verification |
|---|---:|---|
| Visible physical AirPods output, new Mac player | 9.20 s | Core Audio selected the physical default, the player had one output, system volume was adjustable at 50%, and the Pico yielded playback. |
| Fresh Windows player after this Mac session | 15.14 s | Windows played through the paired Pico. The physical AirPods output became hidden on the Mac. |
| Hidden physical AirPods output, new Mac player | 21.29 s | The service automatically selected the AirPods in Sound. Four samples found the player's only output was the physical AirPods. System volume was adjustable at 50%. |
| Fresh Windows player after the hidden-output test | 18.76 s | The paired Pico resumed playback. macOS restored the built-in speakers with adjustable volume at 62.5%. |

With the older player still active, a new Mac player acquired the AirPods in 22.20 seconds. A repeat with a continuous, quiet Windows WAV took 23.70 seconds in the Mac direction and 15.86 seconds in the Windows direction. The older Mac player remained active and moved to the built-in speakers as the Pico began playing.

Two reverse-overlap trials using a repeating 100 ms Windows WAV did not confirm Pico playback before the requesting source expired. Both confirmed the Mac had released its route. Use a continuous WAV for the baseline and report short-loop results separately.

The selector may bring Sound settings to the foreground. The player can start on its previous output during the transfer.

### Earlier aggregate experiment, 19 November 2026

These timings describe the retired aggregate fallback. It passed the transport
checks below but failed the user-facing system volume check. Current Mac
acceptance also requires an adjustable physical default output. Use
`mac-host output-volume` for a read-only check.

On macOS 15.7.8 with Pico firmware 1.0.11, two consecutive round trips
from fresh playback confirmed the PC route in 11.6 and 11.5 seconds and the
Mac route in 8.4 and 8.5 seconds. Times run from test-player launch through
independent verification, so they include the observer's polling. The Mac's
physical output stayed hidden. Its Bluetooth daemon logged the headset's
confirmation to start A2DP streaming. A separate run with a silent reference
found the Mac player's only output device was the physical AirPods.

With playback still active on the losing host, ordinary Windows default-output
playback took over in 10.9 seconds, and a fresh Mac player took it back in
8.5 seconds while Windows was still rendering. Both times, the Pico and Mac
route checks agreed. The aggregate test also verified that the Mac's default
microphone remained the same. These are routing and transport measurements.
The experiment did not record the sound leaving the earbuds or speakers.
