#!/bin/bash
# ============================================================
# 容器入口：首次启动自动拉取数据，之后常驻服务
# ============================================================
set -e
cd /app

# ---- 0. 凭证：若 docker-compose.yml 里配了 KDOCS_TOKEN，直接写入 ----
#    （容器里没有系统密钥链，用环境变量传 token 最省事）
if [ -n "$KDOCS_TOKEN" ]; then
  echo "$KDOCS_TOKEN" | kdocs-cli auth set-token -
  echo "✓ 已载入金山凭证（KDOCS_TOKEN）"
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
