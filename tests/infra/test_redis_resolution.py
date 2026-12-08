"""Redis name resolution by a killable child process (ORQ-47 T10, AC15(a)).

The tests run on uvloop, the production loop, and replace the child's lookup program with fixed test
programs; no network or DNS server is involved. Linux only: the process checks read /proc.
"""

import asyncio
import gc
import os
import pathlib
import signal
import subprocess
import sys
import textwrap
import threading
import time
import tracemalloc
from pathlib import Path

import pytest
import uvloop

from app.infra import redis_resolution as rr

HOST = "redis.example"


def _is_running(pid: int) -> bool:
    """A single read: the process may vanish at any moment, and a zombie is not running."""
    try:
        stat = pathlib.Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def program(body: str) -> str:
    return "import sys, time\n" + body


@pytest.fixture(autouse=True)
def _fresh(monkeypatch, tmp_path):
    monkeypatch.setattr(rr, "LOOKUP_DEADLINE_S", 1.0)
    _others.clear()
    _others.update(children())
    yield
    deadline = time.monotonic() + 5
    while rr._inflight and time.monotonic() < deadline:
        time.sleep(0.05)
    assert rr._inflight == {}


def run(coro):
    return uvloop.run(coro)


def settle() -> None:
    """Wait for the lookup to be collected; callers are released at the deadline, before that."""
    end = time.monotonic() + 3
    while rr._inflight and time.monotonic() < end:
        time.sleep(0.02)


_others: set[str] = set()  # child processes of the test process that these tests did not start


def children() -> list[str]:
    found = []
    for task in os.listdir("/proc/self/task"):
        with open(f"/proc/self/task/{task}/children") as handle:
            found += handle.read().split()
    return [pid for pid in found if pid not in _others]


def test_hundred_concurrent_callers_across_loops_share_one_lookup(monkeypatch, tmp_path):
    log = tmp_path / "starts"
    monkeypatch.setattr(rr, "_LOOKUP_BODY", program(
        f"open({str(log)!r}, 'a').write('x'); time.sleep(0.5); print('10.0.0.7')\n"))
    results = []

    def loop():
        async def many():
            return await asyncio.gather(*(rr._resolve(HOST, 6379) for _ in range(25)))
        results.extend(run(many()))

    threads = [threading.Thread(target=loop) for _ in range(4)]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert results == [["10.0.0.7"]] * 100
    assert log.read_text() == "x"  # one lookup, one child, for all 100 callers on 4 loops


def test_never_answering_lookup_fails_all_callers_within_the_deadline_and_leaves_nothing(monkeypatch):
    monkeypatch.setattr(rr, "_LOOKUP_BODY", program("time.sleep(60)\n"))

    async def many():
        started = time.monotonic()
        outcomes = await asyncio.gather(*(rr._resolve(HOST, 6379) for _ in range(200)), return_exceptions=True)
        return time.monotonic() - started, outcomes

    elapsed, outcomes = run(many())
    assert all(isinstance(o, OSError) for o in outcomes)
    assert elapsed < 1.0 + 0.5
    settle()
    assert children() == []  # killed and collected, no zombie
    assert not [t for t in threading.enumerate() if t.name == "redis-dns"]


def test_recovery_after_the_blocked_lookup_ends_needs_no_restart(monkeypatch, tmp_path):
    flag = tmp_path / "up"
    monkeypatch.setattr(rr, "_LOOKUP_BODY", program(
        f"import os\nif not os.path.exists({str(flag)!r}):\n    time.sleep(60)\nprint('10.0.0.8')\n"))

    async def attempt():
        try:
            return await rr._resolve(HOST, 6379)
        except OSError as exc:
            return str(exc)

    async def scenario():
        blocked = asyncio.ensure_future(attempt())  # lookup 1, blocked
        await asyncio.sleep(0.3)
        flag.write_text("")  # the resolver answers now, but lookup 1 is still blocked
        recovered_at = time.monotonic()
        joined = await attempt()  # joins lookup 1 and fails with it, within its deadline
        waited = time.monotonic() - recovered_at
        await blocked
        deadline = time.monotonic()
        while rr._inflight and time.monotonic() < deadline + 3:
            await asyncio.sleep(0.01)  # until lookup 1 is collected
        after = await attempt()  # the first lookup started after it ended
        return joined, waited, after, time.monotonic() - recovered_at

    joined, waited, after, total = run(scenario())
    assert joined == "name lookup timed out" and waited <= 1.0 - 0.3 + 0.3
    assert after == ["10.0.0.8"]
    assert total < 1.0 + 1.0  # recovery: the deadline of the blocked lookup plus collection, no restart


def test_a_lookup_in_progress_can_hand_out_the_previous_address_for_at_most_the_deadline(monkeypatch, tmp_path):
    answer = tmp_path / "answer"; answer.write_text("10.0.0.1")
    monkeypatch.setattr(rr, "_LOOKUP_BODY", program(
        f"a = open({str(answer)!r}).read()\ntime.sleep(0.6)\nprint(a)\n"))

    async def scenario():
        first = asyncio.ensure_future(rr._resolve(HOST, 6379))
        await asyncio.sleep(0.2)
        answer.write_text("10.0.0.2")  # DNS changes while the lookup runs
        joiner = await rr._resolve(HOST, 6379)  # joins it: the previous address
        await first
        after = await rr._resolve(HOST, 6379)  # a lookup that began after the change
        return joiner, after

    joiner, after = run(scenario())
    assert joiner == ["10.0.0.1"] and after == ["10.0.0.2"]


def test_callers_that_give_up_leave_no_waiters_and_memory_stays_flat(monkeypatch):
    monkeypatch.setattr(rr, "LOOKUP_DEADLINE_S", 2.0)
    monkeypatch.setattr(rr, "_LOOKUP_BODY", program("time.sleep(60)\n"))

    async def give_up():
        try:
            await asyncio.wait_for(rr._resolve(HOST, 6379), 0.001)
        except (TimeoutError, OSError):
            pass

    async def waves(count):
        for _ in range(count):
            await asyncio.gather(*(give_up() for _ in range(200)))

    async def main():
        await waves(20); gc.collect(); tracemalloc.start(); base = tracemalloc.get_traced_memory()[0]
        await waves(60); gc.collect(); grown = tracemalloc.get_traced_memory()[0] - base
        tracemalloc.stop()
        return grown, len(rr._inflight[HOST, 6379].waiters), sum(t.name == "redis-dns" for t in threading.enumerate())

    grown, waiters, threads = run(main())
    assert waiters == 0 and threads == 1 and len(children()) == 1  # 16000 abandoned callers, one lookup
    assert grown < 256 * 1024


def test_scoped_ipv6_is_skipped_and_plain_addresses_are_used():
    async def one(host):
        try:
            return await rr._resolve(host, 6379)
        except OSError as exc:
            return str(exc)

    assert run(one("fe80::1%lo")) == "no usable address"
    assert run(one("127.0.0.1")) == ["127.0.0.1"]
    assert run(one("::1")) == ["::1"]


def test_many_sequential_lookups_leave_no_thread_or_child():
    async def many():
        for _ in range(100):
            assert await rr._resolve("127.0.0.1", 6379) == ["127.0.0.1"]

    run(many())
    assert children() == []
    assert not [t for t in threading.enumerate() if t.name == "redis-dns"]


def test_deadline_counts_from_registration_whatever_start_and_collection_take(monkeypatch):
    real = subprocess.Popen

    class Slow(real):
        def __init__(self, *a, **k):
            time.sleep(0.8)  # delayed start of the child
            super().__init__(*a, **k)

        def kill(self):
            time.sleep(0.6)  # delayed collection
            super().kill()

    monkeypatch.setattr(rr.subprocess, "Popen", Slow)
    monkeypatch.setattr(rr, "_LOOKUP_BODY", program("time.sleep(60)\n"))

    async def scenario():
        t = time.monotonic()
        first = await asyncio.gather(rr._resolve(HOST, 6379), return_exceptions=True)
        waited = time.monotonic() - t
        late = await asyncio.gather(rr._resolve(HOST, 6379), return_exceptions=True)  # during collection
        return first, waited, late, time.monotonic() - t

    first, waited, late, total = run(scenario())
    assert isinstance(first[0], OSError) and waited < 1.0 + 0.3  # the caller's timeout is the deadline
    assert isinstance(late[0], OSError) and total < 1.0 + 0.4  # joined an expired lookup: fails at once
    settle()
    assert children() == []


def test_an_address_found_after_the_deadline_is_never_delivered(monkeypatch):
    real = subprocess.Popen

    class Slow(real):
        def __init__(self, *a, **k):
            time.sleep(1.2)  # the child starts after the deadline
            super().__init__(*a, **k)

    monkeypatch.setattr(rr.subprocess, "Popen", Slow)
    monkeypatch.setattr(rr, "_LOOKUP_BODY", program("print('10.0.0.9')\n"))

    async def one():
        try:
            return await rr._resolve(HOST, 6379)
        except OSError as exc:
            return str(exc)

    assert run(one()) == "name lookup timed out"


def test_child_dies_with_an_abruptly_killed_parent_and_nothing_accumulates(tmp_path):
    helper = tmp_path / "helper.py"
    helper.write_text(textwrap.dedent(f"""
        import asyncio, sys
        sys.path.insert(0, {str(Path(__file__).parents[2])!r})
        from app.infra import redis_resolution as rr
        rr._LOOKUP_BODY = (
            "import time\\nopen({str(tmp_path)!r} + '/child' + str(os.getpid()), 'w')\\ntime.sleep(60)\\n"
        )
        rr.LOOKUP_DEADLINE_S = 30.0
        async def main():
            try:
                await rr._resolve('redis.example', 6379)
            except OSError:
                pass
        asyncio.run(main())
    """))
    survivors = []
    for round_ in range(5):
        parent = subprocess.Popen([sys.executable, str(helper)])
        deadline = time.monotonic() + 10
        while not list(tmp_path.glob("child*")) and time.monotonic() < deadline:
            time.sleep(0.05)
        files = list(tmp_path.glob("child*"))
        assert len(files) == 1, "the child did not start"
        pid = int(files[0].name[5:])
        files[0].unlink()
        parent.send_signal(signal.SIGKILL)
        parent.wait()
        gone = time.monotonic() + 3
        while time.monotonic() < gone and _is_running(pid):
            time.sleep(0.05)
        survivors.append(_is_running(pid))
    assert survivors == [False] * 5  # killed by the kernel at once, far inside the 31 s alarm


@pytest.mark.parametrize("error", [FileNotFoundError, ProcessLookupError])
def test_a_process_that_disappears_while_observed_is_not_running(monkeypatch, error):
    def vanished(self, *args, **kwargs):
        raise error

    monkeypatch.setattr(pathlib.Path, "read_text", vanished)

    assert _is_running(os.getpid()) is False


def test_a_busy_loop_never_hands_out_an_address_after_the_deadline(monkeypatch):
    # The overdue timer may run after the result on a busy loop: take the timer out, the check must hold alone.
    monkeypatch.setattr(rr.asyncio, "wait_for", lambda future, timeout: future)
    monkeypatch.setattr(rr, "_LOOKUP_BODY", program("print('10.0.0.9')\n"))

    async def scenario():
        caller = asyncio.ensure_future(rr._resolve(HOST, 6379))
        await asyncio.sleep(0)  # registered
        time.sleep(1.5)  # the loop is busy past the deadline (1 s) while the child answers
        try:
            return await caller
        except OSError as exc:
            return str(exc)

    assert run(scenario()) == "name lookup timed out"


def test_a_pending_lookup_that_completes_after_recovery_serves_its_joiners(monkeypatch):
    monkeypatch.setattr(rr, "_LOOKUP_BODY", program("time.sleep(0.5)\nprint('10.0.0.8')\n"))

    async def scenario():
        first = asyncio.ensure_future(rr._resolve(HOST, 6379))
        await asyncio.sleep(0.2)  # the resolver recovered meanwhile; this one is slow, not stuck
        return await asyncio.gather(first, rr._resolve(HOST, 6379), rr._resolve(HOST, 6379))

    assert run(scenario()) == [["10.0.0.8"]] * 3


def test_a_refused_parent_death_registration_fails_the_lookup(monkeypatch):
    monkeypatch.setattr(rr, "_CHILD_SETUP", rr._CHILD_SETUP.replace("prctl(1, 9)", "prctl(0x7fffffff, 9)"))
    monkeypatch.setattr(rr, "_LOOKUP_BODY", program("print('10.0.0.9')\n"))

    async def one():
        try:
            return await rr._resolve(HOST, 6379)
        except OSError as exc:
            return str(exc)

    assert run(one()) == "name lookup failed"


def test_between_the_deadline_and_collection_callers_fail_at_once_then_the_new_address_is_used(monkeypatch, tmp_path):
    answer = tmp_path / "answer"; answer.write_text("stuck")
    real = subprocess.Popen

    class Slow(real):
        def kill(self):
            time.sleep(0.8)  # collection takes longer than the deadline's end
            super().kill()

    monkeypatch.setattr(rr.subprocess, "Popen", Slow)
    monkeypatch.setattr(rr, "_LOOKUP_BODY", program(
        f"a = open({str(answer)!r}).read()\nif a == 'stuck':\n    time.sleep(60)\nprint(a)\n"))

    async def attempt():
        try:
            return await rr._resolve(HOST, 6379)
        except OSError as exc:
            return str(exc)

    async def scenario():
        first = asyncio.ensure_future(attempt())
        await first  # at the deadline; the child is being killed and collected
        answer.write_text("10.0.0.3")  # DNS now answers a new address
        started = time.monotonic()
        during = await attempt()  # expired, not yet collected: fails at once, no second child
        quick = time.monotonic() - started
        while rr._inflight:
            await asyncio.sleep(0.01)
        return during, quick, await attempt()

    during, quick, after = run(scenario())
    assert during == "name lookup timed out" and quick < 0.1
    assert after == ["10.0.0.3"]
