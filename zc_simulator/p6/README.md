# P6 单卡多 die 功能仿真

本目录承接内部本地实验的 P6 设计与后续实现，不用于 QEMU 上游贡献。

Git 迁移、P6 前基线标签与可复现构建记录见 [Git 维护与版本基线](Git维护与版本基线.md)。

软件团队从 [P6 软件调试使用指南](P6软件调试使用指南.md) 开始：双入口启动、设备枚举、cfg/Host 装载 image、地址与寄存器、重载和日志定位。

**客户使用流程兼容状态：双终端 CLI 和 Ubuntu 桌面均已接入 P6，支持 Host 配置 ATU、下载/运行 BIN 和按卡重载。** 验收目标是软件按“启动环境 → 配置 PCIe/ATU → 下发自己的 image → 启动任务 → 等待完成并读取结果 → 重载”使用。ATU、HDMA、mailbox、ECLIC 的硬件寄存器偏移、位定义和行为必须保持一致；多 die/双 EP 扩展通过选择对应实例及 SYS_PA 寻址实现。允许调整设备枚举、节点、拓扑参数及业务软件约定，不表示可以用实验寄存器替代硬件接口。不能要求软件依赖测试 demo 或由测试脚本代替业务装载和执行。已接通原 ATU 地址匹配/BAR-match、HDMA 通道及描述符、每 die mailbox 和跨卡 IRQ/ACK；Linux P6 驱动的下载/读回已改为原 HDMA 寄存器路径。具体范围、复现命令和证据见[第十五批记录](第十五批硬件寄存器与跨卡同步验证.md)。任意业务固件仍需提供自己的 ready/停止约定。

P6 逐笔访问追踪可在桌面或终端 B 加 `--access-trace`，默认关闭，写入本次 `qemu.log`；覆盖 BAR、HDMA、DBI 和 NPU 跨卡代理的地址链与结果，见[日志使用说明](P6软件调试使用指南.md#逐笔-bar--dma--跨卡访问追踪)和[第十六批记录](第十六批逐笔访问日志验证.md)。

当前 P6 默认 Spike 基于 simulator `liard_qemu_pcie` 的固定提交 `fa4b36d1235b589d01e2cc08c090bb09c0b88a9c`（已包含 main 合并），源码与二进制位于 `build/liard-fa4b36d1`；默认路径集中在 `model_paths.py`，客户启动命令不变。原 main 构建保留为历史版本。合入软件分支的方法、构建与本轮回归见[第十八批 liard 基线对齐](第十八批liard基线对齐验证.md)。

liard 集成分支现已按 simulator 的 `.clang-format` 使用 `clang-format-14 -i` 格式化；完整 P6 构建会自动格式化最终 16 个适配输出。构建主机需安装 `clang-format-14`，格式、分支及回归检查见[第十九批记录](第十九批Spike格式化验证.md)。

详细设计见 [单卡双EP多die开发方案](单卡双EP多die开发方案.md)，硬件拓扑依据为 [单卡die级互联.pdf](../单卡die级互联.pdf) 第 3 页（四 die）和第 2 页（八 die）。

2026-11-26 确认的地址路由：CPU/DMA 发出 SYS_PA；卡内 D2D 使用 sysid=0、目的 chip/die、GA=1。卡外访问使用 sysid=1、GA=1、发起核所属 chip，出口固定为本 chip 的 die0，经该出口 outbound ATU 转成 PCIe 总线地址；不同远端目标窗口由软件切分。对端 inbound ATU 直接输出目的 SYS_PA 后继续在卡内访问目的 die，不生成图中的 PCIe 64 位封装。该规则已实现为显式开启的 P6 多卡实验路径，详见[第七批记录](第七批多卡SYS_PA与PCIe-CP验证.md)。

开发顺序为单卡四 die、双 x8 EP、一个 Spike 后端，再扩单卡八 die（两个 Unit，各四 die），最后验证多卡。两个 EP 都可访问卡内所有已声明的 die 内存区域；卡内互联采用功能直达，不模拟 UCIe 环、Unit 间 PCIe 的链路时序和拥塞。

当前状态：QEMU 卡级 backing、双 EP global DDR、独立 requester 的 Host DMA 与 EP 局部复位已实现。四/八 die 的全部 MCU/NPU 已执行 global DDR 全互访。第四批新增显式启用的 Spike dispatcher v2；第五批新增显式 `task-queue=on` 的 Host XOR32 任务探针，完成了双 EP 请求归属、排队、完成 ACK、MSI-X、EP FLR 和任务超时恢复。第六批接入真实 NPU DMA CP，完成四/八 die 的 12/56 条有向跨 die DDR 搬运路径和双 EP 读回。第七批接通 SYSID1→出口 die0→outbound ATU→switch→inbound SYS_PA 的跨卡 CP。第九批接入固件多条 CP 指令拆分与统一完成；第十批取消默认 1 MiB 人为任务限额，按长度字段及实际地址映射校验，并按搬运进展续期超时，见[任务长度记录](第十批任务长度与进度超时验证.md)。第八批增加八卡常驻控制、一次安装的固定地址表、BAR大小配置、逻辑大请求分片，以及Linux实际枚举后的独立P6实验驱动/用户程序和串口交互入口。第十一批修复各 die 独立 mailbox 状态及目的 hart IRQ，四/八 die 的全部 MCU/NPU 已实际处理中断，并验证 CP→通知→验数→应答，见[mailbox/IRQ 记录](第十一批多dieMailbox与IRQ验证.md)。第十二批增加显式 `--task-mailbox` 的 Host CP 完成中断汇总，保留默认轮询路径，见[任务通知接入](第十二批Host任务CP通知接入.md)。第十五批完成跨卡 mailbox IRQ/ACK 闭环和硬件寄存器接入；P6 tensor 计算、多项有界完成队列及客户实际业务验收仍需后续验证。

实现范围、实验入口、寄存器和回归证据见 [第一批](第一批开发与验证记录.md)、[第二批](第二批共享DDR与global互访验证.md)、[第三批](第三批模型生命周期与恢复验证.md)、[第四批记录](第四批48槽位调度与恢复验证.md)、[第五批记录](第五批Host任务队列与EP完成验证.md)、[第六批 CP 记录](第六批NPU-CP跨die搬运验证.md)及[第七批多卡记录](第七批多卡SYS_PA与PCIe-CP验证.md)。现有 P0—P5 运行入口和 `simu/current` 保留。P6 任务功能必须显式使用 `test-memory-only`、`session-socket`、`task-queue=on` 和 dispatcher v2；完整任务 `model_ready` 始终为 0。

在仓库根目录运行：

```bash
ninja -C build -j4 qemu-system-x86_64
python3 -m unittest discover -s zc_simulator/p6 -p 'test_*.py' -v
python3 zc_simulator/p6/run_memory.py
```

固定源码独立构建（`--work` 必须不存在；默认取 `model_paths.py` 固定的 liard 提交，并按该提交的 gitlink 提取 `smart_model`，不包含工作区修改或未跟踪文件）：

```bash
python3 zc_simulator/p6/build_source.py \
  --simulator /data/simulator/seal/sim_bak/simulator \
  --revision fa4b36d1235b589d01e2cc08c090bb09c0b88a9c --work zc_simulator/p6/build/my-baseline --jobs 4
python3 zc_simulator/p6/run_model_topology.py \
  --spike zc_simulator/p6/build/my-baseline/objects/spike \
  --system-config zc_simulator/p6/build/my-baseline/source/riscv-isa-sim/smart/sm_system.cfg
```

`run_model_topology.py` 验证构造出的 processor/hart 和 global DDR 映射，不运行 NPU 工作负载。新构建未安装到旧运行包。

构建并运行实际 global DDR 互访（`my-shared-ddr` 必须不存在）：

```bash
python3 zc_simulator/p6/build_source.py \
  --simulator /data/simulator/seal/sim_bak/simulator \
  --work zc_simulator/p6/build/my-shared-ddr --p6-shared-ddr --jobs 16
python3 zc_simulator/p6/run_global_p2p.py \
  --spike zc_simulator/p6/build/my-shared-ddr/objects/spike \
  --system-config zc_simulator/p6/build/my-shared-ddr/source/riscv-isa-sim/smart/sm_system.cfg
python3 zc_simulator/p6/run_adapter_errors.py \
  --spike zc_simulator/p6/build/my-shared-ddr/objects/spike \
  --system-config zc_simulator/p6/build/my-shared-ddr/source/riscv-isa-sim/smart/sm_system.cfg
```

`--p6-shared-ddr` 仅将仓库内适配器应用到隔离源码快照，不修改原 simulator 仓。测试依赖 RISC-V 裸机编译器，默认 `/data/nuclei/gcc/bin/riscv64-unknown-elf-gcc`，可用 `--cc` 指定。这里 `run_global_p2p.py` 的 P2P 是核执行普通 load/store 访问目标 global DDR；真实 CP 搬运使用下面的独立模式。该入口不验收 mailbox；per-die mailbox/IRQ 使用第十一批独立适配器和探针。缓存一致性和链路性能尚未验收。

沿用上述 Spike 构建，执行真实模型生命周期和协议拒绝检查，不需要另建一份 Spike：

```bash
python3 zc_simulator/p6/run_session.py \
  --spike zc_simulator/p6/build/my-shared-ddr/objects/spike \
  --system-config zc_simulator/p6/build/my-shared-ddr/source/riscv-isa-sim/smart/sm_system.cfg
python3 zc_simulator/p6/run_session_protocol.py
```

`run_session.py` 自动启动卡级服务与 QEMU，先四 die 后八 die。`launch.py` 可用 `--session-socket` 连接已经监听的实验服务；服务入口是 `tools/p6/session_service.py`，需指定 profile、Spike、配置、探针 ELF、socket 和新的工作目录。独立 launcher 仍为暂停 TCG，需要调用方配置 BAR、PCI Command 和探针输入；推荐用自动验证入口复现。

第四批 24/48 槽位任务探针（下面复用本机现存构建，不增加完整构建副本）：

```bash
python3 zc_simulator/p6/run_dispatch.py \
  --spike zc_simulator/p6/build/liard-fa4b36d1/objects/spike \
  --system-config zc_simulator/p6/build/liard-fa4b36d1/source/riscv-isa-sim/smart/sm_system.cfg
python3 zc_simulator/p6/run_dispatch_session.py \
  --spike zc_simulator/p6/build/liard-fa4b36d1/objects/spike \
  --system-config zc_simulator/p6/build/liard-fa4b36d1/source/riscv-isa-sim/smart/sm_system.cfg
python3 zc_simulator/p6/run_dispatch_adapter.py \
  --work zc_simulator/p6/build/liard-fa4b36d1
```

从原始固定提交新建第四批构建时，给 `build_source.py` 同时加 `--p6-shared-ddr --p6-dispatch-v2`。已有共享 DDR 快照可先运行 `apply_dispatch_adapter.py --work <快照目录>`，再在其 `objects` 内执行 `make -j8 spike`。适配器验证归档摘要和文件基线，拒绝覆盖额外本地修改。只有安装适配器且运行 Spike 时传入 `--p6-dispatch-v2` 才切换到新 ABI；监督服务对应参数是 `--dispatch-v2`，默认关闭。

这里的任务由探针 firmware 写入 dispatcher，经真实 MCU/NPU 核执行并显式完成；Host 用双 EP 输入数据、放行探针和读回结果。它还不能替代现有 host-demo 的完整任务入口。原 simulator 仓和旧发布包均未修改。

第五批 Host 任务探针复现：

```bash
python3 zc_simulator/p6/run_host_tasks.py \
  --spike zc_simulator/p6/build/liard-fa4b36d1/objects/spike \
  --system-config zc_simulator/p6/build/liard-fa4b36d1/source/riscv-isa-sim/smart/sm_system.cfg
python3 zc_simulator/p6/run_host_task_protocol.py
```

启动实际 launcher 时，附加 `--task-queue --task-timeout-ms=10000`；它会要求已有 session supervisor，并且只启用实验接口。

第六批真实 CP 跨 die 搬运复现，复用上述 Spike，无需重建：

```bash
python3 zc_simulator/p6/run_host_tasks.py --dma-cp \
  --spike zc_simulator/p6/build/liard-fa4b36d1/objects/spike \
  --system-config zc_simulator/p6/build/liard-fa4b36d1/source/riscv-isa-sim/smart/sm_system.cfg
```

新增 `opcode=2`，只选 NPU 槽位，source/destination 和字节数均为 32 字节对齐，新固件 CP 任务支持 `words=8..0xfffffff8` 且是 8 的倍数，仍须整笔落入有效地址映射（旧固件按其能力处理），seed 必须为 0。每个 NPU 构造描述符并执行自定义 CP 指令和增强 fence；同一固件保留 XOR32。编码、描述符、global 地址和验证证据见[第六批记录](第六批NPU-CP跨die搬运验证.md)。

第七批多卡 CP 复现（自动管理每卡一个 Spike 和双 EP 的 switch 拓扑）：

```bash
python3 zc_simulator/p6/run_multicard.py
python3 zc_simulator/p6/run_multicard.py --case 8die --pcie-gen 5
python3 zc_simulator/p6/run_pcie_adapter.py
```

需使用已安装 `apply_pcie_adapter.py` 的隔离构建；新建构建同时加 `--p6-shared-ddr --p6-dispatch-v2 --p6-pcie-proxy`。默认 `chip0-ep=0,chip1-ep=1`，每 chip 出口固定 die0；4 die 可用 `chip0-ep=1` 选择另一个 EP。新增 `pcie-p2p=on`、服务 `--pcie-proxy` 和 Spike `--p6-pcie-proxy` 均默认关闭。详细寄存器、地址示例、故障语义和限制见第七批记录，验证索引为 [multicard-results.json](evidence/multicard-results.json)。

第八批入口与地址表见[常驻环境与Linux接入](第八批常驻环境与Linux接入验证.md)：

```bash
python3 zc_simulator/p6/p6_cluster.py start
python3 zc_simulator/p6/p6_cluster.py copy --card 0 --peer 7 --chip 1 --source-die 4 --die 7 --ep 1 --size 544
python3 zc_simulator/p6/p6_cluster.py stop
python3 zc_simulator/p6/run_linux.py --cards 8 --iommu
python3 zc_simulator/p6/run_linux.py --cards 8 --interactive --iommu
```

第十批任务长度与兼容性验证见[任务长度与进度超时](第十批任务长度与进度超时验证.md)：

```bash
python3 zc_simulator/p6/run_task_capacity.py
python3 zc_simulator/p6/run_task_sizes.py
```

`task-max-bytes` 默认 `0`，表示不额外施加软件限额。当前 32 位 `words` 字段按 32 B 对齐可表达的单任务上限为 16 GiB−32 B；这不是 NPU 单条 CP 指令的硬件上限。固件内部仍按最多 16 KiB 构造指令。`run_task_capacity.py` 用注入固件协议验证大长度及无进展超时，不执行 GiB 级实际搬运。实际数据验证使用独立的小尺寸样本，并覆盖超过旧 1 MiB 边界的请求。默认跨卡每 die 映射窗口仍为 32 MiB，窗口是可配置地址规划，整笔任务必须处于有效范围。Linux 实验模块和应用必须一起重编译。

第十一批各 die 独立 mailbox/IRQ 复现（本机现存隔离 Spike 已安装适配器）：

```bash
python3 zc_simulator/p6/run_mailbox.py
python3 zc_simulator/p6/run_mailbox_adapter.py
```

新构建增加 `--p6-mailbox`，要求同时开启 `--p6-shared-ddr --p6-dispatch-v2`。mailbox 适配器最后安装，运行时随 `--p6-dispatch-v2` 启用。探针覆盖四/八 die 的全部 MCU/NPU 实际 ISR、跨 die global 通知及 CP 后通知应答；标准 Host 任务固件仍使用 DONE 轮询。安装顺序、寄存器和地址示例见[第十一批记录](第十一批多dieMailbox与IRQ验证.md)，证据见 [mailbox-results.json](evidence/mailbox-results.json)。

第十二批将 CP 任务完成通知接入 mailbox（短时功能验证，不做长时间运行）：

```bash
python3 zc_simulator/p6/p6_cluster.py start --task-mailbox
python3 zc_simulator/p6/p6_cluster.py copy --card 0 --peer 7 --die 7 --size 544
python3 zc_simulator/p6/p6_cluster.py stop
python3 zc_simulator/p6/run_host_tasks.py --dma-cp --task-mailbox \
  --spike zc_simulator/p6/build/liard-fa4b36d1/objects/spike \
  --system-config zc_simulator/p6/build/liard-fa4b36d1/source/riscv-isa-sim/smart/sm_system.cfg
```

该模式由本地 MCU0 接收 CP 完成 IRQ，汇总 NPU 槽位后再由管理核回收 dispatcher；默认关闭，去掉 `--task-mailbox` 即回到原路径。双 EP、复位/FLR、超时恢复、跨卡 CP 和 Linux 回归见[第十二批记录](第十二批Host任务CP通知接入.md)及 [task-notify-results.json](evidence/task-notify-results.json)。
