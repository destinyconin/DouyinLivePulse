# 抖韵直播看板 · Douyin Live Pulse (v2.0.0)

基于 `cv-cat/DouYin_Spider` 直播核心协议（纯 Python 签名 + Protobuf WebSocket）封装的轻量级 Windows 新拟态多房间直播监控与录制桌面应用。

## 核心能力（v2.0.0）

- **多直播间并发监控**：支持同时添加与监控多个直播间，顶部多房间拟态标签栏实时呈现每个房间的在线人数、录制红点与倒计时，支持「单房详情」与「多房总览」一键切换。
- **定时时段监控 + 下播超时自动停止**：每个房间可独立配置「定时开始/结束时段（支持跨午夜与每日循环）」以及「下播后 N 分钟（默认 30 分钟）仍未复播自动停止监控」，复播时无缝重连并自动开新分段续录。
- **FFmpeg 零转码直播录制**：自动检测系统/自定义 `ffmpeg.exe`，采用 `-c copy` 原画/超清/高清/标清多路并发录制，默认使用防损坏分段式 MP4（同时支持 TS / FLV），优雅封包不损坏视频。
- **200 万+ 超大房抗卡死与精准校准**：内置 18 秒无数据帧断线看门狗、节点切换自动重连、30 秒 REST 权威人数与总赞校准、前端 rAF 合并节流与高频点赞/进场 UI 聚合保护（后台全量计数精确不丢）。
- **直播间贡献榜 + 总音浪反推 + 粉丝团全景**：自动拉取 Top 200 真实抖音昵称贡献榜（彻底过滤“热心观众”），按个人贡献值累加反推总音浪与估算流水；粉丝团同步解析总团员数、本场入团、升级、点亮与活跃团员去重统计。
- **全功能独立开关 + 内置自动获取 Cookie + 右键粘贴菜单**：内置 Edge WebView2 网页登录自动捕获完整 Cookie（含 HttpOnly 登录态），修复窗口置顶卡死（纯 Win32 异步置顶），所有输入框均支持新拟态右键粘贴/复制/剪切菜单。

## 源码运行

```powershell
pip install -r requirements.txt
python run_app.py
```

## 一键打包 `.exe` 与 `Setup.exe` 安装程序

```powershell
powershell -ExecutionPolicy Bypass -File .\build\build_all.ps1
```

产物位置：
- 绿色便携目录：`dist\DouyinLivePulse\DouyinLivePulse.exe`
- Windows 安装程序：`release\DouyinLivePulse_Setup_v2.0.0.exe`

> **免责声明**：本工具仅用于学习、技术研究与个人直播间数据观测，请遵守相关法律法规及平台服务条款。
