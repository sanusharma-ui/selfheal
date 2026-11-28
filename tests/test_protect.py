"""selfheal.protect(module): offline, deterministic, no network."""
import asyncio
import inspect
import sys
import time
import uuid

import pytest

import selfheal
from selfheal import (AgentConfig, ConfigurationError, HealthCheckResult, HealthReport,
                      SelfHealConfig, SelfHealRuntime)
from selfheal.models import RepairProposal
from selfheal.providers import AIProvider

SOURCE = '''"""Sample app module."""
import json
from os.path import join

LIMIT = 3


def add(a, b):
    return a - b


def greet(name):
    return "hi " + name


def explode(kind):
    if kind == "value":
        raise ValueError("bad input")
    raise KeyError("oops")


def _hidden():
    return 1


async def fetch(x):
    return x


def gen():
    yield 1


def make_adder(n):
    def inner(x):
        return x + n
    return inner


alias = add
square = lambda x: x * x
'''


class Provider(AIProvider):
    def __init__(self, fixed=None):
        self.fixed = fixed
        self.requests = []

    def propose_repair(self, request):
        self.requests.append(request)
        source = self.fixed if self.fixed is not None else request.source_code + "\n# noop\n"
        return RepairProposal(request.failure.target_file, source, "test repair")


@pytest.fixture
def app(tmp_path, monkeypatch):
    name = "protect_app_" + uuid.uuid4().hex
    path = tmp_path / (name + ".py")
    path.write_text(SOURCE, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    module = __import__(name)
    provider = Provider()
    runtime = SelfHealRuntime(SelfHealConfig(tmp_path, run_tests=False), provider=provider,
                              event_sink=lambda event: None)
    made = []

    def protect(**options):
        options.setdefault("runtime", runtime)
        result = selfheal.protect(module, **options)
        made.append(result)
        return result

    yield module, protect, provider, path, runtime
    for item in made:
        for proxy in (item if isinstance(item, tuple) else (item,)):
            proxy.__selfheal__.close()
    sys.modules.pop(name, None)


def wait_for(condition, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


def test_discovers_only_eligible_module_level_functions(app):
    module, protect, *_ = app
    proxy = protect()
    prefix = module.__name__ + "."
    assert set(proxy.__selfheal__.functions) == {prefix + n for n in ("add", "greet", "explode", "fetch", "make_adder")}
    skipped = {k.removeprefix(prefix): v for k, v in proxy.__selfheal__.skipped.items()}
    assert set(skipped) == {"_hidden", "gen", "alias", "square"}
    assert "json" not in skipped and "join" not in skipped  # imports are ignored, not reported


def test_proxy_routes_calls_and_forwards_everything_else(app):
    module, protect, *_ = app
    proxy = protect()
    assert proxy.add(5, 2) == 3  # buggy subtraction: calls reach the real function unchanged
    assert proxy.LIMIT == 3 and proxy.json is module.json
    assert proxy.__doc__ == "Sample app module."
    assert proxy.add.__name__ == "add" and list(inspect.signature(proxy.add).parameters) == ["a", "b"]
    assert inspect.iscoroutinefunction(proxy.fetch) and not inspect.iscoroutinefunction(proxy.add)
    assert proxy._hidden() == 1  # unprotected names still resolve to the real module
    assert "add" in dir(proxy)
    with pytest.raises(AttributeError):
        proxy.LIMIT = 9
    with pytest.raises(AttributeError):
        proxy.missing_name
    assert module.add(5, 2) == 3  # module namespace is untouched
    assert vars(module)["add"] is not proxy.add


def test_control_methods_never_shadow_module_attributes(app):
    module, protect, *_ = app
    module.start = lambda: "module start"
    module.close = lambda: "module close"
    proxy = protect()
    assert proxy.start() == "module start" and proxy.close() == "module close"
    assert proxy.__selfheal__.agent is not None


def test_exception_is_preserved_and_triggers_background_inspection(app):
    module, protect, provider, path, _ = app
    proxy = protect()
    with pytest.raises(KeyError):
        proxy.explode("key")
    assert wait_for(lambda: provider.requests)
    request = provider.requests[0]
    assert request.editable_symbols == ("explode",)
    assert "KeyError" in request.health_report
    assert path.read_text(encoding="utf-8") == SOURCE  # review-only by default


def test_ignored_exceptions_do_not_spend_ai_budget(app):
    _, protect, provider, *_ = app
    proxy = protect(ignore_exceptions=(ValueError,))
    with pytest.raises(ValueError):
        proxy.explode("value")
    assert proxy.__selfheal__.agent.status()["pending"] == []
    assert not provider.requests


def test_end_to_end_live_repair_of_one_function_in_a_module(app):
    module, protect, provider, path, _ = app
    provider.fixed = SOURCE.replace("return a - b", "return a + b")

    def contract(mod):
        value = mod.add(1, 2)
        return HealthReport((HealthCheckResult("add", value == 3, f"got {value}"),))

    # A wrong result raises nothing; the developer's health contract finds it on the next scan.
    proxy = protect(include=("add",), health_check=contract, retry_safe=True,
                    agent_config=AgentConfig(auto_apply=True, interval_seconds=1, run_on_start=True))
    assert proxy.add(1, 2) == -1  # the buggy result is returned to the caller, not replayed
    assert wait_for(lambda: module.add(1, 2) == 3)
    assert proxy.add(10, 5) == 15
    assert "return a + b" in path.read_text(encoding="utf-8")
    assert proxy.__selfheal__.default_health == ()


def test_async_functions_work_and_agent_starts_on_the_loop(app):
    module, protect, *_ = app
    proxy = protect()

    async def main():
        assert not proxy.__selfheal__._started
        assert await proxy.fetch(7) == 7
        assert proxy.__selfheal__._started
        await proxy.__selfheal__.aclose()

    asyncio.run(main())


def test_sync_function_on_event_loop_runs_directly_with_a_warning(app):
    _, protect, *_ = app
    proxy = protect()

    async def main():
        with pytest.warns(RuntimeWarning, match="event-loop thread"):
            assert proxy.add(5, 2) == 3
        await proxy.__selfheal__.aclose()

    asyncio.run(main())


def test_double_protect_is_rejected_until_closed(app):
    module, protect, *_ = app
    first = protect()
    with pytest.raises(ConfigurationError, match="already protected"):
        protect()
    first.__selfheal__.close()
    second = protect()
    assert second.add(5, 2) == 3


def test_selection_errors_are_loud(app):
    module, protect, *_ = app
    with pytest.raises(ConfigurationError, match="not found"):
        protect(include=("nope",))
    with pytest.raises(ConfigurationError, match="cannot be protected"):
        protect(include=("gen",))
    with pytest.raises(ConfigurationError, match="Nothing to protect"):
        protect(include=("add",), exclude=("add",))
    with pytest.raises(TypeError):
        protect(retry_safe="add")
    with pytest.raises(ConfigurationError, match="unknown protected functions"):
        protect(health_check={"typo": lambda m: None})
    with pytest.raises(ConfigurationError, match="auto_apply requires retry_safe"):
        protect(agent_config=AgentConfig(auto_apply=True))
    with pytest.raises(ConfigurationError, match="auto_apply requires retry_safe"):
        protect(agent_config=AgentConfig(auto_apply=True), retry_safe=("add",))


def test_include_private_exclude_globs_and_per_function_policy(app):
    module, protect, *_ = app
    proxy = protect(include_private=True, exclude=("make_*", "fetch"), retry_safe=("add",),
                    health_check={"add": lambda m: HealthReport((HealthCheckResult("x", True),))})
    names = {k.removeprefix(module.__name__ + ".") for k in proxy.__selfheal__.functions}
    assert names == {"add", "greet", "explode", "_hidden"}
    targets = {k.removeprefix(module.__name__ + "."): t for k, t in proxy.__selfheal__.targets.items()}
    assert targets["add"].retry_safe and not targets["greet"].retry_safe
    defaults = [n.split(".")[-1] for n in proxy.__selfheal__.default_health]
    assert "add" not in defaults and "greet" in defaults


def test_module_outside_project_root_is_rejected(app, tmp_path_factory):
    module, protect, *_ = app
    other = tmp_path_factory.mktemp("elsewhere")
    with pytest.raises(ConfigurationError, match="outside the project root"):
        selfheal.protect(module, config=SelfHealConfig(other, run_tests=False), provider=Provider())


def test_rejects_non_modules_and_empty_calls():
    with pytest.raises(TypeError):
        selfheal.protect()
    with pytest.raises(TypeError):
        selfheal.protect(len)


def test_context_manager_closes(app):
    module, protect, *_ = app
    with protect() as proxy:
        assert proxy.add(5, 2) == 3
    assert proxy.__selfheal__.status()["closed"]


def test_several_modules_share_one_agent(app, tmp_path, monkeypatch):
    module, _, provider, _, runtime = app
    other_name = "protect_other_" + uuid.uuid4().hex
    (tmp_path / (other_name + ".py")).write_text("def twice(x):\n    return x * 2\n", encoding="utf-8")
    other = __import__(other_name)
    first, second = selfheal.protect(module, other, runtime=runtime, include=None)
    try:
        assert first.__selfheal__ is second.__selfheal__
        assert second.twice(4) == 8 and first.add(5, 2) == 3
        assert len(first.__selfheal__.agent.targets) == 6
    finally:
        first.__selfheal__.close()
        sys.modules.pop(other_name, None)
