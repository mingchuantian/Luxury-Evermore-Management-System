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
  const DEFAULTS = { paused: false, autoOpen: false, historyScreens: 5, includeGroups: true };

  const sentMessages = new Map();   // data-id -> fingerprint of what we last sent
  const rowSignature = new Map();   // chat title -> fingerprint of its row in the list (for previews)
  const rowState = new Map();       // chat title -> {key, unread} last time we looked
  const handledStamp = new Map();   // chat title -> row key (time + last line) already recorded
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
  // What each chat's row looked like when we last recorded it — kept across page reloads, so a chat
  // that changed while the page was reloading / the computer was off is still noticed.
  let handledLoaded = false;
  chrome.storage.local.get({ handled: {} }, ({ handled }) => {
    Object.entries(handled || {}).forEach(([title, key]) => { if (!handledStamp.has(title)) handledStamp.set(title, key); });
    handledLoaded = true;
  });
  function saveHandled() {
    if (!handledLoaded) return;
    const entries = Array.from(handledStamp.entries()).slice(-800);
    chrome.storage.local.set({ handled: Object.fromEntries(entries) });
  }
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
    if (layoutProblem()) return "layout";
    return "ok";
  }

  // Self-check: can we still read what we need? (WhatsApp changes its page from time to time.)
  function layoutProblem() {
    const rows = Array.from(document.querySelectorAll("#pane-side [role='row'], #pane-side [role='listitem']"));
    if (rows.length && !rows.some((r) => r.querySelector("span[title]"))) return "list";
    if (document.querySelector("#main header") && !document.querySelector("#main header [data-testid='conversation-info-header-chat-title']")) return "title";
    if (structure.checked >= 20 && structure.unknown / structure.checked > 0.3) return "types";
    return null;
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

  // The message's own words: not the quoted message it replies to (that sits inside the same
  // bubble, also as .selectable-text), and not a link/number span nested inside the text.
  function ownText(copyable) {
    if (!copyable) return "";
    const nodes = Array.from(copyable.querySelectorAll(".selectable-text")).filter((n) =>
      !n.closest("[data-testid='quoted-message']") && !(n.parentElement && n.parentElement.closest(".selectable-text")));
    return nodes.length ? textOf(nodes[0]).trim() : "";
  }

  // The message being replied to: { author, text } ("You" = us).
  function quoteOf(el) {
    const q = el.querySelector("[data-testid='quoted-message']");
    if (!q) return null;
    const who = q.querySelector("[data-testid='author']");
    const said = q.querySelector(".selectable-text");
    if (said) {
      const text = textOf(said).trim();
      let author = who ? (who.innerText || who.textContent || "").trim() : "";
      if (!author) {                                  // quoting ourselves: the first line just says "You"
        const first = ((q.innerText || "").split("\n").map((t) => t.trim()).filter(Boolean)[0]) || "";
        if (first && !text.startsWith(first)) author = first;
      }
      return { author: author.slice(0, 120) || null, text: text.slice(0, 500) };
    }
    const lines = (q.innerText || "").split("\n").map((t) => t.trim()).filter(Boolean);
    if (!lines.length) return null;
    return { author: lines.length > 1 ? lines[0].slice(0, 120) : null, text: lines.slice(lines.length > 1 ? 1 : 0).join("\n").slice(0, 500) };
  }

  // A document's file name (the bubble has no text of its own).
  function fileNameOf(el) {
    const view = el.querySelector("[title^='View \"'], [title^='查看']");
    const m = view ? /["“](.+)["”]/.exec(view.getAttribute("title") || "") : null;
    if (m) return m[1].slice(0, 300);
    const det = el.querySelector("[data-testid='document-thumb-details']");
    const span = det && Array.from(det.querySelectorAll("span")).find((n) => /\.[A-Za-z0-9]{1,6}$/.test((n.textContent || "").trim()));
    return span ? span.textContent.trim().slice(0, 300) : "";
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

  // The bubble's own markers (data-testid), e.g. "ptt_audio_body", "image-thumb", "sticker-container".
  function marksIn(el) {
    const names = new Set();
    el.querySelectorAll("[data-testid]").forEach((n) => names.add(n.getAttribute("data-testid").replace(/[0-9A-F]{8,}/gi, "#")));
    return Array.from(names).slice(0, 25);
  }

  const KNOWN_MARKS = /^(selectable-text|ptt|audio|image-thumb|video|sticker|document|location|vcard|poll|recalled|media|gif|view-once|link-preview|quoted)/i;

  function guessType(el, text, icons, marks) {
    const has = (re) => icons.some((name) => re.test(name)) || marks.some((name) => re.test(name));
    if (has(/recalled|revoked|deleted/)) return "deleted";
    if (has(/ptt|audio|voice/)) return "voice";
    if (has(/sticker/)) return "sticker";
    if (has(/^doc|document|file/)) return "file";
    if (has(/video|gif|media-play/)) return "video";
    if (has(/image-thumb/) || el.querySelector('img[src^="blob:"]')) return "image";
    if (has(/location/)) return "location";
    if (has(/vcard|contact-card/)) return "contact";
    if (has(/poll/)) return "poll";
    return text ? "text" : "other";
  }

  // The chat's name in the header. NOT the line under it ("click here for contact info",
  // "Business Account", "Angel, 田, You"…), which also carries a title attribute.
  let titleSource = "none";
  function headerTitle() {
    const header = document.querySelector("#main header");
    if (!header) return null;
    const named = header.querySelector("[data-testid='conversation-info-header-chat-title']");
    if (named) {
      titleSource = "testid";
      return (named.textContent || "").trim() || null;
    }
    titleSource = "fallback";
    const span = header.querySelector("[data-testid='conversation-info-header-chat-title-name'] span") ||
      header.querySelector("span[dir='auto']");
    return span ? (span.getAttribute("title") || span.textContent || "").trim() || null : null;
  }

  // Group chats are internal (staff groups…): not recorded unless switched on in the settings.
  function isGroupChat() {
    const header = document.querySelector("#main header");
    if (!header) return false;
    const info = header.querySelector("[data-testid='conversation-info-header-button']");
    const label = info ? (info.getAttribute("title") || info.getAttribute("aria-label") || "") : "";
    if (/group|群组|群組/i.test(label)) return true;
    return !!header.querySelector("[data-icon='default-group'], [data-icon='group']");
  }

  // The chat highlighted in the left list (aria-selected), as a second opinion.
  function selectedTitle() {
    const side = document.querySelector("#pane-side");
    const selected = side && side.querySelector("[aria-selected='true']");
    const row = selected && selected.closest("[role='row'], [role='listitem']");
    if (!row) return null;
    const titled = row.querySelector("span[title]");
    return titled ? (titled.getAttribute("title") || "").trim() || null : null;
  }

  // The list's name for the open chat (the list and the header can spell a name differently).
  function chatTitle() {
    const header = headerTitle();
    const selected = selectedTitle();
    if (selected && (!header || squash(header) === squash(selected))) return selected;
    return header || selected;
  }

  function squash(t) {
    return (t || "").replace(/[\u200e\u200f\u202a-\u202e\s]/g, "");
  }

  // ------------------------------------------------------------- open chat
  // Date dividers in a chat ("TODAY", "Yesterday", "Monday", "10/12/2026"…). Other one-line notes
  // ("1 unread message", "Messages are end-to-end encrypted…") are not dates.
  const DAY_WORDS = /^(today|yesterday|今天|昨天|monday|tuesday|wednesday|thursday|friday|saturday|sunday|星期[一二三四五六日天]|周[一二三四五六日天])$/i;
  function looksLikeDay(text) {
    if (!text || text.length > 40 || text.includes("\n")) return false;
    if (DAY_WORDS.test(text)) return true;
    if (/^\d{1,4}[/.\-]\d{1,2}[/.\-]\d{1,4}$/.test(text)) return true;
    if (/^\d{4}\s*年/.test(text)) return true;
    return /(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s/i.test(text + " ") && /\d/.test(text) && text.split(/\s+/).length <= 4;
  }

  // For each drawn message, the nearest date divider above it (WhatsApp draws only part of a long chat).
  function dayLabels(main) {
    const days = new Map();
    let current = "";
    main.querySelectorAll("[role='row']").forEach((row) => {
      const message = row.matches("[data-id]") ? row : row.querySelector("[data-id]");
      if (message) {
        days.set(message, current);
        return;
      }
      const text = (row.innerText || "").trim();
      if (looksLikeDay(text)) current = text;
    });
    return days;
  }

  function clockIn(el) {
    const meta = el.querySelector("[data-testid='msg-meta']");
    const text = meta ? meta.innerText || meta.textContent || "" : "";
    const m = /\d{1,2}[:.]\d{2}(?:\s?[ap]\.?\s?m\.?)?/i.exec(text);
    return m ? m[0] : "";
  }

  let structure = { checked: 0, unknown: 0, title: "none" };   // for the page's self-check
  const groupTitles = new Set();

  function scanMessages() {
    const main = document.querySelector("#main");
    if (!main) return;
    const title = chatTitle();
    structure.title = titleSource;
    if (isGroupChat()) {
      if (title) groupTitles.add(title);
      if (!settings.includeGroups) return;
    }
    const group = isGroupChat();
    const seenAt = new Date().toISOString();
    const days = dayLabels(main);
    let previous = null;
    const found = [];
    main.querySelectorAll("[data-id]").forEach((el) => {
      const dataId = el.getAttribute("data-id") || "";
      if (!DATA_ID.test(dataId)) return;
      if (el.parentElement && el.parentElement.closest("[data-id]")) return;   // nested copy
      if (el.querySelector("[data-testid='msg-notification-container']") && !el.querySelector("[data-testid='msg-container']")) {
        previous = null;            // WhatsApp's own card ("Not a contact", "Safety tools", encryption note…)
        return;
      }
      if (!el.querySelector("[data-testid='msg-container'], [data-pre-plain-text], img, [data-icon]")) {
        previous = null;            // placeholder row (not drawn yet): the run is broken
        return;
      }
      const copyable = el.querySelector("[data-pre-plain-text]");
      const pre = copyable ? copyable.getAttribute("data-pre-plain-text") || "" : "";
      const icons = iconsIn(el);
      const marks = marksIn(el);
      let text = ownText(copyable);
      const quote = quoteOf(el);
      const type = guessType(el, text, icons, marks);
      const fileName = type === "file" ? fileNameOf(el) : "";
      structure.checked++;
      if (type === "other") structure.unknown++;
      const fromMe = directionOf(icons, pre, title, previous);
      previous = fromMe;
      const timeLabel = clockIn(el);
      const dayLabel = days.get(el) || "";
      found.push({
        kind: "message", data_id: dataId, chat_title: title, from_me: fromMe, pre, text: text || null, type,
        quote, file_name: fileName || null,
        icons, marks, time_label: timeLabel, day_label: dayLabel, is_group: group, seen_at: seenAt, scan_index: found.length,
      });
    });
    // A chat switch half-way drawn (header already says the new chat, bubbles still the old one's):
    // in a one-to-one chat every customer line carries the chat's name. If not, skip this look.
    if (!group && title && found.some((m) => m.from_me === false && authorOf(m.pre) && squash(authorOf(m.pre)) !== squash(title))) {
      structure.stale = (structure.stale || 0) + 1;
      return;
    }
    // Something new or changed → send the whole drawn part of the chat, in page order: the server
    // uses the order (several messages share a minute) and the neighbours' dates (files, photos).
    let changed = false;
    found.forEach((m) => {
      const fingerprint = `${m.type}|${m.text}|${m.from_me}|${m.day_label}|${m.time_label}|${m.quote ? m.quote.text : ""}`;
      if (sentMessages.get(m.data_id) !== fingerprint) changed = true;
      sentMessages.set(m.data_id, fingerprint);
    });
    if (changed) found.forEach((m) => buffer.push(m));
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
    const stamp = row.querySelector("[data-testid='chat-list-timestamp']");
    const ts = ((stamp && stamp.innerText) || "").trim();
    // The last line under the name: with the time it tells "something new" even within the same minute.
    const second = row.querySelector("[data-testid='cell-frame-secondary']");
    const titledLine = second && second.querySelector("span[title]");
    const preview = norm(titledLine ? titledLine.getAttribute("title") : (second ? (second.innerText || "").replace(/\d+\s*$/, "") : ""));
    const transient = TRANSIENT.test(preview);       // "typing…", "recording audio…": not a message
    return { title, lines, unread, ts, preview, transient, key: `${ts}|${preview}` };
  }

  const TRANSIENT = /^(typing|recording|正在输入|正在录|输入中|录音中)|(is|are) (typing|recording)|正在输入|正在录音/i;

  const norm = (t) => (t || "").replace(/[\u200e\u200f\u202a-\u202e]/g, "").replace(/\s+/g, " ").trim();

  const isClock = (t) => /^\d{1,2}[:.]\d{2}/.test(t || "");
  const ACTIVITY_COOLDOWN_MS = 5 * 60 * 1000;   // the same chat is not reopened for "activity" within 5 minutes
  const BURST_WINDOW_MS = 10 * 60 * 1000;
  const BURST_MAX = 15;                         // more opens than this in 10 minutes = something is wrong
  const BURST_PAUSE_MS = 15 * 60 * 1000;
  const reasons = new Map();                    // queued title -> "read" | "activity" | "manual"
  const lastOpenedAt = new Map();
  let openTimes = [];
  let pausedUntil = 0;

  function enqueue(title, reason) {
    if (reason === "activity" && Date.now() - (lastOpenedAt.get(title) || 0) < ACTIVITY_COOLDOWN_MS) return;
    if (!queue.includes(title)) queue.push(title);
    if (reason === "read" || !reasons.has(title)) reasons.set(title, reason);
  }

  // When to open a chat: only after its unread mark is gone (read on the phone, so the phone
  // keeps its red dot and notification), and only when its last line changed since we recorded it.
  function scanList() {
    if (!handledLoaded) return;
    const rows = chatRows();
    if (!rows.length) return;
    const seenAt = new Date().toISOString();
    const open = squash(chatTitle());
    rows.slice(0, MAX_PREVIEW_ROWS).forEach((row, index) => {
      const info = rowInfo(row);
      if (!info.title || !info.lines.length) return;
      const fingerprint = info.lines.join("|") + "|" + info.unread;
      const before = rowSignature.get(info.title);
      if (before !== fingerprint) {
        rowSignature.set(info.title, fingerprint);
        if (listBaselined && (info.unread || before !== undefined)) {
          buffer.push({ kind: "chat_preview", chat_title: info.title, lines: info.lines, unread: info.unread,
                        position: index, seen_at: seenAt });
        }
      }
      const prev = rowState.get(info.title);
      rowState.set(info.title, { ts: info.ts, unread: info.unread, key: info.key });
      if (info.transient) return;                    // someone is typing: wait for the real line
      if (!prev) {                                   // first sight (start-up, or scrolled into view)
        if (info.unread) return;
        if (!handledStamp.has(info.title)) {         // never recorded: the hourly catch-up opens it
          handledStamp.set(info.title, info.key);
          return;
        }
        if (handledStamp.get(info.title) === info.key) return;
        // changed while we were away (reload, computer off): fall through and treat it as new
      }
      if (squash(info.title) === open) {             // open right now: recorded live
        handledStamp.set(info.title, info.key);
        return;
      }
      if (info.unread > 0) return;                   // not read on the phone yet: leave it alone
      if (groupTitles.has(info.title) && !settings.includeGroups) return;
      if (prev && prev.unread > 0) {
        enqueue(info.title, "read");                 // the customer's messages were just read on the phone
      } else if (isClock(info.ts) && handledStamp.get(info.title) !== info.key) {
        // A new time or a new last line on the row (e.g. a reply from the phone, or a second message
        // in the same minute). "Typing…", ticks turning blue, or "23:58" turning into "Yesterday"
        // at midnight are not new messages.
        enqueue(info.title, "activity");
      }
    });
    listBaselined = true;
  }

  // ------------------------------------------------------------- auto-open
  function findRow(title) {
    return chatRows().find((row) => rowInfo(row).title === title) || null;
  }

  function listScroller() {
    const side = document.querySelector("#pane-side");
    let el = side && side.querySelector("[role='row'], [role='listitem']");
    while (el && el !== document.body) {
      const style = getComputedStyle(el);
      if (/(auto|scroll)/.test(style.overflowY) && el.scrollHeight > el.clientHeight + 20) return el;
      el = el.parentElement;
    }
    return side;
  }

  // The chat list only draws the rows on screen: scroll it to bring a chat into view.
  async function findRowScrolling(title) {
    let row = findRow(title);
    if (row) return row;
    const box = listScroller();
    if (!box) return null;
    box.scrollTop = 0;
    await sleep(400);
    for (let i = 0; i < 40; i++) {
      row = findRow(title);
      if (row) return row;
      const before = box.scrollTop;
      box.scrollTop = before + box.clientHeight * 0.8;
      await sleep(450);
      if (box.scrollTop === before) break;
    }
    return findRow(title);
  }

  // WhatsApp draws only the rows on screen, so the list must sit at the top for us to see new
  // messages and unread marks on the most recent chats.
  function listToTop() {
    const box = listScroller();
    if (box && box.scrollTop > 0) box.scrollTop = 0;
  }

  // Walk down the chat list and note each chat (title, time, unread), up to `limit` chats.
  async function listChats(limit) {
    const box = listScroller();
    const found = new Map();
    if (!box) return [];
    box.scrollTop = 0;
    await sleep(400);
    for (let i = 0; i < 40 && found.size < limit; i++) {
      chatRows().forEach((row) => { const info = rowInfo(row); if (info.title && !found.has(info.title)) found.set(info.title, info); });
      const before = box.scrollTop;
      box.scrollTop = before + box.clientHeight * 0.8;
      await sleep(450);
      if (box.scrollTop === before) break;
    }
    box.scrollTop = 0;
    return Array.from(found.values()).slice(0, limit);
  }

  // Catch up: queue every chat whose latest activity we have not recorded yet (or never opened).
  // Chats with unread messages are left for the phone (groups only if they are recorded at all).
  const SWEEP_MANUAL = 25;                 // 全部补录: the 25 most recent chats
  const SWEEP_AUTO = 15;                   // hourly safety net: the 15 most recent (only those not fully recorded)
  const SYNC_GAP_MS = [10000, 25000];      // catching up opens one chat every 10–25 s, like a person would
  let nextSyncAt = 0;
  const CATCH_UP_SCREENS = 8;              // reopening a chat: at most this far up to reach what we have
  const SWEEP_EVERY_MS = 3600 * 1000;      // hourly safety net (only chats whose last line we have not recorded)
  async function sweep(limit, all) {
    const { deep = {} } = await chrome.storage.local.get("deep");
    const chats = await listChats(limit);
    let queued = 0;
    for (const info of chats) {
      if (info.unread > 0 || (groupTitles.has(info.title) && !settings.includeGroups)) continue;
      if (!all && deep[info.title] && handledStamp.get(info.title) === info.key) continue;
      if (!queue.includes(info.title)) { queue.push(info.title); reasons.set(info.title, "sync"); queued++; }
    }
    await chrome.storage.local.set({ lastSweepAt: Date.now() });
    return { queued, seen: chats.length };
  }

  // Ask main.js (inside the page) to press the element: press → release → click, the way that
  // opens a chat on the real page (Dec 2026).
  let clickSeq = 0;
  function pagePress(target) {
    return new Promise((resolve) => {
      const id = `t${Date.now()}_${++clickSeq}`;
      target.setAttribute("data-le-target", id);
      const done = (ok) => {
        window.removeEventListener("message", onMessage);
        target.removeAttribute("data-le-target");
        resolve(ok);
      };
      const onMessage = (event) => {
        if (event.source === window && event.data && event.data.__le === "pressed" && event.data.id === id) done(event.data.ok);
      };
      window.addEventListener("message", onMessage);
      window.postMessage({ __le: "press", id }, "*");
      setTimeout(() => done(false), 1000);
    });
  }

  // Where to press in a chat row: the inner frame (what WhatsApp listens to) or something inside
  // it. The row, its gridcell and the aria-selected layer do NOT work. Never the photo.
  function clickTargets(row) {
    const list = [row.querySelector("[data-testid='cell-frame-container']"),
                  row.querySelector("[data-testid='cell-frame-title']"),
                  row.querySelector("span[title]")];
    const seen = new Set();
    return list.filter((el) => el && !seen.has(el) && seen.add(el));
  }

  // Try the places one by one, checking each time whether the chat really opened;
  // the place that works is remembered and tried first next time.
  async function openChat(title) {
    const { openRecipe = null } = await chrome.storage.local.get("openRecipe");
    const tries = [];
    const first = findRow(title);
    const count = first ? clickTargets(first).length : 0;
    const order = [...Array(count).keys()];
    if (openRecipe !== null && openRecipe < count) order.unshift(openRecipe);
    for (const i of order.filter((v, k, a) => a.indexOf(v) === k)) {
      const row = findRow(title);
      if (!row) return { ok: false, error: "列表里找不到这个对话", tries };
      const target = clickTargets(row)[i];
      if (!target) continue;
      const delivered = await pagePress(target);
      tries.push(`press#${i}${delivered ? "" : "(没送达)"}`);
      const opened = await waitFor(() => squash(selectedTitle()) === squash(title) || squash(headerTitle()) === squash(title), 2500);
      if (opened) {
        await chrome.storage.local.set({ openRecipe: i });
        return { ok: true, tries };
      }
      const sel = selectedTitle(), head = headerTitle();
      tries[tries.length - 1] += `(焦点:${document.hasFocus() ? "有" : "无"}` +
        ` 选中:${sel ? (squash(sel) === squash(title) ? "是" : "别的") : "无"}` +
        ` 窗口:${document.querySelector("#main") ? "有" : "无"}` +
        ` 标题:${head ? (squash(head) === squash(title) ? "对" : "不对") : "无"})`;
    }
    if (!count) return { ok: false, error: "这一行里找不到可以点的位置（WhatsApp 可能改版了，点“复制诊断信息”发给开发者）", tries };
    return { ok: false, error: "点不开这个对话：" + tries.join(" "), tries };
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
  // The oldest message drawn right now (skipping empty placeholders).
  function topMessageId() {
    const el = Array.from(document.querySelectorAll("#main [data-id]")).find((e) =>
      !(e.parentElement && e.parentElement.closest("[data-id]")) && e.querySelector("[data-testid='msg-container'], [data-pre-plain-text]"));
    return el ? el.getAttribute("data-id") : null;
  }

  // Scroll up `screens` screens; with `known` (ids recorded before this opening), stop as soon as
  // the top of the screen is one of them (so a burst of 20 photos since last time is not cut off).
  async function loadHistory(screens, known = null) {
    let steps = 0;
    let stuck = 0;
    for (; steps < screens; steps++) {
      if (known && known.has(topMessageId())) break;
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

  async function recordOpenings() {
    const { opened = [] } = await chrome.storage.local.get("opened");
    const dayAgo = Date.now() - 24 * 3600 * 1000;
    const next = opened.filter((t) => t > dayAgo);
    next.push(Date.now());
    await chrome.storage.local.set({ opened: next });
  }

  async function openNext(force = false) {
    if (busy || !queue.length) return null;
    const catchingUp = reasons.get(queue[0]) === "sync";      // a re-sync the person asked for runs without auto-open
    if (catchingUp && !force && Date.now() < nextSyncAt) return null;
    if (!force && ((!settings.autoOpen && !catchingUp) || settings.paused || personActive() || pageState() !== "ok")) return null;
    const now = Date.now();
    openTimes = openTimes.filter((t) => now - t < BURST_WINDOW_MS);
    if (!force && !catchingUp && now < pausedUntil) return null;
    if (!force && !catchingUp && openTimes.length >= BURST_MAX) {
      pausedUntil = now + BURST_PAUSE_MS;
      send({ type: "open-result", result: { ok: false, title: "（全部）", reason: "guard", at: new Date().toISOString(),
        error: `10 分钟内已自动打开 ${openTimes.length} 次，太频繁，先停 15 分钟` } });
      return null;
    }
    busy = true;
    const title = queue.shift();
    const reason = reasons.get(title) === "sync" ? "sync" : force ? "manual" : (reasons.get(title) || "activity");
    reasons.delete(title);
    if (reason !== "sync") openTimes.push(now);       // catching up has its own pace (one chat at a time)
    else nextSyncAt = now + SYNC_GAP_MS[0] + Math.random() * (SYNC_GAP_MS[1] - SYNC_GAP_MS[0]);
    lastOpenedAt.set(title, now);
    let result = { ok: false, title, reason };
    try {
      const row = await findRowScrolling(title);
      if (!row) return (result = { ...result, error: "列表里找不到这个对话" });
      if (rowInfo(row).unread > 0 && !force) return (result = { ...result, error: "还没在手机上看过" });
      const known = new Set(sentMessages.keys());           // what we had before this opening
      const opened = await openChat(title);
      result = { ...result, ...opened };
      if (!opened.ok) return result;
      await sleep(jitter(1200));
      if (isGroupChat()) {                                // internal group: remember and move on
        groupTitles.add(title);
        const after = findRow(title);
        if (after) handledStamp.set(title, rowInfo(after).key);
        if (!settings.includeGroups) return (result = { ...result, note: "群聊，跳过" });
      }
      scan(true);
      const { deep = {} } = await chrome.storage.local.get("deep");
      const firstTime = !deep[title];
      await loadHistory(firstTime ? Math.max(0, settings.historyScreens | 0) : CATCH_UP_SCREENS, firstTime ? null : known);
      if (firstTime) {
        deep[title] = Date.now();
        await chrome.storage.local.set({ deep });
      }
      scan(true);
      flush();
      const after = findRow(title);
      if (after) handledStamp.set(title, rowInfo(after).key);
      await recordOpenings();
      return result;
    } catch (e) {
      return (result = { ...result, error: String(e && e.message || e) });
    } finally {
      listToTop();                                      // the list only draws what is on screen: keep the newest chats visible
      busy = false;
      send({ type: "open-result", result: { ...result, at: new Date().toISOString() } });
    }
  }

  // Masked page structure for troubleshooting: tags, roles and attribute names only —
  // every letter and digit is replaced, so no chat text, names or numbers leave the page.
  function diagnostics() {
    const mask = (v) => (v || "").replace(/[0-9]/g, "9").replace(/[A-Za-z\u00C0-\uFFFF]/g, "x").slice(0, 24);
    const skip = new Set(["class", "style", "src", "href", "alt", "dir"]);
    const describe = (el, depth, max, out) => {
      if (!el || depth > max || out.length > 70) return out;
      const attrs = Array.from(el.attributes).filter((a) => !skip.has(a.name))
        .map((a) => `${a.name}=${/^(title|aria-label)$/.test(a.name) ? mask(a.value) : a.value.slice(0, 40).replace(/[A-Za-z0-9]{12,}/g, "#")}`);
      out.push("  ".repeat(depth) + el.tagName.toLowerCase() + (attrs.length ? `[${attrs.join(" ")}]` : ""));
      Array.from(el.children).forEach((c) => describe(c, depth + 1, max, out));
      return out;
    };
    const side = document.querySelector("#pane-side");
    const rows = chatRows();
    const parents = [];
    for (let a = rows[0]; a && a !== side; a = a.parentElement) parents.push(a.tagName.toLowerCase() + (a.getAttribute("role") ? `[role=${a.getAttribute("role")}]` : ""));
    return JSON.stringify({
      ext: EXT_VERSION, page: pageState(), rows: rows.length,
      listitems: side ? side.querySelectorAll("[role='listitem']").length : 0,
      gridrows: side ? side.querySelectorAll("[role='row']").length : 0,
      headerTitle: !!(document.querySelector("#main header span[title]")), parents,
      firstRow: rows[0] ? describe(rows[0], 0, 9, []) : null,
      header: describe(document.querySelector("#main header"), 0, 5, []),
    }, null, 1);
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
    const layout = layoutProblem();
    if (structure.checked > 200) { structure.checked >>= 1; structure.unknown >>= 1; }
    send({
      type: "beat",
      state: {
        page, layout, logged_in: page === "ok" || page === "phone_offline" || page === "layout",
        chat_open: !!document.querySelector("#main"),
        auto_open: !!settings.autoOpen, waiting: queue.length, person_active: personActive(),
        visible: document.visibilityState === "visible", stale_reads: structure.stale || 0,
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
      // From the popup: try right away, even if a person is using the computer.
      scan(true);
      if (!queue.length) {
        const rows = chatRows().map(rowInfo);
        const open = squash(chatTitle());
        const pick = rows.find((r) => !r.unread && handledStamp.get(r.title) !== r.key && squash(r.title) !== open)
          || rows.find((r) => !r.unread && squash(r.title) !== open);
        if (pick) queue.unshift(pick.title);
      }
      if (!queue.length) {
        reply({ ok: false, message: "列表里没有可以打开的对话（有未读的要先在手机上看过）" });
        return false;
      }
      openNext(true).then((r) => reply(r || { ok: false, message: "正在处理另一个对话，稍后再试" }));
      return true;
    }
    if (message.type === "sweep") {
      // Answer at once (walking the list takes a while); the result goes to storage for the popup.
      reply({ ok: true, started: true });
      sweep(SWEEP_MANUAL, true)
        .then((r) => chrome.storage.local.set({ lastSweep: { ...r, at: new Date().toISOString() } }).then(() => openNext(true)))
        .catch((e) => chrome.storage.local.set({ lastSweep: { error: String(e && e.message || e), at: new Date().toISOString() } }));
      return false;
    }
    if (message.type === "forget") {
      sentMessages.clear();
      handledStamp.clear();
      rowState.forEach((v, title) => handledStamp.set(title, v.key));   // no wave of re-opens: 全部补录 does that
      saveHandled();
      lastOpenedAt.clear();
      reply({ ok: true });
      return false;
    }
    if (message.type === "diagnostics") {
      reply({ ok: true, text: diagnostics() });
      return false;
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
  // Look at the list every 30 s even when the page is quiet (a chat waiting out its cool-down,
  // a background tab that redraws less often…).
  setInterval(() => {
    try {
      if (!busy && !personActive()) listToTop();       // left scrolled down (by a person or a lookup)
      if (!settings.paused) scanList();
    } catch (e) { /* next round */ }
  }, 30 * 1000);
  setInterval(saveHandled, 30 * 1000);
  setInterval(async () => {
    if (!settings.autoOpen || settings.paused || personActive() || pageState() !== "ok" || queue.length) return;
    const { lastSweepAt = 0 } = await chrome.storage.local.get("lastSweepAt");
    if (Date.now() - lastSweepAt > SWEEP_EVERY_MS) sweep(SWEEP_AUTO, false);
  }, 15 * 60 * 1000);
  setInterval(beat, BEAT_EVERY_MS);
  setTimeout(beat, 5000);
  scheduleScan();
})();
