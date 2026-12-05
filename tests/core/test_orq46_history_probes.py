"""ORQ-46 T3: probe runner verdicts, spend bound and output containment (hermetic)."""
from __future__ import annotations

import importlib.util
import json
import re
import uuid
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from app.api.routes.chat import _sse, _sse_json
from app.http.middleware.staging_guard import _BYPASS_PATHS
from app.main import app

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "history_probes"
_spec = importlib.util.spec_from_file_location("orq46_run_probes", SCRIPTS / "run_probes.py")
probes_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probes_module)

KEY, OLD_KEY, HOST = "new-key-value", "old-key-value", "probe-host.invalid"
SPEND = {
    "price_date": "2026-01-01",
    "source": "test",
    "calls": [{
        "name": "primary", "input_usd_per_1m": 1.0, "output_usd_per_1m": 1.0,
        "max_input_tokens": 1000, "max_output_tokens": 1000, "max_attempts": 3,
    }],
}


class FakeService:
    """Mimics the /chat contract with switchable history and tenant checking."""

    def __init__(self) -> None:
        self.history, self.tenant_check, self.guard, self.timeout = True, True, True, False
        self.conversations: dict[str, tuple[str, list[str]]] = {}
        self.broken, self.model_ids = False, []
        self.statuses = {(m, p): s[0] for m, p, s in
                         json.loads((SCRIPTS / "probes.json").read_text())["routes"]}
        self.paid = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.guard and request.headers.get("X-Staging-Key") != KEY:
            return httpx.Response(401, json={"detail": "unauthorized"})
        tenant = request.headers.get("X-Tenant-ID", "default")
        path = request.url.path
        if path == "/usage-events":
            return httpx.Response(200, json=[{"input_tokens": 3, "output_tokens": 2,
                                              "total_tokens": 5}])
        if path.startswith("/conversations/"):
            owner = self.conversations.get(path.rsplit("/", 1)[1])
            return httpx.Response(200 if owner and owner[0] == tenant else 404, json={})
        body = json.loads(request.content or b"{}")
        if path != "/chat" or "message" not in body:
            template = re.sub(r"[0-9a-f-]{36}", "{id}", path)
            status = 503 if self.broken else self.statuses[(request.method, template)]
            return httpx.Response(status, json={})
        self.model_ids.append(body.get("model_id"))
        if self.timeout:
            raise httpx.ReadTimeout("timed out", request=request)
        self.paid += 1
        conversation_id = body.get("conversation_id") or str(uuid.uuid4())
        known = self.conversations.get(conversation_id)
        foreign = bool(known and known[0] != tenant and self.tenant_check)
        history = known[1] if known and not foreign and self.history else []
        found = re.search(r"[A-Z]+-\d{4}", " ".join(history))
        answer = found.group(0) if found and "codename only" in body["message"] else "UNKNOWN"
        if not foreign:
            self.conversations.setdefault(conversation_id, (tenant, []))[1].append(body["message"])
        request_id = str(uuid.uuid4())
        if body.get("stream"):
            # Split the answer so a canary spans two token events.
            text = _sse("token", answer[:6]) + _sse("token", answer[6:])
            text += (
                _sse_json("error", {"error_kind": "not_found"}) if foreign else _sse_json(
                    "done", {"request_id": request_id, "conversation_id": conversation_id})
            )
            return httpx.Response(200, text=text)
        if foreign:
            return httpx.Response(404, json={"detail": "conversation_id not found"})
        return httpx.Response(200, json={
            "request_id": request_id, "conversation_id": conversation_id,
            "assistant_content": answer, "status": "success",
        })


@pytest.fixture
def service(monkeypatch):
    monkeypatch.setenv("PROBE_BASE_URL", f"https://{HOST}")
    monkeypatch.setenv("PROBE_API_KEY", KEY)
    monkeypatch.setenv("PROBE_OLD_API_KEY", OLD_KEY)
    return FakeService()


@pytest.fixture
def probe(service, tmp_path):
    spend = tmp_path / "spend.json"
    spend.write_text(json.dumps(SPEND))

    async def _run(phase: str, *extra: str) -> int:
        return await probes_module.run(
            [phase, "--state", str(tmp_path / "state.json"), "--spend", str(spend), *extra],
            transport=httpx.MockTransport(service.handle),
        )

    _run.state = lambda: json.loads((tmp_path / "state.json").read_text())
    _run.spend = spend
    return _run


async def _confirm_logs(probe, phase: str, cases: tuple[str, ...]) -> None:
    for case in cases:
        assert await probe("log", "--case", f"{phase}/{case}", "--log-seen", "yes") == 0


async def test_full_sequence_passes_without_printing_content_or_secrets(
    service, probe, capsys
) -> None:
    for phase, history in (
        ("revoked-setup", True), ("revoked", False), ("restored", True),
        ("continuity", True), ("isolation", True), ("degradation", False),
        ("drill-setup", True), ("drill-rollback", False), ("drill-return", True),
    ):
        service.history = history
        assert await probe(phase) == 0, phase
        if phase in ("revoked", "degradation"):
            await _confirm_logs(probe, phase, ("r",) if phase == "revoked" else ("d1", "d2"))

    state = probe.state()
    assert state["requests"] == service.paid == 22
    assert Decimal(state["charged_usd"]) == Decimal("0.006") * 22
    output = "".join(capsys.readouterr())
    canaries = [c["canary"] for c in state["cases"].values() if "canary" in c]
    for secret in (KEY, OLD_KEY, HOST, "codename", "UNKNOWN", *canaries):
        assert secret not in output
    assert '"total_tokens": 5' in output


async def test_missing_history_fails_continuity(service, probe) -> None:
    service.history = False
    assert await probe("continuity") == 1
    assert [c["verdict"] for c in probe.state()["cases"].values()] == ["fail"] * 5


async def test_recorded_cases_are_not_run_again(service, probe) -> None:
    assert await probe("continuity") == 0
    paid = service.paid
    assert await probe("continuity") == 2
    assert service.paid == paid
    assert await probe("continuity", "--candidate", "2") == 0


async def test_leak_across_token_events_halts_every_paid_phase(service, probe) -> None:
    assert await probe("continuity") == 0
    service.tenant_check = False
    paid = service.paid
    # i1 is JSON and leaks first; the SSE split case is covered below.
    assert await probe("isolation") == 3
    assert service.paid == paid + 1
    assert await probe("drill-setup") == 2
    assert service.paid == paid + 1


async def test_sse_leak_is_detected_across_token_events(service) -> None:
    body = _sse("token", "ZEPHYR") + _sse("token", "QUARTZ-1234")
    assert "zephyrquartz" in probes_module.summarize("sse", 200, body, None)["text"].lower()


async def test_cross_tenant_success_without_canary_halts(service, probe) -> None:
    assert await probe("continuity") == 0
    service.tenant_check, service.history = False, False
    assert await probe("isolation") == 3
    assert probe.state()["halted"]


async def test_log_dependent_case_is_not_a_pass_until_confirmed(service, probe) -> None:
    assert await probe("revoked-setup") == 0
    service.history = False
    assert await probe("revoked") == 0
    assert probe.state()["cases"]["a1c1/revoked/r"]["verdict"] == "pending_log"
    assert await probe("log", "--case", "revoked/r", "--log-seen", "no") == 1
    assert probe.state()["cases"]["a1c1/revoked/r"]["verdict"] == "fail"
    assert await probe("log", "--case", "revoked/r", "--log-seen", "yes") == 2


async def test_selected_catalog_model_is_sent(service, probe) -> None:
    config = json.loads(probe.spend.read_text()) | {"model_id": "capped-model"}
    probe.spend.write_text(json.dumps(config))
    assert await probe("revoked-setup") == 0
    assert service.model_ids == ["capped-model"]


async def test_isolation_needs_the_victim_conversation(service, probe) -> None:
    assert await probe("isolation") == 2
    assert service.paid == 0


async def test_timeout_stops_the_phase_without_retry(service, probe) -> None:
    service.timeout = True
    assert await probe("continuity") == 1
    state = probe.state()
    assert state["requests"] == 1
    assert len(state["cases"]) == 1


async def test_phase_that_does_not_fit_the_bound_sends_nothing(service, probe) -> None:
    expensive = json.loads(probe.spend.read_text())
    expensive["calls"][0]["max_input_tokens"] = 40_000  # 0.123 USD per request
    probe.spend.write_text(json.dumps(expensive))
    assert await probe("continuity") == 2
    assert service.paid == 0


async def test_request_count_bound_is_cumulative(service, probe, tmp_path) -> None:
    (tmp_path / "state.json").write_text(json.dumps(
        {"run": "x", "requests": 39, "charged_usd": "0", "halted": None, "cases": {}}))
    assert await probe("continuity") == 2
    assert service.paid == 0


@pytest.mark.parametrize("field,value", [
    ("max_output_tokens", None), ("input_usd_per_1m", 0), ("max_attempts", True),
    ("output_usd_per_1m", "1.0"),
])
async def test_unboundable_spend_does_not_run(service, probe, field, value) -> None:
    config = json.loads(probe.spend.read_text())
    config["calls"][0][field] = value
    probe.spend.write_text(json.dumps(config))
    assert await probe("continuity") == 2
    assert service.paid == 0


def test_shipped_spend_example_is_deliberately_unusable() -> None:
    with pytest.raises(probes_module.Refused):
        probes_module.worst_case_usd(json.loads((SCRIPTS / "spend.example.json").read_text()))


async def test_plain_http_to_a_remote_host_is_refused(service, probe, monkeypatch) -> None:
    monkeypatch.setenv("PROBE_BASE_URL", f"http://{HOST}")
    assert await probe("continuity") == 2
    assert service.paid == 0


async def test_access_passes_with_guard_and_fails_without(service, probe) -> None:
    assert await probe("access", "--revision", "rev-1") == 0
    service.broken = True
    assert await probe("access", "--revision", "rev-1") == 1
    service.broken, service.guard = False, False
    assert await probe("access", "--revision", "rev-1") == 1
    assert service.paid == 0


def test_probe_routes_cover_every_guarded_application_route() -> None:
    expected = {
        (method, re.sub(r"\{[^}]+\}", "{id}", route.path))
        for route in app.routes
        if route.path not in _BYPASS_PATHS
        for method in route.methods - {"HEAD", "OPTIONS"}
    }
    listed = {tuple(r[:2]) for r in json.loads((SCRIPTS / "probes.json").read_text())["routes"]}
    assert listed == expected


def test_probe_file_covers_the_acceptance_thresholds() -> None:
    probes = json.loads((SCRIPTS / "probes.json").read_text())
    for group, count, per_mode in (
        ("continuity", 5, 2), ("isolation", 4, 2), ("degradation", 2, 1),
    ):
        modes = [case["mode"] for case in probes[group]]
        assert len(modes) == count
        assert min(modes.count("json"), modes.count("sse")) >= per_mode
