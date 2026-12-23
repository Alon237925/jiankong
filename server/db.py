"""每个请求或后台任务独占一个连接。时间戳均为 Unix 毫秒，统计日按北京时间。"""
import sqlite3


def connect(path):
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def initialize(path):
    conn = connect(path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        # 旧库里的事件只投递本机。升级后首次开启机器人也不补发历史数据。
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(notification_outbox)")}
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if "webhook_status" not in columns:
                conn.execute("ALTER TABLE notification_outbox ADD COLUMN webhook_status TEXT NOT NULL DEFAULT 'disabled'")
                conn.execute("ALTER TABLE notification_outbox ADD COLUMN webhook_retry_count INTEGER NOT NULL DEFAULT 0")
                conn.execute("ALTER TABLE notification_outbox ADD COLUMN webhook_sent_at INTEGER")
            conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS one_webhook_pending ON notification_outbox
                (mall_id,stat_date,rule_type,goods_id,severity) WHERE webhook_status='pending'""")
    finally:
        conn.close()


def expire_pending(conn, condition, args):
    """静音、恢复、切换计划及超时只取消尚未送达的渠道。条件来自固定 SQL。"""
    conn.execute(f"""UPDATE notification_outbox SET
        status=CASE WHEN status='pending' THEN 'expired' ELSE status END,
        webhook_status=CASE WHEN webhook_status='pending' THEN 'expired' ELSE webhook_status END
        WHERE (status='pending' OR webhook_status='pending') AND ({condition})""", args)


def now_ms(conn):
    # strftime 的两个 now 在同一次 SQLite 求值中取同一时刻，支持 Python 3.10 自带 SQLite。
    return conn.execute("""
        SELECT CAST(strftime('%s','now') AS INTEGER)*1000
             + CAST(substr(strftime('%f','now'),4,3) AS INTEGER)
    """).fetchone()[0]


def day(conn, ms):
    return conn.execute("SELECT date(? / 1000, 'unixepoch', '+8 hours')", (ms,)).fetchone()[0]


def platform_ms(conn, value):
    if isinstance(value, int):
        return value
    if not value:
        return None
    return conn.execute(
        "SELECT CAST(strftime('%s', ?, '-8 hours') AS INTEGER)*1000", (value,)
    ).fetchone()[0]


SCHEMA = """
CREATE TABLE IF NOT EXISTS shop_registry (
    mall_id INTEGER PRIMARY KEY, shop_alias TEXT NOT NULL,
    is_monitored INTEGER NOT NULL DEFAULT 1,
    budget_warn_pct INTEGER NOT NULL DEFAULT 80,
    default_order_threshold INTEGER NOT NULL DEFAULT 5,
    registered_at INTEGER NOT NULL,
    last_info_success_at INTEGER, last_report_success_at INTEGER, last_list_success_at INTEGER
);

CREATE TABLE IF NOT EXISTS shop_daily_state (
    mall_id INTEGER NOT NULL, stat_date TEXT NOT NULL, plan_id INTEGER,
    enable_status INTEGER, budget_limit_cents INTEGER, plan_cash_spend_cents INTEGER,
    remain_ratio_bp INTEGER, is_over_deducted INTEGER, alert_type INTEGER,
    plan_total_ad_num INTEGER, info_captured_at INTEGER,
    report_cash_spend_cents INTEGER, coupon_spend_cents INTEGER, marketing_spend_cents INTEGER,
    total_orders INTEGER, net_orders INTEGER, report_platform_updated_at TEXT,
    report_captured_at INTEGER,
    list_total_ad_num INTEGER, list_returned_ad_num INTEGER, list_returned_goods_num INTEGER,
    list_platform_updated_at TEXT, list_captured_at INTEGER,
    page_state TEXT, page_state_reason TEXT, page_state_at INTEGER,
    info_error TEXT, report_error TEXT, list_error TEXT,
    pending_info TEXT, pending_at INTEGER,
    PRIMARY KEY (mall_id, stat_date)
);

CREATE TABLE IF NOT EXISTS shop_items (
    mall_id INTEGER NOT NULL, stat_date TEXT NOT NULL, goods_id INTEGER NOT NULL,
    plan_id INTEGER NOT NULL, ad_id INTEGER, ad_name TEXT, ad_status INTEGER,
    data_accumulation_status INTEGER, order_num INTEGER, net_order_num INTEGER,
    platform_updated_at TEXT, captured_at INTEGER NOT NULL,
    PRIMARY KEY (mall_id, goods_id, stat_date)
);

CREATE TABLE IF NOT EXISTS spend_snapshots (
    mall_id INTEGER NOT NULL, stat_date TEXT NOT NULL, plan_id INTEGER NOT NULL,
    captured_at INTEGER NOT NULL, spend_cents INTEGER NOT NULL, budget_limit_cents INTEGER,
    basis TEXT NOT NULL,
    PRIMARY KEY (mall_id, stat_date, plan_id, captured_at)
);

CREATE TABLE IF NOT EXISTS watchlist (
    mall_id INTEGER NOT NULL, goods_id INTEGER NOT NULL, watch_mode TEXT NOT NULL,
    order_threshold INTEGER, operator TEXT NOT NULL DEFAULT '>=',
    last_known_stage INTEGER, last_seen_at INTEGER, last_name TEXT,
    PRIMARY KEY (mall_id, goods_id)
);

CREATE TABLE IF NOT EXISTS alert_states (
    mall_id INTEGER NOT NULL, rule_type TEXT NOT NULL, goods_id INTEGER NOT NULL,
    stat_date TEXT NOT NULL, current_severity TEXT NOT NULL DEFAULT 'none',
    last_observed_value INTEGER, last_notified_value INTEGER, muted_severity TEXT,
    last_notified_at INTEGER, message TEXT, updated_at INTEGER,
    PRIMARY KEY (mall_id, rule_type, goods_id, stat_date)
);

-- 静音属于店铺、商品、规则和统计日，独立于当前计划及告警级别的变化。
CREATE TABLE IF NOT EXISTS alert_mutes (
    mall_id INTEGER NOT NULL, rule_type TEXT NOT NULL, goods_id INTEGER NOT NULL,
    stat_date TEXT NOT NULL, severity TEXT NOT NULL,
    PRIMARY KEY (mall_id, rule_type, goods_id, stat_date, severity)
);
-- 继承旧库已有的静音。alert_states.muted_severity 继续供看板读取当前级别。
INSERT OR IGNORE INTO alert_mutes(mall_id,rule_type,goods_id,stat_date,severity)
    SELECT mall_id,rule_type,goods_id,stat_date,muted_severity
    FROM alert_states WHERE muted_severity IS NOT NULL;

CREATE TABLE IF NOT EXISTS notification_outbox (
    event_id TEXT PRIMARY KEY, stat_date TEXT NOT NULL, mall_id INTEGER NOT NULL,
    rule_type TEXT NOT NULL, goods_id INTEGER NOT NULL, severity TEXT NOT NULL,
    metric_value INTEGER, title TEXT NOT NULL, body TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', retry_count INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL, sent_at INTEGER,
    webhook_status TEXT NOT NULL DEFAULT 'disabled', webhook_retry_count INTEGER NOT NULL DEFAULT 0,
    webhook_sent_at INTEGER
);
CREATE INDEX IF NOT EXISTS outbox_due ON notification_outbox (status, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending ON notification_outbox
    (mall_id, stat_date, rule_type, goods_id, severity) WHERE status='pending';
"""
