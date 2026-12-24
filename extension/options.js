const serverUrl = document.getElementById("serverUrl");
const token = document.getElementById("token");
const debug = document.getElementById("debug");
const feedback = document.getElementById("feedback");

chrome.runtime.sendMessage({ type: "settings" }).then(settings => {
  serverUrl.value = settings.server_url || "http://127.0.0.1:18923";
  debug.checked = settings.debug;
  if (settings.configured) token.placeholder = "已保存（留空保留当前密钥）";
});

document.querySelector("form").onsubmit = async event => {
  event.preventDefault();
  const result = await chrome.runtime.sendMessage({
    type: "configure",
    server_url: serverUrl.value.trim(),
    token: token.value.trim(),
    debug: debug.checked
  });
  if (result.ok && token.value.trim()) {
    token.value = "";
    token.placeholder = "已保存（留空保留当前密钥）";
  }
  feedback.textContent = result.ok ? "已保存，下次上报生效" : result.error;
};
