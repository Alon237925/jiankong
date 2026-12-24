// 隔离环境只转发本页签的采集消息和操作状态，不接触密钥。
(() => {
  let monitored = false;
  let lastActivity = 0;
  let pageSessionId;
  let lastBlocked = "";
  let scheduled = false;
  let lastTabSwitch = 0;

  function ensureSmartTab() {
    if (!monitored || !/^\/goods\/promotion\/list\/?$/.test(location.pathname)) return;
    if (Date.now() - lastActivity < 5000 || Date.now() - lastTabSwitch < 4000) return;
    const text = document.body?.innerText || "";
    if (text.includes("总预算日限额") && text.includes("已托管商品")) return;
    // 仅只读切换至「全店托管」查看页签，不触碰任何投放设置按钮。
    const candidates = [...document.querySelectorAll('[role="tab"], button, div, span, li, a')];
    const target = candidates.find(el => {
      if (el.children.length > 2) return false;
      if ((el.textContent || "").trim() !== "全店托管") return false;
      return visible(el);
    });
    if (target) {
      lastTabSwitch = Date.now();
      target.click();
    }
  }

  function send(message) {
    return chrome.runtime.sendMessage(message).catch(() => {
      // 扩展重新加载后，旧文档需由运营重新打开。
      monitored = false;
    });
  }

  const ready = send({ type: "is-monitored" }).then(result => {
    monitored = !!result?.enabled;
    if (monitored) {
      inspect();
      ensureSmartTab();
    }
  });

  for (const event of ["mousemove", "click", "keydown", "pointerdown"]) {
    document.addEventListener(event, e => {
      if (e.isTrusted) lastActivity = Date.now();
    }, { passive: true, capture: true });
  }

  function visible(el) {
    return el.checkVisibility({ visibilityProperty: true, opacityProperty: true }) &&
      el.getClientRects().length > 0;
  }

  function pageStatus() {
    const path = location.pathname;
    if (/\/(login|signin|passport)(\/|$)/i.test(path) ||
        [...document.querySelectorAll('input[type="password"]')].some(visible)) {
      return { state: "login_expired", reason: "login_visible" };
    }
    const dialogs = [...document.querySelectorAll(
      '[role="dialog"],[aria-modal="true"],.ant-modal,.semi-modal,dialog[open]'
    )].filter(visible);
    const blockingModals = dialogs.filter(el =>
      el.matches('[aria-modal="true"],.ant-modal,.semi-modal,dialog[open]') &&
      !/AI\s*助理|原服务中心/.test(el.textContent || "")
    );
    const captcha = [...document.querySelectorAll(
      '[id*="captcha" i],[class*="captcha" i],iframe[src*="captcha" i],iframe[src*="verify" i],.nc-container'
    )].some(visible);
    if (captcha || /\/(captcha|verify)(\/|$)/i.test(path) ||
        dialogs.some(el => /验证码|安全验证|拖动滑块|滑动验证|拼图验证/.test(el.textContent))) {
      return { state: "captcha", reason: "verification_visible" };
    }
    if (!/^\/goods\/promotion\/list\/?$/.test(path)) return { state: "away", reason: "not_promotion" };
    // 仅在页签处于前台且近期有人工操作时跳过刷新，避免平台自动弹出的角落浮窗/公告导致无人值守掉线。
    if (!document.hidden) {
      const idleMs = Date.now() - lastActivity;
      const active = document.activeElement;
      const isEditing = document.hasFocus() && !!active && visible(active) && (
        active.matches('input:not([type="hidden"]),textarea,select,[contenteditable="true"]') ||
        active.isContentEditable
      );
      if (idleMs < 30000 || isEditing) return { state: "skipped_busy", reason: "recent_activity" };
      if (blockingModals.length && idleMs < 120000) return { state: "skipped_busy", reason: "modal_visible" };
    }
    return { state: "ok" };
  }

  function inspect() {
    const status = pageStatus();
    const blocked = ["login_expired", "captcha", "away"].includes(status.state) ? status.state : "";
    if (blocked && blocked !== lastBlocked) send({ type: "pause", ...status });
    lastBlocked = blocked;
    return { ...status, blocked: !!blocked };
  }

  const observer = new MutationObserver(() => {
    if (!monitored || scheduled) return;
    scheduled = true;
    setTimeout(() => {
      scheduled = false;
      if (monitored) {
        inspect();
        ensureSmartTab();
      }
    }, 300);
  });
  observer.observe(document, {
    subtree: true, childList: true, attributes: true,
    attributeFilter: ["class", "style", "hidden", "open", "aria-hidden"]
  });

  window.addEventListener("message", async event => {
    if (event.source !== window || event.origin !== location.origin ||
        event.data?.channel !== "shop-monitor-v1") return;
    const message = event.data;
    if (message.type === "session") pageSessionId = message.pageSessionId;
    await ready;
    if (!monitored || message.pageSessionId !== pageSessionId) return;
    if (message.type === "session") {
      await send({ type: "session", pageSessionId });
      inspect();
    } else if (message.type === "sample" && !inspect().blocked) {
      send(message);
    }
  });

  chrome.runtime.onMessage.addListener((message, sender, reply) => {
    if (message.type === "monitor") monitored = message.enabled;
    if (message.type === "probe" || message.type === "monitor") {
      reply({ pageSessionId, ...pageStatus() });
    }
  });
})();
