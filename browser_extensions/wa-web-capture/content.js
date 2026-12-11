// LE WhatsApp 记录 — content script on https://web.whatsapp.com
// Read-only: it looks at what WhatsApp Web already shows and never clicks, types or sends.
(() => {
  "use strict";

  const EXT_VERSION = chrome.runtime.getManifest().version;
  const DATA_ID = /^(true|false)_[^_]+@[a-z.]+_[A-Za-z0-9]+/;
  const SCAN_DELAY_MS = 600;
  const FLUSH_EVERY_MS = 2000;
  const HEARTBEAT_EVERY_MS = 5 * 60 * 1000;
  const MAX_PREVIEW_ROWS = 40;

  const sentMessages = new Map();   // data-id -> fingerprint of what we last sent
  const sentPreviews = new Map();   // chat title -> fingerprint
  let buffer = [];
  let scanTimer = null;

  // ---------------------------------------------------------------- helpers
  function ownWid() {
    for (const key of ["last-wid-md", "last-wid"]) {
      try {
        const value = localStorage.getItem(key);
        if (value) return value.replace(/^"|"$/g, "");
      } catch (e) { /* storage blocked */ }
    }
    return null;
  }

  function loggedIn() {
    return !!document.querySelector("#pane-side");
  }

  // Text with emoji (WhatsApp draws emoji as <img alt="😀">) and line breaks.
  function textOf(node) {
    if (!node) return "";
    let out = "";
    node.childNodes.forEach((child) => {
      if (child.nodeType === Node.TEXT_NODE) out += child.nodeValue;
      else if (child.nodeName === "IMG") out += child.getAttribute("alt") || "";
      else if (child.nodeName === "BR") out += "\n";
      else out += textOf(child);
    });
    return out;
  }

  function iconsIn(el) {
    const names = new Set();
    el.querySelectorAll("[data-icon]").forEach((n) => names.add(n.getAttribute("data-icon")));
    return Array.from(names).slice(0, 20);
  }

  function guessType(el, text, icons) {
    const has = (re) => icons.some((name) => re.test(name));
    if (has(/recalled/)) return "deleted";
    if (has(/audio|ptt|voice/)) return "voice";
    if (has(/^doc|document|file/)) return "file";
    if (has(/media-play|video|gif/)) return "video";
    if (el.querySelector('img[src^="blob:"]')) return text ? "image" : "image";
    if (has(/location/)) return "location";
    if (has(/vcard|contact/)) return "contact";
    if (has(/poll/)) return "poll";
    return text ? "text" : "other";
  }

  function chatTitle() {
    const header = document.querySelector("#main header");
    if (!header) return null;
    const span = header.querySelector("span[dir='auto'][title]") || header.querySelector("span[dir='auto']");
    return span ? (span.getAttribute("title") || span.textContent || "").trim() || null : null;
  }

  // ------------------------------------------------------------- open chat
  function scanMessages() {
    const main = document.querySelector("#main");
    if (!main) return;
    const title = chatTitle();
    const seenAt = new Date().toISOString();
    main.querySelectorAll("[data-id]").forEach((el) => {
      const dataId = el.getAttribute("data-id") || "";
      if (!DATA_ID.test(dataId)) return;
      if (el.parentElement && el.parentElement.closest("[data-id]")) return;   // nested copy
      const copyable = el.querySelector("[data-pre-plain-text]");
      const pre = copyable ? copyable.getAttribute("data-pre-plain-text") || "" : "";
      const textNode = copyable ? copyable.querySelector(".selectable-text") : null;
      const text = textOf(textNode).trim();
      const icons = iconsIn(el);
      const type = guessType(el, text, icons);
      const meta = el.querySelector("[data-testid='msg-meta'] span, div[role='button'] span[dir='auto']");
      const timeLabel = meta ? (meta.textContent || "").trim().slice(0, 20) : "";
      const fingerprint = `${type}|${text}`;
      if (sentMessages.get(dataId) === fingerprint) return;
      sentMessages.set(dataId, fingerprint);
      buffer.push({
        kind: "message", data_id: dataId, chat_title: title, pre, text: text || null, type,
        icons, time_label: timeLabel, seen_at: seenAt,
      });
    });
  }

  // ------------------------------------------------------------- chat list
  function scanPreviews() {
    const side = document.querySelector("#pane-side");
    if (!side) return;
    const rows = side.querySelectorAll("[role='listitem'], [role='row']");
    const seenAt = new Date().toISOString();
    Array.from(rows).slice(0, MAX_PREVIEW_ROWS).forEach((row) => {
      const lines = (row.innerText || "").split("\n").map((s) => s.trim()).filter(Boolean).slice(0, 6)
        .map((s) => s.slice(0, 300));
      if (!lines.length) return;
      const titled = row.querySelector("span[title]");
      const title = (titled && titled.getAttribute("title")) || lines[0];
      const unreadEl = row.querySelector("[aria-label*='unread' i]");
      const unread = unreadEl ? parseInt(unreadEl.textContent, 10) || 1 : 0;
      const fingerprint = lines.join("|") + "|" + unread;
      if (sentPreviews.get(title) === fingerprint) return;
      const firstPass = !sentPreviews.has(title);
      sentPreviews.set(title, fingerprint);
      if (firstPass && !unread) return;   // on start-up only unread chats are worth noting
      buffer.push({ kind: "chat_preview", chat_title: title, lines, unread, seen_at: seenAt });
    });
  }

  // ---------------------------------------------------------------- sending
  function context(state) {
    return {
      v: 1, ext_version: EXT_VERSION, account: { wid: ownWid() },
      tz_offset_min: new Date().getTimezoneOffset(), state,
    };
  }

  function flush() {
    if (!buffer.length) return;
    const items = buffer;
    buffer = [];
    try {
      chrome.runtime.sendMessage({ type: "capture", batch: { ...context({ logged_in: loggedIn() }), items } });
    } catch (e) {
      // Extension was reloaded: this page needs a refresh to reconnect.
      buffer = items.concat(buffer).slice(-2000);
    }
  }

  function heartbeat() {
    try {
      chrome.runtime.sendMessage({
        type: "heartbeat",
        batch: { ...context({ logged_in: loggedIn(), chat_open: !!document.querySelector("#main") }), items: [] },
      });
    } catch (e) { /* ignored */ }
  }

  function scan() {
    scanTimer = null;
    chrome.storage.local.get({ paused: false }, ({ paused }) => {
      if (paused) return;
      try {
        scanMessages();
        scanPreviews();
      } catch (e) {
        console.warn("[LE WhatsApp 记录] scan failed", e);
      }
    });
  }

  function scheduleScan() {
    if (!scanTimer) scanTimer = setTimeout(scan, SCAN_DELAY_MS);
  }

  new MutationObserver(scheduleScan).observe(document.documentElement, {
    childList: true, subtree: true, characterData: true,
  });
  setInterval(flush, FLUSH_EVERY_MS);
  setInterval(heartbeat, HEARTBEAT_EVERY_MS);
  setTimeout(heartbeat, 15000);
  scheduleScan();
})();
