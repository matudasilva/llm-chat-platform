"""Read-only traffic preflight for a named Cloud Run service (ORQ-47 D35).

    traffic_preflight assign   --manifest FILE --redis-record FILE --ready FILE [...]
    traffic_preflight redeploy --manifest FILE
    traffic_preflight verify   --manifest FILE

It only describes the service, its IAM policy and revisions: it never deploys,
assigns or removes anything. It prints PASS or BLOCK with field names and failure
categories, never a value, URL or project identifier. An emergency rollback does
not depend on it.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

from scripts.agent_ops import log_gate
from scripts.chat_ops import cloud_preflight

REPOSITORY = Path(__file__).resolve().parents[2]
COMMAND_SECONDS = 60
TARGET_KEYS = ('project', 'project_number', 'region', 'service')
MANIFEST_KEYS = {*TARGET_KEYS, 'source', 'target', 'last_candidate', 'differences'}
RECORDS = {'to-flag-off': {'ready': 'target'},
           'to-flag-on': {'ready': 'target', 'cache': 'target', 'agent': 'target'},
           'drill': {'confirm': 'source', 'ready': 'target'}}
RECORD_PHASES = ('ready', 'cache', 'agent', 'confirm')

# Written by the platform on every revision or deployment; everything else is compared.
IGNORED_ANNOTATIONS = {
    'run.googleapis.com/operation-id', 'run.googleapis.com/client-name',
    'run.googleapis.com/client-version', 'serving.knative.dev/creator',
    'serving.knative.dev/lastModifier',
}
IGNORED_LABELS = {'client.knative.dev/nonce', 'cloud.googleapis.com/location'} | {
    'serving.knative.dev/' + name
    for name in ('configuration', 'configurationGeneration', 'route', 'service', 'serviceUid')
}
CREDENTIAL = re.compile(
    r'(KEY|SECRET|TOKEN|PASSWORD|CREDENTIALS?)(_ID)?$|^DATABASE_URL|^REDIS_HOST$|^EVALUATION_STORE_URL$')
FIELD = re.compile(
    r'env\.[A-Za-z_][A-Za-z0-9_]*|(annotation|label):[A-Za-z0-9._/-]+|(container|spec)\.[A-Za-z]+')
IMAGE = re.compile(r'[^@\s]+@sha256:[0-9a-f]{64}')


class Block(ValueError):
    def __init__(self, category, fields=()):
        super().__init__(category)
        self.fields = list(fields)


def canonical(value):
    return json.dumps(value, sort_keys=True)


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise Block('manifest')
    return result


def secret_reference_or_absent(value):
    if value is None:
        return True
    return (isinstance(value, dict) and set(value) == {'valueFrom'}
            and isinstance(value['valueFrom'], dict) and set(value['valueFrom']) == {'secretKeyRef'})


def load_manifest(path, mode):
    path = Path(path)
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
            raise Block('manifest_permissions')
        if path.resolve().is_relative_to(REPOSITORY):
            raise Block('manifest_location')
        manifest = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=unique_object)
    except Block:
        raise
    except (OSError, ValueError, RecursionError):
        raise Block('manifest') from None
    expected = MANIFEST_KEYS | ({'transition'} if mode == 'assign' else set())
    if not isinstance(manifest, dict) or set(manifest) != expected:
        raise Block('manifest')
    dns = r'[a-z][a-z0-9-]{0,61}[a-z0-9]'
    patterns = {'project': r'[a-z][a-z0-9-]{4,28}[a-z0-9]', 'project_number': r'[1-9][0-9]*',
                'region': r'[a-z]+(?:-[a-z]+)+[0-9]+', 'service': r'[a-z]|' + dns}

    def matches(value, pattern):
        return isinstance(value, str) and re.fullmatch(pattern, value) is not None

    def revision(value):
        return matches(value, dns) and value.startswith(manifest['service'] + '-')

    if not all(matches(manifest[key], pattern) for key, pattern in patterns.items()):
        raise Block('manifest')
    for side in ('source', 'target'):
        entry = manifest[side]
        if (not isinstance(entry, dict) or set(entry) != {'revision', 'image'}
                or not revision(entry['revision']) or not matches(entry['image'], IMAGE)):
            raise Block('manifest')
    source, target = manifest['source']['revision'], manifest['target']['revision']
    if source == target or not revision(manifest['last_candidate']):
        raise Block('manifest')
    if mode == 'assign':
        if manifest['transition'] not in RECORDS:
            raise Block('manifest')
        candidate = source if manifest['transition'] == 'drill' else target
        if manifest['last_candidate'] != candidate:
            raise Block('manifest')
    elif mode == 'redeploy' and manifest['last_candidate'] != target:
        raise Block('manifest')
    if not isinstance(manifest['differences'], list):
        raise Block('manifest')
    differences = {}
    for item in manifest['differences']:
        if (not isinstance(item, dict) or set(item) != {'field', 'source', 'target'}
                or not matches(item['field'], FIELD) or item['field'] in differences):
            raise Block('manifest')
        kind, _, name = item['field'].partition('.')
        if (kind == 'env' and CREDENTIAL.search(name)
                and not all(map(secret_reference_or_absent, (item['source'], item['target'])))):
            raise Block('manifest_plain_credential', [item['field']])
        differences[item['field']] = (item['source'], item['target'])
    manifest['differences'] = differences
    return manifest


def run_gcloud(arguments):
    environment = {**os.environ, 'CLOUDSDK_CORE_LOG_HTTP': 'false',
                   'CLOUDSDK_CORE_DISABLE_FILE_LOGGING': 'true'}
    try:
        done = subprocess.run(arguments, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=COMMAND_SECONDS, check=False,
                              env=environment)
        if done.returncode != 0:
            raise Block('read')
        document = json.loads(done.stdout)
    except Block:
        raise
    except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired):
        raise Block('read') from None
    if not isinstance(document, dict):
        raise Block('read')
    return document


def gcloud_arguments(manifest, resource, verb, name):
    return ['gcloud', 'run', resource, verb, name, '--project=' + manifest['project'],
            '--region=' + manifest['region'], '--format=json']


def identified(document, manifest, name, labels):
    metadata = document['metadata']
    if metadata['name'] != name or metadata['namespace'] != manifest['project_number']:
        raise Block('identity')
    if any(metadata['labels'][key] != value for key, value in labels.items()):
        raise Block('identity')
    return document


def configuration(document):
    """Return (fields, image reference) of a revision or of the service template."""
    metadata = document.get('metadata', {})
    fields = {}
    for prefix, key, ignored in (('annotation:', 'annotations', IGNORED_ANNOTATIONS),
                                 ('label:', 'labels', IGNORED_LABELS)):
        for name, value in metadata.get(key, {}).items():
            if name not in ignored:
                fields[prefix + name] = value
    containers = document['spec']['containers']
    if len(containers) != 1:
        raise Block('containers')
    for name, value in document['spec'].items():
        if name != 'containers':
            fields['spec.' + name] = value
    for name, value in containers[0].items():
        if name not in ('env', 'image'):
            fields['container.' + name] = value
    for item in containers[0].get('env', []):
        field = 'env.' + item['name']
        if field in fields:
            raise Block('duplicate_setting')
        fields[field] = {key: value for key, value in item.items() if key != 'name'}
    return fields, containers[0]['image']


def differing(left, right):
    return {name: (left.get(name), right.get(name)) for name in {*left, *right}
            if name not in left or name not in right or canonical(left[name]) != canonical(right[name])}


def compare_revisions(manifest, source, target):
    for side, document in (('source', source), ('target', target)):
        _, image = configuration(document)
        expected = manifest[side]['image']
        if image != expected or document['status']['imageDigest'].split('@')[-1] != expected.split('@')[-1]:
            raise Block('image', [side])
    actual = differing(configuration(source)[0], configuration(target)[0])
    declared = manifest['differences']

    def names(values):
        return sorted(name for name in values if FIELD.fullmatch(name))

    if set(actual) - set(declared):
        raise Block('undeclared_difference', names(set(actual) - set(declared)))
    if set(declared) - set(actual):
        raise Block('absent_difference', names(set(declared) - set(actual)))
    wrong = [name for name in actual if canonical(actual[name]) != canonical(declared[name])]
    if wrong:
        raise Block('difference_value', names(wrong))


def compare_template(template, candidate):
    expected, image = configuration(candidate)
    actual, template_image = configuration(template)
    # The platform names the container of a revision; a template may not carry a name.
    if 'container.name' not in actual:
        expected.pop('container.name', None)
    if template_image != image or not IMAGE.fullmatch(template_image):
        raise Block('template_image')
    changed = differing(expected, actual)
    if changed:
        raise Block('template', sorted(name for name in changed if FIELD.fullmatch(name)))


def check_traffic(service, serving):
    """`serving` holds all traffic, in the desired and in the applied state, pinned by name."""
    for part in ('spec', 'status'):
        entries = service[part]['traffic']
        if any(entry.get('latestRevision') for entry in entries):
            raise Block('traffic_follows_latest')
        shares = {}
        for entry in entries:
            percent = entry.get('percent', 0)
            if percent:
                shares[entry['revisionName']] = shares.get(entry['revisionName'], 0) + percent
        if shares != {serving: 100}:
            raise Block('traffic')


def check_agent_flag(transition, target):
    flag = configuration(target)[0].get('env.AGENT_MODE_ENABLED')
    allowed = ({'value': 'true'},) if transition == 'to-flag-on' else (None, {'value': 'false'})
    if flag not in allowed:
        raise Block('agent_flag')


def check_records(manifest, records, redis_record):
    required = RECORDS[manifest['transition']]
    if set(records) != set(required) or not redis_record:
        raise Block('records_argument')
    try:
        binding_hash = log_gate.digest(log_gate.check_binding(redis_record))
    except log_gate.GateError:
        raise Block('redis_record') from None
    for phase, side in required.items():
        target = {key: manifest[key] for key in TARGET_KEYS}
        target['revision'] = manifest[side]['revision']
        try:
            record = log_gate.local_record(records[phase], 'gate_record')
            valid = (record['verdict'] == 'PASS' and record['phase'] == phase
                     and record['target_hash'] == log_gate.digest(target)
                     and record['binding_hash'] == binding_hash)
        except (log_gate.GateError, KeyError, TypeError):
            valid = False
        if not valid:
            raise Block('gate_record', [phase])


def check_redeploy(service, policy, load, serving):
    report = cloud_preflight.report(service, policy, load)
    # The template/serving difference must be the only failing condition of the inherited preflight.
    if not isinstance(report['template_differences'], list) or not report['template_differences']:
        raise Block('no_known_divergence')
    described = report['template']
    if described['secret_references'].get('DATABASE_URL_OPS') == 'plain-value':
        raise Block('inherited_ops_plain_value')
    if described['process_override']:
        raise Block('inherited_process_override')
    if report['reachable_count'] > 2:
        raise Block('reachable_revisions')
    if report['reachable_revisions'].get(serving, {}).get('percent') != 100:
        raise Block('traffic')


def evaluate(mode, manifest, records, redis_record, gcloud):
    cache = {}
    location = {'cloud.googleapis.com/location': manifest['region']}

    def load(name):
        if name not in cache:
            document = gcloud(gcloud_arguments(manifest, 'revisions', 'describe', name))
            cache[name] = identified(
                document, manifest, name, {**location, 'serving.knative.dev/service': manifest['service']})
        return cache[name]

    service = identified(
        gcloud(gcloud_arguments(manifest, 'services', 'describe', manifest['service'])),
        manifest, manifest['service'], location)
    source_name, target_name = manifest['source']['revision'], manifest['target']['revision']
    serving = target_name if mode == 'verify' else source_name
    check_traffic(service, serving)
    if mode == 'redeploy':
        policy = gcloud(gcloud_arguments(manifest, 'services', 'get-iam-policy', manifest['service']))
        check_redeploy(service, policy, load, serving)
    source, target = load(source_name), load(target_name)
    compare_revisions(manifest, source, target)
    compare_template(service['spec']['template'], load(manifest['last_candidate']))
    if mode == 'assign':
        check_agent_flag(manifest['transition'], target)
        check_records(manifest, records, redis_record)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        print(json.dumps({'verdict': 'BLOCK', 'failures': ['arguments']}))
        raise SystemExit(1)


def parser():
    result = Parser(allow_abbrev=False, description=__doc__.split('\n')[0])
    result.add_argument('mode', choices=('assign', 'redeploy', 'verify'))
    result.add_argument('--manifest', required=True)
    result.add_argument('--redis-record')
    for phase in RECORD_PHASES:
        result.add_argument('--' + phase)
    return result


def main(argv=None, *, gcloud=run_gcloud):
    args = parser().parse_args(argv)
    result = {'verdict': 'BLOCK', 'mode': args.mode, 'failures': [], 'fields': [],
              'read_time': datetime.now(timezone.utc).isoformat(timespec='seconds')}
    try:
        records = {phase: getattr(args, phase) for phase in RECORD_PHASES if getattr(args, phase)}
        if args.mode != 'assign' and (records or args.redis_record):
            raise Block('records_argument')
        manifest = load_manifest(args.manifest, args.mode)
        if args.mode == 'assign':
            result['transition'] = manifest['transition']
        evaluate(args.mode, manifest, records, args.redis_record, gcloud)
        result['verdict'] = 'PASS'
    except Block as exc:
        result['failures'] = [str(exc)]
        result['fields'] = exc.fields
    except Exception:
        # Fail closed without exception text, which can carry values or identifiers.
        result['failures'] = ['unreadable_input']
    print(json.dumps(result, sort_keys=True))
    return 0 if result['verdict'] == 'PASS' else 1


if __name__ == '__main__':
    sys.exit(main())
