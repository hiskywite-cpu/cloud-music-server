# Cloud Music Server · 云盘 Subsonic 音乐服务器

**只扫描、只展出音乐**的网盘曲库服务。支持**夸克网盘**和**阿里云盘**（单网盘模式，随时一键切换），内置标准 **Subsonic 1.16.1 + OpenSubsonic** 服务端，并集成了**搜歌 / 歌单下载导入引擎与 MCP**。

部署好之后，任何支持 Subsonic 的播放器（手机、平板、电脑）都能像连接 Navidrome 一样填地址、账号、密码，直接在线播放网盘里的音乐，**无需先把几百 GB 的歌下载到本地硬盘**。

## 界面预览

| 概览与连接 | 搜歌下载 |
| :---: | :---: |
| ![概览](docs/screenshots/overview.png) | ![搜歌下载](docs/screenshots/search.png) |
| **曲库（只展出音乐）** | **网盘账号（单网盘切换/退出登录）** |
| ![曲库](docs/screenshots/library.png) | ![网盘账号](docs/screenshots/providers.png) |

---

## 核心特性

- **只展出音乐**：默认只扫描 `.flac` 和 `.mp3`，可在设置里勾选 `.m4a`/`.wav`/`.ogg`/`.opus` 等格式；图片、`.lrc`、视频、压缩包、文档一律不进曲库、不出现在任何播放器列表中。
- **单网盘模式（随时切换）**：同一时间只使用并展出**一个**网盘的音乐。你可以在「网盘账号」页给两个网盘都登录好凭证，然后一键切换当前使用的网盘，切换瞬间曲库即切到对应网盘。
- **网盘退出登录**：支持单个退出登录，清除本地保存的 Cookie / Token；若退出的是当前正在使用的网盘，曲库会自动隐藏，直到重新登录或切换到另一网盘。
- **手机 App 扫码登录**：夸克 App / 阿里云盘 App 扫码即可登录，凭证自动保存在本地 `data/secrets/`，失效了重新扫一下即可，无需抓包。
- **完整的 Subsonic 服务端**：支持歌曲/专辑/歌手浏览、目录浏览、搜索、歌单管理、收藏、评分、播放记录（Scrobble）、LRC 歌词（含 OpenSubsonic `getLyricsBySongId` 逐行歌词）、封面缓存与占位图。
- **流式播放 + Range 进度条**：播放时实时从网盘拉取鉴权直链并流式转发，支持 HTTP `Range`（拖动进度条秒跳），直链失效自动刷新重试。
- **内置搜歌 / 歌单下载（Web 后台 + MCP）**：
  - 在 **Web 后台「搜歌下载」页**直接搜歌、选音质（FLAC 优先）、点下载上传到当前网盘；支持粘贴网易云歌单链接批量导入，自动查重（本地记录 + 网盘目录）。
  - 同时提供 **MCP 服务**（Streamable HTTP `/mcp` 与 stdio），可直接接入 AI 助手（如 DeepSeek Harness）对话搜歌、下载、上传。
- **封面与歌词自动补全**：酷狗主源 + 网易云备源自动补齐专辑名、封面、时长和 LRC 歌词，封面按内容哈希去重存储。
- **零外部服务依赖**：纯 Python 标准库 HTTP 服务 + SQLite，不需要 Redis、MySQL，也不需要转码用的 ffmpeg。

---

## 快速开始

### 环境要求

- Python 3.10+（推荐 3.11 / 3.12）
- 依赖：`mutagen`（纯 Python 读标签，已内置在 `vendor/mutagen`，开箱即用）、`Pillow`（可选，用于封面缩放和 JPEG 占位图，没有会自动降级）
  - 没有 Pillow 时会自动尝试 `pip install Pillow`，也可手动执行：`pip install -r requirements.txt`

### Windows 一键启动

双击 `start.bat`，或命令行运行：

```bash
python run.py
# 自定义监听地址/端口：
python run.py --host 0.0.0.0 --port 4533
```

- 默认监听端口 **`4533`**，管理后台：`http://127.0.0.1:4533`
- 默认账号：`admin` / 密码：`music123`（登录后请在「设置」页修改）
- 本机（`127.0.0.1`）访问管理后台 API 免登录；局域网其他设备访问需登录。
- 停止服务：双击 `stop.bat` 或按 `Ctrl+C`。

### 手机 / 局域网访问（重要）

1. 确认手机和电脑在**同一个 Wi-Fi / 局域网**。
2. Windows 若弹出防火墙提示，勾选「专用网络」并允许；若没弹窗但手机连不上，右键管理员运行（或双击自动提权的）`开放局域网端口(双击自动提权).bat`，放行 TCP 4533。
3. 在管理后台「概览」页可以看到电脑的局域网地址（例如 `http://192.168.10.101:4533`）。

### Docker 部署（群晖 / NAS / Linux）

```bash
docker compose up -d --build
```

- 端口映射 `4533:4533`，数据卷 `./data` 持久化曲库数据库、封面缓存与网盘登录凭证（**不要删 `./data`**）。
- 全新环境部署后打开 `http://服务器IP:4533` →「网盘账号」用手机 App 扫码登录即可。

### 首次配置流程（三步）

1. 打开 `http://127.0.0.1:4533` → 进入「网盘账号」。
2. 选择你想用的那个网盘，点「手机扫码登录」（夸克用夸克 App 扫，阿里用阿里云盘 App 扫），或手动粘贴 Cookie / `refresh_token`。登录成功会自动设为当前网盘并开始扫描。
3. 等扫描完成，打开任意 Subsonic 播放器填入下面的地址即可听歌。

---

## 播放器怎么连

在播放器里「添加服务器」，**类型选 `Subsonic`**（若同时提供 Navidrome 选项，选 **Subsonic**）：

| 参数 | 填什么 |
| --- | --- |
| 服务器类型 | **Subsonic** |
| 服务器地址 | `http://<电脑局域网IP>:4533`（例如 `http://192.168.10.101:4533`，末尾带不带 `/rest` 都兼容） |
| 用户名 | `admin`（可在设置页修改） |
| 密码 | `music123`（修改后以设置页为准） |

> **手机千万别填 `127.0.0.1`**（那代表手机自己），必须填电脑的局域网 IP。

### 推荐客户端

- **安卓**：Symfonium（体验最佳）、Tempo、DSub、Ultrasonic
- **iOS**：Amperfy（免费开源）、play:Sub、substreamer
- **电脑**：Feishin、Supersonic、Sonixd

---

## Web 后台功能一览

| 页面 | 功能 |
|---|---|
| **概览与连接** | 曲库统计、当前激活网盘、Subsonic 连接参数一键复制与现场测试、扫描与封面补全控制 |
| **曲库** | 只展示音乐文件（当前激活网盘），支持按歌曲/歌手/专辑/文件夹浏览、搜索、格式筛选、底部播放器在线试听 |
| **搜歌下载** | 网页内搜索歌曲（选音质/选版本）、批量下载到网盘；粘贴网易云歌单链接或文本批量导入；预演模式与实时进度 |
| **网盘账号** | 单网盘模式说明、**切换当前使用的网盘**、**退出登录**、手机扫码登录、手动填 Cookie/Token |
| **设置** | 音频格式白名单（默认 FLAC/MP3）、各网盘扫描根目录、自动扫描间隔、封面歌词补全开关、Subsonic 用户名密码修改 |

---

## MCP（搜歌 / 歌单导入）接入

合并后的搜歌 MCP 与主服务共用同一套网盘凭证和配置，提供 **11 个工具**：

- `search_library`：在已扫描曲库中搜歌
- `get_now_playing_url`：按歌名返回可直接播放的流媒体 URL
- `parse_playlist_text`：解析歌单文本 / 网易云歌单链接
- `import_music_playlist`：批量搜最优音质下载并上传到夸克或阿里云盘（自动查重）
- `preview_music_quality`：查询某首歌在各音源的音质候选
- `check_quark_music_status` / `list_music_import_history`
- `quark_music_login_qr` / `quark_music_login_wait` / `aliyun_music_login_qr` / `aliyun_music_login_wait`

### 接入方式

**1. 随主服务一起用（推荐，无需另起进程）**

主服务运行时，MCP 端点自动可用：
- Streamable HTTP 地址：`http://127.0.0.1:4533/mcp`
- 在 DSH / Claude Code / 其他 MCP 客户端里添加 `streamable-http` 服务器指向该 URL 即可。

**2. 独立 stdio 模式（不需要主服务开着 Web 也能用）**

```bash
python -m app.mcp_server
```

配置示例（MCP 客户端 JSON）：

```json
{
  "mcpServers": {
    "cloud-music-importer": {
      "command": "python",
      "args": ["-m", "app.mcp_server"],
      "cwd": "/path/to/cloud-music-server"
    }
  }
}
```

---

## 单网盘模式与退出登录逻辑

- 配置字段 `config.json` → `providers.active`（取值 `"quark"` 或 `"aliyun"`，或 `""` 表示未激活）是「当前使用哪个网盘」的唯一真源；`providers.<p>.enabled` 会自动与之同步。
- **切换**：`POST /api/providers/switch` body `{"provider":"quark"}`（或 `aliyun`）。要求目标网盘已登录；立即更新曲库可见性并后台增量扫描。
- **退出登录**：`POST /api/providers/logout` body `{"provider":"quark"}`（或 `aliyun` / `all`）。删除本地凭证文件，若退出的是当前激活网盘则自动取消激活并隐藏其歌曲（歌曲索引保留在数据库但不展出，重新登录再切回来无需重扫即可恢复）。
- Subsonic 的 `getMusicFolders` 和曲目查询、Web `/api/tracks` 等接口都只返回当前激活网盘的内容。

---

## 项目结构

```
cloud-music-server/
├── start.bat / stop.bat            # Windows 一键启停
├── run.py                          # 启动入口（自动检查依赖、PID 管理、自动扫描）
├── Dockerfile / docker-compose.yml # Docker 部署
├── requirements.txt                # mutagen / Pillow（mutagen 已内置 vendor）
├── config.example.json             # 配置模板（复制为 config.json 使用，或直接首次启动自动生成）
├── app/
│   ├── config.py                   # 配置读写、单网盘 active 规范化、首次凭证种子
│   ├── db.py                       # SQLite 表结构与迁移
│   ├── providers/                  # 夸克 / 阿里云盘客户端封装（直链/Range/扫码登录）
│   ├── library.py                  # 曲库扫描、音频白名单过滤、标签解析、可见性同步
│   ├── enrich.py                   # 封面与歌词补全（酷狗主源 + 网易云备源）
│   ├── subsonic.py                 # Subsonic 1.16.1 + OpenSubsonic 服务端
│   ├── server.py                   # HTTP 服务、Range 流式代理、管理 API、/mcp 路由
│   ├── mcp_server.py               # 搜歌/歌单导入 MCP（stdio + Streamable HTTP）
│   └── importer/                   # 搜歌与下载上传引擎（多源搜歌、查重、分片/秒传）
├── web/                            # 管理后台前端（原生 HTML/CSS/JS，零外网 CDN 依赖）
└── tests/                          # 单元测试（离线可跑）与真实验收脚本
```

## 运行测试

```bash
python -m unittest discover -s tests -p "test_*.py"
```

---

## 安全与合规提醒

- `data/secrets/` 保存网盘 Cookie / Token，`config.json` 保存登录密码与 `web_token`，**均已加入 `.gitignore`，切勿上传公开仓库或分享给他人**。
- 默认密码 `music123` 仅限本地使用，公网/内网穿透部署前请务必修改密码。
- 本工具只扫描和串流你网盘中已有的文件（或由你主动下载上传的歌曲），请确保对所播放的音乐拥有合法使用权。
