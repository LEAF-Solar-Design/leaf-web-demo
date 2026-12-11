"""One-time local Studio sign-in for the offline launcher."""
from __future__ import annotations

import hashlib
import os
import secrets
from pathlib import Path
from threading import Lock

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as RoutingHTTPException

router = APIRouter(include_in_schema=False)
_login_lock = Lock()


def _identity_dir() -> Path:
    directory = os.environ.get("LEAF_LOCAL_LOGIN_DIR")
    if (os.environ.get("LEAF_OFFLINE_MODE") == "1"
            and os.environ.get("LEAF_RUNTIME_ENV") == "local"
            and directory and Path(directory).is_dir()):
        return Path(directory)
    raise RoutingHTTPException(404)


def _exchange_code(directory: Path, code: str) -> str:
    code_hash = directory / "login-code.sha256"
    failures = directory / "login-code.failures"
    used = directory / "login-code.used"
    normalized = code.strip().upper().replace("-", "").replace(" ", "")
    digest = hashlib.sha256(normalized.encode("utf-8", errors="surrogatepass")).hexdigest()
    invalid = HTTPException(401, "Invalid or expired sign-in code")

    # Serialize the compare, failure bookkeeping, and consume in this process.
    with _login_lock:
        try:
            expected = code_hash.read_bytes().strip()
        except FileNotFoundError:
            raise invalid from None

        if not secrets.compare_digest(digest.encode("ascii"), expected):
            try:
                count = int(failures.read_text(encoding="ascii")) + 1
            except FileNotFoundError:
                count = 1
            except ValueError:
                count = 5
            failures.write_text(str(count), encoding="ascii")
            if count >= 5:
                code_hash.unlink(missing_ok=True)
            raise invalid

        try:
            token = (directory / "token").read_text(encoding="ascii").strip()
        except (OSError, ValueError):
            raise HTTPException(503, "Local identity unavailable") from None
        if not token:
            raise HTTPException(503, "Local identity unavailable")
        try:
            os.replace(code_hash, used)
        except FileNotFoundError:
            raise invalid from None
        used.unlink(missing_ok=True)
        return token


@router.get("/api/local/login")
def local_login_status():
    _identity_dir()
    return {"enabled": True}


@router.post("/api/local/login")
async def local_login(request: Request):
    directory = _identity_dir()
    if request.client is None or request.client.host not in {"127.0.0.1", "::1"}:
        raise HTTPException(403, "Local sign-in requires loopback")
    # Require JSON so a cross-origin form cannot spend the failure budget.
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(422, "Expected a JSON sign-in code")
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(422, "Expected a JSON sign-in code") from None
    if not isinstance(body, dict) or not isinstance(body.get("code"), str):
        raise HTTPException(422, "Expected a JSON sign-in code")

    token = await run_in_threadpool(_exchange_code, directory, body["code"])
    return JSONResponse({"token": token}, headers={"Cache-Control": "no-store"})
