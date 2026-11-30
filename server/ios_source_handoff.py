"""Dark-by-default producer for Studio revisions in the iOS import lane.

Only closed state and reason codes leave this module. AWS locations and error
bodies stay server-side, and publication never waits for this work.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import project_repository_source as source

REASONS = frozenset({
    "receipt_digest_mismatch", "path_binding_mismatch", "tree_digest_mismatch",
    "bundle_identity_mismatch", "bundle_unavailable", "catalog_conflict", "transient",
})
TRANSIENT_REASONS = frozenset({"bundle_unavailable", "transient"})


def configured():
    return bool(os.environ.get("LEAF_IOS_STUDIO_IMPORT_BUCKET", "").strip()
                and os.environ.get("LEAF_IOS_STUDIO_IMPORT_QUEUE_URL", "").strip())


def _store():
    from routers.ios_ship import _store as load
    return load()


def _now():
    return datetime.now(timezone.utc)


def _time(value):
    return value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))


def _scope(org_id, project_id):
    for value in (org_id, project_id):
        if str(uuid.UUID(str(value))) != str(value):
            raise ValueError("invalid scope")
    return str(org_id), str(project_id)


def public_import(row):
    return {key: row.get(key) for key in ("source_revision", "state", "reason")}


def receipt_bytes(tenant_id, org_id, project_id, published_row, bundle_sha256,
                  source_tree_sha256, fields):
    value = {
        "schema": "leaf.ios-ship-producer-receipt.v2",
        "source_sha": published_row["source_commit"],
        "source_tree_sha256": source_tree_sha256,
        "repository": f"leaf-studio://{org_id}/{project_id}",
        "tenant_id": tenant_id, "org_id": org_id, "project_id": project_id,
        "studio_source_request_id": str(published_row["source_request_id"]),
        "studio_version": published_row["version"],
        "studio_receipt_digest": published_row["receipt_digest"],
        "bundle_sha256": bundle_sha256,
        "bundle_identifier": fields["bundle_identifier"],
        "marketing_version": fields["marketing_version"], "build_number": fields["build_number"],
    }
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


class _Refused(Exception):
    def __init__(self, reason):
        self.reason = reason


def bundle_metadata(bundle, revision):
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("invalid revision")
    # TemporaryDirectory creates the directory privately and removes it even
    # after a timeout or a malformed bundle. No checkout or hooks execute.
    with tempfile.TemporaryDirectory(prefix="leaf-ios-source-") as directory:
        root = Path(directory)
        bundle_path = root / "source.bundle"
        bundle_path.write_bytes(bundle)
        repo = root / "repo.git"
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_NO_REPLACE_OBJECTS="1", GIT_TERMINAL_PROMPT="0")

        def git(*args):
            return subprocess.run(["git", *args], cwd=directory, env=env, shell=False,
                                  check=True, timeout=30, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL).stdout

        git("init", "--bare", str(repo))
        git("--git-dir", str(repo), "fetch", "--no-tags", str(bundle_path), revision)
        tree = git("--git-dir", str(repo), "ls-tree", "-r", "--full-tree", "-z", revision)
        try:
            project = git("--git-dir", str(repo), "show", f"{revision}:project.yml").decode("utf-8")
        except (subprocess.CalledProcessError, UnicodeDecodeError):
            raise _Refused("bundle_identity_mismatch") from None
        fields = {}
        for name, target in (("PRODUCT_BUNDLE_IDENTIFIER", "bundle_identifier"),
                             ("MARKETING_VERSION", "marketing_version"),
                             ("CURRENT_PROJECT_VERSION", "build_number")):
            matches = re.findall(r'^\s+' + name + r':\s*"?([A-Za-z0-9._-]{1,128})"?\s*$',
                                 project, re.MULTILINE)
            if len(matches) != 1:
                raise _Refused("bundle_identity_mismatch")
            fields[target] = matches[0]
        return hashlib.sha256(tree).hexdigest(), fields


def _client(service):
    import boto3
    from botocore.config import Config
    return boto3.client(service, config=Config(connect_timeout=5, read_timeout=15,
                                              retries={"max_attempts": 0}))


def _put_create_only(client, bucket, key, body):
    checksum = base64.b64encode(hashlib.sha256(body).digest()).decode("ascii")
    try:
        client.put_object(Bucket=bucket, Key=key, Body=body, IfNoneMatch="*",
                          ChecksumAlgorithm="SHA256", ChecksumSHA256=checksum)
    except Exception as exc:
        response = getattr(exc, "response", {})
        if (response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 412
                and response.get("Error", {}).get("Code") not in {"412", "PreconditionFailed"}):
            raise
        head = client.head_object(Bucket=bucket, Key=key, ChecksumMode="ENABLED")
        if head.get("ContentLength") != len(body) or head.get("ChecksumSHA256") != checksum:
            raise _Refused("catalog_conflict") from None


def _transition(store, org_id, project_id, row, **changes):
    return store.transition_source_handoff(
        org_id, project_id, row["source_revision"], expected_state=row["state"],
        expected_updated_at=row["updated_at"], **changes)


def _published(org_id, project_id, row):
    # Resume from the durable source authority, never a caller-supplied receipt
    # or a process-local cache. Studio's tenant and organization are identical.
    import browser_project_flow as flow
    authority = flow.repository((org_id, project_id))
    candidate = flow._read(authority, row["source_request_id"]) if authority else None
    if candidate is None:
        raise ValueError("source unavailable")
    published = flow.representation(candidate, authority, source_profile=flow.NATIVE_PROFILE)
    if (not candidate.get("idempotency_key", "").startswith("native-source:")
            or published["state"] != "published"
            or published["source_commit"] != row["source_revision"]):
        raise ValueError("source unavailable")
    return published


def start(tenant, org_id, project_id, published_row):
    if not configured():
        return None
    try:
        org_id, project_id = _scope(org_id, project_id)
        if (published_row.get("state") != "published"
                or published_row.get("project_id") != project_id):
            return None
        row = _store().create_source_handoff(org_id, project_id,
                                           published_row["source_request_id"],
                                           published_row["source_commit"])
        return advance(tenant, org_id, project_id, row["source_revision"])
    except Exception:
        return None


def advance(tenant, org_id, project_id, revision):
    if not configured():
        return None
    row = None
    code = "export_unavailable"
    try:
        org_id, project_id = _scope(org_id, project_id)
        store = _store()
        row = store.get_source_handoff(org_id, project_id, revision)
        if row is None or row["state"] not in {"exporting", "uploaded"}:
            return row
        if row.get("next_attempt_at") and _time(row["next_attempt_at"]) > _now():
            return row
        # A timestamp CAS also claims a short lease. Concurrent GETs and replayed
        # confirms cannot send the same row while this attempt is in flight.
        row = _transition(store, org_id, project_id, row,
                          next_attempt_at=_now() + timedelta(minutes=5))
        if row is None:
            return None
        if row["state"] == "exporting":
            published = _published(org_id, project_id, row)
            result = source.export_project_source_bundle(org_id, org_id, project_id,
                                                        revision, published["source_tree"])
            bundle = result["bundle"]
            if (not isinstance(bundle, bytes) or not 1 <= len(bundle) <= source.MAX_BUNDLE_BYTES
                    or result.get("source_commit") != revision
                    or result.get("source_tree") != published["source_tree"]
                    or result.get("bundle_sha256") != hashlib.sha256(bundle).hexdigest()):
                raise ValueError("invalid source bundle")
            tree_digest, fields = bundle_metadata(bundle, revision)
            if fields["bundle_identifier"] != "private.leaf.project.p" + project_id.replace("-", ""):
                raise _Refused("bundle_identity_mismatch")
            bundle_digest = hashlib.sha256(bundle).hexdigest()
            receipt = receipt_bytes(org_id, org_id, project_id, published, bundle_digest,
                                    tree_digest, fields)
            digest = "sha256:" + hashlib.sha256(receipt).hexdigest()
            prefix = f"sources/studio/{org_id}/{project_id}/{revision}/"
            code = "put_failed"
            client = _client("s3")
            bucket = os.environ["LEAF_IOS_STUDIO_IMPORT_BUCKET"].strip()
            _put_create_only(client, bucket, prefix + "source.bundle", bundle)
            _put_create_only(client, bucket, prefix + "producer-receipt.json", receipt)
            row = _transition(store, org_id, project_id, row, state="uploaded",
                              bundle_sha256=bundle_digest, receipt_digest=digest,
                              reason=None, last_error_code=None)
            if row is None:
                return None
        code = "send_failed"
        receipt_key = f"sources/studio/{org_id}/{project_id}/{revision}/producer-receipt.json"
        _client("sqs").send_message(
            QueueUrl=os.environ["LEAF_IOS_STUDIO_IMPORT_QUEUE_URL"].strip(),
            MessageBody=json.dumps({"receipt_key": receipt_key,
                                    "receipt_digest": row["receipt_digest"]},
                                   sort_keys=True, separators=(",", ":")))
        return _transition(store, org_id, project_id, row, state="importing",
                           next_attempt_at=None, reason=None, last_error_code=None)
    except Exception as exc:
        if row is None:
            return None
        try:
            attempts = row["attempts"] + 1
            changes = dict(attempts=attempts, last_error_code=code,
                           next_attempt_at=_now() + timedelta(seconds=min(30 * 2 ** min(attempts - 1, 5), 900)))
            if isinstance(exc, _Refused):
                changes.update(state="refused", reason=exc.reason, next_attempt_at=None)
                if exc.reason == "catalog_conflict":
                    changes["last_error_code"] = "object_conflict"
            elif attempts >= 8:
                changes.update(state="stalled", reason="transient", next_attempt_at=None)
            return _transition(store, org_id, project_id, row, **changes)
        except Exception:
            return None


def reconcile(org_id, project_id, provider_sync):
    if not configured():
        return
    try:
        store = _store()
        sources = {item["source_revision"] for item in provider_sync.get("sources", [])}
        refused = {item["source_revision"]: item["reason"] for item in provider_sync.get("refused", [])
                   if item.get("reason") in REASONS}
        for row in store.list_reconcilable_source_handoffs(org_id, project_id)[:5]:
            try:
                revision = row["source_revision"]
                if revision in sources:
                    _transition(store, org_id, project_id, row, state="imported", reason=None)
                elif revision in refused:
                    _transition(store, org_id, project_id, row, state="refused", reason=refused[revision])
                elif (row["state"] == "importing"
                      and _now() - _time(row["updated_at"]) >= timedelta(minutes=10)):
                    _transition(store, org_id, project_id, row, state="stalled", reason="transient")
            except Exception:
                continue
    except Exception:
        return


def advance_due(tenant, org_id, project_id):
    if not configured():
        return
    try:
        for row in _store().list_due_source_handoffs(org_id, project_id)[:5]:
            advance(tenant, org_id, project_id, row["source_revision"])
    except Exception:
        return


def imports(org_id, project_id):
    if not configured():
        return []
    try:
        return [public_import(row) for row in _store().list_source_handoffs(org_id, project_id)[:20]]
    except Exception:
        return []


def retry(org_id, project_id, revision):
    if not configured():
        return {"ok": False, "error_code": "import_unavailable"}
    try:
        store = _store()
        row = store.get_source_handoff(org_id, project_id, revision)
        if row is None:
            return {"ok": False, "error_code": "import_unavailable"}
        if (row["state"] not in {"stalled", "importing"}
                and not (row["state"] == "refused" and row["reason"] in TRANSIENT_REASONS)):
            return {"ok": False, "error_code": "retry_not_allowed"}
        row = _transition(store, org_id, project_id, row,
                          state="uploaded" if row.get("receipt_digest") and row.get("bundle_sha256") else "exporting",
                          attempts=0, reason=None, last_error_code=None, next_attempt_at=None)
        if row is None:
            return {"ok": False, "error_code": "retry_not_allowed"}
        advanced = advance(None, org_id, project_id, revision)
        return {"ok": True, "import": public_import(advanced or row)}
    except Exception:
        return {"ok": False, "error_code": "handoff_unavailable"}
