"""ORQ-47 AC16: deterministic tests of the traffic preflight with synthetic descriptions."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import re
import stat
import sys

import pytest

from scripts.agent_ops import log_gate
from scripts.agent_ops import traffic_preflight as preflight

ROOT = Path(__file__).resolve().parents[3]
TARGET = {'project': 'example-project', 'project_number': '123456789', 'region': 'us-central1',
          'service': 'example'}
IMAGE_OLD = 'registry.example/app@sha256:' + 'a' * 64
IMAGE_NEW = 'registry.example/app@sha256:' + 'b' * 64
ORIGINAL, OFF, ON = 'example-00001-old', 'example-00002-off', 'example-00003-on'
SECRET_VALUE = 'plain-secret-value'


def secret(name, version='3'):
    return {'valueFrom': {'secretKeyRef': {'name': name, 'key': version}}}


def environment(**extra):
    settings = {'DATABASE_URL': secret('db', 'latest'), 'DATABASE_URL_OPS': secret('ops'),
                'REDIS_HOST': secret('host'), 'REDIS_PASSWORD': secret('password'),
                'REDIS_SSL': {'value': 'true'}, **extra}
    return [{'name': name, **value} for name, value in settings.items()]


def revision(name, image, env, generation='1'):
    """Field shapes observed on the running service."""
    return {
        'metadata': {
            'name': name, 'namespace': TARGET['project_number'], 'uid': 'uid-' + name,
            'annotations': {
                'autoscaling.knative.dev/maxScale': '1', 'run.googleapis.com/startup-cpu-boost': 'true',
                'run.googleapis.com/operation-id': 'operation-' + name,
                'run.googleapis.com/client-name': 'gcloud', 'serving.knative.dev/creator': 'someone',
            },
            'labels': {
                'cloud.googleapis.com/location': TARGET['region'],
                'run.googleapis.com/startupProbeType': 'Default',
                'serving.knative.dev/service': TARGET['service'],
                'serving.knative.dev/configuration': TARGET['service'],
                'serving.knative.dev/configurationGeneration': generation,
                'client.knative.dev/nonce': 'nonce-' + name,
            },
        },
        'spec': {
            'containerConcurrency': 80, 'serviceAccountName': 'runtime', 'timeoutSeconds': 300,
            'containers': [{'name': 'app-1', 'image': image, 'env': env,
                            'ports': [{'containerPort': 8080}], 'resources': {'limits': {'cpu': '1'}}}],
        },
        'status': {'imageDigest': image},
    }


def template_of(document):
    metadata = document['metadata']
    template = {'metadata': {key: copy.deepcopy(metadata[key]) for key in ('annotations', 'labels')},
                'spec': copy.deepcopy(document['spec'])}
    del template['spec']['containers'][0]['name']
    return template


class Cloud:
    def __init__(self, serving, template_from, tags=()):
        self.revisions = {
            ORIGINAL: revision(ORIGINAL, IMAGE_OLD, environment()),
            OFF: revision(OFF, IMAGE_NEW, environment(AGENT_MODE_ENABLED={'value': 'false'}), '2'),
            ON: revision(ON, IMAGE_NEW, environment(AGENT_MODE_ENABLED={'value': 'true'}), '3'),
        }
        traffic = [{'revisionName': serving, 'percent': 100}]
        traffic += [{'revisionName': name, 'tag': 'tag-' + name[-3:]} for name in tags]
        self.service = {
            'metadata': {'name': TARGET['service'], 'namespace': TARGET['project_number'],
                         'labels': {'cloud.googleapis.com/location': TARGET['region']},
                         'annotations': {}},
            'spec': {'template': template_of(self.revisions[template_from]), 'traffic': traffic},
            'status': {'traffic': copy.deepcopy(traffic)},
        }
        self.commands = []
        self.fail = None

    def __call__(self, arguments):
        self.commands.append(arguments)
        resource, verb, name = arguments[2:5]
        if self.fail == (resource, verb):
            raise preflight.Block('read')
        if verb == 'get-iam-policy':
            return {'bindings': []}
        if resource == 'services':
            return copy.deepcopy(self.service)
        if name not in self.revisions:
            raise preflight.Block('read')
        return copy.deepcopy(self.revisions[name])


FLAG_FALSE, FLAG_TRUE = {'value': 'false'}, {'value': 'true'}


def difference(field, source, target):
    return {'field': field, 'source': source, 'target': target}


def manifest(source, target, last_candidate, differences, transition=None):
    images = {ORIGINAL: IMAGE_OLD, OFF: IMAGE_NEW, ON: IMAGE_NEW}
    value = {**TARGET, 'source': {'revision': source, 'image': images[source]},
             'target': {'revision': target, 'image': images[target]},
             'last_candidate': last_candidate, 'differences': differences}
    if transition:
        value['transition'] = transition
    return value


def scenario(transition):
    flag = 'env.AGENT_MODE_ENABLED'
    if transition == 'to-flag-off':
        return Cloud(ORIGINAL, OFF, [OFF]), manifest(
            ORIGINAL, OFF, OFF, [difference(flag, None, FLAG_FALSE)], transition)
    if transition == 'to-flag-on':
        return Cloud(OFF, ON, [ON]), manifest(
            OFF, ON, ON, [difference(flag, FLAG_FALSE, FLAG_TRUE)], transition)
    return Cloud(ON, ON), manifest(ON, OFF, ON, [difference(flag, FLAG_TRUE, FLAG_FALSE)], 'drill')


def write(path, value, mode=0o600):
    path.write_text(value if isinstance(value, str) else json.dumps(value))
    path.chmod(mode)
    return str(path)


BINDING = {'host': {'project': '123456789', 'secret': 'host', 'version': '3'},
           'password': {'project': '123456789', 'secret': 'password', 'version': '3'},
           'port': 6379, 'db': 0, 'ssl': True}


def records(tmp_path, document, **changes):
    arguments = ['--redis-record', write(tmp_path / 'redis.json', {'verdict': 'PASS', 'binding': BINDING})]
    for phase, side in preflight.RECORDS[document['transition']].items():
        target = {**TARGET, 'revision': document[side]['revision']}
        record = {'verdict': 'PASS', 'phase': phase, 'target_hash': log_gate.digest(target),
                  'binding_hash': log_gate.digest(BINDING), **changes}
        arguments += ['--' + phase, write(tmp_path / f'{phase}.json', record)]
    return arguments


def run(capsys, tmp_path, mode, cloud, document, extra=(), file_mode=0o600):
    path = write(tmp_path / 'manifest.json', document, file_mode)
    code = preflight.main([mode, '--manifest', path, *extra], gcloud=cloud)
    output = capsys.readouterr().out
    result = json.loads(output)
    assert code == (0 if result['verdict'] == 'PASS' else 1)
    for forbidden in (TARGET['project'], TARGET['project_number'], 'registry.example', SECRET_VALUE):
        assert forbidden not in output
    return result


def assign(capsys, tmp_path, cloud, document, extra=None):
    return run(capsys, tmp_path, 'assign', cloud, document,
               records(tmp_path, document) if extra is None else extra)


def blocked(result, category):
    assert (result['verdict'], result['failures']) == ('BLOCK', [category])


@pytest.mark.parametrize('transition', preflight.RECORDS)
def test_each_transition_passes_with_its_differences_and_records(capsys, tmp_path, transition):
    cloud, document = scenario(transition)
    assert assign(capsys, tmp_path, cloud, document)['verdict'] == 'PASS'
    assert {tuple(command[1:4]) for command in cloud.commands} == {
        ('run', 'services', 'describe'), ('run', 'revisions', 'describe')}
    for command in cloud.commands:
        assert '--project=example-project' in command and '--region=us-central1' in command


def set_env(document, name, value):
    env = document['spec']['containers'][0]['env']
    env[:] = [item for item in env if item['name'] != name] + [{'name': name, **value}]


def change_target(edit):
    """Edit the candidate and the template made from it, so only source/target differ."""
    def apply(cloud):
        edit(cloud.revisions[OFF])
        cloud.service['spec']['template'] = template_of(cloud.revisions[OFF])
    return apply


def split(cloud):
    for part in ('spec', 'status'):
        cloud.service[part]['traffic'] = [{'revisionName': ORIGINAL, 'percent': 50},
                                          {'revisionName': OFF, 'percent': 50}]


@pytest.mark.parametrize('edit, category', [
    (lambda c: c.revisions[OFF]['metadata'].update(namespace='999'), 'identity'),
    (lambda c: c.service['metadata'].update(name='other'), 'identity'),
    (split, 'traffic'),
    (lambda c: c.service['status'].update(traffic=[{'revisionName': OFF, 'percent': 100}]), 'traffic'),
    (lambda c: c.service['spec']['traffic'][0].update(latestRevision=True), 'traffic_follows_latest'),
    (lambda c: c.revisions.pop(OFF), 'read'),
    (change_target(lambda r: set_env(r, 'EXTRA', {'value': SECRET_VALUE})), 'undeclared_difference'),
    (change_target(lambda r: set_env(r, 'REDIS_HOST', secret('host', '4'))), 'undeclared_difference'),
    (change_target(lambda r: r['metadata']['annotations'].update({'example/new': 'x'})),
     'undeclared_difference'),
    (change_target(lambda r: r['metadata']['labels'].update({'example/new': 'x'})),
     'undeclared_difference'),
    (change_target(lambda r: r['spec'].update(timeoutSeconds=600)), 'undeclared_difference'),
    (change_target(lambda r: r['spec']['containers'][0].update(args=['x'])), 'undeclared_difference'),
    (change_target(lambda r: set_env(r, 'AGENT_MODE_ENABLED', {'value': 'maybe'})), 'difference_value'),
    (change_target(lambda r: r['spec']['containers'].append({'image': IMAGE_NEW})), 'containers'),
    (lambda c: c.revisions[OFF]['status'].update(imageDigest=IMAGE_OLD), 'image'),
    (lambda c: c.revisions[OFF]['spec']['containers'][0].update(image=IMAGE_OLD), 'image'),
    (lambda c: set_env(c.service['spec']['template'], 'EXTRA', {'value': 'x'}), 'template'),
    (lambda c: c.service['spec']['template']['spec']['containers'][0].update(
        image='registry.example/app:latest'), 'template_image'),
    (lambda c: set_env(c.revisions[OFF], 'REDIS_SSL', {'value': 'true'}) or
     c.revisions[OFF]['spec']['containers'][0]['env'].append({'name': 'REDIS_SSL', 'value': 'true'}),
     'duplicate_setting'),
    (lambda c: c.revisions[OFF].pop('status'), 'unreadable_input'),
    (lambda c: setattr(c, 'fail', ('services', 'describe')), 'read'),
])
def test_assign_blocks_on_state_and_configuration(capsys, tmp_path, edit, category):
    cloud, document = scenario('to-flag-off')
    edit(cloud)
    blocked(assign(capsys, tmp_path, cloud, document), category)


def test_a_declared_difference_that_does_not_exist_blocks(capsys, tmp_path):
    cloud, document = scenario('to-flag-off')
    document['differences'].append(difference('env.REDIS_SSL', FLAG_TRUE, FLAG_FALSE))
    blocked(assign(capsys, tmp_path, cloud, document), 'absent_difference')


@pytest.mark.parametrize('transition, value', [
    ('to-flag-on', FLAG_FALSE), ('to-flag-off', FLAG_TRUE), ('drill', FLAG_TRUE)])
def test_target_agent_flag_must_match_the_transition(capsys, tmp_path, transition, value):
    cloud, document = scenario(transition)
    name = document['target']['revision']
    set_env(cloud.revisions[name], 'AGENT_MODE_ENABLED', value)
    if name == document['last_candidate']:
        cloud.service['spec']['template'] = template_of(cloud.revisions[name])
    source = cloud.revisions[document['source']['revision']]['spec']['containers'][0]['env']
    before = next(({'value': i['value']} for i in source if i['name'] == 'AGENT_MODE_ENABLED'), None)
    document['differences'] = ([] if before == value
                               else [difference('env.AGENT_MODE_ENABLED', before, value)])
    blocked(assign(capsys, tmp_path, cloud, document), 'agent_flag')


@pytest.mark.parametrize('changes', [
    {'verdict': 'BLOCK'}, {'phase': 'final'}, {'target_hash': '0' * 16}, {'binding_hash': '0' * 16}])
@pytest.mark.parametrize('transition', preflight.RECORDS)
def test_gate_records_must_pass_for_phase_revision_and_binding(capsys, tmp_path, transition, changes):
    cloud, document = scenario(transition)
    blocked(assign(capsys, tmp_path, cloud, document, records(tmp_path, document, **changes)),
            'gate_record')


def test_missing_records_and_a_failed_redis_record_block(capsys, tmp_path):
    cloud, document = scenario('to-flag-on')
    extra = records(tmp_path, document)
    blocked(assign(capsys, tmp_path, cloud, document, extra[:-2]), 'records_argument')
    (tmp_path / 'ready.json').unlink()
    blocked(assign(capsys, tmp_path, cloud, document, extra), 'gate_record')
    write(tmp_path / 'redis.json', {'verdict': 'BLOCK', 'binding': BINDING})
    blocked(assign(capsys, tmp_path, cloud, document, extra), 'redis_record')


@pytest.mark.parametrize('edit', [
    lambda m: m.pop('last_candidate'),
    lambda m: m.update(extra=1),
    lambda m: m.update(transition='rollback'),
    lambda m: m.update(last_candidate=ORIGINAL),
    lambda m: m['source'].update(image='registry.example/app:latest'),
    lambda m: m['target'].update(revision=m['source']['revision']),
    lambda m: m['differences'].append(m['differences'][0]),
    lambda m: m['differences'][0].update(field='nonsense'),
    lambda m: m.update(differences={}),
])
def test_malformed_manifest_blocks_before_any_read(capsys, tmp_path, edit):
    cloud, document = scenario('to-flag-off')
    extra = records(tmp_path, document)
    edit(document)
    blocked(assign(capsys, tmp_path, cloud, document, extra), 'manifest')
    assert cloud.commands == []


def test_manifest_with_duplicate_keys_or_open_permissions_blocks(capsys, tmp_path):
    cloud, document = scenario('to-flag-off')
    duplicated = json.dumps(document)[:-1] + ',"service":"example"}'
    blocked(run(capsys, tmp_path, 'assign', cloud, duplicated), 'manifest')
    blocked(run(capsys, tmp_path, 'assign', cloud, document, file_mode=0o644), 'manifest_permissions')
    assert cloud.commands == []


@pytest.mark.parametrize('name', [
    'STAGING_KEY', 'DATABASE_URL_APP', 'REDIS_HOST', 'REDIS_PASSWORD', 'OPENAI_API_KEY',
    'AWS_ACCESS_KEY_ID', 'AWS_SESSION_TOKEN', 'NOTION_API_TOKEN', 'EVALUATION_STORE_URL'])
def test_manifest_never_holds_a_plain_credential(capsys, tmp_path, name):
    cloud, document = scenario('to-flag-off')
    document['differences'].append(difference('env.' + name, {'value': SECRET_VALUE}, None))
    blocked(assign(capsys, tmp_path, cloud, document), 'manifest_plain_credential')


def test_token_counts_are_not_credentials():
    assert not preflight.CREDENTIAL.search('VERTEX_MAX_OUTPUT_TOKENS')


def redeploy_manifest(source, candidate, before, after):
    return manifest(source, candidate, candidate,
                    [difference('env.AGENT_MODE_ENABLED', before, after)])


def test_redeploy_replaces_a_failed_candidate_without_any_gate_record(capsys, tmp_path):
    cloud = Cloud(OFF, ON, [ON])
    document = redeploy_manifest(OFF, ON, FLAG_FALSE, FLAG_TRUE)
    assert run(capsys, tmp_path, 'redeploy', cloud, document)['verdict'] == 'PASS'
    assert ('run', 'services', 'get-iam-policy') in {tuple(c[1:4]) for c in cloud.commands}


@pytest.mark.parametrize('edit, category', [
    (lambda c: c.__init__(OFF, OFF), 'no_known_divergence'),
    (lambda c: set_env(c.service['spec']['template'], 'DATABASE_URL_OPS', {'value': SECRET_VALUE}),
     'inherited_ops_plain_value'),
    (lambda c: c.service['spec']['template']['spec']['containers'][0].update(command=['x']),
     'inherited_process_override'),
    (lambda c: set_env(c.service['spec']['template'], 'WEB_CONCURRENCY', {'value': '4'}),
     'inherited_process_override'),
    (lambda c: [c.service['status']['traffic'].append({'revisionName': ORIGINAL, 'tag': 'old'})],
     'reachable_revisions'),
    (split, 'traffic'),
    (lambda c: c.service['spec']['traffic'][0].update(latestRevision=True), 'traffic_follows_latest'),
    (lambda c: set_env(c.service['spec']['template'], 'UNKNOWN', {'value': 'x'}), 'template'),
    (lambda c: setattr(c, 'fail', ('services', 'get-iam-policy')), 'read'),
])
def test_redeploy_keeps_every_other_protection(capsys, tmp_path, edit, category):
    cloud = Cloud(OFF, ON, [ON])
    edit(cloud)
    blocked(run(capsys, tmp_path, 'redeploy', cloud, redeploy_manifest(OFF, ON, FLAG_FALSE, FLAG_TRUE)),
            category)


def test_redeploy_and_verify_refuse_records_and_a_transition(capsys, tmp_path):
    cloud, document = scenario('to-flag-off')
    for mode in ('redeploy', 'verify'):
        blocked(run(capsys, tmp_path, mode, cloud, document), 'manifest')
        blocked(run(capsys, tmp_path, mode, cloud, document, records(tmp_path, document)),
                'records_argument')


def test_verify_after_a_rollback_accepts_the_expected_template_difference(capsys, tmp_path):
    document = manifest(ON, OFF, ON, [difference('env.AGENT_MODE_ENABLED', FLAG_TRUE, FLAG_FALSE)])
    assert run(capsys, tmp_path, 'verify', Cloud(OFF, ON), document)['verdict'] == 'PASS'


def test_verify_accepts_a_template_from_a_third_revision(capsys, tmp_path):
    document = manifest(OFF, ORIGINAL, ON, [difference('env.AGENT_MODE_ENABLED', FLAG_FALSE, None)])
    assert run(capsys, tmp_path, 'verify', Cloud(ORIGINAL, ON), document)['verdict'] == 'PASS'


@pytest.mark.parametrize('edit, category', [
    (lambda c: c.__init__(ON, ON), 'traffic'),
    (split, 'traffic'),
    (lambda c: c.service['spec']['traffic'][0].update(latestRevision=True), 'traffic_follows_latest'),
    (lambda c: set_env(c.revisions[OFF], 'EXTRA', {'value': 'x'}), 'undeclared_difference'),
    (lambda c: c.revisions[OFF]['status'].update(imageDigest=IMAGE_OLD), 'image'),
    (lambda c: set_env(c.service['spec']['template'], 'EXTRA', {'value': 'x'}), 'template'),
    (lambda c: setattr(c, 'fail', ('revisions', 'describe')), 'read'),
])
def test_verify_exits_non_zero_on_each_failure(capsys, tmp_path, edit, category):
    cloud = Cloud(OFF, ON)
    edit(cloud)
    document = manifest(ON, OFF, ON, [difference('env.AGENT_MODE_ENABLED', FLAG_TRUE, FLAG_FALSE)])
    blocked(run(capsys, tmp_path, 'verify', cloud, document), category)


def test_manifest_inside_the_repository_is_refused(capsys, monkeypatch, tmp_path):
    cloud, document = scenario('to-flag-off')
    monkeypatch.setattr(preflight, 'REPOSITORY', tmp_path)
    blocked(run(capsys, tmp_path, 'assign', cloud, document), 'manifest_location')


def test_bad_arguments_block_with_status_one(capsys):
    with pytest.raises(SystemExit) as exit_info:
        preflight.main(['assign'])
    assert exit_info.value.code == 1
    assert json.loads(capsys.readouterr().out)['verdict'] == 'BLOCK'


@pytest.mark.parametrize('script, category', [
    ('print(\'{"a": 1}\')', None), ('import sys; sys.exit(3)', 'read'), ('print("[]")', 'read'),
    ('print("not json")', 'read')])
def test_gcloud_runs_without_shell_or_logging(monkeypatch, tmp_path, script, category):
    seen = tmp_path / 'seen'
    stand_in = tmp_path / 'gcloud'
    stand_in.write_text(
        f'#!{sys.executable}\nimport json, os, sys\n'
        f'open({str(seen)!r}, "w").write(json.dumps([sys.argv[1:], '
        'os.environ["CLOUDSDK_CORE_LOG_HTTP"], os.environ["CLOUDSDK_CORE_DISABLE_FILE_LOGGING"]]))\n'
        + script + '\n')
    stand_in.chmod(stand_in.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv('PATH', f'{tmp_path}{os.pathsep}{os.environ["PATH"]}')
    arguments = preflight.gcloud_arguments(TARGET, 'services', 'describe', '$(touch x)')
    if category:
        with pytest.raises(preflight.Block, match=category):
            preflight.run_gcloud(arguments)
    else:
        assert preflight.run_gcloud(arguments) == {'a': 1}
    received, log_http, disable_file = json.loads(seen.read_text())
    assert received == arguments[1:]
    assert (log_http, disable_file) == ('false', 'true')


def test_runbook_keeps_the_emergency_rollback_independent():
    runbook = (ROOT / 'docs/agent-runtime-activation.md').read_text()
    section = runbook.split('## Emergency rollback', 1)[1].split('\n## ', 1)[0]
    commands = re.findall(r'```bash\n(.*?)```', section, re.S)
    assert len(commands) == 1
    assert 'update-traffic' in commands[0] and '--to-revisions=' in commands[0]
    assert 'traffic_preflight' not in commands[0] and 'manifest' not in commands[0].lower()
    text = ' '.join(runbook.split())
    assert 'make no further service change other than an emergency rollback' in text
    assert 'until the first `to-flag-off` PASS' in text
    assert 'traffic_preflight' not in (ROOT / 'scripts/agent_ops/log_gate.py').read_text()
