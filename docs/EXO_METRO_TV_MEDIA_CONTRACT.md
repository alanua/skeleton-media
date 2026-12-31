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

## Installed Home HTTP adapter (correction to #103)

Use `skeleton_media.cast.exo_home_remote.HomeRemote` for the installed Home
application, rather than `MetroTVGateway` above. The existing #103 adapter and
synthetic fixtures in this workspace were reviewed; the private deployed source
and live EXO routes are absent. The verified task contracts are the authority for
this correction. The preceding nested gateway contract is a different interface:
**do not wrap HomeRemote data in `remote`, or send `operation` to it.**

Construct one long-lived HomeRemote with a fixed loopback Home origin, the
registered native music player ID, an execution callback, and a stable server-only
context secret (at least 16 random bytes). Keep configuration and credentials on
the server. The callback receives only the adapter's allowlisted command dict;
submit it to the **existing registered Skeleton Home Edge executor**, whose fixed
handler invokes `exo_home_remote.execute(configured_loopback_origin,
configured_music_player_id, command)` on Home Edge. Return its outcome dict to the
callback. Do not register an arbitrary HTTP, shell, URL or player-selection tool.
Do not call loopback from the EXO machine if Home runs on the executor host.
The executor's actual registration identifier is deployment configuration and is
not present in this checkout; reuse that registration, not a new guessed name.
Set a bounded executor deadline (for example 15 seconds), propagate timeout as an
exception or uncertain outcome, and disable automatic transport retries for
mutations. The library HTTP calls have three-second socket timeouts and 256 KiB
response limits. Bound the total executor and route deadline in the host too.

Wire the existing persistent-session routes in this order:

1. GET `/api/exo/metro/tv/state`: run the existing `ha_session()` approval and
   Origin validation **before** calling the adapter. Derive a stable opaque
   session digest from that validated persistent session on the server. Call
   `adapter.state(session_digest)`; add the live server's own CSRF token to its
   flat response data using the existing token field/serializer. Never accept a
   session digest supplied by the browser.
2. POST `/api/exo/metro/tv/operations`: require that same approved persistent
   session, validate Origin and the live server's `X-EXO-CSRF` token, enforce a
   small JSON body limit (e.g. 4 KiB), then call
   `adapter.operate(session_digest, parsed_body)`. Preserve its HTTP status and
   flat data. HomeRemote is not authentication middleware: a nonempty string
   passed directly to it is not proof of authorization.
3. The panel POST body is `{action, request_id, media_context}` with numeric
   `position_seconds` only for `seek`. Actions are `playpause`, `back`, `forward`,
   `seek`. Reuse the same request ID and identical body when recovering a lost
   response. A 202 `uncertain` must not cause a new automatic mutation.

Successful state data contains `available`, safe `title`, `paused`, `seekable`,
`duration_seconds`, `position_seconds`, opaque session-bound `media_context`,
numeric Unix `checked_at`, and `observed_at` (backend observation completion time,
not an item-lock token). Unavailable data has null title/context/timing values
except numeric `checked_at`. The panel integrator owns the fixed-height one-line
title with overflow truncation. Never log response titles or raw backend payloads.
No URLs, paths, track/job/source IDs, or credentials reach the browser.

The adapter reads `/api/media/endpoints/home_edge_tv/mode` and `/remote/status`;
both carry mode. `/status` carries endpoint_id, running, pause, duration,
time-pos, display-title, media-title, live, job_id, source_id, **not mode**.
MPV seekability requires an active identified player, explicit `live: false`,
and finite position/positive duration; the installed guarded `/seek` supplies
backend capability. `supported_actions` contains playpause/rewind/forward and
need not contain seek. `back` and `forward` become clamped absolute 15-second
seeks. MPV writes use exactly:

```json
{"expected_mode":"mpv","action":"playpause","phase":"tap"}
```

at POST `/api/media/endpoints/home_edge_tv/remote/control`, or

```json
{"expected_mode":"mpv","position":42,"capture_undo":true,"job_id":"synthetic-job","source_id":"synthetic-source"}
```

at POST `/api/media/endpoints/home_edge_tv/seek`. Both routes exist in installed
app.py; do not implement replacement Home routes or a separate undo store.

Music reads only GET `/api/native/music/v1/queue?id=<registered-player>` for title,
state (`playing`/`paused`), track identity, duration, position, and can_seek.
Empty remote supported_actions does not disable native music capabilities.
POST `/api/native/music/v1/action` carries only `id` and `action` for pause/resume;
`uri`, `value`, and `track` must all be absent for these controls. Seek carries
`id`, `track`, `action: "seek"`, and integer `value`. The executor rechecks the
active mode and track before mutation, and supplies track identity only for the
native seek guard. Pause/resume has no endpoint track fence, so a tiny residual
track-change race remains between the fresh pre-dispatch check and application
of the action. Native music does not accept an invented expected_mode field.
There also remains a mode-change race between that check and the native action.

YouTube (including kiosk) has no verified backend-specific current-state contract
in the supplied installed API evidence. It therefore reports unavailable with no
title, pause or seek capability, and never reads the MPV status as a substitute.
Enable it only after its own state/identity/control contract is verified. Reads
never launch a mode, select an item or change playback.

Each mutation gets a fresh host read and another executor preflight of mode and
item fingerprint. A fresh matching readback must confirm pause or target position;
failed dispatch/confirmation returns uncertain. These are **not atomic item
locks**: remote/control has no item guard, mode can change after a read, and a
seek readback can coincide with natural progress. MPV seek has the existing
job/source guards and capture_undo. No stronger guarantee is claimed.

The local ledger retains at most 4096 session/request pairs, fails closed when
full, and replays completed outcomes without another dispatch. Keep the instance
alive across requests. Plan a controlled replacement when full; do not evict and
silently retry old IDs. Multi-process hosts must use an existing shared atomic
ledger/serialization facility or route all operations through one instance.
Session digests/request IDs are limited to 128 characters; positions are bounded
to finite nonnegative numbers up to 1e12 seconds and must fit current duration.

Validate with `python3 -m pytest -q tests/test_exo_metro_tv_media_contract.py`
and `git diff --check`. Fixtures are synthetic; no live playback or deployment
is part of this change.
