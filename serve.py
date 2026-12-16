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
import json
import os
import re
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from urllib.parse import quote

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
KDOCS_CLI_PATH = shutil.which("kdocs-cli") or (
    r"C:\Users\Administrator\.local\bin\kdocs-cli.exe" if os.name == "nt"
    else os.path.expanduser("~/.local/bin/kdocs-cli")
)
DEFAULT_PORT = 8765
PORT_RANGE = 20          # 8765 被占用时依次尝试后续端口

# ---- 上游同步状态（一次只允许一个同步任务） ----
_sync = {
    "running": False,
    "phase": "idle",        # idle | running | login | ok | auth_required | error
    "message": "",
    "login_url": None,      # 扫码登录授权链接（容器/远程场景：网页里点开确认）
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


def _sync_worker():
    """在本进程内直接跑一次抓取。

    历史坑：早先的版本把同步请求写成 data/sync.request 交给常驻调度器执行。
    但调度器是「nohup 启动的长生命周期进程」，那种进程树里 kdocs-cli（Go 程序）
    会稳定返回 rc=5 零输出；而本服务进程（由资源管理器/控制台正常启动）里调用
    完全正常（已用 5 种 creationflags 逐一实测通过）。因此改为自己执行，
    少一层转发，失败点也少一个。
    """
    with _sync_lock:
        _sync.update(running=True, phase="running", message="正在从上游抓取…",
                     started=time.time(), ended=None,
                     after_mtime=None)

    _slog("开始同进程抓取")
    rc = 1
    err = ""

    # ---- 凭证快查：容器里明确无凭证时，不进抓取流程（会逐表磨超时），
    #      直接转网页扫码授权（用户设计：点同步 → 检查凭证 → 出扫码链接）----
    if quick_auth_probe() == "none":
        _slog("凭证探测：无可用凭证，跳过抓取，直接转网页扫码授权")
        with _sync_lock:
            _sync.update(running=False, phase="auth_required", ended=time.time(),
                         message="尚未授权：正在获取 WPS 扫码链接…")
        threading.Thread(target=login_worker, daemon=True).start()
        return

    try:
        import contextlib
        import importlib.util
        import io

        spec = importlib.util.spec_from_file_location("_fetch_mod", FETCH_PY)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        # QUIET=True：凭证确认失效时走 fetch 的静默分支——只写 auth_required
        #   状态就返回，**不**在 fetch 内部阻塞弹登录（容器里链接出不来）
        # NO_LOGIN=False：保留凭证检查（True 会完全跳过检查硬抓，容器没凭证
        #   时逐表磨 180s 超时——就是「一直正在抓取」的根因，已实测）
        # 无凭证/失效的统一出口：下方 auth_required 分支自动转网页扫码
        mod.QUIET = True
        mod.NO_LOGIN = False

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc = mod.main()
    except Exception as e:
        import traceback
        err = f"{type(e).__name__}: {e}"
        _slog(f"抓取异常 {err}\n{traceback.format_exc()[-800:]}")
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
            tot = meta.get("total", "?")
            ar = meta.get("archive_total")
            rc_n = meta.get("recent_total")
            if ar is not None and rc_n is not None:
                _sync["message"] = (
                    f"同步完成：{tot} 条（归档 {ar} + 最新 {rc_n}"
                    f"{' + 历史 ' + str(meta.get('added_history')) if meta.get('added_history') else ''}）"
                    f"，耗时 {meta.get('elapsed_sec', '?')}s")
            else:
                _sync["message"] = f"同步完成：{tot} 条，耗时 {meta.get('elapsed_sec', '?')}s"
        elif kind == "auth_required":
            _sync["phase"] = "auth_required"
            _sync["message"] = "尚未授权或凭证已过期：正在获取 WPS 扫码链接…"
            _slog("凭证缺失/失效，自动转入网页扫码登录")
            # 网页化设计：点「同步上游」→ 没凭证 → 界面直接出扫码授权链接
            threading.Thread(target=login_worker, daemon=True).start()
        else:
            _sync["phase"] = "error"
            _sync["message"] = (status.get("message")
                                or err or f"抓取失败（rc={rc}），已保留上次数据")
    _slog(f"完成 phase={_sync['phase']} msg={_sync['message']}")


def quick_auth_probe():
    """凭证快查：ok=明确有效 / none=明确无凭证 / unknown=无法判定。

    背景（NAS 实测）：容器里没有任何凭证时，fetch.py 的 check_auth 无法把
    auth status 的返回明确归类（算「无法判定」→ 放行抓取），于是每张表的
    CLI 调用都磨到 180s 超时，界面永远卡「正在抓取」。这里在进抓取流程前
    先快速分类，明确无凭证就直接转网页扫码，不进抓取。
    """
    try:
        p = subprocess.run(
            [KDOCS_CLI_PATH, "auth", "status", "--verify"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=45, stdin=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW)
    except Exception:
        return "unknown"
    raw = (p.stdout or "") + (p.stderr or "")
    try:
        st = json.loads(raw)
        if isinstance(st, dict):
            # 字段兼容：Windows 返回 token_valid；Linux 容器实测返回
            # {"authenticated": false, "token": ""}（rc=0，2026-12-16 实锤）
            if "token_valid" in st:
                tv = st.get("token_valid")
            else:
                tv = st.get("authenticated")
            if tv is True:
                return "ok"
            if tv is False:
                return "none"
    except Exception:
        pass
    # Linux 容器：失败且零输出 ≈ 没登录（Windows 上同样现象另有含义——
    # nohup 启动进程的 stdio 异常，不能当无凭证，按 unknown 保守处理）
    if os.name == "posix" and p.returncode != 0 and not raw.strip():
        return "none"
    return "unknown"


def probe_cli():
    """诊断：在本进程内调用 kdocs-cli，返回是否有输出。

    用途：界面「同步上游」失败时，用它判断是「连不上上游」还是「进程环境坏了」。
    正常应全部 rc=0 且 out_len>0；若全部 rc=5 且 out_len=0，说明服务是以
    脱离会话的方式（如 nohup / 后台服务）启动的 —— 关掉用「打开查询界面.bat」重启。
    """
    import subprocess as sp
    out = {"python": sys.executable, "ppid": os.getppid()}
    for tag, flag in (("new_console", 0x00000010), ("no_window", 0x08000000)):
        try:
            p = sp.run([KDOCS_CLI_PATH, "auth", "status", "--verify"],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=60,
                       stdin=sp.DEVNULL, creationflags=flag)
            out[tag] = {"rc": p.returncode, "out_len": len(p.stdout or "")}
        except Exception as e:
            out[tag] = {"exc": repr(e)[:120]}
    return out


_LOGIN_URL_RE = re.compile(r"https?://[^\s'\"<>]+")


def do_login():
    """触发 WPS 扫码登录，并抓取 CLI 打印的授权链接。

    本机（Windows）：CLI 自己会弹浏览器，和以前一样。
    容器（NAS）：没有浏览器，CLI 会把授权链接打到 stdout——这里实时读出来
    放进 _sync['login_url']，网页横幅渲染成可点链接，用户在任意设备的
    浏览器里打开确认即可（云端回调，CLI 轮询拿到 token 后自动保存）。
    """
    _slog("开始扫码登录")
    try:
        p = subprocess.Popen(
            [KDOCS_CLI_PATH, "auth", "login", "--oauth-timeout", "600000"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, encoding="utf-8",
            errors="replace", creationflags=CREATE_NO_WINDOW)
    except Exception as e:
        _slog(f"登录启动异常 {e!r}")
        return False

    def _pump():
        """实时读子进程输出：提取授权链接；读完管道防止子进程阻塞。"""
        for line in p.stdout:
            if not _sync.get("login_url"):
                m = _LOGIN_URL_RE.search(line)
                if m and "wps.cn" in m.group(0):
                    url = m.group(0)
                    with _sync_lock:
                        _sync["login_url"] = url
                        _sync["message"] = "点击链接打开 WPS 授权页，确认登录（电脑/手机都行）…"
                    _slog(f"已捕获授权链接")

    t = threading.Thread(target=_pump, daemon=True)
    t.start()
    try:
        rc = p.wait(timeout=660)          # 10 分钟扫码 + 缓冲
    except subprocess.TimeoutExpired:
        p.kill()
        rc = None
        _slog("登录等待超时(660s)")
    t.join(timeout=3)
    _slog(f"登录结束 rc={rc} 捕获链接={bool(_sync.get('login_url'))}")
    return rc == 0


def login_worker():
    """后台线程：扫码登录 → 成功后立刻同步一次。"""
    with _sync_lock:
        _sync.update(running=True, phase="login",
                     message="正在获取 WPS 授权链接…",
                     login_url=None, started=time.time(), ended=None)
    ok = do_login()
    if not ok:
        with _sync_lock:
            _sync.update(running=False, phase="auth_required", ended=time.time(),
                         message="扫码未完成或超时。请再点一次「同步上游」获取新的授权链接。")
        _slog("扫码登录失败")
        return
    _slog("扫码登录成功，继续同步")
    with _sync_lock:
        _sync["running"] = False        # 先释放，交给 start_sync 正常占位
    start_sync()


def start_login():
    with _sync_lock:
        if _sync.get("running"):
            return False
        _sync["running"] = True         # 先占位，避免用户连点两次
        _sync["phase"] = "login"
    threading.Thread(target=login_worker, daemon=True).start()
    return True


def start_sync():
    """触发一次上游同步；已有任务在跑则返回 False。"""
    with _sync_lock:
        if _sync["running"]:
            return False
        _sync["phase"] = "running"     # 占位，防并发
        _sync["running"] = True
    threading.Thread(target=_sync_worker, daemon=True).start()
    return True


# ---- 内置定时抓取：服务开着就自动更新（不再依赖单独的后台调度进程） ----
AUTO_INTERVAL_HOURS = 6      # 抓取间隔（小时）
AUTO_FIRST_DELAY_MIN = 2     # 启动后首次抓取延迟（分钟）


def auto_loop():
    """定时抓取线程。服务一开着，数据就会自己保持新鲜。"""
    _slog(f"定时抓取已启动：每 {AUTO_INTERVAL_HOURS} 小时一次，"
          f"首次 {AUTO_FIRST_DELAY_MIN} 分钟后")
    time.sleep(AUTO_FIRST_DELAY_MIN * 60)
    while True:
        # 已有同步在跑（用户手点或上一轮未完）就跳过本轮
        with _sync_lock:
            busy = _sync["running"]
        if not busy:
            _slog("定时抓取开始")
            try:
                start_sync()
            except Exception as e:
                _slog(f"定时抓取启动失败 {e!r}")
        time.sleep(AUTO_INTERVAL_HOURS * 3600)


class Handler(http.server.SimpleHTTPRequestHandler):
    """静态文件服务；禁用缓存，确保拿到最新抓取的数据。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=BASE_DIR, **kwargs)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        super().end_headers()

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
        # /api/sync   → 触发一次上游同步（POST 更合适，但 GET 也支持便于测试）
        # /api/sync-status → 查询同步进度
        if path == "/api/env":
            keys = [k for k in os.environ if "proxy" in k.lower()]
            self.send_json({
                "sys_executable": sys.executable,
                "cwd": os.getcwd(),
                "proxy": {k: os.environ.get(k) for k in keys},
                "total_keys": len(os.environ),
            })
            return
        if path == "/api/sync-status":
            self.send_json(_sync)
            return
        if path == "/api/probe":
            # 诊断：本进程能否正常调用 kdocs-cli（排查环境故障用）
            self.send_json(probe_cli())
            return
        if path == "/api/login":
            # 界面横幅上的「扫码登录」：本进程内直接拉起登录，成功后自动同步
            started = start_login()
            self.send_json({
                "started": started,
                "message": "已打开登录窗口，请扫码" if started else "当前有任务在跑，请稍候",
            })
            return
        if path == "/api/sync":
            started = start_sync()
            self.send_json({
                "started": started,
                "running": _sync["running"],
                "message": "已开始同步" if started else "同步正在进行中，请稍候",
            })
            return
        super().do_GET()

    def do_HEAD(self):
        if self.path.split("?")[0].rstrip("/") in ("/download", "/download.xlsx"):
            self.send_xlsx(body=False)
            return
        super().do_HEAD()

    def send_cover(self, name):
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

    # 内置定时抓取：服务在跑，数据就自动保持最新
    if "--no-auto" not in sys.argv:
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