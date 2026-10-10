# LanShare · 局域网文件传输 + 文本剪贴板

> 零依赖、单文件、一个端口搞定局域网内多设备的文件互传和文字共享。

同一 WiFi 下，电脑双击启动，手机/平板浏览器打开就能用。不需要 App，不需要账号，不需要任何云服务。

---

## ✨ 功能

| 功能 | 说明 |
|------|------|
| 📁 文件传输 | 拖拽上传、点击选择、**直接粘贴截图**（Ctrl+V），多文件并发，带进度条 |
| ⬇️ 文件下载 | 列表显示所有已上传文件，点击下载，中文文件名正确编码 |
| 🗑️ 文件管理 | 重名自动加 (1)(2) 不覆盖，文件/文本删除前弹窗确认，防误删 |
| 📋 文本剪贴板 | 多设备实时同步的共享文字板，发链接、发代码片段、发笔记都方便 |
| 👥 设备标识 | 前端可设置昵称，每条文本显示"昵称 (IP)"，知道是谁发的 |
| 🔄 自动同步 | 前端 3 秒轮询，任意设备上传/发送后所有设备自动刷新 |
| 🐳 Docker 部署 | 官方镜像 ghcr.io 双架构（amd64/arm64），GitHub Actions 推送自动构建，端口自己输 |
| 🌐 双栈监听 | 同时支持 IPv4 和 IPv6，自动清理 IPv6-mapped 地址为人类可读格式 |
| 🔒 零依赖 | 仅用 Python 3 标准库，不需要 pip install |

---

## 🧰 技术栈

- **后端**：Python 3 + `http.server`（ThreadingHTTPServer，自带多线程）
- **存储**：SQLite3（Python 内置）存文本剪贴板；文件直接存磁盘
- **前端**：原生 HTML/CSS/JS，单文件 `index.html`，无构建、无框架
- **协议**：纯 HTTP（端口 443，浏览器默认省略）

**关键设计选择：**

- 文件上传走「原始二进制 body + `X-Filename` 头」，避开 Python 3.13 已移除的 `cgi` 模块，也不需要解析 multipart —— 前端 `XHR.send(File)` 直接发，后端 `rfile.read()` 直接写，最简单也最稳
- 文本剪贴板从 JSON 文件迁移到 SQLite —— 并发写安全、自动裁剪、查询快
- 双栈 socket（`socket.AF_INET6` + `IPV6_V6ONLY=0`）让同一端口同时接 IPv4 和 IPv6 连接；IPv4 连接会被系统包装成 `::ffff:x.x.x.x`，所以用 `_clean_ip()` 还原

---

## 📂 目录结构

```
LocalAreaNetwork/
├── server.py                        # 后端服务器（HTTP + SQLite，核心逻辑全在这里）
├── index.html                       # 前端单页（CSS/JS 全内联，后端直接 serve）
├── Dockerfile                       # Docker 镜像构建文件
├── docker-compose.yml               # compose 一键部署（端口用 PORT 环境变量输入）
├── .github/workflows/
│   └── docker-publish.yml           # GitHub Actions：推送 main 自动构建发布镜像到 ghcr.io
├── 启动传文件.bat                    # Windows 一键启动脚本
├── README.md                        # 本文档
├── .gitignore
├── uploads/                         # 收到的文件都存这里（运行时生成）
│   └── .gitkeep
└── data/                            # 运行时数据目录
    └── texts.db                     # 文本剪贴板 SQLite 数据库（首次启动自动创建）
```

---

## 🚀 快速开始

### 前提

- Python 3.8+（推荐 3.10+，3.13 也没问题）
- 同一局域网下的设备（手机/电脑）连同一个 WiFi

### 启动

**方式一：Windows 双击**
```
双击 启动传文件.bat
```

**方式二：命令行**
```bash
python server.py
```

启动后控制台会打印所有可访问地址，例如：
```
==============================================
  局域网文件传输 + 文本剪贴板 已启动
==============================================
  http://192.168.1.5:443
  http://192.168.1.6:443
----------------------------------------------
  同一 WiFi 下的设备浏览器打开上面任意地址即可
  收到的文件在 uploads/ ，文本在 data/texts.db
  Ctrl+C 停止服务
==============================================
```

### 访问

同一 WiFi 下的手机/电脑浏览器打开控制台显示的任意地址即可。推荐用局域网 IP（如 `http://192.168.1.5:443`），不要用 localhost（那只能在服务器本机访问）。

### 停止

控制台按 `Ctrl+C`。

---

## 🐳 Docker 部署

### 方式零：直接用 GitHub 自动构建的镜像（推荐，无需本地构建）

仓库推送 main 分支后，GitHub Actions 会自动构建并发布到 ghcr.io（amd64 + arm64 双架构）。任何机器上一条命令即可运行，端口自己输：

```bash
docker run -d -p 8080:443 ghcr.io/oceandriel/localareanetwork
```

- `-p 8080:443`：左边 `8080` 换成你自己想用的端口，右边 `443` 是容器内固定端口
- 访问 `http://<本机IP>:8080`
- 上传的文件和文本存在容器数据卷里，容器重启不丢。删除容器重装还想保留数据的话，用命名卷：

```bash
docker run -d -p 8080:443 \
  -v lanshare-uploads:/app/uploads \
  -v lanshare-data:/app/data \
  ghcr.io/oceandriel/localareanetwork
```

- 报 unauthorized 拉不动？首次发布默认是**私有包**，到 GitHub 个人页 → Your packages → 本镜像 → Package settings 改为 Public；或先 `docker login ghcr.io`（PAT 勾选 `read:packages`）再拉

### 本地构建镜像

```bash
docker build -t lanshare .
```

### 方式一：docker run（端口自己输）

```bash
docker run -d --name lanshare -p 8080:443 lanshare
```

- `-p 8080:443`：左边的 `8080` 就是你自己输入的对外端口，换成任意空闲端口都行；右边 `443` 是容器内固定端口
- 访问 `http://<本机IP>:8080`

数据持久化（推荐，容器删了文件也不丢）：

```bash
docker run -d --name lanshare -p 8080:443 \
  -v lanshare-uploads:/app/uploads \
  -v lanshare-data:/app/data \
  lanshare
```

### 方式二：docker compose（推荐）

端口用环境变量 `PORT` 输入：

```bash
# Linux / macOS
PORT=8080 docker compose up -d --build

# Windows PowerShell
$env:PORT=8080; docker compose up -d --build
```

也可以直接编辑 [docker-compose.yml](file:///c:/Users/ocean/Documents/GitHub/LocalAreaNetwork/docker-compose.yml) 里 `ports` 左边的 `"443"`。

### 进阶：改容器内端口

一般不需要——对外端口靠 `-p` 映射决定。如果确实要改容器内监听端口：

```bash
docker run -d --name lanshare -p 8080:8080 -e PORT=8080 lanshare
```

---

## 📡 API 接口

所有接口统一返回 JSON 格式：`{"ok": true, ...}` 或 `{"ok": false, "error": "..."}`。

### GET /

返回 `index.html`（前端页面）。

### GET /api/files

列出所有已上传文件。

**响应：**
```json
{
  "ok": true,
  "files": [
    {
      "name": "截图091323-0.png",
      "size": 204800,
      "mtime": "09-13 10:17"
    }
  ]
}
```

### POST /api/upload

上传文件。请求体为文件原始二进制，文件名放在 `X-Filename` 头（前端 `encodeURIComponent` 过）。

**请求头：**
| Header | 说明 |
|--------|------|
| `X-Filename` | URL 编码后的文件名 |
| `Content-Length` | 文件大小（字节） |

**响应：**
```json
{"ok": true, "name": "截图091323-0.png", "size": 204800}
```

**限制：** 单文件上限 2GB；重名自动加 `(1)` `(2)` 不覆盖。

### DELETE /api/files?name=xxx

删除指定文件。`name` 为 URL 编码的文件名。

### GET /api/text

列出所有文本剪贴板条目（按时间倒序，新的在前）。

**响应：**
```json
{
  "ok": true,
  "texts": [
    {
      "id": "1789265852649430500",
      "text": "要共享的文字内容",
      "device": "我的iPhone (192.168.1.5)",
      "time": "09-13 10:17:32"
    }
  ]
}
```

**限制：** 最多保留 100 条，超出自动删最旧的。

### POST /api/text

提交一条文本剪贴板。

**请求体：**
```json
{
  "text": "要共享的文字",
  "device": "我的iPhone"
}
```

- `text`：必填，内容为空会被拒绝；上限 1MB
- `device`：可选，设备昵称，会显示在这条文本旁边。为空或填默认值（"某人"/"未知设备"）时只显示 IP

**响应：**
```json
{
  "ok": true,
  "entry": {
    "id": "1789265852649430500",
    "text": "要共享的文字",
    "device": "我的iPhone (192.168.1.5)",
    "time": "09-13 10:17:32"
  }
}
```

### DELETE /api/text?id=xxx

删除指定文本。`id` 为这条文本的唯一标识。

### GET /files/xxx

下载文件 `xxx`（URL 编码）。流式 64KB 块读，大文件不吃内存。`Content-Disposition` 用 RFC 5987 编码，中文文件名下载后名称正确。

---

## 🗄️ 存储

### 文件

- 直接存磁盘 `uploads/`
- 重名不覆盖，自动加 `(1)` `(2)` 后缀
- 删除即物理删除磁盘文件

### 文本剪贴板

- SQLite3 存 `data/texts.db`
- 表结构：

| 列 | 类型 | 说明 |
|----|------|------|
| `id` | TEXT PRIMARY KEY | 纳秒时间戳字符串，唯一标识 |
| `text` | TEXT NOT NULL | 文本内容 |
| `device` | TEXT | 设备标识（昵称 + IP） |
| `time` | TEXT | 人类可读的时间戳（`MM-DD HH:MM:SS`） |

- 每次插入后自动裁剪，只保留最近 100 条
- 全局一把 `threading.Lock()` 保护 SQLite 并发写入（多线程服务器必需）

### IP 地址清理

双栈 socket 下 Windows 会把 IPv4 连接包装成 IPv4-mapped IPv6 地址：

| 原始值 | 清理后 |
|--------|--------|
| `::ffff:192.168.1.5` | `192.168.1.5` |
| `::1` | `127.0.0.1` |
| `127.0.0.1` | `127.0.0.1`（不变） |

`_clean_ip()` 在三个地方被调用：POST `/api/text` 入库前、`log_error()` 错误日志、`address_string()` 通用日志接口。

---

## 🎨 前端

### 交互特性

- **拖拽上传**：拖文件到虚线框直接发
- **粘贴截图**：直接在页面上 Ctrl+V 粘贴剪贴板里的截图，自动命名为 `截图HHMMSS-0.png` 上传
- **多文件并发**：每个文件独立 XHR 上传，各自显示进度条
- **3 秒轮询**：前端每 3 秒拉一次 `/api/files` 和 `/api/text`，多设备自动同步
- **签名优化**：文本列表用 `id + 文本长度` 做签名，数据没变就不重建 DOM，避免滚动条跳动
- **滚动位置保护**：刷新列表前记住 `scrollY`，重建后恢复，页面不跳
- **自动撑高**：每条文本的 `<textarea>` 根据内容自动调高度，无滚动条
- **安全兜底复制**：优先用 `navigator.clipboard`（HTTPS/localhost），不可用时回退 `document.execCommand('copy')`（内网 HTTP 场景）
- **XSS 防护**：所有用户内容（文件名、文本）渲染前都过 `esc()` 函数转义
- **昵称持久化**：存在浏览器 `localStorage`，下次打开自动填充

### 快捷键

| 快捷键 | 效果 |
|--------|------|
| `Ctrl/Cmd + Enter` | 发送当前输入框的文本 |
| `Ctrl/Cmd + V`（截图） | 直接上传剪贴板里的图片 |

---

## ⚙️ 配置

所有配置都是 [server.py](file:///c:/Users/ocean/Documents/GitHub/LocalAreaNetwork/server.py) 顶部的常量，改完重启生效：

| 常量 | 默认 | 说明 |
|------|------|------|
| `PORT` | `443` | 监听端口，也可用环境变量 `PORT` 覆盖（Docker 部署用） |
| `MAX_TEXTS` | `100` | 文本剪贴板最多保留条数 |
| `MAX_FILE_SIZE` | `2 * 1024**3` (2GB) | 单文件上传上限 |
| `MAX_TEXT_SIZE` | `1024 * 1024` (1MB) | 单条文本上限 |

---

## 🐛 常见问题

**Q: 手机打不开页面？**
A: 确认手机和电脑连的是同一个 WiFi；确认手机访问的是电脑的**局域网 IP**（如 `http://192.168.1.5:443`），不是 localhost。有些公司/学校的 WiFi 会隔离设备（客户端隔离），换个网络试试。

**Q: 控制台启动地址为空？**
A: 执行 `ipconfig` 查看本机 IPv4 地址，手动访问。

**Q: 端口被占用？**
A: 改 `PORT` 常量，或执行 `netstat -ano | findstr :443` 找到占用进程后结束。

**Q: 上传大文件很慢？**
A: 局域网传输速度取决于 WiFi 速率，不是服务器瓶颈。服务器端是直接流式写磁盘，不会成为瓶颈。

---

## 📝 更新日志

| 日期 | 变更 |
|------|------|
| 2026-10-10 | 删除文件/文本前增加确认弹窗；Docker 镜像化（Dockerfile + compose，端口可用环境变量自定义）；GitHub Actions 推送 main 自动构建发布镜像到 ghcr.io（amd64/arm64 双架构） |
| 2026-09-13 | 文本存储从 JSON 迁移到 SQLite；新增自动迁移脚本；IPv6 地址清理（`::ffff:` / `::1` → 人类可读）；备注大升级 |
| 2026-09-13 | 去掉 bat 自动开浏览器；后端添加完整中文备注 |
| 初始版本 | 文件上传/下载 + 文本剪贴板 + 拖拽 + 粘贴截图 |
