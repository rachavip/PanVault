#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
资源仓库 抓取器
================
从金山文档「资源仓库 / 资源归档.dbt」拉取全部 11 张表，落盘为：
  data/records.json   结构化数据（供 HTML 界面读取）
  data/meta.json      抓取元信息（时间、条数、各板块统计）

依赖：kdocs-cli（已登录 WPS 账号）+ Python 标准库，无需第三方包。

凭证过期处理：
  凭证（Token）有效期约 7~30 天。失效后**不需要我介入**，只要重新扫码登录一次：
    · 手动运行 fetch.py  → 自动弹出浏览器登录窗，扫码完成后自动继续抓取
    · 双击 login.bat     → 单独重新登录
    · 定时任务（--quiet）→ 不弹窗，只写状态文件，界面会提示"凭证已失效，点此登录"

用法：
  python fetch.py            # 正常抓取（凭证失效时自动弹登录）
  python fetch.py --quiet    # 静默（定时任务用，不弹登录窗）
  python fetch.py --no-login # 不检查登录，直接尝试
"""

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime

# ---------------- 配置 ----------------
LINK_ID = ""                      # 资源归档表格的分享链接 ID（私有源由 data/sources.json 配置，不入仓库）
# kdocs-cli 路径自适应：优先用 PATH 里的，找不到再用各平台默认安装位置
KDOCS_CLI = shutil.which("kdocs-cli") or (
    r"C:\Users\Administrator\.local\bin\kdocs-cli.exe" if os.name == "nt"
    else os.path.expanduser("~/.local/bin/kdocs-cli")
)

# ---------------- 上游源注册表：以后新增上游就在这里登记 ----------------
# 飞书多维表格源（feishu1）：通过 lark-cli（飞书官方 CLI，用户身份已登录）分页读取；
# 字段映射见 feishu_row_to_record()。注意：lark-cli 在 Windows 上是 node shim，
# Python 里必须经 cmd /c 才能调起（实测直接 subprocess 找不到文件）。
# 私有源凭据由 data/sources.json 提供（不入仓库），此处默认为空。
FEISHU_BASE_TOKEN = ""
FEISHU_TABLE_ID = ""
FEISHU_BOARD_FALLBACK = ""    # 「资源类型」为空时落的板块
FEISHU_PAGE_SIZE = 2000               # lark-cli record-list 单页上限
FEISHU_MAX_PAGES = 20                 # 防死循环保护（2000×20=4 万条封顶）
LARK_CLI = shutil.which("lark-cli") or \
    r"C:\Users\Administrator\.workbuddy\binaries\node\cli-connector-packages\lark-cli.cmd"

# kdocs_links 型源（金山2 同款）：「分享工作台」索引页（工作台类型 API 读不了），
# 其下挂着多个多维表格子文件，逐个实测登记。子文件链接清单属私有源配置，
# 由 data/sources.json 提供（不入仓库），此处默认为空。
# 子文件字段统一：剧名/片名 + 链接 + 日期。
KS2_LINKS = []    # 格式：(名称, 分享链接ID, [分表ID, ...])

# 子表名 → 大板块归并映射：同语义的细分（来源/地区差异）合成一个板块，
# 原细分名写入标签 t，既减少雷同板块，又不丢原始分类。由 data/sources.json 提供。
KS2_BOARD_MAP = {}

# 上游停更提示：同步完成后界面展示（数据仍照常抓，上游哪天恢复也不用改代码）。
# 属部署方私有配置，按需在部署时设置，仓库默认为空。
SOURCE_STALE_NOTES = {}

# 「最近更新」是独立于资源归档的另一张表（私有源配置：由 data/sources.json 提供，
# 不入仓库）；只抓资源归档会漏掉当天新增的资源，所以两个都要抓，本地合并。
RECENT_LINK_ID = ""
RECENT_SHEET_ID = 0

# 「最近更新」的分类 → 资源归档的板块名。两张表可能由不同人维护，分类称呼不完全
# 一致，需要映射；映射不到的新分类落 RECENT_FALLBACK_BOARD，不会丢。
# 映射表为私有源配置，由 data/sources.json 提供（不入仓库），此处默认为空。
RECENT_CATEGORY_MAP = {}
RECENT_FALLBACK_BOARD = "其他资料"


def map_recent_board(category):
    """把「最近更新」的分类名映射到资源归档的板块名。"""
    c = (category or "").strip()
    if not c:
        return RECENT_FALLBACK_BOARD
    return RECENT_CATEGORY_MAP.get(c, RECENT_FALLBACK_BOARD)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
RECORDS_PATH = os.path.join(DATA_DIR, "records.json")
TG_LINKS_PATH = os.path.join(DATA_DIR, "tg_links.json")   # 电报采集结果（tg_fetch.py 产出）
META_PATH = os.path.join(DATA_DIR, "meta.json")
STATUS_PATH = os.path.join(DATA_DIR, "status.json")
LOG_PATH = os.path.join(DATA_DIR, "fetch.log")
DB_PATH = os.path.join(DATA_DIR, "resources.db")   # SQLite 数据库（主存储）
COVER_DIR = os.path.join(DATA_DIR, "covers")       # 封面图本地缓存
FULL_OK_PATH = os.path.join(DATA_DIR, "_last_full_ok")   # 上次资料归档全量成功的时间戳
QUOTA_PATH = os.path.join(DATA_DIR, "_kdocs_quota.json")   # 当日金山接口配额用尽记录

# ---- 私有源配置：data/sources.json（本机私有，绝不入仓库） ----
# 文件为列表，每项 {"id","name","enabled",...}；id ∈ kingshan1/kingshan2/feishu1。
# 有该文件时用它覆盖内置默认；缺失或损坏时回退内置值，同步功能不受影响。
_PRIVATE_DISABLE = set()


def _apply_private_sources():
    global SHEETS, RECENT_LINK_ID, RECENT_SHEET_ID, RECENT_CATEGORY_MAP, RECENT_FALLBACK_BOARD
    global KS2_LINKS, KS2_BOARD_MAP, FEISHU_BASE_TOKEN, FEISHU_TABLE_ID, FEISHU_BOARD_FALLBACK
    global LINK_ID
    try:
        with open(os.path.join(DATA_DIR, "sources.json"), encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        return
    items = cfg if isinstance(cfg, list) else (cfg.get("sources") if isinstance(cfg, dict) else None)
    if not isinstance(items, list):
        return
    for it in items:
        if not isinstance(it, dict):
            continue
        sid = str(it.get("id") or "").strip()
        if not sid:
            continue
        if it.get("enabled") is False:
            _PRIVATE_DISABLE.add(sid)
            continue
        if sid == "kingshan1":
            LINK_ID = str(it.get("archive_link_id") or LINK_ID)
            if isinstance(it.get("sheets"), list) and it["sheets"]:
                SHEETS = [(int(a), str(b)) for a, b in it["sheets"]]
            rec = it.get("recent") or {}
            RECENT_LINK_ID = str(rec.get("link_id") or RECENT_LINK_ID)
            RECENT_SHEET_ID = int(rec.get("sheet_id") or RECENT_SHEET_ID)
            if isinstance(it.get("recent_category_map"), dict):
                RECENT_CATEGORY_MAP = dict(it["recent_category_map"])
            RECENT_FALLBACK_BOARD = str(it.get("recent_fallback_board") or RECENT_FALLBACK_BOARD)
        elif sid == "kingshan2":
            if isinstance(it.get("links"), list) and it["links"]:
                KS2_LINKS = [(str(a), str(b), [int(x) for x in c])
                             for a, b, c in it["links"]]
            if isinstance(it.get("board_map"), dict):
                KS2_BOARD_MAP = dict(it["board_map"])
        elif sid == "feishu1":
            FEISHU_BASE_TOKEN = str(it.get("base_token") or FEISHU_BASE_TOKEN)
            FEISHU_TABLE_ID = str(it.get("table_id") or FEISHU_TABLE_ID)
            FEISHU_BOARD_FALLBACK = str(it.get("board_fallback") or FEISHU_BOARD_FALLBACK)


# 注意：_apply_private_sources() 的调用统一放在下方所有内置默认值（含 SHEETS）
# 定义完成之后，否则会被随后的默认值赋值覆盖（历史 bug：sources.json 的分表配置失效）。
def _is_quota_err(e):
    """金山开放接口当日免费次数用尽（429001）/频繁限流（429002）。"""
    es = str(e)
    return ("次数已用尽" in es) or ("429001" in es) or ("429002" in es)


def _mark_quota_dead():
    """记录今天配额已用尽：后续手动同步先提示，自动同步直接跳过。"""
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(QUOTA_PATH, "w", encoding="utf-8") as f:
            json.dump({"date": datetime.now().strftime("%Y-%m-%d"),
                       "reset": "次日 08:00"}, f, ensure_ascii=False)
    except Exception:
        pass


def _quota_dead_today():
    try:
        with open(QUOTA_PATH, encoding="utf-8") as f:
            d = json.load(f) or {}
        return d.get("date") == datetime.now().strftime("%Y-%m-%d")
    except Exception:
        return False


QUOTA_MSG = "金山接口今日调用次数已用尽（次日 08:00 恢复）"

# sheet_id : 板块名  —— 顺序即界面展示顺序（私有源配置：由 data/sources.json 提供，不入仓库）
SHEETS = []

# 所有内置默认值就位后，再用 data/sources.json 覆盖私有源配置
_apply_private_sources()

PAGE_SIZE = 1000     # 单页上限 1000
MAX_PAGE = 30        # 防死循环保护
RETRY = 2            # 单页失败重试（指数退避 15/45 秒）
RETRY_WAIT = 15
SHEET_TRIES = 3      # 整表重试轮数
SHEET_COOLDOWN = 120 # 整表重试前的冷却（秒）

# 表与表之间的间隔：连续请求会累积消耗上游配额（实测约 5000 条后开始空输出）
SHEET_GAP_SEC = 4.0

QUIET = "--quiet" in sys.argv
NO_LOGIN = "--no-login" in sys.argv

# 调用 kdocs-cli 时给子进程加 CREATE_NO_WINDOW（0x08000000）：
#   · 完全静默，不弹任何控制台窗口
#   · 用 CREATE_NEW_CONSOLE 会「每调用一次闪一个黑窗口」，抓 11 张表会闪几十次，
#     桌面一直闪屏（用户投诉过）。而且 NEW_CONSOLE 与 stdout 重定向同用时，
#     Windows 有已知的句柄冲突，会偶发 rc=5 零输出。
#   改 NO_WINDOW 后两个问题一起解决，已实测连续多轮抓取全部成功。
if os.name == "nt":
    CREATE_NO_WINDOW = 0x08000000
else:
    CREATE_NO_WINDOW = 0

# ---- 单实例互斥：防止调度器与界面同步同时调用 kdocs-cli ----
# 注意：不能用 msvcrt 文件锁！
# Windows 下 subprocess 重定向 stdio 时会强制 close_fds=False，
# 被锁住的文件句柄会被继承进 kdocs-cli 子进程，导致其一启动就异常退出（实测 rc=5）。
# 因此改用「PID 文件 + 进程存活探测」，全程不持有任何长期文件句柄。
LOCK_PATH = os.path.join(DATA_DIR, "fetch.lock")
LOCK_WAIT_SEC = 300      # 拿不到锁时最多等 5 分钟（等对方抓完）
LOCK_STALE_SEC = 1800    # 锁超过 30 分钟视为失效（防进程异常退出留锁）
_lock_owned = False


def _pid_alive(pid):
    """探测 PID 是否是一个活着的进程（Windows 用 tasklist，避免误判）。"""
    if not pid:
        return False
    try:
        if os.name == "nt":
            p = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=10,
                creationflags=CREATE_NO_WINDOW
            )
            return "python" in (p.stdout or "").lower()
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _read_lock():
    """返回 (pid, mtime) 或 (None, None)。"""
    try:
        st = os.stat(LOCK_PATH)
        with open(LOCK_PATH, "r", encoding="utf-8") as f:
            pid = int((f.read() or "0").strip() or 0)
        return pid, st.st_mtime
    except Exception:
        return None, None


def acquire_lock():
    """占位式互斥：写自己的 PID，对方活着就等。成功返回 True。"""
    global _lock_owned
    waited = 0
    os.makedirs(DATA_DIR, exist_ok=True)

    while True:
        pid, mt = _read_lock()
        busy = False
        if pid and pid != os.getpid():
            age = time.time() - (mt or 0)
            if age > LOCK_STALE_SEC:
                busy = False                    # 陈旧锁，直接接管
            elif _pid_alive(pid):
                busy = True

        if not busy:
            try:
                with open(LOCK_PATH, "w", encoding="utf-8") as f:
                    f.write(str(os.getpid()))
                _lock_owned = True
                return True
            except Exception:
                pass

        if waited == 0:
            log(f"另一个抓取进程（PID {pid}）正在运行，等待其完成…", force=True)
        if waited >= LOCK_WAIT_SEC:
            log("✗ 等待抓取锁超时（5 分钟），放弃本次", force=True)
            return False
        time.sleep(5)
        waited += 5


def release_lock():
    """只删自己写的锁，避免误删别人的。"""
    global _lock_owned
    if not _lock_owned:
        return
    try:
        pid, _ = _read_lock()
        if pid == os.getpid():
            os.remove(LOCK_PATH)
    except Exception:
        pass
    _lock_owned = False


def write_status(kind, message):
    """写状态文件，供 HTML 界面读取并提示用户。"""
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        obj = {
            "kind": kind,                       # ok | auth_required | error
            "message": message,
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        tmp = STATUS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.replace(tmp, STATUS_PATH)
    except Exception:
        pass


def run_cli(args, timeout=180, want_json=True):
    """调用 kdocs-cli（静默执行，绝不弹窗）。

    三个必须的细节（都是踩坑得来的）：
      1. creationflags=CREATE_NO_WINDOW
         不加这个，pythonw/无控制台环境下 Go 程序可能初始化失败退出；
         但也不能用 CREATE_NEW_CONSOLE —— 那样每调用一次桌面就闪一个黑窗口，
         抓一轮会闪几十次（用户投诉过闪屏）。
      2. stdin=DEVNULL
         capture_output=True 时 Python 会设置 STARTF_USESTDHANDLES，子进程的
         stdin 会「继承」父进程的句柄。父进程句柄一旦失效，Go 程序初始化标准
         输入时报 ERROR_ACCESS_DENIED（rc=5）并零输出退出——表现为「凭证失效」。
      3. 不传 env
         Windows 上环境变量名大小写不敏感，手工复制 os.environ 会因
         HTTPS_PROXY / https_proxy 同名而报「已添加相同键」，交给继承即可。

    返回 (returncode, stdout_text, stderr_text)。
    """
    cmd = [KDOCS_CLI] + args
    p = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout,
                       stdin=subprocess.DEVNULL,
                       creationflags=CREATE_NO_WINDOW)
    return p.returncode, (p.stdout or ""), (p.stderr or "")


def check_auth():
    """检查凭证。

    返回三态：
      True  → 凭证确认有效
      False → 凭证确认失效（需要扫码）
      None  → 无法判定（kdocs-cli 无输出 / 网络或环境问题）

    为什么要有 None：早先的版本把「空输出 rc=5」直接当成凭证失效，
    于是上游限流时界面会弹出「请扫码登录」的误导性提示，用户白扫一次码。
    现在只有拿到明确的 token_valid=false 才判定失效。
    """
    try:
        rc, out, err = run_cli(["auth", "status", "--verify"], timeout=90)
        raw = out.strip()
        if not raw:
            log(f"  [诊断] 凭证校验无输出 rc={rc} stderr={err[:200]!r}（按未知处理）",
                force=True)
            return None
        st = json.loads(raw)
        if not isinstance(st, dict):
            log(f"  [诊断] 凭证校验返回异常结构：{raw[:200]!r}（按未知处理）", force=True)
            return None
        # 字段兼容：CLI 不同版本/平台返回字段不同——
        #   Windows 实测：token_valid；Linux 容器实测（NAS）："authenticated"
        #   {"authenticated": false, "token": ""}，退出码 0（2026-12-16 实锤）
        if "token_valid" in st:
            ok = bool(st.get("token_valid"))
        elif "authenticated" in st:
            ok = bool(st.get("authenticated"))
        else:
            log(f"  [诊断] 凭证校验返回结构无凭证字段：{raw[:200]!r}（按未知处理）",
                force=True)
            return None
        if not ok:
            log("  [诊断] 凭证确认失效（未登录或已过期）", force=True)
        return ok
    except Exception as e:
        log(f"  [诊断] 凭证校验异常：{e!r}（按未知处理）", force=True)
        return None


def do_login():
    """打开浏览器扫码登录，成功后 token 自动存入系统密钥链。"""
    log("凭证已失效，正在打开浏览器扫码登录（登录后自动继续抓取）…", force=True)
    log("  · 请用手机扫码完成登录，等待窗口自动关闭", force=True)
    log("  · 若浏览器没自动弹出，请手动运行 login.bat 或用 kdocs-cli auth login", force=True)
    try:
        # 超时给 10 分钟，留足扫码时间；stdout 不捕获，让登录链接直接可见
        rc = subprocess.call(
            [KDOCS_CLI, "auth", "login", "--oauth-timeout", "600000"],
            timeout=660
        )
        if rc == 0 and check_auth() is not False:
            log("✓ 登录成功，凭证已保存", force=True)
            return True
        log(f"✗ 登录未完成（退出码 {rc}）", force=True)
        return False
    except subprocess.TimeoutExpired:
        log("✗ 登录等待超时（10 分钟），请重试", force=True)
        return False
    except Exception as e:
        log(f"✗ 登录过程异常：{e}", force=True)
        return False


def ensure_auth():
    """确保凭证可用；失效则按模式决定是否弹登录。

    返回值：
      True  → 可以继续抓取
      False → 确认失效且没能登录，本轮放弃
    check_auth 返回 None（无法判定）时**不弹登录、不拦截**，直接放行去抓数据：
    真失效的话抓取会自己报错（code=401...），比让用户白扫一次码好。
    """
    if NO_LOGIN:
        return True
    st = check_auth()
    if st is True:
        return True
    if st is None:
        # 无法判定（多为接口限流导致空输出）：放行，让真正的抓取去试
        log("! 凭证状态无法判定（接口无响应），直接尝试抓取", force=True)
        return True

    # ---- 以下为「确认失效」----
    if QUIET:
        # 定时任务：不弹窗打扰，只留状态，等用户下次手动处理
        log("✗ WPS 凭证确认失效（定时任务不弹登录）", force=True)
        write_status("auth_required",
                     "凭证已失效。双击系统目录下的「重新登录.bat」扫码，之后会自动恢复。")
        return False

    # 手动运行：自动弹登录，成功后继续
    if do_login():
        return True
    write_status("auth_required", "扫码登录未完成，请重新运行或双击「重新登录.bat」。")
    return False


def log(msg, force=False):
    """写日志；QUIET 模式下只有 force=True 才打印到控制台。"""
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    if (not QUIET or force) and sys.stdout is not None:
        try:
            print(line)
        except Exception:
            pass
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def call_cli(sheet_id, page_token=None, link_id=None):
    """调用 kdocs-cli 读一页记录，返回 (records, next_token) 或抛异常。"""
    body = {
        "page_size": PAGE_SIZE,
        "prefer_id": False,
        "text_value": "text",
    }
    if page_token:
        body["page_token"] = page_token

    args = {
        "link_id": link_id or LINK_ID,
        "sheet_id": sheet_id,
        "body": body,
    }

    cli_args = ["dbsheet", "records_list",
                "--args", json.dumps(args, ensure_ascii=False)]

    rc, out_raw, err_raw = run_cli(cli_args, timeout=180)

    out = out_raw.strip()
    if not out:
        raise RuntimeError(f"空输出 rc={rc} stderr={err_raw[:300]}")

    obj = json.loads(out)

    # 响应结构兼容：Windows 版 CLI 把 records/page_token 放顶层，
    # Linux 版（2.6.13）多包一层 data —— 统一拆包后再取（实测踩坑）
    data = obj.get("data") if isinstance(obj, dict) else None
    src = data if isinstance(data, dict) else obj

    # kdocs-cli 的错误也走 stdout（带 code/message）
    if isinstance(obj, dict) and obj.get("code") \
            and not (obj.get("records") or src.get("records")):
        raise RuntimeError(f"接口报错 code={obj.get('code')} msg={obj.get('message')}")

    recs = obj.get("records") or src.get("records") or []
    # fields 可能是 JSON 字符串，统一解析成 dict
    parsed = []
    for r in recs:
        f = r.get("fields")
        if isinstance(f, str):
            try:
                f = json.loads(f)
            except Exception:
                f = {}
        if isinstance(f, dict):
            parsed.append(f)

    return parsed, obj.get("page_token") or src.get("page_token")


def fetch_sheet(sheet_id, name, link_id=None):
    """翻页取全一张表。"""
    all_recs = []
    token = None
    page = 0

    while True:
        last_err = None
        got = None
        for attempt in range(RETRY + 1):
            try:
                got = call_cli(sheet_id, token, link_id=link_id)
                break
            except Exception as e:
                last_err = e
                if attempt < RETRY:
                    wait = RETRY_WAIT * (3 ** attempt)      # 15 / 45 秒
                    log(f"  … [{name}] 第 {attempt+1} 次失败，{wait}s 后重试：{e}", force=True)
                    time.sleep(wait)

        if got is None:
            raise RuntimeError(f"[{name}] 第 {page+1} 页失败：{last_err}")

        recs, token = got
        all_recs.extend(recs)
        page += 1

        if not token or not recs:
            break
        if page >= MAX_PAGE:
            log(f"  ! [{name}] 触发翻页保护({MAX_PAGE}页)，已取 {len(all_recs)} 条", force=True)
            break

    return all_recs


def fetch_recent():
    """抓「最近更新」表（知识库里独立的一张表，每天推 10 条新资源）。

    返回扁平记录列表，字段与资源归档对齐：
      b=板块  n=名称  u=链接  p=网盘  t=标签
    额外带上 d=日期、s=简介、src=来源、o=原始分类、cov=封面 uploadId。

    注意：封面字段必须**再调一次不带 text_value 的 records_list** 才能拿到
    完整附件结构（uploadId）。带 text_value:"text" 的常规调用会把附件展平
    成纯文本文件名，uploadId 就丢了——这是实测踩过的坑。
    """
    log("  抓取「最近更新」…", force=True)
    raw = fetch_sheet(RECENT_SHEET_ID, "最近更新", link_id=RECENT_LINK_ID)

    # 补抓原始结构（拿封面 uploadId）。注意：**不能**带 prefer_id:True——
    # 那会把字段名换成字段 id（BF/BG…），f.get("封面") 就拿不到了。
    # 也不带 text_value——那会把附件展平成文本文件名，uploadId 丢失。
    cov_list = []
    try:
        body = {"page_size": 1000}
        rc, out_raw, err_raw = run_cli(
            ["dbsheet", "records_list",
             "--args", json.dumps({"link_id": RECENT_LINK_ID,
                                   "sheet_id": RECENT_SHEET_ID,
                                   "body": body}, ensure_ascii=False)],
            timeout=180)
        obj = json.loads((out_raw or "").strip())
        # 兼容 Linux 版 CLI 的 data 包裹结构（同 call_cli，实测踩坑）
        _d = obj.get("data") if isinstance(obj, dict) else None
        _src = _d if isinstance(_d, dict) else obj
        for r in (_src.get("records") or []):
            f = r.get("fields")
            if isinstance(f, str):
                try:
                    f = json.loads(f)
                except Exception:
                    f = {}
            cov = f.get("封面") if isinstance(f, dict) else None
            up = ""
            if isinstance(cov, list) and cov and isinstance(cov[0], dict):
                up = str(cov[0].get("uploadId") or cov[0].get("sourceKey") or "")
            cov_list.append(up)
        log(f"  封面结构补抓：{len(cov_list)} 条", force=True)
    except Exception as e:
        log(f"  ! 封面结构补抓失败（封面留空）：{e}", force=True)

    out = []
    for i, r in enumerate(raw):
        cov_up = cov_list[i] if i < len(cov_list) else ""
        url = (r.get("链接") or "").strip()
        nm = (r.get("名称") or "").strip()
        if not url and not nm:
            continue
        # 日期可能是 datetime 或 "2026-12-14 00:00:00"，统一成 YYYY-MM-DD
        d = r.get("日期") or ""
        if hasattr(d, "strftime"):
            d = d.strftime("%Y-%m-%d")
        else:
            d = str(d).strip().split(" ")[0].replace("/", "-")

        cat = (r.get("分类") or "").strip()
        out.append({
            # b = 归入的真实板块（映射见 RECENT_CATEGORY_MAP）：
            # 「最近更新」这张表的分类叫法（搞钱相关/AI资料/电视剧…）与资源归档的
            # 板块名（赚钱相关/AI相关/影视动漫…）不是一套体系，直接塞进去会出现
            # 「搞钱相关」和「赚钱相关」两个近义板块并存的乱象，所以统一映射到
            # 资源归档已有的板块名上。映射不到的落「其他资料」。
            "b": map_recent_board(cat),
            "n": nm,
            "u": url,
            "p": (r.get("网盘") or "").strip(),
            "t": cat,                                 # 标签沿用原始分类
            "d": d,                                   # 更新日期
            "s": (r.get("简介") or "").strip()[:200],  # 简介（截断，控制文件体积）
            "o": cat,                                 # 原始分类，界面可展示
            "cov": cov_up,                            # 封面的 uploadId（待换下载地址）
            "src": "最近更新",
        })
    log(f"  「最近更新」共 {len(out)} 条", force=True)
    return out


# ---------------- SQLite 数据库 ----------------
def init_db():
    """建库建表（幂等）。SQLite 是 Python 自带的，单文件、零安装，
    适合本地系统——不需要装 MySQL/Postgres 这种服务。"""
    os.makedirs(COVER_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS resources (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            board     TEXT,      -- 板块（知识技能/赚钱相关/影视动漫…）
            name     TEXT,      -- 资源名称
            url      TEXT,      -- 网盘链接
            platform  TEXT,      -- 网盘平台
            tag      TEXT,      -- 标签/原始分类
            rdate    TEXT,      -- 更新日期（仅「最近更新」有）
            intro    TEXT,      -- 简介（仅「最近更新」有）
            cover    TEXT,      -- 封面本地路径（/covers/xxx.jpg），无封面为空
            source   TEXT,      -- 来源：最近更新 / 资源归档
            fetched_at TEXT     -- 本轮抓取时间
        )
    """)
    # 常用筛选字段建索引，几十万条内查询都是毫秒级
    for col in ("board", "platform", "source"):
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{col} ON resources({col})")
    conn.commit()
    conn.close()


def save_to_db(records, fetched_at):
    """全量重建入库（每次同步后调用）。DELETE + INSERT 保证和上游一致。"""
    # 空机恢复时 data/resources.db 可能还不存在，必须先幂等建表；
    # 否则清单和封面能恢复，SQLite 却只有空文件，查询功能无法使用。
    init_db()
    conn = sqlite3.connect(DB_PATH)
    conn.execute("DELETE FROM resources")
    conn.executemany(
        "INSERT INTO resources (board,name,url,platform,tag,rdate,intro,cover,source,fetched_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        [(r.get("b"), r.get("n"), r.get("u"), r.get("p"), r.get("t"),
          r.get("d"), r.get("s"), r.get("cov_path") or "", r.get("src"), fetched_at)
         for r in records])
    conn.commit()
    conn.close()


def get_cover_url(upload_id):
    """用封面的 uploadId 换金山文档的临时下载地址（有时效，拿到就立刻下载）。"""
    params = json.dumps({"link_id": RECENT_LINK_ID, "attachment_id": upload_id})
    rc, out_raw, err_raw = run_cli(["drive", "download-attachment", params], timeout=90)
    out = (out_raw or "").strip()
    if not out:
        raise RuntimeError(f"download-attachment 空输出 rc={rc}")
    obj = json.loads(out)
    # 实测两种返回结构都出现过：顶层download_url（主流）和 data.download_url，
    # 两种都兼容，避免接口结构变化又静默失败
    url = obj.get("download_url") or (obj.get("data") or {}).get("download_url")
    if not url:
        raise RuntimeError(f"download-attachment 无 download_url：{out[:200]}")
    return url


def download_covers(records):
    """下载「最近更新」条目的封面图到本地 data/covers/。

    每张图两次请求：一次换下载地址（有时效），一次下载二进制。
    140 张约 3~5 分钟。下载失败的条目 cover 留空，界面显示占位图，不影响其他功能。
    """
    import urllib.request
    todo = [r for r in records if r.get("src") == "最近更新" and r.get("cov")]
    log(f"  下载封面 {len(todo)} 张…", force=True)
    ok = fail = 0
    for i, r in enumerate(todo, 1):
        try:
            url = get_cover_url(r["cov"])
            # 文件名用链接 hash，避免同名覆盖，也便于增量判断
            h = hashlib.md5((r.get("u") or "").encode("utf-8")).hexdigest()[:12]
            path = os.path.join(COVER_DIR, f"{h}.jpg")
            if not os.path.exists(path):
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                data = urllib.request.urlopen(req, timeout=60).read()
                if len(data) < 100:          # 太小多半是错误页
                    raise RuntimeError(f"封面内容异常 {len(data)} 字节")
                with open(path, "wb") as f:
                    f.write(data)
            r["cov_path"] = f"/covers/{h}.jpg"
            ok += 1
        except Exception as e:
            r["cov_path"] = ""
            fail += 1
            if fail <= 3:
                log(f"    ! 封面下载失败（{r.get('n','?')[:20]}）：{e}", force=True)
        if i % 20 == 0:
            log(f"    … {i}/{len(todo)}", force=True)
        time.sleep(0.2)                     # 轻微限速，别打满上游
    log(f"  封面完成：成功 {ok}，失败 {fail}", force=True)
    return ok


USER_EDITS_PATH = os.path.join(DATA_DIR, "user_edits.json")


def apply_user_edits(records):
    """把界面里的手动编辑覆盖到记录上（就地修改），返回套用条数。

    user_edits.json 格式：{链接: {"n":…, "b":…, "p":…, "t":…, "s":…, "cov_path":…}}，
    永久删除的条目记作 {链接: {"deleted": true, "at":…}}。
    界面编辑时写入该文件；每次同步在重分类/封面下载之后套用，
    保证用户亲手改的名称/板块/标签/封面不被上游数据冲掉，
    并且已删除的链接不会再被上游或电报采集抓回。
    """
    try:
        with open(USER_EDITS_PATH, "r", encoding="utf-8") as f:
            edits = json.load(f) or {}
    except Exception:
        return 0
    if not isinstance(edits, dict) or not edits:
        return 0
    deleted = {u.strip() for u, e in edits.items()
               if isinstance(u, str) and isinstance(e, dict) and e.get("deleted")}
    if deleted:
        records[:] = [r for r in records
                      if (r.get("u") or "").strip() not in deleted]
    n = 0
    for r in records:
        e = edits.get((r.get("u") or "").strip())
        if not e:
            continue
        for k, v in e.items():
            if v is not None and k != "deleted":
                r[k] = v
        n += 1
    return n


def prune_covers(records):
    """删掉本地封面里已不在本轮记录中的旧图，避免越攒越多。"""
    keep = set()
    for r in records:
        p = r.get("cov_path") or ""
        if p:
            keep.add(os.path.basename(p))
    if not os.path.isdir(COVER_DIR):
        return
    removed = 0
    for fn in os.listdir(COVER_DIR):
        if fn not in keep:
            try:
                os.remove(os.path.join(COVER_DIR, fn))
                removed += 1
            except Exception:
                pass
    if removed:
        log(f"  清理失效封面 {removed} 张", force=True)


def run_lark_cli(args, timeout=180):
    """调用 lark-cli（飞书官方 CLI，用户身份）。

    Windows 上 lark-cli 是 node shim 脚本，Python subprocess 直接调会报
    「系统找不到指定的文件」，必须经 cmd /c（实测 2026-12-16）。
    """
    if os.name == "nt":
        cmd = ["cmd", "/c", LARK_CLI] + args
    else:
        cmd = [LARK_CLI] + args
    p = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout,
                       stdin=subprocess.DEVNULL,
                       creationflags=CREATE_NO_WINDOW)
    return p.returncode, (p.stdout or ""), (p.stderr or "")


def feishu_row_to_record(row):
    """飞书「数据表」一行 → 本地统一记录结构。

    字段映射（金山源字段名 → 本地键）：
      资源名 → n（名称）        网盘链接 → u（链接，markdown 格式要提取纯 URL）
      网盘类型 → p（网盘，数组取首个）   标签 → t（数组用 ; 连接）
      资源类型 → b（板块，数组取首个，为空落「飞书资料」）
      上传时间 → d（日期取年月日）      解压密码/访问密码 → s（简介，仅 9 条有）
    本地新增键：src="飞书1"（来源标记，用于按源回填与统计）。
    """
    def first(v):
        if isinstance(v, list):
            return (v[0] or "").strip() if v else ""
        return (v or "").strip()

    u_raw = row.get("网盘链接") or ""
    # 网盘链接是 markdown [url](url)，提取括号里的纯链接；不是 markdown 就原样
    m = re.search(r'\((https?://[^)\s]+)\)', u_raw) or re.search(r'(https?://\S+)', u_raw)
    url = m.group(1).strip() if m else u_raw.strip()

    rtype = [x for x in (row.get("资源类型") or []) if x and str(x).strip()]
    tags = [str(x).strip() for x in (row.get("标签") or []) if x and str(x).strip()]

    s = ""
    pw = row.get("解压密码/访问密码")
    if pw:
        s = f"解压密码：{pw}"

    return {
        "b": rtype[0] if rtype else FEISHU_BOARD_FALLBACK,
        "n": (row.get("资源名") or "").strip(),
        "u": url,
        "p": first(row.get("网盘类型")),
        "t": ";".join(tags),
        "d": (row.get("上传时间") or "")[:10],
        "s": s,
        "src": "飞书1",
    }


def fetch_feishu_all():
    """飞书1：全量拉取「数据表」记录（每页 2000，自动翻页到完）。"""
    import tempfile
    import glob as _glob

    # lark-cli 是飞书源的前置依赖：Windows 本机已装；Docker 镜像暂不内置
    # （node 运行时体积大），明确报错走「沿用上次数据」的通用降级路径。
    if os.name != "nt" and not shutil.which("lark-cli"):
        raise RuntimeError(
            "本机未安装 lark-cli，飞书1 源不可用（Docker 镜像暂不内置飞书源，其余源不受影响）")

    all_recs = []
    offset = 0
    for page in range(FEISHU_MAX_PAGES):
        fd, out_path = tempfile.mkstemp(suffix=".ndjson", prefix="panvault_fs_")
        os.close(fd)
        os.remove(out_path)              # lark-cli 要求输出文件不存在时才创建

        rc, out_raw, err_raw = run_lark_cli(
            ["base", "+record-list",
             "--base-token", FEISHU_BASE_TOKEN,
             "--table-id", FEISHU_TABLE_ID,
             "--limit", str(FEISHU_PAGE_SIZE),
             "--offset", str(offset),
             "--format", "ndjson",
             "--output", out_path,
             "--as", "user"], timeout=180)

        manifest = {}
        try:
            manifest = json.loads((out_raw or "").strip())
        except Exception:
            pass
        try:
            if manifest.get("ok") is False:
                raise RuntimeError(
                    f"lark-cli 报错：{manifest.get('message') or manifest.get('error') or out_raw[:200]}")
            if rc != 0 and not manifest:
                raise RuntimeError(f"lark-cli rc={rc}：{err_raw[:200] or out_raw[:200]}")

            rows = []
            rf = manifest.get("record_file")
            if rf and os.path.exists(rf):
                with open(rf, "r", encoding="utf-8") as f:
                    rows = [json.loads(line) for line in f if line.strip()]
            if not rows and os.path.exists(out_path):
                with open(out_path, "r", encoding="utf-8") as f:
                    rows = [json.loads(line) for line in f if line.strip()]

            if not rows:
                if manifest.get("records_count") == 0:
                    break               # 正常翻完
                raise RuntimeError(f"飞书第 {offset} 偏移页无输出：{out_raw[:200]} {err_raw[:200]}")

            recs = [feishu_row_to_record(r) for r in rows]
            all_recs.extend(r for r in recs if r["u"] or r["n"])
            log(f"  [飞书1] 第 {page+1} 页 {len(rows)} 条（累计 {len(all_recs)}）")

            if not manifest.get("has_more"):
                break
            offset = manifest.get("next_offset", offset + FEISHU_PAGE_SIZE)
        finally:
            # 清理 lark-cli 落盘的临时产物（ndjson + manifest）
            for pth in _glob.glob(out_path + "*"):
                try:
                    os.remove(pth)
                except OSError:
                    pass

    log(f"  [飞书1] 全量 {len(all_recs)} 条")
    return all_recs


def platform_from_url(url):
    """从链接域名判断网盘平台（金山2 的表里没写平台字段，按链接推断）。"""
    u = (url or "").lower()
    if "quark" in u:
        return "夸克网盘"
    if "pan.baidu" in u:
        return "百度网盘"
    if "alipan" in u or "aliyundrive" in u:
        return "阿里云盘"
    if "xunlei" in u:
        return "迅雷云盘"
    if "lanzou" in u:
        return "蓝奏云"
    if "123pan" in u or "123684" in u:
        return "123云盘"
    return ""


def _pick(row, *names):
    """按候选字段名依次取第一个非空值（9 个子文件字段名不完全一致）。"""
    for n in names:
        v = row.get(n)
        if v not in (None, "", []):
            return v
    return ""


# ============================================================
# 通用自定义源（url + format）：json_list / link_extract / rss
# 任何公开网址按这三种通用格式之一接入即可用，无需改代码。
# ============================================================
GENERIC_FORMATS = ("json_list", "link_extract", "rss", "kdocs_doc")
_BUILTIN_TYPES = ("kdocs_archive", "kdocs_links", "lark_base")
# 网页链接提取只收网盘域名，避免把页面里的无关链接（官网/GitHub 等）全吞进来
_PAN_HOSTS = ("quark", "pan.baidu", "alipan", "aliyundrive", "xunlei",
              "lanzou", "123pan", "123684", "weiyun", "115.com",
              "ctfile", "caiyun", "anxia", "yunpan")
_URL_RE = re.compile(r"https?://[^\s\"'<>，,)）】\]（【\[]+", re.I)
_PWD_NEAR_RE = re.compile(r"(?:提取码|访问码|密码)[:：\s=]*([A-Za-z0-9]{4,8})", re.I)


def _generic_sources():
    """读取 sources.json，返回启用中的通用源（有 url、格式受支持、非内置类型）。"""
    try:
        _p = os.path.join(DATA_DIR, "sources.json")
        if not os.path.exists(_p):
            return []
        with open(_p, "r", encoding="utf-8") as f:
            raw = json.load(f)
        srcs = raw if isinstance(raw, list) else (raw.get("sources") or [])
        return [s for s in srcs
                if s.get("enabled") and s.get("url")
                and (s.get("format") or "json_list") in GENERIC_FORMATS
                and s.get("type") not in _BUILTIN_TYPES]
    except Exception as e:
        log(f"  ! 读取 sources.json 失败（通用源跳过）：{e}")
        return []


def _http_get_text(url, timeout=20):
    import urllib.request
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 (PanVault/3.2; source fetch)"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def _generic_record(name, url, pwd, board, tags, desc, date, src_name):
    """把通用源条目规整成 records.json 的标准结构（板块留空归入源名称）。"""
    u = str(url or "").strip()
    n = str(name or "").strip() or "未命名资源"
    d = str(date or "")[:10]
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", d):
        d = datetime.now().strftime("%Y-%m-%d")
    t = tags if isinstance(tags, str) else ";".join(
        str(x) for x in (tags or []) if str(x).strip())
    s = ("提取码：" + str(pwd).strip()) if pwd else str(desc or "").strip()
    return {"b": str(board or "").strip() or src_name, "n": n, "u": u,
            "p": platform_from_url(u), "t": t or "未分类", "d": d,
            "s": s, "src": src_name}


def _parse_json_list(text, src_name):
    """JSON 列表：数组，或含 data/list/items/records/links/results 数组的对象。"""
    data = json.loads(text)
    if isinstance(data, dict):
        for k in ("data", "list", "items", "records", "resources",
                  "links", "results"):
            v = data.get(k)
            if isinstance(v, list):
                data = v
                break
        else:
            data = [data]
    out = []
    for it in data if isinstance(data, list) else []:
        if isinstance(it, str):
            u = it.strip()
            if u.lower().startswith("http"):
                out.append(_generic_record("", u, "", "", "", "", "", src_name))
            continue
        if not isinstance(it, dict):
            continue
        u = _pick(it, "url", "link", "href", "u", "share", "分享链接")
        if not u or not str(u).strip().lower().startswith("http"):
            continue
        out.append(_generic_record(
            _pick(it, "name", "title", "n", "text", "资源名称"),
            u,
            _pick(it, "pwd", "code", "password", "passcode", "提取码", "访问码"),
            _pick(it, "board", "b", "group", "板块", "分类", "category"),
            _pick(it, "tags", "tag", "labels", "标签"),
            _pick(it, "desc", "note", "summary", "description", "简介"),
            _pick(it, "date", "time", "updated", "publish", "更新日期"),
            src_name))
    return out


def _parse_link_extract(text, src_name):
    """网页链接提取：任意网页 → 网盘链接 + 链接旁 60 字内的提取码。"""
    out, seen = [], set()
    for m in _URL_RE.finditer(text):
        u = m.group(0).rstrip(".,;，。；")
        if not any(h in u.lower() for h in _PAN_HOSTS):
            continue
        if u in seen:
            continue
        seen.add(u)
        tail = text[m.end(): m.end() + 60]
        pm = _PWD_NEAR_RE.search(tail)
        out.append(_generic_record("", u, pm.group(1) if pm else "",
                                   "", "", "", "", src_name))
    return out


def _parse_rss(text, src_name):
    """RSS/Atom：item 的 title=资源名、link=链接、description=简介、pubDate=日期。"""
    import xml.etree.ElementTree as ET
    root = ET.fromstring(text.encode("utf-8"))

    def _local(tag):
        return tag.rsplit("}", 1)[-1]

    out = []
    for it in root.iter():
        if _local(it.tag) != "item":
            continue
        fields = {}
        for ch in it:
            fields.setdefault(_local(ch.tag), ch.text or "")
        link = fields.get("link", "").strip()
        if not link.lower().startswith("http"):
            continue
        desc = re.sub(r"<[^>]+>", "", fields.get("description", "")).strip()
        d = ""
        if fields.get("pubDate", "").strip():
            try:
                from email.utils import parsedate_to_datetime
                d = parsedate_to_datetime(fields["pubDate"].strip()).strftime("%Y-%m-%d")
            except Exception:
                d = ""
        out.append(_generic_record(fields.get("title", "").strip(), link,
                                   "", "", "", desc, d, src_name))
    return out


def _kdocs_link_id(url):
    """从共享链接提取文档 id：https://kdocs.cn/l/cExample12ab → cExample12ab"""
    m = re.search(r"/l/([0-9A-Za-z]+)", str(url or ""))
    return m.group(1) if m else ""


def _normalize_kdocs_rows(rows, board, src_name):
    """把表格原始行映射成标准记录（字段名按常见别名识别，缺什么留空）。"""
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        f = r.get("fields") if isinstance(r.get("fields"), dict) else r
        u = str(_pick(f, "链接", "网盘链接", "分享链接", "url", "link") or "").strip()
        nm = str(_pick(f, "名称", "资源名称", "标题", "name", "title") or "").strip()
        if not u and not nm:
            continue
        out.append({
            "b": board, "n": nm, "u": u,
            "p": str(_pick(f, "网盘", "网盘平台", "平台", "platform") or "").strip()
                 or platform_from_url(u),
            "t": str(_pick(f, "标签", "tags") or "").strip() or "未分类",
            "d": datetime.now().strftime("%Y-%m-%d"),
            "s": str(_pick(f, "提取码", "访问码", "密码", "简介", "说明") or "").strip(),
            "src": src_name,
        })
    return out


def _kdocs_discover_sheets(link_id):
    """dbsheet get-schema 自动发现分表（1 次只读调用）。返回 [(sid, name)] 或 []。"""
    try:
        rc, out_raw, err_raw = run_cli(
            ["dbsheet", "get-schema",
             "--args", json.dumps({"link_id": link_id}, ensure_ascii=False)],
            timeout=60)
        obj = json.loads((out_raw or "").strip())
        d = obj.get("data") if isinstance(obj, dict) else None
        src = d if isinstance(d, dict) else (obj or {})
        for key in ("sheets", "tables", "sheets_info", "sheet_list"):
            v = src.get(key)
            if isinstance(v, list) and v:
                out = []
                for it in v:
                    if isinstance(it, dict):
                        sid = it.get("sheet_id") or it.get("id") or it.get("sid")
                        nm = it.get("name") or it.get("title") or it.get("sheet_name")
                        if sid is not None:
                            out.append((int(sid), str(nm or sid)))
                if out:
                    return out
    except Exception as e:
        log(f"  ! [表格源] 自动发现分表失败（请手动填分表ID|名称）：{e}")
    return []


def _fetch_kdocs_doc_source(s, prev_records):
    """在线表格源（kdocs_doc）：共享链接 + 分表配置 → 逐分表抓取。

    复用内置引擎的 fetch_sheet（支持传入 link_id），字段自动映射；
    单分表失败只跳过该表，配额耗尽立即停（记账，明日恢复）。
    """
    name = str(s.get("name") or s.get("id") or "表格源").strip()
    link_id = _kdocs_link_id(s.get("url"))
    if not link_id:
        raise RuntimeError("网址需为 kdocs.cn/l/xxxx 形式的表格共享链接")
    sheets = []
    for it in (s.get("sheets") or []):
        if isinstance(it, (list, tuple)) and len(it) >= 2:
            sheets.append((int(it[0]), str(it[1])))
        elif isinstance(it, dict) and it.get("id") is not None:
            sheets.append((int(it["id"]), str(it.get("name") or it["id"])))
    if not sheets:
        sheets = _kdocs_discover_sheets(link_id)     # 留空 = 自动发现（1 次只读调用）
    if not sheets:
        raise RuntimeError("未能发现分表：请在源设置里填写「分表ID|名称」")
    items = []
    for i, (sid, bname) in enumerate(sheets, 1):
        try:
            if i > 1:
                time.sleep(SHEET_GAP_SEC)
            rows = fetch_sheet(sid, bname, link_id=link_id)
            got = _normalize_kdocs_rows(rows, bname, name)
            log(f"  [表格源] {name} · {bname}：{len(got)} 条", force=True)
            items.extend(got)
        except Exception as e:
            if _is_quota_err(e):
                _mark_quota_dead()
                log(f"    ⏸ {QUOTA_MSG}，表格源剩余分表停止（沿用已抓部分）", force=True)
                break
            log(f"  ✗ [表格源] {name} · {bname} 抓取失败（跳过该表）：{e}", force=True)
    return items


def _fetch_generic_source(s, prev_records):
    """抓取单个通用源；失败/为空时沿用该源上次数据，绝不丢库。"""
    name = str(s.get("name") or s.get("id") or "自定义源").strip()
    fmt = s.get("format") or "json_list"
    old = [r for r in prev_records if r.get("src") == name]
    try:
        if fmt == "kdocs_doc":
            items = _fetch_kdocs_doc_source(s, prev_records)
        else:
            text = _http_get_text(s["url"])
            if fmt == "rss":
                items = _parse_rss(text, name)
            elif fmt == "link_extract":
                items = _parse_link_extract(text, name)
            else:
                items = _parse_json_list(text, name)
        if items:
            log(f"  [通用源] {name}（{fmt}）：抓到 {len(items)} 条", force=True)
            return items, {"ok": True, "fresh": True, "count": len(items),
                           "detail": f"{fmt} 抓取成功"}
        if old:
            log(f"  [通用源] {name}：本次 0 条，沿用上次 {len(old)} 条", force=True)
            return old, {"ok": True, "fresh": False, "count": len(old),
                         "detail": "0 条，沿用上次数据"}
        return [], {"ok": False, "fresh": False, "count": 0,
                    "detail": "0 条", "error": "未解析到任何记录"}
    except Exception as e:
        log(f"  ✗ [通用源] {name} 抓取失败（沿用上次 {len(old)} 条）：{e}", force=True)
        if old:
            return old, {"ok": True, "fresh": False, "count": len(old),
                         "detail": "抓取失败，沿用上次数据", "error": str(e)[:120]}
        return [], {"ok": False, "fresh": False, "count": 0,
                    "detail": "抓取失败", "error": str(e)[:120]}


def fetch_kingshan2():
    """金山2：影视类 9 个多维表格子文件（复用金山1 的 call_cli 翻页逻辑）。"""
    all_recs = []
    for name, lid, sheet_ids in KS2_LINKS:
        cnt = 0
        for sid in sheet_ids:
            token = None
            page = 0
            while page < MAX_PAGE:
                recs, token = call_cli(sid, token, link_id=lid)
                for r in recs:
                    nm = str(_pick(r, "剧名", "片名") or "").strip()
                    url = str(_pick(r, "链接", "链接🔗") or "").strip()
                    m = re.search(r'(https?://\S+)', url)
                    if m:
                        url = m.group(1).strip()
                    dt = str(_pick(r, "更新日期", "日期") or "").strip()
                    if not url and not nm:
                        continue
                    all_recs.append({
                        "b": KS2_BOARD_MAP.get(name, name),          # 板块：细分归大类（电视剧/电影），纪录片等保持
                        "n": nm,                                     # 名称
                        "u": url,                                    # 链接
                        "p": platform_from_url(url),                 # 网盘（按链接推断）
                        "t": name if name in KS2_BOARD_MAP else "",   # 原细分作标签（国剧/阿里电影…），不丢分类
                        "d": dt[:10],                                # 日期
                        "src": "金山2",
                    })
                    cnt += 1
                page += 1
                if not token or not recs:
                    break
        log(f"  [金山2] {name} {cnt} 条")
    log(f"  [金山2] 全量 {len(all_recs)} 条")
    return all_recs


def merge_multi(groups):
    """多源合并：按组顺序优先，链接完全相同只保留先出现的那条。

    传入顺序即优先级（实测后的取舍）：
      金山「最近更新」（有日期/简介/封面）> 金山历史最近更新 >
      金山资源归档（板块分类细，宁可保它）> 飞书1（有上传日期/解压密码，
      但 6649/7953 条没填资源类型，板块粗）。
    同一条资源在金山和飞书都有时，留在金山板块里更利于筛选。
    没有链接的记录无法判重，一律保留，不能静默丢。
    """
    seen = set()
    result = []
    dup = 0
    for group in groups:
        for r in group:
            key = (r.get("u") or "").strip().rstrip("/").lower()
            if not key:
                result.append(r)
                continue
            if key in seen:
                dup += 1
                continue
            seen.add(key)
            result.append(r)
    return result, dup


def main(src="all"):
    """抓取入口。src: "all"=全部源 / "kingshan1"=仅金山 / "feishu1"=仅飞书。"""
    t0 = time.time()
    # 先建库（幂等，不需要锁；SQLite 单文件，建表是毫秒级）
    try:
        init_db()
    except Exception as e:
        log(f"! 数据库初始化失败（封面/库功能会降级）：{e}", force=True)
    log("=" * 52, force=True)
    log(f"开始抓取资源仓库（源：{src}）", force=True)

    # ---- 前置检查：脚本存在 + 凭证有效（失效则扫码）----
    # 凭证属于金山1/金山2（都走 kdocs-cli，recent 轻量模式也走）；飞书走 lark-cli 自己的登录态
    if src in ("all", "kingshan1", "kingshan2", "recent") and not os.path.exists(KDOCS_CLI):
        log(f"✗ 找不到 kdocs-cli：{KDOCS_CLI}", force=True)
        write_status("error", f"找不到 kdocs-cli：{KDOCS_CLI}")
        return 2

    # ---- 串行化：同一时间只允许一个抓取进程 ----
    if not acquire_lock():
        write_status("error", "已有抓取任务在运行且等待超时，已保留上次数据。")
        return 6

    try:
        return _run(t0, src)
    finally:
        release_lock()


def _run(t0, src="all"):
    if (_PRIVATE_DISABLE >= {"kingshan1", "kingshan2", "feishu1"}
            and not _generic_sources()):
        write_status("no_source", "所有上游源均未启用：请在后台设置页（/settings.html）启用后重试")
        return 0
    """实际抓取流程（已持有锁）。每个源独立容错：失败的源沿用上次数据，
    成功的源正常更新，绝不因为一个上游挂掉而丢另一个源的数据。"""
    # 金山1/金山2/recent 凭证检查（飞书走 lark-cli 自己的登录态，失败按源报错）
    if src in ("all", "kingshan1", "kingshan2", "recent") and not ensure_auth():
        return 3

    os.makedirs(DATA_DIR, exist_ok=True)

    # ---- 读取上一次的完整数据，按来源分桶，供失败/未跑的源回填 ----
    prev_by_board = {}    # 金山1 · 资源归档：按板块回填
    prev_recent = []      # 金山1 · 最近更新：滚动窗口，历史必须留存
    prev_feishu = []      # 飞书1
    prev_ks2 = []         # 金山2
    prev_manual = []      # 手动添加（界面逐条加的，同步时永远保留，不丢）
    prev_tg = []          # 电报1（tg_fetch.py 采集）
    try:
        if os.path.exists(RECORDS_PATH):
            with open(RECORDS_PATH, "r", encoding="utf-8") as f:
                prev = json.load(f)
            for r in prev:
                s = r.get("src")
                if s == "最近更新":
                    prev_recent.append(r)
                elif s == "飞书1":
                    prev_feishu.append(r)
                elif s == "金山2":
                    prev_ks2.append(r)
                elif s == "手动添加":
                    prev_manual.append(r)
                elif s == "电报1":
                    prev_tg.append(r)
                else:
                    prev_by_board.setdefault(r.get("b"), []).append(r)
    except Exception as e:
        log(f"  ! 读取旧数据失败（不影响本轮）：{e}", force=True)

    source_stat = {}      # 每个上游的同步结果，写进 meta 供界面提示

    # ---- 金山接口配额预检（金山1/金山2 同一账号、共用免费次数）----
    # 今天已确认过用尽 → 本轮直接全部沿用，一个请求都不发；
    # 没确认过 → 先发一个最小请求探一下，配额不够几秒内结束，不空跑几分钟。
    quota_dead = False
    if src in ("all", "kingshan1", "kingshan2", "recent") and (
            "kingshan1" not in _PRIVATE_DISABLE or "kingshan2" not in _PRIVATE_DISABLE):
        if _quota_dead_today():
            quota_dead = True
            log(f"  ⏸ 今天已确认{QUOTA_MSG}，本轮直接沿用上次数据（预检跳过）", force=True)
        else:
            try:
                call_cli(SHEETS[0][0], None)      # 只拉第 1 页，成本极小
            except Exception as e:
                if _is_quota_err(e) and "次数已用尽" in str(e):
                    quota_dead = True
                    _mark_quota_dead()
                    log(f"  ⏸ 同步前预检：{QUOTA_MSG}，本轮全部沿用上次数据", force=True)
                # 其他异常（网络抖动等）不拦截，交给正常抓取流程的重试

    # ================= 源 1：金山1（资源归档 + 最近更新） =================
    archive = None        # None = 本轮没跑成，合并时沿用上次数据
    recent = None
    if src in ("all", "kingshan1") and "kingshan1" not in _PRIVATE_DISABLE:
        records = []          # 扁平记录，供界面用
        failed = []
        reused = []

        for idx, (sid, name) in enumerate(SHEETS, 1):
            # 配额用尽：剩余表不再请求（反正都是同样的错），全部沿用上次数据
            if quota_dead:
                old = prev_by_board.get(name) or []
                if old:
                    records.extend(old)
                    reused.append(name)
                continue

            if idx > 1:
                time.sleep(SHEET_GAP_SEC)       # 表间留间隔，减缓配额消耗

            recs = None
            for attempt in range(1, SHEET_TRIES + 1):
                try:
                    recs = fetch_sheet(sid, name)
                    break
                except Exception as e:
                    log(f"  ✗ [{name}] 第 {attempt} 轮失败：{e}", force=True)
                    if _is_quota_err(e):
                        # 当日配额耗尽要到明早才恢复，冷却重试只是白烧时间
                        quota_dead = True
                        _mark_quota_dead()
                        log(f"    ⏸ {QUOTA_MSG}，停止重试，其余表沿用上次数据", force=True)
                        break
                    if attempt < SHEET_TRIES:
                        log(f"    冷却 {SHEET_COOLDOWN}s 后重试整表", force=True)
                        time.sleep(SHEET_COOLDOWN)

            # 本轮失败 → 回填上一次的数据
            if recs is None:
                old = prev_by_board.get(name) or []
                if old:
                    records.extend(old)
                    log(f"  [{idx:2d}/{len(SHEETS)}] {name:6s} {len(old):5d} 条  ← 沿用上次数据",
                        force=True)
                    reused.append(name)
                else:
                    failed.append(name)
                continue

            valid = 0
            for r in recs:
                url = (r.get("链接") or "").strip()
                nm = (r.get("名称") or "").strip()
                if not url and not nm:
                    continue
                records.append({
                    "b": name,                                   # 板块
                    "n": nm,                                     # 名称
                    "u": url,                                    # 链接
                    "p": (r.get("网盘") or "").strip(),          # 网盘
                    "t": (r.get("标签") or "").strip(),          # 标签
                })
                valid += 1

            log(f"  [{idx:2d}/{len(SHEETS)}] {name:6s} {valid:5d} 条")

        if failed:
            log(f"  ! [金山1] 有 {len(failed)} 张表彻底无数据：{failed}", force=True)
        if reused:
            log(f"! [金山1] 本轮 {len(reused)} 张表沿用了上次数据：{reused}", force=True)

        if not records:
            log("✗ [金山1] 未取到任何记录，本轮沿用上次数据", force=True)
            source_stat["金山1"] = {
                "ok": False, "fresh": False,
                "count": sum(len(v) for v in prev_by_board.values()) + len(prev_recent),
                "detail": "抓取失败，沿用上次数据",
                "error": "未取到任何记录",
            }
        else:
            archive = records

            # ---- 抓「最近更新」（独立的一张表，资源归档里没有这些新条目）----
            # 失败不致命：回填上次的最近更新数据，保证合并结果不缺这块。
            if quota_dead:
                log(f"  ⏸ {QUOTA_MSG}，「最近更新」沿用上次数据", force=True)
                recent = None
            else:
                try:
                    time.sleep(SHEET_GAP_SEC)
                    recent = fetch_recent()
                except Exception as e:
                    log(f"  ! [金山1]「最近更新」抓取失败：{e}（回填上次数据）", force=True)
                    recent = None

            if recent is None:
                recent = prev_recent or []
                if recent:
                    log(f"  ! [金山1] 沿用上次「最近更新」{len(recent)} 条", force=True)
            if not recent:
                log("  ! [金山1] 本轮没有「最近更新」数据，仅使用资源归档", force=True)

            detail = f"归档 {len(archive)} + 最近更新 {len(recent)}"
            if reused:
                detail += f"，{len(reused)} 张表沿用上次"
            if quota_dead:
                detail += f"；{QUOTA_MSG}，本轮预检后提前结束"
            source_stat["金山1"] = {
                "ok": not failed, "fresh": True,
                "count": len(archive) + len(recent),
                "detail": detail,
                **({"error": f"板块无数据：{'、'.join(failed)}"} if failed else {}),
                **({"quota": True} if quota_dead else {}),
            }
    elif src == "recent":
        # 轻量模式：只拉「最近更新」一张表（1~2 个请求，配额最省）。
        # 资料归档/金山2/飞书1 全部沿用上次数据——归档变化少，影视/飞书上游已停更。
        if quota_dead:
            recent = prev_recent or []
            log(f"  ⏸ {QUOTA_MSG}，「最近更新」沿用上次数据", force=True)
        else:
            try:
                recent = fetch_recent()
            except Exception as e:
                log(f"  ! [金山1]「最近更新」抓取失败：{e}（回填上次数据）", force=True)
                recent = None
            if recent is None:
                recent = prev_recent or []
                if recent:
                    log(f"  ! [金山1] 沿用上次「最近更新」{len(recent)} 条", force=True)
        archive_count = sum(len(v) for v in prev_by_board.values())
        source_stat["金山1"] = {
            "ok": True, "fresh": True,
            "count": len(recent),
            "detail": (f"轻量模式：最近更新 {len(recent)} 条"
                       f"（归档 {archive_count} 条沿用上次，最省配额）"),
            **({"quota": True} if quota_dead else {}),
        }
        log(f"  [轻量] 「最近更新」{len(recent)} 条，归档/金山2/飞书沿用上次", force=True)
    else:
        source_stat["金山1"] = {
            "ok": True, "fresh": False,
            "count": sum(len(v) for v in prev_by_board.values()) + len(prev_recent),
            "detail": "本轮未跑，沿用上次数据",
        }

    # ================= 源 2：飞书1（cunlove 共建 · 数据表） =================
    feishu = None
    if src in ("all", "feishu1") and "feishu1" not in _PRIVATE_DISABLE:
        try:
            feishu = fetch_feishu_all()
        except Exception as e:
            log(f"  ✗ [飞书1] 抓取失败：{e}（回填上次数据）", force=True)
            feishu = None
        if feishu:
            source_stat["飞书1"] = {
                "ok": True, "fresh": True,
                "count": len(feishu), "detail": f"全量 {len(feishu)} 条",
            }
        else:
            feishu = prev_feishu or []
            source_stat["飞书1"] = {
                "ok": False, "fresh": False, "count": len(feishu),
                "detail": "抓取失败，沿用上次数据", "error": "抓取失败",
            }
    else:
        source_stat["飞书1"] = {
            "ok": True, "fresh": False, "count": len(prev_feishu),
            "detail": "本轮未跑，沿用上次数据",
        }

    # ================= 源 3：金山2（影视类 9 个子表） =================
    ks2 = None
    if quota_dead and src in ("all", "kingshan2"):
        log(f"  ⏸ {QUOTA_MSG}，金山2 跳过（沿用上次数据）", force=True)
        ks2 = prev_ks2 or []
        source_stat["金山2"] = {
            "ok": False, "fresh": False, "count": len(ks2),
            "detail": f"{QUOTA_MSG}，沿用上次数据", "error": QUOTA_MSG,
        }
    elif src in ("all", "kingshan2") and "kingshan2" not in _PRIVATE_DISABLE:
        try:
            ks2 = fetch_kingshan2()
        except Exception as e:
            log(f"  ✗ [金山2] 抓取失败：{e}（回填上次数据）", force=True)
            ks2 = None
        if ks2:
            source_stat["金山2"] = {
                "ok": True, "fresh": True,
                "count": len(ks2), "detail": f"全量 {len(ks2)} 条",
            }
        else:
            ks2 = prev_ks2 or []
            source_stat["金山2"] = {
                "ok": False, "fresh": False, "count": len(ks2),
                "detail": "抓取失败，沿用上次数据", "error": "抓取失败",
            }
    else:
        source_stat["金山2"] = {
            "ok": True, "fresh": False, "count": len(prev_ks2),
            "detail": "本轮未跑，沿用上次数据",
        }

    # ---- 组装合并（没跑成/没跑的源已回填为上次数据）----
    if archive is None:
        archive = [r for rs in prev_by_board.values() for r in rs]
    if recent is None:
        recent = prev_recent
    if feishu is None:
        feishu = prev_feishu
    if ks2 is None:
        ks2 = prev_ks2
    # 历史最近更新只在金山本轮真正抓过时才作为独立组（否则与 recent 重复）
    history = prev_recent if (src in ("all", "kingshan1", "recent") and recent is not prev_recent) else []

    # 电报1：tg_fetch.py 的采集结果（data/tg_links.json）。文件存在就用最新，
    # 没有/损坏时沿用上次记录，都不存在则视为未启用该源。
    tg = prev_tg
    if os.path.exists(TG_LINKS_PATH):
        try:
            with open(TG_LINKS_PATH, "r", encoding="utf-8") as f:
                tg = json.load(f) or []
            log(f"  [电报1] 读取采集结果 {len(tg)} 条")
        except Exception as e:
            log(f"  ! [电报1] 采集结果读取失败（沿用上次 {len(prev_tg)} 条）：{e}", force=True)
            tg = prev_tg

    # ---- 通用自定义源（url + format）：json_list / link_extract / rss ----
    # 只在「一键同步全部」或明确指定该源 id 时抓取；失败自动沿用上次数据。
    gen_all = []
    if src == "all":
        _want_gen = _generic_sources()
    else:
        _want_gen = [s for s in _generic_sources() if s.get("id") == src]
    for _gs in _want_gen:
        _gitems, _gstat = _fetch_generic_source(_gs, prev)
        source_stat[str(_gs.get("name") or _gs.get("id") or "自定义源").strip()] = _gstat
        gen_all.extend(_gitems)

    # 手动添加放最前：用户亲手加的条目优先级最高，同链接的上游数据不会顶掉它
    # （添加时已查重，正常不会重复；上游后来补发同链接时保用户编辑意图）。
    archived_count = len(archive)
    records, dup_count = merge_multi(
        [prev_manual, recent, history, archive, ks2, feishu, tg, gen_all])
    if records:
        detail = (f"金山归档 {archived_count} + 金山最近更新 {len(recent)}"
                  f" + 飞书1 {len(feishu)} + 金山2 {len(ks2)}")
        if len(prev_manual):
            detail += f" + 手动添加 {len(prev_manual)}（保留）"
        if len(tg):
            detail += f" + 电报1 {len(tg)}"
        if len(gen_all):
            detail += f" + 通用源 {len(gen_all)}"
        if dup_count:
            detail += f"，链接重复剔除 {dup_count} 条"
        log(f"  → 合并：{detail} = {len(records)} 条", force=True)
    else:
        log("✗ 所有源都没有数据，未覆盖旧数据", force=True)
        write_status("error", "所有上游都没有数据，已保留上次数据。")
        return 5

    # ---- 智能重分类：把飞书只有名称的资源按标题语义归入统一板块 ----
    # 规则见 smart_classify.py（本地词典 + 权重，零密钥可复现）。
    # 归并飞书旧板块（编程/AI/书籍文章…）避免雷同；机构名写进标签。
    # 金山1 正式板块不在重分类范围内，数据不动。
    try:
        import smart_classify
        cls_stat, org_stat = smart_classify.reclassify(records)
        log(f"  → 智能重分类：{len(cls_stat)} 个板块，识别机构标签 "
            f"{sum(org_stat.values())} 处（{len(org_stat)} 家）", force=True)
    except Exception as e:
        log(f"  ! 智能重分类跳过（不影响数据）：{e}", force=True)

    # ---- 下载封面（仅「最近更新」有封面字段）----
    # 放在合并后：按链接 hash 命名，用同样的 hash 做本地缓存判断，
    # 已下载过的跳过，不会每次同步都重新拉 140 张图。
    if quota_dead:
        log(f"  ⏸ {QUOTA_MSG}，本轮跳过封面下载（下次配额恢复后自动补）", force=True)
    else:
        try:
            download_covers(records)
        except Exception as e:
            log(f"  ! 封面下载整体失败（不影响数据入库）：{e}", force=True)

    # ---- 套用用户在界面里的手动编辑（user_edits.json 覆盖层）----
    # 必须在重分类和封面下载之后：界面里改的板块/标签/名称/封面永远赢，
    # 上游同步、智能分类都不能覆盖用户亲手改的内容。
    try:
        n_edit = apply_user_edits(records)
        if n_edit:
            log(f"  → 已套用界面手动编辑 {n_edit} 条（同步不覆盖）", force=True)
    except Exception as e:
        log(f"  ! 用户编辑套用失败（不影响同步）：{e}", force=True)

    # ---- 写入 SQLite 数据库（主存储）----
    fetched_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        save_to_db(records, fetched_at)
    except Exception as e:
        log(f"  ! 数据库写入失败：{e}", force=True)
    try:
        prune_covers(records)
    except Exception:
        pass

    # ---- 统计 ----
    # 板块条数在合并之后按实际记录重算（去重会吃掉少量重复条目）。
    # 金山板块按 SHEETS 固定顺序在前，飞书等新板块按条数从多到少追加在后。
    from collections import Counter
    cnt = Counter(r["b"] for r in records)
    board_stat = [{"name": name, "count": cnt.pop(name, 0)} for _, name in SHEETS]
    for name, n in cnt.most_common():
        board_stat.append({"name": name, "count": n})
    board_stat = [b for b in board_stat if b["count"] > 0]

    plat = Counter(r["p"] or "未标注" for r in records)
    tag = Counter()
    for r in records:
        parts = [x.strip() for x in r["t"].replace("；", ";").replace("，", ";")
                 .replace("、", ";").split(";") if x.strip()]
        if not parts:
            tag["未分类"] += 1
        for x in parts:
            tag[x] += 1

    total = len(records)

    # ---- 原子写入：先写临时文件，成功后再替换 ----
    def atomic_write(path, obj):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)

    atomic_write(RECORDS_PATH, records)

    elapsed = round(time.time() - t0, 1)
    # 停更提示写进每个源的状态里（界面同步完成后展示）
    for _k, _note in SOURCE_STALE_NOTES.items():
        if _k in source_stat:
            source_stat[_k]["note"] = _note
    meta = {
        "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "total": total,
        "boards": board_stat,
        "platforms": dict(plat.most_common()),
        "tags": dict(tag.most_common(80)),
        "elapsed_sec": elapsed,
        "source": ("多上游合并：金山1（资源归档.dbt + 最近更新.dbt）"
                   "+ 飞书1（cunlove 共建 · 数据表）+ 金山2（网盘资源分类汇总 · 影视9表）"),
        "sheets": len(SHEETS),
        "sources": source_stat,                # 每个上游的同步结果（界面提示用）
        "archive_total": archived_count,       # 金山资源归档本轮条数
        "recent_total": len(recent),           # 金山最近更新（上游当前窗口）条数
        "feishu_total": len(feishu),           # 飞书1 本轮条数
        "ks2_total": len(ks2),                 # 金山2 本轮条数
        "dup_removed": dup_count,              # 因链接完全重复被剔除的条数
    }
    atomic_write(META_PATH, meta)

    log(f"✓ 完成：{total} 条（金山归档 {archived_count} + 金山最近更新 {len(recent)}"
        f" + 飞书1 {len(feishu)} + 金山2 {len(ks2)}），耗时 {elapsed}s", force=True)

    # ---- 顺手导出 Excel（失败不影响主流程） ----
    try:
        xlsx = export_xlsx(records, meta)
        log(f"  ✓ Excel 已更新：{os.path.basename(xlsx)}")
    except Exception as e:
        log(f"  ! Excel 导出跳过：{e}")

    # ---- 资料归档全量成功记账（供自动任务判断「距上次全量多久」）----
    # 条件：本轮跑的是归档且真抓到了新数据（不是沿用）——手动全量、自动全量都算
    if src in ("all", "kingshan1") and archive is not None and not quota_dead:
        try:
            with open(FULL_OK_PATH, "w") as f:
                f.write(str(time.time()))
        except Exception:
            pass

    # 有上游失败时仍算 ok（本地数据不残缺），但把哪个源出问题写清楚
    bad = [f"{k}：{v['error']}" for k, v in source_stat.items() if v.get("error")]
    if quota_dead and src in ("all", "kingshan1", "kingshan2", "recent"):
        write_status("ok", f"同步结束：{QUOTA_MSG}，本轮已尽快停止，"
                       f"数据沿用上次成功结果（共 {total} 条）。明天 08:00 后再同步即可")
    elif bad:
        write_status("ok", f"同步完成：{total} 条；部分上游沿用旧数据 —— {'；'.join(bad)}")
    else:
        write_status("ok", f"抓取成功：{total} 条，耗时 {elapsed}s")
    return 0


def export_xlsx(records, meta):
    """导出 xlsx 到 data/ 供界面下载按钮使用。openpyxl 缺失时抛异常由调用方忽略。"""
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter
    except ImportError:
        raise RuntimeError("openpyxl 未安装")

    HDR_FILL = PatternFill("solid", fgColor="2F5597")
    HDR_FONT = Font(color="FFFFFF", bold=True, size=11)
    THIN = Side(style="thin", color="D9D9D9")
    BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
    LINK_FONT = Font(color="0563C1", underline="single")

    def head(ws, n, widths):
        for c in range(1, n + 1):
            cell = ws.cell(row=1, column=c)
            cell.fill, cell.font = HDR_FILL, HDR_FONT
            cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.freeze_panes = "A2"
        ws.row_dimensions[1].height = 24
        for i, w in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(i)].width = w

    def frame(ws, ncol, link_col=None, wrap_col=None):
        for row in ws.iter_rows(min_row=2, max_row=ws.max_row, max_col=ncol):
            for cell in row:
                cell.border = BORDER
                cell.alignment = Alignment(vertical="center",
                                           wrap_text=(cell.column == wrap_col))
            if link_col and row[link_col - 1].value:
                row[link_col - 1].hyperlink = row[link_col - 1].value
                row[link_col - 1].font = LINK_FONT

    wb = Workbook()

    # 全部资源
    ws = wb.active
    ws.title = "全部资源"
    ws.append(["序号", "板块", "资源名称", "网盘链接", "网盘平台", "标签", "更新日期", "来源"])
    for i, r in enumerate(records, 1):
        ws.append([i, r["b"], r["n"], r["u"], r["p"], r["t"],
                   r.get("d") or "", r.get("src") or "资源归档"])
    head(ws, 8, [7, 12, 58, 44, 12, 20, 12, 11])
    frame(ws, 8, link_col=4, wrap_col=3)
    ws.auto_filter.ref = f"A1:H{ws.max_row}"

    # 板块 / 平台 / 标签 汇总
    def summary(title, pairs):
        w = wb.create_sheet(title)
        label = {"板块汇总": "板块", "平台汇总": "网盘平台", "标签汇总": "标签"}[title]
        w.append([label, "资源数量", "占比"])
        tot = len(records)
        for k, v in pairs:
            w.append([k, v, f"{v/tot:.1%}"])
        head(w, 3, [20, 12, 12])
        frame(w, 3)

    from collections import Counter
    summary("板块汇总", [(b["name"], b["count"]) for b in meta["boards"]])
    summary("平台汇总", list(Counter(r["p"] or "未标注" for r in records).most_common()))
    tagc = Counter()
    for r in records:
        parts = [x.strip() for x in r["t"].replace("；", ";").replace("，", ";")
                 .replace("、", ";").split(";") if x.strip()]
        if not parts:
            tagc["未分类"] += 1
        for x in parts:
            tagc[x] += 1
    summary("标签汇总", tagc.most_common())

    # 各板块分表
    # 「最近更新」不再是一个板块（条目已归入各自真实板块），改为单独一张表：
    # 它本身就是按天推送的新资源清单，用户更需要「最近这几天推了什么」。
    import re as _re
    for b in meta["boards"]:
        sub = [r for r in records if r["b"] == b["name"]]
        if not sub:
            continue
        safe = _re.sub(r"[\\/*?:\[\]]", "_", b["name"])[:28]
        w = wb.create_sheet(safe)
        w.append(["序号", "资源名称", "网盘链接", "网盘平台", "标签"])
        for i, r in enumerate(sub, 1):
            w.append([i, r["n"], r["u"], r["p"], r["t"]])
        head(w, 5, [7, 58, 44, 12, 20])
        frame(w, 5, link_col=3, wrap_col=2)

    # 「最近更新」单独一张表：按日期倒序，带简介，放在板块表之后
    nw_recs = [r for r in records if r.get("src") == "最近更新"]
    if nw_recs:
        nw_recs = sorted(nw_recs, key=lambda x: x.get("d") or "", reverse=True)
        w = wb.create_sheet("最近更新")
        w.append(["序号", "资源名称", "简介", "板块", "网盘链接",
                  "网盘平台", "原始分类", "更新日期"])
        for i, r in enumerate(nw_recs, 1):
            w.append([i, r["n"], r.get("s") or "", r["b"], r["u"], r["p"],
                      r.get("o") or r["t"], r.get("d") or ""])
        head(w, 8, [7, 46, 58, 12, 44, 12, 14, 12])
        frame(w, 8, link_col=5, wrap_col=3)
        w.auto_filter.ref = f"A1:H{w.max_row}"

    path = os.path.join(DATA_DIR, "资源仓库_完整清单.xlsx")
    tmp = path + ".tmp"
    wb.save(tmp)
    os.replace(tmp, path)
    return path


if __name__ == "__main__":
    # 用法：python fetch.py [--src all|kingshan1|kingshan2|feishu1|recent]，默认全部源
    # recent = 轻量模式：只拉「最近更新」，归档/金山2/飞书沿用上次数据（最省配额）
    _src = "all"
    if "--src" in sys.argv:
        _i = sys.argv.index("--src")
        if _i + 1 < len(sys.argv):
            _src = sys.argv[_i + 1]
    try:
        sys.exit(main(_src))
    except KeyboardInterrupt:
        log("已中断", force=True)
        sys.exit(130)
    except Exception as e:
        log(f"✗ 未预期异常：{e}", force=True)
        sys.exit(1)