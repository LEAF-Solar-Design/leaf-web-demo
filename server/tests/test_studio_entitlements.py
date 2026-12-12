"""Full Studio access runs through the real server identity and policy resolvers."""
from contextlib import contextmanager
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
import uuid

import pytest
from starlette.requests import Request

SERVER = Path(__file__).resolve().parents[1]
if str(SERVER) not in sys.path:
    sys.path.insert(0, str(SERVER))

import auth  # noqa: E402
import deps  # noqa: E402
import entitlements  # noqa: E402
import platform_link  # noqa: E402
import tenancy  # noqa: E402


@pytest.fixture
def workspace(monkeypatch):
    # Execute the production join over a small relational fixture. Only the
    # PostgreSQL placeholder syntax changes for SQLite.
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE orgs(org_id TEXT, tier TEXT, status TEXT, account_class TEXT);
        CREATE TABLE identity_bindings(platform_tenant_id TEXT, external_subject TEXT,
                                       external_authority TEXT, status TEXT);
        CREATE TABLE studio_accounts(org_id TEXT, plan TEXT, status TEXT, subscription_paid_count INTEGER);
    """)
    org = str(uuid.uuid4())
    subject = "auth0|studio-member"
    db.execute("INSERT INTO orgs VALUES (?, 'hosted_starter', 'active', 'customer')", (org,))
    db.execute("INSERT INTO identity_bindings VALUES (?, ?, 'auth0', 'active')", (org, subject))

    @contextmanager
    def cursor():
        cur = db.cursor()
        try:
            yield SimpleNamespace(execute=lambda sql, args: cur.execute(sql.replace("%s", "?"), args),
                                  fetchone=cur.fetchone)
        finally:
            cur.close()

    def binding(authority, actor):
        row = db.execute("SELECT * FROM identity_bindings WHERE external_authority=? "
                         "AND external_subject=? AND status='active'", (authority, actor)).fetchone()
        return SimpleNamespace(**row) if row else None

    def get_org(org_id):
        row = db.execute("SELECT * FROM orgs WHERE org_id=?", (org_id,)).fetchone()
        return SimpleNamespace(**row) if row else None

    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    monkeypatch.setenv("LEAF_ENTITLEMENTS_FILE", str(SERVER / "entitlements.json"))
    monkeypatch.setattr(platform_link, "platform_db", lambda: SimpleNamespace(cursor=cursor))
    monkeypatch.setattr(platform_link, "platform_store", lambda: SimpleNamespace(
        resolve_active_identity_binding=binding, get_org=get_org))
    monkeypatch.setattr(tenancy, "get_store", lambda: SimpleNamespace(resolve_workspace=lambda _: None))
    monkeypatch.setattr(auth, "verify_platform_token", lambda _: {
        "sub": subject, auth.claim_ns() + "tenant_id": org, auth.claim_ns() + "tier": "hosted_pro",
    })
    request = Request({"type": "http", "method": "GET", "path": "/api/entitlements",
                       "headers": [(b"authorization", b"Bearer fixture")]})
    try:
        yield db, deps.require_tenant(request, x_dispatch_secret=None, x_guest_session=None)
    finally:
        db.close()


@pytest.mark.parametrize("plan", ["studio_byok", "studio_usage"])
def test_paid_studio_policy_rechecks_workspace_and_preserves_identity(workspace, plan):
    from routers.tools import get_entitlements

    db, tenant = workspace
    assert tenant.authority_resolved and tenant.tier == "hosted_starter"
    # A paid account in a different workspace cannot unlock this one.
    db.execute("INSERT INTO studio_accounts VALUES (?, ?, 'active', 1)", (str(uuid.uuid4()), plan))
    assert entitlements.resolve_studio_tier(tenant) == tenant.tier
    db.execute("INSERT INTO studio_accounts VALUES (?, ?, 'active', 0)", (str(tenant), plan))
    assert entitlements.resolve_studio_tier(tenant) == tenant.tier
    db.execute("UPDATE studio_accounts SET subscription_paid_count=1")
    view = get_entitlements(tenant)
    assert view["tier"] == "hosted_pro"
    assert view["entitlements"]["solve"] and view["entitlements"]["deploy"]
    assert not view["entitlements"]["platform_customize"]
    assert entitlements.resolve_tier(tenant) == "hosted_starter"
    assert entitlements.resolve_tool_tier(tenant, "run_write") == tenant.tier
    assert entitlements.resolve_tool_tier(tenant, "solve") == "hosted_pro"
    dispatch = deps.TenantContext(str(tenant), tier=tenant.tier, backedge=True)
    assert entitlements.resolve_studio_tier(dispatch) == tenant.tier
    dispatch.subject = tenant.subject
    assert entitlements.resolve_studio_tier(dispatch) == "hosted_pro"
    db.execute("UPDATE studio_accounts SET status='past_due'")
    assert entitlements.resolve_studio_tier(tenant) == tenant.tier
    db.execute("UPDATE studio_accounts SET status='active'")
    db.execute("UPDATE identity_bindings SET status='revoked'")
    assert entitlements.resolve_studio_tier(dispatch) == tenant.tier
    assert not get_entitlements(tenant)["entitlements"]["solve"]


def test_studio_access_requires_current_customer_authority(workspace):
    db, tenant = workspace
    db.execute("INSERT INTO studio_accounts VALUES (?, 'studio_usage', 'active', 1)", (str(tenant),))
    assert entitlements.resolve_studio_tier(tenant) == "hosted_pro"
    db.execute("UPDATE orgs SET account_class='demo'")
    assert entitlements.resolve_studio_tier(tenant) == tenant.tier
    db.execute("UPDATE orgs SET account_class='customer', tier='restricted'")
    assert entitlements.resolve_studio_tier(tenant) == tenant.tier
    db.execute("UPDATE orgs SET tier='hosted_starter', status='offboarded'")
    assert entitlements.resolve_studio_tier(tenant) == tenant.tier
    db.execute("UPDATE orgs SET status='active'")
    db.execute("DROP TABLE studio_accounts")
    assert entitlements.resolve_studio_tier(tenant) == tenant.tier
