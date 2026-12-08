# SIM_AutoSystem

## 项目简介

`SIM_AutoSystem` 是一个面向微流控分选与结构光照明显微成像（SIM）联动的自动化工程。同一套代码目前服务两套 SIM 显微系统：带微流控分选的 SIM-Microfluidics（第四路红光 638 nm）和 SIM-FLM（第四路红光 647 nm），分工见下文“两套系统”。

当前仓库的重点是将以下链路逐步打通：

1. 微流控系统捕获目标细胞
2. SIM 侧完成 9 帧结构光采集
3. 输出 `(9, H, W)` 形状的 `numpy.uint16` 图像栈
4. 将图像栈交给重建与特征分析模块
5. 根据分析结果把决策返回给微流控系统执行 `release/sort`

目前 `sim_control/` 已包含独立的 SIM 控制 GUI、波形生成、采集控制和硬件适配层；`systems/microfluidics/control_wangbo/` 保留了队友的历史微流控控制代码，也是目前两套系统共用的集成主界面。

## 主要内容

本仓库当前主要包含以下内容：

- 两套系统的集成 GUI 入口与独立 SIM 采集 GUI 入口
- 相机、SLM、DAQ 的适配器封装
- 结构光采集流程控制与波形计划
- 预览、占位重建与特征分析流程接口
- 与历史微流控代码对接所需的目录结构

项目默认优先支持仿真模式，便于在没有真实硬件时验证 UI、配置和控制流程；接入真实设备时，通过配置或 SDK 路径覆盖切换到真实硬件后端。

## 两套系统

| | SIM-Microfluidics | SIM-FLM |
|---|---|---|
| 系统 key（配置里的 `system`） | `microfluidics` | `flm` |
| 第四路红光（`red_laser_nm`） | 638 nm | 647 nm |
| 启动脚本 | `start_mf.cmd` | `start_flm.cmd` |
| 入口模块 | `systems.microfluidics.app` | `systems.flm.app` |
| 配置文件 | `systems/microfluidics/config/sim_control_config.json`（受 git 跟踪） | `systems/flm/config/sim_control_config.json`（本机首次启动时生成，不入库） |

- 两套系统放在同一个仓库、同一组分支（`main`/`dev`）里，按目录区分：两套共用的核心放 `sim_control/`（`reconstruction/`、`patterns/`、`z-scan/`、`tools/` 和 `config/repzpro_*.ini` 也是共用的），只属于某套系统的入口、配置和代码放 `systems/<key>/`。不为某套系统单独开长期分支。
- `system` 和 `red_laser_nm` 各管一件事：`system` 表示这份配置属于哪套系统，决定用哪个入口、哪份配置、以后加载哪套专用代码；`red_laser_nm` 仍只表示第四路红光波长。两者的对应关系固定为 638 = 微流控、647 = FLM。没有 `system` 字段的旧配置按红光推断：647 → `flm`，其余 → `microfluidics`。
- FLM 入口暂时沿用 `systems/microfluidics/control_wangbo/` 里的同一个主界面；FLM 专用代码以后放 `systems/flm/`。按系统选择硬件（`adapter_factory`）、把 SIM 界面从微流控主窗口拆出来，都是后续的工作。

## 目录结构

```text
SIM_AutoSystem/
├─ sim_control/              两套共用的 SIM 核心：GUI、控制器、波形、预览、适配器、配置读写、数据模型
│  └─ sim_acquisition_app.py 独立 SIM 采集 GUI 入口，用于单独调试 SIM 采集链路
├─ reconstruction/  patterns/  z-scan/  tools/    两套共用
├─ config/repzpro_*.ini      两套共用的 RepzPro 参数
├─ systems/
│  ├─ __init__.py            系统登记表：每套系统的 key、显示名、配置路径、启动脚本、红光波长
│  ├─ startup.py             启动前检查（不依赖 Qt）
│  ├─ launcher.py            两套共用的 Qt 启动流程
│  ├─ microfluidics/         SIM-Microfluidics
│  │  ├─ app.py              微流控入口
│  │  ├─ control_wangbo/     历史微流控控制代码与集成主界面（默认只读；FLM 暂时也用它）
│  │  └─ config/             微流控配置及 production 示例（受 git 跟踪）
│  └─ flm/                   SIM-FLM
│     ├─ app.py              FLM 入口
│     └─ config/             FLM 配置（本机生成，不入库）
├─ start_mf.cmd              微流控启动脚本
├─ start_flm.cmd             FLM 启动脚本
├─ start.cmd                 提示桩：只打印新入口名并退出
├─ tests/                    根目录：两套共用的核心测试
│  ├─ microfluidics/         微流控专用测试
│  └─ flm/                   FLM 专用测试
└─ SDK/                      本地厂商 SDK、驱动和资料（仓库只跟踪 SDK/README.md）
```

## 运行环境

推荐环境如下：

- Windows
- Python 3.12 左右的独立虚拟环境
- 根目录 `.venv` 作为当前项目统一环境

主要 Python 依赖见 [requirements.txt](requirements.txt)：

- `numpy`
- `PyQt5`
- `nidaqmx`
- `tifffile`
- `opencv-python`
- `pandas`
- `matplotlib`

建议在仓库根目录执行：

```powershell
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
```

如果需要运行现有测试，可执行：

```powershell
.\.venv\Scripts\python.exe -m pytest tests -q
```

`tests/` 根目录是两套共用的核心测试，`tests/microfluidics/`、`tests/flm/` 是系统专用测试，上面的命令会一起跑。环境里还没有 `pytest` 的话，先 `pip install pytest`。unittest 方式照旧可用：

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -q
```

## 推荐 Git 工作流

本项目当前使用两条长期分支：

- `main` / `origin/main`：稳定主线，用于保存已验证可运行版本。
- `dev` / `origin/dev`：当前大改动开发分支。

两套系统共用这一组分支：系统专用改动放 `systems/<key>/`，共用改动放 `sim_control/`，不为某套系统开长期分支。

推荐本地目录分工：

```text
E:\Intelligent_SR\SIM_AutoSystem
  开发工作区，checkout 到 dev

E:\Intelligent_SR\SIM_AutoSystem-stable
  稳定版 worktree，detached 到 origin/main
  只用于运行远程稳定版、真机对照和回退参考
```

常用命令：

```powershell
# 创建/更新开发分支
git switch dev
git push -u origin dev

# 创建稳定版 worktree
git fetch origin
git worktree add --detach E:\Intelligent_SR\SIM_AutoSystem-stable origin/main

# GitHub PR 合并 dev 到 main 后，更新稳定版 worktree
git fetch origin
cd E:\Intelligent_SR\SIM_AutoSystem-stable
git switch --detach origin/main
```

大改动合入流程：

```text
dev 本地测试通过 -> push origin/dev -> GitHub PR -> merge 到 origin/main -> stable worktree 更新到 origin/main
```

## 快速启动

### 方式一：使用批处理脚本

```powershell
# SIM-Microfluidics（红光 638）
start_mf.cmd

# SIM-FLM（红光 647）
start_flm.cmd
```

两个脚本都用根目录 `.venv\Scripts\python.exe` 启动对应系统的入口。根目录的 `start.cmd` 只保留为提示：运行后打印这两个新入口名并退出，不再启动 GUI。

### 方式二：手动启动

```powershell
.\.venv\Scripts\python.exe -m systems.microfluidics.app
.\.venv\Scripts\python.exe -m systems.flm.app
```

直接运行 `systems/microfluidics/control_wangbo/main.py` 也会转到微流控入口。各系统的配置文件位置见“两套系统”和“配置说明”。

### 启动前检查

两个入口在创建主窗口、枚举硬件之前，先检查配置文件：

- 旧位置的 `config/sim_control_config.json` 或 `control_wangbo/lastConfiguration.json` 还在时：只有旧位置有，就迁移到新位置；新旧内容相同，就把旧文件改名为 `.pre-split.bak` 备份；新旧内容不一致，就拒绝启动，并在弹窗里说明处理办法。
- 配置文件或 `lastConfiguration.json` 里 SIM 段的系统身份（`system`，没有时按红光推断）与入口不符，拒绝启动。弹窗先提示另一套系统的入口；身份是按红光推断的会注明，并列出要一起改的文件（下次启动会用到、同样被推断错的；与清单里上一份内容相同、只是开头多了 BOM 的副本也列，并提醒去掉 BOM；其它当时读不了的不列，之后的启动读到它时会报出来），写明每个文件加哪一行或改哪个值。弹窗正文可以用鼠标选中复制。
- 这些 JSON 文件读不了（格式错误、开头带 BOM）时，拒绝启动。主界面读不了开头带 BOM 的文件。
- 需要新建默认配置时，或实际生效的红光（先看 `lastConfiguration.json` 的 SIM 段，没有再看配置文件）与本系统不符（微流控应为 638，FLM 应为 647）时，先弹“是/否”确认；选“否”不写任何文件，程序退出。

拒绝启动时同样不写任何文件、不打开主窗口；按弹窗说明处理后重新启动即可。

### 独立 SIM 采集 GUI

```powershell
# SIM-Microfluidics
.\.venv\Scripts\python.exe -m sim_control.sim_acquisition_app --config systems\microfluidics\config\sim_control_config.json

# SIM-FLM
.\.venv\Scripts\python.exe -m sim_control.sim_acquisition_app --config systems\flm\config\sim_control_config.json
```

`--config` 必填，用哪套系统的配置由它决定；这个入口用于单独调试 SIM 采集链路，不经过上面的启动前检查，也不新建配置：`--config` 指向的文件不存在时报错退出（指向旧路径 `config\sim_control_config.json` 时还会列出两套系统的新位置）。FLM 的配置要先运行一次 `start_flm.cmd` 才会生成。

## 真机更新到这一版的步骤

这一版把微流控专用的代码和默认配置搬进了 `systems/microfluidics/`。两台真机一般都在本地改过两个被 git 跟踪的文件：`config/sim_control_config.json` 和 `control_wangbo/lastConfiguration.json`，直接 `git pull` 会被拒绝。在仓库根目录的 PowerShell 里按下面的顺序做。全程只用针对单个文件的命令，不要用 `git checkout .`、`git reset --hard` 这类会把本机配置一起丢掉的命令。下面用到的 `git restore`、`git switch` 需要 Git 2.23 或更新（用 `git --version` 查看）。

1. 关掉正在运行的 GUI。开着更新的话，旧程序退出时还会把配置写回旧位置。
2. 把这两份文件复制到仓库外备份（下面以桌面为例）：

   ```powershell
   $bak = "$env:USERPROFILE\Desktop\SIM_config_backup"
   New-Item -ItemType Directory -Force $bak
   Copy-Item config\sim_control_config.json, control_wangbo\lastConfiguration.json $bak
   ```

3. 暂存这两份本地改动，拉取新版本，再恢复：

   ```powershell
   git stash push -- config/sim_control_config.json control_wangbo/lastConfiguration.json
   git pull
   git stash pop
   ```

   - 正常情况下，`git stash pop` 会把两份本地改动跟着改名放到新位置：`systems/microfluidics/config/sim_control_config.json` 和 `systems/microfluidics/control_wangbo/lastConfiguration.json`。
   - `git stash push` 如果显示 `No local changes to save`，说明两份文件都没改过，后面的 `git stash pop` 不要执行，否则会弹出以前存的别的 stash。
   - `git pull` 如果还列出别的本地改动文件并中止，先停下，弄清那些改动要不要保留，不要一把丢掉。
   - `git stash pop` 如果报冲突：先用第 2 步的备份覆盖新位置的同名文件（`$bak` 与第 2 步相同，新开的 PowerShell 要重新设置）：

     ```powershell
     $bak = "$env:USERPROFILE\Desktop\SIM_config_backup"
     Copy-Item "$bak\sim_control_config.json" systems\microfluidics\config\sim_control_config.json
     Copy-Item "$bak\lastConfiguration.json" systems\microfluidics\control_wangbo\lastConfiguration.json
     ```

     再执行下面两条。第一条只清除冲突和暂存标记，不改文件内容；冲突时 stash 不会自动删除，确认两份文件都对了再执行第二条删掉它。

     ```powershell
     git restore --staged -- systems/microfluidics/config/sim_control_config.json systems/microfluidics/control_wangbo/lastConfiguration.json
     git stash drop
     ```

     如果冲突提示是 `CONFLICT (modify/delete)`（中文界面类似“冲突（修改/删除）”），`git status` 里旧位置的文件显示为 `deleted by us`（中文界面是“由我们删除”），说明 git 没认出改名，本地改动留在了旧位置（机器停在较旧的版本、配置差别大时可能出现）。这时先对每个这样显示的旧位置文件执行下面的命令。它只解除冲突标记，文件留在原处；启动时，启动前检查会把它迁到新位置，或在内容与新位置相同时改名为 `*.pre-split.bak` 留存。之后同样用备份覆盖新位置的同名文件，再执行上面两条命令。

     ```powershell
     git rm --cached -- config/sim_control_config.json
     git rm --cached -- control_wangbo/lastConfiguration.json
     ```

4. 启动：
   - 微流控那台（红光 638）用 `start_mf.cmd`。
   - FLM 那台（红光 647）用 `start_flm.cmd`。第一次启动时，FLM 的配置还在微流控路径（第 3 步的结果），启动前检查会把它复制到 `systems/flm/config/sim_control_config.json` 并弹窗说明。第 3 步遇到过 modify/delete 时，是把旧位置 `config/` 下那份直接移过去，弹窗里不会再提还原，下面这条照样执行。确认 FLM 正常启动后，可以把微流控路径那份还原成仓库版本：

     ```powershell
     git checkout -- systems/microfluidics/config/sim_control_config.json
     ```

     `systems/microfluidics/control_wangbo/lastConfiguration.json` 不要还原：FLM 目前用的是同一个主界面，它的 lastConfiguration 就存在这里。
   - FLM 那台如果是新克隆的、或仓库被重置过，仓库自带的 `systems/microfluidics/control_wangbo/lastConfiguration.json` 的 SIM 段是 638，FLM 入口第一次会拒绝启动。这是预期行为：按提示从备份把自己的 `lastConfiguration.json` 复制回 `systems/microfluidics/control_wangbo/`，或者删除这个文件。删除的代价是：它保存的是整个主界面上次的参数（阈值、ROI、保存路径与编号等，SIM 段只是其中一部分），删除后这些都回到默认值，启动后按当前配置重新生成；git 里显示为删除属正常。这种情况下 FLM 配置也可以先从备份复制到 `systems/flm/config/sim_control_config.json`，否则启动时会询问是否新建默认配置。
   - 某台机器如果以前把红光下拉切到另一种波长并保存过（微流控那台存过 647，或 FLM 那台存过 638），旧文件没有 `system` 字段，会按红光被推断成另一套系统，本机的入口会拒绝启动，弹窗里写着“按第四路红光 … nm 推断”。不要换用另一套系统的入口：那样会把这台机器的配置当成另一套系统的接管过去，而且不再询问。处理方法是在被推断错的文件里写明身份，微流控写 `"microfluidics"`，FLM 写 `"flm"`。弹窗会列出这次要改的文件（最多四份）和要加的那一行，以弹窗为准；一般是下面两个文件：
     - 配置 `systems/microfluidics/config/sim_control_config.json`（FLM 那台第一次启动前，它的配置也在这里）：紧跟开头的 `{` 加一行 `"system": "microfluidics",`（FLM 那台写 `"flm"`）。
     - `systems/microfluidics/control_wangbo/lastConfiguration.json`：紧跟 `"sim_control": {` 加同样的一行。

     文件里已经有 `"system"` 这一行的，只改它的值，不要再加一行。第 3 步遇到过 modify/delete、旧位置（`config/`、`control_wangbo/`）还留着同名文件的，旧位置的文件也同样加上（弹窗清单会列出要一起改的副本，后一份标着“与上一份内容相同”；FLM 那台旧位置的配置会直接移到 `systems/flm/config/`，这时清单里只列旧位置那份）；如果弹窗让你先把旧位置那份相同的 `lastConfiguration.json` 删除或改名，照弹窗做；按本节把旧位置那份也加上同一行，同样可行。启动时，启动前检查会把旧位置的配置迁到本系统的新位置（FLM 那台是直接移到 `systems/flm/config/`），与新位置内容相同的则改名为 `*.pre-split.bak` 留存。

     用记事本改文件时，编码要保持“UTF-8”，不要变成“带有 BOM 的 UTF-8”，否则启动前检查会拒绝。记事本直接保存会沿用文件原来的编码，所以文件本来就带 BOM 的（弹窗会说），要用“另存为”，编码选“UTF-8”。Windows 10 1809 及更早的记事本选“UTF-8”也会带 BOM，这时照常保存，再在仓库根目录的 PowerShell 里执行下面的命令去掉 BOM。列表里是最常见的两个文件，按启动前检查弹窗里报 BOM 的文件增减，例如 FLM 那台自己的 `systems\flm\config\sim_control_config.json`，或旧位置的文件。这条命令只用于 UTF-8 文件（带不带 BOM 都行，不带 BOM 的执行后不变）；不要用在其它编码（例如 ANSI）的文件上，否则中文会变成乱码。

     ```powershell
     foreach ($p in "systems\microfluidics\config\sim_control_config.json", "systems\microfluidics\control_wangbo\lastConfiguration.json") {
         $full = (Resolve-Path $p).Path
         [IO.File]::WriteAllText($full, [IO.File]::ReadAllText($full), (New-Object Text.UTF8Encoding $false))
     }
     ```

     再启动时会询问是否按原来存的红光继续：选“是”，进主界面后把红光下拉改回本机的波长。
5. 旧目录 `control_wangbo/` 里没被 git 跟踪的东西（`*ROI_recordData` 记录目录、`.vs` 等）不会自动搬走，`git pull` 之后旧目录里只剩这些。以后新的 ROI 记录写在 `systems/microfluidics/control_wangbo/` 下；旧数据需要的话手动挪走或另存。
6. 桌面快捷方式改指向新的 `start_mf.cmd`（微流控那台）或 `start_flm.cmd`（FLM 那台）。旧的 `start.cmd` 现在只打印新入口名并退出。
7. stable worktree（`E:\Intelligent_SR\SIM_AutoSystem-stable`）等 `main` 更新到这一版时，才按同样的步骤更新，只是第 2 步的备份目录换个名字（例如 `SIM_config_backup_stable`，免得覆盖开发工作区的备份，冲突时也从这个目录还原），第 3 步的 `git pull` 换成 `git fetch origin` 和 `git switch --detach origin/main`。stash 列表是同一仓库所有 worktree 共用的，开发工作区和 stable worktree 要一个做完 `git stash pop` 再做另一个。

## 配置说明

两套系统各用一份配置文件：

- SIM-Microfluidics：`systems/microfluidics/config/sim_control_config.json`，受 git 跟踪；同目录的 `sim_control_config.production.example.json` 是现场生产档示例。
- SIM-FLM：`systems/flm/config/sim_control_config.json`，本机第一次运行 `start_flm.cmd` 时生成，不入库（`.gitignore` 已忽略）。
- `config/repzpro_*.ini`：RepzPro 参数，仍放在根目录 `config/`，两套共用。

配置 schema 当前为 v24。顶层字段 `system`（`microfluidics` / `flm`）表示这份配置属于哪套系统，`red_laser_nm` 表示第四路红光波长，两者的关系见“两套系统”。仓库里跟踪的两个 JSON 文件这一版只搬了位置、内容没改，仍是旧版本号、没有 `system` 字段，加载时在内存里迁移。

配置文件还包含以下几类信息：

- `daq`
  DAQ 设备名和各条 TTL 线位映射
- `camera`
  相机索引、标签、ROI、曝光和触发模式
- `timing`
  采样率、边沿脉冲宽度、帧间隔和 SLM 保护时间
- `backend`
  是否启用仿真模式，以及相机/SLM SDK 路径覆盖
- `pattern_files`
  9 帧结构光图案文件路径

当 `backend.fusion_bt_sdk_path` 和 `backend.slm_sdk_path` 为空时，程序会按仓库内约定的 `SDK/` 本地目录结构查找默认 SDK 位置。

## SDK 安装说明

### 总体原则

本仓库默认**不提交厂商 SDK、驱动和安装包**。请在每台本地 Windows 电脑上自行安装或放置所需 SDK，并保持 `SDK/` 目录结构与本文档一致，或者在配置文件中显式指定 SDK 路径。

更详细的本地目录约定见 [SDK/README.md](SDK/README.md)。

### 1. Hamamatsu ORCA-Fusion BT 相机

本项目使用 Hamamatsu 的 `DCAM-API` / `DCAM-SDK4` 作为相机控制基础。

官方入口：

- [Hamamatsu driver/software hub](https://www.hamamatsu.com/us/en/product/cameras/software/driver-software.html)
- [Hamamatsu DCAM-SDK4](https://www.hamamatsu.com/us/en/product/cameras/software/driver-software/dcam-sdk4.html)

代码默认查找的本地目录是：

`SDK/Hamamatsu_DCAMSDK4_v25056964/dcamsdk4/samples/python/`

该目录下至少需要有：

- `dcam.py`
- `dcamapi4.py`

如果你的 SDK 放在别的位置，可以在本系统的配置文件（微流控 `systems/microfluidics/config/sim_control_config.json`，FLM `systems/flm/config/sim_control_config.json`）中设置：

- `backend.fusion_bt_sdk_path`

### 2. Kopin / Forth Dimension Displays QXGA-R11-STR SLM

本项目使用 `R11CommLib` 与 `QXGA-R11-STR` SLM 通信。

官方入口：

- [Kopin / FDD 入口页](https://www.kopin.com/forth-dimension-displays-redirect/)
- [Kopin 联系页](https://www.kopin.com/about/contact/)

`R11CommLib` 通常需要向厂商获取，不一定提供公开自助下载。若本地没有对应包，建议通过厂商联系页申请当前可用的 Windows 版本。

代码默认查找的本地 DLL 目录是：

`SDK/R11 CD Bundle Mar 2020/2020-03/Software/R11CommLib/R11CommLib-1.8.189.118/examples/msvc/lib/`

当前代码支持查找：

- `R11CommLib-1.8-x64.dll`
- `R11CommLib-1.8-x86.dll`

如果 DLL 放在别的位置，可以在本系统的配置文件（微流控 `systems/microfluidics/config/sim_control_config.json`，FLM `systems/flm/config/sim_control_config.json`）中设置：

- `backend.slm_sdk_path`

### 3. NI USB-6423 与 NI-DAQmx

DAQ 侧使用 `NI USB-6423` 输出同步 TTL 信号，用于驱动：

- `slm_enable_line`
- `slm_trigger_line`
- `slm_finish_line`
- `camera_trigger_line`
- 各激光触发线

官方入口：

- [NI device drivers 下载页](https://www.ni.com/en/support/downloads/drivers/download.ni-device-drivers.html)
- [NI Python resources](https://www.ni.com/en/support/documentation/supplemental/16/python-resources-for-ni-hardware-and-software.html)

本地需要完成两部分：

1. 安装 `NI-DAQmx` 驱动
2. 在 Python 环境中安装 `nidaqmx` 包

## 当前集成目标

项目当前的近期目标是完成 SIM-Microfluidics 上的以下联调链路：

`control_wangbo` 微流控捕获 -> `sim_control` 执行 9 帧 SIM 采集 -> 输出 `(9, H, W)` 的 `numpy.uint16` stack -> 重建/特征分析 -> 决策回传微流控执行 `release/sort`

在这个过程中，建议优先保持：

- 配置驱动而非硬编码路径
- 采集实时链路避免同步磁盘 I/O
- 硬件适配逻辑集中在 `sim_control/adapters.py`

## 说明

- `systems/microfluidics/control_wangbo/` 为历史代码目录，默认不建议直接修改
- `SDK/` 下的厂商文件应保留在本地，不纳入仓库版本管理
- 仓库中的默认配置更偏向开发与仿真验证，接入真实硬件时请按实际设备更新配置
