#!/usr/bin/env python3
"""Read-only secret resolution and isolated Redis activation check (AC13)."""
from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path

_MODULE_STARTED_AT = time.monotonic()

# Never load a local .env during import.
_previous_env_file = os.environ.get('APP_SETTINGS_ENV_FILE')
os.environ['APP_SETTINGS_ENV_FILE'] = ''
from app.core.settings import Settings
from app.infra.agent.quotas import RESERVE_SCRIPT, SETTLE_SCRIPT
from app.infra.redis_resolution import create_redis_client
import redis
if _previous_env_file is None:
    os.environ.pop('APP_SETTINGS_ENV_FILE', None)
else:
    os.environ['APP_SETTINGS_ENV_FILE'] = _previous_env_file

PREFIX = 'orq47:check:'
TTL = 120
STEPS_S = 45
CLEANUP_S = 10
HARD_STOP_S = 59
REAP_S = .5
PHASE_FD_ENV = '_ORQ47_REDIS_CHECK_PHASE_FD'
PHASES = frozenset({'record', 'resolve', 'ping', 'expiry', 'reservation', 'settlement', 'cleanup'})


def binding(args):
    for project, name, version in (args.host_ref, args.password_ref):
        if not re.fullmatch(r'[1-9][0-9]*', project) or not re.fullmatch(r'[A-Za-z0-9_-]+', name) or not re.fullmatch(r'[1-9][0-9]*', version):
            raise ValueError('invalid secret reference')
    if not 1 <= args.port <= 65535 or not 0 <= args.db <= 2147483647:
        raise ValueError('invalid Redis setting')
    return {'host': dict(zip(('project', 'secret', 'version'), args.host_ref)),
            'password': dict(zip(('project', 'secret', 'version'), args.password_ref)),
            'port': args.port, 'db': args.db, 'ssl': True}


async def resolve(ref):
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        'gcloud', 'secrets', 'versions', 'access', ref['version'],
        '--secret=' + ref['secret'], '--project=' + ref['project'],
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        # The SDK's default secret formatter is private and has no terminator.
        env={**os.environ, 'CLOUDSDK_CORE_LOG_HTTP': 'false',
             'CLOUDSDK_CORE_DISABLE_FILE_LOGGING': 'true'},
    ))
    async def stop(process):
        with suppress(ProcessLookupError):
            process.kill()
        await process.communicate()

    try:
        process = await asyncio.shield(spawn)
    except asyncio.CancelledError:
        # Cancellation can arrive while the subprocess transport is being constructed.
        await stop(await spawn)
        raise
    try:
        output, _ = await process.communicate()
    except BaseException:
        await stop(process)
        raise
    if process.returncode != 0 or not output or len(output) > 65536:
        raise RuntimeError('secret resolution failed')
    return output.decode('utf-8')


def redis_url(host, password, port, db):
    # A URL delimiter in the host could change the configured port, DB or TLS options.
    if not re.fullmatch(r'(?:[a-zA-Z0-9_.-]+|\[[0-9a-fA-F:.]+\])', host):
        raise ValueError('invalid Redis host')
    return Settings(_env_file=None, redis_host=host, redis_password=password,
                    redis_port=port, redis_db=db, redis_ssl=True).redis_url


async def run(args, *, prefix=None, started_at=None, phase_fd=None):
    started_at = time.monotonic() if started_at is None else started_at
    data = {
        'verdict': 'BLOCK',
        'binding': binding(args),
        'prefix': prefix or PREFIX + str(uuid.uuid4()) + ':',
        'date': datetime.now(timezone.utc).isoformat(),
        'redis_version': redis.__version__,
        'steps': {},
        'failed_step': None,
        'unexpired_keys': [],
    }
    record = Path(args.record)

    def report_phase(name):
        if phase_fd is not None:
            os.write(phase_fd, name.encode('ascii') + b'\n')

    def write_record(out):
        json.dump(data, out, sort_keys=True)
        out.write('\n')

    # An interrupted update must leave the original prefix available to the operator.
    def save_result():
        fd, temporary = tempfile.mkstemp(prefix='.orq47-record-', dir=record.parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as out:
                write_record(out)
            os.replace(temporary, record)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary)

    report_phase('record')
    fd = os.open(record, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as out:
        write_record(out)
        out.flush()
        os.fsync(out.fileno())
    print(f"prefix={data['prefix']} record={record}", file=sys.stderr, flush=True)

    expiry_key, counter, disabled = keys = tuple(
        data['prefix'] + suffix for suffix in ('expiry', 'counter', 'disabled')
    )
    client = None
    step = 'resolve'
    pending_ttl_read = False

    async def named(name, call):
        nonlocal step
        step = name
        report_phase(name)
        before = time.monotonic()
        outcome = 'BLOCK'
        try:
            result = await call()
            outcome = 'PASS'
            return result
        finally:
            data['steps'][name] = {
                'result': outcome, 'elapsed_s': round(time.monotonic() - before, 3),
            }

    async def check_ttls(*checked_keys):
        ttls = await asyncio.gather(*(client.ttl(key) for key in checked_keys), return_exceptions=True)
        for key, ttl in zip(checked_keys, ttls):
            if ttl == -1 and key not in data['unexpired_keys']:
                data['unexpired_keys'].append(key)
        if any(type(ttl) is not int or not (ttl == -2 or 0 <= ttl <= TTL) for ttl in ttls):
            raise RuntimeError('script key expiry check failed')
        return ttls

    async def script(source, *arguments):
        nonlocal pending_ttl_read
        pending_ttl_read = True
        failed = False
        try:
            result = await client.eval(source, 2, counter, disabled, *arguments)
        except Exception:
            failed = True
        ttls = await check_ttls(counter, disabled)
        pending_ttl_read = False
        if failed:
            raise RuntimeError('script failed')
        if result == 1 and (ttls[0] == -2 or (source == SETTLE_SCRIPT and ttls[1] == -2)):
            raise RuntimeError('script key missing')
        return result

    async def setup():
        nonlocal client
        host = await resolve(data['binding']['host'])
        password = await resolve(data['binding']['password'])
        if not host or not password:
            raise RuntimeError('missing secret')
        client = create_redis_client(redis_url(host, password, args.port, args.db), decode_responses=True)

    async def ping():
        if await client.ping() is not True:
            raise RuntimeError('ping failed')

    async def expiry():
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5
        async with asyncio.timeout_at(deadline):
            await client.set(expiry_key, 'ok', ex=2)
            if await client.get(expiry_key) != 'ok':
                raise RuntimeError('expiry key write or read failed')
            while await client.exists(expiry_key):
                await asyncio.sleep(.1)
            if loop.time() >= deadline:
                raise TimeoutError

    async def reserve():
        if await script(RESERVE_SCRIPT, 5, 6, TTL) != 1:
            raise RuntimeError('reservation refused')
        if await script(RESERVE_SCRIPT, 2, 6, TTL) != 0:
            raise RuntimeError('over-cap granted')

    async def settle():
        if await script(SETTLE_SCRIPT, 1, '1', TTL) != 1:
            raise RuntimeError('settlement failed')
        if await script(RESERVE_SCRIPT, 1, 10, TTL) != 0:
            raise RuntimeError('disabled reservation granted')

    async def cleanup():
        try:
            if pending_ttl_read:
                # An expired steps deadline can interrupt EVAL or its TTL reads.
                # Leave time for DEL even if the follow-up cannot reach Redis.
                with suppress(Exception):
                    await asyncio.wait_for(check_ttls(counter, disabled), timeout=2)
            await client.delete(*keys)
        except Exception:
            with suppress(Exception):
                await check_ttls(*keys)
            raise
        finally:
            await client.aclose()

    try:
        loop = asyncio.get_running_loop()
        deadline = started_at + STEPS_S
        for name, call in (('resolve', setup), ('ping', ping), ('expiry', expiry),
                           ('reservation', reserve), ('settlement', settle)):
            step = name
            if loop.time() >= deadline:
                raise TimeoutError
            async with asyncio.timeout_at(deadline):
                await named(name, call)
            if loop.time() >= deadline:
                data['steps'][name]['result'] = 'BLOCK'
                raise TimeoutError
    except asyncio.CancelledError:
        data['failed_step'] = step
        raise
    except Exception:
        data['failed_step'] = step
    finally:
        if client is not None:
            try:
                cleanup_deadline = min(loop.time() + CLEANUP_S, deadline + CLEANUP_S)
                async with asyncio.timeout_at(cleanup_deadline):
                    await named('cleanup', cleanup)
                if loop.time() >= cleanup_deadline:
                    data['steps']['cleanup']['result'] = 'BLOCK'
                    raise TimeoutError
            except Exception:
                data['failed_step'] = data['failed_step'] or 'cleanup'
        if not data['failed_step']:
            data['verdict'] = 'PASS'
        report_phase('record')
        save_result()

    print(f"verdict={data['verdict']} step={data['failed_step']} prefix={data['prefix']}"
          f" keys_without_expiry={','.join(data['unexpired_keys'])}", file=sys.stderr, flush=True)
    return 0 if data['verdict'] == 'PASS' else 1


def parser():
    result = argparse.ArgumentParser(allow_abbrev=False)
    result.add_argument('--host-ref', nargs=3, required=True, metavar=('PROJECT_NUMBER', 'SECRET', 'VERSION'))
    result.add_argument('--password-ref', nargs=3, required=True, metavar=('PROJECT_NUMBER', 'SECRET', 'VERSION'))
    result.add_argument('--port', required=True, type=int)
    result.add_argument('--db', required=True, type=int)
    result.add_argument('--record', required=True)
    return result


def _worker_entry(prefix, started_at, parent_pid):
    args = parser().parse_args()
    try:
        # The contained client already requires Linux. Arm parent-death delivery
        # before the PID check to cover a supervisor killed during worker startup.
        pr_set_pdeathsig = 1
        if ctypes.CDLL(None).prctl(pr_set_pdeathsig, signal.SIGKILL, 0, 0, 0) != 0:
            raise RuntimeError('parent-death signal unavailable')
        if os.getppid() != parent_pid:
            raise RuntimeError('supervisor is gone')
        phase_fd = int(os.environ.pop(PHASE_FD_ENV))
        return asyncio.run(run(args, prefix=prefix, started_at=started_at, phase_fd=phase_fd))
    except KeyboardInterrupt:
        print(f'BLOCK: reason=interrupted prefix={prefix}', file=sys.stderr)
        return 1
    except Exception:
        print(f'BLOCK: step=record_or_startup prefix={prefix}', file=sys.stderr)
        return 1


def supervise(command, prefix, started_at):
    # A separate process enforces the overall limit even if the worker loop,
    # an OS call, or cancellation and cleanup stop making progress.
    interrupted = False

    def on_interrupt(signum, frame):
        nonlocal interrupted
        interrupted = True

    signals = (signal.SIGINT, signal.SIGTERM)
    previous = {sig: signal.signal(sig, on_interrupt) for sig in signals}
    # Only fixed phase labels go through this pipe. The supervisor need not read
    # any file or wait for the worker to report its last phase on a hard stop.
    read_fd, write_fd = os.pipe()
    os.set_blocking(read_fd, False)
    os.set_blocking(write_fd, False)
    try:
        process = subprocess.Popen(
            command, start_new_session=True, pass_fds=(write_fd,),
            env={**os.environ, PHASE_FD_ENV: str(write_fd)},
        )
        deadline = started_at + HARD_STOP_S
        while not interrupted and (remaining := deadline - time.monotonic()) > 0:
            try:
                status = process.wait(timeout=min(.1, remaining))
            except subprocess.TimeoutExpired:
                continue
            if status == 0 and time.monotonic() < deadline and not interrupted:
                return 0
            if status > 0 and not interrupted:
                return status
            break

        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=REAP_S)
        if interrupted:
            reason = 'interrupted'
        elif time.monotonic() >= deadline:
            reason = 'timeout'
        else:
            reason = 'worker_exit'
        phase = 'startup'
        with suppress(BlockingIOError):
            for name in os.read(read_fd, 4096).decode('ascii', errors='ignore').splitlines():
                if name in PHASES:
                    phase = name
        print(f'BLOCK: step={phase} reason={reason} prefix={prefix}', file=sys.stderr, flush=True)
        return 1
    finally:
        os.close(read_fd)
        os.close(write_fd)
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def main(started_at=None):
    started_at = time.monotonic() if started_at is None else started_at
    args = parser().parse_args()
    prefix = PREFIX + str(uuid.uuid4()) + ':'
    try:
        binding(args)
        bootstrap = (
            'import sys; from scripts.agent_ops.redis_check import _worker_entry; '
            'prefix, started_at, parent = sys.argv[1:4]; del sys.argv[1:4]; '
            'sys.exit(_worker_entry(prefix, float(started_at), int(parent)))'
        )
        command = [sys.executable, '-c', bootstrap, prefix, str(started_at),
                   str(os.getpid()), *sys.argv[1:]]
        return supervise(command, prefix, started_at)
    except Exception:
        print(f'BLOCK: step=input_or_startup prefix={prefix}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main(_MODULE_STARTED_AT))
