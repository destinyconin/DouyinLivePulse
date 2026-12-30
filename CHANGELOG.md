# Changelog

## [v5.1.0] - 2026-12-30

### 新增：YouTube Live & Twitch Live 直播监控与无损录制（四平台统一工作台）
- **全新 Twitch Live 监控与录制引擎（[app/twitch_engine.py](app/twitch_engine.py)）**：
  - 自动识别 `https://www.twitch.tv/<频道>`、`player.twitch.tv/?channel=<频道>`、`tw:<频道>`、`twitch:<频道>`（规范房间号 `tw:<login>`）；
  - **免登录 / 零 Cookie** 通过公开 GraphQL 与 Usher HLS 获取 `FULL_HD1`（原画 1080p60）/ `HD1`（720p）/ `SD1`（480p）/ `SD2`（360p）多画质直播流，支持开播自动录制、手动录制前自动刷新最新签名 Token、30 分钟下播自动停录、定时启停与 7 天 SQLite 历史存档；
  - 独立匿名 IRC WebSocket (`wss://irc-ws.chat.twitch.tv:443`) 实时采集弹幕、Cheer Bits 打赏与频道订阅（Sub）事件，与 FFmpeg 录制完全解耦，并内置 120s/180s 静默心跳重连机制。
- **全新 YouTube Live 监控与录制引擎（[app/youtube_engine.py](app/youtube_engine.py)）**：
  - 自动识别 `youtube.com/@频道(/live)`、`youtube.com/channel/UC...`、`youtube.com/watch?v=...`、`youtube.com/live/...`、`youtu.be/...`、`yt:@频道`、`yt:UC...`、`yt:v:...`（精确保留 Channel ID / Video ID 大小写，支持中文/Unicode Handle，且优先于 TikTok 路由防误判）；
  - 多策略直播状态与 HLS 拉流解析：优先直读网页 `ytInitialData` / `ytInitialPlayerResponse`（免 Cookie 实时获取开播状态、标题、在线观看人数、实时聊天室/SuperChat/频道会员），并依次支持认证 `WEB/TVHTML5 (SAPISIDHASH)`、公开 InnerTube 客户端及可选 `yt-dlp` 增强兜底；
  - 针对多流频道（如 24/7 多路同播）在开播期间自动锁定当前 `video_id` 防止录制抖动切流；自动识别普通点播 VOD 与预告待播状态避免无效轮询；
  - 新增独立隔离的 **YouTube Cookie** 配置标签页（支持 F12 cURL / Cookie-Editor JSON / Netscape `cookies.txt` 以及桌面端内置 WebView2 登录窗口），便于云服务器 IP 或受限流一键解锁录制；
  - 工具环境中心新增可选 **yt-dlp** 一键自动部署（直连 GitHub 官方 `SHA2-256SUMS` 校验完整性后再替换执行）。
- **FFmpeg HLS 录制器全面升级（[app/recorder.py](app/recorder.py)）**：
  - 彻底修复 Windows NTFS 非法文件名冒号（`:`）问题，对 `live_id`（`tt:`/`tw:`/`yt:`）和主播名同步安全过滤；
  - 原生支持 **YouTube 分离音视频双流 HLS（`#EXT-X-MEDIA:TYPE=AUDIO`）** 双输入无损合流录制（`-i video -i audio -map 0:v:0 -map 1:a:0 -c copy`），确保 1080p/720p/480p/360p 精准画质且音画同步不丢音轨；
  - 为每路 FFmpeg 输入前置断流重连与队列抗抖动参数（`-thread_queue_size 1024`、`-reconnect_on_network_error 1`、`-reconnect_on_http_error 5xx`、`-max_muxing_queue_size 1024`），并自动为 HLS → FLV 封装补齐 `-bsf:a aac_adtstoasc`。
- **多平台统一前端界面与打包更新（[frontend/index.html](frontend/index.html)、[frontend/app.js](frontend/app.js)、[frontend/styles.css](frontend/styles.css)、[build/douyin_live.spec](build/douyin_live.spec)）**：
  - 顶部筛选栏新增 **YouTube** / **Twitch** 筛选标签与彩色平台徽章（多房卡片、横幅、多房总览、近一周历史、我的录制全覆盖）；
  - 独立 AI 审核智能体（Critical Code Auditor）全量逐行审计并修复全部 P0/P1/P2 问题（含 WebView2 严格域隔离防 Google 账号 Cookie 泄漏、SSRF 私网/重定向防护、桌面 CSV 导出 Windows 文件名清洗、停录/删除防僵尸 FFmpeg 竞态、自动录制配额防刷屏、下播/自动停录历史落库补全及多平台单位展示校准）。

## [v5.0.1] - 2026-12-24

### 修复
- **彻底修复监控直播间时「主播粉丝涨粉异常暴涨（如短时间显示 +一千多万 / +数万）」的统计错误（[app/analytics_engine.py](app/analytics_engine.py)、[app/live_engine.py](app/live_engine.py)）**：
  - **根因定位**：
    1. 抖音 `RoomIntroMessage.user.follow_info.follower_count` 是平台长期缓存的旧值（实测大房间可落后实时数万甚至上千万，例如 `张歆艺` 差 3.69 万、`陈伯(全能王)` 落差超千万）；此前代码将它直接设为 `initial_followers` 基线，随后实时 `SocialMessage.follow_count` 到达时直接做差导致瞬间凭空暴涨；
    2. `ingest_social` 与 `ingest_anchor_intro` 在连续 3 次收到跳变值切换 `current_followers` 时未同步重锚 `initial_followers`，将跨源/旧缓存差值全部误记为本场涨粉。
  - **修复措施**：
    1. 拆分粉丝数据源等级（`intro` 临时展示缓存 vs `live_counter` 实时权威计数）：`RoomIntroMessage` 仅作无实时计数时的临时展示兜底，**绝不锁定 `initial_followers` 基线**；
    2. 房间连接及每 60 秒后台自动通过 `webcast/room/reflow/info` 校验主播本人实时权威粉丝数（与 `SocialMessage.follow_count` 完全同源精确到个位）；
    3. 为实时粉丝计数加入**物理增速上限校验 + 跳变重锚保护**：异常单帧直接拦截（且不污染弹幕流文本），确认发生口径切换时保留真实已有涨粉并重锚基线，彻底杜绝虚假百万/千万级涨粉。

## [v5.0.0] - 2026-12-23

### 架构升级：桌面端「云端账号验证 + 全量业务数据本地存储」
- **接入 VPS 云端用户认证与邀请码体系（[app/cloud_auth.py](app/cloud_auth.py)、[app/web_server.py](app/web_server.py)、[app/database.py](app/database.py)）**：
  - 本地安装 `.exe` 启动后不再免密进入，而是展示与网页端一致的 **登录 / 管理员邀请码注册** 界面，直连本 VPS (`https://wuliao.xxbot.org`) 完成账号验证、邀请码校验、密码修改、登出与管理员后台代理（管理员可在桌面端直接管理云端用户与生成邀请码）；
  - 实时监控、多房总览、近一周数据、PK 数据查询、短视频分析、抖音实时榜单、商品榜单、商品链接分析、我的录制（自由选本地文件夹 + 本地播放 + 定位文件 + 本地切片）、Cookie、录制偏好、工具环境等**所有业务数据均按云端账号 ID 严格隔离保存在用户本机**，且本地录制不限云端磁盘配额；
  - 后台每 60 秒向 VPS 同步账号状态，管理员停用/删除账号后自动停止本地监控与录制并踢回登录页，同时在 VPS 滚动重启（5xx/429/瞬时断网）时提供安全宽限不误踢正在录制的桌面端。

### 挑剔师全项目深度审计与全面修复（P0 + P1 + P2）
- **安全加固（CSWSH / CSRF / 路径越权 / 任意程序执行防御）**：
  - 仅 `/api/auth/me` 允许读取 `.cloud_session` 换发 HttpOnly Cookie，其余全部 `/api/*` 与 `/ws` 强制要求自带会话 Cookie；新增桌面端 `Host` / `Origin` / `Content-Type: application/json` 中间件拦截跨站劫持与跨站 WebSocket；
  - `DesktopApi` 全方法强制鉴权，限制 `open_file_external` / `reveal_file` / `/api/desktop/open_path` 仅可访问当前账号录制目录内的合法视频文件（拦截 UNC 路径与非视频可执行文件），并校验自定义 `ffmpeg_path` 必须指向 `ffmpeg.exe`；
  - 彻底修复 A 登出 → B 登录切换账号时残留弹窗、管理页 DOM、旧 Token 缓存、内置登录窗口 Cookie 与后台采品跨用户读取 Cookie 的串号风险。
- **稳定性、录制、工具部署与 Windows 原生体验修复**：
  - 认证中间件全异步化（`asyncio.to_thread`），消除阻塞事件循环与每请求写 SQLite；
  - 修复外接移动硬盘拔出导致 `sync_user_recordings` 误删录像记录的问题（改为标为「⚠ 磁盘未挂载」，重插即恢复），并修复只读/无效目录引发的异常与自动录制死循环；
  - 修复 `normalize_room_task` 丢失 `auto_monitor` 及 `_merge_into` 截断 20 间房的缺陷；修复自定义 `ffmpeg_path` 被 `ToolsManager` 忽略导致横幅常驻锁死录制的问题；
  - 修复 MP4 录制中体积显示 `0.00 MB`、打开位置 404 及封装失败回退 `.ts` 后记录丢失的问题；修复 `ffprobe` 闪黑框、停录封装竞态、窗口关闭未保护封装中视频的问题；
  - Windows 文件定位改用原生 `SHOpenFolderAndSelectItems` API（100% 兼容空格/逗号/中文）；增加 Windows 单实例互斥锁防重复启动、暗色主题无闪白启动；
  - 升级 `ToolsManager` 原子并发锁、镜像 `certifi` + `Content-Length` + 文件头魔数校验与故障回退；补全 `pywebviewready` 监听、历史小黄车点击委托、无空白弹窗 CSV 导出、侧边栏「系统代理」开关与 `@keyframes pulseRec`；
  - 修复 `build/douyin_live.spec` 子模块收集路径、Inno Setup 覆盖升级 `[InstallDelete]` 与卸载清理凭据、`build_all.ps1` 便携 ZIP 顶层目录，并在 GitHub Actions 增加冻结版 `DouyinLivePulse.exe` 真实启动冒烟测试。

## [v4.9.0] - 2026-12-22

### 新增与桌面本地版全面重构
- **自由选择本地录制保存文件夹（全局默认 + 单房间独立 + 开录前询问）**：
  - [app/tenant_config.py](app/tenant_config.py)、[app/config.py](app/config.py)、[app/database.py](app/database.py)、[app/live_engine.py](app/live_engine.py)、[app/tiktok_engine.py](app/tiktok_engine.py) 在 `desktop_mode` 下彻底解锁自定义 `save_dir`（默认保存至系统 `视频\DouyinLivePulse` 而非隐藏 `AppData` 目录）、自定义 `ffmpeg.exe` 路径、单房间独立 `record_save_dir` 及「每次手动开始录制前先弹出文件夹选择框」(`ask_dir_before_record`)，云端多租户模式继续严格锁定隔离目录不受任何影响；
  - [app/web_server.py](app/web_server.py) 同步放开桌面模式自定义目录录像的在线预览、无损切片与磁盘删除校验，并新增仅限本地回环桌面端访问的 `POST /api/desktop/open_path`。
- **彻底去除桌面版「极速下载 / 直链 / 多租户套壳」残留**：
  - 「我的录制」在桌面端隐藏云端会员配额条与 TCP BBR / 极速下载 / 直链按钮，升级为 **本地录像存储卡片**（展示保存路径、总占用、所在磁盘剩余空间与低于 2 GB 预警、一键 **📁 更改保存文件夹** / **📂 打开文件夹** / 开录前询问开关），每条录像操作改为 **▶ 预览/切片**、**🎬 本地播放**（调系统默认播放器，MP4/TS/FLV 通播）、**📂 定位文件**（资源管理器高亮选中）、**删除**；
  - 播放器高光无损切片在桌面端改为直接无损写入本地录像目录，切片完成后支持一键 **📂 定位切片文件** 或 **🎬 系统播放**；
  - 侧边栏在桌面端自动隐藏「系统管理」「修改密码」「退出」「会员配额」，底部改为显示 **「💻 本地桌面版 · 本机独享」** 并新增 **「📌 窗口置顶」** 与 **「📂 录像」** 快捷按钮；
  - Cookie 弹窗在桌面端隐藏必定不可用的云端 Playwright 扫码区，突出内置 WebView2 一键登录窗口；工具环境将 Aria2 降为可选扩展，并同步修正桌面端「服务端」「关闭网页后台运行」等云端文案。
- **防误关窗口保护（[app/main.py](app/main.py)）**：
  - 新增 `window.events.closing` 拦截：当仍有直播间正在录制视频或实时监控时，点击右上角 `✕` 自动弹出原生确认对话框防误杀。

## [v4.8.0] - 2026-12-22

### 修复
- **彻底修复 Windows `.exe` 安装至 `C:\Program Files\DouyinLivePulse` 启动崩溃（`[WinError 5] 拒绝访问`）**：
  - [app/paths.py](app/paths.py) 新增 `get_writable_data_root()` 与 `get_tools_dir()`：在 PyInstaller 冻结打包环境（`.exe` 安装版 / 便携版）下自动将数据库、录像及工具目录定位至当前用户可写路径 `%LOCALAPPDATA%\DouyinLivePulse`（支持 `PULSE_DATA_DIR` 覆盖），源码服务器部署保持原 `<repo>/data` 路径不变（只读时自动回退）；
  - [app/database.py](app/database.py) 改用 `get_writable_data_root()`，根除写入 `_internal\data` 导致的 `PermissionError`。
- **桌面端双平台内置登录窗口 & Edge WebView2 缺失容错（[app/main.py](app/main.py)）**：
  - `DesktopApi.auto_fetch_cookie_login()` 扩展支持抖音与 TikTok 双平台内置 WebView2 窗口自动捕获完整 HttpOnly Cookie（无需安装 Playwright），新增 `open_data_dir()`；
  - 若旧版 Windows 10 未安装 Edge WebView2 运行时，启动失败时不再闪退，自动切换默认浏览器打开工作台并引导一键安装 WebView2。

### 新增功能
- **外部工具智能检测与一键自动部署中心（[app/tools_manager.py](app/tools_manager.py)、[app/web_server.py](app/web_server.py)、[frontend/app.js](frontend/app.js)）**：
  - 支持自动检测与后台一键静默部署 **FFmpeg + FFprobe**（直播无损录制与高光切片）、**Aria2 (`aria2c`)**（16 线程高速拉取云端录像）、**Microsoft Edge WebView2**（桌面窗体内核）及云端 **Playwright Chromium**，内置 `gh-proxy.com` / `gyan.dev` / GitHub 多源镜像自动切换与实时下载进度、速率 WebSocket 推送；
  - 新增 `GET /api/tools/status`、`POST /api/tools/deploy`、`GET /api/tools/jobs`；
  - 前端新增顶部「缺失必需工具」警示横幅、左侧栏 **「🧰 工具环境」** 管理中心（实时进度条 + 单项/全部一键部署 + 打开数据目录）、录制偏好内联一键部署按钮，并在点击 **「开始录制」** 或 **「无损导出切片」** 且缺少 FFmpeg 时自动拦截并弹出引导一键安装。

## [v4.7.0] - 2026-12-22

### 新增功能
- **PK 全量上分明细记录与多维数据查询中心（[app/pk_tracker.py](app/pk_tracker.py)、[app/database.py](app/database.py)、[app/web_server.py](app/web_server.py)）**：
  - 新增 `pk_contributors` 明细数据表（带场次/观众多索引及删除级联清理）；
  - 协议层补充 `WebcastLinkMicArmiesMethod`、`WebcastLinkMicBattleFinishMethod` 等消息别名映射，并打通我方房间实时 `GiftMessage` 全量送礼记录（含每位观众逐礼物明细）与官方 PK 军团双源融合入库；
  - 新增单场 PK 上分明细接口（`GET /api/pk_battles/{pk_id}/detail`、`GET /api/rooms/{live_id}/pk_battle/{battle_id}/detail`、`GET /api/pk_battles/{pk_id}/export.csv`）与多维 PK 查询接口（`GET /api/pk/query`、`GET /api/pk/export.csv`）；
  - 前端新增侧边栏 **「⚔ PK 数据查询」** 工作台（支持按房间、时间范围、胜负、最低分门槛、对手昵称或**上分观众昵称**反查每场贡献及跨场次 PK 上分大佬榜）和全入口 **「⚔ 本场 PK 上分明细」弹窗**（实时 PK 进行中即可查看谁上了多少分及送了什么礼物）。

### 修复
- 修复移动端顶部两张卡片在 Flexbox 下因 `overflow-x: hidden` 导致高度塌陷为细条的问题，并将移动端工作台切换栏升级为 5 等分网格；修复 Nginx `/api/recordings/` 末尾斜杠导致录制页 404 的问题。

## [v4.6.0] - 2026-12-21

### 修复与数据校准
- **彻底修复多人团战 PK（1v3 / 3v1 / 2v2 / 3v3）计分与胜负判定错误**：
  - 修复抖音多人团战下 `multi_pk_team_id = 0` 时 `PKTracker._recompute_match` 退化为 `N人混战`、仅比对个人分或误将我方队友列入对手导致胜负错判的问题（例如 `1v3 团战` 对方三人总分高于我方却误记为胜）；
  - 新增 `resolve_multi_pk_teams` 队伍聚类算法（优先 `team_id`，其次 `multi_pk_team_rank`，再次 `multi_pk_team_score` 汇总与平局子集和拆分），并完整解析 `LinkMicMethod` / `LinkMicBattleFinish` / SSR / `LinkmicUIMessage` 中的 `multi_pk_team_rank`、`battle_rank`、`arena_battle_bar` 与 `team_id`；
  - `LinkMicBattleFinish` 与 `Database.upsert_pk_battle` 结算采信权威终分（支持偷塔/扣分卡），新增数据库幂等迁移 `_repair_historical_team_pk_battles` 自动修复历史错判记录。
- **全站商品榜单采集 444/429 风控自动熔断冷却（[app/product_boards.py](app/product_boards.py)）**：
  - 降低并发至 4 线程并补充房间级 `Referer` 与请求抖动，命中 3 次 HTTP 444/403/429 立即熔断并自动进入 30~60 分钟冷却（保留历史有效商品缓存），避免每 10 分钟高频重试重置风控封禁。
- **高光打点偏移关联、大文件封装竞态与 TikTok 辅助校准**：
  - 修复 `LiveAnalyticsEngine.record_timeline_event` 未读取 `get_recording_offset` 导致 `rec_id`/`rec_offset_sec` 恒为空的问题；
  - 修复 `FFmpegRecorder` 大文件重封装超时与停机未等待封装完成导致的截断风险，修复异常重启后 `Database._init_schema` 误删 `.recording.ts` 录制记录的问题（改为秒级保留 `.ts` 并在后台无损封装回 MP4）；
  - 修复 `TikTokLiveMonitorSession._aux_task` 未传入 TikTok Cookie 与未同步粉丝数的问题。

### 新增功能与体验重构
- **手机端 PWA 防左右晃动 & 监控工作台全面重构**：
  - 新增 `frontend/manifest.json`、`/manifest.json` 与 `/apple-touch-icon.png` 路由、viewport 防缩放锁、安全区适配与全层级 `overflow-x: hidden; overscroll-behavior-x: none`，解决添加到手机桌面后打开左右晃动问题；
  - 「实时监控」升级为吸顶标签化工作台（`📋 综合看板` / `🏆 当场贡献榜` / `💬 互动流` / `⚔ PK 战况` / `🛒 小黄车` / `📊 趋势洞察`），桌面端默认同屏左流右榜，手机端顶部横向滑动切房 + 一键切换当场贡献榜，告别漫长下拉。
- **云端录像下载全链路提速 & 高光跳转切片**：
  - 服务器开启 Linux 内核 TCP BBR + `fq` 与 64MB 缓冲，优化 Nginx 异步线程零拷贝直出（`aio threads` / `directio` / `output_buffers 4 2m` / 3600s 超时）；
  - 新增 24 小时免 Cookie 签名直链（`GET /api/recordings/{rec_id}/direct_link`）支持 IDM / Aria2 / 迅雷 16 线程下载；前端内置 8 线程并行 HTTP Range 直写硬盘极速下载器与播放器高光节点（`GET /api/recordings/{rec_id}/highlights`）一键跳转切片。
- **Windows 桌面端 `.exe` 安装包与 GitHub Actions 自动发布**：
  - 修复 `app/main.py` 桌面模式 `DesktopApi` 多租户适配与本机自动鉴权，更新 `build/douyin_live.spec`、`build/installer.iss`、`build/build_all.ps1`，新增 `.github/workflows/build-windows.yml` 自动构建并发布 `.exe` 安装包至 GitHub Releases。

## [v4.1.0] - 2026-12-15

### 新增功能
- **支持 TikTok 直播实时监控与无损录制（[app/tiktok_engine.py](app/tiktok_engine.py)）**：
  - 顶部输入框与定时任务弹窗支持直接输入 `@用户名`、`https://www.tiktok.com/@用户名/live`、`vm/vt.tiktok.com` 短链或 `tt:用户名`，与抖音房间统一纳入多房间并发管理；
  - 直连 TikTok 公开房间与拉流接口（零登录 / 零外部 API Key）并基于 `TikTokLive` 实时采集弹幕、礼物连击与当场贡献榜、点赞、进场、关注/分享、实时在线人数，支持 24h 后台定时监控、7 天历史入库与 FFmpeg 无损录制。
- **抖音商品链接分析工作台（[app/product_analyzer.py](app/product_analyzer.py)）**：
  - 侧边栏新增「商品链接分析」页面，并在实时小黄车商品行提供 `🔍 商品分析` 一键直达按钮；
  - 支持解析抖音商品分享口令、`v.douyin.com` 短链、`haohuo.jinritemai.com`、`sslocal://` 链接、商品 ID 或关键词；融合本地历史直播监测价格/销量/GMV、官方高清商品详情图接口（`/aweme/v2/shop/promotion/pack/detail/`）与官方关联带货视频接口，自动输出带货达人排行、高频卖点词云、热门话题与可一键深度拆解的推广短视频列表，报告多租户持久化留存。
- **抖音本地生活团购直播商品识别（修复星巴克等团购直播间识别不到商品）**：
  - 自动识别 SSR `toolbar_data` 中的本地生活团购入口（`component_type = 7`「团购」/ `agg_card_id`），完整接入 `WebcastDataLifeLiveMessage` 实时 JSON 解析，将团购商品与买单卖点实时同步至商品看板并标注「🎟 已挂本地生活团购」。

### 优化与修复
- **彻底修复长时录制中段花屏（如 57 分钟拖动画面花屏）**：
  - 移除导致 FLV B 帧 DTS 乱序的 `-fflags +genpts`，改为内部先录制抗断流 MPEG-TS（`.recording.ts`）保留每一关键帧带内 SPS/PPS，停录后再无损重封装为 `avc3`（H.264）/ `hev1`（HEVC）+ `faststart` MP4，彻底避免中段 PK 分屏或 CDN 切换参数头导致的永久花屏。
- **贡献榜严格只显示当场直播贡献**：
  - 过滤所有 `score = 0` 的纯在线围观观众，仅展示当场有实际音浪贡献的用户；监测到主播下播后开启新场次（`room_id` 变更）时自动落盘旧场次并重置当场贡献榜与统计数据。
- **彻底优化添加监控与切换直播间卡顿**：
  - 后端对纯数字房间号、`live.douyin.com` 链接与 TikTok 用户名改为 0 网络直解析，WS 切房 `select_room` 与广播心跳改为 `asyncio.to_thread` 异步执行、推送节流至 `1.5s`；
  - 前端切房改为零延迟乐观秒切，为房间卡片区引入单事件委托，并为房间网格、当场贡献榜、小黄车商品表、PK 战绩表与趋势图加上 DOM 签名脏检查，大幅降低浏览器主线程负担。
- **已添加房间卡片网格重构 & 移动端 UI 全面改版**：
  - 实时监控顶部已添加房间区升级为自适应多列紧凑卡片面板，支持直播/录制计数、平台筛选（全部 / 抖音 / TikTok）、关键词筛选与多房折叠；
  - 移动端新增固定底部 5 项快捷导航栏（监控 / 总览 / 榜单 / 商品 / 录制）、紧凑双行顶栏、横向平滑滚动胶囊与触控友好表格/弹窗排版。
- **移除自动高光节点功能**：移除播放器中的自动高光节点 UI、`/api/recordings/{rec_id}/highlights` 接口与后端自动高光打点，仅保留简洁的手动起止秒数 FFmpeg 无损切片工具条。

## [v4.0.0] - 2026-12-14

### 新增功能
- **抖音三大实时热度排行榜（侧边栏「实时热度榜」）**：
  - **🔥 抖音实时热点榜**：直连抖音官方 `/aweme/v1/web/hot/search/list/`，支持 **实时总热榜 / 种草带货榜 / 娱乐榜 / 社会榜 / 挑战榜** 五大官方分榜，展示官方热度值、在看人数、相关视频数、上榜时间与官方标签（热/新/爆/沸/首发等）；
  - **📈 上升热度排行榜**：整合 **官方实时上升热点 Top 50**（`trending_list`）与 **实时飙升视频速度榜**（按近 14 天新鲜度衰减加权计算单位小时互动增速 `velocity_score`），第一时间捕捉正在起量的爆款题材与黑马视频；
  - **🎬 实时视频热度榜**：并发聚合抖音全站及 8 大垂直分区（精选剧情 / 影视搞笑 / 知识科普 / 美食探店 / 游戏电竞 / 动漫娱乐 / 音乐文旅 / 时尚热影）热门视频，按综合互动热度实时排序；
  - **全链路一键联动**：任意热词支持一键跳转「搜热点视频」或「拆解代表视频」，任意热门/飙升视频支持一键进入「单视频受众画像深度拆解」，内置 60 秒服务端共享池缓存与关键词实时筛选。
- **短视频与受众画像分析工作台（侧边栏「短视频分析」）**：
  - **达人 / 关键词作品拆解**：实时拉取达人主页核心资料（粉丝数、总获赞、作品数、赞粉比、认证主体、是否在播）及近期爆款作品明细，自动生成 **24h 发布时段分布、高频话题标签云、视频时长分布**；支持从监控中的主播一键直达分析；
  - **单条短视频深度拆解与受众画像**：支持粘贴 `aweme_id`、网页链接、`v.douyin.com` 短链或整段抖音分享口令；基于评论区真实 `ip_label` 绘制 **受众地域分布 Top 15**，并通过礼貌限速并发抽样评论者主页数据呈现 **性别占比、年龄分段与平均年龄、粉丝量级分层** 及 **公开 Apple ID 绑定信号**（明确披露抖音不向第三方暴露具体手机型号与 Android/iOS 系统版本，绝不虚构数据）；同时提供评论热词、购前提问聚类、购买意向、负评预警与相关热门视频推荐；
  - **历史分析报告多租户持久化**：新增 `short_video_reports` 数据表，用户分析结果按账号隔离保存、随时回看或删除。
- **直播间 P0 + P1 + P2 全维度运营深度洞察（对标第三方直播电商数据平台）**：
  - **P0 核心运营指标**：解析官方 `RanklistHourEntranceMessage` 小时榜/带货榜/人气榜实时名次；基于 `RoomIntroMessage` + `SocialMessage` 计算本场精准净涨粉与转粉率；基于利特尔法则与增量去重实时核算 **平均停留时长、互动率、千次观看成交额（GPM）与单 UV 价值**；实时追踪 WRDS `LotteryInfoSyncData` + `LotteryDrawResultEventMessage` **福袋全周期拉流效果**（参与人数、在线拉升峰值、中奖率，持久化至 `room_lotteries`）；
  - **P1 小黄车增强与受众画像 + 弹幕 NLP**：小黄车新增商品类目筛选（`page_category`）、优惠券/满减标签（`benefit_labels`）、活动氛围与实时加购数（`sell_point_data`），自动记录 **讲解片段时间轴与讲解期 GMV/分钟效率**；直播间新增 **实时受众画像与大 V 进场雷达（≥1 万粉）**（融合 WS 实时信号与后台礼貌限速主页年龄/地域/Apple 信号抽样）；弹幕实时 NLP 自动提取热词云、购前提问（尺码/发货/材质/价格/赠品）、购买意向词与负评预警；
  - **P2 运营节奏打点 + 团播积分榜 + 录屏高光一键无损切片**：趋势图自动标注开播、福袋投放、商品讲解切换、PK 开打与流量尖峰事件（持久化至 `room_timeline_events`）；新增团播 `GroupLiveMemberChangeMessage` 成员实时分值榜；录屏播放器内置 **高光时间点跳转与 FFmpeg `-c copy` 秒级无损切片导出**（`POST /api/recordings/{rec_id}/clip`）；支持全维度分析报表 CSV 导出。

## [v3.0.1] - 2026-12-14

### 修复
- **彻底修复已删除房间在服务重启 / 更新后“复活”的问题**：修复 `MultiRoomManager.remove_room()` 在移除 `saved_rooms` 后调用 `sess.stop(disarm_schedule=True)` 时触发 `upsert_saved_room()` 将已删除房间重新写回数据库的问题；为 `RoomMonitorSession` 新增 `_removed` 生命周期防回写保护，防止退出中的工作线程与异步任务再次写入 `saved_rooms`、`recent_rooms` 或历史表。

### 新增功能
- **彻底删除房间及全量房间数据联动清理**：
  - 在单房监控顶部操作栏（`删除房间`）、多房标签页（`✕`）、多房总览卡片（`删除`）、近一周历史房间汉堡抽屉及顶部工具栏统一接入「彻底删除房间」确认弹窗；
  - 新增 `GET /api/rooms/{live_id}/data_summary` 实时统计该房间的监控场次、趋势快照、PK 战绩、小黄车商品与录制视频数量；
  - 升级 `POST /api/rooms/{live_id}/remove` 与新增 `DELETE /api/rooms/{live_id}`：自动停止运行中的监控与录制，默认一并清空该房间全部历史监控场次、趋势快照、PK 战绩、小黄车商品及历史房间记录，并支持按需勾选连同磁盘录制视频文件一并删除且释放配额；删除状态通过 WebSocket 实时广播同步至所有已打开页面。

## [v3.0.0] - 2026-12-14

### 新增功能
- **直播小黄车卖货数据看板**：实时抓取直播间小黄车商品橱窗（真实售价、原价、库存/售罄状态、卖点）与当前讲解商品实时销量（`hot_atmosphere.sale_num`），融合 `LiveShoppingMessage` / `ProductChangeMessage` / `LiveEcomMessage` / `VideoLiveGoodsOrderMessage` / `EcomBuyIntentionMessage` / `ShelfTradeDataMessage` 等电商 WebSocket 消息，实时统计本场新增销量与估算 GMV，自动持久化至 `ecom_products` 表并支持 CSV 导出与历史回溯。
- **实时 PK 战况看板与对手真实抖音名自动识别**：全协议解析 1v1 / 2v2 / 多人混战 PK WebSocket 消息，支持实时血条、开始时间、倒计时、双方 PK 值与分差、每场独立入库归档（`pk_battles`）、单场删除与 CSV 导出；内置异步抖音主播信息反查，自动解析对手真实抖音昵称与抖音号并支持历史记录一键补全。
- **多租户用户与会员配额系统**：新增 SQLite WAL 数据库（`users` / `sessions` / `invite_codes` / `recordings` / `monitor_sessions` / `monitor_snapshots` / `pk_battles` / `ecom_products`），支持管理员邀请码注册、用户数据严格隔离、会员录制配额管理、在线播放/下载/删除个人录制视频与管理员控制台。
- **近一周历史数据 & 折叠汉堡式历史房间管理**：新增「历史监控过的房间」折叠汉堡抽屉，支持按房间单独删除历史监控数据、单场次删除、一键重新监控及顶部历史房间下拉单条删除；底部整合为按日汇总 / 监控场次 / PK 数据记录 / 小黄车卖货四合一标签页。
- **云端 Cookie 智能解析器**：支持整段粘贴 F12 `Copy as cURL (bash/cmd)`、Cookie-Editor JSON、Netscape `cookies.txt` 自动提取包含 `HttpOnly` `sessionid` 的完整登录态以解锁贡献榜隐藏分数与完整小黄车橱窗。

### 优化与修复
- **UI 全面重构（Claude AI 暖纸极简风 + 抖音美好体 + 极简线条 Logo）**：本地托管字节跳动开源 `DouyinSansBold.ttf`，新建极简线条矢量图标 `assets/logo.svg`；将「高价值焦点 · 礼物 & 粉丝团」聚合至综合流右侧的「礼物 · 焦点」标签内；将「采集开关与选项」移至左侧工作区导航栏并扩大右侧「贡献榜」卡片（展示前 30 名）；多房总览卡片新增快捷启停与录制按钮。
- **录制播放秒开 & 零拷贝下载**：修复碎片化 MP4 播放转圈问题（停录时自动零转码 `-movflags +faststart` 重封装），后端支持 Nginx `X-Accel-Redirect` 零拷贝下载与 Range 播放，多路并发监控录制互不卡顿。
- **精准音浪与送礼人数统计**：优化贡献榜与实时连击增量融合、消息 ID 去重及 0 音浪观众剔除逻辑。
