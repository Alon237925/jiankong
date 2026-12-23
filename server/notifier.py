"""本机通知只由服务派发。外部调用期间不持有 SQLite 写锁。"""
import os
import subprocess
import sys

if sys.platform == "win32":
    import winsound

if __package__:
    from . import db, rules
else:
    import db
    import rules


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


LEVELS = {"info": "提示", "warn": "预警", "critical": "告警", "emergency": "紧急"}
RULE_NAMES = {
    "budget": "预算告警", "budget_velocity": "预算即将触顶", "platform_budget_alert": "平台预算告警",
    "cold_start_orders": "冷启动成交达标", "cold_start_exit": "已退出冷启动",
    "coverage_incomplete": "覆盖不全", "field_missing": "字段异常", "platform_delay": "平台数据延迟",
    "page_state": "采集页面异常",
    **{"offline_" + key: label + "掉线" for key, label in rules.LABELS.items()},
}


def alias(shop):
    name = shop["shop_alias"]
    return "未命名店铺" if name == f"店铺 {shop['mall_id']}" else name


def alert_text(events, mask_amounts):
    """手机仅用别名和规则摘要。不转发含商品名称、ID 或原始错误信息的本机文案。"""
    first = events[0]
    lines = [f"全店托管 · {alias(first)} · {LEVELS[first['severity']]}"]
    for event in events:
        rule, value = event["rule_type"], event["metric_value"]
        text = RULE_NAMES[rule]
        if rule == "budget":
            if mask_amounts:
                text = f"预算已用 {value / 100:.2f}%"
            else:
                text = event["body"]
        elif rule in ("cold_start_orders", "cold_start_exit"):
            text += f"，今日 {value} 单"
        elif rule == "budget_velocity":
            text = event["body"]
        elif rule == "coverage_incomplete":
            text += "，" + event["body"]
        lines.append(text)
    return "\n".join(lines)


def heartbeat_messages(summary):
    """更新数与看板三路时效一致。告警（含已静音）、覆盖和更新数分别判断。"""
    shops = summary["shops"]
    updated = 0
    issues = []
    for shop in shops:
        alerts = {a["rule_type"] for a in shop["alerts"]}
        reasons = []
        fresh = not alerts.intersection(("page_state", "platform_delay"))
        for key, label in rules.LABELS.items():
            last = shop[f"last_{key}_success_at"]
            offline = "offline_" + key in alerts
            stale = last is not None and summary["now"] - last > 10 * rules.MINUTE
            if offline or stale or not last or last < shop["resumed_at"] or not shop[key + "_captured_at"]:
                fresh = False
                reason = label + ("掉线" if offline else "待更新")
                if last:
                    minutes = (last // rules.MINUTE + 8 * 60) % 1440
                    reason += f"（上次 {minutes // 60:02d}:{minutes % 60:02d}）"
                reasons.append(reason)
            if shop[key + "_error"]:
                fresh = False
                alerts.add("field_missing")
        updated += int(fresh)
        if shop["coverage"]["partial"] or shop["coverage"]["unknown"]:
            alerts.add("coverage_incomplete")
        if shop["budget_state"] == "disabled":
            reasons.append("托管未开启")
        reasons.extend(RULE_NAMES[name] for name in sorted(alerts) if not name.startswith("offline_"))
        if reasons:
            issues.append(alias(shop) + " · " + "、".join(reasons))
    header = f"全店托管 · 定时心跳\n本机服务在线，已更新 {updated}/{len(shops)} 店"
    if not issues:
        yield header + ("\n监控正常" if shops else "\n暂无监控店铺")
        return
    # 企微文本上限为 2048 字节。按店拆分，确保每条都有本机状态和完整的更新数。
    message = header
    for issue in issues:
        if message != header and len((message + "\n" + issue).encode("utf-8")) > 2048:
            yield message
            message = header
        message += "\n" + issue
    yield message


def acknowledge(conn, now, event, remote):
    status, sent_at, other_sent_at = (("webhook_status", "webhook_sent_at", "sent_at") if remote
                                      else ("status", "sent_at", "webhook_sent_at"))
    marked = conn.execute(f"""UPDATE notification_outbox SET {status}='sent',{sent_at}=?
        WHERE event_id=? AND {status}='pending'""", (now, event["event_id"]))
    if marked.rowcount:
        # 仅首个成功渠道推进升级基准，迟到的另一路回执不能覆盖新值。
        conn.execute(f"""UPDATE alert_states SET last_notified_at=?,last_notified_value=?
            WHERE mall_id=? AND rule_type=? AND goods_id=? AND stat_date=? AND current_severity=?
            AND EXISTS (SELECT 1 FROM notification_outbox WHERE event_id=? AND {other_sent_at} IS NULL)""",
            (now, event["metric_value"], event["mall_id"], event["rule_type"],
             event["goods_id"], event["stat_date"], event["severity"], event["event_id"]))


def dispatch(conn, clock, config, sender, retry=False, *, remote=False):
    """每个渠道独立串行派发，重试仅由维护周期触发。列名取自固定映射。"""
    status, count = ("webhook_status", "webhook_retry_count") if remote else ("status", "retry_count")
    ttl = config.get("notification_ttl_seconds", 600) * 1000
    max_retries = config.get("notification_max_retries", 3)
    pending = conn.execute(f"""SELECT o.*, r.shop_alias FROM notification_outbox o
        JOIN shop_registry r USING(mall_id)
        WHERE {status}='pending' AND (? OR {count}=0) ORDER BY o.created_at,o.rowid""", (retry,)).fetchall()
    # 同店多路掉线合并，各路的状态、静音和回执仍独立。
    groups = {}
    for row in pending:
        offline = row["rule_type"].startswith("offline_")
        groups.setdefault(("offline", row["mall_id"]) if offline else row["event_id"], []).append(dict(row))
    for group in groups.values():
        # 前一组可能耗时数秒，逐组核对有效期和统计日，避免跨日补发。
        now = clock(conn)
        date = db.day(conn, now)
        for event in group:
            if event["created_at"] <= now - ttl or event["stat_date"] != date:
                conn.execute(f"""UPDATE notification_outbox SET {status}='expired'
                    WHERE event_id=? AND {status}='pending'""", (event["event_id"],))
        group = [event for event in group if conn.execute(
            f"SELECT 1 FROM notification_outbox WHERE event_id=? AND {status}='pending'",
            (event["event_id"],)).fetchone()]
        if not group:
            continue
        try:
            if remote:
                sent = sender(alert_text(group, config.get("webhook_mask_amounts", False)))
            else:
                sent = sender(dict(group[0], body="；".join(event["body"] for event in group)))
        except Exception as error:
            # 当前组按原有上限重试，后面的通知继续投递。异常正文可能含有地址或签名。
            print(f"通知发送失败（{type(error).__name__}）", file=sys.stderr, flush=True)
            sent = False
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            now = clock(conn)
            for event in group:
                if sent:
                    acknowledge(conn, now, event, remote)
                    continue
                state = "failed" if event[count] >= max_retries else "pending"
                conn.execute(f"""UPDATE notification_outbox SET {status}=?,{count}={count}+?
                    WHERE event_id=? AND {status}='pending'""",
                    (state, int(state == "pending"), event["event_id"]))
