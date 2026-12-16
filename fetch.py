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
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime

# ---------------- 配置 ----------------
LINK_ID = "cua8CdQe0yTL"          # 资源归档.dbt 的分享链接 ID
# kdocs-cli 路径自适应：优先用 PATH 里的，找不到再用各平台默认安装位置
KDOCS_CLI = shutil.which("kdocs-cli") or (
    r"C:\Users\Administrator\.local\bin\kdocs-cli.exe" if os.name == "nt"
    else os.path.expanduser("~/.local/bin/kdocs-cli")
)

# 「最近更新」是知识库里另一个独立的表（每天推 10 条），不在资源归档里面。
# 只抓资源归档会漏掉当天新增的资源，所以两个都要抓，本地合并。
RECENT_LINK_ID = "cdbuEcbuQyvf"
RECENT_SHEET_ID = 6               # 该表只有一张数据表「网盘资源」

# 「最近更新」的分类 → 资源归档的板块名。
# 两张表是不同人维护的，分类称呼不完全一致：「最近更新」叫「搞钱相关」，
# 资源归档叫「赚钱相关」；「最近更新」叫「电视剧/电影/动漫」，资源归档统一叫
# 「影视动漫」。不映射直接放进去会冒出近义重名的板块，筛选栏一片混乱。
# 映射不到的新分类落「其他资料」，不会丢。
RECENT_CATEGORY_MAP = {
    "搞钱相关": "赚钱相关",
    "知识课程": "知识技能",
    "AI资料": "AI相关",
    "电视剧": "影视动漫",
    "电影": "影视动漫",
    "动漫": "影视动漫",
    "游戏": "游戏",
    "电子书": "电子书",
    "备考资料": "备考资料",
    "素材模板": "素材模板",
    "软件插件": "素材模板",
    "教育资源": "教育资料",
    "有声音频": "音频节目",
}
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
META_PATH = os.path.join(DATA_DIR, "meta.json")
STATUS_PATH = os.path.join(DATA_DIR, "status.json")
LOG_PATH = os.path.join(DATA_DIR, "fetch.log")
DB_PATH = os.path.join(DATA_DIR, "resources.db")   # SQLite 数据库（主存储）
COVER_DIR = os.path.join(DATA_DIR, "covers")       # 封面图本地缓存

# sheet_id : 板块名  —— 顺序即界面展示顺序
SHEETS = [
    (1,  "知识技能"),
    (7,  "赚钱相关"),
    (8,  "AI相关"),
    (4,  "素材模板"),
    (5,  "教育资料"),
    (6,  "备考资料"),
    (10, "音频节目"),
    (3,  "电子书"),
    (9,  "其他资料"),
    (21, "游戏"),
    (22, "影视动漫"),
]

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


def merge_records(archive, recent, history=None):
    """合并三方，按链接去重，保证「点同步就能看到最新、且历史不丢」。

    优先级：本轮「最近更新」 > 历史「最近更新」 > 本轮「资源归档」

    为什么要带 history（历史最近更新）：上游「最近更新」是个**滚动窗口**，
    只留最近十几天的条目，老条目会被上游删掉。如果不把本地历史带上，
    上游一滚走，本地查询系统里的旧条目就跟着消失了——那用户点同步反而丢数据。

    为什么按链接去重而不按名称：实测有 11 条同名但链接不同的记录，它们指向
    不同的网盘文件（同一门课不同时间发的不同分享链接），都有价值，不能当重复删。
    只有链接完全相同的才算同一条——此时优先留「最近更新」那份（有日期/简介，字段更全）。
    """
    seen = {}
    result = []

    dup_archive = 0     # 被「最近更新」吃掉的资源归档条目数（真正的链接重复）
    added_hist = 0      # 本轮上游没有、靠本地历史补回来的老条目数

    for group in (recent or [], history or [], archive or []):
        for r in group:
            key = (r.get("u") or "").strip().rstrip("/").lower()
            if not key:
                # 没链接的记录无法判重，直接保留，不能静默丢
                result.append(r)
                continue
            if key in seen:
                if group is archive:
                    dup_archive += 1
                continue
            if group is history:
                added_hist += 1
            seen[key] = r
            result.append(r)

    return result, dup_archive, added_hist


def main():
    t0 = time.time()
    # 先建库（幂等，不需要锁；SQLite 单文件，建表是毫秒级）
    try:
        init_db()
    except Exception as e:
        log(f"! 数据库初始化失败（封面/库功能会降级）：{e}", force=True)
    log("=" * 52, force=True)
    log("开始抓取资源仓库", force=True)

    # ---- 前置检查：脚本存在 + 凭证有效（失效则扫码） ----
    if not os.path.exists(KDOCS_CLI):
        log(f"✗ 找不到 kdocs-cli：{KDOCS_CLI}", force=True)
        write_status("error", f"找不到 kdocs-cli：{KDOCS_CLI}")
        return 2

    # ---- 串行化：同一时间只允许一个抓取进程 ----
    if not acquire_lock():
        write_status("error", "已有抓取任务在运行且等待超时，已保留上次数据。")
        return 6

    try:
        return _run(t0)
    finally:
        release_lock()


def _run(t0):
    """实际抓取流程（已持有锁）。"""
    if not ensure_auth():
        return 3

    os.makedirs(DATA_DIR, exist_ok=True)

    # ---- 逐表抓取 ----
    # 策略：已抓到的表用新数据；本轮失败的表沿用上一次成功的数据（增量保留）。
    # 上游接口有累计配额限制（约 5000 条/窗口），一次全量抓常常抓不完；
    # 靠「增量更新」机制，多跑几轮就能把全部板块都拿到，且数据永不残缺。
    records = []          # 扁平记录，供界面用
    board_stat = []
    failed = []
    reused = []

    # 读取上一次的完整数据，供本轮失败的表回填
    prev_by_board = {}
    prev_recent = []          # 上次的「最近更新」记录，本轮抓失败时回填
    prev_meta = None
    try:
        if os.path.exists(RECORDS_PATH):
            with open(RECORDS_PATH, "r", encoding="utf-8") as f:
                prev = json.load(f)
            for r in prev:
                if r.get("src") == "最近更新":
                    prev_recent.append(r)
                else:
                    prev_by_board.setdefault(r.get("b"), []).append(r)
        if os.path.exists(META_PATH):
            with open(META_PATH, "r", encoding="utf-8") as f:
                prev_meta = json.load(f)
    except Exception as e:
        log(f"  ! 读取旧数据失败（不影响本轮）：{e}", force=True)

    for idx, (sid, name) in enumerate(SHEETS, 1):
        if idx > 1:
            time.sleep(SHEET_GAP_SEC)       # 表间留间隔，减缓配额消耗

        recs = None
        for attempt in range(1, SHEET_TRIES + 1):
            try:
                recs = fetch_sheet(sid, name)
                break
            except Exception as e:
                log(f"  ✗ [{name}] 第 {attempt} 轮失败：{e}", force=True)
                if attempt < SHEET_TRIES:
                    log(f"    冷却 {SHEET_COOLDOWN}s 后重试整表", force=True)
                    time.sleep(SHEET_COOLDOWN)

        # 本轮失败 → 回填上一次的数据
        if recs is None:
            old = prev_by_board.get(name) or []
            if old:
                records.extend(old)
                board_stat.append({"name": name, "count": len(old)})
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

        board_stat.append({"name": name, "count": valid})
        log(f"  [{idx:2d}/{len(SHEETS)}] {name:6s} {valid:5d} 条")

    if failed:
        # 有板块彻底没数据（既没抓到，也无旧数据可回填）→ 不覆盖，避免残缺
        log(f"✗ 有 {len(failed)} 张表无数据：{failed}；未覆盖旧数据", force=True)
        write_status("error", f"板块无数据：{', '.join(failed)}。已保留上次结果。")
        return 4

    if reused:
        log(f"! 本轮 {len(reused)} 张表沿用了上次数据：{reused}", force=True)

    if not records:
        log("✗ 未取到任何记录，未覆盖旧数据", force=True)
        write_status("error", "未取到任何记录，已保留上次数据。")
        return 5

    # ---- 抓「最近更新」（独立的一张表，资源归档里没有这些新条目） ----
    # 失败不致命：回填上次的最近更新数据，保证合并结果不缺这块。
    recent = None
    try:
        time.sleep(SHEET_GAP_SEC)
        recent = fetch_recent()
    except Exception as e:
        log(f"  ! 「最近更新」抓取失败：{e}（回填上次数据）", force=True)
        recent = None

    if recent is None:
        recent = prev_recent or []
        if recent:
            log(f"  ! 沿用上次「最近更新」{len(recent)} 条", force=True)
    if not recent:
        log("  ! 本轮没有「最近更新」数据，仅使用资源归档", force=True)

    # ---- 合并去重（本轮最近更新 + 历史最近更新 + 资源归档）----
    archived_count = len(records)
    records, dup_count, added_hist = merge_records(records, recent, prev_recent)
    if recent or prev_recent:
        detail = f"资源归档 {archived_count} 条 + 最近更新 {len(recent)} 条"
        if added_hist:
            detail += f" + 历史补回 {added_hist} 条"
        if dup_count:
            detail += f"，链接重复剔除 {dup_count} 条"
        log(f"  → 合并：{detail} = {len(records)} 条", force=True)

    # ---- 下载封面（仅「最近更新」有封面字段）----
    # 放在合并后：按链接 hash 命名，用同样的 hash 做本地缓存判断，
    # 已下载过的跳过，不会每次同步都重新拉 140 张图。
    try:
        download_covers(records)
    except Exception as e:
        log(f"  ! 封面下载整体失败（不影响数据入库）：{e}", force=True)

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
    # 板块条数要在合并之后按实际记录重算：去重会吃掉少量资源归档条目，
    # 沿用抓取时的计数会导致板块汇总和明细对不上。
    from collections import Counter
    cnt = Counter(r["b"] for r in records)
    board_stat = [{"name": b["name"], "count": cnt.pop(b["name"], 0)}
                  for b in board_stat]
    # 合并后新出现的板块（目前就是「最近更新」）按条数从多到少追加在后面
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
    meta = {
        "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "total": total,
        "boards": board_stat,
        "platforms": dict(plat.most_common()),
        "tags": dict(tag.most_common(80)),
        "elapsed_sec": elapsed,
        "source": "金山文档 · 资源仓库 / 资源归档.dbt + 最近更新.dbt",
        "sheets": len(SHEETS),
        "archive_total": archived_count,       # 资源归档本轮条数
        "recent_total": len(recent),          # 最近更新（上游当前窗口）条数
        "recent_history": len(prev_recent),   # 本地保留的历史最近更新条数
        "added_history": added_hist,          # 靠历史补回、上游已滚走的条数
        "dup_removed": dup_count,             # 因链接完全重复被剔除的条数
    }
    atomic_write(META_PATH, meta)

    log(f"✓ 完成：{total} 条（资源归档 {archived_count} + 最近更新 {len(recent)}"
        f"{' + 历史补回 ' + str(added_hist) if added_hist else ''}），耗时 {elapsed}s",
        force=True)

    # ---- 顺手导出 Excel（失败不影响主流程） ----
    try:
        xlsx = export_xlsx(records, meta)
        log(f"  ✓ Excel 已更新：{os.path.basename(xlsx)}")
    except Exception as e:
        log(f"  ! Excel 导出跳过：{e}")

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
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log("已中断", force=True)
        sys.exit(130)
    except Exception as e:
        log(f"✗ 未预期异常：{e}", force=True)
        sys.exit(1)