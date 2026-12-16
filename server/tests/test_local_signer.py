"""The local signing key is trusted only when offline signing is enabled."""
import base64
import json

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from branch_tools import online_signer


def test_generate_local_signer_reuses_key_and_writes_public_keyring(tmp_path):
    pem = tmp_path / "private" / "signer.pem"
    keyring = tmp_path / "trust" / "keyring.json"

    key_id = online_signer.generate_local_signer(pem, keyring)
    pem_bytes = pem.read_bytes()
    document = json.loads(keyring.read_text(encoding="utf-8"))
    assert document["schema"] == "leaf.local-keyring.v1"
    key, = document["keys"]
    assert key["alg"] == "ECDSA_P256_SHA256"
    spki = base64.b64decode(key["spki_der_b64"], validate=True)
    assert key["key_id"] == key_id == online_signer.key_id_for_spki(spki)

    assert online_signer.generate_local_signer(pem, keyring) == key_id
    assert pem.read_bytes() == pem_bytes


def test_explicit_offline_signer_produces_verifiable_envelope(tmp_path, monkeypatch):
    pem = tmp_path / "signer.pem"
    key_id = online_signer.generate_local_signer(pem, tmp_path / "keyring.json")
    monkeypatch.delenv(online_signer._ENV, raising=False)
    monkeypatch.setenv("LEAF_OFFLINE_MODE", "1")
    monkeypatch.setenv("LEAF_TOOL_SIGNER_KEY_FILE", str(pem))

    signer = online_signer.configured_signer()
    assert isinstance(signer, online_signer.LocalKeySigner)
    assert signer.key_id == key_id
    envelope = json.loads(online_signer.sign_envelope_v2(
        signer, name="example-tool", version="1.0.0", package_digest="a" * 64,
        tiers=["studio"], audience_tenant="46b72876-c6c2-4a57-be14-1466cebea4c1",
        signed_at="2026-12-11T12:00:00Z",
    ))
    signature = bytes.fromhex(envelope.pop("signature"))
    assert envelope["key_id"] == key_id
    public_key = serialization.load_pem_private_key(pem.read_bytes(), password=None).public_key()
    public_key.verify(signature, online_signer.canonical_json(envelope), ec.ECDSA(hashes.SHA256()))


def test_key_file_alone_does_not_enable_local_signing(tmp_path, monkeypatch):
    pem = tmp_path / "signer.pem"
    online_signer.generate_local_signer(pem, tmp_path / "keyring.json")
    monkeypatch.delenv(online_signer._ENV, raising=False)
    monkeypatch.delenv("LEAF_OFFLINE_MODE", raising=False)
    monkeypatch.setenv("LEAF_TOOL_SIGNER_KEY_FILE", str(pem))

    assert online_signer.configured_signer() is None


def test_invalid_local_key_failure_does_not_expose_path_or_contents(tmp_path, monkeypatch):
    pem = tmp_path / "invalid.pem"
    contents = "invalid private key contents"
    pem.write_text(contents, encoding="utf-8")
    monkeypatch.delenv(online_signer._ENV, raising=False)
    monkeypatch.setenv("LEAF_OFFLINE_MODE", "1")
    monkeypatch.setenv("LEAF_TOOL_SIGNER_KEY_FILE", str(pem))

    with pytest.raises(online_signer.SignerUnavailable) as exc:
        online_signer.configured_signer()
    assert str(exc.value) == "local signer unavailable"
    assert str(pem) not in str(exc.value)
    assert contents not in str(exc.value)


def _start_local():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "scripts" / "start-local.py"
    spec = importlib.util.spec_from_file_location("_leaf_start_local_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_LOCAL_IDENTITY = {"jwks_file": "jwks.json", "broker_secret": "b", "customization_secret": "c",
                   "harness_secret": "h"}


def test_start_local_inline_review_defaults_full_mode_only_and_caller_wins(tmp_path):
    start_local = _start_local()
    layout = start_local.data_layout(tmp_path / "data")

    env = start_local.build_env({}, layout, database_url="postgresql://local/db",
                                identity=_LOCAL_IDENTITY)
    assert env["LEAF_STUDIO_INLINE_REVIEW"] == "internal"
    assert env["LEAF_CUSTOMIZATION_INTERNAL_TENANTS"] == start_local.LOCAL_ORG_ID

    caller = {"LEAF_STUDIO_INLINE_REVIEW": "off", "LEAF_CUSTOMIZATION_INTERNAL_TENANTS": "other"}
    env = start_local.build_env(caller, layout, database_url="postgresql://local/db",
                                identity=_LOCAL_IDENTITY)
    assert env["LEAF_STUDIO_INLINE_REVIEW"] == "off"
    assert env["LEAF_CUSTOMIZATION_INTERNAL_TENANTS"] == "other"

    env = start_local.build_env({}, layout, database_url=None, identity=None)
    assert "LEAF_STUDIO_INLINE_REVIEW" not in env
    assert "LEAF_CUSTOMIZATION_INTERNAL_TENANTS" not in env


def test_start_local_cors_origins_follow_web_port_and_caller_wins(tmp_path):
    start_local = _start_local()
    layout = start_local.data_layout(tmp_path / "data")
    kwargs = {"database_url": "postgresql://local/db", "identity": _LOCAL_IDENTITY}

    env = start_local.build_env({}, layout, **kwargs)
    assert env["LEAF_CORS_ORIGINS"] == "http://127.0.0.1:5175,http://localhost:5175"

    env = start_local.build_env({}, layout, web_port=5375, **kwargs)
    assert env["LEAF_CORS_ORIGINS"] == "http://127.0.0.1:5375,http://localhost:5375"

    env = start_local.build_env({"LEAF_CORS_ORIGINS": "http://example.test"}, layout,
                               web_port=5375, **kwargs)
    assert env["LEAF_CORS_ORIGINS"] == "http://example.test"


def test_start_local_compile_checker_needs_binary_and_refs_and_caller_wins(tmp_path):
    start_local = _start_local()
    layout = start_local.data_layout(tmp_path / "data")
    checker_dir = tmp_path / "branch-compile"

    assert start_local.find_compile_checker(checker_dir) is None  # missing dir never raises
    checker_dir.mkdir()
    binary = checker_dir / "tool-check-portable"
    binary.write_bytes(b"")
    binary.chmod(0o755)
    assert start_local.find_compile_checker(checker_dir) is None  # refs/ is required
    (checker_dir / "refs").mkdir()

    env = start_local.build_env({}, layout, database_url=None, identity=None,
                                compile_checker=checker_dir)
    assert env["LEAF_BRANCH_COMPILE_BIN"] == str(binary)
    assert env["LEAF_BRANCH_COMPILE_REFS"] == str(checker_dir / "refs")

    caller = {"LEAF_BRANCH_COMPILE_BIN": "/opt/check", "LEAF_BRANCH_COMPILE_REFS": "/opt/refs"}
    env = start_local.build_env(caller, layout, database_url=None, identity=None,
                                compile_checker=checker_dir)
    assert env["LEAF_BRANCH_COMPILE_BIN"] == "/opt/check"
    assert env["LEAF_BRANCH_COMPILE_REFS"] == "/opt/refs"
    assert "dotnet publish harness/branch-compile/ToolCheckPortable.csproj" in \
        start_local.compile_checker_hint()


_TENANT = "46b72876-c6c2-4a57-be14-1466cebea4c1"
_V1_KEYS = {"schema", "issued_at", "key_id", "alg", "entries", "signature"}


def _verified(pem, raw):
    document = json.loads(raw)
    signature = bytes.fromhex(document.pop("signature"))
    public_key = serialization.load_pem_private_key(pem.read_bytes(), password=None).public_key()
    public_key.verify(signature, online_signer.canonical_json(document), ec.ECDSA(hashes.SHA256()))
    return document


def test_served_tenant_revocations_never_block_and_never_lift_a_revocation(tmp_path):
    from datetime import datetime, timezone
    from branch_tools import tenant_catalog, tenant_publish

    pem = tmp_path / "signer.pem"
    online_signer.generate_local_signer(pem, tmp_path / "keyring.json")
    signer = online_signer.LocalKeySigner(online_signer._load_local_key(pem))
    root, now = tmp_path / "tenant-tools", datetime(2026, 12, 16, 22, 0, tzinfo=timezone.utc)

    # No stored list: a fresh signed empty list, unscoped (shipped Branch verifies exactly six fields) or scoped.
    legacy = json.loads(tenant_publish.served_revocations(root, _TENANT, signer, now, scoped=False))
    assert set(legacy) == _V1_KEYS and legacy["entries"] == [] and legacy["issued_at"] == "2026-12-16T22:00:00Z"
    _verified(pem, tenant_publish.served_revocations(root, _TENANT, signer, now, scoped=False))
    scoped = _verified(pem, tenant_publish.served_revocations(root, _TENANT, signer, now, scoped=True))
    assert scoped["audience_tenant"] == _TENANT
    assert tenant_publish.served_revocations(root, _TENANT, None, now, scoped=False) is None
    assert not (root / _TENANT / "revocations.json").exists()  # minting on read never persists

    # A stored revocation survives both shapes with its own issued_at.
    entry = {"name": "circle-maker", "version": "2.0.0", "package_digest": "c" * 64,
             "reason": "bad", "revoked_at": "2026-12-15T00:00:00Z"}
    tenant_publish.refresh_revocations(root, _TENANT, signer, datetime(2026, 12, 15, tzinfo=timezone.utc),
                                       entries=[entry])
    for scope in (False, True):
        served = _verified(pem, tenant_publish.served_revocations(root, _TENANT, signer, now, scoped=scope))
        assert served["entries"] == [entry] and served["issued_at"] == "2026-12-15T00:00:00Z"
        assert ("audience_tenant" in served) == scope

    # A stored list that cannot be read is never replaced by an empty one.
    (root / _TENANT / "revocations.json").write_bytes(b"{not json")
    with pytest.raises(tenant_publish.TenantPublishError):
        tenant_publish.served_revocations(root, _TENANT, signer, now, scoped=False)
    assert tenant_catalog.revocations_bytes(root, _TENANT) is None
