-- 订单变更历史：从启用时起记录订单新增、金额变更和状态变更。
--
-- 由 init_db 在建表、灌入示例订单之后执行，因此示例数据本身不会被记成变更，
-- 只有此后（含网页操作和运维直接执行的 SQL）发生的改动才会进入历史。
--
-- 聚合在事务提交时完成：
--   * 每条改动先写入 order_change_staging，键为 (事务 ID, 订单 ID)，
--     同一事务内同一订单保留第一次改动前的值和最后一次改动后的值；
--   * 延迟约束触发器在提交时把 staging 行固化成 order_change_log，
--     保存点回滚掉的 staging 行随子事务一起消失，不会被固化；
--   * 整笔事务回滚时 staging 与历史都不会留下；
--   * 已有订单在同一事务里改回原值（金额、状态都回到改动前）则不落历史。

CREATE TABLE IF NOT EXISTS order_audit_config (
    singleton   boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    enabled_at  timestamptz NOT NULL DEFAULT clock_timestamp()
);

INSERT INTO order_audit_config (singleton) VALUES (true)
ON CONFLICT (singleton) DO NOTHING;

-- 一次提交的事务一行；xact_id 用于在提交时把 staging 汇总到同一笔事务。
CREATE TABLE IF NOT EXISTS order_change_tx (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    xact_id      xid8 NOT NULL UNIQUE,
    committed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- 已提交的变更历史：每个事务对每笔订单只有一行，值在提交时冻结。
CREATE TABLE IF NOT EXISTS order_change_log (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tx_id          bigint NOT NULL REFERENCES order_change_tx (id) ON DELETE CASCADE,
    order_id       bigint NOT NULL,
    order_no       text NOT NULL,
    change_kind    text NOT NULL CHECK (change_kind IN ('insert', 'update')),
    amount_before  numeric(12, 2),
    amount_after   numeric(12, 2),
    status_before  text,
    status_after   text,
    CONSTRAINT order_change_log_tx_order_uniq UNIQUE (tx_id, order_id)
);

CREATE INDEX IF NOT EXISTS order_change_log_order_idx
    ON order_change_log (order_id, tx_id);

-- 事务内暂存区；提交时由延迟触发器汇总并删除，正常提交后不残留。
CREATE TABLE IF NOT EXISTS order_change_staging (
    xact_id        xid8 NOT NULL,
    order_id       bigint NOT NULL,
    change_kind    text NOT NULL CHECK (change_kind IN ('insert', 'update')),
    amount_before  numeric(12, 2),
    amount_after   numeric(12, 2),
    status_before  text,
    status_after   text,
    first_seen_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT order_change_staging_pk PRIMARY KEY (xact_id, order_id)
);

-- 记录一条改动（同一事务同一订单合并：保留首次改动前的值、刷新改动后的值）。
CREATE OR REPLACE FUNCTION order_audit_stage() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        INSERT INTO order_change_staging
            (xact_id, order_id, change_kind, amount_before, amount_after,
             status_before, status_after)
        VALUES
            (pg_current_xact_id(), NEW.id, 'insert', NULL, NEW.amount,
             NULL, NEW.status)
        ON CONFLICT (xact_id, order_id) DO UPDATE
            SET amount_after = EXCLUDED.amount_after,
                status_after = EXCLUDED.status_after;
    ELSIF TG_OP = 'UPDATE' THEN
        INSERT INTO order_change_staging
            (xact_id, order_id, change_kind, amount_before, amount_after,
             status_before, status_after)
        VALUES
            (pg_current_xact_id(), NEW.id, 'update', OLD.amount, NEW.amount,
             OLD.status, NEW.status)
        ON CONFLICT (xact_id, order_id) DO UPDATE
            SET amount_after = EXCLUDED.amount_after,
                status_after = EXCLUDED.status_after;
    END IF;
    RETURN NEW;
END;
$$;

-- 订单被删除时，同事务内已记录的该单变更一并撤销（新增后又删除不算变更）。
CREATE OR REPLACE FUNCTION order_audit_forget() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    DELETE FROM order_change_staging
     WHERE xact_id = pg_current_xact_id() AND order_id = OLD.id;
    DELETE FROM order_change_log l
     USING order_change_tx t
     WHERE l.tx_id = t.id
       AND t.xact_id = pg_current_xact_id()
       AND l.order_id = OLD.id;
    RETURN NEW;
END;
$$;

-- 提交时把 staging 行固化成历史；可重复执行（已固化过则以历史里的原值为准）。
CREATE OR REPLACE FUNCTION order_audit_finalize() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_kind          text;
    v_amount_before numeric(12, 2);
    v_amount_after  numeric(12, 2);
    v_status_before text;
    v_status_after  text;
    v_log_id        bigint;
    v_log_kind      text;
    v_log_amount    numeric(12, 2);
    v_log_status    text;
    v_tx_id         bigint;
    v_order_no      text;
BEGIN
    SELECT change_kind, amount_before, amount_after, status_before, status_after
      INTO v_kind, v_amount_before, v_amount_after, v_status_before, v_status_after
      FROM order_change_staging
     WHERE xact_id = NEW.xact_id AND order_id = NEW.order_id;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;

    -- 同一事务若已因 SET CONSTRAINTS 提前固化过，沿用最早一次改动前的值和类型。
    SELECT l.id, l.change_kind, l.amount_before, l.status_before
      INTO v_log_id, v_log_kind, v_log_amount, v_log_status
      FROM order_change_log l
      JOIN order_change_tx t ON t.id = l.tx_id
     WHERE t.xact_id = NEW.xact_id AND l.order_id = NEW.order_id;
    IF FOUND THEN
        v_kind := v_log_kind;
        v_amount_before := v_log_amount;
        v_status_before := v_log_status;
    ELSE
        v_log_id := NULL;
    END IF;

    DELETE FROM order_change_staging
     WHERE xact_id = NEW.xact_id AND order_id = NEW.order_id;

    -- 已有订单在同一事务里改回原值：整条不列。
    IF v_kind = 'update'
       AND v_amount_before IS NOT DISTINCT FROM v_amount_after
       AND v_status_before IS NOT DISTINCT FROM v_status_after THEN
        IF v_log_id IS NOT NULL THEN
            DELETE FROM order_change_log WHERE id = v_log_id;
        END IF;
        RETURN NULL;
    END IF;

    -- 订单在提交前又被删除：不留历史。
    SELECT order_no INTO v_order_no FROM orders WHERE id = NEW.order_id;
    IF v_order_no IS NULL THEN
        IF v_log_id IS NOT NULL THEN
            DELETE FROM order_change_log WHERE id = v_log_id;
        END IF;
        RETURN NULL;
    END IF;

    IF v_log_id IS NULL THEN
        INSERT INTO order_change_tx (xact_id) VALUES (NEW.xact_id)
        ON CONFLICT (xact_id) DO NOTHING;
        SELECT id INTO v_tx_id FROM order_change_tx WHERE xact_id = NEW.xact_id;

        INSERT INTO order_change_log
            (tx_id, order_id, order_no, change_kind,
             amount_before, amount_after, status_before, status_after)
        VALUES
            (v_tx_id, NEW.order_id, v_order_no, v_kind,
             v_amount_before, v_amount_after, v_status_before, v_status_after);
    ELSE
        -- 若事务先被 SET CONSTRAINTS 提前固化、之后又有改动，实际生效时刻
        -- 以最后一次固化（通常是提交）为准，整笔事务同步移到这个时刻。
        UPDATE order_change_tx
           SET committed_at = clock_timestamp()
         WHERE xact_id = NEW.xact_id;
        UPDATE order_change_log
           SET order_no = v_order_no,
               amount_after = v_amount_after,
               status_after = v_status_after
         WHERE id = v_log_id;
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS orders_audit_stage ON orders;
CREATE TRIGGER orders_audit_stage
AFTER INSERT OR UPDATE OF amount, status ON orders
FOR EACH ROW EXECUTE FUNCTION order_audit_stage();

DROP TRIGGER IF EXISTS orders_audit_forget ON orders;
CREATE TRIGGER orders_audit_forget
AFTER DELETE ON orders
FOR EACH ROW EXECUTE FUNCTION order_audit_forget();

-- CREATE OR REPLACE 不支持约束触发器，先删后建；可安全重复执行。
DROP TRIGGER IF EXISTS order_change_staging_finalize ON order_change_staging;
CREATE CONSTRAINT TRIGGER order_change_staging_finalize
AFTER INSERT OR UPDATE ON order_change_staging
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION order_audit_finalize();
