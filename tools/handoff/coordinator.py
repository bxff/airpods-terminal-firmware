"""Opt-in metadata-only MBP/USBPods playback handoff coordinator."""
import argparse
from contextlib import contextmanager, ExitStack
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
import json
import math
import os
from pathlib import Path
import plistlib
import re
import signal
import selectors
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

SCHEMA = 1
LABEL = 'com.airpods-terminal.handoff'
HOME = Path.home() / 'Library/Application Support/AirPods Terminal Handoff'
LIMIT = 65536


class GrantRefused(RuntimeError):
    pass


class RequestQuiet(GrantRefused):
    """The original Windows session still holds IO but its meter reads silent."""


def read_json(path):
    data = Path(path).read_bytes()
    if len(data) > LIMIT:
        raise ValueError('JSON file exceeds bound')
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError('Expected JSON object')
    return value


def atomic_json(path, data):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as out:
            json.dump(data, out); out.flush(); os.fsync(out.fileno())
        os.chmod(name, 0o600)
        os.replace(name, path)
        if hasattr(os, 'O_DIRECTORY'):
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try: os.fsync(directory)
            finally: os.close(directory)
    finally:
        if os.path.exists(name): os.unlink(name)


def config_decode(value):
    required = ('address', 'mac_output_uid', 'ssh_host', 'pc_python', 'pc_probe', 'pc_endpoint', 'port', 'mac_helper')
    if value.get('schema') != SCHEMA or type(value.get('enabled')) is not bool:
        raise ValueError('Configuration missing schema1/explicit enabled flag')
    for field in required:
        text = value.get(field)
        if not isinstance(text, str) or not text or len(text) > 2048 or any(ord(c) < 32 for c in text):
            raise ValueError('Missing/invalid configuration ' + field)
    address = value['address'].replace(':', '').replace('-', '').lower()
    if not re.fullmatch('[0-9a-f]{12}', address) or address in ('0'*12, 'f'*12):
        raise ValueError('Exact paired address required')
    if not re.fullmatch('[A-Za-z0-9_.-]+', value['ssh_host']) or value['ssh_host'].startswith('-'):
        raise ValueError('Expected an SSH alias, not shell code')
    if not re.fullmatch('COM[1-9][0-9]*', value['port'], re.I):
        raise ValueError('Exact Windows COM port required')
    for flag in ('mac_handoff_output', 'prefer_new_playback'):
        if type(value.get(flag, False)) is not bool: raise ValueError('Expected boolean ' + flag)
    selector = value.get('mac_sound_selector')
    if selector is not None and (not isinstance(selector, str) or len(selector) > 2048 or
                                 any(ord(char) < 32 for char in selector) or not Path(selector).is_absolute()):
        raise ValueError('Expected an absolute Mac Sound selector executable path')
    result = dict(value); result['address'] = address
    return result


def aggregate_uid(config):
    return 'org.usbpods.handoff.output.' + config['mac_output_uid']


def lease_decode(value, config):
    if value.get('schema') != SCHEMA or value.get('address') != config['address'] or value.get('installed') not in (config['mac_output_uid'], aggregate_uid(config)):
        raise ValueError('Old or unrelated output lease; manual recovery required')
    if any(not isinstance(value.get(k), str) or not value[k] for k in ('previous', 'installed', 'instance')):
        raise ValueError('Incomplete output lease')
    phase = value.get('phase', 'pending')
    if phase not in ('pending', 'installed'): raise ValueError('Unknown output lease phase')
    return dict(value, phase=phase)


def observation(value, host, identity=None, target_uid=None):
    if not isinstance(value, dict) or value.get('schema') != 2 or value.get('host') != host:
        raise ValueError('Unknown observer schema/host')
    reported = value.get('identity')
    if not isinstance(reported, str) or not reported or len(reported)>4096 or identity is not None and reported != identity:
        raise ValueError('Missing/changed observer identity')
    sources = value.get('sources')
    if not isinstance(sources, (list, frozenset)) or len(sources) > 256 or any(not isinstance(s, str) or not s or len(s) > 4096 for s in sources):
        raise ValueError('Invalid source metadata')
    if any(type(value.get(k)) is not bool for k in ('connected', 'route_selected')):
        raise ValueError('Missing route evidence')
    if host == 'mac':
        outputs, default = value.get('output_uids'), value.get('default_output_uid')
        if not isinstance(outputs, list) or len(outputs)>256 or any(not isinstance(uid,str) or not uid or len(uid)>4096 for uid in outputs) or len(set(outputs)) != len(outputs) or not isinstance(default,str) or not default or default not in outputs:
            raise ValueError('Incomplete Mac output inventory')
        member = value.get('aggregate_active', False)
        if type(member) is not bool or (target_uid and member and default != 'org.usbpods.handoff.output.' + target_uid):
            raise ValueError('Contradictory aggregate membership')
        if target_uid is not None and value['route_selected'] != (default == target_uid):
            raise ValueError('Contradictory Mac output route')
    held = value.get('held_sources')
    if not isinstance(held, (list, frozenset)) or len(held) > 256 or any(not isinstance(s, str) or not s or len(s)>4096 for s in held) or not set(sources).issubset(held):
        raise ValueError('Invalid continuing-IO metadata')
    uncertain = value.get('busy_unknown')
    if type(uncertain) is not bool: raise ValueError('Invalid activity uncertainty')
    return dict(value, sources=frozenset(sources), held_sources=frozenset(held), busy_unknown=uncertain)


@dataclass
class Source:
    active: bool
    since: float
    armed: bool
    held: bool
    episode: int = 0


@dataclass(frozen=True)
class Request:
    host: str
    source: str
    episode: int
    when: float
    displaced: frozenset = frozenset()


class Demand:
    def __init__(self):
        self.sources = {}; self.last = None; self.idle_since = None; self.sequence = 0
        self.known = False

    def prime(self):
        self.sources.clear(); self.last = self.idle_since = None; self.known = False

    def update(self, active, now, held=None):
        if not math.isfinite(now):
            self.prime(); return []
        if self.last is not None and (now < self.last or now - self.last > 2):
            self.prime()
        held = active if held is None else held
        initial = not self.known
        self.known = True; self.last = now
        events = []
        for key in sorted(self.sources.keys() | active | held):
            source = self.sources.get(key)
            present, is_held = key in active, key in held
            if source is None:
                source = self.sources[key] = Source(present, now, not initial, is_held)
            elif present != source.active or is_held != source.held:
                if (present or is_held) and not source.held and now-source.since >= 1:
                    source.armed = True
                source.active = present; source.held = is_held; source.since = now
            # A new Windows session can pre-roll in silence. Only a real IO stop
            # re-arms a consumed episode. Held silence preserves its prior state.
            if not is_held and now - source.since >= 1:
                source.armed = True
            if present and source.armed and now - source.since >= .5:
                source.armed = False; self.sequence += 1
                source.episode = self.sequence
                events.append((key, self.sequence, now))
        retained = [(k, v) for k, v in self.sources.items() if v.active or v.held or now - v.since < 60]
        self.sources = dict(sorted(retained, key=lambda item: (not (item[1].active or item[1].held), -item[1].since))[:512])
        if active:
            self.idle_since = None
        elif self.idle_since is None:
            self.idle_since = now
        return events

    def idle(self, now):
        return self.known and self.last is not None and now - self.last <= 2 and self.idle_since is not None and now - self.idle_since >= 1

    @property
    def busy(self):
        return self.known and any(s.active for s in self.sources.values())

    def baseline(self):
        for source in self.sources.values():
            if source.active or source.held: source.armed = False


class Arbiter:
    def __init__(self, identities=None, prefer_new=False):
        self.prefer_new = prefer_new
        self.demand = {host: Demand() for host in ('mac', 'pc')}
        self.displaced_pc = frozenset()
        self.owner = None; self.pending = {}; self.blocked_until = 0; self.last = None
        self.mac_connected = False; self.mac_route_selected = False; self.reason = 'priming'; self.identities = identities or {}

    def prime(self, reason='observation_unknown'):
        self.displaced_pc = frozenset()
        for tracker in self.demand.values(): tracker.prime()
        self.pending.clear(); self.last = None; self.reason = reason
        self.owner = None; self.mac_connected = False; self.mac_route_selected = False; self.blocked_until = 0

    def settled(self, owner, now, displaced=frozenset()):
        self.displaced_pc = displaced if owner == 'mac' else frozenset()
        self.owner = owner; self.pending.clear(); self.blocked_until = now + 2; self.last = now
        for tracker in self.demand.values(): tracker.baseline()
        self.reason = 'settling'

    def update(self, values, now):
        if not math.isfinite(now):
            self.prime('invalid_clock'); return None
        if self.last is not None and (now < self.last or now - self.last > 2):
            self.prime('wake_or_gap')
        self.last = now
        try:
            snapshots = {host: observation(values[host], host, self.identities.get(host)) for host in ('mac', 'pc')}
        except (ValueError, KeyError, TypeError):
            self.prime(); return None
        native_mac = snapshots['mac']['connected']
        selected = native_mac and snapshots['mac']['route_selected']
        if selected and not self.mac_route_selected:
            self.owner = 'mac'; self.pending.clear(); self.blocked_until = max(self.blocked_until, now+2)
            for tracker in self.demand.values(): tracker.prime()
        elif self.mac_connected and not native_mac and self.owner == 'mac':
            # Loss reason is ambiguous. Suppress the continuing epoch, but a
            # genuinely fresh idle→active request may return later.
            self.pending.clear()
            for tracker in self.demand.values(): tracker.prime()
            self.owner = None
        if not selected:
            self.displaced_pc = frozenset()
        self.displaced_pc &= snapshots['pc']['held_sources']
        self.mac_connected = native_mac; self.mac_route_selected = selected
        for host, tracker in self.demand.items():
            for key, sequence, when in tracker.update(snapshots[host]['sources'], now, snapshots[host]['held_sources']):
                if now >= self.blocked_until:
                    self.pending[host] = Request(host, key, sequence, when)
        if now < self.blocked_until:
            for tracker in self.demand.values(): tracker.baseline()
            self.pending.clear(); self.reason = 'settling'; return None
        for host, request in list(self.pending.items()):
            source = self.demand[host].sources.get(request.source)
            if source is None or not source.active or source.episode != request.episode or now - request.when > 10:
                del self.pending[host]
        # Only a verified Mac takeover can remember a displaced Windows player.
        # A manual Mac selection, idle computer or different session grants no return.
        mac = snapshots['mac']
        audible = self.displaced_pc & snapshots['pc']['sources']
        if (audible and not self.pending and self.owner == 'mac' and self.demand['mac'].idle(now)
                and not mac['held_sources'] and not mac['busy_unknown']):
            key = min(audible)
            self.pending['pc'] = Request('pc', key, self.demand['pc'].sources[key].episode, now)
        for host in sorted(self.pending, key=lambda h: (self.pending[h].when, h != 'mac')):
            request = self.pending[host]
            other = 'pc' if host == 'mac' else 'mac'
            if host == self.owner and not (host == 'mac' and not snapshots['mac']['route_selected']):
                del self.pending[host]; continue
            if snapshots[other]['busy_unknown']:
                self.reason = other + '_activity_unknown'; continue
            # Only an established stream may be displaced. Simultaneous starts,
            # or a new source appearing during the transfer, get no such grant.
            other_sources = snapshots[other]['sources']
            since = self.demand[host].sources[request.source].since
            older = self.prefer_new and other_sources and all(
                self.demand[other].sources[key].since + 1 <= since for key in other_sources)
            if older:
                request = replace(request, displaced=other_sources)
            elif self.owner == other and self.demand[other].busy:
                self.reason = other + '_playing'; continue
            if not older and not self.demand[other].idle(now):
                self.reason = other + '_not_idle'; continue
            self.reason = 'grant_' + host
            self.displaced_pc = frozenset()
            self.pending.clear()  # single grant linearization point
            return request
        if not self.pending: self.reason = 'waiting_for_new_playback'
        return None


def bounded_run(args, capture_output=True, timeout=2):
    # Drain both pipes with a hard byte bound before retaining arbitrary output.
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
        selector = selectors.DefaultSelector()
        buffers = {child.stdout: bytearray(), child.stderr: bytearray()}
        for pipe in buffers: selector.register(pipe, selectors.EVENT_READ)
        deadline = time.monotonic() + timeout
        try:
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0: raise subprocess.TimeoutExpired(args, timeout)
                for key, _ in selector.select(min(.1, remaining)):
                    data = os.read(key.fileobj.fileno(), 4096)
                    if not data: selector.unregister(key.fileobj); continue
                    buffers[key.fileobj].extend(data)
                    if len(buffers[key.fileobj]) > LIMIT: raise RuntimeError('Host response exceeds bound')
            code = child.wait(timeout=max(.01, deadline-time.monotonic()))
            return subprocess.CompletedProcess(args, code, bytes(buffers[child.stdout]), bytes(buffers[child.stderr]))
        except BaseException:
            child.kill(); child.wait(); raise
        finally: selector.close()


class Adapter:
    def __init__(self, config, runner=bounded_run):
        self.config = config; self.runner = runner

    def call(self, args, timeout=2):
        started = time.monotonic()
        result = self.runner(args, capture_output=True, timeout=timeout)
        if args[0] == 'ssh' and result.returncode == 255:
            raise RuntimeError('PC handoff helper unreachable over SSH')
        if result.returncode == 2 and len(result.stderr) <= LIMIT:
            try: refused = json.loads(result.stderr).get('error') == 'firmware_refused'
            except (ValueError, AttributeError): refused = False
            if refused: raise GrantRefused('firmware_refused')
        if time.monotonic() - started > timeout or result.returncode:
            detail = ''
            if len(result.stderr) <= LIMIT:
                try:
                    error = json.loads(result.stderr).get('error')
                    if isinstance(error, str): detail = ': ' + error.replace('\n', ' ')[:160]
                except (ValueError, AttributeError): pass
            raise RuntimeError('Host helper failed or timed out' + detail)
        if len(result.stdout) > LIMIT or len(result.stderr) > LIMIT:
            raise RuntimeError('Host response exceeds bound')
        value = json.loads(result.stdout)
        if not isinstance(value, dict): raise RuntimeError('Invalid host object')
        return value

    def mac(self, operation, *args, timeout=2):
        return self.call([self.config['mac_helper'], operation, *args], timeout)

    def sound(self, operation, *args, timeout=2):
        # Launch the granted app in its own macOS permission context.
        executable = Path(self.config['mac_sound_selector']).resolve()
        if (executable.parts[-3:-1] != ('Contents', 'MacOS') or
                executable.parents[2].suffix != '.app' or not executable.is_file()):
            raise ValueError('Expected the installed Sound selector app executable')
        app = executable.parents[2]
        with (app/'Contents/Info.plist').open('rb') as source:
            bundle = plistlib.load(source)
        if (bundle.get('CFBundleExecutable') != executable.name or
                bundle.get('CFBundleIdentifier') != 'org.usbpods.handoff.sound-selector'):
            raise ValueError('Unexpected Sound selector app identity')
        if operation == 'select-sound':
            if timeout <= 3.25:
                raise GrantRefused('Sound selection has insufficient time to verify')
            # The app checks expiry before issuing the action, in case it starts
            # late or survives termination of its LaunchServices launcher.
            args = (*args, str(time.time() + timeout - 3.25))
        with tempfile.TemporaryDirectory(prefix='airpods-sound-') as directory:
            output = Path(directory)/'output'
            errors = Path(directory)/'errors'
            command = ['/usr/bin/open', '-W', '-n', '-g', '-a', str(app), '--stdout', str(output),
                       '--stderr', str(errors), '--args', operation, *args]
            deadline = time.monotonic()+timeout
            try:
                result = self.runner(command, capture_output=True, timeout=timeout)
            except subprocess.TimeoutExpired as error:
                raise GrantRefused('Sound selector timed out during '+operation) from error
            while time.monotonic() < deadline:
                for path in (output, errors):
                    if not path.exists():
                        continue
                    with path.open('rb') as data:
                        message = data.read(LIMIT+1)
                    if len(message) > LIMIT:
                        raise RuntimeError('Sound selector response exceeds bound')
                    if not message.endswith(b'\n'):
                        continue
                    response = json.loads(message)
                    if not isinstance(response, dict):
                        raise RuntimeError('Invalid Sound selector response')
                    if path == output:
                        return response
                    error = response.get('error')
                    if isinstance(error, str):
                        raise RuntimeError(error.replace('\n', ' ')[:160])
                    raise RuntimeError('Sound selector failed')
                # LaunchServices can return before a short-lived app flushes output.
                if result.returncode and not output.exists() and not errors.exists():
                    raise RuntimeError('Could not launch the installed Sound selector')
                time.sleep(min(.02, max(0, deadline-time.monotonic())))
            raise GrantRefused('Sound selector gave no reply during '+operation)

    def sound_status(self):
        if not self.config.get('mac_sound_selector'):
            return 'disabled'
        try:
            return 'trusted' if self.sound('sound-permission').get('trusted') is True else 'permission_required'
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
            return 'unavailable'

    def pc(self, operation, timeout=2):
        c = self.config
        # Windows OpenSSH runs command text through cmd.exe. Encode the complete
        # Python invocation as base64; never interpolate endpoint/path shell text.
        import base64
        code = 'import runpy,sys;sys.argv=' + repr([c['pc_probe'], operation] +
            (['--endpoint', c['pc_endpoint']] if operation == 'probe' else
             ['--port', c['port']] + (['--peer', c['address']] if operation in ('return', 'yield', 'check') else []))) + ';runpy.run_path(sys.argv[0],run_name="__main__")'
        payload = base64.b64encode(code.encode()).decode()
        python = c['pc_python']
        if not re.fullmatch(r'[A-Za-z]:[\\/A-Za-z0-9_ .-]+', python) or '"' in python:
            raise ValueError('Unsafe Windows Python path')
        command = '"' + python + '" -c "import base64;exec(base64.b64decode(\'' + payload + '\'))"'
        return self.call(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=1',
                          '-o', 'ConnectionAttempts=1', c['ssh_host'], command], timeout)

    def snapshots(self, timeout=2):
        with ThreadPoolExecutor(max_workers=2) as pool:
            mac = pool.submit(self.mac, 'probe', self.config['address'], self.config['mac_output_uid'], timeout=timeout)
            pc = pool.submit(self.pc, 'probe', timeout=timeout)
            return {'mac': observation(mac.result(), 'mac', self.config['address'], self.config['mac_output_uid']),
                    'pc': observation(pc.result(), 'pc', self.config['pc_endpoint'])}


def save_lease(path, config, previous, instance, installed=None):
    installed = installed or config['mac_output_uid']
    if previous == installed:
        if not Path(path).exists(): return None
        value = lease_decode(read_json(path), config)
        if value['phase'] != 'installed' or value['installed'] != installed:
            Path(path).unlink(); return None
        value['instance'] = instance; atomic_json(path, value); return value
    value = {'schema': 1, 'address': config['address'], 'installed': installed,
             'previous': previous, 'instance': instance, 'phase': 'pending'}
    atomic_json(path, value)
    return value


def mark_lease_installed(path, config, instance):
    path = Path(path)
    if not path.exists(): return
    value = lease_decode(read_json(path), config)
    if value['instance'] != instance: raise GrantRefused('Output lease owner changed')
    value['phase'] = 'installed'; atomic_json(path, value)


def discard_pending_lease(path, config, instance):
    path = Path(path)
    if path.exists():
        value = lease_decode(read_json(path), config)
        if value['phase'] == 'pending' and value['instance'] == instance: path.unlink()


def restore_lease(adapter, path, instance=None, timeout=4):
    path = Path(path)
    if not path.exists(): return {'restored': False}
    lease = lease_decode(read_json(path), adapter.config)
    if instance is not None and lease['instance'] != instance:
        return {'restored': False, 'reason': 'previous_instance_lease'}
    if lease['phase'] != 'installed':
        path.unlink(); return {'restored': False, 'reason': 'uninstalled_pending_lease'}
    result = adapter.mac('restore', lease['installed'], lease['previous'], timeout=timeout)
    if type(result.get('restored')) is not bool or not isinstance(result.get('default_output_uid'), str) or not result['default_output_uid'] or result['restored'] and result['default_output_uid'] != lease['previous']:
        raise GrantRefused('Output restoration result not verified')
    path.unlink()
    return result


def continuing(adapter, request, timeout=2):
    try:
        snapshots = adapter.snapshots(timeout=timeout)
        snapshots = {h: observation(snapshots[h], h, adapter.config['address'] if h=='mac' else adapter.config['pc_endpoint'], adapter.config['mac_output_uid'] if h=='mac' else None) for h in ('mac','pc')}
    except Exception as error:
        raise GrantRefused('observation_unknown_or_identity_changed') from error
    other = 'pc' if request.host == 'mac' else 'mac'
    if snapshots[other]['sources'] - request.displaced or snapshots[other]['busy_unknown']:
        raise GrantRefused('other_host_active_or_unknown')
    requester = snapshots[request.host]
    if request.source not in requester['sources']:
        if request.host == 'pc' and request.source in requester['held_sources']:
            raise RequestQuiet('requesting_source_silent')
        raise GrantRefused('requesting_source_stopped')
    return snapshots


def acquire(adapter, request, lease_path, instance, emit, clock=time.monotonic, sleep=time.sleep, cancelled=lambda: False):
    c = adapter.config; host = request.host; deadline = clock() + 45
    previous = None
    installed_this_grant = False
    def reconcile():
        if host == 'mac': discard_pending_lease(lease_path, c, instance)
    def failed():
        try:
            if installed_this_grant:
                restore_lease(adapter, lease_path, instance)
            else:
                reconcile()
        except Exception as error:
            emit('lease_reconcile_failed', reason=str(error))
        return False
    def unchanged(state):
        if state['default_output_uid'] != previous:
            raise GrantRefused('Default output changed during handoff')
    def guard():
        if cancelled() or clock() >= deadline: raise GrantRefused('stopped_or_deadline')
    def check(observe_until=None):
        guard()
        until = min(deadline, observe_until) if observe_until is not None else deadline
        quiet_until = None
        while True:
            guard()
            now = clock()
            if now >= until: raise GrantRefused('Mac audio release did not settle within 3 seconds')
            if quiet_until is not None and now >= quiet_until:
                raise RequestQuiet('requesting_source_silent')
            budget = (until if quiet_until is None else min(until, quiet_until)) - now
            try:
                values = continuing(adapter, request, timeout=min(2, budget))
            except RequestQuiet:
                if quiet_until is None: quiet_until = min(until, clock()+1.5)
                sleep(max(0, min(.15, quiet_until-clock())))
                continue
            guard()
            if quiet_until is not None and clock() >= quiet_until: raise RequestQuiet('requesting_source_silent')
            return values
    def pc(operation):
        guard(); value = adapter.pc(operation, timeout=min(2, deadline-clock()))
        if operation == 'check':
            state = value.get('pico')
            if value.get('schema') != 1 or not isinstance(state, dict) or any(type(state.get(k)) is not bool for k in ('connected','playing','manual_hold','media_allowed')):
                raise GrantRefused('Paired Pico guard state not verified')
        elif value.get('schema') != 1 or value.get('accepted') is not True:
            raise GrantRefused('Pico grant not verified')
        return value
    def mac(operation, *args, limit=2):
        guard(); return adapter.mac(operation, *args, timeout=min(limit, deadline-clock()))
    def sound(operation, *args, limit=2):
        guard()
        return adapter.sound(operation, *args, timeout=min(limit, deadline-clock()))

    def select_sound(installed):
        if not c.get('mac_sound_selector'):
            raise GrantRefused('Mac output hidden: select AirPods in Sound')
        if sound('sound-permission').get('trusted') is not True:
            raise GrantRefused('Mac Sound selector lacks Accessibility permission')
        unchanged(check()['mac'])
        if sound('prepare-sound').get('opened') is not True:
            raise GrantRefused('Could not open Sound settings')
        identity = mac('route-name', c['address'], installed)
        name = identity.get('name')
        if identity.get('uid') != installed or not isinstance(name, str) or not name or len(name) > 2048:
            raise GrantRefused('Exact paired Bluetooth output identity unavailable')
        args = (name, installed, previous, request.source)
        until = min(deadline, clock()+5)
        while clock() < until:
            unchanged(check()['mac'])
            if sound('inspect-sound', *args).get('ready') is True:
                break
            sleep(.25)
        else:
            raise GrantRefused('Exact paired AirPods row unavailable or ambiguous in Sound')
        if pc('check')['pico']['media_allowed']:
            raise GrantRefused('Pico yield changed before Sound selection')
        state = check()['mac']
        unchanged(state)
        if not state['connected'] or mac('route-name', c['address'], installed) != identity:
            raise GrantRefused('Exact paired Bluetooth output changed before selection')
        try:
            result = sound('select-sound', *args, limit=5)
        except Exception as error:
            raise GrantRefused(f'Sound selection failed: {error}') from error
        if result.get('adjustable') is not True:
            raise GrantRefused('Mac Sound selection did not verify adjustable volume')
        return result

    return_requested = False
    for attempt in (1, 2):
        activation = 'coreaudio'
        release_evidence = None
        try:
            values = check()
            pico = pc('check')['pico']
            if host == 'pc' and pico['manual_hold']:
                emit('blocked', reason='manual_hold'); return failed()
            if host == 'mac':
                installed = c['mac_output_uid']
                if previous is None:
                    previous = values['mac']['default_output_uid']
                unchanged(check()['mac'])
                pc('yield')
                unchanged(check()['mac'])
                if previous != installed:
                    save_lease(lease_path, c, previous, instance, installed)
                mac('connect', c['address'], limit=22)
                until = min(deadline, clock()+8)
                hidden = False
                while True:
                    state = check()['mac']
                    unchanged(state)
                    if state['connected'] and installed in state['output_uids']:
                        break
                    if clock() >= until:
                        hidden = True
                        break
                    sleep(.25)
                if previous != installed:
                    if hidden:
                        routed = select_sound(installed)
                        activation = 'sound_selector'
                    else:
                        routed = mac('route', installed, previous, limit=4)
                    if routed.get('default_output_uid') != installed:
                        raise GrantRefused('Mac output setter result not verified')
                    mark_lease_installed(lease_path, c, instance)
                    installed_this_grant = True
                state = mac('probe', c['address'], c['mac_output_uid'])
                if not state.get('connected') or not state.get('route_selected'):
                    raise RuntimeError('Mac output selection did not verify')
            else:
                check(); restore_lease(adapter, lease_path, timeout=min(4, deadline-clock()))
                check()
                released = mac('release', c['address'], limit=5)
                if released.get('connected') is not False:
                    raise GrantRefused('Mac release result not verified')
                release_until = min(deadline, clock()+3)
                hidden_since = None
                while True:
                    state = check(release_until)['mac']
                    now = clock()
                    if now > release_until:
                        raise GrantRefused('Mac audio release did not settle within 3 seconds')
                    selected = state['route_selected'] or state['default_output_uid'] == aggregate_uid(c)
                    if not selected and not state['connected']:
                        release_evidence = 'disconnected'; break
                    hidden_idle = (not selected and
                                   c['mac_output_uid'] not in state['output_uids'] and
                                   not (state['held_sources'] - request.displaced) and not state['busy_unknown'])
                    if hidden_idle:
                        if hidden_since is not None and now-hidden_since >= 1:
                            release_evidence = 'acl_hidden_with_displaced_playback' if state['held_sources'] else 'idle_acl_output_hidden'; break
                        if hidden_since is None: hidden_since = now
                    else: hidden_since = None
                    if now >= release_until:
                        raise GrantRefused('Mac audio release did not settle within 3 seconds')
                    sleep(min(.25, release_until-now))
                return_requested = True
                pc('return')  # firmware atomically checks manual hold/pair
                while True:
                    # Leave time to verify the final state of both routes.
                    if deadline-clock() <= 4: raise GrantRefused('Pico return did not settle')
                    check(); state = pc('check')['pico']
                    if state['manual_hold']:
                        emit('blocked', reason='manual_hold'); return failed()
                    if state['connected'] and state['playing'] and state['media_allowed']: break
                    sleep(min(.5, max(0, deadline-clock())))
            # Players may close their old IO object while rebinding to the new
            # default. Require the very same live source on the new output.
            settle = min(deadline, clock() + (3 if host == 'mac' else 0))
            while True:
                try:
                    final = check()
                    break
                except GrantRefused as error:
                    if str(error) != 'requesting_source_stopped' or clock() >= settle: raise
                    sleep(.15)
            if host == 'mac' and (not final['mac']['connected'] or not final['mac']['route_selected']):
                raise GrantRefused('Mac output route changed before verification')
            verified = pc('check')['pico']
            if host == 'mac':
                if verified['media_allowed']:
                    raise GrantRefused('Pico yield changed before verification')
                volume = mac('output-volume')
                if volume.get('default_output_uid') != c['mac_output_uid'] or volume.get('adjustable') is not True:
                    raise GrantRefused('Mac default output has no verified adjustable volume')
            if host == 'pc':
                mac_state = final['mac']
                if mac_state['route_selected'] or mac_state['default_output_uid'] == aggregate_uid(c):
                    raise GrantRefused('Mac reselected AirPods before verification')
                if verified['manual_hold'] or not all(verified[k] for k in ('connected','playing','media_allowed')):
                    raise GrantRefused('Pico route changed before verification')
            guard(); emit('acquired', host=host, attempt=attempt, **({'release_evidence': release_evidence} if host=='pc' else {'activation': activation}))
            return True
        except subprocess.TimeoutExpired:
            emit('blocked', reason='Operation timed out; connection state uncertain'); return failed()
        except GrantRefused as error:
            emit('blocked', reason=str(error)); return failed()
        except Exception as error:
            emit('attempt_failed', host=host, attempt=attempt, reason=str(error))
            if attempt == 2 or installed_this_grant or return_requested or clock()+5 >= deadline:
                return failed()
            try: reconcile()
            except Exception: return failed()
            sleep(5)
    return failed()


def stop_requested(directory, instance):
    path = Path(directory)/'stop.json'
    return path.exists() and read_json(path).get('instance') == instance


@contextmanager
def live_locks(directory, address, instance, dry_run=False):
    import fcntl
    directory = Path(directory); directory.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        paths = [directory/'lock']
        if not dry_run:
            global_dir = HOME/'locks'; global_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            paths.append(global_dir/(address+'.lock'))
        for path in paths:
            lock = stack.enter_context(path.open('a+'))
            try: fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError: raise RuntimeError('Coordinator already running for this device')
            if path == directory/'lock':
                lock.seek(0); lock.truncate(); json.dump({'instance': instance, 'pid': os.getpid()}, lock); lock.flush(); os.fsync(lock.fileno())
        yield


def run(config, directory, dry_run=False):
    if not config['enabled'] and not dry_run: raise ValueError('Opt-in is disabled')
    directory = Path(directory); instance = uuid.uuid4().hex
    with live_locks(directory, config['address'], instance, dry_run):
        arbiter = Arbiter({'mac': config['address'], 'pc': config['pc_endpoint']}, config.get('prefer_new_playback', False)); adapter = Adapter(config); stopping = False
        def stop(_sig, _frame):
            nonlocal stopping
            stopping = True
        signal.signal(signal.SIGINT, stop); signal.signal(signal.SIGTERM, stop)
        last_emitted = None; last_action = None
        selector_status = adapter.sound_status() if config.get('mac_sound_selector') else 'disabled'
        def emit(kind, **data):
            nonlocal last_emitted, last_action
            action = kind in ('blocked', 'attempt_failed', 'acquired')
            fingerprint = json.dumps({'kind': kind, **data}, sort_keys=True)
            if fingerprint != last_emitted:
                if action: last_action = {'kind': kind, 'at': time.time(), **data}
                if last_action is not None: data = dict(data, last_action=last_action)
                value = {'schema': 1, 'instance': instance, 'pid': os.getpid(), 'kind': kind,
                         'updated_at': time.time(), 'sound_selector': selector_status, **data}
                atomic_json(directory/'status.json', value)
                print(json.dumps(value), flush=True); last_emitted = fingerprint
        emit('starting', reason='priming')
        try:
            while not stopping:
                request = directory/'stop.json'
                if request.exists():
                    value = read_json(request)
                    if value.get('instance') == instance: stopping = True; break
                try:
                    values = adapter.snapshots(); host = arbiter.update(values, time.monotonic())
                    if host:
                        if dry_run: emit('would_acquire', host=host.host)
                        else:
                            success = acquire(adapter, host, directory/'lease.json', instance, emit, cancelled=lambda: stopping or stop_requested(directory, instance))
                            if not success: arbiter.prime('request_cancelled_or_failed')
                            arbiter.settled(host.host if success else None, time.monotonic(), host.displaced)
                    emit('observing', owner=arbiter.owner, reason=arbiter.reason,
                         mac_sources=len(values['mac']['sources']), pc_sources=len(values['pc']['sources']))
                except subprocess.TimeoutExpired as error:
                    pc_timeout = isinstance(error.cmd, (list, tuple)) and error.cmd and error.cmd[0] == 'ssh'
                    arbiter.prime()
                    emit('blocked', reason='PC observation timed out' if pc_timeout else 'Mac observation timed out')
                except Exception as error:
                    arbiter.prime(); emit('blocked', reason=str(error))
                time.sleep(.5)
        finally:
            if not dry_run:
                try: restore_lease(adapter, directory/'lease.json', instance)
                except Exception as error: emit('restore_failed', reason=str(error))
            emit('stopped')


def running(directory):
    import fcntl
    path = Path(directory)/'lock'
    if not path.exists(): return False
    with path.open('a') as lock:
        try: fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: return True
        return False


def service_path():
    return Path.home()/'Library/LaunchAgents'/(LABEL+'.plist')


def ensure_owned_service(directory):
    path = service_path()
    if path.exists():
        with path.open('rb') as source: value = plistlib.load(source)
        args = value.get('ProgramArguments', [])
        if value.get('Label') != LABEL or len(args) < 3 or args[1] != str((Path(directory)/'coordinator.py').resolve()) or args[2] != 'run':
            raise RuntimeError('Existing launch agent is not this installation')
    return path


def service(command, directory):
    directory = Path(directory)
    path = ensure_owned_service(directory) if command in ('install','start','uninstall') else service_path()
    if command == 'install':
        directory.mkdir(parents=True, exist_ok=True); path.parent.mkdir(parents=True, exist_ok=True)
        value = {'Label': LABEL, 'ProgramArguments': [sys.executable, str((directory/'coordinator.py').resolve()),
                 'run', '--config', str(directory/'config.json'), '--directory', str(directory)],
                 'RunAtLoad': True, 'KeepAlive': False, 'StandardOutPath': str(directory/'service.log'),
                 'StandardErrorPath': str(directory/'service-error.log')}
        with path.open('wb') as out: plistlib.dump(value, out)
        return {'installed': str(path), 'started': False}
    if command == 'start':
        if not path.exists(): raise RuntimeError('Install first')
        target = 'gui/'+str(os.getuid())+'/'+LABEL
        loaded = subprocess.run(['launchctl', 'print', target], capture_output=True, timeout=5).returncode == 0
        if loaded: subprocess.run(['launchctl', 'kickstart', target], check=True, timeout=5)
        else: subprocess.run(['launchctl', 'bootstrap', 'gui/'+str(os.getuid()), str(path)], check=True, timeout=5)
        return {'start_requested': True}
    if command == 'stop':
        if not running(directory): return {'kind': 'stopped', 'stale_status': True}
        deadline = time.monotonic()+30; posted = None
        while running(directory) and time.monotonic() < deadline:
            try: instance = read_json(directory/'lock').get('instance')
            except (ValueError, OSError): instance = None
            if isinstance(instance, str) and re.fullmatch('[0-9a-f]{32}', instance) and instance != posted:
                atomic_json(directory/'stop.json', {'instance': instance}); posted = instance
            time.sleep(.1)
        return {'stop_requested': posted is not None, 'instance': posted, 'stopped': not running(directory)}
    if command == 'status':
        state = read_json(directory/'status.json') if (directory/'status.json').exists() else {'kind': 'not_started'}
        active = running(directory)
        if active:
            try: token = read_json(directory/'lock').get('instance')
            except (OSError, ValueError): token = None
            if state.get('instance') != token or state.get('kind') == 'stopped':
                state = {'kind': 'starting', 'instance': token}
        return dict(state, running=active)
    if command == 'uninstall':
        if running(directory): raise RuntimeError('Stop coordinator first')
        config_path = directory/'config.json'
        if config_path.exists():
            config = config_decode(read_json(config_path))
            if config.get('mac_handoff_output'):
                Adapter(config).mac('remove-output', config['mac_output_uid'], timeout=4)
        subprocess.run(['launchctl', 'bootout', 'gui/'+str(os.getuid())+'/'+LABEL], capture_output=True, timeout=5)
        path.unlink(missing_ok=True)
        return {'uninstalled': True, 'configuration_retained': True}
    raise ValueError(command)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=('run', 'doctor', 'install', 'start', 'stop', 'status', 'uninstall'))
    parser.add_argument('--config', type=Path, default=HOME/'config.json')
    parser.add_argument('--directory', type=Path, default=HOME)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--serial', action='store_true', help='doctor only: brief explicit serial status probe')
    args = parser.parse_args()
    args.directory = args.directory.expanduser().resolve()
    if args.operation in ('start', 'stop', 'status', 'uninstall'):
        print(json.dumps(service(args.operation, args.directory))); return
    config = config_decode(read_json(args.config))
    if args.operation == 'run': run(config, args.directory, args.dry_run)
    elif args.operation == 'doctor':
        adapter = Adapter(config); result = adapter.snapshots()
        result = {h: dict(s, sources=len(s['sources']), held_sources=len(s['held_sources'])) for h, s in result.items()}
        available = config['mac_output_uid'] in result['mac'].get('output_uids', [])
        result['capabilities'] = {'automatic_pc_return': 'requires paired firmware guard',
                                  'native_mac_output_selection': available, 'default_volume_adjustable': adapter.mac('output-volume').get('adjustable'),
                                  'mac_diagnostic': 'ready' if available else 'Mac output hidden: select AirPods in Sound'}
        result['capabilities']['sound_selector'] = adapter.sound_status()
        if args.serial: result['pico'] = adapter.pc('check')
        print(json.dumps(result))
    elif args.operation == 'install':
        if running(args.directory): raise RuntimeError('Stop coordinator before installing')
        ensure_owned_service(args.directory)
        args.directory.mkdir(parents=True, exist_ok=True)
        for name in ('coordinator.py', 'mac_host.swift', 'pc_host.py', 'verify_playback.py'):
            source, target = Path(__file__).parent/name, args.directory/name
            if source.resolve() != target.resolve(): shutil.copyfile(source, target)
        subprocess.run(['swiftc', '-warnings-as-errors', str(args.directory/'mac_host.swift'),
                        '-o', str(args.directory/'mac-host'), '-framework', 'CoreAudio', '-framework', 'IOBluetooth'], check=True, timeout=60)
        config['mac_helper'] = str(args.directory/'mac-host')
        atomic_json(args.directory/'config.json', config)
        print(json.dumps(service('install', args.directory)))


if __name__ == '__main__':
    try: main()
    except Exception as error:
        print(json.dumps({'error': str(error)}), file=sys.stderr); raise SystemExit(1)
