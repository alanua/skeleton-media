"""Typed, transport-neutral gateway for the EXO Metro TV panel.

This module deliberately does not add EXO HTTP routes.  The EXO server owns
authentication, its persistent browser session and CSRF validation; this
repository owns the Media runtime adapter and its playback safety fences.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol


ALLOWED_OPERATIONS = frozenset({"playpause", "rewind", "forward", "seek"})


class MediaRuntime(Protocol):
    def read_mode(self) -> Mapping[str, Any]: ...
    def read_player(self) -> Mapping[str, Any]: ...
    def dispatch(self, operation: str, position_seconds: float | None = None) -> None: ...


@dataclass(frozen=True)
class MediaIdentity:
    mode: str
    job_id: str
    source_id: str


@dataclass
class _Pending:
    fingerprint: str
    done: threading.Event
    response: dict[str, Any] | None = None


class MetroTVGateway:
    """Serialize guarded MPV mutations and deduplicate them within a session."""

    def __init__(
        self,
        runtime: MediaRuntime,
        *,
        context_secret: bytes,
        capture_undo: Callable[[Mapping[str, Any]], Any],
        clock: Callable[[], float] = time.time,
        rewind_seconds: float = 10.0,
        forward_seconds: float = 30.0,
        readback_tolerance_seconds: float = 2.0,
    ) -> None:
        if len(context_secret) < 16:
            raise ValueError("context_secret must contain at least 16 bytes")
        self._runtime = runtime
        self._secret = context_secret
        self._capture_undo = capture_undo
        self._clock = clock
        self._rewind = rewind_seconds
        self._forward = forward_seconds
        self._tolerance = readback_tolerance_seconds
        self._mutation_lock = threading.Lock()
        self._request_lock = threading.Lock()
        self._requests: dict[tuple[str, str], _Pending] = {}

    def _identity(self, mode: Mapping[str, Any], player: Mapping[str, Any]) -> MediaIdentity | None:
        identity = MediaIdentity(
            mode=str(mode.get("mode") or ""),
            job_id=str(player.get("job_id") or ""),
            source_id=str(player.get("source_id") or ""),
        )
        return identity if identity.mode == "mpv" and identity.job_id and identity.source_id else None

    def _context(self, session_id: str, identity: MediaIdentity) -> str:
        raw = json.dumps(
            [session_id, identity.mode, identity.job_id, identity.source_id],
            separators=(",", ":"), ensure_ascii=True,
        ).encode()
        return hmac.new(self._secret, raw, hashlib.sha256).hexdigest()

    @staticmethod
    def _position(player: Mapping[str, Any]) -> float | None:
        value = player.get("time-pos")
        return float(value) if isinstance(value, (int, float)) and math.isfinite(value) else None

    @staticmethod
    def _public_player(player: Mapping[str, Any]) -> dict[str, Any]:
        position = MetroTVGateway._position(player)
        duration = player.get("duration")
        return {
            "running": bool(player.get("running")),
            "paused": bool(player.get("pause")) if player.get("running") else None,
            "position_seconds": round(position, 3) if position is not None else None,
            "duration_seconds": round(float(duration), 3)
            if isinstance(duration, (int, float)) and math.isfinite(duration) else None,
            "seekable": bool(player.get("running")) and not bool(player.get("live")),
        }

    def state(self, *, session_id: str, authorized: bool) -> tuple[int, dict[str, Any]]:
        if not authorized or not session_id:
            return 401, {"status": "unauthorized", "checked_at": self._clock()}
        mode = dict(self._runtime.read_mode())
        player = dict(self._runtime.read_player())  # intentionally independent of mode read
        identity = self._identity(mode, player)
        if identity is None:
            remote_status = "idle" if not player.get("running") else "unsupported"
            return 200, {
                "status": "ok", "checked_at": self._clock(),
                "remote": {"status": remote_status, "expected_mode": "mpv", "player": self._public_player(player)},
            }
        return 200, {
            "status": "ok", "checked_at": self._clock(),
            "remote": {
                "status": "ready", "expected_mode": "mpv",
                "media_context": self._context(session_id, identity),
                "player": self._public_player(player),
            },
        }

    def operate(
        self, payload: Mapping[str, Any], *, session_id: str, authorized: bool,
        csrf_valid: bool, persistent_session: bool,
    ) -> tuple[int, dict[str, Any]]:
        if not authorized or not csrf_valid or not persistent_session or not session_id:
            return 403, {"status": "forbidden", "checked_at": self._clock()}
        allowed = {"operation", "media_context", "request_id", "position_seconds"}
        if set(payload) - allowed:
            return 400, {"status": "invalid_request", "checked_at": self._clock()}
        operation = payload.get("operation")
        request_id = payload.get("request_id")
        context = payload.get("media_context")
        if operation not in ALLOWED_OPERATIONS or not isinstance(request_id, str) or not (1 <= len(request_id) <= 128) or not isinstance(context, str):
            return 400, {"status": "invalid_request", "checked_at": self._clock()}
        position: float | None = None
        if operation == "seek":
            raw_position = payload.get("position_seconds")
            if not isinstance(raw_position, (int, float)) or not math.isfinite(raw_position) or raw_position < 0:
                return 400, {"status": "invalid_request", "checked_at": self._clock()}
            position = float(raw_position)
        elif "position_seconds" in payload:
            return 400, {"status": "invalid_request", "checked_at": self._clock()}

        fingerprint = hashlib.sha256(json.dumps(dict(payload), sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        key = (session_id, request_id)
        with self._request_lock:
            pending = self._requests.get(key)
            if pending is None:
                pending = self._requests[key] = _Pending(fingerprint, threading.Event())
                owner = True
            elif pending.fingerprint != fingerprint:
                return 409, {"status": "request_id_conflict", "checked_at": self._clock()}
            else:
                owner = False
        if not owner:
            pending.done.wait()
            assert pending.response is not None
            return int(pending.response["http_status"]), {k: v for k, v in pending.response.items() if k != "http_status"}

        try:
            http_status, response = self._apply(operation, context, position, session_id)
        except Exception:
            http_status, response = 503, {"status": "unavailable", "checked_at": self._clock()}
        stored = {"http_status": http_status, **response}
        with self._request_lock:
            pending.response = stored
            pending.done.set()
        return http_status, response

    def _apply(self, operation: str, context: str, position: float | None, session_id: str) -> tuple[int, dict[str, Any]]:
        with self._mutation_lock:  # precondition, undo capture and dispatch are one local critical section
            before_mode = dict(self._runtime.read_mode())
            before = dict(self._runtime.read_player())
            identity = self._identity(before_mode, before)
            if identity is None or not hmac.compare_digest(context, self._context(session_id, identity)):
                return 409, {"status": "stale_context", "checked_at": self._clock()}
            if not before.get("running"):
                return 409, {"status": "idle", "checked_at": self._clock()}
            if before.get("live"):
                return 409, {"status": "live_unsupported", "checked_at": self._clock()}
            before_position = self._position(before)
            target = position
            if operation in {"rewind", "forward"}:
                if before_position is None:
                    return 409, {"status": "position_unavailable", "checked_at": self._clock()}
                delta = -self._rewind if operation == "rewind" else self._forward
                target = max(0.0, before_position + delta)
            duration = before.get("duration")
            if operation == "seek" and isinstance(duration, (int, float)) and duration >= 0 and target is not None and target > duration:
                return 409, {"status": "invalid_position", "checked_at": self._clock()}
            self._capture_undo(before)
            try:
                self._runtime.dispatch(operation, target)
            except TimeoutError:
                return 202, {"status": "uncertain", "reason": "timeout_after_dispatch", "checked_at": self._clock()}
            except Exception:
                return 202, {"status": "uncertain", "reason": "dispatch_outcome_unknown", "checked_at": self._clock()}

        # A separate runtime read, after dispatch and outside its call stack.
        after_mode = dict(self._runtime.read_mode())
        after = dict(self._runtime.read_player())
        after_identity = self._identity(after_mode, after)
        if after_identity != identity:
            return 202, {"status": "uncertain", "reason": "identity_changed_after_dispatch", "checked_at": self._clock()}
        confirmed = False
        after_position = self._position(after)
        if operation == "playpause":
            confirmed = isinstance(after.get("pause"), bool) and after.get("pause") is not before.get("pause")
        elif target is not None and after_position is not None:
            # Forward confirmation requires reaching the requested target, not merely
            # observing the small natural increase of a playing clock.
            confirmed = abs(after_position - target) <= self._tolerance
        if not confirmed:
            return 202, {"status": "uncertain", "reason": "fresh_readback_not_confirmed", "checked_at": self._clock()}
        return 200, {
            "status": "applied", "checked_at": self._clock(),
            "remote": {"status": "ready", "expected_mode": "mpv", "media_context": context, "player": self._public_player(after)},
        }


class SkeletonMediaRuntime:
    """Adapter for the existing ``skeleton_media.cast.player`` controller."""

    def __init__(self, player_module: Any) -> None:
        self._player = player_module

    def read_mode(self) -> Mapping[str, Any]:
        return self._player.mode_status()

    def read_player(self) -> Mapping[str, Any]:
        return self._player.status()

    def dispatch(self, operation: str, position_seconds: float | None = None) -> None:
        if operation == "playpause":
            self._player.control("toggle")
        elif operation in {"rewind", "forward", "seek"}:
            assert position_seconds is not None
            self._player.seek_absolute(position_seconds)
        else:  # pragma: no cover - gateway validates the closed operation set
            raise ValueError("unsupported operation")
