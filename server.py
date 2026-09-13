# -*- coding: utf-8 -*-
"""
局域网文件传输 + 文本剪贴板服务器（零依赖，仅 Python 标准库）

用法:
    python server.py
然后同一局域网（WiFi）下的手机/电脑浏览器访问:
    http://<本机IP>:443

设计要点:
  1. 文件上传走「原始二进制 body + X-Filename 头」，
     避开 Python 3.13 已移除的 cgi 模块，也不需要解析 multipart。
  2. 文本走 SQLite 存 data/texts.db，相当于一个局域网共享剪贴板。
  3. 前端 3 秒轮询一次文件列表和文本列表，多端自动同步。
"""
import json
import os
import re
import socket
import sqlite3
import sys
import threading
import time
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 443
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")          # 收到的文件都存这里
DATA_DIR = os.path.join(BASE_DIR, "data")
TEXT_DB = os.path.join(DATA_DIR, "texts.db")            # 文本剪贴板存这里
MAX_TEXTS = 100                                         # 最多保留多少条文本
MAX_FILE_SIZE = 2 * 1024 ** 3                           # 单文件上限 2GB
MAX_TEXT_SIZE = 1024 * 1024                             # 单条文本上限 1MB

_lock = threading.Lock()  # sqlite 读写锁（多线程服务器并发写保护）
_conn = None              # 全局连接，check_same_thread=False + _lock 保护


# ---------------- 存储工具 ----------------

def _db_conn():
    """获取全局 SQLite 连接，首次调用时建表并从旧的 texts.json 迁移数据"""
    global _conn
    if _conn is not None:
        return _conn
    _conn = sqlite3.connect(TEXT_DB, check_same_thread=False)
    _conn.execute("""
        CREATE TABLE IF NOT EXISTS texts (
            id TEXT PRIMARY KEY,
            text TEXT NOT NULL,
            device TEXT,
            time TEXT
        )
    """)
    _conn.commit()
    _migrate_from_json()
    return _conn


def _migrate_from_json():
    """如果存在旧的 data/texts.json 且表为空，则把 JSON 数据导入 SQLite"""
    json_path = os.path.join(DATA_DIR, "texts.json")
    if not os.path.exists(json_path):
        return
    conn = _conn
    cur = conn.execute("SELECT COUNT(*) FROM texts")
    if cur.fetchone()[0] > 0:
        return
    try:
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return
    if not isinstance(data, list):
        return
    for item in data:
        if not isinstance(item, dict):
            continue
        conn.execute(
            "INSERT OR IGNORE INTO texts (id, text, device, time) VALUES (?, ?, ?, ?)",
            (str(item.get("id", "")), str(item.get("text", "")),
             str(item.get("device", "")), str(item.get("time", "")))
        )
    conn.commit()


def load_texts():
    """读取文本，按时间倒序（新的在前），最多 MAX_TEXTS 条"""
    with _lock:
        cur = _db_conn().execute(
            "SELECT id, text, device, time FROM texts ORDER BY id DESC LIMIT ?",
            (MAX_TEXTS,)
        )
        rows = cur.fetchall()
    return [{"id": r[0], "text": r[1], "device": r[2], "time": r[3]} for r in rows]


def add_text(entry):
    """插入一条文本，并裁剪到只保留最近 MAX_TEXTS 条"""
    with _lock:
        conn = _db_conn()
        conn.execute(
            "INSERT INTO texts (id, text, device, time) VALUES (?, ?, ?, ?)",
            (entry["id"], entry["text"], entry["device"], entry["time"])
        )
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
    """把 IPv6 地址清理成人类可读的形式：
    - ::ffff:x.x.x.x → x.x.x.x（IPv4-mapped）
    - ::1 → 127.0.0.1（IPv6 本机回环）
    - 其他 IPv6 原样返回（但加方括号以便区分）"""
    if ip.startswith("::ffff:"):
        return ip[7:]
    if ip == "::1":
        return "127.0.0.1"
    return ip


def safe_filename(name):
    """只保留文件名本身，替换非法字符，防路径穿越（如 ../../evil.txt）"""
    name = os.path.basename((name or "").strip().replace("\\", "/"))
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name)
    name = name.lstrip(".")
    return name or "未命名文件"


def unique_path(filename):
    """重名文件自动加 (1) (2) 后缀，不覆盖已有文件"""
    base, ext = os.path.splitext(filename)
    path = os.path.join(UPLOAD_DIR, filename)
    i = 1
    while os.path.exists(path):
        path = os.path.join(UPLOAD_DIR, "%s(%d)%s" % (base, i, ext))
        i += 1
    return path


def resolve_upload_path(name):
    """把用户提供的文件名解析成 uploads/ 下面的安全绝对路径"""
    filename = safe_filename(urllib.parse.unquote(name))
    path = os.path.abspath(os.path.join(UPLOAD_DIR, filename))
    # 双保险：最终路径必须还在 uploads 目录内
    if not path.startswith(os.path.abspath(UPLOAD_DIR) + os.sep):
        return None, None
    return path, filename


# ---------------- HTTP 处理器 ----------------

class Handler(BaseHTTPRequestHandler):
    server_version = "LanShare/1.0"
    protocol_version = "HTTP/1.1"  # 支持长连接，前端轮询更省

    # ---- 通用响应工具 ----

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _error(self, code, msg):
        self._json({"ok": False, "error": msg}, code)

    def _file_response(self, path, download_name):
        """流式发送文件，64KB 一块，大文件不吃内存"""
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
                chunk = f.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)

    MIME = {
        ".html": "text/html; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
        ".png": "image/png", ".jpg": "image/jpeg", ".svg": "image/svg+xml",
        ".ico": "image/x-icon",
    }

    def _static_response(self, path):
        """发送静态文件（页面），按扩展名给 Content-Type，浏览器才会渲染"""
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
        """读请求体，返回 bytes；超限返回 None"""
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = 0
        if length > limit:
            return None
        return self.rfile.read(length) if length > 0 else b""

    def _query(self):
        return {k: v[0] for k, v in
                urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).items()}

    # ---- GET ----

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path

        if path in ("/", "/index.html"):
            try:
                self._static_response(os.path.join(BASE_DIR, "index.html"))
            except OSError:
                self._error(500, "index.html 不存在")

        elif path == "/api/files":
            items = []
            for name in os.listdir(UPLOAD_DIR):
                fp = os.path.join(UPLOAD_DIR, name)
                if os.path.isfile(fp):
                    st = os.stat(fp)
                    items.append({
                        "name": name,
                        "size": st.st_size,
                        "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%m-%d %H:%M"),
                    })
            items.sort(key=lambda x: x["name"])
            self._json({"ok": True, "files": items})

        elif path == "/api/text":
            self._json({"ok": True, "texts": load_texts()})

        elif path.startswith("/files/"):
            fp, name = resolve_upload_path(path[len("/files/"):])
            if fp and os.path.isfile(fp):
                self._file_response(fp, name)
            else:
                self._error(404, "文件不存在")

        else:
            self._error(404, "没有这个路由")

    # ---- POST ----

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path

        if path == "/api/upload":
            # 文件名放在 X-Filename 头里（前端 encodeURIComponent 过）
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
            fp = unique_path(filename)  # 重名自动加 (1)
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
            # 使用真实客户端 IP；如果用户填了昵称，就显示「昵称 (IP)」，否则只显示 IP
            client_ip = _clean_ip(self.client_address[0])
            nick = str(data.get("device", "")).strip()[:20]
            if nick and nick != "某人" and nick != "未知设备":
                device = "%s (%s)" % (nick, client_ip)
            else:
                device = client_ip
            entry = {
                "id": str(time.time_ns()),
                "text": text,
                "device": device,
                "time": datetime.now().strftime("%m-%d %H:%M:%S"),
            }
            add_text(entry)
            print("[文本] %s: %s" % (device, text[:30]))
            self._json({"ok": True, "entry": entry})

        else:
            self._error(404, "没有这个路由")

    # ---- DELETE ----

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}

        if parsed.path == "/api/files":
            fp, _ = resolve_upload_path(q.get("name", ""))
            if fp and os.path.isfile(fp):
                os.remove(fp)
                self._json({"ok": True})
            else:
                self._error(404, "文件不存在")

        elif parsed.path == "/api/text":
            tid = q.get("id", "")
            delete_text(tid)
            self._json({"ok": True})

        else:
            self._error(404, "没有这个路由")

    # ---- 日志：只打一行摘要，别刷屏 ----

    def log_message(self, fmt, *args):
        pass  # 上传/文本已有专门日志，静态资源和轮询静默

    def log_error(self, fmt, *args):
        print("[错误] %s - %s" % (_clean_ip(self.client_address[0]), fmt % args))

    def address_string(self):
        """让 BaseHTTPRequestHandler.address_string() 返回清理后的 IP"""
        return _clean_ip(self.client_address[0])


# ---------------- 启动 ----------------

def lan_ips():
    """列出本机所有可用 IP（IPv4 + IPv6），方便知道该访问哪个地址"""
    ipv4 = set()
    ipv6 = set()
    # IPv4 地址
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127."):
                ipv4.add(ip)
    except OSError:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ipv4.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    # IPv6 地址（排除回环和链路本地 fe80::）
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET6):
            ip = info[4][0]
            if not ip.startswith("::1") and not ip.startswith("fe80:"):
                ipv6.add(ip)
    except OSError:
        pass
    # 获取公网 IPv6（如果有）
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
    """IPv6 地址需要方括号才能放进 URL"""
    return "[%s]" % ip if ":" in ip else ip


def main():
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    os.makedirs(DATA_DIR, exist_ok=True)
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    # 优先尝试 IPv6 双栈监听（:: 同时覆盖 IPv4+IPv6），失败则回退纯 IPv4
    server = None
    try:
        class DualStackServer(ThreadingHTTPServer):
            address_family = socket.AF_INET6
            allow_reuse_address = True
            def server_bind(self):
                # 关闭 IPV6_V6ONLY 让 :: 同时接受 IPv4 连接（双栈）
                self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                ThreadingHTTPServer.server_bind(self)
        server = DualStackServer(("::", PORT), Handler)
    except OSError:
        try:
            server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
        except OSError as e:
            print("启动失败: %s" % e)
            sys.exit(1)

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
    print("  Ctrl+C 停止服务")
    print("=" * 46)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n服务已停止")
        server.server_close()


if __name__ == "__main__":
    main()
