# 部署（阿里云服务器）

服务器怎么运行这个系统，全部写在仓库里，不在服务器上手改：

| 文件 | 作用 |
|---|---|
| `Dockerfile` | 程序的运行环境（Python 3.12 + requirements.txt），和服务器自己的 Python 无关 |
| `compose.yaml` | 怎么运行：一个容器，只对本机 127.0.0.1:5001 开放，崩溃或重启后自动拉起，日志自动轮换 |
| `deploy/nginx/bagradar.conf` | 域名转发：bagradar.com / www / tools.bagradar.com → 程序；http 一律跳 https；bagrader.com 跳到 bagradar.com |
| `deploy/setup-server.sh` | 一次性准备服务器（可以重复运行，做过的步骤会跳过） |
| `deploy/deploy.sh` | **每次更新**：拉代码 → 构建 → 重启 → 检查网站 |

密钥都在服务器上的 `.env`（项目文件夹里，不进仓库），由 `app.py` 原样读取（`envfile.py`）。数据库在 MongoDB Atlas，不在服务器上。

## 每次更新

```
cd /home/ecs-assist-user/Luxury-Evermore-Management-System
bash deploy/deploy.sh
```

最后一行显示“网站正常 ✓”就完成了。没成功会打出最近的日志和退回办法。

**用平时 `git pull` 的那个账号运行**（仓库属于哪个用户就用哪个，否则 git 会拒绝）。

## 第一次（只做一次）

1. 域名后台加一条 A 记录：`tools` → 和 `bagradar.com` 相同的 IP。
2. 服务器上把代码更新到最新：`git pull`。
3. 运行 `bash deploy/setup-server.sh`。它会依次：
   - 加 2 GB swap（服务器内存 1.6 GB、没有 swap）
   - 安装 Docker
   - 把 tools.bagradar.com 加进 bagradar.com 的 HTTPS 证书（DNS 还没生效会跳过，过几分钟再运行一次就行）
   - 换上新的 nginx 配置（旧配置备份在 `/etc/nginx/le-backup-日期/`；新配置没通过检查会自动恢复）
   - 问你是否停掉旧的 `start_debug.py` 改用 Docker（先构建好再切换，网站只停几十秒）
4. `.env` 里加一行 `TOOLS_URL=https://tools.bagradar.com`，再运行一次 `bash deploy/deploy.sh --no-pull`。
5. 阿里云 OSS 的跨域设置（CORS）里，来源加上 `https://tools.bagradar.com`，否则工具台的扫码拍照、批量上身图上传会失败。

不加第 4 步，系统就照旧是一个站（所有功能都在 bagradar.com），其它都已经是新方式。

## 换一台服务器

1. 新服务器（Ubuntu 22.04 或更新）上 `git clone https://github.com/mingchuantian/Luxury-Evermore-Management-System.git`
2. 把你保存的 `.env` 放进项目文件夹；旧服务器上的 `data/` 文件夹（预约照片等）也整个拷过来，放在同一位置
3. MongoDB Atlas → Network Access 里加上新服务器的 IP（不加的话程序连不上数据库）
4. 域名后台把 `@` 和 `tools` 两条 A 记录改成新服务器的 IP，等几分钟生效
5. `bash deploy/setup-server.sh`（会自动装 Docker、nginx、证书，并启动程序）
6. 旧服务器：`sudo docker compose down` 停掉

WhatsApp 插件、Meta 推送、Shopify、OSS 都是按域名或密钥连接的，不用改。

## 常用

| 想做什么 | 命令 |
|---|---|
| 看程序状态 | `sudo docker compose ps` |
| 看日志（实时） | `sudo docker compose logs -f --tail 100 web` |
| 重启程序 | `sudo docker compose restart web` |
| 退回上一版代码 | `git log --oneline -5`，`git checkout <版本号>`，`bash deploy/deploy.sh --no-pull`（回到最新：`git checkout -` 再 `bash deploy/deploy.sh`） |
| 退回旧的运行方式（不用 Docker） | `sudo docker compose down`，然后在项目文件夹 `nohup python3 start_debug.py > app.log 2>&1 &` |

## 给帮忙操作的 AI / 同事

只用上面的脚本和命令，不要直接改 `/etc/nginx` 或在服务器上手动装依赖。需要改配置就改仓库里的文件，推上去，再运行脚本。
