# Bag Radar — Luxury Evermore 管理系统

Luxury Evermore 的内部系统：库存、销售、商品图片、上新、客人预约、客服消息。

- 核心系统 `bagradar.com`：库存、销售、数据分析、账号和设置（20 分钟不操作自动登出）
- 工具台 `tools.bagradar.com`：拍照、传图、上新、盘点、预约、客服工作台（每台设备登录一次管几天）

接手先看：

1. `ARCHITECTURE.md` — 系统怎么搭的、数据库、部署
2. `AGENTS.md` — 改代码的规矩（数据库原则、安全、怎么加新功能）
3. `luxury_app/sites/registry.py` — 全部功能清单（或运行 `python -m luxury_app.sites` 看一遍）

本地运行：复制 `.env.example` 为 `.env` 并填好，`pip install -r requirements.txt`，`python app.py`。
测试：`python -m pytest -q tests`。
