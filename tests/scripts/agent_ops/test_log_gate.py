from collections import deque
import copy
import json
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
import uuid

import pytest

from scripts.agent_ops import log_gate
from tests.scripts.agent_ops.test_redis_check import tls_redis

TARGET = {'project': 'example-project', 'region': 'us-central1', 'service': 'example', 'revision': 'example-00001-abc'}


def entry(kind, ident, text):
    return {'logName': 'projects/example-project/logs/run.googleapis.com%2F' + kind,
            'timestamp': '2026-01-01T00:00:00Z', 'insertId': ident,
            'resource': {'type': 'cloud_run_revision', 'labels': {
                'project_id': TARGET['project'], 'location': TARGET['region'],
                'service_name': TARGET['service'], 'revision_name': TARGET['revision']}},
            'labels': {'instanceId': 'instance-a'}, 'textPayload': text}


def test_instance_sets_must_agree_and_show_ready():
    logs = [entry('varlog%2Fsystem', '1', 'Starting new instance for deployment'),
            entry('stdout', '2', '12:00:00 INFO app redis.tls.ready')]
    projected = log_gate.project_read(logs, TARGET, 100)
    assert log_gate.readiness(projected) == {'instance-a'}
    logs[1]['labels']['instanceId'] = 'instance-b'
    with pytest.raises(log_gate.GateError, match='readiness'):
        log_gate.readiness(log_gate.project_read(logs, TARGET, 100))


@pytest.mark.parametrize('name', [
    'projects/example-project/logs/stdout',
    'projects/other-project/logs/run.googleapis.com%2Fstdout',
    'projects/example-project/logs/cloudaudit.googleapis.com%2Fsystem_event',
])
def test_only_the_names_cloud_run_writes_are_accepted(name):
    item = entry('stdout', '1', '12:00:00 INFO app redis.tls.ready')
    item['logName'] = name
    with pytest.raises(log_gate.GateError, match='log_type'):
        log_gate.project_read([item], TARGET, 100)


def test_duplicate_and_wrong_project_block():
    item = entry('stdout', '1', '12:00:00 INFO app redis.tls.ready')
    with pytest.raises(log_gate.GateError, match='duplicate'):
        log_gate.project_read([item, copy.deepcopy(item)], TARGET, 100)
    item['resource']['labels']['project_id'] = 'wrong'
    with pytest.raises(log_gate.GateError, match='target'):
        log_gate.project_read([item], TARGET, 100)


def test_unavailable_blocks_and_unlisted_fields_are_dropped():
    logs = [entry('varlog%2Fsystem', '1', 'Starting new instance'),
            entry('stdout', '2', '12:00:00 WARNING app redis.tls.unavailable')]
    logs[0]['secret'] = 'should-not-survive'
    projected = log_gate.project_read(logs, TARGET, 100)
    assert 'should-not-survive' not in repr(projected)
    with pytest.raises(log_gate.GateError, match='redis_error'):
        log_gate.readiness(projected)


def test_cache_pair_requires_distinct_ids_order_and_hits():
    ids = ['8c5c1f14-d091-42e9-b090-84e63d19e19b', 'b401bd65-536a-4fb9-b2ec-0d9a527e7d4f']
    records = {}
    for index, request_id in enumerate(ids):
        timestamp = f'2026-01-01T00:00:0{index + 1}Z'
        access = {'identity': ('stdout', timestamp, str(index * 2)),
                  'access': {'request_id': request_id, 'path': '/chat', 'status': 200}}
        routing = {'identity': ('stdout', timestamp, str(index * 2 + 1)),
                   'routing': {'event': 'routing.evidence', 'request_id': request_id,
                               'status': 'success', 'cache_hit': bool(index)}}
        records[access['identity']] = access
        records[routing['identity']] = routing
    log_gate.phase_evidence(records, 'cache', ids)
    altered = copy.deepcopy(records)
    next(i for i in altered.values() if i.get('routing', {}).get('cache_hit') is True)['routing']['cache_hit'] = False
    with pytest.raises(log_gate.GateError, match='cache_pair'):
        log_gate.phase_evidence(altered, 'cache', ids)


def test_reads_compare_projected_fields_not_only_identities():
    item = entry('stdout', '1', '12:00:00 INFO app redis.tls.ready')
    first = log_gate.project_read([item], TARGET, 10)
    item['textPayload'] = '12:00:00 INFO app different'
    second = log_gate.project_read([item], TARGET, 10)
    with pytest.raises(log_gate.GateError, match='reads_differ'):
        log_gate.compare_reads(first, second)


TARGET['project_number'] = '123456789'
CREATED = '2026-01-01T00:00:00Z'
BASE = log_gate.timestamp(CREATED) // 10**9
HEALTH, MISS, HIT, AGENT = [str(uuid.UUID(int=i)) for i in range(1, 5)]
BINDING = {
    'host': {'project': TARGET['project_number'], 'secret': 'host-ref', 'version': '4'},
    'password': {'project': '987654321', 'secret': 'password-ref', 'version': '7'},
    'ssl': True, 'port': 6379, 'db': 0,
}


def revision():
    return {
        'metadata': {
            'name': TARGET['revision'], 'namespace': TARGET['project_number'], 'creationTimestamp': CREATED,
            'labels': {'serving.knative.dev/service': TARGET['service'],
                       'cloud.googleapis.com/location': TARGET['region']},
            'annotations': {'autoscaling.knative.dev/maxScale': '1',
                            'run.googleapis.com/secrets': 'remote-ref:projects/987654321/secrets/password-ref'},
        },
        'spec': {'containers': [{'env': [
            {'name': 'REDIS_SSL', 'value': 'true'},
            {'name': 'REDIS_PORT', 'value': '6379'},
            {'name': 'REDIS_DB', 'value': '0'},
            {'name': 'REDIS_HOST', 'valueFrom': {'secretKeyRef': {'name': 'host-ref', 'key': '4'}}},
            {'name': 'REDIS_PASSWORD', 'valueFrom': {'secretKeyRef': {'name': 'remote-ref', 'key': '7'}}},
            {'name': 'IGNORED', 'value': 'synthetic-private-setting'},
        ]}]},
    }


def access(insert, request_id, path='/chat', seconds=8):
    obj = entry('stdout', insert, '')
    obj.pop('textPayload')
    obj.update(timestamp=log_gate.utc_text(BASE + seconds),
               jsonPayload={'request_id': request_id, 'path': path, 'status': 200,
                            'tenant_id': 'synthetic-tenant'})
    return obj


def app_line(insert, text, seconds=7, kind='stdout'):
    obj = entry(kind, insert, f'2026-01-01T00:00:07+0000 INFO app {text} tenant_id=synthetic-tenant')
    obj['timestamp'] = log_gate.utc_text(BASE + seconds)
    return obj


def routing(insert, request_id, cache_hit, seconds):
    return app_line(insert, json.dumps({'event': 'routing.evidence', 'request_id': request_id,
                                       'cache_hit': cache_hit, 'status': 'success',
                                       'ignored': 'synthetic-private-message'}), seconds)


def logs(phase='ready'):
    common = [entry('varlog%2Fsystem', 'start', 'Starting new instance'),
              app_line('ready', 'redis.tls.ready')]
    if phase == 'ready':
        return common + [access('health', HEALTH, '/health')]
    if phase == 'cache':
        return common + [routing('r1', MISS, False, 10), access('a1', MISS, seconds=11),
                         routing('r2', HIT, True, 12), access('a2', HIT, seconds=13)]
    if phase == 'agent':
        return common + [app_line('agent', f'agent.run_end request_id={AGENT} reason=done')]
    request = entry('requests', 'request', '')
    request['httpRequest'] = {'requestUrl': 'https://synthetic-private-host.example/health'}
    return common + [request]


class TestClock:
    __test__ = False

    def __init__(self, *, start=500, offset=0, boot_id='synthetic-boot'):
        self.elapsed = start
        self.offset = offset
        self.boot_id = boot_id
        self.statuses = deque()
        self.utc_values = deque()
        self.advances = []

    def utc(self):
        offset = self.utc_values.popleft() if self.utc_values else self.offset
        return BASE + self.elapsed + offset

    def boot(self):
        return self.elapsed

    def status(self):
        return self.statuses.popleft() if self.statuses else {
            'synchronised': True, 'max_error_us': 2_000_000,
        }

    def sleep(self, duration):
        self.advances.append(duration)
        self.elapsed += duration


def options(tmp_path, phase='ready', **updates):
    record = tmp_path / 'redis.json'
    record.write_text(json.dumps({'verdict': 'PASS', 'binding': BINDING}))
    opts = dict(**TARGET, phase=phase, redis_record=record, evidence=tmp_path / (phase + '.json'),
                request_id={'ready': [HEALTH], 'cache': [MISS, HIT], 'agent': [AGENT]}.get(phase, []),
                final_evidence=(tmp_path / 'final.json') if phase == 'confirm' else None,
                rollback_revision='example-00000-abc' if phase in log_gate.TRAFFIC_PHASES else None, limit=100)
    opts.update(updates)
    return SimpleNamespace(**opts)


def read_fixture(clock, sets, *, description=None, times=(0, 0, 0), before=None):
    documents = iter([revision() if description is None else description, *sets])
    calls = []

    def command(argv, expected, actual_clock, deadline):
        index = len(calls)
        calls.append(argv)
        assert actual_clock is clock
        assert deadline - clock.boot() == log_gate.COMMAND_SECONDS
        clock.elapsed += times[index]
        if before:
            before(index)
        return next(documents)

    return command, calls


def evaluate(tmp_path, phase='ready', *, entries=None, second=None, description=None, clock=None,
             times=(0, 0, 0), before=None, **args):
    clock = clock or TestClock()
    first = logs(phase) if entries is None else entries
    command, calls = read_fixture(clock, [first, first if second is None else second],
                                  description=description, times=times, before=before)
    return log_gate.evaluate(options(tmp_path, phase, **args), TARGET, clock, command), calls


@pytest.mark.parametrize('case', [
    'empty', 'start_only', 'app_only', 'health_other_instance', 'equal_size_different',
    'missing_ready', 'unavailable', 'cache_error', 'system_id', 'stdout_id', 'stderr_id',
    'no_log_name', 'no_timestamp', 'no_insert_id', 'duplicate', 'limit',
    'different', 'same_identity_changed_message', 'same_identity_changed_access',
    'different_project_label', 'different_service_label', 'different_revision_label',
    'different_region_label', 'different_project_number_label', 'different_resource_type',
])
def test_instance_and_log_read_rejections(tmp_path, case):
    first = logs()
    second = None
    kwargs = {}
    if case == 'empty':
        first = []
    elif case == 'start_only':
        first = first[:1]
    elif case == 'app_only':
        first = first[1:]
    elif case == 'health_other_instance':
        first[-1]['labels']['instanceId'] = 'unannounced-instance'
    elif case == 'equal_size_different':
        first[0]['labels']['instanceId'] = 'different-instance'
    elif case == 'missing_ready':
        first[1] = app_line('ready', 'a different startup event')
    elif case in ('unavailable', 'cache_error'):
        first.append(app_line('error', 'redis.tls.unavailable' if case == 'unavailable' else 'chat_cache_error'))
    elif case in ('system_id', 'stdout_id', 'stderr_id'):
        first.append(app_line('stderr', 'other', kind='stderr'))
        first[{'system_id': 0, 'stdout_id': 1, 'stderr_id': 3}[case]]['labels'].pop('instanceId')
    elif case.startswith('no_'):
        first[1].pop({'no_log_name': 'logName', 'no_timestamp': 'timestamp', 'no_insert_id': 'insertId'}[case])
    elif case == 'duplicate':
        first.append(copy.deepcopy(first[-1]))
    elif case == 'limit':
        kwargs['limit'] = len(first)
    elif case == 'different':
        second = first[:-1]
    elif case == 'same_identity_changed_message':
        second = copy.deepcopy(first)
        second[1]['textPayload'] = '12:00:00 INFO app different'
    elif case == 'same_identity_changed_access':
        second = copy.deepcopy(first)
        second[-1]['jsonPayload']['status'] = 204
    elif case == 'different_resource_type':
        first[1]['resource']['type'] = 'other'
    else:
        key = {'different_project_label': 'project_id', 'different_service_label': 'service_name',
               'different_revision_label': 'revision_name', 'different_region_label': 'location',
               'different_project_number_label': 'project_number'}[case]
        first[1]['resource']['labels'][key] = 'elsewhere'
    evidence, _ = evaluate(tmp_path, entries=first, second=second, **kwargs)
    assert evidence['verdict'] == 'BLOCK'
    assert evidence['failed_checks']


@pytest.mark.parametrize('case', ['missing', 'duplicate_access', 'duplicate_routing', 'reversed', 'wrong_hit'])
def test_rejects_incomplete_or_reversed_cache_pair(tmp_path, case):
    first = logs('cache')
    if case == 'missing':
        first.pop()
    elif case.startswith('duplicate'):
        extra = copy.deepcopy(first[-1 if case.endswith('access') else -2])
        extra['insertId'] = 'duplicated-line'
        first.append(extra)
    elif case == 'reversed':
        first[2], first[4] = routing('r1', MISS, False, 20), routing('r2', HIT, True, 10)
        first[3], first[5] = access('a1', MISS, seconds=21), access('a2', HIT, seconds=11)
    else:
        first[4] = routing('r2', HIT, False, 12)
    evidence, _ = evaluate(tmp_path, 'cache', entries=first)
    assert evidence['verdict'] == 'BLOCK'
    assert evidence['failed_checks'][0] in ('cache_pair', 'cache_order')


@pytest.mark.parametrize('phase', ['ready', 'cache', 'agent', 'final'])
def test_rejects_events_after_window_end(tmp_path, phase):
    first = logs(phase)
    first[-1]['timestamp'] = log_gate.utc_text(BASE + 500 - 122 + 1)
    evidence, _ = evaluate(tmp_path, phase, entries=first)
    assert evidence['failed_checks'] == ['entry_outside_window']
    evidence, _ = evaluate(tmp_path, phase, entries=first[:2])
    assert evidence['verdict'] == 'BLOCK'


def test_final_requires_untagged_request_and_wait_uses_boot_time(tmp_path):
    only_tag = logs('final')
    only_tag[-1]['httpRequest']['requestUrl'] = 'https://proof---service.example/health'
    assert evaluate(tmp_path, 'final', entries=only_tag)[0]['failed_checks'] == ['untagged_request']
    clock = TestClock()
    clock.sleep = lambda duration: setattr(clock, 'elapsed', clock.elapsed + duration - 1)
    evidence, calls = evaluate(tmp_path, clock=clock)
    assert evidence['failed_checks'] == ['read_spacing'] and len(calls) == 2


@pytest.mark.parametrize('field', ['host_project', 'secret_name', 'version', 'latest', 'plain',
                                  'port', 'db', 'ssl', 'namespace', 'location', 'revision',
                                  'service', 'max_scale'])
def test_revision_binding_mismatch_stops_before_logging(tmp_path, field):
    info = revision()
    meta = info['metadata']
    env = {i['name']: i for i in info['spec']['containers'][0]['env']}
    ref = env['REDIS_HOST']['valueFrom']['secretKeyRef']
    if field == 'host_project':
        ref['name'] = 'projects/555/secrets/host-ref'
    elif field == 'secret_name':
        ref['name'] = 'different'
    elif field in ('version', 'latest'):
        ref['key'] = '5' if field == 'version' else 'latest'
    elif field == 'plain':
        env['REDIS_HOST']['value'] = 'synthetic-private-host'
    elif field in ('port', 'db', 'ssl'):
        env['REDIS_' + field.upper()]['value'] = {'port': '6380', 'db': '1', 'ssl': 'false'}[field]
    elif field == 'max_scale':
        meta['annotations']['autoscaling.knative.dev/maxScale'] = '2'
    elif field in ('namespace', 'revision'):
        meta[{'namespace': 'namespace', 'revision': 'name'}[field]] = 'elsewhere'
    else:
        meta['labels'][{'location': 'cloud.googleapis.com/location',
                        'service': 'serving.knative.dev/service'}[field]] = 'elsewhere'
    evidence, calls = evaluate(tmp_path, description=info)
    assert evidence['verdict'] == 'BLOCK' and len(calls) == 1


def test_clock_and_reserve_with_maximum_step_times(tmp_path):
    clock = TestClock()
    evidence, calls = evaluate(tmp_path, clock=clock, times=(59, 59, 59))
    assert evidence['verdict'] == 'PASS'
    assert clock.advances == [30]
    assert evidence['report']['boot'] - 500 == 207
    assert len(calls) == 3
    for times, expected_calls in [((211, 0, 0), 1), ((0, 181, 0), 2), ((0, 0, 271), 3)]:
        evidence, calls = evaluate(tmp_path, times=times)
        assert evidence['verdict'] == 'EXPIRED' and len(calls) == expected_calls


@pytest.mark.parametrize('offset', [-3, 3, -1, 1])
def test_utc_corrections_do_not_move_elapsed_timers(tmp_path, offset):
    clock = TestClock()
    def change(index):
        if index == 0:
            clock.offset = offset
    evidence, calls = evaluate(tmp_path, clock=clock, before=change)
    assert evidence['verdict'] == ('BLOCK' if abs(offset) > 2 else 'PASS')
    assert clock.advances == ([] if abs(offset) > 2 else [30])
    assert len(calls) == (1 if abs(offset) > 2 else 3)


@pytest.mark.parametrize('stage', ['start', 'report'])
@pytest.mark.parametrize('status', [{'synchronised': False, 'max_error_us': 0},
                                   {'synchronised': True, 'max_error_us': 2_000_001}])
def test_kernel_clock_must_be_synchronised_at_both_readings(tmp_path, stage, status):
    clock = TestClock()
    if stage == 'report':
        clock.statuses.append({'synchronised': True, 'max_error_us': 0})
    clock.statuses.append(status)
    evidence, calls = evaluate(tmp_path, clock=clock)
    assert evidence['verdict'] == 'BLOCK' and len(calls) == (0 if stage == 'start' else 3)


@pytest.mark.parametrize('skew', [-2, 2])
def test_window_within_approved_skew_and_maximum_blind_interval(tmp_path, skew):
    evidence, _ = evaluate(tmp_path, clock=TestClock(offset=skew), times=(0, 0, 270))
    # At report the whole invocation has used 300 s, including its 30 s wait.
    assert evidence['verdict'] == 'PASS'
    end = log_gate.timestamp(evidence['window']['end']) / 10**9
    assert BASE + evidence['read_times'][0]['start']['boot'] - end >= 120
    assert BASE + evidence['report']['boot'] - end <= 424


@pytest.mark.parametrize('position', ['start_only', 'report_only', 'between'])
def test_cancelling_clock_corrections(tmp_path, position):
    clock = TestClock()
    if position == 'start_only':
        clock.utc_values.append(3)
    elif position == 'report_only':
        def shifted_status():
            if clock.boot() == 530:
                clock.offset = 3
            return {'synchronised': True, 'max_error_us': 0}
        clock.status = shifted_status

    def between_reads(index):
        if position == 'between':
            clock.offset = 3
            clock.offset = 0

    evidence, _ = evaluate(tmp_path, clock=clock, before=between_reads)
    assert evidence['verdict'] == ('PASS' if position == 'between' else 'BLOCK')
    if position == 'between':
        assert evidence['window']['end'] == log_gate.utc_text(BASE + 500 - 122)


@pytest.mark.parametrize(('gap', 'skew', 'verdict'), [
    (159, 0, 'BLOCK'), (160, 0, 'PASS'), (300, 0, 'PASS'), (301, 0, 'EXPIRED'),
    (160, 3, 'BLOCK'), (160, -3, 'BLOCK'), (159, 2, 'BLOCK'), (301, -2, 'EXPIRED'),
])
def test_confirmation_uses_boot_time_and_detects_clock_correction(tmp_path, gap, skew, verdict):
    final, _ = evaluate(tmp_path, 'final')
    (tmp_path / 'final.json').write_text(json.dumps(final))
    clock = TestClock(start=final['report']['boot'] + gap, offset=skew)
    confirmation, _ = evaluate(tmp_path, 'confirm', clock=clock)
    assert confirmation['verdict'] == verdict


@pytest.mark.parametrize(('key', 'value'), [('boot_id', 'different'), ('target_hash', 'different'),
                                            ('phase', 'ready'), ('verdict', 'BLOCK')])
def test_confirmation_rejects_unrelated_decision_evidence(tmp_path, key, value):
    final, _ = evaluate(tmp_path, 'final')
    final[key] = value
    (tmp_path / 'final.json').write_text(json.dumps(final))
    confirmation, calls = evaluate(tmp_path, 'confirm', clock=TestClock(start=700))
    assert confirmation['failed_checks'] == ['prior_evidence'] and not calls


def cli(opts):
    names = (*TARGET, 'redis_record', 'evidence', 'rollback_revision', 'final_evidence', 'limit')
    result = [opts.phase]
    for name in names:
        if (value := getattr(opts, name)) is not None:
            result.extend(['--' + name.replace('_', '-'), str(value)])
    for ident in opts.request_id:
        result.extend(['--request-id', ident])
    return result


@pytest.mark.parametrize(('field', 'value'), [('project', 'x;bad'), ('project_number', 'not-numeric'),
    ('region', 'invalid-region'), ('service', 'example---bad'), ('revision', 'other-service'),
    ('rollback_revision', TARGET['revision']), ('request_id', [HEALTH + ' '])])
def test_invalid_argument_refuses_to_start(tmp_path, capsys, field, value):
    phase = 'ready' if field == 'request_id' else 'final'
    assert log_gate.main(cli(options(tmp_path, phase, **{field: value})),
                         clock_factory=lambda: pytest.fail('clock started')) == 1
    assert 'BLOCK' in capsys.readouterr().err


def test_parser_does_not_accept_explicit_time_bounds(tmp_path):
    with pytest.raises(SystemExit) as err:
        log_gate.main([*cli(options(tmp_path)), '--window-end', CREATED])
    assert err.value.code == 2


class ProcessClock:
    def __init__(self, rate=1):
        self.start = time.monotonic()
        self.rate = rate
        self.sleeps = 0

    def boot(self):
        return (time.monotonic() - self.start) * self.rate

    def sleep(self, seconds):
        self.sleeps += seconds
        time.sleep(seconds / self.rate)


@pytest.fixture
def fake_gcloud(tmp_path, monkeypatch):
    executable = tmp_path / 'gcloud'
    executable.write_text(
        f'#!{sys.executable}\n' + '''
import json, os, signal, sys, time
from pathlib import Path

args = sys.argv[1:]
folder = Path(os.environ["FAKE_GCLOUD"])
with (folder / "calls.jsonl").open("a") as out:
    out.write(json.dumps(args) + "\\n")
mode = os.environ.get("FAKE_GCLOUD_MODE", "sequence")
if mode == "sequence":
    if args[:3] == ["run", "revisions", "describe"]:
        path = "description.json"
    elif args[:2] == ["logging", "read"]:
        path = "entries.json"
    elif args in (["secrets", "versions", "access", "4", "--secret=" + "host-ref", "--project=123456789"],
                  ["secrets", "versions", "access", "7", "--secret=" + "password-ref", "--project=987654321"]):
        sys.stdout.write("localhost" if args[3] == "4" else os.environ["FAKE_TLS_PASSWORD"])
        sys.exit(0)
    else:
        sys.exit(92)
    sys.stdout.buffer.write((folder / path).read_bytes())
    sys.stderr.write("synthetic-private-stderr")
elif mode == "status":
    print("[]")
    sys.exit(3)
elif mode == "truncated":
    print("[")
elif mode == "invalid":
    print("no-json")
elif mode == "wrong-kind":
    print("{}")
elif mode in ("timeout", "ignore-term"):
    if mode == "ignore-term":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    (folder / "child.pid").write_text(str(os.getpid()))
    time.sleep(120)
elif mode in ("size-exact", "size-over", "logs-exact"):
    (folder / "child.pid").write_text(str(os.getpid()))
    prefix = (folder / "entries.json").read_bytes() if mode == "logs-exact" else b"[]"
    sys.stdout.buffer.write(prefix)
    total = 64 * 1024 * 1024 + (1 if mode == "size-over" else 0)
    for offset in range(len(prefix), total, 65536):
        sys.stdout.buffer.write(b" " * min(total - offset, 65536))
    sys.stdout.buffer.flush()
    if mode == "size-over":
        time.sleep(120)
''', encoding='utf-8')
    executable.chmod(0o700)
    monkeypatch.setenv('PATH', f'{tmp_path}:/usr/bin:/bin')
    monkeypatch.setenv('FAKE_GCLOUD', str(tmp_path))
    return tmp_path


def real_reader(argv, expected, clock, deadline):
    io_clock = ProcessClock()
    return log_gate.run_command(argv, expected, io_clock, deadline - clock.boot())


def test_complete_activation_sequence_uses_only_read_commands_and_redacts_evidence(fake_gcloud, capsys):
    folder = fake_gcloud
    (folder / 'description.json').write_text(json.dumps(revision()))
    files = {p.name for p in folder.iterdir()}
    for phase in ('ready', 'cache', 'agent', 'final', 'confirm'):
        (folder / 'entries.json').write_text(json.dumps(logs(phase)))
        opts = options(folder, phase)
        if phase == 'confirm':
            decision = json.loads((folder / 'final.json').read_text())['report']['boot']
            clock = TestClock(start=decision + 160)
        else:
            clock = TestClock()
        assert log_gate.main(cli(opts), clock_factory=lambda: clock, command=real_reader) == 0
        saved = opts.evidence.read_text()
        assert json.loads(saved)['verdict'] == 'PASS'
        visible = saved + capsys.readouterr().out
        assert all(secret not in visible for secret in
                   ('synthetic-private', 'host-ref', 'password-ref', HEALTH, MISS, HIT, AGENT, 'instance-a'))
    produced = {p.name for p in folder.iterdir()} - files
    assert produced == {'ready.json', 'cache.json', 'agent.json', 'final.json', 'confirm.json',
                        'entries.json', 'calls.jsonl', 'redis.json'}
    calls = [json.loads(line) for line in (folder / 'calls.jsonl').read_text().splitlines()]
    assert len(calls) == 15
    for offset in range(0, 15, 3):
        describe, first, second = calls[offset:offset + 3]
        assert describe == ['run', 'revisions', 'describe', TARGET['revision'],
                            '--project=example-project', '--region=us-central1', '--format=json']
        assert first == second and first[:2] == ['logging', 'read']
        assert '--project=example-project' in first
        assert 'resource.labels.location="us-central1"' in first[2]
        assert all(not flag.startswith(('--region', '--location')) for flag in first)
        for kind in log_gate.LOG_KINDS:
            assert f'projects/example-project/logs/run.googleapis.com%2F{kind}"' in first[2]


@pytest.mark.parametrize(('mode', 'failure'), [
    ('status', 'command_status'), ('truncated', 'command_json'), ('invalid', 'command_json'),
    ('wrong-kind', 'command_document'), ('size-over', 'output_limit'), ('timeout', 'command_timeout'),
    ('ignore-term', 'command_timeout'),
])
def test_command_output_and_deadline_failures(fake_gcloud, monkeypatch, mode, failure):
    monkeypatch.setenv('FAKE_GCLOUD_MODE', mode)
    clock = ProcessClock(rate=80 if mode in ('timeout', 'ignore-term') else 1)
    with pytest.raises(log_gate.GateError, match=failure) as exc:
        log_gate.run_command(['gcloud', 'logging', 'read'], list, clock, 60)
    if mode in ('timeout', 'ignore-term', 'size-over'):
        pid = int((fake_gcloud / 'child.pid').read_text())
        assert exc.value.uncollected_pid is None
        assert not Path(f'/proc/{pid}').exists()
    if mode == 'ignore-term':
        assert 4.0 <= clock.sleeps < 7.5


def test_output_at_exact_limit_is_parsed_within_reserve(fake_gcloud, monkeypatch):
    monkeypatch.setenv('FAKE_GCLOUD_MODE', 'size-exact')
    clock = ProcessClock()
    assert log_gate.run_command(['gcloud', 'logging', 'read'], list, clock, 60) == []
    assert clock.boot() < log_gate.REPORT_RESERVE


def test_uncollected_process_is_identified_and_rollback_only_printed(tmp_path, capsys):
    opts = options(tmp_path, 'final')
    clock = TestClock()
    commands = []

    def command(argv, kind, clock, deadline):
        commands.append(argv)
        if len(commands) == 3:
            raise log_gate.CommandError('command_timeout', 43210)
        return revision() if kind is dict else logs('final')

    assert log_gate.main(cli(opts), clock_factory=lambda: clock, command=command) == 1
    out = capsys.readouterr().out
    evidence = json.loads(opts.evidence.read_text())
    assert evidence['uncollected_pid'] == 43210
    assert out.splitlines()[-1] == ('gcloud run services update-traffic example --project=example-project '
                                    '--region=us-central1 --to-revisions=example-00000-abc=100')
    assert len(commands) == 3 and not any('update-traffic' in args for args in commands)


def test_process_cleanup_uses_five_seconds_then_two_seconds(monkeypatch):
    seen = []
    clock = TestClock()

    def kill_group(pid, sig):
        seen.append((pid, sig, clock.boot()))

    def wait_group(process, deadline, clock):
        clock.elapsed = deadline
        return False

    monkeypatch.setattr(log_gate.os, 'killpg', kill_group)
    monkeypatch.setattr(log_gate, '_wait_group', wait_group)
    assert log_gate._stop_command(SimpleNamespace(pid=43210), clock) == 43210
    assert [name.name for _, name, _ in seen] == ['SIGTERM', 'SIGKILL']
    assert [at for _, _, at in seen] == [500, 505]
    assert clock.boot() == 507


def test_clock_unavailable_fails_without_running_commands(tmp_path, monkeypatch):
    monkeypatch.delattr(log_gate.time, 'CLOCK_BOOTTIME')
    opts = options(tmp_path)
    assert log_gate.main(cli(opts), command=lambda *args: pytest.fail('command ran')) == 1
    assert json.loads(opts.evidence.read_text())['failed_checks'] == ['clock_unavailable']


async def test_cache_pair_through_real_application_middleware(client, monkeypatch, capsys, caplog):
    from app.services import chat_response_cache

    class LoopbackCache:
        def __init__(self):
            self.values = {}

        async def get(self, key):
            return self.values.get(key)

        async def set(self, key, value, *, ex):
            self.values[key] = value

    monkeypatch.setattr(chat_response_cache, 'redis_client', LoopbackCache())
    caplog.set_level('INFO', logger='app.core.observability.routing_evidence')
    caplog.clear()
    capsys.readouterr()
    for ident in (MISS, HIT):
        response = await client.post('/chat', json={'message': 'synthetic unique cache payload', 'stream': False},
                                     headers={'X-Request-ID': ident})
        assert response.status_code == 200
    access_entries = []
    for line in capsys.readouterr().out.splitlines():
        if line.startswith('{"request_id"'):
            access_entries.append(json.loads(line))
    routing_entries = [json.loads(r.message) for r in caplog.records
                       if r.name == 'app.core.observability.routing_evidence']
    for ident, cache_hit in [(MISS, False), (HIT, True)]:
        found_access = [line for line in access_entries if line['request_id'] == ident]
        found_routing = [line for line in routing_entries if line['request_id'] == ident]
        assert len(found_access) == len(found_routing) == 1
        assert (found_access[0]['path'], found_access[0]['status']) == ('/chat', 200)
        assert found_routing[0]['cache_hit'] is cache_hit


def test_type_change_in_projected_json_blocks_second_read(tmp_path):
    first = logs('cache')
    second = copy.deepcopy(first)
    second[4]['textPayload'] = second[4]['textPayload'].replace('"cache_hit": true', '"cache_hit": 1')
    evidence, _ = evaluate(tmp_path, 'cache', entries=first, second=second)
    assert evidence['failed_checks'] == ['reads_differ']


def test_integrated_cli_uses_record_from_local_tls_redis_check(fake_gcloud, tls_redis, monkeypatch):
    port, password, ca = tls_redis
    folder = fake_gcloud
    opts = options(folder)
    opts.redis_record.unlink()
    monkeypatch.setenv('SSL_CERT_FILE', ca)
    monkeypatch.setenv('FAKE_TLS_PASSWORD', password)
    run = subprocess.run(
        [sys.executable, '-m', 'scripts.agent_ops.redis_check', '--host-ref', '123456789', 'host-ref', '4',
         '--password-ref', '987654321', 'password-ref', '7', '--port', str(port), '--db', '0',
         '--record', str(opts.redis_record)], capture_output=True, text=True, timeout=15,
    )
    assert run.returncode == 0, run.stderr
    saved = json.loads(opts.redis_record.read_text())
    assert saved['verdict'] == 'PASS' and saved['binding']['port'] == port
    desc = revision()
    desc['spec']['containers'][0]['env'][1]['value'] = str(port)
    (folder / 'description.json').write_text(json.dumps(desc))
    (folder / 'entries.json').write_text(json.dumps(logs()))
    assert log_gate.main(cli(opts), clock_factory=TestClock, command=real_reader) == 0
    evidence = json.loads(opts.evidence.read_text())
    assert evidence['verdict'] == 'PASS' and evidence['binding_hash'] == log_gate.digest(saved['binding'])


def test_gate_evaluates_two_full_size_reads_in_report_reserve(fake_gcloud, monkeypatch):
    folder = fake_gcloud
    opts = options(folder)
    (folder / 'description.json').write_text(json.dumps(revision()))
    (folder / 'entries.json').write_text(json.dumps(logs()))
    clock = TestClock()

    def command(argv, expected, actual_clock, deadline):
        monkeypatch.setenv('FAKE_GCLOUD_MODE', 'sequence' if expected is dict else 'logs-exact')
        answer = real_reader(argv, expected, actual_clock, deadline)
        clock.elapsed += 59
        return answer

    start = time.monotonic()
    assert log_gate.main(cli(opts), clock_factory=lambda: clock, command=command) == 0
    assert time.monotonic() - start < log_gate.REPORT_RESERVE
    assert json.loads(opts.evidence.read_text())['report']['boot'] == 707


def test_last_read_timeout_collects_term_resistant_process_and_reports(fake_gcloud, monkeypatch, capsys):
    folder = fake_gcloud
    opts = options(folder, 'final')
    (folder / 'description.json').write_text(json.dumps(revision()))
    (folder / 'entries.json').write_text(json.dumps(logs('final')))
    clock = TestClock()
    calls = 0

    def command(argv, expected, actual_clock, deadline):
        nonlocal calls
        calls += 1
        if calls != 3:
            clock.elapsed += 59
            return real_reader(argv, expected, actual_clock, deadline + 59)
        monkeypatch.setenv('FAKE_GCLOUD_MODE', 'ignore-term')
        timer = ProcessClock(rate=80)
        try:
            return log_gate.run_command(argv, expected, timer, 60)
        finally:
            clock.elapsed += timer.boot()
            assert 4 <= timer.sleeps < 7.5

    assert log_gate.main(cli(opts), clock_factory=lambda: clock, command=command) == 1
    assert clock.boot() - 500 < 300
    evidence = json.loads(opts.evidence.read_text())
    assert evidence['failed_checks'] == ['command_timeout']
    assert evidence['uncollected_pid'] is None
    assert not Path(f'/proc/{(folder / "child.pid").read_text()}').exists()
    assert 'update-traffic' in capsys.readouterr().out
