"""Observe real AMP wire arrivals across the same eight-second OFF/ON/OFF sample.

Explicit live use opens USBPods WASAPI render/capture and the selected serial
port. Capture audio is discarded. Only metadata is saved. No pairing, reconnect,
codec, endpoint volume, default-device or persistent setting is changed.
--self-test never opens audio or serial. It needs only the standard library.
"""
import argparse
import contextlib
import datetime
import hashlib
import importlib.util
import json
from pathlib import Path
import threading
import time
import wave

COUNTERS = ('wire_audio_sdus', 'wire_audio_bytes', 'wire_audio_aus',
            'wire_malformed_sdus', 'wire_while_inactive_sdus',
            'wire_after_stop_sdus', 'remote_stop_requests', 'disconnect_confirms',
            'connect_accepts', 'connect_rejects', 'acks_sent', 'ack_send_failures',
            'off_cleanup_stops_sent')


def wire_delta(before, after):
    first, last = before.get('amp'), after.get('amp')
    if not isinstance(first, dict) or not isinstance(last, dict):
        raise RuntimeError('Unknown wire state: firmware AMP metadata missing')
    for snapshot in (first, last):
        if any(type(snapshot.get(k)) is not int or not 0 <= snapshot[k] <= 0xffffffff
               for k in ('channel_generation', 'mic_generation') + COUNTERS):
            raise RuntimeError('Unknown wire state: incomplete or invalid AMP metadata')
    if any(first[k] != last[k] for k in ('channel_generation', 'mic_generation')):
        raise RuntimeError('AMP channel/intent changed during observation')
    try:
        return {k: (int(last[k]) - int(first[k])) & 0xffffffff for k in COUNTERS}
    except (KeyError, TypeError, ValueError) as error:
        raise RuntimeError('Unknown wire state: incomplete AMP metadata') from error


def phase_result(before, after, enabled):
    delta = wire_delta(before, after)
    if not after.get('connected') or not after.get('playing') or not after.get('aacp'):
        raise RuntimeError('Playback/AACP disconnected during observation')
    if not after.get('route_policy', {}).get('media_allowed'):
        raise RuntimeError('Playback route yielded during observation')
    if after.get('mic_enabled') != int(enabled) or bool(after.get('mic_active')) != enabled:
        raise RuntimeError('Local microphone gate did not hold the requested state')
    valid = (delta['wire_audio_sdus'] > 0 and delta['wire_audio_aus'] > 0) if enabled else delta['wire_audio_sdus'] == 0
    return {'wire_delta': delta, 'wire_state_verified': valid,
            'wire_state': ('audio_arriving' if enabled else 'no_audio_arrivals') if valid else 'unexpected_arrivals_or_silence',
            'amp_phase_after': after['amp'].get('phase'),
            'remote_hold_after': after['amp'].get('remote_hold'),
            'last_wire_age_ms': after['amp'].get('last_wire_age_ms')}


def self_test():
    sample = {'amp': {k: 0 for k in COUNTERS}}
    sample['amp'].update(channel_generation=1, mic_generation=2)
    before = json.loads(json.dumps(sample)); after = json.loads(json.dumps(sample))
    before['amp']['wire_audio_sdus'] = 0xffffffff
    after['amp']['wire_audio_sdus'] = 1
    assert wire_delta(before, after)['wire_audio_sdus'] == 2
    for value in ({}, {'amp': None}, {'amp': {}}, {'amp': {'channel_generation': 3}},
                  {'amp': {k: 0 for k in COUNTERS}}):
        try: wire_delta(sample, value)
        except RuntimeError: pass
        else: raise AssertionError('Missing/stale AMP state must remain unknown')
    state = {**sample, 'connected': 1, 'playing': 1, 'aacp': 1,
             'route_policy': {'media_allowed': True}, 'mic_enabled': 0, 'mic_active': 0}
    assert phase_result(state, state, False)['wire_state_verified']
    assert not phase_result({**state, 'mic_enabled': 1, 'mic_active': 1},
                            {**state, 'mic_enabled': 1, 'mic_active': 1}, True)['wire_state_verified']
    print('AMP wire harness: wrap, missing metadata, stale generations and OFF/ON evidence passed')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--self-test', action='store_true')
    parser.add_argument('--port', default='COM7')
    parser.add_argument('--reference', type=Path)
    parser.add_argument('--out', type=Path)
    parser.add_argument('--settle', type=float, default=5)
    args = parser.parse_args()
    if args.self_test:
        self_test(); return 0
    if not args.reference or not args.out or args.settle < 3:
        parser.error('live use requires --reference, --out and --settle >= 3')
    # Validate every file/dependency before opening any endpoint or serial port.
    with wave.open(str(args.reference), 'rb') as source:
        if (source.getframerate(), source.getnchannels(), source.getsampwidth()) != (48000, 2, 2):
            raise ValueError('Reference must be 48kHz stereo PCM16')
        raw = source.readframes(8 * 48000)
    if len(raw) != 8 * 48000 * 4:
        raise ValueError('Reference must contain at least eight seconds')
    import numpy as np
    import sounddevice as sd
    spec = importlib.util.spec_from_file_location('amp_host_loopback', Path(__file__).with_name('test-host-loopback.py'))
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    samples = np.frombuffer(raw, dtype='<i2').reshape(-1, 2).astype(np.float32) * (.6 / 32768)
    devices = sd.query_devices()
    def endpoint(direction):
        matches = [i for i, device in enumerate(devices) if 'USBPods' in device['name']
                   and device['max_' + direction + '_channels']
                   and sd.query_hostapis(device['hostapi'])['name'] == 'Windows WASAPI']
        if len(matches) != 1: raise RuntimeError('Requires exactly one USBPods WASAPI ' + direction)
        return matches[0]
    output, capture = endpoint('output'), endpoint('input')
    gate = None
    original_signal = None
    log_lock, playback_lock = threading.Lock(), threading.Lock()
    playback = {'position': len(samples), 'rendered': 0}
    played = threading.Event()
    faults = {'output_underflows': 0, 'input_overflows': 0}
    results, original_amp = [], None
    with args.out.open('x', encoding='utf-8') as log:
        def emit(kind, **data):
            if kind == 'pico_log': return  # never persist arbitrary firmware/boot text
            line = json.dumps({'utc': datetime.datetime.now(datetime.timezone.utc).isoformat(), 'kind': kind, **data})
            with log_lock:
                log.write(line + '\n'); log.flush()
                print(line, flush=True)
        def render(out, frames, _info, status):
            faults['output_underflows'] += int(bool(status.output_underflow))
            out.fill(0)
            with playback_lock:
                position = playback['position']; count = min(frames, len(samples) - position)
                if count > 0:
                    out[:count] = samples[position:position+count]
                    playback['position'] += count; playback['rendered'] += count
                    if playback['position'] == len(samples): played.set()
        def discard(_data, _frames, _info, status):
            faults['input_overflows'] += int(bool(status.input_overflow))
        def status():
            gate.state.pop('amp', None)  # a previous report cannot impersonate fresh wire telemetry
            current = gate.command('status')
            wire_delta(current, current)
            return current
        try:
            gate = module.PicoMicGate(args.port, emit)
            initial = status(); original_signal = initial.get('test_signal')
            if original_signal not in (0, 1): raise RuntimeError('Missing test_signal restoration state')
            original_amp = initial['amp']
            emit('initial', status=initial, reference_pcm_sha256=hashlib.sha256(raw).hexdigest(),
                 reference_frames=len(samples), gain=.6, input_audio_saved=False)
            gate.command('set test_signal 0')
            media = sd.WasapiSettings(exclusive=False)
            media._streaminfo.streamCategory = sd._lib.eAudioCategoryMedia
            with contextlib.ExitStack() as stack:
                stack.enter_context(sd.OutputStream(device=output, samplerate=48000, channels=2, dtype='float32', callback=render, extra_settings=media))
                stack.enter_context(sd.InputStream(device=capture, samplerate=48000, channels=1, dtype='float32', callback=discard, extra_settings=sd.WasapiSettings(exclusive=False)))
                for phase, enabled in (('off_before', False), ('on', True), ('off_after', False)):
                    gate.command('set mic_enabled ' + str(int(enabled)))
                    emit('settling', phase=phase, seconds=args.settle)
                    deadline = time.monotonic() + args.settle
                    while time.monotonic() < deadline: time.sleep(min(.1, max(0, deadline-time.monotonic())))
                    before = status()
                    if before.get('mic_enabled') != int(enabled) or bool(before.get('mic_active')) != enabled:
                        raise RuntimeError('Mic did not settle; inspect AMP rejection/remote hold instead of forcing ownership')
                    if before.get('test_signal') != 0: raise RuntimeError('Firmware synthetic signal remained enabled')
                    old_faults = dict(faults)
                    played.clear()
                    with playback_lock: playback['position'] = 0; playback['rendered'] = 0
                    emit('reference_started', phase=phase, status=before)
                    deadline = time.monotonic() + 12
                    while not played.wait(.9):
                        now = status(); wire_delta(before, now)
                        emit('wire_sample', phase=phase, status=now)
                        if time.monotonic() >= deadline: raise RuntimeError('Reference render did not complete')
                    # Account for the final host callback reaching USB/Bluetooth without extending settling.
                    time.sleep(.3)
                    after = status()
                    result = phase_result(before, after, enabled)
                    result.update(phase=phase, reference_frames=playback['rendered'],
                                  stream_fault_delta={k: faults[k]-old_faults[k] for k in faults})
                    if playback['rendered'] != len(samples): raise RuntimeError('Incomplete reference playback')
                    results.append(result); emit('phase_result', **result, before=before, after=after)
                final = status()
                remote_stops = (final['amp']['remote_stop_requests'] - original_amp['remote_stop_requests']) & 0xffffffff
                emit('summary', phases=results, actual_remote_stop_observed=bool(remote_stops),
                     remote_stop_requests_delta=remote_stops, faults=faults,
                     all_wire_states_verified=all(r['wire_state_verified'] for r in results))
        finally:
            if gate is not None:
                try:
                    if original_signal is not None: gate.command('set test_signal ' + str(original_signal))
                finally: gate.close()
    return 0 if len(results) == 3 and all(r['wire_state_verified'] and not any(r['stream_fault_delta'].values()) for r in results) else 1


if __name__ == '__main__':
    raise SystemExit(main())
