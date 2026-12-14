# Changelog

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
