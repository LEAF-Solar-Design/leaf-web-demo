"""Native adapter proof with inert private originals and synthetic decoder output."""
import copy
import base64
import hashlib
import io
import uuid
from types import SimpleNamespace

import pytest
import browser_project_authoring as authoring
import test_browser_project_authoring as existing
import video_decode_client as remote

lane = existing.lane


def prepare(lane, monkeypatch):
    movie = lane.add(b'synthetic video bytes', 'video/quicktime', str(uuid.uuid4()))
    lane.request['material_refs'].append(movie)
    lane.decoded = []
    visual = dict(manifest=dict(schema='synthetic-private-frame-manifest'), manifest_sha256='e' * 64, images=[])
    def decode(raw, row, **kwargs):
        lane.decoded.append((raw, copy.deepcopy(row), kwargs))
        kwargs['recheck']()
        return copy.deepcopy(visual)
    monkeypatch.setattr(authoring.videos, 'decode', decode)
    return movie, visual


def call(lane):
    return authoring.author(lane.tenant, existing.PROJECT, lane.request,
                           cancelled=lambda: lane.cancelled, source_profile=authoring.NATIVE_PROFILE)


def test_native_selected_originals_and_remaining_budget_reach_harness(lane, monkeypatch):
    movie, visual = prepare(lane, monkeypatch)
    original_post = authoring.requests.post
    seen = []
    def post(url, *, data, headers, timeout, allow_redirects):
        import json
        body = json.loads(data)
        seen.append(body)
        assert body['video'] == visual and 0 < body['budget_ms'] <= 240000
        assert 0 < sum(timeout) <= 240 and allow_redirects is False
        assert len(body['material']) == 1 and body['material'][0]['sha256'] == lane.request['material_refs'][0]['sha256']
        assert movie['material_id'] not in [item['path'] for item in body['material']]
        # Reuse the existing synthetic receipt producer, whose legacy timeout assertion stays intact.
        return original_post(url, data=data, headers=headers, timeout=(10, 240), allow_redirects=False)
    monkeypatch.setattr(authoring.requests, 'post', post)
    assert call(lane)['receipt']['changed_paths'] == ['Sources/ContentView.swift']
    raw, row, kwargs = lane.decoded[0]
    assert hashlib.sha256(raw).hexdigest() == movie['sha256'] == row['sha256']
    assert kwargs['identity']['actor_binding_id'] == existing.ACTOR
    assert kwargs['transcripts'] == [dict(material_id=existing.MATERIAL,
        sha256=lane.request['material_refs'][0]['sha256'], size_bytes=len(existing.RAW))]
    assert seen[0]['material'][0]['product_b64'] == existing.base64.b64encode(existing.RAW).decode()


def test_pre_dispatch_validation_never_decodes_or_authors(lane, monkeypatch):
    prepare(lane, monkeypatch)
    authoring.validate_native_materials(lane.tenant, existing.PROJECT, lane.request)
    assert not lane.decoded and not lane.posts and not lane.initializations


@pytest.mark.parametrize('mode', ['decoder', 'revoked', 'cancelled', 'stale', 'foreign', 'no-transcript'])
def test_unusable_video_or_scope_prevents_source_and_dispatch(lane, monkeypatch, mode):
    movie, visual = prepare(lane, monkeypatch)
    if mode == 'decoder':
        def decode(*args, **kwargs):
            raise authoring.videos.VideoError('video_unavailable')
        monkeypatch.setattr(authoring.videos, 'decode', decode)
    elif mode in ('revoked', 'cancelled'):
        def decode(*args, **kwargs):
            setattr(lane, 'revoked' if mode == 'revoked' else 'cancelled', True)
            return visual
        monkeypatch.setattr(authoring.videos, 'decode', decode)
    elif mode == 'stale':
        lane.rows[movie['material_id']]['sha256'] = '0' * 64
    elif mode == 'foreign':
        lane.rows[movie['material_id']]['actor_binding_id'] = str(uuid.uuid4())
    else:
        lane.request['material_refs'] = [movie]
    with pytest.raises(authoring.AuthoringError):
        call(lane)
    assert not lane.posts and not lane.initializations


def test_decode_does_not_reset_the_existing_overall_deadline(lane, monkeypatch):
    from types import SimpleNamespace
    prepare(lane, monkeypatch)
    times = iter([0, 241])
    monkeypatch.setattr(authoring, 'time', SimpleNamespace(monotonic=lambda: next(times)))
    with pytest.raises(authoring.AuthoringError, match='decode budget'):
        call(lane)
    assert not lane.posts and not lane.initializations


def test_video_deadline_expiring_before_author_post_prevents_dispatch(lane, monkeypatch):
    prepare(lane, monkeypatch)
    times = iter([0, 0, 0, 241])
    monkeypatch.setattr(authoring, 'time', SimpleNamespace(monotonic=lambda: next(times)))
    with pytest.raises(authoring.AuthoringError) as caught:
        call(lane)
    assert caught.value.code == 'video_timeout'
    assert not lane.posts


@pytest.mark.parametrize('mode', [None, 'local', 'remote', 'invalid'])
@pytest.mark.parametrize('decode_elapsed', [37, 235])
def test_decode_mode_routes_only_remote_to_client(lane, monkeypatch, mode, decode_elapsed):
    prepare(lane, monkeypatch)
    if mode is None:
        monkeypatch.delenv('LEAF_VIDEO_DECODE_MODE', raising=False)
    else:
        monkeypatch.setenv('LEAF_VIDEO_DECODE_MODE', mode)
    monkeypatch.setenv('LEAF_I01_DECODER_BUCKET', 'decoder-test')
    monkeypatch.setattr(remote.platform_link, 'platform_db', lambda: SimpleNamespace(get_database_url=lambda: 'configured'))
    local = authoring.videos.decode
    calls = []
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(authoring, 'time', SimpleNamespace(monotonic=lambda: clock.now))
    def local_decode(*args, **kwargs):
        clock.now += decode_elapsed
        return local(*args, **kwargs)
    monkeypatch.setattr(authoring.videos, 'decode', local_decode)
    def decode(*args, **kwargs):
        calls.append(True)
        return local_decode(*args, **kwargs)
    monkeypatch.setattr(remote, 'decode', decode)
    original_post = authoring.requests.post
    def post(url, *, data, headers, timeout, allow_redirects):
        import json
        assert json.loads(data)['budget_ms'] == (240 - decode_elapsed) * 1000
        assert all(value > 0 for value in timeout)
        assert 0 < sum(timeout) <= 240 - clock.now and allow_redirects is False
        assert timeout[0] == min(10, (240 - clock.now) / 2)
        return original_post(url, data=data, headers=headers, timeout=(10, 240), allow_redirects=False)
    monkeypatch.setattr(authoring.requests, 'post', post)
    call(lane)
    assert bool(calls) == (mode == 'remote')


def test_native_remote_prerequisite_does_not_need_local_sandbox(lane, monkeypatch):
    import native_project_authoring as native
    prepare(lane, monkeypatch)
    monkeypatch.setattr(remote, 'available', lambda: True)
    monkeypatch.setattr(authoring.videos, '_available', lambda: False)
    native._require_video_prerequisites(lane.tenant, existing.PROJECT, lane.request)


@pytest.mark.parametrize('mode', [None, 'local', 'remote', 'REMOTE'])
@pytest.mark.parametrize('bucket', [False, True])
@pytest.mark.parametrize('database', [False, True])
def test_remote_available_requires_all_configuration(monkeypatch, mode, bucket, database):
    if mode is None:
        monkeypatch.delenv('LEAF_VIDEO_DECODE_MODE', raising=False)
    else:
        monkeypatch.setenv('LEAF_VIDEO_DECODE_MODE', mode)
    monkeypatch.setenv('LEAF_I01_DECODER_BUCKET', 'decoder-test' if bucket else '')
    def get_database_url():
        if not database:
            raise RuntimeError('not configured')
        return 'configured'
    monkeypatch.setattr(remote.platform_link, 'platform_db', lambda: SimpleNamespace(get_database_url=get_database_url))
    assert remote.available() is (mode == 'remote' and bucket and database)


class DecoderS3:
    def __init__(self):
        self.objects = {}
        self.puts = []
        self.bodies = []
        self.deletes = []

    def put_object(self, *, Bucket, Key, Body, ContentType, IfNoneMatch):
        assert Bucket == 'decoder-test' and IfNoneMatch == '*' and Key not in self.objects
        self.objects[Key] = Body
        self.puts.append(Key)

    def get_object(self, *, Bucket, Key):
        assert Bucket == 'decoder-test'
        body = io.BytesIO(self.objects[Key])
        self.bodies.append(body)
        return {'Body': body}

    def delete_object(self, *, Bucket, Key):
        assert Bucket == 'decoder-test'
        self.deletes.append(Key)
        self.objects.pop(Key, None)


class DecoderJobs:
    def __init__(self, state):
        self.state = state
        self.contexts = []
        self.status = 'succeeded'
        self.code = 'video_incomplete'
        self.mutate = lambda result, recorded: None
        self.reads = 0
        self.abandoned = []

    def abandon_video_decode_job(self, job_id, tenant):
        self.abandoned.append((job_id, tenant))

    def reserve_video_decode_job(self, org, project, tenant, *, execution_context):
        ctx = execution_context
        assert (org, project, tenant) == tuple(self.state.identity[key] for key in (
            'organization_id', 'project_id', 'tenant_id'))
        assert set(ctx) == {'schema', 'request_sha256', 'identity', 'material', 'transcripts', 'input_key', 'result_key'}
        assert set(ctx['material']) == {'material_id', 'sha256', 'byte_size', 'media_type'}
        assert self.state.store.objects[ctx['input_key']] == self.state.raw
        assert ctx['input_key'] == 'in/' + ctx['request_sha256'] + '/1.mov'
        assert ctx['result_key'] == 'out/' + ctx['request_sha256'] + '/1.json'
        self.contexts.append(copy.deepcopy(ctx))
        pixels = b'synthetic private JPEG bytes'
        digest = hashlib.sha256(pixels).hexdigest()
        frame = dict(frame_id='frame-001', sha256=digest)
        manifest = dict(**ctx['identity'], original=dict(material_id=ctx['material']['material_id'],
            sha256=ctx['material']['sha256'], size_bytes=len(self.state.raw)),
            transcripts=ctx['transcripts'], frames=[frame])
        recorded = dict(request_sha256=ctx['request_sha256'], identity=ctx['identity'],
            video_sha256=ctx['material']['sha256'], manifest=manifest,
            manifest_sha256=hashlib.sha256(remote.canonical(manifest)).hexdigest(),
            images=[dict(frame)], result_key=ctx['result_key'], decoder={'worker_id': 'test'})
        result = copy.deepcopy(recorded)
        result['images'][0]['data'] = base64.b64encode(pixels).decode('ascii')
        self.mutate(result, recorded)
        self.state.store.objects[ctx['result_key']] = remote.canonical(result)
        self.recorded = recorded
        return {'job_id': str(len(self.contexts))}

    def get_job_for_tenant(self, job_id, tenant):
        assert tenant == self.state.identity['tenant_id']
        self.reads += 1
        return dict(status=self.status, result=self.recorded, error={'code': self.code})


@pytest.fixture
def handoff(monkeypatch):
    state = SimpleNamespace(raw=b'private original', clock=0, checks=0, store=DecoderS3())
    state.identity = dict(tenant_id=existing.ORG, organization_id=existing.ORG,
                          project_id=existing.PROJECT, actor_binding_id=existing.ACTOR, edit_id=existing.EDIT)
    state.material = dict(material_id=existing.MATERIAL, sha256=hashlib.sha256(state.raw).hexdigest(),
                          byte_size=len(state.raw), media_type='video/quicktime', ignored_metadata='private')
    state.transcripts = [dict(material_id='transcript', sha256='a' * 64, size_bytes=20)]
    state.jobs = DecoderJobs(state)
    monkeypatch.setenv('LEAF_I01_DECODER_BUCKET', 'decoder-test')
    monkeypatch.setattr(remote, 'available', lambda: True)
    monkeypatch.setattr(remote, '_store', lambda: state.store)
    monkeypatch.setattr(remote, '_jobs', lambda: state.jobs)
    def sleep(seconds):
        assert 0 < seconds <= 1
        state.clock += seconds
    monkeypatch.setattr(remote, 'time', SimpleNamespace(monotonic=lambda: state.clock, sleep=sleep))
    def recheck():
        state.checks += 1
    state.recheck = recheck
    def decode(deadline=240):
        return remote.decode(state.raw, state.material, identity=state.identity,
            transcripts=state.transcripts, recheck=state.recheck, deadline=deadline)
    state.decode = decode
    return state


def test_remote_decode_verifies_full_result_and_uses_fresh_nonce(handoff):
    result = handoff.decode()
    assert set(result) == {'manifest', 'manifest_sha256', 'images'}
    assert result['manifest'] == handoff.jobs.recorded['manifest']
    assert result['manifest_sha256'] == hashlib.sha256(remote.canonical(result['manifest'])).hexdigest()
    assert set(result['images'][0]) == {'frame_id', 'data'}
    assert base64.b64decode(result['images'][0]['data']) == b'synthetic private JPEG bytes'
    assert handoff.checks >= 5 and all(body.closed for body in handoff.store.bodies)
    handoff.decode()
    assert handoff.jobs.contexts[0]['request_sha256'] != handoff.jobs.contexts[1]['request_sha256']
    assert not handoff.jobs.abandoned and not handoff.store.deletes


def assert_abandoned(handoff):
    assert handoff.jobs.abandoned == [('1', handoff.identity['tenant_id'])]
    key = handoff.jobs.contexts[0]['input_key']
    assert handoff.store.deletes == [key] and key not in handoff.store.objects


def test_remote_request_digest_and_context_match_worker_contract(handoff, monkeypatch):
    from video_decode_worker import _validate
    nonce = uuid.UUID('12345678-1234-4234-8234-123456789abc')
    monkeypatch.setattr(remote.uuid, 'uuid4', lambda: nonce)
    handoff.decode()
    context = handoff.jobs.contexts[0]
    expected = dict(schema=remote.SCHEMA, identity=handoff.identity,
                    material={key: handoff.material[key] for key in (
                        'material_id', 'sha256', 'byte_size', 'media_type')},
                    transcripts=handoff.transcripts, nonce=str(nonce))
    assert context['request_sha256'] == hashlib.sha256(remote.canonical(expected)).hexdigest()
    assert _validate(dict(execution_context=context, request_tenant_id=handoff.identity['tenant_id'],
                          project_id=handoff.identity['project_id'], attempt=1)) == context


@pytest.mark.parametrize('code,expected', [('video_incomplete', 'video_incomplete'),
                                         ('secret driver message', 'video_unavailable')])
def test_remote_failed_job_exposes_only_known_code(handoff, code, expected):
    handoff.jobs.status, handoff.jobs.code = 'failed', code
    with pytest.raises(remote.VideoError, match=expected):
        handoff.decode()
    assert not handoff.store.bodies
    assert_abandoned(handoff)


@pytest.mark.parametrize('field', ['image', 'manifest', 'manifest_digest', 'identity', 'original',
                                  'recorded_image', 'request', 'result_key'])
def test_remote_result_mismatch_is_video_changed(handoff, field):
    def mutate(result, recorded):
        if field == 'image':
            result['images'][0]['data'] = base64.b64encode(b'changed').decode('ascii')
        elif field == 'manifest':
            result['manifest']['extra'] = 'changed'
        elif field == 'manifest_digest':
            recorded['manifest_sha256'] = '0' * 64
        elif field in {'identity', 'original'}:
            if field == 'identity':
                result['manifest']['tenant_id'] = 'foreign'
            else:
                result['manifest']['original']['sha256'] = '0' * 64
            recorded['manifest'] = copy.deepcopy(result['manifest'])
            recorded['manifest_sha256'] = result['manifest_sha256'] = hashlib.sha256(
                remote.canonical(result['manifest'])).hexdigest()
        elif field == 'recorded_image':
            recorded['images'][0]['sha256'] = '0' * 64
        else:
            result['request_sha256' if field == 'request' else 'result_key'] = 'changed'
    handoff.jobs.mutate = mutate
    with pytest.raises(remote.VideoError, match='video_changed'):
        handoff.decode()
    assert all(body.closed for body in handoff.store.bodies)
    assert_abandoned(handoff)


def test_remote_malformed_result_is_cleaned_up(handoff, monkeypatch):
    original = handoff.store.get_object
    def get_object(**kwargs):
        handoff.store.objects[kwargs['Key']] = b'not JSON'
        return original(**kwargs)
    monkeypatch.setattr(handoff.store, 'get_object', get_object)
    with pytest.raises(remote.VideoError, match='video_changed'):
        handoff.decode()
    assert_abandoned(handoff)


def test_remote_no_worker_stops_after_thirty_seconds(handoff):
    handoff.jobs.status = 'queued'
    with pytest.raises(remote.VideoError, match='video_unavailable'):
        handoff.decode()
    assert handoff.clock == 30 and handoff.jobs.reads == 31
    assert_abandoned(handoff)


@pytest.mark.parametrize('deadline,elapsed', [(240, 90), (12, 12)])
def test_remote_running_job_obeys_capped_and_caller_deadline(handoff, deadline, elapsed):
    handoff.jobs.status = 'running'
    with pytest.raises(remote.VideoError, match='video_timeout'):
        handoff.decode(deadline)
    assert handoff.clock == elapsed
    assert_abandoned(handoff)


def test_remote_recheck_exception_stops_polling(handoff):
    handoff.jobs.status = 'running'
    def revoked():
        if handoff.jobs.reads == 2:
            raise PermissionError('revoked')
    handoff.recheck = revoked
    with pytest.raises(PermissionError, match='revoked'):
        handoff.decode()
    assert handoff.jobs.reads == 2 and handoff.clock == 1
    assert_abandoned(handoff)


@pytest.mark.parametrize('failure', ['job', 'object', 'both'])
def test_remote_cleanup_failure_preserves_original_error(handoff, monkeypatch, caplog, failure):
    def fail(*args, **kwargs):
        raise RuntimeError('private cleanup details')
    if failure in {'job', 'both'}:
        monkeypatch.setattr(handoff.jobs, 'abandon_video_decode_job', fail)
    if failure in {'object', 'both'}:
        monkeypatch.setattr(handoff.store, 'delete_object', fail)
    def recheck():
        if handoff.jobs.contexts:
            raise PermissionError('revoked')
    handoff.recheck = recheck
    with pytest.raises(PermissionError, match='revoked'):
        handoff.decode()
    messages = [record.getMessage() for record in caplog.records
                if record.name == remote.__name__]
    assert messages == ['RuntimeError'] * (2 if failure == 'both' else 1)
    if failure == 'job':
        key = handoff.jobs.contexts[0]['input_key']
        assert handoff.store.deletes == [key] and key not in handoff.store.objects
    elif failure == 'object':
        assert handoff.jobs.abandoned == [('1', handoff.identity['tenant_id'])]
