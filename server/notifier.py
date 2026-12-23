"""本机通知只由服务派发。外部调用期间不持有 SQLite 写锁。"""
import json
import os
import subprocess
import sys
import urllib.request

if sys.platform == "win32":
    import winsound

if __package__:
    from . import db
else:
    import db


APPLESCRIPT = """on run argv
    display notification (item 2 of argv) with title (item 1 of argv) sound name "Glass"
end run"""

WINDOWS_NOTIFICATION = r"""
$ErrorActionPreference = 'Stop'
$manager = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime]
$xml = $manager::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$lines = $xml.GetElementsByTagName('text')
$lines.Item(0).InnerText = $env:SHOP_MONITOR_TITLE
$lines.Item(1).InnerText = $env:SHOP_MONITOR_BODY
$audio = $xml.CreateElement('audio')
$audio.SetAttribute('silent', 'true')
$null = $xml.DocumentElement.AppendChild($audio)
$appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
try {
    $app = Get-StartApps -Name 'Windows PowerShell' | Select-Object -First 1
    if ($app.AppID) { $appId = $app.AppID }
} catch {
    # Use the default Windows PowerShell AppID if the Start menu lookup is unavailable.
}
$toast = [Windows.UI.Notifications.ToastNotification, Windows.UI.Notifications, ContentType=WindowsRuntime]::new($xml)
$manager::CreateToastNotifier($appId).Show($toast)
"""


def windows_notification(title, body):
    try:
        winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        sounded = True
    except RuntimeError:
        sounded = False
    # Toast 不可用时已有声音和看板提醒，不让队列反复播放同一提示音。
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
             "-Command", WINDOWS_NOTIFICATION],
            env={**os.environ, "SHOP_MONITOR_TITLE": title, "SHOP_MONITOR_BODY": body},
            timeout=10, capture_output=True)
    except (OSError, subprocess.SubprocessError):
        return sounded
    return sounded or result.returncode == 0


def system_notification(event):
    title, body = event["title"], event["body"]
    if sys.platform == "win32":
        return windows_notification(title, body)
    # 脚本是常量，店铺名和商品名只作为 argv 数据传递。
    result = subprocess.run(["osascript", "-e", APPLESCRIPT, "--", title, body],
                            timeout=10, capture_output=True)
    return result.returncode == 0


def send_webhook(url, event):
    """Phase 2 入口。仅显式配置地址时发送文本摘要。"""
    payload = {"msgtype": "text", "text": {"content": event["title"] + "\n" + event["body"]}}
    request = urllib.request.Request(url, json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=5) as response:
        return 200 <= response.status < 300


def deliver(event, config):
    if not system_notification(event):
        return False
    url = config.get("webhook_url")
    return not url or send_webhook(url, event)


def acknowledge(conn, now, event):
    marked = conn.execute("""UPDATE notification_outbox SET status='sent',sent_at=?
        WHERE event_id=? AND status='pending'""", (now, event["event_id"]))
    if marked.rowcount:
        conn.execute("""UPDATE alert_states SET last_notified_at=?,last_notified_value=?
            WHERE mall_id=? AND rule_type=? AND goods_id=? AND stat_date=?
            AND current_severity=?""",
            (now, event["metric_value"], event["mall_id"], event["rule_type"],
             event["goods_id"], event["stat_date"], event["severity"]))


def dispatch(conn, now, config, sender, retry=False):
    """调用方在进程内串行派发；每次维护才重试，避免新上报引起重试风暴。"""
    ttl = config.get("notification_ttl_seconds", 600) * 1000
    max_retries = config.get("notification_max_retries", 3)
    date = db.day(conn, now)
    conn.execute("""UPDATE notification_outbox SET status='expired'
        WHERE status='pending' AND (created_at<=? OR stat_date<>?)""", (now-ttl, date))
    pending = conn.execute("""SELECT * FROM notification_outbox
        WHERE status='pending' AND (? OR retry_count=0) ORDER BY created_at,rowid""", (retry,)).fetchall()
    # 同店多路掉线合并为一条系统通知，各路的状态、静音和回执仍独立。
    groups = {}
    for row in pending:
        offline = row["rule_type"].startswith("offline_")
        groups.setdefault(("offline", row["mall_id"]) if offline else row["event_id"], []).append(dict(row))
    for group in groups.values():
        group = [event for event in group if conn.execute(
            "SELECT 1 FROM notification_outbox WHERE event_id=? AND status='pending'",
            (event["event_id"],)).fetchone()]
        if not group:
            continue
        notification = dict(group[0], body="；".join(event["body"] for event in group))
        try:
            sent = sender(notification)
        except Exception as error:
            # 当前组按原有上限重试，后面的通知继续投递。
            print(f"通知发送失败（{type(error).__name__}）", file=sys.stderr, flush=True)
            sent = False
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            for event in group:
                if sent:
                    acknowledge(conn, now, event)
                    continue
                status = "failed" if event["retry_count"] >= max_retries else "pending"
                conn.execute("""UPDATE notification_outbox SET status=?,retry_count=retry_count+?
                    WHERE event_id=? AND status='pending'""",
                    (status, int(status == "pending"), event["event_id"]))
