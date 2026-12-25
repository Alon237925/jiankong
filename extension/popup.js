const el = id => document.getElementById(id);
const sources = ["info", "range_report", "item_list"];
const statusText = {
  waiting: "等待首次采集", ok: "监控中", skipped_busy: "本轮已跳过",
  captcha: "等待验证", login_expired: "请重新登录", away: "已离开推广页", identity_error: "归属异常"
};
const hints = {
  skipped_busy: "检测到操作或弹窗，下一轮将重新检查。",
  captcha: "已暂停刷新。完成人工验证后，返回全店托管并刷新一次。",
  login_expired: "已暂停刷新。请登录后返回全店托管页面。",
  away: "已暂停刷新。回到全店托管页面并取得新数据后自动恢复。"
};
let tabId;
let enabled = false;

function render(view) {
  if (view.error) {
    el("note").textContent = view.error;
    return;
  }
  enabled = view.enabled;
  const now = Date.now();
  const rMin = Math.max(1, Number(view.refresh_min_minutes) || 5);
  const rMax = Math.max(rMin, Number(view.refresh_max_minutes) || 8);
  const staleMs = Math.max(10, rMax * 2 + 2) * 60000;
  let stale = false;
  for (const key of sources) {
    const last = view.last?.[key];
    const expired = last && now - last > staleMs;
    const time = last ? new Date(last).toLocaleTimeString("zh-CN", { hour12: false }) : "待更新";
    const error = view.errors?.[key];
    el(key).textContent = !enabled ? "—" : error || (expired ? "过期 · " + time : time);
    el(key).classList.toggle("warning", !!expired || !!error);
    stale ||= expired;
  }
  const normal = enabled && view.status === "ok";
  el("status").textContent = !enabled ? "未指定" :
    normal && stale ? "数据过期" : normal && view.note ? "待检查" : statusText[view.status];
  el("status").className = "badge" + (!enabled ? "" : normal && !stale && !view.note ? " live" : " attention");
  const rangeText = rMin === rMax ? `每 ${rMin} 分钟刷新一次` : `每 ${rMin}～${rMax} 分钟随机刷新一次`;
  el("note").textContent = !view.configured ? "打开设置，填写本机服务提供的上报密钥。" :
    !enabled ? (view.target ? "请确认已选中「全店托管」。指定后仅此页签会定时刷新。" :
      "请先进入拼多多营销后台的「商品推广 → 全店托管」页面。") :
    hints[view.status] || view.note || `显示各来源最近一次成功上报时间。${rangeText}。`;
  el("toggle").disabled = !enabled && (!view.target || !view.configured);
  el("toggle").textContent = enabled ? "取消监控此页签" : "设为监控页签";
}

el("open").onclick = () => chrome.runtime.sendMessage({ type: "dashboard" });
el("toggle").onclick = async () => {
  el("toggle").disabled = true;
  render(await chrome.runtime.sendMessage({ type: "monitor", tabId, enabled: !enabled }));
};

async function load() {
  const [active] = await chrome.tabs.query({ active: true, currentWindow: true });
  tabId = active.id;
  const update = async () => render(await chrome.runtime.sendMessage({ type: "status", tabId }));
  await update();
  chrome.storage.onChanged.addListener((changes, area) => {
    if (area === "session" && changes["monitor:" + tabId]) update();
  });
}
load();
