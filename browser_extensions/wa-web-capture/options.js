"use strict";
const $ = (id) => document.getElementById(id);
const DEFAULTS = { server: "https://bagradar.com", token: "", autoOpen: false, restoreUnread: true,
                   historyScreens: 5, keepTab: true };

chrome.storage.local.get(DEFAULTS, (s) => {
  $("server").value = s.server;
  $("token").value = s.token;
  $("autoOpen").checked = !!s.autoOpen;
  $("restoreUnread").checked = !!s.restoreUnread;
  $("historyScreens").value = s.historyScreens;
  $("keepTab").checked = !!s.keepTab;
});

async function save() {
  const server = ($("server").value || "https://bagradar.com").trim().replace(/\/+$/, "");
  if (!/^https:\/\//.test(server) && !/^http:\/\/(localhost|127\.0\.0\.1)(:\d+)?$/.test(server)) {
    $("out").textContent = "服务器地址要以 https:// 开头";
    return false;
  }
  const screens = Math.max(0, Math.min(30, parseInt($("historyScreens").value, 10) || 0));
  await chrome.storage.local.set({
    server, token: $("token").value.trim(), autoOpen: $("autoOpen").checked,
    restoreUnread: $("restoreUnread").checked, historyScreens: screens, keepTab: $("keepTab").checked,
  });
  $("out").textContent = "已保存";
  return true;
}

$("save").addEventListener("click", save);
$("test").addEventListener("click", async () => {
  if (!(await save())) return;
  $("out").textContent = "连接中…";
  chrome.runtime.sendMessage({ type: "test" }, (r) => {
    $("out").textContent = r && r.ok ? `✓ 连上了，这台电脑在服务器上叫「${r.device}」` : `✗ ${(r && r.message) || "连不上"}`;
  });
});
