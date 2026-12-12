# Bag Radar 架构说明

Luxury Evermore 的内部管理系统（Bag Radar）。库存、销售、商品图片、上新、客人预约、客服消息都在这里。
第一次接手请先读这份，再读 `AGENTS.md`（改代码的规矩）。

## 一句话

**一个程序、一个数据库、两个网站。** 核心系统和工具台在代码上是两个独立的 Flask 应用，装在同一个进程里，
按访问的域名分流；它们共用同一套业务代码和同一个 MongoDB。

| | 核心系统 | 工具台 |
|---|---|---|
| 网址 | `bagradar.com` | `tools.bagradar.com` |
| 用途 | 库存、销售、钱、数据分析、账号、各种设置 | 日常商品操作：拍照、传图、上新、盘点、预约、客服工作台 |
| 登录 | 用户名密码，20 分钟不操作自动登出 | 每台设备登录一次，`TOOLS_LOGIN_DAYS` 天（默认 3）有效，到期重新登录；可在「登录设备」里踢掉 |
| 代码 | `luxury_app/sites/core.py` | `luxury_app/sites/tools.py` |

**每个功能放在哪个站、谁能用、菜单里叫什么，只在一个地方写：`luxury_app/sites/registry.py`（功能清单）。**
想快速看一遍全部功能：`python -m luxury_app.sites`。

没有设置 `TOOLS_URL` 时是“单站模式”：所有功能都在 `bagradar.com`，和拆站以前完全一样（菜单顺序也一样）。

## 目录

```
app.py                      启动入口（读 .env，建程序；Docker 里由 gunicorn 运行，端口 5001）
envfile.py                  原样读取 .env（值里的 $ # 都保留）
Dockerfile / compose.yaml   程序怎么在服务器上运行
deploy/                     部署脚本和 nginx 配置（deploy/README.md 是操作手册）
db.py                       连接 MongoDB（MONGO_URI / MONGO_DB）
data/                       存在服务器硬盘上的文件（预约照片……），不进 git；见下面“文件存在哪”
models.py                   now() 等小工具
luxury_app/
  app_factory.py            create_app()：建核心站；设了 TOOLS_URL 再建工具台并按域名分流
  sites/                    ★ 系统骨架
    registry.py             ★ 功能清单（先看这个）
    deps.py                 所有数据库集合（Deps）+ 后台任务的启动
    common.py               站点设置、按域名分流、两站互相跳转、顶部菜单
    core.py / tools.py      两个站各自的创建、登录方式
  device_login.py           工具台“每台设备一个登录”（device_sessions 集合）
  auth.py                   核心站登录检查（20 分钟）、角色常量、require_roles
  security.py               CSRF
  local_files.py            存在服务器 data/ 文件夹里的文件（保存、删除、缩略图）
  collection_scope.py       Staff 自动改读 items_view（没有成本/寄卖人等字段）
  routes/                   每个功能的网址（一个功能一个文件，register(app, ...) 把网址挂上去）
  *.py                      各功能的业务逻辑（Shopify、OSS、预约、客服消息、分析……），不依赖 Flask 页面
templates/                  页面模板；所有页面继承 layout.html（顶部菜单由功能清单生成）
browser_extensions/         WhatsApp 网页记录插件（装在店里 24 小时开着的电脑上）
receipt_template/ consignment_receipt_template/ purchase_agreement_template/   收据、寄卖协议、收货协议模板
tests/                      测试（python -m pytest -q tests）
INBOX_DESIGN.md             客服消息（Instagram / WhatsApp）的设计和数据结构
MEDIA_OSS_SETUP.md          商品图片视频存阿里云 OSS 的配置
SHOPIFY_SETUP.md            Shopify 应用和权限的配置
```

## 一个请求是怎么走的

1. 浏览器访问 `bagradar.com` 或 `tools.bagradar.com` → 服务器上的 nginx（HTTPS）→ 本程序（端口 5001）。
   nginx 必须带上访问的域名：`proxy_set_header Host $host;`
2. `sites/common.HostDispatcher` 看域名：`tools.*` 交给工具台，其余交给核心站。
3. 如果访问的网址属于**另一个**站（比如在核心站打开 `/qr-check`），直接 308 跳过去（旧书签、旧链接都能用）。
4. 登录检查：核心站 `auth.require_login`（20 分钟）；工具台 `sites/tools.py` 的 `_tools_login_guard`
   （查 `device_sessions`，每次都重新从 `users` 读角色，再按功能清单里的 `roles` 放行）。
5. 进入对应功能的路由（`luxury_app/routes/xxx.py`）。路由自己也有 `require_roles` 检查，作为第二道门。

不需要登录的网址（各自验证签名或密钥）：Meta 推送 `/meta/webhook`、WhatsApp 插件上传 `/inbox/capture/*`（核心站），
客人预约分享页 `/schedule/<密钥>`（工具台）。

## 角色

| 角色 | 谁 | 能用什么 |
|---|---|---|
| Admin | 老板 | 全部 |
| Staff | 员工 | 仪表盘、库存（只看 `items_view`，没有成本、寄卖人等敏感字段）、新增收货/寄卖；工具台的 QR查链接、扫码拍照、批量上身图、批量图传Shopify、Instagram 上新、Telegram 图 |
| Management | 合作方 | 自己的一套英文界面（只看自己的货）；工具台的 QR查链接、扫码拍照、批量上身图、批量图传Shopify、Instagram 上新 |

具体以 `registry.py` 为准。以后要给某个角色开放某个功能，改那个功能的 `roles` 就行。

## 数据库（MongoDB）

| 集合 | 内容 |
|---|---|
| `items` | 库存，唯一的“真相” |
| `items_view` | `items` 去掉敏感字段的副本，每天重建一次，给 Staff 用 |
| `users` | 账号、密码哈希、角色 |
| `audit_logs` | 操作历史 |
| `notes` | 随记 |
| `management_commission_payments` | 给 Management 的佣金付款 |
| `inventory_check_sessions` | 盘查库存的记录 |
| `appointments` | 客人预约（`photos: [{key, at, by}]`，key 是 `data/` 里的路径） |
| `background_jobs` / `items_view_maintenance_logs` | 后台任务的锁和日志 |
| `device_sessions` | 工具台的登录（一台设备一条，可撤销） |
| `inbox_*` | 客服消息：原始事件、消息、对话、设备状态、AI 草稿记录等，见 `INBOX_DESIGN.md` |

**数据库的原则（老板定的，必须遵守）**

- 可以改页面和操作逻辑，**不要改已有数据的结构和含义**。
- 需要新集合时要设计周全，考虑以后的扩展（消息分析、AI 增强等），争取以后加功能不用再改结构。
- 任何版本都要能读懂 v1 时备份的数据（向后兼容）。
- 能现算的结果（检查、对比、统计）尽量现算，不存进数据库，避免数据库又大又乱。

## 文件存在哪

| 文件 | 存在 | 说明 |
|---|---|---|
| 客人预约的照片 | 服务器的 `data/appointments/<预约 id>/` | 浏览器传给我们自己的服务器（`local_files.py`）；凭预约的秘密链接才能看 |
| 商品图片视频（扫码拍照、批量上身图） | 阿里云 OSS | 浏览器直接传到 OSS，见 `MEDIA_OSS_SETUP.md` |
| 批量换首图背景的下载 | 不存 | 从 Shopify 原图现取、打包，直接下载 |

`data/` 在 Docker 里挂载到 `/app/data`（`compose.yaml`），重建、重启都不会丢。
**换服务器或备份时，`data/` 要和 `.env` 一起拷走。** `data/.cache/` 里是看图用的小图，删了会自动重新生成。

## 后台任务（在同一个进程里跑）

由 `sites/deps.start_background_jobs` 启动，任何一个启动失败都不影响网站：

| 任务 | 频率 | 说明 |
|---|---|---|
| Shopify 维护（items / items_view） | 按 `SHOPIFY_SYNC_INTERVAL_HOURS` | 同步上架状态等 |
| Shopify 库存检查 | 每 2 小时 | 结果放在内存里给「Shopify库存更新」页面用 |
| URL 重定向检查 | 每小时 | 只改 Shopify 的重定向，结果放在内存里 |
| 预约提醒 | 每分钟 | ntfy 推送 |
| items_view 重建 | 每天 | |
| WhatsApp 插件掉线监控 | 持续 | 电脑掉线、要扫码时推送到 ntfy |

有两个任务的结果放在内存里，所以它们必须和页面在同一个进程。以后如果要把两个站拆成两个进程，
要先把这两份结果换个地方存（比如一个专门的集合），再拆。

## 外部服务

Shopify（商品、库存、文件、重定向）、阿里云 OSS（图片视频）、Meta（Instagram 私信）、OpenAI（客服 AI 草稿和语音转文字）、
ntfy（手机推送）、汇率 API。所有密钥只放在服务器的 `.env`，变量说明见 `.env.example`。**仓库是公开的。**

## 部署

服务器：阿里云轻量应用服务器（Ubuntu，2 核，1.6 GB 内存）；数据库在 MongoDB Atlas。
程序在 Docker 里运行（`Dockerfile` + `compose.yaml`，Python 3.12，gunicorn 单进程多线程），只对本机 5001 端口开放；
nginx 负责 HTTPS 和域名转发（配置在 `deploy/nginx/bagradar.conf`）。

- 每次更新：在服务器项目文件夹运行 `bash deploy/deploy.sh`（拉代码 → 构建 → 重启 → 检查）。
- 第一次准备服务器、打开工具台、退回旧版本：见 `deploy/README.md`。
- 设置 `.env` 里的 `TOOLS_URL=https://tools.bagradar.com` 才会分成两个站；删掉就回到单站模式。
- 每个网址都要加进阿里云 OSS 的跨域设置（CORS）来源：工具台的扫码拍照、批量上身图是浏览器直接传到 OSS 的，
  少了某个域名，在那个域名下上传就会失败（见 `MEDIA_OSS_SETUP.md`）。预约照片存在服务器上，不受影响。
- 服务器上的配置都在仓库里，不在服务器上手改；要改就改仓库里的文件再运行脚本。

## 测试

`python -m pytest -q tests`。`tests/test_sites.py` 会检查：每个网址都在功能清单里有且只有一个归属、
菜单链接和模板里的 `url_for` 在两个站上都能用、各角色在工具台的权限和拆站前一致。
