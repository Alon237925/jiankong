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
WRITES = ("/api/report", "/api/mute", "/api/watchlist", "/api/shop-alias", "/api/test-webhook")


def load_config():
    path = ROOT / "config.json"
    try:
        with path.open(encoding="utf-8") as f:
            config = json.load(f)
    except FileNotFoundError:
        with (ROOT / "config.example.json").open(encoding="utf-8") as f:
            config = json.load(f)
    generated = {}
    for key in ("report_token", "admin_token"):
        if not config.get(key):
            generated[key] = config[key] = secrets.token_urlsafe(32)
    if config["report_token"] == config["admin_token"]:
        raise ValueError("上报和管理令牌必须不同")
    if generated:
        with path.open("w", encoding="utf-8") as f:
            if os.name == "posix":
                os.chmod(path, 0o600)
            json.dump(config, f, indent=2, ensure_ascii=False)
            f.write("\n")
        print("首次生成的令牌如下，请分别填入扩展与本机看板。后续可从 server/config.json 查看。")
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
        for text in notifier.heartbeat_messages(summary):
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

            notifier.dispatch(conn, self.now, self.config, send, retry, remote=True)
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
        hosts = (f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}")
        if host not in hosts or len(self.headers.get_all("Host", [])) != 1:
            return 403
        report = self.path == "/api/report"
        if len(self.headers.get_all("Origin", [])) > 1:
            return 403
        if report:
            if origin is not None and origin != EXTENSION_ORIGIN:
                return 403
        elif origin is not None and origin != "http://" + host:
            return 403
        if self.command == "OPTIONS":
            return 0 if report and origin == EXTENSION_ORIGIN else 403
        if self.command == "GET" and (self.path in ASSETS or self.path == "/api/health"):
            return 0
        if self.command == "POST" and not report and origin is None:
            return 403
        key = "report_token" if report else "admin_token"
        auth = self.headers.get("Authorization", "")
        if not secrets.compare_digest(auth.encode(), ("Bearer " + self.server.config[key]).encode()):
            return 401
        return 0

    def test_webhook(self, conn):
        config = self.server.config
        if not webhook.enabled(config):
            self.respond(400, {"ok": False, "error": "请在本机配置中启用 Webhook 并填写地址，然后重启服务。"})
            return
        # 请求方不能指定接收地址或正文。错误响应不包含平台回执、URL 或异常内容。
        try:
            sent = webhook.send(config, "全店托管 · 测试推送\n本机服务在线，机器人连接测试。", self.server.now(conn))
        except Exception as error:
            log_worker_error("测试推送", error)
            sent = False
        if sent:
            self.respond(200, {"ok": True})
        else:
            self.respond(502, {"ok": False, "error": "测试推送未受理，请检查网络、机器人类型、地址及安全设置。"})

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
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    engine = self.server.engine(conn)
                    if self.path == "/api/report":
                        result["accepted"], result["reason"] = engine.report(data)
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


def create_server(config, db_path, clock=None, sender=None):
    db.initialize(db_path)
    server = Monitor(("127.0.0.1", config.get("port", 18923)), Handler)
    server.config = config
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
    config = load_config()
    directory = ROOT / "data"
    directory.mkdir(exist_ok=True)
    with create_server(config, directory / "monitor.db") as server:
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


if __name__ == "__main__":
    main(open_dashboard="--open-dashboard" in sys.argv[1:])
