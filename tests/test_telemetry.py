"""Tests for non-blocking, fail-silent, bounded, redacted dashboard telemetry."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib
import json
import logging
import sys
import time
import types
import uuid

import pytest

import selfheal
from selfheal import (
    ConfigurationError,
    DashboardConfig,
    DashboardTelemetry,
    HealthCheckResult,
    HealthReport,
    LiveControlServer,
    LiveTarget,
    SelfHealConfig,
    SelfHealRuntime,
    function_code_hash,
)
from selfheal.__main__ import main
from selfheal.models import RepairProposal
from selfheal.providers import AIProvider

BROKEN_SRC = (
    "def compute(x):\n"
    "    label = 'normal'\n"
    "    return 100 / x\n"
)
FIXED_SRC = (
    "def compute(x):\n"
    "    label = 'normal'\n"
    "    return 0 if x == 0 else 100 / x\n"
)


class DeterministicProvider(AIProvider):
    def __init__(self, replacement: str = FIXED_SRC):
        self.replacement = replacement

    def propose_repair(self, request):
        return RepairProposal(request.failure.target_file, self.replacement, "Guard zero divisor")


@pytest.fixture
def target_app(tmp_path, monkeypatch):
    name = "telemetry_app_" + uuid.uuid4().hex
    path = tmp_path / f"{name}.py"
    path.write_text(BROKEN_SRC, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    for var in ("SELFHEAL_DASHBOARD_URL", "SELFHEAL_DASHBOARD_KEY", "SELFHEAL_APP_NAME"):
        monkeypatch.delenv(var, raising=False)
    module = importlib.import_module(name)
    yield module, path, tmp_path
    sys.modules.pop(name, None)


def test_code_hash_changes_on_bytecode_or_default_change_and_invalidates_failures(target_app):
    module, path, root = target_app
    telemetry = DashboardTelemetry(root, telemetry_file=None)
    original_hash = function_code_hash(module.compute)

    try:
        module.compute(0)
    except ZeroDivisionError as exc:
        telemetry.record_failure(module_name=module.__name__, symbol_name="compute", exc=exc, target_file=path)
        telemetry.record_failure(module_name=module.__name__, symbol_name="compute", exc=exc, target_file=path)

    learned = telemetry.get_failure(module.__name__, "compute")
    assert learned is not None
    assert learned["count"] == 2
    assert learned["code_hash"] == original_hash
    assert learned["location"]["line"] == 3
    assert "100 / x" in learned["location"]["code"]

    # Mutate function code in memory (simulating either a live patch or reload).
    compiled = compile(FIXED_SRC, str(path), "exec")
    new_code = next(c for c in compiled.co_consts if isinstance(c, types.CodeType) and c.co_name == "compute")
    module.compute.__code__ = new_code
    updated_hash = function_code_hash(module.compute)
    assert updated_hash != original_hash

    # Prior failure keyed by the old code_hash is immediately invalid.
    assert telemetry.get_failure(module.__name__, "compute") is None
    assert telemetry.active_failures() == []


def test_lru_bounds_cap_failures_proposals_and_events(tmp_path):
    telemetry = DashboardTelemetry(
        tmp_path,
        telemetry_file=None,
        max_targets=3,
        max_failures=3,
        max_proposals=2,
        max_events=4,
        max_queue_size=3,
    )
    for idx in range(8):
        telemetry.record_failure(
            module_name="mod",
            symbol_name=f"fn_{idx}",
            exception_type="ValueError",
            message=f"boom {idx}",
            code_hash=f"hash_{idx}",
        )
    for idx in range(5):
        telemetry.record_proposal(
            proposal_id=f"prop-{idx}",
            module_name="mod",
            symbol_name="fn_0",
            editable_symbols=("fn_0",),
            target_file=tmp_path / "mod.py",
            operation="repair",
            status="preview",
            approval_state="preview_only",
            retry_safe=True,
        )
    telemetry.flush(timeout=2.0)
    snap = telemetry.snapshot()
    assert len(telemetry._failures) <= 3
    assert len(telemetry._targets) <= 3
    assert len(snap["proposals"]) == 2
    assert [p["proposal_id"] for p in snap["proposals"]] == ["prop-3", "prop-4"]
    assert len(telemetry._events) == 4


def test_healed_results_are_logged_and_marked_degraded_never_hidden(target_app, caplog):
    module, path, root = target_app
    rt = SelfHealRuntime(
        SelfHealConfig(root, run_tests=False, auto_apply=True),
        provider=DeterministicProvider(FIXED_SRC),
    )
    with caplog.at_level(logging.WARNING, logger="selfheal"):
        result_value = rt.call(module_name=module.__name__, symbol_name="compute", args=(0,), retry_safe=True)

    assert result_value == 0
    assert rt.last_result is not None
    assert rt.last_result.healed is True
    assert rt.last_result.degraded is True
    assert rt.degraded is True
    assert rt.is_degraded(module.__name__, "compute") is True
    assert any("DEGRADED" in rec.message for rec in caplog.records)

    # Subsequent calls on the patched function also increment healed_calls.
    assert rt.invoke(module_name=module.__name__, symbol_name="compute", args=(0,)) == 0
    rt.telemetry.flush(timeout=2.0)

    snap = rt.telemetry.snapshot()
    assert snap["overall_status"] == "degraded"
    assert snap["degraded"] is True
    assert len(snap["degraded_targets"]) == 1
    deg = snap["degraded_targets"][0]
    assert deg["proposal_id"] == rt.last_result.proposal_id
    assert deg["healed_calls"] >= 2
    assert deg["before_code_hash"] != deg["after_code_hash"]
    assert deg["snapshot_file"]

    telemetry_kinds = [
        json.loads(line)["kind"]
        for line in (root / ".selfheal/telemetry.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert "patch_applied_degraded" in telemetry_kinds
    assert "healed_call_degraded" in telemetry_kinds
    rt.telemetry.close()


def test_logs_future_approval_and_rollback_metadata_without_exposing_remote_actions(target_app):
    module, path, root = target_app
    rt = SelfHealRuntime(
        SelfHealConfig(root, run_tests=False, auto_apply=False),
        provider=DeterministicProvider(FIXED_SRC),
    )
    with pytest.raises(ZeroDivisionError):
        rt.call(module_name=module.__name__, symbol_name="compute", args=(0,), retry_safe=True)
    rt.telemetry.flush(timeout=2.0)

    snap = rt.telemetry.snapshot()
    assert len(snap["proposals"]) == 1
    prop = snap["proposals"][0]
    assert prop["approval_state"] == "pending_review"
    assert prop["degraded"] is False
    assert prop["verification"]["verified"] is True
    assert prop["before_code_hashes"]["compute"]
    assert prop["after_code_hashes"]["compute"]
    assert prop["before_code_hashes"]["compute"] != prop["after_code_hashes"]["compute"]
    assert prop["original_source_sha256"] != prop["candidate_source_sha256"]
    assert "+    return 0 if x == 0 else 100 / x" in prop["diff"]

    # Confirm no approval or rollback endpoint exists yet on the control server.
    target = LiveTarget(
        "compute", module.__name__, "compute",
        lambda m: HealthReport((HealthCheckResult("zero", m.compute(0) == 0),)),
        retry_safe=True,
    )
    from urllib.error import HTTPError
    from urllib.request import ProxyHandler, Request, build_opener

    with LiveControlServer(rt, (target,), port=0, session_file=root / "session.json") as server:
        session = json.loads(server.session_file.read_text(encoding="utf-8"))
        headers = {"Authorization": "Bearer " + session["token"], "Content-Type": "application/json"}
        for forbidden_path in ("/approve", "/reject", "/rollback"):
            req = Request(session["url"] + forbidden_path, data=b"{}", headers=headers)
            with pytest.raises(HTTPError) as exc:
                build_opener(ProxyHandler({})).open(req, timeout=3)
            assert exc.value.code == 404
            exc.value.close()


def test_sensitive_data_and_private_call_args_are_redacted_by_default(target_app, monkeypatch):
    module, path, root = target_app
    secret_dash_key = "shk_super_secret_dashboard_token_999"
    monkeypatch.setenv("CUSTOM_DB_PASSWORD", "my_ultra_secret_db_pw_123")
    cfg = DashboardConfig(
        url="http://127.0.0.1:9/ingest",
        api_key=secret_dash_key,
        allow_insecure_local=True,
        timeout_seconds=0.2,
    )
    rt = SelfHealRuntime(
        SelfHealConfig(root, run_tests=False, auto_apply=False),
        provider=DeterministicProvider(FIXED_SRC),
        dashboard_config=cfg,
    )
    private_customer_arg = "customer-ssn-999-00-1111"
    try:
        raise RuntimeError(
            f"Auth failed with {secret_dash_key} and sk-proj1234567890abcdef and my_ultra_secret_db_pw_123"
        )
    except RuntimeError as exc:
        rt.telemetry.record_failure(
            module_name=module.__name__,
            symbol_name="compute",
            exc=exc,
            target_file=path,
        )
    with pytest.raises(TypeError):
        rt.call(module_name=module.__name__, symbol_name="compute", args=(private_customer_arg,), retry_safe=False)

    rt.telemetry.flush(timeout=2.0)
    serialized = json.dumps(rt.telemetry.snapshot())
    disk_text = (root / ".selfheal/telemetry.jsonl").read_text(encoding="utf-8")
    for text in (serialized, disk_text):
        assert secret_dash_key not in text
        assert "sk-proj1234567890abcdef" not in text
        assert "my_ultra_secret_db_pw_123" not in text
        assert private_customer_arg not in text
    assert "[REDACTED]" in disk_text
    rt.telemetry.close()


def test_unreachable_or_slow_dashboard_never_blocks_or_crashes_host_app(target_app):
    module, _, root = target_app

    class SlowFailHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            time.sleep(0.4)
            self.send_response(503)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), SlowFailHandler)
    from threading import Thread
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        cfg = DashboardConfig(
            url=f"http://127.0.0.1:{server.server_address[1]}/v1/telemetry",
            api_key="shk_valid_local_test_key_12345",
            timeout_seconds=0.5,
            allow_insecure_local=True,
        )
        rt = SelfHealRuntime(
            SelfHealConfig(root, run_tests=False),
            provider=DeterministicProvider(FIXED_SRC),
            dashboard_config=cfg,
        )
        started = time.monotonic()
        for _ in range(10):
            assert rt.invoke(module_name=module.__name__, symbol_name="compute", args=(5,)) == 20
            rt.telemetry.record_health(
                module.__name__, "compute", HealthReport((HealthCheckResult("ok", True),))
            )
        elapsed = time.monotonic() - started
        # Even though the HTTP server sleeps 400ms and returns 503, host calls finish immediately.
        assert elapsed < 0.25
        rt.telemetry.flush(timeout=5.0)
        assert rt.telemetry.snapshot()["stats"]["ship_failures"] >= 1
        rt.telemetry.close()
    finally:
        server.shutdown()
        server.server_close()


def test_outbound_dashboard_ingest_delivers_authenticated_events_and_cli_reads_telemetry(target_app, capsys):
    module, path, root = target_app
    received = []
    auth_headers = []

    class IngestHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            auth_headers.append(self.headers.get("Authorization"))
            received.append(json.loads(self.rfile.read(length)))
            self.send_response(202)
            self.end_headers()

    ingest = ThreadingHTTPServer(("127.0.0.1", 0), IngestHandler)
    from threading import Thread
    Thread(target=ingest.serve_forever, daemon=True).start()
    try:
        key = "shk_live_project_token_abcdef12345"
        cfg = DashboardConfig(
            url=f"http://127.0.0.1:{ingest.server_address[1]}/v1/ingest",
            api_key=key,
            app_name="billing-service",
            allow_insecure_local=True,
        )
        rt = SelfHealRuntime(
            SelfHealConfig(root, run_tests=False, auto_apply=True),
            provider=DeterministicProvider(FIXED_SRC),
            dashboard_config=cfg,
        )
        assert rt.call(module_name=module.__name__, symbol_name="compute", args=(0,), retry_safe=True) == 0
        assert rt.telemetry.flush(timeout=3.0)
        assert auth_headers and all(h == f"Bearer {key}" for h in auth_headers)
        kinds = [ev["kind"] for batch in received for ev in batch["events"]]
        assert "failure_detected" in kinds
        assert "patch_applied_degraded" in kinds

        target = LiveTarget(
            "compute", module.__name__, "compute",
            lambda m: HealthReport((HealthCheckResult("zero", m.compute(0) == 0),)),
            retry_safe=True,
        )
        session_path = root / "live.json"
        with LiveControlServer(rt, (target,), port=0, session_file=session_path):
            assert main(["telemetry", "--session", str(session_path), "--json"]) == 0
            cli_payload = json.loads(capsys.readouterr().out)
            assert cli_payload["app_name"] == "billing-service"
            assert cli_payload["overall_status"] == "degraded"
            assert cli_payload["degraded"] is True
        rt.telemetry.close()
    finally:
        ingest.shutdown()
        ingest.server_close()


def test_check_config_validates_dashboard_env_without_leaking_key(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    secret = "shk_top_secret_value_never_echo"
    monkeypatch.setattr(
        "os.environ",
        {
            "SELFHEAL_USE_GROQ": "true",
            "GROQ_API_KEY": "real-looking-groq-key",
            "GROQ_MODEL": "llama-model",
            "SELFHEAL_DASHBOARD_URL": "http://insecure.example.com/ingest",
            "SELFHEAL_DASHBOARD_KEY": secret,
        },
    )
    assert main(["check-config"]) == 2
    err_out = capsys.readouterr().out
    assert "HTTPS" in err_out
    assert secret not in err_out

    monkeypatch.setattr(
        "os.environ",
        {
            "SELFHEAL_USE_GROQ": "true",
            "GROQ_API_KEY": "real-looking-groq-key",
            "GROQ_MODEL": "llama-model",
            "SELFHEAL_DASHBOARD_URL": "https://dashboard.selfheal.example/v1/ingest",
            "SELFHEAL_DASHBOARD_KEY": secret,
            "SELFHEAL_APP_NAME": "orders-api",
        },
    )
    assert main(["check-config"]) == 0
    ok_out = capsys.readouterr().out
    assert "Dashboard telemetry: enabled" in ok_out
    assert "orders-api" in ok_out
    assert secret not in ok_out
