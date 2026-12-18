"""Studio Stripe billing (P4-S5). Money path: signed webhook, Decimal, fail closed.

DB cases use fresh orgs and skip without DATABASE_URL. FakeStripe replays
responses by Idempotency-Key.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from leaf_platform import db, deps, studio_full as full
from decimal import Decimal
import hashlib
import hmac
import json
import logging
import threading
import time
import uuid

import pytest

from leaf_platform import studio_legal
from leaf_platform import studio_stripe as billing


D = Decimal
VERSION = studio_legal.DEFAULT_TERMS_VERSION
TERMS = {"terms_accepted": True, "auto_renew_accepted": True}
KEY = "sk_test_unitkey0123456789"
WEBHOOK_SECRET = "whsec_unit_test_secret"
ORIGINS = "https://studio.leafautomation.ai, http://localhost:3000"
OK_SUCCESS = "https://studio.leafautomation.ai/billing/done?s={CHECKOUT_SESSION_ID}"
OK_CANCEL = "https://studio.leafautomation.ai/billing"


class _Response:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


class FakeStripe:
    """Records every POST; replays the first response for a repeated key, and
    answers a reused key with other parameters with Stripe's idempotency_error."""

    def __init__(self):
        self.calls = []
        self.fail = {}
        self.pay_status = "paid"
        self.portal_body = None
        self.subscriptions = {}  # subscription id -> status for GET; default active
        self.invoices = {}  # subscription id -> latest invoice status; default paid
        self.invoice_lines = {}  # invoice id -> every line for GET .../lines; default none
        self.lines_page = 100  # lines per page served (Stripe may page below limit)
        self.lines_status = 200
        self.line_reads = []  # (invoice id, params) per GET .../lines
        self.invoice_status = {}  # invoice id -> status for GET /v1/invoices/{id}; default open
        self.invoice_read_status = 200
        self.reads = []  # path of every GET
        self.objects = {}  # id -> every invoice and invoice item created, for GET and lists
        self.created = []  # (path, id) per object created; an idempotent replay adds none
        self.list_status = 200
        # Payment methods. A subscription sub_<h> belongs to cus_<h> and carries
        # pm_<h> unless set here (None: no card); customer_pm models
        # invoice_settings.default_payment_method (default none), as Checkout leaves it.
        self.sub_pm = {}
        self.sub_customer = {}
        self.customer_pm = {}
        self._replay = {}
        self._next = 0
        self._lock = threading.Lock()

    def __call__(self, method, url, *, headers, timeout, data=None, params=None,
                 allow_redirects=True):
        assert method in ("POST", "GET") and url.startswith("https://api.stripe.com/v1/")
        assert headers["Authorization"] == f"Bearer {KEY}" and timeout
        path = url[len("https://api.stripe.com"):]
        if method == "GET":
            self.reads.append(path)
        if method == "GET" and path.startswith("/v1/invoices/") and path.endswith("/lines"):
            assert data is None and allow_redirects is False
            return self._lines(path.split("/")[3], dict(params))
        if method == "GET" and path in ("/v1/invoices", "/v1/invoiceitems"):
            assert data is None and allow_redirects is False
            return self._list(path, dict(params))
        if method == "GET" and path.startswith("/v1/invoices/"):
            assert data is None and allow_redirects is False and params == {}
            if self.invoice_read_status != 200:
                return _Response(self.invoice_read_status, {"error": {"type": "api_error"}})
            invoice = path.rsplit("/", 1)[1]
            stored = self.objects.get(invoice, {})
            return _Response(200, dict(stored, id=invoice, object="invoice", status=self.invoice_status.get(
                invoice, stored.get("status", "open"))))
        if method == "GET" and path.startswith("/v1/customers/"):
            cus = path.rsplit("/", 1)[1]
            return _Response(200, {"id": cus, "object": "customer", "invoice_settings": {
                "default_payment_method": self.customer_pm.get(cus)}})
        if method == "GET":
            assert path.startswith("/v1/subscriptions/") and data is None
            assert allow_redirects is False and params == {"expand[]": "latest_invoice"}
            sub = path.rsplit("/", 1)[1]
            invoice = {"id": f"in_{sub}", "status": self.invoices.get(sub, "paid"), "amount_due": 999}
            return _Response(200, {"id": sub, "status": self.subscriptions.get(sub, "active"),
                                   "latest_invoice": invoice,
                                   "customer": self.sub_customer.get(sub, "cus_" + sub[4:]),
                                   "default_payment_method": self.sub_pm.get(sub, "pm_" + sub[4:])})
        params = dict(data)
        key = headers.get("Idempotency-Key")
        with self._lock:
            self.calls.append((path, params, key))
            for suffix, status in self.fail.items():  # status, or (status, error body)
                if path.endswith(suffix):
                    status, err = status if isinstance(status, tuple) else (status, {
                        "error": {"type": "card_error"}})
                    return _Response(status, err)
            if key is not None and key in self._replay:
                if self._replay[key][0] != params:
                    return _Response(400, {"error": {"type": "idempotency_error"}})
                return _Response(self._replay[key][2], self._replay[key][1])
            self._next += 1
            n = f"{self._next}{uuid.uuid4().hex[:8]}"
            if path == "/v1/customers":
                body = {"id": f"cus_{n}"}
            elif path == "/v1/checkout/sessions":
                body = {"id": f"cs_test_{n}", "url": f"https://checkout.stripe.com/c/pay/cs_test_{n}"}
            elif path in ("/v1/invoices", "/v1/invoiceitems"):
                body = {"id": f"{'in' if path == '/v1/invoices' else 'ii'}_{n}",
                        "created": int(time.time()), "customer": params.get("customer"),
                        "metadata": {k[9:-1]: v for k, v in params.items()
                                     if k.startswith("metadata[")}}
                if path == "/v1/invoices":
                    body.update(status="draft",
                                default_payment_method=params.get("default_payment_method"))
                else:
                    body.update(invoice=params.get("invoice"), amount=int(params["amount"]),
                                currency=params["currency"])
                self.objects[body["id"]] = dict(body)
                self.created.append((path, body["id"]))
            elif path.endswith("/pay"):
                body = {"id": path.split("/")[3], "status": self.pay_status}
                stored = self.objects.get(body["id"], {})
                if not (params.get("payment_method") or stored.get("default_payment_method")
                        or self.customer_pm.get(stored.get("customer"))):
                    # Stripe TEST-mode probe 2026-12-16: no charge is attempted.
                    missing = {"error": {"type": "invalid_request_error", "code": "missing"}}
                    if key is not None:
                        self._replay[key] = (params, missing, 402)
                    return _Response(402, missing)
                if body["id"] in self.objects:
                    self.objects[body["id"]]["status"] = self.pay_status
            elif path.startswith("/v1/invoices/"):  # metadata update
                body = self.objects.setdefault(path.rsplit("/", 1)[1], {"metadata": {}})
                body["metadata"].update({k[9:-1]: v for k, v in params.items()})
            elif path.startswith("/v1/customers/"):
                body = {"id": path.rsplit("/", 1)[1], "object": "customer"}
                self.customer_pm[body["id"]] = params["invoice_settings[default_payment_method]"]
            elif path == "/v1/billing_portal/sessions":
                body = {"id": f"bps_{n}", "url": f"https://billing.stripe.com/p/session/test_{n}"}
                if self.portal_body is not None:
                    body = self.portal_body
            else:
                raise AssertionError(f"unexpected stripe path {path}")
            if key is not None:
                self._replay[key] = (params, body, 200)
            return _Response(200, body)

    def paths(self):
        return [path for path, _params, _key in self.calls]

    def creates(self, path):
        return [oid for kind, oid in self.created if kind == path]

    def expire_keys(self):
        """Stripe prunes idempotency keys after 24 hours."""
        self._replay.clear()

    def _list(self, path, params):
        if self.list_status != 200:
            return _Response(self.list_status, {"error": {"type": "api_error"}})
        allowed = {"customer", "created[gte]", "limit", "starting_after"}
        assert params.get("limit") == 100 and set(params) <= allowed | (
            {"invoice"} if path == "/v1/invoiceitems" else set())
        prefix = "in_" if path == "/v1/invoices" else "ii_"
        rows = [o for o in reversed(list(self.objects.values()))  # newest first, like Stripe
                if o["id"].startswith(prefix)
                and all(o.get(k) == params[k] for k in ("customer", "invoice") if k in params)
                and o["created"] >= params.get("created[gte]", 0)]
        start = 0
        if "starting_after" in params:
            start = [o["id"] for o in rows].index(params["starting_after"]) + 1
        page = rows[start:start + self.lines_page]
        return _Response(200, {"object": "list", "data": [dict(o) for o in page],
                               "has_more": start + len(page) < len(rows)})

    def serve_lines(self, invoice, lines):
        self.invoice_lines[invoice] = [dict(line, id=f"il_{uuid.uuid4().hex}") for line in lines]

    def _lines(self, invoice, params):
        self.line_reads.append((invoice, params))
        if self.lines_status != 200:
            return _Response(self.lines_status, {"error": {"type": "api_error"}})
        assert params.get("limit") == 100 and set(params) <= {"limit", "starting_after"}
        lines = self.invoice_lines.get(invoice, [])
        start = 0
        if "starting_after" in params:
            start = [line["id"] for line in lines].index(params["starting_after"]) + 1
        page = lines[start:start + self.lines_page]
        return _Response(200, {"object": "list", "data": page,
                               "has_more": start + len(page) < len(lines)})


class FakeSecrets:
    def __init__(self, values):
        self.values = values
        self.requested = []

    def get_secret_value(self, SecretId):
        self.requested.append(SecretId)
        value = self.values.get(SecretId)
        if isinstance(value, Exception):
            raise value
        return {"SecretString": value}


@pytest.fixture
def secrets(monkeypatch):
    """Route Secrets Manager to a fake and start every test with an empty cache."""
    fake = FakeSecrets({})
    monkeypatch.setattr(billing, "_secret_cache", {})
    monkeypatch.setattr(billing, "_secrets_client_factory", lambda: fake)
    monkeypatch.delenv(billing.STRIPE_SECRET_ID_ENV, raising=False)
    monkeypatch.delenv(billing.WEBHOOK_SECRET_ID_ENV, raising=False)
    monkeypatch.delenv(billing.ALLOW_LIVE_ENV, raising=False)
    monkeypatch.delenv(billing.PORTAL_CONFIG_ENV, raising=False)
    monkeypatch.delenv(studio_legal.TERMS_VERSION_ENV, raising=False)
    monkeypatch.delenv(studio_legal.PRIVACY_VERSION_ENV, raising=False)
    return fake


def signed(event, *, secret=WEBHOOK_SECRET, ts=None):
    raw = json.dumps(event, separators=(",", ":")).encode("utf-8")
    ts = int(time.time()) if ts is None else ts
    digest = hmac.new(secret.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
    return raw, f"t={ts},v1={digest}"


def event(kind, obj, event_id=None):
    return {"id": event_id or f"evt_{uuid.uuid4().hex}", "object": "event", "type": kind,
            "data": {"object": obj}}


# No database
def test_signature_verification_rejects_every_bad_header():
    raw, header = signed({"id": "evt_1"})
    now = int(header.split(",")[0][2:])
    billing.verify_webhook_signature(raw, header, WEBHOOK_SECRET, now=now)
    billing.verify_webhook_signature(raw, header, WEBHOOK_SECRET, now=now + 300)
    good_v1 = header.split("v1=")[1]
    billing.verify_webhook_signature(
        raw, f"t={now},v1={'0' * 64},v0=legacy,v1={good_v1}", WEBHOOK_SECRET, now=now)
    bad_headers = [None, "", "garbage", f"v1={good_v1}", f"t=abc,v1={good_v1}",
                   f"t={now},t={now},v1={good_v1}", f"t={now}", f"t={now},v1=XYZ",
                   f"t={now},v1={'0' * 64}", "t=" + "9" * 5000]
    for bad in bad_headers:
        with pytest.raises(billing.SignatureError):
            billing.verify_webhook_signature(raw, bad, WEBHOOK_SECRET, now=now)
    for stale in (now - 301, now + 301):
        with pytest.raises(billing.SignatureError, match="tolerance"):
            billing.verify_webhook_signature(raw, header, WEBHOOK_SECRET, now=stale)
    with pytest.raises(billing.SignatureError, match="mismatch"):
        billing.verify_webhook_signature(raw + b" ", header, WEBHOOK_SECRET, now=now)
    with pytest.raises(billing.SignatureError, match="mismatch"):
        billing.verify_webhook_signature(raw, header, "whsec_other_secret", now=now)
    with pytest.raises(billing.SignatureError):
        billing.verify_webhook_signature(raw.decode(), header, WEBHOOK_SECRET, now=now)


def test_secret_loaded_by_name_fails_closed_and_refuses_live_keys(secrets, monkeypatch, caplog):
    leaked = "sk_test_LEAKCANARY0000"
    secrets.values[billing.DEFAULT_STRIPE_SECRET_ID] = RuntimeError(f"denied {leaked}")
    caplog.set_level(logging.DEBUG)
    with pytest.raises(billing.StripeUnavailable):
        billing.resolve_api_key()
    with pytest.raises(billing.StripeUnavailable):
        billing.resolve_api_key()  # the failure is cached: no second fetch
    assert secrets.requested == ["leaf-studio/stripe-test-secret-key"]
    assert leaked not in caplog.text and "RuntimeError" in caplog.text

    monkeypatch.setattr(billing, "_secret_cache", {})
    secrets.values[billing.DEFAULT_STRIPE_SECRET_ID] = KEY
    assert billing.resolve_api_key() == KEY
    assert billing.resolve_api_key() == KEY
    assert secrets.requested.count("leaf-studio/stripe-test-secret-key") == 2
    assert KEY not in caplog.text

    monkeypatch.setattr(billing, "_secret_cache", {})
    secrets.values[billing.DEFAULT_STRIPE_SECRET_ID] = "sk_live_realmoney0123"
    with pytest.raises(billing.StripeUnavailable, match="live"):
        billing.resolve_api_key()
    with pytest.raises(billing.StripeUnavailable, match="live"):
        billing.resolve_api_key("rk_live_restricted0123")
    monkeypatch.setenv(billing.ALLOW_LIVE_ENV, "1")
    assert billing.resolve_api_key() == "sk_live_realmoney0123"
    for bad in ("", "sk_test bad", "k"):
        with pytest.raises(billing.StripeUnavailable):
            billing.resolve_api_key(bad)

    assert billing.resolve_webhook_secret() == ""  # unset webhook secret fails closed
    secrets.values[billing.DEFAULT_WEBHOOK_SECRET_ID] = WEBHOOK_SECRET
    monkeypatch.setattr(billing, "_secret_cache", {})
    assert billing.resolve_webhook_secret() == WEBHOOK_SECRET


def test_ceiling_cents_and_checkout_preflight_fail_closed(monkeypatch):
    assert [billing.usage_ceiling_usd(n) for n in (0, 1, 2, 9)] == [
        D("50.00"), D("50.00"), D("200.00"), D("200.00")]
    for bad in (-1, True, 1.0, "2"):
        with pytest.raises(ValueError):
            billing.usage_ceiling_usd(bad)
    assert [billing.to_cents(D(v)) for v in ("20.004999", "20.005", "0.004", "19.995")] == [
        2000, 2001, 0, 2000]
    with pytest.raises(ValueError):
        billing.to_cents(20.0)
    # Activation liveness: only an expanded invoice that is paid or void
    # (forgiven, never collected), or owes an integer 0, is settled; anything
    # else, a write-off (uncollectible) included, fails closed.
    assert [billing._invoice_settled(v) for v in (
        {"status": "paid", "amount_due": 999}, {"status": "open", "amount_due": 999},
        {"status": "draft", "amount_due": 0}, {"status": "open", "amount_due": 0.0},
        "in_123", None, {"status": "open"}, {}, {"status": "void", "amount_due": 999},
        {"status": "uncollectible", "amount_due": 999})] == [
        True, False, True, False, False, False, False, False, True, False]

    monkeypatch.delenv(billing.ALLOWED_ORIGINS_ENV, raising=False)
    monkeypatch.setenv(billing.PRICE_ENV["studio_byok"], "price_byok_test")
    monkeypatch.setenv(billing.PRICE_ENV["studio_usage"], "price_usage_test")
    with pytest.raises(billing.CheckoutRefused):  # no allow-list: every origin refused
        billing.checkout_preflight("studio_usage", OK_SUCCESS, OK_CANCEL, api_key=KEY)
    monkeypatch.setenv(billing.ALLOWED_ORIGINS_ENV, ORIGINS)
    assert billing.checkout_preflight("studio_usage", OK_SUCCESS, OK_CANCEL, api_key=KEY) == (
        "price_usage_test", KEY)
    assert billing.checkout_preflight(
        "studio_byok", "http://localhost:3000/ok", OK_CANCEL, api_key=KEY)[0] == "price_byok_test"
    for url in ("https://evil.example/x", "https://studio.leafautomation.ai.evil.com/",
                "https://user@studio.leafautomation.ai/", "http://studio.leafautomation.ai/",
                "https://studio.leafautomation.ai:8443/", "javascript:alert(1)",
                "https://studio.leafautomation.ai/a b", "/relative"):
        with pytest.raises(billing.CheckoutRefused):
            billing.checkout_preflight("studio_usage", url, OK_CANCEL, api_key=KEY)
        with pytest.raises(billing.CheckoutRefused):
            billing.checkout_preflight("studio_usage", OK_SUCCESS, url, api_key=KEY)
    with pytest.raises(billing.CheckoutRefused):
        billing.checkout_preflight("studio_pro", OK_SUCCESS, OK_CANCEL, api_key=KEY)
    monkeypatch.delenv(billing.PRICE_ENV["studio_usage"])
    with pytest.raises(billing.StripeUnavailable):
        billing.checkout_preflight("studio_usage", OK_SUCCESS, OK_CANCEL, api_key=KEY)


def test_webhook_route_fails_closed_before_any_database_access(client, secrets, monkeypatch):
    from leaf_platform import db

    def no_db():
        raise AssertionError("the webhook took a database connection before verifying")

    monkeypatch.setattr(db, "connection", no_db)
    raw, header = signed(event("invoice.paid", {}))
    url = "/api/studio/billing/webhook"
    secrets.values[billing.DEFAULT_WEBHOOK_SECRET_ID] = RuntimeError("unavailable")
    response = client.post(url, content=raw, headers={"Stripe-Signature": header})
    assert response.status_code == 503

    monkeypatch.setattr(billing, "_secret_cache", {})
    secrets.values[billing.DEFAULT_WEBHOOK_SECRET_ID] = WEBHOOK_SECRET
    assert client.post(url, content=raw).status_code == 400
    _, wrong = signed(event("invoice.paid", {}), secret="whsec_attacker_secret")
    assert client.post(url, content=raw, headers={"Stripe-Signature": wrong}).status_code == 400
    _, stale = signed(event("invoice.paid", {}), ts=int(time.time()) - 301)
    assert client.post(url, content=raw, headers={"Stripe-Signature": stale}).status_code == 400
    big = b"x" * (billing.MAX_WEBHOOK_BYTES + 1)
    assert client.post(url, content=big, headers={"Stripe-Signature": header}).status_code == 413


def test_checkout_without_auto_renew_or_current_versions_is_409_before_any_stripe_call(
        client, secrets, monkeypatch):
    from leaf_platform import db

    def no_db():
        raise AssertionError("checkout took a database connection before the terms gate")

    stripe = FakeStripe()
    monkeypatch.setattr(db, "connection", no_db)
    monkeypatch.setattr(billing, "_default_http", stripe)
    monkeypatch.setenv(billing.PRICE_ENV["studio_usage"], "price_usage_test")
    monkeypatch.setenv(billing.ALLOWED_ORIGINS_ENV, ORIGINS)
    secrets.values[billing.DEFAULT_STRIPE_SECRET_ID] = KEY
    base = {"plan": "studio_usage", "success_url": OK_SUCCESS, "cancel_url": OK_CANCEL}
    refused = [
        {}, {"terms_accepted": True}, {"terms_accepted": True, "auto_renew_accepted": False},
        {"terms_accepted": True, "auto_renew_accepted": None},
        dict(TERMS, terms_version="2025-01-old"), dict(TERMS, privacy_version="2025-01-old"),
    ]
    for terms in refused:
        response = client.post("/api/studio/billing/checkout", json=dict(base, **terms),
                               headers={"X-Org-Id": str(uuid.uuid4())})
        assert response.status_code == 409, (terms, response.text)
        assert response.json()["code"] == "terms_required"
    assert stripe.calls == []
    for bad in ({"auto_renew_accepted": "true"}, dict(TERMS, accepted_marketing=True)):
        response = client.post("/api/studio/billing/checkout", json=dict(base, **bad),
                               headers={"X-Org-Id": str(uuid.uuid4())})
        assert response.status_code == 422
    with pytest.raises(studio_legal.TermsRequiredError):
        studio_legal.record_acceptance(None, principal_kind="org", principal_id="x",
                                       context="checkout", auto_renew_accepted=False)
    assert stripe.calls == []


def test_legal_accept_requires_a_write_actor_and_explicit_current_acceptance(
        client, secrets, monkeypatch):
    from fastapi import HTTPException

    from leaf_platform import db
    from leaf_platform import deps as platform_deps

    def no_db():
        raise AssertionError("legal accept took a database connection before its gate")

    monkeypatch.setattr(db, "connection", no_db)
    url = "/api/studio/legal/accept"
    headers = {"X-Org-Id": str(uuid.uuid4())}
    assert client.post(url, json={"terms_accepted": True}).status_code == 400  # no org
    for body in ({}, {"terms_accepted": False}, {"terms_accepted": None},
                 {"terms_accepted": True, "terms_version": "2025-01-old"},
                 {"terms_accepted": True, "privacy_version": "2025-01-old"}):
        response = client.post(url, json=body, headers=headers)
        assert response.status_code == 409, (body, response.text)
        assert response.json()["code"] == "terms_required"
    for body in ({"terms_accepted": True, "context": "checkout"},
                 {"terms_accepted": True, "org_id": str(uuid.uuid4())}):
        assert client.post(url, json=body, headers=headers).status_code == 422

    def refuse():
        raise HTTPException(status_code=401, detail="authentication required")

    client.app.dependency_overrides[platform_deps.get_write_actor] = refuse
    assert client.post(url, json={"terms_accepted": True}, headers=headers).status_code == 401


def test_portal_route_refuses_non_owner_bad_origin_extra_fields_and_live_key_before_stripe(
        client, secrets, monkeypatch):
    from contextlib import nullcontext

    from leaf_platform import store

    def no_db():
        raise AssertionError("the portal route took a database connection before its gates")

    stripe = FakeStripe()
    monkeypatch.setattr(db, "connection", no_db)
    monkeypatch.setattr(billing, "_default_http", stripe)
    monkeypatch.setenv(billing.ALLOWED_ORIGINS_ENV, ORIGINS)
    secrets.values[billing.DEFAULT_STRIPE_SECRET_ID] = KEY
    url = "/api/studio/billing/portal"
    good = {"return_url": "https://studio.leafautomation.ai/?billing=portal"}
    headers = {"X-Org-Id": str(uuid.uuid4())}

    for bad in ("https://evil.example/return", "javascript:alert(1)",
                "http://studio.leafautomation.ai/", "https://studio.leafautomation.ai.evil.com/"):
        response = client.post(url, json={"return_url": bad}, headers=headers)
        assert response.status_code == 422, (bad, response.text)
    for extra in ({"customer": "cus_other"}, {"org_id": str(uuid.uuid4())}):
        response = client.post(url, json=dict(good, **extra), headers=headers)
        assert response.status_code == 422, (extra, response.text)
    assert client.post(url, json={}, headers=headers).status_code == 422

    monkeypatch.setattr(billing, "_secret_cache", {})
    secrets.values[billing.DEFAULT_STRIPE_SECRET_ID] = "sk_live_realmoney0123"
    response = client.post(url, json=good, headers=headers)
    assert response.status_code == 503 and response.json()["detail"] == "stripe billing unavailable"
    monkeypatch.setattr(billing, "_secret_cache", {})
    secrets.values[billing.DEFAULT_STRIPE_SECRET_ID] = KEY
    monkeypatch.setenv(billing.PORTAL_CONFIG_ENV, "bpc bad id")
    assert client.post(url, json=good, headers=headers).status_code == 503
    monkeypatch.delenv(billing.PORTAL_CONFIG_ENV)

    # Live auth: only a verified owner reaches the handler; editors and viewers are 403.
    org = uuid.uuid4()
    roles = {}
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    monkeypatch.setattr(deps, "_verified_identity", lambda _authz: SimpleNamespace(
        platform_tenant_id=org, binding_id=roles["binding"]))
    monkeypatch.setattr(store, "active_identity_role", lambda org_id, binding_id: roles["role"])
    client.app.dependency_overrides[deps.require_auth_when_live] = lambda: {"sub": "x"}
    for role in ("editor", "viewer"):
        roles.update(role=role, binding=uuid.uuid4())
        response = client.post(url, json=good, headers={"Authorization": "Bearer test"})
        assert response.status_code == 403, (role, response.text)
    monkeypatch.setattr(db, "connection", nullcontext)
    monkeypatch.setattr(billing, "account_summary", lambda _, tenant: {"same": tenant == org})
    headers["Authorization"] = "Bearer test"
    for role in ("owner", "editor", "viewer"):
        roles["role"] = role
        r = client.get("/api/studio/billing/account", headers=headers)
        assert r.headers["cache-control"] == "private, no-store"
        assert r.json() == {"same": True, "billing_access": "owner" if role == "owner" else "read_only"}
    del roles["role"]
    assert client.get("/api/studio/billing/account", headers=headers).json()["billing_access"] == "unknown"
    assert stripe.calls == []


# PostgreSQL
class Org:
    """One test org with its own connection and Stripe ids."""

    def __init__(self, org_id, connect):
        self.id = org_id
        self.connect = connect
        self.conn = connect()
        tag = uuid.uuid4().hex  # FakeStripe: sub_<h> belongs to cus_<h>
        self.customer, self.subscription = f"cus_{tag}", f"sub_{tag}"
        self.stripe = FakeStripe()  # answers activation liveness GETs

    def q(self, sql, params=()):
        cur = self.conn.execute(sql, params)
        rows = cur.fetchall() if cur.description is not None else None
        self.conn.commit()
        return rows

    def account(self):
        rows = self.q("SELECT plan, status, stripe_customer, stripe_subscription_id, "
                      "subscription_paid_count, next_invoice_window_seq, period_end, updated_at "
                      "FROM studio_accounts WHERE org_id = %s", (self.id,))
        return rows[0] if rows else None

    def activate(self, *, paid=1, plan="studio_usage"):
        self.q("INSERT INTO studio_accounts (org_id, plan, status, stripe_customer, "
               "stripe_subscription_id, subscription_paid_count) "
               "VALUES (%s, %s, 'active', %s, %s, %s)",
               (self.id, plan, self.customer, self.subscription, paid))

    def usage(self, *amounts):
        from leaf_platform import studio_credits

        studio_credits.ensure_account(self.conn, ("org", str(self.id)), granted_usd=D("1000"))
        for amount in amounts:
            self.q("INSERT INTO studio_usage_events (event_id, principal_kind, principal_id, "
                   "turn_ref, usd, source, payer) VALUES (%s, 'org', %s, %s, %s, 'turn_usage', "
                   "'leaf_usage')", (uuid.uuid4(), str(self.id), f"t-{uuid.uuid4().hex}", D(amount)))

    def acceptances(self):
        return self.q("SELECT principal_kind, context, auto_renew_accepted, terms_version, "
                      "privacy_version, actor_binding_id, stripe_checkout_session_id, ip_hash "
                      "FROM studio_terms_acceptances WHERE principal_id = %s "
                      "ORDER BY accepted_at, acceptance_id", (str(self.id),))

    def windows(self):
        return self.q("SELECT invoice_window_id, status, amount_usd, stripe_invoice_id, "
                      "stripe_invoice_item_id FROM studio_usage_invoices WHERE org_id = %s "
                      "ORDER BY created_at", (self.id,))

    def unbilled(self):
        return self.q("SELECT count(*) AS n FROM studio_usage_events WHERE principal_id = %s "
                      "AND invoiced_window_id IS NULL", (str(self.id),))[0]["n"]

    def checkout(self, http, plan="studio_usage", conn=None):
        return billing.create_checkout_session(conn or self.conn, self.id, plan, success_url=OK_SUCCESS,
                                               cancel_url=OK_CANCEL, http=http, api_key=KEY, **TERMS)

    def webhook(self, kind, obj, *, event_id=None, http=None, raw=None):
        body = event(kind, obj, event_id)
        data, header = signed(body) if raw is None else (raw, signed_raw(raw))
        return billing.handle_webhook_event(self.conn, data, header, webhook_secret=WEBHOOK_SECRET,
                                            http=http or self.stripe, api_key=KEY)


def signed_raw(raw):
    ts = int(time.time())
    return f"t={ts},v1=" + hmac.new(WEBHOOK_SECRET.encode(), f"{ts}.".encode() + raw,
                                    hashlib.sha256).hexdigest()


@pytest.fixture
def org(make_org, monkeypatch):
    import psycopg
    from psycopg.rows import dict_row

    from leaf_platform import db

    monkeypatch.setenv(billing.PRICE_ENV["studio_byok"], "price_byok_test")
    monkeypatch.setenv(billing.PRICE_ENV["studio_usage"], "price_usage_test")
    monkeypatch.setenv(billing.ALLOWED_ORIGINS_ENV, ORIGINS)
    monkeypatch.delenv(studio_legal.TERMS_VERSION_ENV, raising=False)
    monkeypatch.delenv(studio_legal.PRIVACY_VERSION_ENV, raising=False)
    url = db.get_database_url()
    opened = []

    def connect():
        connection = psycopg.connect(url, row_factory=dict_row)
        opened.append(connection)
        return connection

    created = make_org(name=f"Studio billing {uuid.uuid4().hex[:10]}")
    try:
        yield Org(created.org_id, connect)
    finally:
        for connection in opened:
            connection.close()


def test_migration_rejects_invalid_plan_status_and_digest(org):
    from psycopg.errors import CheckViolation

    bad = [
        ("INSERT INTO studio_accounts (org_id, plan) VALUES (%s, 'gold')", (org.id,)),
        ("INSERT INTO studio_accounts (org_id, status) VALUES (%s, 'trial')", (org.id,)),
        ("INSERT INTO studio_accounts (org_id, subscription_paid_count) VALUES (%s, -1)",
         (org.id,)),
        ("INSERT INTO stripe_events (event_id, event_type, payload_sha256) VALUES (%s, 'x', %s)",
         (f"evt_{uuid.uuid4().hex}", "A" * 64)),
        ("INSERT INTO stripe_events (event_id, event_type, payload_sha256) VALUES (%s, 'x', %s)",
         (f"evt_{uuid.uuid4().hex}", "0" * 63)),
    ]
    for sql, params in bad:
        with pytest.raises(CheckViolation):
            with org.conn.transaction():
                org.conn.execute(sql, params)
    org.activate()
    for amount, status in ((D("0"), "pending"), (D("NaN"), "pending"), (D("1"), "open")):
        with pytest.raises(CheckViolation):
            with org.conn.transaction():
                org.conn.execute(
                    "INSERT INTO studio_usage_invoices (invoice_window_id, org_id, amount_usd, "
                    "status) VALUES (%s, %s, %s, %s)",
                    (f"{org.id}:{uuid.uuid4().hex}", org.id, amount, status))
    org.conn.commit()


def test_checkout_rechecks_existing_subscription_before_stripe(org, client, secrets, monkeypatch):
    org.activate()
    stripe = FakeStripe()
    secrets.values[billing.DEFAULT_STRIPE_SECRET_ID] = KEY
    monkeypatch.setattr(billing, "_default_http", stripe)
    headers = {"X-Org-Id": str(org.id)}
    url = "/api/studio/billing/checkout"
    body = {"plan": "studio_byok", "success_url": OK_SUCCESS, "cancel_url": OK_CANCEL, **TERMS}
    for status in ("active", "past_due"):
        org.q("UPDATE studio_accounts SET status = %s WHERE org_id = %s", (status, org.id))
        response = client.post(url, json=body, headers=headers)
        assert response.status_code == 409
        assert "Manage billing" in response.json()["detail"]
        assert stripe.paths() == []
        assert org.acceptances() == []
    org.q("UPDATE studio_accounts SET status = 'canceled' WHERE org_id = %s", (org.id,))
    assert client.post(url, json=body, headers=headers).status_code == 200
    assert stripe.paths() == ["/v1/checkout/sessions"]


def test_checkout_rechecks_status_after_customer_creation(org, client, secrets, monkeypatch):
    stripe = FakeStripe()

    def activate_during_customer_request(*args, **kwargs):
        result = stripe(*args, **kwargs)
        org.q("UPDATE studio_accounts SET status = 'active', stripe_customer = %s "
              "WHERE org_id = %s", (org.customer, org.id))
        return result

    secrets.values[billing.DEFAULT_STRIPE_SECRET_ID] = KEY
    monkeypatch.setattr(billing, "_default_http", activate_during_customer_request)
    response = client.post("/api/studio/billing/checkout", headers={"X-Org-Id": str(org.id)},
                           json={"plan": "studio_usage", "success_url": OK_SUCCESS,
                                 "cancel_url": OK_CANCEL, **TERMS})
    assert response.status_code == 409
    assert stripe.paths() == ["/v1/customers"]
    assert org.account()["stripe_customer"] == org.customer
    assert org.acceptances() == []


@pytest.mark.parametrize("pause_at", ["/v1/customers", "/v1/checkout/sessions"])
def test_overlapping_checkout_creates_one_session_and_allows_later_retry(org, pause_at):
    stripe = FakeStripe()
    paused, resume = threading.Event(), threading.Event()
    other = org.connect()

    def delayed(method, url, **kwargs):
        if url.endswith(pause_at):
            paused.set()
            assert resume.wait(10)
        return stripe(method, url, **kwargs)

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(org.checkout, delayed, "studio_usage", other)
        try:
            assert paused.wait(10)
            if pause_at == "/v1/customers":
                org.checkout(stripe, "studio_byok")
            else:
                with pytest.raises(billing.SubscriptionConflict):
                    org.checkout(stripe, "studio_byok")
        finally:
            resume.set()
        if pause_at == "/v1/customers":
            with pytest.raises(billing.SubscriptionConflict):
                first.result()
        else:
            first.result()
    assert stripe.paths().count("/v1/checkout/sessions") == 1
    assert len(org.acceptances()) == 1
    # The winner's reservation is reused: same session, a second acceptance.
    winner = "studio_byok" if pause_at == "/v1/customers" else "studio_usage"
    org.checkout(stripe, winner)
    first_id, second_id = [r["stripe_checkout_session_id"] for r in org.acceptances()]
    assert first_id == second_id


def test_checkout_lost_response_and_expiry_recovery(org, monkeypatch):
    stripe, history, keys = FakeStripe(), [], []
    clock = [int(time.time())]
    monkeypatch.setattr(billing, "time", SimpleNamespace(time=lambda: clock[0]))

    def provider(method, url, **kwargs):
        if method == "GET":
            assert kwargs["allow_redirects"] is False
            if url.endswith("/sessions"):
                assert kwargs["params"]["customer"] == org.account()["stripe_customer"]
                return _Response(200, {"object": "list", "has_more": False, "data": history})
            assert url.endswith("/" + history[0]["id"])
            return _Response(200, history[0])
        if url.endswith("/sessions"):
            keys.append(kwargs["headers"]["Idempotency-Key"])
            if len(keys) == 2:  # created, then the response is lost
                fields = dict(kwargs["data"])
                history.append({"object": "checkout.session", "id": stripe(
                    method, url, **kwargs).json()["id"], "customer": fields["customer"],
                    "mode": "subscription", "subscription": None, "payment_status": "unpaid",
                    "status": "open", "metadata": {"org_id": str(org.id), "checkout_attempt":
                                                   fields["metadata[checkout_attempt]"]}})
            if len(keys) <= 2:
                raise TimeoutError()  # the first never reached Stripe
        return stripe(method, url, **kwargs)

    for step in (0, billing.CHECKOUT_TTL_S, billing.CHECKOUT_SKEW_S, billing.CHECKOUT_TTL_S):
        clock[0] += step  # refused until Stripe history proves the attempt can never be paid
        with pytest.raises(billing.StripeUnavailable if step != billing.CHECKOUT_TTL_S
                           else billing.SubscriptionConflict):
            org.checkout(provider)
    history[0]["status"] = "expired"
    recovered = org.checkout(provider)
    assert recovered["session_id"] != history[0]["id"]
    clock[0] += 1500
    assert org.checkout(provider) == recovered
    assert len(set(keys)) == 3 and keys[-1] == keys[-2]


def test_completed_checkout_releases_only_once_its_subscription_ended(org, monkeypatch):
    stripe, sub = FakeStripe(), {"object": "subscription", "status": "active"}
    clock = [int(time.time())]
    monkeypatch.setattr(billing, "time", SimpleNamespace(time=lambda: clock[0]))

    def provider(method, url, **kwargs):
        if method == "POST":
            return stripe(method, url, **kwargs)
        fields = stripe.calls[1][1]
        if "/v1/subscriptions/" in url:
            return _Response(200, dict(sub, id=org.subscription, customer=fields["customer"]))
        return _Response(200, {
            "object": "checkout.session", "id": first["session_id"], "mode": "subscription",
            "status": "complete", "payment_status": "paid", "subscription": org.subscription,
            "customer": fields["customer"], "metadata": {
                "org_id": str(org.id), "checkout_attempt": fields["metadata[checkout_attempt]"]}})

    first = org.checkout(provider)
    # Paid, but the completion reached code that never clears reservations.
    org.q("UPDATE studio_accounts SET status = 'canceled' WHERE org_id = %s", (org.id,))
    clock[0] += billing.CHECKOUT_TTL_S
    with pytest.raises(billing.SubscriptionConflict):  # paid alone never releases
        org.checkout(provider, "studio_byok")
    sub["status"] = "canceled"
    assert org.checkout(provider, "studio_byok")["session_id"] != first["session_id"]


def test_checkout_webhooks_settle_the_reservation(org):
    stripe = FakeStripe()

    def reserve():
        session_id = org.checkout(stripe)["session_id"]
        fields = stripe.calls[-1][1]
        return {"id": session_id, "mode": "subscription", "customer": fields["customer"],
                "subscription": f"sub_{uuid.uuid4().hex}", "payment_status": "paid",
                "metadata": {"org_id": str(org.id),
                             "checkout_attempt": fields["metadata[checkout_attempt]"]}}

    def settle(kind, done, **changes):
        reply = org.webhook(kind, dict(done, **changes))[1]
        pending = org.q("SELECT checkout_attempt FROM studio_accounts WHERE org_id = %s",
                        (org.id,))[0]["checkout_attempt"]
        return reply.get("reason", reply.get("status")), pending is None

    def cancel(done):
        return settle("customer.subscription.deleted",
                      {"id": done["subscription"], "customer": done["customer"]})

    # Cancellation handled before a delayed paid completion: release, never reactivate.
    done = reserve()
    assert cancel(done) == ("canceled", False)
    assert settle("checkout.session.completed", done) == (
        "checkout subscription already canceled", True)
    assert org.account()["status"] == "canceled"
    # An async payment before its completion activates once; the late completion is ignored.
    done = reserve()
    wrong = dict(done["metadata"], checkout_attempt="other")
    assert settle("checkout.session.completed", done, metadata=wrong)[1] is False
    assert settle("checkout.session.async_payment_succeeded", done) == ("active", True)
    assert settle("checkout.session.completed", done, payment_status="unpaid") == (
        "checkout does not match pending attempt", True)
    assert org.account()["status"] == "active"
    # A plain paid completion clears; an unpaid one binds until its subscription ends.
    assert cancel(done) == ("canceled", True)
    done = reserve()
    assert settle("checkout.session.completed", done) == ("active", True)
    assert cancel(done) == ("canceled", True)
    done = reserve()
    assert settle("checkout.session.completed", done, payment_status="unpaid") == (
        "inactive", False)
    # Paid before, but this subscription is still bound unpaid: an update never promotes.
    org.q("UPDATE studio_accounts SET subscription_paid_count = 1 WHERE org_id = %s", (org.id,))
    assert settle("customer.subscription.updated", {
        "id": done["subscription"], "customer": done["customer"], "status": "active"}) == (
        "inactive", False)
    assert cancel(done) == ("canceled", True)
    # An async payment for another attempt, or on a subscription Stripe does not
    # report live, never activates.
    done = reserve()
    wrong = dict(done["metadata"], checkout_attempt="other")
    assert settle("checkout.session.async_payment_succeeded", done, metadata=wrong) == (
        "checkout does not match pending attempt", False)
    org.stripe.subscriptions[done["subscription"]] = "canceled"
    assert settle("checkout.session.async_payment_succeeded", done) == ("inactive", True)
    assert org.account()["status"] == "inactive"
    # Inactive too: a deletion before its completion binds, so it never activates.
    done = reserve()
    assert cancel(done) == ("canceled", False)
    assert settle("checkout.session.completed", done) == (
        "checkout subscription already canceled", True)
    # Paid on a subscription that is neither live nor ended keeps the reservation.
    done = reserve()
    org.stripe.subscriptions[done["subscription"]] = "past_due"
    assert settle("checkout.session.completed", done) == ("inactive", False)
    # So does active while its latest invoice is unpaid (first ACH debit processing).
    org.stripe.subscriptions[done["subscription"]], org.stripe.invoices[done["subscription"]] = (
        "active", "open")
    assert settle("checkout.session.completed", done) == ("inactive", False)


def test_checkout_validation_release_requires_all_requests_rejected(org):
    stripe, keys = FakeStripe(), []

    def provider(method, url, **kwargs):
        if url.endswith("/checkout/sessions"):
            keys.append(kwargs["headers"]["Idempotency-Key"])
            if len(keys) == 2:
                raise TimeoutError()
            if len(keys) <= 3:
                return _Response(400, {"error": {"type": "invalid_request_error"}})
        return stripe(method, url, **kwargs)

    for error in (billing.CheckoutValidationError, billing.StripeUnavailable,
                  billing.CheckoutValidationError):
        with pytest.raises(error):
            org.checkout(provider)
    assert org.checkout(provider)["session_id"].startswith("cs_test_")
    assert keys[0] != keys[1] == keys[2] == keys[3]
    assert len(org.acceptances()) == 1


def test_checkout_creates_customer_once_and_subscription_sessions(org, client, secrets, monkeypatch):
    stripe = FakeStripe()

    def expire(session):
        fields = stripe.calls[-1][1]
        code, result = org.webhook("checkout.session.expired", {
            "id": session["session_id"], "mode": "subscription", "status": "expired",
            "payment_status": "unpaid", "customer": fields["customer"],
            "metadata": {"org_id": str(org.id),
                         "checkout_attempt": fields["metadata[checkout_attempt]"]}})
        assert code == 200 and result["released"]

    first = org.checkout(stripe)
    with pytest.raises(billing.SubscriptionConflict):  # one pending checkout per workspace
        org.checkout(stripe, "studio_byok")
    expire(first)
    second = org.checkout(stripe, "studio_byok")
    expire(second)
    assert first["checkout_url"].startswith("https://checkout.stripe.com/")
    assert first["session_id"] != second["session_id"]
    assert stripe.paths() == ["/v1/customers", "/v1/checkout/sessions", "/v1/checkout/sessions"]
    assert stripe.calls[0][2] == f"cust:{org.id}"
    customer = org.account()["stripe_customer"]
    assert customer.startswith("cus_")
    for (_path, params, _key), plan, price in zip(stripe.calls[1:], ("studio_usage", "studio_byok"),
                                                  ("price_usage_test", "price_byok_test")):
        assert _key == "studio-checkout:" + params.pop("metadata[checkout_attempt]")
        assert int(params.pop("expires_at")) > time.time()
        assert params == {
            "mode": "subscription", "customer": customer, "line_items[0][price]": price,
            "line_items[0][quantity]": "1", "success_url": OK_SUCCESS, "cancel_url": OK_CANCEL,
            "metadata[org_id]": str(org.id), "metadata[plan]": plan,
            "subscription_data[metadata][org_id]": str(org.id),
            "subscription_data[metadata][plan]": plan,
            "metadata[terms_version]": VERSION, "metadata[privacy_version]": VERSION,
            "metadata[auto_renew_accepted]": "true",
            "subscription_data[metadata][terms_version]": VERSION,
            "subscription_data[metadata][privacy_version]": VERSION,
            "subscription_data[metadata][auto_renew_accepted]": "true",
            "subscription_data[description]": {
                "studio_usage": "Leaf Automation Studio Usage ($9.99/month + metered API usage "
                                "at cost, renews monthly until canceled)",
                "studio_byok": "Leaf Automation Studio BYOK ($9.99/month, renews monthly "
                               "until canceled)",
            }[plan],
        }
    assert org.account()["status"] == "inactive"  # checkout alone activates nothing
    assert [(r["context"], r["auto_renew_accepted"], r["stripe_checkout_session_id"])
            for r in org.acceptances()] == [("checkout", True, first["session_id"]),
                                            ("checkout", True, second["session_id"])]

    secrets.values[billing.DEFAULT_STRIPE_SECRET_ID] = KEY
    monkeypatch.setattr(billing, "_default_http", stripe)
    headers = {"X-Org-Id": str(org.id)}
    url = "/api/studio/billing/checkout"
    body = {"plan": "studio_usage", "success_url": OK_SUCCESS, "cancel_url": OK_CANCEL, **TERMS}
    response = client.post(url, json=body, headers=headers)
    assert response.status_code == 200 and response.json()["session_id"].startswith("cs_test_")
    assert stripe.paths().count("/v1/customers") == 1  # the stored customer is reused


def test_checkout_needs_terms_or_a_current_signup_acceptance_and_always_auto_renew(
        org, client, secrets, monkeypatch):
    stripe = FakeStripe()
    secrets.values[billing.DEFAULT_STRIPE_SECRET_ID] = KEY
    monkeypatch.setattr(billing, "_default_http", stripe)
    binding = uuid.uuid4()
    headers = {"X-Org-Id": str(org.id), "X-Actor-Binding-Id": str(binding)}
    url = "/api/studio/billing/checkout"
    body = {"plan": "studio_usage", "success_url": OK_SUCCESS, "cancel_url": OK_CANCEL}
    for terms in ({"auto_renew_accepted": True},
                  {"auto_renew_accepted": True, "terms_accepted": False}):
        response = client.post(url, json=dict(body, **terms), headers=headers)
        assert response.status_code == 409 and response.json()["code"] == "terms_required"
    with pytest.raises(studio_legal.TermsRequiredError):  # the function gates too
        billing.create_checkout_session(org.conn, org.id, "studio_usage", success_url=OK_SUCCESS,
                                        cancel_url=OK_CANCEL, http=stripe, api_key=KEY,
                                        terms_accepted=False, auto_renew_accepted=True)
    assert stripe.calls == [] and org.acceptances() == []

    accept = "/api/studio/legal/accept"
    assert client.post(accept, json={"terms_accepted": False}, headers=headers).status_code == 409
    assert org.acceptances() == []
    signed_up = client.post(accept, json={"terms_accepted": True, "terms_version": VERSION},
                            headers=headers)
    assert signed_up.status_code == 201, signed_up.text
    assert signed_up.headers["cache-control"] == "no-store"
    assert signed_up.json()["context"] == "signup"
    rows = org.acceptances()
    assert [(r["principal_kind"], r["context"], r["auto_renew_accepted"], r["actor_binding_id"],
             r["terms_version"], r["privacy_version"]) for r in rows] == [
        ("org", "signup", False, binding, VERSION, VERSION)]

    # A prior sign-up acceptance never stands in for the auto-renewal consent.
    for terms in ({}, {"auto_renew_accepted": False}, {"terms_accepted": True}):
        response = client.post(url, json=dict(body, **terms), headers=headers)
        assert response.status_code == 409 and response.json()["code"] == "terms_required"
    assert stripe.calls == []

    response = client.post(url, json=dict(body, auto_renew_accepted=True), headers=headers)
    assert response.status_code == 200, response.text
    session_id = response.json()["session_id"]
    params = stripe.calls[-1][1]
    assert stripe.calls[-1][0] == "/v1/checkout/sessions"
    assert (params["metadata[auto_renew_accepted]"], params["metadata[terms_version]"],
            params["subscription_data[metadata][auto_renew_accepted]"]) == ("true", VERSION, "true")
    last = org.acceptances()[-1]
    assert (last["context"], last["auto_renew_accepted"], last["stripe_checkout_session_id"],
            last["actor_binding_id"]) == ("checkout", True, session_id, binding)

    # A newer policy version voids the old acceptance: a fresh explicit one is required.
    monkeypatch.setenv(studio_legal.TERMS_VERSION_ENV, "2027-01-update")
    calls = len(stripe.calls)
    response = client.post(url, json=dict(body, auto_renew_accepted=True), headers=headers)
    assert response.status_code == 409 and len(stripe.calls) == calls


def test_disclaimer_receipt_is_bound_to_signer_and_org_and_replays_once(org, client):
    accept = "/api/studio/legal/accept"
    status = "/api/studio/legal/status"
    headers = {"X-Org-Id": str(org.id), "X-Actor-Binding-Id": str(uuid.uuid4())}
    signature = {"version": "trial-v1", "signed_name": "Taylor Lee",
                 "signed_at": "2026-12-14T12:00:00Z"}
    body = {"terms_accepted": True, "disclaimer": signature}
    assert client.post(accept, json=body, headers={"X-Org-Id": str(org.id)}).status_code == 400
    response = client.post(accept, json=body, headers=headers)
    assert response.status_code == 201, response.text
    record = response.json()
    receipt = record["receipt"]
    assert receipt == {"terms_version": VERSION, "disclaimer_version": "trial-v1",
                       "signed_name": "Taylor Lee", "accepted_at": record["accepted_at"],
                       "receipt_id": record["acceptance_id"]}
    assert client.post(accept, json=body, headers=headers).json() == record
    assert len(org.acceptances()) == 1
    assert org.q("SELECT signed_at FROM studio_terms_acceptances WHERE acceptance_id = %s",
                 (receipt["receipt_id"],))[0]["signed_at"] == datetime(
                     2026, 12, 14, 12, tzinfo=timezone.utc)

    plain = client.post(accept, json={"terms_accepted": True}, headers=headers)
    assert plain.status_code == 201 and "receipt" not in plain.json()
    assert plain.json()["acceptance_id"] != receipt["receipt_id"]
    fresh = TestClient(client.app)
    restored = fresh.get(status, headers=headers)
    assert restored.headers["cache-control"] == "no-store"
    assert restored.json()["receipt"] == receipt
    assert restored.json()["needs_acceptance"] is False
    for key in headers:
        other = {**headers, key: str(uuid.uuid4())}
        result = fresh.get(status, headers=other).json()
        assert result["receipt"] is None and result["needs_acceptance"] is True


def test_terms_acceptance_table_refuses_checkout_without_auto_renew(org):
    from psycopg.errors import CheckViolation

    insert = ("INSERT INTO studio_terms_acceptances (principal_kind, principal_id, terms_version, "
              "privacy_version, context, auto_renew_accepted, ip_hash) "
              "VALUES (%s, %s, %s, %s, %s, %s, %s)")
    bad = [
        ("org", str(org.id), VERSION, VERSION, "checkout", False, None),
        ("tenant", str(org.id), VERSION, VERSION, "signup", False, None),
        ("org", "", VERSION, VERSION, "signup", False, None),
        ("org", str(org.id), "", VERSION, "signup", False, None),
        ("org", str(org.id), VERSION, VERSION, "renewal", False, None),
        ("org", str(org.id), VERSION, VERSION, "signup", False, "203.0.113.9"),
    ]
    for params in bad:
        with pytest.raises(CheckViolation):
            with org.conn.transaction():
                org.conn.execute(insert, params)
    org.conn.commit()
    assert org.acceptances() == []


def test_latest_acceptance_is_the_newest_row_for_that_binding_only(org):
    mine, theirs = uuid.uuid4(), uuid.uuid4()
    with pytest.raises(ValueError):  # refused before any SQL
        studio_legal.latest_acceptance(None, principal_kind="org", principal_id=str(org.id),
                                       actor_binding_id=None)
    assert studio_legal.latest_acceptance(org.conn, principal_kind="org",
                                          principal_id=str(org.id), actor_binding_id=mine) is None
    now = datetime.now(timezone.utc).replace(microsecond=0)
    for binding, version, at in ((mine, "2025-01-old", now - timedelta(days=2)),
                                 (mine, VERSION, now - timedelta(days=1)),
                                 (theirs, "2027-01-newer", now)):
        org.q("INSERT INTO studio_terms_acceptances (principal_kind, principal_id, "
              "actor_binding_id, terms_version, privacy_version, context, accepted_at) "
              "VALUES ('org', %s, %s, %s, %s, 'signup', %s)",
              (str(org.id), binding, version, version, at))
    latest = studio_legal.latest_acceptance(org.conn, principal_kind="org",
                                            principal_id=str(org.id), actor_binding_id=mine)
    assert latest == {"terms_version": VERSION, "privacy_version": VERSION,
                      "accepted_at": (now - timedelta(days=1)).isoformat()}
    assert studio_legal.latest_acceptance(
        org.conn, principal_kind="org", principal_id=str(org.id),
        actor_binding_id=theirs)["terms_version"] == "2027-01-newer"
    assert studio_legal.latest_acceptance(
        org.conn, principal_kind="org", principal_id=str(uuid.uuid4()),
        actor_binding_id=mine) is None


def test_webhook_lifecycle_replay_and_payload_mismatch(org):
    org.q("INSERT INTO studio_accounts (org_id, stripe_customer) VALUES (%s, %s)",
          (org.id, org.customer))
    session = {"object": "checkout.session", "mode": "subscription", "customer": org.customer,
               "subscription": org.subscription, "payment_status": "paid",
               "metadata": {"org_id": str(org.id), "plan": "studio_usage"}}
    body = event("checkout.session.completed", session)
    raw, header = signed(body)
    live = {"webhook_secret": WEBHOOK_SECRET, "http": org.stripe, "api_key": KEY}
    status, reply = billing.handle_webhook_event(org.conn, raw, header, **live)
    assert (status, reply["status"]) == (200, "active")
    before = org.account()
    assert (before["plan"], before["stripe_subscription_id"]) == ("studio_usage", org.subscription)

    assert billing.handle_webhook_event(org.conn, raw, header, **live) == (
        200, {"duplicate": True})
    assert org.account() == before  # exact replay: zero side effects
    tampered = json.dumps(dict(body, livemode=False), separators=(",", ":")).encode()
    assert org.webhook("x", {}, raw=tampered) == (409, {"detail": "event payload mismatch"})
    assert org.account() == before

    period_end = int(time.time()) + 30 * 86400
    stale = dict(id=f"sub_{uuid.uuid4().hex}", customer=org.customer, status="canceled")
    assert org.webhook("customer.subscription.deleted", stale)[1]["ignored"] is True
    updated = {"id": org.subscription, "customer": org.customer, "status": "past_due",
               "items": {"data": [{"price": {"id": "price_byok_test"},
                                   "current_period_end": period_end}]}}
    assert org.webhook("customer.subscription.updated", updated)[1]["status"] == "past_due"
    after = org.account()
    assert (after["status"], after["plan"]) == ("past_due", "studio_byok")
    assert int(after["period_end"].timestamp()) == period_end
    assert org.webhook("charge.refunded", {"customer": org.customer}) == (
        200, {"received": True, "ignored": True, "reason": "unhandled type"})


def test_new_subscription_deleted_before_completion_never_activates(org):
    # The row still names an older canceled X when the new subscription A is
    # deleted; A's later paid completion or invoice must never activate.
    org.q("INSERT INTO studio_accounts (org_id, plan, status, stripe_customer, "
          "stripe_subscription_id) VALUES (%s, 'studio_usage', 'canceled', %s, %s)",
          (org.id, org.customer, f"sub_{uuid.uuid4().hex}"))
    org.stripe.subscriptions[org.subscription] = "canceled"
    deleted = {"id": org.subscription, "customer": org.customer, "status": "canceled"}
    assert org.webhook("customer.subscription.deleted", deleted)[1]["status"] == "canceled"
    assert org.account()["stripe_subscription_id"] == org.subscription
    session = {"mode": "subscription", "customer": org.customer, "subscription": org.subscription,
               "payment_status": "paid", "metadata": {"org_id": str(org.id),
                                                      "plan": "studio_usage"}}
    paid = {"customer": org.customer, "subscription": org.subscription,
            "billing_reason": "subscription_create"}
    for kind, obj in (("checkout.session.completed", session), ("invoice.paid", paid),
                      ("customer.subscription.updated", dict(deleted, status="active"))):
        assert org.webhook(kind, obj)[0] == 200 and org.account()["status"] == "canceled"
    # Backstop: even if Stripe answered active, an update never revives the
    # recorded subscription once canceled (main's deleted(X), stale updated(X)).
    org.stripe.subscriptions[org.subscription] = "active"
    assert org.webhook("customer.subscription.updated", dict(deleted, status="active"))[1][
        "status"] == "canceled"
    org.stripe.subscriptions[org.subscription] = "canceled"
    # Stripe liveness alone also refuses: inactive on a canceled subscription stays inactive.
    org.q("UPDATE studio_accounts SET status = 'inactive' WHERE org_id = %s", (org.id,))
    for kind, obj in (("checkout.session.completed", session), ("invoice.paid", paid),
                      ("customer.subscription.updated", dict(deleted, status="active"))):
        assert org.webhook(kind, obj)[1]["status"] == "inactive"
    assert org.account()["status"] == "inactive"
    assert billing.check_usage_turn_allowed(org.conn, org.id).reason == billing.SUBSCRIPTION_INACTIVE
    # A returning customer (paid before) records a pre-reservation ACH session's
    # subscription unbound; active with its first invoice open never activates.
    ach = f"sub_{uuid.uuid4().hex}"
    org.stripe.invoices[ach] = "open"
    for kind, obj in (("checkout.session.completed",
                       dict(session, subscription=ach, payment_status="unpaid")),
                      ("customer.subscription.updated", dict(deleted, id=ach, status="active"))):
        assert org.webhook(kind, obj)[1]["status"] == "inactive"
    assert org.account()["stripe_subscription_id"] == ach
    # An ended other subscription binds only while a reservation still awaits
    # its completion: an expired reservation (past the skew) is not awaiting.
    # Inside the skew (expired 240 s ago, skew 300 s) it still awaits and binds.
    bound = org.account()["stripe_subscription_id"]
    for expires, binds in ((int(time.time()) - billing.CHECKOUT_SKEW_S - 5, False),
                           (int(time.time()) - billing.CHECKOUT_SKEW_S + 60, True),
                           (int(time.time()) + billing.CHECKOUT_TTL_S, True)):
        other = {"id": f"sub_{uuid.uuid4().hex}", "customer": org.customer, "status": "canceled"}
        org.q("UPDATE studio_accounts SET status = 'inactive', checkout_attempt = 'a1', "
              "checkout_expires = %s WHERE org_id = %s", (expires, org.id))
        assert ("status" if binds else "ignored") in org.webhook(
            "customer.subscription.deleted", other)[1]
        bound = other["id"] if binds else bound
        account = org.account()
        assert (account["status"], account["stripe_subscription_id"]) == (
            "canceled" if binds else "inactive", bound)


def test_liveness_read_failure_answers_503_and_redelivery_activates(org, monkeypatch):
    org.q("INSERT INTO studio_accounts (org_id, stripe_customer) VALUES (%s, %s)",
          (org.id, org.customer))
    paid = {"customer": org.customer, "subscription": org.subscription,
            "billing_reason": "subscription_create"}
    evt = f"evt_{uuid.uuid4().hex}"

    def down(method, url, **kwargs):
        raise TimeoutError()

    for http in (down, lambda *a, **k: _Response(500, {"error": {"type": "api_error"}})):
        assert org.webhook("invoice.paid", paid, event_id=evt, http=http)[0] == 503
        assert org.q("SELECT 1 FROM stripe_events WHERE event_id = %s", (evt,)) == []
        assert org.account()["status"] == "inactive"
    assert org.webhook("invoice.paid", paid, event_id=evt)[1]["status"] == "active"
    # invoice.paid recorded the subscription, so its deletion is never ignored.
    assert org.account()["stripe_subscription_id"] == org.subscription
    deleted = {"id": org.subscription, "customer": org.customer, "status": "canceled"}
    assert org.webhook("customer.subscription.deleted", deleted)[1]["status"] == "canceled"
    # A canceled account paying a new live subscription activates and records it.
    renewed = f"sub_{uuid.uuid4().hex}"
    assert org.webhook("invoice.paid", dict(paid, subscription=renewed))[1]["status"] == "active"
    assert org.account()["stripe_subscription_id"] == renewed
    # A recorded event is answered before any Stripe read.
    reads = len(org.stripe.reads)
    assert org.webhook("invoice.paid", paid, event_id=evt) == (200, {"duplicate": True})
    assert len(org.stripe.reads) == reads
    # One deadline bounds every pre-transaction read: each read's timeouts
    # shrink to the time left, and past it the event answers 503 unrecorded.
    clock, seen = [1000.0], []

    def slow(method, url, **kwargs):
        seen.append(kwargs["timeout"])
        clock[0] += 6.0
        return org.stripe(method, url, **kwargs)

    monkeypatch.setattr(billing, "_monotonic", lambda: clock[0])
    cycle = dict(paid, subscription=renewed, id=f"in_{uuid.uuid4().hex}",
                 billing_reason="subscription_cycle", lines={"data": [], "has_more": True})
    org.stripe.lines_page = 1
    org.stripe.serve_lines(cycle["id"], [{"invoice_item": f"ii_{n}"} for n in range(5)])
    late = f"evt_{uuid.uuid4().hex}"
    before = org.account()
    assert org.webhook("invoice.paid", cycle, event_id=late, http=slow)[0] == 503
    assert seen == [(3.05, 10.0), (3.05, 9.0), (3.0, 3.0)]
    assert org.q("SELECT 1 FROM stripe_events WHERE event_id = %s", (late,)) == []
    assert org.account() == before


def test_usage_gate_blocks_until_paid_caps_month_one_and_raises_after_second_invoice(org):
    # A pre-reservation session on an inactive account binds its subscription.
    org.q("INSERT INTO studio_accounts (org_id, stripe_customer, stripe_subscription_id) "
          "VALUES (%s, %s, %s)", (org.id, org.customer, f"sub_{uuid.uuid4().hex}"))
    session = {"mode": "subscription", "customer": org.customer, "subscription": org.subscription,
               "payment_status": "unpaid", "metadata": {"org_id": str(org.id),
                                                        "plan": "studio_usage"}}
    assert org.webhook("checkout.session.completed", session)[1]["status"] == "inactive"
    assert org.account()["stripe_subscription_id"] == org.subscription
    # Stripe reports ACH active while the first payment processes: never activates.
    updated = {"id": org.subscription, "customer": org.customer, "status": "active"}
    org.stripe.invoices[org.subscription] = "open"
    assert org.webhook("customer.subscription.updated", updated)[1]["status"] == "inactive"
    assert billing.check_usage_turn_allowed(org.conn, org.id).reason == billing.SUBSCRIPTION_INACTIVE

    invoice = {"customer": org.customer, "subscription": org.subscription,
               "billing_reason": "subscription_create",
               "lines": {"data": [{"period": {"end": int(time.time()) + 86400}}]}}
    # The first debit fails: past_due, yet never paid, so no update promotes it,
    # whether Stripe marked the invoice uncollectible or reports it paid early.
    assert org.webhook("invoice.payment_failed", invoice)[1]["status"] == "past_due"
    for latest in ("uncollectible", "paid"):
        org.stripe.invoices[org.subscription] = latest
        assert org.webhook("customer.subscription.updated", updated)[1]["status"] == "past_due"
    assert org.webhook("invoice.paid", invoice)[1] == {
        "received": True, "status": "active", "counted": True}
    gate = billing.check_usage_turn_allowed(org.conn, org.id)
    assert (gate.allowed, gate.ceiling_usd, gate.headroom_usd) == (True, D("50.00"), D("50.00"))

    org.usage("30.000000", "19.960000")
    gate = billing.check_usage_turn_allowed(org.conn, org.id)
    assert (gate.allowed, gate.reason) == (False, billing.MONTHLY_CEILING_REACHED)
    assert gate.used_usd == D("49.96")

    org.webhook("invoice.paid", dict(invoice, billing_reason="subscription_cycle"))
    gate = billing.check_usage_turn_allowed(org.conn, org.id)
    assert (gate.allowed, gate.ceiling_usd, gate.headroom_usd) == (True, D("200.00"), D("150.04"))

    assert org.webhook("invoice.payment_failed", invoice)[1]["status"] == "past_due"
    gate = billing.check_usage_turn_allowed(org.conn, org.id)
    assert (gate.allowed, gate.reason, gate.headroom_usd) == (False, billing.ACCOUNT_PAST_DUE, D("0"))
    # Paid before, but the failed renewal was marked uncollectible: still past_due.
    org.stripe.invoices[org.subscription] = "uncollectible"
    assert org.webhook("customer.subscription.updated", updated)[1]["status"] == "past_due"
    # Live, latest invoice settled, paid before, no checkout bound: the update promotes.
    org.stripe.invoices[org.subscription] = "paid"
    assert org.webhook("customer.subscription.updated", updated)[1]["status"] == "active"
    assert org.webhook("invoice.payment_failed", invoice)[1]["status"] == "past_due"
    cycle = dict(invoice, billing_reason="subscription_cycle")
    assert org.webhook("invoice.paid", cycle)[1]["status"] == "active"


def test_sync_usage_grant_offsets_previous_month_and_counts_holds_once(org):
    from leaf_platform import studio_credits as credits

    principal = ("org", str(org.id))
    assert not billing.sync_usage_grant(org.conn, org.id).allowed
    assert not org.q("SELECT 1 FROM studio_credit_accounts WHERE principal_id = %s", (str(org.id),))
    org.activate()
    assert billing.sync_usage_grant(org.conn, org.id).headroom_usd == D("50")
    first = credits.reserve(org.conn, principal, turn_ref=uuid.uuid4().hex)
    credits.settle(org.conn, first.hold_id, usage_usd=D("45"))
    assert billing.sync_usage_grant(org.conn, org.id).headroom_usd == D("5")
    org.q("UPDATE studio_usage_events SET created_at = now() - interval '40 days' "
          "WHERE turn_ref = %s", (first.turn_ref,))
    assert billing.sync_usage_grant(org.conn, org.id).headroom_usd == D("50")
    second = credits.reserve(org.conn, principal, turn_ref=uuid.uuid4().hex, max_hold_usd=D("4"))
    assert billing.sync_usage_grant(org.conn, org.id).headroom_usd == D("46")
    credits.settle(org.conn, second.hold_id, usage_usd=D("3"))
    assert credits.reserve(org.conn, principal, turn_ref=uuid.uuid4().hex).amount_usd == D("47")


def test_legacy_full_hold_excluded_from_usage_and_invoice_claims(org):
    from leaf_platform import studio_credits as credits

    org.activate()
    stripe = FakeStripe()
    org.usage("50")
    # Simulate a legacy estimate in the lifetime settlement and usage event.
    org.q("UPDATE studio_usage_events SET source = 'full_hold' WHERE principal_id = %s",
          (str(org.id),))
    org.q("UPDATE studio_credit_accounts SET settled_usd = 50 WHERE principal_id = %s",
          (str(org.id),))
    org.usage("1.25")
    summary = billing.account_summary(org.conn, org.id)
    assert D(summary["month_spent_usd"]) == D(summary["unbilled_usd"]) == D("1.25")
    gate = billing.sync_usage_grant(org.conn, org.id)
    assert gate.allowed and gate.headroom_usd == D("48.75")
    hold = credits.reserve(org.conn, ("org", str(org.id)), turn_ref=uuid.uuid4().hex)
    assert hold.amount_usd == D("48.75")
    credits.settle(org.conn, hold.hold_id, usage_usd=None)
    assert billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe, api_key=KEY) is None
    assert not stripe.calls
    org.usage("19")
    result = billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe, api_key=KEY)
    assert result["amount_cents"] == 2025
    org.usage("2")
    org.webhook("invoice.upcoming", {"customer": org.customer, "subscription": org.subscription,
                                    "period_end": 1893456000}, http=stripe)
    assert stripe.calls[-1][1]["amount"] == "200"
    rows = org.q("SELECT usd, invoiced_window_id FROM studio_usage_events "
                 "WHERE principal_id = %s AND source = 'full_hold' ORDER BY usd", (str(org.id),))
    assert [(row["usd"], row["invoiced_window_id"]) for row in rows] == [(0, None), (50, None)]


@pytest.mark.parametrize("renewal", [False, True])
def test_pending_invoice_with_legacy_estimate_waits_for_review(org, renewal, caplog):
    org.activate()
    stripe = FakeStripe()
    org.usage("21")
    if renewal:
        upcoming = {"customer": org.customer, "subscription": org.subscription,
                    "period_end": 1893456000}
        event_id = f"evt_{uuid.uuid4().hex}"
        stripe.fail["/v1/invoiceitems"] = 500
        assert org.webhook("invoice.upcoming", upcoming, event_id=event_id, http=stripe)[0] == 503
    else:
        stripe.fail["/pay"] = 503
        with pytest.raises(billing.StripeUnavailable):
            billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe, api_key=KEY)
        org.q("UPDATE studio_usage_invoices SET created_at = now() - interval '10 minutes' "
              "WHERE org_id = %s", (org.id,))
    org.q("UPDATE studio_usage_events SET source = 'full_hold' WHERE principal_id = %s",
          (str(org.id),))
    stripe.fail.clear()
    before = len(stripe.calls)
    if renewal:
        org.webhook("invoice.upcoming", upcoming, event_id=event_id, http=stripe)
    else:
        assert billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe, api_key=KEY) is None
    assert len(stripe.calls) == before and org.windows()[0]["status"] == "pending"
    assert "needs review" in caplog.text


def test_threshold_invoice_claims_once_under_concurrency(org):
    org.activate()
    stripe = FakeStripe()
    org.usage("19.990000")
    assert billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe, api_key=KEY) is None
    assert stripe.calls == [] and org.windows() == []
    org.usage("0.004000", "0.016000")

    barrier = threading.Barrier(2)
    results = []

    def run():
        conn = org.connect()
        barrier.wait()
        results.append(billing.maybe_invoice_unbilled_usage(conn, org.id, http=stripe, api_key=KEY))

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    paid = [result for result in results if result is not None]
    assert len(results) == 2 and len(paid) == 1
    window = f"{org.id}:1"
    assert paid[0]["invoice_window_id"] == window and paid[0]["status"] == "paid"
    assert (paid[0]["amount_usd"], paid[0]["amount_cents"]) == ("20.010000", 2001)
    assert stripe.paths() == ["/v1/invoices", "/v1/invoiceitems",
                              f"/v1/invoices/{paid[0]['stripe_invoice_id']}/pay"]
    assert [key for _path, _params, key in stripe.calls] == [
        f"{window}:invoice", f"{window}:item", f"{window}:pay"]
    assert stripe.calls[0][1]["metadata[invoice_window_id]"] == window
    assert stripe.calls[1][1] == {
        "customer": org.customer, "invoice": paid[0]["stripe_invoice_id"], "amount": "2001",
        "currency": "usd", "description": "Leaf Automation Studio API usage",
        "metadata[invoice_window_id]": window}
    account = org.account()
    # A paid usage invoice never advances the subscription tier.
    assert (account["subscription_paid_count"], account["next_invoice_window_seq"]) == (1, 2)
    assert [(w["status"], w["amount_usd"]) for w in org.windows()] == [("paid", D("20.010000"))]
    assert org.unbilled() == 0
    assert billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe, api_key=KEY) is None
    assert len(stripe.calls) == 3


@pytest.mark.parametrize("error", [  # every 402 but code "missing" is a payment failure
    {"type": "card_error"},
    {"type": "invalid_request_error", "code": "invoice_payment_intent_requires_action"},
    {"type": "invalid_request_error", "code": "billing_invalid_mandate"},
    {"type": "card_error", "code": "missing"}])
def test_declined_usage_invoice_sets_past_due_and_blocks_turns(org, error):
    with pytest.raises(billing.StripeCardDeclined):
        billing._stripe_post("/v1/invoices/in_x/pay", [], api_key=KEY,
                             http=lambda *_a, **_k: _Response(402, {"error": error}))
    org.activate()
    stripe = FakeStripe()
    stripe.fail["/pay"] = (402, {"error": error})
    org.usage("25.000000")
    result = billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe, api_key=KEY)
    assert result["status"] == "failed"
    assert org.account()["status"] == "past_due"
    assert org.windows()[0]["status"] == "failed"
    assert billing.check_usage_turn_allowed(org.conn, org.id).reason == billing.ACCOUNT_PAST_DUE
    renewal = {"id": f"in_{uuid.uuid4().hex}", "customer": org.customer,
               "subscription": org.subscription, "billing_reason": "subscription_cycle"}
    assert org.webhook("invoice.paid", renewal)[0] == 200  # never clears a failed usage invoice
    assert org.account()["status"] == "past_due"
    session = {"mode": "subscription", "customer": org.customer, "subscription": org.subscription,
               "payment_status": "paid", "metadata": {"org_id": str(org.id),
                                                      "plan": "studio_usage"}}
    # A paid checkout never clears past_due, neither the stored status nor a
    # failed usage invoice behind an account another path set back to inactive.
    assert org.webhook("checkout.session.completed", session)[1]["status"] == "past_due"
    assert org.account()["status"] == "past_due"
    org.q("UPDATE studio_accounts SET status = 'inactive' WHERE org_id = %s", (org.id,))
    assert org.webhook("checkout.session.completed", session)[1]["status"] == "past_due"
    assert org.account()["status"] == "past_due"


def _no_card_on_pay(stripe):
    def http(method, url, **kwargs):
        if url.endswith("/pay"):
            return _Response(402, {"error": {"type": "invalid_request_error", "code": "missing"}})
        return stripe(method, url, **kwargs)
    return http


def test_usage_invoice_charges_the_card_checkout_left_on_the_subscription(org, caplog):
    # Checkout stores the card only as the SUBSCRIPTION's default payment
    # method (Stripe TEST probe 12-16): /pay with none is 402 code "missing".
    org.q("INSERT INTO studio_accounts (org_id, stripe_customer) VALUES (%s, %s)",
          (org.id, org.customer))
    stripe, card = org.stripe, "pm_" + org.subscription[4:]
    session = {"mode": "subscription", "customer": org.customer, "subscription": org.subscription,
               "payment_status": "paid", "metadata": {"org_id": str(org.id), "plan": "studio_usage"}}
    stripe.fail[f"/v1/customers/{org.customer}"] = 500  # the best-effort copy never fails it
    assert org.webhook("checkout.session.completed", session) == (
        200, {"received": True, "status": "active"})
    assert stripe.customer_pm == {}
    del stripe.fail[f"/v1/customers/{org.customer}"]
    assert org.webhook("checkout.session.completed", session)[1]["status"] == "active"
    assert stripe.customer_pm == {org.customer: card} and stripe.calls[-1][1] == {
        "invoice_settings[default_payment_method]": card}
    stripe.customer_pm[org.customer] = "pm_chosen"  # a default the customer set is kept
    posts = len(stripe.calls)
    assert org.webhook("checkout.session.completed", session)[1]["status"] == "active"
    assert stripe.customer_pm[org.customer] == "pm_chosen" and len(stripe.calls) == posts
    # Usage resolves the subscription's card itself, whatever the customer holds.
    stripe.customer_pm.clear()
    org.usage("25.000000")
    result = billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe, api_key=KEY)
    assert result["status"] == "paid" and org.account()["status"] == "active"
    created = [p for path, p, _k in stripe.calls if path == "/v1/invoices"]
    assert created[-1]["default_payment_method"] == card and stripe.calls[-1][1] == {}
    # Cross-org: a recorded subscription of another customer never lends its card.
    foreign = f"sub_{uuid.uuid4().hex}"
    org.q("UPDATE studio_accounts SET stripe_subscription_id = %s WHERE org_id = %s",
          (foreign, org.id))
    posts = len(stripe.calls)
    org.usage("21.000000")
    caplog.set_level(logging.ERROR, logger=billing.__name__)
    assert billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe, api_key=KEY) is None
    assert len(stripe.calls) == posts and "does not belong" in caplog.text
    # No card anywhere: nothing created or charged, window pending, account active.
    org.q("UPDATE studio_accounts SET stripe_subscription_id = %s WHERE org_id = %s",
          (org.subscription, org.id))
    stripe.sub_pm[org.subscription] = None
    aged = ("UPDATE studio_usage_invoices SET created_at = now() - interval '10 minutes' "
            "WHERE org_id = %s AND status = 'pending'")
    org.q(aged, (org.id,))
    assert billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe, api_key=KEY) is None
    assert len(stripe.calls) == posts and "no payment method" in caplog.text
    second = f"{org.id}:2"
    windows = lambda: {w["invoice_window_id"]: w for w in org.windows()}  # noqa: E731
    assert (windows()[second]["status"], windows()[second]["stripe_invoice_id"]) == ("pending", None)
    # Customer default as the fallback. A 402 "missing" after a card was
    # resolved is a collection failure (failed, past_due), never a pending
    # window no webhook settles; recovery then pays it.
    stripe.customer_pm[org.customer] = "pm_customer"
    org.q(aged, (org.id,))
    result = billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=_no_card_on_pay(stripe),
                                                  api_key=KEY)
    created = [p for path, p, _k in stripe.calls if path == "/v1/invoices"]
    assert result["status"] == "failed" and created[-1]["default_payment_method"] == "pm_customer"
    assert (windows()[second]["status"], windows()[second]["stripe_invoice_id"]) == (
        "failed", result["stripe_invoice_id"])
    assert org.account()["status"] == "past_due"
    org.q("UPDATE studio_accounts SET subscription_paid_count = 1 WHERE org_id = %s", (org.id,))
    result = billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe, api_key=KEY)
    assert (result["status"], stripe.calls[-1][2]) == ("paid", f"{second}:pay:pm_customer")
    assert [w["status"] for w in windows().values()] == ["paid", "paid"]
    assert org.account()["status"] == "active" and all(foreign[4:] not in str(c) for c in stripe.calls)
    assert billing.check_usage_turn_allowed(org.conn, org.id).reason != billing.ACCOUNT_PAST_DUE


def test_failed_usage_window_with_open_invoice_recovers_on_the_next_pass(org, caplog):
    # A card resolved (the customer default) but Stripe answered 402
    # "missing": the window fails and the account goes past_due at once.
    org.activate()
    stripe = org.stripe
    org.usage("25.000000")
    stripe.sub_pm[org.subscription] = None
    stripe.customer_pm[org.customer] = "pm_gone"
    result = billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=_no_card_on_pay(stripe),
                                                  api_key=KEY)
    invoice, window = result["stripe_invoice_id"], f"{org.id}:1"
    assert result["status"] == "failed" and org.account()["status"] == "past_due"
    stripe.objects[invoice].update(status="open", default_payment_method=None)
    stripe.customer_pm.clear()
    run = lambda: billing.maybe_invoice_unbilled_usage(  # noqa: E731
        org.conn, org.id, http=stripe, api_key=KEY)
    caplog.set_level(logging.ERROR, logger=billing.__name__)
    posts = len(stripe.calls)
    assert run() is None and len(stripe.calls) == posts and "not retried" in caplog.text  # no card
    # A canceled or inactive account is never recovered, by a pass or a webhook.
    stripe.sub_pm[org.subscription] = "pm_new"
    for status in ("canceled", "inactive"):
        org.q("UPDATE studio_accounts SET status = %s WHERE org_id = %s", (status, org.id))
        assert run() is None
        assert org.webhook("customer.updated", {"id": org.customer})[1]["ignored"] is True
    assert len(stripe.calls) == posts
    org.q("UPDATE studio_accounts SET status = 'past_due' WHERE org_id = %s", (org.id,))
    # A decline keeps it failed and records the card on the invoice: that
    # card is never tried again, even after its idempotency key expires.
    stripe.sub_pm[org.subscription] = "pm_declined"
    stripe.fail["/pay"] = 402
    assert run()["status"] == "failed"
    assert stripe.calls[-2] == (f"/v1/invoices/{invoice}/pay", {"payment_method": "pm_declined"},
                                f"{window}:pay:pm_declined")
    del stripe.fail["/pay"]
    stripe.expire_keys()
    posts = len(stripe.calls)
    assert run() is None and len(stripe.calls) == posts
    assert (org.windows()[0]["status"], org.account()["status"]) == ("failed", "past_due")
    # A card added in the portal recovers after the webhook commits and unlocks.
    stripe.sub_pm[org.subscription] = "pm_new"
    attached = {"id": "pm_new", "object": "payment_method", "customer": org.customer}
    assert org.webhook("payment_method.attached", attached)[1]["recovery"] is True
    assert stripe.calls[-1][2] == f"{window}:pay:pm_new"
    assert [w["status"] for w in org.windows()] == ["paid"] and org.account()["status"] == "active"
    assert billing.check_usage_turn_allowed(org.conn, org.id).allowed is True
    assert org.webhook("payment_method.attached", attached)[1]["ignored"] is True
    # A recovery /pay that answers open (processing) leaves the window failed;
    # its invoice.paid settles it and unlocks with no subscription event.
    stripe.fail["/pay"] = 402
    org.usage("21.000000")
    second = run()
    assert second["status"] == "failed" and org.account()["status"] == "past_due"
    del stripe.fail["/pay"]
    stripe.pay_status = "open"
    updated = {"id": org.subscription, "customer": org.customer, "status": "active"}
    assert org.webhook("customer.subscription.updated", updated)[1]["status"] == "past_due"
    assert stripe.calls[-2][2] == f"{second['invoice_window_id']}:pay:pm_new"
    assert org.account()["status"] == "past_due"
    paid = {"id": second["stripe_invoice_id"], "customer": org.customer, "billing_reason": "manual",
            "metadata": {"invoice_window_id": second["invoice_window_id"]}}
    assert org.webhook("invoice.paid", paid)[1] == {
        "received": True, "status": "active", "counted": False, "window_paid": True}
    assert [w["status"] for w in org.windows()] == ["paid", "paid"]


def test_recover_locked_accounts_touches_only_past_due_orgs(org, make_org, caplog):
    stripe = org.stripe

    def locked(status, invoice_status="open", meta=None):
        org_id, tag = make_org(name=f"Studio billing {uuid.uuid4().hex[:10]}").org_id, uuid.uuid4().hex
        window, invoice = f"{org_id}:1", f"in_{tag}"
        org.q("INSERT INTO studio_accounts (org_id, plan, status, stripe_customer, "
              "stripe_subscription_id, subscription_paid_count) VALUES (%s, 'studio_usage', %s, "
              "%s, %s, 1)", (org_id, status, f"cus_{tag}", f"sub_{tag}"))
        org.q("INSERT INTO studio_usage_invoices (invoice_window_id, org_id, amount_usd, status, "
              "stripe_invoice_id) VALUES (%s, %s, 1, 'failed', %s)", (window, org_id, invoice))
        stripe.objects[invoice] = {"id": invoice, "customer": f"cus_{tag}", "status": invoice_status,
                                   "created": 0, "metadata": {"invoice_window_id": meta or window}}
        return org_id, invoice

    # Payable, canceled, inactive, already paid in Stripe, invoice of another window.
    rows = [locked("past_due"), locked("canceled"), locked("inactive"),
            locked("past_due", "paid"), locked("past_due", meta="other")]
    orgs = [org_id for org_id, _invoice in rows]
    caplog.set_level(logging.ERROR, logger=billing.__name__)
    results = billing.recover_locked_accounts(org.conn, 10, org_ids=orgs, http=stripe, api_key=KEY)
    assert {r["org_id"]: r["status"] for r in results} == {
        str(orgs[0]): "paid", str(orgs[3]): "paid", str(orgs[4]): None}
    assert [p for p, _q, _k in stripe.calls] == [f"/v1/invoices/{rows[0][1]}/pay"]
    assert [org.q("SELECT a.status, w.status AS window FROM studio_accounts a JOIN "
                  "studio_usage_invoices w USING (org_id) WHERE org_id = %s", (o,))[0]
            for o in orgs] == [{"status": a, "window": w} for a, w in (
                ("active", "paid"), ("canceled", "failed"), ("inactive", "failed"),
                ("active", "paid"), ("past_due", "failed"))]
    assert "does not match failed window" in caplog.text
    assert len(billing.recover_locked_accounts(org.conn, 1, org_ids=orgs, http=stripe,
                                               api_key=KEY)) == 1  # bounded
    with pytest.raises(ValueError):
        billing.recover_locked_accounts(org.conn, 0, http=stripe, api_key=KEY)


def test_one_recovery_trigger_settles_every_failed_window_and_unlocks_after_the_last(org):
    org.activate()
    stripe, card, ids = org.stripe, "pm_" + org.subscription[4:], {}
    inv = lambda n: f"in_{org.subscription[4:]}{n}"  # noqa: E731
    for n, invoice_status in ((1, "open"), (2, "open"), (3, "draft")):
        window = ids[n] = f"{org.id}:{n}"
        stripe.objects[inv(n)] = {"customer": org.customer, "status": invoice_status,
                                  "metadata": {"invoice_window_id": window}}
        org.q("INSERT INTO studio_usage_invoices (invoice_window_id, org_id, amount_usd, status, "
              "stripe_invoice_id) VALUES (%s, %s, 5, 'failed', %s)", (window, org.id, inv(n)))
    org.q("UPDATE studio_accounts SET status = 'past_due' WHERE org_id = %s", (org.id,))
    state = lambda: ([w["status"] for w in org.windows()], org.account()["status"])  # noqa: E731
    pays = lambda: [k for p, _q, k in stripe.calls if p.endswith("/pay")]  # noqa: E731
    # Backfill: window 1 pays, window 2 declines; the bad card is never charged
    # on window 3 (recorded there instead) and the account stays locked.
    stripe.fail[f"{inv(2)}/pay"] = 402
    assert billing.recover_locked_accounts(org.conn, 1, org_ids=[org.id], http=stripe, api_key=KEY
                                           ) == [{"org_id": str(org.id), "status": "failed"}]
    assert pays() == [f"{ids[1]}:pay:{card}", f"{ids[2]}:pay:{card}"]
    assert state() == (["paid", "failed", "failed"], "past_due")
    assert stripe.objects[inv(3)]["metadata"][billing._TRIED_METHODS_META] == card
    del stripe.fail[f"{inv(2)}/pay"]
    calls = len(stripe.calls)  # the same card again: nothing charged, still locked
    assert org.webhook("customer.updated", {"id": org.customer})[1]["recovery"] is True
    assert len(stripe.calls) == calls and state()[1] == "past_due"
    # A new card: ONE trigger pays windows 2 and 3, window 1 never again, then unlocks.
    stripe.sub_pm[org.subscription] = "pm_new"
    attached = {"id": "pm_new", "object": "payment_method", "customer": org.customer}
    assert org.webhook("payment_method.attached", attached)[1]["recovery"] is True
    assert pays()[2:] == [f"{ids[2]}:pay:pm_new", f"{ids[3]}:pay:pm_new"]
    assert state() == (["paid", "paid", "paid"], "active")


def test_open_usage_invoice_stays_pending_until_the_webhook_settles_it(org, make_org):
    org.activate()
    stripe = FakeStripe()
    stripe.pay_status = "open"
    org.usage("22.000000")
    result = billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe, api_key=KEY)
    window = f"{org.id}:1"
    assert (result["status"], result["invoice_window_id"]) == ("pending", window)
    rows = org.windows()
    assert [(w["status"], w["stripe_invoice_id"]) for w in rows] == [
        ("pending", result["stripe_invoice_id"])]
    assert rows[0]["stripe_invoice_item_id"].startswith("ii_")
    account = org.account()
    assert (account["status"], account["subscription_paid_count"]) == ("active", 1)
    assert billing.check_usage_turn_allowed(org.conn, org.id).allowed is True

    failed = {"id": result["stripe_invoice_id"], "customer": org.customer,
              "billing_reason": "manual", "metadata": {"invoice_window_id": window}}
    assert org.webhook("invoice.payment_failed", failed)[1]["status"] == "past_due"
    assert [w["status"] for w in org.windows()] == ["failed"]

    for seq, pay_status in ((2, "uncollectible"), (3, "void")):
        org.q("UPDATE studio_accounts SET status = 'active' WHERE org_id = %s", (org.id,))
        stripe.pay_status = pay_status
        org.usage("23.000000")
        result = billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe, api_key=KEY)
        assert (result["status"], result["invoice_window_id"]) == ("failed", f"{org.id}:{seq}")
        assert [w["status"] for w in org.windows()] == ["failed"] * seq
        assert org.account()["status"] == "past_due"

    # A threshold invoice marked uncollectible is a write-off, not a void:
    # every window stays failed with its usage stamped, and the account stays
    # past_due until the operator voids the invoice (which forgives it).
    rows = org.windows()
    usage_invoice = {"customer": org.customer, "billing_reason": "manual"}
    for row in rows:
        meta = {"invoice_window_id": row["invoice_window_id"]}
        assert org.webhook("invoice.marked_uncollectible", dict(
            usage_invoice, id=row["stripe_invoice_id"], metadata=meta))[1]["ignored"] is True
    assert [w["status"] for w in org.windows()] == ["failed"] * 3 and org.unbilled() == 0
    assert org.account()["status"] == "past_due"
    # A void in a revision chain is an edit, not a forgive: it changes nothing.
    # Stripe voids the original itself when a revision is finalized; the
    # revision's payment settles the same window and its usage is billed once.
    revision = f"in_{uuid.uuid4().hex}"
    original = dict(usage_invoice, id=rows[0]["stripe_invoice_id"], latest_revision=revision,
                    metadata={"invoice_window_id": rows[0]["invoice_window_id"]})
    assert org.webhook("invoice.voided", original)[1]["ignored"] is True
    assert [w["status"] for w in org.windows()] == ["failed"] * 3
    revised = dict(original, id=revision, latest_revision=None,
                   from_invoice={"action": "revision", "invoice": original["id"]})
    assert org.webhook("invoice.paid", revised)[1]["window_paid"] is True
    assert [w["status"] for w in org.windows()] == ["paid", "failed", "failed"]
    assert org.unbilled() == 0

    # Operator decision 2026-12-16: a manual void FORGIVES the window (never
    # re-billed). The window is matched by its id and this org, never by the
    # recorded invoice id: another org's window and invoice forgive nothing.
    other = make_org(name=f"Studio billing {uuid.uuid4().hex[:10]}").org_id
    foreign, foreign_invoice = f"{other}:1", f"in_{uuid.uuid4().hex}"
    org.q("INSERT INTO studio_accounts (org_id, stripe_customer) VALUES (%s, %s)",
          (other, f"cus_{uuid.uuid4().hex}"))
    org.q("INSERT INTO studio_usage_invoices (invoice_window_id, org_id, amount_usd, status, "
          "stripe_invoice_id) VALUES (%s, %s, 1, 'failed', %s)", (foreign, other, foreign_invoice))
    cross = dict(usage_invoice, id=foreign_invoice, metadata={"invoice_window_id": foreign})
    assert org.webhook("invoice.voided", cross)[1]["forgiven"] == 0
    assert org.q("SELECT status FROM studio_usage_invoices WHERE invoice_window_id = %s",
                 (foreign,)) == [{"status": "failed"}]
    w1, w2 = rows[1], rows[2]
    updated = {"id": org.subscription, "customer": org.customer, "status": "active"}

    def void(row):
        return dict(usage_invoice, id=row["stripe_invoice_id"],
                    metadata={"invoice_window_id": row["invoice_window_id"]})

    # Voiding a revision R of W1's invoice (from_invoice set, latest_revision
    # null: the live end of its chain) is the operator forgiving W1, though
    # W1 still records the original invoice id. A window still failed keeps
    # past_due, and an update cannot clear it.
    w1_revision = dict(void(w1), id=f"in_{uuid.uuid4().hex}",
                       from_invoice={"action": "revision", "invoice": w1["stripe_invoice_id"]})
    assert org.webhook("invoice.voided", w1_revision)[1] == {
        "received": True, "status": "past_due", "forgiven": 1}
    assert org.account()["status"] == "past_due"
    assert org.webhook("customer.subscription.updated", updated)[1]["status"] == "past_due"
    # A forgiving void that clears the last failed window runs the liveness
    # gate itself: Stripe reports the subscription not live, or live with its
    # latest invoice unsettled, or the subscription read fails (503,
    # unrecorded): the account stays past_due. No subscription.updated is
    # ever needed to unlock it.
    org.stripe.subscriptions[org.subscription] = "past_due"
    assert org.webhook("invoice.voided", void(w2))[1] == {
        "received": True, "status": "past_due", "forgiven": 1}
    org.stripe.subscriptions[org.subscription] = "active"
    org.q("UPDATE studio_usage_invoices SET status = 'failed' WHERE invoice_window_id = %s",
          (w2["invoice_window_id"],))
    org.stripe.invoices[org.subscription] = "open"
    assert org.webhook("invoice.voided", void(w2))[1] == {
        "received": True, "status": "past_due", "forgiven": 1}
    org.stripe.invoices[org.subscription] = "paid"
    org.q("UPDATE studio_usage_invoices SET status = 'failed' WHERE invoice_window_id = %s",
          (w2["invoice_window_id"],))

    def subscription_read_down(method, url, **kwargs):
        if method == "GET" and "/v1/subscriptions/" in url:
            return _Response(500, {"error": {"type": "api_error"}})
        return org.stripe(method, url, **kwargs)

    evt = f"evt_{uuid.uuid4().hex}"
    assert org.webhook("invoice.voided", void(w2), event_id=evt,
                       http=subscription_read_down)[0] == 503
    assert org.q("SELECT 1 FROM stripe_events WHERE event_id = %s", (evt,)) == []
    assert [w["status"] for w in org.windows()] == ["paid", "forgiven", "failed"]
    # Live, latest invoice settled, paid before, no failed window left: the
    # forgiving void itself returns past_due to active.
    assert org.webhook("invoice.voided", void(w2), event_id=evt)[1] == {
        "received": True, "status": "active", "forgiven": 1}
    assert org.webhook("invoice.voided", void(w2))[1]["forgiven"] == 0  # replayed void
    assert org.account()["status"] == "active"
    assert [w["status"] for w in org.windows()] == ["paid", "forgiven", "forgiven"]
    assert [(w["stripe_invoice_id"], w["stripe_invoice_item_id"]) for w in org.windows()] == [
        (r["stripe_invoice_id"], r["stripe_invoice_item_id"]) for r in rows]
    stamped = org.q("SELECT invoiced_window_id AS w, count(*) AS n FROM studio_usage_events "
                    "WHERE principal_id = %s GROUP BY 1 ORDER BY 1", (str(org.id),))
    assert stamped == [{"w": r["invoice_window_id"], "n": 1} for r in rows]
    assert org.unbilled() == 0
    assert billing.check_usage_turn_allowed(org.conn, org.id).reason != billing.ACCOUNT_PAST_DUE

    # The next threshold invoice bills only new usage, the next renewal bills
    # nothing, and a forgiven window is never resumed or re-sent, even past
    # the resume age.
    stripe.pay_status = "paid"
    org.usage("24.000000")
    result = billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe, api_key=KEY)
    assert (result["status"], result["amount_usd"], result["invoice_window_id"]) == (
        "paid", "24.000000", f"{org.id}:4")
    org.q("UPDATE studio_usage_invoices SET created_at = created_at - interval '25 hours' "
          "WHERE org_id = %s", (org.id,))
    sent = len(stripe.calls)
    assert billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe, api_key=KEY) is None
    upcoming = {"object": "invoice", "customer": org.customer, "subscription": org.subscription,
                "period_end": 1893456000}
    assert org.webhook("invoice.upcoming", upcoming, http=stripe) == (
        200, {"received": True, "attached": False})
    assert len(stripe.calls) == sent
    assert [w["status"] for w in org.windows()] == ["paid", "forgiven", "forgiven", "paid"]
    # A forgiven window is terminal: a late decline for the void invoice is
    # moot, a paid event never settles it, and even a decline whose Stripe
    # read is stale (open) leaves it forgiven.
    org.stripe.invoice_status[w1["stripe_invoice_id"]] = "void"
    decline = dict(void(w1))
    assert org.webhook("invoice.payment_failed", decline)[1] == {
        "received": True, "ignored": True, "reason": "invoice already void"}
    assert org.account()["status"] == "active"
    assert org.webhook("invoice.paid", void(w1))[1]["window_paid"] is False
    org.stripe.invoice_status[w1["stripe_invoice_id"]] = "open"
    assert org.webhook("invoice.payment_failed", decline)[1]["status"] == "past_due"
    assert [w["status"] for w in org.windows()] == ["paid", "forgiven", "forgiven", "paid"]
    assert org.q("SELECT status FROM studio_usage_invoices WHERE invoice_window_id = %s",
                 (foreign,)) == [{"status": "failed"}]
    # A forgiving void on a live subscription never activates an account that
    # never paid a subscription invoice (past_due after a failed first
    # payment), nor an inactive or canceled one.
    for seq, (status, paid_count) in enumerate(
            (("past_due", 0), ("inactive", 0), ("canceled", 1)), start=90):
        org.q("UPDATE studio_accounts SET status = %s, subscription_paid_count = %s "
              "WHERE org_id = %s", (status, paid_count, org.id))
        window, invoice = f"{org.id}:{seq}", f"in_{uuid.uuid4().hex}"
        org.q("INSERT INTO studio_usage_invoices (invoice_window_id, org_id, amount_usd, "
              "status, stripe_invoice_id) VALUES (%s, %s, 1, 'failed', %s)",
              (window, org.id, invoice))
        assert org.webhook("invoice.voided", dict(
            usage_invoice, id=invoice, metadata={"invoice_window_id": window}))[1] == {
            "received": True, "status": status, "forgiven": 1}
        assert org.account()["status"] == status
    # Readiness pins this CHECK by token membership, so the pin holds on the
    # live (post-0150) constraint and on the pre-0150 one: a widening never
    # makes a running image fail assert_schema_current at startup.
    from leaf_platform import db

    contract = db._REQUIRED_CONSTRAINTS["studio_usage_invoices_status_check"]
    live_def = org.q("SELECT pg_get_constraintdef(oid) AS d FROM pg_constraint "
                     "WHERE conname = 'studio_usage_invoices_status_check' "
                     "AND conrelid = 'studio_usage_invoices'::regclass")[0]["d"]
    narrow_def = live_def.replace(", 'forgiven'::text", "")
    assert "'forgiven'" in live_def and "'forgiven'" not in narrow_def
    for definition in (live_def, narrow_def):
        assert all(db._catalog_fragment_matches(fragment, definition)
                   for fragment in contract["definition_fragments"]), definition


def test_interrupted_usage_invoice_resumes_with_same_keys(org):
    org.activate()
    stripe = FakeStripe()
    stripe.fail["/pay"] = 503
    org.usage("21.500000")
    with pytest.raises(billing.StripeUnavailable):
        billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe, api_key=KEY)
    assert [w["status"] for w in org.windows()] == ["pending"]
    assert billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe, api_key=KEY) is None
    assert len(stripe.calls) == 3  # a fresh pending window belongs to a caller in flight

    # A zero-dollar review marker must not block a fully measured window.
    org.q("INSERT INTO studio_usage_events (event_id, principal_kind, principal_id, turn_ref, "
          "usd, source, payer, invoiced_window_id) VALUES (%s, 'org', %s, %s, 0, 'full_hold', "
          "'leaf_usage', %s)", (uuid.uuid4(), str(org.id), uuid.uuid4().hex, f"{org.id}:1"))
    del stripe.fail["/pay"]
    org.q("UPDATE studio_usage_invoices SET created_at = now() - interval '10 minutes' "
          "WHERE org_id = %s", (org.id,))
    result = billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe, api_key=KEY)
    assert result["status"] == "paid" and result["invoice_window_id"] == f"{org.id}:1"
    # The resume adopts the draft invoice and its item Stripe already holds
    # (listed by metadata) and only pays, with the same key.
    keys = [key for _path, _params, key in stripe.calls]
    assert keys == keys[:3] + [f"{org.id}:1:pay"]
    assert (len(stripe.creates("/v1/invoices")), len(stripe.creates("/v1/invoiceitems"))) == (1, 1)
    assert org.account()["subscription_paid_count"] == 1
    assert [w["status"] for w in org.windows()] == ["paid"]


@pytest.mark.parametrize("stripe_status, expected", [
    ("open", "pending"), ("uncollectible", "pending"), ("paid", "paid"), ("void", "forgiven"),
    (None, "pending")])  # None: the invoice read fails
def test_recorded_usage_invoice_past_24h_reconciles_and_never_bills_twice(org, stripe_status,
                                                                         expected):
    # A recorded invoice whose ACH payment still processes 25 h later, after
    # Stripe pruned its idempotency keys, plus another $20 of usage: never a
    # second invoice or payment, one read of the recorded invoice only.
    org.activate()
    stripe = FakeStripe()
    stripe.pay_status = "open"
    org.usage("22.000000")
    invoice = billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe,
                                                   api_key=KEY)["stripe_invoice_id"]
    org.q("UPDATE studio_usage_invoices SET created_at = created_at - interval '25 hours' "
          "WHERE org_id = %s", (org.id,))
    stripe.expire_keys()
    org.usage("20.000000")
    if stripe_status is None:
        stripe.invoice_read_status = 500
    else:
        stripe.invoice_status[invoice] = stripe_status
    posts, reads = len(stripe.calls), len(stripe.reads)
    result = billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe, api_key=KEY)
    assert len(stripe.calls) == posts and stripe.reads[reads:] == [f"/v1/invoices/{invoice}"]
    assert [(w["status"], w["stripe_invoice_id"]) for w in org.windows()] == [(expected, invoice)]
    assert (org.unbilled(), org.account()["status"]) == (1, "active")
    if expected == "pending":
        assert result is None
        return
    assert (result["status"], result["invoice_window_id"]) == (expected, f"{org.id}:1")
    # Settled: the new usage bills in its own window.
    stripe.pay_status = "paid"
    assert billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe, api_key=KEY)[
        "invoice_window_id"] == f"{org.id}:2"
    assert len(stripe.creates("/v1/invoices")) == 2 and org.unbilled() == 0


@pytest.mark.parametrize("stripe_status, expected", [
    ("draft", "paid"), ("open", "pending"), ("paid", "paid"), ("void", "forgiven"),
    (None, "pending")])  # None: the invoice list read fails
def test_unrecorded_usage_window_past_24h_adopts_the_stripe_invoice(org, stripe_status, expected):
    # A crash left the window pending with no invoice id recorded; the resume
    # comes after Stripe pruned its keys. The invoice Stripe holds for the
    # window (metadata) is adopted, never duplicated; a draft is only paid.
    org.activate()
    stripe = FakeStripe()
    stripe.fail["/pay"] = 503
    org.usage("21.000000")
    with pytest.raises(billing.StripeUnavailable):
        billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe, api_key=KEY)
    del stripe.fail["/pay"]
    (invoice,), (item,) = stripe.creates("/v1/invoices"), stripe.creates("/v1/invoiceitems")
    if stripe_status is None:
        stripe.list_status = 500
    elif stripe_status != "draft":
        stripe.objects[invoice]["status"] = stripe_status  # Stripe finalized it before the crash
    org.q("UPDATE studio_usage_invoices SET created_at = created_at - interval '25 hours' "
          "WHERE org_id = %s", (org.id,))
    stripe.expire_keys()
    result = billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe, api_key=KEY)
    assert stripe.creates("/v1/invoices") == [invoice] and stripe.creates("/v1/invoiceitems") == [item]
    pays = [path for path in stripe.paths() if path.endswith("/pay")]
    assert pays == [f"/v1/invoices/{invoice}/pay"] * (2 if stripe_status == "draft" else 1)
    recorded = None if stripe_status is None else invoice
    assert [(w["status"], w["stripe_invoice_id"]) for w in org.windows()] == [(expected, recorded)]
    assert result is None if stripe_status is None else result["status"] == expected
    if stripe_status == "draft":
        assert org.windows()[0]["stripe_invoice_item_id"] == item


def test_replayed_renewal_attach_past_24h_adopts_the_item_stripe_holds(org):
    org.activate(paid=2)
    stripe = FakeStripe()
    org.usage("3.000000")
    upcoming = {"object": "invoice", "customer": org.customer, "subscription": org.subscription,
                "period_end": 1893456000}
    raw, header = signed(event("invoice.upcoming", upcoming, f"evt_{uuid.uuid4().hex}"))

    def deliver():
        return billing.handle_webhook_event(org.conn, raw, header, webhook_secret=WEBHOOK_SECRET,
                                            http=stripe, api_key=KEY)

    window = f"{org.id}:renewal:{org.subscription}_1893456000"
    assert deliver() == (200, {"received": True, "attached": window})
    (item,) = stripe.creates("/v1/invoiceitems")
    # The stamp never landed (a crash after Stripe created the item) and the
    # replay arrives after Stripe pruned the key: the item is adopted.
    org.q("UPDATE studio_usage_invoices SET stripe_invoice_item_id = NULL, "
          "created_at = created_at - interval '25 hours' WHERE org_id = %s", (org.id,))
    stripe.expire_keys()
    stripe.list_status = 500
    assert deliver()[0] == 503  # a failed lookup creates nothing
    stripe.list_status = 200
    assert deliver() == (200, {"received": True, "attached": window})
    assert stripe.creates("/v1/invoiceitems") == [item] and len(stripe.calls) == 1
    assert org.windows()[0]["stripe_invoice_item_id"] == item
    assert deliver() == (200, {"duplicate": True})


def test_usage_invoice_paid_webhook_marks_window_once_and_never_counts(org):
    org.activate()
    stripe = FakeStripe()
    stripe.fail["/pay"] = 500
    org.usage("20.000000")
    with pytest.raises(billing.StripeUnavailable):
        billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe, api_key=KEY)
    window = f"{org.id}:1"
    paid = {"id": f"in_{uuid.uuid4().hex}", "customer": org.customer,
            "billing_reason": "manual", "metadata": {"invoice_window_id": window}}
    first = org.webhook("invoice.paid", paid)[1]
    assert (first["window_paid"], first["counted"]) == (True, False)
    again = org.webhook("invoice.paid", paid)[1]  # new event id, same invoice
    assert (again["window_paid"], again["counted"]) == (False, False)
    assert org.account()["subscription_paid_count"] == 1
    assert [w["status"] for w in org.windows()] == ["paid"]
    del stripe.fail["/pay"]
    org.q("UPDATE studio_usage_invoices SET created_at = now() - interval '10 minutes' "
          "WHERE org_id = %s", (org.id,))
    assert billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe, api_key=KEY) is None
    assert org.account()["subscription_paid_count"] == 1


def test_usage_invoice_keeps_month_one_ceiling_until_second_subscription_payment(org):
    session = {"mode": "subscription", "customer": org.customer, "subscription": org.subscription,
               "payment_status": "unpaid", "metadata": {"org_id": str(org.id),
                                                        "plan": "studio_usage"}}
    org.webhook("checkout.session.completed", session)
    first = {"id": f"in_{uuid.uuid4().hex}", "customer": org.customer,
             "subscription": org.subscription, "billing_reason": "subscription_create"}
    assert org.webhook("invoice.paid", first)[1]["counted"] is True
    assert billing.check_usage_turn_allowed(org.conn, org.id).ceiling_usd == D("50.00")

    stripe = FakeStripe()
    org.usage("20.000000")
    result = billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe, api_key=KEY)
    assert (result["status"], result["amount_usd"]) == ("paid", "20.000000")
    usage_paid = {"id": result["stripe_invoice_id"],
                  "customer": org.customer, "billing_reason": "manual",
                  "metadata": {"invoice_window_id": f"{org.id}:1"}}
    assert org.webhook("invoice.paid", usage_paid)[1]["counted"] is False
    gate = billing.check_usage_turn_allowed(org.conn, org.id)
    assert (gate.allowed, gate.ceiling_usd) == (True, D("50.00"))  # still month one
    assert org.account()["subscription_paid_count"] == 1

    no_reason = {"customer": org.customer, "subscription": org.subscription}
    assert org.webhook("invoice.paid", no_reason)[1]["counted"] is False
    assert billing.check_usage_turn_allowed(org.conn, org.id).ceiling_usd == D("50.00")

    # A paid plan-change proration refreshes period_end but never raises the tier.
    proration_end = int(time.time()) + 20 * 86400
    proration = dict(first, id=f"in_{uuid.uuid4().hex}", billing_reason="subscription_update",
                     lines={"data": [{"period": {"end": proration_end}}]})
    reply = org.webhook("invoice.paid", proration)[1]
    assert (reply["counted"], reply["status"]) == (False, "active")
    account = org.account()
    assert account["subscription_paid_count"] == 1
    assert int(account["period_end"].timestamp()) == proration_end
    assert billing.check_usage_turn_allowed(org.conn, org.id).ceiling_usd == D("50.00")

    renewal = dict(first, id=f"in_{uuid.uuid4().hex}", billing_reason="subscription_cycle")
    assert org.webhook("invoice.paid", renewal)[1]["counted"] is True
    gate = billing.check_usage_turn_allowed(org.conn, org.id)
    assert (gate.allowed, gate.ceiling_usd) == (True, D("200.00"))
    assert org.account()["subscription_paid_count"] == 2


def test_paid_usage_invoice_never_clears_failed_renewal_or_activates(org):
    org.activate()
    stripe = FakeStripe()
    stripe.fail["/pay"] = 500
    org.usage("20.000000")
    with pytest.raises(billing.StripeUnavailable):
        billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe, api_key=KEY)
    renewal = {"id": f"in_{uuid.uuid4().hex}", "customer": org.customer,
               "subscription": org.subscription, "billing_reason": "subscription_cycle"}
    assert org.webhook("invoice.payment_failed", renewal)[1]["status"] == "past_due"

    usage_paid = {"id": f"in_{uuid.uuid4().hex}", "customer": org.customer,
                  "billing_reason": "manual", "metadata": {"invoice_window_id": f"{org.id}:1"}}
    reply = org.webhook("invoice.paid", usage_paid)[1]
    assert (reply["status"], reply["window_paid"]) == ("past_due", True)
    account = org.account()
    assert (account["status"], account["subscription_paid_count"]) == ("past_due", 1)
    assert billing.check_usage_turn_allowed(org.conn, org.id).reason == billing.ACCOUNT_PAST_DUE

    org.q("UPDATE studio_accounts SET status = 'inactive' WHERE org_id = %s", (org.id,))
    org.usage("21.000000")
    del stripe.fail["/pay"]
    assert billing.maybe_invoice_unbilled_usage(org.conn, org.id, http=stripe,
                                                api_key=KEY)["status"] == "paid"
    assert org.account()["status"] == "inactive"  # a paid usage invoice activates nothing


def test_invoice_upcoming_attaches_remainder_once_and_retries_failed_attach(org, caplog,
                                                                          make_org):
    org.activate(paid=2)
    stripe = FakeStripe()
    org.usage("3.004000")
    upcoming = {"object": "invoice", "customer": org.customer, "subscription": org.subscription,
                "period_end": 1893456000}
    event_id = f"evt_{uuid.uuid4().hex}"
    raw, header = signed(event("invoice.upcoming", upcoming, event_id))

    stripe.fail["/v1/invoiceitems"] = 500
    status, _ = billing.handle_webhook_event(org.conn, raw, header, webhook_secret=WEBHOOK_SECRET,
                                             http=stripe, api_key=KEY)
    assert status == 503
    window = f"{org.id}:renewal:{org.subscription}_1893456000"
    assert [(w["invoice_window_id"], w["status"], w["stripe_invoice_item_id"])
            for w in org.windows()] == [(window, "pending", None)]
    assert org.unbilled() == 0

    del stripe.fail["/v1/invoiceitems"]
    assert billing.handle_webhook_event(org.conn, raw, header, webhook_secret=WEBHOOK_SECRET,
                                        http=stripe, api_key=KEY) == (
        200, {"received": True, "attached": window})
    assert [key for _path, _params, key in stripe.calls] == [window, window]
    assert stripe.calls[1][1] == {
        "customer": org.customer, "subscription": org.subscription, "amount": "300",
        "currency": "usd", "description": "Leaf Automation Studio API usage",
        "metadata[invoice_window_id]": window}
    assert billing.handle_webhook_event(org.conn, raw, header, webhook_secret=WEBHOOK_SECRET,
                                        http=stripe, api_key=KEY) == (200, {"duplicate": True})
    assert len(stripe.calls) == 2
    assert org.windows()[0]["stripe_invoice_item_id"].startswith("ii_")

    first = {"id": f"in_{uuid.uuid4().hex}", "customer": org.customer,
             "subscription": org.subscription, "billing_reason": "subscription_cycle"}
    assert org.webhook("invoice.paid", first)[0] == 200  # no lines in Stripe: settles nothing
    assert org.stripe.line_reads == [(first["id"], {"limit": 100})]
    assert [w["status"] for w in org.windows()] == ["pending"]
    legacy = {"data": [{"invoice_item": org.windows()[0]["stripe_invoice_item_id"]}]}
    org.webhook("invoice.paid", dict(first, lines=legacy))  # legacy line.invoice_item shape
    assert [w["status"] for w in org.windows()] == ["paid"]
    org.q("UPDATE studio_accounts SET plan = 'studio_byok' WHERE org_id = %s", (org.id,))
    org.usage("4.000000")
    assert org.webhook("invoice.upcoming", dict(upcoming, period_end=1893456001),
                       http=stripe) == (200, {"received": True, "attached": False})
    assert len(stripe.calls) == 2 and org.unbilled() == 1

    # Renewal R carrying usage is declined, then collected on retry: invoice.paid(R)
    # settles the failed window on R's lines and the account leaves past_due.
    org.q("UPDATE studio_accounts SET plan = 'studio_usage' WHERE org_id = %s", (org.id,))
    org.usage("3.000000")
    renew = dict(upcoming, period_end=1893456002)
    assert org.webhook("invoice.upcoming", renew, http=stripe)[1]["attached"]
    item = org.windows()[-1]["stripe_invoice_item_id"]
    cycle = {"id": f"in_{uuid.uuid4().hex}", "customer": org.customer,
             "subscription": org.subscription, "billing_reason": "subscription_cycle"}
    # R's payload omits its lines: they are read from Stripe before the transaction.
    org.stripe.serve_lines(cycle["id"], [{"parent": {"invoice_item_details": {"invoice_item": item}}}])
    assert org.webhook("invoice.payment_failed", cycle)[1]["status"] == "past_due"
    assert [w["status"] for w in org.windows()] == ["paid", "failed"]
    lines = {"data": [{"period": {"end": 1893456002}},
                      {"parent": {"invoice_item_details": {"invoice_item": item}}}]}
    assert org.webhook("invoice.paid", dict(cycle, lines=lines))[1]["status"] == "active"
    assert [w["status"] for w in org.windows()] == ["paid", "paid"]
    assert billing.check_usage_turn_allowed(org.conn, org.id).allowed is True

    # A paid or failed cycle invoice settles only windows on its own lines. R3
    # is declined; upcoming(N+1) attaches W4; R3 is collected. W4 stays pending
    # (its item is on R4) and only R4's own failure fails it.
    def attach(period_end):
        org.usage("2.000000")
        assert org.webhook("invoice.upcoming", dict(upcoming, period_end=period_end),
                           http=stripe)[1]["attached"]
        return org.windows()[-1]

    w3 = attach(1893456003)
    r3 = dict(cycle, id=f"in_{uuid.uuid4().hex}",
              lines={"data": [{"invoice_item": w3["stripe_invoice_item_id"]}], "has_more": False})
    assert org.webhook("invoice.payment_failed", r3)[1]["status"] == "past_due"
    w4 = attach(1893456004)
    assert org.webhook("invoice.payment_failed", r3)[1]["status"] == "past_due"  # R3 retry
    assert [w["status"] for w in org.windows()] == ["paid", "paid", "failed", "pending"]
    assert org.webhook("invoice.paid", r3)[1]["status"] == "active"
    assert [w["status"] for w in org.windows()] == ["paid", "paid", "paid", "pending"]
    r4 = dict(cycle, id=f"in_{uuid.uuid4().hex}",  # line metadata invoice_window_id shape
              lines={"data": [{"metadata": {"invoice_window_id": w4["invoice_window_id"]}}]})
    assert org.webhook("invoice.payment_failed", r4)[1]["status"] == "past_due"
    assert [w["status"] for w in org.windows()] == ["paid", "paid", "paid", "failed"]
    assert org.webhook("invoice.paid", r4)[1]["status"] == "active"
    assert [w["status"] for w in org.windows()] == ["paid", "paid", "paid", "paid"]
    # Truncated lines (has_more) are read in full before the transaction (two
    # per page here): R5's decline fails only W5, found on page 2, never W6
    # (pending, its item rides a later invoice); a malformed line binds nothing.
    org.stripe.lines_page = 2
    w5, w6 = attach(1893456005), attach(1893456006)
    r5 = dict(cycle, id=f"in_{uuid.uuid4().hex}",
              lines={"data": [{"invoice_item": "ii_unlisted"}], "has_more": True})
    org.stripe.serve_lines(r5["id"], [{"invoice_item": "ii_unlisted"}, {"invoice_item": 7},
                                      {"invoice_item": w5["stripe_invoice_item_id"]}])
    with caplog.at_level(logging.WARNING, logger=billing.__name__):
        assert org.webhook("invoice.payment_failed", r5)[1]["status"] == "past_due"
    assert f"incomplete: invoice {r5['id']}" in caplog.text
    page1 = org.stripe.invoice_lines[r5["id"]][1]["id"]
    assert org.stripe.line_reads[-2:] == [(r5["id"], {"limit": 100}),
                                          (r5["id"], {"limit": 100, "starting_after": page1})]
    assert [w["status"] for w in org.windows()] == ["paid"] * 4 + ["failed", "pending"]
    # Its truncated payment settles W5 from page 2 and the account leaves past_due.
    assert org.webhook("invoice.paid", r5)[1]["status"] == "active"
    assert [w["status"] for w in org.windows()] == ["paid"] * 5 + ["pending"]
    # A lines read failure answers 503 before the transaction: no event row, no change.
    org.stripe.lines_status = 500
    evt = f"evt_{uuid.uuid4().hex}"
    r6 = dict(cycle, id=f"in_{uuid.uuid4().hex}", lines={"data": [], "has_more": True})
    org.stripe.serve_lines(r6["id"], [{"invoice_item": w6["stripe_invoice_item_id"]}])
    assert org.webhook("invoice.payment_failed", r6, event_id=evt)[0] == 503
    assert org.q("SELECT 1 FROM stripe_events WHERE event_id = %s", (evt,)) == []
    assert (org.account()["status"], org.windows()[-1]["status"]) == ("active", "pending")
    org.stripe.lines_status = 200
    # Reviewer counterexample: W6's item was swept onto a paid subscription_update
    # invoice U, so W6 stays pending; a later truncated decline of R7 fails only
    # W7, so R7's payment clears past_due (no permanent lockout).
    u = dict(cycle, id=f"in_{uuid.uuid4().hex}", billing_reason="subscription_update",
             lines={"data": [{"invoice_item": w6["stripe_invoice_item_id"]}], "has_more": False})
    assert org.webhook("invoice.paid", u)[1]["counted"] is False
    w7 = attach(1893456007)
    r7 = dict(cycle, id=f"in_{uuid.uuid4().hex}", lines={"data": [], "has_more": True})
    org.stripe.serve_lines(r7["id"], [{"invoice_item": w7["stripe_invoice_item_id"]}])
    assert org.webhook("invoice.payment_failed", r7)[1]["status"] == "past_due"
    assert [w["status"] for w in org.windows()] == ["paid"] * 5 + ["pending", "failed"]
    assert org.webhook("invoice.paid", r7)[1]["status"] == "active"
    assert [w["status"] for w in org.windows()] == ["paid"] * 5 + ["pending", "paid"]
    # Window UPDATEs are org-scoped: another org's window named on this org's
    # lines never fails or settles.
    other_org = make_org(name=f"Studio billing {uuid.uuid4().hex[:10]}").org_id
    foreign = f"{other_org}:renewal:in_{uuid.uuid4().hex}"
    org.q("INSERT INTO studio_accounts (org_id) VALUES (%s)", (other_org,))
    org.q("INSERT INTO studio_usage_invoices (invoice_window_id, org_id, amount_usd, status, "
          "stripe_invoice_item_id) VALUES (%s, %s, 1, 'pending', %s)",
          (foreign, other_org, f"ii_{uuid.uuid4().hex}"))
    cross = dict(cycle, id=f"in_{uuid.uuid4().hex}", lines={"data": [
        {"metadata": {"invoice_window_id": foreign}}], "has_more": False})
    assert org.webhook("invoice.payment_failed", cross)[1]["status"] == "past_due"
    assert org.q("SELECT status FROM studio_usage_invoices WHERE invoice_window_id = %s",
                 (foreign,)) == [{"status": "pending"}]
    org.q("UPDATE studio_usage_invoices SET status = 'failed' WHERE invoice_window_id = %s",
          (foreign,))
    assert org.webhook("invoice.paid", cross)[1]["status"] == "active"
    assert org.q("SELECT status FROM studio_usage_invoices WHERE invoice_window_id = %s",
                 (foreign,)) == [{"status": "failed"}]
    # A failed window whose item sits on another invoice is untouched.
    org.q("INSERT INTO studio_usage_invoices (invoice_window_id, org_id, amount_usd, status, "
          "stripe_invoice_item_id) VALUES (%s, %s, 1, 'failed', %s)",
          (f"{org.id}:renewal:in_elsewhere", org.id, f"ii_{uuid.uuid4().hex}"))
    other = dict(cycle, id=f"in_{uuid.uuid4().hex}",
                 lines={"data": [{"invoice_item": "ii_unrelated"}]})
    assert org.webhook("invoice.paid", other)[1]["status"] == "past_due"
    assert [w["status"] for w in org.windows()] == ["paid"] * 5 + ["pending", "paid", "failed"]
    # A voided invoice forgives the window it failed (forgiven, item kept,
    # usage stamped), never paid. Its subscription's latest invoice is now
    # void, which is settled (forgiven, never collected), and no failed window
    # remains, so the void itself returns past_due to active through the
    # liveness gate: no subscription.updated is needed to unlock a paying
    # customer, and a later update keeps active.
    org.stripe.lines_page = 100
    stale = org.windows()[-1]
    void = dict(cycle, id=f"in_{uuid.uuid4().hex}",
                lines={"data": [{"invoice_item": stale["stripe_invoice_item_id"]}]})
    org.stripe.invoices[org.subscription] = "void"
    assert org.webhook("invoice.voided", void)[1] == {
        "received": True, "status": "active", "forgiven": 1}
    assert [(w["status"], w["stripe_invoice_item_id"]) for w in org.windows()][-1] == (
        "forgiven", stale["stripe_invoice_item_id"])
    updated = {"id": org.subscription, "customer": org.customer, "status": "active"}
    assert org.webhook("customer.subscription.updated", updated)[1]["status"] == "active"
    # Forgiven usage stays stamped and is never billed again: the next renewal
    # bills only new usage, and a replayed upcoming never re-attaches it.
    w8 = attach(1893456008)
    r8 = dict(cycle, id=f"in_{uuid.uuid4().hex}",
              lines={"data": [{"invoice_item": w8["stripe_invoice_item_id"]}]})
    assert org.webhook("invoice.payment_failed", r8)[1]["status"] == "past_due"
    assert org.webhook("invoice.voided", r8)[1] == {
        "received": True, "status": "active", "forgiven": 1}
    assert (org.windows()[-1]["status"], org.windows()[-1]["stripe_invoice_item_id"],
            org.unbilled()) == ("forgiven", w8["stripe_invoice_item_id"], 0)
    sent = len(stripe.calls)
    assert org.webhook("invoice.upcoming", dict(upcoming, period_end=1893456008),
                       http=stripe) == (200, {"received": True, "attached": False})
    assert len(stripe.calls) == sent
    w9 = attach(1893456009)
    assert (w9["amount_usd"], org.unbilled()) == (D("2.000000"), 0)
    # invoice.paid whose lines read fails answers 503 unrecorded; its
    # redelivery settles W9 and leaves past_due (R9 is the latest, paid).
    org.stripe.invoices[org.subscription] = "paid"
    r9 = dict(cycle, id=f"in_{uuid.uuid4().hex}", lines={"data": [], "has_more": True})
    org.stripe.serve_lines(r9["id"], [{"invoice_item": w9["stripe_invoice_item_id"]}])
    evt9 = f"evt_{uuid.uuid4().hex}"
    org.stripe.lines_status = 500
    assert org.webhook("invoice.paid", r9, event_id=evt9)[0] == 503
    assert org.q("SELECT 1 FROM stripe_events WHERE event_id = %s", (evt9,)) == []
    org.stripe.lines_status = 200
    assert org.webhook("invoice.paid", r9, event_id=evt9)[1]["status"] == "active"
    assert org.windows()[-1]["status"] == "paid"
    # A decline redelivered after Stripe collected or voided the invoice is
    # recorded as ignored; an unreadable invoice status answers 503 unrecorded.
    for later in ("paid", "void"):
        org.stripe.invoice_status[r9["id"]] = later
        assert org.webhook("invoice.payment_failed", r9)[1] == {
            "received": True, "ignored": True, "reason": f"invoice already {later}"}
        assert (org.account()["status"], org.windows()[-1]["status"]) == ("active", "paid")
    org.stripe.invoice_read_status = 500
    evt = f"evt_{uuid.uuid4().hex}"
    assert org.webhook("invoice.payment_failed", r9, event_id=evt)[0] == 503
    assert org.q("SELECT 1 FROM stripe_events WHERE event_id = %s", (evt,)) == []
    assert org.account()["status"] == "active"
    org.stripe.invoice_read_status = 200
    # Marked uncollectible: released to pending with its item kept and usage
    # still stamped (never billed twice); Stripe collecting it later settles it.
    w10 = attach(1893456010)
    r10 = dict(cycle, id=f"in_{uuid.uuid4().hex}",
               lines={"data": [{"invoice_item": w10["stripe_invoice_item_id"]}]})
    assert org.webhook("invoice.payment_failed", r10)[1]["status"] == "past_due"
    assert org.webhook("invoice.marked_uncollectible", r10)[1]["released"] == 1
    assert (org.windows()[-1]["status"], org.windows()[-1]["stripe_invoice_item_id"],
            org.unbilled()) == ("pending", w10["stripe_invoice_item_id"], 0)
    org.stripe.invoices[org.subscription] = "uncollectible"
    assert org.webhook("customer.subscription.updated", updated)[1]["status"] == "past_due"
    # A decline delivered after the write-off (Stripe reads R10 uncollectible)
    # keeps past_due but never re-fails W10, so the next paid renewal R11
    # ends active with no lingering failed window.
    org.stripe.invoice_status[r10["id"]] = "uncollectible"
    assert org.webhook("invoice.payment_failed", r10)[1]["status"] == "past_due"
    failed = "SELECT 1 FROM studio_usage_invoices WHERE org_id = %s AND status = 'failed'"
    assert org.windows()[-1]["status"] == "pending" and org.q(failed, (org.id,)) == []
    org.stripe.invoices[org.subscription] = "paid"
    r11 = dict(cycle, id=f"in_{uuid.uuid4().hex}", lines={"data": [], "has_more": False})
    assert org.webhook("invoice.paid", r11)[1]["status"] == "active"
    assert org.q(failed, (org.id,)) == []
    # Stripe collecting R10 later settles W10.
    assert org.webhook("invoice.paid", r10)[1]["status"] == "active"
    assert org.windows()[-1]["status"] == "paid"
    # Releases are org-scoped: a void or write-off on this org's lines never
    # touches another org's window named there, nor another org's usage
    # stamped with a window this org releases.
    w12 = attach(1893456012)

    from leaf_platform import studio_credits

    studio_credits.ensure_account(org.conn, ("org", str(other_org)), granted_usd=D("0"))

    def foreign_usage(window_id):
        org.q("INSERT INTO studio_usage_events (event_id, principal_kind, principal_id, "
              "turn_ref, usd, source, payer, invoiced_window_id) VALUES (%s, 'org', %s, %s, 1, "
              "'turn_usage', 'leaf_usage', %s)",
              (uuid.uuid4(), str(other_org), f"t-{uuid.uuid4().hex}", window_id))

    foreign_usage(foreign)
    foreign_usage(w12["invoice_window_id"])
    r12 = dict(cycle, id=f"in_{uuid.uuid4().hex}", lines={"data": [
        {"invoice_item": w12["stripe_invoice_item_id"]},
        {"metadata": {"invoice_window_id": foreign}}]})
    foreign_row = org.q("SELECT status, stripe_invoice_item_id FROM studio_usage_invoices "
                        "WHERE invoice_window_id = %s", (foreign,))
    assert foreign_row[0]["status"] == "failed"
    assert org.webhook("invoice.payment_failed", r12)[1]["status"] == "past_due"
    assert org.webhook("invoice.marked_uncollectible", r12)[1]["released"] == 1
    assert org.webhook("invoice.voided", r12)[1]["forgiven"] == 1
    assert (org.windows()[-1]["status"], org.windows()[-1]["stripe_invoice_item_id"],
            org.unbilled()) == ("forgiven", w12["stripe_invoice_item_id"], 0)
    # A late decline for the void renewal is moot; one whose Stripe read is
    # stale (open) sets past_due but never moves the forgiven window.
    for late in ("void", "open"):
        org.stripe.invoice_status[r12["id"]] = late
        org.webhook("invoice.payment_failed", r12)
        assert org.windows()[-1]["status"] == "forgiven"
    assert org.q("SELECT status, stripe_invoice_item_id FROM studio_usage_invoices "
                 "WHERE invoice_window_id = %s", (foreign,)) == foreign_row
    assert {r["invoiced_window_id"] for r in org.q(
        "SELECT invoiced_window_id FROM studio_usage_events WHERE principal_id = %s",
        (str(other_org),))} == {foreign, w12["invoice_window_id"]}
    # A void of a revised invoice (latest_revision set) changes nothing. A void
    # of a revision with no later revision (from_invoice set, latest_revision
    # null) is the live end of the chain: it forgives the windows on its own
    # lines and, with no failed window left, returns past_due to active.
    w13 = attach(1893456013)
    r13 = dict(cycle, id=f"in_{uuid.uuid4().hex}",
               lines={"data": [{"invoice_item": w13["stripe_invoice_item_id"]}]})
    assert org.webhook("invoice.payment_failed", r13)[1]["status"] == "past_due"
    unbilled = org.unbilled()
    revised = dict(r13, latest_revision=f"in_{uuid.uuid4().hex}")
    assert org.webhook("invoice.voided", revised)[1]["ignored"] is True
    assert (org.windows()[-1]["status"], org.windows()[-1]["stripe_invoice_item_id"],
            org.unbilled(), org.account()["status"]) == (
        "failed", w13["stripe_invoice_item_id"], unbilled, "past_due")
    tail = dict(r13, id=f"in_{uuid.uuid4().hex}",
                from_invoice={"action": "revision", "invoice": r13["id"]})
    assert org.webhook("invoice.voided", tail)[1] == {
        "received": True, "status": "active", "forgiven": 1}
    assert (org.windows()[-1]["status"], org.windows()[-1]["stripe_invoice_item_id"],
            org.unbilled()) == ("forgiven", w13["stripe_invoice_item_id"], unbilled)


def test_portal_uses_only_the_stored_customer_and_never_creates_one(
        org, client, secrets, monkeypatch):
    stripe = FakeStripe()
    secrets.values[billing.DEFAULT_STRIPE_SECRET_ID] = KEY
    monkeypatch.setattr(billing, "_default_http", stripe)
    url = "/api/studio/billing/portal"
    return_url = "https://studio.leafautomation.ai/?billing=portal"
    headers = {"X-Org-Id": str(org.id)}
    missing = {"code": "no_billing_customer",
               "detail": "No billing account exists for this organization yet."}

    response = client.post(url, json={"return_url": return_url}, headers=headers)  # no row
    assert (response.status_code, response.json()) == (409, missing)
    assert org.account() is None  # the portal never inserts an account
    org.q("INSERT INTO studio_accounts (org_id) VALUES (%s)", (org.id,))  # customer NULL
    response = client.post(url, json={"return_url": return_url}, headers=headers)
    assert (response.status_code, response.json()) == (409, missing)
    assert stripe.calls == [] and org.account()["stripe_customer"] is None

    org.q("UPDATE studio_accounts SET stripe_customer = %s WHERE org_id = %s",
          (org.customer, org.id))
    response = client.post(url, json={"return_url": return_url}, headers=headers)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert set(body) == {"portal_url", "session_id"}
    assert body["portal_url"].startswith("https://billing.stripe.com/")
    assert body["session_id"].startswith("bps_")
    assert stripe.calls == [("/v1/billing_portal/sessions",
                             {"customer": org.customer, "return_url": return_url}, None)]

    monkeypatch.setenv(billing.PORTAL_CONFIG_ENV, "bpc_test_config")
    billing.create_portal_session(org.conn, org.id, return_url=return_url, http=stripe,
                                  api_key=KEY)
    assert stripe.calls[-1][1] == {"customer": org.customer, "return_url": return_url,
                                   "configuration": "bpc_test_config"}
    monkeypatch.delenv(billing.PORTAL_CONFIG_ENV)

    for incomplete in ({"id": "bps_1", "url": "http://billing.stripe.com/x"},
                       {"id": "bps_1"}, {"url": "https://billing.stripe.com/x"}):
        stripe.portal_body = incomplete
        assert client.post(url, json={"return_url": return_url},
                           headers=headers).status_code == 503
    stripe.portal_body = None
    stripe.fail["/v1/billing_portal/sessions"] = 400
    assert client.post(url, json={"return_url": return_url}, headers=headers).status_code == 502
    assert stripe.paths().count("/v1/customers") == 0
    assert org.account()["stripe_customer"] == org.customer


def test_account_route_reports_decimal_strings(org, client):
    org.activate()
    org.usage("1.250000", "0.000100")
    response = client.get("/api/studio/billing/account", headers={"X-Org-Id": str(org.id)})
    assert response.status_code == 200
    body = response.json()
    assert body == {"plan": "studio_usage", "status": "active", "period_end": None,
                    "subscription_paid_count": 1, "ceiling_usd": "50.00",
                    "month_spent_usd": "1.250100", "unbilled_usd": "1.250100"}


# Full Studio trial and paid conversion invariants.
TRIAL_ROOT = "/api/studio/full"
TRIAL_AUTH = {"Authorization": "Bearer signed-in"}


@pytest.fixture(autouse=True)
def _full_studio_open(monkeypatch):
    """These invariants test Full Studio behind its launch gate (studio_full.full_studio_enabled),
    which is closed by default outside staging, development, test and local runtimes."""
    monkeypatch.setenv("LEAF_STUDIO_FULL_ENABLED", "1")


@pytest.fixture
def trial_identity(monkeypatch):
    binding = SimpleNamespace(platform_tenant_id=uuid4(), platform_user_id=uuid4(),
                              binding_id=uuid4())

    def verified(authorization):
        assert authorization == TRIAL_AUTH["Authorization"]
        return binding

    monkeypatch.setattr(deps, "auth_live", lambda: True)
    monkeypatch.setattr(deps, "_verified_identity", verified)
    return binding


def test_only_verified_account_can_start_trial(client, trial_identity, monkeypatch):
    headers = {"X-Actor-Binding-Id": str(trial_identity.binding_id),
               "X-Org-Id": str(trial_identity.platform_tenant_id)}
    assert client.get(TRIAL_ROOT + "/access", headers=headers).status_code == 401
    assert client.post(TRIAL_ROOT + "/activate", headers={"X-Guest-Session": "guest"},
                       json={}).status_code == 401
    assert client.post(TRIAL_ROOT + "/activate", headers=TRIAL_AUTH,
                       json={"plan": "studio_usage"}).status_code == 422
    event = {"event": "paid", "reason": "manual", "request_id": str(uuid4())}
    assert client.post(TRIAL_ROOT + "/events", headers=TRIAL_AUTH, json=event).status_code == 422
    event.update(event="shown", message="never collect this")
    assert client.post(TRIAL_ROOT + "/events", headers=TRIAL_AUTH, json=event).status_code == 422
    monkeypatch.setattr(deps, "auth_live", lambda: False)
    assert client.post(TRIAL_ROOT + "/activate", headers={**headers, **TRIAL_AUTH},
                       json={}).status_code == 401


def test_actor_follows_user_and_tenant_not_binding(client, trial_identity, monkeypatch):
    observed = []

    def read(cur, actor):
        observed.append(actor)
        return full.Access(status="eligible", expires_at=None, dismissed_until=None)

    from contextlib import nullcontext

    monkeypatch.setattr(db, "cursor", nullcontext)
    monkeypatch.setattr(full, "_access", read)
    for change in ({}, {"binding_id": uuid4()}, {"platform_user_id": uuid4()},
                   {"platform_tenant_id": uuid4()}):
        vars(trial_identity).update(change)
        result = client.get(TRIAL_ROOT + "/access", headers={**TRIAL_AUTH, "X-Org-Id": str(uuid4())})
        assert result.status_code == 200
        assert result.headers["cache-control"] == "private, no-store"
        assert observed[-1].org_id == trial_identity.platform_tenant_id
    assert observed[0].subject_digest == observed[1].subject_digest
    assert len({a.subject_digest for a in observed}) == 3


def test_activation_is_atomic_and_expiry_is_final(make_org, client, trial_identity):
    trial_identity.platform_tenant_id = make_org().org_id
    user = trial_identity.platform_user_id
    assert client.get(TRIAL_ROOT + "/access", headers=TRIAL_AUTH).json()["status"] == "eligible"

    def start(_):
        return client.post(TRIAL_ROOT + "/activate", json={}, headers=TRIAL_AUTH).json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(start, range(2))
    assert a == b and a["status"] == "trial"
    remaining = datetime.fromisoformat(a["expires_at"]) - datetime.now(timezone.utc)
    assert timedelta(days=13, hours=23) < remaining <= timedelta(days=14, minutes=1)
    trial_identity.platform_user_id = uuid4()
    assert client.get(TRIAL_ROOT + "/access", headers=TRIAL_AUTH).json()["status"] == "eligible"
    trial_identity.platform_user_id = user
    with db.cursor() as cur:
        assert cur.execute("SELECT * FROM studio_accounts WHERE org_id=%s",
                           (trial_identity.platform_tenant_id,)).fetchone() is None
        cur.execute("UPDATE studio_full_access SET started_at=now()-interval '14 days' "
                    "WHERE org_id=%s", (trial_identity.platform_tenant_id,))
    assert start(0)["status"] == "expired"
    assert client.get(TRIAL_ROOT + "/access", headers=TRIAL_AUTH).json()["status"] == "expired"


def test_dismissal_deduplicates_and_preserves_free_access(client, make_org, trial_identity):
    trial_identity.platform_tenant_id = make_org().org_id
    event = {"event": "irrelevant", "reason": "workflow", "request_id": str(uuid4())}
    for _ in range(2):
        assert client.post(TRIAL_ROOT + "/events", json=event, headers=TRIAL_AUTH).json() == {"accepted": True}
    access = client.get(TRIAL_ROOT + "/access", headers=TRIAL_AUTH).json()
    assert access["status"] == "eligible" and access["dismissed_until"]
    with db.cursor() as cur:
        rows = cur.execute(
            "SELECT * FROM studio_full_events JOIN studio_full_access USING (subject_digest) "
            "WHERE org_id=%s", (trial_identity.platform_tenant_id,),
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["dismissed_until"] == rows[0]["occurred_at"] + timedelta(days=14)
        assert rows[0]["request_digest"] != event["request_id"]


def test_event_cap_per_subject_per_day(client, make_org, trial_identity, monkeypatch):
    org = trial_identity.platform_tenant_id = make_org().org_id
    monkeypatch.setattr(full, "_EVENTS_PER_DAY", 3)

    def post(request_id):
        return client.post(
            TRIAL_ROOT + "/events", headers=TRIAL_AUTH,
            json={"event": "preview", "reason": "manual", "request_id": request_id},
        )

    def count():
        with db.cursor() as cur:
            return cur.execute(
                "SELECT count(*) AS n FROM studio_full_events JOIN studio_full_access "
                "USING (subject_digest) WHERE org_id=%s", (org,),
            ).fetchone()["n"]

    ids = [str(uuid4()) for _ in range(3)]
    for request_id in ids:
        response = post(request_id)
        assert response.status_code == 200 and response.json() == {"accepted": True}
    assert post(str(uuid4())).status_code == 429
    assert count() == 3
    replay = post(ids[0])
    assert replay.status_code == 200 and replay.json() == {"accepted": True}
    with db.cursor() as cur:
        cur.execute(
            "UPDATE studio_full_events SET occurred_at = occurred_at - interval '1 day' "
            "WHERE subject_digest IN (SELECT subject_digest FROM studio_full_access WHERE org_id=%s)",
            (org,),
        )
    assert post(str(uuid4())).status_code == 200
    assert count() == 4


def test_conversion_requires_workspace_payment(client, make_org, trial_identity):
    org = trial_identity.platform_tenant_id = make_org().org_id
    assert client.post(TRIAL_ROOT + "/activate", json={}, headers=TRIAL_AUTH).json()["status"] == "trial"
    with db.cursor() as cur:
        cur.execute("INSERT INTO studio_accounts(org_id,plan,status) "
                    "VALUES (%s,'studio_usage','active')", (org,))
    assert client.get(TRIAL_ROOT + "/access", headers=TRIAL_AUTH).json()["status"] == "paid"
    with db.cursor() as cur:
        sql = "SELECT conversion_observed_at FROM studio_full_access WHERE org_id=%s"
        assert cur.execute(sql, (org,)).fetchone()["conversion_observed_at"] is None
        cur.execute("UPDATE studio_accounts SET subscription_paid_count=1 WHERE org_id=%s", (org,))
    assert client.get(TRIAL_ROOT + "/access", headers=TRIAL_AUTH).json()["status"] == "paid"
    with db.cursor() as cur:
        assert cur.execute(sql, (org,)).fetchone()["conversion_observed_at"] is not None
        cur.execute("UPDATE studio_accounts SET status='past_due' WHERE org_id=%s", (org,))
    assert client.get(TRIAL_ROOT + "/access", headers=TRIAL_AUTH).json()["status"] == "unavailable"


def test_offboard_purges_grant_and_events_without_recreation(client, make_org, trial_identity):
    from leaf_platform.offboard import _delete_identity

    org = trial_identity.platform_tenant_id = make_org().org_id
    event = {"event": "preview", "reason": "manual", "request_id": str(uuid4())}
    assert client.post(TRIAL_ROOT + "/events", headers=TRIAL_AUTH, json=event).status_code == 200
    with db.cursor() as cur:
        cur.execute("UPDATE orgs SET status='offboarding' WHERE org_id=%s", (org,))
        key = cur.execute("SELECT subject_digest FROM studio_full_access WHERE org_id=%s",
                          (org,)).fetchone()["subject_digest"]
        _delete_identity(cur, {"org_id": org})
        assert cur.execute("SELECT 1 FROM studio_full_events WHERE subject_digest=%s",
                           (key,)).fetchone() is None
    assert client.post(TRIAL_ROOT + "/activate", json={}, headers=TRIAL_AUTH).status_code == 403
    assert client.post(TRIAL_ROOT + "/events", json=event, headers=TRIAL_AUTH).status_code == 403


def test_advanced_gate_only_admits_current_entitlements(monkeypatch):
    actor = full.Actor(uuid4(), uuid4(), "a" * 64)
    for status in ("trial", "paid", "expired", "unavailable", "eligible"):
        state = full.Access(status=status, expires_at=None, dismissed_until=None)
        monkeypatch.setattr(full, "access", lambda _: state)
        if status in ("trial", "paid"):
            assert full.require_full_studio(actor) == actor
        else:
            with pytest.raises(HTTPException) as error:
                full.require_full_studio(actor)
            assert error.value.status_code == 403


# Launch gate (leaf-web-demo #4476): Full Studio is closed in production without a database
# touch. These cases need no DATABASE_URL; the connection factory and identity lookup are
# replaced so any database use while the gate is closed fails the test. Each case sets
# LEAF_STUDIO_FULL_ENABLED and LEAF_RUNTIME_ENV itself, overriding the module autouse fixture.
_GATE_EVENT = {"event": "shown", "reason": "manual", "request_id": str(uuid4())}


class _GateReached(Exception):
    """Raised by the patched connection factory when a route reaches the database."""


@pytest.fixture
def gate_app():
    app = FastAPI()
    app.include_router(full.router)
    return app


@pytest.fixture
def gate_no_db(monkeypatch):
    calls = []

    def _pool():
        calls.append(1)
        raise _GateReached("database connection opened")

    def _identity(_authorization):
        calls.append(1)
        raise _GateReached("identity lookup reached the database")

    monkeypatch.setattr(db, "get_pool", _pool)
    monkeypatch.setattr(deps, "_verified_identity", _identity)
    monkeypatch.setenv("LEAF_AUTH_LIVE", "1")
    return calls


@pytest.mark.parametrize("env", [
    {},  # LEAF_RUNTIME_ENV unset: closed (fails closed)
    {"LEAF_RUNTIME_ENV": "production"},
    {"LEAF_RUNTIME_ENV": "staging", "LEAF_STUDIO_FULL_ENABLED": "0"},
    {"LEAF_RUNTIME_ENV": "production", "LEAF_STUDIO_FULL_ENABLED": "yes"},
])
def test_closed_gate_answers_404_without_database(gate_app, gate_no_db, monkeypatch, env):
    monkeypatch.delenv("LEAF_STUDIO_FULL_ENABLED", raising=False)
    monkeypatch.delenv("LEAF_RUNTIME_ENV", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    client = TestClient(gate_app)
    auth = {"Authorization": "Bearer t"}
    assert client.post("/studio/full/activate", json={}, headers=auth).status_code == 404
    assert client.post("/studio/full/events", json=_GATE_EVENT, headers=auth).status_code == 404
    assert client.get("/studio/full/access", headers=auth).status_code == 404
    actor = full.Actor(uuid4(), uuid4(), "digest")
    with pytest.raises(HTTPException) as closed:
        full.require_full_studio(actor)
    assert closed.value.status_code == 404
    assert gate_no_db == []


@pytest.mark.parametrize("flag", ["1", "true"])
def test_enabled_gate_reaches_actor_and_database(gate_app, gate_no_db, monkeypatch, flag):
    monkeypatch.setenv("LEAF_RUNTIME_ENV", "production")
    monkeypatch.setenv("LEAF_STUDIO_FULL_ENABLED", flag)
    client = TestClient(gate_app)
    with pytest.raises(_GateReached, match="identity"):
        client.post("/studio/full/activate", json={}, headers={"Authorization": "Bearer t"})
    gate_app.dependency_overrides[full._actor] = lambda: full.Actor(uuid4(), uuid4(), "digest")
    with pytest.raises(_GateReached, match="database"):
        client.post("/studio/full/activate", json={})
    assert len(gate_no_db) == 2
