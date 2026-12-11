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
