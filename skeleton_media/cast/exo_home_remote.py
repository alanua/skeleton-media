"""Home HTTP adapter for an authenticated EXO host; no routes or credentials.

HomeRemote(base_url, music_player_id, dispatch, context_secret) exposes
state(session_id) and operate(session_id, body), returning (HTTP status, dict).
The audited worker calls execute(base_url, music_player_id, command), which
returns only an outcome. The host must authenticate state and authenticate /
CSRF-check operations before calling these methods. Session IDs are digests.

The local locks and worker preflight cannot close the app-side race between
fresh reads and mutation. Home must enforce expected_mode and item guards
atomically for a complete fence (remote/control has no item guard).
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import ipaddress
import json
import re
import threading
import time
from urllib.parse import urlencode, urlsplit

from .exo_metro_tv import _Pending

_ENDPOINT = '/api/media/endpoints/home_edge_tv'
_ACTIONS = {'playpause', 'back', 'forward', 'seek'}


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 1e12


class _HTTP:
    def __init__(self, base_url):
        url = urlsplit(base_url)
        host = url.hostname
        if host == 'localhost':
            host = '127.0.0.1'
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except (ValueError, TypeError):
            loopback = False
        if not loopback or url.scheme != 'http' or url.username or url.password or url.path not in ('', '/') or url.query or url.fragment:
            raise ValueError('invalid Home origin')
        self.host, self.port = host, url.port or 80

    def request(self, method, path, body=None):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=3)
        try:
            data = None if body is None else json.dumps(body, allow_nan=False).encode()
            conn.request(method, path, data, {'Content-Type': 'application/json'})
            response = conn.getresponse()
            raw = response.read(262145)
            if response.status != 200 or len(raw) > 262144:
                raise ValueError('Home unavailable')
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ValueError('Home unavailable')
            return result
        finally:
            conn.close()


def _title(value):
    if not isinstance(value, str):
        return None
    value = ' '.join(value.split())
    # Fail closed for paths, URLs, filenames and identifiers, including mixed titles.
    if not value or len(value) > 240 or re.search(r'[/\\:]|\b\S+\.\S+|\b[0-9a-fA-F]{24,}\b', value):
        return None
    return value


def _read(http, player_id):
    mode = http.request('GET', _ENDPOINT + '/mode')
    remote = http.request('GET', _ENDPOINT + '/remote/status')
    name = mode.get('mode')
    if mode.get('endpoint_id') != 'home_edge_tv' or remote.get('endpoint_id') != 'home_edge_tv' or remote.get('mode') != name:
        raise ValueError('Home unavailable')
    actions = remote.get('supported_actions')
    actions = actions if isinstance(actions, list) else []
    if name == 'music':
        p = http.request('GET', '/api/native/music/v1/queue?' + urlencode({'id': player_id}))
        item = p.get('track')
        ready = p.get('state') in ('playing', 'paused') and isinstance(item, str) and 0 < len(item) <= 512
        paused, position, duration = p.get('state') == 'paused', p.get('position'), p.get('duration')
        seekable = p.get('can_seek') is True
    elif name == 'mpv':
        p = http.request('GET', _ENDPOINT + '/status')
        if p.get('endpoint_id') != 'home_edge_tv':
            raise ValueError('Home unavailable')
        item = [p.get('job_id'), p.get('source_id')]
        ready = p.get('running') is True and all(isinstance(v, str) and 0 < len(v) <= 512 for v in item)
        paused, position, duration = p.get('pause'), p.get('time-pos'), p.get('duration')
        # Installed /seek supports guarded MPV seeking; absent live is unknown.
        seekable = p.get('live') is False
    else:
        return {'available': False, 'mode': name}
    # /status has no mode; recheck the authoritative mode after backend reads.
    if http.request('GET', _ENDPOINT + '/mode').get('mode') != name:
        raise ValueError('Home unavailable')
    ready = bool(ready and isinstance(paused, bool))
    fingerprint = hashlib.sha256(json.dumps([name, item], separators=(',', ':')).encode()).hexdigest()
    return dict(available=ready, mode=name, fingerprint=fingerprint, item=item,
                paused=paused, position=position if _number(position) else None,
                duration=duration if _number(duration) else None,
                seekable=ready and seekable and _number(position) and _number(duration) and duration > 0,
                title=_title(p.get('title') if name == 'music' else p.get('display-title') or p.get('media-title')) if ready else None,
                actions=actions, observed_at=time.time())


def _command(command, state):
    if not isinstance(command, dict) or set(command) - {'action', 'expected_mode', 'item_fingerprint', 'position_seconds'}:
        return False
    action = command.get('action')
    if action not in {'playpause', 'seek'} or not state['available'] or command.get('expected_mode') != state['mode'] or command.get('item_fingerprint') != state['fingerprint']:
        return False
    if action == 'playpause':
        return 'position_seconds' not in command and (state['mode'] == 'music' or 'playpause' in state['actions'])
    target = command.get('position_seconds')
    return state['seekable'] and _number(target) and target <= state['duration']


def execute(base_url, music_player_id, command):
    """Audited private worker: fresh guard, one fixed mutation, no private output."""
    try:
        http = _HTTP(base_url)
        before = _read(http, music_player_id)
        if not _command(command, before):
            return {'status': 'rejected'}
    except Exception:
        return {'status': 'rejected'}
    action, mode = command['action'], before['mode']
    if mode == 'music':
        path = '/api/native/music/v1/action'
        # Pause/resume has no track fence: a tiny race remains between the
        # fresh pre-dispatch track check above and Home applying the action.
        body = {'id': music_player_id, 'action': ('resume' if before['paused'] else 'pause') if action == 'playpause' else 'seek'}
        if action == 'seek':
            body.update(value=int(command['position_seconds']), track=before['item'])
    elif action == 'playpause':
        path, body = _ENDPOINT + '/remote/control', {'expected_mode': mode, 'action': 'playpause', 'phase': 'tap'}
    else:
        path, body = _ENDPOINT + '/seek', {'expected_mode': mode, 'position': command['position_seconds']}
        if mode == 'mpv':
            body.update(capture_undo=True, job_id=before['item'][0], source_id=before['item'][1])
    try:
        http.request('POST', path, body)
    except Exception:
        return {'status': 'uncertain'}
    return {'status': 'sent'}


class HomeRemote:
    def __init__(self, base_url, music_player_id, dispatch, context_secret):
        if not isinstance(context_secret, bytes) or len(context_secret) < 16:
            raise ValueError('context_secret must contain at least 16 bytes')
        if not isinstance(music_player_id, str) or not 1 <= len(music_player_id) <= 256:
            raise ValueError('music player required')
        self.http, self.player_id = _HTTP(base_url), music_player_id
        self.dispatch, self.secret = dispatch, context_secret
        self.lock, self.request_lock = threading.Lock(), threading.Lock()
        self.requests = {}

    def _context(self, session, state):
        return hmac.new(self.secret, json.dumps([session, state['fingerprint']]).encode(), hashlib.sha256).hexdigest()

    def _public(self, session, state):
        ready = state['available']
        return dict(available=ready, title=state.get('title') if ready else None,
                    paused=state.get('paused') if ready else None, seekable=bool(state.get('seekable')) if ready else False,
                    duration_seconds=state.get('duration') if ready else None, position_seconds=state.get('position') if ready else None,
                    media_context=self._context(session, state) if ready else None, checked_at=time.time(), observed_at=state.get('observed_at'))

    def state(self, session_id):
        if not isinstance(session_id, str) or not 1 <= len(session_id) <= 128:
            return 401, {'status': 'unauthorized'}
        try:
            return 200, self._public(session_id, _read(self.http, self.player_id))
        except Exception:
            return 503, {'status': 'unavailable', **self._public(session_id, {'available': False})}

    def operate(self, session_id, body):
        if not isinstance(session_id, str) or not 1 <= len(session_id) <= 128:
            return 403, {'status': 'forbidden'}
        if not isinstance(body, dict) or set(body) - {'action', 'request_id', 'media_context', 'position_seconds'}:
            return 400, {'status': 'invalid_request'}
        action, request, context = (body.get(k) for k in ('action', 'request_id', 'media_context'))
        if not isinstance(action, str) or action not in _ACTIONS or not isinstance(request, str) or not 1 <= len(request) <= 128 or not isinstance(context, str) or not re.fullmatch('[0-9a-f]{64}', context):
            return 400, {'status': 'invalid_request'}
        if (action == 'seek' and not _number(body.get('position_seconds'))) or (action != 'seek' and 'position_seconds' in body):
            return 400, {'status': 'invalid_request'}
        fingerprint = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        with self.request_lock:
            key = (session_id, request)
            pending = self.requests.get(key)
            owner = pending is None
            if owner:
                if len(self.requests) >= 4096:
                    return 503, {'status': 'unavailable'}
                pending = self.requests[key] = _Pending(fingerprint, threading.Event())
            elif pending.fingerprint != fingerprint:
                return 409, {'status': 'request_id_conflict'}
        if not owner:
            if not pending.done.wait(15):
                return 202, {'status': 'uncertain'}
            stored = pending.response
            return stored['http_status'], dict(stored['body'])
        try:
            with self.lock:
                result = self._apply(session_id, body)
        except Exception:
            result = (503, {'status': 'unavailable'})
        pending.response = {'http_status': result[0], 'body': dict(result[1])}
        pending.done.set()
        return result

    def _apply(self, session, body):
        before = _read(self.http, self.player_id)
        if not before['available'] or not hmac.compare_digest(body['media_context'], self._context(session, before)):
            return 409, {'status': 'stale_context'}
        action = body['action']
        command = dict(action='playpause' if action == 'playpause' else 'seek', expected_mode=before['mode'], item_fingerprint=before['fingerprint'])
        if action != 'playpause':
            if not before['seekable']:
                return 409, {'status': 'unsupported'}
            target = body['position_seconds'] if action == 'seek' else max(0, min(before['duration'], before['position'] + (-15 if action == 'back' else 15)))
            if before['mode'] == 'music':
                target = int(target)
            command['position_seconds'] = target
        if not _command(command, before):
            return 409, {'status': 'unsupported'}
        try:
            outcome = self.dispatch(command)
            if outcome != {'status': 'sent'}:
                return 202, {'status': 'uncertain'}
            after = _read(self.http, self.player_id)
            confirmed = after['available'] and after['fingerprint'] == before['fingerprint'] and (
                after['paused'] != before['paused'] if action == 'playpause' else
                after['position'] is not None and abs(after['position'] - target) <= 2)
            if confirmed:
                return 200, {'status': 'applied', **self._public(session, after)}
        except Exception:
            pass
        return 202, {'status': 'uncertain'}
