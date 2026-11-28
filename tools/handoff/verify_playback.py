"""Watch an installed coordinator for one new hardware handoff. Does not request a route."""
import argparse
import json
from pathlib import Path
import subprocess
import time

import coordinator as handoff


def verify(adapter, directory, host, seconds, mac_pid=None):
    start = time.time()
    deadline = time.monotonic() + seconds
    if not handoff.running(directory):
        raise RuntimeError('Start the coordinator before arming the verifier')
    instance = handoff.read_json(directory/'lock')['instance']
    print('Armed for fresh ' + host + ' playback', flush=True)
    last = 'waiting for a fresh acquisition'
    while time.monotonic() < deadline:
        status = handoff.read_json(directory/'status.json')
        if status.get('instance') != instance:
            raise RuntimeError('Service instance changed during observation')
        action = status.get('last_action', {})
        if action.get('at', 0) >= start:
            if action.get('kind') == 'blocked':
                last = action.get('reason', 'blocked')
            if action.get('kind') == 'acquired' and action.get('host') == host:
                try:
                    values = adapter.snapshots()
                    pico = adapter.pc('check')['pico']
                    volume = adapter.mac('output-volume') if host == 'mac' else None
                    player = (adapter.mac('player-route', adapter.config['mac_output_uid'], str(mac_pid))
                              if mac_pid is not None else None)
                except (RuntimeError, OSError, TimeoutError, subprocess.TimeoutExpired) as error:
                    last = str(error)
                else:
                    mac = values['mac']
                    if host == 'mac':
                        active = mac['sources'] if mac_pid is None else {
                            key for key in mac['sources'] if key.startswith(str(mac_pid) + ':')}
                        good = (active and mac['connected'] and mac['route_selected'] and not pico['media_allowed'] and
                                volume.get('adjustable') is True and volume.get('default_output_uid') == adapter.config['mac_output_uid'] and
                                (player is None or player['paired_output_only']))
                    else:
                        good = (values['pc']['sources'] and not mac['route_selected'] and
                                mac['default_output_uid'] != handoff.aggregate_uid(adapter.config) and
                                pico['connected'] and pico['media_allowed'] and pico['playing'] and not pico['manual_hold'])
                    if good:
                        return {'host': host, 'seconds_from_arming': round(time.time()-start, 2),
                                'activation': action.get('activation', action.get('release_evidence')),
                                'adjustable_volume': volume['adjustable'] if volume else None, 'player_route': player, 'mac_selected': mac['route_selected'], 'active_aggregate_member': mac.get('aggregate_active', False),
                                'mac_sources': len(mac['sources']), 'pc_sources': len(values['pc']['sources']), 'pico': pico}
                    last = 'source or live route no longer matches the acquisition'
        time.sleep(.4)
    raise RuntimeError(last)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('host', choices=('mac', 'pc'))
    parser.add_argument('--seconds', type=int, choices=range(1, 181), default=45, metavar='1..180')
    parser.add_argument('--directory', type=Path, default=handoff.HOME, help='coordinator installation directory')
    parser.add_argument('--mac-pid', type=int, help='require this Mac player on the selected output')
    args = parser.parse_args()
    if args.mac_pid is not None and (args.host != 'mac' or args.mac_pid < 1):
        parser.error('--mac-pid requires a positive PID and the mac host')
    directory = args.directory.expanduser().resolve()
    try:
        config = handoff.config_decode(handoff.read_json(directory/'config.json'))
        print(json.dumps(verify(handoff.Adapter(config), directory, args.host, args.seconds, args.mac_pid)))
    except Exception as error:
        parser.exit(1, str(error) + '\n')
