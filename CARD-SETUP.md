# 钉钉互动选机卡片搭建指南（CARD-SETUP.md — v3.1 两步确认版）

本指南适用于 **PrintBot v3.1**（**每台打印机独立默认选项** + **第一步选机 / 第二步确认打印** + **手动双面继续打偶数页**），供你在钉钉卡片搭建平台（`https://card.dingtalk.com`）维护与升级选机卡片模板。

> **AI 卡片关键前提（已实证）**
> - 当前使用的是 **AI 卡片模板**，全部组件搭建在 **「完成状态」** 分区；后端会在选机、确认、等待翻纸、终态四种状态下统一传 `"flowStatus": "3"` 与 `"content"`（与 `body` 相同的 markdown）。
> - 平台会自动忽略模板中尚未绑定的多余变量，**不会报错**；因此可先上线 v3.1 后端，再按本文在草稿模板里增补组件并发布。

---

## 一、模板变量清单（`cardParamMap`）

### 1. 基础与状态变量
| 变量名 | 类型 | 示例值 | 说明 |
| --- | --- | --- | --- |
| `flowStatus` | String | `3` | AI 卡片渲染分区（固定 `"3"` 对应完成状态） |
| `title` | String | `选择打印机` | 卡片标题 |
| `body` / `content` | String | `**文件**：方案.pdf\n**页数**：3 页\n**大小**：1.20 MB` | 文档信息 Markdown（`content` 为 `body` 镜像） |
| `status_text` | String | 第一步：`请选择打印目标（5 分钟内有效）`<br>第二步：`已选：办公室打印机`<br>等待翻纸：`奇数页已提交，请翻纸后点继续` | 随阶段自动切换 |
| `options_text` | String | 第一步：`先选择打印机，下一步确认打印选项`<br>第二步：`当前选择：黑白 · 双面` / `当前选择：黑白 · 单面` | 放状态行正下方 |
| `show_buttons` | String | `true` / `false` | 打印机按钮组总显隐开关（仅第一步 `AWAITING_SELECTION` 为 `true`，其余阶段为 `false`） |
| `job_id` | String | `42` | 关联的任务 ID |

### 2. 打印机按钮（第一步显示，按 `config.yaml` 动态生成）
后端按 `config.printers` 的实际数量动态生成 `btn1_*`、`btn2_*`、`btn3_*` …… `btnN_*`（同时在 `sys_full_json_obj` 提供 `printerButtons` 动态数组）：

| 变量名 | 说明 | 进入第二步后的独立默认值 |
| --- | --- | --- |
| `btn1_text` / `btn1_action` / `btn1_visible` | 1 号机（`办公室打印机` / `print_to:1`） | 黑白 + 自动双面（`bw` / `duplex`） |
| `btn2_text` / `btn2_action` / `btn2_visible` | 2 号机（`中登打印机` / `print_to:2`） | 黑白 + 单面（`bw` / `simplex`） |
| `btn3_text` / `btn3_action` / `btn3_visible` | 3 号机（`碧桂园打印机` / `print_to:3`） | 黑白 + 单面（`bw` / `simplex`） |

### 3. 颜色与单双面选项按钮（三件套 × 4，仅第二步显示）
进入第二步时自动重置为所选打印机的默认选项（选中项文案带 `✓ ` 前缀；点击后即时刷新，与第一步共用原 5 分钟有效期）：

| 按钮 | 文案变量（`*_text`） | 动作变量（`*_action`） | 显隐变量（`*_visible`） |
| --- | --- | --- | --- |
| 黑白 | `btn_color_bw_text`（`✓ 黑白` / `黑白`） | `btn_color_bw_action`（`set_color:bw`） | `btn_color_bw_visible` |
| 彩色 | `btn_color_color_text`（`✓ 彩色` / `彩色`） | `btn_color_color_action`（`set_color:color`） | `btn_color_color_visible` |
| 单面 | `btn_duplex_simplex_text`（`✓ 单面` / `单面`） | `btn_duplex_simplex_action`（`set_duplex:simplex`） | `btn_duplex_simplex_visible` |
| 双面 | `btn_duplex_duplex_text`（`✓ 双面` / `双面`） | `btn_duplex_duplex_action`（`set_duplex:duplex`） | `btn_duplex_duplex_visible` |

### 4. v3.1 确认区、手动双面继续与取消按钮
| 按钮 | 文案变量 | 动作变量 | 显隐变量 |
| --- | --- | --- | --- |
| **确认打印（v3.1 新增）** | `btn_confirm_text`（`确认打印`） | `btn_confirm_action`（`confirm_print`） | `btn_confirm_visible`（**仅第二步 `AWAITING_CONFIRM` 时 `"true"`**） |
| **返回重选（v3.1 新增）** | `btn_back_text`（`返回重选`） | `btn_back_action`（`back_to_printers`） | `btn_back_visible`（**仅第二步 `AWAITING_CONFIRM` 时 `"true"`**） |
| 继续打偶数页（v3） | `btn_continue_text`（`继续打偶数页`） | `btn_continue_action`（`manual_duplex_continue`） | `btn_continue_visible`（**仅 `AWAITING_FLIP` 时 `"true"`**） |
| 取消打印 | `btn_cancel_text`（`取消打印`） | `btn_cancel_action`（`cancel`） | `btn_cancel_visible`（第一步、第二步与 `AWAITING_FLIP` 均为 `"true"`，终态 `"false"`） |

### 5. v3.5 按钮组级显隐变量（消除终态空按钮组行高）
模板中 11 个按钮装在 4 个按钮组内，建议**同时**在按钮组组件上绑定以下 4 个组级显隐变量（与逐按钮 `*_visible` 双层并行，终态四组全 `false` 整组隐藏，彻底消除卡片底部空白行）：

| 按钮组 | 组内包含按钮 | 组级显隐变量 | 绑定条件表达式 |
| --- | --- | --- | --- |
| 颜色组 | `btn_color_bw`、`btn_color_color` | `grp_color_visible` | `grp_color_visible == "true"` |
| 单双面组 | `btn_duplex_simplex`、`btn_duplex_duplex` | `grp_duplex_visible` | `grp_duplex_visible == "true"` |
| 打印机组 | `btn1`、`btn2`、`btn3` | `grp_printers_visible` | `grp_printers_visible == "true"` |
| 操作组 | `btn_confirm`、`btn_back`、`btn_continue`、`btn_cancel` | `grp_actions_visible` | `grp_actions_visible == "true"` |

---

## 二、四阶段按钮与按钮组显隐对照表

### 1. 组级显隐矩阵（v3.5 新增）
| 卡片阶段 | `grp_printers_visible` | `grp_color_visible` | `grp_duplex_visible` | `grp_actions_visible` |
| --- | --- | --- | --- | --- |
| **第一步：选打印机**（`AWAITING_SELECTION`） | **`true`** | `false` | `false` | **`true`** |
| **第二步：确认选项**（`AWAITING_CONFIRM`，含单色机） | `false` | **`true`**（单色机组内仅隐藏彩色按钮） | **`true`** | **`true`** |
| **等待翻纸**（`AWAITING_FLIP`） | `false` | `false` | `false` | **`true`** |
| **终态**（已提交/已完成/已取消/已超时） | `false` | `false` | `false` | `false` |

### 2. 逐按钮显隐矩阵（保留双层并行）
| 卡片阶段 | 打印机按钮 (`btn1..N` / `show_buttons`) | 4 个选项按钮 (`btn_color_*` / `btn_duplex_*`) | 确认打印 (`btn_confirm`) | 返回重选 (`btn_back`) | 继续打偶数页 (`btn_continue`) | 取消打印 (`btn_cancel`) |
| --- | --- | --- | --- | --- | --- | --- |
| **第一步：选打印机**（`AWAITING_SELECTION`） | **`true`** | `false` | `false` | `false` | `false` | **`true`** |
| **第二步：确认选项**（`AWAITING_CONFIRM`） | `false` | **`true`**（单色机仅黑白） | **`true`** | **`true`** | `false` | **`true`** |
| **等待翻纸**（`AWAITING_FLIP`） | `false` | `false` | `false` | `false` | **`true`** | **`true`** |
| **终态**（已提交/已完成/已取消/已超时） | `false` | `false` | `false` | `false` | `false` | `false` |

> **v3.2–v3.5 说明**：双面按钮文案随所选打印机能力自动显示为「自动双面」或「手动双面」（选中带 `✓ ` 前缀），单色机（中登、碧桂园）不显示彩色按钮（`btn_color_color_visible="false"`，但颜色组 `grp_color_visible="true"` 以保留黑白按钮）；选项行已并入 `status_text` 第二行，草稿模板可删除独立 `options_text` 文本组件并为 4 个按钮组绑定 `grp_*_visible == "true"`。

---

## 三、在现有草稿模板中配置 v3.1 组件步骤

打开 `https://card.dingtalk.com/` → 进入现有选机卡片模板的 **「完成状态」** 分区，按从上到下顺序配置组件：

1. **标题区**（已有）：绑定 `${title}`。
2. **文档详情区**（已有）：Markdown 组件绑定 `${body}`（或 `${content}`）。
3. **状态行**（已有）：文本组件绑定 `${status_text}`。
4. **当前选项提示行**（放在状态行正下方）：
   - 文本组件绑定 `${options_text}`（第一步显示「先选择打印机，下一步确认打印选项」，第二步显示「当前选择：黑白 · 双面」或「当前选择：黑白 · 单面」）。
5. **第一步：打印机按钮区**（已有）：
   - 静态槽位模式下分别绑定 `btn1_*` / `btn2_*` / `btn3_*`（`print_to:1` / `print_to:2` / `print_to:3`），显隐绑定各自 `btnN_visible == "true"`（或外层容器绑定 `show_buttons == "true"`）。
6. **第二步：颜色与单双面选项按钮区**（与打印机按钮互斥显示）：
   - 全部设为 **「回传请求（Stream 模式）」**：
     - 颜色行：
       - 「黑白」：文案 `${btn_color_bw_text}`，显隐 `btn_color_bw_visible == "true"`，回传 `{"action": "set_color:bw", "job_id": "${job_id}"}`
       - 「彩色」：文案 `${btn_color_color_text}`，显隐 `btn_color_color_visible == "true"`，回传 `{"action": "set_color:color", "job_id": "${job_id}"}`
     - 单双面行：
       - 「单面」：文案 `${btn_duplex_simplex_text}`，显隐 `btn_duplex_simplex_visible == "true"`，回传 `{"action": "set_duplex:simplex", "job_id": "${job_id}"}`
       - 「双面」：文案 `${btn_duplex_duplex_text}`，显隐 `btn_duplex_duplex_visible == "true"`，回传 `{"action": "set_duplex:duplex", "job_id": "${job_id}"}`
7. **确认区（v3.1 新增，单个按钮组件，放在选项按钮下方、底部操作行上方）**：
   - **确认打印按钮（主样式/蓝色，单个按钮）**：
     - 文案：`${btn_confirm_text}`
     - 显隐条件：`btn_confirm_visible == "true"`
     - 点击事件：回传请求（Stream），参数 `{"action": "confirm_print", "job_id": "${job_id}"}`（或组件 ID `confirm_print`）
   - **返回重选按钮（次要/线框样式，单个按钮，放确认按钮旁或紧随其下）**：
     - 文案：`${btn_back_text}`
     - 显隐条件：`btn_back_visible == "true"`
     - 点击事件：回传请求（Stream），参数 `{"action": "back_to_printers", "job_id": "${job_id}"}`（或组件 ID `back_to_printers`）
8. **底部操作行（继续按钮 + 取消按钮，务必独立于 `show_buttons` 容器之外）**：
   - **继续打偶数页按钮（主样式/蓝色）**：文案 `${btn_continue_text}`，显隐 `btn_continue_visible == "true"`，回传 `{"action": "manual_duplex_continue", "job_id": "${job_id}"}`。
   - **取消打印按钮（次要/灰色）**：文案 `${btn_cancel_text}`，显隐 `btn_cancel_visible == "true"`，回传 `{"action": "cancel", "job_id": "${job_id}"}`。

---

## 四、发布生效
1. 在卡片平台点击 **保存 → 发布**（模板 ID 不变，**无需修改 `.env` 中的 `DINGTALK_CARD_TEMPLATE_ID`**，也无需再次重启后端）。
2. 发送一份多页测试 PDF 验证两步交互：
   - 第一步仅展示 3 个打印机按钮 + 取消打印，提示「先选择打印机，下一步确认打印选项」；
   - 点「办公室打印机」→ 进入第二步，`status_text` 变为「已选：办公室打印机」，默认选中 `✓ 黑白` + `✓ 双面`；
   - 点「返回重选」→ 回到第一步，再点「中登打印机」→ 默认重置为 `✓ 黑白` + `✓ 单面`；
   - 按需切换选项后点「确认打印」提交队列（若为中登/碧桂园且选了双面且页数 > 1，则自动进入手动双面两阶段流程）。

---

## 五、后续新增第 4 台打印机时的步骤
后端源码**完全不需要修改**：
1. 为新打印机建立 CUPS 队列并用 `lp` 验证。
2. 在 `config.yaml` 的 `printers:` 下新增条目（含 `display_name`、`system_name`、`supports_color`、`duplex`、`default_color`、`default_duplex`）。
3. 若模板采用静态按钮槽位，则在卡片平台复制一个打印机按钮绑定 `${btn4_text}` / `btn4_visible == "true"` / `print_to:4` 并重新发布（若采用循环容器绑定 `printerButtons` 则免改模板）。
4. 重启服务：`launchctl kickstart -k gui/$UID/com.example.dingtalk-print-bot`。
