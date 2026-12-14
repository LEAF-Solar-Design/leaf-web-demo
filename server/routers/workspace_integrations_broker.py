"""Internal integration routes accept only single-use broker delegations."""
import logging

from fastapi import APIRouter, Depends, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

import workspace_integration_executor as ex
from routers.workspace_integrations import require_integrations

_log = logging.getLogger(__name__)

router = APIRouter(prefix="/internal/integrations/broker", dependencies=[Depends(require_integrations)])


async def _dispatch(request, operation):
    headers = {"Cache-Control": "no-store"}
    stage = "delegation"
    try:
        auth = request.headers.getlist("authorization")
        ex.require(len(auth) == 1 and auth[0].startswith("Bearer "), "unauthorized")
        claims = await run_in_threadpool(ex.verify_delegation, auth[0][7:])
        stage = "body"
        body = await ex.read_body(request)
        stage = "catalog" if operation is ex.catalog else "execute"
        result = await run_in_threadpool(operation, claims, body)
        stage = "response"
        return JSONResponse(result, headers=headers)
    except ex.IntegrationError as error:
        code = error.code
    except Exception:
        code = "upstream_unavailable"
    # Only fixed labels and public error codes. Never log exceptions or call data.
    _log.warning("workspace_integration_failed stage=%s code=%s", stage, code)
    return JSONResponse({"ok": False, "code": code}, status_code=ex.STATUS[code], headers=headers)


@router.post("/catalog")
async def broker_catalog(request: Request):
    return await _dispatch(request, ex.catalog)


@router.post("/execute")
async def broker_execute(request: Request):
    return await _dispatch(request, ex.execute)
