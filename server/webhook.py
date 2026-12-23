"""企微、钉钉、飞书群机器人。正文由通知层生成，仅根据平台回执判断是否受理。"""
import base64
import hashlib
import hmac
import json
import urllib.parse
import urllib.request


class Rejected(Exception):
    """机器人未返回成功回执。"""


def enabled(config):
    url = config.get("webhook_url")
    return config.get("webhook_enabled") is True and isinstance(url, str) and bool(url.strip())


def _signature(key, message):
    digest = hmac.new(key.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def send(config, text, now_ms):
    if not enabled(config):
        return False
    platform = config.get("webhook_type", "wecom")
    url = config["webhook_url"].strip()
    secret = config.get("webhook_secret")
    if platform in ("wecom", "dingtalk"):
        payload = {"msgtype": "text", "text": {"content": text}}
        if platform == "dingtalk" and secret:
            # 钉钉用毫秒时间，签名放在 URL 查询参数中。
            sign = _signature(secret, f"{now_ms}\n{secret}")
            query = urllib.parse.urlencode({"timestamp": now_ms, "sign": sign})
            url += ("&" if "?" in url else "?") + query
    elif platform == "feishu":
        payload = {"msg_type": "text", "content": {"text": text}}
        if secret:
            # 飞书用秒时间与密钥组成 HMAC 密钥，对空消息签名。
            timestamp = str(now_ms // 1000)
            payload.update(timestamp=timestamp, sign=_signature(f"{timestamp}\n{secret}", ""))
    else:
        return False

    request = urllib.request.Request(
        url, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"})
    with urllib.request.urlopen(request, timeout=5) as response:
        if not 200 <= response.status < 300:
            return False
        try:
            receipt = json.load(response)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return False
    if not isinstance(receipt, dict):
        return False
    if platform == "feishu":
        code = receipt.get("code", receipt.get("StatusCode"))
    else:
        code = receipt.get("errcode")
    return type(code) is int and code == 0
