// LE WhatsApp 记录 — background worker: keeps a queue and posts it to the server.
"use strict";

const DEFAULTS = { server: "https://bagradar.com", token: "", paused: false };
const QUEUE_LIMIT = 5000;
const CHUNK = 200;
let flushing = false;

async function settings() {
  return chrome.storage.local.get(DEFAULTS);
}

async function setStatus(patch) {
  const { status = {} } = await chrome.storage.local.get("status");
  const next = { ...status, ...patch };
  await chrome.storage.local.set({ status: next });
  const { queue = [] } = await chrome.storage.local.get("queue");
  const bad = !!next.last_error;
  chrome.action.setBadgeBackgroundColor({ color: bad ? "#b00020" : "#1b7f3b" });
  chrome.action.setBadgeText({ text: bad ? "!" : queue.length ? String(Math.min(queue.length, 999)) : "" });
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
  return data;
}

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
      const { queue = [] } = await chrome.storage.local.get("queue");
      if (!queue.length) break;
      // One request = one WhatsApp number (each Chrome profile normally watches one number).
      const wid = JSON.stringify(queue[0].context.account || {});
      let size = 0;
      while (size < queue.length && size < CHUNK && JSON.stringify(queue[size].context.account || {}) === wid) size++;
      const chunk = queue.slice(0, size);
      const items = chunk.map((entry) => entry.item);
      const data = await post("/inbox/capture/wa-web", { ...chunk[chunk.length - 1].context, items });
      const { queue: current = [] } = await chrome.storage.local.get("queue");
      await chrome.storage.local.set({ queue: current.slice(chunk.length) });
      const { status = {} } = await chrome.storage.local.get("status");
      await setStatus({
        last_ok_at: new Date().toISOString(), last_error: null,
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

chrome.runtime.onMessage.addListener((message, sender, reply) => {
  (async () => {
    if (message.type === "capture") {
      await enqueue(message.batch);
      await flush();
    } else if (message.type === "heartbeat") {
      await setStatus({ last_heartbeat_at: new Date().toISOString(), wa_state: message.batch.state });
      try {
        await post("/inbox/capture/wa-web", message.batch);
        await setStatus({ last_error: null });
        await flush();
      } catch (e) {
        await setStatus({ last_error: String(e.message || e), last_error_at: new Date().toISOString() });
      }
    } else if (message.type === "test") {
      try {
        const data = await post("/inbox/capture/ping");
        await setStatus({ last_error: null });
        reply({ ok: true, device: data.device });
      } catch (e) {
        reply({ ok: false, message: String(e.message || e) });
      }
      return;
    } else if (message.type === "retry") {
      await flush();
    }
    reply({ ok: true });
  })();
  return true;   // async reply
});

chrome.alarms.create("flush", { periodInMinutes: 1 });
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === "flush") flush();
});
