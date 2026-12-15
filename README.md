# PanVault · 资源仓库查询系统

金山文档「资源仓库」的本地查询系统：自动同步上游数据（资源归档 + 最近更新），按板块/平台/标签检索资源链接，支持封面图、Excel 导出。

**形态**：NAS / 服务器上 docker compose 部署的网页系统（浏览器访问，手机同网络可用），不是桌面软件也不是手机 APK。

## 部署方式：docker-compose（官方镜像）

镜像由 GitHub Actions 在推送后自动构建并发布到 GHCR，NAS 上只需要 compose 文件，不需要源码。仓库里**不含任何数据**，首次启动容器自动全量拉取（资源归档 11 张表 + 最近更新），之后每 6 小时自动增量同步。

### 1. 获取金山文档凭证

电脑端安装 kdocs-cli 后运行：

```bash
kdocs-cli auth login        # 浏览器扫码授权
kdocs-cli auth status       # 查看凭证状态
```

把 Token 复制下来（也可从金山文档网页后台的「金山文档 Skill」页面获取）。

### 2. 准备 compose 文件

```bash
mkdir -p /vol1/1000/docker/panvault
cd /vol1/1000/docker/panvault
curl -fsSL -o docker-compose.yml https://raw.githubusercontent.com/rachavip/PanVault/main/docker-compose.yml
```

在同级创建 `.env`，填入：

```
KDOCS_TOKEN=你的Token
```

### 3. 启动

```bash
docker compose pull && docker compose up -d
```

首次启动约 1~2 分钟（自动拉取 5000+ 条资源 + 下载封面），完成后浏览器访问：

```
http://服务器IP:8765/index.html
```

手机连同一网络即可访问，界面已做移动端适配。

### 常用命令

```bash
docker compose logs -f        # 看日志（首次拉取进度在这）
docker compose down           # 停止
docker compose up -d          # 再启动（数据不丢，在 ./data 卷里）
docker compose pull           # 拉取新镜像（代码更新后）
```

## 更新流程

代码推送后 Actions 自动构建新镜像发布到 GHCR，服务器上只需：

```bash
docker compose pull && docker compose up -d
```

容器重建后 entrypoint 检测到 `data/records.json` 已存在，**不会重复拉取**，服务直接起来。数据在 `./data` 卷里，容器随便重建不丢。容器内置 6 小时自动同步上游金山文档，新资源自动进来。

## 数据存储

- `data/records.json` — 全量结构化数据（SQLite `resources.db` 同步维护）
- `data/resources.db` — SQLite 查询库
- `data/covers/` — 封面图缓存（约 30MB）
- 以上全部在宿主机 `./data/` 卷里，容器随便重建，数据不丢

## 凭证过期

Token 有效期约 7~30 天。失效后同步会报错，刷新 `.env` 里的 `KDOCS_TOKEN` 再 `docker-compose up -d` 即可。

## 目录结构

```
├── Dockerfile            # 镜像定义（python:3.12-slim + kdocs-cli）
├── docker-compose.yml    # 部署编排（拉 GHCR 官方镜像）
├── entrypoint.sh         # 容器入口（首次拉数据 + 常驻服务）
├── fetch.py              # 抓取器（上游同步 + SQLite + 封面下载）
├── serve.py              # HTTP 服务（界面 + 同步 API + 定时任务）
├── index.html            # 查询界面
├── version.json          # 唯一版本源（每次推送 +0.1）
├── .github/workflows/    # Actions：源码检查 + 镜像自动构建发布
└── data/                 # 数据卷（git 不入库，首次启动自动生成）
```

## 无 Docker 的本机部署

Windows 双击「一键启动打开查询界面.bat」；飞牛 NAS 见 `NAS部署包/`（SSH 脚本部署）。
