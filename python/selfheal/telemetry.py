"""Non-blocking, fail-silent, bounded telemetry for local and remote dashboards.

Safety invariants:
* Host-app calls never perform network or disk I/O and never raise from telemetry.
* All in-memory tables (targets, code-hash failures, proposals, degraded state,
  recent events and outbound queue) are strictly bounded by capacity / LRU.
* Learned failures are keyed by ``(module_name, symbol_name, code_hash)`` so any
  change to a function's bytecode immediately invalidates prior failure records.
* Every string is redacted and stripped of machine-local paths before storage or
  transmission; call arguments are never recorded.
* Remote dashboard transport is outbound-only telemetry (no remote code approval
  or rollback execution).
"""
from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass
import hashlib
import inspect
import json
import logging
import math
import os
from pathlib import Path
import sys
from threading import Condition, RLock, Thread
import traceback
from types import CodeType, FunctionType
from typing import Any, Generic, TypeVar
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from dotenv import load_dotenv

from ._symbols import resolve_binding
from .errors import ConfigurationError
from .models import HealthReport, RepairEvent, RepairReview, utc_now_iso
from .privacy import redact

logger = logging.getLogger("selfheal")

K = TypeVar("K")
V = TypeVar("V")

_PLACEHOLDERS = {
    "...", "changeme", "change-me", "your-dashboard-key", "your-secret-key",
    "your-api-key", "shk_your_key_here", "https://your-dashboard.example/api/v1/telemetry",
}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward dashboard credentials across redirects.


class _BoundedLRU(Generic[K, V]):
    """Fixed-capacity LRU map; oldest unused entry is evicted on overflow."""

    def __init__(self, max_entries: int):
        if type(max_entries) is not int or max_entries < 1:
            raise ValueError("max_entries must be a positive integer")
        self.max_entries = max_entries
        self._data: OrderedDict[K, V] = OrderedDict()

    def get(self, key: K, default: Any = None) -> V | Any:
        if key not in self._data:
            return default
        self._data.move_to_end(key)
        return self._data[key]

    def peek(self, key: K, default: Any = None) -> V | Any:
        return self._data.get(key, default)

    def put(self, key: K, value: V) -> None:
        if key in self._data:
            self._data.move_to_end(key)
        self._data[key] = value
        while len(self._data) > self.max_entries:
            self._data.popitem(last=False)

    def pop(self, key: K, default: Any = None) -> V | Any:
        return self._data.pop(key, default)

    def keys(self):
        return list(self._data.keys())

    def values(self):
        return list(self._data.values())

    def items(self):
        return list(self._data.items())

    def __contains__(self, key: K) -> bool:
        return key in self._data

    def __len__(self) -> int:
        return len(self._data)


def _digest_const(value: Any, depth: int = 0) -> bytes:
    if isinstance(value, CodeType):
        return b"code:" + _digest_code(value, depth + 1)
    if isinstance(value, tuple) and depth < 4:
        parts = b",".join(_digest_const(item, depth + 1) for item in value[:64])
        return b"tuple:" + hashlib.sha256(parts).digest()
    text = f"{type(value).__qualname__}:{repr(value)[:256]}"
    return text.encode("utf-8", errors="replace")


def _digest_code(code: CodeType, depth: int = 0) -> bytes:
    hasher = hashlib.sha256()
    hasher.update(code.co_name.encode("utf-8", errors="replace") + b"\0")
    hasher.update(code.co_qualname.encode("utf-8", errors="replace") + b"\0")
    counts = (
        code.co_argcount,
        code.co_posonlyargcount,
        code.co_kwonlyargcount,
        code.co_flags,
    )
    hasher.update(repr(counts).encode("ascii") + b"\0")
    hasher.update(code.co_code + b"\0")
    for item in code.co_consts:
        hasher.update(_digest_const(item, depth) + b"\0")
    for group in (code.co_names, code.co_varnames, code.co_freevars, code.co_cellvars):
        hasher.update(repr(group).encode("utf-8", errors="replace") + b"\0")
    return hasher.digest()


def function_code_hash(target: Any, *, code_override: CodeType | None = None) -> str:
    """Compute a deterministic SHA-256 hash of a Python function's executable code."""
    if isinstance(target, (staticmethod, classmethod)):
        target = target.__func__
    elif isinstance(target, property):
        target = target.fget
    elif inspect.ismethod(target):
        target = target.__func__
    if isinstance(target, CodeType):
        return _digest_code(code_override or target).hex()
    if isinstance(target, FunctionType):
        hasher = hashlib.sha256(_digest_code(code_override or target.__code__))
        hasher.update(_digest_const(target.__defaults__) + b"\0")
        hasher.update(_digest_const(target.__kwdefaults__) + b"\0")
        return hasher.hexdigest()
    raise TypeError(f"Cannot compute function code hash for {type(target).__name__}")


def resolve_code_hash(module_name: str, symbol_name: str) -> str | None:
    """Best-effort live code hash lookup without raising into application code."""
    try:
        import importlib
        module = importlib.import_module(module_name)
        binding = resolve_binding(module, symbol_name)
        return function_code_hash(binding.function)
    except Exception:
        return None


def source_sha256(source: bytes | str) -> str:
    raw = source.encode("utf-8", errors="replace") if isinstance(source, str) else source
    return hashlib.sha256(raw).hexdigest()


def _bound_text(text: str, *, limit: int, project_root: Path | None = None,
                secrets: tuple[str, ...] = ()) -> str:
    if not text:
        return ""
    cleaned = redact(str(text), secrets)
    if project_root is not None:
        cleaned = cleaned.replace(str(project_root), ".")
        cleaned = cleaned.replace(project_root.as_posix(), ".")
    try:
        home = str(Path.home())
        if len(home) > 3:
            cleaned = cleaned.replace(home, "~")
            cleaned = cleaned.replace(Path.home().as_posix(), "~")
    except Exception:
        pass
    encoded = cleaned.encode("utf-8", errors="ignore")
    if len(encoded) <= limit:
        return cleaned
    return encoded[:limit].decode("utf-8", errors="ignore") + "...[truncated]"


def extract_error_location(exc: BaseException, *, target_file: Path | None,
                           project_root: Path) -> dict[str, Any]:
    """Locate the most relevant project/target frame for dashboard diagnostics."""
    try:
        frames = traceback.extract_tb(exc.__traceback__)
        if not frames:
            return {}
        root = project_root.resolve()
        resolved_target = target_file.resolve() if target_file is not None else None
        chosen = None
        if resolved_target is not None:
            for frame in reversed(frames):
                try:
                    if Path(frame.filename).resolve() == resolved_target:
                        chosen = frame
                        break
                except OSError:
                    continue
        if chosen is None:
            for frame in reversed(frames):
                try:
                    Path(frame.filename).resolve().relative_to(root)
                    chosen = frame
                    break
                except (ValueError, OSError):
                    continue
        if chosen is None:
            chosen = frames[-1]
        try:
            rel = Path(chosen.filename).resolve().relative_to(root).as_posix()
        except (ValueError, OSError):
            rel = Path(chosen.filename).name
        return {
            "file": _bound_text(rel, limit=256, project_root=root),
            "line": int(chosen.lineno or 0),
            "function": _bound_text(chosen.name or "", limit=128, project_root=root),
            "code": _bound_text((chosen.line or "").strip(), limit=256, project_root=root),
        }
    except Exception:
        return {}


@dataclass(frozen=True, slots=True)
class DashboardConfig:
    """Outbound HTTPS telemetry configuration loaded from .env or code."""
    url: str
    api_key: str
    app_name: str = ""
    timeout_seconds: float = 3.0
    allow_insecure_local: bool = False

    def __post_init__(self) -> None:
        if type(self.url) is not str or type(self.api_key) is not str:
            raise ConfigurationError("Dashboard url and api_key must be strings")
        url_text = self.url.strip()
        key_text = self.api_key.strip()
        if not url_text or not key_text:
            raise ConfigurationError("Both SELFHEAL_DASHBOARD_URL and SELFHEAL_DASHBOARD_KEY are required")
        if key_text.lower() in _PLACEHOLDERS or url_text.lower() in _PLACEHOLDERS:
            raise ConfigurationError("Replace placeholder dashboard URL and secret key with real values")
        if "\r" in key_text or "\n" in key_text or len(key_text) < 12:
            raise ConfigurationError("SELFHEAL_DASHBOARD_KEY must be at least 12 characters without line breaks")
        parsed = urlsplit(url_text)
        local_http = (
            self.allow_insecure_local
            and parsed.scheme == "http"
            and parsed.hostname in ("127.0.0.1", "localhost")
        )
        if ((parsed.scheme != "https" and not local_http)
                or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment):
            raise ConfigurationError(
                "SELFHEAL_DASHBOARD_URL must be an HTTPS endpoint without credentials, query or fragment"
            )
        if (type(self.timeout_seconds) not in (int, float)
                or not math.isfinite(self.timeout_seconds)
                or not 0.1 <= self.timeout_seconds <= 30.0):
            raise ConfigurationError("Dashboard timeout_seconds must be between 0.1 and 30 seconds")
        if type(self.app_name) is not str or len(self.app_name) > 128:
            raise ConfigurationError("SELFHEAL_APP_NAME must be at most 128 characters")
        object.__setattr__(self, "url", url_text.rstrip("/"))
        object.__setattr__(self, "api_key", key_text)
        object.__setattr__(self, "app_name", self.app_name.strip())

    @classmethod
    def from_env(cls, *, environ: dict[str, str] | None = None,
                 default_app_name: str = "", strict: bool = False) -> DashboardConfig | None:
        if environ is None:
            load_dotenv(Path.cwd() / ".env", override=False, interpolate=False, encoding="utf-8-sig")
            source = os.environ
        else:
            source = environ
        raw_url = source.get("SELFHEAL_DASHBOARD_URL", "").strip()
        raw_key = source.get("SELFHEAL_DASHBOARD_KEY", "").strip()
        if not raw_url and not raw_key:
            return None
        app_name = source.get("SELFHEAL_APP_NAME", "").strip() or default_app_name
        try:
            return cls(url=raw_url, api_key=raw_key, app_name=app_name)
        except ConfigurationError:
            if strict:
                raise
            return None


class DashboardTelemetry:
    """Bounded in-process state and non-blocking event shipper for SelfHeal.

    All public methods swallow internal exceptions so telemetry can never slow
    down or crash the host application.
    """

    def __init__(
        self,
        project_root: Path,
        *,
        dashboard_config: DashboardConfig | None = None,
        telemetry_file: Path | str | None = ".selfheal/telemetry.jsonl",
        max_targets: int = 256,
        max_failures: int = 256,
        max_proposals: int = 128,
        max_events: int = 200,
        max_queue_size: int = 256,
        max_file_bytes: int = 2_000_000,
    ):
        self.project_root = Path(project_root).resolve()
        self.dashboard_config = dashboard_config
        self._secrets: tuple[str, ...] = (dashboard_config.api_key,) if dashboard_config else ()
        self.app_name = (dashboard_config.app_name if dashboard_config and dashboard_config.app_name
                         else self.project_root.name)
        self.telemetry_path: Path | None = None
        if telemetry_file is not None:
            candidate = Path(telemetry_file)
            if not candidate.is_absolute():
                candidate = (self.project_root / candidate).resolve()
            try:
                candidate.relative_to(self.project_root)
                self.telemetry_path = candidate
            except ValueError:
                self.telemetry_path = None
        self.max_file_bytes = max(64_000, int(max_file_bytes))
        self._lock = RLock()
        self._idle = Condition(self._lock)
        self._targets: _BoundedLRU[str, dict[str, Any]] = _BoundedLRU(max_targets)
        # Keyed strictly by (module_name, symbol_name, code_hash) so code changes invalidate old entries.
        self._failures: _BoundedLRU[tuple[str, str, str], dict[str, Any]] = _BoundedLRU(max_failures)
        self._proposals: _BoundedLRU[str, dict[str, Any]] = _BoundedLRU(max_proposals)
        self._degraded: _BoundedLRU[str, dict[str, Any]] = _BoundedLRU(max_targets)
        self._events: deque[dict[str, Any]] = deque(maxlen=max_events)
        self._queue: deque[dict[str, Any]] = deque(maxlen=max_queue_size)
        self._worker_alive = False
        self._closed = False
        self._dropped_events = 0
        self._ship_failures = 0
        self._shipped_events = 0

    def _clean(self, text: str, limit: int = 2048) -> str:
        return _bound_text(text, limit=limit, project_root=self.project_root, secrets=self._secrets)

    def _rel_path(self, path: Path | str | None) -> str | None:
        if path is None:
            return None
        try:
            resolved = Path(path).resolve()
            return resolved.relative_to(self.project_root).as_posix()
        except (ValueError, OSError):
            return self._clean(str(path), limit=256)

    def _invalidate_stale_hashes_locked(self, module_name: str, symbol_name: str, current_hash: str) -> int:
        removed = 0
        for key in self._failures.keys():
            mod, sym, recorded_hash = key
            if mod == module_name and sym == symbol_name and recorded_hash != current_hash:
                self._failures.pop(key, None)
                removed += 1
        target_key = f"{module_name}.{symbol_name}"
        degraded = self._degraded.peek(target_key)
        if degraded is not None and degraded.get("after_code_hash") and degraded["after_code_hash"] != current_hash:
            # Developer replaced the function outside the AI patch; clear stale degraded marker.
            self._degraded.pop(target_key, None)
        return removed

    def sync_code_version(self, module_name: str, symbol_name: str, code_hash: str | None = None) -> str | None:
        """Refresh a function's observed code hash and evict invalidated failure entries."""
        try:
            live_hash = code_hash or resolve_code_hash(module_name, symbol_name)
            if not live_hash:
                return None
            with self._lock:
                self._invalidate_stale_hashes_locked(module_name, symbol_name, live_hash)
                target_key = f"{module_name}.{symbol_name}"
                entry = self._targets.get(target_key)
                if entry is not None:
                    entry["code_hash"] = live_hash
                    entry["degraded"] = target_key in self._degraded
            return live_hash
        except Exception:
            return None

    def is_degraded(self, module_name: str, symbol_name: str) -> bool:
        try:
            live_hash = resolve_code_hash(module_name, symbol_name)
            target_key = f"{module_name}.{symbol_name}"
            with self._lock:
                if live_hash:
                    self._invalidate_stale_hashes_locked(module_name, symbol_name, live_hash)
                return target_key in self._degraded
        except Exception:
            return False

    def record_health(self, module_name: str, symbol_name: str | None, report: HealthReport, *,
                      target_file: Path | None = None) -> None:
        """Record local developer health check results without blocking."""
        try:
            label = f"{module_name}.{symbol_name}" if symbol_name else module_name
            live_hash = resolve_code_hash(module_name, symbol_name) if symbol_name else None
            checks = [
                {
                    "name": self._clean(item.name, 128),
                    "ok": bool(item.ok),
                    "details": self._clean(item.details, 512),
                }
                for item in report.checks[:32]
            ]
            now = utc_now_iso()
            with self._lock:
                if symbol_name and live_hash:
                    self._invalidate_stale_hashes_locked(module_name, symbol_name, live_hash)
                degraded = label in self._degraded
                status = "failing" if not report.ok else ("degraded" if degraded else "healthy")
                previous = self._targets.get(label) or {}
                record = {
                    "target": label,
                    "module_name": module_name,
                    "symbol_name": symbol_name or "",
                    "target_file": self._rel_path(target_file) or previous.get("target_file"),
                    "code_hash": live_hash or previous.get("code_hash"),
                    "status": status,
                    "healthy": bool(report.ok),
                    "degraded": degraded,
                    "active_proposal_id": (self._degraded.peek(label) or {}).get("proposal_id"),
                    "checks": checks,
                    "last_checked_at": now,
                }
                self._targets.put(label, record)
                self._enqueue_locked("health_check", record)
        except Exception:
            pass

    def record_failure(
        self,
        *,
        module_name: str,
        symbol_name: str,
        exc: BaseException | None = None,
        exception_type: str = "",
        message: str = "",
        traceback_text: str = "",
        target_file: Path | None = None,
        code_hash: str | None = None,
    ) -> dict[str, Any] | None:
        """Record an error keyed by ``(module_name, symbol_name, code_hash)``."""
        try:
            live_hash = code_hash or resolve_code_hash(module_name, symbol_name) or "unknown"
            exc_name = exception_type or (type(exc).__name__ if exc is not None else "Failure")
            raw_msg = message or (str(exc) if exc is not None else "")
            raw_tb = traceback_text or (
                "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
                if exc is not None else ""
            )
            location = (
                extract_error_location(exc, target_file=target_file, project_root=self.project_root)
                if exc is not None else {}
            )
            if not location and target_file is not None:
                location = {"file": self._rel_path(target_file) or "", "line": 0, "function": symbol_name, "code": ""}
            now = utc_now_iso()
            key = (module_name, symbol_name, live_hash)
            label = f"{module_name}.{symbol_name}"
            with self._lock:
                if live_hash != "unknown":
                    self._invalidate_stale_hashes_locked(module_name, symbol_name, live_hash)
                existing = self._failures.get(key)
                count = (existing["count"] + 1) if existing else 1
                first_seen = existing["first_seen"] if existing else now
                record = {
                    "target": label,
                    "module_name": module_name,
                    "symbol_name": symbol_name,
                    "code_hash": live_hash,
                    "target_file": self._rel_path(target_file) or location.get("file"),
                    "location": location,
                    "exception_type": self._clean(exc_name, 128),
                    "message": self._clean(raw_msg, 1024),
                    "traceback": self._clean(raw_tb, 4000),
                    "count": count,
                    "first_seen": first_seen,
                    "last_seen": now,
                }
                self._failures.put(key, record)
                target_entry = self._targets.get(label) or {
                    "target": label,
                    "module_name": module_name,
                    "symbol_name": symbol_name,
                    "checks": [],
                    "last_checked_at": None,
                }
                target_entry.update({
                    "target_file": record["target_file"] or target_entry.get("target_file"),
                    "code_hash": live_hash,
                    "status": "failing",
                    "healthy": False,
                    "degraded": label in self._degraded,
                    "last_error": {
                        "exception_type": record["exception_type"],
                        "message": record["message"],
                        "location": location,
                        "code_hash": live_hash,
                        "last_seen": now,
                        "count": count,
                    },
                })
                self._targets.put(label, target_entry)
                snapshot = dict(record)
                self._enqueue_locked("failure_detected", snapshot)
                return snapshot
        except Exception:
            return None

    def get_failure(self, module_name: str, symbol_name: str,
                    code_hash: str | None = None) -> dict[str, Any] | None:
        """Return learned failure only if its code_hash matches the function's current code."""
        try:
            live_hash = code_hash or resolve_code_hash(module_name, symbol_name)
            if not live_hash:
                return None
            with self._lock:
                self._invalidate_stale_hashes_locked(module_name, symbol_name, live_hash)
                found = self._failures.get((module_name, symbol_name, live_hash))
                return dict(found) if found is not None else None
        except Exception:
            return None

    def record_proposal(
        self,
        *,
        proposal_id: str,
        module_name: str,
        symbol_name: str,
        editable_symbols: tuple[str, ...],
        target_file: Path,
        operation: str,
        status: str,
        approval_state: str,
        retry_safe: bool,
        diff: str = "",
        explanation: str = "",
        review: RepairReview | None = None,
        before_code_hashes: dict[str, str] | None = None,
        after_code_hashes: dict[str, str] | None = None,
        original_source_sha256: str = "",
        candidate_source_sha256: str = "",
        snapshot_file: str | None = None,
        failure_summary: dict[str, Any] | None = None,
        message: str = "",
    ) -> None:
        """Record candidate/applied patch metadata, including data for future approval/rollback."""
        try:
            applied = status == "applied"
            now = utc_now_iso()
            rel_target = self._rel_path(target_file) or target_file.name
            rel_snapshot = self._rel_path(snapshot_file) if snapshot_file else None
            verification = None
            if review is not None:
                verification = {
                    "verified": bool(review.verified),
                    "syntax_ok": bool(review.syntax_ok),
                    "tests_ok": review.tests_ok,
                    "details": self._clean(review.verification_details, 4000),
                }
            before_hashes = dict(before_code_hashes or {})
            after_hashes = dict(after_code_hashes or {})
            with self._lock:
                previous = self._proposals.peek(proposal_id) or {}
                record = {
                    "proposal_id": proposal_id,
                    "module_name": module_name,
                    "symbol_name": symbol_name,
                    "editable_symbols": list(editable_symbols),
                    "target_file": rel_target,
                    "operation": operation,
                    "status": status,
                    "degraded": applied,
                    # Logged for future dashboard approval/rollback; no remote execution yet.
                    "approval_state": approval_state,
                    "retry_safe": bool(retry_safe),
                    "diff": self._clean(diff or previous.get("diff", ""), 32_000),
                    "explanation": self._clean(explanation or previous.get("explanation", ""), 4000),
                    "message": self._clean(message, 1024),
                    "verification": verification or previous.get("verification"),
                    "before_code_hashes": before_hashes or previous.get("before_code_hashes", {}),
                    "after_code_hashes": after_hashes or previous.get("after_code_hashes", {}),
                    "original_source_sha256": original_source_sha256 or previous.get("original_source_sha256", ""),
                    "candidate_source_sha256": candidate_source_sha256 or previous.get("candidate_source_sha256", ""),
                    "snapshot_file": rel_snapshot or previous.get("snapshot_file"),
                    "failure": failure_summary or previous.get("failure"),
                    "created_at": previous.get("created_at", now),
                    "updated_at": now,
                }
                self._proposals.put(proposal_id, record)
                if applied:
                    for sym in editable_symbols or (symbol_name,):
                        label = f"{module_name}.{sym}"
                        new_hash = after_hashes.get(sym) or resolve_code_hash(module_name, sym) or ""
                        if new_hash:
                            self._invalidate_stale_hashes_locked(module_name, sym, new_hash)
                        degraded_info = {
                            "target": label,
                            "module_name": module_name,
                            "symbol_name": sym,
                            "proposal_id": proposal_id,
                            "target_file": rel_target,
                            "snapshot_file": record["snapshot_file"],
                            "before_code_hash": before_hashes.get(sym, ""),
                            "after_code_hash": new_hash,
                            "original_source_sha256": record["original_source_sha256"],
                            "candidate_source_sha256": record["candidate_source_sha256"],
                            "diff": record["diff"],
                            "explanation": record["explanation"],
                            "applied_at": now,
                            "healed_calls": 0,
                        }
                        self._degraded.put(label, degraded_info)
                        target_entry = self._targets.get(label) or {
                            "target": label,
                            "module_name": module_name,
                            "symbol_name": sym,
                            "checks": [],
                            "last_checked_at": now,
                        }
                        target_entry.update({
                            "target_file": rel_target,
                            "code_hash": new_hash or target_entry.get("code_hash"),
                            "status": "degraded",
                            "healthy": True,
                            "degraded": True,
                            "active_proposal_id": proposal_id,
                        })
                        self._targets.put(label, target_entry)
                event_kind = "patch_applied_degraded" if applied else f"proposal_{status}"
                self._enqueue_locked(event_kind, dict(record))
        except Exception:
            pass

    def record_healed_call(self, module_name: str, symbol_name: str, proposal_id: str | None = None) -> None:
        """Mark and log a call served by an AI-patched (degraded) function."""
        try:
            label = f"{module_name}.{symbol_name}"
            now = utc_now_iso()
            with self._lock:
                entry = self._degraded.get(label)
                if entry is not None:
                    entry["healed_calls"] = entry.get("healed_calls", 0) + 1
                    entry["last_healed_call_at"] = now
                    proposal_id = proposal_id or entry.get("proposal_id")
                payload = {
                    "target": label,
                    "module_name": module_name,
                    "symbol_name": symbol_name,
                    "proposal_id": proposal_id,
                    "degraded": True,
                    "healed_calls": entry.get("healed_calls", 1) if entry else 1,
                    "timestamp": now,
                }
                self._enqueue_locked("healed_call_degraded", payload)
        except Exception:
            pass

    def record_runtime_event(self, event: RepairEvent) -> None:
        """Mirror low-level RepairEvents into bounded telemetry history without blocking."""
        try:
            payload = {
                "phase": self._clean(event.phase, 64),
                "message": self._clean(event.message, 2048),
                "proposal_id": event.proposal_id,
                "diff": self._clean(event.diff, 32_000) if event.diff else "",
                "timestamp": event.timestamp,
            }
            with self._lock:
                self._enqueue_locked("runtime_event", payload)
        except Exception:
            pass

    def active_failures(self) -> list[dict[str, Any]]:
        """Return only failures whose code_hash still matches the current live function."""
        try:
            with self._lock:
                valid: list[dict[str, Any]] = []
                for mod, sym, recorded_hash in self._failures.keys():
                    live_hash = resolve_code_hash(mod, sym)
                    if live_hash is not None and live_hash != recorded_hash:
                        self._failures.pop((mod, sym, recorded_hash), None)
                        continue
                    item = self._failures.peek((mod, sym, recorded_hash))
                    if item is not None:
                        valid.append(dict(item))
                return valid
        except Exception:
            return []

    def degraded_targets(self) -> list[dict[str, Any]]:
        try:
            with self._lock:
                result: list[dict[str, Any]] = []
                for key, value in self._degraded.items():
                    live_hash = resolve_code_hash(value["module_name"], value["symbol_name"])
                    if live_hash and value.get("after_code_hash") and live_hash != value["after_code_hash"]:
                        self._degraded.pop(key, None)
                        continue
                    result.append(dict(value))
                return result
        except Exception:
            return []

    def snapshot(self, *, healing_disabled: bool = False) -> dict[str, Any]:
        """Return a bounded, redacted point-in-time state view for dashboards and CLI."""
        try:
            failures = self.active_failures()
            degraded = self.degraded_targets()
            with self._lock:
                targets = [dict(item) for item in self._targets.values()]
                proposals = [dict(item) for item in self._proposals.values()]
                if healing_disabled:
                    overall = "disabled"
                elif any(t.get("status") == "failing" for t in targets) or failures:
                    overall = "failing"
                elif degraded:
                    overall = "degraded"
                else:
                    overall = "healthy"
                return {
                    "schema_version": 1,
                    "app_name": self.app_name,
                    "pid": os.getpid(),
                    "timestamp": utc_now_iso(),
                    "overall_status": overall,
                    "degraded": bool(degraded),
                    "healing_disabled": bool(healing_disabled),
                    "remote_configured": self.dashboard_config is not None,
                    "targets": targets,
                    "active_failures": failures,
                    "degraded_targets": degraded,
                    "proposals": proposals,
                    "stats": {
                        "queued_events": len(self._queue),
                        "dropped_events": self._dropped_events,
                        "shipped_events": self._shipped_events,
                        "ship_failures": self._ship_failures,
                    },
                }
        except Exception:
            return {"schema_version": 1, "overall_status": "unknown", "degraded": False}

    def _enqueue_locked(self, kind: str, data: dict[str, Any]) -> None:
        if self._closed or sys.is_finalizing():
            return
        envelope = {
            "schema_version": 1,
            "kind": kind,
            "app_name": self.app_name,
            "pid": os.getpid(),
            "timestamp": utc_now_iso(),
            "degraded": bool(data.get("degraded") or len(self._degraded) > 0),
            "data": data,
        }
        self._events.append(envelope)
        if len(self._queue) == self._queue.maxlen:
            self._dropped_events += 1
        self._queue.append(envelope)
        if not self._worker_alive:
            self._worker_alive = True
            try:
                Thread(target=self._drain, name="selfheal-telemetry", daemon=True).start()
            except Exception:
                self._worker_alive = False

    def _drain(self) -> None:
        try:
            while True:
                if sys.is_finalizing():
                    with self._lock:
                        self._worker_alive = False
                        self._idle.notify_all()
                    return
                with self._lock:
                    if not self._queue or self._closed:
                        self._worker_alive = False
                        self._idle.notify_all()
                        return
                    batch = [self._queue.popleft() for _ in range(min(25, len(self._queue)))]
                if sys.is_finalizing():
                    return
                self._write_local(batch)
                if sys.is_finalizing():
                    return
                self._ship_remote(batch)
        except Exception:
            with self._lock:
                self._worker_alive = False
                self._idle.notify_all()

    def _write_local(self, batch: list[dict[str, Any]]) -> None:
        if self.telemetry_path is None:
            return
        try:
            self.telemetry_path.parent.mkdir(parents=True, exist_ok=True)
            if self.telemetry_path.is_file() and self.telemetry_path.stat().st_size >= self.max_file_bytes:
                rotated = self.telemetry_path.with_suffix(".jsonl.1")
                self.telemetry_path.replace(rotated)
            payload = "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in batch).encode("utf-8")
            with self.telemetry_path.open("ab") as handle:
                handle.write(payload)
        except Exception:
            pass

    def _ship_remote(self, batch: list[dict[str, Any]]) -> None:
        cfg = self.dashboard_config
        if cfg is None:
            return
        try:
            body = json.dumps({
                "schema_version": 1,
                "app_name": self.app_name,
                "pid": os.getpid(),
                "sent_at": utc_now_iso(),
                "events": batch,
            }, ensure_ascii=False).encode("utf-8")
            request = Request(
                cfg.url,
                data=body,
                headers={
                    "Authorization": "Bearer " + cfg.api_key,
                    "Content-Type": "application/json; charset=utf-8",
                    "User-Agent": "SelfHeal-Telemetry/0.3",
                    "X-SelfHeal-Schema": "1",
                },
                method="POST",
            )
            with build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=cfg.timeout_seconds) as resp:
                resp.read(4096)
            with self._lock:
                self._shipped_events += len(batch)
        except (HTTPError, URLError, TimeoutError, OSError, Exception) as exc:
            if isinstance(exc, HTTPError):
                try:
                    exc.close()
                except Exception:
                    pass
            with self._lock:
                self._ship_failures += 1

    def flush(self, timeout: float = 2.0) -> bool:
        """Wait up to ``timeout`` seconds for queued background telemetry to drain."""
        try:
            with self._idle:
                return self._idle.wait_for(lambda: not self._queue and not self._worker_alive, timeout=timeout)
        except Exception:
            return False

    def close(self, timeout: float = 0.5) -> None:
        """Stop accepting new events and briefly wait for any active batch."""
        try:
            self.flush(timeout=timeout)
            with self._lock:
                self._closed = True
                self._queue.clear()
                self._idle.notify_all()
        except Exception:
            pass
