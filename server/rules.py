"""店铺数据合并与告警。写操作由 app 在同一 BEGIN IMMEDIATE 事务内调用。"""
import json
import secrets

if __package__:
    from . import db, webhook
else:
    import db
    import webhook


MINUTE = 60_000
LEVELS = ("none", "info", "warn", "critical", "emergency")
SOURCES = {"info": "info", "range_report": "report", "item_list": "list"}
LABELS = {"info": "预算", "report": "报表", "list": "商品列表"}
INFO_FIELDS = ("enable_status", "budget_limit_cents", "plan_cash_spend_cents",
               "remain_ratio_bp", "is_over_deducted", "alert_type", "plan_total_ad_num")
REPORT_FIELDS = ("report_cash_spend_cents", "coupon_spend_cents", "marketing_spend_cents",
                 "total_orders", "net_orders")


def stale_threshold_ms(config):
    """动态掉线/过期阈值：未配置刷新上限时兼容旧的 10 分钟；否则至少 2 轮最大刷新周期 + 2 分钟。"""
    max_min = (config or {}).get("refresh_max_minutes")
    if max_min is None:
        return 10 * MINUTE
    return max(10, int(max_min) * 2 + 2) * MINUTE


def in_business_hours(now, config):
    start, end = config.get("business_hours", [0, 24])
    hour = (now // 3600000 + 8) % 24
    return start <= hour < end if start < end else hour >= start or hour < end


def yuan(cents):
    return f"¥{cents // 100}.{cents % 100:02d}"


def number(value):
    return type(value) is int and value >= 0


def identity(value):
    if isinstance(value, str) and value.isdecimal():
        value = int(value)
    if not number(value) or not value:
        raise ValueError("缺少有效 ID")
    return value


def budget_state(row):
    if row["enable_status"] == 0:
        return "disabled"
    if row["info_error"]:
        return "missing"
    if row["info_captured_at"] is None:
        return "pending"
    if row["budget_limit_cents"] == 0:
        return "unlimited"
    return "active"


def newer(conn, platform, captured, old_platform, old_captured):
    if old_captured is None:
        return True
    current = db.platform_ms(conn, platform)
    previous = db.platform_ms(conn, old_platform)
    if current is not None and previous is not None and current != previous:
        return current > previous
    return captured > old_captured


class Engine:
    def __init__(self, conn, now, config, active_since=None):
        self.conn = conn
        self.now = now
        self.date = db.day(conn, now)
        self.config = config
        # 掉线计时起点。None 键为服务启动或唤醒时刻，店铺键为恢复监控时刻。
        self.active_since = {} if active_since is None else active_since
        self.basis = config.get("spend_basis", "cash")
        self.cost_key = "marketing_spend_cents" if self.basis == "marketing" else "plan_cash_spend_cents"

    def one(self, sql, args=()):
        return self.conn.execute(sql, args).fetchone()

    def shop(self, mall):
        return self.one("""
            SELECT r.*, d.* FROM shop_registry r LEFT JOIN shop_daily_state d
            ON r.mall_id=d.mall_id AND d.stat_date=? WHERE r.mall_id=?
        """, (self.date, mall))

    def update_day(self, mall, **fields):
        # 列名只取自以下各来源的固定映射。
        columns = ", ".join(name + "=?" for name in fields)
        self.conn.execute(f"UPDATE shop_daily_state SET {columns} WHERE mall_id=? AND stat_date=?",
                          (*fields.values(), mall, self.date))

    def alert(self, shop, rule, level="none", message="", value=None, goods=0, step=None):
        """同键只保留一个当前级别。已通知值只由发送成功回执推进。"""
        key = (shop["mall_id"], rule, goods, self.date)
        old = self.one("""SELECT * FROM alert_states
            WHERE mall_id=? AND rule_type=? AND goods_id=? AND stat_date=?""", key)
        prev = old["current_severity"] if old else "none"
        if level == prev == "none":
            return
        escalate = LEVELS.index(level) > LEVELS.index(prev)
        # 进入某一级别时查当天的静音记录，包括恢复后再次触发和换计划后的首次触发。
        muted = level != "none" and self.one("""SELECT 1 FROM alert_mutes
            WHERE mall_id=? AND rule_type=? AND goods_id=? AND stat_date=? AND severity=?""",
            (*key, level)) is not None
        repeat = (step and prev == level and old["last_notified_value"] is not None
                  and value >= old["last_notified_value"] + step)
        self.conn.execute("""
            INSERT INTO alert_states(mall_id,rule_type,goods_id,stat_date,current_severity,
                message,last_observed_value,updated_at,muted_severity) VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(mall_id,rule_type,goods_id,stat_date) DO UPDATE SET
                current_severity=excluded.current_severity, message=excluded.message,
                last_observed_value=excluded.last_observed_value, updated_at=excluded.updated_at,
                muted_severity=excluded.muted_severity
        """, (*key, level, message, value, self.now, level if muted else None))
        match = "mall_id=? AND rule_type=? AND goods_id=? AND stat_date=?"
        if level != prev:
            db.expire_pending(self.conn, match, key)
        if muted or not (escalate or repeat):
            return
        if repeat:
            # 两路都未成功时沿用已有待发记录，重试耗尽的同一档也不再入队。
            threshold = value - (value - old["last_notified_value"]) % step
            if self.one(f"""SELECT 1 FROM notification_outbox WHERE {match} AND severity=?
                AND sent_at IS NULL AND webhook_sent_at IS NULL
                AND (status='pending' OR webhook_status='pending' OR (metric_value>=? AND created_at>=?))""",
                (*key, level, threshold, old["last_notified_at"])):
                return
            # 一路已成功且达到下一档时，落后的渠道只需投递最新一档。
            db.expire_pending(self.conn, match, key)
        self.conn.execute("""
            INSERT INTO notification_outbox(mall_id,rule_type,goods_id,stat_date,event_id,
                severity,metric_value,title,body,created_at,webhook_status) VALUES (?,?,?,?,?,?,?,?,?,?,?)
        """, (*key, secrets.token_hex(16), level, value, "全店托管 · " + shop["shop_alias"],
              message, self.now, "pending" if webhook.enabled(self.config) else "disabled"))

    def budget(self, shop, snapshot=False):
        limit = shop["budget_limit_cents"]
        cost = shop[self.cost_key]
        state = budget_state(shop)
        platform = []
        if shop["is_over_deducted"]:
            platform.append("平台标记超扣")
        if shop["alert_type"]:
            platform.append(f"平台预算告警码 {shop['alert_type']}")
        self.alert(shop, "platform_budget_alert", "critical" if platform else "none",
                   "，".join(platform))
        if state == "disabled" or limit == 0:
            self.alert(shop, "budget")
            self.alert(shop, "budget_velocity")
            return
        if state != "active" or cost is None:
            # 缺少本轮数值不能证明预算恢复。留存上次告警和静音，由字段告警标明异常。
            return
        bp = cost * 10000 // limit
        if bp >= 12000:
            level, text = "emergency", f"已超额 {yuan(cost-limit)}，达到限额的 {bp/100:.2f}%"
        elif cost >= limit:
            level = "critical"
            text = "已达限额" if cost == limit else "超额 " + yuan(cost-limit)
        elif bp >= shop["budget_warn_pct"] * 100:
            level, text = "warn", f"预算已用 {bp / 100:.2f}%"
        else:
            level, text = "none", ""
        self.alert(shop, "budget", level, f"{text} · {yuan(cost)} / {yuan(limit)}", bp,
                   step=500 if level == "critical" else None)
        at = shop["report_captured_at" if self.basis == "marketing" else "info_captured_at"]
        key = (shop["mall_id"], self.date, shop["plan_id"])
        if snapshot:
            self.conn.execute("""INSERT INTO spend_snapshots
                (mall_id,stat_date,plan_id,captured_at,spend_cents,budget_limit_cents,basis)
                VALUES (?,?,?,?,?,?,?) ON CONFLICT(mall_id,stat_date,plan_id,captured_at)
                DO UPDATE SET spend_cents=excluded.spend_cents,budget_limit_cents=excluded.budget_limit_cents
            """, (*key, at, cost, limit, self.basis))
        base = self.one("""SELECT captured_at,spend_cents FROM spend_snapshots
            WHERE mall_id=? AND stat_date=? AND plan_id=? AND basis=?
            AND captured_at BETWEEN ? AND ? ORDER BY captured_at LIMIT 1""",
            (*key, self.basis, at-15*MINUTE, at-10*MINUTE))
        if base and base["spend_cents"] < cost < limit:
            left = (limit-cost)*(at-base["captured_at"]) / ((cost-base["spend_cents"])*MINUTE)
            if left <= 30:
                self.alert(shop, "budget_velocity", "warn", f"按近期消耗预计 {left:.1f} 分钟内触顶", cost)
                return
        self.alert(shop, "budget_velocity")

    def check_orders(self, shop, item, watch):
        goods = item["goods_id"]
        count = item["net_order_num"]
        threshold = watch["order_threshold"] or shop["default_order_threshold"]
        reached = count >= threshold if watch["operator"] == ">=" else count > threshold
        self.alert(shop, "cold_start_orders", "critical" if reached else "none",
                   f"{item['ad_name'] or goods} · 今日净成交 {count} 单，已达提醒条件", count, goods, step=3)

    def observe_stage(self, shop, item):
        key = (shop["mall_id"], item["goods_id"])
        stage = item["data_accumulation_status"]
        watch = self.one("SELECT * FROM watchlist WHERE mall_id=? AND goods_id=?", key)
        if not watch and stage == 2:
            self.conn.execute("INSERT INTO watchlist(mall_id,goods_id,watch_mode,operator) VALUES(?,?,'auto_stage1','>')", key)
            watch = self.one("SELECT * FROM watchlist WHERE mall_id=? AND goods_id=?", key)
        if not watch or watch["watch_mode"] == "ignored":
            return
        exiting = watch["last_known_stage"] == 2 and stage == 1
        if watch["watch_mode"] == "auto_stage1" and stage == 1 and not exiting:
            # 手动指定自动模式时若商品已经成熟，不能把成熟期成交当作冷启动成交。
            self.conn.execute("DELETE FROM watchlist WHERE mall_id=? AND goods_id=?", key)
            self.alert(shop, "cold_start_orders", goods=key[1])
            return
        self.check_orders(shop, item, watch)
        if stage not in (1, 2):
            # 已监控商品仍判定成交，最近一次有效阶段和成功时间留待下次确认。
            return
        if exiting:
            self.alert(shop, "cold_start_exit", "info",
                       f"{item['ad_name'] or key[1]} · 已退出冷启动，今日净成交 {item['net_order_num']} 单",
                       item["net_order_num"], key[1])
            if watch["watch_mode"] == "auto_stage1":
                self.conn.execute("DELETE FROM watchlist WHERE mall_id=? AND goods_id=?", key)
                return
        elif stage == 2:
            self.alert(shop, "cold_start_exit", goods=key[1])
        self.conn.execute("""UPDATE watchlist SET last_known_stage=?,last_seen_at=?,last_name=?
            WHERE mall_id=? AND goods_id=?""", (stage, item["captured_at"], item["ad_name"], *key))

    def merge_list(self, shop, data, captured, platform):
        meta = data["list_meta"]
        items = data["items"]
        fields = set()
        seen = set()
        if not number(meta.get("total_ad_num")) or not isinstance(items, list):
            return "total_ad_num / items"
        if not items and meta["total_ad_num"] and meta.get("page_no", 1) == 1:
            fields.add("items")
        for item in items:
            try:
                goods = identity(item.get("goods_id"))
            except ValueError:
                fields.add("goods_id")
                continue
            if goods in seen:
                continue
            seen.add(goods)
            stage = item.get("data_accumulation_status")
            if type(stage) is not int or stage not in (1, 2):
                fields.add("推广阶段未知")
                stage = None
            if not number(item.get("order_num")) or not number(item.get("net_order_num")):
                fields.add("order_num / net_order_num")
                continue
            key = (shop["mall_id"], goods, self.date)
            previous = self.one("SELECT * FROM shop_items WHERE mall_id=? AND goods_id=? AND stat_date=?", key)
            if previous and not newer(self.conn, platform, captured, previous["platform_updated_at"], previous["captured_at"]):
                continue
            self.conn.execute("""INSERT OR REPLACE INTO shop_items
                (mall_id,goods_id,stat_date,plan_id,ad_id,ad_name,ad_status,data_accumulation_status,
                 order_num,net_order_num,platform_updated_at,captured_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (*key, shop["plan_id"], item.get("ad_id"), item.get("ad_name") or f"商品 {goods}",
                 item.get("ad_status"), stage, item["order_num"],
                 item["net_order_num"], platform, captured))
            saved = self.one("SELECT * FROM shop_items WHERE mall_id=? AND goods_id=? AND stat_date=?", key)
            self.observe_stage(shop, saved)
        self.update_day(shop["mall_id"], list_total_ad_num=meta["total_ad_num"],
                        list_returned_ad_num=len(items), list_returned_goods_num=len(seen))
        return "、".join(sorted(fields))

    def list_complete(self, shop):
        """最近一次成功列表已含全部托管商品，此时才能把缺席视为移出托管。"""
        total, hosted = shop["list_total_ad_num"], shop["plan_total_ad_num"]
        if hosted is None and shop["pending_info"]:
            # 跨日首轮的预算尚待确认统计日，其中的托管总数与统计日无关，可直接核对。
            hosted = json.loads(shop["pending_info"])["plan_total_ad_num"]
        # 与预算接口的托管总数核对，避免把未识别的阶段筛选结果当成完整列表。
        return (shop["list_captured_at"] is not None and not shop["list_error"]
                and total is not None and number(hosted)
                and shop["list_returned_ad_num"] >= total >= hosted)

    def items_and_coverage(self, shop):
        mall = shop["mall_id"]
        rows = self.conn.execute("""
            WITH ids AS (
                SELECT goods_id FROM shop_items WHERE mall_id=? AND stat_date=?
                UNION SELECT goods_id FROM watchlist WHERE mall_id=? AND watch_mode!='ignored'
            )
            SELECT ids.goods_id,i.ad_id,coalesce(i.ad_name,w.last_name) ad_name,i.ad_status,
                i.data_accumulation_status,i.order_num,i.net_order_num,i.platform_updated_at,
                i.captured_at,w.watch_mode,w.last_known_stage,w.last_seen_at,
                coalesce(w.order_threshold,?) order_threshold,coalesce(w.operator,'>=') operator
            FROM ids LEFT JOIN shop_items i ON i.goods_id=ids.goods_id AND i.mall_id=? AND i.stat_date=?
            LEFT JOIN watchlist w ON w.goods_id=ids.goods_id AND w.mall_id=?
            ORDER BY w.watch_mode IN ('manual','auto_stage1') DESC, i.order_num DESC, ids.goods_id
        """, (mall, self.date, mall, shop["default_order_threshold"], mall, self.date, mall))
        items = []
        complete = self.list_complete(shop)
        coverage = dict(watched=0, round=0, recent=0, partial=False, unknown=False)
        for row in rows:
            item = dict(row)
            ts = item["captured_at"]
            watched = item["watch_mode"] in ("auto_stage1", "manual")
            known = item["data_accumulation_status"] in (1, 2)
            last_valid = ts if known else item["last_seen_at"]
            item.update(watched=watched, in_round=known and ts == shop["list_captured_at"],
                        recent=last_valid is not None and last_valid >= self.now - 10*MINUTE
                        and (known or db.day(self.conn, last_valid) == self.date))
            # 名单仍保留，商品重新托管后自动恢复监控，并能判断期间是否退出冷启动。
            item["removed"] = complete and not item["in_round"]
            if watched and not item["removed"]:
                coverage["watched"] += 1
                coverage["round"] += int(item["in_round"])
                coverage["recent"] += int(item["recent"])
            items.append(item)
        total = shop["list_total_ad_num"]
        loaded = shop["list_returned_ad_num"]
        coverage["unknown"] = total is None or loaded is None or loaded < total
        coverage["partial"] = (coverage["recent"] < coverage["watched"]
                               or coverage["round"] < coverage["watched"]
                               or (total is not None and coverage["unknown"]))
        return items, coverage

    def state_alerts(self, shop):
        errors = [LABELS[k] + "缺少有效字段：" + shop[k + "_error"]
                  for k in LABELS if shop[k + "_error"]]
        # 翻到其他页，也不能替上一页尚未重新确认的名单商品解除阶段异常。
        if not shop["list_error"] and not self.list_complete(shop) and self.one("""
            SELECT 1 FROM shop_items i JOIN watchlist w USING(mall_id, goods_id)
            WHERE i.mall_id=? AND i.stat_date=? AND i.data_accumulation_status IS NULL
            AND w.watch_mode!='ignored' LIMIT 1""", (shop["mall_id"], self.date)):
            errors.append("名单中仍有商品推广阶段未知")
        self.alert(shop, "field_missing", "info" if errors else "none", "，".join(errors))
        state = shop["page_state"]
        messages = {"captcha": "出现安全验证，请人工处理", "login_expired": "登录失效，请重新登录",
                    "identity_error": "本次采集无法确认店铺或计划归属", "dom_mismatch": "页面与接口数据不一致"}
        self.alert(shop, "page_state", "info" if state in messages else "none", messages.get(state, ""))
        since = max(self.active_since.get(None, 0), self.active_since.get(shop["mall_id"], 0))
        stale_ms = stale_threshold_ms(self.config)
        stale_min = stale_ms // MINUTE
        for name, label in LABELS.items():
            last = shop[f"last_{name}_success_at"] or shop["registered_at"]
            offline = self.now - max(last, since) > stale_ms
            self.alert(shop, "offline_" + name, "info" if offline else "none",
                       f"{label}超过 {stale_min} 分钟未成功更新")
        delayed = []
        has_hosted = shop["enable_status"] != 0 and not (
            shop["plan_total_ad_num"] == 0 and (shop["list_total_ad_num"] or 0) == 0
        )
        if has_hosted and in_business_hours(self.now, self.config):
            for name in ("report", "list"):
                at = db.platform_ms(self.conn, shop[name + "_platform_updated_at"])
                # 启动、唤醒或恢复监控后尚未重新取数，旧的平台时间不能说明平台延迟。
                if (shop[f"last_{name}_success_at"] or 0) < since:
                    continue
                if at is not None and self.now - at > 30*MINUTE:
                    delayed.append(LABELS[name])
        self.alert(shop, "platform_delay", "info" if delayed else "none",
                   "、".join(delayed) + "平台数据延迟超过 30 分钟")

    def coverage_alert(self, shop):
        # 当日尚无列表或列表已超时，交由列表掉线提醒，不重复报覆盖不全。
        last = shop["last_list_success_at"]
        if shop["list_captured_at"] is None or last is None or self.now - last > stale_threshold_ms(self.config):
            return
        _, coverage = self.items_and_coverage(shop)
        text = f"名单本轮 {coverage['round']}/{coverage['watched']}，近 10 分钟 {coverage['recent']} 件"
        if coverage["unknown"]:
            text += "，全店名单总数未知"
        self.alert(shop, "coverage_incomplete", "info" if coverage["partial"] else "none", text)

    def scan(self):
        for row in self.conn.execute("SELECT mall_id FROM shop_registry WHERE is_monitored=1"):
            shop = self.shop(row["mall_id"])
            self.state_alerts(shop)
            self.coverage_alert(shop)

    def switch_plan(self, mall, plan):
        key = (mall, self.date)
        # 三路掉线及其待发通知归店铺，换计划不重发。各级静音独立保存在 alert_mutes。
        self.conn.execute("DELETE FROM shop_items WHERE mall_id=? AND stat_date=?", key)
        self.conn.execute("DELETE FROM shop_daily_state WHERE mall_id=? AND stat_date=?", key)
        self.conn.execute("""DELETE FROM alert_states
            WHERE mall_id=? AND stat_date=? AND rule_type NOT GLOB 'offline_*'""", key)
        db.expire_pending(self.conn, "mall_id=? AND stat_date=? AND rule_type NOT GLOB 'offline_*'", key)
        self.conn.execute("DELETE FROM watchlist WHERE mall_id=? AND watch_mode='auto_stage1'", (mall,))
        self.conn.execute("UPDATE watchlist SET last_known_stage=NULL,last_seen_at=NULL WHERE mall_id=?", (mall,))
        self.conn.execute("INSERT INTO shop_daily_state(mall_id,stat_date,plan_id) VALUES (?,?,?)",
                          (*key, plan))

    def report(self, data):
        source = data["source_api"]
        mall, captured = identity(data["mall_id"]), data["captured_at"]
        if not number(captured):
            raise ValueError("captured_at 应为毫秒时间戳")
        if db.day(self.conn, captured) != self.date or data.get("stat_date", self.date) != self.date:
            return False, "not_today"
        if source in ("range_report", "item_list") and data.get("stat_date") != self.date:
            return False, "unconfirmed_date"
        if data.get("is_filtered_view") or data.get("list_meta", {}).get("is_filtered_view"):
            return False, "filtered"
        if source not in SOURCES and source != "page_state":
            raise ValueError("未知来源")
        default_alias = f"店铺 {mall}"
        shop_name = data.get("shop_name")
        shop_name = shop_name.strip()[:64] if isinstance(shop_name, str) and shop_name.strip() else ""
        default_warn_pct = 100 - int(self.config.get("webhook_remain_warn_pct", 20))
        default_order_threshold = int(self.config.get("default_net_order_threshold", 5))
        self.conn.execute("""INSERT INTO shop_registry(mall_id,shop_alias,budget_warn_pct,default_order_threshold,registered_at)
            VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING""",
            (mall, shop_name or default_alias, default_warn_pct, default_order_threshold, self.now))
        if shop_name:
            # 仅在仍为默认名称「店铺 ID」时自动回填真实店铺名，不覆盖运营手动改过的别名。
            self.conn.execute("""UPDATE shop_registry SET shop_alias=?
                WHERE mall_id=? AND shop_alias=?""", (shop_name, mall, default_alias))
        key = (mall, self.date)
        self.conn.execute("INSERT OR IGNORE INTO shop_daily_state(mall_id,stat_date) VALUES (?,?)", key)
        shop = self.shop(mall)
        if not shop["is_monitored"]:
            return False, "paused"
        if source == "page_state":
            if captured <= (shop["page_state_at"] or 0):
                return False, "older"
            self.update_day(mall, page_state=data["state"], page_state_reason=data.get("reason"),
                            page_state_at=captured)
            self.state_alerts(self.shop(mall))
            return True, "ok"

        name = SOURCES[source]
        payload = data.get("payload", {})
        disabled = source == "info" and payload.get("enable_status") is False
        plan = (shop["plan_id"] if disabled and not data.get("plan_id") else identity(data.get("plan_id")))
        platform = data.get("platform_updated_at") if source != "info" else None
        if isinstance(platform, int):
            platform = self.one("SELECT datetime(?/1000, 'unixepoch','+8 hours')", (platform,))[0]
        previous = shop[name + "_platform_updated_at"] if name != "info" else None
        if not newer(self.conn, platform, captured, previous, shop[name + "_captured_at"]):
            return False, "older"
        if source == "info" and captured <= (shop["pending_at"] or 0):
            return False, "older"
        if source == "info" and not disabled and not data.get("stat_date"):
            # 跨日以该店当日报表为准，切换计划清空报表列后仍保留统计日确认。
            rollover = db.day(self.conn, shop["registered_at"]) < self.date
            confirmed = db.day(self.conn, shop["last_report_success_at"]) == self.date
            if rollover and not confirmed:
                pending = {k: payload.get(k) for k in INFO_FIELDS}
                self.update_day(mall, pending_info=json.dumps(pending), pending_at=captured)
                return False, "awaiting_today"
        if shop["plan_id"] is not None and shop["plan_id"] != plan:
            if source != "info":
                return False, "other_plan"
            self.switch_plan(mall, plan)
        elif shop["plan_id"] is None:
            self.update_day(mall, plan_id=plan)

        error = ""
        if source == "info":
            valid = {k: payload.get(k) for k in INFO_FIELDS}
            missing = []
            if type(valid["enable_status"]) is not bool:
                missing.append("enable_status")
                valid["enable_status"] = None
            for field in ("budget_limit_cents", "plan_cash_spend_cents"):
                if not number(valid[field]):
                    valid[field] = None
                    if not disabled:
                        missing.append(field)
            error = "、".join(missing)
            self.update_day(mall, **valid, pending_info=None, pending_at=None,
                            info_captured_at=captured, info_error=error)
        elif source == "range_report":
            values = {k: payload.get(k) for k in REPORT_FIELDS}
            # 部分未开通结算券的店铺接口不返回 coupon_spend_cents / marketing_spend_cents，缺省按 0 / 现金花费补齐。
            if values["coupon_spend_cents"] is None:
                values["coupon_spend_cents"] = 0
            if values["marketing_spend_cents"] is None and number(values["report_cash_spend_cents"]):
                values["marketing_spend_cents"] = values["report_cash_spend_cents"] + (
                    values["coupon_spend_cents"] if number(values["coupon_spend_cents"]) else 0
                )
            missing = [k for k, v in values.items() if not number(v)]
            error = "、".join(missing)
            if error:
                self.update_day(mall, report_error=error)
            else:
                self.update_day(mall, **values, report_captured_at=captured,
                                report_platform_updated_at=platform, report_error="")
        else:
            error = self.merge_list(self.shop(mall), data, captured, platform)
            if error:
                self.update_day(mall, list_error=error)
            else:
                self.update_day(mall, list_captured_at=captured,
                                list_platform_updated_at=platform, list_error="")

        if not error:
            col = "last_" + name + "_success_at"
            self.conn.execute(f"UPDATE shop_registry SET {col}=max(coalesce({col},0),?) WHERE mall_id=?",
                              (captured, mall))
            if source in ("info", "item_list") and captured > (shop["page_state_at"] or 0):
                self.update_day(mall, page_state="ok", page_state_reason=None, page_state_at=captured)
        shop = self.shop(mall)
        if source == "info" or (source == "range_report" and self.basis == "marketing" and not error):
            cost_source = "info" if self.basis == "cash" else "range_report"
            self.budget(shop, snapshot=(source == cost_source and not error))
        if source == "item_list":
            self.coverage_alert(shop)
        self.state_alerts(shop)
        return (False, "field_missing") if error else (True, "ok")

    def mute(self, data):
        key = (identity(data["mall_id"]), data["rule_type"], int(data.get("goods_id", 0)),
               self.date, data["severity"])
        result = self.conn.execute("""UPDATE alert_states SET muted_severity=current_severity
            WHERE mall_id=? AND rule_type=? AND goods_id=? AND stat_date=? AND current_severity=?""", key)
        if not result.rowcount:
            raise ValueError("提醒已更新，请重新查看")
        self.conn.execute("""INSERT OR IGNORE INTO alert_mutes
            (mall_id,rule_type,goods_id,stat_date,severity) VALUES (?,?,?,?,?)""", key)
        db.expire_pending(self.conn, "mall_id=? AND rule_type=? AND goods_id=? AND stat_date=? AND severity=?", key)

    def set_monitored(self, mall, enabled):
        if type(enabled) is not bool:
            raise ValueError("监控状态应为布尔值")
        changed = self.conn.execute("UPDATE shop_registry SET is_monitored=? WHERE mall_id=? AND is_monitored<>?",
                                    (enabled, mall, enabled)).rowcount
        if not changed:
            return
        if enabled:
            self.active_since[mall] = self.now
            return
        # 当日静音独立保存在 alert_mutes，恢复监控后仍有效。
        self.conn.execute("DELETE FROM alert_states WHERE mall_id=? AND stat_date=?", (mall, self.date))
        db.expire_pending(self.conn, "mall_id=?", (mall,))

    def manage(self, path, data):
        mall = identity(data["mall_id"])
        shop = self.shop(mall)
        if not shop:
            raise ValueError("店铺未登记")
        if path == "/api/mute":
            self.mute(data)
            return
        if path == "/api/shop-alias":
            alias = data["shop_alias"].strip()
            if not alias:
                raise ValueError("请输入别名")
            self.conn.execute("UPDATE shop_registry SET shop_alias=? WHERE mall_id=?", (alias, mall))
            return

        if "is_monitored" in data:
            self.set_monitored(mall, data["is_monitored"])
            return
        if not shop["is_monitored"]:
            raise ValueError("店铺已停用监控，请先恢复")
        if not data.get("goods_id"):
            warn = int(data.get("budget_warn_pct", shop["budget_warn_pct"]))
            threshold = int(data.get("default_order_threshold", shop["default_order_threshold"]))
            if not 1 <= warn <= 100 or threshold < 1:
                raise ValueError("预算比例应为 1～100，单数应为正整数")
            self.conn.execute("""UPDATE shop_registry SET budget_warn_pct=?,default_order_threshold=?
                WHERE mall_id=?""", (warn, threshold, mall))
            shop = self.shop(mall)
            self.budget(shop)
            for row in self.conn.execute("""SELECT i.* FROM shop_items i JOIN watchlist w
                USING(mall_id,goods_id) WHERE i.mall_id=? AND i.stat_date=?
                AND w.order_threshold IS NULL AND w.watch_mode!='ignored'""", (mall, self.date)):
                self.observe_stage(shop, row)
            return

        goods = identity(data["goods_id"])
        mode = data["watch_mode"]
        threshold = data.get("order_threshold")
        op = data.get("operator", ">=")
        if mode not in ("manual", "ignored", "auto_stage1") or op not in (">", ">="):
            raise ValueError("监控模式或比较符无效")
        if threshold is not None:
            threshold = identity(threshold)
        self.conn.execute("""INSERT INTO watchlist(mall_id,goods_id,watch_mode,order_threshold,operator)
            VALUES(?,?,?,?,?) ON CONFLICT(mall_id,goods_id) DO UPDATE SET
            watch_mode=excluded.watch_mode,order_threshold=excluded.order_threshold,operator=excluded.operator
        """, (mall, goods, mode, threshold, op))
        item = self.one("SELECT * FROM shop_items WHERE mall_id=? AND goods_id=? AND stat_date=?",
                        (mall, goods, self.date))
        if mode == "ignored":
            self.alert(shop, "cold_start_orders", goods=goods)
            self.alert(shop, "cold_start_exit", goods=goods)
        elif item:
            self.observe_stage(shop, item)
        self.coverage_alert(shop)

    def summary(self):
        shops = []
        for row in self.conn.execute("SELECT mall_id FROM shop_registry WHERE is_monitored=1 ORDER BY mall_id"):
            shop = dict(self.shop(row["mall_id"]))
            # 停用时清除了告警，恢复前的快照不能证明店铺当前正常。
            shop["resumed_at"] = self.active_since.get(shop["mall_id"], 0)
            shop["items"], shop["coverage"] = self.items_and_coverage(shop)
            shop.pop("pending_info", None)
            shop["budget_state"] = budget_state(shop)
            shop["spend_cents"] = shop[self.cost_key]
            alerts = self.conn.execute("""SELECT rule_type,goods_id,current_severity AS severity,
                muted_severity,message,updated_at FROM alert_states
                WHERE mall_id=? AND stat_date=? AND current_severity!='none' ORDER BY updated_at DESC""",
                (shop["mall_id"], self.date))
            shop["alerts"] = [dict(a, muted=a["severity"] == a["muted_severity"]) for a in alerts]
            shop["severity"] = max((a["severity"] for a in shop["alerts"]), key=LEVELS.index, default="none")
            shops.append(shop)
        shops.sort(key=lambda s: LEVELS.index(s["severity"]), reverse=True)
        events = self.conn.execute("""SELECT o.*, r.shop_alias FROM notification_outbox o
            JOIN shop_registry r USING(mall_id) WHERE o.stat_date=?
            ORDER BY o.created_at DESC, o.rowid DESC LIMIT 100""", (self.date,))
        paused = self.conn.execute("""SELECT mall_id,shop_alias FROM shop_registry
            WHERE is_monitored=0 ORDER BY mall_id""")
        return dict(ok=True, now=self.now, stat_date=self.date, spend_basis=self.basis,
                    stale_ms=stale_threshold_ms(self.config),
                    refresh_min_minutes=int(self.config.get("refresh_min_minutes") or 5),
                    refresh_max_minutes=int(self.config.get("refresh_max_minutes") or 8),
                    shops=shops, paused_shops=[dict(row) for row in paused], events=[dict(row) for row in events])
