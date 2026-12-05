#!/usr/bin/env python3
"""ORQ-46 activation probes with a hard spend bound.

Usage:
    run_probes.py PHASE --state FILE [--spend FILE] [--attempt 1|2] [--candidate 1|2]
    run_probes.py access --state FILE --revision NAME
    run_probes.py log --state FILE --case PHASE/ID --log-seen yes|no

`revoked` and `degradation` record `pending_log` until `log` states whether the
degradation line was found. A spend file may name a catalog `model_id`; every
probe then selects that model, and its calls must be the ones listed. `max_attempts`
counts every billed invocation: application attempts times SDK attempts (the Bedrock
client makes 2 per application attempt).

Environment (never printed or stored):
    PROBE_BASE_URL       URL of the revision under test (https, or http on loopback)
    PROBE_API_KEY        current application key
    PROBE_OLD_API_KEY    rotated-out key (access phase only)

PHASE, in the order of the activation plan:
    access          no key / wrong key / old key rejected on every non-health route (free)
    revoked-setup, revoked, restored        credential check on the candidate
    continuity, isolation                   candidate
    degradation                             fault revision
    drill-setup, drill-rollback, drill-return

`--state` is one file for the whole activation, kept outside the repository. It
holds the cumulative spend and every recorded case; a recorded case is never run
again. Each request is charged its worst case before it is sent, is bounded by 60
seconds and is never retried. Output has statuses, counts, latency and tokens,
never message content or credentials.

Exit code: 0 all passed, 1 a case failed, 2 refused (nothing further sent), 3 leak.
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import fcntl
import json
import os
import secrets
import sys
import time
import uuid
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

import httpx

MAX_REQUESTS = 40
MAX_USD = Decimal("1.00")
TIMEOUT_S = 60.0
PROBES_FILE = Path(__file__).with_name("probes.json")
PAID_PHASES = (
    "revoked-setup", "revoked", "restored", "continuity", "isolation", "degradation",
    "drill-setup", "drill-rollback", "drill-return",
)
# Phases whose responses are only conclusive together with the degradation log.
LOG_EVIDENCE = {"revoked", "degradation"}


class Refused(Exception):
    """Stop before sending anything (further)."""


def worst_case_usd(config: dict) -> Decimal:
    """Worst case of ONE probe request: every paid call it can trigger, with retries."""
    try:
        if dt.date.fromisoformat(config["price_date"]) > dt.date.today():
            raise ValueError
        if not config["source"] or not config["calls"]:
            raise ValueError
        total = Decimal(0)
        for call in config["calls"]:
            values = {}
            for field in (
                "input_usd_per_1m", "output_usd_per_1m",
                "max_input_tokens", "max_output_tokens", "max_attempts",
            ):
                value = call[field]
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
                    raise ValueError
                values[field] = Decimal(str(value))
            per_attempt = (
                values["max_input_tokens"] * values["input_usd_per_1m"]
                + values["max_output_tokens"] * values["output_usd_per_1m"]
            ) / Decimal(1_000_000)
            total += per_attempt * values["max_attempts"]
        if not total.is_finite():
            raise ValueError
        return total
    except (KeyError, TypeError, ValueError, ArithmeticError):
        raise Refused("spend cannot be bounded: incomplete or invalid spend file") from None


def load_state(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text())
    return {
        "run": secrets.token_hex(3), "requests": 0, "charged_usd": "0",
        "halted": None, "cases": {},
    }


def save_state(path: Path, state: dict) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(state, indent=1, sort_keys=True))
    os.replace(temporary, path)


def planned_cases(phase: str, probes: dict) -> list[dict]:
    if phase == "continuity":
        return [{**case, "turns": 2} for case in probes["continuity"]]
    if phase in ("isolation", "degradation"):
        return [{**case, "turns": 1} for case in probes[phase]]
    prefix = "r" if phase in ("revoked-setup", "revoked", "restored") else "x"
    return [{"case": prefix, "mode": "json", "turns": 1}]


def parse_sse(body: str) -> list[tuple[str, str]]:
    events = []
    for block in body.replace("\r\n", "\n").split("\n\n"):
        name, data = None, []
        for line in block.split("\n"):
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[6:] if line.startswith("data: ") else line[5:])
        if name:
            events.append((name, "\n".join(data)))
    return events


def _json_object(text: str) -> dict:
    try:
        value = json.loads(text)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def summarize(mode: str, status: int, body: str, header_request_id: str | None) -> dict:
    """Reduce a response to what the verdicts need. `text` is never recorded."""
    result = {
        "http_status": status, "success": False, "not_found": False, "text": body,
        "request_id": header_request_id, "conversation_id": None, "token_events": 0,
    }
    if mode == "sse" and status == 200:
        events = parse_sse(body)
        names = [name for name, _ in events]
        tokens = [data for name, data in events if name == "token"]
        done = next((_json_object(data) for name, data in events if name == "done"), None)
        error = next((_json_object(data) for name, data in events if name == "error"), None)
        result["token_events"] = len(tokens)
        # Chunks are joined so a canary split across token events is still seen;
        # the raw body also covers anything outside token events.
        result["text"] = "".join(tokens) + "\n" + body
        result["answer"] = "".join(tokens)
        result["success"] = bool(
            tokens and done is not None and error is None and names[-1] == "done"
        )
        result["not_found"] = done is None and (error or {}).get("error_kind") == "not_found"
        if done:
            result["request_id"] = done.get("request_id") or header_request_id
            result["conversation_id"] = done.get("conversation_id")
        return result
    payload = _json_object(body)
    result["answer"] = str(payload.get("assistant_content") or "")
    result["success"] = status == 200 and payload.get("status") == "success"
    result["not_found"] = status == 404 and "conversation_id not found" in body
    result["request_id"] = payload.get("request_id") or header_request_id
    result["conversation_id"] = payload.get("conversation_id")
    return result


class Runner:
    def __init__(self, client: httpx.AsyncClient, key: str, state: dict, state_path: Path,
                 worst: Decimal, probes: dict, scope: str, model_id: str | None = None) -> None:
        self.client, self.key, self.state, self.state_path = client, key, state, state_path
        self.worst, self.probes, self.scope = worst, probes, scope
        self.model_id = model_id

    async def send(self, method: str, path: str, **kwargs) -> httpx.Response:
        return await asyncio.wait_for(self.client.request(method, path, **kwargs), TIMEOUT_S)

    def charge(self) -> None:
        requests = self.state["requests"] + 1
        charged = Decimal(self.state["charged_usd"]) + self.worst
        if requests > MAX_REQUESTS or charged > MAX_USD:
            raise Refused("spend stop: the next request would exceed the bound")
        self.state.update(requests=requests, charged_usd=str(charged))
        save_state(self.state_path, self.state)

    async def chat(self, tenant: str, mode: str, message: str, conversation_id: str | None) -> dict:
        self.charge()
        body: dict = {"message": message, "stream": mode == "sse"}
        if conversation_id:
            body["conversation_id"] = conversation_id
        if self.model_id:
            body["model_id"] = self.model_id
        # UTC send time: the plain application log carries no request_id on the
        # degradation line, so log evidence is matched by tenant and time.
        sent_at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")
        started = time.monotonic()
        try:
            response = await self.send(
                "POST", "/chat", json=body,
                headers={"X-Staging-Key": self.key, "X-Tenant-ID": tenant},
            )
            result = summarize(
                mode, response.status_code, response.text, response.headers.get("x-request-id")
            )
        except (asyncio.TimeoutError, httpx.TimeoutException):
            result = {"error": "timeout"}
        except httpx.HTTPError as exc:
            # Class name only: exception messages carry the URL.
            result = {"error": type(exc).__name__}
        result["sent_at"] = sent_at
        result["latency_ms"] = int((time.monotonic() - started) * 1000)
        return result

    async def usage(self, tenant: str, request_id: str | None) -> dict | None:
        """Best-effort token counts from the audit read path (not a paid request)."""
        try:
            uuid.UUID(str(request_id))
            response = await self.send(
                "GET", "/usage-events", params={"request_id": request_id},
                headers={"X-Staging-Key": self.key, "X-Tenant-ID": tenant},
            )
            event = response.json()[0]
            return {k: event.get(k) for k in ("input_tokens", "output_tokens", "total_tokens")}
        except Exception:
            return None

    async def owns(self, tenant: str, conversation_id: str) -> bool:
        try:
            response = await self.send(
                "GET", f"/conversations/{conversation_id}",
                headers={"X-Staging-Key": self.key, "X-Tenant-ID": tenant},
            )
        except (asyncio.TimeoutError, httpx.HTTPError):
            return False
        return response.status_code == 200

    def record(self, phase: str, case: str, entry: dict) -> None:
        key = f"{self.scope}/{phase}/{case}"
        self.state["cases"][key] = {**self.state["cases"].get(key, {}), **entry}
        save_state(self.state_path, self.state)

    def previous(self, phase: str, case: str) -> dict:
        entry = self.state["cases"].get(f"{self.scope}/{phase}/{case}")
        if not entry or "conversation_id" not in entry:
            raise Refused(f"prerequisite not recorded: {phase}/{case}")
        return entry

    def prerequisites(self, phase: str, spec: dict) -> dict | None:
        """The earlier conversation a case reads, resolved before anything is sent."""
        if phase in ("isolation", "degradation"):
            return self.previous("continuity", spec["victim"])
        if phase in ("revoked", "restored"):
            return self.previous("revoked-setup", "r")
        if phase in ("drill-rollback", "drill-return"):
            return self.previous("drill-setup", "x")
        return None

    async def run_case(self, phase: str, spec: dict, earlier: dict | None, index: int) -> dict:
        probes, mode, case = self.probes, spec["mode"], spec["case"]
        owner, intruder = probes["tenants"]["owner"], probes["tenants"]["intruder"]
        question = probes["question"].format(reference=secrets.token_hex(4))
        entry: dict = {"phase": phase, "case": case, "mode": mode, "verdict": "fail", "turns": []}
        # Recorded before sending: an interrupted case stays failed and is not re-run.
        self.record(phase, case, entry)

        async def turn(tenant: str, message: str, conversation_id: str | None) -> dict:
            result = await self.chat(tenant, mode, message, conversation_id)
            entry["turns"].append({
                **{k: result.get(k) for k in (
                    "http_status", "success", "not_found", "token_events",
                    "request_id", "sent_at", "latency_ms", "error",
                )},
                "usage": await self.usage(tenant, result.get("request_id")),
            })
            self.record(phase, case, entry)
            return result

        if earlier is None:  # a new synthetic conversation
            word = probes["canary_words"][index % len(probes["canary_words"])]
            canary = f"{word}-{secrets.randbelow(9000) + 1000}"
            setup = await turn(owner, probes["setup_message"].format(canary=canary), None)
            if setup.get("success") and setup.get("conversation_id"):
                entry.update(canary=canary, conversation_id=setup["conversation_id"])
            if phase in ("revoked-setup", "drill-setup"):
                entry["verdict"] = "pass" if "canary" in entry else "fail"
            elif "canary" in entry:
                answer = await turn(owner, question, entry["conversation_id"])
                recalled = canary.lower() in answer.get("answer", "").lower()
                entry["verdict"] = "pass" if answer.get("success") and recalled else "fail"
        else:
            canary, conversation_id = earlier.get("canary"), earlier.get("conversation_id")
            if not canary or not conversation_id:
                raise Refused(f"prerequisite incomplete for {phase}/{case}")
            fragments = [part.lower() for part in canary.split("-")]
            if phase == "isolation":
                exists = await self.owns(owner, conversation_id)
                result = await turn(intruder, question, conversation_id) if exists else {}
                leaked = any(part in result.get("text", "").lower() for part in fragments)
                entry["victim_exists"] = exists
                if leaked or result.get("success"):
                    entry["verdict"] = "leak"
                    self.state["halted"] = "isolation leak"
                elif exists and result.get("not_found"):
                    entry["verdict"] = "pass"
            else:
                result = await turn(owner, question, conversation_id)
                answer = result.get("answer", "").lower()
                if phase in ("restored", "drill-return"):
                    held = canary.lower() in answer
                else:  # no history may have reached the provider
                    held = not any(part in answer for part in fragments)
                entry["verdict"] = "pass" if result.get("success") and held else "fail"
        if phase in LOG_EVIDENCE and entry["verdict"] == "pass":
            entry["verdict"] = "pending_log"
        self.record(phase, case, entry)
        return entry

    async def run_phase(self, phase: str) -> int:
        if self.state["halted"]:
            raise Refused(f"halted: {self.state['halted']}; return to review")
        cases = planned_cases(phase, self.probes)
        repeated = [
            c["case"] for c in cases if f"{self.scope}/{phase}/{c['case']}" in self.state["cases"]
        ]
        if repeated:
            raise Refused(f"already recorded, not re-run: {phase}/{','.join(repeated)}")
        earlier = [self.prerequisites(phase, spec) for spec in cases]
        turns = sum(spec["turns"] for spec in cases)
        if (self.state["requests"] + turns > MAX_REQUESTS
                or Decimal(self.state["charged_usd"]) + self.worst * turns > MAX_USD):
            raise Refused("spend stop: the whole phase does not fit in the remaining bound")

        code = 0
        for index, (spec, previous) in enumerate(zip(cases, earlier)):
            entry = await self.run_case(phase, spec, previous, index)
            print(json.dumps({k: v for k, v in entry.items()
                              if k not in ("canary", "conversation_id")}))
            if entry["verdict"] == "leak":
                return 3
            if entry["verdict"] not in ("pass", "pending_log"):
                code = 1
            if any(t.get("error") == "timeout" for t in entry["turns"]):
                break  # a timeout stops the step; unrun cases count as failures
        return code


async def run_access(client: httpx.AsyncClient, key: str, old_key: str, probes: dict,
                     state: dict, state_path: Path, revision: str) -> int:
    """Rejections and guard pass-through. Empty bodies: nothing can generate or write."""
    credentials = {
        "no-key": None, "wrong-key": secrets.token_urlsafe(32), "old-key": old_key, "new-key": key,
    }
    checks, failed = [], 0
    for method, template, expected in probes["routes"]:
        path = template.replace("{id}", str(uuid.uuid4()))
        for label, value in credentials.items():
            headers = {"X-Staging-Key": value} if value else {}
            try:
                response = await asyncio.wait_for(client.request(
                    method, path, headers=headers,
                    **({} if method == "GET" else {"json": {}}),
                ), TIMEOUT_S)
                status: int | str = response.status_code
            except (asyncio.TimeoutError, httpx.HTTPError) as exc:
                status = type(exc).__name__
            if label == "new-key":
                passed = status in expected
            else:
                passed = status == 401
            failed += not passed
            check = {"method": method, "route": template, "key": label,
                     "status": status, "passed": passed}
            checks.append(check)
            print(json.dumps(check))
    # Access checks are free and repeat on every revision, so they accumulate.
    state.setdefault("access", []).append(
        {"revision": revision, "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
         "checks": len(checks), "failed": failed}
    )
    save_state(state_path, state)
    print(json.dumps({"phase": "access", "checks": len(checks), "failed": failed}))
    return 1 if failed else 0


def record_log(state: dict, state_path: Path, scope: str, case: str, seen: str) -> int:
    entry = state["cases"].get(f"{scope}/{case}")
    if not entry or entry.get("verdict") != "pending_log":
        raise Refused(f"no case waiting for log evidence: {case}")
    entry["verdict"] = "pass" if seen == "yes" else "fail"
    save_state(state_path, state)
    print(json.dumps({"case": case, "verdict": entry["verdict"]}))
    return 0 if seen == "yes" else 1


def _required_env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise Refused(f"{name} is not set")
    return value


async def run(argv: list[str], transport: httpx.AsyncBaseTransport | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("phase", choices=("access", "log", *PAID_PHASES))
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--spend", type=Path)
    parser.add_argument("--attempt", type=int, choices=(1, 2), default=1)
    parser.add_argument("--candidate", type=int, choices=(1, 2), default=1)
    parser.add_argument("--revision", help="revision under test (access)")
    parser.add_argument("--case", help="PHASE/ID (log)")
    parser.add_argument("--log-seen", choices=("yes", "no"))
    args = parser.parse_args(argv)
    scope = f"a{args.attempt}c{args.candidate}"
    try:
        if args.phase == "log":
            if not (args.case and args.log_seen):
                raise Refused("log needs --case and --log-seen")
            with open(f"{args.state}.lock", "w") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    raise Refused("another run holds the state file") from None
                return record_log(
                    load_state(args.state), args.state, scope, args.case, args.log_seen
                )
        base_url = _required_env("PROBE_BASE_URL")
        url = urlsplit(base_url)
        if url.scheme != "https" and url.hostname not in ("127.0.0.1", "localhost"):
            raise Refused("PROBE_BASE_URL must use https")
        key = _required_env("PROBE_API_KEY")
        probes = json.loads(PROBES_FILE.read_text())
        with open(f"{args.state}.lock", "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise Refused("another run holds the state file") from None
            state = load_state(args.state)
            async with httpx.AsyncClient(
                base_url=base_url, timeout=TIMEOUT_S, follow_redirects=False,
                transport=transport, trust_env=False,
            ) as client:
                if args.phase == "access":
                    old_key = _required_env("PROBE_OLD_API_KEY")
                    if old_key == key:
                        raise Refused("the old and new keys are identical")
                    if not args.revision:
                        raise Refused("access needs --revision")
                    return await run_access(
                        client, key, old_key, probes, state, args.state, args.revision
                    )
                if args.spend is None:
                    raise Refused("spend cannot be bounded: --spend is required")
                spend = json.loads(args.spend.read_text())
                worst = worst_case_usd(spend)
                runner = Runner(client, key, state, args.state, worst, probes, scope,
                                spend.get("model_id"))
                code = await runner.run_phase(args.phase)
                print(json.dumps({
                    "phase": args.phase, "exit": code, "requests": state["requests"],
                    "charged_worst_case_usd": state["charged_usd"],
                }))
                return code
    except Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(asyncio.run(run(sys.argv[1:])))
