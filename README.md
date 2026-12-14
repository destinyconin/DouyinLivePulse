# 抖韵直播看板 · Douyin Live Pulse (v3.0.1)

多租户云端版抖音直播实时监控、精准音浪与送礼人数统计、**实时 PK 战况与对手抖音昵称自动识别**、**直播小黄车卖货与估算 GMV 看板**、7 天历史数据分析与 24h 后台 FFmpeg 无损录制平台（Claude AI 暖纸极简视觉 + 抖音美好体）。

## v3.0.x 核心能力

- **多租户账号与邀请码注册体系（SQLite WAL 严格隔离）**
  - 管理员专属邀请码发放（支持次数、有效期、赋予等级与备注），PBKDF2-SHA256 密码哈希 + `HttpOnly` 持久化会话；
  - 会员等级配额（普通会员 1 录制 / 3 房间、专业会员 10 录制 / 10 房间、尊享会员 / 管理员无限），完整管理员控制台。
- **直播小黄车卖货看板（实时商品橱窗 + 销量 + 估算 GMV）**
  - 融合抖音直播间商品橱窗接口（真实售价 / 原价 / 库存 / 售罄状态）与实时讲解弹窗接口（`hot_atmosphere.sale_num` 真实累计已售件数）及全套电商 WebSocket 消息（`LiveShoppingMessage`、`ProductChangeMessage`、`LiveEcomMessage`、`VideoLiveGoodsOrderMessage`、`EcomBuyIntentionMessage`、`ShelfTradeDataMessage`）；
  - 实时呈现正在讲解商品焦点卡、本场新增销量与估算 GMV、已捕捉累计 GMV、全量商品搜索筛选与 CSV 导出，并自动持久化至 `ecom_products` 表。
- **实时 PK 战况看板（每场分开记录 + 自动识别对手真实抖音昵称）**
  - 解析 `LinkMicBattle`、`LinkMicMethod`、`LinkMicArmies`、`LinkMicBattleFinish`、`LinkMicBattlePunish`、`LinkmicTeamfight`、`LinkmicUIMessage` 等全协议消息，兼容 1v1 / 2v2 团战 / 多人混战；
  - 内置缓存的异步抖音用户信息解析器（自动将对手 `user_id` 反查为真实抖音昵称与抖音号），支持动态占比血条、倒计时、双方 MVP、每场独立入库归档、单条删除与 CSV 导出。
- **精准音浪与送礼人数统计 + 云端 Cookie 智能解锁**
  - 贡献榜 Top 200 与实时礼物连击高水位去重融合，彻底剔除 0 音浪观众；
  - 支持直接整段粘贴浏览器 F12 `Copy as cURL (bash/cmd)`、Cookie-Editor JSON 或 Netscape cookies 自动提取包含 `HttpOnly` `sessionid` 的完整登录态。
- **24h 后台定时监控录制 + 秒开播放 + Nginx 零拷贝下载**
  - 服务端按北京时间后台定时启停与下播超时自动停止，关闭网页照常运行；
  - FFmpeg `-c copy` 零转码录制并在停录时自动执行无损 `faststart` 重封装（彻底解决 MP4 播放转圈），支持 Nginx `X-Accel-Redirect` 零拷贝直出下载与在线 Range 拖动播放。
- **近一周数据分析 & 折叠汉堡式历史房间管理 + 彻底删除房间与数据**
  - 顶部折叠汉堡框统一管理所有历史监控过的房间（含已移除房间），支持单独查看、一键重新监控与按房间/单场次永久删除数据；
  - 支持在单房顶部、多房标签页、多房总览卡片与历史房间列表一键彻底删除房间并连带清空该房间的监控场次、趋势快照、PK 战绩、小黄车商品（可选连同录制视频一并删除）；
  - 统一标签页整合按日汇总、监控场次、PK 对阵战绩与小黄车卖货历史。

## 云端 / 本地部署运行

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python run_app.py --server-only --port 8090
```

启动后将自动初始化 `data/pulse.db` 与默认管理员账号（可通过环境变量 `PULSE_ADMIN_PASSWORD` 指定初始密码）。

> **免责声明**：本工具仅用于学习、技术研究与个人直播间数据观测，请遵守相关法律法规及平台服务条款。
