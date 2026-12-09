"""Runs HTTP contract on SQLite and PostgreSQL authorities."""
from datetime import timedelta
import copy
import json
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.encoders import jsonable_encoder
from fastapi.testclient import TestClient
import pytest

import deps
import lab_artifacts as ledger
import lab_run_store as store
from lab_canonical import graph_digest
from routers import lab_router, lab_runs
from test_lab_evaluate import case
from test_lab_run_store import authority, lab_prepared_dsns  # noqa: F401 -- PostgreSQL twin
from test_lab_corpus_executor import private_pg, installed, installed_template, kernel_filter, lane as producer_lane  # noqa: F401

EVENT_WAIT_S = 30  # hang guard only; every wait below is on a real event, never a timing claim


@pytest.fixture(scope="module")
def lab_app():
    """One constant router mount per module; per-case state lives in ``rig``."""
    app = FastAPI()
    app.include_router(lab_router.router)
    return app


@pytest.fixture(scope="module")
def lab_http(lab_app):
    """One TestClient lifespan per module; per-case overrides are isolated in ``rig``."""
    with TestClient(lab_app, raise_server_exceptions=False) as http:
        yield http


@pytest.fixture(scope="module")
def _default_case():
    return case()


@pytest.fixture
def rig(authority, monkeypatch, lab_app, lab_http, _default_case):
    monkeypatch.setenv("LEAF_LAB_STORE", store.store_mode())
    monkeypatch.setenv("LEAF_LAB_SURFACE_ENABLED", "1")
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    monkeypatch.setenv("LEAF_BUILD_REVISION", "abc1234")
    monkeypatch.delenv("LEAF_ENTITLEMENTS_FILE", raising=False)
    monkeypatch.setattr(deps, "effective_tools_with_provenance", lambda tenant: [])
    graph, registry = copy.deepcopy(_default_case)
    projection_registry_for = lab_runs.lab_tool_manifests.registry_for
    monkeypatch.setattr(lab_runs.lab_tool_manifests, "registry_for", lambda tenant: registry)
    artifact = ledger.save(authority, "doc", graph, None, "member")
    context = deps.TenantContext(authority, tier="hosted_pro", subject="run-actor")
    app = lab_app
    assert not app.dependency_overrides, "a prior case leaked a dependency override"
    # setitem undo removes the entry even after a case assigns a different override.
    monkeypatch.setitem(app.dependency_overrides, deps.require_tenant, lambda: context)
    prior = store.paused()
    yield SimpleNamespace(http=lab_http, tenant=authority, context=context, app=app,
                          graph=graph, registry=registry, artifact=artifact,
                          projection_registry_for=projection_registry_for)
    store.set_paused(prior, "", "test")


def create(rig):
    return rig.http.post("/api/lab/runs", json={"doc_id": "doc", "graph_revision": 1})


def test_corpus_manifest_is_normal_compilable_and_drawing_free(monkeypatch):
    import lab_tool_manifests
    from lab_evaluate import admit_graph
    monkeypatch.setenv('LEAF_LAB_TOOL_NODES', '1')
    manifest, trusted = lab_tool_manifests.corpus_capability()
    assert trusted.execution_class == 'worker'
    assert 'drawing' not in manifest['settings_schema']['properties']
    material = {'material_id': '11111111-2222-4333-8444-555555555555',
                'sha256': 'a' * 64, 'byte_size': 100}
    graph = {'schema': 'leaf.lab-graph.v1', 'blocks': [{
        'id': 'corpus-evaluator-1', 'registry': {'id': manifest['id'],
            'version': manifest['version']['semver'], 'code_sha256': manifest['version']['code_sha256']},
        'settings': {'project_id': material['material_id'], 'corpus': material, 'suite': material}}],
        'pipes': [], 'outputs': {}}
    assert admit_graph(graph, {'corpus-evaluator@1.0.0': manifest})
    graph['blocks'][0]['settings']['parameters'] = {'child_min_k': [1], 'min_select_tickets': 0,
                                                  'draws': 10, 'seed': 7}
    assert admit_graph(graph, {'corpus-evaluator@1.0.0': manifest})
    from lab_evaluate import GraphRefused
    valid = copy.deepcopy(graph)
    for parameters in ({'draws': 0}, {'draws': True}, {'seed': -1}, {'child_min_k': []},
                       {'child_min_k': [1] * 17}, {'min_select_tickets': 6000001}, {'unknown': 1}):
        invalid = copy.deepcopy(valid)
        invalid['blocks'][0]['settings']['parameters'] = parameters
        with pytest.raises(GraphRefused, match='lab_graph_invalid_settings'):
            admit_graph(invalid, {'corpus-evaluator@1.0.0': manifest})
    invalid = copy.deepcopy(valid)
    invalid['pipes'] = [{'from': {'node': 'corpus-evaluator-1', 'port': 'result'},
                         'to': {'node': 'corpus-evaluator-1', 'port': 'missing'}}]
    with pytest.raises(GraphRefused, match='lab_graph_bad_port'):
        admit_graph(invalid, {'corpus-evaluator@1.0.0': manifest})
    assert graph == valid


@pytest.fixture
def manifest_only_rig(rig, monkeypatch):
    with monkeypatch.context() as scoped:
        import lab_corpus_executor as corpus
        lab_runs.platform_link._ensure_platform_package()
        from leaf_platform import project_lifecycle, project_reference_materials
        scoped.setattr(lab_runs.lab_tool_nodes, 'enabled', lambda: True)
        scoped.setattr(corpus, 'require_executor', lambda: None)
        rig.context.org_id = rig.tenant
        rig.context.authority_resolved = True
        binding = SimpleNamespace(platform_tenant_id=rig.tenant, binding_id='manifest-reader')

        def resolve(provider, subject):
            assert (provider, subject) == ('auth0', 'run-actor')
            return binding

        scoped.setattr(lab_runs.platform_link, 'platform_store', lambda: SimpleNamespace(
            resolve_active_identity_binding=resolve))
        project = '11111111-2222-4333-8444-555555555555'
        reads = []
        state = {'revoked': False}

        def role(tenant, target, actor, *, write):
            reads.append((str(tenant), str(target), actor, write))
            if state['revoked']:
                raise project_lifecycle.LifecycleForbidden('synthetic revoked membership')

        def unneeded(*args, **kwargs):
            raise AssertionError('Manifest hydration must not depend on full project/material discovery')

        scoped.setattr(project_lifecycle, 'require_project_role', role)
        scoped.setattr(lab_runs.platform_link, 'platform_db', unneeded)
        scoped.setattr(project_reference_materials, 'list_materials', unneeded)
        yield SimpleNamespace(rig=rig, project=project, binding=binding, state=state, reads=reads,
                               materials=project_reference_materials, patch=scoped)


def test_manifest_only_skips_unneeded_catalog_discovery(manifest_only_rig):
    lane = manifest_only_rig
    response = lane.rig.http.get('/api/lab/runs/corpus-options', params={
        'project_id': lane.project, 'manifest_only': 'true'})
    assert response.status_code == 200, response.text
    manifest = lab_runs.lab_tool_manifests.corpus_capability()[0]
    assert response.json() == {'manifest': manifest, 'projects': [], 'materials': [], 'limited': False}
    assert 'parameters' in manifest['settings_schema']['properties']
    assert lane.reads == [(lane.rig.tenant, lane.project, 'manifest-reader', False)]


@pytest.mark.parametrize('refusal', ['authority', 'binding', 'project', 'missing-project', 'tier'])
def test_manifest_only_retains_current_admission(manifest_only_rig, refusal):
    lane = manifest_only_rig
    params = {'project_id': lane.project, 'manifest_only': 'true'}
    if refusal == 'authority':
        lane.rig.context.authority_resolved = False
    elif refusal == 'binding':
        lane.binding.platform_tenant_id = 'foreign-tenant'
    elif refusal == 'project':
        lane.state['revoked'] = True
    elif refusal == 'missing-project':
        params.pop('project_id')
    else:
        lane.rig.context.tier = 'free'
    response = lane.rig.http.get('/api/lab/runs/corpus-options', params=params)
    assert response.status_code == (403 if refusal == 'tier' else 422), response.text
    if refusal == 'project':
        assert response.json() == {'detail': 'lab_corpus_project_refused'}
    elif refusal == 'missing-project':
        assert response.json() == {'detail': 'lab_corpus_project_required'}
    elif refusal != 'tier':
        assert response.json() == {'detail': 'lab_corpus_authority_required'}


def test_manifest_only_keeps_default_full_picker(manifest_only_rig):
    from contextlib import contextmanager
    lane = manifest_only_rig

    class Cursor:
        def execute(self, statement, arguments):
            assert 'FROM projects' in statement
            assert arguments == (lane.rig.tenant,)

        def fetchall(self):
            return [{'project_id': lane.project, 'name': 'Synthetic project'}]

    @contextmanager
    def cursor():
        yield Cursor()

    lane.patch.setattr(lab_runs.platform_link, 'platform_db', lambda: SimpleNamespace(cursor=cursor))
    material = {'material_id': 'synthetic-material', 'name': 'Original corpus'}

    def materials(tenant, project, actor):
        assert (tenant, str(project), actor) == (lane.rig.tenant, lane.project, 'manifest-reader')
        return {'materials': [material]}

    lane.patch.setattr(lane.materials, 'list_materials', materials)
    response = lane.rig.http.get('/api/lab/runs/corpus-options', params={'project_id': lane.project})
    assert response.status_code == 200, response.text
    assert response.json()['projects'] == [{'project_id': lane.project, 'name': 'Synthetic project'}]
    assert response.json()['materials'] == [material]


@pytest.mark.parametrize('parent_number', [5, 5.0])
def test_corpus_policy_compiles_saved_parameters_without_roundtripping_parent_numbers(rig, monkeypatch, parent_number):
    import hashlib
    import uuid
    import lab_corpus_executor as corpus
    import lab_tool_manifests
    monkeypatch.setenv('LEAF_LAB_TOOL_NODES', '1')
    manifest, _ = lab_tool_manifests.corpus_capability()
    registry = {'corpus-evaluator@1.0.0': manifest}
    monkeypatch.setattr(lab_tool_manifests, 'registry_for', lambda tenant: registry)
    suite = {'schema': 'leafhft.block-suite.v1', 'symbol': 'SYNTHETIC',
        'parent_policy': {'min_k': 2, 'edge_threshold_cents': parent_number},
        'child_min_k': [1], 'blocks': {'null.identity': [{}]},
        'min_select_tickets': 100, 'draws': 10, 'seed': 7}
    raw = json.dumps(suite).encode()
    material = {'material_id': str(uuid.uuid4()), 'sha256': hashlib.sha256(raw).hexdigest(), 'byte_size': len(raw)}
    graph = {'schema': 'leaf.lab-graph.v1', 'blocks': [{
        'id': 'evaluation', 'registry': {'id': manifest['id'], 'version': manifest['version']['semver'],
                                       'code_sha256': manifest['version']['code_sha256']},
        'settings': {'project_id': str(uuid.uuid4()), 'corpus': material, 'suite': material,
                     'parameters': {'min_select_tickets': 0}}}], 'pipes': [], 'outputs': {}}
    artifact = ledger.save(rig.tenant, 'policy-document', graph, None, 'member')
    authority = {'tenant_id': rig.tenant, 'project_id': graph['blocks'][0]['settings']['project_id'],
        'doc_id': 'policy-document', 'graph_revision': 1, 'graph_sha256': artifact['sha256']}
    policy = corpus.compile_policy(authority, 'evaluation', graph['blocks'][0]['settings'])
    assert corpus.validate_policy(policy) == policy
    effective = json.loads(corpus.compiled_suite(raw, policy))
    assert effective['min_select_tickets'] == 0
    assert effective['parent_policy'] == suite['parent_policy']
    assert type(effective['parent_policy']['edge_threshold_cents']) is type(parent_number)
    assert json.loads(raw) == suite
    assert policy['parameters'] == {'min_select_tickets': 0}
    edited = copy.deepcopy(graph)
    edited['blocks'][0]['settings']['parameters']['min_select_tickets'] = 1
    revised = ledger.save(rig.tenant, 'policy-document', edited, 1, 'member')
    next_authority = dict(authority, graph_revision=2, graph_sha256=revised['sha256'])
    next_policy = corpus.compile_policy(next_authority, 'evaluation', edited['blocks'][0]['settings'])
    assert policy['digest'] != next_policy['digest']
    with pytest.raises(ValueError, match='settings mismatch'):
        corpus.compile_policy(authority, 'evaluation', edited['blocks'][0]['settings'])
    tampered = copy.deepcopy(policy)
    tampered['parameters']['min_select_tickets'] = 1
    with pytest.raises(ValueError, match='digest mismatch'):
        corpus.validate_policy(tampered)
    with pytest.raises(ValueError, match='parent mismatch'):
        corpus.compiled_suite(raw + b' ', policy)


@pytest.fixture
def corpus_join(producer_lane, private_pg, monkeypatch):
    import os
    from pathlib import Path
    import sys
    import uuid
    from concurrent.futures import ThreadPoolExecutor
    import lab_tool_manifests
    import lab_tool_nodes
    import lab_corpus_executor as corpus
    real_command = corpus._command
    def observed_command(stage):
        if sys.platform == 'linux':
            status = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines()
                          if ':' in line)
            identity = {'euid': os.geteuid(), **{key: status.get(key, '').strip()
                for key in ('CapEff', 'CapPrm', 'CapInh', 'CapAmb', 'NoNewPrivs')}}
            print('L03_LINUX_PREREQUISITE ' + json.dumps(identity, sort_keys=True), flush=True)
        try:
            return real_command(stage)
        except ValueError as exc:
            reason = ('unprivileged_identity' if str(exc) ==
                'Corpus execution requires an unprivileged app identity.' else 'other_prerequisite')
            print('L03_PRE_POPEN_REFUSED type=ValueError reason=' + reason, flush=True)
            raise
    monkeypatch.setattr(corpus, '_command', observed_command)
    context, jobs, _, _, _ = producer_lane
    for name in ('LEAF_LAB_STORE', 'LEAF_LAB_RUN_STORE'):
        monkeypatch.setenv(name, 'postgres')
    monkeypatch.setenv('LEAF_LAB_TOOL_NODES', '1')
    monkeypatch.setenv('LEAF_BUILD_REVISION', 'corpus-join-proof')
    monkeypatch.setattr(deps, 'effective_tools_with_provenance', lambda tenant: [])
    with private_pg.cursor() as cur:
        cur.execute('SELECT external_subject FROM identity_bindings WHERE binding_id=%s', (context['actor_id'],))
        subject = cur.fetchone()['external_subject']
    tenant = deps.TenantContext(context['tenant_id'], org_id=context['org_id'], tier='hosted_pro',
                                subject=subject, authority_resolved=True)
    manifest, _ = lab_tool_manifests.corpus_capability()
    graph = {'schema': 'leaf.lab-graph.v1', 'blocks': [{
        'id': 'corpus-evaluator-1', 'registry': {'id': manifest['id'],
            'version': manifest['version']['semver'], 'code_sha256': manifest['version']['code_sha256']},
        'settings': {key: context[key] for key in ('project_id', 'corpus', 'suite')}}],
        'pipes': [], 'outputs': {'evaluation': {'node': 'corpus-evaluator-1', 'port': 'result'}}}
    doc_id = 'corpus-' + uuid.uuid4().hex
    artifact = ledger.save(str(tenant), doc_id, graph, None, subject)
    pool = ThreadPoolExecutor(max_workers=1)
    monkeypatch.setitem(jobs._executors, jobs.LANE_SLOW, pool)
    app = FastAPI()
    app.include_router(lab_runs.router)
    app.dependency_overrides[deps.require_tenant] = lambda: tenant
    with TestClient(app, raise_server_exceptions=False) as http:
        yield SimpleNamespace(context=context, jobs=jobs, tenant=tenant, graph=graph,
            manifest=manifest, doc_id=doc_id, artifact=artifact, http=http, db=private_pg)
    for row in jobs.list_jobs(str(tenant), 200):
        if row['status'] not in jobs.TERMINAL:
            jobs.mark_job_closed(row['job_id'])
    pool.shutdown(wait=True)


def corpus_admit(lane):
    from test_lab_run_store import intent_id
    body = {'doc_id': lane.doc_id, 'graph_revision': 1, 'submission_id': intent_id()}
    response = lane.http.post('/api/lab/runs', json=body)
    assert response.status_code == 202, response.text
    return response.json()['run_id'], body


def test_corpus_submit_and_reconcile_do_not_wait_for_payload_reader(corpus_join, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    import lab_corpus_executor as corpus
    from test_lab_run_store import intent_id

    lane = corpus_join
    release = threading.Event()
    called = threading.Event()
    def blocked(context):
        called.set()
        release.wait(EVENT_WAIT_S)
        raise AssertionError('submission fetched private originals')
    monkeypatch.setattr(corpus, 'read_sources', blocked)
    body = {'doc_id': lane.doc_id, 'graph_revision': 1, 'submission_id': intent_id()}
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            response = pool.submit(lane.http.post, '/api/lab/runs', json=body).result(timeout=5)
            assert response.status_code == 202, response.text
            body['reconcile_only'] = True
            recovered = pool.submit(lane.http.post, '/api/lab/runs', json=body).result(timeout=5)
            assert recovered.status_code == 202, recovered.text
            assert recovered.json() == response.json()
            assert not called.is_set()
        finally:
            release.set()


def corpus_adapter(lane, run_id, owner='corpus-worker'):
    import lab_tool_nodes
    row = store.get(str(lane.tenant), run_id)
    lease = store.claim(str(lane.tenant), run_id, owner, 30,
                        build_revision='corpus-join-proof', color='active')
    assert lease
    args = (str(lane.tenant), run_id, owner, lease['fence'])
    adapter = lab_tool_nodes.ToolNodeAdapter(str(lane.tenant), run_id, cancelled=lambda: False,
        corpus_authority=store.corpus_authority(row),
        corpus_owned=lambda: store.owns_corpus_run(*args),
        corpus_requested=lambda: store.cancel_requested(str(lane.tenant), run_id),
        corpus_cancel=lambda block, job, deadline: store.cancel_corpus_job(*args, block, job, deadline=deadline))
    return row, lease, adapter


def corpus_failure_diagnostic(errors, children, stderr):
    """Fixed categories only; raw child output and exception text stay private."""
    reasons = {
        'Pinned corpus evaluator did not produce a bounded result.': 'bounded_result_absent',
        'Corpus result identity mismatch.': 'result_identity',
        'Corpus attempt lost its lease or execution budget.': 'lease_or_budget',
        'Corpus terminal identity mismatch.': 'terminal_identity',
    }
    allowed_types = {'CorpusStopped', 'ValueError', 'PermissionError', 'FileNotFoundError',
                     'OSError', 'TimeoutError', 'RuntimeError'}
    stderr.seek(0, 2)
    size = stderr.tell()
    stderr.seek(0)
    prefix = stderr.read(8192)
    signals = []
    if (b'setpriv' in prefix and b'--seccomp-filter' in prefix
            and any(token in prefix for token in (b'unrecognized option', b'invalid option'))):
        signals.append('setpriv_seccomp_option_unavailable')
    for token, label in ((b'PermissionError', 'permission_error'),
                         (b'Permission denied', 'permission_denied'),
                         (b'ModuleNotFoundError', 'module_missing'),
                         (b'ImportError', 'import_error'),
                         (b'MemoryError', 'memory_error'),
                         (b'Bad system call', 'syscall_denied'),
                         (b'Operation not permitted', 'operation_not_permitted')):
        if token in prefix:
            signals.append(label)
    return {'exceptions_total': len(errors), 'exceptions': [
        {'type': type(error).__name__ if type(error).__name__ in allowed_types else 'Other',
         'reason': reasons.get(str(error), 'unclassified')} for error in errors[:4]],
        'children_total': len(children),
        'child_returncodes': [process.poll() for process in children[:4]],
        'stderr_bytes': size, 'stderr_truncated': size > len(prefix), 'stderr_signals': signals}


def test_corpus_normal_compiled_run_actual_producer_and_recovery(corpus_join, monkeypatch):
    from functools import partial
    import tempfile
    import lab_corpus_executor as corpus
    import lab_tool_manifests
    from lab_evaluate import evaluate_graph
    lane = corpus_join
    run_id, body = corpus_admit(lane)
    jobs_url = f'/api/lab/runs/{run_id}/corpus-jobs'
    before = lane.http.get(jobs_url)
    assert before.status_code == 200, before.text
    assert before.json()['blocks'][0]['status'] == 'not submitted'
    assert before.json()['blocks'][0]['job_id'] is None
    body['reconcile_only'] = True
    assert lane.http.post('/api/lab/runs', json=body).json()['run_id'] == run_id
    row, lease, adapter = corpus_adapter(lane, run_id)
    authority = store.corpus_authority(row)
    assert authority['actor_id'] == lane.context['actor_id']
    assert authority['project_id'] == lane.context['project_id']
    options = dict(tool_adapter=adapter, trusted_lookup=partial(lab_tool_manifests.trusted_for, str(lane.tenant)))
    registry = lab_tool_manifests.registry_for(str(lane.tenant))
    errors, children = [], []
    real_run, real_popen = corpus.run, corpus.subprocess.Popen
    def observed_run(*args, **kwargs):
        try:
            return real_run(*args, **kwargs)
        except Exception as exc:
            errors.append(exc)
            raise
    with tempfile.TemporaryFile(mode='w+b') as child_errors, monkeypatch.context() as observed:
        def start(*args, **kwargs):
            kwargs['stderr'] = child_errors
            process = real_popen(*args, **kwargs)
            children.append(process)
            return process
        observed.setattr(corpus, 'run', observed_run)
        observed.setattr(corpus.subprocess, 'Popen', start)
        result = evaluate_graph(lane.graph, registry, **options)
        value = result['values']['corpus-evaluator-1']['result']
        if value.error:
            print('L03_CORPUS_FAILURE ' + json.dumps(
                corpus_failure_diagnostic(errors, children, child_errors), sort_keys=True), flush=True)
        assert not value.error, value.error
    projected = json.loads(value.data)
    assert projected['row_count'] == 6001 and projected['run_id'] == run_id
    assert projected['context']['suite'] == lane.context['suite']
    assert projected['doc_id'] == lane.doc_id and projected['graph_sha256'] == lane.artifact['sha256']
    policy = projected['policy']
    assert policy['schema'] == corpus.POLICY_SCHEMA and policy['version'] == 1
    assert policy['digest'] == projected['policy_digest']
    assert policy['parent_suite_sha256'] == lane.context['suite']['sha256']
    assert policy['lineage'] == {key: authority[key] for key in
        ('tenant_id', 'project_id', 'doc_id', 'graph_revision', 'graph_sha256')}
    jobs = lane.http.get(jobs_url)
    assert jobs.status_code == 200, jobs.text
    assert jobs.headers['cache-control'] == 'no-store'
    assert jobs.json()['source'] == {
        'run_id': run_id, 'graph_revision': lane.artifact['revision'],
        'graph_sha256': lane.artifact['sha256'], 'input_digest': row['input_digest'],
    }
    job = jobs.json()['blocks'][0]
    assert job['block_id'] == 'corpus-evaluator-1'
    assert (job['job_id'], job['status'], job['attempt']) == (projected['job_id'], 'completed', projected['attempt'])
    assert job['inputs']['corpus_sha256'] == lane.context['corpus']['sha256']
    assert job['inputs']['suite_sha256'] == lane.context['suite']['sha256']
    durable = lane.jobs.get_job(projected['job_id'])['result']['result']
    assert projected['evaluation'] == durable['result']
    assert projected['reasons'] == durable['result']['reasons']
    assert projected['evaluation']['candidates']
    assert projected['evaluation']['chosen'] is None
    assert projected['evaluation']['confirm_report'] is None
    assert projected['verdict'] == 'no_candidate'
    assert len(value.data.encode()) <= corpus.MAX_EVIDENCE_BYTES
    again = evaluate_graph(lane.graph, registry, **options)
    assert json.loads(again['values']['corpus-evaluator-1']['result'].data)['job_id'] == projected['job_id']
    assert len([job for job in lane.jobs.list_jobs(str(lane.tenant), 200)
                if job['idempotency_key'] == f'lab:{run_id}:corpus-evaluator-1:corpus:v1']) == 1
    lane.db.assert_schema_current()
    with lane.db.cursor() as cur:
        cur.execute("SELECT data_type FROM information_schema.columns WHERE table_name='lab_runs' "
                    "AND column_name='corpus_authority_json'")
        assert cur.fetchone()['data_type'] == 'jsonb'


def test_corpus_graph_edits_drive_real_evaluation_and_keep_prior_evidence(corpus_join):
    from functools import partial
    import lab_corpus_executor as corpus
    import lab_tool_manifests
    from lab_evaluate import GraphRefused, admit_graph, evaluate_graph, export_value
    lane = corpus_join
    registry = lab_tool_manifests.registry_for(str(lane.tenant))
    run_id, _ = corpus_admit(lane)
    row, lease, adapter = corpus_adapter(lane, run_id)
    authority = store.corpus_authority(row)
    lookup = partial(lab_tool_manifests.trusted_for, str(lane.tenant))
    first = evaluate_graph(lane.graph, registry, tool_adapter=adapter, trusted_lookup=lookup)
    first_value = first['values']['corpus-evaluator-1']['result']
    assert not first_value.error, first_value.error
    original = json.loads(first_value.data)
    assert store.append_events(str(lane.tenant), run_id, 'corpus-worker', lease['fence'], [
        {'kind': 'value', 'block_id': 'corpus-evaluator-1', 'payload': {'result': export_value(first_value)}}])

    edited = copy.deepcopy(lane.graph)
    edited['blocks'][0]['settings']['parameters'] = {'min_select_tickets': 0}
    artifact = ledger.save(str(lane.tenant), lane.doc_id, edited, 1, lane.tenant.subject)
    response = lane.http.post('/api/lab/runs', json={'doc_id': lane.doc_id, 'graph_revision': 2})
    assert response.status_code == 202, response.text
    edited_id = response.json()['run_id']
    _, _, edited_adapter = corpus_adapter(lane, edited_id, owner='edited-worker')
    evaluated = evaluate_graph(edited, registry, tool_adapter=edited_adapter, trusted_lookup=lookup)
    value = evaluated['values']['corpus-evaluator-1']['result']
    assert not value.error, value.error
    current = json.loads(value.data)
    assert current['policy_digest'] != original['policy_digest']
    assert current['policy']['parameters'] == {'min_select_tickets': 0}
    assert current['policy']['lineage']['graph_revision'] == 2
    assert current['policy']['lineage']['graph_sha256'] == artifact['sha256']
    assert current['policy']['parent_suite_sha256'] == original['policy']['parent_suite_sha256']
    assert current['evaluated_suite_sha256'] != original['evaluated_suite_sha256']
    assert current['rows_sha256'] == original['rows_sha256']
    assert original['evaluation']['chosen'] is None
    assert current['evaluation']['chosen'] is not None
    confirmation = current['evaluation']['confirm_report']
    assert current['verdict'] == 'fail' and confirmation['verdict'] == 'insufficient'
    assert {'select', 'confirm'} <= set(confirmation['child'])
    assert {'parent', 'child'} == set(confirmation['calibration'])
    assert 'paired_ci95_c' in confirmation['confirm_comparison']
    durable = lane.jobs.get_job(current['job_id'])['result']['result']
    assert current['evaluation'] == durable['result']
    assert current['context']['policy'] == current['policy']
    assert len(value.data.encode()) <= corpus.MAX_EVIDENCE_BYTES
    with pytest.raises(ValueError, match='settings mismatch'):
        corpus.compile_policy(authority, 'corpus-evaluator-1', edited['blocks'][0]['settings'])
    bad_policy = copy.deepcopy(current['policy'])
    bad_policy['parameters']['min_select_tickets'] = 1
    with pytest.raises(ValueError, match='digest mismatch'):
        corpus.validate_policy(bad_policy)
    with pytest.raises(ValueError, match='parent mismatch'):
        corpus.compiled_suite(b'{}', current['policy'])
    tampered = copy.deepcopy(durable)
    tampered['evaluated_suite_sha256'] = original['evaluated_suite_sha256']
    with pytest.raises(ValueError, match='terminal identity mismatch'):
        corpus.validate_result(current['context'], current['job_id'], durable['worker_id'], durable['attempt'], tampered)

    for invalid in ('parameter', 'connection'):
        draft = copy.deepcopy(edited)
        if invalid == 'parameter':
            draft['blocks'][0]['settings']['parameters']['draws'] = 0
        else:
            draft['pipes'] = [{'from': {'node': 'corpus-evaluator-1', 'port': 'result'},
                               'to': {'node': 'corpus-evaluator-1', 'port': 'missing'}}]
        with pytest.raises(GraphRefused):
            admit_graph(draft, registry)
    assert ledger.get(str(lane.tenant), lane.doc_id)['graph'] == edited
    response = lane.http.get(f'/api/lab/runs/{run_id}/events', params={'after_seq': -1})
    assert response.status_code == 200
    retained = json.loads(response.json()['events'][0]['payload']['result']['data'])
    assert retained == original


def test_corpus_picker_lists_real_named_project_materials_and_refuses_client_actor(corpus_join):
    lane = corpus_join
    response = lane.http.get('/api/lab/runs/corpus-options', params={'project_id': lane.context['project_id']})
    assert response.status_code == 200, response.text
    assert any(project['name'] == 'Synthetic corpus' for project in response.json()['projects'])
    assert {material['name'] for material in response.json()['materials']} == {'synthetic.jsonl.gz', 'suite.json'}
    response = lane.http.post('/api/lab/runs', json={'doc_id': lane.doc_id, 'graph_revision': 1, 'actor_id': lane.context['actor_id']})
    assert response.status_code == 422


def test_corpus_revoked_actor_refused_before_execution_and_after_restart(corpus_join):
    lane = corpus_join
    run_id, _ = corpus_admit(lane)
    with lane.db.transaction() as conn:
        conn.execute("UPDATE identity_bindings SET status='revoked',revoked_at=NOW() WHERE binding_id=%s", (lane.context['actor_id'],))
    assert lane.http.post('/api/lab/runs', json={'doc_id': lane.doc_id, 'graph_revision': 1}).status_code == 422
    _, _, adapter = corpus_adapter(lane, run_id)
    trusted = lab_runs.lab_tool_manifests.corpus_capability()[1]
    output = adapter('corpus-evaluator-1', trusted, lane.manifest, {}, lane.graph['blocks'][0]['settings'], deadline_s=5)
    assert 'error' in output
    assert not lane.jobs.list_jobs(str(lane.tenant), 200)


@pytest.mark.parametrize('reason', ['cancel', 'deadline'])
def test_corpus_closed_intent_waits_actual_reap_not_generic_terminal(corpus_join, monkeypatch, reason):
    from concurrent.futures import ThreadPoolExecutor
    import subprocess
    import sys
    import threading
    import time
    import lab_corpus_executor as corpus
    from lab_evaluate import RunCancelled, RunBudgetExceeded
    lane = corpus_join
    run_id, _ = corpus_admit(lane)
    _, lease, adapter = corpus_adapter(lane, run_id)
    deadline_started = [None]
    if reason == 'deadline':
        # Exercise expiry after a real child starts, not during job admission.
        adapter.monotonic = lambda: (0.0 if deadline_started[0] is None
            else 1.0 + time.monotonic() - deadline_started[0])
    children, stages = [], []
    reaped, acknowledge = threading.Event(), threading.Event()
    started = threading.Event()
    # Raised once the adapter re-reads the real cleanup store AFTER the generic
    # terminal callback, finds no receipt, and reaches its next cleanup wait.
    terminal_posted, rechecked, cleanup_waiting = threading.Event(), threading.Event(), threading.Event()
    real_popen, terminate = subprocess.Popen, corpus._terminate
    real_cleanup, real_sleep = lane.jobs.corpus_cleanup, adapter.sleep
    def start(argv, **kwargs):
        stages.append(kwargs['cwd'])
        child = real_popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)'], **kwargs)
        children.append(child)
        started.set()
        return child
    def observed_cleanup(job_id, tenant):
        posted = terminal_posted.is_set()
        receipt = real_cleanup(job_id, tenant)
        if posted and not receipt:
            rechecked.set()
        return receipt
    def observed_sleep(seconds):
        if rechecked.is_set():
            cleanup_waiting.set()
        return real_sleep(seconds)
    assert lane.jobs is sys.modules['jobs']  # the module the adapter's cleanup loop reads
    monkeypatch.setattr(lane.jobs, 'corpus_cleanup', observed_cleanup)
    adapter.sleep = observed_sleep
    def held_cleanup(child):
        terminate(child)
        reaped.set()
        assert acknowledge.wait(EVENT_WAIT_S)
    monkeypatch.setattr(corpus.subprocess, 'Popen', start)
    monkeypatch.setattr(corpus, '_terminate', held_cleanup)
    trusted = lab_runs.lab_tool_manifests.corpus_capability()[1]
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            future = pool.submit(adapter, 'corpus-evaluator-1', trusted, lane.manifest, {},
                lane.graph['blocks'][0]['settings'], deadline_s=0.3 if reason == 'deadline' else 30)
            # Wake on child startup or on early adapter completion (errors surface below).
            future.add_done_callback(lambda _: started.set())
            future.add_done_callback(lambda _: cleanup_waiting.set())
            started.wait(EVENT_WAIT_S)
            if not children and future.done():
                future.result()
                pytest.fail('Corpus adapter returned before child startup.')
            assert children
            rows = lane.jobs.list_jobs(str(lane.tenant), 200)
            job_id = rows[0]['job_id']
            if reason == 'cancel':
                store.request_cancel(str(lane.tenant), run_id, 'operator')
            else:
                deadline_started[0] = time.monotonic()
            assert reaped.wait(EVENT_WAIT_S)
            assert lane.jobs.corpus_cleanup(job_id, str(lane.tenant)) is None
            # A generic reaper terminal is not evidence that staged files have gone.
            from envelopes import ErrorCode, error_obj
            current = lane.jobs.get_job(job_id)
            lane.jobs.complete_callback(job_id, 'failed',
                error=error_obj(ErrorCode.INTERNAL, 'synthetic generic reaper', False),
                provenance={'attempt': current['attempt'], 'execution_path': 'local'}, _allow_closed=True)
            terminal_posted.set()
            assert cleanup_waiting.wait(EVENT_WAIT_S)
            assert rechecked.is_set() and not future.done()
            acknowledge.set()
            with pytest.raises(RunBudgetExceeded if reason == 'deadline' else RunCancelled):
                future.result(timeout=EVENT_WAIT_S)
            receipt = lane.jobs.corpus_cleanup(job_id, str(lane.tenant))
            assert receipt['reaped'] is True and receipt['cancel']['fence'] == lease['fence']
            assert children[0].poll() is not None and all(not path.exists() for path in stages)
        finally:
            acknowledge.set()


def test_corpus_stale_lab_owner_does_not_cancel_successor_intent(corpus_join, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import subprocess
    import sys
    import time
    import lab_corpus_executor as corpus
    import threading
    from lab_evaluate import RunCancelled
    lane = corpus_join
    run_id, _ = corpus_admit(lane)
    _, lease, adapter = corpus_adapter(lane, run_id)
    children = []
    started = threading.Event()
    real_popen = subprocess.Popen
    def start(argv, **kwargs):
        child = real_popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)'], **kwargs)
        children.append(child)
        started.set()
        return child
    monkeypatch.setattr(corpus.subprocess, 'Popen', start)
    trusted = lab_runs.lab_tool_manifests.corpus_capability()[1]
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(adapter, 'corpus-evaluator-1', trusted, lane.manifest, {},
            lane.graph['blocks'][0]['settings'], deadline_s=30)
        started.wait(EVENT_WAIT_S)
        assert children
        job_id = lane.jobs.list_jobs(str(lane.tenant), 200)[0]['job_id']
        store._run(str(lane.tenant), lambda sql: sql.execute(
            'UPDATE lab_runs SET lease_expires_at=? WHERE tenant_id=? AND run_id=?',
            ((store._now() - timedelta(seconds=1)).isoformat(), str(lane.tenant), run_id)), write=True)
        successor = store.claim(str(lane.tenant), run_id, 'successor', 30,
                                build_revision='corpus-join-proof', color='active')
        assert successor['fence'] > lease['fence']
        with pytest.raises(RunCancelled):
            future.result(timeout=EVENT_WAIT_S)
        assert store.cancel_corpus_job(str(lane.tenant), run_id, 'corpus-worker', lease['fence'],
            'corpus-evaluator-1', job_id, deadline=True) is None
        assert children[0].poll() is None
        assert lane.jobs.get_job(job_id)['progress'] != 'closed'
        store.request_cancel(str(lane.tenant), run_id, 'operator')
        tag = store.cancel_corpus_job(str(lane.tenant), run_id, 'successor', successor['fence'],
                                     'corpus-evaluator-1', job_id)
        assert tag['fence'] == successor['fence']
        stop = time.monotonic() + EVENT_WAIT_S
        while not lane.jobs.corpus_cleanup(job_id, str(lane.tenant)) and time.monotonic() < stop:
            time.sleep(0.05)
        assert lane.jobs.corpus_cleanup(job_id, str(lane.tenant))['reaped'] is True


def test_corpus_durable_authority_tamper_is_refused(corpus_join):
    import uuid
    lane = corpus_join
    run_id, _ = corpus_admit(lane)
    row = store.get(str(lane.tenant), run_id)
    value = store.corpus_authority(row)
    value['actor_id'] = str(uuid.uuid4())
    row['corpus_authority_json'] = value
    with pytest.raises(Exception, match='authority_mismatch'):
        store.corpus_authority(row)


def test_corpus_foreign_project_reader_cannot_get_events_cancel_or_open_stream(corpus_join):
    import uuid
    from routers import lab_stream
    from leaf_platform import store as platform_store
    lane = corpus_join
    run_id, _ = corpus_admit(lane)
    lane.http.app.include_router(lab_stream.router)
    subject = str(uuid.uuid4())
    platform_store.create_identity_binding(lane.context['org_id'], 'auth0', subject, role='owner')
    lane.tenant.subject = subject
    for path in (f'/api/lab/runs/{run_id}', f'/api/lab/runs/{run_id}/events',
                 f'/api/lab/stream/runs?runs={run_id}'):
        response = lane.http.get(path)
        assert response.status_code == 422, response.text
        assert 'project_refused' in response.text and 'row_count' not in response.text
    assert lane.http.post(f'/api/lab/runs/{run_id}/cancel').status_code == 422
    assert not store.cancel_requested(str(lane.tenant), run_id)
    with lane.db.cursor() as cur:
        cur.execute('SELECT COUNT(*) AS count FROM lab_stream_leases WHERE tenant_id=%s', (str(lane.tenant),))
        assert cur.fetchone()['count'] == 0


def test_corpus_stream_same_project_delivers_then_closes_before_revoked_batch(corpus_join):
    import asyncio
    import uuid
    from routers import lab_stream
    from lab_evaluate import runtime_value, export_value
    lane = corpus_join
    run_id, _ = corpus_admit(lane)
    _, lease, _ = corpus_adapter(lane, run_id)
    args = (str(lane.tenant), run_id, 'corpus-worker', lease['fence'])
    store.append_events(*args, [{'kind': 'value', 'block_id': 'corpus-evaluator-1',
        'payload': {'result': export_value(runtime_value('CORPUS-ALLOWED-DERIVED'))}}])
    async def exercise():
        principal, stream_id = lane.tenant.subject, uuid.uuid4().hex
        store.acquire_stream(str(lane.tenant), principal, stream_id, 45)
        stream = lab_stream.event_stream(lane.tenant, {run_id: -1}, principal, stream_id, asyncio.Event())
        try:
            frame = await asyncio.wait_for(anext(stream), 3)
            assert 'CORPUS-ALLOWED-DERIVED' in frame
            with lane.db.transaction() as conn:
                conn.execute("UPDATE project_member_bindings SET status='revoked',revoked_at=NOW() "
                    'WHERE org_id=%s AND project_id=%s AND binding_id=%s',
                    (lane.context['org_id'], lane.context['project_id'], lane.context['actor_id']))
            store.append_events(*args, [{'kind': 'value', 'block_id': 'corpus-evaluator-1',
                'payload': {'result': export_value(runtime_value('CORPUS-REFUSED-DERIVED'))}}])
            closed = await asyncio.wait_for(anext(stream), 3)
            assert 'corpus_project_refused' in closed
            assert 'CORPUS-REFUSED-DERIVED' not in closed
        finally:
            await stream.aclose()
        with lane.db.cursor() as cur:
            cur.execute('SELECT COUNT(*) AS count FROM lab_stream_leases WHERE tenant_id=%s', (str(lane.tenant),))
            assert cur.fetchone()['count'] == 0
    asyncio.run(exercise())


def test_corpus_reap_ack_never_accepts_old_attempt_or_expired_open_intent(corpus_join, monkeypatch):
    lane = corpus_join
    class Queue:
        def submit(self, *args):
            pass
    monkeypatch.setitem(lane.jobs._executors, lane.jobs.LANE_SLOW, Queue())
    run_id, _ = corpus_admit(lane)
    _, lease, adapter = corpus_adapter(lane, run_id)
    context = lane.context
    job_id = lane.jobs.submit_lab_corpus(context['tenant_id'], context['org_id'], context['project_id'],
        context['actor_id'], context['corpus'], context['suite'], capability_sha256=context['capability_sha256'],
        idempotency_key=f'lab:{run_id}:corpus-evaluator-1:corpus:v1')
    with lane.db.transaction() as conn:
        conn.execute("UPDATE async_jobs SET attempt=2,status='running' WHERE job_id=%s", (job_id,))
    lane.jobs._ack_corpus_reap(job_id, 'expired-open', 2)
    assert lane.jobs.corpus_cleanup(job_id, str(lane.tenant)) is None
    tag = store.cancel_corpus_job(str(lane.tenant), run_id, 'corpus-worker', lease['fence'],
                                  'corpus-evaluator-1', job_id, deadline=True)
    assert tag['attempt'] == 2
    lane.jobs._ack_corpus_reap(job_id, 'stale-producer', 1)
    assert lane.jobs.corpus_cleanup(job_id, str(lane.tenant)) is None


@pytest.fixture
def durable_history(rig, monkeypatch):
    from test_lab_run_store import intent_id
    now = store._now()
    monkeypatch.setattr(store, "_now", lambda: now)

    def seed(age, state, *, context=None, project_id="", doc_id="doc", attempt_wall_cap_seconds=None):
        context = rig.context if context is None else context
        tenant, actor = str(context), lab_runs._actor(context)
        created_at = now - age
        finished_at = ((created_at + timedelta(seconds=30)).isoformat()
                       if state in {"finished", "failed", "cancelled"} else None)
        with monkeypatch.context() as clock:
            clock.setattr(store, "_now", lambda: created_at)
            body = {"doc_id": doc_id, "graph_revision": 1, "submission_id": intent_id()}
            lab_runs._remember_submission(context, body, project_id)
            row = store.create(tenant, doc_id, "fixture", 1, rig.artifact["sha256"],
                               "lab-ops.v1", graph_digest({}), "lab-worker.v1", "abc1234",
                               submission_id=body["submission_id"], authority=actor)
            # Inert saved metadata only: no worker, evaluator or creating HTTP call.
            store._run(tenant, lambda sql: sql.execute(
                "UPDATE lab_runs SET state=?,finished_at=?,attempt_wall_cap_seconds=? WHERE tenant_id=? AND run_id=?",
                (state, finished_at, attempt_wall_cap_seconds, tenant, row["run_id"])), write=True)
        return {"run_id": row["run_id"], "state": state, "graph_revision": 1,
                "doc_id": doc_id, "project_id": project_id, "submission_id": body["submission_id"],
                "created_at": created_at.isoformat(), "finished_at": finished_at,
                "attempt_wall_cap_seconds": attempt_wall_cap_seconds, "wall_cap_hit": False}

    return SimpleNamespace(seed=seed, now=now)


@pytest.mark.parametrize("state,age", [
    ("finished", timedelta(hours=48)), ("failed", timedelta(days=7)),
    ("cancelled", timedelta(days=30)),
])
def test_durable_history_retains_terminal_identity(rig, durable_history, state, age):
    saved = durable_history.seed(age, state)
    recent = durable_history.seed(timedelta(hours=1), "finished", attempt_wall_cap_seconds=600)
    active = durable_history.seed(timedelta(days=31), "queued")
    response = rig.http.get("/api/lab/runs", params={"doc_id": "doc"})
    assert response.status_code == 200, response.text
    assert response.json() == {"runs": [active, recent, saved], "has_more": False}
    assert jsonable_encoder(store.get(rig.tenant, saved["run_id"])["created_at"]) == (
        durable_history.now - age).isoformat()
    # Saved history is durable; the same expired identity cannot create or reconcile.
    with pytest.raises(store.SubmissionConflict, match="lab_submission_expired"):
        store.submission_run_id(rig.tenant, lab_runs._actor(rig.context), saved["submission_id"])


def test_durable_history_scope_isolation(rig, durable_history):
    saved = durable_history.seed(timedelta(days=2), "finished")
    foreign_actor = deps.TenantContext(rig.tenant, tier="hosted_pro", subject="other-actor")
    foreign_tenant = deps.TenantContext(rig.tenant + "-foreign", tier="hosted_pro", subject="run-actor")
    controls = [
        durable_history.seed(timedelta(minutes=1), "finished", context=foreign_actor),
        durable_history.seed(timedelta(minutes=1), "finished", context=foreign_tenant),
        durable_history.seed(timedelta(minutes=1), "finished", project_id="other-project"),
        durable_history.seed(timedelta(minutes=1), "finished", doc_id="other-doc"),
    ]
    response = rig.http.get("/api/lab/runs", params={"doc_id": "doc"})
    assert response.status_code == 200, response.text
    assert response.json() == {"runs": [saved], "has_more": False}
    for control in controls:
        assert control["run_id"] not in response.text
    rig.app.dependency_overrides[deps.require_tenant] = lambda: foreign_actor
    response = rig.http.get("/api/lab/runs", params={"doc_id": "doc"})
    assert response.status_code == 200, response.text
    assert response.json() == {"runs": [controls[0]], "has_more": False}
    rig.app.dependency_overrides[deps.require_tenant] = lambda: foreign_tenant
    assert rig.http.get("/api/lab/runs", params={"doc_id": "doc"}).status_code == 404


@pytest.mark.parametrize("block_id, reason, expected", [
    (None, "run_wall_cap", True),
    (None, "worker_error", False),
    ("fixture", "run_wall_cap", False),
])
def test_durable_history_identifies_only_attempt_wall_failure(rig, block_id, reason, expected):
    from test_lab_run_store import intent_id

    created = rig.http.post("/api/lab/runs", json={
        "doc_id": "doc", "graph_revision": 1, "submission_id": intent_id(),
    })
    assert created.status_code == 202, created.text
    run_id = created.json()["run_id"]
    lease = store.claim(rig.tenant, run_id, "runner", 60, build_revision="abc1234", color="active")
    assert lease
    owner = (rig.tenant, run_id, "runner", lease["fence"])
    assert store.append_events(*owner, [
        {"kind": "failed", "block_id": block_id, "payload": {"reason": reason}},
        {"kind": "coalesced", "payload": {"count": 1}},
    ])
    assert store.finish(*owner, "failed", attempt_wall_cap_seconds=600)
    response = rig.http.get("/api/lab/runs", params={"doc_id": "doc"})
    assert response.status_code == 200, response.text
    run, = response.json()["runs"]
    assert run["run_id"] == run_id
    assert run["wall_cap_hit"] is expected
    assert "terminal_payload" not in run


@pytest.mark.parametrize("terminal_count,has_more", [(18, False), (19, True), (24, True)])
def test_durable_history_active_first_order_and_twenty_row_bound(
        rig, durable_history, terminal_count, has_more):
    terminals = [durable_history.seed(timedelta(days=2, hours=index // 2),
                                      "failed" if index % 2 else "finished")
                 for index in range(terminal_count)]
    queued = durable_history.seed(timedelta(days=30), "queued")
    running = durable_history.seed(timedelta(days=31), "running")
    expected = [queued, running]
    for index in range(0, 18, 2):
        expected.extend(sorted(terminals[index:index + 2], key=lambda row: row["run_id"], reverse=True))
    response = rig.http.get("/api/lab/runs", params={"doc_id": "doc"})
    assert response.status_code == 200, response.text
    assert len(response.json()["runs"]) == 20
    assert response.json() == {"runs": expected, "has_more": has_more}


def test_durable_history_rechecks_current_read_admission(rig, durable_history):
    durable_history.seed(timedelta(days=2), "finished")
    rig.context.tier = "free"
    response = rig.http.get("/api/lab/runs", params={"doc_id": "doc"})
    assert response.status_code == 403
    assert response.json() == {"detail": "lab_entitlement_required"}
    rig.context.tier = "hosted_pro"
    rig.context.subject = None
    response = rig.http.get("/api/lab/runs", params={"doc_id": "doc"})
    assert response.status_code == 422
    assert response.json() == {"detail": "lab_run_authority_required"}


def test_durable_history_rechecks_current_project_read_role(rig, durable_history, monkeypatch):
    lab_runs.platform_link._ensure_platform_package()
    from leaf_platform import project_lifecycle
    rig.context.org_id = rig.tenant
    rig.context.authority_resolved = True
    binding = SimpleNamespace(platform_tenant_id=rig.tenant, binding_id="history-member")

    def resolve(provider, subject):
        assert (provider, subject) == ("auth0", "run-actor")
        return binding

    monkeypatch.setattr(lab_runs.platform_link, "platform_store", lambda: SimpleNamespace(
        resolve_active_identity_binding=resolve))
    reads = []

    def require_role(tenant, project, actor, *, write):
        reads.append((tenant, project, actor, write))
        if revoked:
            raise project_lifecycle.LifecycleForbidden("fixture membership revoked")

    monkeypatch.setattr(project_lifecycle, "require_project_role", require_role)
    saved = durable_history.seed(timedelta(days=7), "failed", project_id="history-project")
    revoked = False
    params = {"doc_id": "doc", "project_id": "history-project"}
    response = rig.http.get("/api/lab/runs", params=params)
    assert response.status_code == 200, response.text
    assert response.json() == {"runs": [saved], "has_more": False}
    revoked = True
    response = rig.http.get("/api/lab/runs", params=params)
    assert response.status_code == 422
    assert response.json() == {"detail": "lab_corpus_project_refused"}
    assert reads == [(rig.tenant, "history-project", "history-member", False)] * 2


def test_submission_recovery_rechecks_admission_and_authority(rig, monkeypatch):
    from test_lab_run_store import intent_id
    body = {"doc_id": "doc", "graph_revision": 1, "submission_id": intent_id()}
    response = rig.http.post("/api/lab/runs", json=body)
    assert response.status_code == 202, response.text
    body["reconcile_only"] = True
    monkeypatch.setattr(store, "MAX_QUEUED_PER_TENANT", 0)
    recovered = rig.http.post("/api/lab/runs", json=body)
    assert recovered.json() == response.json()
    monkeypatch.setenv("LEAF_BUILD_REVISION", "different")
    mismatch = rig.http.post("/api/lab/runs", json=body)
    assert mismatch.status_code == 409
    assert mismatch.json()["detail"] == "lab_submission_mismatch"
    monkeypatch.setenv("LEAF_BUILD_REVISION", "abc1234")
    rig.registry.clear()
    refused = rig.http.post("/api/lab/runs", json=body)
    assert refused.status_code == 422
    rig.context.tier = "free"
    denied = rig.http.post("/api/lab/runs", json=body)
    assert denied.status_code == 403


def test_submission_missing_and_invalid_are_explicit(rig):
    from test_lab_run_store import intent_id
    body = {"doc_id": "doc", "graph_revision": 1, "submission_id": intent_id(), "reconcile_only": True}
    response = rig.http.post("/api/lab/runs", json=body)
    assert response.status_code == 409
    assert response.json()["detail"] == "lab_submission_missing"
    body["submission_id"] = None
    assert rig.http.post("/api/lab/runs", json=body).status_code == 422


def test_create_pins_and_public_row(rig):
    response = create(rig)
    assert response.status_code == 202, response.text
    run_id = response.json()["run_id"]
    assert response.json() == {"run_id": run_id, "state": "queued"}
    row = store.get(rig.tenant, run_id)
    assert row["graph_sha256"] == rig.artifact["sha256"]
    assert row["graph_revision"] == 1
    assert row["input_digest"] == graph_digest({})
    assert row["registry_digest"] == store.registry_digest()
    assert (row["ops_revision"], row["adapter_revision"], row["build_revision"]) == (
        "lab-ops.v1", "lab-worker.v1", "abc1234")
    public = rig.http.get("/api/lab/runs/" + run_id)
    assert public.status_code == 200
    assert 'corpus_authority_json' not in public.json()
    assert public.json() == jsonable_encoder({k: v for k, v in row.items()
                                            if k not in {"lease_owner", "lease_fence", "corpus_authority_json"}})
    assert create(rig).json()["run_id"] != run_id


@pytest.mark.parametrize("kind,code", [
    ("host", "lab_graph_host_refused"), ("effect", "lab_graph_effect_refused"),
    ("invalid", "lab_graph_unknown_block"),
    ("malformed", "lab_graph_invalid"),
])
def test_refuses_before_enqueue(rig, monkeypatch, kind, code):
    if kind in {"host", "effect"}:
        monkeypatch.setattr(lab_runs.lab_registry, "lookup", lambda name, version:
                            SimpleNamespace(residency="host" if kind == "host" else "tenant",
                                            effect="pure" if kind == "host" else "write")
                            if name == "identity" else None)
    elif kind == "malformed":
        monkeypatch.setattr(ledger, "get", lambda *args: {**rig.artifact, "graph": {}})
    else:
        rig.registry.clear()
    def forbidden(*args, **kwargs):
        pytest.fail("refused graph reached enqueue")
    monkeypatch.setattr(store, "create", forbidden)
    response = create(rig)
    assert response.status_code == 422, response.text
    assert response.json() == {"detail": code}


@pytest.mark.parametrize("flag,drawing,host,code", [
    ("1", {"project_id": "project", "drawing_id": "drawing", "dwg_version": 1}, False, None),
    ("1", {"project_id": "project", "drawing_id": "drawing", "dwg_version": 0}, False,
     "lab_tool_drawing_required"),
    ("1", None, False, "lab_tool_drawing_required"),
    ("1", None, True, "lab_graph_host_refused"),
    ("0", {"project_id": "project", "drawing_id": "drawing", "dwg_version": 1}, False,
     "lab_graph_effect_refused"),
])
def test_tool_node_admission(rig, monkeypatch, flag, drawing, host, code):
    from dataclasses import replace
    from test_lab_tool_nodes import tool_graph
    tool = tool_graph(monkeypatch)
    tool.graph["blocks"][0]["settings"] = {"drawing": drawing} if drawing is not None else {}
    if host:
        monkeypatch.setitem(lab_runs.lab_registry.REGISTRY, (tool.trusted.kind, tool.trusted.version),
                            replace(tool.trusted, residency="host"))
    monkeypatch.setenv("LEAF_LAB_TOOL_NODES", flag)
    monkeypatch.setattr(lab_runs.lab_tool_manifests, "registry_for", lambda tenant: tool.registry)
    monkeypatch.setattr(ledger, "get", lambda *args: {**rig.artifact, "graph": tool.graph})
    response = create(rig)
    if code is None:
        assert response.status_code == 202, response.text
    else:
        assert response.status_code == 422, response.text
        assert response.json() == {"detail": code}


@pytest.mark.parametrize("change,code", [
    (None, None), ("disabled", "lab_graph_effect_refused"),
    ("stale", "lab_graph_unknown_block"), ("drawing", "lab_graph_invalid_settings"),
    ("malformed-drawing", "lab_graph_invalid_settings"),
    ("host", "lab_graph_host_refused"),
])
def test_projected_tool_admission(rig, monkeypatch, change, code):
    from copy import deepcopy
    from test_lab_tool_nodes import projected_graph
    projected = projected_graph(monkeypatch)
    monkeypatch.setattr(lab_runs.lab_tool_manifests, "registry_for", rig.projection_registry_for)
    monkeypatch.setenv("LEAF_LAB_TOOL_NODES", "0" if change == "disabled" else "1")
    graph = projected.graph
    if change == "stale":
        graph["blocks"][0]["registry"]["code_sha256"] = "0" * 64
    elif change == "drawing":
        graph["blocks"][0]["settings"] = {}
    elif change == "malformed-drawing":
        graph["blocks"][0]["settings"]["drawing"]["dwg_version"] = "2"
    elif change == "host":
        # A typed host source still cannot feed a runnable projected tool.
        source_graph, source_registry = case("constant-number")
        source = deepcopy(source_graph["blocks"][0])
        manifest = deepcopy(next(iter(source_registry.values())))
        manifest.update(id="host-source", effect="read")
        target_pin = projected.manifest["inputs"]["max-rows"]
        for key in ("mode", "unit", "nullable", "schema"):
            manifest["outputs"]["result"][key] = json.loads(json.dumps(target_pin[key]))
        source["id"] = "host"
        source["registry"]["id"] = "host-source"
        graph["blocks"].insert(0, source)
        graph["pipes"] = [{"from": {"node": "host", "port": "result"},
                           "to": {"node": "node", "port": "max-rows"}}]
        registry = rig.projection_registry_for(str(rig.tenant))
        registry["host-source@" + source["registry"]["version"]] = manifest
        monkeypatch.setattr(lab_runs.lab_tool_manifests, "registry_for", lambda tenant: registry)
    monkeypatch.setattr(ledger, "get", lambda *args: {**rig.artifact, "graph": graph})
    response = create(rig)
    assert response.status_code == (202 if code is None else 422), response.text
    if code is not None:
        assert response.json() == {"detail": code}


def test_queue_full(rig):
    for _ in range(16):
        assert create(rig).status_code == 202
    response = create(rig)
    assert response.status_code == 409
    assert response.json() == {"detail": "lab_run_queue_full"}


@pytest.mark.parametrize("method,suffix", [("GET", ""), ("GET", "/events"), ("POST", "/cancel")])
def test_foreign_and_missing_run(rig, method, suffix):
    run_id = create(rig).json()["run_id"]
    rig.app.dependency_overrides[deps.require_tenant] = lambda: deps.TenantContext(
        rig.tenant + "-foreign", tier="hosted_pro", subject="other")
    for key in (run_id, "missing"):
        response = rig.http.request(method, "/api/lab/runs/" + key + suffix)
        assert response.status_code == 404
        assert response.json() == {"detail": "lab_run_not_found"}
    assert store.get(rig.tenant, run_id)["state"] == "queued"


def test_events_cursor(rig):
    run_id = create(rig).json()["run_id"]
    lease = store.claim(rig.tenant, run_id, "worker", 60, build_revision="abc1234", color="active")
    assert store.append_events(rig.tenant, run_id, "worker", lease["fence"], [
        {"kind": "progress", "payload": {"n": n}} for n in range(3)])
    path = "/api/lab/runs/" + run_id + "/events"
    first = rig.http.get(path, params={"after_seq": -1, "limit": 1})
    assert first.status_code == 200
    assert [e["seq"] for e in first.json()["events"]] == [0]
    rest = rig.http.get(path, params={"after_seq": 0, "limit": 500})
    assert [e["seq"] for e in rest.json()["events"]] == [1, 2]


def test_lease_takeover_event_hides_previous_holder(rig, monkeypatch):
    run_id = create(rig).json()["run_id"]
    now = store._now()
    monkeypatch.setattr(store, "_now", lambda: now)
    first = store.claim(rig.tenant, run_id, "private-worker", 60,
                        build_revision="abc1234", color="active")
    assert first
    monkeypatch.setattr(store, "_now", lambda: now + timedelta(seconds=61))
    assert store.claim(rig.tenant, run_id, "replacement-worker", 60,
                       build_revision="abc1234", color="active")
    stored = store.list_events(rig.tenant, run_id, after_seq=-1)
    assert stored[0]["payload"] == {"previous_owner": "private-worker",
                                     "previous_fence": first["fence"]}
    response = rig.http.get("/api/lab/runs/" + run_id + "/events?after_seq=-1")
    assert response.status_code == 200, response.text
    assert response.json() == {"events": [jsonable_encoder({
        "seq": stored[0]["seq"], "kind": "lease_takeover", "block_id": None,
        "at": stored[0]["created_at"], "payload": {},
    })]}
    for private in ("previous_owner", "previous_fence", "private-worker", "replacement-worker"):
        assert private not in response.text


@pytest.mark.parametrize("kind,payload,expected", [
    ("value", {"out": {"type": "number", "data": 42},
               "other": {"type": "string", "data": "ok"}},
              {"out": {"type": "number", "data": 42},
               "other": {"type": "string", "data": "ok"}}),
    ("failed", {"reason": "worker_error"}, {"reason": "worker_error"}),
    ("suspended", {"reason": "maintenance"}, {"reason": "maintenance"}),
    ("cancelled", {"reason": "cancelled"}, {}),
    ("finished", {}, {}),
    ("coalesced", {"removed": 3, "count": 3}, {"removed": 3}),
    ("unknown-kind", {"reason": "private"}, {}),
])
def test_event_payload_projection(rig, kind, payload, expected):
    run_id = create(rig).json()["run_id"]
    lease = store.claim(rig.tenant, run_id, "worker", 60, build_revision="abc1234", color="active")
    if kind != "value":
        payload = {**payload, "previous_owner": "private-worker", "previous_fence": 99,
                   "owner": "private-worker", "fence": 99, "actor": "private-actor",
                   "extra": "private-extra"}
    assert store.append_events(rig.tenant, run_id, "worker", lease["fence"], [
        {"kind": kind, "block_id": "block", "payload": payload}])
    stored = store.list_events(rig.tenant, run_id, after_seq=-1)[0]
    response = rig.http.get("/api/lab/runs/" + run_id + "/events?after_seq=-1")
    assert response.status_code == 200, response.text
    assert response.json() == {"events": [jsonable_encoder({
        "seq": 0, "kind": kind, "block_id": "block", "at": stored["created_at"],
        "payload": expected,
    })]}


def test_cancel_actor_and_idempotency(rig):
    run_id = create(rig).json()["run_id"]
    path = "/api/lab/runs/" + run_id + "/cancel"
    assert rig.http.post(path).json() == {"cancel_requested": True}
    assert rig.http.post(path).json() == {"cancel_requested": False}
    row = store.get(rig.tenant, run_id)
    assert row["state"] == "cancelled" and row["cancel_requested_by"] == "run-actor"


@pytest.mark.parametrize("action", ["pause", "resume"])
def test_worker_controls_need_deploy(rig, action):
    path = "/api/lab/runs/worker/" + action
    rig.app.dependency_overrides[deps.require_tenant] = lambda: deps.TenantContext(
        rig.tenant, tier="hosted_starter", subject="member")
    response = rig.http.post(path, json={"reason": "maintenance"} if action == "pause" else None)
    assert response.status_code == 403
    rig.app.dependency_overrides[deps.require_tenant] = lambda: rig.context
    response = rig.http.post(path, json={"reason": "maintenance"} if action == "pause" else None)
    assert response.status_code == 200
    assert response.json() == {"paused": action == "pause"}
    assert store.paused() is (action == "pause")


def test_status_worker_fields_and_liveness(rig, monkeypatch):
    now = store._now()
    background_worker = "background-" + rig.tenant
    active_revision = rig.tenant + "-active"
    stale_revision = rig.tenant + "-stale"
    try:
        # Other workers can legitimately share the fixture's default revision.
        store.record_worker_status(background_worker, "abc1234", "idle", 0, 0)
        monkeypatch.setattr(store, "_now", lambda: now - timedelta(seconds=61))
        store.record_worker_status(rig.tenant + "-stale", stale_revision, "idle", 0, 0)
        monkeypatch.setattr(store, "_now", lambda: now)
        store.record_worker_status(rig.tenant, active_revision, "active", 1, 2)
        create(rig)
        response = rig.http.get("/api/lab/status")
        assert response.status_code == 200, response.text
        status = response.json()["worker"]
        assert set(status) == {"paused", "workers", "queue_age_max_s"}
        worker = next(w for w in status["workers"] if w["build_revision"] == active_revision)
        assert set(worker) == {"build_revision", "color", "heartbeat_age_s", "active_runs", "queued_runs"}
        assert worker["color"] == "active" and worker["active_runs"] == 1 and worker["queued_runs"] == 2
        assert worker["heartbeat_age_s"] >= 0 and status["queue_age_max_s"] >= 0
        assert not any(w["build_revision"] == stale_revision for w in status["workers"])
        assert any(w["build_revision"] == "abc1234" and w["color"] == "idle" for w in status["workers"])
        assert "worker_id" not in response.text and "lease_owner" not in response.text and "fence" not in response.text
    finally:
        store._run("lab-worker-control", lambda sql: sql.execute(
            "DELETE FROM lab_worker_status WHERE worker_id IN (?,?,?)",
            (rig.tenant, rig.tenant + "-stale", background_worker)), write=True)


@pytest.mark.parametrize("body", [{}, {"doc_id": "doc", "graph_revision": True},
    {"doc_id": "doc", "graph_revision": 0}, {"doc_id": "doc", "graph_revision": "1"},
    {"doc_id": "doc", "graph_revision": 1, "run_id": "caller"}])
def test_exact_create_fields(rig, body):
    assert rig.http.post("/api/lab/runs", json=body).status_code == 422


@pytest.mark.parametrize("query", ["limit=0", "limit=501", "after_seq=-2"])
def test_event_bounds(rig, query):
    run_id = create(rig).json()["run_id"]
    assert rig.http.get("/api/lab/runs/" + run_id + "/events?" + query).status_code == 422


@pytest.mark.parametrize("operation", ["create", "status"])
def test_store_failures_are_sanitized(rig, monkeypatch, operation):
    def fail(*args, **kwargs):
        raise RuntimeError("postgres://private-host/secret")
    monkeypatch.setattr(store, "create" if operation == "create" else "worker_status", fail)
    response = create(rig) if operation == "create" else rig.http.get("/api/lab/status")
    if operation == "status":
        assert response.status_code == 200
        assert response.json()["worker"] == {"state": "unavailable", "reason": "lab_store_unavailable"}
        assert "private-host" not in response.text
    else:
        assert response.status_code == 503
        assert response.json() == {"detail": "lab_store_unavailable"}
