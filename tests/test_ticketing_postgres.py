"""Execute the real order statement in isolated, session-local PostgreSQL tables."""

import os
from contextlib import nullcontext
from types import SimpleNamespace

import psycopg
import pytest
from psycopg.rows import dict_row

from app import db


@pytest.fixture
def inventory(monkeypatch):
    url = os.getenv("SRE_TEST_DATABASE_URL")
    if not url:
        pytest.skip("set SRE_TEST_DATABASE_URL for temporary-table SQL tests")
    with psycopg.connect(url, autocommit=True, row_factory=dict_row) as conn:
        conn.execute("SET search_path TO pg_temp")
        conn.execute("CREATE TEMP TABLE events (id int PRIMARY KEY, capacity int, sold int)")
        conn.execute(
            "CREATE TEMP TABLE orders (id serial PRIMARY KEY, event_id int, quantity int, "
            "customer text NOT NULL, created_at timestamptz DEFAULT now())"
        )
        conn.execute("INSERT INTO events VALUES (1, 5, 0)")
        monkeypatch.setattr(db, "_pool", SimpleNamespace(connection=lambda: nullcontext(conn)))
        yield conn


def test_purchase_and_capacity_boundary(inventory):
    order = db.create_order(1, 5, "fixture")
    assert db.get_order(order["id"]) == order
    with pytest.raises(db.SoldOut, match="sold out"):
        db.create_order(1, 1, "late")
    with pytest.raises(db.SoldOut, match="no such event"):
        db.create_order(2, 1, "missing")
    assert inventory.execute("SELECT sold FROM events").fetchone()["sold"] == 5
    assert inventory.execute("SELECT count(*) n FROM orders").fetchone()["n"] == 1


def test_rejected_order_rolls_back_reservation(inventory):
    with pytest.raises(db.DatabaseFault):
        db.create_order(1, 1, None)  # exercise the NOT NULL constraint
    for qty in (-1, 0, 9):
        with pytest.raises(ValueError):
            db.create_order(1, qty, "invalid")
    assert inventory.execute("SELECT sold FROM events").fetchone()["sold"] == 0
    assert db.create_order(1, 5, "next")["quantity"] == 5
