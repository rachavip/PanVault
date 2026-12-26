# PanVault 盘仓 · 网盘资源管理与检索系统

**🌐 在线演示站（无需部署，直接体验）：<https://panvault.pages.dev/>**

聚合多个上游源的网盘资源管理后台：自动同步上游数据，按板块/平台/标签检索资源链接，
支持封面图、Excel 导出、云端备份与本地 SQLite 存储。**上游源完全自定义**——在后台
`/settings` 里粘贴任意公开链接即可接入，不绑定任何特定平台。

**形态**：网页系统（浏览器访问，手机同网络可用），提供三种使用方式：

| 形态 | 端口 | 说明 |
|---|---|---|
| 🌐 在线演示版 | — | [panvault.pages.dev](https://panvault.pages.dev/)，纯静态虚构数据，零配置体验 |
| 💻 Windows 本地版 | `8766` | 解压后双击 `启动盘仓.bat`，自动打开 `http://127.0.0.1:8766` |
| 🖥 NAS Docker 版 | `8765` | docker compose 一键部署，局域网/手机访问 |

## 核心特性

- **通用自定义源**：后台 `/settings` 支持四种格式接入任意公开链接——
  ① JSON 接口（json_list）② 网页链接提取（link_extract）③ RSS/Atom 订阅（rss）
  ④ 在线表格链接（kdocs_doc，多维表格分表可批量配置）
- **单源/全量同步拆分**：主按钮只同步第 1 启用源；「更多」菜单可单独同步任一源；
  「一键同步全部」= 全量
- **定时同步**：东八区每天凌晨 `03:00` 自动同步，启动/刷新绝不触发，不偷配额
- **云端备份**：支持 S3 / R2 / B2，配置教程内置
- **数据本地化**：SQLite + records.json 双存储，封面图本地缓存，断网可查

## 部署方式一：Windows 本地版（最简单）

1. 下载本项目源码（Code → Download ZIP）解压
2. 双击 **`启动盘仓.bat`** —— 黑窗口不要关，浏览器会自动打开 `http://127.0.0.1:8766`
3. 点右上角「后台设置」（或访问 `http://127.0.0.1:8766/settings`）→ 「➕ 添加源（填网址）」
   按页面里的《通用源使用教程》接入你的第一个上游源 → 点「同步上游」抓取数据

停止服务：双击 `停止盘仓.bat`。

## 部署方式二：NAS / 服务器 Docker（官方镜像）

镜像由 GitHub Actions 自动构建发布到 GHCR，NAS 上只需要 compose 文件，不需要源码。
仓库里**不含任何数据与私有配置**。

### 1. 准备 compose 文件

```bash
mkdir -p /vol1/1000/docker/panvault
cd /vol1/1000/docker/panvault
curl -fsSL -o docker-compose.yml https://raw.githubusercontent.com/rachavip/PanVault/main/docker-compose.yml
```

> 国内 NAS 直连 ghcr.io 会超时，compose 默认走实测可用的加速线路 `ghcr.chenby.cn`（匿名拉取，免登录）。

### 2. 启动

```bash
docker compose up -d
```

### 3. 添加源 + 抓数据（网页里完成）

1. 浏览器打开 `http://服务器IP:8765` —— 页面立刻出来
2. 进入「后台设置」（`/settings`）→ 添加你的上游源（四种格式任选，页内有完整教程）
3. 回到首页点「同步上游」抓取数据

手机连同一网络即可访问，界面已做移动端适配。

### 常用命令

```bash
docker compose logs -f        # 看日志（首次抓取进度在这）
docker compose down           # 停止
docker compose up -d          # 再启动（数据不丢，在 ./data 卷里）
docker compose pull           # 拉取新镜像（代码更新后）
```

## 更新流程

代码推送后 Actions 自动构建新镜像发布到 GHCR，服务器上只需：

```bash
docker compose pull && docker compose up -d
```

数据在 `./data` 卷里，容器随便重建不丢。
> NAS Docker 更新镜像前，请确保数据卷 `data/` 里有你的 `sources.json`（私有源配置）——
> 该文件不入仓库，由各部署自行保管。

## 数据存储

- `data/records.json` — 全量结构化数据（SQLite `resources.db` 同步维护）
- `data/resources.db` — SQLite 查询库
- `data/covers/` — 封面图本地缓存
- `data/sources.json` — **你的私有源配置**（已在 `.gitignore` 中，绝不入库、不进镜像）
- 以上全部在宿主机 `./data/` 卷里，容器随便重建，数据不丢

## 目录结构

```
├── 启动盘仓.bat          # Windows 一键启动（端口 8766 + 自动打开浏览器）
├── 停止盘仓.bat          # Windows 一键停止
├── Dockerfile            # 镜像定义（python:3.12-slim）
├── docker-compose.yml    # 部署编排（加速线路拉镜像，无需任何凭证配置）
├── entrypoint.sh         # 容器入口（直接常驻服务，页面先出来）
├── fetch.py              # 抓取器（通用源引擎四格式 + SQLite + 封面下载）
├── serve.py              # HTTP 服务（界面 + 单源/全量同步 API + 定时任务）
├── settings.html         # 后台设置页（源管理 + 通用源使用教程）
├── index.html            # 查询界面
├── version.json          # 唯一版本源
├── .github/workflows/    # Actions：源码检查 + 镜像自动构建发布
└── data/                 # 数据卷（git 不入库，含私有源配置 sources.json）
```

## 使用说明

详细操作说明见 [`使用说明.md`](使用说明.md)；通用源接入教程在后台 `/settings` 页面内有
图文版（四种格式 + 批量分表技巧）。

## 许可

个人使用免费；商用/二次分发请见 LICENSE。
