"""AI reply drafts for the customer-message desk (客服工作台).

Flow: (optional) voice note → OpenAI transcription → the staff's instruction + the recent
conversation → a short reply draft the staff copies into WhatsApp / Instagram. Nothing is ever
sent to the customer from here.

``inbox_ai_runs`` — one document per AI call, kept for review and for improving the prompt::

    {_id, v: 1, kind: "reply_draft", conversation_id, channel, user, created_at,
     instruction: {source: "voice" | "text" | "none", text, transcript_model},
     prompt_version, model, context_message_ids: [...], previous_draft,
     output: {text} | null, error, latency_ms: {transcribe, draft}, usage,
     copied_at, copied_text, copied_edited}

The recording itself is not stored. Settings (server ``.env``): ``OPENAI_API_KEY`` (already used
elsewhere), ``INBOX_AI_MODEL`` (default gpt-5.4-mini), ``INBOX_AI_TRANSCRIBE_MODEL``
(default gpt-4o-mini-transcribe).
"""

import os
import re
import time
from datetime import timedelta
from typing import Any, Dict, List, Optional

import requests

from . import inbox

PROMPT_VERSION = "reply-2026-12-12b"
DEFAULT_MODEL = "gpt-5.4-mini"
DEFAULT_TRANSCRIBE_MODEL = "gpt-4o-mini-transcribe"
CONTEXT_MESSAGES = 30
MAX_AUDIO_BYTES = 20 * 1024 * 1024
SG = timedelta(hours=8)

# Words the speech model should expect (brands, models, leathers, hardware…).
TRANSCRIBE_HINT = (
    "Luxury Evermore 二手奢侈品回复指令。常见词：Hermès 爱马仕 Birkin Kelly Constance Picotin Lindy Evelyne "
    "Herbag Garden Party Mini Kelly 25 30 35, Togo Epsom Clemence Swift Box Chèvre 鳄鱼 Niloticus Porosus, "
    "金扣 银扣 GHW PHW RGHW, 刻印 stamp, 全套 full set, Chanel 香奈儿 Classic Flap CF 2.55 WOC Boy, "
    "Dior Lady Dior 五格 三格, Louis Vuitton LV, Goyard, 寄卖 consignment, 回收, 定金 deposit, 看货 viewing, 新币 SGD"
)

SYSTEM_PROMPT = """你在帮 Luxury Evermore 的店员起草一条要发给客人的消息。Luxury Evermore 是新加坡的二手奢侈品店，主营爱马仕、香奈儿等包袋的买卖与寄卖，客人通过 WhatsApp 和 Instagram 私信联系。

你写的是“店员本人亲手打的消息”，不是客服模板，也不是 AI 回答。

怎么写
- 先读懂对话：客人想要什么、担心什么、卡在哪一步。再看店员的指示（可能是一句随口的语音），那是这条消息要表达的意思，照着它写，不要加店员没说的承诺。
- 跟客人站在同一边：像一个懂行、靠谱、替客人着想的朋友。帮客人判断、替客人争取、把下一步说清楚。不卑不亢，不推销，不讨好。
- 专业：涉及款式、尺寸、皮质、五金、刻印、成色、全套配件时用准确说法（如 Kelly 25 Togo 金扣、B 刻、全套）。
- 干练：通常一到三句话，像在手机上回消息。能一句说清就一句。需要分开说的，可以写成两段短消息，中间空一行。
- 回复一律用英文（English only），不管客人用什么语言、也不管员工的口述指示是中文还是英文。语气跟随客人，称呼跟随对话里已有的叫法（如 dear）。

不要这样写（这些一看就是 AI）
- 不用“当然！”“好的呢～”“亲”“非常感谢您的耐心”“希望对您有帮助”“如有任何问题请随时联系”“Certainly”“Absolutely”“Great question”“I'd be happy to”“Hope this helps”“Feel free to reach out”这类套话。
- 不复述客人的问题，不总结对话，不过度道歉，不连用感叹号。
- 不用列表、标题、加粗、破折号排比。表情最多一个，而且只在客人自己用表情时才用。
- 不署名，不说自己是 AI，不提“根据对话记录”。

事实
- 价格、库存、成色、到货时间、真伪、保修、地址和营业安排，只能用对话里或店员指示里明确给出的信息。缺了又必须提到的，用方括号留空，例如 [price]、[time]，让店员自己填。不要编造。

只输出消息正文（英文），不要任何解释。"""


class AIError(Exception):
    pass


def runs_collection(colls: "inbox.Collections"):
    return colls.events.database["inbox_ai_runs"]


def _api_key() -> str:
    key = (os.getenv("OPENAI_API_KEY") or "").strip()
    if not key:
        raise AIError("服务器还没设置 OPENAI_API_KEY")
    return key


def model_name() -> str:
    return (os.getenv("INBOX_AI_MODEL") or DEFAULT_MODEL).strip()


def transcribe_model_name() -> str:
    return (os.getenv("INBOX_AI_TRANSCRIBE_MODEL") or DEFAULT_TRANSCRIBE_MODEL).strip()


def _error_text(response) -> str:
    try:
        error = (response.json() or {}).get("error") or {}
        detail = error.get("message") or error.get("code") or ""
    except ValueError:
        detail = (response.text or "")[:300]
    detail = re.sub(r"\s+", " ", detail)[:300]
    return f"OpenAI 返回 {response.status_code}" + (f"：{detail}" if detail else "")


def transcribe(audio: bytes, filename: str, mime: str, session=None) -> str:
    """Voice note → text."""
    if not audio:
        raise AIError("没有录到声音")
    if len(audio) > MAX_AUDIO_BYTES:
        raise AIError("录音太长了")
    http = session or requests
    response = http.post(
        "https://api.openai.com/v1/audio/transcriptions",
        headers={"Authorization": f"Bearer {_api_key()}"},
        data={"model": transcribe_model_name(), "prompt": TRANSCRIBE_HINT, "response_format": "json"},
        files={"file": (filename or "voice.webm", audio, mime or "application/octet-stream")},
        timeout=(10, 60),
    )
    if response.status_code >= 400:
        raise AIError(_error_text(response))
    text = ((response.json() or {}).get("text") or "").strip()
    if not text:
        raise AIError("没听清，再说一次")
    return text


def _type_label(doc: Dict[str, Any]) -> str:
    labels = {"image": "图片", "video": "视频", "audio": "语音", "voice": "语音", "file": "文件", "sticker": "贴图",
              "location": "位置", "contact": "名片", "share": "分享的帖子", "story_reply": "回复了快拍",
              "story_mention": "在快拍提到我们"}
    kinds = [labels.get((a or {}).get("type"), "附件") for a in doc.get("attachments") or [] if isinstance(a, dict)]
    if not kinds and doc.get("type") not in (None, "text"):
        kinds = [labels.get(doc.get("type"), "消息")]
    return "、".join(kinds)


def conversation_context(colls: "inbox.Collections", conversation_id: str) -> Dict[str, Any]:
    conv = colls.conversations.find_one({"_id": conversation_id})
    if not conv:
        raise AIError("没有这个对话")
    docs = list(colls.messages.find({"conversation_id": conversation_id})
                .sort([("sent_at", -1), ("capture_seq", -1)]).limit(CONTEXT_MESSAGES))
    docs.reverse()
    lines: List[str] = []
    for doc in docs:
        who = "我们" if doc.get("direction") == inbox.DIRECTION_OUT else "客人"
        at = doc.get("sent_at")
        stamp = (at + SG).strftime("%m-%d %H:%M") if at else "?"
        parts = []
        media = _type_label(doc)
        if media:
            parts.append(f"[{media}]")
        if doc.get("deleted"):
            parts.append("[已删除]")
        if doc.get("text"):
            parts.append(doc["text"])
        lines.append(f"{stamp} {who}：{' '.join(parts) or '[消息]'}")
    name = inbox.display_name(inbox.normalize_conversation(conv))
    channel = {"whatsapp": "WhatsApp", "instagram": "Instagram"}.get(conv.get("channel"), conv.get("channel") or "")
    return {"conversation": conv, "channel": channel, "name": name, "lines": lines,
            "message_ids": [d["_id"] for d in docs]}


def build_input(ctx: Dict[str, Any], instruction: str, previous_draft: str = "") -> str:
    parts = [f"渠道：{ctx['channel']}", f"客人：{ctx['name']}", "",
             "最近的对话（新加坡时间，从旧到新）：", *(ctx["lines"] or ["（还没有消息）"]), ""]
    if previous_draft:
        parts += ["上一版草稿：", previous_draft, "", "店员对上一版的修改要求："]
    else:
        parts += ["店员的指示："]
    parts.append(instruction.strip() or "（没有特别指示：根据对话，写出现在最合适的一条回复）")
    return "\n".join(parts)


def _extract_text(payload: Dict[str, Any]) -> str:
    if isinstance(payload.get("output_text"), str) and payload["output_text"].strip():
        return payload["output_text"].strip()
    chunks = []
    for item in payload.get("output") or []:
        for content in (item or {}).get("content") or []:
            if isinstance(content, dict) and content.get("type") in ("output_text", "text") and content.get("text"):
                chunks.append(content["text"])
    return "\n".join(chunks).strip()


def generate(input_text: str, session=None) -> Dict[str, Any]:
    http = session or requests
    body = {"model": model_name(), "instructions": SYSTEM_PROMPT, "input": input_text,
            "max_output_tokens": 2000, "store": False, "reasoning": {"effort": "low"}}
    response = http.post("https://api.openai.com/v1/responses",
                         headers={"Authorization": f"Bearer {_api_key()}", "Content-Type": "application/json"},
                         json=body, timeout=(10, 60))
    if response.status_code == 400 and "reasoning" in (response.text or ""):
        body.pop("reasoning")          # a model without reasoning settings
        response = http.post("https://api.openai.com/v1/responses",
                             headers={"Authorization": f"Bearer {_api_key()}", "Content-Type": "application/json"},
                             json=body, timeout=(10, 60))
    if response.status_code >= 400:
        raise AIError(_error_text(response))
    payload = response.json() or {}
    text = _extract_text(payload)
    if not text:
        raise AIError("AI 没有给出内容，再试一次")
    return {"text": tidy(text), "usage": payload.get("usage")}


def tidy(text: str) -> str:
    """Remove wrappers models sometimes add (quotes, a leading label)."""
    text = text.strip()
    text = re.sub(r"^(回复|草稿|Reply|Draft)\s*[:：]\s*", "", text, flags=re.IGNORECASE)
    if len(text) > 2 and text[0] in "\"“「" and text[-1] in "\"”」":
        text = text[1:-1].strip()
    return re.sub(r"\n{3,}", "\n\n", text)


def draft_reply(colls: "inbox.Collections", conversation_id: str, user: Dict[str, Any], *,
                instruction: str = "", audio: Optional[bytes] = None, audio_name: str = "", audio_mime: str = "",
                previous_draft: str = "", session=None) -> Dict[str, Any]:
    """Transcribe (if a voice note came), draft, and record the run. Returns the run for the page."""
    started = time.monotonic()
    ctx = conversation_context(colls, conversation_id)
    source = "text" if instruction.strip() else "none"
    transcript_ms = None
    if audio:
        instruction = transcribe(audio, audio_name, audio_mime, session=session)
        transcript_ms = int((time.monotonic() - started) * 1000)
        source = "voice"
    previous_draft = (previous_draft or "").strip()[:4000]
    run: Dict[str, Any] = {
        "v": 1, "kind": "reply_draft", "conversation_id": conversation_id,
        "channel": ctx["conversation"].get("channel"),
        "user": {"id": str(user.get("_id")), "username": user.get("username")},
        "created_at": inbox.utc_now(),
        "instruction": {"source": source, "text": instruction.strip()[:4000],
                        "transcript_model": transcribe_model_name() if audio else None},
        "prompt_version": PROMPT_VERSION, "model": model_name(),
        "context_message_ids": ctx["message_ids"], "previous_draft": previous_draft or None,
        "output": None, "error": None, "usage": None,
        "copied_at": None, "copied_text": None, "copied_edited": None,
    }
    draft_started = time.monotonic()
    try:
        result = generate(build_input(ctx, instruction, previous_draft), session=session)
        run["output"] = {"text": result["text"]}
        run["usage"] = result.get("usage")
    except AIError as exc:
        run["error"] = str(exc)
    run["latency_ms"] = {"transcribe": transcript_ms, "draft": int((time.monotonic() - draft_started) * 1000)}
    run_id = runs_collection(colls).insert_one(run).inserted_id
    if run["error"]:
        raise AIError(run["error"])
    return {"id": str(run_id), "draft": run["output"]["text"], "instruction": run["instruction"]["text"],
            "source": source, "model": run["model"], "latency_ms": run["latency_ms"]}


def mark_copied(colls: "inbox.Collections", run_id: str, text: str) -> bool:
    from bson import ObjectId

    try:
        oid = ObjectId(run_id)
    except Exception:  # noqa: BLE001
        return False
    run = runs_collection(colls).find_one({"_id": oid}, {"output": 1})
    if not run:
        return False
    text = (text or "")[:8000]
    edited = text.strip() != ((run.get("output") or {}).get("text") or "").strip()
    runs_collection(colls).update_one({"_id": oid}, {"$set": {"copied_at": inbox.utc_now(), "copied_text": text,
                                                              "copied_edited": edited}})
    return True
