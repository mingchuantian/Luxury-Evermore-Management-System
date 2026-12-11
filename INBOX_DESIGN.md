# 客服消息（Inbox）数据设计 · v1

本文件说明客人私信（现在是 Instagram，之后是 WhatsApp 等）在 MongoDB 里怎么存，
以及为什么这样存。代码：`luxury_app/inbox.py`（存储与解析）、`luxury_app/routes/inbox.py`（接收地址与管理页）。

## 设计宗旨

1. **v1 的数据永远可读。** 以后升级到 v2、v3……，v1 的备份恢复进来照样能用，不需要迁移。
2. **扩展只加不改。** 新功能（求购追踪、AI 草稿、分析）只增加字段或新集合，
   已有字段永远不改名、不删、不换类型。
3. **原始数据先存档。** 任何平台发来的内容先原样存下来，再解析。解析器以后可以升级，
   用存档重新算一遍即可，历史不会因为当初没解析到某个字段而丢失。

## 三个集合

### `inbox_events` — 原始事件（只追加，不修改内容）

每收到一次 webhook、每导入一页历史，就存一条。

| 字段 | 说明 |
|---|---|
| `v` | 写入时的数据版本（现在是 1） |
| `provider` | 谁送来的：`meta`、以后 `360dialog` 等 |
| `channel` | `instagram` / `whatsapp` / `messenger` / `unknown` |
| `kind` | `webhook` / `backfill`（历史导入）/ 以后 `history_sync` 等 |
| `received_at` | 我们收到的时间（UTC） |
| `signature_ok` | 签名是否校验通过（webhook） |
| `headers` | 少量请求头（不含签名） |
| `raw_size` | 原始字节数 |
| `body` | **平台发来的完整内容，原样** |
| `account_id` | （历史导入）我们的账号 ID |
| `parse` | `{status: pending/ok/error/ignored, parser_version, at, messages, unhandled[], error}` |

`parse` 是唯一会被改写的部分：解析器升级（`PARSER_VERSION` 变大）或之前失败时，
`reprocess_events` 会重新解析，并且只更新 `parse`。

### `inbox_messages` — 一条消息一条记录

`_id` 是确定性的：`<渠道前缀>:<我们的账号ID>:<平台消息ID>`，例如 `ig:17841…:aWdf…`。
所以 webhook 重发、历史导入、备份恢复都只会合并，不会重复。

| 字段 | 说明 |
|---|---|
| `v` | 第一次写入时的数据版本 |
| `channel`, `account_id` | 渠道、我们的账号 |
| `conversation_id` | 所属对话的 `_id` |
| `external_id` | 平台的消息 ID |
| `direction` | `in`（客人发来）/ `out`（我们发出） |
| `origin` | `customer` / `business_app`（在 IG、WhatsApp App 里打的）/ `system`（本系统发的）/ `unknown` |
| `source` | 第一次从哪里得知：`webhook` / `backfill` / `api` / `history_sync` |
| `sender_id`, `recipient_id` | 平台上的发送方、接收方 ID |
| `type` | `text` `image` `video` `audio` `file` `sticker` `share` `story_reply` `story_mention` `reel` `post` `postback` `unsupported` `other` … |
| `text` | 文字（可能为空） |
| `attachments[]` | `{type, provider_type, url, mime?, name?, size?, sticker_id?, title?, storage?}`；`storage = {key, bytes, mime, at}` 表示已备份到 OSS（Meta 的链接会过期） |
| `reply_to` | `{message_id, story}` |
| `referral`, `quick_reply`, `postback` | 平台提供时才有 |
| `reactions[]` | `{by: customer/business, reaction, emoji, at}` |
| `edits[]` | `{text, num_edit, at}`（`text` 是最新版本） |
| `status.read_at` | 客人已读我们这条消息的时间 |
| `deleted`, `deleted_at` | 客人撤回；内容保留作记录 |
| `sent_at` | 平台给的发送时间 |
| `received_at` | 我们第一次见到的时间 |
| `updated_at` | 最后一次被更新的时间 |
| `event_ids[]` | 来源事件（可追溯） |
| `raw` | 这条消息在平台里的原始对象 |
| `ann` | **派生数据专用**（见下） |

### `inbox_conversations` — 一个客人在一个渠道、一个账号下的对话

`_id` = `<渠道前缀>:<我们的账号ID>:<客人ID>`。

| 字段 | 说明 |
|---|---|
| `v`, `channel`, `account_id` | |
| `customer` | `{id, username, name, profile_pic, follower_count, is_user_follow_business, is_business_follow_user, is_verified_user, profile_raw, profile_fetched_at}` |
| `created_at`, `updated_at` | |
| `first_message_at`, `last_message_at` | |
| `last_inbound_at` | 客人最后一次发消息的时间（用来算 24 小时 / 7 天回复窗口） |
| `last_outbound_at` | 我们最后一次发消息的时间 |
| `last_message` | `{id, direction, type, text（前 200 字）, at}` |
| `counts` | `{in, out}` 消息数 |
| `customer_read_at` | 客人最后一次已读的时间 |
| `last_referral` | 最近一次从广告或链接进来的来源 |
| `ann` | 派生数据专用 |

## 扩展规则（以后每个版本都必须遵守）

- **派生数据放在 `ann.<名字>`。** 格式统一为
  `{v: 1, value: …, by: "模型或规则名", at: 时间}`，例如
  `ann.intent`、`ann.wants`（求购）、`ann.summary`、`ann.sentiment`、`ann.embedding_ref`。
  它们永远不覆盖平台原始字段。需要重算就覆盖同名的 `ann.*`，或者换一个新名字。
- **工作流字段以后直接加在对话上，名字现在先定好：**
  `tags[]`、`state`（open/waiting/closed）、`assigned_to`、`contact_id`（同一个客人跨 IG 和 WhatsApp 的统一档案）。
  不需要预先建空字段：读的时候缺少就当没有。
- **大块的新数据放新集合，不塞进旧文档。** 例如：
  `inbox_contacts`（跨渠道客人档案）、`inbox_wants`（求购记录，指回 `conversation_id` 和 `message_id`）、
  `inbox_ai_runs`（每次 AI 调用的输入输出，用于评估）、`inbox_drafts`（AI 草稿和人工修改记录）。
- **读取一律经过** `normalize_message` / `normalize_conversation`：它们给缺少的字段补默认值，
  这就是"任何版本都能读 v1"的保证。字段改了含义，就用新字段名，旧字段保持原意。
- **WhatsApp 接入时：** 同样的三个集合；`channel = whatsapp`，`account_id` = **我们的手机号码**（国家码开头、不带 +，
  如 `6580000000`），客人 ID = 客人的 WhatsApp 号码（wa_id，同样格式）。这样网页插件记录的数据和以后官方 API
  的数据落在同一个对话里；官方 API 的 phone_number_id 另存为字段，不当作 ID。历史同步的每一批作为
  `kind = history_sync` 的事件存档；在 WhatsApp Business App 里发出的消息（`smb_message_echoes`）标记为
  `origin = business_app`。

## WhatsApp 网页插件（`provider = wa_web_ext`）

过渡方案：电脑上的 Chrome 插件“LE WhatsApp 记录”（`browser_extensions/wa-web-capture/`）只读取 WhatsApp
网页版已经显示的内容，批量 POST 到 `/inbox/capture/wa-web`。代码：`luxury_app/inbox_wa_web.py`。

- 每批原样存进 `inbox_events`：`kind = wa_web_capture`（有内容）或 `wa_web_heartbeat`（每 5 分钟报平安，
  `body.state.logged_in` 表示网页是否登录），另加 `device`（哪台电脑）。
- 批内 `items[]`：`kind = message`（有 `data_id`，解析成消息）或 `chat_preview`（左侧列表的预览，只留在原始事件里）。
- 消息 `_id` = `wa:<我们的号码>:<data_id>`；`source = web_capture`；自己发的 `origin = business_app`，客人的 `origin = customer`。
  `data_id` 旧版网页是 `true|false_<对话 jid>_<消息 ID>[_<群成员>]`；**2026 年 12 月起只剩消息 ID**，
  网页上也找不到号码。这时方向由插件按气泡“尾巴”判断（`tail-in` 客人 / `tail-out` 我们，没尾巴的跟上一条同一个人），
  对话按对话名归档：名字本身是号码时用号码，否则 `name:<手机里保存的联系人名>`
  （改了联系人名会变成新对话；以后接官方 API 拿到号码时再合并）。
- 时间：从 `data-pre-plain-text`（`[10:21 pm, 11/12/2026] 名字: `）解析，只到分钟，日月顺序按电脑语言自动判断；
  没有文字的照片用气泡上的时钟推算，第一次记录后不再改动。`wa_web.date_from_text` 标明是哪一种。
- 插件版本记录在每批的 `ext_version`；网页结构变了只需要升级插件和解析器，旧事件可以 `reprocess_events` 重新解析。
- 令牌：`.env` 的 `INBOX_CAPTURE_TOKENS=电脑名:令牌,…`，每台电脑一个；接口不需要登录，但没有正确令牌一律 401。
- 插件 0.3 起可以“自动打开有新消息的对话”（左侧列表出现未读或预览变化时点开、往上翻几屏、再标回未读），
  有人在用电脑时暂停。批次里的 `chat_preview` 带 `position`（在列表里的位置）。

### `inbox_devices` — 每台记录电脑的现状（一台一条）

| 字段 | 说明 |
|---|---|
| `_id` | 电脑名（`INBOX_CAPTURE_TOKENS` 里的名字） |
| `v` | 1 |
| `last_seen_at` / `last_capture_at` | 最近一次联络 / 最近一次带消息的上传 |
| `state` / `state_since` | 网页状态：`ok`、`qr`（要扫码）、`other_window`、`phone_offline`、`loading`、`no_tab`、`unknown`，及开始时间 |
| `info` | 最近一次心跳的详情（自动打开开关、24 小时内自动打开 / 自动刷新次数等），原样保存 |
| `ext_version`, `account` | 插件版本，我们的号码 |
| `alert` | 正在提醒的问题 `{key, since, sent_at}`，没有问题时为 null |

只存“现在怎么样”，历史心跳仍在 `inbox_events`（`kind = wa_web_heartbeat`）。服务器每 2 分钟检查：
15 分钟没联络（`offline`）或网页问题持续 3 分钟以上就推送 ntfy（`INBOX_NTFY_URL`，没有就用 `APPOINTMENT_NTFY_URL`），
没解决每 2 小时再提醒一次，恢复时通知一次。多个进程同时检查时用原子更新抢占，只会发一次。

## 备份与恢复

- 三个集合可以分开备份。最重要的是 `inbox_events`：只要它在，另外两个都能重建
  （清空 messages 和 conversations，然后对全部事件运行一次 `reprocess_events(only_unparsed=False)`）。
- 恢复旧备份时直接导入即可：确定性的 `_id` 让新旧数据合并，不会产生重复。

## 安全

- 接收地址 `/meta/webhook` 不需要登录，但每个请求都用 App Secret 校验签名（HMAC-SHA256）。
  签名不对直接拒绝，也不存档。
- 所有密钥只放在服务器 `.env` 里，代码和数据库里都没有。
- 管理页 `/inbox/setup` 仅限 Admin。
- 插件接口 `/inbox/capture/*` 不需要登录，每个请求必须带 `Authorization: Bearer <这台电脑的令牌>`。
