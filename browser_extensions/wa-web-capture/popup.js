"use strict";
const $ = (id) => document.getElementById(id);

function ago(iso) {
  if (!iso) return "—";
  const s = Math.round((Date.now() - new Date(iso).getTime()) / 1000);
  if (s < 60) return `${s} 秒前`;
  if (s < 3600) return `${Math.round(s / 60)} 分钟前`;
  return new Date(iso).toLocaleString();
}

function esc(value) {
  return String(value).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function line(label, value, cls) {
  return `<div class="kv"><span>${label}</span><b class="${cls || ""}">${value}</b></div>`;
}

function render() {
  chrome.storage.local.get({ status: {}, queue: [], token: "", paused: false }, ({ status, queue, token, paused }) => {
    const wa = status.wa_state || {};
    let html = "";
    if (!token) html += `<p class="bad">还没有设置设备令牌，点「设置」。</p>`;
    if (paused) html += `<p class="bad">已暂停记录。</p>`;
    html += line("WhatsApp 网页", wa.logged_in === true ? "已登录" : wa.logged_in === false ? "未登录，请扫码" : "没检测到标签页",
                 wa.logged_in === true ? "ok" : "bad");
    html += line("最近上传成功", ago(status.last_ok_at));
    html += line("排队中", String(queue.length));
    html += line("累计记录消息", String(status.total_messages || 0));
    if (status.last_error) html += `<p class="bad">上传失败：${esc(status.last_error)}（${ago(status.last_error_at)}）</p>`;
    $("state").innerHTML = html;
    $("pause").textContent = paused ? "继续记录" : "暂停记录";
  });
}

$("pause").addEventListener("click", () => {
  chrome.storage.local.get({ paused: false }, ({ paused }) => chrome.storage.local.set({ paused: !paused }, render));
});
$("retry").addEventListener("click", () => chrome.runtime.sendMessage({ type: "retry" }, render));
$("options").addEventListener("click", () => chrome.runtime.openOptionsPage());
render();
setInterval(render, 2000);
