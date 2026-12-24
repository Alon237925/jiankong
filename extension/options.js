const port = document.getElementById("port");
const debug = document.getElementById("debug");
const feedback = document.getElementById("feedback");

chrome.runtime.sendMessage({ type: "settings" }).then(settings => {
  port.value = settings.port;
  debug.checked = settings.debug;
});

document.querySelector("form").onsubmit = async event => {
  event.preventDefault();
  const result = await chrome.runtime.sendMessage({
    type: "configure", port: port.valueAsNumber, debug: debug.checked
  });
  feedback.textContent = result.ok ? "已保存，下次上报生效" : result.error;
};
