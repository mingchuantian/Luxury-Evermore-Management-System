# 维护规矩（给接手的同事和 AI）

先读 `ARCHITECTURE.md`（系统是怎么搭的），再按下面的规矩改。

## 加一个新功能

1. 业务逻辑放在 `luxury_app/<功能>.py`（读写数据库、调外部服务），尽量不依赖 Flask 页面，方便测试和复用。
2. 网址放在 `luxury_app/routes/<功能>.py`，提供 `register(app, ...)`；文件开头写清楚有哪些网址、做什么。
3. 页面模板放在 `templates/`，继承 `layout.html`（不要自己写顶部菜单）。
4. 在 `luxury_app/sites/registry.py` 加一条 `Feature(...)`：放哪个站（`core` 核心 / `tools` 工具台）、
   哪些角色能用、菜单项、它拥有的网址前缀、代码在哪、一两句说明。再在同一文件里写一个小的接线函数（参考已有的 `_xxx`）。
5. 加测试，跑 `python -m pytest -q tests`。`tests/test_sites.py` 会在你漏登记网址时报错。

挪一个功能到另一个站、给某个角色开放某个功能：只改 `registry.py` 里那一条（`site` / `roles` / `links`）。

## 数据库（必须遵守）

- 可以改页面和操作逻辑，**不要改已有数据的结构和含义**，不要批量改写已有数据。
- 需要新集合要先想清楚以后的扩展（消息分析、AI 增强等），争取以后不用再改结构；在 `sites/deps.py` 里登记，
  在 `ARCHITECTURE.md` 的表里写一行。
- 任何版本都要能读懂旧版（v1）备份的数据。
- 能现算的结果（检查、对比、统计）尽量现算，不存数据库。
- 「Claude新增分析」只能**读**数据库。
- 不要删除 Shopify 上的文件或图片。
- 存在服务器上的文件放 `data/`（用 `luxury_app/local_files.py`），不要放进代码文件夹；`data/` 不进 git。

## 安全

- **仓库是公开的。** 密钥、令牌、AccessKey、ntfy 频道名都只放在服务器 `.env`，代码和文档里只写变量名（见 `.env.example`）。
- Staff 只能读 `items_view`（通过 `collection_scope.RoleScopedItems`），不要让 Staff 的页面直接读 `items`。
- Management 只能看到自己的货（`ownership`）。
- 所有 POST 都要带 CSRF 令牌（`security.py`）；不需要登录的网址必须自己验证签名或密钥。

## 写代码

- 程序在 Docker 里用 Python 3.12 运行；但退回旧运行方式时用的是服务器自带的 Python 3.10，
  所以不要用 3.11 以后才有的写法（比如 `except*`、`typing.Self`）。
- 界面文字：Admin / Staff 用中文，Management 的页面用英文。
- 换行符由 Git 自动处理（`.gitattributes`：`text=auto`），Windows 上是 CRLF、仓库里是 LF，不用手动改。
- 时间：数据库里存 UTC，页面显示用模板过滤器 `dt8`（UTC+8）。

## 上线

推到 GitHub → 服务器上运行 `bash deploy/deploy.sh`（详见 `deploy/README.md`）。不要直接改服务器上的 nginx 或手动装依赖：
要改运行方式就改仓库里的 `Dockerfile` / `compose.yaml` / `deploy/`。新的环境变量要写进 `.env.example`，并告诉老板在服务器 `.env` 里加上。

## 其它文档

- `INBOX_DESIGN.md`：客服消息（Instagram / WhatsApp）的设计、数据结构、环境变量。
- `browser_extensions/wa-web-capture/README.md`：WhatsApp 网页记录插件的安装和行为。
- `MEDIA_OSS_SETUP.md`、`SHOPIFY_SETUP.md`：外部服务的配置。
