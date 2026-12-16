#!/bin/bash
# ============================================================
# 容器入口：首次启动自动拉取数据，之后常驻服务
# ============================================================
set -e
cd /app

# ---- 0. 凭证：由 docker-compose.yml 注入 KINGSOFT_DOCS_TOKEN 环境变量 ----
#    （kdocs-cli 官方支持该环境变量，优先级高于密钥链；容器里无密钥链服务，
#     走环境变量最稳，无需任何 auth 子命令）
if [ -z "$KINGSOFT_DOCS_TOKEN" ]; then
  echo "⚠ 未设置 KINGSOFT_DOCS_TOKEN：请在 compose 同目录 .env 里配置 KDOCS_TOKEN=..."
fi

# ---- 1. 首次启动：数据为空 → 自动全量拉取一次 ----
if [ ! -f data/records.json ]; then
  echo "== 首次启动：自动拉取数据（资源归档 + 最近更新）=="
  echo "   这一步需要网络 + 有效凭证，约 1~2 分钟"
  python fetch.py --quiet || {
    echo "✗ 首次拉取失败：请检查 KDOCS_TOKEN 是否有效"
    echo "  修复后删掉 data/records.json 再重启容器即可重试"
    exit 1
  }
  echo "✓ 首次数据拉取完成"
fi

# ---- 2. 常驻服务（serve.py 内置 6 小时自动同步 + 定时抓取）----
exec python serve.py --no-open
