"""Local launcher configuration and identity invariants."""
import base64
import importlib.util
import json
from pathlib import Path

import pytest


SPEC = importlib.util.spec_from_file_location(
    "start_local", Path(__file__).with_name("start-local.py"))
local = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(local)


def test_data_layout(tmp_path):
    layout = local.data_layout(tmp_path / "data")
    assert set(layout) == {"drawings", "uploads", "tenants", "grants", "sessions",
                           "state", "identity"}
    assert all(path.is_dir() for path in layout.values())


def test_provider_records(tmp_path):
    paths = local.write_provider_records(tmp_path, "http://127.0.0.1:1234/v1/",
                                         "model", "label")
    assert {path.name for path in paths} == {
        "demo-tenant.provider.json", f"{local.LOCAL_ORG_ID}.provider.json"}
    for path in paths:
        assert json.loads(path.read_text()) == {
            "provider": "openai_compatible", "base_url": "http://127.0.0.1:1234/v1",
            "model": "model", "api_key_env": local.KEY_ENV, "label": "label",
            "turn_timeout_s": 600}


@pytest.mark.parametrize("url", ["http://127.0.0.1:1234/v1",
                                  "http://localhost:11435", "http://[::1]:8080/v1"])
def test_valid_llm_url(url):
    assert local.validate_llm_base_url(url) == url


@pytest.mark.parametrize("url", ["http://10.0.0.5:1234", "http://127.0.0.1/v1",
                                  "https://api.example.com:443",
                                  "http://u:p@127.0.0.1:1234",
                                  "http://127.0.0.1:1234/v1?x=1"])
def test_invalid_llm_url(url):
    with pytest.raises(ValueError):
        local.validate_llm_base_url(url)


def test_env_without_database(tmp_path):
    layout = local.data_layout(tmp_path)
    base = {"DATABASE_URL": "inherited", "KEEP": "yes"}
    env = local.build_env(base, layout, database_url=None, identity=None)
    assert base == {"DATABASE_URL": "inherited", "KEEP": "yes"}
    assert "DATABASE_URL" not in env
    assert env["LEAF_AUTH_LIVE"] == "0"
    assert env["LEAF_ALLOW_LOOPBACK_LLM"] == "1"
    assert env["LEAF_TOOL_SANDBOX_PROVIDER"] == "local-subprocess"
    assert env["LEAF_OFFLINE_MODE"] == "1"
    assert env["LEAF_RUNTIME_ENV"] == "local"


def test_env_with_database(tmp_path):
    layout = local.data_layout(tmp_path)
    identity = {"jwks_file": "jwks.json", "broker_secret": "secret",
                "customization_secret": "custom-secret", "harness_secret": "harness-secret"}
    env = local.build_env({"LEAF_CUSTOMIZATION_R5_MODE": "internal"}, layout,
                          database_url="postgresql://local", identity=identity)
    assert env["LEAF_AUTH_LIVE"] == "1"
    assert env["LEAF_SESSIONS_STORE"] == "postgres"
    assert env["LEAF_SESSION_ANNEX_STORE"] == "postgres"
    assert env["LEAF_AUTH0_ISSUER"] == local.ISSUER
    assert env["LEAF_AUTH0_AUDIENCE"] == local.AUDIENCE
    assert env["LEAF_AUTH0_JWKS_FILE"] == "jwks.json"
    assert env["LEAF_CUSTOMIZATION_R5_MODE"] == "internal"
    assert env["LEAF_CUSTOMIZATION_R6_MODE"] == "all"
    assert env["LEAF_CUSTOMIZATION_DB"] == str(layout["state"] / "customization.db")
    assert env["LEAF_CUSTOMIZATION_CONFIRMATION_SECRET"] == "custom-secret"
    assert env["LEAF_HARNESS_SECRET"] == "harness-secret"
    with pytest.raises(ValueError):
        local.build_env({}, layout, database_url="postgresql://local", identity=None)


def test_identity(tmp_path):
    cryptography = pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    first = local.ensure_identity(tmp_path)
    key = (tmp_path / "signing-key.pem").read_bytes()
    second = local.ensure_identity(tmp_path)
    assert key == (tmp_path / "signing-key.pem").read_bytes()
    assert first["broker_secret"] == second["broker_secret"]
    for name, filename in (("customization_secret", "customization-secret"),
                           ("harness_secret", "harness-secret")):
        assert first[name] == second[name]
        assert (tmp_path / filename).read_text().strip() == first[name]
        assert len(first[name]) == 64
        int(first[name], 16)
    assert all((tmp_path / name).is_file() for name in
               ("signing-key.pem", "jwks.json", "broker-secret", "customization-secret",
                "harness-secret", "token"))
    parts = second["token"].split(".")
    assert len(parts) == 3
    decode = lambda part: base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
    payload = json.loads(decode(parts[1]))
    assert payload["sub"] == local.LOCAL_SUBJECT
    assert payload[local.CLAIM_NS + "tenant_id"] == local.LOCAL_ORG_ID
    assert payload["exp"] - payload["iat"] == 30 * 24 * 60 * 60
    jwk = json.loads((tmp_path / "jwks.json").read_text())["keys"][0]
    public = rsa.RSAPublicNumbers(int.from_bytes(decode(jwk["e"]), "big"),
                                   int.from_bytes(decode(jwk["n"]), "big")).public_key()
    public.verify(decode(parts[2]), ".".join(parts[:2]).encode(),
                  padding.PKCS1v15(), hashes.SHA256())


def test_slim_commands(tmp_path):
    commands = local.slim_commands(tmp_path, api_port=8131, web_port=8080,
                                   upstream="http://127.0.0.1:8130",
                                   pro_url="http://127.0.0.1:5175", token="jwt")
    assert [entry[0] for entry in commands] == ["slim-api", "slim-web"]
    api, web = commands
    assert api[1][-2:] == ["--port", "8131"]
    assert api[2] == tmp_path / "api"
    assert api[3] == {"UPSTREAM_BASE_URL": "http://127.0.0.1:8130",
                      "ENV": "development", "DEV_AUTH_BYPASS": "true",
                      "TURNSTILE_SITE_KEY": "", "CORS_ORIGINS":
                      "http://127.0.0.1:8080,http://localhost:8080",
                      "DEV_UPSTREAM_BEARER_TOKEN": "jwt"}
    assert web[1][-2:] == ["-p", "8080"]
    assert web[2] == tmp_path / "web"
    assert web[3] == {"NEXT_PUBLIC_API_BASE": "http://127.0.0.1:8131",
                      "NEXT_PUBLIC_OLD_STUDIO_URL": "http://127.0.0.1:5175"}


def test_print_env_and_slim_requires_database(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv(local.KEY_ENV, "private-key")
    monkeypatch.setenv("NPM_CONFIG__AUTH", "leak-me")
    monkeypatch.delenv("LEAF_OFFLINE_MODE", raising=False)
    assert local.main(["--print-env", "--data-dir", str(tmp_path)]) == 0
    output = capsys.readouterr().out
    env = json.loads(output)
    assert env["LEAF_AUTH_LIVE"] == "0"
    assert env["LEAF_OFFLINE_MODE"] == "1"
    assert local.KEY_ENV not in env
    assert "private-key" not in output
    assert "NPM_CONFIG__AUTH" not in output
    assert "leak-me" not in output
    assert local.main(["--slim-dir", str(tmp_path), "--data-dir", str(tmp_path)]) == 2


def test_print_env_reaches_captured_stdout(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert local.main(["--print-env", "--data-dir", str(tmp_path)]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["LEAF_AUTH_LIVE"] == "0"


def test_print_env_redacts_full_mode(tmp_path, monkeypatch, capsys):
    pytest.importorskip("cryptography")
    monkeypatch.setenv("DATABASE_URL", "postgresql://leaf:pw@127.0.0.1:5433/leaf")
    monkeypatch.setenv("INHERITED_TOKEN", "private-token")
    monkeypatch.setenv("INHERITED_URL", "https://user:otherpw@example.com/path")
    assert local.main(["--print-env", "--data-dir", str(tmp_path)]) == 0
    output = capsys.readouterr().out
    env = json.loads(output)
    assert "DATABASE_URL" not in env
    assert "INHERITED_URL" not in env
    assert "leaf:pw@" not in output
    assert "user:otherpw@" not in output
    assert "INHERITED_TOKEN" not in env
    assert env["LEAF_BROKER_SECRET"] == "<redacted>"
    assert all(value == "<redacted>" for key, value in env.items()
               if any(word in key.upper() for word in ("SECRET", "TOKEN", "KEY")))


def test_print_env_omits_inherited_database_query_password(tmp_path, monkeypatch, capsys):
    pytest.importorskip("cryptography")
    monkeypatch.setenv("DATABASE_URL",
                       "postgresql://leaf@127.0.0.1:5433/leaf?password=private-password")
    assert local.main(["--print-env", "--data-dir", str(tmp_path)]) == 0
    output = capsys.readouterr().out
    assert "DATABASE_URL" not in json.loads(output)
    assert "private-password" not in output


def test_database_url_option_is_rejected(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(SystemExit) as exc:
        local.main(["--database-url", "postgresql://local"])
    assert exc.value.code == 2
