# 微流控 SIM9 连续采集与实机验收

## 连拍与时间

普通微流控 SIM9 选择 5 组时，一次相机预备、一次 NI 有限波形、连续采 45 帧，按采集顺序写入同一个 45 页 TIFF（组 1 的 9 页到组 5 的 9 页）。组间不重新预备相机，不重启 SLM 或另发一段波形；整批成功后一次发布 TIFF 并提交一个编号。允许使用有效的 2 的幂缩放 ROI 来控制原始图像总量（上限 512 MiB）；NI 有限波形另有 1 亿采样点与 512 MiB 上限。组数为 1 保留原路径；不用于 FLM、Z-Scan 或 MCU。

同一波形内每个相机触发周期相同，包括 9→10、18→19、27→28、36→37；保护时间均匀进入每个周期，不额外拉长组间隔。若实际构建的周期为 T，首末相机触发间隔是 44T；完整耗时还包括预备、首帧等待、尾段收尾、读帧和写盘。例：若最终 T 为 12 ms，45 个触发首末相差 528 ms（仅示例，不是实机测量）。等距电气触发并不能证明每组光学相位正确，亦不能保证实际曝光中心恰好等距。

Kopin R11 AN0028BA p.25 §3.3.3.2 描述正式 RO 的序列循环。PD0011CA pp.26–27 在不同示例测试条件下分别给出 tIFGT、tROWR 各 1 µs **典型值**，没有可代替实测的最大值；不能把两者或首轮启动延迟互相替代。SPO0 仅可帮助区分 maintenance/active 状态，不是光学相位就绪信号。实机发波形前要求读到 `0x54 MHW`（等待硬件触发）；这不是换轮反馈。

## 实机放行

实机连续模式允许在已知 F180 正式档案及其兼容、精确匹配的板载 RO 上，不做台架验收直接运行实验性多组连拍。确认界面警告后，仍然是一次相机预备、一段等节拍 NI 有限波形、一次发布 TIFF。编排取 1000 µs 最低工程保护、现有 DCAM 要求、Lit Pair 模型及保护时间中的较严约束；有效实测证书可进一步提高保护。1000 µs 不是实测 tROWR 上限。无验证时，TIFF 标记 `unverified_wrap`，不证明光学相位顺序或每次换轮真实就绪。DAQ、相机、激光原有联锁继续生效。

如需实证光学顺序，可以选择独立暗态验收。本机可选证书为 `systems/microfluidics/config/sim9_wrap_qualification.local.json`，默认不存在，应用不会自动创建。不要根据手册典型值或仿真生成证书。

1. 停止预览和当前任务，关闭 Live Laser；由现场仪器负责人按实验室规程关闭物理快门、核对真实 AOTF 和正式激光处于安全暗态。先用 **SIM Configuration → 配置 → 导出 SIM9 回卷验收信息…** 选择写入目录。导出会只读回查 SLM 板号、微码、板载 RO 清单，并保存 JSON 和 18 / 45 触发参考 CSV。CSV 是默认 10 ms 试验设置推算的边沿参考，不会实际输出，不能当作证据。
2. 按接线记录把示波器接到 SLM 的 EXT_RUN、TRIGGER、FINISH，并布置能分辨条纹方向和相位的独立光学测量。正式激光继续保持关闭，仅使用现场获准的受控探测照明；使用空间分辨的验证相机，或能区分各相位的探测方法，不用整束平均功率、SPO0 或示波器上的 TTL 冒充相位证据。到 **SIM Configuration → DAQ → SLM wrap dark waveform (not qualification) → Test**，现场确认暗态和独立监测后，先发 18 个触发看 9→10，随后选择 45 个触发，检查所有换组和整个 1→9 光学相位顺序。此测试真正发一段 SLM 波形，只动 SLM 的三路数字线；相机触发和所有激光门控保持关闭，BLK 为配置的关光电压，不写 TIFF、不用文件编号、不生成证书。每次需现场重新确认。
3. 固定同一烧录 F180 程序、RO、波形参数与接线，重复验收。以本帧 FINISH 上升沿为零点（参考曝光窗结束点；参考窗起点在同帧 TRIGGER 后 300 µs），记录下一次 TRIGGER 在何间隔才能可靠接收并开始正确的光学相位 1。以示波器实测的安全间隔为准，记录最慢值和不确定度；若只验证了一个保守间隔，就用实测的这个安全间隔加裕量，不用界面输入的 10 ms 或计划值当实测。看不到实际光学相位、看不到 45 条正确序列，或不能保证现场暗态时，不签发验收。
4. 将现场原始记录保存为文件。在项目根目录按本文末尾的离线打包命令，把上下文、原始记录和实测间隔安装为本机测量证明。结果仍绑定具体板卡、微码、RO、曝光和线位；板载名称/索引不能证明烧录二进制，需人工核对档案，任何换板、微码、重刷或条件改变后重新验收。资格文件和原始证据不得提交 Git。完成后回普通 SIM9 选 2 组或更多即可验证；未完成之前选 1 组仍可照常拍摄。

只读取证据字段时，在授权的维护环境中对已连接的 SLM 使用 `sim_control.slm_repertoire.read_slm_repertoire(slm)`，再把结果传给 `sim_control.slm_wrap_qualification.slm_wrap_profile_sha256(profile)`。板卡三项身份直接取自 `slm.read_wrap_hardware_identity()`；不要为取字段扫描激活类型或选择/激活 RO。对已加载的正式配置，使用 `slm_wrap_daq_sha256(config.daq)`；实际曝光及波形参数取正式任务快照，须与现场示波记录一一对应。对本地正式 F180 档案同样用 `Get-FileHash -Algorithm SHA256` 并转小写，不把本地档案摘要说成板载二进制回读。

| 字段 | 填写内容 |
| --- | --- |
| `schema_version` | 整数 `1` |
| `program_attestation` | 确认当前烧录 F180 程序与采得的波形一致后，填 `verified_loaded_f180_program_matches_captured_trace` |
| `profile_sha256` / `daq_sha256` | 项目 `slm_wrap_profile_sha256(profile)` / `slm_wrap_daq_sha256(daq_config)` 的小写摘要，分别使用只读板载 profile 和当前 DAQ 映射 |
| `trigger_polarity` | `{"slm_trigger":"active_high","slm_finish":"active_high"}` |
| `archive_sha256` | 当前正式 F180 档案 `patterns/patterns_mf_f180/<2d_radius>.repz11` 的原文件 SHA-256（小写）；项目同时核对该档案与板载索引清单。 |
| `observed_45_ordered_frames` / `verified_wrap_phase1` | 只有独立证据证实全部 45 帧顺序和各换组首相位后，两项才填写 JSON 布尔值 `true`。 |
| `ro_index` / `ro_name` | 板载正式 RO 的整数索引及精确名称 |
| `exposure_us` / `sample_rate_hz` | 对应测量的正整数曝光时间（µs）及采样率（Hz） |
| `edge_pulse_us` / `slm_enable_guard_us` | 测试与正式波形使用的实际边沿脉宽与 SLM 激活保护时间，均为正整数 µs。 |
| `slm_identity` | `serial_number`（正整数）、`microcode_version`、`microcode_timestamp`（非空字符串）；只读接口 `KopinSlmAdapter.read_wrap_hardware_identity()` |
| `artifact` / `trace_sha256` | 同目录原始文件名（不是路径）及文件小写 SHA-256 |
| `measured_max_us` / `safety_margin_us` | 正的实测最慢时间及不少于 100 µs 的裕量，单位 µs，均为有限数；程序向上取整两者之和，最大支持 1,000,000 µs |


### 离线打包

在项目根目录运行下列命令（尖括号为现场实测和文件路径，不是默认值）。先检查 dry run 输出；只在三项证明均已人工核对时加 `--write` 安装。不覆盖已有证书或同名证据，不会接触硬件，也不替代人工核验。

```powershell
.\.venv\Scripts\python.exe -m tools.sim9_wrap_qualify --context <已导出的上下文JSON> --trace <原始证据文件> --measured-max-us <实测最大值> --margin-us <实测裕量> --attest-loaded-program --attest-45-ordered --attest-wrap-phase1
```
