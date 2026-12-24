# SIM_AutoSystem AI 主指令文件

`AGENTS.md` 是本项目的唯一主指令文件。`CLAUDE.md`、Cursor/Cline/Codex 等其他 AI 工具入口文件只能引用本文件；任何 AI 工具需要更新项目说明、工作边界、硬件约束或跨对话规则时，只修改 `AGENTS.md`，不要在其他入口文件中复制维护同类内容。

## 项目概述

`SIM_AutoSystem` 是面向微流控细胞分选与结构光照明显微成像（SIM）联动的自动化工程。近期集成目标是打通以下链路：

```text
微流控捕获 -> SIM 9 帧结构光采集 -> (9, H, W) numpy.uint16 图像栈 -> 重建/特征分析 -> 决策回传 release/sort
```

当前重点是保持 SIM GUI、采集控制、波形生成、硬件适配和占位重建/特征 pipeline 在无真实硬件时可通过仿真模式运行，并逐步接入 Hamamatsu 相机、Kopin/FDD SLM 与 NI USB-6423 的真实硬件链路。

本仓库同时服务两套 SIM 显微系统：第四路红光 638 nm 的 SIM-Microfluidics（带微流控分选，系统 key `microfluidics`，上面的链路属于它）和 647 nm 的 SIM-FLM（系统 key `flm`）。两台都跑这套代码，在同一仓库、同一组分支里按目录管理：两套共用的核心在 `sim_control/`，系统专用的入口、配置和代码在 `systems/<key>/`。

## 环境与启动

- 当前仓库根目录以本地实际工作区为准；本机当前工作区为 `E:\Intelligent_SR\SIM_AutoSystem`。
- 每套系统只有一个配置文件，都是本机文件（不入库，`.gitignore` 忽略），两者互不影响：微流控 `systems/microfluidics/config/sim_control_config.json`，FLM `systems/flm/config/sim_control_config.json`。仓库只留微流控的默认模板 `systems/microfluidics/config/sim_control_config.default.json`（首次启动确认后用它新建；FLM 没有模板，用代码默认值）和只作字段参考的 production 示例（不要整份复制成本机配置）。配置 schema v25 起含 `save`（保存文件夹、后缀、起始号、下一个号）和 `system_settings`（系统专用参数：微流控那 57 项界面参数，FLM 为空）两段；不再有 `lastConfiguration.json`。两套共用的 `patterns/repzpro_presets/repzpro_*.ini` 是图案生成模板，不是系统运行配置。
- 从旧布局更新的机器（旧设置在拆分前的 `config/sim_control_config.json` + `control_wangbo/lastConfiguration.json`，或拆分后受跟踪的那两份）要先用迁移命令导入旧设置，步骤见 README；启动检查不再自动搬文件。
- SIM 侧统一使用根目录 `.venv` 作为 Python 环境。
- 不依赖 `control_wangbo` 目录里的旧 `.venv`；该旧环境不属于当前主流程。
- 主要 Python 依赖集中在根目录 `.venv`：`numpy`, `PyQt5`, `nidaqmx`, `tifffile`, `opencv-python`, `pandas`, `matplotlib`，以及后续真实厂商 SDK Python 绑定。
- Windows 启动脚本：微流控 `start_mf.cmd`（= `.venv\Scripts\python.exe -m systems.microfluidics.app`），FLM `start_flm.cmd`（= `-m systems.flm.app`）。
- 手动启动集成 GUI：`.\.venv\Scripts\python.exe -m systems.microfluidics.app` 或 `-m systems.flm.app`；直接运行 `systems/microfluidics/control_wangbo/main.py` 也会转到微流控入口。FLM 入口直接用两套共用的 SIM 主界面 `SimMainWindow`，不导入任何微流控代码、界面上没有微流控部件。
- 手动启动独立 SIM 采集 GUI：`.\.venv\Scripts\python.exe -m sim_control.sim_acquisition_app --config systems\microfluidics\config\sim_control_config.json`（FLM 用 `systems\flm\config\sim_control_config.json`）。`--config` 必填，按严格读取检查（版本必须是 25 等，同启动检查），指向的文件不存在时报错退出、不新建配置（指向旧路径 `config\sim_control_config.json` 时还会列出新位置）；它的 Load Config 按钮同样严格读取。

## 常用命令

```powershell
# 启动集成 GUI（微流控 / FLM）
.\.venv\Scripts\python.exe -m systems.microfluidics.app
.\.venv\Scripts\python.exe -m systems.flm.app

# Windows 启动脚本（微流控 / FLM）
.\start_mf.cmd
.\start_flm.cmd

# 启动独立 SIM 采集 GUI（--config 必填；FLM 用 systems\flm\config\sim_control_config.json）
.\.venv\Scripts\python.exe -m sim_control.sim_acquisition_app --config systems\microfluidics\config\sim_control_config.json

# 导入旧设置（从旧布局更新后运行一次；默认只预览，核对后加 --write 写入；完整步骤见 README）
.\.venv\Scripts\python.exe -m systems.migrate_settings --system microfluidics --config <旧配置备份> --last <旧 lastConfiguration 备份>

# 基准测试命令：tests 根目录（共用核心）+ tests\microfluidics、tests\flm（系统专用）全部运行；pytest 已装进 .venv
.\.venv\Scripts\python.exe -m pytest tests -q

# unittest 方式照旧可用
.\.venv\Scripts\python.exe -m unittest discover -s tests -q

# 从 .ui 重新生成 Python UI 代码
.\.venv\Scripts\pyuic5.exe sim_control\sim_live_view.ui -o sim_control\ui_sim_live_view.py
# 集成主界面的两份表单（用绝对路径生成，与现有生成文件头注释的写法一致）
.\.venv\Scripts\pyuic5.exe "$PWD\sim_control\sim_main_panel.ui" -o sim_control\ui_sim_main_panel.py
.\.venv\Scripts\pyuic5.exe "$PWD\systems\microfluidics\control_wangbo\CellSorting_ui.ui" -o systems\microfluidics\control_wangbo\CellSorting_ui.py
```

## Git 工作流

- `main` / `origin/main` 是稳定主线；只有通过测试、review 和必要真机验收的代码才合入。
- `dev` / `origin/dev` 是当前大改动开发分支；本地默认开发工作区为 `E:\Intelligent_SR\SIM_AutoSystem`。
- 两套系统共用 `main` / `dev` 这一组分支：系统专用改动放 `systems/<key>/`，共用改动放 `sim_control/`；不为某套系统开长期分支。
- `E:\Intelligent_SR\SIM_AutoSystem-stable` 是稳定版 worktree，使用 detached `origin/main`，只用于运行远程稳定版、真机对照和回退参考，不在其中开发或提交。
- 大改动合入流程：`dev` 本地测试通过 -> push `origin/dev` -> GitHub PR -> merge 到 `origin/main` -> stable worktree 更新到最新 `origin/main`。
- 清理分支时保留 `main` 和 `dev`；旧 `codex/*`、`backup/*` 分支仅在确认无依赖后删除。

## 沟通与回复语言

- 每次执行任务前，必须先阅读本节规则。
- 回答用户与展示思考过程时统一使用中文，除非用户在当前请求中明确要求其他语言。
- 代码、命令、文件路径、标识符、API/函数名、英文专有名词和必要的英文术语保持原样，不强行翻译；中文叙述里可正常内嵌这些英文片段。
- 该规则只约束面向用户的自然语言表达，不改变代码、注释、配置或提交信息既有的语言约定。

## 任务执行方式（并行子代理）

- 每次执行任务前，必须先阅读本节规则。
- 对于复杂任务，必须先把任务分解为多个相互独立的子任务，再用多个 subagent 同时并行处理，而不是由主 agent 串行包办。
- 任务分解原则：子任务之间尽量无共享状态、无顺序依赖，可独立完成；有前后依赖的部分按阶段拆分，阶段内并行、阶段间串行。
- 启动并行 subagent 时，在同一条消息中一次性发起多个 subagent 调用，使其真正并发执行。
- 简单或单步任务无需强行拆分；并行化只用于能从分解中获益的复杂任务。
- 如果当前工具环境不支持或无法启动并行 subagent，主 agent 必须在继续前向用户说明原因并请求确认，不得静默用主 agent 串行处理替代。
- 本节与“修改后审查机制”互补：并行子代理用于*执行*复杂任务，独立 subagent review 用于*审查*已完成的修改。
- 例外：codex review 主审查线**不适用本节并行**，须按“Codex 双循环审查工作流”节用主对话 `/codex:rescue` 单线续接（同一 codex 会话）；并行只用于 Claude subagent（执行或旁路核对）。

## 修改后审查机制

- 每次对项目进行了修改后，都必须使用独立 subagent 对本次改动进行 review 审查；审查对象应覆盖实际修改的代码、配置、文档、测试和工作流文件。
- subagent review 必须明确回答三类问题：
  1. 哪些项目标准或用户要求已满足，证据是什么；
  2. 哪些项目标准或用户要求未满足，原因是什么；
  3. 哪些地方需要用户人工确认、真机确认或额外业务判断。
- 如果当前工具环境不支持或无法启动独立 subagent，主 agent 必须在继续前向用户说明原因并请求确认；不得用主 agent 自审静默替代 subagent review。
- 主 agent 在最终回复前应结合 subagent review 结果处理可立即修复的问题；无法自动处理的事项必须在最终回复中列为人工确认项。
- **与 codex 双循环的去重**：若本次改动已完成 codex 双循环**第二循环（实现验证）并通过**，该 codex 实现审查已覆盖“审查已完成修改”的职责，**非高风险**改动**可不再单独做独立 subagent review**；但**高风险改动**（硬件相机/SLM/DAQ 控制、波形/时序逻辑、安全或破坏性操作，判据同「Codex 双循环审查工作流」适用范围）即使 codex 第二循环通过，**仍须做一次独立 subagent review** 作双保险。
- **兜底（硬约束）**：未走 codex 双循环、仅走第一循环（方案审查）而未走第二循环、双循环被豁免（简单改动 / 文档记忆类）或 codex 降级不可用的改动，**仍必须做独立 subagent review**。任何实质改动**至少经过一种实现审查**（codex 第二循环 或 subagent review），**绝不允许两者都跳过**。

## Codex 双循环审查工作流（Claude Code 代码修改的分级审查流程）

- 每次执行任务前，必须先阅读本节规则。本节与“任务执行方式（并行子代理）”“修改后审查机制”互补：codex 双循环是**外部交叉审查**（事前审方案、事后验实现）；codex 双循环与独立 subagent review 的**去重见「修改后审查机制」**——codex 第二循环（实现验证）通过后，非高风险改动可免 subagent review，高风险仍双审。
- **触发主体（关键）**：本工作流的“被审查方”固定为 **Claude Code**——只有当 Claude Code 对本工作区做实质性代码/配置修改、或产出修改方案时才**可能**触发（是否真正走双循环，再按下文「适用范围」的复杂度/风险分级判定），由 codex 作为**外部只读交叉审查者**审 Claude 的方案与实现。**当用户直接用 Codex、或其他 AI 工具直接编写/修改代码时，本工作流不触发**：Codex 不得把本节当作“改代码就要自审”套到自己头上做方案自审；此时是否再审、由谁审，由用户当时决定，本规则不强制。理由：codex 自审自己的方案会丧失“外部交叉”的独立性，与本节初衷相悖。
- 审查由 OpenAI 官方 Codex 插件（marketplace `openai-codex` / plugin `codex`）承担，依赖 PATH 中的 `codex` CLI（`npm install -g @openai/codex`；本机已装 `codex-cli 0.142.0`，复用 `~/.codex` 现有 ChatGPT 登录）。
- 一次经用户同意的例外（2026-12-08，“SIM 主界面抽取与两套配置分离”任务）：PATH 里的 codex 读不了用户配置，这个任务改用 Codex 桌面版自带的 codex（12-08 时为 0.167，12-11 桌面版升级后为 0.177；位置是 `%LOCALAPPDATA%\OpenAI\Codex\bin\<哈希目录>\codex.exe`，目录随桌面版升级变化，用前先找当前那个）直接调用 `codex exec`（gpt-6.2-sol、推理强度 max、`sandbox_mode="read-only"`），后续轮次按会话 id `codex exec resume <id>` 续接同一会话（不用 `--last`，免得接到同时开着的别的会话）；额度用完，或网络故障重试一次仍失败，就换 Claude 子代理审查并在任务摘要里写明原因。其余规则（只读、三类输出、轮数上限、同一会话串行）照本节。
- 三类审查结论判定准则统一为：**blocking**＝正确性缺陷、安全/硬件风险、与 `AGENTS.md`/`decision_log.md` 既有约束冲突等必须修复项；**non-blocking**＝可选优化与风格建议；**待确认**＝需人工或真机判断的事项。
- **codex 会话连续性（每任务一会话，须串行处理）**：同一个任务的所有 codex 审查（第一循环各轮 + 第二循环各轮）必须在**同一个 codex 会话**内完成——该任务**首次** `/codex:rescue` 调用加 `--fresh` 新开该任务专属会话，**之后每一轮**加 `--resume` 续接，使 codex 始终记得本任务的方案演进与既往意见、不致每轮失忆；**不同任务**各自用 `--fresh` 开独立会话。**关键限制**：本插件 `--resume` 实际映射为 `task --resume-last`，只能续接“**最近一次** codex 调用”，**不能按任务 id 寻址**；因此必须**串行处理任务**——一个任务的双循环全部走完再开下一个，**不要在同一 Claude 会话里交错推进多个任务的 codex 审查**，否则 `--resume` 会接错到别的任务的会话。“不同任务不串台”仅在串行不交错时成立。无状态的 `/codex:review`/`adversarial-review` 不支持续接，仅作可选的结构化 diff 复审，不承担任务主审查线程。
- **承载方式（保证“同一对话”落地）**：同一任务的 codex review（不论第几轮、第一/第二循环）必须由**主 agent 直接在主对话中用 `/codex:rescue` 串行承载**（首轮 `--fresh`、后续每轮 `--resume`），使所有轮次落在**同一个 codex 会话**里。**不得**用 `Workflow`、`parallel` 并行或后台 spawn 跑需要多轮续接的 codex review——那会另开独立 codex 会话、让 `--resume-last` 接不回本任务主线（2026-06-24 reconstruction 验证曾误用 `Workflow` 后台跑 codex，仅因当轮 0 blocking、单轮结束才未暴露断链）。确需并行多视角辅助时只能用 **Claude subagent** 旁路核对，codex review 主线始终是主对话里单独续接的同一条会话。（本条约束的是 `/codex:rescue` 续接的**主审查线程**；第二循环中无状态的 `/codex:review --base` **可选 diff 复审**本就独立会话、不计入主审查线程，不受此约束。）

### 适用范围

- **按改动复杂度/风险分级触发（2026-06-25 调整，取代原“每次实质修改都强制”）**：只有**复杂任务**才走完整 codex 双循环——即需拆解为多个子任务、跨多文件/模块、含非平凡逻辑或行为变化的改动（与“任务执行方式（并行子代理）”对“复杂任务”的界定一致）；**简单或单步、低风险改动**（单处小修、局部参数微调、显式无行为风险的重构等）默认**豁免双循环**，只走“修改后 subagent review”。
- **高风险不因“简单”而豁免**：凡涉及硬件控制（相机/SLM/DAQ）、波形/时序逻辑、安全或破坏性操作的改动，即使改动量小也按复杂任务对待、仍走双循环，第二循环可直接升级 `/codex:adversarial-review`；复杂度拿不准时从严走双循环。
- 原“必须走双循环”的覆盖面（`sim_control/` 等项目源代码、`systems/<key>/config/*.json`、`tests/`、波形/时序逻辑、重新生成的 `ui_*`）现作为**判定对象范围**：落在此范围且达到上述复杂/高风险门槛者走双循环，未达门槛者仅走 subagent review。
- 不触发本工作流：Codex 或其他 AI 工具**直接**（非 Claude Code 主导）编写/修改上述文件时——此时不强制 codex 自审，是否再审由用户当时决定。判定基准为“本次改动是否由 Claude Code 主导”：由 Claude Code（含其调度的 Claude subagent）实施改动即触发；用户脱离 Claude Code、直接驱动 Codex 或其他 AI 工具改码即不触发。
- 可豁免（向用户说明后）：纯记忆文件回写（`PROJECT_MEMORY.md`、`decision_log.md`、`memory/`）、注释/文档微调。豁免只跳过双循环，不豁免“修改后 subagent review”。

### 第一循环（方案审查）

1. Claude 先产出**结构化实施方案**，至少含：目标、涉及文件清单、行为变化、测试计划、已知风险/回滚点。
2. 调 `/codex:rescue` 委托 codex 审查方案——**本任务首次调用加 `--fresh` 新开该任务专属 codex 会话，本任务后续每一轮加 `--resume` 续接同一会话**；在转发文本里显式声明 **review-only：只读、按下方三类输出、禁止修改/创建/删除任何文件**（`/codex:rescue` 无 `--write` 等开关，只读靠转发文本约束 + codex 自身 sandbox；可跑 `git diff`、测试等只读命令，其附带写入须落 repo 外或 `.gitignore` 范围、不得改动任何被 git 跟踪文件）。完整方案文本内联在请求中（或写入 repo 外/可丢弃的临时方案文件供其读取）。
3. 要求 codex 按 blocking / non-blocking / 待确认 三类输出。
4. Claude 据反馈改方案后再次提交；**本轮 codex 无 blocking 即视为方案通过**。最终通过的方案文本留存在任务摘要或临时方案文件，供第二循环对照。

### 第二循环（实现验证）

1. Claude 按最终方案改代码。
2. 在第一循环的**同一 codex 会话**中用 `/codex:rescue --resume` 续接，让 codex 对照它已批准的最终方案核对实现——**先为本任务建独立分支或 commit 一个基线**，在转发文本里**同样声明 review-only（只读、禁改文件）**，请 codex 基于本次任务的 `git diff <基线 ref>...` 审查实现是否正确落地，以隔离工作区无关的未提交内容。若另需 native reviewer 的结构化 diff 复审，可用无状态的 `/codex:review --base <基线 ref>`（或 `--scope branch`；独立会话、不计入本任务主审查线程，且不支持 staged/unstaged-only），涉及安全、硬件控制、破坏性操作时升级 `/codex:adversarial-review`。
3. codex 同样按三类输出；有 blocking 则 Claude 改后再审，无 blocking 即通过。
4. 若 diff 审查暴露**方案本身的根本性错误**（架构、需求理解偏差），回到第一循环重审方案，而非在错误方案内反复改。

### 判定、终止与降级

- 通过判定以 codex 的 blocking 项是否清零为准（非由 Claude 主观决定）。codex 反馈疑似误判（与既有约束或硬件事实冲突）时，Claude 可**附理由申辩复审一次**；仍分歧则把分歧点交用户裁决。
- 两个循环各设默认上限 **5 轮**；到上限仍有 blocking 分歧则停止并交用户裁决，不得无限拉锯。
- 用户**显式授权**跳过/简化审查，或 codex 不可用（未装/未登录/报错）且经用户确认继续时，允许降级；降级范围与原因必须记入当次任务摘要。codex 不可用且未获确认时不得静默跳过。
- 通过以本次**实际执行**的审查 blocking 清零为准；当 codex 第二循环与 subagent review **同时执行**（高风险双审，或双循环豁免/降级时仅 subagent review）时，任一存在 blocking 都不算完成、两者结论冲突以更严格者为准并交用户裁决。
- stop-time review gate 默认不启用（全局 hook 会拖慢所有会话）。

### 汇报

- 任务结束时报告：方案审查轮数、实现验证轮数、遗留 non-blocking 意见、需人工/真机确认项、是否发生降级。

## 目录边界

- `sim_control/`：SIM 侧主开发区、两套系统共用的核心，包含 GUI、采集控制、波形生成、预览、适配器、配置读写、数据模型和占位 pipeline；其中 `sim_control/main_window/` 是两套共用的 SIM 主界面 `SimMainWindow`（SIM 面板表单是 `sim_control/sim_main_panel.ui`）。`reconstruction/`、`patterns/`、`z-scan/`、`tools/` 与 `patterns/repzpro_presets/repzpro_*.ini` 也是两套共用。
- `systems/`：按系统划分的入口与专用代码。顶层四个文件两套共用：`systems/__init__.py` 是系统登记表（每套系统的 key、显示名、配置路径、默认模板路径、启动脚本、红光波长），`systems/startup.py` 是启动前检查（纯函数、不依赖 Qt），`systems/launcher.py` 是 Qt 启动流程，`systems/migrate_settings.py` 是导入旧设置的迁移命令（不导入 PyQt5、启动流程或 `control_wangbo`）；只属于某套系统的放 `systems/<key>/`。
- `systems/microfluidics/`：SIM-Microfluidics 专用。`app.py` 是微流控入口；`settings_schema.py` 是微流控 57 项参数的参数表和检查（不依赖 Qt、`control_wangbo` 和硬件库，启动检查和迁移命令在建窗口之前就用它；上下限与 `CellSorting_ui.ui` 有测试比对）；`config/` 放本机配置 `sim_control_config.json`（不入库）、默认模板 `sim_control_config.default.json` 和 production 示例；`control_wangbo/` 是队友历史微流控控制代码与微流控集成主界面（`main.py` 的 `MainWindow` 继承 `SimMainWindow`，再加上微流控那一列），默认只读，除非用户明确要求，否则不要修改。
- `systems/flm/`：SIM-FLM 专用。`app.py` 是 FLM 入口，主窗口是共用的 `SimMainWindow`；`config/` 放本机生成、不入库的 FLM 配置；FLM 专用代码以后放这里。
- `sim_control/sim_acquisition_app.py`：独立 SIM 采集 GUI 启动入口，用于单独调试 SIM 采集链路；`--config` 必填。
- `start_mf.cmd` / `start_flm.cmd`：两套系统的 Windows 启动脚本。
- `SDK/`：本地厂商 SDK、驱动和资料目录；厂商 SDK 文件不入版本管理，仓库只保留 `SDK/README.md` 的目录约定。
- `tests/`：回归测试、适配器测试和 UI 行为测试。根目录放两套共用的核心测试；依赖系统专用代码的测试放 `tests/microfluidics/`（其 `__init__.py` 统一设置 `sys.path`）或 `tests/flm/`。

## 架构分层

```text
models.py                  数据类定义（AppConfig, DaqLineConfig, CameraConfig, TimingConfig, SaveSettings 等）
config_store.py            JSON 配置读写、schema 版本迁移和旧配置兼容；本系统正式配置用严格读取 load_app_config_strict；save_app_config 原子写
config_lock.py             同一份配置只允许一个程序写：按配置路径的 Windows 命名互斥量（Global\，不建文件）
config_writer.py           每个配置文件一个后台写盘线程（只写最新一份，结果经信号回界面线程）
save_numbering.py          存图编号按保存文件夹里的实际文件恢复（扫描最大号）
adapters.py                相机、SLM、USB-6423 硬件适配器与真实 SDK 扩展点
sim_adapters.py            无硬件仿真适配器
protocols.py               CameraAdapter / SlmAdapter / DaqAdapter 协议边界
acquisition_core.py        脱离 Qt 的采集核心逻辑
waveform.py                NI USB-6423 DAQ 波形生成与打包
controller.py              采集控制器（QThread worker 模式）
preview.py                 live 预览（线程安全最新帧快照 + QTimer 主线程轮询）
pipeline.py                占位重建/特征/决策 pipeline
cpp_runtime.py             导入 PyQt5 之前先加载系统的 msvcp140.dll，GUI 进程里才能用 PyTorch
gui.py                     SimControlWindow（独立 SIM 采集 GUI）+ 主界面复用的 DAQ 线位下拉 helper
summary.py                 SIM 设置摘要文本生成
sim_camera_presets.py      相机 ROI 预设与对齐工具
ui_sim_live_view.py        pyuic5 从 sim_live_view.ui 生成，供 live_view.py 的 SimLiveViewWindow 使用；勿手动修改
main_window/               SimMainWindow：两套共用的 SIM 主界面（window.py 组装各功能混入类、定义系统钩子；helpers.py 放常量和辅助类）
ui_sim_main_panel.py       pyuic5 从 sim_main_panel.ui 生成（Ui_panel_sim，顶层就叫 panel_sim）；勿手动修改
legacy_settings.py         不依赖 Qt 的旧格式识别和候选设置解析（Load 和迁移命令共用），以及旧设置合并函数
```

## 关键约束

- 配置驱动：设备路径、TTL 线位、SDK 定位和后端选择不要硬编码，优先走本系统的配置文件（`systems/<key>/config/sim_control_config.json`）。
- 实时采集路径禁止同步磁盘 I/O；采集链路应保持低延迟、可中止。
- 仿真优先：无真实硬件时仍应能验证 GUI、配置和控制流程。
- `systems/microfluidics/control_wangbo/` 默认只读；两套共用的新 SIM 侧开发放在 `sim_control/` 或新的共用顶层模块，只属于某套系统的放 `systems/<key>/`。
- 两套系统按目录区分，不开长期分支：SIM-Microfluidics（`microfluidics`）与 SIM-FLM（`flm`）在同一仓库、同一组分支（`main`/`dev`）里开发；共用改动放 `sim_control/`，系统专用的入口、配置和代码放 `systems/<key>/`。
- 依赖只能由系统专用代码指向共用核心：`sim_control/` 不得 import `systems` 或 `control_wangbo`；`tests/` 根目录的测试不得 import 系统专用代码（`control_wangbo`、`systems.microfluidics`、`systems.flm`），这类测试放 `tests/microfluidics/` 或 `tests/flm/`。两条都有边界测试钉住。
- `control_wangbo` 只用这一个顶层名 import（入口和 `tests/microfluidics/__init__.py` 会把 `systems/microfluidics` 加进 `sys.path`），不要写 `systems.microfluidics.control_wangbo.*`；入口模块只用 `systems.<key>.app` 这个名字。否则同一模块会被加载两份。
- 集成主界面的所有图形入口必须经 `systems/<key>/app.py` 与启动前检查（`systems/startup.py`）：`.cmd` 用 `-m systems.<key>.app` 启动，直接运行 `main.py` 也委托给微流控入口；新增入口照此办理。检查必须在 import/创建主窗口、枚举硬件之前完成，只看本系统自己的配置文件（另一套系统的文件存在、损坏或红光不同都不影响）：不存在就弹确认（选“是”用模板或代码默认值新建）；存在就严格读取（不补默认值之前查：无 BOM、`config_version` 为 25 或微流控 AOTF 的 26、`system` 非空且与入口相符、顶层键和各段结构与字段类型齐全、整数字段在 32 位有符号范围内（界面控件只收 32 位；存图的“下一个号”不交给控件，不受这条限制）、`save` 段合法；微流控的 `system_settings` 还要过参数表，其中交给控件的整数同样限 32 位），版本小于 25 拒绝并提示先运行迁移命令，大于 26 提示先更新代码。拒绝启动或用户在确认框选“否”时不写任何文件。窗口用启动流程读好的那份配置，不再自己读。独立 SIM 采集 GUI（`sim_control.sim_acquisition_app`）属于 `sim_control/`，不经启动前检查，靠必填的 `--config` 显式指定配置并同样严格读取；指向的文件不存在时报错退出，不新建配置。
- GUI 进程里用 PyTorch 有两条前提。① 图形入口第一次导入 PyQt5 之前，要先调用 `sim_control/cpp_runtime.py` 的 `preload_system_msvcp140()`（现在由 `systems/launcher.py` 和 `sim_control/sim_acquisition_app.py` 调用，新增入口照此办理），否则 PyQt5 自带的旧运行库会让 PyTorch 报 WinError 1114。② PyTorch 和重建引擎只经 `sim_reconstruction._load_backend()` 导入，它在临时线程里导入；有边界测试钉住。不要在 QThread 的槽函数里直接导入 PyTorch：它会记住导入时那个线程的 Python 状态，而这份状态在槽函数返回后就被销毁，之后再用会让整个界面卡死或崩溃。
- 系统身份与红光分工：配置顶层字段 `system`（`microfluidics`/`flm`，schema v24 新增）决定用哪套入口、配置和以后的系统专用代码；`red_laser_nm` 仍只决定第四路红光波长。对应关系固定为 638 = 微流控、647 = FLM。正式配置（v25 / v26）必须写明 `system`；只有迁移命令和 Load 读旧版配置时，没有 `system` 才按红光推断（647 → `flm`，其余 → `microfluidics`）。配置身份或红光与入口不符时拒绝启动或加载；新建配置前仍需“是/否”确认。
- 同一份配置只允许一个程序写：主界面（启动流程在启动检查之前拿）、独立 SIM 采集 GUI、迁移命令 `--write`、Save 导出写目标文件时，都持有按配置文件规范化路径（`realpath`）命名的 Windows 互斥量（`sim_control/config_lock.py`，`Global\` 命名空间、不建文件，进程退出自动释放）；拿不到就拒绝。配置路径只在拿锁时解析一次链接，记下真实路径（`ConfigLock.path`）；之后启动检查的读取和新建、交给窗口和写盘线程的路径、迁移命令和 Save 导出的核对与写入都只用这个固定路径（独立 SIM 采集 GUI 启动时同样只解析一次），底层写入不再解析链接，所以经链接打开的配置写回真实文件、链接本身不被替换；固定路径在运行期间变成符号链接时写入报错（每次替换前都复查），不跟随也不替换；读固定路径（启动检查、新建后读回、独立 GUI 的 Load Config、迁移命令拿锁后的核对和读回、Save 导出锁内读身份）也不跟随末级链接，是链接就拒绝。迁移命令拿锁后还要确认目标仍是预览时那个文件、两份备份都不是它。主界面对本系统配置的写入一律经后台写盘线程（`sim_control/config_writer.py`）：界面线程只交内存快照，不做同步磁盘 I/O；关窗时只提交一次最终快照并封口，写成、写盘线程退出之后才释放互斥量；最终快照写失败时弹非模态窗，只有“重试”和“不保存，直接关闭”（硬件已经收尾，不提供取消关闭）。Save 导出不能覆盖另一套系统的本机配置：按路径（入口工厂把另一套系统的本机配置路径交给窗口，`sim_control` 不 import `systems`）和按文件里已有的 `system` 两道检查。
- 关窗一开始（`_sim_stage_position_closing` 置位）所有会开始新任务的入口都拒绝：采集、预览、找样品、设备连接和刷新、DAQ 测试和刷新、Z-Scan、LED、Load/Save，以及微流控向单片机派发操作指令的入口和高速相机录像、截图、背景提取、保存实验信息、导出 ROI 数据等入口；停止、关闭类分支照常。关窗前已拍到的 ROI 图像在写盘线程池关掉（`_close_system_final`）之前照常写，之后再到的只记日志丢弃。新增入口照此办理。
- 微流控自动捕获与自动分选的授权相互独立：Run Single / Run Continue 发 Capture 后等待 Trapped ROI 结果，随后保持细胞、等待人工处理。Trapped 确认须有唯一面积合格的二值细胞轮廓接触指定 ROI 下边界。只有操作员明确点击 Sort ROI 模块的 Auto Sort 才对当前保持细胞启动自动分选，依序执行 Release ROI 检查、定时 Release（`0xFB`）完整提交并排空主机发送队列后立即开启 Sort ROI 检测（不等 Release 名义脉宽结束），命中后立即发送定时 Sort（`0xF7`，`spb_triggerSort_time`，单位 ms），Sort 名义脉宽结束后进入 Collected ROI。Release 尚在名义窗口时收到 F7 可能由固件替换而非叠加阀状态，禁止将主机串口排空视为固件或阀 ACK；两条已发送指令的名义定时窗口都结束前保持界面互斥，失败状态不得被较早定时器覆盖。Sort ROI miss 停止检测并等已发脉冲名义窗口结束，不发 Sort、不自行捕获下一枚细胞；人工 Release 保持独立。按当前自动会话和处理阶段过滤旧识别结果、重复结果和定时回调，停止或关窗后不得开启后续自动脉冲。
- DAQ 线位以配置为准：controller 建好时就用配置里的线位；建 controller 时赋值失败、Load 收尾或补同步没能让 controller 与配置一致时进入“DAQ 未同步”，会按 controller 线位出光或输出 TTL 的入口（找样品、宽场、正式采集）都拒绝；DAQ Refresh 是重试入口，之后某次 Load 收尾时两边已经一致也会退出；补同步没做完时 DAQ 线位和设备改动一律还原，补同步成功后只有当前 controller 与当前配置一致才退出，否则按当前配置再同步；配置快照的 DAQ 段一律取配置，不从下拉框回读。 DAQ 页打开及 Refresh 只读枚举实际支持的 port0 输出，回填保留候选项；验证和应用成功后才提交用户改动，发现设备不自动换卡。
- 存图编号不倒退、不覆盖：SIM9 原图先写临时文件再独占改名，撞名改存 `_2`、`_3`…（单帧和 Z-stack 撞名照旧拒绝）；“下一个号”在启动、Load、换文件夹时按文件夹里实际文件的最大号和本次运行已预留的号往后调；当前文件夹还在核对或读不了时，不开始任何会存图的采集（读不了时每次被拒绝都重扫，核对中的扫描超过 30 秒也重扫；重扫沿用被重扫那次的编号代次，之后手动改过起始号的只更新核对状态、不改号）。
- NI USB-6423 规范接线固定为：`slm_enable=0, slm_trigger=1, slm_finish=2, camera_trigger=8, laser_405=9, laser_488=10, laser_561=11, laser_red=12`。第四路红光 DAQ 角色键为中性 `laser_red_line`（物理 line 12，与波长数字解耦）。
- 第四路红光固定为微流控 638 nm、FLM 647 nm；DAQ 只编辑红光线位，不切换波长。两者均用 `AppConfig.red_laser_nm` 表达本机波长。`SUPPORTED_LASERS=(405,488,561,638)` 仅为默认四档常量（显式字面量，勿由 `LASER_ROLE_MAP.keys()` 派生）；按机器红光取四档用 `models.supported_lasers_for(red_laser_nm)`。638 与 647 在 `LASER_ROLE_MAP` 都映射到 `laser_red_line`（同一条物理红光线、line 12）。旧 `640` 错误命名仍归一到 638；旧 `647` 配置经 schema v13 迁移**保留为 647**（不再压成 638）。重建按机器红光分别用 `otf_638_path`/`otf_647_path` 与对应 `.mat`，NA/pixel/theta 跨机共用。schema v24 起，“是哪套系统”由顶层 `system` 字段表达，`red_laser_nm` 只决定红光波长；旧配置缺 `system` 时按红光推断（见上方系统身份与红光分工）。
- SIM live 预览采用 `latest-frame-wins`：采集线程持续更新最新帧快照，GUI 端轮询显示最新帧，允许丢弃中间帧以避免旧帧积压。
- SIM Live 观察窗口（`sim_control/live_view.py` 的 `SimLiveViewWindow`）的界面代码 `ui_sim_live_view.py` 由 `pyuic5` 从 `sim_live_view.ui` 生成；修改 UI 时编辑 `.ui` 后重新生成，不直接手改生成文件。
- 集成主界面的控件一律先在 `.ui` 里静态定义、再用 `pyuic5` 重生成（生成文件不手改），分两份表单：SIM 部分是 `sim_control/sim_main_panel.ui` → `sim_control/ui_sim_main_panel.py`（`Ui_panel_sim`，顶层 QWidget 就叫 `panel_sim`），两套系统共用；微流控专用部分是 `systems/microfluidics/control_wangbo/CellSorting_ui.ui` → `CellSorting_ui.py`，里面只留一个空的 `panel_sim` 容器和两列布局，运行时由 `SimMainWindow._setup_sim_panel()` 把 SIM 面板装进这个容器，并把面板 Ui 对象的属性挂到 `self.ui` 上（遇到同名直接报错，Designer 自动起名的 `layoutWidget*` 跳过）。两份表单不得有同名控件（`panel_sim` 和 `layoutWidget*` 除外）。SIM 的运行时接线在 `sim_control/main_window/`（`SimMainWindow`），微流控的在 `control_wangbo/main.py`（`MainWindow(SimMainWindow)`，经 `_build_content`、`_content_widget`（关窗最终保存阶段整体禁用的内容容器）、`_connect_system_controls`、`_init_system_state`、`_close_system_*`（含关窗第一次进入时的 `_close_system_requested`、`_close_system_quiesce`）、`_system_heartbeat_*`，以及系统参数钩子 `_system_param_keys`、`_validate_system_settings`、`_apply_system_settings`、`_collect_system_settings`（系统参数随本系统配置的 `system_settings` 段读写）等接入初始化、关闭、心跳和设置读写；基类的钩子默认什么都不做）。窗口样式表：微流控用 `CellSorting_ui.ui` 根对象上那份，`SimMainWindow` 单独用时套 `sim_control/main_window/window_style.qss`（根选择器写成占位符 `#__ROOT__`），两份除根名字外必须相同，有测试钉住。运行时接线只做**静态表达不了的部分**——信号连接、配置双向同步（含 `blockSignals` 防回环）、带 `itemData` 的下拉项填充、`view()` popup 宽度等无法静态表达的属性、以及 `.ui`/pyuic5 不支持的布局参数（如 `setColumnStretch`：pyuic5 5.15.11 会把 `.ui` 的 `<string>` 形式误生成非法 `setColumnStretch(_translate(...))`，须从 `.ui` 删该 property 改运行时补）。**不再运行期编程创建主 GUI 界面控件**（取代以往多处“纯运行期、不改 `.ui`”做法，2026-06-25 决策）。统一流程：改 `.ui` → `pyuic5` 绝对路径重生成 + before/after 副本 diff 核对零漂移 → 接线（SIM 在 `sim_control/main_window/`，微流控在 `main.py`）→ 更新测试。
- 集成主界面 DAQ 模块的诊断测试（`sim_control/daq_testing.py` 的 `DaqTestRunner`）不拥有 SLM 生命周期，只用主界面注入的 controller `slm_adapter`；集成主界面与 SIM controller 必须共享同一个 `slm_adapter`，避免 R11 WinUSB 设备被重复打开。
- 正式 SIM 采集要求 SLM 已连接并选择匹配 Running Order；未连接时应阻止采集，不回退到空 `pattern_files`。
- 后续 SIM9 采集以 NI USB-6423 波形输出为唯一 DAQ 控制路径；不要恢复 `daq_backend`、`pxie7857r`、`rio_lines`、`nifpga`、`NIRioDaqAdapter`、NI-RIO bitfile preflight 或 PXIe-7857R LabVIEW rebuild 入口。

## 硬件接入

- LED 电源（仅微流控）：KORAD KA 单路电源（含已确认的 KA3005PS）通过独立 USB 虚拟串口控制，`AppConfig.led_power` 保存连接参数和工作预设，默认唯一 USB `0416:5011`、9600/8N1、2.70 V、0.300 A、OVP/OCP 开启；配置修改下次启动生效。主 GUI 使用上下两个静态按钮：上方 `LED连接`/`断开LED`，下方输出开关；启动不连接，下方默认 OFF 且禁用，tooltip 明确尚未回读实际输出。点击连接及每次开灯前先 `OUT0`/`STATUS?` 确认 OFF，再校验并写入电压、电流和保护开关，回读设定值及保护一致后，只有用户点击输出开关才允许 `OUT1`。手动断开先确认 OFF 再释放串口，允许再次连接。`STATUS?` 按原始字节 bit 6/7/5 确认输出/OVP/OCP，`0x3F` 问号歧义按失败处理。工作预设错误不能阻断底层连接、关灯或退出关闭通路；断开/退出不重设预设，窗口关闭立即取消准备，已在途开启完成后立即关闭。连接成功即承担退出补关责任，只有手动断开确认 OFF 且释放串口成功才解除；从未连接或已成功断开的窗口退出不隐式连接。启动和退出不弹 LED 提示，退出失败与迟到错误保留日志；点击连接、开关或断开失败才弹错，并显示未知、禁用输出开关、允许重新连接。开启失败尽力关闭。不保存或恢复 ON、不自动重开、不与 MCU/DAQ 共用控制通路，不使用未经 PS 协议确认的保护阈值命令。
- 相机：Hamamatsu ORCA-Fusion BT，通过 `DCAM-API` / `DCAM-SDK4` 控制。`FusionBtCameraAdapter` 已包含仿真模式和真实 SDK 绑定扩展点；真实 DLL/模块名、路径和函数签名通过 `sim_control/adapters.py` 集成。
- SLM：Kopin / Forth Dimension Displays `QXGA-R11-STR`，通过 `R11CommLib` over WinUSB 厂商栈控制。`KopinSlmAdapter` 已包含仿真模式、Running Order 枚举/选择和真实 SDK 扩展点。
- DAQ：当前 SIM9 采集只使用 NI USB-6423 输出同步 TTL，驱动 `slm_enable_line`、`slm_trigger_line`、`slm_finish_line`、`camera_trigger_line` 和各激光触发线。
- `SDK/` 本地材料包含 Hamamatsu `DCAM-SDK4` 与 FDD `R11` bundle，包括 `R11CommLib`、WinUSB 驱动、MetroCon、sequence catalogue 和协议文档；仓库只跟踪 `SDK/README.md` 的目录约定。
- SLM 正式采集路径使用预烧录 Running Order：主界面连接或 Refresh 时，在后台实时读取板载 repertoire 名称与 RO 列表，按识别出的半径、当前波长与相机曝光自动选择 `2d`、非 `_ang0` RO；红光 638↔647 互为等价（`RED_EQUIVALENT_WAVELENGTHS`），`find_best_running_order` 优先精确匹配当前机器红光波长命名的 RO，缺失时自动 fallback 到另一红光命名的 RO（双向，warning 动态生成）；RO 模式以 `PatternPreparationResult(handles=[-1], metadata["mode"]="running_order")` 表示。
- Pattern 尺寸统一按 mask 上六个孔中心所在圆的**半径（mm）**命名：支持 `1.1/1.2/1.3/1.4/1.5/1.6/1.7/1.75/1.8/2.0/2.2/2.4/2.6/2.7`；资源 `2d_<半径>.repz11`、图片 `R<半径>L...`，2.0 mm 的资源保留 `.0`。RO 解析的历史字段 `pitch` 保留名称中的半径文本，匹配按数值判等。运行半径由板载图案自动识别，SLM 区采用原有两行布局。包名能解析时须与项目 RO 的唯一半径一致，通用包名允许采用 RO 的唯一半径；混合、冲突、旧直径 `3.5`、无法识别或读失败时清空识别与 RO 缓存并阻止依赖 SLM 的操作。任务启动前复核板载名称和 RO 列表，更换图案后须刷新，刷新与采集/找样品互斥。schema v22 移除配置中的手选半径，任务快照保留实际识别半径，旧配置加载不能覆盖板载识别。SIM、Z-Scan、找样品均严格匹配该半径。全部十四档半径（含1.75）重建使用任务级实时估计和照明 NA 按板载半径、Save Path 的 OBJ 和怀柔一楼光路计算（100× 为半径×0.75，60× 为半径×0.45），任务快照关闭saved-params，启动预热也采用实时估计，原配置与标定文件保留。RepzPro输入为直径2r，两套图案均为 94°、50% duty。按 SLM 后第一片透镜焦距区分：微流控 F180 放在 `patterns/patterns_mf_f180`，FLM F200 放在 `patterns/patterns_flm_f200`。焦距迁移先用200 mm设置逐像素复现旧1.75的36图，再重新生成全部504张源图。各载体保留32个sequence字节及自身RO时序，主包80 RO、1.75 ZIP及其解包目录38 RO、old包及目录28 RO。NA公式中另一片照明侧透镜的200 mm维持原定义。
- 当前 `.repz11` RO 的 1ms/10ms/50ms 循环能力由 repertoire 内 `[HWA h]` 与 FINISH-controlled loop 定义提供；不要启用占用 SPI_1/SPI_2 的 RO Selection 替代模式，否则会破坏 TRIGGER/FINISH 语义。
- 微流控显式启用 v26 AOTF 时固定 405/488/561/638 nm，DIO9–12 → MPDS CH1–4，AO0 → BLK 只允许 0–5 V。真机不得推断通道、极性、关光电压或用仿真曲线；配置与验收见 [docs/aotf.md](docs/aotf.md)。在可见的 SIM Camera Live 窗口用 Live Laser 手动开启，无需相机或 SLM。连接 SLM、正常选图和同波长换图不改输出；换图失败、断连或关窗仍关光。正式任务先确认 Live 关断，再预置 Record 并按原波形门控。
- v25 直连模式下，主 GUI 的 SLM 可以独立连接。相机未连接时，操作者在 SLM 下拉选择匹配板载半径和当前波长的 `ACT_IMMEDIATE` 图案后连续出光，切图前先关光，选回「无图案」关光。相机已连接时，找样品仍须确认预览首帧。两条路径共享 controller 和 DAQ 端口互锁，断开或退出须等关光后再释放设备。关光失败须保留端口占用和重试入口。重连、刷新和模式切换不得自动出光。
- SLM 下拉中的 `Test Pattern` 通过 R11 原生测试模式显示全白，独立于板载图案和半径。它沿用当前波长激光和相机首帧互锁。点灯前须确认全白设置已回读。停止时先将 DAQ 拉低，再回读确认测试模式已关闭，两步完成后才释放互锁。

## 编码风格

- Python 3.12+，新 Python 文件使用 `from __future__ import annotations`。
- 类型注解使用 `X | None`，不要新增 `Optional[X]` 风格。
- GUI 使用 PyQt5，遵守现有 QThread / pyqtSignal / QTimer 边界。
- 硬件适配逻辑集中在 `sim_control/adapters.py`，不要散落到 GUI 代码中。
- 测试中 `unittest` 与 `pytest` 风格并存；新增测试优先贴近周边文件风格。

## 跨对话记忆机制

- 每次新对话开始时，必须先读取 `AGENTS.md`、`PROJECT_MEMORY.md` 和 `docs/project_memory/decision_log.md`，再开始分析、设计或实施。
- `AGENTS.md` 记录长期项目规则、架构边界、硬件约束和 AI 工具主指令；不要把它维护成最近更新流水账。
- `PROJECT_MEMORY.md` 记录当前状态、最近更新、风险和待办；如果它与代码、配置或更具体文档冲突，以更新且更具体的事实为准，并在本次会话结束前回写。
- `docs/project_memory/decision_log.md` 仅记录关键设计决策、长期约束或方向性选择。每条记录至少包含日期、决策、原因和影响。
- 完成三件套读取后，如果用户请求涉及具体模块、配置或故障，再补充读取直接相关的代码、配置、测试和必要设计文档；不要无必要全仓库扫描。
- 只要本次会话修改了项目，无论是代码、配置、文档还是工作流调整，结束前必须同步更新 `PROJECT_MEMORY.md`。至少更新“最近更新”；如影响项目状态、架构边界、接口、依赖、硬件接入方式、关键待办或风险判断，也同步更新对应章节。
- 只有关键设计决策、长期约束或方向性选择发生变化时，才更新 `docs/project_memory/decision_log.md`。
- 记忆文件只记录提炼后的事实、约束、决策、待办和下一步，不保存整段聊天记录。
- 不要在记忆文件中记录密钥、许可证、口令、个人隐私或无必要的机器本地敏感信息。
- 该记忆机制不改变 `systems/microfluidics/control_wangbo/` 默认只读边界。
