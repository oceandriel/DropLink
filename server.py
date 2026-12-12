# -*- coding: utf-8 -*-
"""
DropLink：局域网文件传输 + 文本剪贴板服务器（零依赖，仅 Python 标准库）

用法:
    python server.py
然后同一局域网（WiFi）下的手机/电脑浏览器访问:
    http://<本机IP>:2053

设计要点:
  1. 文件上传走「原始二进制 body + X-Filename 头」，
     避开 Python 3.13 已移除的 cgi 模块，也不需要解析 multipart。
  2. 文本走 SQLite 存 data/texts.db，相当于一个局域网共享剪贴板。
  3. 前端 3 秒轮询一次文件列表和文本列表，多端自动同步。
  4. 双栈监听（IPv4 + IPv6），自动把 IPv6 地址清理成人类可读格式。
"""
import json          # JSON 序列化/反序列化（API 返回、请求体解析）
import os            # 文件/路径操作
import re            # 正则，用来过滤非法文件名字符
import socket        # 网络接口，用来探测本机 IP 和绑定双栈 socket
import sqlite3       # 文本剪贴板持久化（Python 3 内置，零外部依赖）
import sys           # stdout 编码重配置、exit
import threading     # 多线程锁，保护 SQLite 并发写入
import time          # time_ns() 生成唯一 ID
import urllib.parse  # URL 解析、文件名解码、IPv6 方括号
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
try:
    from zoneinfo import ZoneInfo  # Python 3.9+，依赖系统 tzdata
except Exception:  # 极端环境兜底：用固定东八区
    ZoneInfo = None

# ========== 配置常量 ==========
PORT = int(os.environ.get("PORT", "2053"))               # 监听端口，可用环境变量 PORT 覆盖（Docker 部署用），默认 2053
BASE_DIR = os.path.dirname(os.path.abspath(__file__))   # 项目根目录（server.py 所在目录）
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")          # 收到的文件都存这里
DATA_DIR = os.path.join(BASE_DIR, "data")
TEXT_DB = os.path.join(DATA_DIR, "texts.db")            # 文本剪贴板 SQLite 数据库文件
MAX_TEXTS = 100                                         # 最多保留多少条文本（超出自动删旧的）
MAX_FILE_SIZE = 2 * 1024 ** 3                           # 单文件上限 2GB
MAX_TEXT_SIZE = 1024 * 1024                             # 单条文本上限 1MB

# ========== 时区（修复容器/跨平台时间不准） ==========
# 不依赖 libc 是否 honour TZ 环境变量：直接用 zoneinfo 取时区对象，
# 所有时间格式化都走它，Docker / Windows / Linux 表现一致。
TZ = os.environ.get("TZ", "Asia/Shanghai")
try:
    time.tzset()  # 让 C 库的 localtime 也同步（部分平台需要显式调用）
except Exception:
    pass

def _get_tz():
    if ZoneInfo is not None:
        for name in (TZ, "Asia/Shanghai"):
            try:
                return ZoneInfo(name)
            except Exception:
                continue
    return timezone(timedelta(hours=8))  # 兜底：固定东八区（上海无夏令时）

_tz = _get_tz()

def _now():
    """当前时间（带时区）"""
    return datetime.now(_tz)

def _fmt_time(dt):
    """文本条目时间：月-日 时:分:秒"""
    return dt.strftime("%m-%d %H:%M:%S")

def _fmt_file_time(ts):
    """文件 mtime 时间戳 → 月-日 时:分"""
    return datetime.fromtimestamp(ts, _tz).strftime("%m-%d %H:%M")

# ========== 全局状态 ==========
_lock = threading.Lock()  # SQLite 读写锁 —— ThreadingHTTPServer 每请求一个线程，
                          # 需要锁来防止多线程同时写 SQLite 导致 database is locked
_conn = None              # 全局 SQLite 连接，首次调用 _db_conn() 时创建


# ---------------- SQLite 存储工具 ----------------

def _db_conn():
    """获取全局 SQLite 连接（懒加载）。首次调用时建表，之后直接返回已创建的连接。"""
    global _conn
    if _conn is not None:
        return _conn
    # check_same_thread=False：允许多线程共享同一个连接（配合上面的 _lock 使用）
    _conn = sqlite3.connect(TEXT_DB, check_same_thread=False)
    # texts 表结构：id 为主键（用 time_ns 生成的字符串），其余为纯文本
    _conn.execute("""
        CREATE TABLE IF NOT EXISTS texts (
            id TEXT PRIMARY KEY,
            text TEXT NOT NULL,
            device TEXT,
            time TEXT
        )
    """)
    _conn.commit()
    return _conn


def load_texts():
    """读取全部文本（按 id 倒序 = 时间倒序，新的在前），最多 MAX_TEXTS 条。
    返回前端需要的 dict 列表格式。"""
    with _lock:
        cur = _db_conn().execute(
            "SELECT id, text, device, time FROM texts ORDER BY id DESC LIMIT ?",
            (MAX_TEXTS,)
        )
        rows = cur.fetchall()
    # 把 SQLite 行元组转成 dict
    return [{"id": r[0], "text": r[1], "device": r[2], "time": r[3]} for r in rows]


def add_text(entry):
    """插入一条新文本，并自动裁剪到只保留最近 MAX_TEXTS 条。
    裁剪用 SQL 子查询一次完成，比读出来再删更高效。"""
    with _lock:
        conn = _db_conn()
        conn.execute(
            "INSERT INTO texts (id, text, device, time) VALUES (?, ?, ?, ?)",
            (entry["id"], entry["text"], entry["device"], entry["time"])
        )
        # 保留最近 MAX_TEXTS 条，其余删除
        conn.execute(
            "DELETE FROM texts WHERE id NOT IN "
            "(SELECT id FROM texts ORDER BY id DESC LIMIT ?)",
            (MAX_TEXTS,)
        )
        conn.commit()


def delete_text(tid):
    """按 id 删除一条文本"""
    with _lock:
        conn = _db_conn()
        conn.execute("DELETE FROM texts WHERE id = ?", (tid,))
        conn.commit()


def _clean_ip(ip):
    """把 IPv6 地址清理成人类可读的形式。
    原因：服务器双栈监听（IPv6 socket 关闭 IPV6_V6ONLY），
    Windows 会把所有 IPv4 连接包装成 IPv4-mapped IPv6 地址。

    转换规则:
      ::ffff:x.x.x.x  →  x.x.x.x    （IPv4-mapped，最常见）
      ::1             →  127.0.0.1   （IPv6 本机回环）
      fe80::xxxx      →  原样保留   （链路本地，极少见）
      纯 IPv4         →  原样返回
    """
    if ip.startswith("::ffff:"):
        return ip[7:]
    if ip == "::1":
        return "127.0.0.1"
    return ip


def safe_filename(name):
    """清洗用户提供的文件名，防路径穿越和非法字符。
    只保留最后一级 basename，替换 \\ / : * ? " < > | 等为 _"""
    name = os.path.basename((name or "").strip().replace("\\", "/"))
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name)
    name = name.lstrip(".")
    return name or "未命名文件"


def unique_path(filename):
    """重名文件自动加 (1) (2) 后缀，绝不覆盖已有文件"""
    base, ext = os.path.splitext(filename)
    path = os.path.join(UPLOAD_DIR, filename)
    i = 1
    while os.path.exists(path):
        path = os.path.join(UPLOAD_DIR, "%s(%d)%s" % (base, i, ext))
        i += 1
    return path


def resolve_upload_path(name):
    """把用户提供的文件名解析成 uploads/ 下面的安全绝对路径。
    做了双保险：basename 过滤 + 最终路径必须仍在 UPLOAD_DIR 内"""
    filename = safe_filename(urllib.parse.unquote(name))
    path = os.path.abspath(os.path.join(UPLOAD_DIR, filename))
    # 双保险：最终路径必须还在 uploads 目录内
    if not path.startswith(os.path.abspath(UPLOAD_DIR) + os.sep):
        return None, None
    return path, filename


# ---------------- HTTP 处理器 ----------------

class Handler(BaseHTTPRequestHandler):
    """单文件 HTTP 处理器，全部路由写在 do_GET / do_POST / do_DELETE 里。"""
    server_version = "DropLink/1.0"
    protocol_version = "HTTP/1.1"  # 支持长连接，前端轮询更省 TCP 握手

    # ---- 通用响应工具 ----

    def _json(self, obj, code=200):
        """把 Python 对象序列化为 JSON 返回给客户端"""
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")  # 不缓存，轮询要实时
        self.end_headers()
        self.wfile.write(body)

    def _error(self, code, msg):
        """统一错误响应格式：{'ok': False, 'error': 'xxx'}"""
        self._json({"ok": False, "error": msg}, code)

    def _file_response(self, path, download_name):
        """流式发送文件（64KB 块读），大文件不吃内存。
        Content-Disposition 用 RFC 5987 编码，支持中文文件名下载保存"""
        size = os.path.getsize(path)
        quoted = urllib.parse.quote(download_name)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        # RFC 5987：中文文件名用 filename*=UTF-8''... 编码
        self.send_header("Content-Disposition",
                         "attachment; filename*=UTF-8''" + quoted)
        self.end_headers()
        with open(path, "rb") as f:
            while True:
                chunk = f.read(65536)  # 64KB 一块
                if not chunk:
                    break
                self.wfile.write(chunk)

    # 静态文件 MIME 映射，浏览器才能正确渲染
    MIME = {
        ".html": "text/html; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
        ".png": "image/png", ".jpg": "image/jpeg", ".svg": "image/svg+xml",
        ".ico": "image/x-icon",
    }

    def _static_response(self, path):
        """发送静态文件（index.html 等），按扩展名给 Content-Type"""
        ext = os.path.splitext(path)[1].lower()
        ctype = self.MIME.get(ext, "application/octet-stream")
        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with open(path, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def _read_body(self, limit):
        """读取请求体 bytes；超过 limit 返回 None，调用方可以发 413"""
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = 0
        if length > limit:
            return None
        return self.rfile.read(length) if length > 0 else b""

    def _query(self):
        """把 URL query string 解析成 dict"""
        return {k: v[0] for k, v in
                urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).items()}

    # ---- GET 路由 ----

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path

        # 主页
        if path in ("/", "/index.html"):
            try:
                self._static_response(os.path.join(BASE_DIR, "index.html"))
            except OSError:
                self._error(500, "index.html 不存在")

        # 列出所有已上传文件（前端轮询用）
        elif path == "/api/files":
            items = []
            for name in os.listdir(UPLOAD_DIR):
                fp = os.path.join(UPLOAD_DIR, name)
                if os.path.isfile(fp):
                    st = os.stat(fp)
                    items.append({
                        "name": name,
                        "size": st.st_size,
                        "mtime": _fmt_file_time(st.st_mtime),
                    })
            items.sort(key=lambda x: x["name"])
            self._json({"ok": True, "files": items})

        # 列出所有文本剪贴板条目（前端轮询用）
        elif path == "/api/text":
            self._json({"ok": True, "texts": load_texts()})

        # 下载文件：/files/xxx.png
        elif path.startswith("/files/"):
            fp, name = resolve_upload_path(path[len("/files/"):])
            if fp and os.path.isfile(fp):
                self._file_response(fp, name)
            else:
                self._error(404, "文件不存在")

        else:
            self._error(404, "没有这个路由")

    # ---- POST 路由 ----

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path

        # 文件上传：二进制 body + X-Filename 头（前端 encodeURIComponent 过文件名）
        if path == "/api/upload":
            raw_name = self.headers.get("X-Filename", "")
            fp, filename = resolve_upload_path(raw_name)
            if not fp:
                return self._error(400, "非法文件名")
            try:
                length = int(self.headers.get("Content-Length", 0))
            except ValueError:
                length = 0
            if length > MAX_FILE_SIZE:
                return self._error(413, "文件超过 2GB 上限")
            # 重名自动加 (1) (2)，不覆盖已有文件
            fp = unique_path(filename)
            received = 0
            try:
                with open(fp, "wb") as out:
                    while received < length:
                        chunk = self.rfile.read(min(65536, length - received))
                        if not chunk:
                            break
                        out.write(chunk)
                        received += len(chunk)
            except OSError as e:
                return self._error(500, "保存失败: %s" % e)
            print("[上传] %s (%.2f MB)" % (os.path.basename(fp), received / 1048576))
            self._json({"ok": True, "name": os.path.basename(fp), "size": received})

        # 提交文本剪贴板条目
        elif path == "/api/text":
            body = self._read_body(MAX_TEXT_SIZE)
            if body is None:
                return self._error(413, "文本太长")
            try:
                data = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return self._error(400, "请求体不是合法 JSON")
            text = str(data.get("text", "")).strip()
            if not text:
                return self._error(400, "内容为空")
            # 客户端 IP 清理 IPv6 映射 → 人类可读
            client_ip = _clean_ip(self.client_address[0])
            # 设备名：前端可能传昵称（如"我的iPhone"），也可能传默认值
            nick = str(data.get("device", "")).strip()[:20]
            if nick and nick != "某人" and nick != "未知设备":
                device = "%s (%s)" % (nick, client_ip)
            else:
                device = client_ip
            entry = {
                "id": str(time.time_ns()),                          # 纳秒时间戳当唯一 ID
                "text": text,
                "device": device,
                "time": _fmt_time(_now()),                         # 便于前端显示，不排序
            }
            add_text(entry)
            print("[文本] %s: %s" % (device, text[:30]))
            self._json({"ok": True, "entry": entry})

        else:
            self._error(404, "没有这个路由")

    # ---- DELETE 路由 ----

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}

        # 删除文件
        if parsed.path == "/api/files":
            fp, _ = resolve_upload_path(q.get("name", ""))
            if fp and os.path.isfile(fp):
                os.remove(fp)
                self._json({"ok": True})
            else:
                self._error(404, "文件不存在")

        # 删除某条文本剪贴板
        elif parsed.path == "/api/text":
            tid = q.get("id", "")
            delete_text(tid)
            self._json({"ok": True})

        else:
            self._error(404, "没有这个路由")

    # ---- 日志：只打一行摘要，别刷屏 ----

    def log_message(self, fmt, *args):
        pass  # 上传/文本已有专门 print 日志，静态资源和轮询静默

    def log_error(self, fmt, *args):
        """错误日志也清理 IP"""
        print("[错误] %s - %s" % (_clean_ip(self.client_address[0]), fmt % args))

    def address_string(self):
        """让 BaseHTTPRequestHandler.address_string() 返回清理后的 IP，
        这样任何间接调用 address_string() 的地方都不会看到 ::ffff: 或 ::1"""
        return _clean_ip(self.client_address[0])


# ---------------- 启动 ----------------

def lan_ips():
    """列出本机所有可用 IP（IPv4 + IPv6），打印在控制台方便知道该访问哪个地址。
    用 socket 探测而非 gethostname，更准确。"""
    ipv4 = set()
    ipv6 = set()
    # IPv4 地址
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127."):   # 排除回环
                ipv4.add(ip)
    except OSError:
        pass
    # 更靠谱的方式：UDP connect 到外网，系统自动选出口网卡 IP
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))         # Google DNS，不需要真的发包
        ipv4.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    # IPv6 地址（排除回环 ::1 和链路本地 fe80::）
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET6):
            ip = info[4][0]
            if not ip.startswith("::1") and not ip.startswith("fe80:"):
                ipv6.add(ip)
    except OSError:
        pass
    # 公网 IPv6（如果有）
    try:
        s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        s.connect(("2001:4860:4860::8888", 80))  # Google DNS6
        ip = s.getsockname()[0]
        if not ip.startswith("fe80:"):
            ipv6.add(ip)
        s.close()
    except OSError:
        pass
    return sorted(ipv4), sorted(ipv6)


def _url_host(ip):
    """IPv6 地址放进 URL 需要方括号，http://[::1]:2053 这样"""
    return "[%s]" % ip if ":" in ip else ip


def main():
    # 确保目录存在
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    os.makedirs(DATA_DIR, exist_ok=True)
    # Windows 控制台中文编码兼容
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    # ========== 绑定 socket ==========
    # 优先尝试 IPv6 双栈监听（:: 同时覆盖 IPv4+IPv6），
    # 失败则回退纯 IPv4（某些系统不支持 IPV6_V6ONLY=0）
    server = None
    try:
        class DualStackServer(ThreadingHTTPServer):
            address_family = socket.AF_INET6
            allow_reuse_address = True  # 允许快速重启时端口复用（TIME_WAIT）
            def server_bind(self):
                # 关闭 IPV6_V6ONLY 让 :: 同时接受 IPv4 连接（双栈）
                # 这样同一个端口同时处理 IPv4 和 IPv6，而且 IPv4 会被映射成
                # ::ffff:x.x.x.x —— 所以 _clean_ip() 才有意义
                self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                ThreadingHTTPServer.server_bind(self)
        server = DualStackServer(("::", PORT), Handler)
    except OSError:
        try:
            server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
        except OSError as e:
            print("启动失败: %s" % e)
            sys.exit(1)

    # ========== 打印启动信息 ==========
    print("=" * 46)
    print("  局域网文件传输 + 文本剪贴板 已启动")
    print("=" * 46)
    ips4, ips6 = lan_ips()
    all_urls = []
    for ip in ips4:
        all_urls.append("  http://%s:%d" % (_url_host(ip), PORT))
    for ip in ips6:
        all_urls.append("  http://%s:%d" % (_url_host(ip), PORT))
    if not all_urls:
        all_urls = ["  http://127.0.0.1:%d" % PORT]
    for u in all_urls:
        print(u)
    if ips6:
        print("-" * 46)
        print("  IPv6 地址已显示 [] 括号格式")
    print("-" * 46)
    print("  同一 WiFi 下的设备浏览器打开上面任意地址即可")
    print("  收到的文件在 uploads/ ，文本在 data/texts.db")
    print("  当前时区: %s  服务器时间: %s" % (TZ, _fmt_time(_now())))
    print("  Ctrl+C 停止服务")
    print("=" * 46)

    # ========== 开始监听 ==========
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n服务已停止")
        server.server_close()


if __name__ == "__main__":
    main()
