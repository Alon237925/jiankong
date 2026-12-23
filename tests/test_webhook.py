"""用固定时间、虚构配置与模拟 HTTP 回执验证三种群机器人。"""
import json
import unittest
from unittest.mock import patch

from server import webhook


NOW_MS = 1599360473123
URL = "https://example.invalid/robot?key=demo"
TEXT = "监控摘要\n本轮已更新"


class WebhookTests(unittest.TestCase):
    def setUp(self):
        mock = patch("urllib.request.urlopen")
        self.open = mock.start()
        self.addCleanup(mock.stop)
        self.response = self.open.return_value.__enter__.return_value
        self.response.status = 200
        self.config = dict(webhook_enabled=True, webhook_url=URL)

    def send(self, platform, receipt, secret=""):
        self.response.read.return_value = json.dumps(receipt).encode("utf-8")
        config = dict(self.config, webhook_type=platform, webhook_secret=secret)
        return webhook.send(config, TEXT, NOW_MS)

    def test_explicit_opt_in(self):
        for config in ({"webhook_url": URL}, {"webhook_enabled": True, "webhook_url": ""},
                       {"webhook_url": URL, "webhook_enabled": False},
                       {"webhook_url": URL, "webhook_enabled": "false"}):
            self.assertFalse(webhook.enabled(config))
            self.assertFalse(webhook.send(config, TEXT, NOW_MS))
        self.open.assert_not_called()

    def test_unsigned_text_and_receipts(self):
        standard = {"msgtype": "text", "text": {"content": TEXT}}
        feishu = {"msg_type": "text", "content": {"text": TEXT}}
        for platform, receipt, expected in (
                ("wecom", {"errcode": 0}, standard),
                ("dingtalk", {"errcode": 0}, standard),
                ("feishu", {"code": 0}, feishu),
                ("feishu", {"StatusCode": 0}, feishu)):
            with self.subTest(platform=platform, receipt=receipt):
                self.assertTrue(self.send(platform, receipt))
                request = self.open.call_args.args[0]
                self.assertEqual(request.get_method(), "POST")
                self.assertEqual(request.full_url, URL)
                self.assertEqual(json.loads(request.data), expected)

    def test_dingtalk_milliseconds_and_url_encoded_signature(self):
        self.assertTrue(self.send("dingtalk", {"errcode": 0}, "demo"))
        request = self.open.call_args.args[0]
        self.assertEqual(request.full_url, URL + "&timestamp=1599360473123&sign="
                         "0J6xGKLhx%2BjIpP1BwsRs0opst0w681fQH%2BhtOt7t%2B3Q%3D")
        self.assertEqual(json.loads(request.data), {"msgtype": "text", "text": {"content": TEXT}})

    def test_feishu_seconds_and_body_signature(self):
        self.assertTrue(self.send("feishu", {"code": 0}, "demo"))
        request = self.open.call_args.args[0]
        self.assertEqual(request.full_url, URL)
        self.assertEqual(json.loads(request.data), {
            "msg_type": "text", "content": {"text": TEXT}, "timestamp": "1599360473",
            "sign": "l1N0gAcBjdwBvGm1xMjOF0XSyaLRpR7tuO5dHfhAYc8="})

    def test_http_success_does_not_override_rejected_receipt(self):
        for platform, receipt in (("wecom", {"errcode": 93000}), ("dingtalk", {"errcode": 310000}),
                                  ("feishu", {"code": 19021}), ("feishu", {"StatusCode": 1}),
                                  ("wecom", {}), ("feishu", {"code": 19021, "StatusCode": 0})):
            with self.subTest(platform=platform, receipt=receipt):
                self.assertFalse(self.send(platform, receipt))
        self.response.read.return_value = b"not-json"
        self.assertFalse(webhook.send(self.config, TEXT, NOW_MS))
        self.response.status = 503
        self.assertFalse(self.send("wecom", {"errcode": 0}))
