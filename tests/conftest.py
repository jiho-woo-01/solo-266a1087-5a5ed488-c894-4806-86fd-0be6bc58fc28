from __future__ import annotations

import tempfile
from pathlib import Path

import pgserver
import pytest

from app import create_app
from app.db import init_db

SEED = 24_000


@pytest.fixture(scope="session")
def pg_server():
    data_dir = Path(tempfile.mkdtemp(prefix="orders-pg-")) / "data"
    server = pgserver.get_server(data_dir, cleanup_mode="delete")
    yield server


@pytest.fixture(scope="session")
def database_url(pg_server) -> str:
    return pg_server.get_uri()


@pytest.fixture(scope="session")
def app(database_url):
    app = create_app(
        {
            "TESTING": True,
            "DATABASE_URL": database_url,
            "SEED_ORDERS": SEED,
            "APP_TIMEZONE": "Asia/Shanghai",
        }
    )
    init_db(app)
    return app


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def db(app):
    from app.db import connect_db

    conn = connect_db(app.config["DATABASE_URL"], app.config["APP_TIMEZONE"])
    yield conn
    conn.close()


def temp_objects(conn) -> list[str]:
    return [
        row["name"]
        for row in conn.execute(
            """
            SELECT relname AS name FROM pg_class
            WHERE relname LIKE 'trial\\_snap\\_%'
            UNION ALL
            SELECT indexname AS name FROM pg_indexes
            WHERE indexname LIKE 'trial\\_snap\\_%'
            """
        ).fetchall()
    ]


# ---------------------------------------------------------------------------
# 变更历史用例的夹具：每个用例用独立的单号，避免共享数据库互相干扰。
# ---------------------------------------------------------------------------

_seq = {"n": 0}


@pytest.fixture()
def order_no():
    _seq["n"] += 1
    return f"TEST-{_seq['n']:06d}"


@pytest.fixture()
def make_order(db):
    """直接插入一笔测试订单（等价于运维直接执行 SQL），返回订单 id。"""

    def _make(order_no: str, amount="100.00", status="draft", store_id=1) -> int:
        submitted_at = "now()" if status == "submitted" else "NULL"
        row = db.execute(
            f"""
            INSERT INTO orders (order_no, store_id, amount, note, status, submitted_at)
            VALUES (%s, %s, %s, '', %s, {submitted_at})
            RETURNING id
            """,
            (order_no, store_id, amount, status),
        ).fetchone()
        return row["id"]

    return _make


def log_rows(db, order_no: str) -> list[dict]:
    """按历史里记录的单号取变更行，按提交先后排列。"""
    return db.execute(
        """
        SELECT l.id, l.tx_id, l.order_id, l.order_no, l.change_kind,
               l.amount_before, l.amount_after, l.status_before, l.status_after,
               t.committed_at
        FROM order_change_log l
        JOIN order_change_tx t ON t.id = l.tx_id
        WHERE upper(l.order_no) = upper(%s)
        ORDER BY t.committed_at, t.id, l.order_id
        """,
        (order_no,),
    ).fetchall()
