# SIM_AutoSystem

## 项目简介

`SIM_AutoSystem` 是一个面向微流控分选与结构光照明显微成像（SIM）联动的自动化工程。同一套代码目前服务两套 SIM 显微系统：带微流控分选的 SIM-Microfluidics（第四路红光 638 nm）和 SIM-FLM（第四路红光 647 nm），分工见下文“两套系统”。

当前仓库的重点是将以下链路逐步打通：

1. 微流控系统捕获目标细胞
2. SIM 侧完成 9 帧结构光采集
3. 输出 `(9, H, W)` 形状的 `numpy.uint16` 图像栈
4. 将图像栈交给重建与特征分析模块
5. 根据分析结果把决策返回给微流控系统执行 `release/sort`

目前 `sim_control/` 已包含独立的 SIM 控制 GUI、波形生成、采集控制和硬件适配层；`sim_control/main_window/` 是两套系统共用的 SIM 主界面 `SimMainWindow`；`systems/microfluidics/control_wangbo/` 保留了队友的历史微流控控制代码，它的主界面在 `SimMainWindow` 之上再加微流控那一列。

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
| 本机配置文件（都不入库） | `systems/microfluidics/config/sim_control_config.json` | `systems/flm/config/sim_control_config.json` |
| 新建配置时用 | 模板 `sim_control_config.default.json`（受 git 跟踪） | 代码默认值（没有模板） |
| 主界面 | 共用的 `SimMainWindow` 加微流控一列（`control_wangbo/main.py`） | 共用的 `SimMainWindow`，不含任何微流控代码和部件 |

- 两套系统放在同一个仓库、同一组分支（`main`/`dev`）里，按目录区分：两套共用的核心放 `sim_control/`（`reconstruction/`、`patterns/`、`z-scan/`、`tools/` 和 `patterns/repzpro_presets/repzpro_*.ini` 也是共用的），只属于某套系统的入口、配置和代码放 `systems/<key>/`。不为某套系统单独开长期分支。
- `system` 和 `red_laser_nm` 各管一件事：`system` 表示这份配置属于哪套系统，决定用哪个入口、哪份配置、以后加载哪套专用代码；`red_laser_nm` 仍只表示第四路红光波长。两者的对应关系固定为 638 = 微流控、647 = FLM。正式配置（v25 / v26）必须写明 `system`；只有迁移命令读旧版备份时，没有 `system` 字段才按红光推断（647 → `flm`，其余 → `microfluidics`）。
- 两套系统的主界面都以 `sim_control/main_window/` 的 `SimMainWindow` 为基础：微流控入口在它之上加微流控那一列，FLM 入口直接用它；FLM 专用代码以后放 `systems/flm/`。按系统选择硬件（`adapter_factory`）是后续的工作。
- 每套系统只读写自己的那一份本机配置，两份互不影响；同一份配置同一时间只允许一个程序打开（见“配置说明”）。

## 目录结构

```text
SIM_AutoSystem/
├─ sim_control/              两套共用的 SIM 核心：GUI、控制器、波形、预览、适配器、配置读写、数据模型
│  ├─ main_window/           两套共用的 SIM 主界面 SimMainWindow
│  └─ sim_acquisition_app.py 独立 SIM 采集 GUI 入口，用于单独调试 SIM 采集链路
├─ reconstruction/  patterns/  z-scan/  tools/    两套共用
├─ patterns/repzpro_presets/   两套共用的 RepzPro 参数
├─ systems/
│  ├─ __init__.py            系统登记表：每套系统的 key、显示名、配置路径、启动脚本、红光波长
│  ├─ startup.py             启动前检查（不依赖 Qt）
│  ├─ launcher.py            两套共用的 Qt 启动流程
│  ├─ migrate_settings.py    迁移命令：把旧布局的设置导入本系统的本机配置（python -m systems.migrate_settings）
│  ├─ microfluidics/         SIM-Microfluidics
│  │  ├─ app.py              微流控入口
│  │  ├─ settings_schema.py  微流控 57 项界面参数的参数表和检查
│  │  ├─ control_wangbo/     历史微流控控制代码与微流控主界面（默认只读）
│  │  └─ config/             本机配置 sim_control_config.json（不入库）、默认模板 sim_control_config.default.json、
│  │                         production 示例（只作字段参考）；模板和示例受 git 跟踪
│  └─ flm/                   SIM-FLM
│     ├─ app.py              FLM 入口
│     └─ config/             本机配置 sim_control_config.json（首次启动确认后生成，不入库）
├─ start_mf.cmd              微流控启动脚本
├─ start_flm.cmd             FLM 启动脚本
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

在线重建和离线 Wiener 重建还要用 PyTorch 和 SciPy（不在 `requirements.txt` 里，要另外安装）。PyTorch 需要系统装有较新的 Microsoft Visual C++ v14 运行库（x64，不低于 14.42，14.44 实测可用；[微软下载链接](https://aka.ms/vc14/vc_redist.x64.exe)）。运行库太旧时界面照常启动，但重建会报 `WinError 1114`。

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

两个脚本都用根目录 `.venv\Scripts\python.exe` 启动对应系统的入口。

### 方式二：手动启动

```powershell
.\.venv\Scripts\python.exe -m systems.microfluidics.app
.\.venv\Scripts\python.exe -m systems.flm.app
```

直接运行 `systems/microfluidics/control_wangbo/main.py` 也会转到微流控入口。各系统的配置文件位置见“两套系统”和“配置说明”。

### 启动前检查

两个入口在创建主窗口、枚举硬件之前，先检查本系统自己的那一份配置文件（微流控 `systems/microfluidics/config/sim_control_config.json`，FLM `systems/flm/config/sim_control_config.json`）。另一套系统的文件存在、损坏或红光不同，都不影响本系统启动：

- 配置文件不存在：先弹“是/否”确认，选“是”才新建（微流控用模板 `sim_control_config.default.json`，FLM 用代码默认值）。这台机器如果原来有设置，应该选“否”，先用迁移命令导入（见下面的更新步骤）。
- 配置文件存在：严格读取。开头带 BOM、不是合法 JSON、`system` 缺失或与入口不符、必填字段缺失或类型不对、`save` 段不合法（微流控还要过 57 项界面参数 `system_settings` 的检查），都拒绝启动，弹窗里逐条写原因和处理办法。已有 v25/v26 微流控配置中新增 Sort 参数缺失时使用参数表默认值，显式非法值仍报错。
- `config_version` 为 25，微流控启用 AOTF 时可为 26；小于 25（旧版配置，或误复制的 production 示例）拒绝，并提示先运行迁移命令；超过本入口支持的版本提示先更新代码。
- 第四路红光按入口固定。微流控显示 `Laser 638`，FLM 显示 `Laser 647`。DAQ 页只保留该通道的线位映射，不再切换红光波长。配置与本系统波长不一致时拒绝启动或加载，迁移命令也不会写入不匹配的结果。LED 控制仅在微流控入口启用。
- 这份配置已被另一个程序打开时（另一个主界面、独立 SIM 采集 GUI、迁移命令 `--write`），拒绝启动。

拒绝启动或在确认框选“否”时，不写任何文件、不打开主窗口。启动检查不再搬动或改名旧位置的文件，也不再读 `lastConfiguration.json`。弹窗正文可以用鼠标选中复制。

### DAQ 通道设置

打开 **SIM Configuration → DAQ** 时，程序查询 NI 设备实际提供的 port0 数字输出通道，用于八个角色的下拉选项。插拔设备后可点 **Refresh**。发现设备只更新候选项，不会自动换设备或重写线位；改值时拒绝重复通道，控制器接受后才保存。启用 AOTF 的微流控配置仍锁定设备及线位。

### 已连接 SLM，但 Pattern 不可选

SLM 的 USB 连接成功不等于 DAQ 已确认输出全低。若提示设备不可用（NI 状态码 `-201003`），先在 **DAQ → Refresh** 核对 NI 设备名和每个通道的实际接线；默认的 `Dev1` 不一定是本机设备名。排除重复线位并确认配置已应用后，回到 **SLM → Refresh**。只有当前设备完成低电平复位后才读取板载图案，刷新本身不会开启激光。若仍失败，将鼠标悬停在 SLM 标题或 Refresh 按钮上查看具体错误。

### 导入和导出配置

两套集成主界面均通过**SIM Configuration** 标签栏右侧的 **配置 → 导入配置 / 导出配置** 切换或另存同系统的配置。正常关窗仍自动保存当前本机配置，不需要先导出。

### 从 SIM9 TIFF 查看采集时间

新保存的 SIM9 TIFF 会在文件内记录正式 DAQ 波形提交前的系统时间（UTC，含时区），不是文件写入时间。用 Fiji 打开普通 SIM9 TIFF，在 **Image → Show Info…** 查看采集时间和帧间隔。TIFF 的标准 `DateTime` 标签按 UTC 秒保存；`ImageDescription` 内 `sim9_timing` 保留完整精度和来源。

有效的 DCAM 时间戳及其相邻差值使用相机时钟，不直接换算成绝对曝光时刻。相机时间戳不可用时，文件明确标注主机何时读到缓冲区进度；这些时间差不能当成曝光间隔。计划 TTL 周期也单独标注，不能当作实测。SIM9 Z-stack 的 Show Info 会列出各层采集时间，每页的 TIFF 元数据仍保留该层逐帧信息和原有层提交时间。此前保存的 TIFF 不会改写。

在同一窗口的 **Raw DCAM camera properties** 区，新 TIFF 还会显示本次正式相机配置完成后、进入待触发状态前读取的四项原始值（单位秒）：`TIMING_READOUTTIME`、`TIMING_CYCLICTRIGGERPERIOD`、`TIMING_MINTRIGGERBLANKING`、`TIMING_MINTRIGGERINTERVAL`。未读到的值显示 `unavailable`，有效的 0 不会隐藏；这里不填入预览时序、推荐间隔或 50 ms 回退值。TIFF 的 `sim9_timing.dcam_timing_raw` 另带完整精度的数值与当次相机、ROI、位深、触发和曝光设置；Z-stack 按层记录。

### 微流控：FINER 兼容 TIFF

微流控集成主界面的 **SIM Configuration → Save Path** 有三个选项：

1. **FINER Em (nm)** 指本次拍摄的发射通道中心波长，按激发波长分别记忆。561 nm 默认填 609 nm，可以改；更换滤光片或样品通道时请核对。其他激发波长不预填。
2. **FINER nm/px** 填当前物镜、相机采样与中继光路下，样品面每像素对应的纳米数。按物镜记忆；换相机、改变 binning 或中继倍率时须重新确认。不能直接沿用重建配置中的 65 nm/px；例如 6.5 µm 像元、60×、1× 中继、无 binning 时的标称值是 108.333 nm/px，并非本机实测标定。
3. **FINER 兼容 TIFF** 默认勾选（记忆上一次选择）。实机已验证的光学组合为 Ex 561 nm、Em 609 nm、60× NA1.2。确认采样尺寸且采集模式符合条件时，单组 SIM9 与完整规则 Z 栈优先保存单个兼容文件；其他参数齐全的光学组合保留普通原图并另存候选兼容 TIFF，仍需核实 FINER 重建结果；如光学参数未填写、模式不符合或兼容保存失败，仍保存普通 TIFF，不影响采集、原始像素及编号。取消勾选始终保留普通 TIFF。

在 FINER 1.3.9a 中打开兼容文件，不要把它当作重建结果。Wiener 所需的 OTF 和可选背景去除 OTF 仍由 FINER 安装和实际光路决定，不随采集文件生成；验证不能泛化到未经实测的所有物镜、波长和重建参数。发射带宽未知，不写入其他设备的参数。

文件里的成像模式标签（TIFF 65000）要和照明 NA 相配，差得太远 FINER 就会估错条纹，重建出的细节不可信。程序按板载图案半径自动写标签，100× 物镜按同样的半径分档：

| 图案半径 | 60× 照明 NA | 标签 | 依据 |
|---|---|---|---|
| 1.1–1.3 mm | 0.49–0.58 | `2D-SIM-1` | 推算，没在 FINER 里试过；1.1 mm 把握更小 |
| 1.4–1.75 mm | 0.63–0.79 | `2D-SIM-3` | 1.4、1.75 mm 试过，正确；其余推算 |
| 1.8–2.2 mm | 0.81–0.99 | `TIRF-SIM-2` | 2.2 mm 试过，正确；其余推算 |
| 2.4–2.7 mm | 1.08–1.21 | `TIRF-SIM-2` | 没有足够接近的标签，预计仍会估错 |

采集元数据的 `sim9_optics` 里记有照明 NA（`illumination_na`）和 `finer_mode_tested`；后者只在 561 nm、60× NA 1.2 且半径为 1.4、1.75 或 2.2 mm 时是 `true`。其他情况重建后先核对条纹再用：FINER 界面的质量等级为 C 时，多半是条纹估错了。照明 NA 算不出来时写 `2D-SIM-3`，`illumination_na` 为空。

以前保存的文件标签不变。以前拍的 NA 0.99 数据要另写一份 `TIRF-SIM-2` 标签的副本才能在 FINER 里正确重建：用 `sim_control/finer_tiff.py` 的 `write_finer_compatible_stage`，加参数 `imaging_mode="TIRF-SIM-2"`。普通层扫原图是先层后相位，要先排成先相位后层，写完核对像素。

连续 N 组保留一个按时间顺序保存的 9N 页 TIFF，并另按组导出 9 页兼容副本（`FINER_IMPORT`），不会冒充 Z 栈。完整规则 Z 栈的兼容文件采用相位优先、层号变化更快的页序，并保留对应原始帧序与采集元数据。此选项不改变 SIM-FLM，也不会处理以前拍摄的文件。

兼容 BigTIFF 的完整采集时间戳、相机属性、原始帧序和页码映射保存在 ImageJ Info 标签内；Fiji 的普通 **Image → Show Info** 可能只显示 Bio-Formats 的摘要。要直接读取完整信息，在 Fiji 中选择 **File → New → Script**，在脚本编辑器选择 **File → Open…** 并打开项目的 `tools/fiji/Show_SIM9_Acquisition_Info.groovy`，点击 **Run**，然后选择 TIFF。

### SIM9 只收到部分帧

选择 SLM 找样品图案后，可直接点击 **SIM9帧采集**。程序先等待 DAQ 确认关光，再交接给正式采集；关光失败不会启动任务。

若 DCAM 报超时或只收到部分帧，查看提示里的相机触发端子、计划脉宽、周期、间隔及 NI 样点数。它们来自本次采集波形，不是示波器或实际生成样点的回读。在正式的 C15440 Global Reset LEVEL 模式下，高电平结束后才开始读出。程序从当前 ROI、位深和外触发设置的 DCAM 回读取保守低电平下限：读出时长、最小触发间隔、最小消隐和周期约束中的最大值，再加 500 µs 余量。不从读出恢复时长减去曝光。最终配置若要求更长间隔，程序在相机进入待触发前重建这次波形；缺少读数时至少保留 50 ms，已获得的更长安全下限仍然生效。若仍复现，请对照现场接线，在相机触发输入处核对是否收到完整的 9 个脉冲，再区分 DAQ 输出与相机接受触发的问题。不要仅凭捕获帧数修改线位或超时。

### Recon：手动选择 SIM 原图做 Wiener 重建

在 **SIM Configuration → Recon** 选择多页 SIM 原图（`.tif` / `.tiff`），点击 **Wiener 重建**。不需要启动相机、SLM 或激光，也不需要启用采集后的自动重建。

- 核对原图的激发波长、**照明 NA**（不是物镜 NA）、物方像元尺寸（nm/px）和匹配的单页二维 OTF，选择输出文件夹，然后点击 **开始重建**。不要把 100× 的 65 nm/px 标定套在 60× 图像上。多页 FINER 标定文件不会自动选页；请先取得与本图波长、物镜及采样相匹配的单页 OTF。
- 单组九帧生成一张重建图；多组或 Z 栈的每一组九帧生成一张，结果在同一个 TIFF 中。程序按元数据识别本项目的相位优先 FINER 原图；外部多页栈若缺少可靠页序，需要明确选择实际页序，不能仅凭总页数猜测。
- 默认写到原图目录的 `<原文件名>_Wiener.tif`，同名自动另取编号，不覆盖原图或旧结果。进度和取消位于 Recon 页；取消在可安全停止时生效，失败不发布不完整 TIFF。该入口调用项目现有加速后端，不是 MicroscopeX FINER。

### 独立 SIM 采集 GUI

```powershell
# SIM-Microfluidics
.\.venv\Scripts\python.exe -m sim_control.sim_acquisition_app --config systems\microfluidics\config\sim_control_config.json

# SIM-FLM
.\.venv\Scripts\python.exe -m sim_control.sim_acquisition_app --config systems\flm\config\sim_control_config.json
```

`--config` 必填，用哪套系统的配置由它决定；这个入口用于单独调试 SIM 采集链路，不经过上面的启动前检查，也不新建配置：

- `--config` 指向的文件不存在时报错退出（指向旧路径 `config\sim_control_config.json` 时还会列出两套系统的新位置）；FLM 的配置要先运行一次 `start_flm.cmd` 才会生成。
- 同样按严格读取检查，版本必须是 25；窗口里的 Load Config 按钮也是严格读取。
- 这份配置已被主界面或另一个独立 GUI 打开时，报错退出。

## 更新到“设置存在本机配置文件”的新版

新版把每套系统的设置放在一个本机配置文件里，不再有 `lastConfiguration.json`：

- 微流控：`systems/microfluidics/config/sim_control_config.json`
- FLM：`systems/flm/config/sim_control_config.json`

这两份文件不入库，`git pull` 不会改它们；仓库里只留模板 `sim_control_config.default.json`。
旧设置要靠迁移命令导入；没导入之前启动会被拒绝，拒绝时不写任何文件。
以下命令都在 PowerShell 里、在仓库根目录执行。

### 两台真机（拆分前的布局）

1. 关掉 SIM 主界面。开着更新的话，旧程序退出时会把配置写回旧位置。
2. 把两份旧文件复制到仓库外，并核对复制是否一致：

   ```powershell
   $bk = Join-Path ([Environment]::GetFolderPath("Desktop")) "SIM_config_backup"
   New-Item -ItemType Directory -Force $bk | Out-Null
   Copy-Item config\sim_control_config.json, control_wangbo\lastConfiguration.json $bk
   foreach ($f in "config\sim_control_config.json", "control_wangbo\lastConfiguration.json") {
     $same = (Get-FileHash $f).Hash -eq (Get-FileHash (Join-Path $bk (Split-Path $f -Leaf))).Hash
     "$f  备份一致: $same"
   }
   ```

   两行都应是 `True`。

3. 暂存本地改动，再更新：

   ```powershell
   git stash push -m "SIM 设置更新前" -- config/sim_control_config.json control_wangbo/lastConfiguration.json
   git pull
   ```

   - 两份文件没改过时，stash 会显示 `No local changes to save`，正常，继续 `git pull`。
   - **不要执行 `git stash pop`。** 迁移读的是第 2 步的备份，stash 里那份留作第二份备份。误执行了：`git pull` 之后这两份文件已被上游删除，`pop` 会冲突，还会把旧配置的改动合并进模板，改坏
     `systems/microfluidics/config/sim_control_config.default.json`。按下面恢复，stash 保持原样：

     ```powershell
     git restore --staged --worktree -- systems/microfluidics/config/sim_control_config.default.json
     git rm --cached -- control_wangbo/lastConfiguration.json
     Remove-Item control_wangbo\lastConfiguration.json
     git status -s
     ```

     最后一行应当什么都不显示。
   - 直接 `git pull` 而没有先 stash：文件改过时 `git pull` 会拒绝并保持原样，先 stash 再重试；没改过时不会拦。
   - 更新前没关 GUI：旧程序退出时会在旧位置写出新的 `config\sim_control_config.json` 和
     `control_wangbo\lastConfiguration.json`。把它们复制到仓库外，用复制出来的文件替换第 2 步的备份再迁移。
     stash 之后、`git pull` 之前写回的会让 `git pull` 被拒，处理方式一样。

4. 运行迁移命令，先预览，核对差异；微流控用 `--system microfluidics`，FLM 用 `--system flm`：

   ```powershell
   .\.venv\Scripts\python.exe -m systems.migrate_settings --system microfluidics --config "$bk\sim_control_config.json" --last "$bk\lastConfiguration.json"
   ```

   核对无误后，在同一命令后加 `--write`，**出现“确认写入？(y/N)”时手动输入 `y` 再回车**
   （看清上面列出的差异再确认；不要用 `"y" | ...` 之类的管道自动答 `y`，那样就跳过了核对）。写入成功会提示“已用严格读取读回核对”。
   - 两份设置不一致时，默认采用 `lastConfiguration` 副本里的值（旧版实际运行用的值）；要改用旧配置文件里的值，加 `--prefer config`。
   - `lastConfiguration` 里没有 `sim_control` 段时，会问“这份 lastConfiguration 确实来自这台机器吗？”；确认是，就输入 `y`，或加 `--last-from-this-machine`。
   - 备份属于另一套系统、带 BOM、JSON 损坏、版本比程序新：命令拒绝并说明原因，不写任何文件。
   - 备份里没写 `system`、按红光被认成另一套系统（这台机器曾把红光下拉切到另一种波长并保存过）：拒绝提示会写明在哪一处加哪一行（配置在开头的 `{` 后，`lastConfiguration` 在 `"sim_control": {` 后，加 `"system": "microfluidics",` 或 `"system": "flm",`，连同逗号）。请先核对实际光路和 DAQ 接线，仅修改备份的副本：除 `system` 外，还需核对 `red_laser_nm`；若 `selected_laser_nm` 指向旧红光，可改选 488。不要仅因更正波长就改动 `daq.laser_red_line`。用副本预览迁移结果，备份本身不用改。
   - 提示“已有主界面……在用这份配置”：关掉主界面和独立 SIM 采集 GUI 后重试。
   - 目标已存在时，加 `--overwrite` 才覆盖，预览会先列出差异。

5. 用 `start_mf.cmd`（微流控）或 `start_flm.cmd`（FLM）启动。
   旧位置如果多出未跟踪的 `config\sim_control_config.json` 或 `control_wangbo`，可以删掉，对新版没有影响；删之前先看一眼 `control_wangbo` 里有没有还要留的 `*ROI_recordData` 记录目录（新的 ROI 记录写在 `systems\microfluidics\control_wangbo` 下，旧数据不会自动搬走）。
6. 桌面快捷方式改指向新的 `start_mf.cmd`（微流控那台）或 `start_flm.cmd`（FLM 那台）。

### 开发机（已经是拆分后的布局）

新版里，`systems/microfluidics/config/sim_control_config.json` 和 `systems/microfluidics/control_wangbo/lastConfiguration.json` 不再受 git 跟踪，**`git pull` 会把这两份文件删掉**（改过的话 `git pull` 会拒绝），所以要在 pull 之前备份。

1. 关掉主界面，把两份文件复制到仓库外并核对（同上，路径换成上面两个）：

   ```powershell
   $bk = Join-Path ([Environment]::GetFolderPath("Desktop")) "SIM_config_backup"
   New-Item -ItemType Directory -Force $bk | Out-Null
   Copy-Item systems\microfluidics\config\sim_control_config.json, systems\microfluidics\control_wangbo\lastConfiguration.json $bk
   ```

   没改过 `lastConfiguration.json` 时，也可以事后从 git 取回原样（**不要用 `>` 重定向**，PowerShell 5.1 会写成带 BOM 的文件）：

   ```powershell
   cmd /c "git show 272017c:systems/microfluidics/control_wangbo/lastConfiguration.json > ""$bk\lastConfiguration.json"""
   ```

2. 暂存改动再更新：

   ```powershell
   git stash push -m "SIM 设置更新前" -- systems/microfluidics/config/sim_control_config.json systems/microfluidics/control_wangbo/lastConfiguration.json
   git pull
   ```

   同样不要 `git stash pop`（恢复办法同上，`lastConfiguration` 的路径换成 `systems/microfluidics/control_wangbo/lastConfiguration.json`）。
3. pull 之后这两份文件已被删除，本机配置还不存在。运行迁移命令（目标不存在，不用 `--overwrite`），步骤同真机第 4 步。
4. 开发机上被忽略的 FLM 配置 `systems/flm/config/sim_control_config.json` 会留在原处，版本小于 25，启动会被拒绝。拆分后的开发机上 FLM 借用的是微流控的 `lastConfiguration.json`（它的 `sim_control` 段属于微流控），不能直接给 `--system flm` 当 `--last`。二选一：
   - 不需要保留：删掉这份 FLM 配置，首次用 `start_flm.cmd` 启动时在确认框选“是”，用代码默认值新建；
   - 需要保留：先备份它，再复制一份 `lastConfiguration.json`、删掉里面的 `sim_control` 段，迁移时 `--system flm --config <FLM 配置备份> --last <这份副本> --last-from-this-machine`（只导入保存路径，SIM 设置取自 FLM 配置本身）。
5. 最后用 `start_mf.cmd` / `start_flm.cmd` 启动，桌面快捷方式照上面第 6 步处理。

### stable worktree

stable worktree（`E:\Intelligent_SR\SIM_AutoSystem-stable`）等 `main` 更新到这一版时，才按上面同样的步骤更新，只是备份目录换个名字（例如 `SIM_config_backup_stable`，免得覆盖开发工作区的备份），`git pull` 换成 `git fetch origin` 和 `git switch --detach origin/main`。stash 列表是同一仓库所有 worktree 共用的，开发工作区和 stable worktree 要一个做完再做另一个。

## 配置说明

每套系统各用一份本机配置文件，都不入库（`.gitignore` 已忽略），两者互不影响，每套系统只读写自己的那一份：

- SIM-Microfluidics：`systems/microfluidics/config/sim_control_config.json`。
- SIM-FLM：`systems/flm/config/sim_control_config.json`。
- `patterns/repzpro_presets/repzpro_*.ini`：两套共用的图案生成模板，不是系统运行配置。

仓库里 `systems/microfluidics/config/` 下受 git 跟踪的有两个文件，都不是本机配置：

- `sim_control_config.default.json`：微流控的默认模板。本机没有配置、启动时确认新建，会用它复制出本机配置。FLM 没有模板，新建时用代码默认值。
- `sim_control_config.production.example.json`：现场生产档示例，**只作字段参考**。两套系统都不要把它整份复制成本机配置：它是 v23，会被启动前检查拒绝，而且没有 `save` 和 `system_settings` 两段。

**SIM‑微流控接 MPDS 前请先阅读 [AOTF 锁光部署与现场验收](docs/aotf.md)。** v25 仍是直连 DIO，不能直接用于已改接 MPDS 的机器。用 `systems.microfluidics.import_aotf --init-locked` 预览显式切换到本机 v26，确认后才加 `--write`；初始四路锁光。真机须确认接线、门控极性、BLK 关光电压并导入实测一级光曲线。实验 Load 不会改变本机的 AOTF 接线与标定。

配置 schema 默认为 v25，微流控显式启用 AOTF 时为 v26。顶层字段 `system`（`microfluidics` / `flm`）表示这份配置属于哪套系统，`red_laser_nm` 表示第四路红光波长，两者的关系见“两套系统”。v25 起，原来放在 `lastConfiguration.json` 里的设置都并入这一份文件，新增两段：

- `save`
  保存文件夹、文件名后缀、起始号和下一个号。存图编号在启动、Load、换保存文件夹时，会按文件夹里实际文件的最大号往后调，不会倒退，也不会覆盖已有文件。
- `system_settings`
  系统专用的界面参数：微流控是 57 项（阈值、ROI 等），FLM 为空。已有 v25/v26 微流控配置缺少新增的 Sort ROI 坐标尺寸、Sort Frames、Sort(ms) 时使用默认值，正常保存时补齐。

微流控的 Run Single / Run Continue 用于自动捕获并保持细胞。在图像处理模式下点击 Sort ROI 模块的 **Auto Sort**，才对当前保持细胞执行 Release ROI → Release → Sort ROI → Sort → Collected ROI。Sort ROI 命中时使用独立 Sort(ms) 脉冲，Sort Frames 控制其检测帧数。分选结束后可以重新启动捕获。

同一份配置同一时间只允许一个程序打开：主界面、独立 SIM 采集 GUI、迁移命令 `--write` 在读写它时都会占用同一个 Windows 互斥量，已经有程序在用时，第二个会被拒绝并提示。先关掉正在用的那个再重试。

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
