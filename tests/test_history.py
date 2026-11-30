"""正式订单变更历史：记录、聚合、回滚排除与页面展示。"""

from __future__ import annotations

from tests.conftest import log_rows


def history_page(client, order_no: str, log_id: int | None = None):
    params = {"order_no": order_no}
    if log_id is not None:
        params["log_id"] = log_id
    return client.get("/orders/history", query_string=params)


# ---------------------------------------------------------------------------
# 记录范围
# ---------------------------------------------------------------------------


def test_insert_recorded_once(client, db):
    response = client.post(
        "/orders",
        data={"store_id": "1", "amount": "128.50", "note": "", "action": "draft"},
    )
    assert response.status_code == 302

    rows = db.execute(
        """
        SELECT l.*, t.committed_at
        FROM order_change_log l JOIN order_change_tx t ON t.id = l.tx_id
        WHERE l.order_id = (SELECT id FROM orders ORDER BY id DESC LIMIT 1)
        """
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["change_kind"] == "insert"
    assert rows[0]["amount_before"] is None
    assert str(rows[0]["amount_after"]) == "128.50"
    assert rows[0]["status_before"] is None
    assert rows[0]["status_after"] == "draft"


def test_direct_sql_amount_and_status_change_recorded(db, make_order, order_no):
    order_id = make_order(order_no)
    with db.transaction():
        db.execute(
            "UPDATE orders SET amount = 150, status = 'submitted', submitted_at = now() WHERE id = %s",
            (order_id,),
        )
    rows = log_rows(db, order_no)
    # 新增 + 一次修改。
    assert len(rows) == 2
    update = rows[1]
    assert update["change_kind"] == "update"
    assert str(update["amount_before"]) == "100.00"
    assert str(update["amount_after"]) == "150.00"
    assert update["status_before"] == "draft"
    assert update["status_after"] == "submitted"


def test_note_change_not_recorded(db, make_order, order_no):
    order_id = make_order(order_no)
    with db.transaction():
        db.execute("UPDATE orders SET note = '只改备注' WHERE id = %s", (order_id,))
    assert len(log_rows(db, order_no)) == 1  # 仅新增


def test_insert_then_update_same_tx_is_one_insert_row(db, order_no):
    with db.transaction():
        order_id = db.execute(
            "INSERT INTO orders (order_no, store_id, amount, note, status) "
            "VALUES (%s, 1, 80, '', 'draft') RETURNING id",
            (order_no,),
        ).fetchone()["id"]
        db.execute(
            "UPDATE orders SET order_no = %s, amount = 99, status = 'submitted', "
            "submitted_at = now() WHERE id = %s",
            (order_no + "-A", order_id),
        )
    rows = log_rows(db, order_no + "-A")
    assert len(rows) == 1
    assert rows[0]["change_kind"] == "insert"
    assert str(rows[0]["amount_after"]) == "99.00"
    assert rows[0]["status_after"] == "submitted"


# ---------------------------------------------------------------------------
# 同一事务只列一条：第一次改动前 → 提交后
# ---------------------------------------------------------------------------


def test_multiple_changes_in_one_tx_collapse_to_one_row(db, make_order, order_no):
    order_id = make_order(order_no)
    with db.transaction():
        db.execute("UPDATE orders SET amount = 120 WHERE id = %s", (order_id,))
        db.execute("UPDATE orders SET amount = 130 WHERE id = %s", (order_id,))
        db.execute(
            "UPDATE orders SET amount = 90, status = 'submitted', submitted_at = now() WHERE id = %s",
            (order_id,),
        )
    rows = log_rows(db, order_no)
    assert [r["change_kind"] for r in rows] == ["insert", "update"]
    update = rows[1]
    assert str(update["amount_before"]) == "100.00"
    assert str(update["amount_after"]) == "90.00"
    assert update["status_before"] == "draft"
    assert update["status_after"] == "submitted"


def test_net_zero_revert_of_existing_order_not_listed(db, make_order, order_no):
    order_id = make_order(order_no)
    with db.transaction():
        db.execute("UPDATE orders SET amount = 777 WHERE id = %s", (order_id,))
        db.execute("UPDATE orders SET amount = 100 WHERE id = %s", (order_id,))
    assert len(log_rows(db, order_no)) == 1  # 只有新增


def test_note_plus_reverted_amount_not_listed(db, make_order, order_no):
    order_id = make_order(order_no)
    with db.transaction():
        db.execute("UPDATE orders SET amount = 555, note = 'x' WHERE id = %s", (order_id,))
        db.execute("UPDATE orders SET amount = 100, note = 'y' WHERE id = %s", (order_id,))
    assert len(log_rows(db, order_no)) == 1


def test_status_reverted_but_amount_changed_is_listed(db, make_order, order_no):
    order_id = make_order(order_no)
    with db.transaction():
        db.execute(
            "UPDATE orders SET status = 'submitted', submitted_at = now() WHERE id = %s",
            (order_id,),
        )
        db.execute("UPDATE orders SET status = 'draft', submitted_at = NULL WHERE id = %s", (order_id,))
        db.execute("UPDATE orders SET amount = 101 WHERE id = %s", (order_id,))
    rows = log_rows(db, order_no)
    update = rows[-1]
    assert str(update["amount_before"]) == "100.00"
    assert str(update["amount_after"]) == "101.00"
    assert update["status_before"] == "draft"
    assert update["status_after"] == "draft"


# ---------------------------------------------------------------------------
# 回滚排除
# ---------------------------------------------------------------------------


def test_whole_transaction_rollback_not_recorded(db, make_order, order_no):
    order_id = make_order(order_no)
    try:
        with db.transaction():
            db.execute("UPDATE orders SET amount = 42 WHERE id = %s", (order_id,))
            raise RuntimeError("rollback")
    except RuntimeError:
        pass
    assert len(log_rows(db, order_no)) == 1
    assert db.execute(
        "SELECT amount FROM orders WHERE id = %s", (order_id,)
    ).fetchone()["amount"] == 100


def test_savepoint_rollback_discards_only_that_part(db, make_order, order_no):
    order_id = make_order(order_no)
    with db.transaction():
        db.execute("UPDATE orders SET amount = 120 WHERE id = %s", (order_id,))
        try:
            with db.transaction():
                db.execute("UPDATE orders SET amount = 999 WHERE id = %s", (order_id,))
                raise RuntimeError("sub")
        except RuntimeError:
            pass
    rows = log_rows(db, order_no)
    update = rows[-1]
    assert str(update["amount_before"]) == "100.00"
    assert str(update["amount_after"]) == "120.00"


def test_change_only_in_rolled_back_savepoint_not_recorded(db, make_order, order_no):
    order_id = make_order(order_no)
    try:
        with db.transaction():
            with db.transaction():
                db.execute("UPDATE orders SET amount = 999 WHERE id = %s", (order_id,))
                raise RuntimeError("sub")
    except RuntimeError:
        pass
    assert len(log_rows(db, order_no)) == 1


def test_insert_and_delete_in_same_tx_not_recorded(db, order_no):
    with db.transaction():
        order_id = db.execute(
            "INSERT INTO orders (order_no, store_id, amount, note, status) "
            "VALUES (%s, 1, 10, '', 'draft') RETURNING id",
            (order_no,),
        ).fetchone()["id"]
        db.execute("DELETE FROM orders WHERE id = %s", (order_id,))
    assert log_rows(db, order_no) == []


def test_constraints_immediate_mid_tx_still_one_row(db, make_order, order_no):
    order_id = make_order(order_no)
    with db.transaction():
        db.execute("UPDATE orders SET amount = 120 WHERE id = %s", (order_id,))
        db.execute("SET CONSTRAINTS ALL IMMEDIATE")
        db.execute("UPDATE orders SET amount = 130 WHERE id = %s", (order_id,))
    rows = log_rows(db, order_no)
    assert [r["change_kind"] for r in rows] == ["insert", "update"]
    assert str(rows[1]["amount_before"]) == "100.00"
    assert str(rows[1]["amount_after"]) == "130.00"


# ---------------------------------------------------------------------------
# 同一事务的关联订单
# ---------------------------------------------------------------------------


def test_related_orders_in_same_tx_grouped(app, db, make_order, order_no):
    id_a = make_order(order_no)
    id_b = make_order(order_no + "-B", amount="20.00")
    with db.transaction():
        db.execute("UPDATE orders SET amount = 300 WHERE id = %s", (id_a,))
        db.execute("UPDATE orders SET amount = 30 WHERE id = %s", (id_b,))
    rows = log_rows(db, order_no)
    anchor = rows[-1]
    assert anchor["tx_id"] == log_rows(db, order_no + "-B")[-1]["tx_id"]

    from app import history

    with app.app_context():
        detail = history.transaction_detail(anchor["id"])
    assert detail is not None
    assert {r["order_no"] for r in detail["rows"]} == {order_no, order_no + "-B"}


def test_history_ordered_by_commit_time(client, db, make_order, order_no):
    order_id = make_order(order_no)
    with db.transaction():
        db.execute("UPDATE orders SET amount = 110 WHERE id = %s", (order_id,))
    with db.transaction():
        db.execute("UPDATE orders SET amount = 120 WHERE id = %s", (order_id,))
    rows = log_rows(db, order_no)
    assert [str(r["amount_after"]) for r in rows] == ["100.00", "110.00", "120.00"]


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------


def test_history_page_requires_and_finds_order(client, db, make_order, order_no):
    empty = client.get("/orders/history")
    assert empty.status_code == 200
    assert "订单变更历史" in empty.get_data(as_text=True)

    make_order(order_no)
    response = history_page(client, order_no)
    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert order_no in body
    assert "新增" in body


def test_history_page_shows_before_after_and_tx_detail(client, db, make_order, order_no):
    order_id = make_order(order_no)
    with db.transaction():
        db.execute("UPDATE orders SET amount = 150 WHERE id = %s", (order_id,))
    rows = log_rows(db, order_no)
    response = history_page(client, order_no, log_id=rows[-1]["id"])
    body = response.get_data(as_text=True)
    assert "100.00" in body and "150.00" in body
    assert "同一事务改动的订单" in body
    assert "tx-detail" in body


def test_history_page_unknown_order_no(client):
    response = history_page(client, "SO-DOES-NOT-EXIST")
    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "没有找到记录" in body


def test_history_page_later_changes_do_not_rewrite_earlier(client, db, make_order, order_no):
    order_id = make_order(order_no)
    with db.transaction():
        db.execute("UPDATE orders SET amount = 150 WHERE id = %s", (order_id,))
    first_page = history_page(client, order_no).get_data(as_text=True)
    with db.transaction():
        db.execute("UPDATE orders SET amount = 200 WHERE id = %s", (order_id,))
    second_page = history_page(client, order_no).get_data(as_text=True)
    # 先前那一条仍然显示 100.00 → 150.00。
    assert "100.00" in first_page and "150.00" in first_page
    assert "100.00" in second_page and "150.00" in second_page
    assert "200.00" in second_page


def test_history_page_direct_sql_changes_visible(client, db, order_no):
    with db.transaction():
        db.execute(
            "INSERT INTO orders (order_no, store_id, amount, note, status, submitted_at) "
            "VALUES (%s, 1, 55, '', 'submitted', now())",
            (order_no,),
        )
    body = history_page(client, order_no).get_data(as_text=True)
    assert order_no in body
    assert "55.00" in body


# ---------------------------------------------------------------------------
# 启用时刻与英文单号大小写
# ---------------------------------------------------------------------------


def test_history_only_from_enable_time(db, order_no):
    """审计启用前已存在的示例订单，没有变更时历史为空。"""
    seeded = db.execute(
        "SELECT id, order_no FROM orders WHERE order_no LIKE 'SO%' ORDER BY id LIMIT 1"
    ).fetchone()
    assert seeded is not None
    assert log_rows(db, seeded["order_no"]) == []
    assert db.execute(
        "SELECT enabled_at FROM order_audit_config WHERE singleton"
    ).fetchone()["enabled_at"] is not None


def test_history_lookup_is_case_insensitive(client, make_order, order_no):
    make_order(order_no)
    response = client.get(
        "/orders/history", query_string={"order_no": order_no.lower()}
    )
    body = response.get_data(as_text=True)
    assert make_order.__name__  # no-op, keep fixture
    assert order_no in body


def test_orders_page_embeds_history_search(client, db, make_order, order_no):
    order_id = make_order(order_no)
    with db.transaction():
        db.execute("UPDATE orders SET amount = 175 WHERE id = %s", (order_id,))
    rows = log_rows(db, order_no)

    response = client.get(
        "/orders", query_string={"history_no": order_no, "history_log": rows[-1]["id"]}
    )
    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "按 SO 单号查变更历史" in body
    assert "100.00" in body and "175.00" in body
    assert "同一事务改动的订单" in body
    # 录入表单与订单列表仍在同一页。
    assert "录入正式订单" in body
