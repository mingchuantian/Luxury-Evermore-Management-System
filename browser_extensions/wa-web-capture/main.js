// LE WhatsApp 记录 — tiny helper that runs inside the WhatsApp Web page itself ("main world").
// WhatsApp Web opens a chat when a full press → release → click reaches the row's inner
// "cell-frame-container" (or something inside it) — checked on the real page, Dec 2026.
// The content script marks that element with data-le-target and asks this helper to press it,
// exactly as a test typed in the console. It only ever touches an element the content script marked.
(() => {
  "use strict";
  function press(el) {
    const b = el.getBoundingClientRect();
    const at = { bubbles: true, cancelable: true, composed: true, view: window,
                 clientX: b.left + Math.min(b.width / 2, 60), clientY: b.top + b.height / 2 };
    for (const type of ["pointerover", "mouseover", "pointerdown", "mousedown", "pointerup", "mouseup", "click"]) {
      const Ctor = type.startsWith("pointer") ? PointerEvent : MouseEvent;
      el.dispatchEvent(new Ctor(type, { ...at, button: 0, buttons: type.endsWith("down") ? 1 : 0,
                                        pointerType: "mouse", isPrimary: true }));
    }
  }
  window.addEventListener("message", (event) => {
    const data = event.data;
    if (event.source !== window || !data || data.__le !== "press" || typeof data.id !== "string") return;
    const el = document.querySelector(`[data-le-target="${CSS.escape(data.id)}"]`);
    if (el) press(el);
    window.postMessage({ __le: "pressed", id: data.id, ok: !!el }, "*");
  });
})();
