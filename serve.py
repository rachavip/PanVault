#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
启动本地查询界面
================
用内置 HTTP 服务在 127.0.0.1 起一个只读静态服务，然后打开浏览器。
（直接双击 index.html 时，部分浏览器会因安全策略禁止读取本地 json，
  所以统一走本地服务器。）

参数：
  python serve.py            启动并打开浏览器（已启动则直接复用，不重复起服务）
  python serve.py --no-open  只启动服务，不开浏览器
  python serve.py --port 8765
"""

import http.server
import asyncio
import hashlib
import hmac
import json
import os
import secrets
import uuid
import re
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.request
from urllib.error import HTTPError, URLError
import webbrowser
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, parse_qs

# ---- 抓取子进程：必须用 python.exe + CREATE_NO_WINDOW + 隔离 stdio ----
PYTHON_EXE = os.path.join(os.path.dirname(sys.executable), "python.exe")
if not os.path.exists(PYTHON_EXE):
    PYTHON_EXE = sys.executable
    if PYTHON_EXE.lower().endswith("pythonw.exe"):
        alt = PYTHON_EXE[:-len("pythonw.exe")] + "python.exe"
        if os.path.exists(alt):
            PYTHON_EXE = alt
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
FETCH_PY = os.path.join(BASE_DIR, "fetch.py")
RECORDS_PATH = os.path.join(DATA_DIR, "records.json")
STATUS_PATH = os.path.join(DATA_DIR, "status.json")
# 默认端口 8766（启动盘仓.bat 与 python serve.py 直跑）；可用环境变量 PORT
# 或 --port 参数覆盖。Docker 镜像内置 ENV PORT=8765，保持 8765:8765 端口映射不变。
DEFAULT_PORT = int(os.environ.get("PORT", "8766") or "8766")
PORT_RANGE = 20          # 8765 被占用时依次尝试后续端口


def _edition():
    """运行环境标识（docker / windows）：
    优先 APP_EDITION 环境变量；其次按端口推断（8765=Docker 版，其余=Windows 版）。
    前端据此把标签页标题渲染为「（Docker版）」或「（Windows版）」。"""
    env = (os.environ.get("APP_EDITION") or "").strip().lower()
    if env in ("docker", "windows"):
        return env
    try:
        port = int(os.environ.get("PORT") or DEFAULT_PORT)
    except Exception:
        port = DEFAULT_PORT
    return "docker" if port == 8765 else "windows"


def _edition_label():
    return "Docker版" if _edition() == "docker" else "Windows版"

# ---- 上游同步状态（一次只允许一个同步任务） ----
_sync = {
    "running": False,
    "phase": "idle",        # idle | running | ok | no_source | error
    "message": "",
    "login_url": None,      # 预留字段
    "started": None,
    "ended": None,
    "after_mtime": None,
}
_sync_lock = threading.Lock()


def _mtime(path):
    try:
        return os.path.getmtime(path)
    except Exception:
        return None


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


SYNC_LOG = os.path.join(DATA_DIR, "sync.log")


def _slog(msg):
    """同步专用日志（排查用，带异常栈）。"""
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(SYNC_LOG, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except Exception:
        pass


def _sync_worker(src="all"):
    """在本进程内直接跑一次上游源同步。src: all / kingshan1 / kingshan2 / feishu1 / recent。"""
    with _sync_lock:
        _sync.update(running=True, phase="running", message="正在从自定义上游源同步…",
                     started=time.time(), ended=None, after_mtime=None, src=src)

    _slog(f"开始同步自定义上游源（源：{src}）")
    rc = 1
    err = ""
    try:
        import contextlib
        import importlib.util
        import io

        spec = importlib.util.spec_from_file_location("_fetch_mod", FETCH_PY)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.QUIET = True
        mod.NO_LOGIN = False

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc = mod.main(src)
    except Exception as e:
        import traceback
        err = f"{type(e).__name__}: {e}"
        _slog(f"同步异常 {err}\n{traceback.format_exc()[-800:]}")
        rc = 1

    status = _read_json(STATUS_PATH) or {}
    meta = _read_json(os.path.join(DATA_DIR, "meta.json")) or {}
    kind = status.get("kind")

    with _sync_lock:
        _sync["running"] = False
        _sync["ended"] = time.time()
        _sync["after_mtime"] = _mtime(RECORDS_PATH)
        if rc == 0 and kind == "ok":
            _sync["phase"] = "ok"
            sources = meta.get("sources") or {}
            if sources:
                parts = []
                for name, s in sources.items():
                    if s.get("error"):
                        parts.append(f"{name} 失败（沿用上次）")
                    elif s.get("fresh"):
                        parts.append(f"{name} {s.get('count', '?')} 条")
                    else:
                        parts.append(f"{name} 沿用上次")
                _sync["message"] = (
                    f"同步完成：合并 {meta.get('total', '?')} 条"
                    f"（{'；'.join(parts)}），耗时 {meta.get('elapsed_sec', '?')}s")
            else:
                _sync["message"] = f"同步完成：{meta.get('total', '?')} 条，耗时 {meta.get('elapsed_sec', '?')}s"
        elif kind == "no_source":
            _sync["phase"] = "no_source"
            _sync["message"] = (status.get("message")
                                or "未配置上游源：请在后台设置页（顶部菜单或 /settings.html）添加自己的源")
        else:
            _sync["phase"] = "error"
            _sync["message"] = status.get("message") or err or f"同步失败（rc={rc}），已保留上次数据"
    _slog(f"完成 phase={_sync['phase']} msg={_sync['message']}")


def start_sync(src="all", force=False):
    """触发一次自定义上游源同步；已有任务在跑返回 "busy"。
    src: all / kingshan1 / kingshan2 / feishu1 / recent。
    """
    with _sync_lock:
        if _sync["running"]:
            return "busy"
        _sync["phase"] = "running"
        _sync["running"] = True
    threading.Thread(target=_sync_worker, args=(src,), daemon=True).start()
    return "ok"


# ================= 自定义上游源管理（/api/sources） =================
# 默认空列表 []；用户的私有源地址保存在 data/sources.json，不入库、不进镜像。
SOURCES_PATH = os.path.join(DATA_DIR, "sources.json")
SOURCE_FORMATS = ("json_list", "link_extract", "rss", "kdocs_doc")
# 内置源的结构化解析字段：保存时若表单未携带，一律以已存配置为准（防止误清）
_PRIVATE_SOURCE_KEYS = ("type", "sheets", "links", "board_map", "recent",
                        "recent_category_map", "recent_fallback_board",
                        "archive_link_id",
                        "base_token", "table_id", "board_fallback",
                        "page_size", "max_pages")


def load_sources():
    """读取自定义上游源列表；未配置或格式异常时返回空数组 []。"""
    try:
        with open(SOURCES_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
    except Exception:
        pass
    return []


def save_sources(items):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = SOURCES_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)
    os.replace(tmp, SOURCES_PATH)


def _sanitize_source(raw):
    url = str(raw.get("url") or "").strip()
    if url and not (url.startswith("http://") or url.startswith("https://")):
        raise ValueError("抓取网址必须以 http:// 或 https:// 开头")
    fmt = str(raw.get("format") or "json_list").strip()
    if fmt not in SOURCE_FORMATS:
        fmt = "json_list"
    sid = str(raw.get("id") or "").strip() or ("src-" + uuid.uuid4().hex[:8])
    base = {
        "id": sid,
        "name": str(raw.get("name") or "自定义上游源").strip()[:60] or "自定义上游源",
        "url": url,
        "format": fmt,
        "enabled": bool(raw.get("enabled", True)),
    }
    # 私有内置源（kingshan1/kingshan2/feishu1）携带的结构化解析参数原样保留
    for k in _PRIVATE_SOURCE_KEYS:
        if raw.get(k) is not None:
            base[k] = raw[k]
    return base


def api_sources(body=None):
    """GET → 返回列表；POST action=save/delete/list → 持久化到 data/sources.json。"""
    items = load_sources()
    if body is None:
        return {"ok": True, "sources": items}
    action = body.get("action") or "list"
    if action == "save":
        raw = body.get("source")
        if isinstance(raw, dict):
            try:
                clean = _sanitize_source(raw)
            except ValueError as e:
                return {"ok": False, "message": str(e)}
            hit = False
            for i, x in enumerate(items):
                if x.get("id") == clean["id"]:
                    # 表单只含 名称/网址/格式：已存源的结构化字段必须回填，
                    # 否则编辑内置源保存一次就会清掉分表/映射等抓取配置
                    for k in _PRIVATE_SOURCE_KEYS:
                        if k not in clean and x.get(k) is not None:
                            clean[k] = x[k]
                    items[i] = clean
                    hit = True
                    break
            if not hit:
                items.append(clean)
        elif isinstance(body.get("sources"), list):
            try:
                items = [_sanitize_source(x) for x in body["sources"]]
            except ValueError as e:
                return {"ok": False, "message": str(e)}
        else:
            return {"ok": False, "message": "缺少源配置"}
    elif action == "delete":
        sid = str(body.get("id") or "")
        items = [x for x in items if x.get("id") != sid]
    elif action != "list":
        return {"ok": False, "message": "未知操作"}
    try:
        save_sources(items)
    except Exception as e:
        return {"ok": False, "message": f"保存失败：{e}"}
    return {"ok": True, "sources": items}


# ================= 手动添加资源（界面一键粘贴入库） =================
# 链接必填；板块/名称/网盘/标签可手动修改，留空由智能分类补全。
MANUAL_SRC = "手动添加"
_add_lock = threading.Lock()


def _fetch_lock_busy():
    """fetch.py 是否持有抓取锁（PID 活着才算真忙）。"""
    try:
        import fetch
        pid, _mt = fetch._read_lock()
        return bool(pid and fetch._pid_alive(pid))
    except Exception:
        return False


def api_classify(d):
    """智能预填：按标题建议板块 + 识别机构标签 + 按链接推断网盘平台。
    x 传分享原文（含 #话题标签、【】细分段），分类和标签都参考它。
    只做建议不改数据，前端填进表单后用户可自由修改。"""
    name = (d.get("n") or "").strip()
    extra = (d.get("x") or d.get("s") or "").strip()
    board, orgs = "其他资料", []
    tags = []
    try:
        import smart_classify
        board, orgs = smart_classify.classify(name, d.get("t") or "", extra)
        # 标签建议：#话题标签 + 【】细分段（去重，不含机构名）
        tags = smart_classify.extract_tags((name + "\n" + extra) if name else extra)
        for o in orgs:
            if o not in tags:
                tags.append(o)
    except Exception as e:
        _slog(f"classify 建议失败（用兜底板块）：{e}")
    plat = ""
    try:
        import fetch
        plat = fetch.platform_from_url(d.get("u") or "")
    except Exception:
        pass
    return {"ok": True, "board": board, "orgs": orgs, "tags": tags, "platform": plat}


def add_manual_record(d):
    """手动添加一条资源并同步落盘 records.json + SQLite + meta 统计。
    链接是唯一必填项且查重；其余字段留空时自动补全。"""
    u = (d.get("u") or "").strip()
    if not u:
        return {"ok": False, "message": "链接是必填项"}
    if not re.match(r"^https?://", u, re.I):
        return {"ok": False, "message": "链接格式不正确：需以 http:// 或 https:// 开头"}
    name = (d.get("n") or "").strip()
    board = (d.get("b") or "").strip()
    tag_in = (d.get("t") or "").strip()
    plat = (d.get("p") or "").strip()
    intro = (d.get("s") or "").strip()

    # 智能补全：板块留空 → 按标题分类；同时把识别出的机构名并入标签
    orgs = []
    try:
        import smart_classify
        sug_board, orgs = smart_classify.classify(name, tag_in, intro)
        if not board:
            board = sug_board
    except Exception:
        pass
    if not board:
        board = "其他资料"

    # 标签留空时从名称自动抽取（#话题标签、【爱情/奇幻】这类细分段）
    if not tag_in and name:
        try:
            import smart_classify
            auto = smart_classify.extract_tags(name)
            if auto:
                tag_in = ";".join(auto)
        except Exception:
            pass
    if not plat:
        try:
            import fetch
            plat = fetch.platform_from_url(u)
        except Exception:
            plat = ""

    # 标签合并：用户输入在前，机构名追加，去重
    seen, tags = set(), []
    for t in [x.strip() for x in re.split(r"[;；,，、]", tag_in)] + list(orgs):
        if t and t not in seen:
            seen.add(t)
            tags.append(t)

    # 封面：前端粘贴的图片（base64 dataURL）→ 存为本地封面文件。
    # 命名与 fetch.py download_covers 同一规则（链接 md5 前 12 位），
    # 同步时 prune_covers 只保留记录里引用的图，不会误删。
    cov_path = ""
    cov_b64 = d.get("cov_b64") or ""
    m64 = re.match(r"^data:image/(png|jpeg|jpg|webp|gif);base64,(.+)$",
                   cov_b64, re.S | re.I)
    if m64:
        try:
            import base64
            import hashlib
            raw = base64.b64decode(m64.group(2))
            if 100 < len(raw) < 5 * 1024 * 1024:      # 拒空拒超大
                ext = "jpg" if m64.group(1).lower() in ("jpeg", "jpg") \
                    else m64.group(1).lower()
                h = hashlib.md5(u.encode("utf-8")).hexdigest()[:12]
                cdir = os.path.join(DATA_DIR, "covers")
                os.makedirs(cdir, exist_ok=True)
                with open(os.path.join(cdir, f"{h}.{ext}"), "wb") as cf:
                    cf.write(raw)
                cov_path = f"/covers/{h}.{ext}"
        except Exception:
            cov_path = ""

    rec = {
        "b": board,
        "n": name or "未命名资源",
        "u": u,
        "p": plat,
        "t": ";".join(tags),
        "d": time.strftime("%Y-%m-%d"),
        "s": intro,
        "src": MANUAL_SRC,
    }
    if cov_path:
        rec["cov_path"] = cov_path

    with _add_lock:
        # 与上游同步互斥：同步最后会整体重写 records.json，先添加会被覆盖
        if _sync["running"]:
            return {"ok": False, "message": "上游同步进行中，请等同步完成后再添加"}
        if _fetch_lock_busy():
            return {"ok": False, "message": "抓取任务运行中，请稍后再试"}
        records = _read_json(RECORDS_PATH) or []
        for r in records:
            if (r.get("u") or "").strip() == u:
                return {"ok": False,
                        "message": f"该链接已存在（「{(r.get('n') or '')[:40]}」），不重复添加"}
        if u in _deleted_urls():
            return {"ok": False, "message": "该链接已被永久删除（在屏蔽列表中），不能重新添加"}
        records.append(rec)

        # 原子写 records.json
        tmp = RECORDS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(records, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, RECORDS_PATH)

        # SQLite 插入单行（不全量重建，毫秒级）
        try:
            import sqlite3
            import fetch
            conn = sqlite3.connect(fetch.DB_PATH)
            conn.execute(
                "INSERT INTO resources (board,name,url,platform,tag,rdate,intro,cover,source,fetched_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (rec["b"], rec["n"], rec["u"], rec["p"], rec["t"], rec["d"],
                 rec["s"], cov_path, MANUAL_SRC, time.strftime("%Y-%m-%d %H:%M:%S")))
            conn.commit()
            conn.close()
        except Exception as e:
            _slog(f"manual-add 数据库插入失败：{e}")

        # 重算 meta 统计（15212 条重算毫秒级），保证页面/Excel 统计一致
        try:
            from collections import Counter
            meta_p = os.path.join(DATA_DIR, "meta.json")
            meta = _read_json(meta_p) or {}
            cnt = Counter(r.get("b") or "未分类" for r in records)
            meta["total"] = len(records)
            meta["boards"] = [{"name": n, "count": c} for n, c in cnt.most_common()]
            tc = Counter()
            for r in records:
                parts = [x.strip() for x in (r.get("t") or "").replace("；", ";")
                         .replace("，", ";").replace("、", ";").split(";") if x.strip()]
                if not parts:
                    tc["未分类"] += 1
                for x in parts:
                    tc[x] += 1
            meta["tags"] = dict(tc.most_common(80))
            meta["fetched_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            mtmp = meta_p + ".tmp"
            with open(mtmp, "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(mtmp, meta_p)
        except Exception as e:
            _slog(f"manual-add meta 更新失败：{e}")

    msg = f"已添加「{rec['n'][:40]}」 → {board}"
    if plat:
        msg += f"（{plat}）"
    _slog(f"手动添加：{rec['n'][:60]} → {board}")
    return {"ok": True, "record": rec, "message": msg}


def api_edit_record(d):
    """编辑已有资源（界面行内「改」按钮）：名称/板块/网盘/标签/简介/封面。
    修改同时写入 data/user_edits.json 常驻覆盖层——fetch.py 每次同步
    在重分类、封面下载之后套用，上游同步永远不会覆盖用户亲手改的内容。"""
    u = (d.get("u") or "").strip()
    if not u:
        return {"ok": False, "message": "缺少链接"}
    name = (d.get("n") or "").strip()
    board = (d.get("b") or "").strip()
    plat = (d.get("p") or "").strip()
    tag_in = (d.get("t") or "").strip()
    intro = (d.get("s") or "").strip()

    import sqlite3
    import fetch as _fetch

    with _add_lock:
        if _sync["running"]:
            return {"ok": False, "message": "上游同步进行中，请等同步完成后再编辑"}
        records = _read_json(RECORDS_PATH) or []
        rec = next((r for r in records if (r.get("u") or "").strip() == u), None)
        if rec is None:
            return {"ok": False, "message": "没找到该链接对应的资源"}

        # 封面替换（可选）：粘贴的图片 → data/covers/<链接md5前12位>.<ext>
        cov_b64 = d.get("cov_b64") or ""
        m64 = re.match(r"^data:image/(png|jpeg|jpg|webp|gif);base64,(.+)$",
                       cov_b64, re.S | re.I)
        if m64:
            try:
                import base64
                import hashlib
                raw = base64.b64decode(m64.group(2))
                if not (100 < len(raw) < 5 * 1024 * 1024):
                    return {"ok": False, "message": "图片大小异常（需 100B~5MB）"}
                ext = "jpg" if m64.group(1).lower() in ("jpeg", "jpg") \
                    else m64.group(1).lower()
                h = hashlib.md5(u.encode("utf-8")).hexdigest()[:12]
                cdir = os.path.join(DATA_DIR, "covers")
                os.makedirs(cdir, exist_ok=True)
                with open(os.path.join(cdir, f"{h}.{ext}"), "wb") as cf:
                    cf.write(raw)
                rec["cov_path"] = f"/covers/{h}.{ext}"
            except Exception as e:
                return {"ok": False, "message": f"封面保存失败：{e}"}

        # 字段更新：名称不允许清空，其余按提交值（可为空 = 清空）
        if name:
            rec["n"] = name
        if board:
            rec["b"] = board
        if plat:
            rec["p"] = plat
        rec["t"] = ";".join(x.strip() for x in
                            re.split(r"[;；,，、]", tag_in) if x.strip())
        rec["s"] = intro

        # 原子写 records.json
        tmp = RECORDS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(records, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, RECORDS_PATH)

        # SQLite 更新该行
        try:
            conn = sqlite3.connect(_fetch.DB_PATH)
            conn.execute(
                "UPDATE resources SET board=?, name=?, platform=?, tag=?, intro=?, cover=? "
                "WHERE url=?",
                (rec.get("b", ""), rec.get("n", ""), rec.get("p", ""),
                 rec.get("t", ""), rec.get("s", ""),
                 rec.get("cov_path", ""), u))
            conn.commit()
            conn.close()
        except Exception as e:
            _slog(f"edit-record 数据库更新失败：{e}")

        # 覆盖层 user_edits.json：同步时套用，永不被上游覆盖
        try:
            edits = {}
            if os.path.exists(USER_EDITS_PATH):
                try:
                    with open(USER_EDITS_PATH, "r", encoding="utf-8") as f:
                        edits = json.load(f) or {}
                except Exception:
                    edits = {}
            edits[u] = {"n": rec.get("n", ""), "b": rec.get("b", ""),
                        "p": rec.get("p", ""), "t": rec.get("t", ""),
                        "s": rec.get("s", ""), "cov_path": rec.get("cov_path", "")}
            etmp = USER_EDITS_PATH + ".tmp"
            with open(etmp, "w", encoding="utf-8") as f:
                json.dump(edits, f, ensure_ascii=False, indent=1)
            os.replace(etmp, USER_EDITS_PATH)
        except Exception as e:
            _slog(f"edit-record 覆盖层写入失败：{e}")

        # meta 统计重算
        try:
            from collections import Counter
            meta_p = os.path.join(DATA_DIR, "meta.json")
            meta = _read_json(meta_p) or {}
            cnt = Counter(r.get("b") or "未分类" for r in records)
            meta["boards"] = [{"name": n, "count": c} for n, c in cnt.most_common()]
            tc = Counter()
            for r in records:
                parts = [x.strip() for x in (r.get("t") or "").replace("；", ";")
                         .replace("，", ";").replace("、", ";").split(";") if x.strip()]
                if not parts:
                    tc["未分类"] += 1
                for x in parts:
                    tc[x] += 1
            meta["tags"] = dict(tc.most_common(80))
            mtmp = meta_p + ".tmp"
            with open(mtmp, "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(mtmp, meta_p)
        except Exception as e:
            _slog(f"edit-record meta 更新失败：{e}")

    _slog(f"手动编辑：{rec.get('n', '')[:60]} → {rec.get('b', '')}")
    return {"ok": True, "record": rec, "message": f"已保存修改（同步不覆盖）"}


def api_delete_record(d):
    """永久删除一条资源并加入屏蔽列表，防止上游同步 / 电报采集 / 导入还原时复活。

    删除同时落盘三处：records.json、SQLite、user_edits.json（{"deleted": true}）。
    fetch.py 每次同步套用覆盖层时会按 deleted 标记剔除记录；其它写入路径
    （手动添加 / Excel 导入 / 云端恢复）在合并前也会过滤屏蔽列表。
    """
    u = (d.get("u") or "").strip()
    if not u:
        return {"ok": False, "message": "缺少链接"}
    import sqlite3
    import fetch as _fetch

    with _add_lock:
        if _sync["running"]:
            return {"ok": False, "message": "上游同步进行中，请等同步完成后再删除"}
        records = _read_json(RECORDS_PATH) or []
        kept = [r for r in records if (r.get("u") or "").strip() != u]
        removed = len(records) - len(kept)
        if not removed:
            return {"ok": False, "message": "没有找到该资源（可能已被删除）"}

        # 原子写 records.json
        tmp = RECORDS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(kept, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, RECORDS_PATH)

        # SQLite 删除该行
        try:
            conn = sqlite3.connect(_fetch.DB_PATH)
            conn.execute("DELETE FROM resources WHERE url=?", (u,))
            conn.commit()
            conn.close()
        except Exception as e:
            _slog(f"delete-record 数据库删除失败：{e}")

        # 永久屏蔽列表写入 user_edits.json 覆盖层
        try:
            edits = _read_json(USER_EDITS_PATH) or {}
            if not isinstance(edits, dict):
                edits = {}
            edits[u] = {"deleted": True, "at": time.strftime("%Y-%m-%d %H:%M:%S")}
            etmp = USER_EDITS_PATH + ".tmp"
            with open(etmp, "w", encoding="utf-8") as f:
                json.dump(edits, f, ensure_ascii=False, indent=1)
            os.replace(etmp, USER_EDITS_PATH)
        except Exception as e:
            _slog(f"delete-record 屏蔽列表写入失败：{e}")

        # meta 统计重算
        try:
            from collections import Counter
            meta_p = os.path.join(DATA_DIR, "meta.json")
            meta = _read_json(meta_p) or {}
            cnt = Counter(r.get("b") or "未分类" for r in kept)
            meta["total"] = len(kept)
            meta["boards"] = [{"name": n, "count": c} for n, c in cnt.most_common()]
            tc = Counter()
            for r in kept:
                parts = [x.strip() for x in (r.get("t") or "").replace("；", ";")
                         .replace("，", ";").replace("、", ";").split(";") if x.strip()]
                if not parts:
                    tc["未分类"] += 1
                for x in parts:
                    tc[x] += 1
            meta["tags"] = dict(tc.most_common(80))
            mtmp = meta_p + ".tmp"
            with open(mtmp, "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(mtmp, meta_p)
        except Exception as e:
            _slog(f"delete-record meta 更新失败：{e}")

    _slog(f"永久删除：{u[:120]}")
    return {"ok": True, "u": u, "message": "已永久删除该资源，同步上游也不会再抓回"}


def api_import_xlsx(d):
    """导入之前导出的备份，还原/合并进盘仓。

    接受两种文件（前端按扩展名传 base64，这里按内容识别）：
      · 纯 Excel：「全部资源」表（板块/资源名称/网盘链接/网盘平台/标签/更新日期/来源），
        「最近更新」表按链接回补简介
      · 完整备份 zip：Excel + covers/ 封面图 + user_edits.json——封面解回 data/covers/
        并按链接哈希（与下载封面同一规则）自动挂回对应记录
    按网盘链接去重：库内已有的跳过不动，其余全部还原。
    """
    b64 = (d.get("b64") or "")
    if "," in b64:
        b64 = b64.split(",", 1)[1]
    if not b64:
        return {"ok": False, "message": "没有收到文件内容"}
    import base64
    import hashlib
    import io
    import zipfile
    try:
        raw = base64.b64decode(b64)
    except Exception as e:
        return {"ok": False, "message": f"文件内容解析失败（{e}）"}

    covers_restored = 0
    xlsx_bytes = raw
    # xlsx 本身也是 zip 容器（PK 魔数），不能只看魔数：优先按扩展名判断，
    # 无扩展名信息时用内容特征兜底（xlsx 内必有 xl/ 成员，备份包里有 covers/）。
    fname = (d.get("name") or "").lower()
    if fname.endswith(".zip") or (
            raw[:4] == b"PK\x03\x04" and not fname.endswith(".xlsx")
            and b"xl/" not in raw[:4096]):
        if raw[:4] != b"PK\x03\x04":
            return {"ok": False, "message": "备份包文件不完整或已损坏"}
        try:
            z = zipfile.ZipFile(io.BytesIO(raw))
        except Exception as e:
            return {"ok": False, "message": f"备份包无法解压（{e}）"}
        names = z.namelist()
        xl = [n for n in names if n.lower().endswith(".xlsx")]
        if not xl:
            return {"ok": False,
                    "message": "备份包里没有 Excel 清单，不是盘仓导出的备份包"}
        cdir = os.path.join(DATA_DIR, "covers")
        os.makedirs(cdir, exist_ok=True)
        for n in names:
            base = os.path.basename(n)
            if base and n != "user_edits.json" and \
                    base.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
                with open(os.path.join(cdir, base), "wb") as f:
                    f.write(z.read(n))
                covers_restored += 1
        if "user_edits.json" in names:                 # 用户编辑覆盖层原样还原
            try:
                with open(os.path.join(DATA_DIR, "user_edits.json"), "wb") as f:
                    f.write(z.read("user_edits.json"))
            except Exception:
                pass
        xlsx_bytes = z.read(xl[0])

    try:
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(xlsx_bytes),
                           read_only=True, data_only=True)
    except Exception as e:
        return {"ok": False,
                "message": f"无法解析 Excel（{e}）——请用「下载 Excel」导出的原文件"}
    if "全部资源" not in wb.sheetnames:
        return {"ok": False,
                "message": "表里没有「全部资源」工作表，不是盘仓导出的完整清单"}

    # 「最近更新」表：链接 → 简介（全部资源表没有简介列）
    intro_by_url = {}
    if "最近更新" in wb.sheetnames:
        rows = wb["最近更新"].iter_rows(values_only=True)
        hdr = [str(c or "").strip() for c in next(rows, [])]
        ix = {h: i for i, h in enumerate(hdr)}
        iu, ii = ix.get("网盘链接"), ix.get("简介")
        if iu is not None and ii is not None:
            for row in rows:
                u = str(row[iu] or "").strip() if row[iu] else ""
                if u:
                    intro_by_url[u] = str(row[ii] or "").strip()

    rows = wb["全部资源"].iter_rows(values_only=True)
    hdr = [str(c or "").strip() for c in next(rows, [])]
    ix = {h: i for i, h in enumerate(hdr)}
    if "资源名称" not in ix or "网盘链接" not in ix:
        return {"ok": False, "message": "「全部资源」表头缺少 资源名称/网盘链接 列"}
    ib = ix.get("板块")
    iu, iname = ix["网盘链接"], ix["资源名称"]
    ip, it = ix.get("网盘平台"), ix.get("标签")
    idd, isrc = ix.get("更新日期"), ix.get("来源")

    def cell(row, k):
        i = ix.get(k)
        return str(row[i]).strip() if i is not None and row[i] else ""

    cdir = os.path.join(DATA_DIR, "covers")

    imported = []
    for row in rows:
        u, n = cell(row, "网盘链接"), cell(row, "资源名称")
        if not u or not n:
            continue
        rec = {
            "b": cell(row, "板块") or "其他资料",
            "n": n[:120],
            "u": u,
            "p": cell(row, "网盘平台"),
            "t": cell(row, "标签"),
            "d": cell(row, "更新日期")[:10],
            "s": intro_by_url.get(u, ""),
        }
        src = cell(row, "来源")
        if src and src != "资源归档":      # 归档行本就无 src 键，保持一致
            rec["src"] = src
        # 封面：文件名 = 链接 md5 前 12 位（与 download_covers/手动添加同规则），
        # 本地已有该图就挂上——备份包导入时封面即随包还原
        h = hashlib.md5(u.encode("utf-8")).hexdigest()[:12]
        if os.path.exists(os.path.join(cdir, h + ".jpg")):
            rec["cov_path"] = f"/covers/{h}.jpg"
        imported.append(rec)
    wb.close()
    if not imported:
        return {"ok": False, "message": "清单里没有有效数据行（需含资源名称和网盘链接）"}

    with _add_lock:
        if _sync["running"]:
            return {"ok": False, "message": "上游同步进行中，请等同步完成后再导入"}
        if _fetch_lock_busy():
            return {"ok": False, "message": "抓取任务运行中，请稍后再试"}
        records = _read_json(RECORDS_PATH) or []
        blocked = _deleted_urls()
        have = {(r.get("u") or "").strip() for r in records}
        rec_by_url = {(r.get("u") or "").strip(): r for r in records}
        added, skipped, cov_patched = 0, 0, 0
        for r in imported:
            if r["u"] in blocked:
                skipped += 1
                continue
            if r["u"] in have:
                skipped += 1
                # 已存在的记录也要补挂封面：上游同步可能因配额用尽跳过封面下载，
                # 老记录缺 cov_path；导入解出的封面图按同一链接哈希命名，正好补上。
                # 只补封面，不动其他字段（去重承诺：已有的不覆盖）。
                if r.get("cov_path"):
                    old = rec_by_url.get(r["u"])
                    if old is not None:
                        cur = old.get("cov_path") or ""
                        cur_ok = False
                        if cur:
                            fp = os.path.join(DATA_DIR, cur.lstrip("/").replace("/", os.sep))
                            cur_ok = os.path.exists(fp)
                        if not cur_ok:
                            old["cov_path"] = r["cov_path"]
                            cov_patched += 1
                continue
            records.append(r)
            have.add(r["u"])
            added += 1
        if not added and not cov_patched:
            return {"ok": True, "added": 0, "skipped": skipped, "cov_patched": 0,
                    "total": len(records),
                    "message": f"清单里 {skipped} 条全部已存在，封面也已是最新，没有需要更新的"}

        # 原子写 records.json（新增 + 给已有记录补挂封面，两种情况都要落盘）
        tmp = RECORDS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(records, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, RECORDS_PATH)

        # SQLite 全量重建（量大时比逐行插更稳，与同步流程同一函数）
        try:
            import fetch
            fetch.save_to_db(records, time.strftime("%Y-%m-%d %H:%M:%S"))
        except Exception as e:
            _slog(f"import-xlsx 数据库重建失败：{e}")

        # meta 统计重算（与手动添加同一套逻辑）
        try:
            from collections import Counter
            meta_p = os.path.join(DATA_DIR, "meta.json")
            meta = _read_json(meta_p) or {}
            cnt = Counter(r.get("b") or "未分类" for r in records)
            meta["total"] = len(records)
            meta["boards"] = [{"name": n, "count": c} for n, c in cnt.most_common()]
            tc = Counter()
            for r in records:
                parts = [x.strip() for x in (r.get("t") or "").replace("；", ";")
                         .replace("，", ";").replace("、", ";").split(";") if x.strip()]
                if not parts:
                    tc["未分类"] += 1
                for x in parts:
                    tc[x] += 1
            meta["tags"] = dict(tc.most_common(80))
            meta["fetched_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            mtmp = meta_p + ".tmp"
            with open(mtmp, "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(mtmp, meta_p)
        except Exception as e:
            _slog(f"import-xlsx meta 重算失败：{e}")

    _slog(f"Excel 导入：新增 {added}，跳过重复 {skipped}，补挂封面 {cov_patched}，"
          f"解包封面 {covers_restored} 张，总数 {len(records)}")
    msg = f"✓ 导入完成：新增 {added} 条"
    if skipped:
        msg += f"，跳过重复 {skipped} 条"
    if covers_restored:
        msg += f"，还原封面 {covers_restored} 张"
    if cov_patched:
        msg += f"，为已有记录补挂封面 {cov_patched} 条"
    return {"ok": True, "added": added, "skipped": skipped,
            "covers": covers_restored, "cov_patched": cov_patched,
            "total": len(records), "message": msg}


# ================= R2 云端备份（boto3 / S3 兼容） =================
# 只备份：records.json、covers/、user_edits.json + 一份 manifest.json。
# 不备份：resources.db（可由清单重建）、xlsx、用户上游配置、tg_*、日志、配额。
# 密钥默认来自 data/cloud_backup.json，环境变量仅作覆盖；不进仓库、不进镜像。
# 浏览器不直连云端，由本服务端收发。

R2_RECORDS = "records.json"
R2_EDITS = "user_edits.json"
R2_MANIFEST = "manifest.json"
R2_COVER_PREFIX = "covers/"
R2_CONFIG_PATH = os.path.join(DATA_DIR, "cloud_backup.json")
# 每次备份成功的时间记录（仅本地，用于页面显示“上次备份”；不参与上传，也不对外公开）。
R2_STATE_PATH = os.path.join(DATA_DIR, "cloud_backup_state.json")
_R2_BACKUP_LOCK = threading.Lock()


def _r2_state():
    """读本地备份记录；文件不存在或损坏时返回空字典。"""
    st = _read_json(R2_STATE_PATH)
    return st if isinstance(st, dict) else {}


def _r2_state_save(**fields):
    """记录最近一次成功备份的时间与数量。原子写入，失败只记日志不影响备份结果。"""
    st = _r2_state()
    st.update(fields)
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = R2_STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
        os.replace(tmp, R2_STATE_PATH)
    except Exception as e:
        _slog(f"备份时间记录写入失败：{e!r}")
    return st


def _r2_last_backup(remote=None):
    """上次成功备份时间：优先本地记录（不依赖网络），没有时退回云端清单时间。"""
    st = _r2_state()
    if st.get("last_success_at"):
        return {"at": st.get("last_success_at"),
                "count": st.get("last_count"),
                "covers": st.get("last_covers"),
                "runs": st.get("total_runs"),
                "source": "local"}
    if isinstance(remote, dict) and remote.get("exported_at"):
        return {"at": remote.get("exported_at"),
                "count": remote.get("count"),
                "covers": remote.get("covers"),
                "runs": None,
                "source": "cloud"}
    return None


def _r2_config():
    """读取云端备份配置；返回 (cfg, missing_list)。

    默认从本地独立文件 data/cloud_backup.json 读取，Windows 与 NAS 一致；
    同名环境变量可临时覆盖文件值。配置文件已在 .gitignore 中排除，不进仓库、
    不打进镜像，也不会被备份到云端。
    """
    saved = _read_json(R2_CONFIG_PATH)
    if not isinstance(saved, dict):
        saved = {}

    def setting(file_key, env_key, default=""):
        value = os.environ.get(env_key)
        if value is None or not str(value).strip():
            value = saved.get(file_key, default)
        return str(value).strip()

    cfg = {
        "account_id": setting("account_id", "R2_ACCOUNT_ID"),
        "access_key": setting("access_key_id", "R2_ACCESS_KEY_ID"),
        "secret_key": setting("secret_access_key", "R2_SECRET_ACCESS_KEY"),
        "bucket": setting("bucket", "R2_BUCKET"),
        "prefix": (setting("prefix", "R2_PREFIX", "panvault").strip("/") or "panvault"),
        "endpoint": setting("endpoint", "R2_ENDPOINT"),
        # 非 Cloudflare R2 的 S3 兼容服务（如 Backblaze B2）需填写对应区域名；
        # 留空时沿用 R2 的 "auto"。
        "region": (setting("region", "R2_REGION") or "auto"),
    }
    missing = [k for k in ("access_key", "secret_key", "bucket") if not cfg[k]]
    if not cfg["endpoint"] and cfg["account_id"]:
        cfg["endpoint"] = f"https://{cfg['account_id']}.r2.cloudflarestorage.com"
    if not cfg["endpoint"] and "endpoint" not in missing:
        missing.append("account_id")
    return cfg, missing


def _r2_client(cfg, quick=False):
    import boto3
    from botocore.config import Config as BotoConfig
    # 状态概览只做一次短超时查询，避免云端网络抖动拖住网页；
    # 真正的备份/恢复仍使用下面的完整重试策略。
    if quick:
        timeout_cfg = BotoConfig(
            retries={"max_attempts": 0, "mode": "standard"},
            connect_timeout=3,
            read_timeout=5,
            max_pool_connections=4,
        )
    else:
        timeout_cfg = BotoConfig(
            retries={"max_attempts": 8, "mode": "adaptive"},
            connect_timeout=15,
            read_timeout=60,
            max_pool_connections=4,
        )
    return boto3.client(
        "s3",
        endpoint_url=cfg["endpoint"],
        aws_access_key_id=cfg["access_key"],
        aws_secret_access_key=cfg["secret_key"],
        region_name=cfg["region"],
        config=timeout_cfg,
    )


def _r2_key(cfg, name):
    return f"{cfg['prefix']}/{name}"


def _r2_call(fn, *args, **kwargs):
    """对单个 S3 调用做应用层重试，吸收 SSL EOF / 连接重置等瞬时网络错误。

    boto3 自带的 retries 只覆盖部分可重试错误；对上传/下载流式 Body 时的
    SSLError、ConnectionError 需要在这里补一层，否则长城宽带等抖动环境下
    173 张封面传到一半就会整体失败。
    """
    import time as _t
    last = None
    for attempt in range(5):
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            name = type(e).__name__
            transient = ("SSLError", "ConnectionError", "ConnectTimeoutError",
                         "ReadTimeoutError", "EndpointConnectionError",
                         "IncompleteRead", "ConnectionClosedError")
            # botocore 把这些包成多种类型，用名字匹配兜底
            msg = str(e)
            is_net = any(t in name for t in transient) or any(
                s in msg for s in ("UNEXPECTED_EOF", "EOF occurred", "Connection reset",
                                   "timed out", "Connection aborted", "Broken pipe",
                                   "10054", "10060"))
            last = e
            if not is_net or attempt == 4:
                raise
            _t.sleep(1.5 * (attempt + 1))
    raise last


def _r2_get_bytes(s3, **kwargs):
    """下载整个对象，读取 Body 的过程也纳入瞬时网络错误重试。"""
    def download():
        obj = s3.get_object(**kwargs)
        body = obj["Body"]
        try:
            return body.read()
        finally:
            body.close()
    return _r2_call(download)


def _r2_local_covers():
    cdir = os.path.join(DATA_DIR, "covers")
    if not os.path.isdir(cdir):
        return cdir, []
    files = [fn for fn in os.listdir(cdir)
             if fn.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))]
    return cdir, files


def api_r2_status(d):
    """只读：本地与远端 R2 的版本/数量概览，供按钮提示用。"""
    cfg, missing = _r2_config()
    records = _read_json(RECORDS_PATH) or []
    _cdir, local_covers = _r2_local_covers()
    remote = None
    remote_error = False
    if not missing:
        obj = None
        try:
            s3 = _r2_client(cfg, quick=True)
            obj = s3.get_object(Bucket=cfg["bucket"], Key=_r2_key(cfg, R2_MANIFEST))
            remote = json.loads(obj["Body"].read().decode("utf-8"))
        except Exception:
            # 网络失败与“从未备份”必须区分，前端不能因此误报没有云端备份。
            remote_error = True
        finally:
            if obj is not None:
                obj["Body"].close()
    return {
        "ok": True,
        "configured": not missing,
        "missing": missing,
        "local": {"count": len(records), "covers": len(local_covers),
                  "mtime": _mtime(RECORDS_PATH)},
        "remote": remote,
        "remote_error": remote_error,
        "last_backup": _r2_last_backup(remote),
        # 仅用于页面展示备份去向，不包含任何密钥。
        "destination": {"endpoint": cfg["endpoint"], "bucket": cfg["bucket"],
                        "prefix": cfg["prefix"]},
    }


def api_r2_backup(d):
    """备份清单 + 封面 + 编辑层；封面按内容增量上传，相同文件不重传。

    每点一次就完整跑一次；上一次还没结束就直接拒绝，避免两次上传互相覆盖。
    Pro 完整版特权：未授权返回 pro_required。
    """
    gate = _pro_gate("r2_backup")
    if gate:
        return gate
    cfg, missing = _r2_config()
    if missing:
        return {"ok": False, "configured": False,
                "message": "云端备份未配置：请检查 data/cloud_backup.json，缺少 " + "、".join(missing)}
    if not _R2_BACKUP_LOCK.acquire(blocking=False):
        return {"ok": False, "configured": True,
                "message": "上一次云端备份还在进行中，请等它完成后再点"}
    try:
        return _r2_backup_run(cfg)
    finally:
        _R2_BACKUP_LOCK.release()


def _r2_backup_run(cfg):
    records = _read_json(RECORDS_PATH) or []
    edits = _read_json(USER_EDITS_PATH) or {}
    if not isinstance(edits, dict):
        edits = {}
    cdir, local_covers = _r2_local_covers()
    local_set = set(local_covers)

    try:
        s3 = _r2_client(cfg)

        records_bytes = json.dumps(records, ensure_ascii=False,
                                   separators=(",", ":")).encode("utf-8")
        _r2_call(s3.put_object, Bucket=cfg["bucket"], Key=_r2_key(cfg, R2_RECORDS),
                      Body=records_bytes, ContentType="application/json")
        edits_bytes = json.dumps(edits, ensure_ascii=False,
                                 indent=1).encode("utf-8")
        _r2_call(s3.put_object, Bucket=cfg["bucket"], Key=_r2_key(cfg, R2_EDITS),
                      Body=edits_bytes, ContentType="application/json")

        cover_prefix = _r2_key(cfg, R2_COVER_PREFIX)
        remote_covers = {}
        paginator = s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=cfg["bucket"], Prefix=cover_prefix):
            for obj in page.get("Contents", []):
                fn = obj["Key"][len(cover_prefix):]
                if fn:
                    remote_covers[fn] = obj

        import hashlib
        uploaded = unchanged = 0
        for fn in local_covers:
            # 读成 bytes：既便于重试，也能计算内容指纹。
            with open(os.path.join(cdir, fn), "rb") as f:
                data = f.read()
            remote = remote_covers.get(fn)
            etag = (remote.get("ETag") or "").strip('"') if remote else ""
            # 本功能一律用 put_object 上传完整小文件，B2 返回的 ETag 是内容 MD5。
            # 文件名相同且大小、MD5 都相同，说明内容没变，不再上传几十 MB 旧封面。
            if (remote and remote.get("Size") == len(data)
                    and etag == hashlib.md5(data).hexdigest()):
                unchanged += 1
                continue
            _r2_call(s3.put_object, Bucket=cfg["bucket"], Key=cover_prefix + fn, Body=data)
            uploaded += 1

        pruned = 0
        for fn in set(remote_covers) - local_set:
            _r2_call(s3.delete_object, Bucket=cfg["bucket"], Key=cover_prefix + fn)
            pruned += 1

        manifest = {
            "version": (_read_json(os.path.join(BASE_DIR, "version.json")) or {}).get("version", "unknown"),
            "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "local_ts": time.time(),
            "count": len(records),
            "covers": len(local_covers),
            "edits": len(edits),
            "records_sha1": hashlib.sha1(records_bytes).hexdigest(),
        }
        _r2_call(s3.put_object, Bucket=cfg["bucket"], Key=_r2_key(cfg, R2_MANIFEST),
                      Body=json.dumps(manifest, ensure_ascii=False,
                                      indent=1).encode("utf-8"),
                      ContentType="application/json")
    except Exception as e:
        _slog(f"R2 备份失败：{e}")
        return {"ok": False, "configured": True, "message": f"备份到云端失败：{e}"}

    _slog(f"R2 备份完成：清单 {len(records)}，新传封面 {uploaded}，"
          f"相同跳过 {unchanged}，清理旧封面 {pruned}，编辑 {len(edits)}")
    # 记录本次成功时间，页面据此显示“上次备份”，不依赖再次联网查询云端。
    prev_runs = _r2_state().get("total_runs") or 0
    _r2_state_save(last_success_at=manifest["exported_at"],
                   last_ts=manifest["local_ts"],
                   last_count=len(records),
                   last_covers=len(local_covers),
                   last_uploaded=uploaded,
                   last_unchanged=unchanged,
                   total_runs=prev_runs + 1)
    msg = (f"✓ 已备份到云端：清单 {len(records)} 条，"
           f"新传封面 {uploaded} 张，相同封面跳过 {unchanged} 张")
    if pruned:
        msg += f"，清理旧封面 {pruned} 张"
    return {"ok": True, "configured": True, "count": len(records),
            "covers": uploaded, "unchanged": unchanged, "pruned": pruned,
            "edits": len(edits), "total_covers": len(local_covers),
            "exported_at": manifest["exported_at"], "message": msg,
            "last_backup": _r2_last_backup()}


def api_r2_restore(d):
    """从 R2 拉取最近一次备份，按链接合并去重：已有不动，没有的还原。
    Pro 完整版特权：未授权返回 pro_required。
    """
    gate = _pro_gate("r2_restore")
    if gate:
        return gate
    cfg, missing = _r2_config()
    if missing:
        return {"ok": False, "configured": False,
                "message": "云端备份未配置：请检查 data/cloud_backup.json，缺少 " + "、".join(missing)}
    if _sync["running"] or _fetch_lock_busy():
        return {"ok": False, "message": "同步/抓取任务运行中，请等完成后再恢复"}

    try:
        s3 = _r2_client(cfg)
        try:
            manifest = json.loads(_r2_get_bytes(
                s3, Bucket=cfg["bucket"], Key=_r2_key(cfg, R2_MANIFEST)
            ).decode("utf-8"))
        except Exception:
            return {"ok": False, "configured": True,
                    "message": "云端还没有备份（缺少 manifest），请先备份一次"}
        remote_records = json.loads(_r2_get_bytes(
            s3, Bucket=cfg["bucket"], Key=_r2_key(cfg, R2_RECORDS)
        ).decode("utf-8"))
        if not isinstance(remote_records, list):
            return {"ok": False, "message": "云端清单格式异常，无法恢复"}
        try:
            remote_edits = json.loads(_r2_get_bytes(
                s3, Bucket=cfg["bucket"], Key=_r2_key(cfg, R2_EDITS)
            ).decode("utf-8")) or {}
        except Exception:
            remote_edits = {}
        if not isinstance(remote_edits, dict):
            remote_edits = {}
    except Exception as e:
        _slog(f"R2 恢复拉取失败：{e}")
        return {"ok": False, "configured": True, "message": f"从云端拉取失败：{e}"}

    with _add_lock:
        records = _read_json(RECORDS_PATH) or []
        have = {(r.get("u") or "").strip() for r in records}
        rec_by_url = {(r.get("u") or "").strip(): r for r in records}
        added = skipped = cov_patched = 0
        cdir, _ = _r2_local_covers()
        os.makedirs(cdir, exist_ok=True)

        # 无链接记录无法按 URL 去重，改用完整内容指纹和出现次数合并；
        # 这样空目录能全部还原，重复恢复也不会反复添加。
        blank_existing = {}
        for old in records:
            if not (old.get("u") or "").strip():
                key = json.dumps(old, ensure_ascii=False, sort_keys=True,
                                 separators=(",", ":"))
                blank_existing[key] = blank_existing.get(key, 0) + 1

        cover_prefix = _r2_key(cfg, R2_COVER_PREFIX)
        remote_cover_files = set()
        try:
            paginator = s3.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=cfg["bucket"], Prefix=cover_prefix):
                for o in page.get("Contents", []):
                    fn = o["Key"][len(cover_prefix):]
                    if fn:
                        remote_cover_files.add(fn)
        except Exception:
            remote_cover_files = set()

        restored_covers = 0
        for fn in remote_cover_files:
            local_path = os.path.join(cdir, fn)
            if not os.path.exists(local_path):
                try:
                    data = _r2_get_bytes(s3, Bucket=cfg["bucket"], Key=cover_prefix + fn)
                    with open(local_path, "wb") as f:
                        f.write(data)
                    restored_covers += 1
                except Exception:
                    continue

        blocked = _deleted_urls()
        for r in remote_records:
            u = (r.get("u") or "").strip()
            if u in blocked:
                skipped += 1
                continue
            if not u:
                key = json.dumps(r, ensure_ascii=False, sort_keys=True,
                                 separators=(",", ":"))
                if blank_existing.get(key, 0) > 0:
                    blank_existing[key] -= 1
                    skipped += 1
                    continue
                records.append(r)
                added += 1
                continue
            if u in have:
                skipped += 1
                old = rec_by_url.get(u)
                if old is not None:
                    cur = old.get("cov_path") or ""
                    cur_ok = bool(cur) and os.path.exists(
                        os.path.join(DATA_DIR, cur.lstrip("/").replace("/", os.sep)))
                    if not cur_ok and r.get("cov_path"):
                        fn = os.path.basename(r["cov_path"])
                        if fn and os.path.exists(os.path.join(cdir, fn)):
                            old["cov_path"] = r["cov_path"]
                            cov_patched += 1
                continue
            records.append(r)
            have.add(u)
            added += 1

        # 合并编辑层：本地已有键不被远端覆盖（保护本机手动修改）
        local_edits = _read_json(USER_EDITS_PATH) or {}
        if not isinstance(local_edits, dict):
            local_edits = {}
        merged_edits = dict(local_edits)
        edits_merged = 0
        for u, e in remote_edits.items():
            if u and u not in merged_edits:
                merged_edits[u] = e
                edits_merged += 1

        # 原子写 records.json / user_edits.json
        tmp = RECORDS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(records, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, RECORDS_PATH)
        etmp = USER_EDITS_PATH + ".tmp"
        with open(etmp, "w", encoding="utf-8") as f:
            json.dump(merged_edits, f, ensure_ascii=False, indent=1)
        os.replace(etmp, USER_EDITS_PATH)

        # SQLite 全量重建 + meta 统计重算（与导入还原同一套逻辑）
        try:
            import fetch
            fetch.save_to_db(records, time.strftime("%Y-%m-%d %H:%M:%S"))
        except Exception as e:
            _slog(f"R2 恢复 DB 重建失败：{e}")
        try:
            from collections import Counter
            meta_p = os.path.join(DATA_DIR, "meta.json")
            meta = _read_json(meta_p) or {}
            cnt = Counter(r.get("b") or "未分类" for r in records)
            meta["total"] = len(records)
            meta["boards"] = [{"name": n, "count": c} for n, c in cnt.most_common()]
            tc = Counter()
            for r in records:
                parts = [x.strip() for x in (r.get("t") or "").replace("；", ";")
                         .replace("，", ";").replace("、", ";").split(";") if x.strip()]
                if not parts:
                    tc["未分类"] += 1
                for x in parts:
                    tc[x] += 1
            meta["tags"] = dict(tc.most_common(80))
            meta["fetched_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            mtmp = meta_p + ".tmp"
            with open(mtmp, "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(mtmp, meta_p)
        except Exception as e:
            _slog(f"R2 恢复 meta 重算失败：{e}")

    msg = f"✓ 从云端恢复完成：新增 {added} 条"
    if skipped:
        msg += f"，跳过已有 {skipped} 条"
    if restored_covers:
        msg += f"，还原封面 {restored_covers} 张"
    if cov_patched:
        msg += f"，补挂封面 {cov_patched} 条"
    if edits_merged:
        msg += f"，合并编辑 {edits_merged} 条"
    return {"ok": True, "added": added, "skipped": skipped,
            "covers": restored_covers, "cov_patched": cov_patched,
            "edits": edits_merged, "total": len(records), "message": msg}


def api_check_link(d):
    """网盘链接有效性检测（尽力而为）。

    各网盘对未登录访问的反爬策略不同，无法 100% 判定，返回三档：
      valid   —— 页面明确出现分享内容特征（提取码输入、文件列表等）
      invalid —— 页面明确出现失效特征（取消分享/链接不存在/已过期等）
      unknown —— 可达但无法判定（JS 渲染/反爬），给出人工确认建议
    """
    import urllib.request
    import urllib.error

    # 免费版链接检测限流：单次最多 5 条（60 秒窗口），Pro 版无限制全库巡检
    if not _pro_active():
        now = time.time()
        _FREE_CHECK_TS[:] = [t for t in _FREE_CHECK_TS if now - t < 60]
        if len(_FREE_CHECK_TS) >= FREE_CHECK_LIMIT:
            return {"ok": False, "pro_required": True, "status": "unknown",
                    "message": "免费版单次最多检测 5 条，解锁 Pro 完整版可无限制全库巡检"}
        _FREE_CHECK_TS.append(now)

    u = (d.get("u") or "").strip()
    if not u or not re.match(r"^https?://", u, re.I):
        return {"ok": False, "status": "unknown", "message": "链接为空或不是 http(s) 链接"}

    body, final_url, code = b"", u, 0
    try:
        req = urllib.request.Request(u, headers={
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/131.0.0.0 Safari/537.36"),
            "Accept-Language": "zh-CN,zh;q=0.9",
        })
        with urllib.request.urlopen(req, timeout=15) as resp:
            code = resp.getcode()
            final_url = resp.geturl()
            body = resp.read(200_000)
    except urllib.error.HTTPError as e:
        code = e.code
        try:
            body = e.read(200_000)
        except Exception:
            pass
    except Exception as e:
        return {"ok": True, "status": "unknown",
                "http": 0,
                "message": f"无法访问（{type(e).__name__}）：可能是网络问题，请直接点「打开」人工确认"}

    text = body.decode("utf-8", "replace")
    low = text.lower()

    # 失效特征：各网盘失效页的常见文案
    invalid_kw = ("已被取消", "已取消分享", "链接不存在", "链接已失效", "分享已失效",
                  "已经失效", "分享不存在", "分享已过期", "已被删除", "文件不存在",
                  "页面不存在", "链接错误", "分享的文件已经被取消", "你访问的页面不存在")
    if any(k in text for k in invalid_kw):
        return {"ok": True, "status": "invalid", "http": code,
                "message": "✗ 疑似失效：页面提示分享已取消/不存在（也可能被网盘风控误判，可人工打开复核）"}

    # 有效特征：提取码输入框、文件列表、转存按钮等
    valid_kw = ("提取码", "访问码", "输入密码", "保存到网盘", "转存", "文件列表",
                "file-list", "share-list", "pwd-input", "访问页面")
    if any(k in text or k in low for k in valid_kw):
        return {"ok": True, "status": "valid", "http": code,
                "message": "✓ 有效：页面出现分享内容特征（提取码输入/文件列表）"}

    # 平台 JS 渲染类（夸克/阿里等首屏是脚本壳）只能判断可达性
    if code == 200:
        return {"ok": True, "status": "unknown", "http": code,
                "message": "？可达但无法自动确认（页面由脚本渲染）：建议点「打开」人工看一眼"}
    if code in (403, 404, 410):
        return {"ok": True, "status": "invalid", "http": code,
                "message": f"✗ 疑似失效：服务器返回 {code}"}
    return {"ok": True, "status": "unknown", "http": code,
            "message": f"？无法判定（HTTP {code}）：建议点「打开」人工确认"}


# ================= 电报采集管理（界面内登录 / 选群 / 采集，不用跑 py） =================
# 凭据仍然只在本地：api_id/api_hash 写 data/tg_config.json（已 gitignore），
# 登录态存 data/tg_session。界面流程：填 api_id/api_hash → 手机号 → 验证码
# （→ 两步验证密码）→ 拉取全部群组/频道列表 → 勾选要采集的 → 开始采集。
# 采集结果并入 data/tg_links.json，完成后自动触发一次「同步上游」入库。

TG_CFG_PATH = os.path.join(DATA_DIR, "tg_config.json")
USER_EDITS_PATH = os.path.join(DATA_DIR, "user_edits.json")   # 界面手动编辑覆盖层


def _deleted_urls():
    """永久删除（屏蔽）的链接集合：由编辑弹窗写入 user_edits.json 的 deleted 标记。"""
    edits = _read_json(USER_EDITS_PATH) or {}
    if not isinstance(edits, dict):
        return set()
    return {u.strip() for u, e in edits.items()
            if isinstance(u, str) and isinstance(e, dict) and e.get("deleted")}
TG_SESS_PATH = os.path.join(DATA_DIR, "tg_session")
TG_OUT_PATH = os.path.join(DATA_DIR, "tg_links.json")

_tg_client = None                 # Telethon 客户端（跑在专用 asyncio 线程里）
_tg_loop = None
_tg_lock = threading.RLock()
_tg_phone = ""                    # 登录中间态：待验证的手机号
_tg_state = {"phase": "idle", "detail": "未配置"}
# phase: idle 未配置 | setup 已存凭据未登录 | wait-code 等验证码 |
#        wait-2fa 等两步验证密码 | ready 已登录可用 | collecting 采集中 |
#        error 出错（detail 说明）


def _tg_start_loop():
    """Telethon 是 asyncio 库：在专用线程里跑一个事件循环，HTTP 线程
    通过 run_coroutine_threadsafe 提交任务，互不阻塞。"""
    global _tg_loop
    def _run():
        global _tg_loop
        _tg_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(_tg_loop)
        _tg_loop.run_forever()
    threading.Thread(target=_run, daemon=True, name="tg-loop").start()
    for _ in range(60):
        if _tg_loop is not None and _tg_loop.is_running():
            return
        time.sleep(0.05)


def _tg_call(coro, timeout=90):
    _tg_start_loop()
    return asyncio.run_coroutine_threadsafe(coro, _tg_loop).result(timeout)


def _tg_read_cfg():
    try:
        with open(TG_CFG_PATH, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _tg_write_cfg(cfg):
    tmp = TG_CFG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, TG_CFG_PATH)


async def _tg_connect(cfg):
    """创建/复用客户端并连接。返回 True=已登录可用，False=未登录。"""
    global _tg_client
    from telethon import TelegramClient
    if _tg_client is not None:
        try:
            if _tg_client.is_connected() and await _tg_client.is_user_authorized():
                return True
            await _tg_client.disconnect()
        except Exception:
            pass
        _tg_client = None
    kw = {"session": TG_SESS_PATH,
          "api_id": int(cfg["api_id"]), "api_hash": str(cfg["api_hash"])}
    if cfg.get("proxy"):
        kw["proxy"] = cfg["proxy"]
    _tg_client = TelegramClient(**kw)
    await _tg_client.connect()
    return bool(await _tg_client.is_user_authorized())


async def _tg_send_code(phone):
    global _tg_phone
    s = await _tg_client.send_code_request(phone)
    _tg_phone = phone
    return {"phone_code_hash": getattr(s, "phone_code_hash", "")}


async def _tg_sign_in(code):
    """验证码登录；需要两步验证时抛 SessionPasswordNeededError 由调用方转 wait-2fa。"""
    me = await _tg_client.sign_in(phone=_tg_phone, code=(code or "").strip())
    return me


async def _tg_sign_in_2fa(password):
    return await _tg_client.sign_in(password=(password or ""))


async def _tg_dialogs():
    """拉取所有群组/频道（供界面勾选采集范围）。"""
    out = []
    async for d in _tg_client.iter_dialogs(limit=300):
        e = d.entity
        title = (getattr(e, "title", None) or getattr(e, "username", None) or "?")
        if not (d.is_group or d.is_channel):
            continue
        out.append({
            "id": d.id,
            "title": title,
            "username": ("@" + e.username) if getattr(e, "username", None) else "",
            "members": getattr(e, "participants_count", None) or 0,
        })
    return out


async def _tg_collect():
    """按配置逐群采集 → 合并写入 tg_links.json（与 tg_fetch.py 同一产物）。"""
    import tg_fetch as tgf
    cfg = _tg_read_cfg()
    groups = cfg.get("groups") or []
    limit = cfg.get("limit")
    # 读旧结果：历史消息可能滚出 limit 窗口，旧的必须保留
    old = []
    if os.path.exists(TG_OUT_PATH):
        try:
            with open(TG_OUT_PATH, "r", encoding="utf-8") as f:
                old = json.load(f) or []
        except Exception:
            old = []
    seen = {(r.get("u") or "").strip().rstrip("/").lower() for r in old}
    new_recs, fails = [], []
    for gi, g in enumerate(groups, 1):
        gt = (g.get("title") if isinstance(g, dict) else str(g)) or str(g)
        _tg_state["progress"] = f"群组 {gi}/{len(groups)}：{gt}"
        peer = g.get("username") or g.get("id") if isinstance(g, dict) else g
        if not peer:
            peer = g
        n0 = len(new_recs)
        try:
            async for message in _tg_client.iter_messages(peer, limit=limit):
                if not message.text:
                    continue
                from datetime import timedelta, timezone as _tz
                d = message.date.astimezone(_tz(timedelta(hours=8)))
                for r in tgf.msg_to_records(message.text, d.strftime("%Y-%m-%d"),
                                            message=message):
                    k = (r.get("u") or "").strip().rstrip("/").lower()
                    if k and k not in seen:
                        seen.add(k)
                        new_recs.append(r)
        except Exception as e:
            fails.append(f"{gt}: {e}")
        _tg_state["detail"] = (f"已提取 {len(new_recs)} 条"
                               + (f"（群组 {gi}/{len(groups)}）" if len(groups) > 1 else ""))
    tmp = TG_OUT_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(old + new_recs, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, TG_OUT_PATH)
    return {"new": len(new_recs), "total": len(old) + len(new_recs), "fails": fails}


def _tg_status_view():
    cfg = _tg_read_cfg()
    st = dict(_tg_state)
    st["has_config"] = bool(cfg.get("api_id") and cfg.get("api_hash"))
    st["groups"] = cfg.get("groups") or []
    st["limit"] = cfg.get("limit")
    return st


def api_tg(d):
    """电报采集统一入口：action 分发（配置/登录/列表/采集），全部 POST。"""
    act = (d.get("action") or "").strip()
    with _tg_lock:
        st = _tg_state
        # ---- 状态查询随时可进，不占锁的互斥含义 ----
        if act == "status":
            return {"ok": True, **_tg_status_view()}
        try:
            from telethon import errors  # noqa: F401
            has_lib = True
        except Exception:
            has_lib = False
        if not has_lib:
            st["phase"], st["detail"] = "error", "服务器缺 telethon：在项目目录运行 pip install telethon 后重启服务"
            return {"ok": False, "message": st["detail"], **_tg_status_view()}

        if act == "config":
            # 保存 api_id/api_hash（只写本地 gitignore 文件）并尝试连接
            try:
                api_id = int(str(d.get("api_id") or "").strip())
                api_hash = str(d.get("api_hash") or "").strip()
            except ValueError:
                return {"ok": False, "message": "api_id 必须是数字"}
            if not api_id or not api_hash:
                return {"ok": False, "message": "api_id 和 api_hash 都必填"}
            cfg = _tg_read_cfg()
            cfg.update({"api_id": api_id, "api_hash": api_hash})
            if (d.get("proxy") or "").strip():
                cfg["proxy"] = d["proxy"]
            _tg_write_cfg(cfg)
            ok = _tg_call(_tg_connect(cfg), timeout=60)
            if ok:
                st["phase"], st["detail"] = "ready", "已登录（本地登录态有效）"
                return {"ok": True, "message": "已连接并登录", **_tg_status_view()}
            st["phase"], st["detail"] = "setup", "凭据已保存，需要手机号登录"
            return {"ok": True, "message": "凭据已保存，请输入手机号登录", **_tg_status_view()}

        if act == "phone":
            phone = (d.get("phone") or "").strip()
            if not phone:
                return {"ok": False, "message": "手机号必填（国际格式如 +8613…）"}
            cfg = _tg_read_cfg()
            if not cfg.get("api_id"):
                return {"ok": False, "message": "请先保存 api_id / api_hash"}
            _tg_call(_tg_connect(cfg), timeout=60)
            _tg_call(_tg_send_code(phone), timeout=60)
            st["phase"], st["detail"] = "wait-code", f"验证码已发送到 {phone}（Telegram 应用内查看）"
            return {"ok": True, "message": st["detail"], **_tg_status_view()}

        if act == "code":
            code = (d.get("code") or "").strip()
            try:
                _tg_call(_tg_sign_in(code), timeout=60)
            except Exception as e:
                from telethon import errors as _tge
                if isinstance(e, _tge.SessionPasswordNeededError):
                    st["phase"], st["detail"] = "wait-2fa", "该账号开启了两步验证，请输入 Telegram 密码"
                    return {"ok": True, "need_2fa": True, "message": st["detail"], **_tg_status_view()}
                st["phase"], st["detail"] = "setup", f"验证码登录失败：{e}"
                return {"ok": False, "message": st["detail"], **_tg_status_view()}
            st["phase"], st["detail"] = "ready", "登录成功"
            return {"ok": True, "message": "登录成功", **_tg_status_view()}

        if act == "password":
            try:
                _tg_call(_tg_sign_in_2fa(d.get("password") or ""), timeout=60)
            except Exception as e:
                st["phase"], st["detail"] = "wait-2fa", f"密码验证失败：{e}"
                return {"ok": False, "message": st["detail"], **_tg_status_view()}
            st["phase"], st["detail"] = "ready", "登录成功"
            return {"ok": True, "message": "登录成功", **_tg_status_view()}

        if act == "dialogs":
            if st["phase"] not in ("ready", "collecting"):
                return {"ok": False, "message": "还没登录：请先完成登录", **_tg_status_view()}
            cfg = _tg_read_cfg()
            if not _tg_call(_tg_connect(cfg), timeout=60):
                st["phase"], st["detail"] = "setup", "登录态失效，请重新登录"
                return {"ok": False, "message": "登录态失效，请重新登录", **_tg_status_view()}
            dl = _tg_call(_tg_dialogs(), timeout=180)
            return {"ok": True, "dialogs": dl, **_tg_status_view()}

        if act == "save":
            # 保存勾选的分组 + 采集条数；不动登录态
            groups = d.get("groups") or []
            if isinstance(groups, list) and groups and not isinstance(groups[0], dict):
                return {"ok": False, "message": "groups 格式不对"}
            cfg = _tg_read_cfg()
            cfg["groups"] = groups
            cfg["limit"] = None if d.get("limit") in (None, "", "all") \
                else max(1, int(d.get("limit")))
            _tg_write_cfg(cfg)
            return {"ok": True, "message": f"已保存 {len(groups)} 个群组（limit={cfg['limit']}）",
                    **_tg_status_view()}

        if act == "collect":
            if st["phase"] == "collecting":
                return {"ok": False, "message": "采集已在进行中", **_tg_status_view()}
            cfg = _tg_read_cfg()
            if not cfg.get("groups"):
                return {"ok": False, "message": "先勾选要采集的群组并保存", **_tg_status_view()}
            if not _tg_call(_tg_connect(cfg), timeout=60):
                st["phase"], st["detail"] = "setup", "登录态失效，请重新登录"
                return {"ok": False, "message": "登录态失效，请重新登录", **_tg_status_view()}

            def _run_collect():
                st["phase"], st["detail"], st["progress"] = "collecting", "开始采集…", ""
                try:
                    r = _tg_call(_tg_collect(), timeout=7200)
                    st["phase"] = "ready"
                    detail = (f"采集完成：新增 {r['new']} 条，累计 {r['total']} 条 → tg_links.json；"
                              "正在自动同步入库…")
                    if r["fails"]:
                        detail += f"（{len(r['fails'])} 个群失败）"
                    st["detail"] = detail
                    _slog(f"[电报1] {detail}")
                    if r["new"] > 0:
                        start_sync("all")     # 采到新链接 → 自动同步入库
                except Exception as e:
                    st["phase"], st["detail"] = "ready", f"采集失败：{e}"
                    _slog(f"[电报1] 采集失败：{e}")
            threading.Thread(target=_run_collect, daemon=True).start()
            return {"ok": True, "message": "采集已开始（后台运行，可关弹窗）", **_tg_status_view()}

        return {"ok": False, "message": f"未知 action：{act}", **_tg_status_view()}


# ---- 内置定时任务：东八区（Asia/Shanghai）凌晨 03:00~04:00 静默执行 ----
# 启动时不联网、不抓取、不备份；每天仅在固定窗口执行，避免打开页面时抢占网络与配额。
AUTO_TZ = timezone(timedelta(hours=8))      # 东八区固定偏移（无需容器安装 tzdata）
AUTO_SYNC_HHMM = (3, 0)                     # 每天 03:00 自动同步上游
AUTO_BACKUP_HHMM = (3, 5)                   # 同步结束后（约 03:05 起）自动备份到云端（只备份，绝不自动恢复）
AUTO_INTERVAL_HOURS = 24                    # 自动同步最小间隔（跨重启防重复）
AUTO_DAILY_SRC = "recent"                   # 每天自动同步所有已启用的自定义上游源
AUTO_FULL_INTERVAL_DAYS = 7                 # 每 7 天执行一次完整同步（兼容旧计时文件）
AUTO_LAST_PATH = os.path.join(DATA_DIR, "_last_auto_sync")     # 上次自动同步时间戳
AUTO_FULL_PATH = os.path.join(DATA_DIR, "_last_full_ok")       # 上次资料归档全量成功（fetch.py 记账）
AUTO_BACKUP_DAY_PATH = os.path.join(DATA_DIR, "_last_auto_backup")  # 上次自动备份日期（东八区 YYYY-MM-DD）
AUTO_BACKUP_SWITCH_PATH = os.path.join(DATA_DIR, "_r2_auto_switch.json")  # Pro 定时自动云端备份开关
FREE_BATCH_LIMIT = 3        # 免费版批量导入单次上限
FREE_CHECK_LIMIT = 5        # 免费版链接检测单次上限
_FREE_CHECK_TS = []         # 免费版链接检测 60 秒滑动窗口


def _cst_now():
    """当前东八区时间。"""
    return datetime.now(AUTO_TZ)


def _read_ts(path):
    """读时间戳文件（不存在/损坏返回 0.0）。"""
    try:
        with open(path) as f:
            return float(f.read().strip())
    except Exception:
        return 0.0


def _read_last_auto():
    try:
        with open(AUTO_LAST_PATH) as f:
            return float(f.read().strip())
    except Exception:
        return 0.0


def _write_last_auto():
    """开始自动抓取前先记账：服务重启也不会在 24h 内重复跑。"""
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(AUTO_LAST_PATH, "w") as f:
            f.write(str(time.time()))
    except Exception:
        pass


def _read_auto_backup_day():
    try:
        with open(AUTO_BACKUP_DAY_PATH) as f:
            return f.read().strip()
    except Exception:
        return ""


def _write_auto_backup_day(day):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(AUTO_BACKUP_DAY_PATH, "w") as f:
            f.write(day)
    except Exception:
        pass


def _auto_sync_once():
    """03:00 窗口：同步所有已启用的自定义上游源（未配置时跳过）。"""
    if time.time() - _read_last_auto() < AUTO_INTERVAL_HOURS * 3600:
        _slog("定时抓取跳过：24 小时内已自动同步过")
        return
    with _sync_lock:
        busy = _sync["running"]
    if busy:
        _slog("定时抓取跳过：已有同步在跑")
        return
    full_days = (time.time() - _read_ts(AUTO_FULL_PATH)) / 86400
    src = "kingshan1" if full_days >= AUTO_FULL_INTERVAL_DAYS else AUTO_DAILY_SRC
    _slog(f"定时抓取开始（{src}：{'资料归档全量' if src == 'kingshan1' else '仅最近更新'}）")
    _write_last_auto()   # 先记账再跑，卡死/重启也不会重复
    try:
        r = start_sync(src)
        if r == "busy":
            _slog("定时抓取跳过：已有同步在跑")
    except Exception as e:
        _slog(f"定时抓取启动失败 {e!r}")


def _auto_backup_once():
    """03:05 起：Pro 已开启定时自动备份且授权有效时，静默备份到云端；绝不自动恢复。"""
    if not _r2_auto_enabled() or not _pro_active():
        _slog("定时云端备份跳过：未开启或 Pro 授权无效")
        return
    day = _cst_now().strftime("%Y-%m-%d")
    if _read_auto_backup_day() == day:
        return
    cfg, missing = _r2_config()
    if missing:
        _slog("定时云端备份跳过：data/cloud_backup.json 未配置或未填全 " + "、".join(missing))
        return
    _write_auto_backup_day(day)
    try:
        res = api_r2_backup({})
        _slog(("定时云端备份完成：" if res.get("ok") else "定时云端备份失败：")
              + (res.get("message") or ""))
    except Exception as e:
        _slog(f"定时云端备份异常 {e!r}")


def auto_loop():
    """定时线程：严格按东八区（北京时间，UTC+8）每天凌晨 03:00 执行一次增量同步；
    同步结束后（约 03:05 起）执行当日云端备份（仅 Pro 开启且配置齐全时生效）。
    其余时间静默等待；启动服务或刷新页面绝不触发同步/备份，不消耗任何接口额度。
    手动同步与手动恢复随时可用、不受影响。
    """
    _slog("定时任务已启动（严格东八区 UTC+8）：每天凌晨 03:00 自动同步一次已启用的上游源，"
          "同步结束后自动备份到云端；启动与刷新页面绝不触发同步/备份，启动时不联网")
    while True:
        now = _cst_now()
        # 按北京时间精准计算距下一个 03:00:00 的秒数
        sync_at = now.replace(hour=AUTO_SYNC_HHMM[0], minute=AUTO_SYNC_HHMM[1],
                              second=0, microsecond=0)
        if sync_at <= now:
            sync_at += timedelta(days=1)
        time.sleep((sync_at - now).total_seconds() + 1)   # 越过整点 1 秒，避免边界抖动
        # 03:00：增量同步所有已启用源（24 小时记账防跨重启重复执行）
        _auto_sync_once()
        # 03:05 起：等同步真正跑完后执行当日云端备份（当日记账，一天最多一次）
        while True:
            with _sync_lock:
                busy = _sync["running"]
            if not busy:
                break
            time.sleep(20)
        _auto_backup_once()


# ==================== v3.2.0 一机一码设备绑定 + 四档商业授权 ====================
SECRET_SALT = "PanVault_Pro_Salt_2026"
PAY_SUBDOMAIN = "panvault-pay"
PAY_API_BASE = f"https://{PAY_SUBDOMAIN}.pages.dev"
MACHINE_ID_PATH = os.path.join(DATA_DIR, ".machine_id")
LICENSE_PATH = os.path.join(DATA_DIR, "pro_license.json")
PRO_TIERS = {
    "PV7D":   {"label": "Pro 周卡", "days": 7,    "price": "¥5.9"},
    "PV30D":  {"label": "Pro 月卡", "days": 30,   "price": "¥14.9"},
    "PV365D": {"label": "Pro 年卡", "days": 365,  "price": "¥39.9"},
    "PVMAX":  {"label": "终身版 MAX", "days": None, "price": "¥69.9"},
}
DESKTOP_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
_MID_RE = re.compile(r"^PVM-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}$")
_CODE_RE = re.compile(r"^(PV7D|PV30D|PV365D|PVMAX)-([0-9A-Z]{4})-([0-9A-Z]{4})-([0-9A-Z]{4})$")


def _win_hw_uuid():
    """Windows 取主板/系统 UUID；失败退回网卡 MAC。"""
    cmds = [
        ["wmic", "csproduct", "get", "uuid"],
        ["powershell", "-NoProfile", "-Command",
         "(Get-CimInstance Win32_ComputerSystemProduct).UUID"],
    ]
    for cmd in cmds:
        try:
            out = subprocess.run(
                cmd, capture_output=True, text=True, timeout=6,
                creationflags=CREATE_NO_WINDOW,
            )
            txt = (out.stdout or "").strip()
            for line in txt.splitlines():
                line = line.strip()
                if re.fullmatch(r"[0-9A-Fa-f-]{36}", line):
                    return line
        except Exception:
            continue
    return f"mac-{uuid.getnode():012x}"


def get_machine_id():
    """一机一码设备指纹：持久化在 data/.machine_id，Windows/Docker 均稳定。

    优先读取已持久化的设备码（容器挂载 data/ 后重启、升级都不变）；
    只有文件不存在时才生成一次并永久写入，避免重装/升级导致设备码漂移。
    """
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        if os.path.isfile(MACHINE_ID_PATH):
            with open(MACHINE_ID_PATH, "r", encoding="utf-8") as f:
                existing = f.read().strip().upper()
            if _MID_RE.fullmatch(existing):
                return existing
        if os.name == "nt":
            raw = _win_hw_uuid()
            digest = hashlib.sha256((SECRET_SALT + "|" + raw).encode("utf-8")).hexdigest()[:12].upper()
        else:
            # Linux/Docker：随机生成后永久写入挂载的 data/，重启升级保持不变
            digest = secrets.token_hex(6).upper()
        mid = f"PVM-{digest[0:4]}-{digest[4:8]}-{digest[8:12]}"
        tmp = MACHINE_ID_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(mid + "\n")
        os.replace(tmp, MACHINE_ID_PATH)
        try:
            os.chmod(MACHINE_ID_PATH, 0o600)
        except Exception:
            pass
        return mid
    except Exception:
        # 极端只读文件系统时退化为进程内固定值，保证接口可用
        return "PVM-0000-0000-0000"


def verify_pro_code(code):
    """本地校验卡密前缀与 HMAC-SHA256 签名。

    格式：PREFIX-XXXX-XXXX-SIG
    SIG = HMAC-SHA256(SECRET_SALT, PREFIX + XXXX + XXXX)[:4].upper()
    与 keygen / 云端发码端保持一致（已用 PVMAX-02U7-TAVB-5FAF 校验通过）。
    """
    code = (code or "").strip().upper()
    m = _CODE_RE.fullmatch(code)
    if not m:
        return None
    prefix, g1, g2, sig = m.groups()
    payload = f"{prefix}-{g1}{g2}"
    expect = hmac.new(SECRET_SALT.encode("utf-8"), payload.encode("utf-8"),
                      hashlib.sha256).hexdigest()[:4].upper()
    if not hmac.compare_digest(sig, expect):
        return None
    return prefix, PRO_TIERS[prefix]


def _parse_iso(s):
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=AUTO_TZ)
    except Exception:
        return None


def _license_base(machine_id):
    return {
        "ok": True, "active": False, "tier": None, "tier_label": "",
        "days": None, "days_left": 0, "activated_at": None, "expires_at": None,
        "code": None, "machine_id": machine_id, "reason": "",
    }


def api_pro_status(_body=None):
    """当前授权状态：过期自动降级免费版；machine_id 不一致视为无效（防拷贝盗用）。"""
    mid = get_machine_id()
    res = _license_base(mid)
    lic = _read_json(LICENSE_PATH)
    if not isinstance(lic, dict):
        res["reason"] = "inactive"
        return res
    if (lic.get("machine_id") or "").upper() != mid:
        res["reason"] = "machine_mismatch"
        return res
    tier = lic.get("tier")
    if tier not in PRO_TIERS:
        res["reason"] = "invalid_tier"
        return res
    exp = _parse_iso(lic.get("expires_at")) if lic.get("expires_at") else None
    now = _cst_now()
    if exp is not None and exp <= now:
        res["reason"] = "expired"
        return res
    res.update({
        "active": True, "tier": tier, "tier_label": PRO_TIERS[tier]["label"],
        "days": PRO_TIERS[tier]["days"],
        "days_left": max(1, int((exp - now).total_seconds() // 86400) + 1) if exp else 0,
        "activated_at": lic.get("activated_at"),
        "expires_at": lic.get("expires_at"),
        "code": lic.get("code"),
        "reason": "active",
    })
    return res


# ---- Pro 完整版功能权限拦截（本地核心功能永久免费） ----
PRO_FEATURES = {
    "r2_backup":        "☁️ Cloudflare R2 云端备份与恢复（上传备份 / 从云端恢复 / 定时自动同步）",
    "r2_restore":       "☁️ Cloudflare R2 云端备份与恢复（上传备份 / 从云端恢复 / 定时自动同步）",
    "r2_auto":          "☁️ 定时自动云端备份（每日自动同步到云端）",
    "batch_import":     "📦 批量导入与加密合集导出（免费版单次最多 3 条）",
    "export_encrypted": "📦 批量导入与加密合集导出（加密合集包）",
    "full_check":       "🔗 全库链接批量有效性巡检（免费版单次最多 5 条）",
}


def _pro_active():
    """当前是否存在有效 Pro/MAX 授权（含过期与设备码校验）。"""
    try:
        return bool(api_pro_status().get("active"))
    except Exception:
        return False


def _pro_gate(feature):
    """未授权时返回统一 pro_required 响应；已授权返回 None。"""
    if _pro_active():
        return None
    return {
        "ok": False, "pro_required": True, "feature": feature,
        "message": "「" + PRO_FEATURES.get(feature, "Pro 完整版功能")
                   + "」属于 Pro 完整版特权，赞赏解锁后即可使用",
    }


def _r2_auto_enabled():
    return bool((_read_json(AUTO_BACKUP_SWITCH_PATH) or {}).get("enabled"))


def api_r2_auto(d):
    """定时自动云端备份开关（Pro 特权，默认关闭）。"""
    cfg, missing = _r2_config()
    enabled = _r2_auto_enabled()
    pro = _pro_active()
    if (d.get("action") or "") == "set":
        gate = _pro_gate("r2_auto")
        if gate:
            return gate
        want = bool(d.get("enabled"))
        tmp = AUTO_BACKUP_SWITCH_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"enabled": want}, f)
        os.replace(tmp, AUTO_BACKUP_SWITCH_PATH)
        enabled = want
        return {"ok": True, "enabled": enabled, "pro_active": pro,
                "message": "已开启每天 03:40 定时自动云端备份" if want else "已关闭定时自动云端备份"}
    return {"ok": True, "enabled": enabled, "pro_active": pro,
            "configured": not missing, "missing": missing}


def api_batch_import(d):
    """批量导入多条资源：免费版单次最多 3 条，Pro 版不限。"""
    items = d.get("items") or []
    if not isinstance(items, list):
        return {"ok": False, "message": "批量导入内容格式不正确"}
    if not _pro_active() and len(items) > FREE_BATCH_LIMIT:
        return _pro_gate("batch_import")
    if not items:
        return {"ok": False, "message": "没有可导入的内容"}
    added, skipped, failed = 0, 0, []
    for it in items:
        if not isinstance(it, dict):
            continue
        try:
            r = add_manual_record(it)
            if r.get("ok"):
                added += 1
            elif "已存在" in (r.get("message") or "") or r.get("duplicate"):
                skipped += 1
            else:
                failed.append(r.get("message") or "添加失败")
        except Exception as e:
            failed.append(str(e))
    return {"ok": True, "added": added, "skipped": skipped, "failed": failed,
            "message": "批量导入完成：新增 " + str(added) + " 条，跳过重复 " + str(skipped) + " 条"
                       + ("，失败 " + str(len(failed)) + " 条" if failed else "")}


def api_export_encrypted(d):
    """加密合集包导出校验（Pro 特权）；校验通过由前端触发 /download-encrypted 下载。"""
    gate = _pro_gate("export_encrypted")
    if gate:
        return gate
    return {"ok": True, "url": "/download-encrypted?t=" + str(int(time.time()))}


def _encrypt_bundle(payload, password):
    """PBKDF2 派生密钥 + SHA256 流异或加密，附 magic 头便于识别。"""
    salt = secrets.token_bytes(16)
    key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 100_000)
    n_blocks = (len(payload) + 31) // 32
    stream = b"".join(hashlib.sha256(key + i.to_bytes(4, "big")).digest()
                      for i in range(n_blocks))
    return b"PVENC1" + salt + bytes(a ^ b for a, b in zip(payload, stream))


def build_encrypted_bundle(password="PanVault_v3"):
    """生成加密合集包（.pvenv）：清单 + 编辑层 + 说明，Pro 专属。"""
    import io as _io
    import zipfile
    buf = _io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        rec = _read_json(RECORDS_PATH) or []
        z.writestr("records.json", json.dumps(rec, ensure_ascii=False))
        z.writestr("user_edits.json", json.dumps(_read_json(USER_EDITS_PATH) or {}, ensure_ascii=False))
        z.writestr("README.txt",
                   "PanVault 加密合集包（Pro 完整版导出）\n"
                   "解密密码：" + password + "\n"
                   "格式：PVENC1 + 16B salt + AES-free SHA256 流异或密文（内层为标准 zip）\n")
    return _encrypt_bundle(buf.getvalue(), password)


def _cloud_bind(code, machine_id):
    """向 Cloudflare Pages 云端核销一机一码绑定。返回 (ok, message, status)。"""
    req = urllib.request.Request(
        f"{PAY_API_BASE}/api/bind",
        data=json.dumps({"code": code, "machine_id": machine_id},
                        ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": DESKTOP_UA,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            status = resp.status
    except HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace") if hasattr(e, "read") else ""
        status = e.code
    except (URLError, TimeoutError, OSError) as e:
        return False, f"无法连接云端授权服务，请检查网络后重试（{e}）", 0
    try:
        data = json.loads(raw)
    except Exception:
        data = {}
    msg = ""
    if isinstance(data, dict):
        msg = data.get("message") or data.get("error") or data.get("msg") or ""
    if status == 403:
        return False, (msg or "该激活码已绑定其他设备，一机一码限制"), 403
    if status >= 400:
        return False, (msg or f"云端核销失败（HTTP {status}）"), status
    if isinstance(data, dict) and data.get("ok") is True:
        return True, msg, status
    return False, (msg or "云端核销未通过，请确认卡密有效"), status


def api_activate_pro(body):
    """四档卡密激活：本地 HMAC 校验 → 云端 /api/bind 一机一码核销 → 落盘 pro_license.json。"""
    code = str(body.get("code") or "").strip().upper()
    checked = verify_pro_code(code)
    if not checked:
        return {"ok": False, "message": "激活码格式或签名校验失败，请检查卡密是否正确"}
    tier, info = checked
    mid = get_machine_id()
    cloud_ok, cloud_msg, status = _cloud_bind(code, mid)
    if not cloud_ok:
        return {"ok": False, "message": cloud_msg, "cloud_status": status,
                "machine_id": mid}
    now = _cst_now()
    exp = (now + timedelta(days=info["days"])).isoformat(timespec="seconds") if info["days"] else None
    lic = {
        "code": code, "tier": tier, "tier_label": info["label"],
        "days": info["days"],
        "activated_at": now.isoformat(timespec="seconds"),
        "expires_at": exp,
        "machine_id": mid,
        "cloud_bound": True,
    }
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = LICENSE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(lic, f, ensure_ascii=False, indent=2)
        os.replace(tmp, LICENSE_PATH)
        try:
            os.chmod(LICENSE_PATH, 0o600)
        except Exception:
            pass
    except Exception as e:
        return {"ok": False, "message": f"授权信息写入失败：{e}"}
    res = api_pro_status()
    res["message"] = f"激活成功！{info['label']}已绑定本机（{mid}）"
    return res


class Handler(http.server.SimpleHTTPRequestHandler):
    """静态文件服务；禁用缓存，确保拿到最新抓取的数据。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=BASE_DIR, **kwargs)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        super().end_headers()

    # SimpleHTTPRequestHandler 默认会公开整个 BASE_DIR，并生成目录列表。
    # 这里只允许页面明确需要的文件，配置、凭证、源码、日志和其他目录一律 404。
    PUBLIC_STATIC_FILES = frozenset({
        "",                      # / → index.html
        "/index.html",
        "/settings.html",        # 后台设置页（自定义上游源管理）
        "/logo.png",
        "/favicon.png",
        "/version.json",
        "/data/records.json",
        "/data/meta.json",
        "/data/status.json",
        "/data/donate_wx.jpg",    # 赞赏弹窗：微信收款码
        "/data/donate_ali.jpg",   # 赞赏弹窗：支付宝收款码
    })

    @classmethod
    def public_static_allowed(cls, path):
        return path in cls.PUBLIC_STATIC_FILES

    def guess_type(self, path):
        """收款码固定返回 image/jpeg，避免 Windows 注册表 mime 映射不稳定。"""
        if path.endswith(("/data/donate_wx.jpg", "/data/donate_ali.jpg")):
            return "image/jpeg"
        return super().guess_type(path)

    def do_GET(self):
        path = self.path.split("?")[0].rstrip("/")
        # /covers/<file> → 封面图（SQLite 里只存路径，图片本体在 data/covers/）
        # 必须自己处理：SimpleHTTPRequestHandler 只认 BASE_DIR，而封面在 data/ 下。
        if path.startswith("/covers/"):
            self.send_cover(path[len("/covers/"):])
            return
        # /download → 直接以附件形式返回 xlsx（解决浏览器对 data/ 路径的下载限制）
        if path in ("/download", "/download.xlsx"):
            self.send_xlsx(body=True)
            return
        # /download-backup → 完整备份包（Excel + 封面图 + 用户编辑），导入可直接还原
        if path in ("/download-backup", "/download-backup.zip"):
            self.send_backup(body=True)
            return
        # /api/sync   → 触发一次上游同步（POST 更合适，但 GET 也支持便于测试）
        # /api/sync-status → 查询同步进度
        if path == "/api/r2-status":
            self.send_json(api_r2_status({}))
            return
        if path == "/api/r2-auto":
            self.send_json(api_r2_auto({}))
            return
        if path == "/download-encrypted":
            gate = _pro_gate("export_encrypted")
            if gate:
                self.send_json(gate)
                return
            self.send_encrypted()
            return
        if path == "/api/pro-status":
            self.send_json(api_pro_status())
            return
        if path == "/api/sources":
            self.send_json(api_sources())
            return
        if path == "/api/sync-status":
            st = dict(_sync)
            st["edition"] = _edition()
            # 距上次资料归档全量成功的天数（前端提示「该刷归档了」用）
            ts = _read_ts(AUTO_FULL_PATH)
            st["full_days"] = round((time.time() - ts) / 86400, 1) if ts else None
            self.send_json(st)
            return
        if path == "/api/edition":
            # 运行环境标识（前端标签页标题动态定版用）：docker / windows
            self.send_json({
                "ok": True,
                "edition": _edition(),
                "label": _edition_label(),
                "title": "盘仓 · 本地网盘链接管理（" + _edition_label() + "）",
                "settings_title": "盘仓后台设置 · " + _edition_label(),
            })
            return
        if path == "/api/login":
            # 兼容旧接口：自定义上游源无需内置登录流程，由用户自行配置上游地址
            self.send_json({
                "started": False,
                "message": "请在后台设置页（/settings.html）添加你自己的上游地址并启用",
            })
            return
        if path == "/api/sync":
            # src=all|recent|<sources.json 中任一源的 id>，缺省 all（一键同步全部启用源）
            # 白名单动态生成：sources.json 里配了什么源，就允许传什么源 id
            qs = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            src = (qs.get("src") or ["all"])[0]
            if src not in ("all", "recent"):
                _known_ids = {str(s.get("id") or "").strip() for s in load_sources()}
                if src not in _known_ids:
                    src = "all"
            force = (qs.get("force") or ["0"])[0] in ("1", "true")
            started = start_sync(src, force=force)
            self.send_json({
                "started": started == "ok",
                "running": _sync["running"],
                "message": "已开始同步" if started == "ok" else "同步正在进行中，请稍候",
            })
            return
        # /settings → 301 跳转到后台设置页 settings.html
        if path == "/settings":
            self.send_response(301)
            self.send_header("Location", "/settings.html")
            self.end_headers()
            return
        if not self.public_static_allowed(path):
            self.send_error(404, "not found")
            return
        super().do_GET()

    def do_HEAD(self):
        path = self.path.split("?")[0].rstrip("/")
        if path in ("/download", "/download.xlsx"):
            self.send_xlsx(body=False)
            return
        if path in ("/download-backup", "/download-backup.zip"):
            self.send_backup(body=False)
            return
        if path.startswith("/covers/"):
            self.send_cover(path[len("/covers/"):], body=False)
            return
        if not self.public_static_allowed(path):
            self.send_error(404, "not found")
            return
        super().do_HEAD()

    def do_POST(self):
        """手动添加相关接口：
        /api/classify    → 智能预填建议（板块/机构标签/网盘推断），只建议不改数据
        /api/manual-add  → 手动添加一条资源（链接必填，查重，写 records/db/meta）
        /api/import-xlsx → 导入「下载 Excel」导出的完整清单，还原/合并进盘仓"""
        path = self.path.split("?")[0].rstrip("/")
        if path not in ("/api/classify", "/api/manual-add", "/api/tg",
                        "/api/edit-record", "/api/delete-record",
                        "/api/import-xlsx", "/api/check-link",
                        "/api/r2-backup", "/api/r2-restore", "/api/r2-auto",
                        "/api/batch-import", "/api/export-encrypted",
                        "/api/activate-pro", "/api/sources"):
            self.send_error(404, "not found")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            if not isinstance(body, dict):
                raise ValueError("not a json object")
        except Exception:
            self.send_json({"ok": False, "message": "请求体不是合法 JSON"})
            return
        if path == "/api/classify":
            self.send_json(api_classify(body))
        elif path == "/api/tg":
            self.send_json(api_tg(body))
        elif path == "/api/edit-record":
            self.send_json(api_edit_record(body))
        elif path == "/api/delete-record":
            self.send_json(api_delete_record(body))
        elif path == "/api/import-xlsx":
            self.send_json(api_import_xlsx(body))
        elif path == "/api/check-link":
            self.send_json(api_check_link(body))
        elif path == "/api/r2-backup":
            self.send_json(api_r2_backup(body))
        elif path == "/api/r2-restore":
            self.send_json(api_r2_restore(body))
        elif path == "/api/r2-auto":
            self.send_json(api_r2_auto(body))
        elif path == "/api/batch-import":
            self.send_json(api_batch_import(body))
        elif path == "/api/export-encrypted":
            self.send_json(api_export_encrypted(body))
        elif path == "/api/activate-pro":
            self.send_json(api_activate_pro(body))
        elif path == "/api/sources":
            self.send_json(api_sources(body))
        else:
            self.send_json(add_manual_record(body))

    def send_cover(self, name, body=True):
        """返回 data/covers/ 下的封面图。文件名做白名单校验，防路径穿越。"""
        # 只允许字母数字和 . _ - ，杜绝 ../ 之类的路径穿越
        if not name or not all(c.isalnum() or c in "._-" for c in name):
            self.send_error(404, "not found")
            return
        path = os.path.join(DATA_DIR, "covers", name)
        if not os.path.isfile(path):
            self.send_error(404, "cover not downloaded yet")
            return
        with open(path, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        if body:
            self.wfile.write(data)

    def send_json(self, obj):
        try:
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_encrypted(self, body=True):
        """Pro 专属：下载加密合集包（.pvenv），解密密码 PanVault_v3。"""
        try:
            data = build_encrypted_bundle()
            stamp = _cst_now().strftime("%Y%m%d")
            fname = f"PanVault-encrypted-{stamp}.pvenv"
            cn = f"PanVault_加密合集包_{stamp}.pvenv"
            quoted = quote(cn)
            disp = f'attachment; filename="{fname}"; filename*=UTF-8\'\'{quoted}'
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", disp)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if body:
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            self.send_json({"ok": False, "message": "加密合集包生成失败：" + str(e)})

    def send_xlsx(self, body=True):
        path = os.path.join(DATA_DIR, "资源仓库_完整清单.xlsx")
        if not os.path.exists(path):
            self.send_error(404, "xlsx not generated yet")
            return
        size = os.path.getsize(path)
        stamp = time.strftime("%Y%m%d", time.localtime(os.path.getmtime(path)))
        # 文件名用 ASCII 兜底 + RFC 5987 中文名
        fname = f"resource-archive-{stamp}.xlsx"
        cn = f"资源仓库_完整清单_{stamp}.xlsx"
        try:
            quoted = quote(cn)
            disp = f'attachment; filename="{fname}"; filename*=UTF-8\'\'{quoted}'
            self.send_response(200)
            self.send_header("Content-Type",
                             "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            self.send_header("Content-Disposition", disp)
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if body:
                with open(path, "rb") as f:
                    shutil.copyfileobj(f, self.wfile)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_backup(self, body=True):
        """完整备份包（zip）：Excel 清单 + 全部封面图 + 用户编辑覆盖层。
        导入接口可直接吃这个包，封面按链接哈希自动挂回。"""
        import io as _io
        import zipfile
        xlsx_p = os.path.join(DATA_DIR, "资源仓库_完整清单.xlsx")
        if not os.path.exists(xlsx_p):
            try:                      # 没有现成 Excel 就现生成一份
                import fetch
                fetch.export_xlsx(_read_json(RECORDS_PATH) or [],
                                  _read_json(os.path.join(DATA_DIR, "meta.json"))
                                  or {"boards": []})
            except Exception:
                pass
        if not os.path.exists(xlsx_p):
            self.send_error(404, "xlsx not generated yet")
            return
        try:
            buf = _io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                z.write(xlsx_p, "资源仓库_完整清单.xlsx")
                cdir = os.path.join(DATA_DIR, "covers")
                if os.path.isdir(cdir):
                    for fn in sorted(os.listdir(cdir)):
                        if fn.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
                            z.write(os.path.join(cdir, fn), f"covers/{fn}")
                ue = os.path.join(DATA_DIR, "user_edits.json")
                if os.path.exists(ue):
                    z.write(ue, "user_edits.json")
            data = buf.getvalue()
            stamp = time.strftime("%Y%m%d")
            fname = f"panvault-backup-{stamp}.zip"
            cn = f"盘仓完整备份_{stamp}.zip"
            quoted = quote(cn)
            disp = f'attachment; filename="{fname}"; filename*=UTF-8\'\'{quoted}'
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", disp)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if body:
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, fmt, *args):
        # 静默访问日志，只保留错误
        if args and str(args[1]).startswith(("4", "5")):
            sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))


def find_port(start=DEFAULT_PORT, count=PORT_RANGE):
    """找一个可用端口。"""
    for p in range(start, start + count):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                # 绑 0.0.0.0：NAS/局域网部署时，其他设备也能访问
                s.bind(("0.0.0.0", p))
                return p
            except OSError:
                continue
    return None


def find_running(start=DEFAULT_PORT, count=PORT_RANGE):
    """探测是否已有本系统在跑，返回 (端口, 完整url) 或 None。"""
    for p in range(start, start + count):
        url = f"http://127.0.0.1:{p}/index.html"
        try:
            with urllib.request.urlopen(url, timeout=0.8) as r:
                head = r.read(2048).decode("utf-8", "ignore")
            if "资源仓库" in head:
                return p, url
        except Exception:
            continue
    return None


def parse_port():
    """解析 --port 参数。"""
    argv = sys.argv
    for i, a in enumerate(argv):
        if a == "--port" and i + 1 < len(argv):
            try:
                p = int(argv[i + 1])
                if 1024 <= p <= 65535:
                    return p
            except ValueError:
                pass
        elif a.startswith("--port="):
            try:
                p = int(a.split("=", 1)[1])
                if 1024 <= p <= 65535:
                    return p
            except ValueError:
                pass
    return DEFAULT_PORT


def main():
    # ---- 启动自检：确认本进程能否创建子进程 ----
    _slog("=" * 40)
    _slog(f"启动自检 parent={sys.executable} stdout={sys.stdout!r}")
    try:
        p = subprocess.run([PYTHON_EXE, "-c", "print('boot-ok')"],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=30, creationflags=CREATE_NO_WINDOW)
        _slog(f"[boot-diag] rc={p.returncode} out={p.stdout!r} err={(p.stderr or '')[:200]!r}")
    except Exception as e:
        _slog(f"[boot-diag] 异常 {e!r}")

    # 数据检查：容器/首次部署时 data/ 为空是正常状态——页面必须照常起来，
    # 用户在网页上点「同步上游」完成授权后数据会自动进来
    rec = os.path.join(BASE_DIR, "data", "records.json")
    if not os.path.exists(rec):
        print("· data/ 暂无数据：页面正常启动，点「同步上游」授权抓取即可")

    # 已有实例在跑：不重复起服务，直接开浏览器
    running = find_running(parse_port())
    if running:
        port, url = running
        print(f"✓ 查询界面已在运行：{url}（端口 {port}）")
        if "--no-open" not in sys.argv:
            webbrowser.open(url)
            print("  已为你打开浏览器")
        return 0

    port = find_port(parse_port())
    if not port:
        print(f"✗ {DEFAULT_PORT}~{DEFAULT_PORT+PORT_RANGE} 端口都被占用，请手动指定：")
        print("  python serve.py --port 9000")
        return 1

    socketserver.TCPServer.allow_reuse_address = True
    # 用多线程服务：同步任务跑着时，界面仍可轮询进度、浏览数据
    # 绑 0.0.0.0：局域网内其他设备（手机/其他电脑）也能访问
    httpd = http.server.ThreadingHTTPServer(("0.0.0.0", port), Handler)

    url = f"http://127.0.0.1:{port}/index.html"
    print("=" * 44)
    print("  资源仓库 · 本地查询系统")
    print("=" * 44)
    print(f"  本机地址：{url}")
    try:
        import socket as _sk
        _lan_ip = _sk.gethostbyname(_sk.gethostname())
        if _lan_ip and not _lan_ip.startswith("127."):
            print(f"  局域网地址：http://{_lan_ip}:{port}/index.html")
    except Exception:
        pass
    print("  关闭本窗口即停止服务")
    print("=" * 44)

    if "--no-open" not in sys.argv:
        def open_later():
            time.sleep(0.6)
            webbrowser.open(url)
        threading.Thread(target=open_later, daemon=True).start()

    # 内置定时抓取：服务在跑，数据就自动保持最新。
    # 关闭方式（三选一）：
    #   1. 命令行参数 --no-auto
    #   2. 环境变量 AUTO_SYNC=off（docker-compose 里配 environment 最方便）
    #   3. .env / 启动脚本里 export AUTO_SYNC=off
    _auto_off = ("--no-auto" in sys.argv) or (
        os.environ.get("AUTO_SYNC", "").strip().lower()
        in ("off", "0", "false", "no", "disabled"))
    if _auto_off:
        print("定时任务：已关闭（AUTO_SYNC=off），数据更新与云端备份请手动触发")
    else:
        print("定时任务：东八区每天 03:00 自动同步上游、03:40 自动备份到云端（启动时不联网，绝不自动恢复）")
        threading.Thread(target=auto_loop, daemon=True).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())