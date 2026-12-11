// LE WhatsApp 记录 — background worker.
// * keeps a queue of captured items and posts it to the server (retries every minute);
// * watches the WhatsApp Web tab: reopens it if closed, stops Chrome from putting it to
//   sleep, reloads it when it hangs (at most once every 10 minutes);
// * reports the page's health to the server (on every change, otherwise every 5 minutes),
//   which alerts by ntfy when a person is needed.
"use strict";

const WA_URL = "https://web.whatsapp.com/";
const DEFAULTS = { server: "https://bagradar.com", token: "", paused: false, keepTab: true };
const QUEUE_LIMIT = 5000;
const CHUNK = 200;
const REPORT_EVERY_MS = 5 * 60 * 1000;
const PAGE_SILENT_MS = 4 * 60 * 1000;       // no word from the page this long → reload it
const LOADING_TOO_LONG_MS = 5 * 60 * 1000;
const RELOAD_GAP_MS = 10 * 60 * 1000;
let flushing = false;

async function settings() {
  return chrome.storage.local.get(DEFAULTS);
}

async function getStatus() {
  const { status = {} } = await chrome.storage.local.get("status");
  return status;
}

async function setStatus(patch) {
  const next = { ...(await getStatus()), ...patch };
  await chrome.storage.local.set({ status: next });
  const { queue = [] } = await chrome.storage.local.get("queue");
  const page = (next.page_state || {}).page;
  const bad = !!next.last_error || (page && page !== "ok");
  chrome.action.setBadgeBackgroundColor({ color: bad ? "#b00020" : "#1b7f3b" });
  chrome.action.setBadgeText({ text: bad ? "!" : queue.length ? String(Math.min(queue.length, 999)) : "" });
  return next;
}

async function post(path, body) {
  const { server, token } = await settings();
  if (!token) throw new Error("还没有填设备令牌");
  const response = await fetch(server.replace(/\/+$/, "") + path, {
    method: body ? "POST" : "GET",
    headers: { "Authorization": "Bearer " + token, "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : undefined,
  });
  let data = {};
  try { data = await response.json(); } catch (e) { /* not json */ }
  if (!response.ok || data.ok === false) {
    throw new Error((data && data.message) || `服务器返回 ${response.status}`);
  }
  if (data.reset_at) await applyReset(data.reset_at);
  return data;
}

// The records were wiped on the server ("清空 WhatsApp 网页记录"): drop what is still queued from
// before, and make the page forget what it already sent, so the next look records everything again.
async function applyReset(resetAt) {
  const { resetAt: known } = await chrome.storage.local.get("resetAt");
  if (known === resetAt) return;
  await chrome.storage.local.set({ resetAt });
  await chrome.storage.local.remove("deep");
  await setStatus({ last_reset_at: resetAt, total_messages: 0, total_sent: 0 });
  for (const tab of await waTabs()) {
    chrome.tabs.sendMessage(tab.id, { type: "forget" }, () => void chrome.runtime.lastError);
  }
}

function before(item, resetAt) {
  const seen = Date.parse((item && item.seen_at) || "");
  return !!resetAt && !Number.isNaN(seen) && seen < Date.parse(resetAt);
}

// ------------------------------------------------------------------ captures
async function enqueue(batch) {
  const { queue = [] } = await chrome.storage.local.get("queue");
  const context = { ...batch };
  delete context.items;
  for (const item of batch.items) queue.push({ context, item });
  await chrome.storage.local.set({ queue: queue.slice(-QUEUE_LIMIT) });
}

async function flush() {
  if (flushing) return;
  flushing = true;
  try {
    for (;;) {
      const { queue: all = [], resetAt = null } = await chrome.storage.local.get(["queue", "resetAt"]);
      const queue = all.filter((entry) => !before(entry.item, resetAt));
      if (queue.length !== all.length) await chrome.storage.local.set({ queue });
      if (!queue.length) break;
      // One request = one WhatsApp number (each Chrome profile normally watches one number).
      const wid = JSON.stringify(queue[0].context.account || {});
      let size = 0;
      while (size < queue.length && size < CHUNK && JSON.stringify(queue[size].context.account || {}) === wid) size++;
      const chunk = queue.slice(0, size);
      const items = chunk.map((entry) => entry.item);
      const context = { ...chunk[chunk.length - 1].context, state: await reportState() };
      const data = await post("/inbox/capture/wa-web", { ...context, items });
      const { queue: current = [] } = await chrome.storage.local.get("queue");
      await chrome.storage.local.set({ queue: current.slice(chunk.length) });
      const status = await getStatus();
      await setStatus({
        last_ok_at: new Date().toISOString(), last_error: null, last_report_at: new Date().toISOString(),
        total_sent: (status.total_sent || 0) + items.length,
        total_messages: (status.total_messages || 0) + (data.messages || 0),
      });
    }
  } catch (e) {
    await setStatus({ last_error: String(e.message || e), last_error_at: new Date().toISOString() });
  } finally {
    flushing = false;
  }
}

// --------------------------------------------------------------- health
async function reportState() {
  const status = await getStatus();
  const { keepTab } = await settings();
  const reloads = (status.reloads || []).filter((t) => t > Date.now() - 24 * 3600 * 1000);
  return { ...(status.page_state || {}), keep_tab: keepTab, reloads_24h: reloads.length,
           last_reload_at: status.last_reload_at || null };
}

async function report(force = false) {
  const status = await getStatus();
  const page = (status.page_state || {}).page;
  const due = !status.last_report_at || Date.now() - new Date(status.last_report_at).getTime() >= REPORT_EVERY_MS;
  if (!force && !due && page === status.reported_page) return;
  const manifest = chrome.runtime.getManifest();
  try {
    await post("/inbox/capture/wa-web", {
      v: 1, ext_version: manifest.version, account: { wid: (status.page_state || {}).account || null },
      tz_offset_min: new Date().getTimezoneOffset(), state: await reportState(), items: [],
    });
    await setStatus({ last_report_at: new Date().toISOString(), reported_page: page, last_error: null });
    await flush();
  } catch (e) {
    await setStatus({ last_error: String(e.message || e), last_error_at: new Date().toISOString() });
  }
}

async function setPage(pageState) {
  const before = (await getStatus()).page_state || {};
  const since = before.page === pageState.page && before.since ? before.since : new Date().toISOString();
  await setStatus({ page_state: { ...pageState, since }, last_beat_at: new Date().toISOString() });
}

async function waTabs() {
  return chrome.tabs.query({ url: "https://web.whatsapp.com/*" });
}

async function reloadTab(tab, reason) {
  const status = await getStatus();
  const last = status.last_reload_at ? new Date(status.last_reload_at).getTime() : 0;
  if (Date.now() - last < RELOAD_GAP_MS) return false;
  const reloads = (status.reloads || []).filter((t) => t > Date.now() - 24 * 3600 * 1000);
  reloads.push(Date.now());
  await setStatus({ last_reload_at: new Date().toISOString(), last_reload_reason: reason, reloads });
  await chrome.tabs.reload(tab.id);
  return true;
}

async function watch() {
  const { keepTab } = await settings();
  const status = await getStatus();
  const tabs = await waTabs();
  if (!tabs.length) {
    await setPage({ page: "no_tab", logged_in: false });
    if (keepTab) {
      await chrome.tabs.create({ url: WA_URL, pinned: true, active: false });
      await setStatus({ last_reload_at: new Date().toISOString(), last_reload_reason: "标签页被关掉了，已重新打开" });
    }
    await report(true);
    return;
  }
  const tab = tabs[0];
  try {
    await chrome.tabs.update(tab.id, { autoDiscardable: false });   // Chrome must not put WhatsApp to sleep
  } catch (e) { /* older Chrome */ }
  const lastBeat = status.last_beat_at ? new Date(status.last_beat_at).getTime() : 0;
  const page = status.page_state || {};
  const pageSince = page.since ? new Date(page.since).getTime() : Date.now();
  if (tab.discarded) {
    await reloadTab(tab, "标签页被 Chrome 休眠了");
  } else if (tab.status === "complete" && Date.now() - lastBeat > PAGE_SILENT_MS) {
    await setPage({ ...page, page: "loading" });
    await reloadTab(tab, "页面没有回应");
  } else if (page.page === "loading" && Date.now() - pageSince > LOADING_TOO_LONG_MS) {
    await reloadTab(tab, "一直在加载");
  }
  await report();
}

// --------------------------------------------------------------- messages
chrome.runtime.onMessage.addListener((message, sender, reply) => {
  (async () => {
    if (message.type === "capture") {
      await enqueue(message.batch);
      await flush();
      reply({ ok: true });
    } else if (message.type === "beat") {
      const before = ((await getStatus()).page_state || {}).page;
      await setPage(message.state);
      await report(before !== message.state.page);
      reply({ ok: true });
    } else if (message.type === "test") {
      try {
        const data = await post("/inbox/capture/ping");
        await setStatus({ last_error: null });
        reply({ ok: true, device: data.device });
      } catch (e) {
        reply({ ok: false, message: String(e.message || e) });
      }
    } else if (message.type === "retry") {
      await flush();
      await report(true);
      reply({ ok: true });
    } else if (message.type === "open-result") {
      const log = [message.result, ...((await getStatus()).open_log || [])].slice(0, 5);
      await setStatus({ last_open: message.result, open_log: log });
      reply({ ok: true });
    } else if (message.type === "diagnostics") {
      const tabs = await waTabs();
      if (!tabs.length) return reply({ ok: false, message: "没找到 WhatsApp 网页标签页" });
      chrome.tabs.sendMessage(tabs[0].id, { type: "diagnostics" }, (r) => {
        if (chrome.runtime.lastError) reply({ ok: false, message: "WhatsApp 网页需要刷新一下" });
        else reply(r || { ok: false });
      });
    } else if (message.type === "sweep") {
      await report(true);            // picks up a wipe on the server first
      const tabs = await waTabs();
      if (!tabs.length) return reply({ ok: false, message: "没找到 WhatsApp 网页标签页，先打开 web.whatsapp.com" });
      chrome.tabs.sendMessage(tabs[0].id, { type: "sweep" }, (r) => {
        if (chrome.runtime.lastError) reply({ ok: false, message: "插件刚更新过，请把 WhatsApp 网页刷新一下（F5）再点" });
        else reply(r || { ok: false, message: "WhatsApp 网页没有回应，刷新一下再试" });
      });
    } else if (message.type === "open-now") {
      const tabs = await waTabs();
      if (!tabs.length) return reply({ ok: false, message: "没找到 WhatsApp 网页标签页" });
      chrome.tabs.sendMessage(tabs[0].id, { type: "open-now" }, (r) => {
        if (chrome.runtime.lastError) reply({ ok: false, message: "WhatsApp 网页需要刷新一下" });
        else reply(r || { ok: false });
      });
    } else {
      reply({ ok: false });
    }
  })();
  return true;   // async reply
});

chrome.alarms.clear("flush");   // name used by v0.1–0.2
chrome.alarms.create("watch", { periodInMinutes: 1 });
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === "watch") {
    flush();
    watch();
  }
});

// After installing or updating the extension, pages opened before have no content script.
chrome.runtime.onInstalled.addListener(async () => {
  for (const tab of await waTabs()) chrome.tabs.reload(tab.id);
});
