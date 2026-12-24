// 只观察推广页自身发出的请求。不读取请求头，传给隔离脚本的只有业务字段及筛选摘要。
(() => {
  const endpoints = new Map([
    ["/mms-gateway/venus/api/goods/promotion/smart/promotion/v3/info", "info"],
    ["/mms-gateway/poseidon/api/report/queryRangeReport", "range_report"],
    ["/mms-gateway/venus/api/goods/promotion/v3/list", "item_list"]
  ]);
  const onList = () => /^\/goods\/promotion\/list\/?$/.test(location.pathname);
  let pageKey, pageSessionId, requestSeq = 0;

  // 只忽略翻页参数。店铺、计划、其他查询参数和 hash 仍参与会话判定。
  function identityKey() {
    const url = new URL(location.href);
    for (const key of [...url.searchParams.keys()]) {
      if (/^(page|pageNo|pageNum|currentPage|pageSize)$/i.test(key)) url.searchParams.delete(key);
    }
    return url.href;
  }

  function emit(message) {
    window.postMessage({ channel: "shop-monitor-v1", pageSessionId, ...message }, location.origin);
  }

  function updateSession() {
    const key = identityKey();
    if (pageKey === key) return;
    pageKey = key;
    pageSessionId = crypto.randomUUID();
    emit({ type: "session", onList: onList() });
  }
  window.navigation?.addEventListener("currententrychange", updateSession);
  window.addEventListener("popstate", updateSession);
  window.addEventListener("hashchange", updateSession);
  updateSession();

  // 金额与比例均按十进制字符串拆分，分别转为分和基点。
  function hundredths(value) {
    const m = /^(-?)(\d+)(?:\.(\d+))?%?$/.exec(String(value ?? "").trim());
    if (!m) return null;
    const digits = (m[3] || "").padEnd(3, "0");
    const n = Number(m[2]) * 100 + Number(digits.slice(0, 2)) + (digits[2] >= "5" ? 1 : 0);
    return m[1] ? -n : n;
  }

  function dateOnly(value) {
    const s = String(value ?? "");
    const m = /^(\d{4})[-/]?(\d{2})[-/]?(\d{2})(?:[ T]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?$/i.exec(s);
    if (m) return m.slice(1).join("-");
    if (/^\d{10}(\d{3})?$/.test(s)) {
      return new Date(Number(s) * (s.length === 10 ? 1000 : 1) + 8 * 3600000)
        .toISOString().slice(0, 10);
    }
    return "";
  }

  function extractDates(value) {
    // 先拆分再解析，避免带时间的区间只校验第一个日期。
    const s = String(value ?? "").trim();
    return s.split(/\s*(?:~|～|,|，|至|到|\s-\s)\s*/).map(dateOnly);
  }

  // 调试仅记录键名，不保留搜索内容或原始请求体。
  function summarize(params, rawBody) {
    const keys = new Set();
    const summary = { plans: [], entities: [], scenes: [], dates: [], filtered: false, page: 1 };
    function visit(key, value) {
      if (/cookie|token|password|authorization|secret|session|anti.?content|crawlerinfo|sign(ature)?/i.test(key)) return;
      if (/^[a-z_][\w.]{0,63}$/i.test(key)) keys.add(key);
      if (Array.isArray(value)) {
        value.forEach(v => visit(key, v));
      } else if (value && typeof value === "object") {
        Object.entries(value).forEach(([k, v]) => visit(k, v));
      } else if (value !== null && value !== undefined && String(value).trim()) {
        const normalized = key.replaceAll("_", "").toLowerCase();
        // 忽略拼多多「对比时间：昨日」带入的对比日期参数。
        if (/compare|contrast/.test(normalized)) return;
        switch (normalized) {
          case "planid": case "planids": case "planidlist": case "smartplanid":
            summary.plans.push(String(value)); break;
          case "entityid": case "mallid":
            summary.entities.push(String(value)); break;
          case "scenesmode": case "scenesmodes": case "scenemode": case "scenemodes": case "adscenesmode":
            summary.scenes.push(Number(value)); break;
          case "startdate": case "enddate": case "begindate": case "statdate":
          case "starttime": case "endtime": case "begintime": case "date": case "daterange":
            summary.dates.push(...extractDates(value)); break;
          case "keyword": case "keywords": case "searchkeyword": case "goodskeyword":
          case "goodsid": case "goodsids": case "goodsidlist": case "goodsname":
          case "searchtext": case "searchvalue": case "adname":
            if (String(value) !== "0") summary.filtered = true;
            break;
          case "pageno": case "pagenum": case "page": case "currentpage":
            summary.page = Number(value); break;
        }
      }
    }
    params.forEach((v, k) => visit(k, v));
    let body = rawBody;
    if (typeof body === "string" && body.trim()) {
      if (/^\s*[\[{]/.test(body)) body = JSON.parse(body);
      else body = new URLSearchParams(body);
    }
    if (body instanceof URLSearchParams || body instanceof FormData) {
      body.forEach((v, k) => visit(k, v));
    } else if (body && typeof body === "object") visit("", body);
    return { ...summary, keys: [...keys].sort() };
  }

  function begin(url, body) {
    if (!onList()) return;
    const endpoint = new URL(url, document.baseURI);
    const source = endpoints.get(endpoint.pathname);
    if (!source || endpoint.origin !== location.origin) return;
    updateSession();
    // Request 必须在原 fetch 消费请求流之前复制。
    const summary = Promise.resolve(typeof body === "function" ? body() : body)
      .then(value => summarize(endpoint.searchParams, value))
      .catch(() => ({ keys: [], unreadable: true }));
    return { source, pageSessionId, seq: ++requestSeq, startedAt: Date.now(), summary };
  }

  function extract(source, data, summary) {
    if (!data) return null;
    if (source === "info") {
      const plan = data.planInfo || {};
      return {
        mall_id: data.smartAdvice?.mallId, plan_id: plan.planId,
        payload: {
          enable_status: data.enableStatus,
          budget_limit_cents: hundredths(plan.originMaxCost?.value),
          plan_cash_spend_cents: hundredths(plan.dailyCost?.value),
          remain_ratio_bp: hundredths(plan.remainMaxCostRatio?.value),
          is_over_deducted: plan.isMaxCostOverDeducted,
          alert_type: data.smartAdvice?.maxCostAlertVO?.maxCostAlertType,
          plan_total_ad_num: plan.planTotalAdNum
        }
      };
    }
    if (source === "range_report") {
      const sum = data.sumReport || {};
      return {
        dates: (data.dailyReportList || []).map(d =>
          dateOnly(d.date ?? d.statDate ?? d.reportDate ?? d.day ?? d.statDay ?? d.dateStr ?? d.time)),
        platform_updated_at: data.reportLatestUpdateTime,
        payload: {
          report_cash_spend_cents: hundredths(sum.spend?.value),
          coupon_spend_cents: hundredths(sum.settlementCouponAmount?.value),
          marketing_spend_cents: hundredths(sum.marketingSpend?.value),
          total_orders: sum.orderNum, net_orders: sum.netOrderNum
        }
      };
    }
    const ads = Array.isArray(data.adInfos) ? data.adInfos
      : (data.adInfos == null && data.totalAdNum === 0 ? [] : null);
    const isSmart = data.smartPromotionAssistInfo != null ||
      (summary?.scenes?.length > 0 && summary.scenes.every(s => s === 3));
    if (!isSmart || !ads || !ads.every(ad => ad.scenesMode === 3)) return null;
    return {
      platform_updated_at: data.reportLatestUpdateTime,
      total: data.totalAdNum,
      items: ads.map(ad => ({
        mall_id: ad.mallId, goods_id: ad.goodsId, ad_id: ad.adId,
        ad_name: ad.adName || ad.goodsInfo?.goodsName, ad_status: ad.adStatus,
        data_accumulation_status: ad.dataAccumulationStatus,
        order_num: ad.reportInfo?.orderNum, net_order_num: ad.reportInfo?.netOrderNum
      }))
    };
  }

  function isSmartTabActive() {
    const text = document.body?.innerText || "";
    return text.includes("总预算日限额") || text.includes("已托管商品");
  }

  function readMallName() {
    const el = document.querySelector('[data-part="mallName"], [class*="AccountNew_mallName"]');
    return (el?.textContent || "").trim().slice(0, 64);
  }

  async function receive(ctx, result, capturedAt) {
    const summary = await ctx.summary;
    updateSession();
    if (ctx.pageSessionId !== pageSessionId || !onList()) return;
    emit({ type: "sample", source: ctx.source, seq: ctx.seq, startedAt: ctx.startedAt, capturedAt,
           summary: { ...summary, smartTabActive: isSmartTabActive(), mallName: readMallName() },
           data: extract(ctx.source, result, summary) });
  }

  const originalFetch = window.fetch;
  window.fetch = function (input, init) {
    const isRequest = input instanceof Request;
    const ctx = begin(isRequest ? input.url : input, init?.body ??
      (isRequest && input.body && !input.bodyUsed && !input.body.locked ? (() => input.clone().text()) : null));
    const response = originalFetch.apply(this, arguments);
    if (ctx) {
      response.then(res => {
        if (!res.ok) return;
        const time = Date.now();
        return res.clone().json().then(json => receive(ctx, json.result, time));
      }).catch(() => {}); // 不改变原请求的返回值或异常
    }
    return response;
  };

  const paths = new WeakMap();
  const xhr = XMLHttpRequest.prototype;
  const originalOpen = xhr.open;
  const originalSend = xhr.send;
  xhr.open = function (method, url) {
    paths.set(this, url);
    return originalOpen.apply(this, arguments);
  };
  xhr.send = function (body) {
    const ctx = begin(paths.get(this), body);
    if (ctx) this.addEventListener("loadend", () => {
      if (this.status !== 200) return;
      const time = Date.now();
      if (this.responseType === "json") receive(ctx, this.response?.result, time);
      else if (!this.responseType || this.responseType === "text") {
        try { receive(ctx, JSON.parse(this.responseText).result, time); }
        catch { /* 非 JSON 响应没有可采集字段 */ }
      }
    }, { once: true });
    return originalSend.apply(this, arguments);
  };
})();
