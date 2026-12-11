// LE WhatsApp 记录 — content script on https://web.whatsapp.com
//
// 1. Reads the messages WhatsApp Web shows for the open chat (never types or sends).
// 2. Optional "auto-open": when a chat in the left list gets a new message, it opens that
//    chat so its messages (and some earlier ones) get recorded, then puts the "unread"
//    mark back. It waits while a person is using this computer.
// 3. Reports the page's health once a minute (logged in? QR? phone offline? …).
(() => {
  "use strict";

  const EXT_VERSION = chrome.runtime.getManifest().version;
  // Old: "true_<chat jid>_<id>"; since Dec 2026: the bare message id.
  const DATA_ID = /^(true|false)_[^_]+@[a-z.]+_[A-Za-z0-9]+|^[A-Za-z0-9]{8,64}$/;
  const SCAN_DELAY_MS = 600;
  const FLUSH_EVERY_MS = 2000;
  const BEAT_EVERY_MS = 60 * 1000;
  const MAX_PREVIEW_ROWS = 40;
  const PERSON_IDLE_MS = 60 * 1000;      // auto-open waits this long after the last mouse/keyboard use
  const TOP_ROWS_WATCHED = 8;
  const DEFAULTS = { paused: false, autoOpen: false, restoreUnread: true, historyScreens: 5 };

  const sentMessages = new Map();   // data-id -> fingerprint of what we last sent
  const rowSignature = new Map();   // chat title -> fingerprint of its row in the list
  const handledLines = new Map();   // chat title -> preview text when we last opened it ourselves
  let listBaselined = false;
  let buffer = [];
  let scanTimer = null;
  let settings = { ...DEFAULTS };
  let lastPersonAt = 0;
  let queue = [];                   // chat titles waiting to be opened
  let busy = false;
  let lastProblem = "";

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const jitter = (ms) => ms + Math.floor(Math.random() * ms * 0.5);

  chrome.storage.local.get(DEFAULTS, (s) => { settings = { ...DEFAULTS, ...s }; });
  chrome.storage.onChanged.addListener((changes) => {
    for (const [key, change] of Object.entries(changes)) if (key in DEFAULTS) settings[key] = change.newValue;
  });

  // Only real (trusted) input counts as "a person is using this computer".
  for (const type of ["mousedown", "keydown", "wheel", "touchstart"]) {
    window.addEventListener(type, (e) => { if (e.isTrusted) lastPersonAt = Date.now(); }, true);
  }
  const personActive = () => Date.now() - lastPersonAt < PERSON_IDLE_MS;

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

  function bodyText() {
    return (document.body && document.body.innerText || "").slice(0, 5000);
  }

  // ok | qr | other_window | phone_offline | loading | unknown
  function pageState() {
    const side = document.querySelector("#pane-side");
    const text = bodyText();
    if (!side) {
      if (/open in another window|在其他窗口|另一个窗口/i.test(text)) return "other_window";
      if (document.querySelector("canvas[aria-label], [data-ref] canvas, div[data-ref]") ||
          /scan the qr code|link with phone number|扫描二维码|使用手机号/i.test(text)) return "qr";
      return "loading";
    }
    if (/phone (is )?not connected|computer not connected|trying to reach phone|手机未连接|电脑未连接|正在尝试连接手机/i.test(text)) {
      return "phone_offline";
    }
    return "ok";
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
    el.querySelectorAll("[data-testid]").forEach((n) => {
      const id = n.getAttribute("data-testid");
      if (/^tail-(in|out)$/.test(id)) names.add(id);
    });
    return Array.from(names).slice(0, 20);
  }

  function authorOf(pre) {
    const m = /\]\s*(.*?):\s*$/.exec(pre || "");
    return m ? m[1].trim() : "";
  }

  // Who sent it: the bubble "tail" marks the first bubble of each run (tail-in = customer,
  // tail-out = us); bubbles without a tail belong to the run above; otherwise compare the
  // author in the header text with the chat's name.
  function directionOf(icons, pre, title, previous) {
    if (icons.includes("tail-out")) return true;
    if (icons.includes("tail-in")) return false;
    if (previous !== null) return previous;
    const author = authorOf(pre);
    if (author && title) return author !== title.trim();
    return null;
  }

  function guessType(el, text, icons) {
    const has = (re) => icons.some((name) => re.test(name));
    if (has(/recalled/)) return "deleted";
    if (has(/audio|ptt|voice/)) return "voice";
    if (has(/^doc|document|file/)) return "file";
    if (has(/media-play|video|gif/)) return "video";
    if (el.querySelector('img[src^="blob:"]')) return "image";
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
    let previous = null;
    main.querySelectorAll("[data-id]").forEach((el) => {
      const dataId = el.getAttribute("data-id") || "";
      if (!DATA_ID.test(dataId)) return;
      if (el.parentElement && el.parentElement.closest("[data-id]")) return;   // nested copy
      if (!el.querySelector("[data-testid='msg-container'], [data-pre-plain-text], img, [data-icon]")) {
        previous = null;            // placeholder row (not drawn yet): the run is broken
        return;
      }
      const copyable = el.querySelector("[data-pre-plain-text]");
      const pre = copyable ? copyable.getAttribute("data-pre-plain-text") || "" : "";
      const textNode = copyable ? copyable.querySelector(".selectable-text") : null;
      const text = textOf(textNode).trim();
      const icons = iconsIn(el);
      const type = guessType(el, text, icons);
      const fromMe = directionOf(icons, pre, title, previous);
      previous = fromMe;
      const meta = el.querySelector("[data-testid='msg-meta'] span, div[role='button'] span[dir='auto']");
      const timeLabel = meta ? (meta.textContent || "").trim().slice(0, 20) : "";
      const fingerprint = `${type}|${text}|${fromMe}`;
      if (sentMessages.get(dataId) === fingerprint) return;
      sentMessages.set(dataId, fingerprint);
      buffer.push({
        kind: "message", data_id: dataId, chat_title: title, from_me: fromMe, pre, text: text || null, type,
        icons, time_label: timeLabel, seen_at: seenAt,
      });
    });
  }

  // ------------------------------------------------------------- chat list
  function chatRows() {
    const side = document.querySelector("#pane-side");
    if (!side) return [];
    return Array.from(side.querySelectorAll("[role='listitem'], [role='row']")).filter((row) => !row.querySelector("[role='listitem'], [role='row']"));
  }

  function rowInfo(row) {
    const lines = (row.innerText || "").split("\n").map((s) => s.trim()).filter(Boolean).slice(0, 6)
      .map((s) => s.slice(0, 300));
    const titled = row.querySelector("span[title]");
    const title = ((titled && titled.getAttribute("title")) || lines[0] || "").trim();
    const unreadEl = row.querySelector("[aria-label*='unread' i], [aria-label*='未读']");
    const unread = unreadEl ? parseInt(unreadEl.textContent, 10) || 1 : 0;
    return { title, lines, unread };
  }

  // The row's text without the unread counter (which our own "mark as unread" changes).
  function previewKey(info) {
    return info.lines.filter((l) => !/^\d{1,4}$/.test(l)).join("|");
  }

  function scanList() {
    const rows = chatRows();
    if (!rows.length) return;
    const seenAt = new Date().toISOString();
    const open = chatTitle();
    rows.slice(0, MAX_PREVIEW_ROWS).forEach((row, index) => {
      const info = rowInfo(row);
      if (!info.title || !info.lines.length) return;
      const fingerprint = info.lines.join("|") + "|" + info.unread;
      const before = rowSignature.get(info.title);
      if (before === fingerprint) return;
      rowSignature.set(info.title, fingerprint);
      const changed = listBaselined && before !== undefined;
      const appeared = listBaselined && before === undefined;
      if (info.unread || changed || appeared) {
        buffer.push({ kind: "chat_preview", chat_title: info.title, lines: info.lines, unread: info.unread,
                      position: index, seen_at: seenAt });
      }
      // Something new in this chat (a customer wrote, or we replied from the phone): open it later.
      const linesKey = previewKey(info);
      // (our own "mark as unread" changes only the badge, not the text: that is not news)
      const fresh = handledLines.get(info.title) !== linesKey &&
        (info.unread > 0 || ((changed || appeared) && index < TOP_ROWS_WATCHED));
      if (fresh && info.title !== open && !queue.includes(info.title)) queue.push(info.title);
    });
    listBaselined = true;
  }

  // ------------------------------------------------------------- auto-open
  function findRow(title) {
    return chatRows().find((row) => rowInfo(row).title === title) || null;
  }

  function press(el, kind = "click") {
    const target = el.querySelector("[role='gridcell'], [role='button'], [tabindex]") || el;
    const rect = target.getBoundingClientRect();
    const opts = { bubbles: true, cancelable: true, view: window, clientX: rect.left + rect.width / 2,
                   clientY: rect.top + rect.height / 2, button: kind === "context" ? 2 : 0 };
    if (kind === "context") {
      target.dispatchEvent(new MouseEvent("contextmenu", opts));
      return;
    }
    for (const type of ["pointerdown", "mousedown", "pointerup", "mouseup", "click"]) {
      const Ctor = type.startsWith("pointer") ? PointerEvent : MouseEvent;
      target.dispatchEvent(new Ctor(type, opts));
    }
  }

  async function waitFor(check, timeoutMs) {
    const until = Date.now() + timeoutMs;
    while (Date.now() < until) {
      if (check()) return true;
      await sleep(250);
    }
    return false;
  }

  function messageScroller() {
    let el = document.querySelector("#main [data-id]");
    while (el && el !== document.body) {
      const style = getComputedStyle(el);
      if (/(auto|scroll)/.test(style.overflowY) && el.scrollHeight > el.clientHeight + 50) return el;
      el = el.parentElement;
    }
    return null;
  }

  // Scroll up a few screens so WhatsApp draws (and loads) earlier messages; each screen is
  // recorded by the observer on the way. Stops early when nothing older appears.
  async function loadHistory(screens) {
    let steps = 0;
    let stuck = 0;
    for (; steps < screens; steps++) {
      const box = messageScroller();            // looked up again each time: WhatsApp may redraw it
      if (!box) break;
      const before = document.querySelectorAll("#main [data-id]").length;
      const top = box.scrollTop;
      box.scrollTop = Math.max(0, top - box.clientHeight * 0.85);
      await sleep(jitter(900));
      scan(true);
      const grew = document.querySelectorAll("#main [data-id]").length !== before;
      stuck = top === 0 && !grew ? stuck + 1 : 0;
      if (stuck >= 2) break;                    // at the very beginning of the chat
    }
    const box = messageScroller();
    if (box) box.scrollTop = box.scrollHeight;  // back to the newest message
    return steps;
  }

  async function markUnread(title) {
    const row = findRow(title);
    if (!row) return false;
    press(row, "context");
    await sleep(500);
    const item = Array.from(document.querySelectorAll("[role='application'] li, [role='menu'] [role='menuitem'], li[role='button'], div[role='button']"))
      .find((n) => /^(mark as unread|标记为未读|標示為未讀)$/i.test((n.innerText || "").trim()));
    if (item) {
      press(item);
      await sleep(300);
      return true;
    }
    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    return false;
  }

  async function recordOpenings() {
    const { opened = [] } = await chrome.storage.local.get("opened");
    const dayAgo = Date.now() - 24 * 3600 * 1000;
    const next = opened.filter((t) => t > dayAgo);
    next.push(Date.now());
    await chrome.storage.local.set({ opened: next });
  }

  async function openNext(force = false) {
    if (busy || !queue.length) return;
    if (!force && (!settings.autoOpen || settings.paused || personActive() || pageState() !== "ok")) return;
    busy = true;
    const title = queue.shift();
    try {
      const row = findRow(title);
      if (!row) return;                                   // scrolled out of the list: next change brings it back
      const hadUnread = rowInfo(row).unread > 0;
      press(row);
      const opened = await waitFor(() => chatTitle() === title, 8000);
      if (!opened) return;
      await sleep(jitter(1200));
      scan(true);
      const { deep = {} } = await chrome.storage.local.get("deep");
      const firstTime = !deep[title];
      await loadHistory(firstTime ? Math.max(0, settings.historyScreens | 0) : 1);
      if (firstTime) {
        deep[title] = Date.now();
        await chrome.storage.local.set({ deep });
      }
      scan(true);
      flush();
      if (hadUnread && settings.restoreUnread) await markUnread(title);
      const after = findRow(title);
      if (after) handledLines.set(title, previewKey(rowInfo(after)));
      await recordOpenings();
    } catch (e) {
      console.warn("[LE WhatsApp 记录] auto-open failed", e);
    } finally {
      busy = false;
    }
  }

  // ---------------------------------------------------------------- sending
  function context(state) {
    return {
      v: 1, ext_version: EXT_VERSION, account: { wid: ownWid() },
      tz_offset_min: new Date().getTimezoneOffset(), state,
    };
  }

  function send(message) {
    try {
      chrome.runtime.sendMessage(message);
      return true;
    } catch (e) {
      return false;                 // extension reloaded: the background will refresh this tab
    }
  }

  function flush() {
    if (!buffer.length) return;
    const items = buffer;
    buffer = [];
    if (!send({ type: "capture", batch: { ...context({ page: pageState() }), items } })) {
      buffer = items.concat(buffer).slice(-2000);
    }
  }

  async function beat() {
    const { opened = [] } = await chrome.storage.local.get("opened");
    const dayAgo = Date.now() - 24 * 3600 * 1000;
    const page = pageState();
    send({
      type: "beat",
      state: {
        page, logged_in: page === "ok" || page === "phone_offline", chat_open: !!document.querySelector("#main"),
        auto_open: !!settings.autoOpen, waiting: queue.length, person_active: personActive(),
        opened_24h: opened.filter((t) => t > dayAgo).length, ext_version: EXT_VERSION, account: ownWid(),
      },
    });
    if (page !== lastProblem) lastProblem = page;
  }

  function scan(now = false) {
    scanTimer = null;
    if (settings.paused) return;
    try {
      scanMessages();
      scanList();
    } catch (e) {
      console.warn("[LE WhatsApp 记录] scan failed", e);
    }
    if (!now) openNext();
  }

  function scheduleScan() {
    if (!scanTimer) scanTimer = setTimeout(() => scan(), SCAN_DELAY_MS);
  }

  chrome.runtime.onMessage.addListener((message, sender, reply) => {
    if (message.type === "open-now") {
      // From the popup: check the list right away, even if a person is using the computer.
      scan(true);
      const first = chatRows().map(rowInfo).find((r) => r.unread > 0);
      if (first && !queue.includes(first.title)) queue.unshift(first.title);
      openNext(true).then(() => reply({ ok: true, opened: first ? first.title : null }));
      return true;
    }
    if (message.type === "ping") {
      reply({ ok: true, page: pageState() });
    }
    return false;
  });

  new MutationObserver(scheduleScan).observe(document.documentElement, {
    childList: true, subtree: true, characterData: true,
  });
  setInterval(flush, FLUSH_EVERY_MS);
  setInterval(() => openNext(), 4000);
  setInterval(beat, BEAT_EVERY_MS);
  setTimeout(beat, 5000);
  scheduleScan();
})();
