from __future__ import annotations

import threading
import time

from skeleton_media.cast.exo_metro_tv import MetroTVGateway


class Runtime:
    def __init__(self) -> None:
        self.mode = {"mode": "mpv"}
        self.player = {"running": True, "job_id": "job-a", "source_id": "source-a", "pause": False, "time-pos": 100.0, "duration": 500.0, "live": False, "display-title": "PRIVATE"}
        self.calls: list[tuple[str, float | None]] = []
        self.timeout = False
        self.natural_only = False

    def read_mode(self):
        return dict(self.mode)

    def read_player(self):
        return dict(self.player)

    def dispatch(self, operation, position_seconds=None):
        self.calls.append((operation, position_seconds))
        if self.timeout:
            raise TimeoutError
        if operation == "playpause":
            self.player["pause"] = not self.player["pause"]
        elif self.natural_only:
            self.player["time-pos"] += 0.2
        else:
            self.player["time-pos"] = position_seconds


def gateway(runtime=None):
    runtime = runtime or Runtime()
    undo = []
    return MetroTVGateway(runtime, context_secret=b"synthetic-secret-32-bytes-long", capture_undo=lambda state: undo.append(dict(state)), clock=lambda: 1_800_000_000.25), runtime, undo


def context(gw, session="approved-session"):
    code, body = gw.state(session_id=session, authorized=True)
    assert code == 200
    return body["remote"]["media_context"]


def operate(gw, operation, media_context, *, request_id="request-1", session="approved-session", position=None):
    payload = {"operation": operation, "media_context": media_context, "request_id": request_id}
    if position is not None:
        payload["position_seconds"] = position
    return gw.operate(payload, session_id=session, authorized=True, csrf_valid=True, persistent_session=True)


def test_state_has_numeric_checked_at_nested_remote_contract_and_no_metadata() -> None:
    gw, _, _ = gateway()
    code, body = gw.state(session_id="approved-session", authorized=True)

    assert code == 200 and body["status"] == "ok"
    assert isinstance(body["checked_at"], (int, float))
    assert body["remote"]["status"] == "ready"
    assert body["remote"]["expected_mode"] == "mpv"
    assert "PRIVATE" not in repr(body)
    assert "job-a" not in repr(body) and "source-a" not in repr(body)


def test_playpause_confirms_pause_state_and_captures_undo_once() -> None:
    gw, runtime, undo = gateway()
    code, body = operate(gw, "playpause", context(gw))

    assert (code, body["status"]) == (200, "applied")
    assert body["remote"]["player"]["paused"] is True
    assert runtime.calls == [("playpause", None)]
    assert len(undo) == 1 and undo[0]["pause"] is False


def test_concurrent_duplicate_is_dispatched_once_and_replays_response() -> None:
    gw, runtime, _ = gateway()
    media_context = context(gw)
    barrier = threading.Barrier(3)
    results = []

    def send():
        barrier.wait()
        results.append(operate(gw, "forward", media_context))

    threads = [threading.Thread(target=send) for _ in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join()

    assert len(runtime.calls) == 1
    assert results[0] == results[1]
    assert results[0][1]["status"] == "applied"


def test_idempotency_is_session_scoped_and_payload_conflict_is_rejected() -> None:
    gw, runtime, _ = gateway()
    first_context = context(gw, "session-a")
    assert operate(gw, "rewind", first_context, session="session-a")[0] == 200
    conflict = operate(gw, "forward", first_context, session="session-a")
    second_context = context(gw, "session-b")
    second = operate(gw, "rewind", second_context, session="session-b")

    assert conflict[0] == 409 and conflict[1]["status"] == "request_id_conflict"
    assert second[0] == 200 and len(runtime.calls) == 2


def test_stale_context_fences_job_or_source_change_before_undo_and_dispatch() -> None:
    gw, runtime, undo = gateway()
    stale = context(gw)
    runtime.player["source_id"] = "source-b"

    code, body = operate(gw, "forward", stale)

    assert (code, body["status"]) == (409, "stale_context")
    assert runtime.calls == [] and undo == []


def test_forward_must_not_be_confirmed_by_natural_progression() -> None:
    runtime = Runtime()
    runtime.natural_only = True
    gw, _, _ = gateway(runtime)

    code, body = operate(gw, "forward", context(gw))

    assert (code, body["status"], body["reason"]) == (202, "uncertain", "fresh_readback_not_confirmed")


def test_guarded_seek_checks_range_and_confirms_fresh_position() -> None:
    gw, runtime, undo = gateway()
    media_context = context(gw)

    bad_code, bad = operate(gw, "seek", media_context, position=900.0)
    good_code, good = operate(gw, "seek", media_context, request_id="request-2", position=42.5)

    assert (bad_code, bad["status"]) == (409, "invalid_position")
    assert (good_code, good["status"]) == (200, "applied")
    assert runtime.calls == [("seek", 42.5)] and len(undo) == 1


def test_timeout_after_dispatch_is_uncertain_and_duplicate_is_not_redispatched() -> None:
    runtime = Runtime()
    runtime.timeout = True
    gw, _, undo = gateway(runtime)
    media_context = context(gw)

    first = operate(gw, "playpause", media_context)
    second = operate(gw, "playpause", media_context)

    assert first == second
    assert first[0] == 202 and first[1]["reason"] == "timeout_after_dispatch"
    assert len(runtime.calls) == 1 and len(undo) == 1


def test_idle_live_and_authorization_fail_closed() -> None:
    gw, runtime, undo = gateway()
    assert gw.state(session_id="", authorized=False)[0] == 401
    assert gw.operate({}, session_id="s", authorized=True, csrf_valid=False, persistent_session=True)[0] == 403
    media_context = context(gw)
    runtime.player["live"] = True
    live = operate(gw, "forward", media_context)
    assert live[0] == 409 and live[1]["status"] == "live_unsupported"
    assert runtime.calls == [] and undo == []

    playpause = operate(gw, "playpause", media_context, request_id="request-2")
    assert playpause[0] == 409 and playpause[1]["status"] == "live_unsupported"

    runtime.mode = {"mode": "off"}
    runtime.player = {"running": False}
    code, body = gw.state(session_id="approved-session", authorized=True)
    assert code == 200 and body["remote"]["status"] == "idle"


def test_identity_change_on_independent_readback_is_uncertain() -> None:
    runtime = Runtime()

    original_dispatch = runtime.dispatch
    def dispatch(operation, position_seconds=None):
        original_dispatch(operation, position_seconds)
        runtime.player["job_id"] = "job-b"

    runtime.dispatch = dispatch
    gw, _, _ = gateway(runtime)
    code, body = operate(gw, "rewind", context(gw))
    assert code == 202 and body["reason"] == "identity_changed_after_dispatch"

# Synthetic Home HTTP fixtures. These tests never contact a running Home app.
import copy
import pytest
from skeleton_media.cast import exo_home_remote as home


class HomeHTTP:
    def __init__(self):
        self.mode = 'mpv'
        self.player = dict(endpoint_id='home_edge_tv', running=True,
                           pause=False, duration=500, **{'time-pos': 100},
                           job_id='synthetic-job', source_id='synthetic-source',
                           live=False, **{'display-title': 'Synthetic title'})
        self.queue = dict(state='playing', track='a' * 24, title='Synthetic song',
                          duration=300, position=100, can_seek=True)
        self.actions = ['playpause', 'rewind', 'forward']
        self.calls = []
        self.timeout = False
        self.natural = False

    def request(self, method, path, body=None):
        self.calls.append((method, path, copy.deepcopy(body)))
        if method == 'GET':
            if path.endswith('/mode'):
                return dict(endpoint_id='home_edge_tv', mode=self.mode)
            if path.endswith('/remote/status'):
                return dict(endpoint_id='home_edge_tv', mode=self.mode,
                            supported_actions=self.actions, player={'display-title': 'STALE'})
            if '/queue?' in path:
                return dict(self.queue)
            return dict(self.player)
        if self.timeout:
            raise TimeoutError('private details')
        if path.endswith('/remote/control'):
            self.player['pause'] = not self.player['pause']
        elif path.endswith('/seek'):
            self.player['time-pos'] = self.player['time-pos'] + .1 if self.natural else body['position']
        elif path == '/api/native/music/v1/action':
            action = body.get('action')
            if body.get('id') != 'configured player':
                raise ValueError('invalid player')
            if action in ('pause', 'resume'):
                if any(key in body for key in ('uri', 'value', 'track')):
                    raise ValueError('invalid control payload')
                self.queue['state'] = 'paused' if action == 'pause' else 'playing'
            elif action == 'seek':
                value = body.get('value')
                if ('uri' in body or body.get('track') != self.queue['track']
                        or not home._number(value) or value > self.queue['duration']):
                    raise ValueError('invalid seek payload')
                self.queue['position'] = value
            else:
                raise ValueError('invalid music action')
        else:
            raise ValueError('unexpected endpoint')
        return {'ok': True}


def home_remote(monkeypatch, mode='mpv'):
    http = HomeHTTP()
    http.mode = mode
    if mode == 'music':
        http.actions = []
    if mode == 'kiosk':
        http.player.update(video_id='synthetic-video', is_live=False, is_seekable=True)
    monkeypatch.setattr(home, '_HTTP', lambda base: http)
    commands = []
    def dispatch(command):
        commands.append(dict(command))
        return home.execute('http://127.0.0.1:1234', 'configured player', command)
    remote = home.HomeRemote('http://127.0.0.1:1234', 'configured player', dispatch, b's' * 32)
    return remote, http, commands


def home_body(remote, action='playpause', request='one', **extra):
    return dict(action=action, request_id=request,
                media_context=remote.state('session')[1]['media_context'], **extra)


@pytest.mark.parametrize('mode', ['mpv', 'music'])
def test_home_modes_fixed_mutations_and_fresh_title(monkeypatch, mode):
    remote, http, commands = home_remote(monkeypatch, mode)
    code, state = remote.state('session')
    assert code == 200 and state['available'] and state['title'].startswith('Synthetic')
    assert state['seekable'] and isinstance(state['checked_at'], (int, float))
    assert not any(v in repr(state) for v in ['synthetic-job', 'synthetic-source', 'synthetic-video', 'STALE', 'a' * 24])
    body = home_body(remote)
    assert remote.operate('session', body)[0] == 200
    assert remote.operate('session', body)[0] == 200
    assert len(commands) == 1
    post = [c for c in http.calls if c[0] == 'POST']
    assert len(post) == 1
    expected = {'id': 'configured player', 'action': 'pause'} if mode == 'music' else {'expected_mode': mode, 'action': 'playpause', 'phase': 'tap'}
    assert post[0][2] == expected


@pytest.mark.parametrize('mode', ['mpv', 'music'])
@pytest.mark.parametrize('action,target', [('back', 85), ('forward', 115), ('seek', 42)])
def test_home_seek_contract(monkeypatch, mode, action, target):
    remote, http, commands = home_remote(monkeypatch, mode)
    body = home_body(remote, action, **({'position_seconds': 42.8 if mode == 'music' else 42} if action == 'seek' else {}))
    assert remote.operate('session', body)[0] == 200
    assert commands[0]['position_seconds'] == target
    post = next(c for c in http.calls if c[0] == 'POST')
    if mode == 'mpv':
        assert post[2] == dict(expected_mode=mode, position=target, capture_undo=True, job_id='synthetic-job', source_id='synthetic-source')
    elif mode == 'music':
        assert post[2] == dict(id='configured player', action='seek', value=target, track='a' * 24)
        assert any('id=configured+player' in c[1] for c in http.calls)
    else:
        assert post[2] == dict(expected_mode=mode, position=target)


def test_home_worker_fences_item_mode_and_capabilities(monkeypatch):
    for change in ('item', 'mode', 'capability'):
        remote, http, commands = home_remote(monkeypatch)
        original = remote.dispatch
        def dispatch(command):
            if change == 'item':
                http.player['job_id'] = 'new-job'
            elif change == 'mode':
                http.mode = http.player['mode'] = 'off'
            else:
                http.actions = []
            return original(command)
        remote.dispatch = dispatch
        assert remote.operate('session', home_body(remote))[0] == 202
        assert not any(c[0] == 'POST' for c in http.calls)


def test_home_uncertain_is_not_replayed_or_falsely_confirmed(monkeypatch):
    for timeout in (True, False):
        remote, http, commands = home_remote(monkeypatch)
        http.timeout, http.natural = timeout, not timeout
        body = home_body(remote, 'forward')
        first = remote.operate('session', body)
        assert first == (202, {'status': 'uncertain'})
        assert remote.operate('session', body) == first
        assert len(commands) == 1


def test_home_session_conflicts_and_invalid_inputs(monkeypatch):
    remote, http, commands = home_remote(monkeypatch)
    body = home_body(remote)
    assert remote.operate('other-session', body)[0] == 409
    assert remote.operate('session', body)[0] == 200
    assert remote.operate('session', dict(body, action='forward'))[0] == 409
    for value in (True, -1, float('nan'), float('inf'), '12', None):
        assert remote.operate('session', home_body(remote, 'seek', position_seconds=value))[0] == 400
    assert remote.operate('session', home_body(remote, 'seek', request='outside', position_seconds=999))[0] == 409
    assert remote.operate('session', dict(body, path='/private'))[0] == 400
    assert remote.state('')[0] == 401
    assert len(commands) == 1


@pytest.mark.parametrize('title', ['https://private.example/a', '/private/movie', 'movie.mkv', 'a' * 24, 'C:\\private\\movie'])
def test_home_titles_redacted_and_idle_safe(monkeypatch, title):
    remote, http, _ = home_remote(monkeypatch)
    http.player['display-title'] = title
    assert remote.state('session')[1]['title'] is None
    http.player['running'] = False
    state = remote.state('session')[1]
    assert not state['available'] and state['title'] is None and state['media_context'] is None


def test_home_live_seekability_and_unsupported_modes(monkeypatch):
    remote, http, commands = home_remote(monkeypatch)
    http.player['live'] = True
    assert not remote.state('session')[1]['seekable']
    assert remote.operate('session', home_body(remote, 'forward'))[0] == 409
    assert remote.operate('session', home_body(remote, request='pause'))[0] == 200
    http.mode = 'unknown'
    assert not remote.state('session')[1]['available']
    assert len(commands) == 1


def test_home_readback_item_change_and_read_failure_are_uncertain(monkeypatch):
    remote, http, _ = home_remote(monkeypatch)
    original = remote.dispatch
    def dispatch(command):
        result = original(command)
        http.player['source_id'] = 'replacement'
        return result
    remote.dispatch = dispatch
    assert remote.operate('session', home_body(remote))[0] == 202


@pytest.mark.parametrize('origin', ['http://example.com', 'https://127.0.0.1', 'http://127.0.0.1/path', 'http://user@localhost', 'http://localhost?x=1', 'http://192.168.1.1'])
def test_home_http_restricts_origin(origin):
    with pytest.raises(ValueError):
        home._HTTP(origin)


def test_home_http_bounded_no_redirect(monkeypatch):
    calls = []
    class Response:
        status = 302
        def read(self, size):
            calls.append(size)
            return b'{}'
    class Connection:
        def __init__(self, host, port, timeout):
            assert host == '127.0.0.1' and timeout == 3
        def request(self, *args):
            calls.append(args)
        def getresponse(self):
            return Response()
        def close(self):
            calls.append('closed')
    monkeypatch.setattr(home.http.client, 'HTTPConnection', Connection)
    with pytest.raises(ValueError):
        home._HTTP('http://localhost:1234').request('GET', '/fixed')
    assert len([c for c in calls if isinstance(c, tuple)]) == 1
    assert 262145 in calls and calls[-1] == 'closed'


@pytest.mark.parametrize('mode', ['youtube', 'kiosk'])
def test_home_youtube_never_borrows_mpv_state(monkeypatch, mode):
    remote, http, commands = home_remote(monkeypatch, mode)
    code, state = remote.state('session')
    assert code == 200 and not state['available']
    assert state['title'] is None and state['media_context'] is None
    assert not state['seekable'] and not commands
    assert not any(c[0] == 'POST' or c[1] == home._ENDPOINT + '/status' for c in http.calls)


def test_home_flat_observation_and_unavailable_read(monkeypatch):
    remote, http, _ = home_remote(monkeypatch)
    state = remote.state('session')[1]
    assert all(k in state for k in ('available', 'paused', 'media_context', 'seekable',
                                  'duration_seconds', 'position_seconds', 'checked_at', 'observed_at'))
    assert isinstance(state['observed_at'], (int, float))
    assert 'remote' not in state and 'mode' not in http.player
    def unavailable(*args):
        raise TimeoutError('synthetic failure')
    http.request = unavailable
    code, state = remote.state('session')
    assert code == 503 and not state['available'] and state['title'] is None


@pytest.mark.parametrize('approved,origin,csrf,method,expected', [
    (False, True, True, 'GET', 401),
    (True, False, True, 'GET', 403),
    (False, True, True, 'POST', 401),
    (True, False, True, 'POST', 403),
    (True, True, False, 'POST', 403),
])
def test_home_host_authorization_contract(monkeypatch, approved, origin, csrf, method, expected):
    # Synthetic host seam models the mandatory existing route middleware.
    # It does not claim to test the absent deployed ha_session implementation.
    remote, http, commands = home_remote(monkeypatch)
    def route():
        if not approved:  # existing ha_session() persistent approval
            return 401, {}
        if not origin or (method == 'POST' and not csrf):
            return 403, {}
        if method == 'GET':
            code, data = remote.state('server-derived-session-digest')
            return code, dict(data, csrf='host-generated-token')
        return remote.operate('server-derived-session-digest', {})
    assert route()[0] == expected
    assert http.calls == [] and commands == []


def test_home_music_track_guard_and_bounded_ledger(monkeypatch):
    remote, http, commands = home_remote(monkeypatch, 'music')
    body = home_body(remote)
    http.queue['track'] = 'synthetic-replacement-track'
    assert remote.operate('session', body) == (409, {'status': 'stale_context'})
    assert not commands
    remote.requests = {('session', str(i)): None for i in range(4096)}
    assert remote.operate('session', home_body(remote, request='new'))[0] == 503
    assert remote.operate('x' * 129, {})[0] == 403


def test_home_concurrent_duplicate_executes_once(monkeypatch):
    remote, http, commands = home_remote(monkeypatch)
    body = home_body(remote)
    barrier = threading.Barrier(3)
    results = []
    def send():
        barrier.wait()
        results.append(remote.operate('session', body))
    threads = [threading.Thread(target=send) for _ in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=3)
        assert not thread.is_alive()
    assert len(commands) == 1 and results[0] == results[1]
    assert results[0][0] == 200


def test_home_music_worker_rechecks_track(monkeypatch):
    remote, http, commands = home_remote(monkeypatch, 'music')
    original = remote.dispatch
    def dispatch(command):
        http.queue['track'] = 'synthetic-new-track'
        return original(command)
    remote.dispatch = dispatch
    assert remote.operate('session', home_body(remote))[0] == 202
    assert not any(c[0] == 'POST' for c in http.calls)


def test_home_mode_changes_during_read_fail_closed(monkeypatch):
    remote, http, _ = home_remote(monkeypatch)
    original = http.request
    def request(method, path, body=None):
        result = original(method, path, body)
        if path == home._ENDPOINT + '/status':
            http.mode = 'music'
        return result
    http.request = request
    assert remote.state('session')[0] == 503
    assert not any(c[0] == 'POST' for c in http.calls)


def test_home_readback_failure_is_uncertain_and_deduped(monkeypatch):
    remote, http, commands = home_remote(monkeypatch)
    original = remote.dispatch
    def dispatch(command):
        result = original(command)
        def failed(*args):
            raise TimeoutError('synthetic readback failure')
        http.request = failed
        return result
    remote.dispatch = dispatch
    body = home_body(remote)
    first = remote.operate('session', body)
    assert first == (202, {'status': 'uncertain'})
    assert remote.operate('session', body) == first and len(commands) == 1


@pytest.mark.parametrize('action,state', [('pause', 'paused'), ('resume', 'playing')])
def test_home_music_controls_validate_and_apply_action(monkeypatch, action, state):
    remote, http, _ = home_remote(monkeypatch, 'music')
    http.queue['state'] = 'playing' if action == 'pause' else 'paused'
    assert remote.operate('session', home_body(remote))[0] == 200
    assert http.queue['state'] == state
    post = next(c for c in http.calls if c[0] == 'POST')
    assert post[2] == {'id': 'configured player', 'action': action}


@pytest.mark.parametrize('action', ['pause', 'resume'])
@pytest.mark.parametrize('field', ['uri', 'value', 'track'])
@pytest.mark.parametrize('value', [None, 'synthetic'])
def test_home_fixture_rejects_control_fields(action, field, value):
    http = HomeHTTP()
    before = dict(http.queue)
    with pytest.raises(ValueError, match='invalid control payload'):
        http.request('POST', '/api/native/music/v1/action',
                     {'id': 'configured player', 'action': action, field: value})
    assert http.queue == before


def test_home_fixture_rejects_unknown_music_action():
    http = HomeHTTP()
    before = dict(http.queue)
    with pytest.raises(ValueError, match='invalid music action'):
        http.request('POST', '/api/native/music/v1/action',
                     {'id': 'configured player', 'action': 'invalid'})
    assert http.queue == before
