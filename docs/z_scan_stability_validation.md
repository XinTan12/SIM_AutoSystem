# Z-Scan 到位检查与往返焦点验证

最初核查发现旧代码仅依赖同步移动返回，随后加入了连续稳定窗口。2026-09-11 按用户确认方案，正式采集改为拍前、拍后单次到位检查，采集期间持续记录位置。所有结果均是 SDK Z 位置回读，不能独立证明机械或光学稳定。

## 正式采集：拍前／采集中／拍后（2026-09-11）

适用于 Enable Z-Scan 开启时的逐层 SIM9、选焦预扫单帧及最佳焦面 SIM9。选焦仍每层 1 帧；Enable 关闭的普通 SIM9 不访问 Z 轴。

- 同步 SDK 移动成功返回后立即发起新查询，误差绝对值 ≤10 nm 即允许拍摄，否则按查询开始时刻安排 1 ms 目标周期。没有额外首查等待或连续稳定窗口，移动返回后 2000 ms 仍未通过则停止。
- 拍摄前启用唯一回读线程，持续覆盖相机 arm、DAQ 播放和收帧；有效超差只记录，不中止本层。记录 DAQ 调用起止和收帧返回时间，不能把软件调用边界当作真实 TTL 或曝光边沿。
- 完整取得并校验本层 1／9 帧后，以校验结束为拍后检查起点，重新发起查询；开始于此前的在途查询不能通过拍后检查。拍后同样单次 ≤10 nm、目标 1 ms、2000 ms 超时。
- 拍后通过、reader 暂停、记录提交后才下一次移动。SDK 错误、非法/越界回读、样本容量或保存错误停止；已完整取得的图像不因拍后失败或取消而丢失。失败的最终 SIM9 通过仅保存通道保全，不作为正常成功数据触发重建或决策。
- 全任务独占设备生命周期；运动及单位转换仅在 reader 暂停且无在途调用时执行。最佳面保持获选层实测坐标，在正式 RO/曝光恢复后定位。Return 忽略用户取消及已知保存失败，但必须等在途 SDK 调用/reader 收尾，仍检查到位并独立记录。
- GUI 强制位置刷新同样服从设备占用并使用缓存；关闭窗口时异步等待采集、reader、Return 和报告终态，不能在 GUI 线程等待 SDK。

schema v18 新增 `z_scan.acquisition_position_check`：`position_tolerance_um=0.01`、`poll_interval_ms=1.0`、`timeout_ms=2000.0`。旧 `z_scan.stability`、观察字段和其它自定义配置保留，但不覆盖新正式采集检查。

正式位置报告始终写在本次图像目录的 `z_position_records/时间_任务ID/`，与 Test 报告分开，也不依赖是否保存选焦诊断图像：

| 文件 | 内容 |
|---|---|
| `run.json` | 配置、时钟/SDK换算、任务结果、关联图像、写入及未保存结果；raw Z-stack 终态含 Return，其它流程的 Return 见 `records.jsonl` |
| `records.jsonl` | 每层、最佳面及Return的完整记录，拍前/拍后结果和采集中统计 |
| `captures.csv` | 每个位置一行，移动耗时、查询次数/通过误差、采集中超差次数/峰峰值及图像状态 |
| `samples.csv` | 每次查询一行，原始计数、µm/误差、阶段、起止/耗时/实际间隔和是否参与检查 |
| `unaccepted_records.jsonl` | 仅异常时尽力保留未进入正式写入队列的记录，仍报告未接受/保存失败 |

writer 使用有界队列；轮询期间只记录内存，完整记录在 reader 暂停后提交。每记录最多 100000 条样本，超限明确失败而不静默截断；未接受的记录和已接受未写完的记录都必须在报告中体现。TIFF 与 GUI 仅保留摘要、记录ID及报告路径。拍中最大误差/峰峰值描述已有采样，无有效样本时为空；`stability.status=not_measured`，不把单次到位或图像完整写成持续稳定通过。

记录中的 `image_path_status=requested` 表示预留图像路径，不代表文件已保存。`run.json` 内 raw Z-stack 终态结果的 `actual_image_outputs` 记录实际发布路径（包括失败时的 partial TIFF）；选焦诊断使用顶层 `focus_image_outputs` 及其保存状态；最终 SIM9 的失败保图路径位于 `save.saved_image_paths`。Return 和未开启保存的选焦单帧不伪造图像路径。报告或保图超时后继续保持任务占用，直到写入线程真正结束，不能在文件仍写入时允许关闭设备或启动下一任务。

## Test Z-Scan：移动全程位置测试

Test 使用 Direction、Step、Layers、Return，不受 Enable、Select Focus Plane 或选焦曝光预设影响。测试只需要 Z 轴；不启动相机采集、SLM 播放或激光。

1. 程序停止预览与找样品照明，确认软件控制的照明已关闭，与正式采集、DAQ 测试、连接任务及其它 Z 操作互斥。后台记录一次初始 Z，运动前预检全部目标及 Return。
2. 每步先取得有效的移动前基准回读，再由原 worker 同步发出移动命令，唯一采样线程持续读取 SDK Z 位置。覆盖定位首层、各次层间移动及 Return。
3. 收到 SDK 成功返回通知后，立即发起新的首次到位检查，不添加固定等待，也不等待移动中查询的下一节拍。移动期间、跨返回边界及成功通知前的背景查询仅保留轨迹，不能放行下一步；已有 DataGet 尚未结束时，须等其返回后再发起新查询，保持单个采样调用。线程调度、通知处理和在途查询收尾仍可能使实际首查延迟大于零，报告按 perf_counter 实测记录。
4. 单次有效回读与目标的绝对误差 ≤10 nm 即通过，结束采样并进入下一次运动，不再要求 11 次／10 ms 连续合格，也不执行观察阶段。首查不合格则按查询开始时刻安排后续 1 ms 目标周期。SDK 返回后 2000 ms 仍未通过，记录本层到位失败并停止后续扫描；超过截止时间才返回的读数不能判为通过。
5. SDK 错误、无效读数、越界、保存失败或 Cancel 同样停止后续扫描，保留已读数据。同步调用不可强制中断；必须等调用结束、采样线程退出才能 Return、断开或完成任务。Return 不受已置位的 Cancel 或保存失败阻止，但仍需有效基准和量程检查，并采用相同的立即首查及单次到位规则，结果独立记录。

Ti2 测试专用 session 独占普通操作与设备生命周期。厂商 `new_mic_sdk2.h` 明确允许其它线程在 `MIC_DataSet` 期间调用 `MIC_DataGet`；Test 并发区只允许一个原始 DataSet 和一个原始 DataGet。所有目标的设备单位转换（包括 Return）及换算系数核验在测试采样前完成；采样期间只在 Python 中换算单位。正式采集使用另一受控 session，运动时暂停 reader；手动 Z 仍用普通串行接口。

状态显示于 Z-Scan 标题旁，`F` 表示已发现的不合格层数。结束状态区分任务、位置合格与保存结果，详情与报告路径放在 tooltip；Return 失败/未执行优先提示。关窗口先请求取消，待 SDK、采样、Return 和报告处理完成后才关闭共享硬件。

每步总时长包括移动前查询、SDK 调用、返回后的到位检查，以及必要的线程收尾和层间队列提交。移动期间采样与 SDK 调用重叠，不能重复相加；单次到位通过后不添加人为停留。每步 100000 条样本上限防止 SDK 长期阻塞造成无限内存增长；达到上限明确失败、停止采样并等待 SDK，不静默丢数据后继续。

## 参数与时钟

Test 固定使用下列有效标准；正式采集使用上节的独立 `acquisition_position_check` 配置：

```json
{
  "mode": "single_read_after_return",
  "position_tolerance_um": 0.01,
  "first_query_delay_ms": 0.0,
  "poll_interval_ms": 1.0,
  "timeout_ms": 2000.0,
  "timeout_action": "stop",
  "observation_enabled": false
}
```

- 误差绝对值 ≤10 nm，包含恰好 ±10 nm 的边界；只需一次合格，不衡量持续稳定或峰峰值。
- 首次有效检查必须是确认 SDK 成功返回后开始的新查询；不添加固定等待。`first_query_delay_ms=0.0` 表示请求的额外等待为零，不保证实际查询在返回瞬间开始。后续按查询开始时刻调度 1 ms 目标周期，扣除读取耗时；错过时刻不补造样本，也不密集补发。报告记录实际首查延迟、查询开始间隔和调用耗时。
- 2000 ms 是同步移动成功返回后的检查期限，不是硬件移动超时。
- `z_scan.test_observation_ms` 自 v17 引入，在当前 v18 中保留兼容，本测试不再使用该字段。

当前 schema 为 v18，保留旧稳定配置以兼容历史设置。旧配置或 `lastConfiguration.json` 中的 50 nm / 100 ms / 10 ms 不影响 Test，也不覆盖新增的正式采集检查字段。Test 界面入口及核心使用同一份专用设置，报告通过 `effective_position_check` 留档，`requested_stability` 保留旧稳定配置快照。更新程序后须重新启动 GUI。

短时计时统一采用 `time.perf_counter()`。2026-09-10 本机 Python 3.12.10 的 `time.get_clock_info('perf_counter')` 报告实现 `QueryPerformanceCounter()`、分辨率 `1e-7 s = 0.0001 ms = 100 ns`；原 `monotonic` 为 `GetTickCount64()`、15.625 ms。每份新报告记录运行时实际时钟信息。计时分辨率不等于实际查询间隔、SDK 刷新率或机械精度，不能由此保证 1 ms 采样。

正式采集当前顺序以上节为准；拍前、拍后都采用单次到位规则。Return 失败不覆盖已采得数据；先尝试相机 disarm 与 DAQ 全低，再等待在途 Z 回读结束并返程。没有加入未经测量的回差补偿。历史 25 ms 估计和 ETA 不控制停留时间，Test 不写正式采集耗时历史。

## 测试报告 v3

每次独占创建 `F:\SIM_AutoSystem\data\test_captures\z_stability_tests\时间_任务ID\`，不使用主界面 Save Path、不占 SIM TIFF 编号、不覆盖或改写旧报告。

- `run.json`：格式 v3、原请求/实际单次到位参数、时钟来源与分辨率、SDK/仿真来源、设备单位换算参数、锚点、目标网格、任务/位置/Return/保存结果。
- `steps.csv`：每步及返程一行，记录请求/回读位置、步长、分项时间、首次有效检查的实际开始延迟、检查次数、通过查询序号、通过时误差及实际查询时序统计。
- `samples.csv`：每次查询一行，包含移动前、命令期间、返回后及可能的返回后过早背景查询阶段、原始设备读数、换算后 µm、误差 nm、查询起止/耗时/间隔、`position_check_attempted`（是否实际执行到位检查）、`eligible_for_position_check`（检查读数有效且可参与判定），以及相对移动命令开始的 ms（移动前可为负）。阶段按实际 SDK 时刻划分；SDK 底层已返回但封装尚未发布成功时的背景回读，不能事后改算为检查尝试。
- `records.jsonl`：每步完整或中断记录，`trajectory.samples` 保存完整回读，`position_check` 保存单次到位结果；`events` 与 `timing_metrics` 保存分项事件和耗时。各部分引用的样本不会在 CSV 重复写入。
- `error_curve.png`：层间耗时、通过时误差及代表步骤的完整回读，以移动命令开始为零点，标出 SDK 返回、首次有效检查和通过时刻。首查最早允许时刻与 SDK 返回时刻重合，不再画额外 0.5 ms 等待区间。新模式不显示稳定窗口或观察图；绘图可保留分段极值，CSV 保留每条回读。

| 字段 | 含义 |
|---|---|
| `move_ms` | SDK 调用返回 − 调用开始，包含失败尝试；不是纯机械运动时间 |
| `first_in_tolerance_ms` | 首条目标 ±10 nm 内回读返回 − 调用开始 |
| `position_check.first_query_delay_ms` | 首次到位检查尝试的查询开始 − SDK 成功返回，单位 ms；首条错误或无效尝试也记录，不能用有效参数中的 0.0 覆盖实测延迟 |
| `position_check.query_count` / `passed_query_index` | 实际检查尝试次数（包含错误或无效尝试，不含背景回读）/ 通过查询序号（从 1 开始） |
| `position_check.passed_error_nm` | 通过查询的回读 − 目标位置，单位 nm |
| `settling_after_first_arrival_ms` / `confirmation_window_ms` | 新模式未测量，为 null；旧报告原含义不变 |
| `post_return_wait_ms` | 单次到位检查通过 − SDK 成功返回 |
| `ready_ms` | 单次到位检查通过 − 调用开始 |

新模式的 `stability` 和 `observation` 标为 `not_measured`，合格标志、稳定时间、观察期漂移和峰峰值均为空；不能把未测量写为零或“稳定已保持”。首条移动后回读已到位时标记未捕获到位瞬间；零请求位移命令保留记录，但不纳入实际位移耗时统计。首次轨迹到位可能早于 SDK 返回，不能代替返回后新查询的到位确认。

旧 `move_start_monotonic_s` / `move_complete_monotonic_s` 仍表示 SDK 调用开始/成功返回；`events.sdk_returned_monotonic_s` 也记录失败返回。新时间基准明确为 perf_counter，不能与旧报告的 monotonic 原点混算。

轮询只记录本步内存数据，独立 writer 在层间通过有界队列保存及绘图。初始化失败不移动，后台保存错误停止下一步，保留已刷出内容并明确未保存记录。`save_status="saved"` 只说明保存完成；`status="complete"` 只说明网格走完，仍需检查 `failed_steps` 和 Return。阻塞磁盘或文件系统可能留下 partial，界面必须报告保存未完成。

SDK 回读未必是每次查询新产生的独立传感器数据。[Python 官方说明](https://docs.python.org/3.12/library/time.html#time.sleep)指出系统调度可能使实际休眠超过请求值。因此先检查实际查询间隔和延迟，再解释位置过程；测试不能独立证明物镜机械精度达到 10 nm。

## 先核对已有 TIFF

此前会话无法访问原目录 `E:\SIM-Microfluidics\NanKai\data\20260908`，尚未验证四份 beads 数据。工具只读 TIFF 页描述，不读像素，不改源文件：

```powershell
.\.venv\Scripts\python.exe -B tools\audit_z_stack_metadata.py "<488-C.tif>" "<488-CD.tif>" "<561-C.tif>" "<561-CD.tif>" --output-dir "<新的报告目录>"
```

不指定输出目录时仅显示摘要；指定时输出 JSON、逐层 CSV 及配对比较 CSV，拒绝覆盖既有报告。工具检查每层帧索引 0–8、层顺序、目标/回读间距、扫描范围及同坐标下上下扫的回读差。旧文件缺少的信息标记为 unknown，不根据文件名或范围中点制造任务锚点与任务完成状态。

61 层、100 nm Center 扫描应覆盖任务锚点 ±3 µm；下扫保留采集顺序，比较时必须按 Z 坐标对齐，并先检查两次的目标网格是否相同。若不是同一网格，先排查任务初始焦面/Return，再分析峰位。

新 raw Z-stack 每页含轻量 `z_diagnostics`：移动起止时间与耗时、拍前/拍后检查摘要、采集中统计、任务锚点、方向、步长、实际波形和可用 DCAM 时间戳。高频样本只在位置报告中保存，不随 GUI 状态事件发送。没有曝光的失败层不伪造图像；完整取得但拍后失败的层仍保存在 partial TIFF。新 Return 检查摘要位于 `return_outcome.position_check`，旧报告的 `return_outcome.stability` 含义不变。

时间字段严格区分：

- `timestamp` / `timestamp_kind=layer_submission_utc`：整层完成后的提交时刻，同层 9 页共用。
- `frame_software_timestamps_s`：软件消费帧的时刻，不是曝光触发时刻。
- `frame_hardware_timestamps_s`：SDK 支持时的相机时间戳；不可用时为 null。
- `daq_call_*_monotonic_s`：应用进入/离开 DAQ 播放调用的时刻，包含任务准备/完成轮询，不是真正 TTL 边沿时间。
- `move_*_monotonic_s` 和稳定样本时刻：新报告为同一进程的 perf_counter，可与同基准 DAQ 调用时刻比较；不可与旧 monotonic 原点、UTC 或相机自身时钟相减。

## 真机对照顺序

1. 无样品、激光源关闭，先在小范围运行位置测试，确认量程、方向、取消与 Return。再设 100 nm、Center 单侧 30 层，执行 Center(Up)/Center(Down) 各至少三轮；建议 Return ON，每轮仍核对实际初始 Z，一次按钮点击执行一个方向的一轮。
2. 按同一请求 Z 对齐不同方向的报告，比较回读误差、步长、SDK 调用耗时、首次有效检查的实际延迟、通过查询次数及返程结果。核查有效首查等待参数为 0.0、首查确实开始于 SDK 成功返回后、实际首查延迟及后续查询间隔，并检查 DataGet 是否读到中间位置。比较并发回读对 SDK 移动耗时的影响；本模式没有持续稳定/漂移测量，不能把缺少快速变化直接解释为没有机械振动。
3. 新正式采集先做小范围测试，核对拍前/拍后均使用新查询、采集期间回读不中断、实际查询间隔及对相机/DAQ耗时的影响。再固定 beads 视野、物镜、ROI、50 ms 曝光、100 nm 步距与 61 层，Enable ON、Select Focus Plane OFF，按相同锚点交替采 C/CD 至少三轮，比较拍中回读超差与图像焦点/FWHM的关系。
4. 每组先运行 TIFF 元数据审计，再按真实坐标比较同一 beads 的峰位和分别拟合的轴向 FWHM；每层必须按 9 帧分组，不先合并未对齐曲线。若 SDK 回读全通过但影像仍有方向差，需要独立位移/光学参考确认。固定峰位平移本身不会改变单条曲线 FWHM。

## 软件验证记录（2026-09-11，正式采集位置监测）

- 最终全量命令：`.venv\Scripts\python.exe -m pytest tests/ -q --tb=short -p no:cacheprovider`，结果 **837 passed、492 subtests passed、5 failed**（28.45 秒）。5 项与历史基线一致：DAQ Refresh 文案、Recon 参数宽度、窗口最小宽度、footer 高度、SLM Refresh 宽度。本次没有修改这些无关布局；不将全量结果表述为全部通过。
- 新增实际线程模型的 14 项采集集成测试全部通过，覆盖四方向、零位移首层、拍中超差继续、拍后新查询、超时/收齐图像后取消的保图、选焦单帧/最佳面/Return，以及 SDK 阻塞期间取消、迟报 SDK 错误和 disarm 报错的安全收尾。monitor 专项另覆盖边界、阶段交叉、慢查询、截止后回读与样本容量；writer/GUI/config 回归包含保存失败、线程终态、图像关联和异步关闭。
- 独立交叉审查覆盖本次实际修改的 core/session/monitor、writer/controller、GUI/config/UI、测试及记忆文档。实现阶段发现的取消错误分类、相机 disarm 异常后的 DAQ 置低、保图排队/收尾、图像路径和 GUI 状态事件问题均已修复复核；最终无遗留 blocking 或 non-blocking。各专项测试组合有交集，不累计为唯一测试数。
- `.ui` 修改前重新生成零漂移，修改后生成 Python UI 完全一致，静态变化仅 Enable/Select Focus 两处说明；Test 说明和行为保持不变。`compileall` 与相对本轮基线的新增行空白检查通过。Codex 直接实施，不触发 Claude 双循环，未降级独立审查。
- 全部为仿真测试，没有连接设备、移动物镜或开启激光。需重启 GUI 后按上面的真机对照顺序验证实际查询间隔、SDK 回读更新、采集时序影响，以及阻塞时取消/Return/关闭行为。单次到位通过不证明持续机械稳定。

## 软件验证记录（2026-09-11，取消首查等待）

- 本轮仅取消 Test 的固定首查等待，保留返回后新发起查询、实际检查尝试标记、≤10 nm 边界、后续 1 ms 目标周期、2 秒超时停止和资源收尾顺序。这里的新查询不等同于新的硬件传感器数据。
- Test核心、writer、主GUI Z-Scan与摘要四文件定向回归：**114 passed、59 subtests**。正式门控、共享检查及设备session三文件回归：**48 passed、80 subtests**；两组共 **162 passed、139 subtests**。使用项目 `.venv`，pytest参数 `-q -p no:cacheprovider --tb=short`，GUI环境为 `QT_QPA_PLATFORM=windows`、`QT_FONT_DPI=96`。
- 确定性测试验证首查无0.5ms或1ms隐式等待、合格即推进、失败后1ms重查、背景回读/跨返回查询不放行；core→writer测试验证有效等待参数为0而实际首查延迟仍如实记录，并保留历史0.5ms v3报告兼容测试。
- 绝对路径pyuic5修改前后重生成均一致，生成代码仅3处tooltip变化；compileall、差异与新增行空白检查通过。独立实施审查 **1轮、0 blocking、0遗留non-blocking**，无降级；本次由Codex直接实施，不触发Claude双循环。
- 本轮改动采用定向回归，未重复全量；下方全量结果为对应日期的历史记录。本轮测试仅使用仿真，未操作真实硬件。
- 真机尚需重启 GUI 后小范围复测，比较实际首查延迟、通过次数、总就绪时间和 Return；不预设首查必然通过或实际延迟为零。下方 2026-09-10 验证记录保留当时的 0.5 ms 历史规则，不作为当前首查延时要求。

## 软件验证记录（2026-09-10，单次到位模式）

- 核心与共享门控：**63 passed、96 subtests**；writer：**22 passed、3 subtests**；GUI/摘要：**52 passed、33 subtests**。正式门控/层扫相关 **89 passed、108 subtests**，adapter/配置兼容 **72 passed、136 subtests**。不同测试组合包含部分相同测试，不将这些数字相加作为唯一用例数。
- 最终全量：`.venv\Scripts\python.exe -m pytest tests/ -q -p no:cacheprovider --tb=short`，`QT_QPA_PLATFORM=windows`、`QT_FONT_DPI=96`，**778 passed、478 subtests、5 failed**。失败与改动前一致：DAQ Refresh 文案、Recon 参数宽度、窗口最小宽度、footer 高度、SLM Refresh 宽度，未修改这些无关布局。
- 仿真覆盖 ±10nm 边界、单次通过即结束、未通过重查、提前唤醒、慢查询、跨SDK返回、0.5ms内背景读数、晚于2秒返回的合格读数拒绝通过、超时停止、取消/SDK/保存失败及Return。同一真实 Python 线程模型中验证阻塞 DataGet 遇 Cancel 后必须等待查询结束，再返程和关闭 session。
- 审查发现的 wrapper postlude 背景查询事后误计为门控的问题已修复：`position_check_attempted` 保留运行时尝试事实，背景读数虽按raw时刻属于post_return也不计检查；独立延迟封装反例确认首查/次数/通过序号正确，CSV保留完整轨迹。
- 独立采用 `SimulatedZStageAdapter` 和 perf_counter 跑四种方向各61层及Return，每轮62条记录均完成，全部首查不早于SDK返回后0.5ms，未产生观察等待。该时间验证来自仿真，不是物镜真实运动测试。
- `.ui` 修改前后绝对路径重生成一致，本轮仅3处tooltip改变；compileall、git diff --check与基线新增行检查通过。v3合成图已目检，不显示稳定窗口或观察图，未测稳定指标为空。
- 独立实施审查与修复复核：**0 blocking、0 遗留 non-blocking**。Codex直接实施，不触发Claude双循环，未降级审查，全部测试使用默认执行权限且无真实硬件操作。需重启GUI，再由实验者按上述小范围顺序核实实际SDK首查延迟、查询间隔及返回结果。

## 软件验证记录（2026-09-10，全程回读 v2 历史）

- 聚焦核心/共享门控：58 passed、97 subtests；adapter/历史工具：31 passed、8 subtests；writer：18 passed；GUI/summary/正式采集门控：60 passed、30 subtests；配置文件独立复核：27 passed、128 subtests。
- 全量命令：`python -m pytest tests/ -q -p no:cacheprovider --tb=short`，采用项目 `.venv`、`QT_QPA_PLATFORM=windows` 和 `QT_FONT_DPI=96`。最终 **769 passed、476 subtests、5 failed**；仍是此前的 DAQ Refresh、Recon 宽度、窗口最小宽度、footer 高度及 SLM Refresh 宽度，未新增功能失败。因 Windows 临时目录 ACL，经自动批准在沙箱外运行仿真测试。
- 仿真覆盖在途稳定成熟、返回后的新查询、超差重算、raw SDK 边界重建、取消/SDK错误等待与Return、持续坏基准阻止返程、采样上限、完整轨迹保存和保存失败。异常路径曾产生负首次到位时间的问题已修复，独立SDK错误复现及取消回归均确认事件不早于真实调用开始。
- `.ui` 修改前重生成零漂移，修改后仅三处tooltip差异，再生成完全一致；compileall与diff检查通过。61层及Return的合成报告图已目检，图中数据只验证报告展示，不是实测硬件结果。
- 独立全链路审查及修复复核：**0 blocking、0 遗留 non-blocking**。直接由Codex实施，不触发Claude的外部双循环；未降级审查、未操作真实硬件。真实SDK刷新率、1ms实际间隔、并发回读对移动时间的影响与机械/光学精度仍按前述真机步骤验收。

## 软件验证记录（2026-09-08）

- 相关 10 个测试文件聚焦复验：**210 passed、291 subtests passed**，覆盖边界、慢查询、漂移、超时继续、取消、SDK/保存/Return 错误以及 GUI 互斥和正式采集门控。
- 全量 pytest：**733 passed、465 subtests passed、5 failed**；失败仍是此前已有的 DAQ Refresh 文案、Recon 宽度、窗口最小宽度、footer 高度和 SLM Refresh 宽度，未出现新增失败。Qt 几何验证使用 `QT_QPA_PLATFORM=windows`、`QT_FONT_DPI=96`；其它 DPI 下仍需目检。
- `compileall`、`.ui` 重新生成一致性及本轮差异检查通过。独立子代理实施审查与建议修复复核为 **0 blocking、0 遗留 non-blocking**。
- 独立审查另用项目 `SimulatedZStageAdapter` 和虚拟时钟验证四方向各 61 层、100 nm、观察 1000 ms、Return ON：各得到 62 条含返程记录、62,682 个采样，均成功返程。
- 无硬件的核心→真实报告 writer→GUI 宿主联验：3 层中向第 2 层注入 14 nm 漂移，正确记录 1 层不合格并完成返程；4 条记录、4,044 条采样保存成功，误差图与状态显示已目检。这些模拟数据只验证软件判定与保存流程。

本次软件实现和仿真测试不代替上述真机采集；没有自动连接设备、移动平台或点亮激光。
