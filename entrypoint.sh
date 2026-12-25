#!/bin/bash
# ============================================================
# 容器入口：直接常驻服务，页面永远先出来。
# 数据获取全部交给界面：
#   · 点「同步上游」→ 无凭证时网页给出 WPS 授权链接 → 点开确认
#     → token 存进容器 → 自动抓取
#   · 每天凌晨 03:00（东八区/北京时间）定时自动同步一次（serve.py 内置）；
#     启动与刷新页面绝不触发同步/备份，启动时不联网
# ============================================================
set -e
cd /app

# 凭证持久化：CLI 把 token 存在 /root/.config/kdocs-cli/（容器内易失区）。
# 把它软链到 /app/data（已挂载宿主机），容器重建后登录不丢。
# 若 compose 已把该路径挂载出去（新版 compose），则跳过软链。
mkdir -p /app/data/kdocs-config /root/.config
if [ ! -d /root/.config/kdocs-cli ]; then
  ln -s /app/data/kdocs-config /root/.config/kdocs-cli
  echo "凭证目录已指向持久化存储 /app/data/kdocs-config"
fi

echo "== 盘仓服务启动 =="
echo "   凭证为空也能启动：网页上点「同步上游」按提示授权即可"
exec python serve.py --no-open
