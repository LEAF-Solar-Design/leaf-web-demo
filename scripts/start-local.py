#!/usr/bin/env python3
"""Start the local Pro Studio stack and, optionally, a Slim Studio checkout."""
from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

LOCAL_ORG_ID = "00000000-0000-0000-0000-000000000001"
LOCAL_SUBJECT = "local|owner"
ISSUER = "https://test-identity.leaf.invalid/local/"
AUDIENCE = "https://test-identity.leaf.invalid/api"
CLAIM_NS = "https://test-identity.leaf.invalid/"
KEY_ENV = "LEAF_PROVIDER_KEY_LOCAL"
LOGIN_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def data_layout(root: Path) -> dict[str, Path]:
    layout = {name: root / name for name in
              ("drawings", "uploads", "tenants", "grants", "sessions", "state", "identity",
               "tenant-tools", "bin")}
    layout["tenant-git"] = layout["tenants"] / "tenant-git"
    for directory in layout.values():
        directory.mkdir(parents=True, exist_ok=True)
    return layout


def _atomic_write(path: Path, content: str, mode: int | None = None) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", delete=False) as stream:
            temporary = Path(stream.name)
            if mode is not None:
                os.chmod(temporary, mode)
            stream.write(content)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def mint_login_code(identity_dir: Path) -> str:
    code = "".join(secrets.choice(LOGIN_CODE_ALPHABET) for _ in range(8))
    digest = hashlib.sha256(code.encode("ascii")).hexdigest()
    (identity_dir / "login-code.failures").unlink(missing_ok=True)
    _atomic_write(identity_dir / "login-code.sha256", digest, 0o600)
    return f"{code[:4]}-{code[4:]}"


def write_provider_records(grants: Path, base_url: str, model: str, label: str) -> list[Path]:
    grants.mkdir(parents=True, exist_ok=True)
    record = {"provider": "openai_compatible", "base_url": base_url.rstrip("/"),
              "model": model, "api_key_env": KEY_ENV, "label": label,
              "turn_timeout_s": 600}
    paths = [grants / f"{name}.provider.json" for name in ("demo-tenant", LOCAL_ORG_ID)]
    for path in paths:
        _atomic_write(path, json.dumps(record, indent=2) + "\n")
    return paths


def validate_llm_base_url(url: str) -> str:
    trimmed = url.rstrip("/")
    try:
        parsed = urllib.parse.urlsplit(trimmed)
        port = parsed.port
        host = parsed.hostname
    except ValueError as exc:
        raise ValueError("--llm-base-url needs a loopback HTTP(S) URL with an explicit port") from exc
    if (parsed.scheme not in ("http", "https") or host not in
            ("127.0.0.1", "localhost", "::1") or port is None or
            parsed.username is not None or parsed.password is not None or
            parsed.query or parsed.fragment or not parsed.netloc or
            (host == "::1" and not parsed.netloc.startswith("["))):
        raise ValueError("--llm-base-url needs a loopback HTTP(S) URL with an explicit port")
    return trimmed


COMPILE_CHECKER_NAMES = ("tool-check", "tool-check-portable", "tool-check-portable.exe")


def find_compile_checker(directory: Path | None) -> dict[str, str] | None:
    """Return the Branch compile checker binary and refs in DIR, or None. Never raises."""
    if directory is None:
        return None
    try:
        refs = directory / "refs"
        if not refs.is_dir():
            return None
        for name in COMPILE_CHECKER_NAMES:
            candidate = directory / name
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return {"bin": str(candidate), "refs": str(refs)}
    except OSError:
        return None
    return None


def compile_checker_hint() -> str:
    rid = ("win-x64" if os.name == "nt" else
           "osx-arm64" if sys.platform == "darwin" else "linux-x64")
    return ("AutoCAD tool builds need the Branch compile checker (tool-check plus refs/) in "
            "--compile-checker: dotnet publish harness/branch-compile/ToolCheckPortable.csproj "
            f"-r {rid} --self-contained")


def build_env(base: dict, layout: dict, *, database_url: str | None,
              identity: dict | None, signer: dict | None = None,
              compile_checker: Path | None = None, web_port: int = 5175) -> dict:
    env = dict(base)
    env.update({
        "APS_LIVE": "0", "LEAF_OFFLINE_MODE": "1", "LEAF_RUNTIME_ENV": "local",
        "LEAF_TELEMETRY_DISABLED": "1", "LEAF_BLOB_STORE": "filesystem",
        "LEAF_STORE_DIR": str(layout["drawings"]), "LEAF_UPLOADS_DIR": str(layout["uploads"]),
        "LEAF_TENANTS_DIR": str(layout["tenants"]), "LEAF_GRANTS_DIR": str(layout["grants"]),
        "LEAF_SESSIONS_DIR": str(layout["sessions"]),
        "BROKER_LEDGER": str(layout["state"] / "broker_ledger.jsonl"),
        "BROKER_TENANTS": str(layout["state"] / "broker_tenants.json"),
        "LEAF_ALLOW_LOOPBACK_LLM": "1", KEY_ENV: base.get(KEY_ENV) or "local-no-key",
        "LEAF_TOOL_SANDBOX_PROVIDER": "local-subprocess",
        "LEAF_BIND_HOST": "127.0.0.1",
    })
    env.setdefault("LEAF_TENANT_GIT_DIR", str(layout["tenant-git"]))
    found_checker = find_compile_checker(compile_checker)
    if found_checker is not None:
        env.setdefault("LEAF_BRANCH_COMPILE_BIN", found_checker["bin"])
        env.setdefault("LEAF_BRANCH_COMPILE_REFS", found_checker["refs"])
    if database_url:
        if identity is None:
            raise ValueError("identity is required with DATABASE_URL")
        env.update({
            "DATABASE_URL": database_url, "LEAF_SESSIONS_STORE": "postgres",
            "LEAF_SESSION_ANNEX_STORE": "postgres", "LEAF_AUTH_LIVE": "1",
            "LEAF_AUTH0_JWKS_FILE": identity["jwks_file"], "LEAF_AUTH0_ISSUER": ISSUER,
            "LEAF_AUTH0_AUDIENCE": AUDIENCE, "LEAF_TENANT_CLAIM_NS": CLAIM_NS,
            "LEAF_BROKER_SECRET": identity["broker_secret"],
            "LEAF_LOCAL_LOGIN_DIR": str(layout["identity"]),
        })
        for key, value in {
                # Live local auth needs an allowlist that start-leaf.py can extend.
                "LEAF_CORS_ORIGINS": f"http://127.0.0.1:{web_port},http://localhost:{web_port}",
                # Enable uploads for single-user loopback Studio. Production defaults to disabled.
                "LEAF_UPLOAD_IMPORT_MUTATIONS_ENABLED": "1",
                # Account-upload import (platform store) reads PostgreSQL drawing and upload rows;
                # the legacy stores leave none, so "Open in Studio" imports 404 without these.
                "LEAF_DRAWING_STORE": "postgres",
                "LEAF_UPLOAD_STORE": "postgres",
                "LEAF_BLOB_STORE": "filesystem",
                "LEAF_CUSTOMIZATION_R5_MODE": "all",
                "LEAF_CUSTOMIZATION_R6_MODE": "all",
                "LEAF_CUSTOMIZATION_DB": str(layout["state"] / "customization.db"),
                "LEAF_CUSTOMIZATION_CONFIRMATION_SECRET": identity["customization_secret"],
                "LEAF_HARNESS_SECRET": identity["harness_secret"],
                "LEAF_TENANT_TOOLS_DIR": str(layout["tenant-tools"]),
                "LEAF_PLUGIN_BUILDER": "all",
                "LEAF_STUDIO_INLINE_REVIEW": "internal",
                "LEAF_CUSTOMIZATION_INTERNAL_TENANTS": LOCAL_ORG_ID,
        }.items():
            env.setdefault(key, value)
        if signer is not None:
            env.setdefault("LEAF_TOOL_SIGNER_KEY_FILE", signer["signer_pem"])
        checker = layout["bin"] / ("archicad-check-win/archicad-check.exe" if os.name == "nt"
                                   else "archicad-check")
        if checker.is_file():
            env.setdefault("LEAF_ARCHICAD_COMPILE_BIN", str(checker))
    else:
        env.pop("DATABASE_URL", None)
        env.pop("LEAF_LOCAL_LOGIN_DIR", None)
        env["LEAF_AUTH_LIVE"] = "0"
    return env


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _redact_env_value(key: str, value: str) -> str:
    if any(word in key.upper() for word in ("SECRET", "TOKEN", "PASSWORD", "KEY", "DATABASE")):
        return "<redacted>"
    try:
        parsed = urllib.parse.urlsplit(value)
        if parsed.password is None:
            return value
    except ValueError:
        return value
    userinfo, _, host = parsed.netloc.rpartition("@")
    user, _, _ = userinfo.partition(":")
    return urllib.parse.urlunsplit(parsed._replace(
        netloc=f"{user}:<redacted>@{host}"))


def ensure_identity(identity_dir: Path) -> dict:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    identity_dir.mkdir(parents=True, exist_ok=True)
    key_file = identity_dir / "signing-key.pem"
    jwks_file = identity_dir / "jwks.json"
    if key_file.exists():
        key = serialization.load_pem_private_key(key_file.read_bytes(), password=None)
    else:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
        _atomic_write(key_file, pem.decode("ascii"), 0o600)
    public = key.public_key().public_numbers()
    jwk = {"kty": "RSA", "kid": "local-1", "use": "sig", "alg": "RS256",
           "n": _b64(public.n.to_bytes((public.n.bit_length() + 7) // 8, "big")),
           "e": _b64(public.e.to_bytes((public.e.bit_length() + 7) // 8, "big"))}
    _atomic_write(jwks_file, json.dumps({"keys": [jwk]}) + "\n", 0o600)
    identity_secrets = {}
    for name, filename in (("broker_secret", "broker-secret"),
                           ("customization_secret", "customization-secret"),
                           ("harness_secret", "harness-secret")):
        secret_file = identity_dir / filename
        if secret_file.exists():
            identity_secrets[name] = secret_file.read_text(encoding="ascii").strip()
        else:
            identity_secrets[name] = secrets.token_hex(32)
            _atomic_write(secret_file, identity_secrets[name] + "\n", 0o600)
    now = int(time.time())
    claims = {"iss": ISSUER, "aud": AUDIENCE, "sub": LOCAL_SUBJECT,
              "iat": now, "nbf": now, "exp": now + 30 * 24 * 60 * 60,
              CLAIM_NS + "tenant_id": LOCAL_ORG_ID,
              CLAIM_NS + "org_id": LOCAL_ORG_ID,
              CLAIM_NS + "tier": "self_hosted"}
    head = _b64(json.dumps({"alg": "RS256", "kid": "local-1", "typ": "JWT"}).encode())
    body = _b64(json.dumps(claims).encode())
    message = f"{head}.{body}".encode("ascii")
    signature = key.sign(message, padding.PKCS1v15(), hashes.SHA256())
    token = f"{head}.{body}.{_b64(signature)}"
    _atomic_write(identity_dir / "token", token + "\n", 0o600)
    return {"jwks_file": str(jwks_file), "token": token, **identity_secrets}


def ensure_local_signer(identity_dir: Path) -> dict:
    signer_pem = identity_dir / "local-signer.pem"
    keyring = identity_dir / "local-keyring.json"
    server_dir = str(Path(__file__).resolve().parent.parent / "server")
    sys.path.insert(0, server_dir)
    try:
        from branch_tools.online_signer import generate_local_signer

        key_id = generate_local_signer(signer_pem, keyring)
    finally:
        sys.path.remove(server_dir)
    return {"signer_pem": str(signer_pem), "keyring": str(keyring), "key_id": key_id}


def seed_database(repo: Path, database_url: str) -> None:
    script = r'''
import importlib.util
import sys
import uuid
from pathlib import Path
pkg = Path(sys.argv[1]) / "platform"
spec = importlib.util.spec_from_file_location(
    "leaf_platform", pkg / "__init__.py", submodule_search_locations=[str(pkg)])
module = importlib.util.module_from_spec(spec)
sys.modules["leaf_platform"] = module
spec.loader.exec_module(module)
from leaf_platform import db, store
db.apply_migration()
with db.cursor() as cur:
    cur.execute("INSERT INTO orgs (org_id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (sys.argv[2], "Local Studio"))
store.create_identity_binding(uuid.UUID(sys.argv[2]), "auth0", sys.argv[3], role="owner")
'''
    with tempfile.TemporaryDirectory() as cwd:
        result = subprocess.run([sys.executable, "-c", script, str(repo), LOCAL_ORG_ID,
                                 LOCAL_SUBJECT], cwd=cwd,
                                env={**os.environ, "DATABASE_URL": database_url},
                                capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(result.stderr.strip().splitlines()[-1] if result.stderr.strip()
                           else f"database seed exited {result.returncode}")


def slim_commands(slim_dir: Path, *, api_port: int, web_port: int, upstream: str,
                  pro_url: str, token: str | None) -> list[tuple[str, list[str], Path, dict]]:
    uv, npx = "uv", "npx"
    if os.name == "nt":
        uv, npx = shutil.which("uv"), shutil.which("npx")
        if not uv or not npx:
            raise RuntimeError("Slim Studio needs uv and npx on PATH")
    return [
        ("slim-api", [uv, "run", "uvicorn", "leaf_studio_api.main:app", "--host",
                      "127.0.0.1", "--port", str(api_port)], slim_dir / "api",
         {"UPSTREAM_BASE_URL": upstream, "ENV": "development", "DEV_AUTH_BYPASS": "true",
          "TURNSTILE_SITE_KEY": "", "CORS_ORIGINS":
          f"http://127.0.0.1:{web_port},http://localhost:{web_port}",
          "DEV_UPSTREAM_BEARER_TOKEN": token or ""}),
        ("slim-web", [npx, "next", "dev", "-H", "127.0.0.1", "-p", str(web_port)],
         slim_dir / "web", {"NEXT_PUBLIC_API_BASE": f"http://127.0.0.1:{api_port}",
                            "NEXT_PUBLIC_OLD_STUDIO_URL": pro_url}),
    ]


def _stop_slim(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    else:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)


def _stop_pro(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            proc.send_signal(signal.SIGINT)
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _wait_http(url: str, proc: subprocess.Popen, pro: subprocess.Popen) -> None:
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        if proc.poll() is not None or pro.poll() is not None:
            raise RuntimeError(f"service exited before {url} became ready")
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                if response.status == 200:
                    return
        except Exception:
            pass
        time.sleep(1)
    raise RuntimeError(f"timed out waiting for {url}")


def _operator_stop(signum, frame) -> None:
    raise KeyboardInterrupt


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path("~/leaf-local"))
    parser.add_argument("--llm-base-url", default="http://127.0.0.1:1234/v1")
    parser.add_argument("--llm-model", default="local-model")
    parser.add_argument("--llm-label", default="local LLM")
    parser.add_argument("--slim-dir", type=Path)
    parser.add_argument("--slim-api-port", type=int, default=8131)
    parser.add_argument("--slim-web-port", type=int, default=8080)
    parser.add_argument("--web-port", type=int, default=5175,
                        help="Pro Studio web port (default 5175; also sets the CORS origins)")
    parser.add_argument("--print-env", action="store_true")
    parser.add_argument("--no-web", action="store_true")
    parser.add_argument("--compile-checker", type=Path,
                        help="Branch compile checker dir (default <data>/bin/branch-compile)")
    args = parser.parse_args(argv)
    if not 1024 <= args.web_port <= 65535:
        print("--web-port must be between 1024 and 65535", file=sys.stderr, flush=True)
        return 2
    database_url = os.environ.get("DATABASE_URL")
    try:
        llm_url = validate_llm_base_url(args.llm_base_url)
    except ValueError as exc:
        print(str(exc), file=sys.stderr, flush=True)
        return 2
    if args.slim_dir and not database_url:
        print("Slim Studio needs DATABASE_URL in the environment", file=sys.stderr, flush=True)
        return 2
    if args.slim_dir:
        args.slim_dir = args.slim_dir.expanduser().resolve()
        if not all((args.slim_dir / name).is_dir() for name in ("api", "web")):
            print("--slim-dir needs a leaf-studio checkout with api/ and web/", file=sys.stderr,
                  flush=True)
            return 2
    root = args.data_dir.expanduser().resolve()
    layout = data_layout(root)
    write_provider_records(layout["grants"], llm_url, args.llm_model, args.llm_label)
    repo = Path(__file__).resolve().parent.parent
    login_hash = None
    try:
        identity = ensure_identity(layout["identity"]) if database_url else None
        signer = ensure_local_signer(layout["identity"]) if database_url else None
        if database_url and not args.print_env:
            seed_database(repo, database_url)
        checker_dir = (args.compile_checker.expanduser().resolve() if args.compile_checker
                       else layout["bin"] / "branch-compile")
        env = build_env(os.environ, layout, database_url=database_url, identity=identity,
                        signer=signer, compile_checker=checker_dir, web_port=args.web_port)
        if args.print_env:
            shown = {key: _redact_env_value(key, value) for key, value in env.items()
                     if os.environ.get(key) != value}
            print(json.dumps(shown, sort_keys=True), flush=True)
            return 0
        login_hash = layout["identity"] / "login-code.sha256" if identity else None
        if login_hash is not None:
            login_hash.unlink(missing_ok=True)
        ready = layout["state"] / "ready.json"
        ready.unlink(missing_ok=True)
        command = [sys.executable, str(repo / "scripts" / "start-leaf.py"),
                   "--with-harness", "--no-canonical-worker", "--strict-ports",
                   "--web-port", str(args.web_port), "--ready-file", str(ready)]
        if args.no_web:
            command.append("--no-web")
        previous_term = signal.signal(signal.SIGTERM, _operator_stop)
        try:
            pro = subprocess.Popen(command, cwd=repo, env=env,
                                   creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP
                                                  if os.name == "nt" else 0))
        except BaseException:
            signal.signal(signal.SIGTERM, previous_term)
            raise
        slim: list[subprocess.Popen] = []
        slim_job = None
        slim_launcher = None
        try:
            deadline = time.monotonic() + 600
            while not ready.exists():
                if pro.poll() is not None:
                    return pro.returncode
                if time.monotonic() >= deadline:
                    raise RuntimeError("timed out waiting for Pro Studio ready.json")
                time.sleep(1)
            ports = json.loads(ready.read_text(encoding="utf-8"))["ports"]
            pro_url = f"http://127.0.0.1:{ports['web']}" if "web" in ports else "(web disabled)"
            if args.slim_dir:
                if os.name == "nt":
                    try:
                        spec = importlib.util.spec_from_file_location(
                            "_leaf_start_leaf", repo / "scripts" / "start-leaf.py")
                        slim_launcher = importlib.util.module_from_spec(spec)
                        spec.loader.exec_module(slim_launcher)
                        slim_job = slim_launcher._make_win_job()
                    except Exception:
                        slim_launcher = None  # taskkill remains the fallback
                for name, argv, cwd, extra in slim_commands(
                        args.slim_dir, api_port=args.slim_api_port, web_port=args.slim_web_port,
                        upstream=f"http://127.0.0.1:{ports['app']}", pro_url=pro_url,
                        token=identity["token"] if identity else None):
                    proc = subprocess.Popen(argv, cwd=cwd, env={**env, **extra},
                                            creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP
                                                           if os.name == "nt" else 0),
                                            start_new_session=os.name != "nt")
                    slim.append(proc)
                    if slim_job is not None:
                        try:
                            slim_launcher._assign_to_job(proc)
                        except Exception:
                            pass
                    url = (f"http://127.0.0.1:{args.slim_api_port}/api/auth/config"
                           if name == "slim-api" else f"http://127.0.0.1:{args.slim_web_port}/")
                    _wait_http(url, proc, pro)
            print(f"Pro Studio: {pro_url}", flush=True)
            if slim:
                print(f"Slim Studio: http://127.0.0.1:{args.slim_web_port}", flush=True)
            print(f"Local LLM: {llm_url} ({args.llm_model})", flush=True)
            print(f"Data: {root}", flush=True)
            if not env.get("LEAF_BRANCH_COMPILE_BIN"):
                print(compile_checker_hint(), flush=True)
            if login_hash is not None:
                code = mint_login_code(layout["identity"])
                if "web" in ports:
                    print(f"Sign in: {pro_url}/#leaf-local-login={code} (one use)", flush=True)
                else:
                    print(f"Sign-in code: {code} (one use)", flush=True)
            if signer is not None:
                print("CAD hosts (Archicad/Revit Leaf bridge): set LEAF_LOCAL_MODE=1 "
                      f"LEAF_PLATFORM_ORIGIN={pro_url}\n"
                      f"  LEAF_LOCAL_TOKEN_FILE={layout['identity'] / 'token'} "
                      f"LEAF_LOCAL_KEYRING_FILE={signer['keyring']}", flush=True)
            while pro.poll() is None:
                if any(proc.poll() is not None for proc in slim):
                    raise RuntimeError("Slim Studio exited")
                if login_hash is not None and not login_hash.exists():
                    code = mint_login_code(layout["identity"])
                    print(f"Sign-in code for another window: {code} (one use)", flush=True)
                time.sleep(1)
            return pro.returncode
        except (KeyboardInterrupt, SystemExit):
            return 0
        finally:
            for proc in reversed(slim):
                _stop_slim(proc)
            if slim_job is not None:
                try:
                    from ctypes import wintypes
                    k32, job = slim_job
                    k32.CloseHandle.argtypes = [wintypes.HANDLE]
                    k32.CloseHandle(job)
                except Exception:
                    pass
            _stop_pro(pro)
            signal.signal(signal.SIGTERM, previous_term)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"start-local: {exc}", file=sys.stderr, flush=True)
        return 1
    finally:
        if login_hash is not None:
            login_hash.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
