"""
Binary acceptance for the M2 write loop (APS_LIVE=0, no operator, no APS).

Boots the real broker + app subprocesses (same harness style as
tests/test_backbone.py) against an ISOLATED filesystem store (LEAF_STORE_DIR in
tmp) and drives the write loop end to end over HTTP:

  * a registered drawing.write tool run creates v2 with parent v1, and its §3
    envelope carries result.new_version = {drawing_id, version, parent};
  * GET /api/drawings/{id}/intake serves head, then pinned versions;
  * POST .../undo -> head=v1 (redo available); POST .../redo -> head=v2;
  * read tools (count-by-layer) are unaffected.

Each test uses its OWN X-Tenant-Id so its bootstrapped `demo` drawing is
isolated — the tests are order-independent.

Run:  cd server && python -m pytest tests/test_write_loop.py -q
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import jsonschema
import pytest
import requests

from _test_readiness import wait_ready
from _test_run_confirmation import confirmed_requests_payload

SERVER_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = SERVER_DIR.parent
ENGINE_SCHEMA = json.loads((PROJECT_ROOT / "engine" / "envelope_schema.json").read_text(encoding="utf-8"))
CORE_KEYS = ("ok", "tool", "version", "result", "overlay", "timing_ms", "cost", "error")

WRITE_TOOL = "delete-marked-panel"


# --------------------------------------------------------------------------- #
# process harness
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(os.name == "nt", reason="POSIX reusable-port semantics")
def test_launcher_keeps_fixed_port_after_connection_closes():
    """A listener is busy; its closed TIME_WAIT connections are reusable."""
    import errno
    import importlib.util

    path = PROJECT_ROOT / "scripts" / "start-leaf.py"
    spec = importlib.util.spec_from_file_location("start_leaf_port_test", path)
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    with socket.socket() as listener, socket.socket() as client:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        listener.listen()
        assert not launcher.is_port_free(port, exclusive=True)
        with pytest.raises(SystemExit, match="busy"):
            launcher.pick_port("app", port, set(), strict=True)
        client.settimeout(5)
        listener.settimeout(5)
        client.connect(("127.0.0.1", port))
        connection, _ = listener.accept()
        connection.close()  # Server closes first, leaving server-side TIME_WAIT.
        assert client.recv(1) == b""
    with socket.socket() as plain_probe:
        with pytest.raises(OSError) as busy:
            plain_probe.bind(("127.0.0.1", port))
        assert busy.value.errno == errno.EADDRINUSE
    assert launcher.pick_port("app", port, set(), strict=True) == port


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_uvicorn(module_app: str, port: int, env_overrides: dict, log_path: Path) -> subprocess.Popen:
    env = dict(os.environ)
    env.update({k: str(v) for k, v in env_overrides.items()})
    log = open(log_path, "ab")
    return subprocess.Popen(
        [sys.executable, "-m", "uvicorn", module_app, "--port", str(port), "--host", "127.0.0.1"],
        cwd=str(SERVER_DIR), env=env, stdout=log, stderr=log,
    )


def stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("writeloop")
    store_dir = tmp / "drawings"           # shared by broker (writes) + app (reads)
    broker_port, app_port = free_port(), free_port()
    broker = start_uvicorn("broker:app", broker_port,
                           {"BROKER_LEDGER": tmp / "ledger.jsonl",
                            "BROKER_TENANTS": tmp / "tenants.json",
                            "APS_LIVE": "0",
                            "LEAF_STORE_DIR": store_dir},
                           tmp / "broker.log")
    app = start_uvicorn("app:app", app_port,
                        {"APS_LIVE": "0", "APS_CRED": "/nonexistent",
                         "BROKER_URL": f"http://127.0.0.1:{broker_port}",
                         "JOBS_DB": tmp / "jobs.db",
                         "LEAF_STORE_DIR": store_dir},
                        tmp / "app.log")
    try:
        wait_ready(f"http://127.0.0.1:{broker_port}/broker/health", broker,
                   log_path=tmp / "broker.log")
        wait_ready(f"http://127.0.0.1:{app_port}/api/health", app,
                   log_path=tmp / "app.log")
        yield {"app": f"http://127.0.0.1:{app_port}", "broker": f"http://127.0.0.1:{broker_port}"}
    finally:
        stop(app)
        stop(broker)


def _h(tenant: str) -> dict:
    return {"X-Tenant-Id": tenant}


def run_wait(stack, tool, params=None, tenant="wl"):
    headers = _h(tenant)
    r = requests.post(f"{stack['app']}/api/run?wait=1",
                      json=confirmed_requests_payload(
                          stack["app"], tool, params, "rooftop_demo",
                          headers=headers),
                      headers=headers, timeout=120)
    return r


def get_intake(stack, drawing_id, version, tenant):
    return requests.get(f"{stack['app']}/api/drawings/{drawing_id}/intake",
                        params={"version": version}, headers=_h(tenant), timeout=30)


def core_validates(env: dict) -> None:
    core = {k: env[k] for k in CORE_KEYS if k in env}
    jsonschema.validate(core, ENGINE_SCHEMA)


# --------------------------------------------------------------------------- #
# 1. write run creates v2 with parent v1; envelope carries result.new_version
# --------------------------------------------------------------------------- #
def test_write_creates_v2_with_parent_v1_and_new_version(stack):
    t = "wl-write"
    r = run_wait(stack, WRITE_TOOL, {"drawing_id": "demo"}, tenant=t)
    assert r.status_code == 200, r.text
    env = r.json()
    assert env["ok"] is True and env["error"] is None
    core_validates(env)  # still a valid §3 envelope
    nv = env["result"]["new_version"]
    assert nv == {"drawing_id": "demo", "version": 2, "parent": 1}, nv
    # the write actually declared a delete + a marker add
    assert env["result"]["deleted_handle"]
    assert env["result"]["added_marker_handle"]
    assert env["result"]["mutations"]["removed"] == [env["result"]["deleted_handle"]]


# --------------------------------------------------------------------------- #
# 2. intake endpoint serves head, then pinned versions
# --------------------------------------------------------------------------- #
def test_intake_serves_head_then_pinned_versions(stack):
    t = "wl-intake"
    assert run_wait(stack, WRITE_TOOL, {"drawing_id": "demo"}, tenant=t).status_code == 200

    head = get_intake(stack, "demo", "head", t).json()
    assert head["version"] == 2 and head["head"] == 2 and head["latest"] == 2
    assert head["error"] is None and head["degraded_mode"] is False   # §10 envelope
    assert "polylines" in head["intake"]
    assert "LEAF_WRITE_PROBE" in head["intake"]["layers"]             # the mock add

    v1 = get_intake(stack, "demo", "1", t).json()
    assert v1["version"] == 1 and v1["head"] == 2 and v1["latest"] == 2
    assert "LEAF_WRITE_PROBE" not in v1["intake"]["layers"]           # v1 predates the add
    # v1 has one MORE original panel than head (head deleted one, added a marker)
    assert len(v1["intake"]["polylines"]) == len(head["intake"]["polylines"])

    # v1 is the cached rooftop demo intake -> 2345 polylines
    assert len(v1["intake"]["polylines"]) == 2345


# --------------------------------------------------------------------------- #
# 3. undo -> v1 (redo available); redo -> v2
# --------------------------------------------------------------------------- #
def test_undo_then_redo_round_trip(stack):
    t = "wl-undo"
    assert run_wait(stack, WRITE_TOOL, {"drawing_id": "demo"}, tenant=t).status_code == 200

    u = requests.post(f"{stack['app']}/api/drawings/demo/undo", headers=_h(t), timeout=30).json()
    assert u["version"] == 1 and u["head"] == 1 and u["latest"] == 2   # redo still possible (latest=2)
    assert "LEAF_WRITE_PROBE" not in u["intake"]["layers"]

    # head now serves v1
    assert get_intake(stack, "demo", "head", t).json()["version"] == 1

    red = requests.post(f"{stack['app']}/api/drawings/demo/redo", headers=_h(t), timeout=30).json()
    assert red["version"] == 2 and red["head"] == 2 and red["latest"] == 2
    assert "LEAF_WRITE_PROBE" in red["intake"]["layers"]
    assert get_intake(stack, "demo", "head", t).json()["version"] == 2


def test_undo_at_root_is_a_clean_error(stack):
    t = "wl-root"
    # bootstrap demo (v1) via an intake read, then undo at the root
    assert get_intake(stack, "demo", "head", t).json()["version"] == 1
    r = requests.post(f"{stack['app']}/api/drawings/demo/undo", headers=_h(t), timeout=30)
    assert r.status_code == 400
    assert r.json()["error"]["error_code"] == "BAD_PARAMS"


def test_redo_without_undo_is_a_clean_error(stack):
    t = "wl-noredo"
    assert run_wait(stack, WRITE_TOOL, {"drawing_id": "demo"}, tenant=t).status_code == 200
    # head == latest == 2 -> nothing to redo
    r = requests.post(f"{stack['app']}/api/drawings/demo/redo", headers=_h(t), timeout=30)
    assert r.status_code == 400
    assert r.json()["error"]["error_code"] == "BAD_PARAMS"


# --------------------------------------------------------------------------- #
# 4. two writes chain v1 -> v2 -> v3; undo walks back one at a time
# --------------------------------------------------------------------------- #
def test_two_writes_chain_and_stepwise_undo(stack):
    t = "wl-chain"
    a = run_wait(stack, WRITE_TOOL, {"drawing_id": "demo"}, tenant=t).json()
    assert a["result"]["new_version"] == {"drawing_id": "demo", "version": 2, "parent": 1}
    b = run_wait(stack, WRITE_TOOL, {"drawing_id": "demo"}, tenant=t).json()
    assert b["result"]["new_version"] == {"drawing_id": "demo", "version": 3, "parent": 2}

    u1 = requests.post(f"{stack['app']}/api/drawings/demo/undo", headers=_h(t), timeout=30).json()
    assert u1["head"] == 2 and u1["latest"] == 3
    u2 = requests.post(f"{stack['app']}/api/drawings/demo/undo", headers=_h(t), timeout=30).json()
    assert u2["head"] == 1 and u2["latest"] == 3
    r1 = requests.post(f"{stack['app']}/api/drawings/demo/redo", headers=_h(t), timeout=30).json()
    assert r1["head"] == 2 and r1["latest"] == 3


# --------------------------------------------------------------------------- #
# 5. read tools unaffected: count-by-layer still returns the golden counts and
#    NEVER creates a version; the write tool is registered in /api/tools.
# --------------------------------------------------------------------------- #
def test_read_tools_unaffected(stack):
    t = "wl-read"
    e = run_wait(stack, "count-by-layer", {}, tenant=t).json()
    assert e["ok"] is True
    assert e["result"]["counts"]["Panels"] == 2345
    assert "new_version" not in e["result"]                # read tool never versions
    core_validates(e)

    # a read tool did NOT bootstrap/mutate a 'demo' drawing for this tenant
    r = get_intake(stack, "demo", "head", t)               # bootstraps on demand -> v1 only
    assert r.json()["latest"] == 1

    names = {x["name"] for x in requests.get(f"{stack['app']}/api/tools", timeout=10).json()["tools"]}
    assert WRITE_TOOL in names
    assert {"count-by-layer", "measure-panel-area", "highlight-panels-near-edge"} <= names


# --------------------------------------------------------------------------- #
# 6. unknown drawing -> clean 404 (no crash, structured envelope)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("drawing_id", ["UPPERCASE", "no-such-drawing"])
def test_unknown_drawing_intake_404(stack, drawing_id):
    t = "wl-unknown"
    r = get_intake(stack, drawing_id, "head", t)
    assert r.status_code == 404
    assert r.json()["error"]["error_code"] == "BAD_PARAMS"


# --------------------------------------------------------------------------- #
# 7. single-writer AUTHORIZATION: a write is refused unless the CALLER holds the
#    checkout.
#
# The lock used to prove only that A checkout was live, never that the caller
# owned it: reserve read the holder out of the manifest row and finalize
# required that same value back, so the fenced write confirmed "the checkout did
# not change", which is true for a bystander too. Session B could therefore
# publish a version under session A's lease. DELETE .../checkout has always
# answered 403 for a non-holder; the write path is now the same answer.
#
# These run over the SAME HTTP chain a browser uses (route -> jobs -> broker ->
# write_loop -> store), so they pin the identity actually travelling end to end,
# not just the store predicate in isolation.
# --------------------------------------------------------------------------- #
def take_checkout(stack, drawing_id, holder, tenant, ttl_s=600):
    return requests.post(f"{stack['app']}/api/drawings/{drawing_id}/checkout",
                         json={"holder": holder, "ttl_s": ttl_s},
                         headers=_h(tenant), timeout=30)


def capability_of(response):
    """The opaque capability from a successful acquire — the ONLY proof of
    ownership a caller ever gets, and the only thing the write path accepts."""
    return response.json()["checkout_capability"]


def run_wait_as(stack, tool, params, tenant, holder=None, fence=None,
                capability=None):
    """A run submitted BY a session.

    `capability` is what actually authorizes it. `holder`/`fence` are still
    accepted here and still sent in the BODY on purpose: they are what a client
    written against the old contract sends, and every test that passes them is
    pinning that they now authorize NOTHING (the server drops unknown body
    fields, so such a run is unnamed and refused against any active lock).
    """
    headers = _h(tenant)
    payload = confirmed_requests_payload(stack["app"], tool, params, "rooftop_demo",
                                         headers=headers)
    if holder is not None:
        payload["holder"] = holder
    if fence is not None:
        payload["fence"] = fence
    if capability is not None:
        headers = {**headers, "X-Checkout-Capability": capability}
    return requests.post(f"{stack['app']}/api/run?wait=1", json=payload,
                         headers=headers, timeout=120)


def head_version(stack, drawing_id, tenant):
    return get_intake(stack, drawing_id, "head", tenant).json()["head"]


def test_write_refused_while_another_session_holds_the_checkout(stack):
    """THE regression: B writes while A holds. Must be 403, and must not publish."""
    t = "wl-authz-other"
    assert head_version(stack, "demo", t) == 1              # bootstrap v1
    assert take_checkout(stack, "demo", "sess-a", t).status_code == 200

    r = run_wait_as(stack, WRITE_TOOL, {"drawing_id": "demo"}, t, holder="sess-b")
    assert r.status_code == 403, r.text
    body = r.json()
    assert body["ok"] is False
    assert body["error"]["error_code"] == "FORBIDDEN"
    assert body["error"]["retryable"] is False              # retrying changes nothing
    assert "sess-a" in body["error"]["message"]             # names the real holder

    # and NOTHING was written: head is still v1, no orphan v2 in the chain.
    assert head_version(stack, "demo", t) == 1
    versions = requests.get(f"{stack['app']}/api/drawings/demo/versions",
                            headers=_h(t), timeout=30).json()
    assert versions["head"] == 1 and versions["latest"] == 1
    assert [v["v"] for v in versions["versions"]] == [1]


def test_write_allowed_for_the_session_that_holds_the_checkout(stack):
    """The other half: holding the lock must still let YOU write (no lockout).

    What proves it is the CAPABILITY the acquire issued, not the holder label."""
    t = "wl-authz-self"
    assert head_version(stack, "demo", t) == 1
    took = take_checkout(stack, "demo", "sess-a", t)
    assert took.status_code == 200

    r = run_wait_as(stack, WRITE_TOOL, {"drawing_id": "demo"}, t,
                    capability=capability_of(took))
    assert r.status_code == 200, r.text
    assert r.json()["result"]["new_version"] == {"drawing_id": "demo", "version": 2, "parent": 1}
    assert head_version(stack, "demo", t) == 2


# --------------------------------------------------------------------------- #
# 7b. The capability is what closes the SAME-TENANT replay. Everything session B
#     can READ about session A's lock must be useless to it.
# --------------------------------------------------------------------------- #
def test_replaying_the_published_holder_does_not_authorize_a_write(stack):
    """THE reported hole. GET /versions publishes the holder so the UI can render
    a "locked by X" chip. Session B, authenticated on the same tenant, reads it
    and sends it back as its own identity. That used to be the whole ownership
    test; it must now buy nothing."""
    t = "wl-cap-replay"
    assert head_version(stack, "demo", t) == 1
    assert take_checkout(stack, "demo", "sess-a", t).status_code == 200

    # B reads the lock exactly as any tenant member may.
    published = requests.get(f"{stack['app']}/api/drawings/demo/versions",
                             headers=_h(t), timeout=30).json()["checkout"]
    assert published["holder"] == "sess-a", published
    # ...and the generation is no longer published at all, so there is nothing
    # else on this read to replay either.
    assert "fence" not in published, published

    r = run_wait_as(stack, WRITE_TOOL, {"drawing_id": "demo"}, t,
                    holder=published["holder"], fence=1)
    assert r.status_code == 403, r.text
    assert r.json()["error"]["error_code"] == "FORBIDDEN"
    assert head_version(stack, "demo", t) == 1


def test_a_forged_capability_does_not_authorize_a_write(stack):
    """Unforgeable, not merely unguessable-in-shape: a syntactically plausible
    token that was not minted by this server is refused."""
    t = "wl-cap-forged"
    assert head_version(stack, "demo", t) == 1
    assert take_checkout(stack, "demo", "sess-a", t).status_code == 200

    r = run_wait_as(stack, WRITE_TOOL, {"drawing_id": "demo"}, t,
                    capability="lco1." + "a" * 64)
    assert r.status_code == 403, r.text
    assert r.json()["error"]["error_code"] == "FORBIDDEN"
    assert head_version(stack, "demo", t) == 1


def test_a_capability_for_another_drawing_does_not_authorize_this_one(stack):
    """Bound to the drawing. Holding a lock on one drawing must not be a licence
    to publish to a different one.

    Both locks are taken by the SAME holder id, and each drawing has its own
    manifest, so both leases are generation 1. Tenant, subject, holder and
    generation therefore all match — the drawing is the ONLY component that
    differs, which is what makes this a test of the drawing binding rather than
    of the holder comparison behind it."""
    t = "wl-cap-other-drawing"
    on_demo = take_checkout(stack, "demo", "sess-a", t)
    assert on_demo.status_code == 200
    # A distinct allowed literal ID in the same tenant, same holder.
    assert requests.get(f"{stack['app']}/api/drawings/rooftop_demo/versions",
                        headers=_h(t), timeout=30).status_code == 200
    on_rooftop = take_checkout(stack, "rooftop_demo", "sess-a", t)
    assert on_rooftop.status_code == 200
    assert capability_of(on_rooftop) != capability_of(on_demo)

    r = run_wait_as(stack, WRITE_TOOL, {"drawing_id": "rooftop_demo"}, t,
                    capability=capability_of(on_demo))
    assert r.status_code == 403, r.text
    assert r.json()["error"]["error_code"] == "FORBIDDEN"

    # The drawing's own capability still authorizes publication.
    r = run_wait_as(stack, WRITE_TOOL, {"drawing_id": "rooftop_demo"}, t,
                    capability=capability_of(on_rooftop))
    assert r.status_code == 200, r.text
    assert r.json()["result"]["new_version"]["drawing_id"] == "rooftop_demo"


def test_a_capability_from_a_superseded_lease_is_refused(stack):
    """Fencing. Re-acquiring mints a NEW generation, and everything issued for the
    previous one stops verifying — including the previous holder's own token."""
    t = "wl-cap-superseded"
    assert head_version(stack, "demo", t) == 1
    first = take_checkout(stack, "demo", "sess-a", t)
    assert first.status_code == 200
    old = capability_of(first)

    # the SAME session refreshes its lease, proving ownership with the current token
    refreshed = requests.post(f"{stack['app']}/api/drawings/demo/checkout",
                              json={"holder": "sess-a", "ttl_s": 600},
                              headers={**_h(t), "X-Checkout-Capability": old},
                              timeout=30)
    assert refreshed.status_code == 200, refreshed.text
    assert capability_of(refreshed) != old

    r = run_wait_as(stack, WRITE_TOOL, {"drawing_id": "demo"}, t, capability=old)
    assert r.status_code == 403, r.text
    assert head_version(stack, "demo", t) == 1

    r = run_wait_as(stack, WRITE_TOOL, {"drawing_id": "demo"}, t,
                    capability=capability_of(refreshed))
    assert r.status_code == 200, r.text
    assert head_version(stack, "demo", t) == 2


def test_refreshing_someone_elses_lease_by_naming_them_is_a_conflict(stack):
    """The acquire-side half of the replay. `acquire_checkout` used to treat a
    matching holder as a refresh, so B could read A's holder, "refresh" A's lock
    as A, and be handed a capability of its own. Now a live lease can only be
    refreshed by presenting its current capability."""
    t = "wl-cap-refresh-steal"
    assert take_checkout(stack, "demo", "sess-a", t).status_code == 200

    stolen = requests.post(f"{stack['app']}/api/drawings/demo/checkout",
                           json={"holder": "sess-a", "ttl_s": 600},
                           headers=_h(t), timeout=30)
    assert stolen.status_code == 409, stolen.text
    assert stolen.json()["acquired"] is False
    assert stolen.json()["locked_by"] == "sess-a"
    assert "checkout_capability" not in stolen.json()

    forged = requests.post(f"{stack['app']}/api/drawings/demo/checkout",
                           json={"holder": "sess-a", "ttl_s": 600},
                           headers={**_h(t), "X-Checkout-Capability": "lco1." + "b" * 64},
                           timeout=30)
    assert forged.status_code == 409, forged.text


def test_write_with_no_holder_is_refused_under_a_session_lock(stack):
    """Fail CLOSED for a caller that names nobody — a stale tab, a direct API
    call, or any client that ignores the lock. The server defaults an absent
    holder to the tenant id (exactly as the checkout routes do), which never
    matches a `sess-` holder, so omitting the field cannot be used to opt out of
    the check."""
    t = "wl-authz-anon"
    assert head_version(stack, "demo", t) == 1
    assert take_checkout(stack, "demo", "sess-a", t).status_code == 200

    r = run_wait_as(stack, WRITE_TOOL, {"drawing_id": "demo"}, t, holder=None)
    assert r.status_code == 403, r.text
    assert r.json()["error"]["error_code"] == "FORBIDDEN"
    assert head_version(stack, "demo", t) == 1


def test_write_with_no_holder_is_refused_under_a_TENANT_default_lock(stack):
    """sol-critic BLOCKER, PR #141 — the bypass the `sess-` case above missed.

    POST .../checkout with an EMPTY BODY defaults its holder to the tenant id
    (routers/drawings.py). The run route used to default an absent holder to the
    tenant id too, so both sides landed on the same string and the unnamed writer
    matched the lock exactly. Before the fix this published v2 under the other
    session's lease; the run route now sends the reserved anonymous id, which no
    lock can ever hold."""
    t = "wl-authz-tenant-lock"
    assert head_version(stack, "demo", t) == 1
    # empty body -> the lock's holder IS the tenant id
    r = requests.post(f"{stack['app']}/api/drawings/demo/checkout",
                      json={}, headers=_h(t), timeout=30)
    assert r.status_code == 200, r.text
    assert r.json()["holder"] == t

    r = run_wait_as(stack, WRITE_TOOL, {"drawing_id": "demo"}, t, holder=None)
    assert r.status_code == 403, r.text
    assert r.json()["error"]["error_code"] == "FORBIDDEN"
    assert head_version(stack, "demo", t) == 1


def test_reserved_anonymous_holder_cannot_be_claimed_as_a_checkout(stack):
    """Closing the other half: if a caller could TAKE the lock as the reserved
    id, every unnamed write would match it and the default would fail open
    again. The route must refuse it rather than store it."""
    t = "wl-authz-reserved"
    assert head_version(stack, "demo", t) == 1
    r = requests.post(f"{stack['app']}/api/drawings/demo/checkout",
                      json={"holder": "anonymous:unnamed-writer"},
                      headers=_h(t), timeout=30)
    # 400, not 500: refusing a reserved id is a statement about the INPUT. The
    # store raises ValueError and the route has to map it, or the refusal
    # reaches the caller as a server fault that names no remedy.
    assert r.status_code == 400, r.text
    assert r.json()["error"]["error_code"] == "BAD_PARAMS"
    assert "reserved" in r.json()["error"]["message"]
    # and no lock was recorded, so an unnamed write is still free to proceed
    versions = requests.get(f"{stack['app']}/api/drawings/demo/versions",
                            headers=_h(t), timeout=30).json()
    assert versions["checkout"] is None


def test_write_with_no_checkout_held_is_unchanged(stack):
    """Guardrail on the product flow: the UI does NOT require taking a lock
    before running a write tool (lockState suppresses writes only when someone
    ELSE holds one). An unlocked drawing must keep publishing exactly as before,
    so this check adds authorization without adding a checkout requirement."""
    t = "wl-authz-free"
    assert head_version(stack, "demo", t) == 1
    r = run_wait_as(stack, WRITE_TOOL, {"drawing_id": "demo"}, t, holder="sess-nobody")
    assert r.status_code == 200, r.text
    assert r.json()["result"]["new_version"]["version"] == 2


def test_write_allowed_after_the_other_sessions_lease_expires(stack):
    """An EXPIRED lock is free — the store's rule everywhere else (acquire_checkout
    re-grants it to anyone). Authorization must honour that, or a forgotten lock
    would wedge the drawing until MAX_CHECKOUT_TTL_S."""
    t = "wl-authz-expired"
    assert head_version(stack, "demo", t) == 1
    # shortest lease the route accepts, then let it lapse
    assert take_checkout(stack, "demo", "sess-a", t, ttl_s=1).status_code == 200
    time.sleep(1.5)

    r = run_wait_as(stack, WRITE_TOOL, {"drawing_id": "demo"}, t, holder="sess-b")
    assert r.status_code == 200, r.text
    assert r.json()["result"]["new_version"]["version"] == 2


def test_cross_tenant_checkout_does_not_block_a_write(stack):
    """Locks are per (tenant, drawing). Another TENANT's lock on the same drawing
    id is a different manifest entirely and must not leak into this tenant's
    authorization decision."""
    other = "wl-authz-x-other"
    mine = "wl-authz-x-mine"
    assert head_version(stack, "demo", other) == 1
    assert head_version(stack, "demo", mine) == 1
    assert take_checkout(stack, "demo", "sess-a", other).status_code == 200

    r = run_wait_as(stack, WRITE_TOOL, {"drawing_id": "demo"}, mine, holder="sess-b")
    assert r.status_code == 200, r.text
    assert r.json()["result"]["new_version"]["version"] == 2


# --------------------------------------------------------------------------- #
# persist fallback: INTERNAL carries a support error id, logged with the same id
# --------------------------------------------------------------------------- #
def test_persist_failure_shows_and_logs_a_support_error_id(monkeypatch, caplog):
    """INTERNAL guidance tells the user to quote the displayed error id, so the
    blanket persist fallback must show one and log the same id (in process)."""
    import logging
    import re

    da_dir = str(PROJECT_ROOT / "da")
    if da_dir not in sys.path:
        sys.path.append(da_dir)

    import store  # noqa: E402  (needs the da/ path appended above)
    import write_loop
    from envelopes import DEFAULT_HTTP_STATUS, ErrorCode

    backend = store.InMemoryBackend()
    tenant, drawing = "wl-persist-err", "drawing-err"
    payload = json.dumps({"layers": [], "polylines": []}).encode()
    backend.put(store.drawing_version_key(tenant, drawing, 1), payload)
    backend.put(store.manifest_key(tenant, drawing), json.dumps({
        "schema": 1, "tenant_id": tenant, "drawing_id": drawing,
        "head": 1, "latest": 1,
        "versions": [{"v": 1, "parent": None, "created": "now",
                      "bytes": len(payload), "sha256": "source",
                      "workitem_id": None, "tool": None, "note": None}],
        "checkout": None,
    }).encode())

    def boom(*_args, **_kwargs):
        raise ValueError("added entity at index 0 has unknown fields")

    monkeypatch.setattr(write_loop, "apply_mutations", boom)

    def run():
        return write_loop.run_write_mock(
            {"name": "writer", "version": "1.0.0"}, {"drawing_id": drawing}, tenant,
            backend=backend, t0=0.0,
            run_tool_dynamic_fn=lambda *_a, **_k: {
                "ok": True, "result": {"mutations": {"added": [{}], "removed": []}}})

    prefix = "write persist failed: ValueError: added entity at index 0 has unknown fields (error_id: "
    ids = []
    with caplog.at_level(logging.ERROR, logger="write_loop"):
        for _ in range(2):
            env, status = run()
            assert status == DEFAULT_HTTP_STATUS[ErrorCode.INTERNAL]
            err = env["error"]
            assert err["error_code"] == ErrorCode.INTERNAL
            assert err["retryable"] is False
            assert env["tool"] == "writer" and env["version"] == "1.0.0"
            assert err["message"].startswith(prefix), err["message"]
            m = re.search(r"\(error_id: ([0-9a-f]{16})\)$", err["message"])
            assert m, err["message"]
            ids.append(m.group(1))
    assert ids[0] != ids[1]
    logged = [rec.getMessage() for rec in caplog.records if rec.name == "write_loop"]
    for error_id in ids:
        assert any(error_id in line for line in logged), logged
    assert store.load_manifest(backend, tenant, drawing)["latest"] == 1
