"""Read-only AC13 gate for a named Cloud Run revision."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import suppress
import ctypes
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import shlex
import signal
import subprocess
import sys
import time
from urllib.parse import urlsplit
import uuid

PHASE_IDS = {'ready': 1, 'cache': 2, 'agent': 1, 'final': 0, 'confirm': 0}
TRAFFIC_PHASES = {'final', 'confirm'}
LOG_KINDS = ('stdout', 'stderr', 'varlog%2Fsystem', 'requests')
# Cloud Run writes its logs as projects/<project>/logs/run.googleapis.com%2F<kind>.
LOG_PREFIX = 'run.googleapis.com%2F'
MAX_OUTPUT = 64 * 1024 * 1024
COMMAND_SECONDS = 60
INVOCATION_SECONDS = 300
REPORT_RESERVE = 30
READ_DELAY = 30
WINDOW_OFFSET = 122
CLOCK_TOLERANCE = 2


class GateError(ValueError):
    pass


class Expired(GateError):
    pass


class CommandError(GateError):
    def __init__(self, check, uncollected_pid=None):
        super().__init__(check)
        self.uncollected_pid = uncollected_pid


def log_name(target, kind):
    return f"projects/{target['project']}/logs/{LOG_PREFIX}{kind}"


def digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(',', ':')).encode()
    return hashlib.sha256(encoded).hexdigest()[:16]


def canonical_id(value):
    try:
        return str(uuid.UUID(value)) == value
    except (TypeError, AttributeError, ValueError):
        return False


def timestamp(value):
    """Keep nanoseconds in Cloud Logging timestamps for comparisons."""
    match = re.fullmatch(r'(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?Z', value)
    if not match:
        raise GateError('timestamp')
    base = datetime.fromisoformat(match[1]).replace(tzinfo=timezone.utc)
    return int(base.timestamp()) * 10**9 + int((match[2] or '').ljust(9, '0'))


def utc_text(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace('+00:00', 'Z')


def project_log(entry, target):
    """Select comparable fields and keep them in memory only."""
    try:
        identity = (entry['logName'], entry['timestamp'], entry['insertId'])
        if not all(isinstance(x, str) and x for x in identity):
            raise GateError('identity')
        resource = entry['resource']
        labels = resource['labels']
        required = {'project_id': target['project'], 'location': target['region'],
                    'service_name': target['service'], 'revision_name': target['revision']}
        if resource['type'] != 'cloud_run_revision' or any(
            labels.get(key) != value for key, value in required.items()
        ):
            raise GateError('target')
        if 'project_number' in labels and labels['project_number'] != target.get('project_number'):
            raise GateError('target')
        log_type = identity[0].rsplit('/', 1)[-1].removeprefix(LOG_PREFIX)
        if log_type not in LOG_KINDS or identity[0] != log_name(target, log_type):
            raise GateError('log_type')
        instance = entry.get('labels', {}).get('instanceId')
        if log_type != 'requests' and (not isinstance(instance, str) or not instance):
            raise GateError('instance')
        if instance is not None and not isinstance(instance, str):
            raise GateError('instance')
        result = {'identity': identity, 'instance': instance, 'kind': log_type,
                  'resource': (resource['type'], labels)}
        if log_type == 'varlog%2Fsystem':
            result['start'] = entry.get('textPayload', '').startswith('Starting new instance')
        elif log_type == 'requests':
            host = urlsplit(entry.get('httpRequest', {}).get('requestUrl', '')).hostname
            if not host:
                raise GateError('request_url')
            result['tagged'] = '---' in host.split('.')[0]
        elif isinstance(entry.get('jsonPayload'), dict):
            obj = entry['jsonPayload']
            result['access'] = {key: obj.get(key) for key in ('request_id', 'path', 'status')}
        else:
            line = entry.get('textPayload', '')
            # The app uses asctime, which contains a space before the time.
            match = re.match(r'^(?:\d{4}-\d\d-\d\d )?\S+\s+'
                             r'(DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+(\S+)\s+(.*)$', line, re.S)
            if match:
                level, logger, message = match.groups()
                message = re.sub(r' tenant_id=\S+\s*$', '', message)
                result['application'] = (level, logger, message)
                if message.startswith('{'):
                    try:
                        obj = json.loads(message)
                    except json.JSONDecodeError:
                        obj = None
                    if isinstance(obj, dict) and obj.get('event') == 'routing.evidence':
                        result['application'] = (level, logger, None)
                        result['routing'] = {key: obj.get(key) for key in
                                             ('event', 'request_id', 'status', 'cache_hit')}
            else:
                result['application'] = (None, None, line)
        return result
    except GateError:
        raise
    except (KeyError, TypeError, AttributeError, ValueError):
        raise GateError('invalid_entry') from None


def project_read(entries, target, limit, window=None):
    if not isinstance(entries, list) or not entries or len(entries) >= limit:
        raise GateError('empty_or_limit')
    projected = {}
    for entry in entries:
        item = project_log(entry, target)
        ident = item['identity']
        when = timestamp(ident[1])
        if window is not None and not window[0] <= when <= window[1]:
            raise GateError('entry_outside_window')
        if ident in projected:
            raise GateError('duplicate')
        projected[ident] = item
    return projected


def app_message(item):
    level, _, message = item.get('application', (None, None, None))
    return message if level and message else ''


def readiness(entries):
    starts, applications, ready = set(), set(), set()
    for item in entries.values():
        instance = item['instance']
        if item['kind'] == 'varlog%2Fsystem' and item['start']:
            starts.add(instance)
        if item['kind'] in ('stdout', 'stderr'):
            applications.add(instance)
            message = app_message(item)
            if message == 'redis.tls.ready':
                ready.add(instance)
            if message in ('redis.tls.unavailable', 'chat_cache_error'):
                raise GateError('redis_error')
    if not starts or starts != applications or not starts <= ready:
        raise GateError('readiness')
    return starts


def compare_reads(first, second):
    if first.keys() != second.keys():
        raise GateError('reads_differ')
    for ident, entry in first.items():
        # Python equality treats True and 1 as equal. Log fields retain their JSON types.
        if json.dumps(entry, sort_keys=True) != json.dumps(second[ident], sort_keys=True):
            raise GateError('reads_differ')


def phase_evidence(entries, phase, identifiers):
    items = entries.values()
    if phase == 'ready':
        matches = [i['access'] for i in items if i.get('access', {}).get('request_id') == identifiers[0]]
        if matches != [{'request_id': identifiers[0], 'path': '/health', 'status': 200}]:
            raise GateError('health')
    elif phase == 'cache':
        pairs = []
        for request_id, expected_hit in zip(identifiers, (False, True), strict=True):
            access = [i for i in items if i.get('access', {}).get('request_id') == request_id]
            routing = [i for i in items if i.get('routing', {}).get('request_id') == request_id]
            if (len(access) != 1 or len(routing) != 1 or
                access[0]['access'] != {'request_id': request_id, 'path': '/chat', 'status': 200} or
                routing[0]['routing']['status'] != 'success' or
                routing[0]['routing']['cache_hit'] is not expected_hit):
                raise GateError('cache_pair')
            pairs.append([timestamp(item['identity'][1]) for item in (*access, *routing)])
        if max(pairs[0]) >= min(pairs[1]):
            raise GateError('cache_order')
    elif phase == 'agent':
        pattern = re.compile(r'agent\.run_end request_id=' + re.escape(identifiers[0]) + r'(?:\s|$)')
        if sum(bool(pattern.match(app_message(i))) for i in items) != 1:
            raise GateError('agent_end')
    elif phase == 'final':
        if not any(i['kind'] == 'requests' and i['tagged'] is False for i in items):
            raise GateError('untagged_request')


def secret_reference(ref, project, aliases):
    name, version = ref['name'], ref['key']
    if not re.fullmatch(r'[1-9][0-9]*', version):
        raise GateError('redis_reference')
    name = aliases.get(name, name)
    match = re.fullmatch(r'projects/([1-9][0-9]*)/secrets/([a-zA-Z0-9_-]+)', name)
    if match:
        project, name = match.groups()
    elif not re.fullmatch(r'[a-zA-Z0-9_-]+', name):
        raise GateError('redis_reference')
    return {'project': project, 'secret': name, 'version': version}


def project_revision(description, target, binding):
    try:
        metadata = description['metadata']
        labels = metadata['labels']
        if (metadata['name'] != target['revision'] or metadata['namespace'] != target['project_number'] or
            labels['serving.knative.dev/service'] != target['service'] or
            labels['cloud.googleapis.com/location'] != target['region']):
            raise GateError('revision_target')
        created = metadata['creationTimestamp']
        timestamp(created)
        annotations = metadata['annotations']
        maximum = annotations['autoscaling.knative.dev/maxScale']
        minimum = annotations.get('autoscaling.knative.dev/minScale', '0')
        if maximum != '1' or minimum not in ('0', '1'):
            raise GateError('instance_limit')
        containers = description['spec']['containers']
        if len(containers) != 1:
            raise GateError('revision_redis')
        env = {}
        expected = {'REDIS_HOST', 'REDIS_PASSWORD', 'REDIS_SSL', 'REDIS_PORT', 'REDIS_DB'}
        for item in containers[0]['env']:
            name = item['name']
            if name in expected:
                if name in env:
                    raise GateError('revision_redis')
                env[name] = item
        aliases = {}
        for alias in annotations.get('run.googleapis.com/secrets', '').split(','):
            if alias:
                name, resource = alias.split(':', 1)
                if name in aliases:
                    raise GateError('redis_reference')
                aliases[name] = resource

        def value(name):
            if 'valueFrom' in env[name]:
                raise GateError('revision_redis')
            return env[name]['value']

        def ref(name):
            if 'value' in env[name]:
                raise GateError('redis_reference')
            return secret_reference(env[name]['valueFrom']['secretKeyRef'], target['project_number'], aliases)

        def number(name, low, high):
            raw = value(name)
            if not re.fullmatch(r'[0-9]+', raw) or not low <= int(raw) <= high:
                raise GateError('revision_redis')
            return int(raw)

        actual = {'ssl': value('REDIS_SSL') == 'true', 'port': number('REDIS_PORT', 1, 65535),
                  'db': number('REDIS_DB', 0, 2147483647), 'host': ref('REDIS_HOST'),
                  'password': ref('REDIS_PASSWORD')}
        if not actual['ssl'] or actual != binding:
            raise GateError('redis_binding')
        return created
    except GateError:
        raise
    except (KeyError, TypeError, AttributeError, ValueError):
        raise GateError('revision_redis') from None


class _Timex(ctypes.Structure):
    """Linux LP64 struct timex. The kernel writes the full structure."""
    _fields_ = [
        ('modes', ctypes.c_uint), ('offset', ctypes.c_long), ('freq', ctypes.c_long),
        ('maxerror', ctypes.c_long), ('esterror', ctypes.c_long), ('status', ctypes.c_int),
        ('constant', ctypes.c_long), ('precision', ctypes.c_long), ('tolerance', ctypes.c_long),
        ('time', ctypes.c_long * 2), ('tick', ctypes.c_long), ('ppsfreq', ctypes.c_long),
        ('jitter', ctypes.c_long), ('shift', ctypes.c_int), ('stabil', ctypes.c_long),
        ('jitcnt', ctypes.c_long), ('calcnt', ctypes.c_long), ('errcnt', ctypes.c_long),
        ('stbcnt', ctypes.c_long), ('tai', ctypes.c_int), ('reserved', ctypes.c_int * 11),
    ]


class Clock:
    def __init__(self):
        if sys.platform != 'linux' or ctypes.sizeof(ctypes.c_long) != 8 or not hasattr(time, 'CLOCK_BOOTTIME'):
            raise GateError('clock_unavailable')
        self.adjtimex = ctypes.CDLL(None, use_errno=True).adjtimex
        self.adjtimex.argtypes = [ctypes.POINTER(_Timex)]
        self.adjtimex.restype = ctypes.c_int
        self.boot_id = str(uuid.UUID(Path('/proc/sys/kernel/random/boot_id').read_text().strip()))
        self.boot()

    def status(self):
        data = _Timex()  # modes=0 is a read-only query
        state = self.adjtimex(ctypes.byref(data))
        if state < 0:
            raise GateError('clock_unavailable')
        return {'synchronised': state != 5 and not (data.status & 0x0040),
                'max_error_us': data.maxerror}

    @staticmethod
    def boot():
        return time.clock_gettime(time.CLOCK_BOOTTIME)

    utc = staticmethod(time.time)

    def sleep(self, seconds):
        deadline = self.boot() + seconds
        while (remaining := deadline - self.boot()) > 0:
            time.sleep(min(remaining, .1))


def checked_clock_status(status):
    if not status['synchronised'] or not 0 <= status['max_error_us'] <= 2_000_000:
        raise GateError('clock_unsynchronised')


def _wait_group(process, deadline, clock):
    while True:
        process.poll()
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            return process.returncode is not None
        remaining = deadline - clock.boot()
        if remaining <= 0:
            return False
        clock.sleep(min(.05, remaining))


def _stop_command(process, clock):
    for sig, wait in ((signal.SIGTERM, 5), (signal.SIGKILL, 2)):
        with suppress(ProcessLookupError):
            os.killpg(process.pid, sig)
        if _wait_group(process, clock.boot() + wait, clock):
            return None
    return process.pid


def run_command(command, expected, clock, deadline):
    """Bound subprocess stdout and elapsed time, then require a successful exit."""
    process = subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        start_new_session=True, env={**os.environ, 'CLOUDSDK_CORE_DISABLE_FILE_LOGGING': 'true',
                                     'CLOUDSDK_CORE_LOG_HTTP': 'false'},
    )
    output = bytearray()
    try:
        with process.stdout, selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            eof = False
            while not eof or process.poll() is None:
                remaining = deadline - clock.boot()
                if remaining <= 0:
                    raise GateError('command_timeout')
                if eof:
                    clock.sleep(min(.05, remaining))
                    continue
                if selector.select(min(.1, remaining)):
                    chunk = os.read(process.stdout.fileno(), min(65536, MAX_OUTPUT + 1 - len(output)))
                    if not chunk:
                        eof = True
                    elif len(output) + len(chunk) > MAX_OUTPUT:
                        raise GateError('output_limit')
                    else:
                        output.extend(chunk)
        if clock.boot() >= deadline:
            raise GateError('command_timeout')
    except (GateError, KeyboardInterrupt, OSError) as exc:
        pid = _stop_command(process, clock)
        reason = str(exc) if isinstance(exc, GateError) else (
            'interrupted' if isinstance(exc, KeyboardInterrupt) else 'command_io'
        )
        raise CommandError(reason, pid) from None
    if process.returncode != 0:
        raise GateError('command_status')
    try:
        value = json.loads(output)
    except (ValueError, RecursionError):
        raise GateError('command_json') from None
    if not isinstance(value, expected):
        raise GateError('command_document')
    return value


def describe_command(target):
    return ['gcloud', 'run', 'revisions', 'describe', target['revision'],
            '--project=' + target['project'], '--region=' + target['region'], '--format=json']


def logs_command(target, lower, upper, limit):
    names = ' OR '.join(f'logName="{log_name(target, kind)}"' for kind in LOG_KINDS)
    filters = [
        'resource.type="cloud_run_revision"',
        f'resource.labels.project_id="{target["project"]}"',
        f'resource.labels.location="{target["region"]}"',
        f'resource.labels.service_name="{target["service"]}"',
        f'resource.labels.revision_name="{target["revision"]}"',
        f'({names})',
        f'timestamp>="{lower}"',
        f'timestamp<="{upper}"',
    ]
    return ['gcloud', 'logging', 'read', ' AND '.join(filters), '--project=' + target['project'],
            '--format=json', '--limit=' + str(limit)]


def rollback_command(target, revision):
    return ['gcloud', 'run', 'services', 'update-traffic', target['service'],
            '--project=' + target['project'], '--region=' + target['region'],
            '--to-revisions=' + revision + '=100']


def validate_args(args):
    dns = r'[a-z][a-z0-9-]{0,61}[a-z0-9]'
    target = {name: getattr(args, name) for name in ('project', 'project_number', 'region', 'service', 'revision')}
    if (not re.fullmatch(r'[a-z][a-z0-9-]{4,28}[a-z0-9]', args.project) or
        not re.fullmatch(r'[1-9][0-9]*', args.project_number) or
        not re.fullmatch(r'[a-z]+(?:-[a-z]+)+[0-9]+', args.region) or
        not re.fullmatch(r'[a-z]|' + dns, args.service) or '---' in args.service):
        raise GateError('target_argument')
    for revision in [args.revision] + ([args.rollback_revision] if args.rollback_revision else []):
        if not re.fullmatch(dns, revision) or not revision.startswith(args.service + '-'):
            raise GateError('target_argument')
    if (bool(args.rollback_revision) != (args.phase in TRAFFIC_PHASES) or
        args.rollback_revision == args.revision):
        raise GateError('rollback_argument')
    if bool(args.final_evidence) != (args.phase == 'confirm'):
        raise GateError('final_argument')
    if (len(args.request_id) != PHASE_IDS[args.phase] or
        len(set(args.request_id)) != len(args.request_id) or
        not all(canonical_id(value) for value in args.request_id)):
        raise GateError('request_argument')
    if args.limit <= 0:
        raise GateError('limit_argument')
    return target


def local_record(path, check):
    try:
        with Path(path).open() as stream:
            return json.load(stream)
    except (OSError, ValueError, RecursionError):
        raise GateError(check) from None


def check_binding(path):
    doc = local_record(path, 'check_record')
    try:
        binding = doc['binding']
        if doc['verdict'] != 'PASS' or binding['ssl'] is not True:
            raise GateError('check_record')
        for side in ('host', 'password'):
            ref = binding[side]
            if secret_reference({'name': ref['secret'], 'key': ref['version']}, ref['project'], {}) != ref:
                raise GateError('check_record')
            if not re.fullmatch(r'[1-9][0-9]*', ref['project']):
                raise GateError('check_record')
        if type(binding['port']) is not int or type(binding['db']) is not int:
            raise GateError('check_record')
        return binding
    except (KeyError, AttributeError, TypeError):
        raise GateError('check_record') from None


def confirm_window(args, clock, target_hash, start, window_end):
    prior = local_record(args.final_evidence, 'prior_evidence')
    try:
        if (prior['phase'] != 'final' or prior['verdict'] != 'PASS' or
            prior['target_hash'] != target_hash or prior['boot_id'] != clock.boot_id):
            raise GateError('prior_evidence')
        report = prior['report']
        boot = report['boot']
        if type(boot) not in (int, float) or not 0 <= boot <= start[1]:
            raise GateError('prior_evidence')
        interval = start[1] - boot
        if interval > 300:
            raise Expired('confirm_late')
        if interval < 160:
            raise GateError('confirm_early')
        decision = timestamp(report['utc']) / 10**9
        if abs(start[0] - decision - interval) > CLOCK_TOLERANCE:
            raise GateError('confirm_clock')
        if window_end - decision < 30:
            raise GateError('confirm_window')
    except (TypeError, KeyError, OverflowError):
        raise GateError('prior_evidence') from None


def event_counts(entries):
    counts = Counter()
    for entry in entries.values():
        counts[entry['kind']] += 1
        message = app_message(entry)
        for event in ('redis.tls.ready', 'redis.tls.unavailable', 'chat_cache_error'):
            if message == event:
                counts[event] += 1
        if re.match(r'agent\.run_end request_id=', message):
            counts['agent.run_end'] += 1
        for key in ('access', 'routing', 'start'):
            if entry.get(key):
                counts[key] += 1
        if entry.get('tagged') is False:
            counts['untagged'] += 1
    return dict(counts)


def evaluate(args, target, clock, command=run_command):
    evidence = {'phase': args.phase, 'target_hash': digest(target), 'boot_id': None,
                'clock_status': {}, 'read_times': [], 'window': None, 'counts': {},
                'instance_hashes': [], 'request_hashes': [digest(i) for i in args.request_id],
                'binding_hash': None, 'report': None, 'failed_checks': [], 'uncollected_pid': None}
    verdict = 'BLOCK'
    start = None

    def pair():
        return clock.utc(), clock.boot()

    def check_elapsed(now):
        if now[1] - start[1] > INVOCATION_SECONDS:
            raise Expired('invocation_limit')
        if abs((now[0] - start[0]) - (now[1] - start[1])) > CLOCK_TOLERANCE:
            raise GateError('clock_correction')

    def require_time(now, needed):
        if now[1] - start[1] + needed >= INVOCATION_SECONDS - REPORT_RESERVE:
            raise Expired('report_reserve')

    def perform(name, args_list, kind, since=None):
        now = pair()
        check_elapsed(now)
        require_time(now, COMMAND_SECONDS)
        if since is not None and now[1] - since < READ_DELAY:
            raise GateError('read_spacing')
        timing = {'command': name, 'start': {'utc': utc_text(now[0]), 'boot': now[1]}}
        evidence['read_times'].append(timing)
        try:
            return command(args_list, kind, clock, now[1] + COMMAND_SECONDS)
        finally:
            timing['end'] = {'utc': utc_text(clock.utc()), 'boot': clock.boot()}

    try:
        evidence['boot_id'] = clock.boot_id
        evidence['clock_status']['start'] = clock.status()
        start = pair()
        checked_clock_status(evidence['clock_status']['start'])
        upper = start[0] - WINDOW_OFFSET
        upper_text = utc_text(upper)
        if args.phase == 'confirm':
            confirm_window(args, clock, evidence['target_hash'], start, upper)
        binding = check_binding(args.redis_record)
        evidence['binding_hash'] = digest(binding)
        lower = project_revision(perform('describe', describe_command(target), dict), target, binding)
        evidence['window'] = {'start': lower, 'end': upper_text}
        bounds = timestamp(lower), timestamp(upper_text)
        if bounds[0] > bounds[1]:
            raise GateError('window')
        log_args = logs_command(target, lower, upper_text, args.limit)
        first = perform('read_1', log_args, list)
        finished = evidence['read_times'][-1]['end']['boot']
        first = project_read(first, target, args.limit, bounds)
        evidence['counts'] = event_counts(first)
        now = pair()
        remaining = max(0, finished + READ_DELAY - now[1])
        require_time(now, remaining + COMMAND_SECONDS)
        if remaining:
            clock.sleep(remaining)
        check_elapsed(pair())
        second = project_read(perform('read_2', log_args, list, since=finished),
                              target, args.limit, bounds)
        compare_reads(first, second)
        evidence['instance_hashes'] = sorted(digest(i) for i in readiness(first))
        phase_evidence(first, args.phase, args.request_id)
        verdict = 'PASS'
    except Expired as exc:
        verdict = 'EXPIRED'
        evidence['failed_checks'].append(str(exc))
    except CommandError as exc:
        evidence['uncollected_pid'] = exc.uncollected_pid
        evidence['failed_checks'].append(str(exc))
    except GateError as exc:
        evidence['failed_checks'].append(str(exc))
    except KeyboardInterrupt:
        evidence['failed_checks'].append('interrupted')
    except (AttributeError, OSError, TypeError, ValueError, OverflowError, RecursionError):
        evidence['failed_checks'].append('input_or_clock')

    try:
        try:
            evidence['clock_status']['report'] = clock.status()
        finally:
            report = pair()
            evidence['report'] = {'utc': utc_text(report[0]), 'boot': report[1]}
            if start is not None:
                check_elapsed(report)
        checked_clock_status(evidence['clock_status']['report'])
    except Expired as exc:
        verdict = 'EXPIRED'
        evidence['failed_checks'].append(str(exc))
    except (GateError, AttributeError, OSError, ValueError, OverflowError, KeyboardInterrupt):
        if verdict != 'EXPIRED':
            verdict = 'BLOCK'
        evidence['failed_checks'].append('report_clock')

    evidence['verdict'] = verdict
    return evidence


def parser():
    result = argparse.ArgumentParser(allow_abbrev=False)
    result.add_argument('phase', choices=PHASE_IDS)
    for name in ('project', 'project-number', 'region', 'service', 'revision', 'redis-record', 'evidence'):
        result.add_argument('--' + name, required=True)
    result.add_argument('--rollback-revision')
    result.add_argument('--request-id', action='append', default=[])
    result.add_argument('--final-evidence')
    result.add_argument('--limit', type=int, required=True)
    return result


def main(argv=None, *, clock_factory=Clock, command=run_command):
    args = parser().parse_args(argv)
    try:
        target = validate_args(args)
    except GateError as exc:
        print(f'BLOCK {exc}', file=sys.stderr)
        return 1

    def interrupt(signum, frame):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, interrupt)
    try:
        with Path(args.evidence).open('x', encoding='utf-8') as stream:
            try:
                clock = clock_factory()
            except (GateError, AttributeError, OSError, ValueError):
                evidence = {'phase': args.phase, 'verdict': 'BLOCK', 'target_hash': digest(target),
                            'failed_checks': ['clock_unavailable']}
            else:
                evidence = evaluate(args, target, clock, command)
            json.dump(evidence, stream, sort_keys=True)
            stream.write('\n')
    except (OSError, KeyboardInterrupt):
        evidence = {'verdict': 'BLOCK', 'failed_checks': ['evidence_write']}
    finally:
        signal.signal(signal.SIGTERM, previous)

    print(json.dumps(evidence, sort_keys=True))
    if evidence['verdict'] != 'PASS' and args.phase in TRAFFIC_PHASES:
        print(shlex.join(rollback_command(target, args.rollback_revision)))
    return {'PASS': 0, 'BLOCK': 1, 'EXPIRED': 2}[evidence['verdict']]


if __name__ == '__main__':
    sys.exit(main())
