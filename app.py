import os
import logging
import sys

# 配置日志，确保所有日志输出到标准输出/标准错误（会被 nohup 捕获到 app.log）
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
    stream=sys.stdout
)

# Secrets and settings: the .env file next to this one (see .env.example). Must run before
# luxury_app is imported, because some modules read their settings at import time.
from envfile import load_env_file

load_env_file(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

from luxury_app import create_app  # noqa: E402

app = create_app()


if __name__ == "__main__":
    debug = os.getenv("FLASK_DEBUG", "").strip() in ("1", "true", "True", "yes", "on")
    app.run(debug=debug, host="0.0.0.0", port=int(os.getenv("PORT", "5001")))


