# 资源仓库查询系统 · Docker 镜像
# 基础镜像 python:3.12-slim（自带 python3，无需额外安装）
FROM python:3.12-slim

# 安装 wget/tar（下载 kdocs-cli 用）；telethon 供电报采集，openpyxl 供 Excel 导出
RUN apt-get update \
    && apt-get install -y --no-install-recommends wget tar ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir telethon openpyxl

WORKDIR /app

# ---- 先装 kdocs-cli（Linux amd64 版，金山官方 CDN）----
RUN wget -q https://wpsai.wpscdn.cn/skillhub/pro/v2.6.13/releases/kdocs-cli-2.6.13-linux-amd64.tar.gz -O /tmp/kdocs.tgz \
    && tar -xzf /tmp/kdocs.tgz -C /usr/local/bin/ \
    && chmod +x /usr/local/bin/kdocs-cli \
    && rm /tmp/kdocs.tgz \
    && kdocs-cli version

# ---- 复制程序代码（数据目录不复制，由 compose 卷挂载，首次启动自动拉取）----
COPY fetch.py serve.py index.html settings.html logo.png version.json /app/
COPY smart_classify.py tg_fetch.py /app/
COPY entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh

# 数据目录：挂载卷后首次启动时 entrypoint 自动 fetch
RUN mkdir -p /app/data/covers

# 运行环境标识与默认端口：Docker 版固定 8765（8765:8765 端口映射）；
# serve.py 据此把标签页标题渲染为「盘仓 · 本地网盘链接管理（Docker版）」
ENV APP_EDITION=docker \
    PORT=8765

EXPOSE 8765

ENTRYPOINT ["/app/entrypoint.sh"]
