"""用临时 SQLite 和模拟发送器驱动真实后台循环，不等待系统计时器。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import DEFAULT, Mock, patch

from server import app, db, rules


class WorkerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "workers.db"
        self.now = 1798021845000
        self.sender = Mock(return_value=True)
        self.server = app.create_server({"port": 0}, path, clock=lambda: self.now, sender=self.sender)
        self.addCleanup(self.server.server_close)
        self.conn = db.connect(path)
        self.addCleanup(self.conn.close)

    def enqueue(self, mall_id):
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            rules.Engine(self.conn, self.now, self.server.config).report({
                "source_api": "info", "mall_id": mall_id, "plan_id": 201,
                "captured_at": self.now,
                "payload": {"enable_status": True, "budget_limit_cents": 10000,
                            "plan_cash_spend_cents": 10000, "remain_ratio_bp": 0,
                            "alert_type": 0, "is_over_deducted": False, "plan_total_ad_num": 1},
            })
        self.server.delivery_ready.set()

    def states(self):
        rows = self.conn.execute("""
            SELECT mall_id, status, retry_count FROM notification_outbox
            WHERE rule_type='budget' ORDER BY mall_id
        """)
        return [tuple(row) for row in rows]

    def test_bad_notification_does_not_block_next_and_retries_later(self):
        self.enqueue(101)
        self.enqueue(102)
        self.sender.side_effect = [ValueError("模拟发送异常"), True, True]
        self.server.flush_notifications()
        self.assertEqual(self.states(), [(101, "pending", 1), (102, "sent", 0)])
        self.now += 60_000
        self.server.maintenance()
        self.assertEqual(self.states(), [(101, "sent", 1), (102, "sent", 0)])
        self.assertEqual([c.args[0]["mall_id"] for c in self.sender.call_args_list], [101, 102, 101])

    def run_two_rounds(self, loop, method):
        # 首轮抛出意外异常。第二轮调用原方法，验证它能实际完成任务。
        stop = Mock()
        stop.is_set.side_effect = [False, False, True]
        stop.wait.return_value = False
        with patch.object(self.server, method, wraps=getattr(self.server, method),
                          side_effect=[RuntimeError("模拟单次异常"), DEFAULT]):
            loop(stop)

    def test_notification_loop_recovers_after_exception(self):
        self.enqueue(101)
        with patch.object(self.server.delivery_ready, "wait", return_value=True):
            self.run_two_rounds(self.server.run_notifications, "flush_notifications")
        self.assertEqual(self.states(), [(101, "sent", 0)])

    def test_maintenance_loop_resumes_scanning_after_exception(self):
        self.enqueue(101)
        self.server.flush_notifications()
        for _ in range(11):  # 服务持续运行 11 分钟，不应视为休眠
            self.now += 60_000
            self.server.heartbeat(self.now)
        self.run_two_rounds(self.server.run_maintenance, "maintenance")
        row = self.conn.execute("SELECT status FROM notification_outbox WHERE rule_type='offline_info'")
        self.assertEqual([r[0] for r in row], ["sent"])

    def test_scan_failure_does_not_block_pending_retry(self):
        self.enqueue(101)
        self.sender.side_effect = [False, True]
        self.server.flush_notifications()
        self.now += 60_000
        stop = Mock()
        stop.is_set.side_effect = [False, True]
        with patch.object(rules.Engine, "scan", side_effect=RuntimeError("模拟扫描异常")) as scan:
            self.server.run_maintenance(stop)
        scan.assert_called_once()
        self.assertEqual(self.states(), [(101, "sent", 1)])
