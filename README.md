# PanVault · 资源仓库查询系统
<p align="center"><img src="logo.png" alt="PanVault 盘仓 logo" width="420"></p>

金山文档「资源仓库」的本地查询系统：自动同步上游数据（资源归档 + 最近更新），按板块/平台/标签检索资源链接，支持封面图、Excel 导出。

**形态**：NAS / 服务器上 docker compose 部署的网页系统（浏览器访问，手机同网络可用），不是桌面软件也不是手机 APK。

## 部署方式：docker-compose（官方镜像）

镜像由 GitHub Actions 在推送后自动构建并发布到 GHCR，NAS 上只需要 compose 文件，不需要源码。仓库里**不含任何数据**。

**凭证：不需要配置任何 token / .env 文件。** 页面永远先出来，点「同步上游」按提示授权即可（见下）。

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

### 3. 首次授权 + 抓数据（网页里完成，约 1 分钟）

1. 浏览器打开 `http://服务器IP:8765`——页面立刻就能出来（空表 + 提示横幅）
2. 点右上角「**同步上游**」（或横幅里的「扫码登录」按钮）
3. 页面会给出一个 **WPS 授权链接**，在任意浏览器（手机/电脑都行）打开并确认登录
4. token 自动存进容器的 `./data/kdocs/`，随后自动抓取全部数据（约 1~2 分钟）。之后自动同步保持省配额节奏：每天一次轻量同步（仅「最近更新」），每 7 天刷一次资料归档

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

数据在 `./data` 卷里，容器随便重建不丢。容器内置自动同步：每天一次轻量同步（仅「最近更新」，最省金山接口配额），每 7 天自动刷一次资料归档。

> 想完全手动更新（比如靠「导入还原」备份包恢复数据）？在 `docker-compose.yml` 里取消注释 `environment: - AUTO_SYNC=off` 即可关闭自动同步，之后只在你点「同步上游」按钮时才联网抓取。

## 数据存储

- `data/records.json` — 全量结构化数据（SQLite `resources.db` 同步维护）
- `data/resources.db` — SQLite 查询库
- `data/covers/` — 封面图缓存（约 30MB）
- 以上全部在宿主机 `./data/` 卷里，容器随便重建，数据不丢

## 云端备份（Backblaze B2，可选）

宽屏网页右上角提供「**备份到云端**」「**从云端恢复**」两个手动按钮，把清单、封面和手动编辑记录备份到 Backblaze B2（S3 兼容对象存储）。按钮下方直接显示实际桶名和目录，便于确认备份去向。

- **备份范围**：`records.json`、`covers/`、`user_edits.json` + 一份 `manifest.json`（记录导出时间/条数/封面数）；不备份 `resources.db`（可由清单重建）、Excel、登录凭证、电报会话、云端密钥和日志。
- **封面增量备份**：逐张比较远端对象大小与 ETag/MD5 内容指纹，完全相同的封面直接跳过，只上传新增或变化的封面；远端多余封面会清理。清单、编辑层和清单指纹文件仍整体更新。
- **恢复方式**：有链接的记录按网盘链接合并去重，已有的不动、没有的还原，不删除现有数据；无链接记录按完整内容指纹和出现次数合并，避免漏恢复或重复添加。空目录恢复时会自动创建 SQLite 表并重建查询库。
- **独立配置文件**：复制项目根目录的 `cloud_backup.example.json` 为 `data/cloud_backup.json`，再填入自己的参数。Windows 与 NAS 使用相同文件位置和格式；NAS 的 `./data` 已挂载进容器，无需改镜像。
- **安全**：`data/cloud_backup.json` 已被 `.gitignore` 和 `.dockerignore` 排除，不上传 GitHub、不打进镜像，也不参与云端备份。同名环境变量仍可临时覆盖文件配置。
- **网络容错**：上传、下载和删除带自动重试，网络瞬时中断后可重新点击备份；只有写入 `manifest.json` 才代表一次完整备份。

模板中的 NAS `prefix` 为 `panvault/nas`；Windows 使用时改为 `panvault/win`，两端互不覆盖。B2 桶建议设为私有，并将文件生命周期设为只保留最后版本，避免旧版本继续占用空间。

未配置时按钮照常显示，点击会提示缺少配置，不影响其他功能。

## 凭证过期

Token 有效期约 7~30 天。失效后同步会报错并出现「扫码登录」横幅，**再点一次授权链接确认即可**，token 会自动更新，无需改任何配置文件。

## 目录结构

```
├── Dockerfile            # 镜像定义（python:3.12-slim + kdocs-cli）
├── docker-compose.yml    # 部署编排（加速线路拉镜像，无需任何凭证配置）
├── entrypoint.sh         # 容器入口（直接常驻服务，页面先出来）
├── fetch.py              # 抓取器（上游同步 + SQLite + 封面下载）
├── serve.py              # HTTP 服务（界面 + 登录链接捕获 + 定时任务）
├── index.html            # 查询界面
├── version.json          # 唯一版本源（每次推送 +0.1）
├── .github/workflows/    # Actions：源码检查 + 镜像自动构建发布
└── data/                 # 数据卷（git 不入库，含授权后的凭证存储 data/kdocs/）
```

## 无 Docker 的本机部署

Windows 双击「一键启动打开查询界面.bat」；飞牛 NAS 见 `NAS部署包/`（SSH 脚本部署）。
