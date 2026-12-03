# macOS（launchd）部署手册（DEPLOY-MACOS.md）

本手册用于在 macOS 主机（示例路径 `/Users/YOUR_USERNAME/Projects/dingtalk-print-bot`）上通过系统原生 **launchd（LaunchAgent）** 常驻运行钉钉打印机器人，并通过 macOS 内置 **CUPS（`lp` 命令）** 驱动局域网打印机出纸。

> **重要提醒**：在完成「前置条件」中的 `.env` 钉钉凭据和 `config.yaml` 配置并通过一次前台试运行前，**不要**执行 `launchctl bootstrap`；因为 plist 启用了 `KeepAlive=true`，缺少凭据退出后 launchd 会反复拉起进程。

---

## 一、前置条件检查

### 1. 准备 `.env` 钉钉凭据
先按 [DINGTALK-SETUP.md](./DINGTALK-SETUP.md) 在钉钉开放平台建好企业内部应用机器人并审批发布，再在项目根目录创建 `.env`：
```bash
cd /Users/YOUR_USERNAME/Projects/dingtalk-print-bot
cp .env.example .env
```
编辑 `.env`，填入真实值（**严禁提交到 Git**）：
```dotenv
DINGTALK_CLIENT_ID=dingXXXXXXXXXXXXXXXX
DINGTALK_CLIENT_SECRET=your_client_secret_here
DINGTALK_ROBOT_CODE=dingXXXXXXXXXXXXXXXX
# 多人使用以英文逗号分隔多个 staffId
ALLOWED_STAFF_IDS=0123456789012345,0123456789012346
# 互动选机卡片模板 ID（按 CARD-SETUP.md 搭建发布后填入；留空则明确降级默认机）
DINGTALK_CARD_TEMPLATE_ID=
```

### 2. 配置 CUPS 打印队列（含第二台「中登打印机」）与 `config.yaml`
1. **核查 1 号机（办公室打印机 `Printer_Office`）**：
   ```bash
   lpstat -p
   lpstat -v
   ```
   确认 `Printer_Office` 状态为 `idle`。
2. **添加 2 号机（中登打印机 `Printer_SiteA`，IP `192.168.1.51`）**：
   使用 IPP Everywhere 驱动创建 CUPS 队列：
   ```bash
   lpadmin -p Printer_SiteA -E -v ipp://192.168.1.51/ipp/print -m everywhere
   ```
3. **验证两台 CUPS 队列状态并打印测试页**：
   ```bash
   # 查看两台队列均已就绪
   lpstat -p
   lpstat -v

   # 分别用 lp 手工验证出纸（替换为本机一份 1 页测试 PDF）
   lp -d "Printer_Office" -n 1 -o media=A4 -o sides=one-sided -o fit-to-page /path/to/test.pdf
   lp -d "Printer_SiteA" -n 1 -o media=A4 -o sides=one-sided -o fit-to-page /path/to/test.pdf
   ```
4. 核对 `/Users/YOUR_USERNAME/Projects/dingtalk-print-bot/config.yaml`（v2 多打印机 + 互动卡片结构）：
   ```yaml
   backend: cups
   work_dir: ./work

   printers:
     "1":
       display_name: "办公室打印机"
       system_name: "Printer_Office"
     "2":
       display_name: "中登打印机"
       system_name: "Printer_SiteA"

   default_printer: "1"

   selection_timeout_sec: 300
   card:
     enabled: true
     template_id: ""   # 优先读取 .env 中的 DINGTALK_CARD_TEMPLATE_ID

   print_defaults:
     paper: "A4"
     copies: 1
     duplex: false
     auto_rotate: true
     fit: true

   cups:
     lp_command: "lp"
     timeout_seconds: 60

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

### 3. 网络与目录检查
- **双边网络连通性**：本机需同时能访问钉钉公网（Stream WebSocket 与 `https://api.dingtalk.com`）以及企业 WPS 文档转换服务（自备，用于 Office 文档转 PDF）。
- **日志目录**：确保项目 `logs/` 目录存在（plist 会把标准输出与错误日志写到该目录）：
  ```bash
  mkdir -p /Users/YOUR_USERNAME/Projects/dingtalk-print-bot/logs
  ```
- **前台试运行一次**：
  ```bash
  cd /Users/YOUR_USERNAME/Projects/dingtalk-print-bot
  ./venv/bin/python -m app.main --config /Users/YOUR_USERNAME/Projects/dingtalk-print-bot/config.yaml
  ```
  看到日志打印 `钉钉打印机器人启动成功（backend=cups, default_printer=1 号机）` 且单聊实测出纸正常后，按 `Ctrl+C` 停止，再交给 launchd 托管。

---

## 二、launchd 安装与日常运维命令（`gui/$UID`）

服务配置件位于：[deploy/com.example.dingtalk-print-bot.plist](./deploy/com.example.dingtalk-print-bot.plist)
- `Label`：`com.example.dingtalk-print-bot`
- `WorkingDirectory`：`/Users/YOUR_USERNAME/Projects/dingtalk-print-bot`
- `RunAtLoad` / `KeepAlive`：均为 `true`（登录桌面自动启动，异常退出自动拉起）
- 日志输出：`/Users/YOUR_USERNAME/Projects/dingtalk-print-bot/logs/launchd-stdout.log` 与 `launchd-stderr.log`

### 1. 安装 plist 到当前用户 LaunchAgents
```bash
mkdir -p ~/Library/LaunchAgents /Users/YOUR_USERNAME/Projects/dingtalk-print-bot/logs
cp /Users/YOUR_USERNAME/Projects/dingtalk-print-bot/deploy/com.example.dingtalk-print-bot.plist \
   ~/Library/LaunchAgents/com.example.dingtalk-print-bot.plist

# 校验 plist 语法
plutil -lint ~/Library/LaunchAgents/com.example.dingtalk-print-bot.plist
```

### 2. 启动（加载并拉起服务）
```bash
launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.example.dingtalk-print-bot.plist
```

### 3. 查看运行状态
```bash
# 查看详细状态（PID、退出码、运行状态、重启次数）
launchctl print gui/$UID/com.example.dingtalk-print-bot

# 简要查看进程列表
launchctl list | grep dingtalk-print-bot
```

### 4. 重启服务
- **仅修改了代码、`.env` 或 `config.yaml`**（无需重新加载 plist）：
  ```bash
  launchctl kickstart -k gui/$UID/com.example.dingtalk-print-bot
  ```
- **修改了 plist 本身**（需先卸载再重新加载）：
  ```bash
  launchctl bootout gui/$UID ~/Library/LaunchAgents/com.example.dingtalk-print-bot.plist
  cp /Users/YOUR_USERNAME/Projects/dingtalk-print-bot/deploy/com.example.dingtalk-print-bot.plist \
     ~/Library/LaunchAgents/com.example.dingtalk-print-bot.plist
  plutil -lint ~/Library/LaunchAgents/com.example.dingtalk-print-bot.plist
  launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.example.dingtalk-print-bot.plist
  ```

### 5. 停止服务（卸载）
```bash
launchctl bootout gui/$UID ~/Library/LaunchAgents/com.example.dingtalk-print-bot.plist
```
> 若同时要取消开机登录后自启，卸载后删除 `~/Library/LaunchAgents/com.example.dingtalk-print-bot.plist` 即可。

### 6. 查看日志
```bash
# 实时查看 launchd 标准输出与错误日志
tail -f /Users/YOUR_USERNAME/Projects/dingtalk-print-bot/logs/launchd-stdout.log \
        /Users/YOUR_USERNAME/Projects/dingtalk-print-bot/logs/launchd-stderr.log

# 查看打印审计日志（仅含元数据，不含文档内容）
tail -f /Users/YOUR_USERNAME/Projects/dingtalk-print-bot/work/logs/audit.jsonl

# 查看 SQLite 任务队列状态
/Users/YOUR_USERNAME/Projects/dingtalk-print-bot/venv/bin/python -m app.simulate --list-jobs
```

---

## 三、常见问题排查

| 现象 | 排查方法 |
| --- | --- |
| `launchctl bootstrap` 返回 `Bootstrap failed: 5: Input/output error` | 通常表示该 Label 已加载（先执行 `bootout` 再 `bootstrap`），或 plist 路径/权限有误，先跑 `plutil -lint` 校验 |
| 进程反复重启、退出码非 0 | 查看 `logs/launchd-stderr.log`：最常见原因是 `.env` 未填齐 `DINGTALK_CLIENT_ID` / `DINGTALK_CLIENT_SECRET` / `DINGTALK_ROBOT_CODE`，或 `config.yaml` 语法错误 |
| 回执提示 `CUPS 提交打印失败` | 运行 `lpstat -p` 核对 `config.yaml` 中打印机名称是否精确一致；运行 `lpq -P <打印机名>` 查看队列是否暂停/缺纸，必要时在「打印机与扫描仪」中恢复队列 |
| Office 文档提示 WPS 远程转换超时/网络异常 | 确认本机可访问企业 WPS 文档转换服务（自备）所在网络，以及 `config.yaml` 中 `wps_remote.enabled` 与 `base_url` 配置正确 |
| Mac 休眠后机器人断线 | 在「系统设置 → 电池 / 节能」中关闭接通电源时的自动休眠（或使用 `caffeinate`），避免休眠导致钉钉 Stream 长连接中断 |
