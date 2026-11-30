"""正式订单变更历史：按 SO 单号查询与事务明细。

历史行由数据库触发器在事务提交时固化（见 audit.sql），金额和状态的原值、
新值都在提交那一刻冻结，后续改动不会回头改写。这里只负责读取和整理。
"""

from __future__ import annotations

from .db import get_db

LOG_COLUMNS = """
    l.id, l.tx_id, l.order_id, l.order_no, l.change_kind,
    l.amount_before, l.amount_after,
    l.status_before, l.status_after,
    t.committed_at
"""

SELECT_ORDER_BY_NO = """
SELECT o.id, o.order_no, o.store_id, s.name AS store_name, o.amount,
       o.note, o.status, o.created_at, o.submitted_at
FROM orders o
JOIN stores s ON s.id = o.store_id
WHERE upper(o.order_no) = upper(%s)
"""

SELECT_LOG_BY_ORDER_ID = f"""
SELECT {LOG_COLUMNS}
FROM order_change_log l
JOIN order_change_tx t ON t.id = l.tx_id
WHERE l.order_id = %s
ORDER BY t.committed_at, l.tx_id, l.id
"""

SELECT_LOG_BY_ORDER_NO = f"""
SELECT {LOG_COLUMNS}
FROM order_change_log l
JOIN order_change_tx t ON t.id = l.tx_id
WHERE upper(l.order_no) = upper(%s)
ORDER BY t.committed_at, l.tx_id, l.id
"""

SELECT_LOG_BY_ID = f"""
SELECT {LOG_COLUMNS}
FROM order_change_log l
JOIN order_change_tx t ON t.id = l.tx_id
WHERE l.id = %s
"""

SELECT_TX_ROWS = f"""
SELECT {LOG_COLUMNS}
FROM order_change_log l
JOIN order_change_tx t ON t.id = l.tx_id
WHERE l.tx_id = %s
ORDER BY l.order_id
"""


def enabled_at():
    row = get_db().execute(
        "SELECT enabled_at FROM order_audit_config WHERE singleton"
    ).fetchone()
    return row["enabled_at"] if row else None


def search_history(order_no: str) -> dict:
    """按单号查历史；按提交（生效）先后排列。空单号返回空结果。"""
    result = {
        "query": (order_no or "").strip(),
        "order": None,
        "rows": [],
        "error": None,
        "enabled_at": None,
    }
    if not result["query"]:
        result["enabled_at"] = enabled_at()
        return result

    conn = get_db()
    result["enabled_at"] = enabled_at()
    result["order"] = conn.execute(
        SELECT_ORDER_BY_NO, (result["query"],)
    ).fetchone()
    if result["order"] is not None:
        # 按订单 id 取历史：单号被改过时，改名前的历史也不会丢。
        result["rows"] = conn.execute(
            SELECT_LOG_BY_ORDER_ID, (result["order"]["id"],)
        ).fetchall()
    else:
        # 订单已不存在时，仍可按历史里记录的单号查到它当年的变更。
        result["rows"] = conn.execute(
            SELECT_LOG_BY_ORDER_NO, (result["query"],)
        ).fetchall()
    if result["order"] is None and not result["rows"]:
        result["error"] = f"未找到单号 {result['query']} 的订单或变更记录。"
    _attach_tx_size(conn, result["rows"])
    return result


def _attach_tx_size(conn, rows) -> None:
    """给每行标上同一事务一共改了多少笔订单，便于提示“还改了哪些单”。"""
    tx_ids = sorted({row["tx_id"] for row in rows})
    if not tx_ids:
        return
    counts = {
        row["tx_id"]: row["n"]
        for row in conn.execute(
            """
            SELECT tx_id, count(*) AS n
            FROM order_change_log
            WHERE tx_id = ANY(%s)
            GROUP BY tx_id
            """,
            (tx_ids,),
        ).fetchall()
    }
    for row in rows:
        row["tx_size"] = counts.get(row["tx_id"], 1)


def transaction_detail(log_id: int) -> dict | None:
    """点开一条历史：返回该事务改过的所有订单，以及被点开的那一条。"""
    conn = get_db()
    anchor = conn.execute(SELECT_LOG_BY_ID, (log_id,)).fetchone()
    if anchor is None:
        return None
    rows = conn.execute(SELECT_TX_ROWS, (anchor["tx_id"],)).fetchall()
    return {
        "anchor": anchor,
        "tx_id": anchor["tx_id"],
        "committed_at": anchor["committed_at"],
        "rows": rows,
    }
