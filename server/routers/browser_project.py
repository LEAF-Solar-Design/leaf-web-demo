"""Authenticated, bounded public Browser source routes."""
from __future__ import annotations

import re

from starlette.background import BackgroundTask

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

import browser_project_flow as flow
import browser_project_source_export as source_export
import deps
import browser_stage_admission as stage
import browser_static_preview as static_preview
import browser_static_build as static_build
import browser_chart_state as chart_state

router = APIRouter(prefix='/api/projects/{project_id}/browser/source')
_PATH = re.compile(r'^/api/projects/[^/]+/browser/source(?:/.*)?$')
_PRIVATE = {'Cache-Control': 'private, no-store'}


async def no_store_responses(request, call_next):
    request.state.browser_source_public_failure = False
    response = await call_next(request)
    if _PATH.fullmatch(request.url.path):
        if response.status_code >= 400:
            if response.status_code == 503 and request.state.browser_source_public_failure:
                response.headers['Cache-Control'] = 'private, no-store'
                return response
            status = response.status_code
            status = 403 if status == 401 else (status if status in flow._ERRORS else 503)
            return _failure(flow.FlowError(status))
        response.headers['Cache-Control'] = 'private, no-store'
    return response


def _response(value, status=200):
    raw = flow.canonical(value)
    if len(raw) > flow.MAX_RESPONSE_BYTES:
        raise flow.FlowError(503)
    return JSONResponse(value, status_code=status, headers=_PRIVATE)


def _failure(exc, request=None):
    error = {'code': exc.code, 'message': str(exc)}
    diagnostic = getattr(exc, 'public_diagnostic', {})
    if exc.status == 503 and exc.code == 'author_unavailable' and type(diagnostic) is dict:
        # FlowError owns validation; the HTTP boundary never copies other fields.
        keys = ('source_request_id', 'correlation_id', 'phase', 'author_subphase', 'author_http_status')
        if all(key in diagnostic for key in keys[:-1]):
            error.update({key: diagnostic[key] for key in keys if key in diagnostic})
            error['message'] = 'Project source initialization failed. Review the original request before retrying.'
    response = _response({'error': error}, exc.status)
    if request is not None and 'correlation_id' in error:
        # Request-local provenance survives BaseHTTPMiddleware's response wrapper.
        # Never trust a request header to preserve a diagnostic response.
        request.state.browser_source_public_failure = True
    return response


async def _raw(request):
    # Authorization has already run. Never let a JSON model consume the body first.
    encodings = request.headers.getlist('content-encoding')
    if len(encodings) > 1 or (encodings and encodings[0].lower() != 'identity'):
        raise flow.FlowError(422)
    if request.headers.get('content-type', '').lower().strip() not in (
            'application/json', 'application/json; charset=utf-8'):
        raise flow.FlowError(422)
    lengths = request.headers.getlist('content-length')
    declared = None
    if lengths:
        if len(lengths) != 1 or not re.fullmatch(r'[0-9]+', lengths[0]) or len(lengths[0]) > 10:
            raise flow.FlowError(422)
        declared = int(lengths[0])
        if declared > flow.MAX_INPUT_BYTES:
            raise flow.FlowError(413)
    transfer = request.headers.getlist('transfer-encoding')
    if transfer and (len(transfer) != 1 or transfer[0].lower() != 'chunked' or declared is not None):
        raise flow.FlowError(422)
    chunks, total = [], 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > flow.MAX_INPUT_BYTES:
            raise flow.FlowError(413)
        chunks.append(chunk)
    if declared is not None and total != declared:
        raise flow.FlowError(422)
    return b''.join(chunks)


async def _get(tenant, project_id, edit_id=None):
    try:
        value = await run_in_threadpool(flow.read, tenant, project_id, edit_id)
        return _response(value)
    except flow.FlowError as exc:
        return _failure(exc)
    except Exception:
        return _failure(flow.FlowError(503))


@router.get('/requests')
async def list_requests(project_id: str, tenant=Depends(deps.require_active_tenant)):
    return await _get(tenant, project_id)


@router.get('/requests/{source_request_id}')
async def get_request(project_id: str, source_request_id: str, request: Request, tenant=Depends(deps.require_active_tenant)):
    if request.query_params.get('view') == 'stage':
        try:
            value, status = await run_in_threadpool(stage.poll, tenant, project_id, source_request_id)
            return _response(value, status)
        except flow.FlowError as exc:
            return _failure(exc, request)
        except Exception:
            return _failure(flow.FlowError(503))
    return await _get(tenant, project_id, source_request_id)


@router.get('/requests/{source_request_id}/export')
async def export_request(project_id: str, source_request_id: str, request: Request,
                         tenant=Depends(deps.require_active_tenant)):
    try:
        # Same-project authorization precedes even query decoding.
        await run_in_threadpool(flow.scope, tenant, project_id)
        if len(request.scope.get('query_string', b'')) > 2048:
            raise flow.FlowError(422)
        bundle, headers = await run_in_threadpool(source_export.export_bundle, tenant, project_id,
                                                 source_request_id, request.query_params.multi_items())
        return Response(bundle, media_type='application/octet-stream', headers=headers)
    except flow.FlowError as exc:
        return _failure(exc)
    except Exception:
        return _failure(flow.FlowError(503))


async def _post(project_id, request, tenant, action, edit_id=None):
    try:
        # Deny revoked/project-foreign callers before reading even one body chunk.
        current = await run_in_threadpool(flow.scope, tenant, project_id, write=True)
        session_id = request.headers.get('x-authority-session-id')
        turn_id = request.headers.get('x-authority-turn-id')
        held = await run_in_threadpool(flow.inspection.authority, tenant, session_id, session_id, turn_id)
        if tuple(map(str, held[:3])) != current:
            raise flow.FlowError(403)
        body = flow.parse_request(await _raw(request), action)
        if action == 'request' and request.headers.get('prefer') == 'respond-async':
            binding, inserted = await run_in_threadpool(stage.admit, tenant, project_id, session_id, turn_id, body)
            response = _response(stage.acknowledgement(project_id, body['source_request_id']), 202)
            if inserted:
                response.background = BackgroundTask(stage.execute, tenant, binding, session_id, turn_id, body)
            return response
        value = await run_in_threadpool(flow.mutate, tenant, project_id, session_id, turn_id, action, edit_id, body)
        # Finishing authority can promote queued intent. Re-resolve the current
        # repository mapping and durable candidate before returning source state.
        value = await run_in_threadpool(flow.read, tenant, project_id,
                                       body['source_request_id'] if action == 'request' else edit_id)
        # The winning call has ended its authority lifetime. Project access must
        # still be current before its private result leaves the server.
        if await run_in_threadpool(flow.scope, tenant, project_id, write=True) != current:
            raise flow.FlowError(403)
        return _response(value)
    except flow.inspection.InspectionError:
        return _failure(flow.FlowError(403))
    except flow.FlowError as exc:
        return _failure(exc, request)
    except Exception:
        return _failure(flow.FlowError(503))


@router.post('/requests')
async def create_request(project_id: str, request: Request, tenant=Depends(deps.require_active_tenant)):
    return await _post(project_id, request, tenant, 'request')


@router.post('/requests/{source_request_id}/confirm')
async def confirm_request(project_id: str, source_request_id: str, request: Request,
                          tenant=Depends(deps.require_active_tenant)):
    return await _post(project_id, request, tenant, 'confirm', source_request_id)


@router.post('/requests/{source_request_id}/recover')
async def recover_request(project_id: str, source_request_id: str, request: Request,
                          tenant=Depends(deps.require_active_tenant)):
    return await _post(project_id, request, tenant, 'recover', source_request_id)


@router.post('/requests/{source_request_id}/reject')
async def reject_request(project_id: str, source_request_id: str, request: Request,
                         tenant=Depends(deps.require_active_tenant)):
    return await _post(project_id, request, tenant, 'reject', source_request_id)


@router.get('/requests/{source_request_id}/preview/{job_id}/asset')
async def preview_asset(project_id: str,source_request_id: str,job_id: str,request: Request,
                        tenant=Depends(deps.require_active_tenant)):
    try:
        await run_in_threadpool(flow.scope,tenant,project_id)
        result=await run_in_threadpool(static_preview.asset,tenant,project_id,source_request_id,job_id,list(request.query_params.multi_items()))
        # All generated bytes remain encoded in inert JSON. Never return the
        # embedded content_type/body as active same-origin HTML or JavaScript.
        return JSONResponse(result,headers={'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff',
            'Content-Security-Policy':"sandbox; default-src 'none'; frame-ancestors 'none'"})
    except flow.FlowError as exc:return _failure(exc)


@router.post('/requests/{source_request_id}/preview/{job_id}')
async def build_preview(project_id: str, source_request_id: str, job_id: str, request: Request,
                        tenant=Depends(deps.require_active_tenant)):
    try:
        # A build is an explicit write. Membership is checked before body read.
        await run_in_threadpool(flow.scope, tenant, project_id, write=True)
        witnesses = static_build.parse_body(await _raw(request))
        result = await run_in_threadpool(static_build.exchange, tenant, project_id, source_request_id,
                                         job_id, witnesses, submit=True)
        return JSONResponse(result, headers=_PRIVATE)
    except flow.FlowError as exc:
        return _failure(exc)
    except Exception:
        return _failure(flow.FlowError(503))


@router.get('/requests/{source_request_id}/preview/{job_id}')
async def check_preview(project_id: str, source_request_id: str, job_id: str, request: Request,
                        tenant=Depends(deps.require_active_tenant)):
    try:
        await run_in_threadpool(flow.scope, tenant, project_id)
        if len(request.scope.get('query_string', b'')) > 2048:
            raise flow.FlowError(422)
        witnesses = source_export.parse_query(request.query_params.multi_items())
        result = await run_in_threadpool(static_build.exchange, tenant, project_id, source_request_id,
                                         job_id, witnesses)
        return JSONResponse(result, headers=_PRIVATE)
    except flow.FlowError as exc:
        return _failure(exc)
    except Exception:
        return _failure(flow.FlowError(503))


@router.get('/requests/{source_request_id}/preview/{job_id}/candidate')
async def read_preview_candidate(project_id: str, source_request_id: str, job_id: str, request: Request,
                                 tenant=Depends(deps.require_active_tenant)):
    try:
        await run_in_threadpool(flow.scope, tenant, project_id)
        if len(request.scope.get('query_string', b'')) > 2048:
            raise flow.FlowError(422)
        witnesses = source_export.parse_query(request.query_params.multi_items())
        result = await run_in_threadpool(static_build.readback, tenant, project_id, source_request_id,
                                         job_id, witnesses)
        return JSONResponse(result, headers=_PRIVATE)
    except flow.FlowError as exc:
        return _failure(exc)
    except Exception:
        return _failure(flow.FlowError(503))


@router.get('/requests/{source_request_id}/preview/{job_id}/chart-state')
async def read_chart_state(project_id: str, source_request_id: str, job_id: str, request: Request,
                           tenant=Depends(deps.require_active_tenant)):
    try:
        await run_in_threadpool(flow.scope, tenant, project_id)
        if len(request.scope.get('query_string', b'')) > 2048:
            raise flow.FlowError(422)
        d = chart_state.descriptor(source_request_id, job_id, request.query_params.multi_items())
        return _response(await run_in_threadpool(chart_state.exchange, tenant, project_id, d))
    except flow.FlowError as exc:
        return _failure(exc)
    except Exception:
        return _failure(flow.FlowError(503))


@router.put('/requests/{source_request_id}/preview/{job_id}/chart-state')
async def save_chart_state(project_id: str, source_request_id: str, job_id: str, request: Request,
                           tenant=Depends(deps.require_active_tenant)):
    try:
        await run_in_threadpool(flow.scope, tenant, project_id, write=True)
        body = chart_state.parse_save(source_request_id, job_id, await _raw(request))
        return _response(await run_in_threadpool(chart_state.exchange, tenant, project_id, body['descriptor'], save=body))
    except flow.FlowError as exc:
        return _failure(exc)
    except Exception:
        return _failure(flow.FlowError(503))
