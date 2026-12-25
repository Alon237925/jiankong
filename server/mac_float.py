"""macOS 原生单行置顶悬浮条（深色极简 HUD 风格，纯标准库 tkinter）。"""
import json
import os
from pathlib import Path
import random
import subprocess
import tkinter as tk
import urllib.request

ROOT = Path(__file__).resolve().parent
PID_FILE = ROOT / "data" / "float.pid"
LEVELS = ["none", "info", "warn", "critical", "emergency"]

# 现代深色磨砂 HUD 配色（在任意浅色/深色网页上都清晰、精致、不突兀）
BG = "#151c19"
BG_ELEV = "#1d2723"
BG_HOVER = "#27352f"
BG_ROW_ALT = "#19221e"
BG_HOT = "#2b191b"
BORDER = "#2a3832"
DIVIDER = "#222e29"
TEXT = "#f2f7f4"
MUTED = "#8ea39a"
GREEN = "#34d399"
GREEN_BTN = "#15805d"
GREEN_BTN_HOVER = "#19976e"
AMBER = "#fbbf24"
RED = "#f87171"
RED_BG = "#3b1d20"
FONT = "PingFang SC"


def load_server_info():
    cfg_path = ROOT / "config.json"
    cfg = {}
    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            cfg = {}
    port = int(cfg.get("port") or 18923)
    token = cfg.get("admin_token") or ""
    return f"http://127.0.0.1:{port}", token


def short_num(cents):
    if cents is None:
        return "—"
    v = cents / 100
    if v.is_integer():
        return str(int(v))
    return f"{v:.2f}".rstrip("0").rstrip(".")


def shop_title(shop):
    return shop.get("shop_alias") or f"店铺 {shop.get('mall_id')}"


def cold_over_count(shop):
    return sum(1 for a in shop.get("alerts") or [] if a.get("rule_type") == "cold_start_orders")


def shop_quota(shop):
    if shop.get("budget_state") == "disabled":
        return "未开启", "normal"
    s = shop.get("spend_cents")
    c = shop.get("budget_limit_cents")
    if s is None:
        return "—", "normal"
    text = f"{short_num(s)}/{short_num(c)}" if c and c > 0 else short_num(s)
    state = "normal"
    if shop.get("budget_state") == "active" and c and c > 0:
        if s >= c or shop.get("is_over_deducted"):
            state = "over"
        elif (s * 10000 / c) >= (shop.get("budget_warn_pct") or 80) * 100:
            state = "near"
    return text, state


def shop_level(shop):
    sev = shop.get("severity") or "none"
    return sev if sev in LEVELS else "none"


class FloatBar:
    def __init__(self):
        self.base_url, self.token = load_server_info()
        self.root = tk.Tk()
        self.root.title("全店额度监控")
        self.root.overrideredirect(True)
        try:
            self.root.tk.call("::tk::unsupported::MacWindowStyle", "style", self.root._w, "plain", "none")
        except tk.TclError:
            pass
        self.root.attributes("-topmost", True)
        try:
            self.root.attributes("-alpha", 0.96)
        except tk.TclError:
            pass
        self.root.configure(bg=BORDER)

        self.expanded = False
        self.shops = []
        self.connected = False
        self.sync_time = ""
        self.selected_mall_id = None
        self.user_picked = False
        self._drag_x = 0
        self._drag_y = 0

        # 1px 精致暗色描边
        self.outer = tk.Frame(self.root, bg=BG, bd=0, highlightthickness=0)
        self.outer.pack(fill="both", expand=True, padx=1, pady=1)

        self._build_single()
        self._build_panel()
        self._show_mode()

        sw = self.root.winfo_screenwidth()
        self.root.update_idletasks()
        self.root.geometry(f"+{max(20, sw - 340)}+64")

        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.poll()

    def _bind_drag(self, widget):
        widget.bind("<ButtonPress-1>", self._start_drag)
        widget.bind("<B1-Motion>", self._on_drag)

    def _start_drag(self, event):
        self._drag_x = event.x_root - self.root.winfo_x()
        self._drag_y = event.y_root - self.root.winfo_y()

    def _on_drag(self, event):
        self.root.geometry(f"+{event.x_root - self._drag_x}+{event.y_root - self._drag_y}")

    def _pill_btn(self, parent, text, cmd, bg=BG_ELEV, hover=BG_HOVER, fg=TEXT, padx=8, pady=2, size=11, bold=False):
        weight = "bold" if bold else "normal"
        lbl = tk.Label(
            parent, text=text, bg=bg, fg=fg,
            font=(FONT, size, weight), padx=padx, pady=pady,
            cursor="pointinghand", bd=0, highlightthickness=0,
        )
        lbl.bind("<Button-1>", lambda _e: cmd())
        lbl.bind("<Enter>", lambda _e: lbl.configure(bg=hover))
        lbl.bind("<Leave>", lambda _e: lbl.configure(bg=bg))
        return lbl

    def _build_single(self):
        self.single = tk.Frame(self.outer, bg=BG, padx=8, pady=6)
        self._bind_drag(self.single)

        # 上下切换箭头
        self.btn_prev = self._pill_btn(self.single, "▲", lambda: self.step(-1), padx=6, pady=2, size=8, fg=MUTED)
        self.btn_prev.pack(side="left", padx=(0, 2))
        self.btn_next = self._pill_btn(self.single, "▼", lambda: self.step(1), padx=6, pady=2, size=8, fg=MUTED)
        self.btn_next.pack(side="left", padx=(0, 8))

        # 状态小圆点
        self.dot = tk.Label(self.single, text="●", bg=BG, fg=GREEN, font=(FONT, 9))
        self.dot.pack(side="left", padx=(0, 5))
        self._bind_drag(self.dot)

        # 店名 + 额度
        self.lbl_name = tk.Label(self.single, text="连接中…", bg=BG, fg=TEXT, font=(FONT, 12, "bold"))
        self.lbl_name.pack(side="left")
        self._bind_drag(self.lbl_name)

        self.lbl_quota = tk.Label(self.single, text="", bg=BG, fg=TEXT, font=(FONT, 12, "bold"))
        self.lbl_quota.pack(side="left", padx=(8, 0))
        self._bind_drag(self.lbl_quota)

        # 冷启动超单提醒胶囊（无提醒时不 pack，零留白）
        self.lbl_alert = tk.Label(self.single, text="", bg=RED_BG, fg=RED,
                                  font=(FONT, 11, "bold"), padx=7, pady=2)
        self._bind_drag(self.lbl_alert)

        # 右侧：展开 + 关闭
        self.btn_close_s = self._pill_btn(self.single, "×", self.close, bg=BG, hover=BG_ELEV, fg=MUTED, padx=5, pady=1, size=13)
        self.btn_close_s.pack(side="right", padx=(3, 0))

        self.btn_expand = self._pill_btn(self.single, "展开", self.expand, padx=9, pady=2, size=11)
        self.btn_expand.pack(side="right", padx=(10, 0))

    def _build_panel(self):
        self.panel = tk.Frame(self.outer, bg=BG)

        head = tk.Frame(self.panel, bg=BG, padx=12, pady=9)
        head.pack(fill="x")
        self._bind_drag(head)

        self.panel_dot = tk.Label(head, text="●", bg=BG, fg=GREEN, font=(FONT, 9))
        self.panel_dot.pack(side="left", padx=(0, 6))
        self._bind_drag(self.panel_dot)

        self.lbl_panel_title = tk.Label(head, text="全部店铺", bg=BG, fg=TEXT, font=(FONT, 12, "bold"))
        self.lbl_panel_title.pack(side="left")
        self._bind_drag(self.lbl_panel_title)

        self.lbl_sync = tk.Label(head, text="", bg=BG, fg=MUTED, font=(FONT, 10))
        self.lbl_sync.pack(side="left", padx=(8, 0))
        self._bind_drag(self.lbl_sync)

        btn_x = self._pill_btn(head, "×", self.close, bg=BG, hover=BG_ELEV, fg=MUTED, padx=5, pady=1, size=13)
        btn_x.pack(side="right", padx=(4, 0))

        btn_board = self._pill_btn(head, "看板", self.open_dashboard,
                                   bg=GREEN_BTN, hover=GREEN_BTN_HOVER, fg="#ffffff", padx=10, pady=2, size=11, bold=True)
        btn_board.pack(side="right", padx=(6, 0))

        btn_collapse = self._pill_btn(head, "收起", self.collapse, padx=9, pady=2, size=11)
        btn_collapse.pack(side="right")

        tk.Frame(self.panel, bg=DIVIDER, height=1).pack(fill="x")

        # 表头（与表体共享精确像素列宽，严格对齐）
        th = tk.Frame(self.panel, bg=BG_ELEV, padx=12, pady=6)
        th.pack(fill="x")
        th.grid_columnconfigure(0, minsize=164, weight=1)
        th.grid_columnconfigure(1, minsize=110)
        th.grid_columnconfigure(2, minsize=86)
        tk.Label(th, text="店铺名", bg=BG_ELEV, fg=MUTED, font=(FONT, 11, "bold"),
                 anchor="w").grid(row=0, column=0, sticky="w")
        tk.Label(th, text="花费 / 额度", bg=BG_ELEV, fg=MUTED, font=(FONT, 11, "bold"),
                 anchor="e").grid(row=0, column=1, sticky="e")
        tk.Label(th, text="冷启动超单", bg=BG_ELEV, fg=MUTED, font=(FONT, 11, "bold"),
                 anchor="e").grid(row=0, column=2, sticky="e")

        tk.Frame(self.panel, bg=DIVIDER, height=1).pack(fill="x")

        # 表体（与表头同宽 384px，鼠标滚轮滚动）
        self.canvas = tk.Canvas(self.panel, bg=BG, bd=0, highlightthickness=0, width=384, height=120)
        self.rows_frame = tk.Frame(self.canvas, bg=BG)
        self.rows_frame.bind("<Configure>", lambda _e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas_win = self.canvas.create_window((0, 0), window=self.rows_frame, anchor="nw", width=384)
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self.canvas_win, width=e.width))
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind_all("<MouseWheel>", lambda e: self.canvas.yview_scroll(int(-1 * e.delta), "units") if self.expanded else None)

    def _show_mode(self):
        if self.expanded:
            self.single.pack_forget()
            self.panel.pack(fill="both", expand=True)
        else:
            self.panel.pack_forget()
            self.single.pack(fill="both", expand=True)
        self._fit_geometry()

    def _fit_geometry(self):
        x, y = self.root.winfo_x(), self.root.winfo_y()
        self.root.update_idletasks()
        w = self.root.winfo_reqwidth()
        h = self.root.winfo_reqheight()
        if x > 0 or y > 0:
            self.root.geometry(f"{w}x{h}+{x}+{y}")
        else:
            self.root.geometry(f"{w}x{h}")

    def expand(self):
        self.expanded = True
        self.render()
        self._show_mode()

    def collapse(self):
        self.expanded = False
        self.render()
        self._show_mode()

    def open_dashboard(self):
        subprocess.Popen(["open", self.base_url + "/"])

    def close(self):
        try:
            if PID_FILE.exists() and PID_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
                PID_FILE.unlink()
        except OSError:
            pass
        self.root.destroy()

    def pick_shop(self):
        if not self.shops:
            return None
        if self.user_picked and self.selected_mall_id is not None:
            for s in self.shops:
                if s["mall_id"] == self.selected_mall_id:
                    return s
        for s in self.shops:
            if cold_over_count(s) > 0:
                self.selected_mall_id = s["mall_id"]
                return s
        for s in self.shops:
            if s["mall_id"] == self.selected_mall_id:
                return s
        chosen = random.choice(self.shops)
        self.selected_mall_id = chosen["mall_id"]
        return chosen

    def step(self, delta):
        if len(self.shops) <= 1:
            return
        cur = self.pick_shop()
        idx = next((i for i, s in enumerate(self.shops) if s["mall_id"] == cur["mall_id"]), 0)
        nxt = self.shops[(idx + delta) % len(self.shops)]
        self.selected_mall_id = nxt["mall_id"]
        self.user_picked = True
        self.render()
        self._fit_geometry()

    def render(self):
        if not self.expanded:
            if not self.connected:
                self.dot.configure(fg=RED)
                self.lbl_name.configure(text="服务未连接", fg=RED)
                self.lbl_quota.configure(text="")
                self.lbl_alert.pack_forget()
                return
            shop = self.pick_shop()
            if not shop:
                self.dot.configure(fg=MUTED)
                self.lbl_name.configure(text="暂无监控店铺", fg=MUTED)
                self.lbl_quota.configure(text="")
                self.lbl_alert.pack_forget()
                return
            name = shop_title(shop)
            if len(name) > 10:
                name = name[:10] + "…"
            q_text, q_state = shop_quota(shop)
            over_cold = cold_over_count(shop)
            threshold = shop.get("default_order_threshold") or 5

            dot_color = RED if (over_cold > 0 or q_state == "over") else (AMBER if q_state == "near" else GREEN)
            self.dot.configure(fg=dot_color)
            self.lbl_name.configure(text=name, fg=TEXT)
            q_fg = RED if q_state == "over" else (AMBER if q_state == "near" else "#cfe0d9")
            self.lbl_quota.configure(text=q_text, fg=q_fg)

            if over_cold > 0:
                self.lbl_alert.configure(text=f"冷启动 {over_cold} 条超{threshold}单")
                self.lbl_alert.pack(side="left", padx=(8, 0))
            else:
                self.lbl_alert.pack_forget()
            return

        # 展开态三列 N 行
        has_hot = any(cold_over_count(s) > 0 for s in self.shops)
        self.panel_dot.configure(fg=RED if (not self.connected or has_hot) else GREEN)
        self.lbl_panel_title.configure(text=f"全部店铺 · {len(self.shops)}")
        self.lbl_sync.configure(text=("同步 " if self.connected else "断线 ") + self.sync_time)

        for child in self.rows_frame.winfo_children():
            child.destroy()

        if not self.shops:
            tk.Label(self.rows_frame, text="暂无监控店铺" if self.connected else "服务中断，等待重连",
                     bg=BG, fg=MUTED, font=(FONT, 11), pady=18).pack(fill="x")
            self.canvas.configure(height=60)
            return

        for idx, shop in enumerate(self.shops):
            over_cold = cold_over_count(shop)
            q_text, q_state = shop_quota(shop)
            bg = BG_HOT if over_cold > 0 else (BG if idx % 2 == 0 else BG_ROW_ALT)
            row = tk.Frame(self.rows_frame, bg=bg, padx=12, pady=7)
            row.pack(fill="x")
            row.grid_columnconfigure(0, minsize=164, weight=1)
            row.grid_columnconfigure(1, minsize=110)
            row.grid_columnconfigure(2, minsize=86)
            name = shop_title(shop)
            if len(name) > 12:
                name = name[:12] + "…"
            tk.Label(row, text=name, bg=bg, fg=TEXT, font=(FONT, 11, "bold" if over_cold else "normal"),
                     anchor="w").grid(row=0, column=0, sticky="w")
            q_fg = RED if q_state == "over" else (AMBER if q_state == "near" else "#cfe0d9")
            tk.Label(row, text=q_text, bg=bg, fg=q_fg, font=(FONT, 11, "bold" if q_state != "normal" else "normal"),
                     anchor="e").grid(row=0, column=1, sticky="e")
            if over_cold > 0:
                tk.Label(row, text=f"{over_cold} 条", bg=RED_BG, fg=RED,
                         font=(FONT, 10, "bold"), padx=7, pady=1).grid(row=0, column=2, sticky="e")
            else:
                tk.Label(row, text="0", bg=bg, fg=MUTED, font=(FONT, 11),
                         anchor="e").grid(row=0, column=2, sticky="e")
            if idx < len(self.shops) - 1:
                tk.Frame(self.rows_frame, bg=DIVIDER, height=1).pack(fill="x")

        tk.Frame(self.rows_frame, bg=BG, height=6).pack(fill="x")
        self.rows_frame.update_idletasks()
        actual_h = self.rows_frame.winfo_reqheight()
        self.canvas.configure(height=min(320, max(48, actual_h)))

    def poll(self):
        try:
            req = urllib.request.Request(self.base_url + "/api/summary")
            if self.token:
                req.add_header("Authorization", "Bearer " + self.token)
            with urllib.request.urlopen(req, timeout=3) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            self.connected = bool(data.get("ok"))
            shops = data.get("shops") or []
            shops.sort(key=lambda s: (cold_over_count(s), LEVELS.index(shop_level(s))), reverse=True)
            self.shops = shops
            now_ms = data.get("now") or 0
            if now_ms:
                sec = (now_ms // 1000 + 8 * 3600) % 86400
                self.sync_time = f"{sec // 3600:02d}:{(sec % 3600) // 60:02d}:{sec % 60:02d}"
        except Exception:
            self.connected = False
        self.render()
        self._fit_geometry()
        self.root.after(5000, self.poll)

    def run(self):
        PID_FILE.parent.mkdir(exist_ok=True)
        PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
        try:
            self.root.mainloop()
        finally:
            try:
                if PID_FILE.exists() and PID_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
                    PID_FILE.unlink()
            except OSError:
                pass


if __name__ == "__main__":
    FloatBar().run()
