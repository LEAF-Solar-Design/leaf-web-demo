"""Studio ticket lifecycle on a disposable PostgreSQL database."""

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace as Payload
from uuid import uuid4

import pytest
from fastapi import HTTPException


def test_durable_queue(monkeypatch):
    dsn = os.getenv("STUDIO_TEST_POSTGRES")
    if not dsn:
        pytest.skip("Requires a disposable STUDIO_TEST_POSTGRES database")
    import psycopg
    from psycopg.rows import dict_row

    import studio_ticket_store as store

    # Give this test its own schema even on a shared test instance.
    schema = "test_tickets_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as setup:
        setup.execute("CREATE SCHEMA " + schema)
        try:
            setup.execute("SET search_path TO " + schema)
            sql = (
                Path(__file__).resolve().parents[2]
                / "platform/migrations/0134_studio_tickets.sql"
            )
            setup.execute(sql.read_text())
            setup.execute(sql.read_text())

            def connect():
                return psycopg.connect(
                    dsn, row_factory=dict_row, options="-csearch_path=" + schema
                )

            monkeypatch.setattr(store, "transaction", connect)
            report = Payload(report="Export fails", request_id=uuid4())
            with ThreadPoolExecutor(max_workers=2) as pool:
                rows = list(pool.map(lambda _: store.create("alice", report), range(2)))
            assert rows[0] == rows[1]
            ticket = rows[0]["id"]
            assert store.inbox("ben") == []

            def change(version, action, **kwargs):
                body = Payload(
                    version=version,
                    action=action,
                    model_dump_json=lambda: "{}",
                    **kwargs,
                )
                return store.advance(ticket, body)["status"]

            def claim(_):
                try:
                    return change(1, "claim")
                except HTTPException as error:
                    return str(error.status_code)

            with ThreadPoolExecutor(max_workers=2) as pool:
                assert sorted(pool.map(claim, range(2))) == ["409", "working"]
            assert (
                change(2, "submit", candidate="a" * 40, submission="PR 1")
                == "submitted"
            )
            assert (
                change(
                    3,
                    "release",
                    candidate="a" * 40,
                    live_sha="b" * 40,
                    evidence="run 1",
                    instructions="Export a drawing",
                )
                == "ready"
            )
            assert store.queue() == []
            assert store.inbox("alice")[0]["instructions"] == "Export a drawing"
            reply = Payload(version=4, worked=False, comment="Still broken")
            with pytest.raises(HTTPException):
                store.feedback("ben", ticket, reply)
            assert store.feedback("alice", ticket, reply)["status"] == "open"
            assert store.queue()[0]["comment"] == "Still broken"
            assert change(5, "claim") == "working"
            assert change(6, "goal", evidence="Major feature") == "goal"
            assert store.goals()[0]["id"] == ticket
            decision = Payload(decision="planned", version=7, note="reviewed")
            assert store.review(ticket, decision)["status"] == "planned"
            assert store.queue() == []
        finally:
            setup.execute("DROP SCHEMA " + schema + " CASCADE")
