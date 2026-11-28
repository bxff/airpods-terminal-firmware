"""Windows metadata/short serial adapter. Never opens render or capture streams."""
import argparse
import json
import math
import sys
import time
import uuid

SCHEMA = 2
LIMIT = 65536


class FirmwareRefused(RuntimeError):
    pass


def session_sources(sessions, peak_floor=.0005):
    result = []
    for session in sessions:
        # COM adapters expose only the metadata required by this classifier.
        if session['pid'] == 0 or session['state'] != 1 or session['muted']:
            continue
        peak = session['peak']
        if type(peak) not in (float, int) or not math.isfinite(peak) or not 0 <= peak <= 1:
            raise ValueError('Session meter unavailable')
        if peak >= peak_floor:
            result.append(session['id'])
    return sorted(set(result))


def probe(endpoint):
    import comtypes
    from pycaw.pycaw import AudioUtilities, IAudioSessionControl2, IAudioMeterInformation, ISimpleAudioVolume
    devices = [device for device in AudioUtilities.GetAllDevices(data_flow=0, device_state=1)
               if device.id == endpoint]
    if len(devices) != 1:
        raise RuntimeError('Exact USBPods render endpoint unavailable')
    enumerator = devices[0].AudioSessionManager.GetSessionEnumerator()
    rows = []
    for index in range(enumerator.GetCount()):
        control = enumerator.GetSession(index)
        session = control.QueryInterface(IAudioSessionControl2)
        pid, state = session.GetProcessId(), control.GetState()
        if pid == 0 or state != 1:
            continue
        meter = control.QueryInterface(IAudioMeterInformation)
        volume = control.QueryInterface(ISimpleAudioVolume)
        rows.append({'id': session.GetSessionInstanceIdentifier(), 'pid': pid,
                     'state': state, 'muted': bool(volume.GetMute()), 'peak': meter.GetPeakValue()})
    sources = session_sources(rows)
    uncertain = any(row['state'] == 1 and not row['muted'] and row['peak'] < .0005 for row in rows)
    return {'schema': SCHEMA, 'host': 'pc', 'identity': endpoint, 'sources': sources, 'held_sources': sorted({row['id'] for row in rows if not row['muted']}), 'busy_unknown': uncertain,
            'connected': False, 'route_selected': False, 'activity_kind': 'session_peak'}


def open_control_port(factory, port, clock, sleep):
    deadline = clock() + .45
    while True:
        try:
            return factory(port, 115200, timeout=.05, write_timeout=.2)
        except OSError as error:
            # pyserial wraps Windows PermissionError in SerialException.
            denied = (getattr(error, 'winerror', None) == 5 or isinstance(error, PermissionError)
                      or 'PermissionError(13,' in str(error))
            if not denied: raise
            remaining = deadline - clock()
            if remaining <= 0:
                raise RuntimeError('Pico control port in use; close continuous logging or the other serial app') from error
            sleep(min(.05, remaining))


def serial_command(port, text, serial_factory=None, clock=time.monotonic, expected=None, sleep=time.sleep):
    if serial_factory is None:
        import serial
        serial_factory = serial.Serial
    # Open only for this request; a dashboard-owned port is never interrupted.
    with open_control_port(serial_factory, port, clock, sleep) as link:
        link.reset_input_buffer()
        link.write(('!' + text + '\n').encode('ascii'))
        deadline, used, state, matched = clock() + 2, 0, {}, False
        while clock() < deadline:
            line = link.readline()
            used += len(line)
            if used > LIMIT:
                raise RuntimeError('Serial report exceeds bound')
            marker = line.find(b'@{')
            if marker < 0:
                continue  # never emit raw boot/diagnostic text
            data = json.loads(line[marker+1:].decode('utf-8'))
            if not isinstance(data, dict):
                raise RuntimeError('Invalid serial object')
            if expected is not None and data.get('host_handoff_ack') == expected:
                matched = True
            if 'ack' in data:
                if data['ack'] is not True:
                    raise FirmwareRefused('firmware_refused')
                if expected is not None and not matched:
                    raise RuntimeError('Missing matching host grant acknowledgement')
                return state
            state.update(data)
    raise RuntimeError('Serial response timeout')


def pico_status(port):
    state = serial_command(port, 'status')
    route = state.get('route_policy')
    if state.get('host_handoff_api') != 1 or not isinstance(route, dict):
        raise RuntimeError('Guarded host routing unsupported')
    required = ('manual_hold', 'media_allowed', 'yielded', 'peer_quiet')
    if any(type(route.get(key)) not in (bool, int) or route[key] not in (0, 1) for key in required):
        raise RuntimeError('Incomplete route policy')
    if any(type(state.get(key)) not in (bool, int) or state[key] not in (0, 1) for key in ('connected', 'playing')):
        raise RuntimeError('Incomplete Pico state')
    # Return metadata subset, never arbitrary firmware JSON fields.
    return {'schema': 1, 'pico': {'connected': bool(state['connected']),
            'playing': bool(state['playing']), 'manual_hold': bool(route['manual_hold']),
            'media_allowed': bool(route['media_allowed'])}}


def guard_state(report, nonce, peer):
    guard = report.get('host_handoff_state')
    if not isinstance(guard, dict) or guard.get('nonce') != nonce or guard.get('peer') != peer:
        raise RuntimeError('Missing matching pair-bound state')
    keys = ('connected', 'playing', 'manual_hold', 'media_allowed')
    if any(type(guard.get(k)) is not bool for k in keys): raise RuntimeError('Incomplete host guard state')
    return {'schema': 1, 'pico': {k: guard[k] for k in keys}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=('probe', 'list', 'status', 'check', 'return', 'yield'))
    parser.add_argument('--endpoint')
    parser.add_argument('--port')
    parser.add_argument('--peer')
    args = parser.parse_args()
    if args.operation == 'list':
        from pycaw.pycaw import AudioUtilities
        result = {'endpoints': [{'id': d.id, 'name': d.FriendlyName}
                                for d in AudioUtilities.GetAllDevices(data_flow=0, device_state=1)]}
    elif args.operation == 'probe':
        if not args.endpoint: parser.error('--endpoint required')
        result = probe(args.endpoint)
    else:
        if not args.port: parser.error('--port required')
        if args.operation == 'status': result = pico_status(args.port)
        else:
            if not args.peer or len(args.peer) != 12 or any(c not in '0123456789abcdefABCDEF' for c in args.peer):
                parser.error('--peer must be exact 12hex paired address')
            nonce = uuid.uuid4().hex[:16]
            report = serial_command(args.port, 'host_' + args.operation + ' ' + args.peer.lower() + ' ' + nonce,
                           expected={'nonce': nonce, 'operation': args.operation, 'accepted': True})
            if args.operation == 'check': result = guard_state(report, nonce, args.peer.lower())
            else: result = {'schema': 1, 'accepted': True}
    print(json.dumps(result, separators=(',', ':')))


if __name__ == '__main__':
    try: main()
    except FirmwareRefused:
        print(json.dumps({'error': 'firmware_refused'}), file=sys.stderr)
        raise SystemExit(2)
    except Exception as error:
        print(json.dumps({'error': str(error)}), file=sys.stderr)
        raise SystemExit(1)
