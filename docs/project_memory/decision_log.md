# 项目决策日志

## 使用说明
- 本文件只记录影响多个后续会话的重要决策、长期约束或方向性选择。
- 每条记录至少包含：日期、决策、原因、影响。
- 普通操作、临时讨论和纯执行细节不写入本文件。

## 2026-12-24（GUI 进程里使用 PyTorch 的两条前提）

图形入口在第一次导入 PyQt5 之前，先加载系统的 `msvcp140.dll`（`sim_control/cpp_runtime.py`）；重建后端只经 `sim_reconstruction._load_backend()` 导入，并且在临时线程里导入。

原因：PyQt5 自带 14.26 版运行库，它先加载后 PyTorch 报 WinError 1114，在线重建用不了（本机各波长的 OTF 还没配，所以之前没有暴露）。只解决这一条会更糟：重建线程是 QThread，每个槽函数返回后它的 Python 线程状态就被销毁，而 PyTorch 2.12.0 自带的 pybind11 3.0.1 记住了首次导入时的那一份，后面的槽函数再用 PyTorch 时（第二次重建，或独立采集 GUI 预热后的第一次重建）整个界面卡死或崩溃。没有采用的做法：启动时在主线程先导入 PyTorch（本机每次启动多等约 13–30 秒，没配 OTF 也要等）；把在线重建改到子进程（改动大，暂不需要）。

影响：GUI 进程里只有 `msvcp140.dll` 换成系统那份，用它的只有 Qt、NI-DAQmx 和 PyTorch；相机、SLM、高速相机和载物台的 DLL 都不用它。NI 的 DLL 按 14.44 编译，本来就该用不低于 14.44 的。其中 4 个用了新写法的互斥锁，14.26 给这种锁加锁会读地址 0 报错，与 2026-12-15 记录的 GUI 进程内 NI 建任务崩溃一样，很可能是同一个原因（没有在真机上验证）；正式 AOTF 仍走 NI 子进程，不因此改回。系统没有这份运行库，或版本不够新时，界面照常启动，但在线重建用不了。新增图形入口和新的 PyTorch 用法都要遵守这两条。

## 2026-12-24（Wiener 引擎由本项目修正，不再只读）

用户要求直接修正加速版 Wiener 引擎。2026-06-16 定下的“`reconstruction/*.py` 由本项目侧保持不修改”从此不适用于 `sim_wiener_gpu_emdapp_batchInGroup_batchBetGroup.py`。原因：它与 MATLAB 原版（`determine_p_20211102.m`、`merge_all_component_20210716.m`）相比有四处实现错误（搜索方向只判断一次、互相关先取实部、没有帧间亮度校正、输出取绝对值），都在引擎内部，集成层绕不过去。影响：队友交付新版引擎时，先跑 `tests/test_sim_wiener_engine.py`。报 AttributeError 或 TypeError 是内部函数改了名或参数，改测试里的调用；数值不对，就把这四处修正合并进去再用。维纳常数、截止半径等参数取值仍按队友的设定。其余边界不变：集成入口仍是 `sim_control/sim_reconstruction.py`，不 import `reconstruction/sim_wiener.py`。

亮度校正没有照搬 BF-SIM 的无条件拉平：样品稀疏时，条纹落点不同本来就会让各帧总强度不同，拉平会引入误差。以后若要改回与 BF-SIM 完全一致，先看 `test_sparse_sample_is_not_mistaken_for_brightness_drift`。校正按扣背景后的总强度计算，所以背景图只应含相机本底；混有会随照明漂移的样品雾光时会校正过头。

## 2026-12-24（Auto Sort：Release 发送后立即检测）

用户要求解除 Release 到 Sort 之间的盲区。经代码历史和既有录像复核，Release 两字节 FB 帧完整提交、主机发送队列排空后即启用新帧代次的 Sort ROI。只有当当前会话检测到唯一合格目标才立即提交 F7 定时分选，无需等 FB 名义脉宽结束。未命中不发送 F7。参数不变，已提交脉冲的名义窗口分别独立计时；Stop、miss、故障和 Collected 结束都要保留必要互斥，禁止旧定时器清除新故障或开启后续自动流程。

理由：录像近似离线检测显示目标在 Release 后约 8–14 ms 到达 Sort ROI，29 ms 后才开始识别会错过。在初始版本 c622503 中 Release 发送后也立即打开 Sort ROI；历史 a5aeded 的 Rel+Sort 注释说明新 F3 帧会中断 FB。因此新 F7 可能替换前条释放阀掩码而缩短实际 Release，不能把主机计时/串口排空视作固件执行的 ACK，物理两阀并行和结尾响应必须由实机测量确认。本次不恢复固定 Rel+Sort、不修改脉冲参数或固件，不改变手动控制。

## 2026-12-24（FINER 成像模式标签按照明 NA 写）

微流控保存的 FINER 兼容 TIFF 和候选副本，成像模式标签（TIFF 65000）按板载半径对应的照明 NA 选，不再固定写 `2D-SIM-3`。NA 折算到 60× 后，低于 0.61（半径 1.3 mm 及以下）写 `2D-SIM-1`，低于 0.80（1.4–1.75 mm）写 `2D-SIM-3`，其余（1.8 mm 及以上）写 `TIRF-SIM-2`。规则在 `sim_control/finer_tiff.py` 的 `finer_imaging_mode`。

原因：FINER 1.3.9a 给每个标签一个默认条纹位置（安装目录的 `Defaults\*_PriorParameters.cfg`，随物镜倍率缩放），照明 NA 离它太远就会找错条纹；这是从参数文件和试验推断的，不是厂商说明。折算到 60×，2D-SIM-1 到 2D-SIM-5 的默认 NA 是 0.60、0.63、0.67、0.73、0.77，TIRF-SIM-1、2 是 0.84、0.87。这与 10 次对照试验的对错全部吻合：真实 NA 比默认值低 0.08 到高 0.12 的都对，高 0.15 以上和低 0.24 的都错。试过的第 11 种标签 TIRF-SIM-3 没有参数文件，结果是错的，不算在内。从商业机器的原始帧量出的 2D-SIM-3、4、5 是 0.66、0.72、0.755，也相符。在 FINER 里试过的只有 561 nm、60× NA 1.2 的 0.63、0.79、0.99；其余半径是推算，用户选定按推算分档，元数据用 `finer_mode_tested` 区分。

影响：半径 2.4 mm 及以上（60× NA 1.08 起）没有足够接近的标签，预计 FINER 仍会估错。1.1 mm（NA 0.495）比 `2D-SIM-1` 的默认值低 0.106，超出试过的范围，对错不明。增加半径或物镜、FINER 换版本时，要重新核对参数文件和分档。普通原图、光学组合的放行条件和保存失败时退回普通 TIFF 都不变。

## 2026-12-23（微流控捕获保持与显式 Auto Sort）

用户确认保留 Run Single / Run Continue 捕获后的保持行为，另设 Auto Sort，仅对操作者明确选择放行的当前保持细胞执行 Release ROI → Release（`0xFB`）→ Sort ROI → Sort（`0xF7`）→ Collected ROI。Sort ROI 须识别出唯一合格轮廓，超帧数时结束，后续捕获由操作者启动。Sort(ms) 与 Rel+Sort(ms) 分别配置，Sort Frames 与 Collect Frames 独立。Trapped ROI 由唯一面积合格轮廓触及设定 ROI 的下边界确认捕获。这样可以在细胞保持期间观察、成像，再由操作员决定分选；手动放行路径继续可用。用会话准入和阶段校验拒绝停止后的迟到结果及后续脉冲，真实阀门响应及实际细胞位置需真机核对。

## 2026-12-15（手动 MCU 参数与高速相机解耦）

微流控直接用 MCU 串口驱动 Capture/Release。首份界面毫秒参数必须在 MCU 建立时提交，不能只在 MindVision 高速相机成功启动时提交。串口打开成功才启用，旧线程或断开后收到的完成信号不允许放开手动按钮。保持现有两字节协议、原毫秒设定和独立的 FF FF 停止语义，不自动发送额外压力或重试。未通过假串口证据推断到真实阀门。

## 2026-12-15（微流控手动 SIM9 用一次硬件波形）

5 组等于 45 个等周期触发，共用一次 EXT_RUN、一次相机 arm 和一个 Record 快照，不做组间相机重装填或中途写盘。控制器只有在真实 R11 板卡身份、当前板载有序 RO、F180 档案、定时和接线与本地测量证明匹配，且实际 RO 已确认、正处等待启动的 0x54 MHW 时，才允许运行实机多组。PD0011CA p.26 的组内 tIFGT 和回卷 tROWR 分别为不同示例的典型值，不给保证上限；SPO0 不是每帧就绪，不用相机时间戳替代光学相位核验。无有效资格明示拒绝，不回退多次波形。仿真标记 simulation_only、不作实机凭证；现场流程见 [连续 SIM9 验收](../sim9_continuous.md)。

一份 TIFF 记录 9×N 页、组页范围、同一时钟的逐帧时间及全部计划触发边沿；整批只有成功独占发布才使用一个编号。5 组实际离屏仿真读回 45 页且取消或失败不占号；默认 1 组、FLM、Z-Scan 和 MCU 路径不变。图像像素上限 512 MiB、最多 10 组、波形上限 1 亿样点；仅本机更新，无配置改写或真机触发。

补充：实机没有既有光学证据时，微流控 AOTF 只允许现场明确确认的 SLM-only 暗态诊断去生成 18 或 45 次触发，不发送相机/激光门控、不写正式 TIFF、不耗编号，不接受延迟发放的批准、不自动恢复预览。另设只读身份/边沿导出，现场独立测量光学相位后才能离线签发资格。暗态诊断成功只是确认计划波形及收尾，不等于测到正确光学相位。

13:05 用户再明确选择不做现场测试而直接连拍。无本机测量证明时，已知且准确匹配的实机 R11/F180 可以按实验模式运行，采用至少 1000 µs 工程下限（和原相机、lit-pair 等取严），TIFF 标记 unverified_wrap，不能把相位和工程值当实测。适用的测量证明可提高该下限；已存在但不符合当前硬件/参数时不静默降级。SLM/相机/NI 和 AOTF 硬件互锁照旧。上述原“必须有资格”只适用于声称已验收的模式，不再阻塞用户选择的无证明实验模式。

## 2026-12-15（正式 SIM9 的 R11 循环完成时序）

SLM 只在等待触发的帧组接收下一次 TRIGGER；FINISH 不会截断当前迭代。对于板卡 repertoire 名称与当地项目的完整有序 RO 表一致、实际选中项也一致的标准 HWA h lit-pair，以源文件两个序列的准确 totalDuration 和 t.wait 计算周期边界；取相机/原计划与 SLM 模型的较大帧间下限，并用配置脉宽作为工程余量，明确不当作板卡实测或厂商恢复时延上限。未知版不猜测，记录未知；不改首段 EXT_RUN guard、300 µs 图案等待、曝光窗或图案顺序。正式 SIM9 与 DAQ SIM9 测试共用，宽场及单触发找焦不套用。

## 2026-12-15（Windows 正式 AOTF 独立 NI 进程）

F 盘的真实诊断定位到常驻 GUI 进程中正式采集的第一次 NI DO 任务创建发生原生访问冲突；同一时间段静态 NI 子进程可创建、写关光和释放。Windows 正式 AOTF 用一次性子进程持有共享 NI 互斥锁，完成采集前门控关闭、AO0 预置、原硬件时钟波形和双路关断。父进程验证握手后才许可启动，完成须同时确认双路关断、任务和进程退出；取消先请求停止，未确认就保持锁定，另走原静态关光恢复，不自动重放。静态 Live 和 v25 直连不改。子进程启动不计入曝光脉冲间距，逐组发波形有额外开销；本机真实采集验证待完成。

## 2026-12-15（SIM9 关光回执与存图编号提交）

AOTF 中，同波长切图不改变 Live 输出。若用户此时手动点击 SIM9，只保留首次请求及其 Record 功率；收到当前图案的真实成功结果后，再按原流程关光。必须收到静态 DAQ 输出已成功关断并释放的独立回执，才交给正式采集。切换波长、路径变更、取消或故障使待采集请求作废。Record 错误须保留原始原因和独立的关光或故障锁定提示，锁定后只能显式重试关光。

手动 SIM9（含 SIM9 Z-stack）在任务中临时预留编号，完整原始 TIFF 独占发布后才提交编号、更新 Next 和持久化配置；未写入、失败、取消和 Z-stack 半成品都不消耗编号，已完整保留的 TIFF 即使伴随收尾警告仍计入。单帧、宽场及 MCU 的编号策略不变。本决策细化此前存图预留规则，不改变避免覆盖的约定。

## 2026-12-13（仅微流控显式启用 v26 AOTF）

现机的四路 DIO9–12 经 MPDS CH1–4 选择 405/488/561/638 nm，AO0 → BLK 控制显微光路一级光。实际有效电平、关光电压和安全功率无法由设备规格推断，因此 v25 仍直连，v26 由离线命令显式启用，支持无标定先锁光。接线和实测曲线保留在本机，实验 Load 不替换；Live 开关不持久化。见 [部署及验收](../aotf.md)。

v26 将图案与出光分开。2026-12-14 更新：Live Laser 在可见的 SIM Camera Live 窗口手动开启，不依赖相机或图案；成功连接 SLM、同波长换图（含全白）不改输出。Live 双输出同一静态进程持有，正式任务确认关光后按启动快照预置 Record 并复用原同步曝光波形。关断未确认不允许再出光，显式重试。旧版直连的“先拉低、换图、自动开灯”不适用于 v26。

## 2026-12-13（找样品静态 DAQ 任务独立进程）

NI-DAQmx 的建任务、配端口和清除任务调用可以长时间不返回。找样品的静态数字输出由子进程独占一个端口任务，父进程按调用阶段限时。首次选图确认全低，连续换图复用该任务完成关旧光、换图和开新光。连接时的安全复位也通过限时调用完成，未确认全低时只连接 SLM，Refresh 确认全低后再扫描和选择图案。Windows 下静态子进程持有命名互斥量直到操作系统释放进程资源，进程内的其他 NI 路径也通过这把锁取得访问权。

取消或超时可作废在途子进程。已发送写高指令时，进程退出和超时只说明命令结束等待，关光责任仍须由一次确认的全低写入解除。已有全白覆盖的场景还须确认关闭覆盖后才可断开。未尝试写高且没有旧照明待关时，SLM 可以结束命令并完成断开或退出。

## 2026-12-13（硬件命令完成与线程回收分离）

为避免完成通知遗漏或线程退出延迟长期占用 SLM 控件，串行硬件命令只在操作真实返回、界面领取并处理结果后释放。每条命令的结果只领取一次，线程退出单独跟踪，迟到通知不能释放下一条命令。未启动且已作废的命令不允许执行。

界面心跳正常时硬件仍可能阻塞，故按命令独立跟踪调用阶段。超时提示和线程栈仅用于诊断。断开、关窗可登记取消意图，须等已发出的调用返回并确认关光才释放设备，不强杀线程或按超时假定硬件已停止。

## 2026-12-12（SLM 离线换波长及关光确认）

SLM 区与 Settings 共用采集波长，允许无相机调光时发起换波长。此前调光中一律拒绝改波长，现改为先关闭原照明，确认成功后才提交新波长和刷新可选图案，重新点亮须手动选图。失败时保留旧波长并取消待切换请求。红光机器档位的变更仍须先停止调光。

为区分 DAQ 尚不可用与已尝试出光的清理故障，普通图和全白均在激活前检查配置端口能否写低。旧占用必须先完成清理，本次预检失败不新增占用。已尝试写高或可能打开全白模式时，继续保留关光及清除覆盖的责任，直至确认完成。关光失败由操作者明确重试，避免自动关窗回调重复触发写入。

## 2026-12-10（两套系统各一个本机配置文件，旧设置靠迁移命令导入）

用户 12-08 要求两套系统的配置互不影响、单独管理，从哪个入口进就只读写哪套文件，并定下：每套系统只有一个配置文件，没有共用部分；微流控配置也改成本机文件；旧设置在更新后跑一条迁移命令导入。决定：两套各只读写 `systems/<key>/config/sim_control_config.json`，都不入库；仓库只留微流控的默认模板 `sim_control_config.default.json`（FLM 用代码默认值）；`lastConfiguration.json` 删除，它原来的内容并入配置 v25 的 `save`（保存文件夹、后缀、起始号、下一个号）和 `system_settings`（微流控 51 项界面参数，`sim_control` 只原样读写，由 `systems/microfluidics/settings_schema.py` 的参数表解释和检查）两段。原因：共用的 `lastConfiguration.json` 每次启动都用它的 SIM 副本覆盖配置，两套机器的设置会互相带偏；配置受 git 跟踪时，每次更新代码都可能改动某台机器的设置。

本决策**取代** 2026-12-03 拆分决策里“启动前检查遇到能确定的情况就迁移旧位置文件或改名为 `.pre-split.bak`”那一条：启动检查不再搬任何文件，只看本系统自己的配置文件，对它做严格读取（版本必须正好是 25，`system`、顶层键、各段结构和字段类型在补默认值之前就查），版本小于 25 拒绝并提示运行迁移命令 `python -m systems.migrate_settings`。迁移命令只读用户指定的两份备份，按旧版启动时的合并规则算出旧版实际在用的设置，默认只预览，`--write` 才写。拆分决策里“启动检查拒绝或选‘否’时不写任何文件”和“高风险改动实现后 codex + 子代理双审”两条保留。

同时定下：同一份配置只允许一个程序写，用按配置路径命名的 Windows 互斥量（`Global\`，不建文件），主界面、独立 SIM 采集 GUI、迁移命令 `--write` 和 Save 导出都要拿；主界面对配置的写入改由后台写盘线程完成（只写最新一份），预留存图编号等采集路径上的写入不再同步写盘，关窗时只提交一次最终快照、写成后才释放互斥量，写失败弹窗让用户选重试或不保存直接关闭。存图改为不覆盖：SIM9 原图独占发布、撞名存 `_2`；“下一个号”按保存文件夹里的实际文件和本次已预留的号往后调，文件夹还没核对完或读不了时不开始存图的采集。Load 先在内存里解析和校验整份文件（格式、原始版本、身份、字段类型、DAQ 线位、微流控参数），硬件结果出来后才写最终快照，DAQ 段按“这次命令里 `apply_daq_config` 确实执行成功”判定是否采用候选线位，不成功时恢复原线位并把 controller 同步回去，同步不成功就拦住会按 controller 线位出光或输出 TTL 的入口。controller 建好时就用配置里的 DAQ 线位。FLM 本次不加“采集并在线重建”。

用户 12-09 授权改 `control_wangbo/MCUTriggerThread.py` 三处：发 Capture 之前在短锁里查“是否还接受新一轮”（关窗一开始就关掉）；`slot_shutdown`（关窗和主界面的断开按钮）和 `slot_btn_portConnect` 的断开分支在串口开着时先发 OFF（`FF FF`）再关串口。原因：关窗前已排进单片机线程的识别结果会在关窗后再触发 Capture；停止落在 Release+Sort 两条指令之间时，单片机会停在“Release 一直开着”。代价是进行中的一轮被中止、不做完；阀门是否真的关上要真机核对。

这次任务的 codex 审查经用户 12-08 同意，用 Codex 桌面版自带的 codex 0.167 按会话 id `exec resume` 续接（PATH 里的 codex 读不了用户配置），是 `AGENTS.md` 规定的 `/codex:rescue` 方式之外的一次例外；额度用完或网络重试一次仍失败就换 Claude 子代理。

## 2026-12-09（SIM 主界面抽出、两套共用）

用户 12-08 要求 FLM 不带任何微流控内容和部件，两套系统各用自己的配置文件（两边 SIM 部分的设置以后也可能不同）。决定把集成主界面里的 SIM 部分抽成两套共用的 `SimMainWindow`（`sim_control/main_window/`），SIM 面板的控件搬进 `sim_control/sim_main_panel.ui`；微流控的 `MainWindow` 继承它，只留微流控的方法、信号和钩子实现。不采用在微流控主界面里隐藏微流控部件的做法：那样 FLM 仍会导入 `mvsdk` 等微流控依赖，启动时仍会扫描串口和高速相机。

拆分分两步。第一步只搬代码，微流控行为不变：搬走的方法体除类名外一字不改，按功能分进相机与预览、SLM 与找样品、LED、Z-Scan、DAQ、Recon、采集、保存路径、设置、运行时等混入模块，由 `window.py` 组装。两边都碰的 4 个方法（`__init__`、`UI_Init`、`closeEvent`、`_runtime_heartbeat`）留在基类，其中微流控的部分放进钩子：`_build_content`、`_init_system_display`、`_connect_system_controls`、`_init_system_state`、`_load_startup_settings`、`_close_system_begin`、`_system_busy_threads`、`_close_system_workers`、`_close_system_final`、`_system_heartbeat_operation`、`_system_heartbeat_queues`。钩子的调用位置和判断条件与原代码相同，基类的默认实现什么都不做。读写 `lastConfiguration.json` 的 5 个参数文件方法第一步原样留在微流控，基类只放空实现；第二步换成每套系统各一个本机配置文件。

SIM 面板顶层对象名必须是 `panel_sim`：微流控表单保留同名的空容器，运行时把面板直接装进去，分组的父对象和容器名都不变。pyuic5 按顶层对象名生成类名，所以生成类叫 `Ui_panel_sim`，不叫方案里写的 `Ui_SimMainPanel`。

第一步用三种办法证明行为不变：AST 核对搬走的方法除类名外完全相同，微流控方法和参数文件方法一字未改；两份 `.ui` 拼回后与原文件逐字节相同；在仿真后端、假设备枚举下录制构造窗口和五种关闭情况的调用顺序、元对象、信号接收者数量、控件树和宽窄两种尺寸下的几何，拆分前后一致。有意的输出差异有两处：卡顿日志里队列键的顺序（微流控的 4 项排到最后）；搬走的 SIM 方法写日志用的记录器从 `control_wangbo.main` 改成 `sim_control.main_window`（直接运行 `main.py` 时原来是 `main`）。只测 SIM 的测试移到 `tests/` 根目录，直接测 `SimMainWindow`；依赖微流控窗口的组合测试留在 `tests/microfluidics/`。

## 2026-12-03（两套 SIM 系统按目录管理）

用户确认第四路红光 638 nm 的那台是 SIM-Microfluidics，647 nm 的那台是 SIM-FLM。两台都跑本仓库代码，控制代码以后会分化。决定在同一仓库、同一组分支（`main`/`dev`）里按目录管理：两套共用的核心留在 `sim_control/`，系统专用的入口、配置和代码放 `systems/<key>/`（`microfluidics`、`flm`）。不为某套系统开长期分支，因为共用核心的修复要同时到达两台机器，长期分支会让两边反复合并。依赖方向只能是“系统专用 → 共用核心”，由边界测试钉住。

`control_wangbo/`、根目录 `app.py` 和两个配置 JSON 移到 `systems/microfluidics/`，`start.cmd` 改名为 `start_mf.cmd`，新增 `start_flm.cmd`，旧 `start.cmd` 保留为只打印新入口名的提示桩。FLM 暂时沿用微流控的主界面，配置放 `systems/flm/config/`（本机生成，不入库）。配置 schema 升到 v24，新增 `system` 字段表示配置归属；`red_laser_nm` 仍只表示第四路红光，2026-06-27 决策不变。没有 `system` 的旧配置按那条决策里“红光即机器身份”推断：647 → `flm`，其余 → `microfluidics`。

所有图形入口都经 `systems/<key>/app.py` 和启动前检查，在创建主窗口、枚举硬件之前处理旧位置文件和配置身份。能确定的情况就迁移，或把内容相同的旧文件改名为 `.pre-split.bak`。内容冲突、文件读不了、配置或 `lastConfiguration.json` 的 SIM 段属于另一套系统时，拒绝启动且不写盘。要新建默认配置、或实际生效红光与本系统不符时，先弹确认。检查通过后把进程级默认配置路径设为本系统配置。独立 SIM 采集 GUI 的 `--config` 改为必填，指向的文件不存在时报错退出、不新建配置，不经启动前检查。按系统选择硬件适配器、SIM 界面从微流控主窗口解耦，留给后续 PR。

## 2026-11-25（SLM 图案稳定等待）

FDD Lit Pair 时序报告给出的 `illumStart` 约为 270 µs。SIM9 与三相位找焦统一采用 300 µs 的 SLM trigger 至曝光延迟，按当前 DAQ 采样率向上取整。相机与当前激光同步起落，保留原曝光门宽。这个时序更新了 2026-06-10 决策中的 FINISH-loop 触发提前量。

SIM9 在曝光结束时发 FINISH，保留从 FINISH 到下一次 SLM trigger 的 DCAM 有效间隔，包含现有 500 µs 余量或异常回退。相邻相机 TTL 的低电平时长还包括图案稳定等待。三相位找焦继续播放一遍板载序列，曝光截止后撤销 SLM enable，FINISH 保持低。波形元数据记录 SLM 触发位置、量化等待和曝光起止。真机验证包括 SIM9 的 FINISH 退出、九相位顺序和三相位找焦的首相位剂量与末段样品面光输出。

## 2026-11-25（SIM 相机全局复位电平触发）

共用的 Hamamatsu 外触发采集入口将 `external_level` 实现为 `EXTERNAL`、`LEVEL`、`NORMAL`、`POSITIVE` 加 `TRIGGER_GLOBALEXPOSURE=GLOBALRESET`。上升沿触发全行复位并开始积分，下降沿触发逐行读出。适配器先核验实际触发组合，再读取本次配置对应的 DCAM timing。触发组合无法确认时按相机配置失败处理。Live 与内触发单拍使用 `INTERNAL` 和 `EDGE`。

沿用现有 DAQ 波形以及按 DCAM 回读计算帧间低电平时长的策略，50 ms 用于异常回退。相机与激光 TTL 在同一个采样点拉低。真机需确认首行读出前实际光输出已熄灭，帧间低电平覆盖读出，下一次触发时相机就绪，连续采集得到完整且顺序正确的 SIM9。

## 2026-11-25（Live 参数与离线波长入口）

为便于在观察画面时调整相机参数，集成主窗持有同一个非模态 Live 窗口，窗口内集中图像尺寸、位深、ROI、采集曝光和波长。启动、配置回显和采集沿用同一组控件与现有配置字段。采集曝光供拍摄使用，实时预览使用独立曝光。

无相机调光仍需要选择波长，因此断开相机时由 `Settings` 打开同一窗口，仅波长可编辑。此时开关窗口只处理显示，换波长沿用 SLM 调光互锁。连接在途锁定参数，成功后进入 Live，失败后恢复离线波长编辑。相机连接后关闭 Live 沿用 Abort 与首帧互锁流程。

## 2026-11-24（独立 SIM Live 与首帧确认）

操作者需要可独立缩放并读取原始像素的实时画面，同时将主窗原图像区域用于五页 SIM 配置。集成主窗持有可复用的非模态预览窗口，相机连接和参数应用完成后自动进入 Live。关闭弹窗走 Abort，保留相机连接。独占任务保留原硬件所有权，关窗撤销任务结束后的预览恢复。

画面继续由同一个 GUI 定时器从 latest-frame-wins 槽位取帧。缩放、灰度映射和直方图使用原始帧的只读引用进行显示。只有当前一轮预览已发布有效二维 uint16 首帧，才转发 preview_started 作为找样品确认依据。停止、断开与退出后过滤迟到的启动通知和异步配置完成回调。相机断开命令在途时拦住 Live 和相机配置。若关窗时串行硬件命令仍占用 DAQ，保留关光请求至该命令结束。关光失败时沿用状态提示、占用互锁及重试入口。

## 2026-11-19（主界面采集 TIFF 命名）

三个采集入口共用 Save Path 序号、后缀和物镜格式。文件名先写序号和激光波长。SIM9 再写 `2D-SIM` 与两位小数的照明 NA，宽场再写 `WF`。SIM9 与宽场启用层扫时在曝光前写 `zstack(步距nm)`。随后依次写曝光、ROI、物镜和可选用户后缀。宽场使用 `WF` 标识，替代 11 月 17 日的照明 NA 占位约定。

普通「采集」在当前照明下拍一帧，波长后直接写曝光。命名优先使用已确认的波长，无法确认时使用拍摄开始时界面所选波长。TIFF 元数据继续区分两者。自动找焦辅助 TIFF 与 `.sml.csv` 沿用共同的 `_zfocus` 名称，最终 SIM9 采用新命名。Save Path 的 `Next` 预览 SIM9。

## 2026-11-18（561 nm 全半径找样品九相位）

为使找样品预览覆盖三个方向且各方向的三相位尽快抵消周期剂量差，将十四档主包的 `561_<半径>_2d_imm_3dir` 从第一方向三相位扩展到九张图案。每个方向的三个相位连续播放。在一个 Frame Group 内先按 18–26 播放 `A+`，再按同序播放 `A-`。同一图案的正序列起点到反序列终点约 8.107 ms，满足 R11 的 50 ms DC 平衡期限。

继续使用 `48030`，标称换图间隔 0.811 ms，九图遍历 7.296 ms，完整正反周期 14.592 ms。名义光窗下每图每周期点亮约 1.000 ms，任意起止区间内两图累计点亮时间之差最多约 0.500 ms。GUI 沿用立即关光路径。部署时在 MetroCon 核对 `ACT_IMMEDIATE`，实际正反光学相位和亮窗须在样品面验证。1.75 mm 现场使用 80 RO 主包。

## 2026-11-17（怀柔一楼物镜与照明 NA）

主 GUI 的 Save Path 增加 OBJ。配置 v23 保存 `reconstruction.objective_id`，旧配置默认 100× NA1.49 油镜。以《参数关系计算公式表格-SIM》`r_mask求` 的一楼分区（第 8、42、77 行）为准，`NAill = r × J / (L × (I/G))`。I、J、L 分别取 200、300、200 mm，因此两支 100× 物镜使用 `0.75r`，60× 水镜使用 `0.45r`。物镜标称 NA 与浸没介质写入文件名，超过标称 NA 时 Recon 提示核对物镜与 mask，计算值保持原精度。

板载半径和物镜都按任务冻结，采集文件名和 Recon 显示两位小数，在线重建使用全精度。宽场使用全白照明，文件名记录物镜，结构光照明 NA 字段写 `NA`。本决策替代此前的 `0.625r` 公式，F180 仍用于 SLM 后第一片透镜的图案生成。

## 2026-11-17（561 nm 全半径找样品三相位）

同视野宽场对照在只经历 `imm_3dir` 预览后出现三对 SIM 载波峰，弱峰反相和荧光下降均支持条纹状光漂白。十四档半径的主包里，`561_<半径>_2d_imm_3dir` 均采用第一方向的三个相位。在同一连续 Frame Group 中按 18、19、20 播放 `A+`，随后按同序播放 `A-`，采用 R11 AN0028BA §4、§8.1.4 的同组延后平衡。每张图正向开始至反向结束约 3.243 ms，满足 50 ms 的 DC 平衡期限。

复用 `48030` 的标称序列时间为 0.811 ms，每相位每个完整正反循环有两段相同的有效点亮窗。完整循环约 4.864 ms。按名义光窗计算，任意起止时刻的两相位累计点亮时间最多相差约 0.500 ms。GUI 沿用立即关光路径。资源生成器统一生成这一编排。部署时在 MetroCon 核对 `ACT_IMMEDIATE`，实际光学相位和剂量由样品面实测确认。

## 2026-11-16（宽场采集）

主 GUI 宽场按钮为手动原始图像提供独立入口。它复用经回读确认的 R11 全白测试模式和 `SIM Camera Settings` 的曝光、波长及 ROI。有限 DAQ 波形只在曝光窗驱动相机与对应激光，层扫期间持续保持全白，层间关光。开启 Z-Scan 时沿用正式 Z 位置预检、方向、步距、层数和 `Return`，每个位置保存一页 TIFF。`Select Focus Plane` 继续用于 SIM9，宽场数据保存为单帧或完整原始栈。

宽场在预览线程停止后核验相机采集已停止并释放缓冲。离开采集时按 DAQ 全低、相机解除布防、SLM 退出全白并回读的顺序释放设备。清理未确认时保留互锁和重试入口。若清理故障阻止了 `Return`，结果记录返程状态，手动重试只清理设备。

## 2026-11-12（SLM 全白测试图案）

主 GUI 提供独立于板载 mask 半径的全白 `Test Pattern`，用于光路调试。真实 SLM 按 MetroCon 4.1 和项目默认 R11CommLib 1.8 的实现用 `R11_RpcFlipTpGet/Set` 设置和核对 `0x18`，保留图像翻转位。测试模式不占用板载图案或 Running Order。选择后联动当前波长的激光，已连接相机时先确认预览首帧。结束时先拉低 DAQ，再清除测试模式并核对回读。清理失败保留互锁和重试入口。厂商文档对空闲态显示的描述有限，光学输出待真机确认。

## 2026-11-12（无相机 SLM 调光）

主 GUI 支持独立连接 SLM。光路对准无需相机画面，未连接相机时手动选择有效的板载 `ACT_IMMEDIATE` 图案会连续出光，选回「无图案」关光。2026-06-24 决策的预览首帧条件继续用于相机已连接时的找样品路径。

两条路径共享 SLM controller 和 DAQ 端口。调光切图先拉低端口，再复核图案的半径、波长和激活类型。出光或状态未知时，阻止相机连接、图案刷新、采集、诊断及波长或 DAQ 配置变更。断开和退出在关光后释放设备。模式切换和重连不恢复输出。缺少正式曝光匹配只影响正式 RO，板载图案校验仍是调光前提。真机须确认存在独立于 GUI 的关光手段。

## 2026-11-11（F180 图案与实时估计）

### 决策

全部十四档 mask 图案按 SLM 后第一片透镜 f1=180 mm 重新生成，图片名称使用F180，顶层资源和RO继续表示目标mask半径。所有半径包含1.75 mm统一使用任务级实时参数估计。

- 原因为操作者确认第一片透镜实际焦距为180 mm，原F200图案在实际后焦面的半径有比例偏差。重新生成改变1.75图案载频，用户选择同步使用实时估计。
- 影响为RepzPro使用直径2r、94°、50% duty、2048×1536与四波长生成504图。迁移先以F200逐像素复现旧36图作流程对照。各载体保留自身RO和sequence，1.75的80/38/28 RO版本分别保留。任务快照和启动预热关闭saved-params，原配置与标定文件保留。NA继续按半径×0.625计算，另一片照明侧透镜的200 mm参数维持原定义。此决策取代先前1.75沿用旧标定策略和F200生成规则。现场须重新编译烧录并验光斑对孔。

## 2026-11-11（扩充大半径图案）

### 决策：支持 2.0、2.2、2.4、2.6、2.7 mm，并按数值匹配半径

- 原因：用户需要沿用现有 2D SIM 图案工作流，为五档更大 mask 生成光栅及可烧录资源。
- 影响：新增半径与原九档统一使用板载自动识别，2.0 mm 资源写作 `2d_2.0`，RO 匹配按半径数值判等。新图由 RepzPro 的直径 2r、94°、50% duty、200 mm 焦距和四波长生成，第二批使用 6 mm 的 2D/TIRF 分界覆盖最大直径 5.4 mm。发布前以 1.75 mm 基准像素及既有 80 RO、32 sequence 验证；生成工具保留原八档默认批次，新档通过 `--radii` 指定。沿用新半径实时估计和照明 NA 规则。

## 2026-11-11（板载图案自动识别）

### 决策：由 SLM 板载图案确定运行半径并恢复 SLM 两行界面

- 原因：操作者在 MetroCon 加载与实际 mask 对应的图案包，GUI 再手选半径会重复表达同一状态。
- 影响：连接和 Refresh 在后台实时读取 repertoire 名称与 RO 列表，包名半径与项目 RO 唯一半径须一致；包名无半径时采用 RO 唯一半径。冲突、混合、旧直径命名或读取失败清空识别和 RO 缓存并阻止依赖 SLM 的操作，任务前重新核对板载名称和 RO 列表。SLM 删除半径整行，恢复两行控件及原尺寸。schema v22 移除持久化手选半径，旧配置正常加载，任务保存识别半径快照并统一驱动 RO、保存命名和重建。1.75 沿用已有标定，其余半径使用实时估计和半径×0.625 的 NA。刷新与采集、找样品互斥。本决策取代下条中的手选半径与 schema21 配置来源。

## 2026-11-11（多半径资源与采集）

### 决策：保留1.75基准并支持八档新半径，新半径使用任务级参数估计
- 原因：用户需要通过RepzPro生成1.1–1.8 mm（步长0.1）的真实新光栅，并在主GUI中选择对应mask；旧saved-params依赖原图案与光路，不能复用于新半径。
- 影响：schema21增加mask_radius_mm，默认1.75，所有正式、Z-Scan、immediate及诊断选择均严格匹配该半径；不能用其他半径兜底。用户切换半径不自动烧录SLM。新半径重建clone任务配置并启用实时估计，NA由半径×0.625计算，不覆盖1.75既有NA和标定路径。资源以RepzPro原参数（直径2r、94°、50% duty、f=200mm、2048×1536、405/488/561/647nm）生成新36图，套用既有80RO/32sequence骨架。该决策扩展之前仅支持1.75的约定，旧直径3.5仍不兼容。

## 2026-11-11

### 决策：Pattern 尺寸由直径 3.5 mm 命名改为半径 1.75 mm，仅支持新 RO 名称
- 原因：
  原命名中的 `3.5` 是 mask 上六个孔中心所在圆的直径；统一采用半径使资源命名与照明 NA 公式中的物理量一致。
- 影响：
  `patterns` 全部现有资源及内部引用统一为 `2d_1.75*`、`R1.75L*` 与 `{波长}_1.75_...`，各版本内容与 RO 时序不变。解析接口保留历史键 `pitch`，语义改为半径 mm。NA 公式直接以半径计算、不再除以 2，当前值仍为 `1.09375`；旧 `3.5` 名称返回 NA 不可用，正式 SIM、Z-Scan、immediate 不做旧名回退。不升级配置 schema、不自动改写旧配置或历史数据。现场需在 MetroCon 核对 activation type 后重新编译烧录，软件改名不等于板载内容已更新。本条取代此前记录中的直径命名约定，历史记录保留原样。

## 2026-10-14

### 决策：GUI 硬件调用与关闭流程统一采用后台操作和有界收尾
- 原因：
  厂商相机、SLM、DAQ、Z 轴 SDK 调用可能因 USB 热插拔或驱动状态延迟返回；在 GUI 线程调用、无限等待或提前销毁线程都会造成未响应、句柄并发和后续重连风险。
- 影响：
  枚举、连接、配置、Running Order、预览、诊断测试及关闭通过 worker 和代际/完成信号串行协调；GUI 只提交请求并维持可操作状态。关闭重试设置边界，超时仅显示收尾状态并保留后台引用，原生调用返回前不强制杀线程、断开或重开设备。

### 决策：旧版识别/预览队列允许丢弃过期待处理帧，正式 SIM9 帧必须完整保留
- 原因：
  识别和预览属于 latest-frame-wins 负载，处理速度下降时无界队列会持续积压并拖垮 GUI；正式 SIM9 数据是采集合同，丢帧会破坏重建输入。
- 影响：
  `FastCameraWorker`/`ImageProcessor` 使用有界最新帧队列并记录跳帧数量；ROI/图像写盘后台化。正式采集路径继续按九帧完整性和既有波形、时序、TTL 协议执行。

### 决策：MCU 串口对象只在 MCU worker 线程拥有，预览普通 stop 保留线程以支持重启
- 原因：
  `QSerialPort` 跨线程创建/访问会引入未定义行为；预览 stop 直接退出唯一 QThread 会使下一次 start 投递到已停止线程。
- 影响：
  串口创建、打开、写入、关闭及延迟触发都在 worker 中执行并用 generation 丢弃迟到回调；预览普通 stop 仅停止 worker，最终 shutdown 才退出 QThread，避免改变 GUI 操作流程。

## 2026-09-15

### 决策：LED 改为手动连接/断开，启动与退出不弹 LED 提示
- 原因：用户要求主 GUI 打开和关闭时不被 LED 提示打断，并明确在原 LED 开关上方增加连接/断开按钮，连接后再按需开灯。
- 影响：启动不创建电源连接，下方开关默认 OFF 且禁用，仅表示软件不开灯、实际电源状态尚未回读。点击连接先确认 OFF 并准备工作预设，成功后允许开关；点击断开只确认 OFF 并释放串口，保留 worker 供重连。连接成功后承担退出补关责任，只有手动断开回读 OFF 且释放成功才解除；从未连接或已成功断开的退出不隐式连接。操作失败显示未知，必须经连接按钮恢复；启动、退出及关闭期间迟到错误不弹窗，错误保留日志，用户点击连接/开关/断开失败才弹错。本条取代 2026-09-12/14 的启动自动连接、单按钮恢复及退出失败必须弹窗的交互规则；预设核对、在途开启后补关、不保存或恢复 ON、串口独立 worker 等约束保留。

## 2026-09-14

### 决策：KA3005PS 开灯前应用并回读工作预设，关闭通路独立于预设校验
- 原因：原厂串口登记恢复后，主 GUI 仍被型号白名单拦截；用户要求默认 2.7 V、0.3 A、OVP/OCP 开启，并保留启动 OFF、点击开灯、退出关闭的单按钮流程。
- 影响：schema v20 仅补缺失的四项工作参数，保留本机已有设置，下一次 GUI 启动应用。连接仅建立串口并验证单路身份；启动和每次 ON 前先确认 OFF，再严格校验、写入 `VSET1`/`ISET1`/`OVP`/`OCP`，回读设定值和原始状态的保护位；任一步失败禁止 ON。准备总预算为串口超时的十倍，单次通信仍独立限时，沿用裸 ASCII 和 100 ms 间隔。线程安全取消事件在关闭窗口时立即设置，OFF/退出不依赖工作预设，ON 后通信失败须尽力关闭并保留错误。`0x3F` 可能是已观测问号错误的分段前缀，明确按未知处理。仿真采用相同接口；不新增保护阈值，不做跳闸试验。本条取代 2026-09-12 决策中“不设置/保存电压电流”的限制；不保存或恢复 ON 的约束保留。

## 2026-09-12

### 决策：LED 电源采用独立串口控制，启动和正常退出均确认关闭
- 原因：主 GUI 需要独立的照明输出开关，用户确认自动识别电源并在启动、退出关灯；不能用按钮点击或写入成功推断硬件状态。
- 影响：配置 schema v19 新增机器级 `led_power`，默认 USB VID/PID 为 `0416:5011`、9600/8N1、1000 ms 超时，只有唯一匹配才自动连接。`OUT0/OUT1` 后按 `STATUS?` 原始字节 bit 6 确认，异常状态为未知，重试先恢复 OFF。电压电流及 ON 状态不保存、不恢复，旧实验配置不覆盖本机连接设置。独立 QThread 持有串口，不依赖 MCU、DAQ 或 SIM9 的生命周期；退出关灯失败必须明确提示。

## 2026-09-11

### 决策：正式 Z 采集使用拍前、拍后单次到位检查，采集中持续记录位置
- 原因：用户要求正式采集采用与 Test 类似的立即单次到位放行，同时记录曝光期间的 SDK Z 回读；已确认拍后同样单次检查、采集中有效超差只记录，并覆盖选焦模式。
- 影响：v18 新增独立 `acquisition_position_check`，默认 ≤10 nm、目标 1 ms、2 秒；旧稳定参数保持兼容但不覆盖新正式逻辑。逐层 SIM9、选焦单帧、最佳面 SIM9 在同步移动后立即新查询，采集完整并校验后必须再发起新查询才可推进；Return 同规则独立记录。正式 session 在回读暂停时才移动/转换，采集中单 reader 与相机/DAQ 并发；SDK/无效/越界/保存错误停止后续采集，SDK 迟报错误优先于取消，所有在途调用结束后才能 Return/释放设备。最佳面仍使用获选层实测坐标，在正式 RO/曝光恢复后定位。高频数据由独立有界 writer 写入本次图像目录的 `z_position_records`，TIFF/GUI 只含摘要与路径；拍后失败仍保存完整图像，最终失败 SIM9 不进入重建/决策。任务、图像完整、单次到位和保存状态分开，未测持续稳定不称稳定通过。Test 规则与旧报告不变；本条取代此前关于正式采集继续连续稳定检查的当前行为说明。

### 决策：Test Z-Scan 取消 SDK 返回后的固定首查等待
- 原因：用户要求每次移动后立即查询是否到位，取消此前 0.5 ms 的首次检查延时，其余单次到位流程保持。
- 影响：Test 的有效 `first_query_delay_ms=0.0`，确认 SDK 成功返回后立即发起新的到位查询，不添加固定等待，也不等待移动中轮询的下一节拍。返回前开始、跨返回边界或成功通知前的背景查询不能替代本次检查；在途查询先完成，仍只允许一个 DataGet。单次误差 ≤10 nm 即推进，未通过目标 1 ms 重查，返回后 2 秒超时停止；首层、层间、零位移及 Return 共用，正式采集不变。v3 报告继续记录实际首查延迟，线程调度或在途查询收尾导致的延迟不能伪写为零；配置仍 v17，旧报告不改写。本条仅取代 2026-09-10 单次到位决策中的 0.5 ms 首查等待，其余判定、保存及资源收尾约束继续有效。

## 2026-09-10

### 决策：Test Z-Scan 在返回后延迟 0.5 ms，以单次到位回读推进
- 原因：用户要求测量更紧凑的逐次移动与到位过程，取消 Test 原有的连续确认和固定观察，并明确保留移动期间回读、≤10 nm 边界、后续 1 ms 周期及 2 秒超时停止。
- 影响：Test 以 SDK 成功返回 +0.5 ms 为首次有效查询的最早开始时刻，单次有效误差 ≤10 nm 即推进，提前或跨边界的背景读数只记录。首层、层间、零位移及 Return 共用；超时停止后续扫描，资源收尾后按 Return 设置返程。正式采集的连续稳定逻辑和配置不变，schema 仍 v17，旧观察字段仅保留兼容。报告 v3 使用独立 effective_position_check/position_check，保存实际首查延迟、查询次数、通过误差及全程轨迹；持续稳定与观察指标为未测量，不伪造为零。此条取代下方 2026-09-10 全程回读决策中的 Test 11次/10ms 确认、观察及超时继续部分；并发安全、原始单位、计时来源、异步保存与旧报告保留规则继续有效。

### 决策：Test Z-Scan 全程并发 SDK 回读，固定测试标准，分开报告移动、到位与确认
- 原因：用户需要逐次区分物镜移动调用、回读到位及到位后稳定过程；旧同步返回后采样无法观察移动期间变化，GetTickCount64 在本机 15.625 ms 粒度且旧配置覆盖了测试标准。
- 影响：Z移动/稳定/关联DAQ短时戳统一 perf_counter，报告动态记录时钟来源和分辨率。本机QPC报告100ns，不能等同1ms采样或10nm精度。Test固定±10nm、≥10ms、目标1ms、≥11次，20nm峰峰值、返回后2s检查，观察时长仍可配置；正式采集保持配置及同步返回后才开始检查。专用session持生命周期锁，预转换/验证全部目标与换算系数，并发区仅原始DataGet+DataSet，只有一个移动和一个采样线程；取消/异常不得提前Return或关闭。Test可累计命令期间稳定窗口，但成功返回后须取得query-start不早于返回的新合格读数。报告v2以命令开始为0，分开SDK调用、首次回读到位、最终合格窗口及软件确认，首条到位和零位移明确标记局限；原始完整轨迹不插值、不重复输出，保存路径及无采图/无照明边界保持。此条取代2026-09-08中Test仅在移动结束后观察及共享配置值的部分，旧报告不改写，schema仍v17。

## 2026-09-09

### 决策：Test Z-Scan 报告统一保存在项目测试数据目录
- 原因：用户要求将位置测试报告集中到 `F:\SIM_AutoSystem\data\test_captures\z_stability_tests`，并确认下划线前的反斜杠仅为文字转义。
- 影响：Test Z-Scan 复用项目 `TEST_CAPTURE_ROOT`，在 `data/test_captures/z_stability_tests` 下按时间和任务ID创建独占子目录；不再使用主界面 Save Path。正式图像保存位置、编号、位置检查、观察和异步写入行为不变。本条取代 2026-09-08 决策中测试报告使用 Save Path 的部分。

## 2026-09-08

### 决策：Test Z-Scan 固定为逐层位置测试，共享到位标准改为 10 nm / 10 ms / 目标 1 ms
- 原因：
  用户要求在无样品、无照明、无 SIM9 采集的条件下，观察每次移动后的 SDK Z 回读是否到位及随后是否漂移，并保存每步数据；不再让测试按钮随 Select Focus Plane 切换为拍图选焦。
- 影响：
  schema v17 增加 `z_scan.test_observation_ms=1000.0`，v16 迁移仅补该字段并保留显式自定义稳定设置；当前配置、默认值、生产示例的到位标准更新为 ±10 nm、至少 10 ms 和 11 次连续合格查询，目标查询周期 1 ms，峰峰值 20 nm、检查超时 2000 ms 保留。轮询按查询起始时刻调度，跳过错过时刻并记录实际时序，不能宣称硬实时 1 kHz。Test 使用 Direction/Step/Layers/Return，逐层到位检查后固定观察 1 秒；到位超时或观察超差记录不合格并继续，SDK/无效/越界/取消/保存错误停止并保 partial，Return 独立检查与观察。正式 SIM9 仍必须通过稳定门控，不能继承测试的超差继续策略。报告由有界独立 writer 保存至 Save Path 下独占目录，不占图像编号、不进入正式采集耗时历史；运行完成、位置合格、保存完成分别表达。主 GUI 保留 150 px 四列布局，原隐藏状态标签移到标题旁，详细结果与路径通过 tooltip 展示。测试与预览/照明/DAQ/其它 Z 工作互斥，关窗口须先取消测试、完成返程和报告处理再关闭共享 stage。SDK 回读不能替代独立机械或光学计量；真机验证仍待进行。

### 决策：Z-Scan 在同步移动后增加可配置的回读稳定检查，并保留诊断轨迹
- 原因：
  beads 往返层扫出现焦点/轴向宽度疑问；代码核查确认 Nikon 同步调用被直接当作成像条件，单次回读偏差不会阻止采集，现有记录也无法验证曝光前的稳定窗口。
- 影响：
  schema v16 新增 `z_scan.stability`；默认连续 100 ms 内所有读数距目标不超过 50 nm、窗口峰峰值不超过 20 nm，计划轮询间隔 10 ms、返回后检查超时 2000 ms。参数可配置且为待真机验证的初始值，0 ms 对照仍需有效且到位的读数。raw Z-stack、选焦/最佳焦面、stage-only 和 Return 共用检查；失败时阻止后续曝光，Return 失败不覆盖采集主结果。原有串行采层、SDK 速度/容差档、DAQ 波形、GUI 布局与无同步磁盘 I/O 约束保留。raw TIFF 记录稳定轨迹/运动时间和实际波形/可用硬件时戳，严格区分提交 UTC、软件消费时刻、进程单调时钟与相机时钟。回读门槛不等同于光学稳定或机械回差标定；无测量依据时不添加补偿位移，阻塞的厂商调用仍无法由 Python 强制中断。

## 2026-09-03

### 决策：Center 扩展为双向对称扫描，Save Path 预览最多两行且不影响实际命名
- 原因：
  用户需要以同一初始焦面向上或向下执行对称扫描，并要求修复 Folder 输入框遮挡 Browse、Next 长文件名裁切的问题；已有 Center 配置、Return 安全语义和紧凑四列 Z-Scan 布局必须保留。
- 影响：
  ① 旧 `center` 仅改显示名为 `Center(Up)`，新增 `center_down` 显示为 `Center(Down)`，schema 保持 v15，不重写旧配置；旧程序不保证识别新保存的 `center_down`。两者 `Layers=N` 均为单侧层数 1–500，内部 `num_steps=2N`，实际采集 `2N+1` 层。Center(Up) 按 `z0-N·step … z0 … z0+N·step`，Center(Down) 按相反次序；仅位置计划决定次序，图像、TIFF、CSV 和坐标元数据不再次排序，同分 SML 仍取先扫描到的层。② 继续单次快照任务锚点、运动前预检全部位置，并复用原 Return 所有权、安全清理、正式最佳层 SIM9 后返程与返程失败保数合同。GUI/校验/ETA 共用两种 Center 判定；移动距离均为无返程 `3N·step`、有返程 `4N·step`，run-level 历史按 direction/Return 隔离。文件名保留 Center(Up) 的 `C`，Center(Down) 使用 `CD`，层数均为实际值。③ Z-Scan 保留 150 px、`layoutWidget(0,20,312,121)` 和四列，Direction 固定 120 px、Times New Roman 12 pt，水平间距 4 px。④ Save Path 改为标签/输入框/Browse 三列，Folder 可伸缩且最小宽度 0，Browse 固定 32 px；Next 使用 Arial 10 pt、左对齐、水平 `QSizePolicy.Ignored`，按字体宽度最多排两行，仍超长时仅第二行中间省略并保留编号/扩展名，完整路径保留 tooltip，文字/尺寸/字体变化后重新排版。⑤ Save Path 高度上限 180 px，配置列/父组/滚动内容同步增加 20 px，禁止为两行预览挤压 Z-Scan；所有静态改动仍按 `.ui → pyuic5 → main.py` 边界。本决策取代 2026-09-02 的单一 Center 显示与 72 px Direction 宽度，其它 Return、采集、异步 writer 和重建边界不变。

## 2026-09-02

### 决策：Z-Scan 新增 Center 单侧层数语义与任务级 Return，返程失败不得覆盖采集主结果
- 原因：
  原有 Up/Down 单向层扫不能直接以当前焦面为中心对称取层；成功、取消和失败后的落点又固定为末层、最佳层或当前安全位置，不便于重复任务保持同一焦面基准。用户要求保留主 GUI 四列紧凑布局，同时增加 Center 与可关闭的 Return，并明确返程异常不能牺牲已采完整数据。
- 影响：
  ① Direction 对外显示 `Up / Down / Center`，内部保持 `positive_z / negative_z / center`。Up/Down 的 `Layers` 继续表示总层数 2–1001，内部 `num_steps=Layers-1`；Center 的 `Layers=N` 表示焦面单侧层数 1–500，内部保存偶数 `num_steps=2N`，实际位置固定为 `z0-N·step … z0 … z0+N·step` 共 `2N+1` 层。首次运动前只允许快照一次任务锚点 `z0`，并用同一计划预检全部位置；非法 direction 显式报错。② schema 升至 v15，新增严格布尔字段 `z_scan.return_to_initial_z` 且默认 `true`；旧配置迁移默认开启，历史 `return_to_start_on_cancel` 删除且不映射。③ Return ON 时，stage-only、Test autofocus、raw Z-stack 与正式 autofocus 的成功/取消/失败路径均在 camera disarm、DAQ 全低及必要的正式 RO/曝光恢复后 best-effort 回 `z0`；返程不受已置位 stop event 阻止。正式 autofocus 必须先在最佳层完成最终 SIM9，再清理并返程。Return OFF 时 stage-only/raw 停末层，autofocus 停最佳层。④ `ZReturnOutcome` 挂接扫描结果、Z-stack partial/terminal result 与正式 `AcquisitionBatch.metadata["z_scan"]`；返程失败发 `z_scan_return_failed`，但完整 TIFF/SIM9 仍继续保存、重建和发布，原 complete/cancelled/failed 主状态不变。⑤ 文件名 Center token 为 `C`，层数使用实际 `2N+1`；ETA 中 Center 无返程移动距离为 `3N·step`、有返程为 `4N·step`；run-level timing history 按 direction/Return 隔离，旧记录视为 Return OFF，per-step 样本仍复用。⑥ 主 GUI 继续保留 150 px、`layoutWidget(0,20,312,121)` 与四列横排，仅 Direction 最大宽度由 50 px 放宽到 72 px，并在 Enable 右侧静态增加默认勾选的 Return。本决策取代 2026-08-24 中“Direction 固定 50 px、所有 Layers 都是总层数、schema v14”的对应部分，也取代 2026-08-22 中“正常/取消始终停末层、最佳层或当前位置”的落点约定；三态采集分派、异步 writer 与单平面重建边界保持不变。

## 2026-08-25

### 决策：SIM9 inter-frame gap 改由 DCAM 原始 timing 计算并固定加 500 µs，50 ms 仅作异常回退
- 原因：
  Hamamatsu DCAM 对 external-level trigger 的正式条件是：`Ti=Tx+Tb`；当 `Tx<Tc` 时同时要求 `Tb>Tc-Tx` 与 `Tb>=MinTB`，否则只要求 `Tb>=MinTB`。旧实现把 `TIMING_READOUTTIME + TIMING_MINTRIGGERBLANKING + 1 ms` 相加，未使用 `TIMING_CYCLICTRIGGERPERIOD`，会重复保守计时；旧的“推荐值达到或超过 50 ms 时强制压回 50 ms”又可能反向截短真实硬件下界。用户要求对每组 ROI/曝光读取三项原始 timing，计算理论最低 gap 后增加固定工程余量，并确认余量取 `500 µs`。
- 影响：
  正式相机配置在 ROI、曝光、位深、readout speed 与 external-level 触发属性生效后读取 `TIMING_READOUTTIME`、`TIMING_CYCLICTRIGGERPERIOD`、`TIMING_MINTRIGGERBLANKING`。`READOUTTIME` 必须有效并记录/显示，但不进入 gap 加法；整数微秒理论值按 `ceil(MinTB)`，以及 `Tx<Tc` 时用 `floor((Tc-Tx)×1e6)+1` 表达严格大于，再取最大值并加固定 `500 µs`。三项任一缺失或非法时不做部分推断，回退 `50_000 µs`并发非模态 warning；其它合法 recommendation 不设 50 ms 上限。本规则明确取代 2026-05-11“≥50 ms 仍使用 50 ms”的旧决策。runtime timing 只允许在设备、实际 ROI、曝光、位深、触发模式完整签名匹配时复用，断开/重连清空；preview timing 不得用于正式摘要/估时。配置 schema 不升级，原始和派生 timing 不持久化；现有波形布局和末帧 trailing gap 保持不变。`500 µs` 是否足以覆盖相机、R11 FINISH/READY 与整套 SIM 相位对齐，必须经多 ROI×1/3/5/10 ms 的 DCAM timestamp、连续压力采集与示波器/逻辑分析仪真机验收后才能作为生产安全值签收。

## 2026-08-24

### 决策：Z-Scan 功能迭代保留主 GUI 的 legacy 四列紧凑排布
- 原因：
  2026-08-22 三态功能实施曾把 Z-Scan 从原始四列横排改成 group-owned 2×2 排布；用户明确要求恢复原排布，并确认只回退空间布局、继续保留 `Layers` 与全部新功能语义。Z-Scan 的采集合同与控件空间安排彼此独立，功能扩展不应隐式改变操作者已经熟悉的控制面。
- 影响：
  主 GUI Z-Scan 固定保留 150 px 高度、`layoutWidget(0,20,312,121)`、四列 `Direction / Step (nm) / Layers / Exposure (ms)`、50/50/50/60 px 控件宽度及底部同行的 `Select Focus Plane + Test Z-Scan`。`Layers` 仍为总层数且范围 2–1001，三态 tooltip、schema v14、Z-stack、SML 自动选焦和 MCU 阻止逻辑均不回退。后续除非用户明确要求视觉改版，不得因新增 Z-Scan 功能改成 2×2、group-owned 或其他排布；仍须修改 `.ui` 后用 `pyuic5` 重生成 Python UI，并由几何回归测试锁定。

## 2026-08-22

### 决策：Z-Scan 采用“普通 SIM9 / raw Z-stack / 三相位 SML 自动选焦”三态合同，并以独立异步 series writer 保存多层数据
- 原因：
  原有 `Enable Z-Scan` 只有“采集前自动选焦”语义，无法在不破坏单平面 `(9,H,W)` 重建合同的前提下得到每个 Z 层的完整 SIM9，也没有明确区分手动 raw 与 MCU 重建链。多层 4D 数据若继续借用 `AcquisitionBatch` 或在采集线程同步写 TIFF，会放大 GUI 大数组持有、重建误入多层数据和磁盘阻塞风险。选焦侧原先又仅覆盖 488 nm，不能满足四波长机器及 638/647 双机约束。
- 影响：
  ① **三态分派为长期合同**：Enable OFF=当前位置一组普通 SIM9；Enable ON 且 Select Focus Plane OFF=仅手动 raw「SIM9帧采集」执行从当前 Z 起的 N 层完整 SIM9 Z-stack，MCU/重建入口必须在任何预览、激光、平台和设备动作前阻止；两项 ON=手动与 MCU 都先逐层采三相位积分图、按 SML 离散最大值（同分取扫描靠前层）选焦，再在最佳层采一组普通 SIM9。`Test Z-Scan` 独立于 Enable：Select OFF 只移动，Select ON 只选焦，不追加正式 SIM9。
  ② **层数与位置语义**：GUI 对外显示 `Layers`（总层数，最小 2），内部兼容 `num_steps=layers-1`；所有正式路径与 Test 都忽略持久化绝对起点，从任务执行时的平台当前 Z 计算 `current_z + sign×step×index`。Z-stack 正常结束停最后一层，自动选焦停最佳层，取消停当前安全位置。
  ③ **配置 schema v14**：新增持久化 `z_scan.select_focus_plane`；v13→v14 默认 `true` 以保持旧版 Enable 后自动选焦行为，并把旧 `start_um` 清为 `null`。主 GUI 控件仍遵 `.ui` 静态定义→pyuic5 重生成→`main.py` 运行时接线规则。
  ④ **多波长三相位 RO/DAQ**：RO 命名固定 `{wavelength}_3.5_2d_zscan3p_{5|8|14|20}ms`，图案索引为 405:`0–2`、488:`9–11`、561:`18–20`、红光:`27–29`；保留 488，新增 405/561/647，638 机器沿用 638↔647 exact-first/fallback。四档只复用 `A±/F±/G±/D±`，实际曝光 `4884/7884/13884/19884 µs`，不新增 sequence alias、不引入 48088、不发 FINISH；Z-scan 波形只触发一次 SLM，并按当前波长驱动对应激光线。
  ⑤ **数据与写盘边界**：保持 `AcquisitionBatch` 单平面合同不变，新增不持有 4D 数组的 `ZStackAcquisitionResult`。Z-stack 每层必须先得到并校验完整 `(9,H,W) uint16`，再交给有界异步 `ZStackAsyncWriter`；writer 以每层临时块按层序合并单 TIFF，预计超过阈值使用 BigTIFF，取消/失败只合并已完成层并使用 `.partial-zXofN.tif`。选焦诊断另存逐层 TIFF 与 SML CSV；诊断保存失败只告警并报告保留路径，不回滚已成功的最终 SIM9。正式采集首次移动前必须完成平台范围、相机、SLM、DAQ、所需 RO、波形与输出目录/空间预检；所有终态清理相机、DAQ，并恢复正式曝光与 RO。
  ⑥ **重建边界**：第一版不重建 Z-stack 各层；只有自动选焦后的最终普通 SIM9 继续进入现有保存/重建/决策链。
  ⑦ **真机门槛**：合入稳定主线前仍需 MetroCon 编译/烧录并枚举新增 RO，四波长/四曝光档示波器验证，三相位顺序与 SML/最佳 Z 验证，以及真实 Save Path 上的大 ROI、BigTIFF、Stop/partial、staging cleanup/timeout 验收。

## 2026-06-27

### 决策：第四路红光波长按机器可配置（638/647），取代 2026-06-22「统一迁移为 638」；新增 config schema v13 与 `red_laser_nm` 机器档案
- 原因：
  现有两台 SIM 系统前三档波长相同（405/488/561），第四路红光一台真 `638 nm`、另一台真 `647 nm`，要用同一套代码控制两台。2026-06-22「红光统一迁移为 638」基于当时只有一台、红光标称 638 的前提，会把 647 不可逆压成 638——647 机器无法被真实表示（选不了 647、存不下独立 647 OTF、加载即被抹成 638）。本质问题：红光波长是「每台机器固定、机器间不同」的配置量，而非要并存的第 5 个波长（一台机同一时刻只有一种红光、接同一条 line 12）。
- 影响：
  ① **机器档案 `AppConfig.red_laser_nm`**（638/647，默认 638）表达本机红光身份；`SUPPORTED_LASERS=(405,488,561,638)` 收敛为显式默认常量，新增纯函数 `models.supported_lasers_for(red_laser_nm)` 给所有「按机器红光」的点（GUI 波长下拉、recon 下拉、validate）。`LASER_ROLE_MAP` 中 638 与 647 都映射到中性键 `laser_red_line`（物理 line 12 不变）；DAQ 角色键、`DaqLineConfig`、`DEFAULT_DAQ_LINE_INDICES` 由 `laser_638_line` 全量重命名为 `laser_red_line`。`ReconstructionConfig` 加 `otf_647_path`/`estimated_params_647_path`（与 638 并存，按机器波长取用；NA/pixel/theta 跨机共用）。
  ② **config schema v13**：`_migrate_v12_to_v13` 按 647 证据（selected==647 / 非空 laser_647_line / 非空 otf_647/estimated_params_647）推断 `red_laser_nm` 并保留 647 身份、合并历史红光线键到 `laser_red_line`、校正 `selected∈supported_lasers_for(red)`；最老错误命名 `640` 仍归一到 638。**命门**：移除 `app_config_from_dict` 在迁移链后对 `_migrate_red_laser_aliases` 的二次调用——原会把每次加载的 647 重新压回 638。validate 按机器红光校验 + `red_laser_nm∈{638,647}`。
  ③ **SLM RO / immediate 双向 fallback**（取代 2026-06-25「647 单向兼容 638 GUI 入口」）：`find_best_running_order` 与 `immediate_live_wavelength_matches` 改 638↔647 红光等价双向，优先精确匹配本机红光波长命名、缺失时 fallback 另一红光（warning 动态生成）。
  ④ **主界面运行时切换**（部署=一份配置+界面切换）：新增红光机器切换下拉 `cmb_main_red_laser`（638/647），切换复用波长变更安全流程——绝不提前写 `selected_laser_nm`，只写 `red_laser_nm`+`_apply_sim_red_laser_options`（统一 helper 纯 UI 重建）后委托 `on_sim_camera_setting_changed`（经 sync 检测 old→new）；含 stop 失败硬互锁（关光失败不切 RO）与忙碌 worker 互锁（采集/Z-Scan/DAQ 测试/连接进行中拒绝切换/Load 不部分写入）；Load 路径 stop 先于 merge、helper 先于 findData 回显。DAQ 红光控件 `.ui` 重命名 `cmb/lbl_main_daq_laser_638`→`_red`，走 pyuic5 重生成（零漂移核对）。
  ⑤ **真机/人工确认项**：两台红光 TTL 都接 line 12 需台架确认；现场 v12 已压成 638 的旧配置无法自动恢复 647 标定路径，需人工重填 `otf_647_path`/`estimated_params_647_path`；647 机 repertoire 实际 RO 命名需现场以 `list_running_orders()` 核对。
  审查：高风险（硬件/DAQ/波形/SLM），走 Codex 双循环（方案 4 轮 / 实现 1 轮 0 blocking）+ 独立 subagent review 0 blocking 双审。测试 `unittest discover` 427 OK / `pytest` 433 passed（含新增 `tests/test_red_laser_machine.py` 8 项）。

## 2026-06-26

### 决策：SIM 设置弹窗 DAQ/Recon 两页迁入主 GUI 一级模块、弹窗整体移除；DAQ 诊断测试逻辑下沉到 `sim_control/daq_testing.py`；Recon 配置跨线程下发改 queued signal（硬约束）
- 原因：
  操作者此前改 DAQ 接线/测试与 Recon 重建参数需进二级弹窗 `SimSettingsDialog` 再切 tab，现场不便；该弹窗的 Laser 页、Z-Scan 页此前已分别移除/迁出，仅剩 DAQ/Recon 两页，搬走后弹窗已空。用户要求把这两页全部迁到主界面一级界面、弹窗整体移除，并把 SIM 摘要栏+Load/Save 移到右侧新列、加宽主窗口。同时外部 codex 审查指出原 `control_wangbo/main.py` 在 recon worker 已存在时跨线程裸调 `set_reconstruction_config` 是潜在线程安全隐患（`pipeline.py` 注释明确该 setter 仅同线程用、GUI 跨线程须走 queued `slot_update_reconstruction_config`）。
- 影响：
  ① **配置唯一入口迁主 GUI**：DAQ/Recon 与已迁入的 Z-Scan 模块并列于 `grp_simConfiguration`（顺序 SLM→Z-Scan→DAQ→Recon→SIM Runtime）；SIM 摘要栏+Load/Save 移到新增右列 `grp_simSummary`；主窗口加宽 1800→2160。遵「主 GUI 控件先 `.ui` 静态定义→`pyuic5` 重生成→`main.py` 仅运行时接线」标准流程（2026-06-25 决策）。② **DAQ 测试逻辑下沉**：原 `SimSettingsDialog` 的 `_run_*_test`/`_PulseTestWorker`/结果 dataclass/常量抽到 `sim_control/daq_testing.py` 的 `DaqTestRunner`（注入共享 adapter+配置快照、worker 内不读 Qt、全路径 `set_all_low`、`camera_externally_owned` 只 disarm、选 RO 经 `exclude_indices` 排除 immediate RO 与正式采集一致），`gui.py` 重导出保 `SimControlWindow` 与既有 import 不破。后续 SIM DAQ 测试改动一律走 `daq_testing.py`，不要再写进 GUI 类。③ **弹窗移除**：删 `SimSettingsDialog` 类、`sim_settings_dialog.ui`、`ui_sim_settings_dialog.py`、`generate_ui_py.cmd`、主界面 `btn_openSimSettings` 及打开/`apply_sim_settings` 接线；`SimControlWindow`（独立 SIM 调试 GUI）保留。后续不要恢复该设置弹窗。④ **Recon 跨线程硬约束**：GUI 向常驻 recon worker 下发配置必须经 `signal_reconstruction_config_changed`(pyqtSignal)→`slot_update_reconstruction_config` 发 `ReconstructionConfig.snapshot()` 快照，**禁止跨线程裸 `set_reconstruction_config`**（与 `SimControlWindow` 既有范式一致）。⑤ **Save/Load 覆盖**：Save/Load(`apply_loaded_sim_settings_payload` 合并 sim_control payload 后回填 DAQ/Recon/Z-Scan 三模块控件 + 同步 controller + ensure recon worker)，避免配置与控件/后端状态分裂。⑥ Recon 波长下拉只切换查看/编辑哪个波长的 OTF，**绝不回写采集波长 `selected_laser_nm`**（采集波长唯一入口仍为主 GUI `cmb_sCMOS_laser`）。本决策不改 DAQ 波形/时序/RO 选择/激光安全语义（只是搬运+加 immediate RO 排除）。审查：高风险，走 Codex 双循环（方案 1 轮 / 实现 2 轮 0 blocking）+ 独立 subagent review 0 blocking 双审。

## 2026-06-25

### 决策：主 GUI 界面控件改为 `.ui` 静态定义、`main.py` 仅运行时接线（取代“纯运行期创建”）
- 原因：
  此前主 GUI（`control_wangbo` 主界面 `CellSorting`）多处控件由 `control_wangbo/main.py` 运行期编程创建（波长下拉、Z-Scan 模块、SIM Runtime 状态、Z 位置标签、SLM immediate RO 等），分散、难维护；且运行期以主窗口为父 + 绝对坐标曾引发“缩窗按钮消失”bug（同日 `btn_sim9_acquire` 静态化修复）。用户要求把主 GUI 动态控件全部改为静态组件、功能与位置不变，并确立“以后主 GUI 加控件都用静态组件”的长期规则。
- 影响：
  主 GUI 控件一律先在 `CellSorting_ui.ui` 静态定义、再 `pyuic5` 重生成 `CellSorting_ui.py`，`main.py` 只做运行时接线（信号、配置同步、带 `itemData` 的下拉填充、`view()` popup、`.ui` 不支持的布局参数如 `setColumnStretch`——pyuic5 5.15.11 的 `<string>` columnStretch 会误生成非法 `setColumnStretch(_translate(...))`，须删 `.ui` property 改运行时补）。**分阶段推进**：阶段 1（已完成）静态化波长下拉 `lb_sCMOS_laser`/`cmb_sCMOS_laser`、Z-Scan 模块 `grp_zscan`+10 控件，并清理 `setup_sim_runtime_status_widgets`/`setup_sim_z_position_widgets` 的动态死后备分支（控件已 `.ui` 静态、分支不可达）；`setup_sim_zscan_module` 由“创建+接线”改“静态存在则接线”（前置 group 检查 + `_zscan_module_wired` 接线后置位防重复 connect、`blockSignals+clear` 防重复 items）。阶段 2（**已完成** 2026-06-25）静态化 SLM 连接区 2×2：`.ui` `gridLayout_SLMConnection` 重排 device(0,0)110/connect(0,1)154/refresh(1,0)90/新增 `cmb_SLM_immediateRO`(1,1)154，`lbl_SLM_status` 移到 layout 外作 hidden 子（`grid.indexOf==-1`）；`main.py` 删 removeWidget/addWidget 重排、只补 `setColumnMinimumWidth`/`setColumnStretch`（同 `columnStretch` 不被 pyuic5 静态生成、运行时补）、`view()` popup 宽（`QComboBox.view()` 运行时对象、`.ui` 无法表达）、tooltip/信号；测试 `test_runtime_slm_immediate_ro_layout` 改名 `test_static_slm_2x2_layout_and_wiring`、删字体度量敏感的 `grp.minimumSizeHint<=288` 护栏改用 `grid.minimumSize<=288`（顺带修复该预存失败），全量 409 OK。**至此主 GUI 控件静态化全部完成**（btn_sim9 + 波长/Z-Scan + SLM）。本决策**取代** `PROJECT_MEMORY` 此前多条“纯 `control_wangbo/main.py` 运行期、不改 `.ui`/`CellSorting_ui.py`”做法（那是为避免动队友生成文件的临时约束，现因方向转变失效）。规则写入 `AGENTS.md`「关键约束」。

### 决策：多波长找样品 immediate RO 采用旧 `647` 红光命名并由 `638 nm` GUI 入口兼容
- 原因：
  现场主 GUI 和 DAQ 配置已统一把第四路红光显示/控制为 `638 nm`，但当前 R11 repertoire 内红光图片和正式 RO 仍沿用旧 `647` 文件/RO 命名。用户要求在模仿 488 immediate RO 时生成 `405/561/647` immediate RO；若只生成 `647_..._imm_*` 而不扩展 immediate-live 波长匹配，当前 `638 nm` GUI 入口会把这些 RO 当作波长不匹配而禁用。
- 影响：
  `patterns/2d_3.5.repz11` 的找样品 immediate RO 覆盖 `405/488/561/647` 四个前导波长；红光 RO 名保留 `647_3.5_2d_imm_f1..f9/_3dir` 以复用现有 repertoire 图片命名。immediate-live 波长匹配规则为：前导波长与当前选择严格相等，或当前选择为 `638` 且 RO 前导波长为旧 `647`；该兼容只对红光单向生效，`647` RO 不可用于 405/488/561。实际点灯仍走当前配置的 `LASER_ROLE_MAP[638] -> laser_638_line`。所有新增 RO 继续遵守 2026-06-24 决策：只复用既有 `A+`/`A-` Lit Pair sequence、每个图案正反相成对、不新增 sequence/image、不启用 SPI RO Selection，Python 只写 `.rep` 骨架，最终 `ACT_IMMEDIATE` activation type 必须由 MetroCon GUI 设置、编译并发送到 board。

### 决策：codex 双循环审查从“每次实质修改强制”改为按复杂度/风险分级触发
- 原因：
  用户为降低每轮响应延迟、避免简单改动也被 codex 多轮审查拖慢，要求把 codex 双循环从“对 `sim_control/`、`config/*.json`、`tests/`、波形/时序、`ui_*` 的每次实质修改都强制”放宽为“按改动风险分级——只有复杂任务才调用 codex review”。属对 2026-06-24 所立强制流程的方向性放宽。
- 影响：
  `AGENTS.md`「Codex 双循环审查工作流」节副标题由“代码修改强制流程”改为“代码修改的分级审查流程”；适用范围改为：①只有**复杂任务**（需拆解为多子任务、跨多文件/模块、含非平凡逻辑或行为变化，与“任务执行方式（并行子代理）”章节“复杂任务”界定一致）才走完整双循环；②简单/单步/低风险改动默认豁免双循环、仅走“修改后 subagent review”；③**安全阀**——涉及硬件控制（相机/SLM/DAQ）、波形/时序、安全或破坏性操作的改动即使简单也按复杂任务对待、仍走双循环（第二循环可直接升级 `/codex:adversarial-review`），复杂度拿不准时从严走双循环。原“必须走双循环”的文件覆盖面降级为“判定对象范围”。**未变**：触发主体仍限定 Claude Code；“修改后 subagent review”机制不受本次分级影响（但其与 codex 双循环“无条件叠加”的关系已由同日「codex 实现审查后免除非高风险 subagent review」决策改为“有条件去重”，详见该条）；codex 会话连续性/串行处理/承载方式等执行细则不变。本条规则文本修改本身按“文档微调＋用户显式指令”豁免 codex 双循环（已向用户说明），仅走独立 subagent review。

### 决策：codex 实现审查后免除非高风险改动的独立 subagent review（审查去重）
- 原因：
  原「Codex 双循环审查工作流」与「修改后审查机制」对同一份实现叠加双审——codex 第二循环（实现验证）审一遍、独立 subagent review 再审一遍。用户要求去掉这层重复：codex 已对“执行的修改结果”（第二循环）审查并通过后，不必再单独做独立 subagent review。
- 影响：
  `AGENTS.md`「修改后审查机制」新增去重与兜底两条、codex 节首互补条改为指向去重、「判定终止降级」条改为以实际执行的审查 blocking 为准。**去重规则**：本次改动已完成 codex 第二循环并通过时，**非高风险**改动免独立 subagent review；**高风险**改动（硬件相机/SLM/DAQ、波形/时序、安全/破坏性，判据同适用范围安全阀）即使 codex 通过**仍做一次** subagent review 双保险（经 AskUserQuestion 用户确认）。**兜底硬约束**：简单/低风险改动、文档记忆类、codex 降级不可用、仅走第一循环 等无 codex 实现审查的情形仍必做 subagent review——任何实质改动至少经一种实现审查，**绝不允许 codex 第二循环与 subagent review 两者都跳过**；两者同时执行时任一 blocking 都不算完成、冲突以更严格者为准。本条覆盖同日「分级触发」决策中“subagent review 仍对每次改动执行”的旧表述。本规则文本修改本身属文档/记忆类、豁免 codex 双循环，仅走独立 subagent review。

### 决策：Z-Scan 操作主入口迁到主 GUI、移除设置对话框 Z-Scan 页、SIM9 采集由「是否开启 Z-Scan」开关门控
- 原因：
  操作者此前需进二级设置弹窗才能配置/运行 Z-Scan，现场不便；且主 GUI「SIM9帧采集」按钮长期硬编码不做 z-scan（`z_scan_enabled=False`），与「采集前自动对焦」诉求脱节。用户要求把 Z-Scan 主功能搬到主 GUI 一级界面、对话框页整页移除，并让 Z-Scan 与 SIM9 采集联动。
- 影响：
  ① **可复用纯函数下沉**：Z-Scan「仅移动」与「完整自动对焦」核心抽到 `sim_control/z_scan_core.py` 的 `run_z_scan_stage_only` / `run_z_scan_autofocus`（共享 `preflight_z_scan_positions` 做移动前全量越界预检），供主 GUI 后台 worker 复用；正式采集 worker 的 z-scan 分支仍独立、仅共享底层 `run_z_scan`。后续 Z-Scan 相关改动优先走 `z_scan_core.py`，不要再把编排逻辑写进 GUI。② **对话框不再承载 Z-Scan**：`SimSettingsDialog` 移除 `tab_zscan` 与全部 z-scan 代码，`_sync_config_from_widgets` 不再写 `config.z_scan`（z_scan 仅由主 GUI 编辑、对话框保存时原样保留）；改 UI 仍须改 `.ui` 后 `pyuic5` 重生成。③ **主 GUI 为 Z-Scan 唯一交互入口**：`control_wangbo/main.py` 运行期编程式建 Z-Scan 模块（方向/步进 nm/步数/曝光/「是否开启」开关/「拍图」开关/「运行」按钮），后台经 `_ConnectWorker`+QThread 执行、进度经 pyqtSignal 回主线程；「运行 Z-Scan」拍图 OFF=仅移动停终点、ON=完整对焦移到最佳焦面；移动越界预检在发起任何移动前 raise。④ **SIM9 联动**：「SIM9帧采集」的 `z_scan_enabled` 改读 `z_scan.enabled`（沿用 2026-05-25 的 enabled 语义）——ON 先完整 Z-Scan 选焦面再采 9 帧、OFF 直接采。⑤ **API 约束记录**：camera/SLM 适配器 `is_connected()` 是方法、stage 的 `is_connected` 是布尔属性，z-scan 连接校验须区分调用形式。本决策不改既有 z-scan RO/波形/时序约束（5/8/14/20ms preset、488 三相位、FINISH 语义等）。

## 2026-06-24

### 决策：R11 找样品 immediate RO 的实现约束（DC 平衡成对 + 序列上限 12 + 激活类型由 MetroCon GUI 设）
- 原因：
  为“实时找样品”（相机 free-run、不发 DAQ 触发，需 SLM 持续出图让光透过 MASK）需要 immediate 激活 + 循环显示的 RO。把 `488-3.5mm-9frame-tset.repz11` 的 RO 脚本合并进 `2d_3.5.repz11` 时 MetroCon 报 `sequence number (16) out of range`，深入 SDK（`AN0028BA Introduction to the R11 System`、`QXGA Sequence Catalogue`、各序列 timing report）后厘清了 R11 repertoire 三条硬约束。
- 影响：
  ① **R11 序列上限**：序列槽 0-15，叠加 `2d_3.5.repz11` zip 内 ~20 个 orphan `.seq11`，实际加第 13 个 SEQUENCES 别名一被 RO 引用即撞上限——找样品/预览 RO 必须**复用现有 12 个别名，绝不加新序列**（与 2026-05-20 z-scan “不用 H±” 同源）。② **DC 平衡硬约束**：R11 FLC 微显示净 DC 必须=0、否则物理损坏液晶（`AN0028BA` §3.3.1.2 p.14）；`48030 Lit Pair` 的 `+`/`-` 是同一图案的正/反相（Data `b0` // `/b0`，属 “Deferred Balanced”），**必须在 RO 里成对 `(A+,n) (A-,n)`**、绝不能单独 `(A+,n)` 长期 loop；`Lit Balanced`（48088 等）是自平衡序列、可单帧，但加它会撞序列上限。③ **激活类型由 MetroCon GUI 设、编译进 `.repc`**：`.rep` 文本的 `[HWA ]`(无 h) 在官方 HWRO Example 里其实是 hardware-select（配 `RO_SELECT`、占 SPI 破坏 TRIGGER/FINISH），脚本改 `.rep` 控制不了 immediate；loop 用 `.rep` 多帧列表表达。④ **落地**：`tools/add_preview_ro.py` 只在 `.rep` 追加 RO 骨架（复用 `A+`/`A-`=48030 成对、引用现有 488 图案全局 9-17、`[HWA ]` 骨架、不加序列/图、token 间带空格 + 结尾 ` >`），用户在 MetroCon GUI 把激活类型设 immediate 后编译烧录。后续找样品/预览 RO 相关改动遵循这些约束；正式采集的 `[HWA h]`+FINISH（SPI_1/SPI_2）语义不受影响、不得引入占 SPI 的 `RO_SELECT`。

### 决策：引入 Codex 双循环审查工作流作为代码修改强制流程
- 原因：
  用户要求把“Claude 出方案 → codex 审查方案 → 改 → 循环到通过 → 执行 → codex 验证实现 → 改 → 循环到通过”的双循环固化为长期规则，且明确要求用 OpenAI 官方 Codex 插件实现。本机已通过 `npm install -g @openai/codex` 装好 PATH 版 `codex-cli 0.142.0`（复用 `~/.codex` 现有 ChatGPT 登录；正式版支持 `service_tier="priority"`，无需改 `~/.codex/config.toml`），官方 Codex 插件（marketplace `openai-codex` / plugin `codex`）`setup` 复检 `ready:true`，具备以 `/codex:rescue`（方案审查）与 `/codex:review`（实现验证）做外部交叉审查的条件。
- 影响：
  `AGENTS.md` 新增“Codex 双循环审查工作流（代码修改强制流程）”节：对 `sim_control/` 源码、`config/*.json`、`tests/`、波形/时序、重新生成的 `ui_*` 等实质性修改必须走双循环；纯记忆文件回写与文档微调可豁免双循环但不豁免 subagent review。通过判定以 codex 的 blocking 项清零为准（codex 按 blocking/non-blocking/待确认三类输出），各循环默认上限 5 轮、到限交用户裁决；codex 全程只读、所有修改由 Claude 执行；diff 审查范围限定为本次任务对照基线的改动；codex 误判可附理由申辩复审一次；用户显式授权或 codex 不可用经确认时可降级并记入摘要；stop-time review gate 默认不启用。本规则与既有“修改后审查机制”（subagent review）叠加，任一存在 blocking 都不算完成。该工作流规则本身已用 codex 跑两轮方案审查定稿（v1→18 点意见，v2→0 blocking）。
  （2026-06-24 同日细化）**codex 会话连续性**：同一任务所有审查在同一 codex 会话内（首次 `/codex:rescue --fresh`、后续每轮 `--resume`），不同任务各自 `--fresh`；第二循环主审查从 `/codex:review` 改为 `/codex:rescue --resume`（让 codex 对照它已批准的方案、基于 `git diff <基线 ref>` 审实现），`/codex:review --base` 降为可选独立复审。**限制**：本插件 `--resume` 实为 `task --resume-last`（只续“最近一次”codex 调用、不能按任务 id 寻址），故必须串行处理任务、不在同一 Claude 会话交错多任务，否则 `--resume` 会接错会话——此点由独立 subagent review 抓出（连同节内残留旧句“实现验证统一用 `/codex:review`”的自相矛盾）并已修正。（同日再细化）**承载方式**：同一任务的 codex review（不论第几轮）必须由主 agent 在主对话用 `/codex:rescue` 串行承载，**不得**用 Workflow/并行/后台 spawn 跑需要多轮续接的 codex review（会另开独立会话、`--resume-last` 接不回主线；reconstruction 验证曾误用 Workflow 跑 codex、仅因 0 blocking 单轮未暴露），并行多视角只用 Claude subagent 旁路。
  （2026-06-25 澄清）**触发主体限定为 Claude Code**：本工作流只在 Claude Code 对本工作区做实质性代码/配置修改、或产出方案时触发，由 codex 外部审查；用户直接用 Codex 或其他 AI 工具**直接**改代码时**不触发本工作流、不强制 codex 自审**（codex 自审自己的方案会丧失“外部交叉”的独立性）。原 `AGENTS.md` 标题“代码修改强制流程”与适用范围未限定主体，导致 Codex 读 `AGENTS.md` 时把双循环套到自己头上自审方案——本次在标题、节首新增“触发主体”条、适用范围三处补齐 Claude Code 主体限定予以修正。

### 决策：新增 immediate-RO 实时找样品链路，激光安全以"先确认预览再点灯 + set_line 整 port 互锁"为硬约束；采集波长唯一入口迁到主 GUI
- 原因：
  正式 SIM9 用的 `[HWA h]` RO 是外触发，实时预览（相机 free-run、不发 DAQ 触发）下 SLM 不出图、画面黑，操作者无法据图调样品位置。需要一条"用 immediate（软件激活即显示）RO + 持续开激光"的找样品链路集成进主界面，替代以前手动换 repertoire + 厂商相机软件的土办法。同时把采集波长从设置弹窗 Laser 页挪到主界面便于操作。关键硬件约束：`NIDaqAdapter.set_line()` 是**整 port0 写入**，拉高一路会把其余所有 SIM TTL 写 0，故找样品激光绝不能与正式采集/诊断波形并存。
- 影响：
  immediate RO 识别**只认硬件激活类型 `ACT_IMMEDIATE`(0x01)**（R11 `rpc.h` 枚举：IMMEDIATE=0x01/SOFTWARE=0x02/HARDWARE=0x04），`activation_type=None` fail-closed（绝不按名字猜）；正式 RO 选择 `find_best_running_order` 经 `exclude_indices` 显式排除 immediate（且须经 **worker payload** 与 `select_running_order_for_task` 两条路径都传入）。激光安全状态机长期约束：①激光只在收到 `preview_started`（真正出帧）后点亮，**绝不用早置位的 `sim_preview_active`/`controller.active` 作凭据**，未确认走两阶段 pending（`QTimer.singleShot` 捕获 token、bump-token 失配忽略、点灯前再验相机已连+下拉仍选同 RO）；②`activate_immediate_running_order` **先记 arming line 再 set_line 高**，任何失败 best-effort `set_all_low` 后清态；③`stop_immediate_live` 未激活严格 no-op（不写整 port），并在停 Live/开 SIM9/断 SLM/换波长/开设置弹窗/关窗口/异常/preview error 全部入口强制调用；④`preview_stopped` 区分 planned restart（ROI/曝光内部重启保激光 + reconfirm 看门狗）与异常停止（关激光）；⑤连接前 best-effort 冷启动 `set_all_low`。后续任何改动不得：把激光点亮凭据退回 `sim_preview_active`；在采集/诊断波形期间调 `set_line`/`set_all_low` 之外的整 port 写；恢复设置弹窗 Laser 页作为采集波长入口（采集波长唯一主入口为主 GUI `cmb_sCMOS_laser`，弹窗 Recon 波长下拉仅配 OTF、不回写 `selected_laser_nm`）。immediate RO 命名须用前导波长且不撞正式正则（如 `488_3.5_2d_live_imm`），与正式 `{wl}_{pitch}_{mode}_{exp}ms` RO 同存于 `patterns/2d_3.5.repz11`。immediate-live 运行态只作 controller/GUI 私有，不进 `AppConfig`/JSON（除非将来加 `allow_immediate_live` 配置项）。真机仍须确认 `ACT_IMMEDIATE` 选中是否即显/是否需 `R11_RpcRoActivate`/是否真不需 EXT_RUN（若需则改"一次写多路组合 mask"静态写）。

## 2026-06-22

### 决策：默认 DAQ 接线改为 `Dev1` 新线位，并将第四路红光统一迁移为 `638 nm`
- 原因：
  当前实际 Oxxius L4CC 红光通道标称为 638 nm，现场 DAQ Wiring 也已按 `Dev1/port0/line12` 连接红光数字输入；继续使用旧 `647` 命名和旧 `0/1/2/5/8/6/7/9` 线位会让 GUI、配置、波形输出、重建参数与真实硬件不一致。
- 影响：
  `config_version` 升到 v12；`DaqLineConfig` 使用 `laser_638_line`，默认线位固定为 `slm_enable=0`、`slm_trigger=1`、`slm_finish=2`、`camera_trigger=8`、`laser_405=9`、`laser_488=10`、`laser_561=11`、`laser_638=12`；`SUPPORTED_LASERS=(405,488,561,638)`，`LASER_ROLE_MAP[638]="laser_638_line"`；`ReconstructionConfig` 使用 `otf_638_path` 与 `estimated_params_638_path`。配置迁移必须把旧 `laser_640_line`/`laser_647_line`、`selected_laser_nm=640/647`、`otf_640_path`/`otf_647_path`、`estimated_params_640_path`/`estimated_params_647_path` 统一迁移到 638 字段。GUI、摘要、DAQ 测试、Recon 下拉和配置文件对外显示 `638 nm` / `Laser 638`。SLM Running Order 选择对 638 nm 优先匹配 `638` RO；若现场 repertoire 仍只有旧 `647` 命名，638 请求允许 fallback 到 `647` RO，避免未重命名文件时采集失败。

## 2026-06-16

### 决策：SIM9 GPU Wiener 重建稳定接口从 `reconstruction.sim_wiener` 迁移到 `sim_control/sim_reconstruction.py`，并改为进程内常驻"热"重建
- 原因：
  队友交付的新版 GPU 重建（`reconstruction/` 下 4 个 .py）把 `reconstruction/sim_wiener.py` 变成 import 即执行整段重建、含硬编码 `F:\` 路径的计时 demo，不能再作为库被 pipeline import。同时实测显示"第一次调用慢、第二次快"，根因是进程级一次性 GPU 预热（CUDA context、cuFFT plan 按 shape+dtype 缓存、cuSOLVER、PyTorch caching-allocator、torch/EMD import），这些缓存在进程内跨调用、跨新建 reconstructor 实例都保留，仅进程退出丢失。项目流程是"捕获一个细胞→拍9帧→重建一次→等下一个细胞"，若每次新起进程或每次新建实例就只能拿冷速度；只要重建跑在常驻 GUI 进程并复用同一引擎实例，启动后只有第一个细胞冷、其余皆热。
- 影响：
  新增 `sim_control/sim_reconstruction.py` 作为项目内**唯一**依赖重建引擎私有方法的集成层，只 import 引擎模块 `sim_wiener_gpu_emdapp_batchInGroup_batchBetGroup`、绝不 import demo `sim_wiener.py`；`_load_backend` 幂等并校验后端 API。`WarmSIMReconstructor` 进程内常驻、跨细胞复用同一 `InMemorySIMWienerReconstructor`（自复刻引擎流程、不调引擎 `reconstruct()`、不写 `.mat`、内存注入 `(9,H,W) uint16`），保留 cuFFT plan/allocator/网格缓存，自动按首帧形状预热；`ReconstructionWorker` 持有该热实例，并改为**先 emit 结果再异步落盘**（有界单 writer 线程；落盘失败非致命，只经 `signal_reconstruction_saved` 通知，不回滚已下发结果），避免磁盘 I/O 拖慢决策回传。新增 saved-params 快路径（~45ms）与 estimate 路径（~287ms）双路可切换，`saved_params_fallback=fail|estimate`。`reconstruction/*.py` 由本项目侧保持不修改（引擎为队友交付，PROJECT_MEMORY 旧"保持不改"表述更新为"队友更新版、本项目侧不改"）。后续 SIM 重建相关改动一律走 `sim_control/sim_reconstruction.py`，不要恢复从 `reconstruction.sim_wiener` import 稳定接口。

### 决策：重建配置升 schema v11，生产默认 saved-params 但仓库默认 estimate（仿真优先），缺 `.mat` 不静默降级
- 原因：
  saved-params（~45ms）依赖固定 SLM Running Order + 光路 + 每波长标定 `.mat`，是真实实验现场的快路径；estimate（~287ms）稳健、无需标定，适合仿真/开发/标定/质量复核。两条路径速度差是实时分选的关键，需可配置切换。但"仿真优先"是项目硬约束：仓库默认配置必须无 `.mat` 也能启动与重建。
- 影响：
  `ReconstructionConfig` 新增 `use_saved_params`/`saved_params_fallback`/`estimated_params_{405,488,561,647}_path`/`save_reconstruction_output`/`async_save_reconstruction_output`/`save_queue_maxsize`，`config_version` 10→11，`_migrate_v10_to_v11` setdefault 新字段且旧配置无任何 `estimated_params_*_path` 时强制 `use_saved_params=false`（升级不破坏重建）。`validate_app_config` 在 `use_saved_params=true` 且所选波长 `.mat` 缺失/不存在时报错并阻止正式采集（不静默回退）。仓库 `config/sim_control_config.json` 默认 `use_saved_params=false`；现场生产档为单独的 `config/sim_control_config.production.example.json`（saved+fail），用法见 `docs/reconstruction_saved_params.md`。后续如调整默认值或迁移逻辑，必须同时维持"仓库/仿真默认可无 `.mat` 启动"这一约束。

## 2026-06-11

### 决策：preview stop(wait=True) 弃用 processEvents 泵循环，改为 worker 侧 threading.Event 等待 + generation 代数过滤
- 原因：
  此前 `SimPreviewController.stop(wait=True)` 用 `QCoreApplication.processEvents(ExcludeUserInputEvents)` 循环等待 worker 的 `preview_stopped` queued 信号，本质是 GUI 线程内的事件循环重入，只是"缓解"而非根除（外部 Codex 审查 #8 持续标记）。直接换成 threading.Event 等待会引入新竞态：等待返回后调用方立即重启预览时，上一轮迟到的 `preview_stopped` 会把新一轮 active 状态错误清零。
- 影响：
  `SimPreviewWorker` 新增 `_stopped_event`（slot_start 的 finally 先 emit stopped 再 set，保证等待方醒来时信号已入队）与 `_generation` 代数（slot_start 入口捕获为局部变量，盖在 started/stopped payload 上）；controller `start()` 时代数 +1 经 `prepare_for_start(generation)` 写入，`_handle_worker_status` 丢弃携带旧代数的陈旧信号、对外转发前剥掉 `generation` 键（外部 payload 合同不变，`control_wangbo/main.py` 订阅者无需改动）。`stop(wait=True)` 改为 `wait_until_stopped(2.0)` + 本地收尾。约束：worker 状态信号必须只经 `_handle_worker_status` 过滤后转发，不得恢复 worker→外部的直连；新增预览状态 payload 键时注意 `generation` 为 controller 内部键，外部不可依赖。

### 决策：诊断测试与硬件按钮全面 worker 化 + stop_event 全链路贯通；DCAM 硬件时间戳作为新增字段而非替换
- 原因：
  Codex 审查 #1/#6 持续指出：Z-Scan 仅位移台测试、相机触发/激光脉冲测试无取消检查点，standalone GUI 的 Initialize Camera / Program Patterns 仍在 GUI 线程同步调用可阻塞数秒的 DCAM/SLM 操作。#24 指出 `read_frame_sequence` 返回的时间戳是软件消费时刻 `time.time()`，不能代表曝光时刻，但直接替换会破坏现有合同。
- 影响：
  `pulse_line`（protocol/真实/仿真三处）增加可选 `stop_event`，`adapters._interruptible_sleep` 在 `stop_event=None` 时退化为单次 sleep（行为零变化），提供时分片倒计时、取消即提前拉低；`_run_zscan_stage_only_test`/`_run_camera_trigger_test`/`_run_laser_pulse_test` 增加取消检查点；`SimControlWindow._initialize_camera`/`_program_patterns` 改 `_PulseTestWorker` 模式（GUI 线程快照配置，worker 不读 Qt 控件）。DCAM 路径优先 `buf_getframe` 一次取像素 + `DCAMBUF_FRAME.timestamp`，经新方法 `get_last_hardware_timestamps()` 暴露（缺方法/缺字段/整组全 0 均置 None），返回值软件时间戳语义不变。约束：今后新增诊断测试一律走 `_PulseTestWorker` 模式，不得在 GUI 线程同步调用硬件；取消语义统一为"stop_event 置位 → 检查点抛错/提前返回 → worker 静默吞异常 → finally 安全收尾（DAQ 拉低/回起始层）"。

### 决策：配置 schema 升到 v10——Ti2 SDK 路径配置化，并加 config_version 写盘防御
- 原因：
  Ti2 ZDrive 的 DLL / SDK wrapper 路径此前由 `Ti2ZStageAdapter` 内部硬编码推导，与 AGENTS.md「SDK 定位不要硬编码，优先走配置」不一致；而 `Ti2ZStageAdapter` 构造函数早已支持 `dll_path`/`sdk_module_path` 参数，缺的只是配置接线。另外 `models.AppConfig.config_version` 默认值（8）与 `config_store.CURRENT_CONFIG_VERSION`（9）长期不一致：新建默认配置写盘会标过期版本号、每次加载重跑迁移，未来任何非幂等迁移会误作用于「全新默认配置」。
- 影响：
  `BackendConfig` 新增 `ti2_dll_path`/`ti2_sdk_module_path`（默认空串=沿用 adapter 内部默认推导，保证默认行为不变），`adapter_factory.create_stage_adapter_for_backend` 以「路径 or None」透传；schema 升 v10，`_migrate_v9_to_v10` 对旧配置 `setdefault` 两个空串键（幂等、不覆盖用户已填）。`models.AppConfig.config_version` 默认改 10 并与 `CURRENT_CONFIG_VERSION` 钉死一致（`test_legacy_sim_config_migration` 覆盖），`app_config_to_dict` 写盘前强制 `config_version=CURRENT_CONFIG_VERSION` 作为第二层防御。后续新增 schema 字段仍须同时升 `CURRENT_CONFIG_VERSION`、加迁移函数并同步 `models` 默认值。

### 决策：HardwareError 抽到 `sim_control/errors.py`，真实与仿真适配器共用
- 原因：
  仿真适配器需要与真实适配器抛同一种硬件错误类型，让「SLM/相机未连接被拒」等回归在仿真模式下也能被测出，并让 preview/controller 的 `except HardwareError` 分支在仿真与真实两种模式走同一路径。但若让仿真层直接 `from .adapters import HardwareError`，会使仿真路径反向依赖 1700+ 行的真实适配器模块（连带其 ctypes / SDK import 副作用）。
- 影响：
  `HardwareError(RuntimeError)` 定义移到 `sim_control/errors.py`；`adapters.py` 改为 import 并 re-export（既有 `from sim_control.adapters import HardwareError` 调用点不破）。仿真适配器统一从 `errors` 抛 `HardwareError`；`SimulatedCameraAdapter`/`SimulatedSlmAdapter` 新增 `strict_connection`（默认 False 保持自动连接便利，True 时未连接抛 HardwareError，供测试验证拒绝语义）。`HardwareError` 继承 `RuntimeError`，既有 `except RuntimeError` / `assertRaises(RuntimeError)` 仍命中。约束：`read_frame_sequence` 的取消信号仍须是裸 `RuntimeError("Acquisition cancelled.")`，由 `acquisition_core` 归一化为 `AcquisitionCancelled`，不得改成 `HardwareError`，否则破坏取消语义。

## 2026-06-10

### 决策：slm_enable guard 以 R11 tHWAT 规格为准固定为 ≥1 ms，首帧黑帧归因于 [HWA h] RO 的 EXT_RUN 硬件激活窗口
- 原因：
  DAQ 页 SIM 采集测试出现第一帧黑帧、九图案错位一帧（3+3+2）。SDK 文档闭环显示：repertoire 内全部 RO 声明 `[HWA h]`，只在 EXT_RUN（`slm_enable_line`/SPI_0）拉高后激活（PD0011CA p.16）；软件 `R11_RpcRoActivate` 后 EXT_RUN 未拉高时系统仍在 Maintenance 黑屏（AN0027AD §3.26，状态 0x54 MHW）；EXT_RUN 拉高到 Active Mode 需要 tHWAT=5~500 µs（PD0011CA Table 7-1）。旧 `slm_enable_guard_us=50` 使首个 slm_trigger 落在激活窗口内被丢弃。另据 sequence timing report，TRIGGER 后 tTSS≈3.5 µs 启动 sequence、1-bit Lit Pair 的 `illumStart≈270.19 µs` 图案才点亮，FINISH-loop 架构下无需额外 trigger lead。
- 影响：
  `TimingConfig.slm_enable_guard_us` 默认与推荐值定为 1000 µs（tHWAT 上限 2 倍）；配置 schema 升到 v9，迁移把 <1000 的旧值抬到 1000（用户可事后手动调低）；`waveform.build()/build_z_scan()` 对 guard≤500 µs 发告警而不硬拦截。`R11_RpcRoGetActivationState` 纳入 `_R11CommLib` 绑定与 `KopinSlmAdapter`，采集链路 activate 后上报 `slm_activation_state` 事件，DAQ 页新增「SLM激活时序」诊断测试；R11CommLib 无逐帧时间戳/计数查询，逐帧真实时序验证依赖 sequence timing report、READY/SPO_0 + 示波器与相机 DCAM 时间戳。后续调整 SIM/z-scan 波形时序时不得把 guard 降回 ≤500 µs，除非重新做硬件时序决策。

## 2026-05-25

### 决策：Z-Scan Display ETA 拆分为仅位移与位移+采图两种测试口径
- 原因：
  单一 `estimated_scan_time_ms` 容易把“仅位移台移动”测试和“位移台 + 每层采图”测试混为一谈；真实 stage-only 测试总耗时不包含每层 DAQ/曝光/相机采图，因此用采图口径估算会明显高估。用户要求 Display 同时展示两个明确口径，并让各自与对应测试弹窗的真实总耗时校准。
- 影响：
  Z-Scan 历史记录在兼容旧 step 记录的基础上新增 `record_type="run"` 的分模块 run-summary，记录固定开销、起始定位、按 scan gap 的层间移动、回第一层、采图非移动耗时、最佳焦面移动和 TIFF 写盘耗时。Display 显示 `预估总用时(仅位移)` 与 `预估总用时(位移+采图)`；主界面摘要字段改为 `estimated_move_only_time_ms` 和 `estimated_move_capture_time_ms`。仅位移 ETA 对齐“位移台移动”测试弹窗总耗时；位移+采图 ETA 对齐“位移台 + 每层采图”测试弹窗总耗时。

### 决策：Z-Scan ETA 使用持久化测试历史，正式取消不再回起始层
- 原因：
  固定 25 ms/层的 Z-Scan ETA 只随层数变化，无法反映不同 scan gap 对 Ti2 ZDrive 实际移动耗时的影响；用户需要在测试某组层扫间隔和步数后，把每步耗时沉淀为后续估算依据。同时，正式 SIM 采集取消时自动回起点会引入额外 Z 轴移动和不确定状态，用户要求删除该配置项，并在不开启 Z-Scan 时直接使用当前 Z 轴位置采集 SIM9。
- 影响：
  Z-Scan 测试耗时持久化到 `data/z_scan_timing_history.jsonl`，该运行数据不入 Git；Display ETA 优先使用相同 `scan_gap_nm` 且曝光 preset 匹配的完整 cycle 历史，其次使用相同 gap 的移动中位数，再用已有 gap 做距离模型，无历史时回退默认模型。配置 schema 升到 v8，并删除 `ZScanConfig.return_to_start_on_cancel` 与设置 GUI 中的 `Return to start on cancel`。正式 `run_z_scan()` 遇到取消只传播取消并依赖清理路径保持 DAQ 全低，不再移动回起点；测试模式完成后仍可保留回第一层的安全行为。`z_scan.enabled=False` 时正式 SIM9 不调用 Z-stage 或 `run_z_scan()`，直接在当前 Z 轴位置执行 9 帧采集。

## 2026-05-22

### 决策：SIM9 正式采集 raw stack 与 GUI 状态信号分离
- 原因：
  正式 SIM9 采集得到的 `(9, H, W)` `numpy.uint16` 栈可能接近百 MB，GUI 状态更新只需要 task id、shape、dtype 和 metadata。继续让 GUI 状态槽接收 `AcquisitionBatch` 会让界面层接触并可能暂存大数组，边界不清，也增加后续误加拷贝、预览提取或同步写盘的风险。
- 影响：
  `signal_acquisition_ready(AcquisitionBatch)` 保留为 raw 数据通道，只连接重建、保存或分析 worker；新增 `signal_acquisition_summary_ready(dict)` 作为 GUI 状态通道，payload 固定为 `task_id`、`stack_shape`、`stack_dtype`、`metadata`。controller 的 stop_event 清理也挂到 summary 信号，避免 controller 清理回调接收 raw stack。后续 GUI 状态功能不得通过 raw batch 中转，也不得为了状态显示复制或序列化 stack。

### 决策：SIM 重建配置改为默认启用，并由设置弹窗 Recon 页管理用户级参数与输出 TIFF
- 原因：
  GPU Wiener 重建已经接入 pipeline，后续真实采集流程需要操作者在 GUI 中配置当前波长 OTF、background、Wiener、NA、pixel size 和输出路径，避免继续手改 JSON 或依赖硬编码路径。`device`、`dtype`、`theta_ratio`、`recon_group_batch` 属于算法/运行时调试参数，日常采集暴露这些项容易误改，因此保持内部默认。
- 影响：
  `config/sim_control_config.json` schema 升到 v6，`ReconstructionConfig.enabled` 默认改为 `true`，新增 `output_path`。`SimSettingsDialog` 新增 `Recon` 页，波长与 Laser 页共用 `selected_laser_nm`，保存时要求当前波长 OTF 已配置。`ReconstructionWorker` 在 GPU Wiener 成功后若 `output_path` 非空，会保存 `float32` reconstruction TIFF；写盘失败视为重建失败，不回退占位均值。后续无 OTF 的仿真或 payload 测试需要显式关闭/补齐重建配置，真实使用前需要为各波长填写标定文件路径。

### 决策：SIM 重建输出统一使用目录语义并默认保存到 `data/reconstruction`
- 原因：
  真实采集会重复产生重建 TIFF，固定单文件路径容易覆盖且与用户“保存路径为文件夹”的操作习惯不一致。将 `ReconstructionConfig.output_path` 统一解释为输出目录，可以让 Recon 页只选择文件夹，并由 worker 自动生成含日期时间的文件名，减少误操作。
- 影响：
  `config/sim_control_config.json` schema 升到 v7，`ReconstructionConfig.output_path` 字段名保留但语义改为输出目录，默认 `data/reconstruction`，相对目录统一按项目根目录解析而不是按进程当前工作目录解析。v6->v7 迁移会把空值补成默认目录、把旧 `.tif/.tiff` 文件路径迁移为父目录；新配置校验不接受 `.tif/.tiff` 作为输出路径。`ReconstructionWorker` 写盘文件名固定为 `sim_reconstruction_YYYYMMDD_HHMMSS.tif`。运行时重建 TIFF、测试采集数据等大文件放在 `data/` 下并默认不入版本管理。

## 2026-05-21

### 决策：SIM9 GPU Wiener 重建通过安全内存接口接入 pipeline，release/sort 暂不自动回传
- 原因：
  师兄完成的 GPU Wiener 重建算法原始入口是带硬编码路径和磁盘 I/O 的脚本，不适合由 GUI 或采集 pipeline 直接 import。当前主流程需要把 SIM 9 帧采集得到的 `(9, H, W)` `numpy.uint16` 栈从内存交给重建算法，同时保持 GUI 在未安装 `torch/scipy` 或未配置 OTF 时仍可启动，并避免真实采集路径回退到不可追踪的占位结果。
- 影响：
  对外稳定入口为 `reconstruction.sim_wiener.reconstruct_sim9_stack()`；`sim_wiener_gpu_emdapp_batchInGroup_batchBetGroup.py`、`emd.py`、`emd_fast_torch.py` 作为算法后端保持不改。`config/sim_control_config.json` schema 升到 v5，新增 `reconstruction` 段，默认关闭；启用时必须配置当前波长 OTF。`ReconstructionWorker` 在启用时调用 GPU Wiener，失败即标记重建失败且不回退占位均值；未启用时保留原占位均值以维持仿真和基础流程。独立 SIM GUI 与集成主界面保存 `sim_last_reconstruction_result`；当前不触发 `signal_isTarget(7, ...)`，后续 release/sort 需等目标细胞判据或分类模型明确后再接入。

### 决策：Z-Scan 的 `num_steps` 表示 ZDrive 移动次数，界面层扫间隔以 nm 输入
- 原因：
  用户在真实操作语义中把“层扫步数”理解为位移台移动次数，而不是最终图像层数。因此 `num_steps=10`、`step_um=0.3` 应表示从起始层开始移动 10 次，总位移 `3.0 μm`，并采集起始层加移动后层共 11 张图。GUI 侧以 nm 设置 scan gap 更符合小步长调焦习惯，且 10 nm 单步调整比 0.001 μm/0.1 μm 混合显示更直观。
- 影响：
  内部配置字段继续保留 `step_um` 和 `num_steps` 以兼容 v4 配置，不新增 schema 版本；UI 读写时执行 `nm ↔ μm` 转换。`scan_positions()` 返回 `num_steps + 1` 个位置，Z-Scan 预览、Test B stack/focus curve 校验、主界面摘要和预计用时均按图像层数 `num_steps + 1` 计算。后续代码中看到 `ZScanConfig.num_steps` 时应按“移动次数”理解，而不是图像层数。

## 2026-05-20

### 决策：SIM9 正式采集前增加基于 Ti2 ZDrive 的单帧三相位 Z-Scan 自动对焦
- 原因：
  微流控捕获细胞后 Z 位置存在抖动，直接执行 SIM9 会出现失焦采集。SLM 路径无法提供传统宽场均匀照明，因此 Z-Scan 采用 488 nm 单方向三相位条纹在同一次相机曝光内依次播放，让三相位平均效应在相机积分期间形成近似均匀照明，同时每个 Z 位置只产生 1 张图以减少时延。
- 影响：
  `patterns/2d_3.5.repz11` 是正式 SIM9 与 Z-Scan 共享的 repertoire；新增 `488_3.5_2d_zscan3p_{5,8,14,20}ms` RO 后运行时不再为 Z-Scan 重新烧录单独 `.repz11`。Z-Scan RO 使用 `[HWA h]` 与 `t.wait(20)`，不使用 `{f ...}` FINISH 循环；对应 DAQ 波形不拉 `slm_finish_line`，只要求 `slm_enable_line` 先行 guard 后同步输出 `slm_trigger_line`、`camera_trigger_line` 和 `laser_488_line`，其中 camera/488 高电平持续时间使用 preset 对应实际执行时间 `4884/7884/13884/19884 us`。Z-Scan sequence alias 固定为 5ms=`A±/48030 500us`、8ms=`F±/48037 1ms`、14ms=`G±/48038 2ms`、20ms=`D±/48039 3ms`；不要把 3ms sequence 放到 `H±`，否则 R11 编译/烧录会报 `sequence number (16) out of range`。正式 SIM9 的 FINISH-controlled RO 与 9 帧波形逻辑保持不变。

## 2026-05-13

### 决策：每次项目修改后必须使用独立 subagent review
- 原因：
  项目涉及 GUI、硬件适配、采集时序、配置迁移和长期记忆文件，单一 agent 在实现后容易遗漏验收标准、未满足项或需要人工/真机确认的边界。把独立 subagent review 固定为修改后的必经步骤，可以让后续每轮改动都留下更清晰的证据链和风险清单。
- 影响：
  后续任何代码、配置、文档或工作流修改完成后，主 agent 都应调用独立 subagent 审查本次改动。审查结果必须明确列出：已满足的项目标准或用户要求及证据、未满足的标准或要求及原因、需要用户人工确认、真机确认或额外业务判断的事项。主 agent 在最终回复前应处理可立即修复的问题，并把无法自动处理的事项反馈给用户。若当前工具环境无法启动独立 subagent，主 agent 必须先说明原因并请求用户确认，不得静默用自审替代。

## 2026-05-11

### 决策：SIM 正式采集的 inter frame gap 默认 50ms，仅允许更短的相机计算值覆盖
- 原因：
  Hamamatsu 相机按 ROI 和传输接口返回的推荐读出间隔可用于缩短采集周期，但大于等于 50ms 的推荐值不应放慢默认 SIM9 时序；同时 DAQ 设置弹窗不再向用户暴露该参数，避免人工设置与真实相机运行时能力冲突。
- 影响：
  `TimingConfig.inter_frame_gap_us` 默认值为 `50_000 us`；正式采集和 worker 相机配置路径统一通过有效 gap 规则处理：`recommended_inter_frame_gap_us < 50_000` 时使用推荐值，否则使用 `50_000`。主界面 SIM 参数摘要只读显示最终使用的 Timing 参数；后续修改采集时序时应保留该 50ms 默认策略，除非重新做硬件时序决策。

### 决策：使用 `dev` 作为大改动开发分支，并用 detached stable worktree 运行远程稳定版
- 原因：
  当前远程 `origin/main` 是确认可运行的稳定版本，而本地存在较大的未提交开发改动。将开发线固定到 `dev`，并额外保留 detached `origin/main` 的 stable worktree，可以避免在同一目录里反复切换稳定版和开发版，降低误操作风险。
- 影响：
  `main` / `origin/main` 只作为稳定主线；`dev` / `origin/dev` 用于当前和后续大改动开发；`E:\Intelligent_SR\SIM_AutoSystem-stable` 只用于运行远程稳定版、真机对照和回退参考，不在其中开发或提交。大改动合入流程为 `dev` 本地验证 -> push `origin/dev` -> GitHub PR -> merge `origin/main` -> stable worktree 更新到最新 `origin/main`。

## 2026-05-07

### 决策：AI 工具项目说明统一以 `AGENTS.md` 为唯一权威入口
- 原因：
  `CLAUDE.md` 和 `AGENTS.md` 同时维护项目说明会导致 Claude Code、Codex、Cursor、Cline 等工具读到不同的路径、硬件边界和工作规则；统一到单一主指令文件可以避免双源漂移。
- 影响：
  `AGENTS.md` 负责保存稳定的项目说明、长期规则、架构边界、硬件约束和跨对话记忆规则。`CLAUDE.md` 仅保留 Claude Code 兼容薄壳，并通过 `@AGENTS.md` 引用主文件。后续任何 AI 工具需要修改项目说明时只修改 `AGENTS.md`；当前状态和最近更新仍写入 `PROJECT_MEMORY.md`，关键长期决策仍写入本文件。

### 决策：SIM9 采集回到 NI USB-6423 单 DAQ 路线，不再使用 PXIe-7857R / NI-RIO
- 原因：
  项目计划已变更，当前目标只需要通过 USB-6423 采集卡完成 SIM 9 帧图像采集流程；继续维护 PXIe-7857R Python Host、NI-RIO bitfile 诊断和 LabVIEW rebuild 链路会增加无必要的配置面、依赖和硬件联调成本。
- 影响：
  当前代码回退到 `7241893` 的 USB-6423-only 基线，并移除未跟踪的 PXIe-7857R / NI-RIO / LabVIEW rebuild 相关模块、文档和测试。后续 SIM 采集控制只围绕 USB-6423 波形输出、SLM Running Order、相机触发和激光 TTL 同步推进；不要恢复 `daq_backend`、`pxie7857r`、`rio_lines`、`nifpga`、`NIRioDaqAdapter` 或 NI-RIO bitfile preflight 入口。

## 2026-04-26

### 决策：正式 SIM 采集使用预烧录 SLM Running Order，并由主界面共享单个 R11 adapter
- 原因：
  R11 WinUSB 设备不应被 `CellSorting` 主界面和 `SimSettingsDialog` 重复打开；预烧录 `.repz11` 已包含所需 `405/488/561/647 × 1/10/50ms × normal/_ang0` RO，正式采集只需按波长与曝光桶选择非 `_ang0`、`3.5/2d` RO。
- 影响：
  `SimSettingsDialog` 不再管理 SLM 连接或 pattern 文件；`control_wangbo` 主界面负责连接 SLM 并共享 `SimAcquisitionController.slm_adapter`。正式 SIM 采集在 SLM 未连接时阻止并提示，连接后选择 RO 并在采集路径中 activate。

### 决策：RO 循环行为依赖 `.repz11` 内部 FINISH-controlled loop，而不是 SDK 运行时循环模式
- 原因：
  本地 repertoire 中 RO 使用 `[HWA h]`、`t.wait(20)` 和 `{f ...}` 结构，表示硬件触发后循环执行帧组直到收到 SPI_2 / FINISH；启用 SPI 线的 RO Selection 替代功能会占用 TRIGGER/FINISH，破坏当前 DAQ 线位语义。
- 影响：
  保持 `slm_trigger_line` 对应 SPI_1 / TRIGGER，`slm_finish_line` 对应 SPI_2 / FINISH。`1ms RO + 3ms camera exposure` 的预期行为是曝光窗口内重复 RO 直到 FINISH，但仍需真机示波器或图像结果验证。

## 2026-04-23

### 决策：跨对话记忆采用仓库内文档，而不是依赖聊天历史
- 原因：
  大模型本身不提供稳定的项目级永久记忆；将记忆落到仓库文件中，才能被版本控制、审阅和持续更新。
- 影响：
  后续新对话应优先读取 `AGENTS.md`、`PROJECT_MEMORY.md` 和本文件；当项目状态或重要决策变化时，需要在会话结束前回写这些文档。

### 决策：跨对话记忆采用“结构化方案”，即 `PROJECT_MEMORY.md` + `decision_log.md`
- 原因：
  只用单一记忆文件容易把当前状态、长期约束和历史决策混在一起；过重的自动化记忆方案维护成本高，不适合当前阶段。
- 影响：
  `PROJECT_MEMORY.md` 用于保存“当前真相”，本文件用于保存“为什么这么做”，二者配合支撑跨对话延续。

### 决策：`control_wangbo/` 默认保持只读，新的 SIM 侧开发集中在 `sim_control/` 或仓库根目录新增模块
- 原因：
  `control_wangbo/` 属于队友遗留微流控控制代码，默认保持稳定更利于后续联调与责任边界控制。
- 影响：
  除非用户明确要求，否则不修改 `control_wangbo/`；涉及 SIM 集成的新工作优先在 `sim_control/` 或新顶层模块中完成。

### 决策：SIM 侧统一使用仓库根目录 `.venv` 作为当前主环境
- 原因：
  统一环境有助于减少依赖漂移、路径分叉和运行时不一致问题。
- 影响：
  `PyQt5`、`numpy`、`nidaqmx` 及后续 SDK 绑定等依赖均应集中安装在根目录 `.venv`，不再依赖 `control_wangbo/.venv`。

### 决策：近期联调目标固定为“微流控捕获 -> SIM 9 帧采集 -> `(9, H, W)` `numpy.uint16` 栈 -> 重建/分析 -> 决策回传”
- 原因：
  先明确一条最小可用的端到端链路，能够避免多模块并行发散，便于后续按接口推进。
- 影响：
  后续设计、实现和验证工作应优先围绕这条链路展开，尤其是 9 帧采集输出和决策回传接口。

### 决策：新对话的默认启动范围固定为记忆文件三件套，再按任务补读相关实现
- 原因：
  只依赖即时聊天历史不稳定，而一上来就扫描整个仓库成本高、噪声大。先读取 `AGENTS.md`、`PROJECT_MEMORY.md` 和决策日志，可以稳定恢复项目主上下文；之后再按任务读取具体模块，实现成本与效果更平衡。
- 影响：
  后续每次新对话都应先完成这三个文件的读取；如果用户请求涉及具体模块、配置或故障，再补读相关代码、配置、测试和必要设计文档，而不是默认全仓库扫描。

### 决策：只要本次会话修改了项目，结束前必须同步更新 `PROJECT_MEMORY.md`
- 原因：
  如果代码变了但项目记忆不更新，跨对话记忆很快会失真；把回写义务固定下来，才能让项目记忆持续可用。
- 影响：
  后续每次发生项目修改时，至少更新 `PROJECT_MEMORY.md` 的“最近更新”部分；如果修改影响项目状态、约束、接口、依赖、硬件接入或待办，也要同步更新对应章节。长期决策变化时再额外更新本决策日志。

### 决策：NI USB-6423 在项目内固定采用 `0/1/2/5/8/6/7/9` 线位，并将第四路红光统一命名为 `647`（已由 2026-06-22 决策取代）
- 原因：
  当前实际接线已明确为 `slm_enable=0`、`slm_trigger=1`、`slm_finish=2`、`camera_trigger=5`、`405=8`、`488=6`、`561=7`、`647=9`；继续保留原先连续 `0..7` 的默认映射和 `640` 命名会造成 GUI 默认值、配置文件和真实硬件之间的偏差。
- 影响：
  `sim_control` 默认配置、GUI 默认回退、波形相关测试和摘要输出均以该映射为准；项目内公共配置 schema 使用 `laser_647_line` 与 `selected_laser_nm=647`，但加载旧 `laser_640_line` / `640` 配置时需要自动迁移以保持兼容。
