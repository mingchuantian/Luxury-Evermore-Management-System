# Bag Radar — the web program in a container. Built and started by deploy/deploy.sh (never by hand).
# Python version and every library are fixed here, independent of the server's own Python.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .
RUN useradd --create-home --uid 1000 bagradar && chown -R bagradar /app
USER bagradar

EXPOSE 5001
# One process on purpose: background jobs and two in-memory results (Shopify库存更新, URL重定向管理)
# live inside it (see ARCHITECTURE.md). Threads serve requests in parallel.
CMD ["gunicorn", "--workers", "1", "--threads", "8", "--bind", "0.0.0.0:5001", \
     "--timeout", "180", "--graceful-timeout", "30", "--access-logfile", "-", "app:app"]
