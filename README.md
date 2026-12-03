# 钉钉打印机器人（dingtalk-print-bot）

将钉钉单聊窗口收到的 PDF / JPG / PNG 及常见 Office 文档自动下载、转换排版，通过钉钉互动卡片选择目标打印机与黑白/彩色、单面/双面选项，并按每台打印机独立 FIFO 队列静默送达物理打印机，支持多人白名单、自动双面与手动双面两阶段翻纸流程。

## 核心特性
- **机器人类型**：钉钉企业内部应用机器人，仅支持**人与机器人单聊**。
- **Stream 长连接**：基于官方 SDK `dingtalk-stream`，同一长连接同时承载消息接收与互动卡片回调（`/v1.0/card/instances/callback`），无需公网 IP、域名或端口映射。
- **实时下载与多图支持**：收到单聊文件、图片或图文混排（`richText`，多图打包消息拆分为每张图独立任务与选机卡片、忽略纯文本）后**立即**使用 `downloadCode` 换链下载原件，不攒批；合并转发（`chatRecord`）受钉钉平台限制仅推送摘要无下载凭证，会明确提示改为逐个直接发送或单条转发。
- **文档格式处理**：
  - **PDF**：统计页数，自动识别竖版/横版/旋转页；
  - **JPG / PNG**：自动处理 EXIF 方向与透明通道，等比排版为标准 A4 PDF；
  - **Office 文档**（`.doc/.docx/.xls/.xlsx/.ppt/.pptx/.wps/.et/.dps/.rtf/.odt/.ods/.odp`）：接入企业 WPS 文档转换服务（自备）转为 PDF 后进入统一打印通道。
- **两步互动卡片选机与能力适配**：
  1. **第一步（选机）**：卡片展示由 `config.yaml` 动态生成的全部打印机按钮与取消按钮；
  2. **第二步（确认选项）**：进入所选打印机的独立默认选项（例如自动双面机默认黑白+双面，手动双面机默认黑白+单面），支持黑白/彩色、单面/双面切换、返回重选、取消或确认打印；单色机自动隐藏彩色按钮并拦截非法彩色回调，双面按钮按机器能力显示「自动双面」或「手动双面」；
  3. **两步共用有效期**：默认 5 分钟内有效（`selection_timeout_sec: 300`），超时自动置 `expired` 并清理本地文件；模板未配置或发卡失败时，明确回复降级文案并按默认机单面黑白直打入队。
- **手动双面两阶段流程**：针对不支持硬件双面的打印机，多页任务选手动双面时先提交奇数页（`page-set=odd`）并**立即释放打印机 FIFO 队列**，卡片切为「继续打偶数页」并发送翻纸文本提醒（10 分钟单次提醒，30 分钟超时取消）；点击继续后提交偶数页（`page-set=even`）；单页文件自动跳过翻纸流程。
- **每机独立 FIFO 队列与重启恢复**：
  - 基于 SQLite 持久化与原子领取，同一台打印机严格串行 FIFO，不同打印机互不阻塞并行执行；
  - 重启恢复：`queued` 自动续打；`printing` 置 `failed`（注明重启中断）绝不自动重打；未过期的待选/待确认/待翻纸任务保留等待，已过期的自动清理。
- **回执口径与隐私安全**：回执仅写「已提交到『显示名』打印队列…」，不伪称出纸成功；支持多人 `staffId` 白名单、50MB 文件大小上限与魔数校验、成功 10 分钟 / 失败 24 小时自动清理（取消/超时立即清理）、审计日志仅记元数据不记文件内容。
- **可替换打印后端**：
  - `cups`：macOS / Linux CUPS `lp` 后端（支持标准 IPP/PPD 及可选本地 `brlaser` 光栅化通道）；
  - `sumatra`：Windows SumatraPDF 便携版静默打印后端；
  - `mock`：无物理打印机时的本地开发/测试模拟后端。

## 目录结构
```text
dingtalk-print-bot/
├── app/
│   ├── audit.py              # 仅记录元数据的审计日志
│   ├── bot.py                # 钉钉 Stream 消息、卡片回调与主动单聊通知
│   ├── cards.py              # 互动卡片参数构造（含 4 个按钮组级显隐变量）与收发器
│   ├── config.py             # YAML 配置与 .env 凭证加载
│   ├── downloader.py         # 钉钉文件立即下载器 & 本地模拟下载器
│   ├── main.py               # 生产启动入口（python -m app.main）
│   ├── models.py             # 任务状态机与打印机能力模型
│   ├── pipeline.py           # PDF 分析、图片转 A4 PDF 与格式校验
│   ├── wps_converter.py      # 企业 WPS 文档转换服务（自备）客户端
│   ├── queue.py              # SQLite 队列、平滑迁移、原子 FIFO、恢复与清理
│   ├── service.py            # 核心编排、每机 FIFO Worker 池、两步选机与手动双面
│   ├── simulate.py           # 本地模拟入口（python -m app.simulate）
│   └── print_backends/
│       ├── base.py           # PrinterBackend 抽象接口
│       ├── mock.py           # 开发测试 Mock 后端
│       ├── sumatra.py        # Windows SumatraPDF 便携版后端
│       └── cups.py           # macOS / Linux CUPS lp 后端
├── deploy/
│   ├── com.example.dingtalk-print-bot.plist  # macOS launchd LaunchAgent 示例
│   └── dingtalk-print-bot.service            # Linux systemd 服务示例
├── tests/                    # 全量 mock 单元测试与集成测试
├── config.example.yaml       # 配置文件示例
├── .env.example              # 环境变量凭证示例
├── requirements.txt          # Python 依赖列表
├── CARD-SETUP.md             # 钉钉互动选机卡片搭建指南（含按钮组级显隐说明）
├── DINGTALK-SETUP.md         # 钉钉开放平台应用与机器人开通清单
├── DEPLOY-MACOS.md           # macOS（launchd + CUPS）部署手册
└── DEPLOY-WINDOWS.md         # Windows（任务计划程序 + SumatraPDF）部署手册
```

## 快速开始

### 1. 安装依赖
```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
```

### 2. 准备配置文件与环境变量
```bash
cp config.example.yaml config.yaml
cp .env.example .env
```
按需编辑 `config.yaml`（设置 `backend`、各打印机 `system_name` 与能力/默认选项，以及可选 `wps_remote.base_url`）与 `.env`（填入钉钉凭据、`ALLOWED_STAFF_IDS` 白名单与 `DINGTALK_CARD_TEMPLATE_ID`）。

> `.env` 与 `config.yaml` 均已加入 `.gitignore`，切勿提交真实密钥或内网配置到代码仓库。

### 3. 运行单元测试（100% Mock）
```bash
./venv/bin/pytest -v
```

### 4. 本地模拟验证（无需钉钉凭证与物理打印机）
```bash
# 基础直打模拟
./venv/bin/python -m app.simulate /path/to/sample.pdf

# 互动选机卡片两步模拟（选机 + 确认）
./venv/bin/python -m app.simulate /path/to/a.pdf --interactive --sender 0123456789012345 --select 1

# 模拟取消 / 超时 / 无模板降级
./venv/bin/python -m app.simulate /path/to/a.pdf --interactive --select cancel
./venv/bin/python -m app.simulate /path/to/a.pdf --interactive --expire
./venv/bin/python -m app.simulate /path/to/a.pdf --interactive --template-id ""

# 查看任务队列 / 执行重启恢复 / 触发清理
./venv/bin/python -m app.simulate --list-jobs
./venv/bin/python -m app.simulate --recover
./venv/bin/python -m app.simulate --cleanup
```

### 5. 互动卡片搭建与平台部署
- **钉钉应用与机器人开通**：见 [DINGTALK-SETUP.md](./DINGTALK-SETUP.md)
- **互动卡片模板搭建**：见 [CARD-SETUP.md](./CARD-SETUP.md)（支持 4 个按钮组级显隐变量 `grp_color_visible` / `grp_duplex_visible` / `grp_printers_visible` / `grp_actions_visible`，终态整组隐藏无空行）
- **macOS（launchd + CUPS）**：见 [DEPLOY-MACOS.md](./DEPLOY-MACOS.md) 与 [deploy/com.example.dingtalk-print-bot.plist](./deploy/com.example.dingtalk-print-bot.plist)
- **Linux（systemd + CUPS）**：见 [deploy/dingtalk-print-bot.service](./deploy/dingtalk-print-bot.service)
- **Windows（任务计划程序 + SumatraPDF）**：见 [DEPLOY-WINDOWS.md](./DEPLOY-WINDOWS.md)

前台手动启动：
```bash
./venv/bin/python -m app.main
```

## 企业 WPS 文档转换服务（自备）

如需支持 Office 文档（`.doc/.docx/.xls/.xlsx/.ppt/.pptx/.wps` 等）自动转 PDF，可自备兼容三步 HTTP 接口的企业 WPS 文档转换服务，并在 `config.yaml` 中配置 `wps_remote`：
1. `POST /web-preview/api/upload`（`multipart/form-data`，返回 `data.id`）
2. `POST /web-preview/api/convert`（紧凑 JSON + `Content-Md5` + `WPS-Date`，返回 `data.download`）
3. `GET /web-preview/api/download/{download}`（返回 PDF 或 JSON 二次下载地址，校验 `%PDF-` 与 PDF 结构）

```yaml
wps_remote:
  enabled: true
  base_url: "https://wps.example.com"
  upload_path: "/web-preview/api/upload"
  convert_path: "/web-preview/api/convert"
  download_path: "/web-preview/api/download/{download}"
  timeout_sec: 120
  verify_tls: true
  file_field: "file"
  target_format: "pdf"
```
如暂不启用 Office 转换，将 `wps_remote.enabled` 设为 `false` 即可（仍支持 PDF / JPG / PNG 打印）。

---

本项目为个人自用工具脱敏开源版，配置均为示例。
