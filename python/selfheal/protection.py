"""``selfheal.protect(module)``: protect every eligible function of a module at once.

Design constraints (all enforced by the existing runtime, not by this file):

* The live patcher swaps ``__code__`` on the *original* function objects stored in
  the module namespace and requires them to be plain, unwrapped functions. So the
  module namespace is never modified; protection is a read-only proxy whose
  attributes route through the agent's coordinated dispatch.
* Every protected function stays an independent target: its body is the only thing
  an AI patch may change, and it can be paused, previewed or healed by name.
* Protection is best-effort. A problem in the healing machinery must never turn a
  working call into a failing one, so an unsupported calling context falls back to a
  plain call (with a one-time warning) rather than raising.
"""
from __future__ import annotations

import asyncio
import atexit
import fnmatch
import functools
import importlib
import inspect
import os
from collections.abc import Callable, Collection, Mapping
from pathlib import Path
from threading import RLock
from types import FunctionType, ModuleType
import sys
import warnings

from .agent import SelfHealAgent
from .config import AgentConfig, SelfHealConfig
from .errors import ConfigurationError
from .languages import PythonRuntimeAdapter
from .live import LiveControlServer, LiveTarget
from .models import HealthCheckResult, HealthReport
from .runtime import SelfHealRuntime

_ACTIVE: dict[str, "Protection"] = {}
_ACTIVE_LOCK = RLock()


class _PresenceCheck:
    """Default health contract: every protected function is still callable.

    This is deliberately weak. It lets exception-triggered repair run, but it cannot
    detect wrong results. Supply ``health_check=`` for real behavioural contracts.
    It is a module-level class so the isolated candidate process can import it.
    """

    def __init__(self, symbols: tuple[str, ...]):
        self.symbols = tuple(symbols)

    def __call__(self, module):
        missing = tuple(name for name in self.symbols if not callable(getattr(module, name, None)))
        return HealthReport((HealthCheckResult(
            "protected functions present", not missing,
            "missing: " + ", ".join(missing) if missing else f"{len(self.symbols)} functions callable"),))


def _on_loop_thread() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


class Protection:
    """Control handle for one ``protect(...)`` call: agent, runtime, targets, lifecycle."""

    def __init__(self, runtime: SelfHealRuntime, agent: SelfHealAgent, targets: dict[str, LiveTarget],
                 modules: tuple[ModuleType, ...], skipped: dict[str, str], default_health: tuple[str, ...],
                 control: LiveControlServer | None):
        self.runtime = runtime
        self.agent = agent
        self.targets = targets
        self.modules = modules
        self.skipped = skipped
        self.default_health = default_health
        self.control = control
        self._lock = RLock()
        self._started = False
        self._closed = False
        self._warned: set[str] = set()
        # Only coroutine *health checks* truly need the loop for the background scan.
        # Async target functions can be inspected and repaired from the worker thread.
        self._needs_loop = any(
            inspect.iscoroutinefunction(t.health_check)
            or inspect.iscoroutinefunction(getattr(t.health_check, "__call__", None))
            for t in targets.values())
        atexit.register(self.close)

    @property
    def functions(self) -> tuple[str, ...]:
        return tuple(self.targets)

    def start(self) -> "Protection":
        """Start the background caretaker now. Coroutine health checks need the app's loop."""
        with self._lock:
            if self._closed:
                raise RuntimeError("This protection was closed")
            if not self._started:
                self.agent.start(require_loop=False)
                self._started = True
        return self

    def _ensure_started(self) -> None:
        if self._started or self._closed:
            return
        with self._lock:
            if self._started or self._closed:
                return
            if self._needs_loop and not _on_loop_thread():
                return  # Starts on the first call made from the application's loop.
            self.agent.start(require_loop=False)
            self._started = True

    def _forget(self) -> bool:
        with self._lock:
            if self._closed:
                return False
            self._closed = True
        with _ACTIVE_LOCK:
            for module in self.modules:
                if _ACTIVE.get(module.__name__) is self:
                    del _ACTIVE[module.__name__]
        atexit.unregister(self.close)
        return True

    def close(self, timeout: float | None = None) -> bool:
        """Stop background work. An in-flight repair finishes or rolls back first."""
        if not self._forget():
            return True
        stopped = self.agent.stop(timeout) if self._started else True
        if self.control is not None:
            self.control.close()
        return stopped

    async def aclose(self, timeout: float | None = None) -> bool:
        """Async counterpart of close(); keeps the loop alive while a repair finishes."""
        if not self._forget():
            return True
        stopped = await self.agent.astop(timeout) if self._started else True
        if self.control is not None:
            self.control.close()
        return stopped

    def status(self) -> dict:
        return {"functions": list(self.targets), "skipped": dict(self.skipped),
                "default_health_only": list(self.default_health), "started": self._started,
                "closed": self._closed, "degraded": self.runtime.degraded,
                "degraded_targets": [item["target"] for item in self.runtime.telemetry.degraded_targets()],
                "agent": self.agent.status()}

    def __repr__(self) -> str:
        return f"<Protection {len(self.targets)} functions, started={self._started}, closed={self._closed}>"

    def _wrapper(self, module: ModuleType, symbol: str, target_name: str) -> Callable:
        original = vars(module)[symbol]
        agent, runtime, protection = self.agent, self.runtime, self

        if inspect.iscoroutinefunction(original):
            async def wrapper(*args, **kwargs):
                protection._ensure_started()
                return await agent.acall(target_name, *args, **kwargs)
        else:
            def wrapper(*args, **kwargs):
                protection._ensure_started()
                if _on_loop_thread():
                    # Coordinated sync dispatch blocks, which an event loop must never do.
                    # Run the current code directly; background repair still applies.
                    protection._warn_loop(target_name)
                    function = runtime.handle(module.__name__, symbol).resolve()
                    try:
                        return function(*args, **kwargs)
                    except Exception as exc:
                        agent.report_failure(target_name, exc)
                        raise
                return agent.call(target_name, *args, **kwargs)

        functools.update_wrapper(wrapper, original)
        wrapper.__selfheal_target__ = target_name
        return wrapper

    def _warn_loop(self, target_name: str) -> None:
        with self._lock:
            if target_name in self._warned:
                return
            self._warned.add(target_name)
        warnings.warn(
            f"{target_name} is synchronous and was called on an event-loop thread; it ran without "
            "activation coordination. Call it from a worker thread, or make it async, for full protection.",
            RuntimeWarning, stacklevel=3)


class ProtectedModule:
    """Read-only view of a module whose protected functions are routed through SelfHeal.

    Everything else (constants, classes, unprotected functions) is forwarded to the
    real module. Control methods live on ``proxy.__selfheal__`` so they can never
    shadow a module attribute.
    """

    def __init__(self, module: ModuleType, protection: Protection, wrappers: dict[str, Callable]):
        d = self.__dict__
        d["__wrapped__"] = module
        d["__selfheal__"] = protection
        d["__selfheal_wrappers__"] = wrappers
        d["__doc__"] = module.__doc__

    def __getattr__(self, name: str):
        d = self.__dict__
        wrapper = d["__selfheal_wrappers__"].get(name)
        if wrapper is not None:
            return wrapper
        return getattr(d["__wrapped__"], name)

    def __setattr__(self, name, value):
        raise AttributeError("A protected module is read-only; change the original module object instead")

    def __delattr__(self, name):
        raise AttributeError("A protected module is read-only; change the original module object instead")

    def __dir__(self):
        return sorted(set(dir(self.__dict__["__wrapped__"])) | set(self.__dict__["__selfheal_wrappers__"]))

    def __repr__(self):
        module = self.__dict__["__wrapped__"]
        return f"<protected module {module.__name__!r}: {len(self.__dict__['__selfheal_wrappers__'])} functions>"

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.__dict__["__selfheal__"].close()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.__dict__["__selfheal__"].aclose()


def _infer_root(path: Path) -> Path:
    directory = path.parent
    while (directory / "__init__.py").is_file() and directory.parent != directory:
        directory = directory.parent
    return directory


def _spec_names(spec, label: str) -> set[str] | None:
    if spec is None:
        return None
    if isinstance(spec, str) or not isinstance(spec, Collection):
        raise TypeError(f"{label} must be a collection of function names, not {type(spec).__name__}")
    if any(type(item) is not str for item in spec):
        raise TypeError(f"{label} must contain only strings")
    return set(spec)


def protect(*modules, health_check=None, retry_safe=False, include=None, exclude=(),
            include_private: bool = False, instructions: str = "", ignore_exceptions=(),
            runtime: SelfHealRuntime | None = None, config: SelfHealConfig | None = None,
            provider=None, event_sink=None, agent_config: AgentConfig | None = None,
            control: bool = False, control_port: int = 8766,
            session_file: Path | str = Path(".selfheal/live.json")):
    """Protect every eligible function of one or more modules with a single call.

    Returns a ProtectedModule (a tuple of them for several modules, sharing one agent).
    Call functions through the returned object; ``proxy.__selfheal__`` is the control
    handle. Nothing is patched unless the agent is configured with ``auto_apply`` or a
    developer runs ``selfheal heal`` (needs ``control=True``); default is review-only.

    * ``health_check``: ``callable(module) -> HealthReport`` for all functions, or a
      mapping ``{function name: callable}`` (qualified ``module.func`` keys also work).
      Without it only a weak "still callable" contract exists; wrong results are not seen.
    * ``retry_safe``: ``True``/``False`` for all, or a collection of function names that
      are safe to repeat. Activation of a patch requires it.
    * ``include`` / ``exclude`` / ``include_private``: choose functions. Eligible by default:
      public, module-level, plain ``def``/``async def`` defined in the module. Exclude
      accepts globs. Imports, aliases, lambdas, generators, closures and wrapped
      (decorated) functions are skipped and reported in ``Protection.skipped``.
    * ``ignore_exceptions``: expected application errors that must not trigger AI repair.
    """
    if not modules:
        raise TypeError("protect() needs at least one module")
    resolved: list[ModuleType] = []
    for item in modules:
        if isinstance(item, str):
            item = importlib.import_module(item)
        if not isinstance(item, ModuleType):
            raise TypeError(f"protect() takes modules or module names, not {type(item).__name__}")
        if sys.modules.get(item.__name__) is not item:
            raise ConfigurationError(f"{item.__name__!r} is not the module currently imported under that name")
        resolved.append(item)
    names = [module.__name__ for module in resolved]
    if len(set(names)) != len(names):
        raise ValueError("The same module was passed more than once")
    if runtime is not None and (config is not None or provider is not None or event_sink is not None):
        raise ValueError("Pass either runtime, or config/provider/event_sink; not both")
    if type(instructions) is not str:
        raise TypeError("instructions must be a string")
    if isinstance(exclude, str):
        raise TypeError("exclude must be a collection of names or glob patterns, not a string")
    exclude = tuple(exclude)
    include_set = _spec_names(include, "include")
    single = len(resolved) == 1
    with _ACTIVE_LOCK:
        for name in names:
            if name in _ACTIVE:
                raise ConfigurationError(f"{name!r} is already protected; close its protection first")

    # Locate sources and the project root before building anything heavy.
    sources: dict[str, tuple[Path, str]] = {}
    for module in resolved:
        located = inspect.getsourcefile(module)
        if located is None or not located.endswith(".py"):
            raise ConfigurationError(f"{module.__name__!r} has no Python source file to repair")
        path = Path(located).resolve()
        sources[module.__name__] = (path, path.read_text(encoding="utf-8"))
    if runtime is not None:
        root = runtime.project_root
    elif config is not None:
        root = config.normalized_root()
    else:
        roots = [_infer_root(path) for path, _ in sources.values()]
        root = Path(os.path.commonpath([str(r) for r in roots]))
    for module in resolved:
        try:
            sources[module.__name__][0].relative_to(root)
        except ValueError:
            raise ConfigurationError(
                f"{module.__name__!r} lives outside the project root {root}; pass config= or runtime=") from None

    adapter = PythonRuntimeAdapter()
    chosen: dict[str, list[str]] = {}
    skipped: dict[str, str] = {}
    matched: set[str] = set()
    for module in resolved:
        path, source = sources[module.__name__]
        picked = chosen[module.__name__] = []
        for name, value in list(vars(module).items()):
            if not isinstance(value, FunctionType) or value.__globals__ is not module.__dict__:
                continue  # imports and foreign callables are never ours to patch
            qual = f"{module.__name__}.{name}"
            explicit = include_set is not None and (name in include_set or qual in include_set)
            if include_set is not None and not explicit:
                continue
            matched.update(key for key in (name, qual) if include_set and key in include_set)
            if any(fnmatch.fnmatchcase(key, pattern) for pattern in exclude for key in (name, qual)):
                continue
            reason = None
            if name.startswith("_") and not (include_private or explicit):
                reason = "private (use include_private=True or include=...)"
            elif value.__name__ != name:
                reason = "alias or lambda"
            elif inspect.isgeneratorfunction(value) or inspect.isasyncgenfunction(value):
                reason = "generator functions are not supported"
            else:
                try:
                    adapter.prepare(module.__name__, source, (name,))
                except (ValueError, SyntaxError) as exc:
                    reason = str(exc)
            if reason is None:
                picked.append(name)
            elif explicit:
                raise ConfigurationError(f"{qual} cannot be protected: {reason}")
            else:
                skipped[qual] = reason
    if include_set is not None and include_set - matched:
        raise ConfigurationError(
            "include names not found as module-level functions: " + ", ".join(sorted(include_set - matched))
            + " (methods are not supported by protect(); register them as dotted LiveTargets)")
    if not any(chosen.values()):
        detail = "; ".join(f"{k}: {v}" for k, v in skipped.items()) or "no module-level functions found"
        raise ConfigurationError("Nothing to protect (" + detail + ")")

    qualified = {f"{m}.{n}" for m, picked in chosen.items() for n in picked}
    plain = {n for picked in chosen.values() for n in picked}

    def valid_keys(spec_keys, label):
        allowed = qualified | (plain if single else set())
        unknown = set(spec_keys) - allowed
        if unknown:
            raise ConfigurationError(f"{label} refers to unknown protected functions: " + ", ".join(sorted(unknown)))

    checks = None
    if isinstance(health_check, Mapping):
        valid_keys(health_check, "health_check")
        if any(not callable(v) for v in health_check.values()):
            raise TypeError("health_check mapping values must be callables")
        checks = health_check
    elif health_check is not None and not callable(health_check):
        raise TypeError("health_check must be a callable or a mapping of callables")
    safe_names = None
    if type(retry_safe) is not bool:
        safe_names = _spec_names(retry_safe, "retry_safe")
        valid_keys(safe_names, "retry_safe")

    def pick(spec, qual, name):
        if spec is None:
            return None
        return spec.get(qual, spec.get(name) if single else None)

    targets: list[LiveTarget] = []
    default_health: list[str] = []
    for module in resolved:
        default_check = _PresenceCheck(tuple(chosen[module.__name__]))
        for name in chosen[module.__name__]:
            qual = f"{module.__name__}.{name}"
            if checks is not None:
                check = pick(checks, qual, name)
            else:
                check = health_check
            if check is None:
                check = default_check
                default_health.append(qual)
            safe = retry_safe if safe_names is None else (qual in safe_names or (single and name in safe_names))
            targets.append(LiveTarget(name=qual, module_name=module.__name__, symbol_name=name,
                                      health_check=check, instructions=instructions, retry_safe=safe))

    agent_config = agent_config or AgentConfig()
    if agent_config.auto_apply and any(not t.retry_safe for t in targets):
        raise ConfigurationError(
            "auto_apply requires retry_safe for every protected function: pass retry_safe=True or "
            "a collection naming every function, and use include=/exclude= to narrow the set")

    if runtime is None:
        runtime = SelfHealRuntime(config or SelfHealConfig(project_root=root), provider=provider,
                                  event_sink=event_sink)
    agent = SelfHealAgent(runtime, tuple(targets), config=agent_config, ignore_exceptions=tuple(ignore_exceptions))
    server = None
    if control:
        server = LiveControlServer(runtime, tuple(targets), port=control_port,
                                   session_file=Path(session_file), agent=agent)
        server.start()
    try:
        protection = Protection(runtime, agent, {t.name: t for t in targets}, tuple(resolved), skipped,
                                tuple(default_health), server)
    except BaseException:
        if server is not None:
            server.close()
        raise
    with _ACTIVE_LOCK:
        taken = [name for name in names if name in _ACTIVE]
        if not taken:
            for name in names:
                _ACTIVE[name] = protection
    if taken:  # Lost a race with a concurrent protect() of the same module.
        protection.close()
        raise ConfigurationError(f"{taken[0]!r} is already protected; close its protection first")
    proxies = []
    for module in resolved:
        wrappers = {name: protection._wrapper(module, name, f"{module.__name__}.{name}")
                    for name in chosen[module.__name__]}
        proxies.append(ProtectedModule(module, protection, wrappers))
    return proxies[0] if single else tuple(proxies)
