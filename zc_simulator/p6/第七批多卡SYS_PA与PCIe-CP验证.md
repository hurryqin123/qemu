# 第七批：多卡 SYS_PA、ATU 与真实 NPU CP

本批为内部本地功能实验，不用于 QEMU 上游贡献。代码位于正常 QEMU 设备目录，适配器、驱动脚本和证据位于 P6。所有新增行为均通过 `pcie-p2p=on` 和 `--p6-pcie-proxy` 显式启用，默认沿用前六批路径。

## 已实现的路径

每卡仍只有一个 Spike 后端，四或八 die 共用卡级 DDR backing，两个 EP 保留各自 PCI requester、ATU、复位和完成归属。

```text
真实 NPU CP 指令
  → 原始 SYS_PA（sysid=1、自己的 chip、出口 die0、GA=1、low39）
  → 本 chip 选择出口 EP
  → NOC_PA（LUT=011、low39）
  → outbound ATU
  → PCIe 总线地址
  → 同一 switch 下目的 EP 的 BAR4
  → inbound ATU
  → SYS_PA（sysid=0、目的 chip/die、GA=1）
  → 对端卡目的 die DDR1
```

卡内继续先解码 SYS_PA，sysid=0 的 die1 DDR1 不会被重叠的旧 PCIe0 NOC 地址区间截走。卡内和跨卡 CP 都执行 `0x4020150b` 指令，并通过增强 fence 等待 DMA；QEMU 不替代 NPU 执行 CP 算子。

出口 die 固定为每个 chip 的 die0。`zc-sim-card` 的 `chip0-ep=0,chip1-ep=1` 是本实验默认出口关联，可显式设为 0 或 1；该关联是仿真配置，不代表另行确认的硬件接线。4 die 的 chip0 可以选任一 EP。提交任务的 EP 不决定出口；完成和 MSI-X 仍归提交 EP。多个发起 chip 需要不同外发 SYS_PA 时，由软件分任务提交，单个外发 CP 的 mask 必须只包含该 SYS_PA 所属 chip 的 NPU。

## 地址示例

卡0 chip1 的 NPU 写卡1 chip1/die3 的 DDR1：

| 阶段 | 示例地址 |
|---|---|
| CP 原始 SYS_PA | `0x148010000000`：sysid=1、chip1、die0、GA=1、low39=`0x10000000` |
| 出口 EP1 收到的 NOC_PA | `0x18010000000`：LUT=`011`、low39=`0x10000000` |
| outbound 输出 PCIe 地址 | 由软件指定的目的 EP BAR4 内地址，例如 `0x2800100000` |
| inbound 输出 SYS_PA | `0x7c000600000`：sysid=0、chip1、die3、GA=1、DDR1 local=`0x4000600000` |

软件设置 outbound `Base=0x18010000000`、`Limit=Base+length-1`、`Target=0x2800100000`，设置对端 inbound `Base=0x2800100000`、`Limit=Base+length-1`、`Target=0x7c000600000`。

两个方向均按 `output=Target+(input-Base)` 转换。不同远端卡使用不同 low39 窗口，并配置不同 ATU Target。sysid 始终为 1，不承载远端卡号。同一 NOC 地址在不同出口 EP 上可有各自独立的 outbound 表。

## 显式参数与寄存器

卡级增加 `pcie-p2p=on`，要求同时启用 `task-queue=on` 和 session。Spike 服务增加 `--pcie-proxy`，要求 `--dispatch-v2`；子进程增加 `--p6-pcie-proxy`。QEMU 验证模型已安装代理握手后才接受外发 CP。未开启新开关时，BAR4 不存在、SYSID1 任务继续拒绝。

| 接口 | 内容 |
|---|---|
| BAR0 | 原有 4 MiB 控制区，大小不变 |
| BAR2 | 原有 32 MiB 卡内窗口，大小及语义不变 |
| BAR4 | 新开关启用时才出现，32 GiB、64 位 prefetchable，用于 inbound PCIe 地址域 |
| `BAR0+0x300000+n*0x200` | 第 n 个 outbound region，n=0…31 |
| `BAR0+0x300100+n*0x200` | 第 n 个 inbound region，n=0…31 |

ATU region 寄存器：

| 偏移 | 含义 |
|---|---|
| `0x00` | Control1，仅支持 bit13：启用 Upper Limit |
| `0x04` | Control2，仅支持 bit31：region enable |
| `0x08/0x0c` | Base 低/高 32 位 |
| `0x10` | Limit 低 32 位，包含末字节 |
| `0x14/0x18` | Target 低/高 32 位 |
| `0x1c` | 保留，必须为 0 |
| `0x20` | Upper Limit；未启用时使用 Base 高 32 位 |

编程顺序：先清 enable，写 Base/Limit/Target，再置 enable。采用地址匹配模式，低编号的首个 enabled 匹配 entry 优先；整个请求超过它的 Limit 就拒绝，不拼接下一条 entry。空洞通过不配置 region 保留。软件应避免重叠 entry；本批不实现 BAR-match、TLP 类型过滤或真实 IP 的全部对齐约束。

每个 EP 增加只读 64 位诊断值，低位在前：

| BAR0 偏移 | 内容 |
|---|---|
| `0x500` | 是否启用 PCIe P2P |
| `0x508` | 本 EP 实际代理请求数 |
| `0x510` | 已成功传输字节数 |
| `0x518` | 本 EP 代理失败数 |
| `0x520` | 最近一次原始 SYS_PA |
| `0x528` | 对应 NOC_PA |
| `0x530` | 对应 PCIe 总线地址 |
| `0x538` | 对应目的 SYS_PA |
| `0x540/0x548` | chip0/chip1 出口 EP 配置，各占 8 字节 |

## 代理与故障语义

独立 Spike 快照新增一个非 RAM 代理设备，仅覆盖 sysid=1 的 16 TiB 域；sysid=0 内存仍使用前六批 backing。原始 simulator 和 smart_model 仓库不修改。代理通过本卡 DDR0 `0x20300000` 的 8 KiB 实验保留区向 QEMU 发请求；QEMU 使用实时定时器做有界处理，不在设备锁内阻塞等待 Spike。该区包含状态、epoch、地址、读写方向和最多 4096 字节数据；模型侧串行化代理请求。

QEMU 根据正在执行的 CP 校验地址、方向、长度、mask、epoch 和路由配置，再执行两端 ATU 与 switch 查找。目的卡内存不直接导入源卡模型。失败不会回退到 Host RAM，也不会绕过 ATU 直接访问其他卡 backing。

QEMU 检查源 EP Bus Master、源上行桥 Bus Master、同一非 root 公共 switch bus、目标桥 prefetch window、目标 EP Memory Enable、BAR4 范围、目的卡状态和 inbound 目标。拒绝同卡 PCIe 回环、多个 BAR 重叠命中、非法 SYSID/出口 die/GA/chip、跨边界和栈保留区；inbound 本批只接受 global DDR1 数据区。

任务提交时固定 fabric 配置签名；ATU 改写、EP FLR、BAR/Command 改动、卡 epoch 等变化会让旧外发请求失败。ATU 改后改回也不恢复旧任务。当前采取保守策略，任一 P6 P2P 卡的配置变化都可能使其他卡旧任务失效。桥窗口按当前配置检查；桥配置变化后在下一次代理请求前完全恢复的中间状态不单独追踪。

某些原模型 DMA 调用点忽略 mmio 返回值，因此代理失败时同时使 QEMU session 失败并终止模型，防止伪造成功完成。Host 收到失败完成，可通过原 `BAR0+0x28=1` 重启源卡 session；新 epoch 使用新 backing。已成功写出的字节不回滚。`session_error=9` 标识 PCIe 代理失败。

## 复现

复用现有隔离构建，不新建整份模型构建：

```bash
python3 zc_simulator/p6/apply_pcie_adapter.py \
  --work zc_simulator/p6/build/shared-ddr-final
make -C zc_simulator/p6/build/shared-ddr-final/objects -j4 spike
ninja -C build -j4 qemu-system-x86_64
python3 zc_simulator/p6/run_pcie_adapter.py
python3 zc_simulator/p6/run_multicard.py
python3 zc_simulator/p6/run_multicard.py --case 8die --pcie-gen 5
```

`run_multicard.py` 默认启动并验证双卡四 die、双卡八 die、八卡八 die、四 die 出口 EP1；每卡一个独立监督服务和一个 Spike。生成拓扑参数、编译命令、服务命令、模型日志、每项检查等证据。支持 `--case` 单独选择。

新建固定源码快照时，`build_source.py` 同时指定 `--p6-shared-ddr --p6-dispatch-v2 --p6-pcie-proxy`。适配安装器验证依赖文件摘要，拒绝覆盖其他本地修改。已有构建保留 `objects/spike-batch6` 原第六批二进制，避免额外复制整份 objects。

## 验证范围及限制

结果索引见 [multicard-results.json](evidence/multicard-results.json)，逐项结果和实际二进制摘要由索引链接到独立 evidence 目录。

覆盖双卡所有目的 die、两端 EP、双向读写、两 card 模型同时 CP、32/544/16384 字节与前后哨兵、源数据不变、提交和出口 EP 分离、四阶段地址记录、ATU Limit/空洞/非法目标、Command/桥窗口关闭、对端 EP FLR、修改再恢复 ATU、源 session 重启，以及八卡 56 对有向跨卡组合。八卡额外验证同时配置的不同 low39 窗口可访问不同卡上的相同 SYS_PA。单卡真实 CP、XOR、协议和内存回归另存证据。

这是功能级模型，不模拟 PCIe 交换结构内部时序、拥塞、公平性、链路训练或 Gen4/Gen5 带宽；Gen5 验证为能力配置下相同功能路径。每条任务仍是每 EP 一项 credit，最大 16 KiB，仅 NPU CP DDR1→DDR1。未实现 tensor 算子、多项完成队列、per-die mailbox/IRQ、多 chip 混合外发任务的地址自动改写或 Host PCIe 地址域外发；完整 `model_ready` 仍为 0。

本机最终多卡检查结果（同一 QEMU/Spike 二进制）：

| 场景 | 检查数 | 结果 |
|---|---:|---|
| 双卡，每卡 4 die，Gen4 | 133 | PASS |
| 双卡，每卡 8 die，Gen4 | 343 | PASS |
| 八卡，每卡 8 die，16 EP，Gen4 | 1815 | PASS |
| 双卡，每卡 4 die，chip0 改选 EP1 | 133 | PASS |
| 双卡，每卡 8 die，Gen5 配置 | 343 | PASS |

单卡回归：真实 CP 四/八 die 为 343/1003 项，XOR 为各 129 项，内存/requester/IOMMU/Gen4/Gen5 共 376 项，任务协议 38 个场景；适配器 18+7 项，P6 单元检查 6 项，C checkpatch 零错误零警告。旧 P5 完整 9 组回归（包括双卡/八卡 Linux）见结果索引中的最终运行记录。

构建沿用既有 objects，仅保留一份第六批 Spike 二进制作对照；未新建另一份多 GiB 模型构建，未改写 `simu/current` 或原 simulator 的受跟踪源码。
