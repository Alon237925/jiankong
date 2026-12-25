"""全店额度监控本机服务。启动方式见 README。"""
import contextlib
import http.server
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading

if __package__:
    from . import db, notifier, rules, webhook
else:
    import db
    import notifier
    import rules
    import webhook


ROOT = Path(__file__).resolve().parent
EXTENSION_ID = "hfaecenacbbimofohjoppgkmagfpcopc"
EXTENSION_ORIGIN = "chrome-extension://" + EXTENSION_ID
ASSETS = {"/": ("index.html", "text/html"), "/index.html": ("index.html", "text/html"),
          "/app.js": ("app.js", "text/javascript"), "/style.css": ("style.css", "text/css")}
WRITES = ("/api/report", "/api/mute", "/api/watchlist", "/api/shop-alias",
          "/api/test-webhook", "/api/push-settings", "/api/test-local-notify", "/api/open-float")
WEBHOOK_TYPES = ("wecom", "dingtalk", "feishu")


def save_config(config, path=None):
    target = path or (ROOT / "config.json")
    with target.open("w", encoding="utf-8") as f:
        if os.name == "posix":
            os.chmod(target, 0o600)
        json.dump(config, f, indent=2, ensure_ascii=False)
        f.write("\n")


def load_config():
    path = ROOT / "config.json"
    created = False
    try:
        with path.open(encoding="utf-8") as f:
            config = json.load(f)
    except FileNotFoundError:
        with (ROOT / "config.example.json").open(encoding="utf-8") as f:
            config = json.load(f)
        created = True
    bind_host = config.get("bind_host", "127.0.0.1")
    is_public = bind_host not in ("127.0.0.1", "localhost")
    generated = {}
    if is_public:
        for key in ("report_token", "admin_token"):
            if not config.get(key):
                generated[key] = config[key] = secrets.token_urlsafe(24)
    report_token = config.get("report_token") or ""
    admin_token = config.get("admin_token") or ""
    if report_token and admin_token and report_token == admin_token:
        raise ValueError("上报和管理令牌必须不同")
    if created or generated:
        save_config(config, path)
        if generated:
            print("云端监听模式已自动生成安全令牌（也可在 server/config.json 查看）：")
            for name, value in generated.items():
                print(f"{name} = {value}")
    return config


def log_worker_error(task, error):
    # 异常内容可能含有店铺名称或 Webhook 地址。
    print(f"{task}本轮失败，后续继续运行（{type(error).__name__}）", file=sys.stderr, flush=True)


class Monitor(http.server.ThreadingHTTPServer):
    def now(self, conn):
        return self.clock() if self.clock else db.now_ms(conn)

    def heartbeat(self, now):
        # 正常运行时每分钟至少扫描一次。中断过久说明电脑刚从休眠恢复，掉线从此刻重新计时。
        if now - self.last_beat > 3 * rules.MINUTE:
            self.active_since[None] = now
        self.last_beat = now

    def engine(self, conn):
        # 上报、看板和定时扫描都经过这里，唤醒后无论谁先到都会重新计时。
        now = self.now(conn)
        self.heartbeat(now)
        return rules.Engine(conn, now, self.config, self.active_since)

    def dispatch(self, conn, retry=False):
        with self.send_lock:
            notifier.dispatch(conn, self.now, self.config, self.sender, retry)

    def flush_notifications(self):
        if not self.delivery_ready.is_set():
            return
        self.delivery_ready.clear()
        conn = db.connect(self.db_path)
        try:
            self.dispatch(conn)
        finally:
            conn.close()

    def run_notifications(self, stop):
        while not stop.is_set():
            self.delivery_ready.wait()
            try:
                self.flush_notifications()
            except Exception as error:
                # 已提交的待发记录仍可由每分钟的维护任务取回。
                log_worker_error("通知派发", error)

    def send_heartbeat(self, conn):
        interval = self.config.get("heartbeat_interval_minutes", 0) * rules.MINUTE
        now = self.now(conn)
        if interval <= 0 or now - self.last_heartbeat_push < interval:
            return
        if not rules.in_business_hours(now, self.config):
            return
        # 错过多轮也只发当前摘要，失败后等下一周期。网络请求在读事务结束后进行。
        self.last_heartbeat_push = now
        with conn:
            conn.execute("BEGIN")
            summary = rules.Engine(conn, now, self.config, self.active_since).summary()
        for text in notifier.heartbeat_messages(summary, self.config):
            now = self.now(conn)
            if not rules.in_business_hours(now, self.config):
                break
            try:
                if not webhook.send(self.config, text, now):
                    raise webhook.Rejected()
            except Exception as error:
                log_worker_error("定时心跳", error)

    def flush_webhooks(self):
        if not self.webhook_ready.is_set():
            return
        self.webhook_ready.clear()
        retry = self.webhook_retry.is_set()
        if retry:
            self.webhook_retry.clear()
        with contextlib.closing(db.connect(self.db_path)) as conn:
            def send(text):
                return webhook.send(self.config, text, self.now(conn))

            def get_summary(c):
                with c:
                    c.execute("BEGIN")
                    return rules.Engine(c, self.now(c), self.config, self.active_since).summary()

            notifier.dispatch(conn, self.now, self.config, send, retry, remote=True, summary_provider=get_summary)
            if retry:
                self.send_heartbeat(conn)

    def run_webhooks(self, stop):
        # 机器人请求不占用本机提示音的派发锁，也不占用掉线扫描线程。
        while not stop.is_set():
            self.webhook_ready.wait()
            if stop.is_set():
                return
            try:
                self.flush_webhooks()
            except Exception as error:
                log_worker_error("手机推送", error)

    def maintenance(self):
        conn = db.connect(self.db_path)
        try:
            try:
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    self.engine(conn).scan()
            except Exception as error:
                # 扫描事务已经回滚，本轮仍可重试此前提交的通知。
                log_worker_error("掉线扫描", error)
            if webhook.enabled(self.config):
                self.webhook_retry.set()
                self.webhook_ready.set()
            self.dispatch(conn, retry=True)
        finally:
            conn.close()

    def run_maintenance(self, stop):
        while not stop.is_set():
            try:
                self.maintenance()
            except Exception as error:
                log_worker_error("定时维护", error)
            stop.wait(60)


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        # 看板定时轮询，终端不输出请求和店铺数据。
        pass

    def respond(self, status, body, content_type="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if self.path == "/api/report" and self.headers.get("Origin") == EXTENSION_ORIGIN:
            self.send_header("Access-Control-Allow-Origin", EXTENSION_ORIGIN)
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Allow-Methods", "POST")
        self.end_headers()
        self.wfile.write(body)

    def authorize(self):
        host = self.headers.get("Host")
        origin = self.headers.get("Origin")
        extra_hosts = self.server.config.get("allowed_hosts") or []
        hosts = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}", *extra_hosts}
        if host not in hosts or len(self.headers.get_all("Host", [])) != 1:
            return 403
        report = self.path == "/api/report"
        if len(self.headers.get_all("Origin", [])) > 1:
            return 403
        if report:
            if origin is not None and origin != EXTENSION_ORIGIN:
                return 403
        elif origin is not None and origin not in ("http://" + host, "https://" + host):
            return 403
        if self.command == "OPTIONS":
            return 0 if report and origin == EXTENSION_ORIGIN else 403
        if self.command == "GET" and (self.path in ASSETS or self.path == "/api/health"):
            return 0
        if self.command == "POST" and not report and origin is None:
            return 403
        key = "report_token" if report else "admin_token"
        expected = self.server.config.get(key) or ""
        if expected:
            auth = self.headers.get("Authorization", "")
            if not secrets.compare_digest(auth.encode(), ("Bearer " + expected).encode()):
                return 401
        return 0

    def test_webhook(self, conn):
        config = self.server.config
        if not webhook.enabled(config):
            self.respond(400, {"ok": False, "error": "请先点击「推送设置」启用手机推送并填写机器人 Webhook 地址。"})
            return
        with conn:
            conn.execute("BEGIN")
            summary = self.server.engine(conn).summary()
        tiers = notifier.quota_tiers_lines(
            summary,
            mask_amounts=bool(config.get("webhook_mask_amounts", False)),
            warn_remain_pct=int(config.get("webhook_remain_warn_pct", 20)),
        )
        lines = ["全店托管 · 额度测试推送", "本机服务在线，机器人连接正常。"]
        if tiers:
            lines.append("")
            lines.extend(tiers)
        # 请求方不能指定接收地址或正文。错误响应不包含平台回执、URL 或异常内容。
        try:
            sent = webhook.send(config, "\n".join(lines), self.server.now(conn))
        except Exception as error:
            log_worker_error("测试推送", error)
            sent = False
        if sent:
            self.respond(200, {"ok": True})
        else:
            self.respond(502, {"ok": False, "error": "测试推送未受理，请检查网络、机器人类型、地址及安全设置。"})

    def get_push_settings(self):
        c = self.server.config
        self.respond(200, {
            "ok": True,
            "webhook_enabled": bool(c.get("webhook_enabled")),
            "webhook_type": c.get("webhook_type", "wecom"),
            "has_webhook_url": bool((c.get("webhook_url") or "").strip()),
            "has_webhook_secret": bool((c.get("webhook_secret") or "").strip()),
            "webhook_mask_amounts": bool(c.get("webhook_mask_amounts")),
            "webhook_remain_warn_pct": int(c.get("webhook_remain_warn_pct", 20)),
            "default_net_order_threshold": int(c.get("default_net_order_threshold", 5)),
            "heartbeat_interval_minutes": int(c.get("heartbeat_interval_minutes") or 0),
            "refresh_min_minutes": int(c.get("refresh_min_minutes") or 5),
            "refresh_max_minutes": int(c.get("refresh_max_minutes") or 8),
        })

    def update_push_settings(self, conn, data):
        c = self.server.config
        enabled = bool(data.get("webhook_enabled"))
        wtype = str(data.get("webhook_type", c.get("webhook_type", "wecom"))).strip()
        if wtype not in WEBHOOK_TYPES:
            raise ValueError("机器人类型仅支持 wecom / dingtalk / feishu")
        interval = int(data.get("heartbeat_interval_minutes", 0))
        if interval != 0 and not (15 <= interval <= 1440):
            raise ValueError("定时推送间隔应为 0（关闭）或 15～1440 分钟")
        remain_pct = int(data.get("webhook_remain_warn_pct", c.get("webhook_remain_warn_pct", 20)))
        if not (1 <= remain_pct <= 99):
            raise ValueError("剩余额度预警比例应为 1%～99%")
        net_order_threshold = int(data.get("default_net_order_threshold", c.get("default_net_order_threshold", 5)))
        if not (1 <= net_order_threshold <= 9999):
            raise ValueError("净成交提醒阈值应为 1～9999 单")
        refresh_min = int(data.get("refresh_min_minutes", c.get("refresh_min_minutes", 5)))
        refresh_max = int(data.get("refresh_max_minutes", c.get("refresh_max_minutes", 8)))
        if not (1 <= refresh_min <= 60) or not (1 <= refresh_max <= 60):
            raise ValueError("页面刷新间隔应为 1～60 分钟")
        if refresh_min > refresh_max:
            raise ValueError("最短刷新间隔不能大于最长刷新间隔")
        new_url = str(data.get("webhook_url", "")).strip()
        if new_url and not (new_url.startswith("https://") or new_url.startswith("http://")):
            raise ValueError("Webhook 地址须以 https:// 或 http:// 开头")
        final_url = "" if data.get("clear_url") else (new_url or (c.get("webhook_url") or "").strip())
        if enabled and not final_url:
            raise ValueError("启用手机推送前请填写 Webhook 地址")
        new_secret = str(data.get("webhook_secret", "")).strip()
        final_secret = "" if data.get("clear_secret") else (new_secret or (c.get("webhook_secret") or "").strip())
        c["webhook_enabled"] = enabled
        c["webhook_type"] = wtype
        c["webhook_url"] = final_url
        c["webhook_secret"] = final_secret
        c["webhook_mask_amounts"] = bool(data.get("webhook_mask_amounts"))
        c["webhook_remain_warn_pct"] = remain_pct
        c["default_net_order_threshold"] = net_order_threshold
        c["heartbeat_interval_minutes"] = interval
        c["refresh_min_minutes"] = refresh_min
        c["refresh_max_minutes"] = refresh_max
        if self.server.config_path:
            save_config(c, self.server.config_path)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE shop_registry SET budget_warn_pct=?, default_order_threshold=?",
                         (100 - remain_pct, net_order_threshold))
            if not webhook.enabled(c):
                conn.execute("UPDATE notification_outbox SET webhook_status='expired' WHERE webhook_status='pending'")
        if webhook.enabled(c):
            self.server.webhook_ready.set()
        self.get_push_settings()

    def open_float_window(self):
        if sys.platform.startswith("linux"):
            self.respond(200, {"ok": True, "mode": "pip"})
            return
        pid_file = ROOT / "data" / "float.pid"
        if pid_file.exists():
            try:
                old_pid = int(pid_file.read_text(encoding="utf-8").strip())
                if sys.platform == "win32":
                    chk = subprocess.run(
                        ["tasklist", "/FI", f"PID eq {old_pid}", "/NH"],
                        capture_output=True, text=True, timeout=3,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    if str(old_pid) in (chk.stdout or ""):
                        self.respond(200, {"ok": True, "mode": "native", "already_running": True})
                        return
                else:
                    os.kill(old_pid, 0)
                    self.respond(200, {"ok": True, "mode": "native", "already_running": True})
                    return
            except Exception:
                with contextlib.suppress(OSError):
                    pid_file.unlink()
        try:
            if sys.platform == "win32":
                script = ROOT / "win_float.ps1"
                subprocess.Popen(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
                     "-STA", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            else:
                script = ROOT / "mac_float.py"
                subprocess.Popen([sys.executable, str(script)], start_new_session=True)
            self.respond(200, {"ok": True, "mode": "native"})
        except Exception as error:
            log_worker_error("打开系统悬浮条", error)
            self.respond(500, {"ok": False, "error": "无法启动系统悬浮条"})

    def test_local_notify(self):
        try:
            sent = self.server.sender({"title": "全店托管 · 测试电脑通知", "body": "电脑系统弹窗与提示音工作正常。"})
        except Exception as error:
            log_worker_error("测试电脑通知", error)
            sent = False
        if sent:
            self.respond(200, {"ok": True})
        else:
            self.respond(500, {"ok": False, "error": "发送电脑通知失败，请检查系统通知权限。"})

    def handle_request(self):
        self.path = self.path.partition("?")[0]
        status = self.authorize()
        if status:
            self.respond(status, {"ok": False, "error": "令牌无效" if status == 401 else "请求来源不符"})
            return
        if self.command == "OPTIONS":
            self.respond(204, b"")
            return
        if self.command == "GET":
            if self.path in ASSETS:
                name, mime = ASSETS[self.path]
                content = (ROOT / "web" / name).read_text(encoding="utf-8")
                self.respond(200, content.encode("utf-8"), mime)
                return
            if self.path == "/api/health":
                self.respond(200, {"ok": True})
                return
            if self.path == "/api/push-settings":
                self.get_push_settings()
                return
            valid = self.path == "/api/summary"
        else:
            valid = self.path in WRITES
        if not valid:
            self.respond(404, {"ok": False, "error": "接口不存在"})
            return
        conn = db.connect(self.server.db_path)
        try:
            result = {"ok": True}
            if self.command == "GET":
                with conn:
                    conn.execute("BEGIN")
                    result = self.server.engine(conn).summary()
            else:
                data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                if not isinstance(data, dict):
                    raise ValueError("请求体应为对象")
                if self.path == "/api/test-webhook":
                    self.test_webhook(conn)
                    return
                if self.path == "/api/push-settings":
                    self.update_push_settings(conn, data)
                    return
                if self.path == "/api/test-local-notify":
                    self.test_local_notify()
                    return
                if self.path == "/api/open-float":
                    self.open_float_window()
                    return
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    engine = self.server.engine(conn)
                    if self.path == "/api/report":
                        result["accepted"], result["reason"] = engine.report(data)
                        result["refresh_min_minutes"] = int(self.server.config.get("refresh_min_minutes") or 5)
                        result["refresh_max_minutes"] = int(self.server.config.get("refresh_max_minutes") or 8)
                    else:
                        engine.manage(self.path, data)
                # 上报已提交。唤醒通知线程，不让系统通知耗时占用扩展的上报超时窗口。
                self.server.delivery_ready.set()
                if webhook.enabled(self.server.config):
                    self.server.webhook_ready.set()
        except (ValueError, TypeError, KeyError, OverflowError) as error:
            self.respond(400, {"ok": False, "error": str(error)})
            return
        finally:
            conn.close()
        self.respond(200, result)

    do_GET = do_POST = do_OPTIONS = handle_request


def create_server(config, db_path, clock=None, sender=None, config_path=None):
    db.initialize(db_path)
    bind_host = config.get("bind_host", "127.0.0.1")
    server = Monitor((bind_host, config.get("port", 18923)), Handler)
    server.config = config
    server.config_path = config_path
    server.db_path = db_path
    server.clock = clock
    with contextlib.closing(db.connect(db_path)) as conn:
        server.last_beat = server.now(conn)
        if not webhook.enabled(config):
            conn.execute("UPDATE notification_outbox SET webhook_status='expired' WHERE webhook_status='pending'")
    server.last_heartbeat_push = server.last_beat
    server.active_since = {None: server.last_beat}
    server.send_lock = threading.Lock()
    server.delivery_ready = threading.Event()
    server.webhook_ready = threading.Event()
    server.webhook_retry = threading.Event()
    server.sender = sender or notifier.system_notification
    return server


def main(open_dashboard=False):
    directory = ROOT / "data"
    directory.mkdir(exist_ok=True)
    if sys.stdout is None or sys.stderr is None:
        log_file = (directory / "server.log").open("a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = log_file
        if sys.stderr is None:
            sys.stderr = log_file
    config = load_config()
    port = config.get("port", 18923)
    url = f"http://127.0.0.1:{port}/"
    try:
        server = create_server(config, directory / "monitor.db", config_path=ROOT / "config.json")
    except OSError:
        # 服务已在后台运行时，重复双击直接打开看板即可。
        if open_dashboard:
            if sys.platform == "win32":
                os.startfile(url)
            else:
                subprocess.Popen(["open", url])
            return
        raise
    pid_file = directory / "server.pid"
    pid_file.write_text(str(os.getpid()), encoding="utf-8")
    with server:
        stop = threading.Event()
        worker = threading.Thread(target=server.run_maintenance, args=(stop,), daemon=True)
        sender = threading.Thread(target=server.run_notifications, args=(stop,), daemon=True)
        mobile = threading.Thread(target=server.run_webhooks, args=(stop,), daemon=True)
        worker.start()
        sender.start()
        mobile.start()
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"本机看板 {url}  按 Ctrl+C 停止", flush=True)
        try:
            if open_dashboard:
                if sys.platform == "win32":
                    os.startfile(url)
                else:
                    subprocess.Popen(["open", url])
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            server.delivery_ready.set()
            server.webhook_ready.set()
            worker.join()
            sender.join()
            mobile.join()
            with contextlib.suppress(OSError):
                if pid_file.exists() and pid_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
                    pid_file.unlink()


if __name__ == "__main__":
    main(open_dashboard="--open-dashboard" in sys.argv[1:])
