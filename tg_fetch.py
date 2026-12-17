# -*- coding: utf-8 -*-
"""
电报（Telegram）网盘链接采集器
=====================================================================
从指定 Telegram 群组历史消息里提取网盘链接（夸克/百度/阿里/迅雷/115/
123/蓝奏/天翼/移动），连同名称、提取码、日期写入 data/tg_links.json。
fetch.py 每次同步会自动把该文件并入盘仓（查重 + 智能分类）。

凭据安全（重要）：
  · api_id / api_hash 需要你自己到 my.telegram.org → API development
    tools 创建应用获得，写进 data/tg_config.json。
  · 该文件与登录态 data/tg_session* 已加入 .gitignore，绝不进仓库。
  · 首次运行会要求输入手机号和验证码（发到你 Telegram 应用里），
    登录一次后 session 持久化，之后免登录。

用法：
  python tg_fetch.py            # 按 tg_config.json 采集全部群组
  python tg_fetch.py --limit 500   # 每个群只扫最近 500 条（测试用）

依赖：pip install telethon
网络：需要能访问 Telegram（自备代理，可在 tg_config.json 里配 proxy）。

tg_config.json 示例：
  {
    "api_id": 123456,
    "api_hash": "0123456789abcdef0123456789abcdef",
    "groups": ["@some_movie_group", "https://t.me/xxxx"],
    "limit": null,
    "proxy": null
  }
  proxy 填 Telethon 格式，例如走本地 7890 端口的 socks5：
  {"proxy": {"proxy_type": "socks5", "addr": "127.0.0.1", "port": 7890}}
=====================================================================
"""
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
CONFIG_PATH = os.path.join(DATA_DIR, "tg_config.json")
OUT_PATH = os.path.join(DATA_DIR, "tg_links.json")
SESSION_PATH = os.path.join(DATA_DIR, "tg_session")     # Telethon 登录态

SRC = "电报1"

# 常见网盘链接正则（域名可继续补充；?pwd= 为夸克等提取码参数）
PAN_PATTERN = re.compile(
    r"(https?://(?:pan\.baidu\.com|www\.alipan\.com|www\.aliyundrive\.com|"
    r"pan\.quark\.cn|115\.com|115cdn\.com|pan\.xunlei\.com|www\.123pan\.com|"
    r"www\.123684\.com|pan\.lanzou[a-z]?\.com|cloud\.189\.cn|caiyun\.139\.com)"
    r"/s/[A-Za-z0-9_-]+(?:\?pwd=[A-Za-z0-9]+)?)",
    re.I,
)
PWD_PATTERN = re.compile(r"(?:提取码|访问码|密码|解压密码)\s*[:：]?\s*([A-Za-z0-9]{4,10})")

PLATFORM_MAP = [
    ("pan.baidu", "百度网盘"), ("alipan", "阿里云盘"), ("aliyundrive", "阿里云盘"),
    ("pan.quark", "夸克网盘"), ("115.com", "115网盘"), ("115cdn", "115网盘"),
    ("pan.xunlei", "迅雷云盘"), ("123pan", "123云盘"), ("123684", "123云盘"),
    ("lanzou", "蓝奏云"), ("189.cn", "天翼云盘"), ("caiyun", "移动云盘"),
]


def platform_from_url(url):
    u = (url or "").lower()
    for key, name in PLATFORM_MAP:
        if key in u:
            return name
    return "未标注"


def load_config():
    if not os.path.exists(CONFIG_PATH):
        sys.exit(
            f"✗ 找不到配置文件 {CONFIG_PATH}\n"
            "  1. 到 https://my.telegram.org → API development tools 创建应用，\n"
            "     拿到 api_id（数字）和 api_hash（32位字符串）\n"
            "  2. 新建 data/tg_config.json，内容：\n"
            '     {"api_id": 123456, "api_hash": "xxxx",\n'
            '      "groups": ["@群组用户名或t.me链接"], "limit": null}\n'
            "  3. 重新运行 python tg_fetch.py"
        )
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    if not cfg.get("api_id") or not cfg.get("api_hash"):
        sys.exit("✗ tg_config.json 里缺少 api_id 或 api_hash")
    if not cfg.get("groups"):
        sys.exit("✗ tg_config.json 里 groups 为空，填上要采集的群组")
    return cfg


COVER_DIR = os.path.join(DATA_DIR, "covers")            # 封面图本地缓存


def _save_cover(message, url):
    """把电报消息里的图片下载为封面：data/covers/<链接md5前12位>.jpg。
    命名规则与 fetch.py download_covers 一致（按链接 hash），失败返回空串。"""
    import hashlib
    try:
        h = hashlib.md5((url or "").encode("utf-8")).hexdigest()[:12]
        os.makedirs(COVER_DIR, exist_ok=True)
        path = os.path.join(COVER_DIR, f"{h}.jpg")
        if os.path.exists(path):
            return f"/covers/{h}.jpg"
        tmp = path + ".part"
        message.client.download_media(message, file=tmp)
        if os.path.exists(tmp) and os.path.getsize(tmp) > 100:
            os.replace(tmp, path)
            return f"/covers/{h}.jpg"
        if os.path.exists(tmp):
            os.remove(tmp)
    except Exception:
        pass
    return ""


def msg_to_records(text, date_str, message=None):
    """一条消息 → 0..n 条记录（链接/提取码/名称都取自原文）。
    message 传入 Telethon 消息对象时，附带图片会下载为封面。"""
    text = (text or "").strip()
    if not text:
        return []
    urls = PAN_PATTERN.findall(text)
    if not urls:
        return []
    pwd_m = PWD_PATTERN.search(text)

    # 名称：markdown [名](链) 优先，否则取链接前的第一段文字
    name = ""
    md = re.search(r"\[([^\]]{2,80})\]\(https?://[^)]+\)", text)
    if md:
        name = md.group(1)
    else:
        first_url = min((text.find(u) for u in urls if text.find(u) >= 0),
                        default=-1)
        head = text[:first_url].strip() if first_url > 0 else ""
        head = re.split(r"[\r\n]+", head)[0].strip()
        name = re.sub(r"^(?:资源名称|资源名|名称|标题|资源)\s*[:：]\s*", "", head)[:80]
    name = re.sub(r"&#?\w+;", "", name).strip()

    recs = []
    for u in urls:
        s = f"提取码：{pwd_m.group(1)}" if pwd_m else ""
        rec = {
            "n": name or "电报资源",
            "u": u,
            "p": platform_from_url(u),
            "t": "",
            "d": date_str,
            "s": s,
            "src": SRC,
        }
        # 消息里带图片 → 下载为封面（命名与金山封面同一套 hash 规则）
        if message is not None and getattr(message, "photo", None):
            cov = _save_cover(message, u)
            if cov:
                rec["cov_path"] = cov
        # 产出时就智能补全板块 + 标签（fetch.py 的重分类还会兜底一次）：
        # 板块按 名称+全文（含 #话题、【】段）判断；#话题标签和【】细分段
        # （爱情/奇幻、演员名等）都进标签。
        try:
            import smart_classify
            rec["b"], orgs = smart_classify.classify(rec["n"], "", text)
            tags = smart_classify.extract_tags(text)
            for o in orgs:
                if o not in tags:
                    tags.append(o)
            if tags:
                rec["t"] = ";".join(tags)
        except Exception:
            rec["b"] = ""
        recs.append(rec)
    return recs


def main():
    limit = None
    if "--limit" in sys.argv:
        i = sys.argv.index("--limit")
        limit = int(sys.argv[i + 1])

    try:
        from telethon.sync import TelegramClient
    except ImportError:
        sys.exit("✗ 缺少 telethon：先运行  pip install telethon")

    cfg = load_config()
    groups = cfg["groups"]
    per_group_limit = limit if limit is not None else cfg.get("limit")

    kw = {"session": SESSION_PATH}
    if cfg.get("proxy"):
        kw["proxy"] = cfg["proxy"]
    if cfg.get("api_id"):
        kw["api_id"] = cfg["api_id"]
        kw["api_hash"] = cfg["api_hash"]

    all_recs = []
    with TelegramClient(**kw) as client:
        me = client.get_me()
        print(f"✓ 已登录：{(me.first_name or '')}（用户名 @{me.username or '-'}）")
        for g in groups:
            print(f"  扫描群组 {g} …（limit={per_group_limit}）")
            n0 = len(all_recs)
            try:
                for message in client.iter_messages(g, limit=per_group_limit):
                    if not message.text:
                        continue
                    # Telegram 日期是 UTC，转成北京时间日期
                    d = message.date.astimezone(timezone(
                        __import__("datetime").timedelta(hours=8)))
                    date_str = d.strftime("%Y-%m-%d")
                    all_recs.extend(msg_to_records(message.text, date_str,
                                                   message=message))
            except Exception as e:
                print(f"  ✗ 群组 {g} 采集失败：{e}（跳过，已采到的保留）")
                continue
            print(f"    → 提取 {len(all_recs) - n0} 条")

    # 与已有结果合并去重（保留旧条目：历史消息可能滚出 limit 窗口）
    old = []
    if os.path.exists(OUT_PATH):
        try:
            with open(OUT_PATH, "r", encoding="utf-8") as f:
                old = json.load(f) or []
        except Exception:
            old = []
    seen = {((r.get("u") or "").strip().rstrip("/").lower()) for r in old}
    added = 0
    for r in all_recs:
        k = (r["u"] or "").strip().rstrip("/").lower()
        if k and k not in seen:
            seen.add(k)
            old.append(r)
            added += 1

    tmp = OUT_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(old, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, OUT_PATH)
    print(f"✓ 完成：本次新增 {added} 条，累计 {len(old)} 条 → data/tg_links.json")
    print("  下次「同步上游」时会自动并入盘仓（查重 + 智能分类板块）")


if __name__ == "__main__":
    main()
