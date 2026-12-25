"""本机 HTTP 集成测试。使用临时数据库、虚构数据、可控时间与内存通知接收器。"""

import io
import json
import tempfile
import threading
import unittest
from contextlib import closing, redirect_stderr
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from server import app, db


MALL, PLAN, GOODS = 101, 201, 301
ADMIN = "test-admin"
REPORT = "test-report"


class ServerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "test.db"
        self.now = datetime(2026, 2, 1, 14, 0, tzinfo=timezone(timedelta(hours=8)))
        self.attempts = []
        self.can_deliver = True
        config = dict(port=0, report_token=REPORT, admin_token=ADMIN, spend_basis="cash")
        self.server = app.create_server(config, self.path, clock=self.ms, sender=self.send)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.extension = "chrome-extension://" + app.EXTENSION_ID
        thread = threading.Thread(target=self.server.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def ms(self):
        return int(self.now.timestamp() * 1000)

    def advance(self, seconds=60):
        """服务持续运行时的时间流逝。休眠用 sleep 模拟。"""
        while seconds > 0:
            step = min(seconds, 60)
            self.now += timedelta(seconds=step)
            self.server.heartbeat(self.ms())
            seconds -= step

    def sleep(self, hours):
        self.now += timedelta(hours=hours)

    def query(self, sql, args=()):
        with closing(db.connect(self.path)) as connection:
            return [tuple(row) for row in connection.execute(sql, args)]

    def send(self, event):
        # 独立连接能读到 pending，才说明发送前事务已经提交。
        rows = self.query("SELECT status FROM notification_outbox WHERE event_id=?",
                          (event["event_id"],))
        self.attempts.append((event["rule_type"], event["severity"], event["event_id"], rows))
        return self.can_deliver

    def delivered_levels(self, rule):
        return [level for name, level, _, _ in self.attempts if name == rule]

    def request(self, path, body=None, token=ADMIN, origin=None, host=None, denied=False):
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        if origin is not None:
            headers["Origin"] = origin
        if host is not None:
            headers["Host"] = host
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as client:
            method = "GET" if body is None else "POST"
            data = None if body is None else json.dumps(body).encode()
            client.request(method, path, body=data, headers=headers)
            response = client.getresponse()
            raw = response.read()
            if denied:
                self.assertIn(response.status, (401, 403), (path, response.status, raw))
                return
            self.assertEqual(response.status, 200, (path, raw))
            if body is not None:
                # 测试按可控时钟驱动同一个后台发送步骤，无需依赖线程调度或延时。
                self.server.flush_notifications()
            result = json.loads(raw)
            self.assertTrue(result["ok"], result)
            return result

    def report(self, source, **fields):
        data = dict(source_api=source, mall_id=MALL, captured_at=self.ms())
        if source != "page_state":
            data.update(plan_id=PLAN)
        if source in ("range_report", "item_list"):
            data.update(stat_date=self.now.date().isoformat(),
                        platform_updated_at=self.now.strftime("%Y-%m-%d %H:%M:%S"))
        data.update(fields)
        return self.request("/api/report", data, REPORT, self.extension)

    def info(self, spend=9000, limit=20000, enabled=True, **fields):
        payload = dict(enable_status=enabled, plan_cash_spend_cents=spend,
                       remain_ratio_bp=max(0, 10000 - spend * 10000 // limit) if limit else 0,
                       is_over_deducted=False, alert_type=0, plan_total_ad_num=fields.pop("hosted", 1))
        if limit is not None:
            payload["budget_limit_cents"] = limit
        return self.report("info", payload=payload, tab_id=1, page_session_id="mock", **fields)

    def overview(self, orders=17, **fields):
        payload = dict(report_cash_spend_cents=9000, coupon_spend_cents=1200,
                       marketing_spend_cents=10200, total_orders=orders, net_orders=orders - 1)
        return self.report("range_report", payload=payload, **fields)

    def product(self, orders=4, stage=2, **fields):
        meta = dict(page_no=1, returned_ad_num=1, total_ad_num=1, is_filtered_view=False)
        item = dict(goods_id=GOODS, ad_id=401, ad_name="虚构商品", ad_status=1,
                    data_accumulation_status=stage, order_num=orders, net_order_num=orders - 1)
        return self.report("item_list", list_meta=meta, items=[item], **fields)

    def shop(self):
        shop, = self.request("/api/summary")["shops"]
        self.assertEqual(shop["mall_id"], MALL)
        return shop

    def alerts(self):
        return {alert["rule_type"]: alert for alert in self.shop()["alerts"]}

    def mute(self, rule):
        alert = self.alerts()[rule]
        self.request("/api/mute", dict(mall_id=MALL, goods_id=alert["goods_id"],
                                       rule_type=rule, severity=alert["severity"]),
                     origin=self.origin)

    def test_host_origin_and_token_boundaries(self):
        report = dict(source_api="page_state", mall_id=MALL, captured_at=self.ms(),
                      tab_id=1, state="skipped_busy", reason="modal_visible")
        change = dict(mall_id=MALL, shop_alias="虚构店铺")
        bad = "https://invalid.example"
        for token in (None, "wrong", ADMIN):
            with self.subTest(path="report", token=token):
                self.request("/api/report", report, token, self.extension, denied=True)
        for token in (None, "wrong", REPORT):
            with self.subTest(path="admin", token=token):
                self.request("/api/summary", token=token, denied=True)
                self.request("/api/shop-alias", change, token, self.origin, denied=True)
        self.request("/api/report", report, REPORT, bad, denied=True)
        self.request("/api/report", report, REPORT, self.extension, "invalid.example", denied=True)
        self.request("/api/shop-alias", change, ADMIN, bad, denied=True)
        self.request("/api/summary", host="invalid.example", denied=True)
        self.assertEqual(self.request("/api/summary")["shops"], [])
        self.info()
        self.request("/api/shop-alias", change, ADMIN, self.origin)
        self.assertEqual(self.shop()["shop_alias"], change["shop_alias"])

    def test_source_clocks_and_late_platform_data(self):
        self.info()
        first = self.ms()
        self.advance()
        newer_info = self.ms()
        old_platform_time = self.now.strftime("%Y-%m-%d %H:%M:%S")
        self.advance()
        self.overview()
        self.product()
        # 较新的总览先抵达，不应使稍早采集的独立限额更新失效。
        self.info(9500, limit=18000, captured_at=newer_info)
        self.info(7000, captured_at=first)
        self.advance()
        self.overview(orders=7, platform_updated_at=old_platform_time)
        self.product(orders=1, platform_updated_at=old_platform_time)
        self.report("page_state", tab_id=1, state="skipped_busy", reason="modal_visible")
        shop = self.shop()
        self.assertEqual(shop["budget_limit_cents"], 18000)
        self.assertEqual(shop["plan_cash_spend_cents"], 9500)
        self.assertEqual(shop["report_cash_spend_cents"], 9000)
        self.assertEqual(shop["total_orders"], 17)
        self.assertEqual(shop["items"][0]["order_num"], 4)
        self.assertEqual(shop["last_info_success_at"], newer_info)
        self.assertEqual(shop["page_state"], "skipped_busy")

    def test_same_day_plan_switch_rejects_old_info_report_and_list(self):
        self.info()
        self.overview()
        self.product()
        self.advance()
        late_old_info = self.ms()
        self.advance()
        self.info(spend=1000, plan_id=PLAN + 1)
        self.advance()
        self.info(spend=9900, captured_at=late_old_info)
        self.overview(orders=18)
        self.product(orders=5)
        shop = self.shop()
        self.assertEqual(shop["plan_id"], PLAN + 1)
        self.assertEqual(shop["plan_cash_spend_cents"], 1000)
        self.assertIsNone(shop["total_orders"])
        self.assertFalse(any(row.get("order_num") is not None for row in shop["items"]))
        self.assertNotIn("cold_start_orders", self.alerts())
        self.overview(orders=3, plan_id=PLAN + 1)
        self.assertEqual(self.shop()["total_orders"], 3)

    def test_disabled_zero_and_missing_budget_are_distinct(self):
        self.info(enabled=False, limit=None)
        self.assertEqual(self.shop()["budget_state"], "disabled")
        self.assertNotIn("field_missing", self.alerts())
        self.advance()
        self.info(limit=0)
        self.assertEqual(self.shop()["budget_state"], "unlimited")
        self.assertNotIn("field_missing", self.alerts())
        self.assertNotIn("budget", self.alerts())
        last_success = self.shop()["last_info_success_at"]
        self.advance()
        self.info(limit=None)
        self.assertEqual(self.shop()["budget_state"], "missing")
        self.assertIn("field_missing", self.alerts())
        self.assertEqual(self.shop()["last_info_success_at"], last_success)

    def test_budget_escalates_through_same_day_mute(self):
        self.info(16000)
        self.assertEqual(self.alerts()["budget"]["severity"], "warn")
        self.advance()
        self.info(20000)
        self.assertEqual(self.alerts()["budget"]["severity"], "critical")
        self.mute("budget")
        self.advance()
        self.info(23999)
        self.assertTrue(self.alerts()["budget"]["muted"])
        self.assertEqual(self.delivered_levels("budget"), ["warn", "critical"])
        self.advance()
        self.info(24000)
        emergency = self.alerts()["budget"]
        self.assertEqual(emergency["severity"], "emergency")
        self.assertFalse(emergency["muted"])
        self.advance()
        self.info(24000)
        self.assertEqual(self.delivered_levels("budget"), ["warn", "critical", "emergency"])

    def test_mutes_survive_other_levels_and_limit_changes_until_midnight(self):
        self.info(16000)
        self.mute("budget")
        self.advance()
        self.info(20000)
        self.mute("budget")
        self.advance()
        self.info(20000, limit=50000)
        self.assertNotIn("budget", self.alerts())

        for spend, severity in ((40000, "warn"), (50000, "critical")):
            self.advance()
            self.info(spend, limit=50000)
            alert = self.alerts()["budget"]
            self.assertEqual(alert["severity"], severity)
            self.assertTrue(alert["muted"])
        self.advance()
        self.info(60000, limit=50000)
        self.assertFalse(self.alerts()["budget"]["muted"])
        self.assertEqual(self.delivered_levels("budget"), ["warn", "critical", "emergency"])

        self.now = (self.now + timedelta(days=1)).replace(hour=0, minute=1)
        self.overview()
        self.info(40000, limit=50000)
        self.assertFalse(self.alerts()["budget"]["muted"])
        self.assertEqual(self.delivered_levels("budget"), ["warn", "critical", "emergency", "warn"])

    def test_offline_mute_survives_recovery_and_recurrence(self):
        self.info()
        self.advance(601)
        self.server.maintenance()
        self.mute("offline_info")
        self.info()
        self.assertNotIn("offline_info", self.alerts())
        self.advance(601)
        self.server.maintenance()
        self.assertTrue(self.alerts()["offline_info"]["muted"])
        self.assertEqual(self.query("SELECT count(*) FROM notification_outbox WHERE rule_type='offline_info'"),
                         [(1,)])

    def test_existing_daily_mute_survives_upgrade_and_restart(self):
        self.info(16000)
        # 模拟旧版本仅将静音写入 alert_states，升级后还要能静音另一档。
        with closing(db.connect(self.path)) as conn:
            conn.execute("UPDATE alert_states SET muted_severity='warn' WHERE rule_type='budget'")
        db.initialize(self.path)
        self.advance()
        self.info(20000)
        self.mute("budget")
        db.initialize(self.path)
        self.advance()
        self.info(20000, limit=50000)
        self.advance()
        self.info(40000, limit=50000)
        self.assertTrue(self.alerts()["budget"]["muted"])
        self.assertEqual(self.delivered_levels("budget"), ["warn", "critical"])

    def test_plan_switch_keeps_shop_mutes_and_offline_retry(self):
        self.info(20000)
        self.mute("budget")
        self.product(7)
        self.mute("cold_start_orders")
        self.overview()
        self.advance(601)
        self.can_deliver = False
        self.info(20000)
        self.mute("offline_list")
        retries = "SELECT event_id,status FROM notification_outbox WHERE rule_type='offline_report'"
        (event_id, status), = self.query(retries)
        self.assertEqual(status, "pending")

        self.can_deliver = True
        self.advance()
        self.info(20000, plan_id=PLAN + 1)
        alerts = self.alerts()
        self.assertNotIn("cold_start_orders", alerts)
        self.assertTrue(alerts["budget"]["muted"])
        self.assertTrue(alerts["offline_list"]["muted"])
        self.assertFalse(alerts["offline_report"]["muted"])
        self.server.maintenance()
        self.assertEqual(self.query(retries), [(event_id, "sent")])
        self.product(7, plan_id=PLAN + 1)
        self.assertTrue(self.alerts()["cold_start_orders"]["muted"])
        self.assertEqual(self.delivered_levels("cold_start_orders"), ["critical"])
        self.assertEqual(self.delivered_levels("budget"), ["critical"])

    def test_fifth_order_while_still_in_cold_start(self):
        self.info()
        # net_order_num = orders - 1: 6 总单 => 5 净成交（未超过 5 单不触发）
        self.product(6)
        self.assertEqual(self.delivered_levels("cold_start_orders"), [])
        self.advance()
        # 7 总单 => 6 净成交（超过 5 单触发 critical）
        self.product(7)
        self.assertEqual(self.alerts()["cold_start_orders"]["goods_id"], GOODS)
        self.advance()
        self.product(7)
        self.assertEqual(self.delivered_levels("cold_start_orders"), ["critical"])

    def test_fifth_order_before_auto_removal(self):
        self.info()
        self.product(6)
        self.assertTrue(self.shop()["items"][0]["watched"])
        self.assertNotIn("cold_start_orders", self.alerts())
        self.advance()
        self.product(7, stage=1)
        self.assertEqual(self.delivered_levels("cold_start_orders"), ["critical"])
        self.assertEqual(len(self.delivered_levels("cold_start_exit")), 1)
        self.assertFalse(self.shop()["items"][0]["watched"])
        self.advance()
        self.product(8, stage=1)
        self.assertEqual(len(self.delivered_levels("cold_start_exit")), 1)

    def test_cross_day_exit_preserves_stage_but_not_order_count(self):
        self.now = self.now.replace(hour=23, minute=58)
        self.info()
        self.product(4)
        self.advance(240)
        self.assertEqual(self.info(spend=20000)["reason"], "awaiting_today")
        self.assertEqual(self.shop()["budget_state"], "pending")
        self.overview(orders=1)
        self.advance()
        self.info(spend=100)
        self.assertEqual(self.shop()["plan_cash_spend_cents"], 100)
        self.product(1, stage=1)
        self.assertEqual(self.delivered_levels("cold_start_orders"), [])
        self.assertEqual(len(self.delivered_levels("cold_start_exit")), 1)
        self.assertFalse(self.shop()["items"][0]["watched"])
        self.assertEqual(self.query("SELECT goods_id FROM watchlist WHERE watch_mode='auto_stage1'"), [])

    def test_three_offline_sources_mute_and_recover_independently(self):
        self.info()
        self.overview()
        self.product()
        self.advance(601)
        self.report("page_state", state="skipped_busy", reason="modal_visible", tab_id=1)
        self.server.maintenance()
        self.mute("offline_info")
        alerts = self.alerts()
        self.assertTrue(alerts["offline_info"]["muted"])
        self.assertFalse(alerts["offline_report"]["muted"])
        self.assertFalse(alerts["offline_list"]["muted"])
        self.info()
        self.server.maintenance()
        alerts = self.alerts()
        self.assertNotIn("offline_info", alerts)
        self.assertIn("offline_list", alerts)
        self.assertIn("offline_report", alerts)
        self.overview()
        self.product()
        self.server.maintenance()
        self.assertFalse(any(rule.startswith("offline_") for rule in self.alerts()))

    def test_outbox_commit_before_send_and_retry(self):
        self.can_deliver = False
        self.info(20000)
        attempts = [entry for entry in self.attempts if entry[0] == "budget"]
        self.assertEqual(len(attempts), 1)
        _, _, event_id, committed = attempts[0]
        self.assertEqual(committed, [("pending",)])
        sql = "SELECT status, retry_count, sent_at FROM notification_outbox WHERE event_id=?"
        self.assertEqual(self.query(sql, (event_id,)), [("pending", 1, None)])
        notified = "SELECT last_notified_at FROM alert_states WHERE rule_type='budget'"
        self.assertEqual(self.query(notified), [(None,)])
        self.advance()
        self.info(20000)
        self.assertEqual(self.query("SELECT event_id FROM notification_outbox WHERE rule_type='budget'"),
                         [(event_id,)])
        self.can_deliver = True
        self.server.maintenance()
        self.assertEqual(self.query(sql, (event_id,))[0][0], "sent")
        self.assertEqual(self.query(notified), [(self.ms(),)])
        self.server.maintenance()
        self.assertEqual([entry[2] for entry in self.attempts if entry[0] == "budget"],
                         [event_id, event_id])

        # 新提醒在服务停机期间过期，恢复后不再补发。
        self.server.config["notification_ttl_seconds"] = 120
        self.can_deliver = False
        self.advance()
        self.info(21000)
        stale_id = self.attempts[-1][2]
        self.assertEqual(self.query(sql, (stale_id,)), [("pending", 1, None)])
        self.advance(121)
        self.can_deliver = True
        self.server.maintenance()
        self.assertEqual(self.query(sql, (stale_id,)), [("expired", 1, None)])
        self.assertEqual(sum(row[2] == stale_id for row in self.attempts), 1)

    def test_outbox_repeat_dedup_and_retry_limit(self):
        self.server.config["notification_max_retries"] = 2
        self.info(20000)  # 100% 已送达，105% 是同级再次提醒。
        self.can_deliver = False
        self.advance()
        self.info(21000)
        repeat_id = self.attempts[-1][2]
        sql = """SELECT event_id, status FROM notification_outbox
                 WHERE rule_type='budget' AND metric_value=10500"""
        self.advance()
        self.info(21000)
        self.assertEqual(self.query(sql), [(repeat_id, "pending")])
        self.assertEqual(self.query("SELECT last_notified_value FROM alert_states WHERE rule_type='budget'"),
                         [(10000,)])
        for expected in ("pending", "failed", "failed"):
            self.server.maintenance()
            self.assertEqual(self.query(sql), [(repeat_id, expected)])
            self.advance()
            self.info(21000)
        self.assertEqual(self.query(sql), [(repeat_id, "failed")])
        self.assertEqual(self.query("SELECT retry_count FROM notification_outbox WHERE event_id=?",
                                    (repeat_id,)), [(2,)])
        self.assertEqual(sum(row[2] == repeat_id for row in self.attempts), 3)  # 首次 + 2 次重试

    def enable_webhook(self, **options):
        self.server.config.update(webhook_enabled=True, webhook_url="https://bot.invalid/test", **options)

    @patch("server.webhook.send", return_value=True)
    def test_webhook_test_push_requires_same_origin_admin(self, send):
        self.enable_webhook()
        path = "/api/test-webhook"
        for token in (None, "wrong", REPORT):
            self.request(path, {}, token, self.origin, denied=True)
        self.request(path, {}, ADMIN, denied=True)
        self.request(path, {}, ADMIN, "https://invalid.example", denied=True)
        send.assert_not_called()
        self.request(path, {}, ADMIN, self.origin)
        send.assert_called_once()

    @patch("server.webhook.send", side_effect=[False, True])
    def test_webhook_retry_does_not_repeat_local_notification(self, send):
        self.enable_webhook()
        self.info(21568)
        self.server.flush_webhooks()
        sql = "SELECT status, retry_count, webhook_status, webhook_retry_count FROM notification_outbox"
        self.assertEqual(self.query(sql), [("sent", 0, "pending", 1)])
        self.assertIn("¥215.68", send.call_args.args[1])
        self.advance()
        self.server.maintenance()
        self.server.flush_webhooks()
        self.assertEqual(self.query(sql), [("sent", 0, "sent", 1)])
        self.assertEqual(send.call_count, 2)
        self.assertEqual(self.delivered_levels("budget"), ["critical"])

    @patch("server.webhook.send", return_value=False)
    def test_webhook_retry_limit_and_ttl_preserve_local_receipt(self, send):
        self.enable_webhook(notification_max_retries=1, notification_ttl_seconds=120)
        self.info(20000)
        self.server.flush_webhooks()
        self.advance()
        self.info(20000)  # 同一档重报不应触发重试或另行入队。
        self.server.flush_webhooks()
        send.assert_called_once()
        self.maintenance_and_push()
        self.advance()
        self.info(21000)  # 下一档仍独立投递。
        self.server.flush_webhooks()
        self.advance(121)
        self.maintenance_and_push()
        self.assertEqual(send.call_count, 3)
        self.assertEqual(self.query("""SELECT status,webhook_status FROM notification_outbox
            ORDER BY created_at"""), [("sent", "failed"), ("sent", "expired")])
        self.assertEqual(self.delivered_levels("budget"), ["critical", "critical"])

    @patch("server.webhook.send", return_value=True)
    def test_local_retry_does_not_repeat_webhook(self, send):
        self.enable_webhook()
        self.can_deliver = False
        self.info(20000)
        self.server.flush_webhooks()
        sql = "SELECT status, retry_count, webhook_status, webhook_retry_count FROM notification_outbox"
        self.assertEqual(self.query(sql), [("pending", 1, "sent", 0)])
        self.can_deliver = True
        self.advance()
        self.server.maintenance()
        self.server.flush_webhooks()
        self.assertEqual(self.query(sql), [("sent", 1, "sent", 0)])
        self.assertEqual(self.delivered_levels("budget"), ["critical", "critical"])
        send.assert_called_once()

    @patch("server.webhook.send", return_value=True)
    def test_webhook_masks_amounts_and_omits_product_name(self, send):
        self.enable_webhook(webhook_mask_amounts=True)
        self.info()
        self.request("/api/shop-alias", dict(mall_id=MALL, shop_alias="晨光店"), origin=self.origin)
        self.advance()
        self.info(21568)
        self.product(orders=7)
        self.server.flush_webhooks()
        self.assertEqual(send.call_count, 2)
        text = "\n".join(call.args[1] for call in send.call_args_list)
        self.assertIn("晨光店", text)
        self.assertIn("107.84%", text)
        self.assertIn("6 单", text)
        for value in ("¥", "215.68", "200.00", "15.68", "虚构商品"):
            self.assertNotIn(value, text)

    def maintenance_and_push(self):
        self.server.maintenance()
        self.server.flush_webhooks()

    @patch("server.webhook.send", return_value=True)
    def test_heartbeat_interval_and_business_hours(self, send):
        self.enable_webhook(business_hours=[15, 8])  # 北京时间，跨午夜
        self.advance(59 * 60)
        self.info()
        self.overview()
        self.product()
        self.server.config["heartbeat_interval_minutes"] = 2
        self.maintenance_and_push()  # 14:59，已到间隔但未营业
        send.assert_not_called()
        self.advance()
        self.maintenance_and_push()
        send.assert_called_once()
        text = send.call_args.args[1]
        self.assertIn("本机服务在线", text)
        self.assertIn("已更新 1/1 店", text)
        self.assertIn("监控正常", text)
        self.advance()
        self.maintenance_and_push()
        send.assert_called_once()
        self.advance()
        self.maintenance_and_push()
        self.assertEqual(send.call_count, 2)
        self.server.config["heartbeat_interval_minutes"] = 0
        self.advance(120)
        self.maintenance_and_push()
        self.assertEqual(send.call_count, 2)

    @patch("server.webhook.send", return_value=True)
    def test_heartbeat_coverage_is_independent_of_update_count(self, send):
        self.enable_webhook(heartbeat_interval_minutes=1)
        self.info(hosted=2)
        self.overview()
        self.report("item_list", list_meta=dict(page_no=1, total_ad_num=2, returned_ad_num=1),
                    items=[dict(goods_id=GOODS, data_accumulation_status=2, order_num=4, net_order_num=3)])
        self.advance()
        self.maintenance_and_push()
        text = send.call_args.args[1]
        self.assertIn("已更新 1/1 店", text)
        self.assertIn("覆盖不全", text)
        self.assertNotIn("监控正常", text)

    @patch("server.webhook.send", return_value=True)
    def test_heartbeat_resumed_shop_waits_for_new_data(self, send):
        self.enable_webhook(heartbeat_interval_minutes=1)
        self.info(24000)
        self.overview()
        self.product()
        self.set_monitored(False)
        self.advance()
        self.set_monitored(True)
        self.maintenance_and_push()
        send.assert_called_once()
        text = send.call_args.args[1]
        self.assertIn("已更新 0/1 店", text)
        self.assertIn("预算待更新", text)
        self.assertNotIn("监控正常", text)

    @patch("server.webhook.send", return_value=True)
    def test_heartbeat_lists_all_affected_shops(self, send):
        self.enable_webhook(heartbeat_interval_minutes=1)
        self.info()
        self.overview()
        self.product()
        self.advance(11 * 60)
        for mall, name, limit, spend in [(102, "二店", 20000, 20000), (103, "三店", None, 5000)]:
            self.info(spend=spend, limit=limit, mall_id=mall)
            self.overview(mall_id=mall)
            self.product(mall_id=mall)
            self.request("/api/shop-alias", dict(mall_id=mall, shop_alias=name), origin=self.origin)
        self.request("/api/shop-alias", dict(mall_id=MALL, shop_alias="一店"), origin=self.origin)
        self.maintenance_and_push()
        text = send.call_args.args[1]
        for value in ("本机服务在线", "已更新 1/3 店", "一店", "报表掉线", "14:00",
                      "二店", "预算告警", "三店", "字段异常"):
            self.assertIn(value, text)
        self.assertNotIn("监控正常", text)

    @patch("server.webhook.send", side_effect=[TimeoutError("虚构店名和机器人地址"), True])
    def test_heartbeat_failure_logs_type_and_next_interval_still_runs(self, send):
        self.enable_webhook(heartbeat_interval_minutes=1)
        self.advance()
        with redirect_stderr(io.StringIO()) as log:
            self.maintenance_and_push()
        self.assertIn("TimeoutError", log.getvalue())
        self.assertNotIn("虚构店名和机器人地址", log.getvalue())
        self.advance()
        self.maintenance_and_push()
        self.assertEqual(send.call_count, 2)

    def listing(self, *items, hosted=None):
        """按 (商品, 单数, 阶段) 上报预算和完整列表。hosted 为预算接口给出的托管总数。"""
        self.info(hosted=len(items) if hosted is None else hosted)
        rows = [dict(goods_id=goods, ad_id=goods + 100, ad_name="虚构商品", ad_status=1,
                     data_accumulation_status=stage, order_num=orders, net_order_num=orders)
                for goods, orders, stage in items]
        meta = dict(page_no=1, returned_ad_num=len(rows), total_ad_num=len(rows), is_filtered_view=False)
        return self.report("item_list", list_meta=meta, items=rows)

    def set_monitored(self, enabled):
        self.request("/api/watchlist", dict(mall_id=MALL, is_monitored=enabled), origin=self.origin)

    def test_removed_product_stops_coverage_alert_across_days_and_can_return(self):
        self.listing((GOODS, 2, 2))
        self.advance()
        self.listing()
        self.overview()
        self.server.maintenance()
        self.assertNotIn("coverage_incomplete", self.alerts())
        self.assertTrue(self.shop()["items"][0]["removed"])
        self.assertEqual(self.shop()["coverage"]["watched"], 0)
        # 次日首轮预算仍待确认统计日，也不应误报。
        self.advance(86400)
        self.listing()
        self.server.maintenance()
        self.assertNotIn("coverage_incomplete", self.alerts())
        self.assertTrue(self.shop()["items"][0]["removed"])
        self.assertEqual(self.delivered_levels("coverage_incomplete"), [])
        self.overview()
        self.advance()
        self.listing((GOODS, 3, 1))
        self.assertFalse(self.shop()["items"][0]["removed"])
        self.assertEqual(len(self.delivered_levels("cold_start_exit")), 1)

    def test_absence_from_short_list_is_not_removal(self):
        self.listing((GOODS, 2, 2))
        self.advance()
        # 列表自身看似完整，但少于预算接口的托管总数，可能是未识别的阶段筛选。
        self.listing((GOODS + 1, 1, 2), hosted=2)
        item = next(i for i in self.shop()["items"] if i["goods_id"] == GOODS)
        self.assertFalse(item["removed"])
        self.assertIn("coverage_incomplete", self.alerts())

    def test_removed_product_clears_unknown_stage(self):
        self.listing((GOODS, 2, 2))
        self.advance()
        self.listing((GOODS, 2, 3))
        self.assertIn("field_missing", self.alerts())
        self.advance()
        self.listing()
        self.assertNotIn("field_missing", self.alerts())

    def test_wake_waits_before_offline_even_if_a_report_arrives_first(self):
        for hours in (3, 18):
            with self.subTest(hours=hours):
                self.listing((GOODS, 2, 2))
                self.overview()
                self.server.maintenance()
                self.attempts.clear()
                self.sleep(hours)
                self.info()  # 唤醒后扩展先于定时扫描上报
                self.server.maintenance()
                self.assertEqual(self.attempts, [])
        self.advance(601)
        self.server.maintenance()
        self.assertEqual(len(self.attempts), 1)
        self.assertEqual(set(self.alerts()), {"offline_info", "offline_report", "offline_list"})

    def test_pause_and_resume_shop(self):
        self.info(20000)
        self.mute("budget")
        self.set_monitored(False)
        summary = self.request("/api/summary")
        self.assertEqual(summary["shops"], [])
        self.assertEqual([s["mall_id"] for s in summary["paused_shops"]], [MALL])
        self.attempts.clear()
        self.advance(3600)
        self.assertEqual(self.info(24000)["reason"], "paused")
        self.server.maintenance()
        self.set_monitored(True)
        self.server.maintenance()
        self.assertEqual(self.attempts, [])
        self.info(20000)
        self.assertTrue(self.alerts()["budget"]["muted"])  # 当日静音不因停用再恢复而解除
        self.advance()
        self.info(24000)
        self.assertEqual(self.delivered_levels("budget"), ["emergency"])
        self.advance(601)
        self.server.maintenance()
        self.assertIn("offline_list", self.alerts())
