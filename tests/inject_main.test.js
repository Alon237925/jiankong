// 可选测试：node --test tests/inject_main.test.js。使用虚构响应，不访问网络。
const { test } = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../extension/inject_main.js"), "utf8");
const INFO = "/mms-gateway/venus/api/goods/promotion/smart/promotion/v3/info";

function page() {
  const location = new URL("https://yingxiao.pinduoduo.com/goods/promotion/list");
  const messages = [];
  let navigated;
  function XMLHttpRequest() {}
  XMLHttpRequest.prototype = { open() {}, send() {} };
  const window = {
    fetch: async () => Response.json({ result: { smartAdvice: { mallId: 1 }, planInfo: { planId: 2 }, enableStatus: true } }),
    navigation: { addEventListener: (_, listener) => { navigated = listener; } },
    addEventListener() {},
    postMessage: message => messages.push(message)
  };
  vm.runInNewContext(source, {
    window, location, XMLHttpRequest, document: { baseURI: location.href },
    crypto, URL, URLSearchParams, FormData, Request, console
  });
  const count = type => messages.filter(m => m.type === type).length;
  return {
    count,
    async change(update) {
      const response = window.fetch(INFO, { body: "{}" });
      update(location);
      navigated();
      await response;
      await new Promise(resolve => setTimeout(resolve, 20));
      return { samples: count("sample"), sessions: count("session") };
    }
  };
}

test("筛选、页签和锚点变化不丢弃进行中的响应", async () => {
  assert.deepEqual(await page().change(url => { url.search = "?tab=smart&page=2"; url.hash = "#a"; }),
    { samples: 1, sessions: 1 });
});

test("店铺标识或路径变化仍会丢弃旧响应", async () => {
  assert.deepEqual(await page().change(url => { url.search = "?mallId=9"; }), { samples: 0, sessions: 2 });
  assert.deepEqual(await page().change(url => { url.pathname = "/other"; }), { samples: 0, sessions: 2 });
});
