from contextlib import contextmanager
from unittest.mock import Mock
import uuid

import pytest

import browser_stage_admission as stage


@pytest.fixture
def admission(monkeypatch):
    scope = tuple(str(uuid.uuid4()) for _ in range(3))
    body = {'source_operation': 'create', 'source_request_id': str(uuid.uuid4()), 'requirements': 'A page'}
    cursor = Mock()

    @contextmanager
    def connection():
        yield cursor

    monkeypatch.setattr(stage, '_cursor', connection)
    monkeypatch.setattr(stage.flow, 'authority', lambda *args: (scope, 'subject'))
    monkeypatch.setattr(stage.flow, 'scope', lambda *args: scope)
    return scope, body, cursor


def test_duplicate_dispatch_requires_exact_digest_and_actor(admission):
    scope, body, cursor = admission
    args = ('tenant', scope[1], 'session', 'turn', body)
    cursor.rowcount = 1
    assert stage.admit(*args) == (scope, True)
    digest = cursor.execute.call_args.args[1][-1]
    cursor.rowcount = 0
    cursor.fetchone.return_value = {'payload_digest': digest}
    assert stage.admit(*args) == (scope, False)
    assert cursor.execute.call_args.args[1] == (*scope, body['source_request_id'])
    for existing in (None, {'payload_digest': '0' * 64}):
        cursor.fetchone.return_value = existing
        with pytest.raises(stage.flow.FlowError) as exc:
            stage.admit(*args)
        assert exc.value.status == 409


@pytest.mark.parametrize(('state', 'expired', 'expected'), [
    ('staging', False, 202), ('staging', True, 409), ('unknown', False, 409), ('completed', False, 200),
])
def test_poll_reads_candidate_only_after_completion(admission, monkeypatch, state, expired, expected):
    scope, body, cursor = admission
    request = body['source_request_id']
    cursor.fetchone.return_value = {'state': state, 'expired': expired}
    read = Mock(return_value={'source_request_id': request})
    monkeypatch.setattr(stage.flow, 'read', read)
    if expected == 409:
        with pytest.raises(stage.flow.FlowError) as exc:
            stage.poll('tenant', scope[1], request)
        assert exc.value.status == expected
    else:
        result, status = stage.poll('tenant', scope[1], request)
        assert status == expected and result['source_request_id'] == request
    assert read.call_count == int(expected == 200)
    assert cursor.execute.call_args.args[1] == (*scope, request)
