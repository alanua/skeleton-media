# EXO Metro TV Media gateway v3

## Source provenance and ownership

The source inspected for this contract is the repository's canonical Python runtime at
`skeleton_media/cast/player.py`. The deployed-package shim
`ops/skeleton_cast/runtime/player.py` imports that module. Its canonical primitives are
`mode_status()`, `status()`, `control()` and `seek_absolute()`; MPV status includes
`job_id`, `source_id`, `pause`, `time-pos`, `duration` and `live`.

The EXO server and its panel are not present in this repository. Therefore this change
adds no route and no replacement UI. `skeleton_media.cast.exo_metro_tv` is the minimal
transport-neutral adapter for the existing panel.

## EXO server patch requirements

EXO must retain exactly these routes:

* `GET /api/exo/metro/tv/state`: require an approved persistent session, call
  `gateway.state`, and return its HTTP status and JSON unchanged.
* `POST /api/exo/metro/tv/operations`: require that same session and a valid
  `X-EXO-CSRF`, pass only `operation`, opaque `media_context`, `request_id`, and (for
  `seek`) numeric `position_seconds`, then return `gateway.operate` unchanged.

The top-level endpoint status is `ok` for a successful state read and `applied` for a
confirmed mutation. `remote.status` is nested and is one of `ready`, `idle`, or
`unsupported`. Rejections use 4xx with a top-level typed status. A command that may
have reached MPV but lacks independent confirmation returns HTTP 202 and top-level
`uncertain`; EXO must not retry it with a new request ID. `checked_at` is a numeric Unix
timestamp. Media title, URL, poster, channel, job ID, and source ID must never be copied
to EXO responses or logs.

EXO must inject its existing `capture_undo` callback. The callback runs after the
mode/context/identity fence and immediately before dispatch, under the gateway mutation
lock. It must preserve the server's existing undo storage, expiry, authorization, and
privacy behavior. EXO must provide a stable server secret (not a browser secret) for
opaque context HMACs and scope each gateway call to the authenticated session ID.

## Runtime parity gaps

This source change cannot prove EXO's authentication middleware, CSRF header parser,
persistent-session approval, existing `capture_undo` implementation, process-local
gateway lifetime, or its deployed nested response serializer. Those are mandatory EXO
patch/review items. For multi-process EXO, the request ledger and mutation lock must be
moved to its existing shared atomic store; an in-memory gateway instance is correct
only for a single operation-serving process.

## Deployment and rollback

Deploy Media source first without activating routes. Patch EXO to instantiate one
gateway per operation-serving process (or use its shared atomic ledger), wire existing
handlers, and run synthetic contract tests. Then canary state reads before enabling
mutations. Do not exercise live playback during deployment.

Rollback by disabling the two EXO handler integrations and restoring the prior EXO
server build. The adapter has no migration, persistent media metadata, executor,
service, or mode/item side effect, so the Media source may be reverted independently.

## Installed Home HTTP integration (v2)

For the installed Home app, use the sibling module instead of the legacy local
runtime gateway above. Exact signatures:

```python
from skeleton_media.cast.exo_home_remote import HomeRemote, execute

remote = HomeRemote(base_url, music_player_id, dispatch, context_secret)
status, response = remote.state(session_id)
status, response = remote.operate(session_id, body)
worker_result = execute(base_url, music_player_id, command)
```

Keep one adapter instance for request deduplication. `session_id` is the host's
already-digested authenticated session identifier; `context_secret` is stable
server-only bytes (at least 16). The host enforces persistent-session authorization
and CSRF before operations, and authorization before state reads. Only authenticated
state/readback responses include a sanitized title. This adapter returns flat
`available`, `title`, `paused`, `seekable`, `duration_seconds`, `position_seconds`,
`media_context` and numeric Unix `checked_at` fields. The legacy nested contract
and title prohibition above apply only to the legacy gateway.

Input uses `action` (`playpause`, `back`, `forward`, `seek`), `request_id`,
`media_context`, and `position_seconds` only for seek. Back/forward use guarded
absolute positions at minus/plus 15 seconds. Music seeks use integer seconds.
`dispatch(command)` invokes the existing audited private execution mechanism with
only `action`, `expected_mode`, `item_fingerprint`, and seek-only
`position_seconds`. Its worker calls `execute` with server-owned origin/player
configuration and returns the worker's outcome dict (`sent`, `rejected`, or
`uncertain`). No worker media data is returned. A successful worker send still
requires fresh panel-side readback for HTTP 200 `applied`; inconclusive outcomes
return HTTP 202 `uncertain`. Never replay an uncertain request under a new ID.

The origin must be HTTP on a literal loopback address or localhost, with no path,
credentials, query or fragment. Requests have a three-second socket timeout and
a 256 KiB response limit; redirects are rejected. There are no real calls in tests.
The in-memory ledger admits at most 4096 unique session/request pairs and does not
evict old mutations for replay. A shared atomic ledger/serialization mechanism is
required if the EXO host uses multiple operation-serving processes.

Both layers freshly check mode, item and capabilities. There remains a Home-side
race between worker preflight and mutation: `remote/control` has no item guard,
and kiosk seek has no item guard. Full atomic fencing requires Home to validate
mode and item at mutation time. This adapter makes no backend changes and never
changes mode or media. MPV seek supplies Home's existing `capture_undo`, `job_id`
and `source_id`; music seek supplies the configured player and fresh `track`.
