<div align="center">
<img src="logo.png" width="420" alt="PanVault 盘仓 logo">
<h1>盘仓 · PanVault</h1>
<p><b>本地网盘链接管理系统 —— 集中整理、分类、检索与备份恢复。</b></p>
<p>把散落的资源链接收进一个清晰、可搜索的私人资料库。</p>
<p>
<a href="https://github.com/rachavip/PanVault"><img src="https://img.shields.io/badge/GitHub-rachavip%2FPanVault-181717?logo=github&logoColor=white&style=flat-square" alt="GitHub 项目页"></a>
<a href="version.json"><img src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fraw.githubusercontent.com%2Frachavip%2FPanVault%2Fmain%2Fversion.json&query=%24.version&label=version&color=7C3AED&style=flat-square" alt="version"></a>
<a href="https://github.com/rachavip/PanVault/pkgs/container/panvault"><img src="https://img.shields.io/badge/ghcr.io-rachavip%2Fpanvault-2496ED?logo=docker&logoColor=white&style=flat-square" alt="ghcr"></a>
<img src="https://img.shields.io/badge/docker%20compose-v2-2496ED?style=flat-square" alt="compose">
<img src="https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white&style=flat-square" alt="python">
<a href="LICENSE"><img src="https://img.shields.io/badge/license-PanVault%20Custom-8A7256?style=flat-square" alt="license"></a>
</p>
</div>

---

## 它是什么

盘仓是一个部署在 NAS 或服务器上的本地网页应用，用于集中管理网盘资源链接。资源名称、链接、简介、分类、标签和封面集中展示，在电脑或手机浏览器中都可以查询和使用。

- **资源主页**：卡片式展示资源封面、名称、更新时间和分类信息。
- **分类检索**：按关键词、板块、网盘平台和标签快速筛选。
- **资源维护**：手动添加、编辑记录、检测链接，并保留个人修改内容。
- **数据管理**：支持 Excel 与完整备份包导入导出，以及数据备份恢复。

## 核心特性

| 特性 | 说明 |
|---|---|
| 集中管理 | 将分散的资源链接整理为统一清单，减少重复查找 |
| 多维检索 | 支持名称、链接、简介、板块、平台和标签等条件组合查询 |
| 封面展示 | 以卡片形式呈现资源封面与关键信息，浏览更直观 |
| 手动维护 | 可添加单条资源、修改记录并检测链接状态 |
| 导入导出 | 支持 Excel 和完整备份包，导入时按链接去重 |
| 备份恢复 | 可保存清单、封面和编辑记录，需要时进行恢复 |
| 数据持久化 | 查询数据、封面与个人配置独立保存在 `data` 目录 |
| 版本提示 | 页面显示当前版本，并可检查仓库中的新版本 |

## 快速开始

```bash
mkdir -p /vol1/1000/docker/panvault
cd /vol1/1000/docker/panvault
curl -fsSL -o docker-compose.yml https://raw.githubusercontent.com/rachavip/PanVault/main/docker-compose.yml
docker compose up -d
```

浏览器打开 `http://<NAS局域网IP>:8765` 即可使用。业务数据保存在部署目录下的 `./data/`，重建容器不会清除该目录。

## 技术栈

Python 3.12 + 原生 HTML / CSS / JavaScript，使用 SQLite 与 JSON 保存查询数据；Docker 多阶段构建，镜像通过 GHCR 发布。

## 版本

版本号以仓库根目录的 `version.json` 为准，应用页面可显示当前版本并检查更新。

## License

本项目采用 [PanVault 自定义许可](LICENSE)。

**Copyright (c) 2026 PanVault 作者（rachavip）。保留所有权利。**

允许免费使用与修改自用；再分发须保留项目名称、Logo、版本信息与版权声明。禁止换皮冒充原创，以及未经许可的商业转售。
