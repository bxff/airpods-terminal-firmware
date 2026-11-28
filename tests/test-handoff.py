"""Deterministic tests for actual handoff modules. Never probes live endpoints."""
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import contextlib
import io

ROOT = Path(__file__).resolve().parents[1]


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT/'tools/handoff'/file)
    module = importlib.util.module_from_spec(spec); sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


c = load('handoff_coordinator', 'coordinator.py')
p = load('handoff_pc', 'pc_host.py')


def snapshot(host, sources=(), route=False):
    return {'schema': 2, 'host': host, 'identity': 'aabbccddeeff' if host=='mac' else 'exact-endpoint', 'sources': list(sources), 'held_sources': list(sources), 'connected': route,
            'route_selected': route, 'busy_unknown': False, 'default_output_uid': 'pods' if route else 'speakers', 'output_uids': ['pods', 'speakers']}


def values(mac=(), pc=(), route=False):
    return {'mac': snapshot('mac', mac, route), 'pc': snapshot('pc', pc)}


def config():
    return c.config_decode({'schema': 1, 'enabled': True, 'address': 'AA:BB:CC:DD:EE:FF',
        'mac_output_uid': 'pods', 'ssh_host': 'pc', 'pc_python': 'C:/Tools/Python/python.exe',
        'pc_probe': 'C:/Tools/handoff/pc_host.py', 'pc_endpoint': 'exact-endpoint', 'port': 'COM7', 'mac_helper': '/tmp/fake-helper'})


class Clock:
    now = 0
    def __call__(self): return self.now
    def sleep(self, seconds): self.now += seconds


class ModelTests(unittest.TestCase):
    def test_initial_and_continuing_activity_never_requests(self):
        arbiter = c.Arbiter()
        for n in range(200): self.assertIsNone(arbiter.update(values(pc=['old']), n*.5))
        self.assertIsNone(arbiter.update(values(pc=['old'], route=True), 100))
        for n in range(1, 30): self.assertIsNone(arbiter.update(values(pc=['old'], route=True), 100+n*.5))

    def test_mac_and_pc_new_playback(self):
        for host in ('mac', 'pc'):
            arbiter = c.Arbiter()
            for t in (0, .5, 1): arbiter.update(values(), t)
            active = values(mac=['m']) if host == 'mac' else values(pc=['p'])
            self.assertIsNone(arbiter.update(active, 1.5))
            self.assertEqual(arbiter.update(active, 2).host, host)
            self.assertIsNone(arbiter.update(active, 2.5))

    def test_idle_acl_cannot_claim_the_mac_or_swallow_fresh_pc_playback(self):
        arbiter = c.Arbiter()
        arbiter.update(values(), 0); arbiter.update(values(), 1)
        arbiter.update(values(pc=['p']), 1.5)
        native = values(pc=['p']); native['mac']['connected'] = True
        self.assertEqual(arbiter.update(native, 2).host, 'pc')
        self.assertIsNone(arbiter.owner)

    def test_live_native_acl_owner_can_complete_route_on_fresh_playback(self):
        arbiter = c.Arbiter()
        connected = values(); connected['mac']['connected'] = True
        for t in (0,.5,1,1.5,2): self.assertIsNone(arbiter.update(connected,t))
        self.assertIsNone(arbiter.owner)
        active = values(mac=['fresh']); active['mac']['connected'] = True
        arbiter.update(active,2.5)
        self.assertEqual(arbiter.update(active,3).host,'mac')
        self.assertIsNone(arbiter.update(active,3.5))  # no passive repeated route claim
        # A later user-selected output alone is not another playback request.
        arbiter.settled('mac',4)
        for t in (4.5,5,5.5,6,6.5): self.assertIsNone(arbiter.update(active,t))
        # Fresh Mac playback cannot steal while PC is busy.
        arbiter = c.Arbiter(); connected=values(pc=['old']);connected['mac']['connected']=True
        for t in (0,.5,1,1.5,2):arbiter.update(connected,t)
        active=values(mac=['fresh'],pc=['old']);active['mac']['connected']=True
        arbiter.update(active,2.5);self.assertIsNone(arbiter.update(active,3))

    def test_newer_playback_can_displace_only_an_established_peer(self):
        for host in ('mac', 'pc'):
            arbiter = c.Arbiter(prefer_new=True)
            other = 'pc' if host == 'mac' else 'mac'
            old = {other: ['old']}
            both = {other: ['old'], host: ['new']}
            for t in (0, .5, 1, 1.5): arbiter.update(values(**old), t)
            arbiter.update(values(**both), 2)
            grant = arbiter.update(values(**both), 2.5)
            self.assertEqual((grant.host, grant.displaced), (host, frozenset(['old'])))
            adapter = FakeHosts()
            adapter.snapshots = lambda **kw: values(**both)
            c.continuing(adapter, grant)
            both[other] = ['different']
            with self.assertRaises(c.GrantRefused): c.continuing(adapter, grant)
        arbiter = c.Arbiter(prefer_new=True)
        for t in (0,.5,1): arbiter.update(values(),t)
        for t in (1.5,2,2.5): self.assertIsNone(arbiter.update(values(['m'],['p']),t))

    def test_displaced_pc_returns_only_after_mac_io_stops(self):
        for mode in ('continues', 'no_audio', 'replaced', 'mac_held', 'mac_uncertain',
                     'manual_route', 'lost_observation', 'left_route', 'normal_policy'):
            with self.subTest(mode=mode):
                arbiter = c.Arbiter(prefer_new=mode != 'normal_policy')
                for t in (0, .5, 1, 1.5): arbiter.update(values(pc=['original']), t)
                both = values(mac=['macplayer'], pc=['original'])
                arbiter.update(both, 2)
                mac_request = arbiter.update(both, 2.5)
                if mode == 'normal_policy':
                    self.assertIsNone(mac_request)
                    continue
                if mode != 'manual_route': arbiter.settled('mac', 8, mac_request.displaced)
                for t in (8.5, 9, 9.5, 10, 10.5):
                    self.assertIsNone(arbiter.update(values(['macplayer'], ['original'], True), t))
                if mode == 'lost_observation': arbiter.update({}, 10.75)
                if mode == 'left_route': arbiter.update(values(['macplayer'], ['original']), 10.75)
                if mode == 'replaced':
                    # The original IO ends before the quiet Mac can return it.
                    arbiter.update(values(['macplayer'], [], True), 10.75)
                current = values(pc=['original'], route=True)
                if mode == 'no_audio': current['pc'].update(sources=[], held_sources=['original'])
                if mode == 'mac_held': current['mac']['held_sources']=['macplayer']
                if mode == 'mac_uncertain': current['mac']['busy_unknown']=True
                if mode == 'replaced': current['pc'].update(sources=[], held_sources=['other'])
                grants = [r for t in (11, 11.5, 12, 12.5, 13, 13.5)
                          if (r := arbiter.update(current,t)) is not None]
                self.assertEqual([(r.host,r.source) for r in grants],
                                 [('pc','original')] if mode == 'continues' else [])

    def test_pause_resume_and_short_notifications(self):
        demand = c.Demand(); demand.update(frozenset(['app']), 0)
        demand.update(frozenset(), .5); demand.update(frozenset(['app']), .8)
        self.assertFalse(demand.update(frozenset(['app']), 1.5))
        demand.update(frozenset(), 2); demand.update(frozenset(), 3)
        demand.update(frozenset(['app']), 3.1)
        self.assertTrue(demand.update(frozenset(['app']), 3.6))
        demand.update(frozenset(), 4.1); demand.update(frozenset(), 5.1)
        demand.update(frozenset(['notification']), 5.2)
        self.assertFalse(demand.update(frozenset(), 5.4))

    def test_simultaneous_and_incumbent(self):
        arbiter = c.Arbiter()
        for t in (0, .5, 1): arbiter.update(values(), t)
        arbiter.update(values(['m'], ['p']), 1.5)
        self.assertIsNone(arbiter.update(values(['m'], ['p']), 2))
        arbiter.update(values(['m']), 2.5)
        self.assertEqual(arbiter.update(values(['m']), 3.5).host, 'mac')
        arbiter = c.Arbiter(); arbiter.owner = 'pc'
        for t in (0, .5, 1): arbiter.update(values(pc=['old']), t)
        arbiter.update(values(['m'], ['old']), 1.5)
        self.assertIsNone(arbiter.update(values(['m'], ['old']), 2))
        self.assertEqual(arbiter.reason, 'pc_playing')
        arbiter.update(values(['m']), 2.5)
        self.assertEqual(arbiter.update(values(['m']), 3.5).host, 'mac')

    def test_expiry_unknown_wake_and_clock_reversal(self):
        arbiter = c.Arbiter(); arbiter.owner = 'pc'
        for t in (0, .5, 1): arbiter.update(values(pc=['old']), t)
        arbiter.update(values(['m'], ['old']), 1.5)
        for n in range(2, 26): self.assertIsNone(arbiter.update(values(['m'], ['old']), n*.5))
        arbiter.update(values(['m']), 13); self.assertIsNone(arbiter.update(values(['m']), 14))
        for malformed in ({}, {'mac': {}}, {'mac': snapshot('mac'), 'pc': None}):
            self.assertIsNone(arbiter.update(malformed, 14.5))
        self.assertIsNone(arbiter.update(values(['m']), 20))
        self.assertIsNone(arbiter.update(values(['m']), 1))
        self.assertIsNone(arbiter.update(values(['m']), float('nan')))

    def test_transfer_churn_and_ambiguous_mac_loss(self):
        arbiter = c.Arbiter()
        arbiter.update(values(pc=['old']), 0)
        arbiter.settled('mac', 5)
        self.assertIsNone(arbiter.update(values(['newio'], ['newpcio'], True), 5.5))
        for t in (6, 6.5, 7, 7.5, 8):
            self.assertIsNone(arbiter.update(values(['newio'], ['newpcio'], True), t))
        # Unexpected disconnect suppresses the same ongoing Mac epoch.
        self.assertIsNone(arbiter.update(values(['newio']), 8.5))
        self.assertIsNone(arbiter.update(values(['newio']), 9))
        arbiter.update(values(), 9.5); arbiter.update(values(), 10.5)
        arbiter.update(values(['newio']), 11)
        self.assertEqual(arbiter.update(values(['newio']), 11.5).host, 'mac')

    def test_continuing_io_track_gap_never_rearms(self):
        demand = c.Demand(); held = frozenset(['old'])
        demand.update(held, 0, held)
        for n in range(1, 10): self.assertFalse(demand.update(frozenset(), n*.5, held))
        self.assertFalse(demand.update(held, 5, held))
        self.assertFalse(demand.update(held, 5.5, held))
        demand.update(frozenset(), 6, frozenset()); demand.update(frozenset(), 7, frozenset())
        demand.update(held, 7.5, held)
        self.assertTrue(demand.update(held, 8, held))
        # Baseline held-silent IO cannot become a new request merely by sounding.
        demand = c.Demand(); demand.update(frozenset(), 0, held)
        demand.update(held, .5, held); self.assertFalse(demand.update(held, 1, held))
        # A genuinely new IO session may have one initial zero-filled buffer.
        demand = c.Demand(); demand.update(frozenset(), 0)
        demand.update(frozenset(), .5, held); demand.update(held, 1, held)
        self.assertTrue(demand.update(held, 1.5, held))

    def test_new_pc_session_can_start_audibly_after_silent_preroll(self):
        tracker = c.Demand()
        held = frozenset(['player'])
        tracker.update(frozenset(), 0)
        for t in (.5, 1, 1.5, 2):
            self.assertFalse(tracker.update(frozenset(), t, held))
        self.assertFalse(tracker.update(held, 2.5, held))
        self.assertEqual(len(tracker.update(held, 3, held)), 1)
        for t in (3.5, 4, 4.5, 5):
            tracker.update(frozenset(), t, held)
        tracker.update(held, 5.5, held)
        self.assertFalse(tracker.update(held, 6, held))

    def test_metadata_validation_and_bounded_churn(self):
        for invalid in ({}, {'schema': 1}, dict(snapshot('mac'), sources=['x']*257), dict(snapshot('mac'), connected=1)):
            with self.assertRaises(ValueError): c.observation(invalid, 'mac')
        demand = c.Demand()
        for n in range(2000): demand.update(frozenset(str(n)+':'+str(i) for i in range(10)), n*.01)
        self.assertLessEqual(len(demand.sources), 512)


class AdapterTests(unittest.TestCase):
    def test_review_missing_observer_fields_fail_closed(self):
        for field in ('identity', 'busy_unknown', 'held_sources'):
            value = snapshot('pc'); del value[field]
            with self.assertRaises(ValueError): c.observation(value, 'pc')
        with self.assertRaises(ValueError): c.observation(snapshot('pc'), 'pc', 'different-endpoint')

    def test_review_stop_during_startup_uses_lock_instance(self):
        if sys.platform == 'win32': self.skipTest('macOS lock')
        with tempfile.TemporaryDirectory() as directory:
            token = 'a'*32
            with c.live_locks(directory, config()['address'], token, dry_run=True):
                for old in (None, {'kind': 'stopped', 'instance': 'old'}):
                    path = Path(directory)/'status.json'
                    if old is not None: c.atomic_json(path, old)
                    elif path.exists(): path.unlink()
                    clock = Clock()
                    with patch.object(c.time, 'monotonic', clock), patch.object(c.time, 'sleep', lambda seconds: clock.sleep(31)):
                        result = c.service('stop', directory)
                    self.assertFalse(result['stopped']); self.assertTrue(result['stop_requested'])
                    self.assertEqual(c.read_json(Path(directory)/'stop.json')['instance'], token)

    def test_review_global_device_singleton_across_directories(self):
        if sys.platform == 'win32': self.skipTest('macOS lock')
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            script = "import runpy,pathlib,sys,time; m=runpy.run_path(sys.argv[1]);m['HOME']=pathlib.Path(sys.argv[2]);f=m['live_locks'];f.__wrapped__.__globals__['HOME']=m['HOME'];ctx=f(sys.argv[3],'aabbccddeeff','a'*32);ctx.__enter__();print('LOCKED',flush=True);time.sleep(20)"
            with subprocess.Popen([sys.executable,'-c',script,str(ROOT/'tools/handoff/coordinator.py'),str(base/'global'),str(base/'one')], stdout=subprocess.PIPE) as child:
                try:
                    self.assertEqual(child.stdout.readline().strip(), b'LOCKED')
                    with patch.object(c, 'HOME', base/'global'):
                        with self.assertRaises(RuntimeError):
                            with c.live_locks(base/'two', 'aabbccddeeff', 'b'*32): pass
                        with c.live_locks(base/'three', '112233445566', 'c'*32): pass
                finally: child.terminate(); child.wait(timeout=3)

    def test_config_and_old_shapes(self):
        good = config()
        for old in ({}, {'enabled': True}, dict(good, enabled=1), dict(good, schema=0), dict(good, address='00'*6), dict(good, ssh_host='-oProxyCommand=evil')):
            with self.assertRaises(ValueError): c.config_decode(old)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'config.json'; c.atomic_json(path, good)
            self.assertEqual(c.config_decode(c.read_json(path)), good)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            for old in ({}, {'schema': 1}, {'previous': 'speakers', 'installed': 'pods'}):
                with self.assertRaises(ValueError): c.lease_decode(old, good)

    def test_normalization_is_idempotent_and_unknown_activity_blocks(self):
        normalized = {h: c.observation(v, h) for h, v in values().items()}
        arbiter = c.Arbiter()
        self.assertIsNone(arbiter.update(normalized, 0))
        self.assertTrue(arbiter.demand['mac'].known)
        uncertain = values(mac=['m']); uncertain['pc']['busy_unknown'] = True
        arbiter.update(uncertain, 1); self.assertIsNone(arbiter.update(uncertain, 1.5))
        self.assertEqual(arbiter.reason, 'pc_activity_unknown')

    def test_service_status_stale_pid_and_stop_are_safe(self):
        if sys.platform == 'win32': self.skipTest('macOS service lock')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            c.atomic_json(path/'status.json', {'pid': os.getpid(), 'instance': 'old', 'kind': 'observing'})
            self.assertFalse(c.service('status', path)['running'])
            self.assertEqual(c.service('stop', path)['kind'], 'stopped')
            self.assertFalse((path/'stop.json').exists())
            c.atomic_json(path/'stop.json', {})
            self.assertFalse(c.stop_requested(path, 'current'))

    def test_owned_service_install_start_stop_uninstall(self):
        if sys.platform == 'win32': self.skipTest('macOS launch agent lifecycle')
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory); app = home/'app'
            with patch.object(c.Path, 'home', return_value=home), patch.object(c.subprocess, 'run') as run:
                run.return_value = subprocess.CompletedProcess([], 1, b'', b'')
                self.assertFalse(c.service('install', app)['started']); run.assert_not_called()
                c.service('install', app); c.service('start', app)
                self.assertEqual(run.call_args.args[0][1], 'bootstrap')
                run.return_value = subprocess.CompletedProcess([], 0, b'', b'')
                c.service('start', app); self.assertEqual(run.call_args.args[0][1], 'kickstart')
                self.assertEqual(c.service('stop', app)['kind'], 'stopped')
                c.service('uninstall', app); c.service('uninstall', app)
                self.assertFalse(c.service_path().exists())
                c.service_path().write_bytes(c.plistlib.dumps({'Label': c.LABEL, 'ProgramArguments': ['other']}))
                run.reset_mock()
                for command in ('install', 'start', 'uninstall'):
                    with self.assertRaises(RuntimeError): c.service(command, app)
                run.assert_not_called()

    def test_cli_install_resolves_paths_and_start_uses_installed_config(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            relative_app = Path(os.path.relpath(home / 'app'))
            config_path = home / 'source.json'
            c.atomic_json(config_path, config())
            def invoke(*args):
                with patch.object(sys, 'argv', ['coordinator.py', *args]), contextlib.redirect_stdout(io.StringIO()):
                    c.main()
            with patch.object(c.Path, 'home', return_value=home), patch.object(c.subprocess, 'run') as run:
                invoke('install', '--config', str(config_path), '--directory', str(relative_app))
                plist = c.plistlib.loads(c.service_path().read_bytes())
                self.assertIn(str(home / 'app/config.json'), plist['ProgramArguments'])
                self.assertTrue((home / 'app/verify_playback.py').is_file())
                self.assertEqual(c.read_json(home / 'app/config.json')['mac_helper'], str(home / 'app/mac-host'))
                run.return_value = subprocess.CompletedProcess([], 1)
                invoke('start', '--directory', str(relative_app), '--config', str(home / 'unused.json'))
                self.assertEqual(run.call_args.args[0][1], 'bootstrap')

    def test_actual_dry_run_never_mutates(self):
        if sys.platform == 'win32': self.skipTest('macOS foreground lock')
        clock = Clock()
        class Observer:
            def snapshots(self, **kwargs):
                if clock.now == 0: assert c.read_json(Path(directory)/'status.json')['kind'] == 'starting'
                return values(mac=['m'] if clock.now >= 1.5 else [])
            def pc(self, *a, **k): raise AssertionError('serial/mutation in dry run')
            def mac(self, *a, **k): raise AssertionError('mutation in dry run')
        with tempfile.TemporaryDirectory() as directory:
            def sleep(seconds):
                clock.sleep(seconds)
                state = c.read_json(Path(directory)/'status.json')
                if clock.now >= 4: c.atomic_json(Path(directory)/'stop.json', {'instance': state['instance']})
            output = io.StringIO()
            with patch.object(c, 'Adapter', lambda config: Observer()), patch.object(c.time, 'monotonic', clock), patch.object(c.time, 'sleep', sleep), patch.object(c.signal, 'signal'), contextlib.redirect_stdout(output):
                c.run(dict(config(), enabled=False), directory, dry_run=True)
            self.assertIn('would_acquire', output.getvalue())
            self.assertFalse((Path(directory)/'lease.json').exists())

    def test_windows_metadata_classifier(self):
        rows = [{'id': 'a', 'pid': 1, 'state': 1, 'muted': False, 'peak': .01}]
        self.assertEqual(p.session_sources(rows), ['a'])
        for field, value in [('pid', 0), ('state', 0), ('muted', True), ('peak', 0)]:
            self.assertFalse(p.session_sources([dict(rows[0], **{field: value})]))
        for peak in (float('nan'), float('inf'), -1, 2, None):
            with self.assertRaises(ValueError): p.session_sources([dict(rows[0], peak=peak)])

    def test_ssh_arguments_are_encoded_and_timeout(self):
        calls = []
        def runner(args, **kwargs):
            calls.append((args, kwargs))
            return subprocess.CompletedProcess(args, 0, json.dumps(snapshot('pc')).encode(), b'')
        adapter = c.Adapter(config(), runner)
        adapter.pc('probe')
        args, options = calls[0]
        self.assertIn('BatchMode=yes', args); self.assertEqual(options['timeout'], 2)
        self.assertNotIn('exact-endpoint', args[-1]); self.assertIn('base64', args[-1])
        with self.assertRaises(RuntimeError):
            c.Adapter(config(), lambda *a, **k: subprocess.CompletedProcess(a, 0, b'x'*(c.LIMIT+1), b'')).pc('probe')
        with self.assertRaises(ValueError):
            bad = config(); bad['pc_python'] = 'C:/x$(bad).exe'; c.Adapter(bad, runner).pc('probe')

    @unittest.skipIf(sys.platform == 'win32', 'coordinator runs on macOS; Windows pipes are not selectable')
    def test_real_bounded_subprocess(self):
        self.assertEqual(c.bounded_run([sys.executable, '-c', 'print("{}")']).stdout.strip(), b'{}')
        with self.assertRaises(RuntimeError):
            c.bounded_run([sys.executable, '-c', 'import sys;sys.stdout.write("x"*1000000)'])
        with self.assertRaises(subprocess.TimeoutExpired):
            c.bounded_run([sys.executable, '-c', 'import time;time.sleep(1)'], timeout=.05)

    def test_pc_port_open_waits_only_for_exclusive_access(self):
        for permanently_busy in (False, True):
            clock = Clock()
            attempts = []
            def open_port(port, baud, **kwargs):
                attempts.append(clock())
                if permanently_busy or clock() < .1:
                    raise OSError("could not open port: PermissionError(13, 'Access is denied.')")
                return 'opened'
            if permanently_busy:
                with self.assertRaisesRegex(RuntimeError, 'control port in use'):
                    p.open_control_port(open_port, 'COM7', clock, clock.sleep)
            else:
                self.assertEqual(p.open_control_port(open_port, 'COM7', clock, clock.sleep), 'opened')
            self.assertGreater(len(attempts), 1)
            self.assertLessEqual(clock(), .45)
        clock = Clock()
        with self.assertRaises(FileNotFoundError):
            p.open_control_port(lambda *a, **kw: (_ for _ in ()).throw(FileNotFoundError()),
                                'COM7', clock, clock.sleep)
        self.assertEqual(clock(), 0)

    def test_pair_bound_guard_rejects_stale_full_state(self):
        nonce, peer = '0123456789abcdef', 'aabbccddeeff'
        valid = {'nonce': nonce, 'peer': peer, 'connected': True, 'playing': False, 'manual_hold': True, 'media_allowed': False}
        self.assertTrue(p.guard_state({'host_handoff_state': valid}, nonce, peer)['pico']['manual_hold'])
        for bad in ({}, {'connected': True, 'playing': True, 'route_policy': {'manual_hold': False}},
                    {'host_handoff_state': dict(valid, nonce='old')}, {'host_handoff_state': dict(valid, peer='different')},
                    {'host_handoff_state': dict(valid, manual_hold=0)}):
            with self.assertRaises(RuntimeError): p.guard_state(bad, nonce, peer)

    def test_serial_stale_ack_and_boundaries(self):
        class Link:
            def __init__(self, lines): self.lines = iter(lines); self.closed = False; self.written = []
            def __enter__(self): return self
            def __exit__(self, *args): self.closed = True
            def reset_input_buffer(self): pass
            def write(self, data): self.written.append(data)
            def readline(self): return next(self.lines)
        expected = {'nonce': '0123456789abcdef', 'operation': 'return', 'accepted': True}
        for rows in ([b'@{"ack":true}\n'],
                     [b'@{"host_handoff_ack":{"nonce":"old"}}\n', b'@{"ack":true}\n'],
                     [b'@{"ack":false}\n']):
            link = Link(rows)
            with self.assertRaises(RuntimeError): p.serial_command('COM7', 'test', lambda *a, **k: link, expected=expected)
            self.assertTrue(link.closed)
        rows = [b'boot-key-text-not-logged\n', ('@'+json.dumps({'host_handoff_ack': expected})+'\n').encode(), b'@{"ack":true}\n']
        link = Link(rows)
        self.assertIn('host_handoff_ack', p.serial_command('COM7', 'test', lambda *a, **k: link, expected=expected))
        self.assertTrue(link.closed)
        link = Link([b'x'*(p.LIMIT+1)])
        with self.assertRaises(RuntimeError): p.serial_command('COM7', 'test', lambda *a, **k: link)

    def test_lease_cas_adapter(self):
        class Fake:
            config = config()
            def __init__(self): self.calls = []
            def mac(self, *args, **kwargs): self.calls.append(args); return {'restored': False, 'default_output_uid': 'hdmi'}
        fake = Fake()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'lease.json'
            c.save_lease(path, fake.config, 'speakers', 'instance')
            c.mark_lease_installed(path, fake.config, 'instance')
            self.assertEqual(c.restore_lease(fake, path, 'other')['reason'], 'previous_instance_lease')
            self.assertTrue(path.exists())
            c.restore_lease(fake, path, 'instance')
            self.assertEqual(fake.calls, [('restore', 'pods', 'speakers')]); self.assertFalse(path.exists())


class FakeHosts:
    def __init__(self, fail=None, manual=False):
        self.config = config(); self.calls = []; self.fail = fail; self.manual = manual; self.connected = False; self.routed = False
    def snapshots(self, **kwargs):
        result = values(['m'], route=self.routed) if self.target == 'mac' else values(pc=['p'])
        result['mac']['connected'] = self.connected
        return result
    def pc(self, op, **kwargs):
        self.calls.append(('pc', op))
        if self.fail == ('pc', op): raise RuntimeError('injected')
        if op in ('status', 'check'): return {'schema':1,'pico': {'manual_hold': self.manual, 'connected': True, 'playing': True, 'media_allowed': ('pc','yield') not in self.calls}}
        return {'schema':1,'accepted': True}
    def mac(self, op, *args, **kwargs):
        self.calls.append(('mac', op))
        if self.fail == ('mac', op): raise RuntimeError('injected')
        if op == 'connect': self.connected = True
        if op == 'route': self.routed = True
        if op == 'release': self.connected = False; self.routed = False
        if op == 'probe': return snapshot('mac', ['m'], self.routed) | {'connected': self.connected, 'default_output_uid': 'pods' if self.routed else 'speakers'}
        if op == 'release': return {'connected': False}
        if op == 'route': return {'default_output_uid': 'pods'}
        if op == 'route-name': return {'name': 'Paired Name', 'uid': 'pods'}
        if op == 'output-volume': return {'default_output_uid': 'pods' if self.routed else 'speakers', 'adjustable': True}
        if op == 'restore': self.routed = False
        return {'restored': True, 'default_output_uid': 'speakers'}


class AcquisitionTests(unittest.TestCase):
    def invoke(self, hosts, host, directory):
        hosts.target = host; clock = Clock(); events = []
        result = c.acquire(hosts, c.Request(host, 'm' if host=='mac' else 'p', 1, 0), Path(directory)/'lease.json', 'instance',
                           lambda *a, **k: events.append((a, k)), clock, clock.sleep)
        return result, clock.now, events

    def test_mac_routes_and_pc_releases_before_return(self):
        with tempfile.TemporaryDirectory() as directory:
            hosts = FakeHosts(); result, _, _ = self.invoke(hosts, 'mac', directory)
            self.assertTrue(result); self.assertIn(('mac', 'route'), hosts.calls)
            self.assertLess(hosts.calls.index(('pc', 'yield')), hosts.calls.index(('mac', 'connect')))
            hosts = FakeHosts(); result, _, _ = self.invoke(hosts, 'pc', directory)
            self.assertTrue(result)
            self.assertLess(hosts.calls.index(('mac', 'release')), hosts.calls.index(('pc', 'return')))

    def test_concurrent_manual_airpods_selection_is_not_leased(self):
        with tempfile.TemporaryDirectory() as directory:
            hosts = FakeHosts()
            original = hosts.mac
            def mac(op, *args, **kwargs):
                result = original(op, *args, **kwargs)
                if op == 'connect':
                    hosts.routed = True
                return result
            hosts.mac = mac
            result, _, events = self.invoke(hosts, 'mac', directory)
            self.assertFalse(result)
            self.assertTrue(hosts.routed)
            self.assertNotIn(('mac', 'route'), hosts.calls)
            self.assertNotIn(('mac', 'restore'), hosts.calls)
            self.assertFalse((Path(directory)/'lease.json').exists())
            self.assertIn((('blocked',), {'reason': 'Default output changed during handoff'}), events)

    def test_mac_fixed_volume_after_selection_rolls_back_owned_default(self):
        with tempfile.TemporaryDirectory() as directory:
            hosts = FakeHosts()
            original = hosts.mac
            def mac(op, *args, **kwargs):
                result = original(op, *args, **kwargs)
                if op == 'output-volume':
                    result['adjustable'] = False
                return result
            hosts.mac = mac
            result, _, events = self.invoke(hosts, 'mac', directory)
            self.assertFalse(result)
            self.assertFalse(hosts.routed)
            self.assertEqual(hosts.calls.count(('mac', 'route')), 1)
            self.assertEqual(hosts.calls.count(('mac', 'restore')), 1)
            self.assertFalse((Path(directory)/'lease.json').exists())
            self.assertIn((('blocked',), {'reason': 'Mac default output has no verified adjustable volume'}), events)

    def test_capture_output_before_connect_and_preserve_retry_lease(self):
        with tempfile.TemporaryDirectory() as directory:
            hosts = FakeHosts(); hosts.target = 'mac'
            path = Path(directory)/'lease.json'
            old_mac = hosts.mac
            def mac(op, *args, **kwargs):
                if op == 'connect':
                    self.assertEqual(c.read_json(path)['previous'], 'speakers')
                return old_mac(op, *args, **kwargs)
            hosts.mac = mac
            result, _, _ = self.invoke(hosts, 'mac', directory)
            self.assertTrue(result)
            c.save_lease(path, hosts.config, 'pods', 'new-instance')
            self.assertEqual(c.read_json(path)['previous'], 'speakers')
            self.assertEqual(c.read_json(path)['instance'], 'new-instance')

    def test_cancel_and_firmware_refusal_never_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            hosts = FakeHosts(); hosts.target = 'pc'; events = []
            self.assertFalse(c.acquire(hosts, c.Request('pc', 'p', 1, 0), Path(directory)/'lease.json', 'i', lambda *a, **k: events.append(a), cancelled=lambda: True))
            self.assertEqual(hosts.calls, [])
            old_pc = hosts.pc
            def pc(op, **kwargs):
                if op == 'return':
                    hosts.calls.append(('pc', op)); raise c.GrantRefused('firmware_refused')
                return old_pc(op, **kwargs)
            hosts.pc = pc
            self.assertFalse(self.invoke(hosts, 'pc', directory)[0])
            self.assertEqual(hosts.calls.count(('pc', 'return')), 1)

    def test_deadline_and_candidate_stop_cancel_before_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            clock = Clock(); hosts = FakeHosts(); hosts.target = 'pc'
            def snapshots(**kwargs): clock.sleep(2); return values(pc=['p'])
            hosts.snapshots = snapshots
            old_pc = hosts.pc
            def pc(op, **kwargs):
                clock.sleep(min(2, kwargs.get('timeout', 2)))
                if op in ('status', 'check'): return {'schema':1,'pico': {'manual_hold': False, 'connected': False, 'playing': False, 'media_allowed': False}}
                return old_pc(op, **kwargs)
            hosts.pc = pc
            self.assertFalse(c.acquire(hosts, c.Request('pc', 'p', 1, 0), Path(directory)/'lease.json', 'i', lambda *a, **k: None, clock, clock.sleep))
            self.assertLessEqual(clock.now, 45)
            self.assertLessEqual(hosts.calls.count(('pc', 'return')), 2)
            hosts = FakeHosts(); hosts.target = 'pc'; hosts.snapshots = lambda **kwargs: values()
            self.assertFalse(self.invoke(hosts, 'pc', directory)[0]); self.assertEqual(hosts.calls, [])

    def test_live_failed_pending_lease_never_undoes_later_manual_route(self):
        with tempfile.TemporaryDirectory() as directory:
            hosts = FakeHosts()
            original = hosts.snapshots
            def snapshots(**kwargs):
                result = original(**kwargs)
                result['mac']['output_uids'] = ['speakers']
                return result
            hosts.snapshots = snapshots
            self.assertFalse(self.invoke(hosts,'mac',directory)[0])
            path=Path(directory)/'lease.json';self.assertFalse(path.exists())
            hosts.routed=True;hosts.connected=True # subsequent manual/native Sound selection
            before=hosts.calls.count(('mac','restore'))
            self.assertFalse(c.restore_lease(hosts,path,'instance')['restored'])
            self.assertEqual(hosts.calls.count(('mac','restore')),before)
            # A crash/old-shape pending lease is equally non-authoritative.
            c.save_lease(path,hosts.config,'speakers','instance')
            old=c.read_json(path);old.pop('phase');c.atomic_json(path,old)
            self.assertEqual(c.restore_lease(hosts,path)['reason'],'uninstalled_pending_lease')
            self.assertEqual(hosts.calls.count(('mac','restore')),before)
            # Current user-selected AirPods cannot adopt a stale pending lease.
            c.save_lease(path,hosts.config,'speakers','instance')
            self.assertIsNone(c.save_lease(path,hosts.config,'pods','new-instance'))
            self.assertFalse(path.exists())

    def test_review_source_replacement_unknown_and_late_stop(self):
        for mode in ('replace', 'unknown', 'late_stop'):
            with tempfile.TemporaryDirectory() as directory:
                hosts = FakeHosts(); hosts.target = 'pc'; seen = [0]
                original = hosts.snapshots
                def snapshots(**kwargs):
                    seen[0] += 1
                    if mode == 'unknown' and seen[0] == 2: raise RuntimeError('offline')
                    if mode == 'replace' and seen[0] >= 2: return values(pc=['baseline_other'])
                    if mode == 'late_stop' and ('pc','return') in hosts.calls: return values()
                    return original()
                hosts.snapshots = snapshots
                result, _, _ = self.invoke(hosts, 'pc', directory)
                self.assertFalse(result)
                self.assertLessEqual(hosts.calls.count(('pc','return')), 1)
                if mode != 'late_stop': self.assertNotIn(('mac','release'), hosts.calls)

    def test_legacy_config_cannot_select_fixed_volume_aggregate(self):
        with tempfile.TemporaryDirectory() as directory:
            hosts = FakeHosts()
            hosts.config['mac_handoff_output'] = True
            original = hosts.snapshots
            def snapshots(**kwargs):
                result = original(**kwargs)
                result['mac']['output_uids'] = ['speakers', c.aggregate_uid(hosts.config)]
                return result
            hosts.snapshots = snapshots
            self.assertFalse(self.invoke(hosts, 'mac', directory)[0])
            self.assertNotIn(('mac', 'prepare-output'), hosts.calls)
            self.assertNotIn(('mac', 'route'), hosts.calls)
            self.assertFalse((Path(directory)/'lease.json').exists())

    def test_opt_in_sound_fallback_checks_permission_route_and_original_intent(self):
        for scenario in ('success', 'untrusted', 'stopped', 'user_selected', 'pico_enabled', 'unverified'):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                hosts = FakeHosts()
                hosts.config['mac_sound_selector'] = '/dedicated/AirPods Handoff'
                original_snapshots = hosts.snapshots
                original_pc = hosts.pc
                def snapshots(**kwargs):
                    result = original_snapshots(**kwargs)
                    if not hosts.routed:
                        result['mac']['output_uids'] = ['speakers']
                    if scenario == 'stopped' and ('sound', 'prepare-sound') in hosts.calls:
                        result['mac']['sources'] = []
                    return result
                def pc(op, **kwargs):
                    result = original_pc(op, **kwargs)
                    if op == 'check' and scenario == 'pico_enabled':
                        result['pico']['media_allowed'] = True
                    return result
                def sound(op, *args, **kwargs):
                    hosts.calls.append(('sound', op))
                    if op == 'sound-permission':
                        return {'trusted': scenario != 'untrusted'}
                    if op == 'prepare-sound':
                        if scenario == 'user_selected':
                            hosts.routed = True
                        return {'opened': True}
                    self.assertEqual(args, ('Paired Name', 'pods', 'speakers', 'm'))
                    if op == 'inspect-sound':
                        return {'ready': True}
                    if scenario != 'unverified':
                        hosts.routed = True
                    return {'adjustable': scenario != 'unverified', 'default_output_uid': 'pods'}
                hosts.snapshots, hosts.pc, hosts.sound = snapshots, pc, sound
                result, _, events = self.invoke(hosts, 'mac', directory)
                self.assertEqual(result, scenario == 'success')
                self.assertLess(hosts.calls.index(('pc', 'yield')), hosts.calls.index(('sound', 'sound-permission')))
                self.assertEqual(hosts.calls.count(('sound', 'select-sound')), int(scenario in ('success', 'unverified')))
                self.assertNotIn(('mac', 'route'), hosts.calls)
                self.assertEqual((Path(directory)/'lease.json').exists(), scenario == 'success')
                if scenario == 'success':
                    self.assertIn((('acquired',), {'host': 'mac', 'attempt': 1, 'activation': 'sound_selector'}), events)

    def test_sound_selector_launches_exact_app_with_private_response_and_expiry(self):
        with tempfile.TemporaryDirectory() as directory:
            app = Path(directory)/'Dedicated Sound Selector.app'
            executable = app/'Contents/MacOS/Dedicated Sound Selector'
            executable.parent.mkdir(parents=True)
            executable.touch()
            contents = executable.parents[1]
            plist = contents/'Info.plist'
            identity = {'CFBundleExecutable': executable.name,
                        'CFBundleIdentifier': 'org.usbpods.handoff.sound-selector'}
            plist.write_bytes(c.plistlib.dumps(identity))
            received = []
            def runner(args, **kwargs):
                self.assertEqual(args[:6], ['/usr/bin/open', '-W', '-n', '-g', '-a', str(app.resolve())])
                output = Path(args[args.index('--stdout')+1])
                error = Path(args[args.index('--stderr')+1])
                self.assertEqual(output.parent, error.parent)
                self.assertEqual(output.parent.stat().st_mode & 0o777, 0o700)
                received.append(output.parent)
                arguments = args[args.index('--args')+1:]
                self.assertEqual(arguments[:5], ['select-sound', 'Paired Name', 'pods', 'speaker', 'm:1:2'])
                self.assertGreater(float(arguments[5]), c.time.time())
                self.assertLess(float(arguments[5])-c.time.time(), kwargs['timeout'])
                output.write_bytes(b'{"adjustable":true,"default_output_uid":"pods"}\n')
                return subprocess.CompletedProcess(args, 0, b'', b'')
            cfg = dict(config(), mac_sound_selector=str(executable))
            adapter = c.Adapter(cfg, runner)
            self.assertTrue(adapter.sound('select-sound', 'Paired Name', 'pods', 'speaker', 'm:1:2', timeout=5)['adjustable'])
            self.assertFalse(received[0].exists())
            with self.assertRaisesRegex(c.GrantRefused, 'insufficient time'):
                adapter.sound('select-sound', timeout=3)
            plist.write_bytes(c.plistlib.dumps(dict(identity, CFBundleExecutable='another-executable')))
            with self.assertRaisesRegex(ValueError, 'identity'):
                adapter.sound('sound-permission')

    def test_sound_selector_is_disabled_by_default_and_requires_absolute_path(self):
        cfg = config()
        self.assertEqual(c.Adapter(cfg).sound_status(), 'disabled')
        with self.assertRaises(ValueError):
            c.config_decode(dict(cfg, mac_sound_selector='path/selector'))
        cfg = c.config_decode(dict(cfg, mac_sound_selector='/dedicated/AirPods Handoff'))
        for value, expected in (({'trusted': True}, 'trusted'), ({'trusted': False}, 'permission_required')):
            adapter = c.Adapter(cfg)
            with patch.object(adapter, 'sound', return_value=value) as sound:
                self.assertEqual(adapter.sound_status(), expected)
                sound.assert_called_once_with('sound-permission')

    def test_mac_output_hidden_is_terminal_and_actionable(self):
        with tempfile.TemporaryDirectory() as directory:
            hosts = FakeHosts()
            original = hosts.snapshots
            def snapshots(**kwargs):
                result = original(**kwargs)
                result['mac']['output_uids'] = ['speakers']
                return result
            hosts.snapshots = snapshots
            result, _, events = self.invoke(hosts,'mac',directory)
            self.assertFalse(result); self.assertEqual(hosts.calls.count(('mac','connect')),1)
            self.assertNotIn(('mac','route'),hosts.calls)
            self.assertTrue(any(e[1].get('reason')=='Mac output hidden: select AirPods in Sound' for e in events))

    def test_review_release_must_verify_reply_and_fresh_link(self):
        for bad in ({}, {'connected': True}, 'still_connected'):
            with tempfile.TemporaryDirectory() as directory:
                hosts=FakeHosts();hosts.target='pc';original=hosts.mac
                def mac(op,*args,**kwargs):
                    result=original(op,*args,**kwargs)
                    if op=='release':
                        if bad=='still_connected':hosts.connected=True;return {'connected':False}
                        return bad
                    return result
                hosts.mac=mac
                self.assertFalse(self.invoke(hosts,'pc',directory)[0])
                self.assertNotIn(('pc','return'),hosts.calls)

    def test_live_mac_release_observation_settles_without_repeating_mutation(self):
        for delayed in ('acl', 'route', 'both'):
            with tempfile.TemporaryDirectory() as directory:
                clock=Clock();hosts=FakeHosts();hosts.target='pc';hosts.connected=hosts.routed=True
                original=hosts.snapshots
                def snapshots(**kwargs):
                    state=original()
                    if ('mac','release') in hosts.calls:
                        state['mac']['connected']=delayed in ('acl','both') and clock.now<.75
                        state['mac']['route_selected']=delayed in ('route','both') and clock.now<.75
                        state['mac']['default_output_uid']='pods' if state['mac']['route_selected'] else 'speakers'
                    return state
                hosts.snapshots=snapshots
                result=c.acquire(hosts,c.Request('pc','p',1,0),Path(directory)/'lease.json','instance',lambda *a,**k:None,clock,clock.sleep)
                self.assertTrue(result);self.assertGreaterEqual(clock.now,.75);self.assertLessEqual(clock.now,3)
                self.assertEqual(hosts.calls.count(('mac','release')),1)
                self.assertEqual(hosts.calls.count(('pc','return')),1)

    def test_live_mac_release_wait_cancels_on_sustained_link_or_invalid_demand(self):
        for failure in ('connected','selected','candidate_stops','candidate_replaced','mac_active','unknown'):
            with tempfile.TemporaryDirectory() as directory:
                clock=Clock();hosts=FakeHosts();hosts.target='pc';original=hosts.snapshots;events=[]
                def snapshots(**kwargs):
                    state=original()
                    if ('mac','release') not in hosts.calls:return state
                    state['mac']['connected']=failure!='selected'
                    state['mac']['route_selected']=failure=='selected'
                    state['mac']['default_output_uid']='pods' if state['mac']['route_selected'] else 'speakers'
                    if clock.now>=.5:
                        # Without cancellation the route becomes eligible at.75s.
                        if failure not in ('connected','selected') and clock.now>=.75:state['mac']['connected']=False
                        if failure=='candidate_stops':state['pc']['sources']=[]
                        if failure=='candidate_replaced':state['pc']['sources']=state['pc']['held_sources']=['baseline_other']
                        if failure=='mac_active':state['mac']['sources']=state['mac']['held_sources']=['m']
                        if failure=='unknown':raise RuntimeError('observer lost')
                    return state
                hosts.snapshots=snapshots
                result=c.acquire(hosts,c.Request('pc','p',1,0),Path(directory)/'lease.json','instance',lambda *a,**k:events.append((a,k)),clock,clock.sleep)
                self.assertFalse(result);self.assertLessEqual(clock.now,3)
                self.assertEqual(hosts.calls.count(('mac','release')),1)
                self.assertNotIn(('pc','return'),hosts.calls)
                if failure in ('connected','selected'):
                    self.assertEqual(clock.now,3)
                    self.assertTrue(any(e[1].get('reason')=='Mac audio release did not settle within 3 seconds' for e in events))

    def test_pc_return_requires_retired_aggregate_to_be_unselected(self):
        with tempfile.TemporaryDirectory() as directory:
            hosts = FakeHosts()
            original = hosts.snapshots
            aggregate = c.aggregate_uid(hosts.config)
            def snapshots(**kwargs):
                result = original(**kwargs)
                result['mac']['default_output_uid'] = aggregate
                result['mac']['output_uids'].append(aggregate)
                return result
            hosts.snapshots = snapshots
            self.assertFalse(self.invoke(hosts, 'pc', directory)[0])
            self.assertNotIn(('pc', 'return'), hosts.calls)

    def test_live_idle_acl_hidden_output_is_stably_released_audio(self):
        for interruption in (None,'visible','selected'):
            with tempfile.TemporaryDirectory() as directory:
                clock=Clock();hosts=FakeHosts();hosts.target='pc';original=hosts.snapshots;events=[];samples=[]
                def snapshots(**kwargs):
                    state=original()
                    if ('mac','release') in hosts.calls:
                        samples.append(clock.now)
                        state['mac']['connected']=True
                        state['mac']['output_uids']=['speakers']
                        if interruption and .5<=clock.now<.75:
                            state['mac']['output_uids']=['pods','speakers']
                            if interruption=='selected':
                                state['mac']['route_selected']=True;state['mac']['default_output_uid']='pods'
                    return state
                hosts.snapshots=snapshots
                result=c.acquire(hosts,c.Request('pc','p',1,0),Path(directory)/'lease.json','instance',lambda *a,**k:events.append((a,k)),clock,clock.sleep)
                self.assertTrue(result);self.assertGreaterEqual(clock.now,1 if interruption is None else 1.75)
                self.assertEqual(hosts.calls.count(('mac','release')),1)
                self.assertEqual(hosts.calls.count(('pc','return')),1)
                acquired=[data for kind,data in events if kind[0]=='acquired']
                self.assertEqual(acquired[0]['release_evidence'],'idle_acl_output_hidden')
                self.assertGreaterEqual(len(set(samples)),2)

    def test_live_mac_inventory_omissions_and_contradictions_cannot_mean_hidden(self):
        invalids=[{}, {'output_uids':None}, {'output_uids':'speakers'}, {'output_uids':[None]},
                  {'output_uids':['speakers','speakers']}, {'default_output_uid':''},
                  {'default_output_uid':'unknown'}, {'default_output_uid':'pods','output_uids':['pods','speakers'],'route_selected':False}]
        for replacement in invalids:
            with tempfile.TemporaryDirectory() as directory:
                clock=Clock();hosts=FakeHosts();hosts.target='pc';original=hosts.snapshots
                def snapshots(**kwargs):
                    state=original()
                    if ('mac','release') in hosts.calls:
                        state['mac']['connected']=True;state['mac']['output_uids']=['speakers']
                        if not replacement:del state['mac']['output_uids']
                        else:state['mac'].update(replacement)
                    return state
                hosts.snapshots=snapshots
                self.assertFalse(c.acquire(hosts,c.Request('pc','p',1,0),Path(directory)/'lease.json','instance',lambda *a,**k:None,clock,clock.sleep))
                self.assertNotIn(('pc','return'),hosts.calls)
        value=snapshot('mac');del value['default_output_uid']
        with self.assertRaises(ValueError):c.observation(value,'mac',target_uid='pods')

    def test_live_release_wait_caps_final_observation_to_remaining_window(self):
        with tempfile.TemporaryDirectory() as directory:
            clock=Clock();hosts=FakeHosts();hosts.target='pc';original=hosts.snapshots;timeouts=[]
            def snapshots(**kwargs):
                state=original()
                if ('mac','release') in hosts.calls:
                    timeouts.append(kwargs['timeout'])
                    if clock.now>=2.75:clock.sleep(min(2,kwargs['timeout']))
                    state['mac']['connected']=True # visible route cannot use hidden fallback
                return state
            hosts.snapshots=snapshots
            self.assertFalse(c.acquire(hosts,c.Request('pc','p',1,0),Path(directory)/'lease.json','instance',lambda *a,**k:None,clock,clock.sleep))
            self.assertEqual(clock.now,3);self.assertEqual(timeouts[-1],.25)
            self.assertNotIn(('pc','return'),hosts.calls)

    def test_snapshot_subprocesses_receive_the_shared_observation_budget(self):
        calls=[];cfg=config()
        def runner(args,**kwargs):
            calls.append(kwargs['timeout']);host='mac' if args[0]==cfg['mac_helper'] else 'pc'
            return subprocess.CompletedProcess(args,0,json.dumps(snapshot(host)).encode(),b'')
        result=c.Adapter(cfg,runner).snapshots(timeout=.4)
        self.assertEqual(sorted(calls),[.4,.4]);self.assertEqual(result['pc']['identity'],cfg['pc_endpoint'])

    def test_review_uncertain_connect_timeout_never_opens_second(self):
        with tempfile.TemporaryDirectory() as directory:
            hosts=FakeHosts();hosts.target='mac';original=hosts.mac
            def mac(op,*args,**kwargs):
                if op=='connect':
                    hosts.calls.append(('mac',op));raise subprocess.TimeoutExpired('connect',25)
                return original(op,*args,**kwargs)
            hosts.mac=mac
            self.assertFalse(self.invoke(hosts,'mac',directory)[0])
            self.assertEqual(hosts.calls.count(('mac','connect')),1)

    def test_pc_meter_gap_during_grant_waits_for_same_audible_session(self):
        for mode in ('resumed', 'replaced', 'peer_started', 'silent'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                hosts = FakeHosts()
                observations = []
                def snapshots(**kw):
                    observations.append(None)
                    n = len(observations)
                    if n == 1 or (n >= 4 and mode == 'resumed'):
                        return values(pc=['p'])
                    if n >= 3 and mode == 'replaced': return values(pc=['other'])
                    result = values(mac=['m'] if n >= 3 and mode == 'peer_started' else [])
                    result['pc'].update(held_sources=['p'], busy_unknown=True)
                    return result
                hosts.snapshots = snapshots
                ok, elapsed, _ = self.invoke(hosts, 'pc', directory)
                self.assertEqual(ok, mode == 'resumed')
                self.assertEqual(hosts.calls.count(('pc','return')), int(ok))
                if not ok: self.assertNotIn(('mac','release'), hosts.calls)
                self.assertLessEqual(elapsed, 1.51)

    def test_accepted_pc_return_survives_slow_settle_without_reissuing(self):
        for eventually_playing in (True, False):
            with self.subTest(eventually_playing=eventually_playing), tempfile.TemporaryDirectory() as directory:
                hosts = FakeHosts(); hosts.target = 'pc'
                clock = Clock()
                original = hosts.pc
                def pc(op, **kwargs):
                    result = original(op, **kwargs)
                    if op == 'check' and ('pc','return') in hosts.calls:
                        result['pico']['playing'] = eventually_playing and clock() >= 19
                    return result
                hosts.pc = pc
                ok = c.acquire(hosts, c.Request('pc','p',1,0), Path(directory)/'lease.json',
                               'instance', lambda *a, **kw: None, clock, clock.sleep)
                self.assertEqual(ok, eventually_playing)
                self.assertEqual(hosts.calls.count(('pc','return')), 1)
                self.assertEqual(hosts.calls.count(('mac','release')), 1)
                self.assertGreaterEqual(clock(), 19)
                self.assertLessEqual(clock(), 45)

    def test_review_wrong_initial_pair_never_releases_mac(self):
        with tempfile.TemporaryDirectory() as directory:
            hosts = FakeHosts(); hosts.target='pc'
            def pc(op, **kwargs):
                hosts.calls.append(('pc',op)); raise c.GrantRefused('wrong_pair')
            hosts.pc = pc
            self.assertFalse(self.invoke(hosts,'pc',directory)[0])
            self.assertNotIn(('mac','release'),hosts.calls)
            self.assertNotIn(('mac','restore'),hosts.calls)
            self.assertEqual(hosts.calls, [('pc','check')])

    def test_manual_hold_release_failure_and_retry_budget(self):
        for failure, manual in ((None, True), (('mac', 'release'), False), (('pc', 'return'), False)):
            with tempfile.TemporaryDirectory() as directory:
                hosts = FakeHosts(failure, manual); result, elapsed, _ = self.invoke(hosts, 'pc', directory)
                self.assertFalse(result); self.assertLessEqual(elapsed, 45)
                self.assertLessEqual(hosts.calls.count(('pc', 'return')), 2)
                self.assertNotIn(('mac', 'connect'), hosts.calls)
                if manual or failure == ('mac', 'release'): self.assertNotIn(('pc', 'return'), hosts.calls)


if __name__ == '__main__': unittest.main()
