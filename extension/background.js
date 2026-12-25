const ORIGIN = "https://yingxiao.pinduoduo.com";
const FALLBACK_DEFAULTS = {
  server_url: "http://127.0.0.1:18923", port: 18923, report_token: "", debug: false,
  refresh_min_minutes: 5, refresh_max_minutes: 8
};
let bundledDefaultsPromise;
function bundledDefaults() {
  if (!bundledDefaultsPromise) {
    bundledDefaultsPromise = fetch(chrome.runtime.getURL("defaults.json"))
      .then(r => (r.ok ? r.json() : {}))
      .catch(() => ({}));
  }
  return bundledDefaultsPromise;
}
function normalizeServerUrl(url, port) {
  const raw = String(url || "").trim().replace(/\/+$/, "");
  if (raw && /^https?:\/\//i.test(raw)) return raw;
  return "http://127.0.0.1:" + (Number(port) || 18923);
}
const session = chrome.storage.session;
const local = chrome.storage.local;
const storageReady = local.setAccessLevel({ accessLevel: "TRUSTED_CONTEXTS" });
const locks = new Map();
const pending = new Map();
const reasons = {
  awaiting_today: "等待当日报表确认统计日",
  unconfirmed_date: "未确认报表日期",
  not_today: "非当日数据",
  filtered: "筛选结果已跳过",
  field_missing: "缺少有效字段",
  older: "已忽略旧数据",
  other_plan: "计划与当前店铺不一致",
  paused: "此店铺已在看板停用监控"
};
const key = id => "monitor:" + id;
const alarmName = id => "refresh:" + id;
const today = ms => new Date(ms + 8 * 3600000).toISOString().slice(0, 10);
const currentTab = async id => (await session.get(key(id)))[key(id)];
const save = (id, state) => session.set({ [key(id)]: state });

async function settings() {
  await storageReady;
  const bundled = await bundledDefaults();
  const base = { ...FALLBACK_DEFAULTS, ...bundled };
  const stored = await local.get(base);
  const server_url = normalizeServerUrl(stored.server_url, stored.port);
  return { ...stored, server_url };
}

// 同一页签串行修改绑定，独立页签仍能并行上报。
function serial(id, task) {
  const previous = locks.get(id) || Promise.resolve();
  const result = previous.then(task, task);
  locks.set(id, result);
  const release = () => { if (locks.get(id) === result) locks.delete(id); };
  result.then(release, release);
  return result;
}

function route(url) {
  if (!url) return "away";
  const u = new URL(url);
  if (u.origin === ORIGIN && /^\/goods\/promotion\/list\/?$/.test(u.pathname)) return "list";
  if (/(^|\.)pinduoduo\.com$/.test(u.hostname)) {
    if (/login|passport|signin/i.test(u.hostname + u.pathname)) return "login_expired";
    if (/verify|captcha/i.test(u.hostname + u.pathname)) return "captcha";
  }
  return "away";
}

async function connection(success) {
  const { failures } = await session.get({ failures: 0 });
  const count = success ? 0 : failures + 1;
  if (count === failures) return;
  await session.set({ failures: count });
  if (count === 3) {
    await chrome.action.setBadgeBackgroundColor({ color: "#C23037" });
    await chrome.action.setBadgeText({ text: "!" });
    await chrome.notifications.create("local-offline", {
      type: "basic", iconUrl: "icon.png", title: "本机监控服务未连接",
      message: "连续三次上报失败，请检查本机服务、端口和上报密钥。"
    });
  } else if (success && failures >= 3) {
    await chrome.action.setBadgeText({ text: "" });
    await chrome.notifications.clear("local-offline");
  }
}

async function report(state, record) {
  const { server_url, report_token, debug } = await settings();
  const headers = { "Content-Type": "application/json" };
  if (report_token) headers.Authorization = "Bearer " + report_token;
  let response, result;
  try {
    response = await fetch(server_url + "/api/report", {
      method: "POST",
      headers,
      body: JSON.stringify(record),
      signal: AbortSignal.timeout(6000)
    });
    if (response.ok) result = await response.json();
  } catch {
    state.note = "监控服务未连接，请检查服务器地址与网络";
  }
  const success = response?.ok && result?.ok;
  await serial("connection", () => connection(success));
  if (!success) {
    if (response) state.note = [401, 403].includes(response.status)
      ? "本机拒绝上报，检查上报密钥和扩展 ID" : "上报失败，HTTP " + response.status;
    return false;
  }
  state.note = "";
  if (Number.isInteger(result.refresh_min_minutes) && Number.isInteger(result.refresh_max_minutes)) {
    const rMin = Math.max(1, Math.min(60, result.refresh_min_minutes));
    const rMax = Math.max(rMin, Math.min(60, result.refresh_max_minutes));
    const cur = await settings();
    if (cur.refresh_min_minutes !== rMin || cur.refresh_max_minutes !== rMax) {
      await local.set({ refresh_min_minutes: rMin, refresh_max_minutes: rMax });
    }
  }
  if (debug) {
    const outcome = record.source_api === "page_state" ? record.reason :
      result.accepted ? "采集成功" : reasons[result.reason] || "未采纳";
    console.info("[Phase 0]", record.source_api, new Date(record.captured_at).toISOString(), outcome);
  }
  if (record.source_api === "page_state") return true;
  if (result.accepted === false) {
    state.errors[record.source_api] = reasons[result.reason] || "本次未采纳";
    return false;
  }
  delete state.errors[record.source_api];
  state.last[record.source_api] = record.captured_at;
  return true;
}

async function pageState(id, state, name, reason) {
  state.status = name;
  // 重定向登录时允许用上一已确认店铺标记登录失效，绝不拿旧绑定关联新报表。
  const mall = state.binding?.mall_id ??
    (["captcha", "login_expired"].includes(name) ? state.lastShop?.mall_id : null);
  if (mall) {
    await report(state, {
      source_api: "page_state", mall_id: mall, tab_id: id,
      captured_at: Date.now(), state: name, reason
    });
  }
}

async function pause(id, state, name, reason) {
  if (state.paused === name) return;
  state.paused = name;
  pending.delete(id);
  await pageState(id, state, name, reason);
}

function startSession(id, state, pageSessionId, documentId) {
  pending.delete(id);
  state.pageSessionId = pageSessionId;
  state.documentId = documentId;
  state.binding = null;
  state.errors = {};
  state.infoSeq = 0;
}

function waitForInfo(id, state, message) {
  const queue = pending.get(id) || [];
  pending.set(id, queue);
  queue.push(message);
  setTimeout(() => serial(id, async () => {
    if (pending.get(id) !== queue) return;
    queue.splice(queue.indexOf(message), 1);
    if (!queue.length) pending.delete(id);
    const live = await currentTab(id);
    if (live?.pageSessionId !== state.pageSessionId) return;
    live.status = "identity_error";
    live.note = "10 秒未确认店铺归属，已忽略本次数据";
    await save(id, live);
  }), Math.max(0, message.capturedAt + 10000 - Date.now()));
}

async function sendBound(id, state, msg) {
  const { source, data, summary, capturedAt, seq } = msg;
  const bound = state.binding;
  if (seq < bound.startSeq || !bound.plan_id) return;
  const { mall_id, plan_id } = bound;
  if (source === "range_report") {
    // 校验 entityId 与当前店铺一致，且若有 planId 则匹配当前全店托管计划。
    if (summary.entities?.length && summary.entities.some(e => e !== String(mall_id))) {
      await pageState(id, state, "identity_error", "identity_mismatch");
      state.errors[source] = "店铺或计划与当前页不符";
      return;
    }
    if (summary.plans.some(p => p !== String(plan_id))) return;
  } else if (summary.plans.some(p => p !== String(plan_id)) ||
      data.items?.some(item => String(item.mall_id) !== String(mall_id))) {
    await pageState(id, state, "identity_error", "identity_mismatch");
    state.errors[source] = "店铺或计划与当前页不符";
    return;
  }
  const record = {
    source_api: source, mall_id, plan_id, stat_date: today(capturedAt),
    platform_updated_at: data.platform_updated_at, captured_at: capturedAt,
    ...(summary.mallName ? { shop_name: summary.mallName } : {})
  };
  if (source === "range_report") {
    record.payload = data.payload;
  } else {
    record.list_meta = {
      total_ad_num: data.total, returned_ad_num: data.items.length,
      page_no: summary.page, is_filtered_view: false
    };
    record.items = data.items.map(({ mall_id: _, ...item }) => item);
  }
  const accepted = await report(state, record);
  if (accepted && source === "item_list") await resume(id, state);
}

async function resume(id, state) {
  if (state.paused || state.status === "skipped_busy" || state.status === "identity_error") {
    state.paused = null;
    await pageState(id, state, "ok", "valid_response");
  } else {
    state.status = "ok";
  }
}

async function bindInfo(id, state, msg) {
  const { data, seq, capturedAt } = msg;
  if (seq <= state.infoSeq) return;
  if (!data?.mall_id || (!data.plan_id && data.payload.enable_status !== false)) {
    pending.delete(id);
    state.binding = null;
    state.infoSeq = seq;
    state.note = "无法确认店铺或计划归属";
    return;
  }
  const { mall_id, plan_id = null, payload } = data;
  const previous = state.binding;
  const changed = previous && (previous.mall_id !== mall_id || previous.plan_id !== plan_id);
  if (state.lastShop?.mall_id !== mall_id || state.lastShop?.plan_id !== plan_id) {
    state.last = {};
    state.errors = {};
  }
  state.lastShop = { mall_id, plan_id };
  state.infoSeq = seq;
  state.binding = { mall_id, plan_id, startSeq: changed ? seq : previous?.startSeq || 0 };
  const queue = pending.get(id) || [];
  pending.delete(id);
  const confirmed = Date.now();
  const accepted = await report(state, {
    source_api: "info", mall_id, plan_id, tab_id: id, page_session_id: state.pageSessionId,
    captured_at: capturedAt, payload,
    ...(msg.summary?.mallName ? { shop_name: msg.summary.mallName } : {})
  });
  if (accepted) await resume(id, state);
  for (const queued of queue) {
    if (confirmed - queued.capturedAt <= 10000) await sendBound(id, state, queued);
  }
}

async function sample(id, state, msg) {
  const { summary, source, data, capturedAt } = msg;
  if (today(msg.startedAt) !== today(capturedAt)) {
    state.errors[source] = "已忽略跨日返回的旧请求";
    return;
  }
  if (source === "info") return bindInfo(id, state, msg);
  if (source !== "item_list" && source !== "range_report") return;

  const { debug } = await settings();
  const name = source === "item_list" ? "v3/list" : "queryRangeReport";
  const day = today(capturedAt);
  let skipped = "";
  let silentSkip = false;
  if (summary.unreadable) skipped = "请求体无法解析";
  else if (!data) skipped = "非全店托管响应或响应为空";
  else if (summary.filtered) skipped = "关键词或商品筛选";
  else if (source === "range_report") {
    // 托管数据默认勾选「对比时间：昨日」，以响应体 dailyReportList 日期为准，昨日对比请求静默忽略。
    if (!data.dates.length) skipped = "缺少可核对的当日报表日期";
    else if (data.dates.some(d => d !== day)) {
      skipped = "对比昨日或历史日期报表";
      silentSkip = true;
    } else if (!summary.scenes.length || summary.scenes.some(s => s !== 3)) {
      // 仅接收 scenesModes 严格为 [3] 的全店托管报表，静默忽略顶部全店汇总（如 [1, 3] 或无 scenesModes）。
      skipped = "其他推广场景";
      silentSkip = true;
    }
  } else {
    if (summary.dates.some(d => d !== day)) skipped = "非当日请求或日期格式待核对";
    else if (summary.scenes.some(s => s !== 3)) skipped = "其他推广场景";
  }
  if (debug) console.info("[Phase 0]", name, "请求键名", summary.keys, skipped || "进入归属判断");
  if (skipped) {
    if (!silentSkip && !state.last[source]) state.errors[source] = skipped;
    return;
  }
  if (!state.binding) return waitForInfo(id, state, msg);
  return sendBound(id, state, msg);
}

async function schedule(id) {
  const s = await settings();
  const minM = Math.max(1, Number(s.refresh_min_minutes) || 5);
  const maxM = Math.max(minM, Number(s.refresh_max_minutes) || 8);
  const delayMs = (minM + Math.random() * (maxM - minM)) * 60000;
  return chrome.alarms.create(alarmName(id), { when: Date.now() + delayMs });
}

async function disable(id) {
  pending.delete(id);
  await session.remove(key(id));
  await chrome.alarms.clear(alarmName(id));
}

async function monitor(id, enabled) {
  if (!enabled) {
    await disable(id);
    await chrome.tabs.sendMessage(id, { type: "monitor", enabled }).catch(() => {});
    return;
  }
  const tab = await chrome.tabs.get(id);
  if (route(tab.url) !== "list") throw Error("请先进入商品推广的全店托管页面");
  const state = { last: {}, errors: {}, infoSeq: 0, status: "waiting", note: "正在自动刷新并采集数据…" };
  const result = await chrome.tabs.sendMessage(id, { type: "monitor", enabled }).catch(() => null);
  if (result) state.pageSessionId = result.pageSessionId;
  await save(id, state);
  await schedule(id);
  await chrome.tabs.reload(id);
}

async function refresh(id) {
  const state = await currentTab(id);
  if (!state) return;
  await schedule(id);
  if (state.paused) return;
  const tab = await chrome.tabs.get(id);
  const current = route(tab.url);
  if (current !== "list") {
    await pause(id, state, current, "navigation");
  } else if (tab.discarded) {
    await chrome.tabs.reload(id);
  } else {
    const result = await chrome.tabs.sendMessage(id, { type: "probe" }).catch(() => null);
    if (!result) {
      state.note = "未连接采集脚本，请手动刷新页面";
    } else if (result.state === "skipped_busy") {
      await pageState(id, state, result.state, result.reason);
    } else if (result.state !== "ok") {
      await pause(id, state, result.state, result.reason);
    } else {
      await chrome.tabs.reload(id);
    }
  }
  await save(id, state);
}

chrome.alarms.onAlarm.addListener(alarm => {
  if (!alarm.name.startsWith("refresh:")) return;
  const id = Number(alarm.name.slice(8));
  serial(id, () => refresh(id));
});

chrome.tabs.onRemoved.addListener(id => serial(id, () => disable(id)));
chrome.tabs.onUpdated.addListener((id, change) => {
  if (!change.url) return;
  serial(id, async () => {
    const state = await currentTab(id);
    if (!state || route(change.url) === "list") return;
    startSession(id, state, null, null);
    await pause(id, state, route(change.url), "navigation");
    await save(id, state);
  });
});

async function fromPage(id, sender, message) {
  const state = await currentTab(id);
  if (message.type === "is-monitored") return { enabled: !!state };
  if (!state) return;
  if (message.type === "session") {
    startSession(id, state, message.pageSessionId, sender.documentId);
  } else if (message.type === "pause") {
    await pause(id, state, message.state, message.reason);
  } else if (message.type === "sample" && message.pageSessionId === state.pageSessionId &&
             (!state.documentId || sender.documentId === state.documentId)) {
    await sample(id, state, message);
  } else return;
  await save(id, state);
}

async function fromExtension(message) {
  const { tabId, type } = message;
  if (type === "settings") {
    const { server_url, port, report_token, debug } = await settings();
    return { server_url, port, configured: !!report_token, debug };
  }
  if (type === "configure") {
    const update = { debug: !!message.debug };
    if (message.server_url) update.server_url = normalizeServerUrl(message.server_url, message.port);
    if (message.port) update.port = message.port;
    if (message.token !== undefined && message.token !== "") update.report_token = message.token;
    await storageReady;
    await local.set(update);
    return { ok: true };
  }
  if (type === "dashboard") {
    const { server_url } = await settings();
    await chrome.tabs.create({ url: server_url + "/" });
    return { ok: true };
  }
  if (type === "monitor") await serial(tabId, () => monitor(tabId, message.enabled));
  const tab = await chrome.tabs.get(tabId);
  const s = await settings();
  const state = await currentTab(tabId);
  return {
    enabled: !!state, target: route(tab.url) === "list", configured: true,
    refresh_min_minutes: Math.max(1, Number(s.refresh_min_minutes) || 5),
    refresh_max_minutes: Math.max(1, Number(s.refresh_max_minutes) || 8),
    last: state?.binding ? state.last : {}, errors: state?.errors,
    status: state?.status, note: state?.note || Object.values(state?.errors || {})[0]
  };
}

chrome.runtime.onMessage.addListener((message, sender, respond) => {
  let operation;
  if (sender.url?.startsWith(chrome.runtime.getURL(""))) {
    operation = fromExtension(message);
  } else if (sender.tab && sender.frameId === 0 && sender.origin === ORIGIN) {
    const id = sender.tab.id;
    operation = serial(id, () => fromPage(id, sender, message));
  } else return;
  operation.then(result => respond(result || {}), () => respond({ error: "无法读取当前页签，请重新打开。" }));
  return true;
});
