const port = document.getElementById("port");
const token = document.getElementById("token");
const debug = document.getElementById("debug");
const feedback = document.getElementById("feedback");

function configured() {
  token.value = "";
  token.required = false;
  token.placeholder = "已保存 · 留空保留当前密钥";
}

chrome.runtime.sendMessage({ type: "settings" }).then(settings => {
  port.value = settings.port;
  debug.checked = settings.debug;
  if (settings.configured) configured();
  else token.required = true;
});

document.querySelector("form").onsubmit = async event => {
  event.preventDefault();
  const result = await chrome.runtime.sendMessage({
    type: "configure", port: port.valueAsNumber, token: token.value.trim(), debug: debug.checked
  });
  if (result.ok) configured();
  feedback.textContent = result.ok ? "已保存，下次上报生效" : result.error;
};
