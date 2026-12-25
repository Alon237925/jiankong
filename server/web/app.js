'use strict';

const $ = id => document.getElementById(id);
const levels = ['none', 'info', 'warn', 'critical', 'emergency'];
const severityLabel = { none: '正常', info: '需关注', warn: '预警', critical: '告警', emergency: '紧急' };
const budgetLabel = { pending: '待更新', disabled: '托管未开启', missing: '字段缺失', unlimited: '限额为 0（规则不适用）', active: '' };
const watchLabel = { manual: '手动监控', auto_stage1: '自动监控', ignored: '已忽略' };
const pageLabel = {
  skipped_busy: '本次跳过刷新', login_expired: '需重新登录', captcha: '需人工验证',
  identity_error: '归属异常'
};
const rules = {
  budget: '预算进度', budget_velocity: '预计触顶', platform_budget_alert: '平台预算提示',
  cold_start_orders: '成交达标', cold_start_exit: '退出冷启动', coverage_incomplete: '覆盖不全',
  offline_info: '预算掉线', offline_report: '报表掉线', offline_list: '列表掉线',
  field_missing: '字段异常', platform_delay: '平台数据延迟', page_state: '采集页异常'
};
const sources = [['info', '预算'], ['report', '报表'], ['list', '商品列表']];
const staleMs = () => (summary && summary.stale_ms) || 600000;
const timeFormat = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', hourCycle: 'h23', hour: '2-digit', minute: '2-digit', second: '2-digit'
});
const dateFormat = new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Shanghai' });
const amounts = new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const money = cents => cents == null ? '—' : '¥' + amounts.format(cents / 100);
const sum = (shops, field) => shops.reduce((n, shop) => n + shop[field], 0);
const shopTitle = shop => shop.shop_alias || '店铺 ' + shop.mall_id;

let token = localStorage.getItem('admin_token') || '';
let summary;
let connected = false;
let filterMode = 'all';
let searchQuery = '';
let requestNumber = 0;
let editing;
let toastTimer;
let pipWindow;
let pipExpanded = false;
let pipSelectedMallId = null;
let pipUserPicked = false;
let pollTimer;
const expanded = new Set();
const watchOnly = new Set();

function clock(ms) {
  if (!ms) return '待更新';
  const day = dateFormat.format(ms);
  return (day === summary.stat_date ? '' : day.slice(5) + ' ') + timeFormat.format(ms);
}

function element(tag, cls, text) {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  if (text != null) el.textContent = text;
  return el;
}

function icon(name) {
  const ns = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(ns, 'svg');
  const use = document.createElementNS(ns, 'use');
  svg.setAttribute('class', 'icon');
  svg.setAttribute('aria-hidden', 'true');
  use.setAttribute('href', '#' + name);
  svg.append(use);
  return svg;
}

function button(label, cls, action, symbol) {
  const el = element('button', cls, label);
  if (symbol) el.prepend(icon(symbol));
  el.addEventListener('click', action);
  return el;
}

function notice(text) {
  clearTimeout(toastTimer);
  $('toast').textContent = text;
  $('toast').hidden = false;
  toastTimer = setTimeout(() => { $('toast').hidden = true; }, 3500);
}

function disconnect(reason) {
  closeMini();
  requestNumber++;
  token = '';
  connected = false;
  summary = null;
  expanded.clear();
  watchOnly.clear();
  localStorage.removeItem('admin_token');
  $('editor').close();
  $('eventLog').close();
  $('shops').replaceChildren();
  $('events').replaceChildren();
  $('dashboard').hidden = true;
  $('login').hidden = false;
  $('loginError').textContent = reason;
  $('token').focus();
}

async function request(path, body) {
  const headers = {};
  if (token) headers.Authorization = 'Bearer ' + token;
  const options = { headers, cache: 'no-store' };
  if (body) {
    options.method = 'POST';
    options.body = JSON.stringify(body);
    headers['Content-Type'] = 'application/json';
  }
  const res = await fetch('/api/' + path, options);
  const data = await res.json();
  if (!res.ok) {
    const error = new Error(data.error || '请求失败，请重新操作。');
    error.status = res.status;
    throw error;
  }
  return data;
}

async function refresh() {
  const current = ++requestNumber;
  try {
    const data = await request('summary');
    if (current !== requestNumber) return;
    if (token) localStorage.setItem('admin_token', token);
    else localStorage.removeItem('admin_token');
    $('token').value = '';
    $('login').hidden = true;
    $('dashboard').hidden = false;
    connected = true;
    summary = data;
    render();
  } catch (error) {
    if (current !== requestNumber) return;
    if (error.status === 401 || error.status === 403) {
      disconnect('连接被拒绝，请检查是否填写了 admin_token。');
    } else if (summary) {
      connected = false;
      renderStatus();
    } else {
      $('loginError').textContent = '未连接，请检查本机服务是否已启动。';
    }
  }
}

function sourceFresh(shop, source) {
  const success = shop['last_' + source + '_success_at'];
  return shop[source + '_captured_at'] && success && success >= shop.resumed_at && summary.now - success <= staleMs()
    && !shop[source + '_error'];
}

function fresh(shop) {
  return sources.every(([key]) => sourceFresh(shop, key)) &&
    !shop.alerts.some(alert => ['page_state', 'platform_delay'].includes(alert.rule_type));
}

function incomplete(shop) {
  const c = shop.coverage;
  return c.partial || c.unknown || c.round < c.watched || c.recent < c.watched;
}

function level(shop) {
  if (shop.severity && shop.severity !== 'none') return shop.severity;
  if (!fresh(shop) || incomplete(shop) ||
      ['pending', 'missing', 'disabled'].includes(shop.budget_state)) return 'info';
  return 'none';
}

function alertText(shop, alert) {
  const previous = ['budget', 'budget_velocity'].includes(alert.rule_type) &&
    (shop.budget_state === 'missing' || shop.spend_cents == null);
  return previous ? '上次有效数据 · ' + alert.message : alert.message;
}

function shopIssue(shop) {
  const alert = shop.alerts.find(a => a.severity === level(shop));
  if (alert) return alertText(shop, alert);
  const late = sources.find(([key]) => !sourceFresh(shop, key));
  if (late) {
    const [key, label] = late;
    const last = shop['last_' + key + '_success_at'];
    return label + (last ? '上次更新 ' + clock(last) : '待更新');
  }
  if (incomplete(shop)) return shop.coverage.unknown ? '名单总数未知' : '商品覆盖不全';
  return budgetLabel[shop.budget_state] || '部分数据未更新';
}

let miniState = { tone: 'info', status: '等待店铺上报', totals: '', alert: '', time: '' };

function renderStatus() {
  const now = clock(summary.now);
  $('connection').className = connected ? 'online' : 'disconnected';
  $('connection').textContent = connected ? '本机已连接 · ' + now : '服务中断 · 最后同步 ' + now;
  miniState.time = now;
  if (!connected) {
    miniState.tone = 'critical';
    miniState.status = '服务中断';
    miniState.totals = '';
    miniState.alert = '数据已过期，等待重新连接';
  }
  renderMini();
}

function renderOverview(shops) {
  const included = shops.filter(s => fresh(s) && s.spend_cents != null && s.total_orders != null &&
    ['active', 'unlimited'].includes(s.budget_state));
  const activeCount = shops.filter(fresh).length;
  const alerts = shops.flatMap(s => s.alerts);
  const urgent = alerts.filter(a => ['critical', 'emergency'].includes(a.severity));
  const spending = included.length ? money(sum(included, 'spend_cents')) : '—';
  const total = included.length ? sum(included, 'total_orders') : '—';
  const net = included.length && included.every(s => s.net_orders != null) ? sum(included, 'net_orders') : '—';
  const limit = included.some(s => s.budget_state === 'unlimited') ? '含零限额店铺'
    : included.length ? money(sum(included, 'budget_limit_cents')) : '—';
  const basis = summary.spend_basis === 'marketing' ? '总营销花费' : '现金花费';

  $('date').textContent = summary.stat_date;
  $('basis').textContent = '今日' + basis;
  $('spend').textContent = spending;
  $('budget').textContent = '日限额合计  ' + limit;
  $('orders').textContent = total;
  $('net').textContent = '净成交  ' + net + ' 单';
  $('fresh').textContent = activeCount + ' / ' + shops.length;
  const footer = $('footerHint');
  if (footer && summary) {
    const mins = Math.round(staleMs() / 60000);
    const rMin = summary.refresh_min_minutes || 5;
    const rMax = summary.refresh_max_minutes || 8;
    const rangeText = rMin === rMax ? `每 ${rMin} 分钟刷新` : `每 ${rMin}～${rMax} 分钟随机刷新`;
    footer.textContent = `当前采集策略：${rangeText}。合计仅含托管已开启、三路均在近 ${mins} 分钟内更新且花费与单数齐全的店铺。时间为北京时间，金额单位为元。`;
  }
  $('included').textContent = '计入合计  ' + included.length + ' 店';
  $('alertCount').textContent = alerts.length;
  $('urgent').textContent = '其中告警  ' + urgent.length + ' 条';
  $('count').textContent = shops.length;
  $('alertCount').className = urgent.length ? 'urgent-number' : '';

  const first = shops[0];
  const worst = first ? level(first) : 'info';
  miniState.tone = worst;
  miniState.status = first ? severityLabel[worst] + ' · ' + activeCount + '/' + shops.length + ' 店已更新'
    : summary.paused_shops.length ? '所有店铺已停用监控' : '等待店铺上报';
  miniState.totals = first ? basis + ' ' + spending + ' / ' + limit + '  ·  ' + total + ' 单' : '';
  miniState.alert = first && worst !== 'none' ? shopTitle(first) + ' · ' + shopIssue(first) : '';
}

function matchesFilter(shop) {
  if (searchQuery) {
    const q = searchQuery.toLowerCase();
    const hay = (shopTitle(shop) + ' ' + shop.mall_id).toLowerCase();
    if (!hay.includes(q)) return false;
  }
  if (filterMode === 'all') return true;
  if (filterMode === 'attention') return level(shop) !== 'none';
  const cap = shop.budget_limit_cents;
  const spent = shop.spend_cents;
  const active = shop.budget_state === 'active' && cap > 0 && spent != null;
  if (filterMode === 'over') return active && (spent >= cap || shop.is_over_deducted);
  if (filterMode === 'near') {
    if (!active || spent >= cap) return false;
    return (spent * 10000 / cap) >= shop.budget_warn_pct * 100;
  }
  return true;
}

function render() {
  const shops = [...summary.shops].sort((a, b) => levels.indexOf(level(b)) - levels.indexOf(level(a)));
  renderOverview(shops);
  renderStatus();
  const visible = shops.filter(matchesFilter);
  $('empty').hidden = !!(shops.length || summary.paused_shops.length);
  renderPaused();
  $('noAlerts').hidden = !shops.length || !!visible.length;
  $('filter').hidden = !shops.length;
  $('searchShop').hidden = !shops.length;
  for (const btn of $('filter').querySelectorAll('[data-filter]')) {
    btn.setAttribute('aria-pressed', btn.dataset.filter === filterMode);
  }

  // 复用未变化的店铺节点，轮询不会打断输入或重置展开状态。
  const list = $('shops');
  const previous = new Map([...list.children].map(el => [el.id, el]));
  visible.forEach((shop, index) => {
    const id = 'shop-' + shop.mall_id;
    const stamp = JSON.stringify([shop, summary.stat_date, level(shop), sources.map(([k]) => sourceFresh(shop, k))]);
    let row = previous.get(id);
    if (row?.stamp !== stamp) {
      row = shopRow(shop);
      row.id = id;
      row.stamp = stamp;
      previous.get(id)?.remove();
    }
    if (list.children[index] !== row) list.insertBefore(row, list.children[index] || null);
    previous.delete(id);
  });
  previous.forEach(el => el.remove());
  if ($('eventLog').open) renderEvents();
}

function renderPaused() {
  const paused = summary.paused_shops;
  $('paused').hidden = !paused.length;
  $('paused').replaceChildren(element('span', '', '已停用监控'), ...paused.map(shop =>
    button('恢复 ' + shopTitle(shop), 'small-button', async event => {
      event.currentTarget.disabled = true;
      try {
        await request('watchlist', { mall_id: shop.mall_id, is_monitored: true });
        await refresh();
        notice('已恢复监控');
      } catch (error) {
        notice(error.message);
        renderPaused();
      }
    })));
}

function stat(label, value, detail) {
  const group = element('div', 'stat');
  group.append(element('span', '', label), element('strong', '', value));
  if (detail) group.append(element('small', '', detail));
  return group;
}

function budgetStat(shop) {
  const { budget_state, budget_limit_cents: cap, spend_cents: spent } = shop;
  const value = money(spent) + (budget_state === 'active' ? ' / ' + money(cap) : '');
  const box = stat('今日花费 / 日限额', value);
  if (budget_state === 'active' && spent != null && cap > 0) {
    const pct = Math.floor(10000 * spent / cap) / 100;
    const tier = pct >= 100 ? 'critical' : pct >= shop.budget_warn_pct ? 'warn' : 'none';
    const indicator = element('div', 'indicator ' + tier);
    const progress = element('progress');
    progress.max = cap;
    progress.value = spent;
    progress.setAttribute('aria-label', '日限额使用进度');
    indicator.append(progress, element('span', '', pct + '%'));
    box.append(indicator);
  } else {
    box.append(element('small', '', budgetLabel[budget_state] || '待更新'));
  }
  return box;
}

function collection(shop) {
  const row = element('div', 'collection');
  for (const [key, label] of sources) {
    const success = shop['last_' + key + '_success_at'];
    const beforeSwitch = !shop[key + '_captured_at'] && success;
    const text = beforeSwitch ? '待更新（上次 ' + clock(success) + '）' : clock(success);
    row.append(element('span', sourceFresh(shop, key) ? '' : 'stale', label + '  ' + text));
  }
  if (pageLabel[shop.page_state]) row.append(element('b', 'stale', pageLabel[shop.page_state]));
  return row;
}

function alertRow(shop, alert) {
  const row = element('div', 'alert ' + alert.severity);
  const code = alert.goods_id ? ' · #' + alert.goods_id : '';
  row.append(element('b', '', (rules[alert.rule_type] || '提醒') + code), element('span', '', alertText(shop, alert)));
  if (alert.muted) {
    row.append(element('small', '', '今日已知晓'));
  } else {
    row.append(button('今日已知晓', 'mute', async event => {
      const control = event.currentTarget;
      control.disabled = true;
      try {
        await request('mute', {
          mall_id: shop.mall_id, rule_type: alert.rule_type,
          goods_id: alert.goods_id, severity: alert.severity
        });
        await refresh();
        notice('今日不再提醒此项同级告警，升级时仍会提醒。');
      } catch (error) {
        notice(error.message);
        control.disabled = false;
      }
    }));
  }
  return row;
}

function shopRow(shop) {
  const row = element('article', 'shop-card');
  const top = element('div', 'shop-top');
  const id = shop.mall_id;
  const status = level(shop);
  const name = element('div', 'shop-name');
  const tag = status === 'info' && !shop.alerts.length ? budgetLabel[shop.budget_state] || '待更新' : severityLabel[status];
  name.append(element('h3', '', shopTitle(shop)), element('span', 'badge ' + status, tag),
    element('small', '', '店铺 ID ' + id));
  const c = shop.coverage;
  const coverage = stat('本轮名单更新', c.round + ' / ' + c.watched,
    '近 10 分钟覆盖 ' + c.recent + '/' + c.watched);
  if (incomplete(shop)) {
    coverage.append(element('small', 'attention', c.unknown ? '名单总数未知' : '覆盖不全'));
  }
  const controls = element('div', 'row-controls');
  const edit = button('设置', 'small-button', () => editShop(shop), 'settings');
  const details = element('div', 'detail');
  const toggle = button('明细', 'small-button expand', () => {
    if (expanded.has(id)) expanded.delete(id);
    else expanded.add(id);
    showDetails();
  }, 'chevron');
  function showDetails() {
    details.hidden = !expanded.has(id);
    toggle.setAttribute('aria-expanded', !details.hidden);
    if (!details.hidden) renderDetails(shop, details);
  }
  showDetails();
  controls.append(edit, toggle);
  top.append(name, budgetStat(shop),
    stat('成交笔数', shop.total_orders ?? '—', '净成交 ' + (shop.net_orders ?? '—') + ' 单'),
    coverage, controls);
  row.append(top, collection(shop));
  const alerts = [...shop.alerts].sort((a, b) => levels.indexOf(b.severity) - levels.indexOf(a.severity));
  row.append(...alerts.map(a => alertRow(shop, a)), details);
  return row;
}

function renderDetails(shop, details) {
  const id = shop.mall_id;
  const filtered = watchOnly.has(id);
  const metrics = element('div', 'report-metrics');
  metrics.append(
    stat('计划现金花费', money(shop.plan_cash_spend_cents)),
    stat('报表现金花费', money(shop.report_cash_spend_cents)),
    stat('结算券花费', money(shop.coupon_spend_cents)),
    stat('总营销花费', money(shop.marketing_spend_cents)),
    stat('平台剩余比例', shop.remain_ratio_bp == null ? '—' : (shop.remain_ratio_bp / 100).toFixed(2) + '%')
  );
  const meta = element('p', 'meta', [
    '计划 ID ' + (shop.plan_id ?? '待更新'),
    '报表更新时间 ' + (shop.report_platform_updated_at || '—'),
    '列表更新时间 ' + (shop.list_platform_updated_at || '—')
  ].join('　'));
  const toolbar = element('div', 'items-header');
  const listing = shop.list_returned_ad_num == null ? '待更新' : shop.list_returned_ad_num + '/' + shop.list_total_ad_num + ' 条广告';
  toolbar.append(element('h4', '', '商品明细'), element('small', '', '当前页 ' + listing),
    button(filtered ? '显示全部' : '只看名单', 'small-button', () => {
      if (filtered) watchOnly.delete(id);
      else watchOnly.add(id);
      renderDetails(shop, details);
    }),
    button('添加商品', 'small-button accent', () => editItem(shop), 'plus'));
  details.replaceChildren(metrics, meta, toolbar);
  const items = shop.items.filter(item => !filtered || item.watched);
  if (!items.length) {
    details.append(element('p', 'items-empty', filtered ? '监控名单为空' : '暂未取得商品数据'));
    return;
  }
  const scroller = element('div', 'scroll-table');
  const table = element('table');
  const head = table.createTHead().insertRow();
  for (const label of ['商品名称 / ID', '阶段', '成交 / 净成交', '单品花费', '监控 / 阈值', '上次取数', '操作']) {
    head.append(element('th', '', label));
  }
  const tbody = table.createTBody();
  for (const item of items) {
    const row = tbody.insertRow();
    const title = row.insertCell();
    title.append(element('b', '', item.ad_name || item.last_name || '待采集'),
      element('small', '', '#' + item.goods_id));
    const stage = item.data_accumulation_status;
    row.insertCell().textContent = stage === 2 ? '冷启动' : stage === 1 ? '成熟' : item.captured_at == null ? '待更新' : '阶段未知';
    const orders = row.insertCell();
    orders.textContent = (item.order_num ?? '—') + ' / ' + (item.net_order_num ?? '—');
    if (shop.alerts.some(a => a.goods_id === item.goods_id && a.rule_type === 'cold_start_orders')) {
      orders.className = 'urgent-number';
    }
    row.insertCell().textContent = '暂无单品花费';
    const mode = row.insertCell();
    mode.textContent = watchLabel[item.watch_mode] || '未监控';
    if (item.watched) {
      mode.append(element('small', '', (item.operator === '>=' ? '净成交 ≥ ' : '净成交 > ') +
        (item.order_threshold ?? shop.default_order_threshold) + ' 单'));
    }
    const captured = row.insertCell();
    captured.textContent = clock(item.captured_at || item.last_seen_at);
    captured.append(element('small', item.recent && item.in_round ? '' : 'attention',
      item.removed ? '已移出托管' : !item.recent ? '近 10 分钟未取到' : item.in_round ? '本轮已更新' : '本轮未更新'));
    row.insertCell().append(button(item.watched ? '管理' : '加入名单', 'text-button', () => editItem(shop, item)));
  }
  scroller.append(table);
  details.append(scroller);
}

function renderEvents() {
  const log = $('events');
  log.replaceChildren();
  if (!summary.events.length) log.append(element('li', 'items-empty', '暂无通知记录'));
  const states = { disabled: '未启用', sent: '已发送', pending: '待发送', failed: '发送失败', expired: '已过期' };
  for (const entry of summary.events) {
    const row = element('li', 'event ' + entry.severity);
    const label = entry.shop_alias || shopTitle(entry);
    const delivery = element('div', 'delivery-states');
    for (const [channel, status] of [['本机', entry.status], ['Webhook', entry.webhook_status]]) {
      const text = channel === 'Webhook' && status === 'sent' ? '已受理' : states[status] || '未知';
      delivery.append(element('small', status, channel + ' · ' + text));
    }
    row.append(element('b', '', entry.title || label), element('span', '', entry.body),
      element('small', '', [label, clock(entry.created_at)].join(' · ')), delivery);
    log.append(row);
  }
}

function openEditor(title, hint, shop, type) {
  editing = { shop, type };
  $('editShop').hidden = $('editShop').disabled = type !== 'shop';
  $('editItem').hidden = $('editItem').disabled = type !== 'item';
  $('editTitle').textContent = title;
  $('editHint').textContent = hint;
  $('editError').textContent = '';
  $('editor').showModal();
}

const fields = $('editForm').elements;
function editShop(shop) {
  fields.alias.value = shop.shop_alias;
  fields.warnPct.value = shop.budget_warn_pct;
  fields.defaultOrders.value = shop.default_order_threshold;
  fields.monitored.value = '1';
  openEditor('店铺设置', '店铺 ID ' + shop.mall_id, shop, 'shop');
}

function editItem(shop, item) {
  fields.goodsId.value = item?.goods_id ?? '';
  fields.goodsId.readOnly = !!item;
  fields.watchMode.value = item?.watched ? item.watch_mode : 'manual';
  fields.orders.value = item?.order_threshold ?? shop.default_order_threshold;
  fields.operator.value = item?.operator || '>';
  openEditor(item?.watched ? '管理监控商品' : '添加监控商品',
    [shopTitle(shop), item?.ad_name || item?.last_name].filter(Boolean).join(' · '), shop, 'item');
}

$('editForm').addEventListener('submit', async event => {
  event.preventDefault();
  const { shop, type } = editing;
  const mall_id = shop.mall_id;
  $('save').disabled = true;
  $('editError').textContent = '';
  try {
    if (type === 'item') {
      await request('watchlist', {
        mall_id, goods_id: fields.goodsId.value, watch_mode: fields.watchMode.value,
        order_threshold: fields.orders.valueAsNumber, operator: fields.operator.value
      });
    } else {
      const shop_alias = fields.alias.value.trim();
      const budget_warn_pct = fields.warnPct.valueAsNumber;
      const default_order_threshold = fields.defaultOrders.valueAsNumber;
      if (shop_alias !== shop.shop_alias) await request('shop-alias', { mall_id, shop_alias });
      if (budget_warn_pct !== shop.budget_warn_pct || default_order_threshold !== shop.default_order_threshold) {
        await request('watchlist', { mall_id, budget_warn_pct, default_order_threshold });
      }
      if (fields.monitored.value === '0') await request('watchlist', { mall_id, is_monitored: false });
    }
    $('editor').close();
    await refresh();
    notice('已保存');
  } catch (error) {
    $('editError').textContent = error.message;
  } finally {
    $('save').disabled = false;
  }
});

// 两个窗口共用一份汇总，由可见的小窗接手轮询，避免后台主标签页的计时器被节流。
function startPolling() {
  window.clearInterval(pollTimer);
  const poll = () => { if (summary) refresh(); };
  if (pipWindow) pipWindow.setInterval(poll, 5000);
  else pollTimer = window.setInterval(poll, 5000);
}

function miniControls(opening = false) {
  for (const action of document.querySelectorAll('[data-pip]')) {
    action.disabled = opening;
    action.setAttribute('aria-pressed', !!pipWindow);
    action.querySelector('span').textContent = pipWindow ? '关闭小窗' : '置顶小窗';
  }
}

const MINI_COMPACT_W = 268;
const MINI_ALERT_W = 440;
const MINI_COLLAPSED_H = 42;

function miniCollapsedWidth() {
  if (!connected) return 320;
  const shop = pickMiniShop(sortedMiniShops());
  return shop && coldOverCount(shop) > 0 ? MINI_ALERT_W : MINI_COMPACT_W;
}

function shortNum(cents) {
  if (cents == null) return '—';
  const v = cents / 100;
  return Number.isInteger(v) ? String(v) : v.toFixed(2).replace(/\.?0+$/, '');
}

function shopQuotaText(shop) {
  if (shop.budget_state === 'disabled') return '未开启';
  const s = shop.spend_cents;
  const c = shop.budget_limit_cents;
  if (s != null && c > 0) return shortNum(s) + '/' + shortNum(c);
  return shortNum(s);
}

function shopQuotaClass(shop) {
  const s = shop.spend_cents;
  const c = shop.budget_limit_cents;
  if (shop.budget_state !== 'active' || s == null || !(c > 0)) return '';
  if (s >= c || shop.is_over_deducted) return 'over';
  if ((s * 10000 / c) >= shop.budget_warn_pct * 100) return 'near';
  return '';
}

function coldOverCount(shop) {
  return (shop.alerts || []).filter(a => a.rule_type === 'cold_start_orders').length;
}

function sortedMiniShops() {
  return [...(summary?.shops || [])].sort((a, b) => {
    const diff = coldOverCount(b) - coldOverCount(a);
    if (diff !== 0) return diff;
    return levels.indexOf(level(b)) - levels.indexOf(level(a));
  });
}

function pickMiniShop(shops) {
  if (!shops.length) return null;
  if (pipUserPicked && pipSelectedMallId != null) {
    const found = shops.find(s => s.mall_id === pipSelectedMallId);
    if (found) return found;
  }
  const hot = shops.find(s => coldOverCount(s) > 0);
  if (hot) {
    pipSelectedMallId = hot.mall_id;
    return hot;
  }
  const existing = shops.find(s => s.mall_id === pipSelectedMallId);
  if (existing) return existing;
  const randomShop = shops[Math.floor(Math.random() * shops.length)];
  pipSelectedMallId = randomShop.mall_id;
  return randomShop;
}

function stepMiniShop(delta) {
  const shops = sortedMiniShops();
  if (shops.length <= 1) return;
  const current = pickMiniShop(shops);
  const idx = shops.findIndex(s => s.mall_id === current?.mall_id);
  const next = shops[(idx + delta + shops.length) % shops.length];
  pipSelectedMallId = next.mall_id;
  pipUserPicked = true;
  renderMini();
  resizeMini();
}

function miniExpandedHeight(count) {
  return Math.min(420, Math.max(170, 88 + Math.max(1, count) * 33));
}

function resizeMini() {
  if (!pipWindow || pipWindow.closed) return;
  try {
    const dw = Math.max(0, (pipWindow.outerWidth || 0) - (pipWindow.innerWidth || 0));
    const dh = Math.max(0, (pipWindow.outerHeight || 0) - (pipWindow.innerHeight || 0));
    if (pipExpanded) {
      const count = summary?.shops?.length || 1;
      pipWindow.resizeTo(400 + dw, miniExpandedHeight(count) + dh);
    } else {
      pipWindow.resizeTo(miniCollapsedWidth() + dw, MINI_COLLAPSED_H + dh);
    }
  } catch {
    // 部分浏览器在非用户手势下限制调整大小，忽略即可。
  }
}

function renderMini() {
  if (!pipWindow || pipWindow.closed) return;
  const doc = pipWindow.document;
  const root = doc.querySelector('.mini');
  const shops = sortedMiniShops();

  doc.getElementById('miniSingle').hidden = pipExpanded;
  doc.getElementById('miniPanel').hidden = !pipExpanded;

  if (!pipExpanded) {
    const shop = pickMiniShop(shops);
    const prevBtn = doc.getElementById('miniPrev');
    const nextBtn = doc.getElementById('miniNext');
    prevBtn.disabled = nextBtn.disabled = shops.length <= 1;

    const nameEl = doc.getElementById('miniShopName');
    const quotaEl = doc.getElementById('miniShopQuota');
    const alertEl = doc.getElementById('miniShopAlert');

    if (!connected) {
      root.className = 'mini critical';
      nameEl.textContent = '服务中断';
      quotaEl.textContent = '';
      quotaEl.className = 'mini-one-quota';
      alertEl.textContent = '请检查本机服务是否运行';
      alertEl.hidden = false;
      return;
    }
    if (!shop) {
      root.className = 'mini none';
      nameEl.textContent = '暂无监控店铺';
      quotaEl.textContent = '';
      quotaEl.className = 'mini-one-quota';
      alertEl.hidden = true;
      return;
    }
    const overCold = coldOverCount(shop);
    const threshold = shop.default_order_threshold ?? 5;
    root.className = 'mini ' + (overCold > 0 ? 'critical' : level(shop));
    nameEl.textContent = shopTitle(shop);
    nameEl.title = shopTitle(shop);
    quotaEl.textContent = shopQuotaText(shop);
    quotaEl.className = 'mini-one-quota ' + shopQuotaClass(shop);
    if (overCold > 0) {
      alertEl.textContent = `提醒：已有 ${overCold} 条冷启动超出${threshold}单`;
      alertEl.title = alertEl.textContent;
      alertEl.hidden = false;
    } else {
      alertEl.textContent = '';
      alertEl.hidden = true;
    }
    return;
  }

  // 次一级展开弹窗：三列 N 行
  root.className = 'mini ' + miniState.tone;
  doc.getElementById('miniPanelCount').textContent = `全部店铺（${shops.length}）`;
  doc.getElementById('miniTime').textContent = (connected ? '同步 ' : '断线 ') + miniState.time;
  const tbody = doc.getElementById('miniTbody');
  tbody.replaceChildren();
  if (!shops.length) {
    const tr = doc.createElement('tr');
    const td = doc.createElement('td');
    td.colSpan = 3;
    td.className = 'mini-empty-cell';
    td.textContent = connected ? '暂无监控店铺' : '服务中断，等待重连';
    tr.append(td);
    tbody.append(tr);
    return;
  }
  for (const shop of shops) {
    const tr = doc.createElement('tr');
    const overCold = coldOverCount(shop);
    if (overCold > 0) tr.className = 'is-hot';

    const tdName = doc.createElement('td');
    tdName.textContent = shopTitle(shop);
    tdName.title = shopTitle(shop);

    const tdQuota = doc.createElement('td');
    tdQuota.textContent = shopQuotaText(shop);
    tdQuota.className = shopQuotaClass(shop);

    const tdCold = doc.createElement('td');
    if (overCold > 0) {
      const badge = doc.createElement('span');
      badge.className = 'mini-hot-badge';
      badge.textContent = overCold + ' 条';
      tdCold.append(badge);
    } else {
      const zero = doc.createElement('span');
      zero.className = 'mini-zero';
      zero.textContent = '0';
      tdCold.append(zero);
    }

    tr.append(tdName, tdQuota, tdCold);
    tbody.append(tr);
  }
}

function closeMini() {
  if (!pipWindow) return;
  const win = pipWindow;
  pipWindow = null;
  pipExpanded = false;
  pipUserPicked = false;
  win.close();
  miniControls();
  startPolling();
}

async function toggleMini() {
  if (pipWindow) return closeMini();
  miniControls(true);
  try {
    const res = await request('open-float', {});
    if (res?.mode === 'native') {
      notice(res.already_running ? '系统悬浮条已在桌面置顶显示' : '已打开桌面原生置顶悬浮条（按住可拖动）');
      return;
    }
  } catch {
    // 忽略异常，回退浏览器小窗
  } finally {
    miniControls();
  }
  if (!window.documentPictureInPicture?.requestWindow) {
    notice('当前浏览器不支持置顶小窗，请使用最新版 Chrome 或 Edge。');
    return;
  }
  miniControls(true);
  try {
    pipExpanded = false;
    pipUserPicked = false;
    pipSelectedMallId = null;
    const win = await window.documentPictureInPicture.requestWindow({
      width: miniCollapsedWidth(), height: MINI_COLLAPSED_H, disallowReturnToOpener: true
    });
    if (!summary) return win.close();
    pipWindow = win;
    win.addEventListener('pagehide', () => {
      if (win === pipWindow) closeMini();
    }, { once: true });
    const doc = win.document;
    doc.documentElement.lang = 'zh-CN';
    doc.title = '全店额度监控';
    const style = doc.createElement('style');
    // 复用已加载的本机样式，断线时也能打开并读到上次同步时间。
    style.textContent = Array.from(document.styleSheets[0].cssRules, rule => rule.cssText).join('\n');
    doc.head.append(style);
    doc.body.append(doc.importNode($('miniTemplate').content, true));
    doc.getElementById('miniPrev').addEventListener('click', () => stepMiniShop(-1));
    doc.getElementById('miniNext').addEventListener('click', () => stepMiniShop(1));
    doc.getElementById('miniExpand').addEventListener('click', () => {
      pipExpanded = true;
      renderMini();
      resizeMini();
    });
    doc.getElementById('miniCollapse').addEventListener('click', () => {
      pipExpanded = false;
      renderMini();
      resizeMini();
    });
    doc.getElementById('miniBack').addEventListener('click', () => {
      window.focus();
      closeMini();
    });
    renderMini();
    startPolling();
  } catch {
    closeMini();
    notice('无法打开置顶小窗，请在 Chrome/Edge 看板中重试。');
  } finally {
    miniControls();
  }
}

for (const action of document.querySelectorAll('[data-pip]')) {
  action.addEventListener('click', toggleMini);
}
const pushFields = $('pushForm').elements;
$('openPush').addEventListener('click', async () => {
  $('pushError').textContent = '';
  try {
    const s = await request('push-settings');
    pushFields.webhookEnabled.value = s.webhook_enabled ? '1' : '0';
    pushFields.webhookType.value = s.webhook_type || 'wecom';
    pushFields.webhookUrl.value = '';
    pushFields.webhookUrl.placeholder = s.has_webhook_url ? '已配置（留空保留原地址）' : '粘贴群机器人的 Webhook 地址';
    pushFields.webhookSecret.value = '';
    pushFields.webhookSecret.placeholder = s.has_webhook_secret ? '已配置（留空保留原密钥）' : '留空表示不加签';
    pushFields.maskAmounts.value = s.webhook_mask_amounts ? '1' : '0';
    pushFields.remainWarnPct.value = s.webhook_remain_warn_pct ?? 20;
    pushFields.defaultNetOrderThreshold.value = s.default_net_order_threshold ?? 5;
    const mins = String(s.heartbeat_interval_minutes || 0);
    if (![...pushFields.heartbeatMinutes.options].some(o => o.value === mins)) {
      const opt = document.createElement('option');
      opt.value = mins;
      opt.textContent = `每 ${mins} 分钟`;
      pushFields.heartbeatMinutes.append(opt);
    }
    pushFields.heartbeatMinutes.value = mins;
    pushFields.refreshMinMinutes.value = s.refresh_min_minutes ?? 5;
    pushFields.refreshMaxMinutes.value = s.refresh_max_minutes ?? 8;
    $('pushDialog').showModal();
  } catch (error) {
    notice(error.message || '无法读取推送设置');
  }
});

$('pushForm').addEventListener('submit', async event => {
  event.preventDefault();
  $('savePush').disabled = true;
  $('pushError').textContent = '';
  try {
    await request('push-settings', {
      webhook_enabled: pushFields.webhookEnabled.value === '1',
      webhook_type: pushFields.webhookType.value,
      webhook_url: pushFields.webhookUrl.value.trim(),
      webhook_secret: pushFields.webhookSecret.value.trim(),
      webhook_mask_amounts: pushFields.maskAmounts.value === '1',
      webhook_remain_warn_pct: pushFields.remainWarnPct.valueAsNumber || 20,
      default_net_order_threshold: pushFields.defaultNetOrderThreshold.valueAsNumber || 5,
      heartbeat_interval_minutes: Number(pushFields.heartbeatMinutes.value) || 0,
      refresh_min_minutes: pushFields.refreshMinMinutes.valueAsNumber || 5,
      refresh_max_minutes: pushFields.refreshMaxMinutes.valueAsNumber || 8
    });
    $('pushDialog').close();
    await refresh();
    notice('推送设置已保存并立即生效');
  } catch (error) {
    $('pushError').textContent = error.message;
  } finally {
    $('savePush').disabled = false;
  }
});

$('testLocalNotify').addEventListener('click', async event => {
  const btn = event.currentTarget;
  btn.disabled = true;
  try {
    await request('test-local-notify', {});
    notice('已发送电脑测试弹窗，请留意系统通知与提示音。');
  } catch (error) {
    $('pushError').textContent = error.message || '发送失败';
  } finally {
    btn.disabled = false;
  }
});

$('testWebhook').addEventListener('click', async event => {
  const control = event.currentTarget;
  const label = control.querySelector('span');
  control.disabled = true;
  label.textContent = '正在发送…';
  try {
    const result = await request('test-webhook', {});
    if (connected) notice(result.ok ? '机器人已受理测试推送。' : '测试推送未受理，请检查推送配置。');
  } catch (error) {
    if (connected) notice(error.status ? error.message : '测试推送失败，请检查本机服务。');
  } finally {
    label.textContent = '发送测试推送';
    control.disabled = false;
  }
});
$('openEvents').addEventListener('click', () => {
  renderEvents();
  $('eventLog').showModal();
});
for (const btn of document.querySelectorAll('[data-close]')) {
  btn.addEventListener('click', () => btn.closest('dialog').close());
}
for (const btn of $('filter').querySelectorAll('[data-filter]')) {
  btn.addEventListener('click', () => {
    filterMode = btn.dataset.filter;
    render();
  });
}
$('searchShop').addEventListener('input', event => {
  searchQuery = event.currentTarget.value.trim();
  if (summary) render();
});
$('refresh').addEventListener('click', refresh);
$('connect').addEventListener('submit', async event => {
  event.preventDefault();
  token = $('token').value.trim();
  $('loginError').textContent = '';
  const submit = event.submitter;
  submit.disabled = true;
  await refresh();
  submit.disabled = false;
});
refresh();
startPolling();
