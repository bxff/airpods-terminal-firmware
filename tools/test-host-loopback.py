"""Measure the Windows USBPods render mix during mic closed/open/closed phases.

HOST ONLY: WASAPI loopback precedes USB encoding, Bluetooth and the AirPods. It
cannot establish audible bud quality or end-to-end latency. A quiet synthetic
stereo signal (left 997Hz/right 1603Hz, peak <=0.02) remains active throughout.
Only JSON statistics are saved: no microphone or mixed-output PCM is persisted.
Other playing sessions invalidate a pure-signal THD interpretation. This tool
does not change endpoint volume, default roles or global communications policy.
The optional --pico-mic-toggle uses the serial gate while USB capture stays open.
Requires numpy, sounddevice, pycaw, comtypes; the Pico gate also needs pyserial.
"""
import argparse
import contextlib
import datetime
import json
import os
import signal
import struct
import subprocess
import sys
import threading
import time

import numpy as np

RATE = 48000
FREQUENCIES = (997, 1603)
AMPLITUDE = .02


def spectrum_metrics(pcm):
    """Coherent one-second synthetic bins; no assertion about acoustic THD."""
    if pcm.shape != (RATE, 2):
        raise ValueError('analysis requires exactly one second of stereo 48k PCM')
    transform = np.fft.rfft(pcm, axis=0)
    amplitude = 2 * np.abs(transform) / RATE
    result = []
    for channel, frequency in enumerate(FREQUENCIES):
        primary = float(amplitude[frequency, channel])
        harmonic = float(np.sqrt(sum(amplitude[k, channel] ** 2
                           for k in range(2 * frequency, RATE // 2, frequency))))
        tone_power = primary * primary / 2
        total_power = float(np.mean(pcm[:, channel] ** 2))
        residual = np.sqrt(max(0, total_power - tone_power))
        result.append({'channel': channel, 'marker_hz': frequency,
                       'marker_peak': primary,
                       'marker_gain_db': float(20 * np.log10(max(primary, 1e-15) / AMPLITUDE)),
                       'rms': float(np.sqrt(total_power)),
                       'peak': float(np.max(np.abs(pcm[:, channel]))),
                       'other_channel_marker_peak': float(amplitude[FREQUENCIES[1-channel], channel]),
                       'harmonic_to_marker_ratio': harmonic / max(primary, 1e-15),
                       'residual_rms': float(residual),
                       'residual_to_marker_rms': float(residual / max(primary / np.sqrt(2), 1e-15)),
                       'zero_run_frames_max': int(longest_zero_run(pcm[:, channel]))})
    return result


def longest_zero_run(samples):
    zero = np.abs(samples) < 1e-12
    boundaries = np.flatnonzero(np.diff(np.r_[False, zero, False].astype(np.int8)))
    return max(boundaries[1::2] - boundaries[::2], default=0)


def self_test():
    t = np.arange(RATE) / RATE
    pcm = np.column_stack([AMPLITUDE * np.sin(2*np.pi*f*t) for f in FREQUENCIES])
    pure = spectrum_metrics(pcm)
    assert all(abs(c['marker_gain_db']) < 1e-8 and c['harmonic_to_marker_ratio'] < 1e-10 for c in pure)
    attenuated = spectrum_metrics(pcm * .2)
    assert all(abs(c['marker_gain_db'] - 20*np.log10(.2)) < 1e-8 for c in attenuated)
    distorted = pcm.copy()
    distorted[:, 0] += .001 * np.sin(2*np.pi*2*FREQUENCIES[0]*t)
    assert abs(spectrum_metrics(distorted)[0]['harmonic_to_marker_ratio'] - .05) < 1e-8
    dropped = pcm.copy(); dropped[1000:1100] = 0
    assert all(c['zero_run_frames_max'] == 100 for c in spectrum_metrics(dropped))
    assert spectrum_metrics(pcm[:, ::-1])[0]['other_channel_marker_peak'] > .0199
    print('Host spectrum: coherent amplitude, attenuation, harmonic, 100-frame dropout and channel swap passed')


def renderer_child():
    """Own only the Media renderer; EOF/stop from parent closes its stream."""
    import sounddevice as sd
    indexes = [i for i,d in enumerate(sd.query_devices()) if 'USBPods' in d['name']
               and d['max_output_channels']
               and sd.query_hostapis(d['hostapi'])['name'] == 'Windows WASAPI']
    if len(indexes) != 1:
        raise RuntimeError('Renderer requires one USBPods WASAPI output')
    settings = sd.WasapiSettings(exclusive=False)
    settings._streaminfo.streamCategory = sd._lib.eAudioCategoryMedia
    frame, underflows, enabled = 0, 0, False
    def callback(out, frames, _info, status):
        nonlocal frame, underflows
        underflows += bool(status.output_underflow)
        if not enabled:
            out.fill(0); return
        t = (frame + np.arange(frames)) / RATE
        for channel, frequency in enumerate(FREQUENCIES):
            out[:, channel] = AMPLITUDE * np.sin(2*np.pi*frequency*t)
        frame += frames
    with sd.OutputStream(device=indexes[0], samplerate=RATE, channels=2,
                         dtype='float32', callback=callback, extra_settings=settings):
        print(json.dumps({'renderer_ready': True, 'pid': os.getpid()}), flush=True)
        for command in sys.stdin:
            if command.strip() == 'tone_on': enabled = True
            elif command.strip() == 'stop': break
    print(json.dumps({'renderer_closed': True, 'output_underflows': underflows}), flush=True)
    return int(bool(underflows))


class PicoMicGate:
    """ACK-serialized session switch; preserves settings and never pairs."""
    def __init__(self, port, emit):
        import serial
        self.serial=serial.Serial(port,115200,timeout=.1)
        self.emit,self.state,self.original=emit,{},None
        try:
            self.command('status')
            if self.state.get('mic_enabled') not in (0,1) or not self.state.get('connected') or not self.state.get('route_policy',{}).get('media_allowed'):
                raise RuntimeError('Requires permitted connected route and firmware mic_enabled support')
            self.original=self.state['mic_enabled']
        except Exception:
            self.serial.close();raise
    def command(self, command):
        self.emit('pico_command',command=command)
        self.serial.write(('!'+command+'\n').encode())
        deadline=time.monotonic()+5
        while time.monotonic()<deadline:
            line=self.serial.readline().decode(errors='replace').strip()
            marker=line.find('@{')
            if marker<0:
                if line:self.emit('pico_log',raw=line)
                continue
            data=json.loads(line[marker+1:]);self.state.update(data)
            if 'ack' in data:
                if not data['ack']:raise RuntimeError('Pico rejected '+command)
                return dict(self.state)
        raise RuntimeError('No Pico acknowledgement: '+command)
    def close(self):
        try:
            if self.original is not None:
                self.command('set mic_enabled '+str(self.original))
                self.emit('pico_restored',status=self.command('status'))
        finally:self.serial.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seconds', type=int, default=20)
    parser.add_argument('--settle', type=int, default=8)
    parser.add_argument('--mic-mode', choices=('native', 'shared'), default='native')
    parser.add_argument('--communications', action='store_true', help='set only this mic stream category to Communications')
    parser.add_argument('--separate-output-process', action='store_true', help='own Media renderer in a child process to test cross-process ducking')
    parser.add_argument('--renderer-child', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--self-test', action='store_true', help='DSP fixtures only; no endpoint/serial access')
    parser.add_argument('--pico-mic-toggle', action='store_true', help='keep USB capture open and toggle the Pico mic OFF/ON/OFF')
    parser.add_argument('--port', default='COM7')
    args = parser.parse_args()
    if args.self_test:
        self_test(); return 0
    if args.renderer_child:
        return renderer_child()
    if args.seconds < 1 or args.settle < 0:
        parser.error('seconds positive; settle nonnegative')
    import sounddevice as sd
    # Import on main thread first: comtypes automatically initializes the
    # importing thread. The reader can then explicitly own its MTA apartment.
    import comtypes
    done, ready = threading.Event(), threading.Event()
    phase_lock, print_lock = threading.Lock(), threading.Lock()
    phase = {'phase': 'background', 'measured': False}
    failures = []
    callback_underflows = 0
    tone_frame = 0
    tone_active = False
    renderer = None
    renderer_pid = None

    def emit(kind, **data):
        with phase_lock: context = dict(phase)
        with print_lock:
            print(json.dumps({'utc': datetime.datetime.now(datetime.timezone.utc).isoformat(),
                              'kind': kind, **context, **data}), flush=True)

    def loopback():
        import ctypes as ct
        import comtypes
        from comtypes import IUnknown, GUID, COMMETHOD, HRESULT
        from pycaw.api.audioclient import IAudioClient
        from pycaw.api.audioclient import ISimpleAudioVolume
        from pycaw.api.audiopolicy import IAudioSessionControl2
        from pycaw.api.mmdeviceapi import IMMDeviceEnumerator
        from pycaw.constants import CLSID_MMDeviceEnumerator
        from pycaw.pycaw import AudioUtilities
        class Capture(IUnknown):
            _iid_ = GUID('{C8ADBD64-E71E-48A0-A4DE-185C395CD317}')
            _methods_ = [
                COMMETHOD([], HRESULT, 'GetBuffer',
                          (['out'], ct.POINTER(ct.POINTER(ct.c_ubyte)), 'data'),
                          (['out'], ct.POINTER(ct.c_uint32), 'frames'),
                          (['out'], ct.POINTER(ct.c_uint32), 'flags'),
                          (['out'], ct.POINTER(ct.c_uint64), 'position'),
                          (['out'], ct.POINTER(ct.c_uint64), 'qpc')),
                COMMETHOD([], HRESULT, 'ReleaseBuffer', (['in'], ct.c_uint32, 'frames')),
                COMMETHOD([], HRESULT, 'GetNextPacketSize', (['out'], ct.POINTER(ct.c_uint32), 'frames'))]
        client, started = None, False
        comtypes.CoInitializeEx(0)
        try:
            matches = [d for d in AudioUtilities.GetAllDevices(data_flow=0, device_state=1)
                       if 'USBPods' in (d.FriendlyName or '')]
            if len(matches) != 1: raise RuntimeError('Expected exactly one active USBPods render endpoint')
            endpoint = matches[0]
            enumerator = comtypes.CoCreateInstance(CLSID_MMDeviceEnumerator,
                                                   interface=IMMDeviceEnumerator,
                                                   clsctx=comtypes.CLSCTX_ALL)
            defaults = {}
            for flow in (0, 1):
                for role in (0, 1, 2):
                    try: defaults[f'{flow}:{role}'] = enumerator.GetDefaultAudioEndpoint(flow, role).GetId()
                    except Exception: defaults[f'{flow}:{role}'] = None
            client = endpoint._dev.Activate(IAudioClient._iid_, comtypes.CLSCTX_ALL, None).QueryInterface(IAudioClient)
            fmt = client.GetMixFormat()
            try:
                raw = ct.string_at(fmt, 18 + fmt.contents.cbSize)
                tag, channels, rate, _, align, bits, size = struct.unpack_from('<HHIIHHH', raw)
                subtype = tag
                if tag == 0xfffe and size >= 22: subtype = struct.unpack_from('<I', raw, 24)[0]
                if channels != 2 or rate != RATE or subtype not in (1, 3) or bits not in (16, 24, 32) or (subtype == 3 and bits != 32):
                    raise RuntimeError('Requires stereo48k PCM/float mix; refusing an unverified conversion')
                emit('endpoint', name=endpoint.FriendlyName, id=endpoint.id,
                     default_roles=defaults, mix_format={'tag': tag, 'subtype': subtype,
                      'channels': channels, 'rate': rate, 'bits': bits, 'block_align': align},
                     endpoint_volume=endpoint.EndpointVolume.GetMasterVolumeLevelScalar(),
                     endpoint_mute=bool(endpoint.EndpointVolume.GetMute()),
                     boundary='Windows render mix, before Pico/codec/radio/buds')
                client.Initialize(0, 0x20000, 1000000, 0, fmt, None)
            finally:
                ct.windll.ole32.CoTaskMemFree(ct.cast(fmt, ct.c_void_p))
            capture = client.GetService(ct.byref(Capture._iid_)).QueryInterface(Capture)
            client.Start(); started = True; ready.set()
            chunks, count, last_position, phase_name = [], 0, None, None
            discontinuities = position_gaps = packets = 0
            background_rms = None
            manager = endpoint.AudioSessionManager
            def volume_snapshot():
                own_pids = {os.getpid()}
                if renderer_pid is not None: own_pids.add(renderer_pid)
                foreign_active, render_sessions = 0, []
                sessions = manager.GetSessionEnumerator()
                for i in range(sessions.GetCount()):
                    session = sessions.GetSession(i).QueryInterface(IAudioSessionControl2)
                    pid, state = session.GetProcessId(), session.GetState()
                    if state == 1 and pid not in own_pids: foreign_active += 1
                    if pid in own_pids:
                        volume = session.QueryInterface(ISimpleAudioVolume)
                        render_sessions.append({'pid': pid, 'state': state,
                                                'volume': volume.GetMasterVolume(),
                                                'mute': bool(volume.GetMute())})
                return {'endpoint_volume': endpoint.EndpointVolume.GetMasterVolumeLevelScalar(),
                        'endpoint_mute': bool(endpoint.EndpointVolume.GetMute()),
                        'render_sessions': render_sessions,
                        'foreign_active_sessions': foreign_active}
            while not done.is_set():
                if not capture.GetNextPacketSize():
                    done.wait(.004); continue
                pointer, frames, flags, position, _qpc = capture.GetBuffer()
                try:
                    if flags & 2: pcm = np.zeros((frames, 2), dtype=np.float64)
                    else:
                        data = ct.string_at(pointer, frames * align)
                        if subtype == 3 and bits == 32: pcm = np.frombuffer(data, '<f4').astype(np.float64)
                        elif bits == 16: pcm = np.frombuffer(data, '<i2').astype(np.float64) / 32768
                        elif bits == 32: pcm = np.frombuffer(data, '<i4').astype(np.float64) / 2147483648
                        elif bits == 24:
                            octets = np.frombuffer(data, np.uint8).reshape(-1, 3).astype(np.int32)
                            value = octets[:, 0] | (octets[:, 1] << 8) | (octets[:, 2] << 16)
                            value = (value ^ 0x800000) - 0x800000
                            pcm = value.astype(np.float64) / 8388608
                        else: raise RuntimeError('Unsupported loopback format')
                        pcm = pcm.reshape(frames, 2)
                finally:
                    capture.ReleaseBuffer(frames)
                with phase_lock: current_phase = (phase['phase'], phase['measured'])
                if current_phase != phase_name:
                    chunks, count = [], 0
                    phase_name = current_phase
                    discontinuities = position_gaps = packets = 0
                    emit('phase_volume', phase=current_phase[0], measured=current_phase[1], **volume_snapshot())
                if last_position is not None and position != last_position: position_gaps += 1
                last_position = position + frames
                discontinuities += bool(flags & 1)
                packets += 1
                chunks.append(pcm); count += frames
                if count < RATE: continue
                joined = np.concatenate(chunks)
                window, remainder = joined[:RATE], joined[RATE:]
                chunks = [remainder] if len(remainder) else []; count = len(remainder)
                volumes = volume_snapshot()
                metrics = spectrum_metrics(window)
                if current_phase[0] == 'background':
                    background_rms = max(c['rms'] for c in metrics)
                emit('loopback_spectrum', phase=current_phase[0], measured=current_phase[1],
                     channels=metrics, packets=packets,
                     data_discontinuities=discontinuities, position_gap_packets=position_gaps,
                     **volumes, background_rms=background_rms,
                     synthetic_interpretation_valid=(volumes['foreign_active_sessions'] == 0 and background_rms is not None and background_rms < 1e-5),
                     caveat='Harmonics/residual can include other audio; this is not measured acoustic THD or bud delay')
                packets = discontinuities = position_gaps = 0
        except Exception as error:
            failures.append(str(error)); emit('loopback_error', error=str(error)); ready.set(); done.set()
        finally:
            if started:
                try: client.Stop()
                except Exception as error: failures.append(str(error))
            comtypes.CoUninitialize()

    devices = sd.query_devices()
    def choose(is_input):
        indexes = [i for i,d in enumerate(devices) if 'USBPods' in d['name']
                   and d['max_input_channels' if is_input else 'max_output_channels']
                   and sd.query_hostapis(d['hostapi'])['name'] == 'Windows WASAPI']
        if len(indexes) != 1: raise RuntimeError('Expected one USBPods WASAPI input/output')
        return indexes[0]
    mic, output = choose(True), choose(False)
    input_rate = 64000 if args.mic_mode == 'native' else int(devices[mic]['default_samplerate'])
    output_settings = sd.WasapiSettings(exclusive=False)
    output_settings._streaminfo.streamCategory = sd._lib.eAudioCategoryMedia
    mic_settings = sd.WasapiSettings(exclusive=args.mic_mode == 'native')
    mic_settings._streaminfo.streamCategory = (sd._lib.eAudioCategoryCommunications if args.communications
                                              else sd._lib.eAudioCategoryOther)
    def output_callback(out, frames, _info, status):
        nonlocal tone_frame, callback_underflows
        callback_underflows += bool(status.output_underflow)
        if not tone_active: out.fill(0); return
        t = (tone_frame + np.arange(frames)) / RATE
        for channel, frequency in enumerate(FREQUENCIES):
            out[:, channel] = AMPLITUDE * np.sin(2*np.pi*frequency*t)
        tone_frame += frames
    thread, pico = None, None
    try:
        if args.pico_mic_toggle: pico=PicoMicGate(args.port,emit)
        if args.separate_output_process:
            renderer = subprocess.Popen([sys.executable, os.path.abspath(__file__), '--renderer-child'],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            response, renderer_ready = [], threading.Event()
            def await_renderer():
                response.append(renderer.stdout.readline())
                renderer_ready.set()
            startup = threading.Thread(target=await_renderer, daemon=True)
            startup.start()
            if not renderer_ready.wait(10) or not response:
                raise RuntimeError('Separate renderer did not initialize')
            renderer_info = json.loads(response[0])
            renderer_pid = renderer_info.get('pid')
            if not renderer_info.get('renderer_ready') or not isinstance(renderer_pid, int) or renderer_pid <= 0:
                raise RuntimeError('Separate renderer did not return its actual session PID')
            emit('renderer_start', pid=renderer_pid, launcher_pid=renderer.pid, category='Media')
        thread = threading.Thread(target=loopback, daemon=True)
        thread.start()
        if not ready.wait(10) or failures: raise RuntimeError('Loopback initialization failed: ' + str(failures))
        emit('test_start', args=vars(args), input_rate=input_rate, tone_peak=AMPLITUDE,
             note='Does not connect or claim AirPods; keep an independent device log to establish firmware state')
        output_context = (contextlib.nullcontext() if renderer is not None else
                          sd.OutputStream(device=output, samplerate=RATE, channels=2, dtype='float32',
                                          callback=output_callback, extra_settings=output_settings))
        with output_context:
            if done.wait(2.5): raise RuntimeError('Loopback stopped during background measurement')
            tone_active = True
            if renderer is not None:
                renderer.stdin.write('tone_on\n'); renderer.stdin.flush()
            capture_context=(sd.InputStream(device=mic,samplerate=input_rate,channels=1,dtype='int16',blocksize=input_rate,extra_settings=mic_settings) if pico else contextlib.nullcontext())
            with capture_context as continuous_capture:
                phases=('mic_off_before','mic_on','mic_off_after') if pico else ('closed_before','open','closed_after')
                for name in phases:
                    with phase_lock: phase.update(phase=name, measured=False)
                    if pico: pico.command('set mic_enabled '+str(int(name=='mic_on')))
                    emit('phase_start')
                    ctx = (sd.InputStream(device=mic, samplerate=input_rate, channels=1, dtype='int16',
                                          blocksize=input_rate, extra_settings=mic_settings)
                           if not pico and name == 'open' else contextlib.nullcontext(continuous_capture))
                    with ctx as stream:
                        for second in range(args.settle + args.seconds):
                            with phase_lock: phase['measured'] = second >= args.settle
                            if stream is None:
                                if done.wait(1): raise RuntimeError('Loopback reader stopped')
                            else:
                                pcm, overflow = stream.read(input_rate)
                                emit('mic_levels', second=second + 1,
                                     nonzero=int(np.count_nonzero(pcm)), overflow=bool(overflow),
                                     rms=float(np.sqrt(np.mean(pcm.astype(np.float64)**2))))
                                if overflow: failures.append('Microphone host input overflow')
                            if pico: emit('pico_status',second=second+1,status=pico.command('status'))
                            if failures: raise RuntimeError('Capture failure: ' + str(failures))
                    emit('phase_end')
    except Exception as error:
        failures.append(str(error)); emit('test_error', error=str(error))
    finally:
        if pico:
            try: pico.close()
            except Exception as error: failures.append('Pico restore: '+str(error));emit('restore_error',error=str(error))
        done.set()
        if thread is not None:
            thread.join(timeout=5)
            if thread.is_alive(): failures.append('Loopback thread did not stop')
        if renderer is not None:
            try:
                if renderer.poll() is None:
                    renderer.stdin.write('stop\n'); renderer.stdin.flush(); renderer.stdin.close()
                    renderer.wait(timeout=3)
                for line in renderer.stdout:
                    result = json.loads(line)
                    emit('renderer_cleanup', result=result)
                    callback_underflows += result.get('output_underflows', 0)
                if renderer.returncode: failures.append('Renderer exited with code ' + str(renderer.returncode))
            except Exception as error:
                failures.append('Renderer cleanup: ' + str(error))
                if renderer.poll() is None:
                    # Windows venv launchers can own a second Python process.
                    # Its READY message identifies the process that owns audio.
                    if renderer_pid is not None and renderer_pid != renderer.pid:
                        try: os.kill(renderer_pid, signal.SIGTERM)
                        except OSError: pass
                    renderer.terminate()
                    try: renderer.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        renderer.kill(); renderer.wait(timeout=3)
            finally:
                if renderer.stdin and not renderer.stdin.closed: renderer.stdin.close()
                renderer.stdout.close()
    emit('test_end', errors=failures, output_underflows=callback_underflows,
         boundary='Host mix only; acoustic quality and Bluetooth latency remain unmeasured')
    return int(bool(failures or callback_underflows))


if __name__ == '__main__':
    raise SystemExit(main())
