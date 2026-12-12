"use strict";
const $ = (id) => document.getElementById(id);
const PAGE_LABELS = {
  ok: ["正常", "ok"], layout: ["WhatsApp 网页改版了，插件读不懂（请联系开发者）", "bad"], qr: ["需要扫码登录", "bad"], other_window: ["WhatsApp 在其他窗口打开了", "bad"],
  phone_offline: ["手机没联网", "bad"], loading: ["加载中 / 没有回应", "bad"], no_tab: ["WhatsApp 网页没开", "bad"],
};

function esc(value) {
  return String(value).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function ago(iso) {
  if (!iso) return "—";
  const s = Math.round((Date.now() - new Date(iso).getTime()) / 1000);
  if (s < 60) return `${s} 秒前`;
  if (s < 3600) return `${Math.round(s / 60)} 分钟前`;
  return new Date(iso).toLocaleString();
}

function line(label, value, cls) {
  return `<div class="kv"><span>${label}</span><b class="${cls || ""}">${value}</b></div>`;
}

function render() {
  chrome.storage.local.get({ status: {}, queue: [], token: "", paused: false, autoOpen: false, opened: [], lastSweep: null },
    ({ status, queue, token, paused, autoOpen, opened, lastSweep }) => {
      const page = status.page_state || {};
      const [label, cls] = PAGE_LABELS[page.page] || ["没检测到 WhatsApp 网页", "bad"];
      const dayAgo = Date.now() - 24 * 3600 * 1000;
      let html = "";
      if (!token) html += `<p class="bad">还没有设置设备令牌，点「设置」。</p>`;
      if (paused) html += `<p class="bad">已暂停记录。</p>`;
      html += line("WhatsApp 网页", esc(label), cls);
      html += line("最近上传成功", ago(status.last_ok_at));
      html += line("排队中", String(queue.length));
      html += line("累计记录消息", String(status.total_messages || 0));
      html += line("24 小时内自动打开", `${opened.filter((t) => t > dayAgo).length} 次`);
      if (page.waiting) html += line("等着打开的对话", String(page.waiting));
      if (page.visible === false) html += `<p class="bad small">WhatsApp 网页现在在后台（被切走或窗口最小化了）。为了稳定，请给它单独一个 Chrome 窗口并放在前台。</p>`;
      if (page.auto_open === false && token) html += `<p class="bad small">“自动打开有新消息的对话”没勾上：只会记录当前打开的那个对话。</p>`;
      const REASONS = { read: "手机上看过了", activity: "有新消息", manual: "手动检查", guard: "保护", sync: "补录" };
      if ((status.open_log || []).length) {
        html += `<div class="kv"><span>最近自动打开</span><b></b></div><ul class="log">` + status.open_log.map((o) =>
          `<li>${o.ok ? "✓" : "<span class='bad'>✗</span>"} ${esc(o.title)} <span class="muted">· ${REASONS[o.reason] || ""}${o.note ? " · " + esc(o.note) : ""} · ${ago(o.at)}</span>` +
          (o.ok ? "" : `<br><span class="bad small">${esc(o.error || "失败")}</span>`) + "</li>").join("") + "</ul>";
      }
      if (lastSweep) html += line("最近补录", lastSweep.error ? `<span class="bad">失败：${esc(lastSweep.error)}</span>`
        : `${ago(lastSweep.at)} · 列表 ${lastSweep.seen} 个，排进 ${lastSweep.queued} 个`);
      if (status.last_reset_at) html += line("服务器清空记录", ago(status.last_reset_at));
      if (status.last_reload_at) html += line("最近自动刷新", `${ago(status.last_reload_at)}`);
      if (status.last_reload_reason) html += `<p class="muted small">刷新原因：${esc(status.last_reload_reason)}</p>`;
      if (status.last_error) html += `<p class="bad">上传失败：${esc(status.last_error)}（${ago(status.last_error_at)}）</p>`;
      $("state").innerHTML = html;
      $("pause").textContent = paused ? "继续记录" : "暂停记录";
      $("autoOpen").checked = !!autoOpen;
    });
}

$("autoOpen").addEventListener("change", (e) => chrome.storage.local.set({ autoOpen: e.target.checked }, render));
$("pause").addEventListener("click", () => {
  chrome.storage.local.get({ paused: false }, ({ paused }) => chrome.storage.local.set({ paused: !paused }, render));
});
$("retry").addEventListener("click", () => chrome.runtime.sendMessage({ type: "retry" }, render));
$("options").addEventListener("click", () => chrome.runtime.openOptionsPage());
$("openNow").addEventListener("click", () => {
  $("out").textContent = "检查中…";
  chrome.runtime.sendMessage({ type: "open-now" }, (r) => {
    if (r && r.ok) $("out").textContent = `已打开并记录「${r.title}」`;
    else $("out").textContent = (r && (r.message || (r.title ? `「${r.title}」${r.error || "没打开"}` : r.error))) || "没成功";
    render();
  });
});
$("sweepBtn").addEventListener("click", () => {
  $("out").textContent = "正在翻看对话列表…";
  chrome.runtime.sendMessage({ type: "sweep" }, (r) => {
    if (chrome.runtime.lastError) r = { ok: false, message: "插件后台没有回应，请在 chrome://extensions 重新加载插件后再试" };
    $("out").textContent = r && r.ok ? "开始补录：先翻一遍对话列表，再一个一个打开（有未读的先跳过，等手机上看过再录）。期间别动这台电脑的 WhatsApp 网页。" : ((r && r.message) || "没成功");
    render();
  });
});
$("diag").addEventListener("click", () => {
  chrome.runtime.sendMessage({ type: "diagnostics" }, async (r) => {
    if (!r || !r.ok) { $("out").textContent = (r && r.message) || "没拿到"; return; }
    try { await navigator.clipboard.writeText(r.text); $("out").textContent = "已复制（只有页面结构，没有聊天内容），可以发给开发者"; }
    catch (e) { $("out").textContent = r.text; }
  });
});
render();
setInterval(render, 2000);
