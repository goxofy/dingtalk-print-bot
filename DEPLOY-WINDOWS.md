# Windows 打印主机部署手册（DEPLOY-WINDOWS.md）

本手册用于在常开的 Windows 打印主机上部署 **钉钉打印机器人 MVP**。
打印主机只需能访问公网（主动连接钉钉 Stream 服务器）且与物理打印机处于同一局域网并装好驱动，**无需公网 IP、域名或路由器端口映射**。

---

## 一、前置条件核对
1. Windows 10 / Windows 11 桌面主机（常开，建议在电源设置中关闭休眠与自动睡眠）。
2. 目标物理打印机已安装官方驱动，并在 Windows 中手动打印测试页正常出纸。
3. 已按 `DINGTALK-SETUP.md` 拿到钉钉开放平台的 3 项凭证（`ClientId`、`ClientSecret`、`robotCode`）以及用户本人的 `staffId`。

---

## 二、安装 Python 与项目依赖（使用本目录 venv）

1. 下载并安装 **Python 3.11 ~ 3.13**（Windows 64-bit 安装包，推荐 3.12 或 3.13）：
   - 安装向导底部务必勾选 **Add python.exe to PATH**。
2. 将本项目完整目录放到固定路径（建议路径不含空格和中文），例如：
   ```text
   C:\Apps\dingtalk-print-bot
   ```
3. 打开 **PowerShell**，进入项目目录并创建独立虚拟环境：
   ```powershell
   cd C:\Apps\dingtalk-print-bot
   python --version
   python -m venv venv
   .\venv\Scripts\pip.exe install -r requirements.txt
   ```
4. 先用自带单元测试验证环境正常：
   ```powershell
   .\venv\Scripts\pytest.exe -v
   ```

---

## 三、安装 SumatraPDF 便携版

本项目在 Windows 上采用 **SumatraPDF 便携版**静默打印 PDF（无需安装完整版、不弹窗、启动快）。

1. 前往 SumatraPDF 官网下载 **Portable（便携版 64-bit ZIP）**。
2. 解压得到 `SumatraPDF-x.x.x-64.exe`，重命名为 `SumatraPDF.exe` 并放到固定目录，例如：
   ```text
   C:\Tools\SumatraPDF\SumatraPDF.exe
   ```
   （也可以放在项目内 `C:\Apps\dingtalk-print-bot\tools\SumatraPDF.exe`，只要与 `config.yaml` 中路径一致即可。）

---

## 四、获取 Windows 打印机精确名称并配置 `config.yaml`

### 1. 查询系统打印机精确名称
在 PowerShell 中执行：
```powershell
Get-Printer | Format-Table Name, DriverName, PortName, PrinterStatus -AutoSize
```
复制输出中 `Name` 列的**完整精确名称**（区分空格、大小写和括号，例如 `HP LaserJet Pro MFP M428fdw`）。

### 2. 手动验证 SumatraPDF 静默打印
先放一份测试 PDF（如 `C:\Temp\test.pdf`），在 PowerShell 中手工执行一次命令行确认能真出纸：
```powershell
& "C:\Tools\SumatraPDF\SumatraPDF.exe" -print-to "HP LaserJet Pro MFP M428fdw" -silent -print-settings "fit,paper=A4,simplex,1x" "C:\Temp\test.pdf"
echo $LASTEXITCODE
```
- 返回码 `$LASTEXITCODE` 为 `0` 且打印机正常出纸，说明驱动与 SumatraPDF 通道已打通。
- 参数说明：`fit` 表示自适应页面缩放、`paper=A4` 指定 A4 纸、`simplex` 表示单面、`1x` 表示 1 份；不额外强制 `portrait`/`landscape` 时，SumatraPDF 会按 PDF 页面方向自动旋转适配纸张。

### 3. 编写 `config.yaml`
将 `config.example.yaml` 复制为 `config.yaml`，按实际情况修改关键字段：
```yaml
backend: sumatra
work_dir: ./work

printers:
  "1": "HP LaserJet Pro MFP M428fdw"   # 必须与 Get-Printer 的 Name 完全一致

default_printer: "1"

print_defaults:
  paper: "A4"
  copies: 1
  duplex: false
  auto_rotate: true
  fit: true

limits:
  max_file_size_mb: 50
  allowed_extensions:
    - ".pdf"
    - ".jpg"
    - ".jpeg"
    - ".png"

retention:
  success_delete_seconds: 600     # 成功后 10 分钟删本地文件
  failed_delete_seconds: 86400    # 失败件保留 24 小时
  cleanup_interval_seconds: 60

sumatra:
  executable_path: "C:\\Tools\\SumatraPDF\\SumatraPDF.exe"
  timeout_seconds: 60
```

---

## 五、放置 `.env` 凭证文件

1. 将 `.env.example` 复制为 `.env`（位于 `C:\Apps\dingtalk-print-bot\.env`）。
2. 填入真实值（**严禁把 `.env` 提交到 Git 或发到公开群**）：
   ```dotenv
   DINGTALK_CLIENT_ID=你的ClientId或AppKey
   DINGTALK_CLIENT_SECRET=你的ClientSecret或AppSecret
   DINGTALK_ROBOT_CODE=你的robotCode
   ALLOWED_STAFF_IDS=你的钉钉staffId
   ```
3. 手工前台试运行一次，确认连上钉钉 Stream：
   ```powershell
   cd C:\Apps\dingtalk-print-bot
   .\venv\Scripts\python.exe -m app.main
   ```
   看到日志提示 `钉钉打印机器人启动成功（backend=sumatra, default_printer=1 号机）` 后，在手机/电脑钉钉单聊窗口给机器人发一份 1 页测试 PDF，确认收到两段回执并出纸。测试通过后按 `Ctrl+C` 停止，接着配置开机自启。

---

## 六、配置任务计划程序「登录时自启」

> **重要架构原则：不要做成 Windows 服务（Windows Service）！**
> Windows 服务运行在隔离的 Session 0 中，没有交互式桌面会话，访问本地/网络打印机驱动、用户态打印队列和 SumatraPDF 容易出现找不到打印机、挂起或空白页问题。必须通过 **任务计划程序（Task Scheduler）在当前登录用户的交互会话中自启**。

### 1. 创建启动包装脚本 `start-bot.bat`
在 `C:\Apps\dingtalk-print-bot\` 下新建 `start-bot.bat`（将标准输出与错误追加到日志文件便于排障）：
```bat
@echo off
cd /d C:\Apps\dingtalk-print-bot
if not exist work\logs mkdir work\logs
.\venv\Scripts\python.exe -m app.main >> work\logs\service.log 2>&1
```

### 2. 在「任务计划程序」中创建登录自启任务
1. 按 `Win + R`，输入 `taskschd.msc` 回车，打开 **任务计划程序**。
2. 右侧点击 **创建任务…**（不要点“创建基本任务”，完整向导可以配置失败自动重启）。
3. **常规** 选项卡：
   - 名称：`DingTalkPrintBot`
   - 安全选项：选择 **只在用户登录时运行**（确保运行在当前登录桌面会话）。
   - 勾选 **使用最高权限运行**（可选，避免受 UAC 干扰）。
4. **触发器** 选项卡 → **新建**：
   - 开始任务选择：**登录时**。
   - 选择 **特定用户**（打印主机日常登录的 Windows 账号）。
   - 勾选 **延迟任务时间：30 秒**（等待网卡与打印后台处理程序 Print Spooler 就绪）。
5. **操作** 选项卡 → **新建**：
   - 操作：**启动程序**。
   - 程序或脚本：`C:\Apps\dingtalk-print-bot\start-bot.bat`
   - 起始于（可选，**必填**）：`C:\Apps\dingtalk-print-bot`
6. **条件** 选项卡：
   - 取消勾选「只有在计算机使用交流电源时才启动此任务」。
   - 勾选「只有在以下网络连接可用时才启动 → 任何连接」。
7. **设置** 选项卡：
   - 勾选「如果任务失败，按以下频率重新启动」：`1 分钟`，尝试重启次数 `999`（或较大值）。
   - **取消勾选**「如果任务运行时间超过以下时间，停止任务」（非常关键！默认 3 天会自动杀掉常驻进程，务必取消勾选）。
   - 如果此任务已在运行，规则选择：**请勿启动新实例**。
8. 点击 **确定** 保存。

> **无人值守主机提示**：如果打印主机停电重启后没人输入开机密码，可以在 Windows 中按需配置该打印专用账号的自动登录（`netplwiz` / Sysinternals Autologon），使机器重启后自动进入用户会话并触发「登录时」任务。

---

## 七、开机自启验证清单
1. 在任务计划程序中右键 `DingTalkPrintBot` → **运行**，状态应变为「正在运行」。
2. 打开 `C:\Apps\dingtalk-print-bot\work\logs\service.log`，确认无报错且已连接钉钉 Stream。
3. **真实重启一次 Windows 主机**，等待登录桌面后约 30~60 秒：
   - 打开任务管理器 → 详细信息，确认存在 `python.exe` 进程。
   - 检查 `work\logs\service.log` 有本次开机时间的启动日志。
   - 用钉钉单聊发 1 份 PDF 和 1 张 JPG，确认：
     - 机器人回复「已收到《文件名》，共 N 页，打印中」
     - 机器人回复「已提交到 1 号机打印队列……」
     - 物理打印机出纸正常
     - 10 分钟后检查 `work\downloads\` 下对应原件已被自动删除

---

## 八、常见故障排查

| 现象 | 可能原因 | 排查与解决方法 |
| --- | --- | --- |
| 回执提示 `未找到 SumatraPDF 可执行文件` | `config.yaml` 中 `sumatra.executable_path` 路径写错或反斜杠未转义 | 用双反斜杠 `C:\\Tools\\SumatraPDF\\SumatraPDF.exe` 或正斜杠 `C:/Tools/SumatraPDF/SumatraPDF.exe`，核对文件是否存在 |
| 回执提示 `SumatraPDF 提交打印失败` | `config.yaml` 打印机名称与系统不完全一致，或打印机驱动异常 | 运行 `Get-Printer` 逐字核对 `Name`；手工执行第四节命令行看具体报错 |
| 机器人回复「已提交到 1 号机打印队列」但未出纸 | 普通打印机不回传出纸确认，可能缺纸、卡纸、脱机或打印队列暂停 | 打开 Windows「打印机和扫描仪 → 打开打印队列」查看是否脱机/暂停/卡纸；重启 Windows `Print Spooler` 服务 |
| 提示 `换取钉钉文件下载链接失败` | `downloadCode` 过期、网络阻断、或应用缺少权限 | 检查网络能否访问 `https://api.dingtalk.com`；对照 `DINGTALK-SETUP.md` 核对权限与 `DINGTALK_ROBOT_CODE` |
| 发文件后收到「权限告警：不在白名单内」 | `.env` 中 `ALLOWED_STAFF_IDS` 填错或前后有多余字符 | 核对告警回执中打印出的 `staffId=...` 值，将其精确填入 `.env` 的 `ALLOWED_STAFF_IDS` 并重启进程 |
| 运行三天后机器人突然离线 | 任务计划程序未取消勾选「超过 3 天停止任务」，或主机进入睡眠 | 在任务属性「设置」中取消勾选运行时长限制；在 Windows 电源选项里关闭睡眠 |
| 启动后想看历史失败任务与原件 | 失败件默认保留 24 小时 | 运行 `.\venv\Scripts\python.exe -m app.simulate --list-jobs` 查看队列状态，失败原件位于 `work\downloads\job_<ID>\`，审计日志位于 `work\logs\audit.jsonl` |
