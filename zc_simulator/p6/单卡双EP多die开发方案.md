# P6 单卡双 EP、多 die 开发方案

日期：2026-11-27（第八批更新）。范围：内部本地功能仿真实验，不用于 QEMU 上游贡献。状态：QEMU 内存/DMA、真实 MCU/NPU 四/八 die global DDR 互访、探针模型生命周期/恢复、24/48 槽位 dispatcher ABI、显式 Host XOR32、真实 NPU CP 卡内及跨卡 ATU/switch 搬运闭环已实施；新增八卡常驻控制、固定窗口、可配置BAR和Linux实验驱动/串口环境。完整 P6 尚未验收；tensor 计算、多项完成队列、mailbox/IRQ 等仍待实施。历史接口及验证范围见 [第一批](第一批开发与验证记录.md)、[第二批](第二批共享DDR与global互访验证.md)、[第三批](第三批模型生命周期与恢复验证.md)、[第四批](第四批48槽位调度与恢复验证.md)、[第五批](第五批Host任务队列与EP完成验证.md)、[第六批](第六批NPU-CP跨die搬运验证.md)、[第七批](第七批多卡SYS_PA与PCIe-CP验证.md)，本次入口及结果见[第八批](第八批常驻环境与Linux接入验证.md)。

## 1. 已确认的目标

依据 [单卡die级互联.pdf](../单卡die级互联.pdf) 第 3、2 页及本次需求讨论：

| 项目 | 首个交付配置 | 后续单卡配置 |
| --- | --- | --- |
| 物理卡数 | 1 | 1 |
| Unit / Spike chip 数量 | 1 | 2 |
| 每 Unit die 数量 | 4 | 4 |
| 全卡 die 数量 | 4 | 8 |
| 每 die NPU core 容量 | 4，共 16 core | 4，共 32 core |
| Host 入口 | 两个独立 x8 EP、两个 BDF | 两个独立 x8 EP、两个 BDF |
| Spike 模型后端 | 一个 | 一个 |
| 访问范围 | 两个 EP 都能访问全卡四 die | 两个 EP 都能访问全卡八 die |

两个 EP 是同一物理卡的两个入口。八 die 中 chip 0/1 对应两个 Unit；四 die 中只有 chip 0，两个 EP 仍都存在。不能用两张独立单 die 卡或两个单 die Spike 代替以上配置。

卡内访问在功能上直达目标，不建立 UCIe 环、Unit 间 PCIe 的逐跳路由、带宽、时延和拥塞模型。保留寻址、DMA 数据副作用、可见性、同步和错误返回。卡间访问仍走 QEMU PCIe，不能借卡内 backing 直接访问另一张卡。

PDF 没有指定 PCIe 代际。实现提供代际配置，可选 Gen4/Gen5；两个 EP 均为 x8。Host 上行单独配置，不能把两个 x8 EP 合并宣称为一个 x16 EP，也不能据现有 P5 的 Gen4 x8 上行配置推断硬件规格。

## 2. 源码和发布基线

| 项目 | 核对结果 |
| --- | --- |
| QEMU HEAD | `b896b64021771703f1fac7b79a20ab177649509b` |
| simulator 仓库 | `/data/simulator/seal/sim_bak/simulator` |
| simulator HEAD | `cfddbeb12da7b63977785aa27fd732f8c1b5d911`，核对时工作区干净 |
| `smart_model` 子模块 | `f8bfd8a2804e6160c23c59fb5bf50e5d93d2ccda` |
| QEMU 当前运行包 | `simu/current -> runtime-1793253712152853177` |
| 当前发布 Spike SHA256 | `be5144c299cd8604880db67f36399114df7f505f5f85521393f830fc567940d3` |
| simulator 本地 `build/spike` SHA256 | `69aee71b74c32fbe643ea526ec5a06a4b6f3b408d82f97053fb48d83b4dcf052` |
| 拓扑 PDF SHA256 | `31d58a3481d2ff11732ec313f186a73512f2a957d0936773739a44305bdb4f76` |

两份 Spike 的 Build ID 不同；两者版本字符串均为 `1.1.1-dev`，不能据此认定为同一构建。当前发布版有 `--pcie-socket` 接入，本地 `build/spike --help` 没有该入口；该源码树也没有当前 QEMU 的 `smart/spike_pcie.h`。P6 首项工作是冻结并构建源码与接入扩展，记录修改、编译配置及产物摘要；不能直接把当前 simulator HEAD 写成旧发布 Spike 的来源。

## 3. 现有能力与需要修改的地方

下列 simulator 路径相对上述源码仓；QEMU 路径相对本仓库。

| 位置 | 已有能力 / 现有限制 | P6 动作 |
| --- | --- | --- |
| `riscv-isa-sim/spike_main/spike.cc` | 按 chip/die 创建 hart、L1、DDR1；DDR0、MCU SRAM 为单份映射 | 复用多 die 创建，扩展显式共享区域表，核对固件加载与私有状态 |
| `riscv-isa-sim/riscv/cfg.h`、`mmu.cc` | 多 die hart/global 编码；局部 DDR1、虚拟 L1 重映射 | 保留两位 chip/die；统一 CPU、DMA、QEMU 的地址解释 |
| `riscv-tests/common/cfg_parser.c` | chip/die 固定两位，兼容 1×4、2×4 | 复用编号，增加与拓扑配置一致性检查 |
| `riscv-isa-sim/riscv/mbox.cc` | IRQ 目标使用 `trans_hartid(0, 0, ...)` | 将所属 chip/die 纳入 mailbox 设备与中断路由 |
| `smart/sm_regs.h`、`smart/sm_dispatch.cc` | 完成区固定 32 项；busy 状态使用 `1 << i` | 增加独立版本的完成/状态区，覆盖 runtime 48 个槽位 |
| `hw/misc/zc-pcie-p1.c` | 一个 EP 持有 DDR、会话和生命周期；P3 要求 `card-id` 唯一 | 分离卡级资源与 EP 状态，引入 `ep-id` |
| `zc-pcie-p1-session.h`、`tools/p1/protocol.py` | 三个固定区域；接收 FD 辅助缓冲容量为 16 | P6 新协议协商区域数量，按实际布局检查 FD 数量和截断 |
| `tools/p1/service.py`、`native/spike_pcie.h` | 一个会话拥有一个后端，固定一组 DDR/mailbox | 一个卡级会话拥有一个多 die 模型，保留现有 P1 路径 |
| `zc-pcie-p2-engine.h` | 本地映射只识别 DDR0/DDR1 局部区间；外部窗口固定 | 增加卡级 global 解码与显式外部请求类型 |
| `zc-pcie-p3-route.h`、`zc-pcie-p5-engine.h` | 目标、统计、代次及 fabric 按 card/EP 一对一组织 | 区分 card 与 port，保持 Host requester 为实际 EP |
| `cli/common.py`、`p5/linux_bundle.py` | 固定 MCU hart 1、NPU hart 16；每卡启一个后端 | P6 生成四/八 die 拓扑、加载清单和双 EP 命令 |

runtime 模式每 die 创建 7 个 processor（固件 hart 0、MCU 1/2、NPU 16～19），其中 6 个可派发业务核。四 die 有 28 个 processor、24 个业务槽位；八 die 有 56 个 processor、48 个业务槽位。容量与实际启用数分别报告。

32 项完成区扩到 48 项时不能直接增大 `SM_MAX_CORES`：现有完成区从偏移 `0x10` 开始，每项 4 字节，扩展后会覆盖现有 PC 区起点 `0xa0`。应在独立偏移安排版本化扩展区，并同步 firmware/runtime；busy 使用明确宽度的位图与界限检查，覆盖 bit 31 和 32～47。

## 4. 卡级资源和 EP 的归属

```mermaid
flowchart TB
    H[Host Linux] --> A[EP0 x8 / BDF A]
    H --> B[EP1 x8 / BDF B]
    A --> C[卡级状态与地址解码]
    B --> C
    C --> M[共享内存区域表]
    C --> S[一个卡级会话]
    S --> P[一个 Spike 模型后端]
    M --- P
    P --> U0[chip 0 / die 0～3]
    P --> U1[chip 1 / die 0～3：八 die 配置启用]
```

建议新增卡级 QOM 对象，例如 `zc-sim-card`，两份 EP 通过 link property 引用它。名称待实现时确定。

| 状态 | 所有者 |
| --- | --- |
| card-id、拓扑、区域表、FD/mmap、卡级 epoch | 卡级对象 |
| Spike 会话、启动/停止/故障恢复、ready 状态 | 卡级对象与后端 supervisor |
| die 的 NPU/MCU、L1、功能执行和本地中断状态 | Spike |
| PCI 配置、BDF、BAR、inbound/outbound ATU、HDMA 通道 | 各 EP |
| Bus Master、DMA AddressSpace/IOMMU requester、MSI-X | 各 EP |
| 提交来源、完成队列、EP 复位代次 | 各 EP；请求进入模型时携带来源 |

两个 EP 不分别协商两套内存或启动两个模型。卡级对象先创建，EP 引用同一对象；释放一个 EP 仅解除自身引用、取消自身请求，不释放兄弟 EP 使用的 backing。整卡关闭统一回收模型后再解除映射。

Host 侧用 platform 描述与卡级身份关联两个 BDF，不能仅凭连续枚举号或 `/dev/test_dma_N` 的 N 判定物理卡。现有 host-demo 驱动可先保留每 EP 一个设备节点的方式；八卡双 EP 将达到其当前 `MAX_DEVICES=16`，须验证上限与 MSI-X 资源。

## 5. 地址规则与共享存储

### 5.1 Global 地址和 hart 编号

两种配置均使用 `--dieid-bw=2 --chipid-bw=2 --hartid-bw=5 --glb-en`。

```text
card_die = chip * 4 + die
global_addr = (chip << 42) | (die << 40) | (1ULL << 39) | local_addr
hart_id = (chip << 7) | (die << 5) | local_hart

addr[45:44] = sysid，addr[43:42] = chip，addr[41:40] = die
addr[39] = global 标记，addr[38:0] = 局部地址
```

上式 `global_addr` 是 sysid=0 的卡内地址公式。2026-11-26 用户确认：CPU/DMA 原始发出 SYS_PA；sysid=0、GA=1 时按 chip/die 在本卡八 die 内做 D2D 路由。卡外请求使用 sysid=1，chip 填发起核自身所在 chip，die 填该 chip 对应的 PCIe 出口 die，路由到本卡 PCIe 地址区域。这里的 chip/die 表示本卡出口位置，不是远端目标 chip/die。

卡外 SYS_PA 可写为：

```text
sys_pa_external = (1ULL << 44) | (own_chip << 42) |
                  (1ULL << 39) | low39  # 出口固定为本 chip 的 die0
```

用户进一步确认：只要跨 die 就使用 global 地址，卡外访问按上述 GA=1 编码。low39 中不同远端目标窗口由软件切分，配套配置 outbound/inbound ATU，不依赖额外硬件目标选择机制。具体窗口基址和长度由软件配置。用户已确定每个 chip 的出口固定为本 chip 的 die0：chip0 使用 chip0/die0，八 die 的 chip1 使用 chip1/die0；出口 die 字段始终为 0。这不改变卡内 D2D 地址中的目标 die 字段。

第七批已按上述 die0 约定实现显式外发路径：`pcie-p2p=on` 时由本 chip 的 `chip0-ep`/`chip1-ep` 配置选择出口 EP（默认分别 0/1），经过独立 outbound ATU、switch 和对端 inbound ATU，输出 sysid=0 的目标 global DDR1 SYS_PA。4 die 可改选 EP1；这只是可配置仿真关联，不额外宣称硬件物理接线。Host 提交 EP 与 CP 出口 EP 可以不同，完成仍归提交 EP。默认关闭新开关，沿用前六批语义。详见第七批寄存器、限制与自测记录。

`local_hart` 中 MCU0/1 为 1/2，NPU0～3 为 16～19；地址生成器对字段范围与长度跨界做检查。card-id 独立于 chip，不能将多张卡的 card-id 直接填入 chip 字段。

| card_die | chip / die | DDR1 global 基址 | NPU0 hart ID |
| --- | --- | --- | --- |
| 0 | 0 / 0 | `0x00c000000000` | 16 |
| 1 | 0 / 1 | `0x01c000000000` | 48 |
| 2 | 0 / 2 | `0x02c000000000` | 80 |
| 3 | 0 / 3 | `0x03c000000000` | 112 |
| 4 | 1 / 0 | `0x04c000000000` | 144 |
| 5 | 1 / 1 | `0x05c000000000` | 176 |
| 6 | 1 / 2 | `0x06c000000000` | 208 |
| 7 | 1 / 3 | `0x07c000000000` | 240 |

四 die 配置拒绝 card_die 4～7；不得掩码后悄悄落到已有 die。局部 DDR1 地址由发起核上下文定位自身 die；Host 访问非默认 die 使用明确的 global 地址。旧 P1 的局部地址行为留在旧 profile 中，P6 不对未知地址做隐式回退。

### 5.2 共享区域

区域描述至少包括 kind、chip/die、device base、size、FD index、file offset、访问属性；卡级公共区域明确标为公共，不能靠地址相同推断别名。

- DDR1 按 die 分配独立稀疏 backing，基址如上，每份保留现有 256 GiB 逻辑容量。两个 EP 访问同一目标必须命中同一 backing。
- DDR0 当前是单份 1 GiB，P6 首轮可保留卡级公共布局。MCU 程序、栈、BSS、队列分配独立槽位，不能让多个 MCU 复用同一可写栈和全局变量。
- L1 保留每 die/core 的已有 Spike 模型内存。首轮 Host 直接共享区域以 DDR 与明确的控制区为准；若工作负载需要 Host 访问 L1，另加共享映射或寄存器/内存 RPC，并单独验收。
- mailbox 按 die 建立独立状态；EP 完成队列和卡级控制页单独描述。CPU 局部 mailbox 访问须能定位发起 die，不能只更改 IRQ 目标而仍让所有 die 共用一组寄存器。

总虚拟容量与实际 RSS/已分配页分别报告。协议支持超过 16 个区域；例如一份 DDR0、八份 DDR1、八份 mailbox 已达 17 个 FD。不得通过丢弃区域或接受截断的 SCM_RIGHTS 消息完成协商。

### 5.3 PCIe 地址域

Host 路径：`EP 的 BAR → 该 EP inbound ATU → 卡内 global/公共地址 → 卡级区域表`。

Device 路径（2026-11-26 用户确认）：

```text
CPU/DMA SYS_PA：sysid=1，本 chip + die0，GA=1
  → 本卡地址路由 / PCIe 地址区域
  → 出口侧 NOC_PA：LUT[41:39] + NOC_ADDR[38:0]
  → 源 EP outbound ATU
  → PCIe 总线地址
  → switch 按 PCIe 地址和桥窗口路由
  → 目标 EP inbound ATU
  → 目的 SYS_PA
  → 目标卡内目的 die
```

PCIe0 data 出口 NOC_PA 的 LUT 固定为 `3'b011`，即 `(3ULL<<39)|NOC_ADDR`。outbound 按命中 entry 执行 `PCIe_addr = Target + (NOC_PA - Base)`。用户进一步明确：对端 inbound ATU 直接输出 SYS_PA，不输出图中带 SC/SD/MSTR 等字段的 PCIe 64 位封装地址。访问对端卡内 DDR 时，该 SYS_PA 按该卡内部 sysid=0、目的 chip/die、GA=1 和局部地址解释。本轮 inbound 地址转换不要求生成这些 PCIe 封装字段。

旧外部设备窗口 `[0x018000000000, 0x020000000000)` 与 die1 的 global DDR1 数值范围相交，是不同接口地址域的复用。它不能作为原始 SYS_PA 是否外发的唯一判据：应先按 SYS_PA 的 sysid/chip/die 完成路由，再在选定出口解释 LUT/NOC_ADDR 并执行 ATU。不能将 sysid=0 的 die1 DDR 请求误送 PCIe，也不能将 sysid=1 的请求按卡内 backing 访问。

同一个 low39 若经同一个 EP 到达相同 NOC_PA，普通按地址匹配的 ATU 就会生成相同 PCIe 地址。用户确认通过软件切分不同远端目标的外部窗口地址，分别配置 outbound entry，将目标编码为不同 PCIe 地址；目标 inbound entry 再映射到所需 SYS_PA。具体窗口布局是软件配置，不将目标卡号硬编码为 SYS_PA sysid，也不把 sysid=1 解释为远端 card-id=1。

卡内访问先由明确的卡内请求类型解码；不存在的目标或越界必须报错，不能因为没有命中本地内存就自动尝试 Host DMA。global 编码本身不保证所有 MMIO 都存在对应映射，控制器和 mailbox 需显式注册。

## 6. 请求、完成和同步

P6 卡级控制协议独立协商版本、拓扑、区域表和能力，避免给现有 P1 v1 的保留字段偷偷增加语义。Python supervisor 与 native 接入共用同一契约；首轮可先实现一种入口，另一种不宣称兼容。

请求身份至少为 `(card, ep, card_epoch, ep_epoch, request_id)`，业务关联增加 task、chip/die/core、engine。两个 EP 可提交相同数值的 request_id，完整身份仍必须唯一。完成由持久的 EP 队列保存，再通知相应 EP 的 MSI-X；不能让两个 timer 读取同一 done 字就重复通知。

Device 主动 Host DMA 必须有出口 EP；不能默认总使用 EP0 的 IOMMU domain。跨卡 CP 由 SYS_PA 的本 chip/出口 die 路由选择实际出口 EP，不由 Host 提交 EP 自动决定；请求/完成仍保留 Host 提交来源，两种身份分别记录。当前 Host 寄存器 DMA 仍使用所写 EP 的 requester。功能阶段可先串行化卡级调度，但两个入口的请求必须保留、不覆盖，并可观察到明确背压或排队。

数据写入完成后，发布完成状态，再发中断。失败与部分进度按实际提交记录，禁止把跨页失败宣称为原子回滚。MMIO 回调不阻塞等待 Spike，模型核状态和 ECLIC 只由模型线程修改。

mailbox pending/enable/W1C、barrier 和完成可见性继续验证；省略链路性能不等于省略同步语义。关中断时的 pending、屏蔽后恢复、错误/超时归属均按目标 EP 或 die 区分。

## 7. 启动、运行和复位

硬件每 Unit 从 die 0 引导。功能 profile 建议启用每 Unit die 0 的 MCU0 作为控制核，并派发该 Unit 内四 die 的 NPU 程序；其余 MCU 保留模型容量，按实际业务启用。四 die 默认一个控制 MCU，八 die 默认两个。固件 dispatcher hart 与业务 MCU 分开统计。

启动器记录每个实际创建/启用的 hart、PC、镜像、栈/BSS/共享区范围。固件装载 global NPU 地址与运行时局部 PC 的关系应通过实验确认，不能给所有 die 复制相同 `firmware.cfg` 条目就宣告加载完成。多 core 的可写栈/BSS 同样隔离。

初期沿用功能装载和 dispatcher 启动，不把它称为真实 UCIe/I3C 引导。ROM、完整冷启动和 I3C 时序仍是独立工作包。

| 事件 | 设计要求 |
| --- | --- |
| EP 禁用或 ATU 重配 | 停止/取消依赖该 EP 旧映射的请求，不能影响另一 EP 的合法映射 |
| EP FLR | 按启用能力复位该 EP，递增 ep_epoch，取消其请求；兄弟 EP 保持可用，Spike 不重启 |
| 整卡复位 | 两 EP 停止接收，取消并回收全部在途写入，停止模型，递增 card_epoch，再初始化和恢复 |
| 后端断连/退出 | 两 EP 一致进入卡级不可用状态，统一恢复为一个模型，旧完成和旧写入不能进入新会话 |
| 单 EP 移除 | 取消自身请求和通知，引用仍在时保留卡级资源 |

先完成整卡恢复，再启用 EP 局部 FLR；局部复位尚未正确实现时不在 capability 中声明支持。兄弟 EP 的继续运行必须有在途用例证据，不能仅验证空闲复位。

## 8. 工作包与依赖

| 顺序 | 工作包 | 主要修改/产物 | 出口 |
| --- | --- | --- | --- |
| P6-00 | 构建与来源固定 | simulator 本地隔离工作副本、接入扩展、构建参数、版本/摘要清单 | 从源码可重建，单 die 既有行为可回归 |
| P6-01 | 四 die 模型基线 | 1×4/global 配置、MCU/各 NPU 加载、私有状态、mailbox、编号与地址验证 | Spike 独立四 die 计算与互访通过 |
| P6-02 | 卡级对象与双 EP | 卡级资源/会话、ep-id、两个 BDF、x8 capability、区域表、双 EP Host 访问 | 单卡四 die、一个模型、两个入口共享正确 |
| P6-03 | DMA/任务/通知 | EP 来源、outbound 域、IOMMU、完成队列、runtime 全流程 | 双 EP 对全部四 die 的任务闭环与并发正确 |
| P6-04 | 恢复与四 die 交付 | 整卡恢复、EP 局部复位、错误矩阵、Linux 驱动关联 | 四 die 独立出口通过，历史 P1—P5 回归通过 |
| P6-05 | 八 die 扩展 | 2×4 配置、完成/状态区扩展、第二 Unit MCU、32 NPU core | 双 EP 对八 die 的完整任务和恢复通过 |
| P6-06 | 多卡扩展 | 先双卡，再八卡；端口标识、资源预算、跨卡 P2P | 八卡/16 EP/64 die 的冻结工作负载验收 |

源码变更主要分布在 QEMU `hw/misc/zc-pcie-*`、P6 启动/控制服务、simulator `spike_main/riscv/smart` 和 firmware/runtime。现有 P0—P5 的启动协议、发布包和已验收 profile 保留；P6 使用独立入口、独立运行包与明确能力版本。

P5 fabric 当前按 1/2/8 个 card 组织链路和统计，不能把八卡的 16 个 EP 直接伪装成 16 张卡。P6-06 前需将链路 key 扩展为 card/ep 端口，分别记录两个 x8 的流量；卡内功能直达流量不经过卡间 fabric。

开始 P6-02 前完成协议与区域表；开始 P6-03 前解决地址域重叠和出口 EP；P6-05 前完成 48 槽位 dispatcher/firmware 的容量修正。先做四 die 双 EP，不引入“单 die 双 EP”硬件验收配置。

尚未估算工期：P6-00/01 需要先验证本地可构建性、runtime 启动与性能成本，随后以各工作包实际缺口估算。

## 9. 验收矩阵和证据

| 类别 | 四 die 必测 | 八 die 增量 |
| --- | --- | --- |
| 身份和枚举 | 一物理卡、两个 BDF、一个模型 PID，x8 声明与所选代际一致 | 两 Unit、八 die；仍为两个 EP 和一个模型 |
| 地址与共享 | 两 EP 分别访问全部四 die；A 写 B 读及 Spike 读回；边界/越界/无效 die | 全八 die；chip 0/1 同局部地址不别名 |
| 计算 | 每 die 四 NPU core 先分别、再并发执行，Host 校验结果；记录实际 MCU 数 | 32 NPU core 目标工作负载，不能只创建 processor |
| 卡内通信 | 覆盖 12 个有向 die 对，验证实际 DMA 数据和通知 | 覆盖 56 个有向 die 对，包含跨 Unit |
| 双入口 | 重复 request_id、交叉访问、并发、背压、IRQ mask/ack；无完成重复/误投递 | 相同矩阵覆盖两个 Unit |
| Host DMA | 每 EP read/write、非恒等 IOVA、独立 requester、缺页/权限错误 | 每 EP 与全八 die 组合；任务明确出口 |
| 调度器 | hart/slot 对应、busy 和完成码正确、加载与栈隔离 | 专测槽位 31、32、47，完成区与 PC 区不重叠 |
| 恢复 | 双 EP 有在途任务时整卡 reset/断连；EP 局部 reset 不破坏兄弟任务 | 第二 Unit 和跨 Unit 在途任务同样验证 |
| 多卡 | 后续双卡不同 card 同 chip/die 的隔离及双 EP P2P | 八卡共 16 EP、64 die 的资源与功能矩阵 |

证明共享不能只检查 QEMU 两 EP 相互读回：必须包括 Spike 核实际读写同一 backing 的证据。NPU 测试使用实际指令执行和可判定输出；若某算子有已知数值差异，沿用独立差异项，不改 golden 掩盖。

每轮保存 profile、源码提交/本地补丁摘要、子模块版本、编译参数、Spike/firmware/runtime/QEMU SHA256、运行命令、实际 BAR/BDF、区域表、创建/启用 hart、任务输入输出摘要、trace 和峰值 RSS/已分配页/墙钟耗时。trace 至少关联 card/ep、两级 epoch、chip/die/core、task/request、源/目标地址域、完成与取消状态。

建议各阶段分别记录 `p6_4die_exit`、`p6_8die_exit`、`p6_multicard_exit`，未执行与失败分开列出；只在全部约定工作完成后给出总体出口。链路物理性能与真实冷启动不在本轮功能出口中冒充已验证。

## 10. 开发前需冻结的接口细节

已确认的拓扑、双 EP 全卡访问、一个 Spike 和省略卡内链路性能模型可直接采用。其余建议值在编码前由实验与接口检查定案：

1. 两个 EP 的默认出口分配、业务完成中断归属及 Host 驱动对卡级身份的读取方式。
2. Unit 控制 MCU 与 kernel 的真实要求；MCU 镜像、可写数据和多 NPU core 栈布局。
3. PCIe 代际与 Host 上行配置。PDF 中控制器图标 x4 与备注 x8 的差异留在硬件对齐清单，功能 profile 遵循已确认的两个 x8 入口。
4. P6 协议区、mailbox/MMIO 绑定、48 槽位 dispatch 扩展 ABI 与单 EP 复位语义。未确认硬件寄存器时明确标为内部功能接口。

## 11. 本轮完成情况

- 已核对 PDF 三页、源码拓扑/global/hart 创建、dispatcher/mailbox、QEMU 会话与 DMA 路径、启动器及发布包摘要。
- 已形成四 die 到八 die 的实施顺序、状态归属、接口缺口与验收矩阵。
- 第一批新增 `hw/misc/zc-pcie-p6.c` 的卡级对象与 EP、独立配置和内存/DMA 实验；旧 EP 实现与发布包未修改。
- 在固定提交的隔离源码快照完成 Spike 构建与四/八 die 模型构造检查；尚未恢复旧发布版的完整 PCIe 接入扩展。
- QEMU 内存/DMA、模型构造与旧版回归分开记录；没有将前两者宣称为 QEMU—Spike 联合计算通过。P6-00/01/02 均仍有后端集成工作，完整四/八 die 出口未通过。
- 第二批已用隔离构建的共享 DDR 适配器接通一个 Spike 与双 EP：四/八 die 全部 MCU/NPU 实际完成 global DDR 两轮全互访，并由两个 EP 的 BAR/DMA 核对结果；不等同于 NPU 算子、dispatcher 完成 ABI 或完整模型会话验收。
- 第三批新增独立探针监督通道，验证双 EP 共享生命周期、模型/服务强杀、心跳超时、新 backing 恢复、QMP 整机复位、旧 FD 写入隔离及恢复后重新计算；完整任务与 48 槽位完成 ABI 仍未实现。
- 第四批完成显式 `--p6-dispatch-v2` 的 24/48 槽位 ABI，包括 64 位状态、PC/SP/参数、按实际发起核心完成、逐槽完成码/代次、确认后重派发；已验证 31/32/47 槽位和探针任务执行中的模型故障恢复。第三批的“48 槽位未实现”是该批次历史状态；Host 生产任务协议仍未实现。
- 第五批新增显式 `task-queue=on` 的 Host XOR32 任务探针：双 EP 各自的 pending/完成归属、同号 task id 隔离、MSI-X/PBA、ACK/背压、EP FLR、整卡 epoch、任务超时和描述符完整性校验均已验证。它是控制面和标量功能探针，不等同于真实 NPU 算子或生产驱动任务队列。
- 第六批新增 `opcode=2`，通过真实 NPU DMA CP 指令和增强 fence 完成 global DDR 搬运。四/八 die 的全部 12/56 条有向跨 die 路径、双 EP 读回和保护区、16/32 个 NPU 发起核及 CP/XOR 切换已验证。本批无需新增 Spike 修改；tensor、L1、复杂 DMA 变换与生产驱动仍未验收。

## 12. 参数与运行包隔离

旧命令继续创建 `zc-pcie-p1`，不改变默认 card、DDR、协议或 PCIe capability。P6 显式创建 `zc-sim-card` 与两份 `zc-pcie-p6`；卡级对象作为无总线的 DeviceState 用 `-device` 创建，两 EP 通过 `card` link 关联。

P6 JSON profile 固定为 `p6-4die-dual-ep`（1×4）或 `p6-8die-dual-ep`（2×4），启动前严格检查字段、数量、位宽和 global 开关。未知字段、重复 JSON key、旧版 P3/P5 参数、profile 与拓扑矛盾均拒绝；P6 不从旧参数猜测模式。

卡级参数为 `card-id`、`chip-num`、`die-num`、`pcie-gen`；EP 级参数为 `card` link、`ep-id`。卡级 card-id 唯一，卡内 ep-id 为 0/1 且唯一。x8 固定于当前硬件目标。两种拓扑保持 chip/die/hart 位宽 2/2/5。

当前只开放显式 `test-memory-only=on` 实验；模型 ready 不置位，不能把它用于现有 host-demo 任务协议。后续模型模式通过版本化卡级会话启用，不使用旧 P1 v1 伪装多 die。

第二批新增可选卡级 `memory-export-socket` 和独立构建选项 `--p6-shared-ddr`，用于一次性共享 DDR 探针；不启用时没有导出连接或模拟器适配。接口不包含模型生命周期和完整任务协议。

第三批新增可选卡级 `session-socket`、`session-timeout-ms`，与一次性导出互斥。该实验通道监督同一个 Spike 的启动/退出/重启，使用独立 lifecycle 状态，完整任务 `model_ready` 继续为 0。监督模式的整卡重启创建全新 DDR，不延用第二批内存模式的保留 DDR 语义。

P6 生成配置、日志、证据、源码快照与构建保存在独立目录，不更新 `simu/current` 或旧镜像。启动器拒绝将新工作目录放进 P0—P5、发布包、desktop 和现有 QEMU build；源码构建器还拒绝覆盖 simulator 源目录。生成的源码快照不是第二套维护源码。

第七批补充：已实现双卡四/八 die 和八卡八 die、16 EP 的真实 CP 跨卡功能路径，以及 sysid/GA/出口/ATU/桥配置拒绝、并发、FLR 和恢复测试。冻结负载、性能与完整 P6 验收仍待后续；当前实现及证据以[第七批记录](第七批多卡SYS_PA与PCIe-CP验证.md)为准。

第八批补充：八卡固定地址表一次安装即可跨卡访问全部目的die；提供常驻控制、逻辑大请求分片、八卡同时在途CP验证、Linux独立实验驱动和交互串口。Linux按card/ep寄存器身份关联BDF，使用内核分配的BAR/DMA IOVA，支持VT-d功能验证。多项完成队列、mailbox/IRQ、业务SDK和性能验收仍待后续；本批实现和限制以[第八批记录](第八批常驻环境与Linux接入验证.md)为准。
