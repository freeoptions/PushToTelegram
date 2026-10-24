# PushToTelegram 项目专属规则

本项目继承 Codex 已加载的全局 `AGENTS.md`（本机：`C:\Users\freez\.codex\AGENTS.md`）；以下保留项目专属规则。

- 本项目是个人使用的 Bilibili UP 投稿提醒工具，包含 Python 业务代码、桌面界面和 PyInstaller 配置；主入口包括 `app.py`、`backend_api.py` 和 `telegram_client.py`。
- 开发验证优先使用项目现有 Python 环境；正式打包授权后使用 `npm run build:pyqt`，不要擅自改为其他打包方式。
- 项目名与交付映射：`PushToTelegram -> PushToTelegram.exe`。
- 最终 Windows 产物只复制到 `D:\@Software\PushToTelegram\PushToTelegram.exe`，不要复制 `build`、`dist`、PDB 或其他中间产物。
- `config.json`、`history.db`、`app.log`、本地 Telegram/Bilibili 凭据、Cookie、下载记录和去重记录属于个人运行数据，不要提交或覆盖。
- 涉及请求频率、随机间隔、投稿去重或 Telegram 推送时，保持现有的低频和防重复行为。
- B站统一请求入口须将 HTTP 412 转为 BiliRiskControlError，不能等 JSON 错误码解析；初始化与重试路径不得吞掉风控或继续请求，启用 B站目标时沿现有风控流程停止本轮 B站任务，Steam 独立继续。

## Steam 价格追踪

- 正式桌面界面是 app.py 的 Qt Widgets；src/App.tsx 是旧前端，不要只改旧页面后认为正式 EXE 已生效。
- 粘贴 Steam 链接时先离线解码 URL 中的名称并保存到 SteamTarget.name_hint，再将 game_ref 规范化为 AppID；无自定义名称时，抓取前使用 name_hint，抓取后优先显示正式名称。添加和编辑目标只做离线处理，不能只保存 AppID 后丢弃链接名称。
- SteamTarget.label 用作自定义显示名称，列表及 Telegram 推送优先显示它；“改名”和编辑中的“显示名称”共用此字段，清空恢复自动名称。抓取不得覆盖自定义名称，原名称保留在提示和搜索中；改名不改变 AppID、价格记录或发送去重。
- Steam 不设固定轮次冷却，手动、自动和启动检查均可抓取启用的游戏；保留每次请求间隔和发送去重。EXE 同级 steam_history.db 保存价格与最近请求时间，也是个人运行数据，不提交、覆盖或清理。
- Steam / 小黑盒相邻请求使用独立可配置的最小、最大秒数；未设置过时继承 B站现有配置，不将 10～15 秒写死。B站现有间隔和去重逻辑保持不变。
- Steam 与视频任务独立抓取，视频 Cookie 初始化、风控或失败不得阻塞 Steam。Telegram 发送共享队列与消息间隔；取消必须覆盖两个任务并保留已成功发送的去重记录。
- Steam 仅推送现价达到已知史低的游戏（平史低或新史低）；未达史低、史低未知只保存报价与更新界面，失败重试及待发送计数也必须过滤。持续相同报价不重复提醒，确认涨价后再次达到史低可以重新提醒。
- 桌面“立即抓取”支持仅 B站、仅 Steam 和全部；单独抓取不得请求其他平台，Steam 单独抓取也不得初始化 B站 Cookie。启动与定时检查保持全部范围。
- 小黑盒搜索接口已验证包含 price.lowest_price_raw / is_lowest / new_lowest；lowest_price 可能按整元取整。按 Steam AppID 匹配、使用精确金额，只采用 price，不能误用 heybox_price 商城报价。名称查询必须唯一同名匹配，不能自动采用第一个模糊结果。
- 自动化检查用临时业务目录和网络桩，禁止测试向真实 Telegram 发送消息或修改现有游戏冷却记录。

## 历史打包副本与缓存

- 项目内只保留最近一次成功且验证完整的正式打包版本，固定交付位置的当前版本另行保留。不要累计 `build/build-<时间戳>`、`dist/build-<时间戳>`、旧名 EXE 或重复压缩包。
- 新版构建、复制及文件一致性验证成功后，清理已确认的旧版生成副本及其专属临时中间目录；构建失败时保留上一成功版本，不仅凭修改时间判断。
- 清理前列出具体绝对路径、版本依据和影响，按全局可恢复清理规则处理。不得触碰配置、数据库、日志、凭据、下载记录或受版本控制的用户修改。
- 保留当前 PyInstaller 增量缓存、项目 `.venv` 及共享 pip 下载缓存，不整目录清空 `build` 或 `dist`。共享缓存遵循上级 `AGENTS.md`；迁移前先核对有效配置和可用空间。

## 构建与共享缓存约束

- 依赖安装、编译检查或打包前，必须主动读取并遵守 D:\MyCodes\@UploadToGithub\AGENTS.md（共享规则），不依赖仓库外父目录自动加载；本项目已有的构建入口、交付方式及更严格限制继续适用。
- Windows 最终 Release 构建须有“11”“构建”“打包”等明确授权，并使用本项目既有正式入口；普通修改只做已允许的必要检查，前端构建或编译检查不等于最终打包授权。构建授权不自动包含启动 GUI、安装或发布。
- 使用 npm、pip、uv 时，下载缓存分别使用 E:\BuildCaches\npm、E:\BuildCaches\pip、E:\BuildCaches\uv，不改回 C 盘或重建旧入口。其他工具沿用已确认的有效位置；BUILD_CACHE_PLAN.md 中尚未实施的规划不视为已迁移。不同工具使用各自缓存子目录。
- 执行前核对工具实际缓存配置及当前进程环境，特别是 GRADLE_USER_HOME、CARGO_HOME、RUSTUP_HOME、APPDATA、LOCALAPPDATA；继承异常时，只为当前命令补齐经核实的现有配置，不擅改全局环境、迁移缓存或新建替代缓存目录。
- 复用现有依赖和增量编译缓存；只有依赖变化、缺失或确认损坏时才处理对应部分，不盲目重装全部依赖、清缓存或全量重建。不执行 cargo clean，不擅删有效 Gradle/Release 缓存；node_modules、.venv、项目 .gradle 和编译输出继续按项目隔离。
- 只执行本次任务必要的检查，不顺带构建其他项目或无关模块；通过后没有新修改或新问题，不重复全量检查。较大下载或构建前核对源码、缓存及产物所在盘的可用空间和实际输出路径，空间不足先说明，不靠清空有效缓存解决。
- 历史正式打包副本只保留最近一次成功且验证完整的版本，固定交付位置的当前版本另行保留；新版验证并交付成功后再按共享规则及本项目清理例外处理旧副本，失败保留上一成功版本。源码、用户修改、运行数据和有效构建缓存不属于历史副本。
