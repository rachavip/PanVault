# 资源仓库查询系统 · Docker 镜像（多阶段构建：最终镜像只留运行必需）
#
# 阶段一 builder：装 Python 依赖、下载 kdocs-cli；构建工具/缓存不进最终镜像。
# 阶段二 runtime：只拷贝运行必需的 Python 包、kdocs-cli 二进制和程序代码。

# ---- 阶段一：构建环境 ----
FROM python:3.12-slim AS builder

RUN apt-get update \
    && apt-get install -y --no-install-recommends wget tar ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Python 依赖装到独立目录，便于整体拷进最终镜像（不带走 pip、缓存）
RUN pip install --no-cache-dir --target=/opt/pylibs telethon openpyxl boto3 \
    && find /opt/pylibs -depth \
        \( -name "__pycache__" -o -name "*.pyc" -o -name "test" -o -name "tests" \) \
        -exec rm -rf {} + 2>/dev/null || true

# kdocs-cli（单文件 Go 二进制，同步上游用）
RUN wget -q https://wpsai.wpscdn.cn/skillhub/pro/v2.6.13/releases/kdocs-cli-2.6.13-linux-amd64.tar.gz -O /tmp/kdocs.tgz \
    && mkdir -p /opt/kdocs \
    && tar -xzf /tmp/kdocs.tgz -C /opt/kdocs \
    && rm /tmp/kdocs.tgz \
    && chmod +x /opt/kdocs/kdocs-cli

# ---- 阶段二：运行镜像 ----
FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 仅拷贝构建阶段产出的运行必需内容
COPY --from=builder /opt/pylibs /usr/local/lib/python3.12/site-packages
COPY --from=builder /opt/kdocs/kdocs-cli /usr/local/bin/kdocs-cli
COPY fetch.py serve.py index.html logo.png favicon.png version.json /app/
COPY smart_classify.py tg_fetch.py /app/
COPY entrypoint.sh /app/entrypoint.sh

RUN chmod +x /app/entrypoint.sh \
    && mkdir -p /app/data/covers

ENV PYTHONPATH=/usr/local/lib/python3.12/site-packages
ENV TZ=Asia/Shanghai

EXPOSE 8765
ENTRYPOINT ["/app/entrypoint.sh"]
