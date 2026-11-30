# PCIe 仿真平台的作用与多 die 协作指南

本文面向工具链、固件和仿真器开发同事，说明平台解决什么问题、如何支持多 die 研发，以及各组可以用它验证什么。内容依据 2026-11-18 工作区的接口与文档整理；操作细节统一维护在 [完整构建与运行指南](完整构建与运行指南.md)，历史阶段验收不等于本文新增一次运行验收。

## 1. 平台解决什么问题

这个平台把 **Host Linux 软件、PCIe 设备接口、设备侧 MCU/NPU 指令执行和多设备通信** 接成一条可以运行、观察和重复验证的链路。

工具链原来可以在独立 simulator 中检查设备程序；有了本平台，还可以检查：Host 驱动能否找到设备、输入如何经过 DMA 到达设备、MCU 如何调度 NPU、结果如何回到 Host，以及多个设备同时访问时地址、顺序和故障处理是否正确。

它的主要价值是让软件和模型在芯片可用之前开展系统联调，尽早发现“单个程序能算对，但接到真实 Host 软件流程就跑不通”的问题，并给各组提供同一个可复现用例。

例如一次任务应形成以下闭环：

1. Host 枚举目标卡，映射 BAR 与 DMA 缓冲，等待固件业务 ready。
2. Host 准备输入，按约定配置窗口和任务描述，通知设备。
3. 设备侧 MCU 接收并处理请求，NPU 执行对应程序，DMA 完成数据传输。
4. Host 等待完成，检查状态和输出内容；完成后可以继续提交下一笔。
5. 多设备场景进一步验证 peer 访问、并发请求和单卡故障的影响范围。

Ubuntu 桌面、SSH 和浏览器终端是执行这些 Host 命令的入口；平台的核心能力来自 QEMU 与设备 simulator 的联仿。

## 2. 各部分在系统中的位置

```mermaid
flowchart TB
    H[Host Linux：驱动、工具链运行程序、测试脚本]
    Q[QEMU：PCIe RC / Switch / Endpoint、BAR、IOMMU、中断]
    F[可选 P5 fabric：事务准入、credit、仲裁、虚拟链路时间]
    S[每卡独立会话与共享内存]
    D0[设备实例 0：单 die 模型、MCU/NPU、DDR、mailbox]
    D1[设备实例 1：单 die 模型、MCU/NPU、DDR、mailbox]
    DN[其余设备实例]
    H -->|配置访问、MMIO、DMA请求| Q
    Q <-->|准入请求与响应| F
    Q <--> S
    S <--> D0
    S <--> D1
    S <--> DN
    D0 <-->|经 QEMU 的 PCIe peer 路由| D1
```

| 部分 | 承担的职责 | 主要观察对象 |
| --- | --- | --- |
| Host Linux | PCIe 枚举、驱动绑定、缓冲申请、任务提交与结果校验 | BDF、设备节点、IOVA、任务号、退出码 |
| QEMU | PCIe 拓扑、BAR 解码、地址转换、Host IOMMU、MSI-X、peer 路由与设备生命周期 | 配置空间、窗口、DMA 错误、连接及复位日志 |
| Spike / smart 模型 | 设备侧 RISC-V 程序、NPU 指令、原 DMA/fence、mailbox 与相关设备行为 | PC、寄存器、指令、模型状态与设备输出 |
| 会话/共享内存 | 将每张卡与对应设备进程连接，提供共享 DDR，管理启动、回收、重连与代次 | card、session、epoch、request、输入摘要 |
| P5 fabric | 对已定义的 PCIe 事务进行分片、流控、仲裁和虚拟时间建模 | tag、credit stall、排队、利用率、虚拟延迟 |

实际数据搬运、地址有效性和权限检查由 QEMU/设备模型执行；fabric 的准入统计需要与实际完成结果分开看。

## 3. 在多 die 仿真中起什么作用

### 3.1 先区分三种尺度

| 尺度 | 当前平台如何表达 | 可以回答的问题 |
| --- | --- | --- |
| 单 die 内多核 | 一个设备 simulator 内的 MCU、NPU hart、mailbox 与本地内存 | 固件启动、核间消息、NPU 指令、局部同步是否正确 |
| 多卡 / 多设备实例 | 一个 Host 下挂接 1/2/8 个 EP，各卡有独立后端与 DDR | Host 分卡管理、PCIe P2P、并发 DMA、地址隔离与故障恢复是否正确 |
| 芯片内部多 die 互联 | 需要另行明确 die 编号、内部互联、地址、同步和一致性模型 | UCIe/NoC 等内部互联及跨 die 行为是否符合目标架构 |

当前常用的一张卡后接一个单 die 模型实例。可以用多个实例探索分布式设备工作流，但“八卡联仿”不能自动解释为“同一封装八 die 的内部互联已经验证”。卡号、die ID、hart ID 和 PCI BDF 必须分别定义。

默认参考 runtime 每卡启用 MCU hart 1 和 NPU hart 16。模型还提供其他 runtime hart 的容量；单 die 四个 NPU 的自定义装载模板见主教程 1.6.8。创建了模型对象、装载了程序、完成了多核业务验证，是三种不同结论。

### 3.2 为多 die 研发补上系统外部环境

对于一个待验证的多 die 方案，本平台可以提供 Host 软件环境和外部 PCIe 通信路径。仿真器组可把内部多 die 模型放在设备边界之后，再检查它如何接收 Host 任务、如何暴露资源以及如何回传完成状态。

在内部多 die 模型尚未齐备时，也可以先用多个单 die 实例研究任务切分、数据分发和跨设备依赖。此时验证的是所选 PCIe 拓扑下的软件协议和通信行为；映射到内部 die-to-die 链路时仍需重新核对延迟、带宽、一致性、错误语义和拓扑。

### 3.3 支持从单点正确到系统正确的分层验证

建议逐级扩大范围：单程序指令与输出 → MCU/NPU 协作 → 单卡 Host 闭环 → 双卡 peer → 八卡并发 → 故障与恢复。

这种顺序便于定位错误。例如单卡计算通过、双卡数据错误，应优先检查 peer 地址、目标窗口和完成顺序；若独立 NPU 用例就失败，应先检查程序、参数或指令模型，而不是从 PCIe 拓扑开始排查。

## 4. 工具链同事怎么使用

### 4.1 准备一份可执行、可校验的交付

工具链应提供程序和运行约定，推荐包括：

- MCU/NPU 裸 BIN、用于定位符号的 ELF，以及编译器版本和可复现构建命令。
- 链接/入口地址、使用的 hart、栈和数据区布局。
- 输入、参数、期望输出或可独立计算的校验方法。
- Host/设备协议：ready、任务描述、通知、完成、错误、超时和缓冲所有权。
- 必需的 simulator 配置、指令扩展和寄存器模型依赖。

当前参考地址是 MCU `0x40000000`、NPU `0x4000000000`，BIN 必须按实际装载地址链接。Host 应用使用 Ubuntu x86-64 ELF；设备 BIN 由 RISC-V 工具链产生，两者不能互换。原版 BootROM 若依赖未提供的 SDK 或未建模的 efuse/HSM/时钟复位流程，应先补齐依赖或提供 simulator 专用裁剪版本。

### 4.2 按用途选择入口

以下命令均从 QEMU 仓库根目录开始，路径替换为实际文件，`--work` 使用新目录。

| 目的 | 入口 | 使用条件 |
| --- | --- | --- |
| 先验证设备指令/程序 | `cli/spike.py --mode standalone` | MCU-only、NPU-only、两者均可；不连接 Host PCIe |
| 联调 Host 与自有设备程序 | `cli/spike.py --mode backend` + `cli/qemu.py` | backend 支持 MCU 或 MCU+NPU；Host 协议匹配固件 |
| 日常命令行/桌面使用 | `desktop/desktop.py` + `desktop/terminal.py` | 提前准备 Ubuntu 镜像和驱动 |
| 固定参考版本自动回归 | `p5/run_linux.py --cards 2/8` | 使用兼容的参考 runtime 和对应测试 |

独立验证 NPU 程序：

```sh
python3 zc_simulator/cli/spike.py --mode standalone --cards 1 \
  --cores npu --npu-bin /absolute/path/npu.bin --work /tmp/zc-npu-first
```

Host 联调，终端 A 启动双卡后端：

```sh
python3 zc_simulator/cli/spike.py --mode backend --cards 2 --cores both \
  --mcu-bin /absolute/path/mcu.bin --npu-bin /absolute/path/npu.bin \
  --work /tmp/zc-toolchain-backends
```

等待 `BACKENDS_READY` 后，终端 B 连接已经准备好的 Ubuntu：

```sh
python3 zc_simulator/cli/qemu.py \
  --backends /tmp/zc-toolchain-backends/backends.json \
  --guest desktop --state zc_simulator/desktop/state \
  --work /tmp/zc-toolchain-qemu
```

这条后端启动命令为各卡选择同一组镜像。更复杂的每卡配置、原生互联、调试和状态目录约束见主教程；不要与使用同一系统盘的已有 VM 同时启动。

### 4.3 在 Host 上实际提交任务

登录 Ubuntu 后，Host 程序应完成枚举/绑定、BAR/DMA 映射、传输状态确认、固件业务 ready、窗口配置、请求提交、完成等待和数据校验。

本仓库 `zc_simulator/tools/p5/zc_host.h` 提供 IPC 等待和 iATU 配置辅助，`zc_comm.h` 提供基于现有 HDMA 的软件队列。它们帮助复用固定流程；私有固件的任务格式和完成语义仍由双方约定。

参考任务可以通过 `my-task` 选卡并连续提交，无需每次重启 Spike。参考 mode 1—4 表示输入/输出 DMA 引擎组合，计算仍由已有 NPU 程序执行；它们不是“只运行 MCU/NPU”的开关。

自定义程序不能默认使用参考 XOR/Tensor 的 Host 用例。原版 `file-load/get-result` 的历史超时记录也不能用其他任务通过来覆盖；每种协议都应单独形成输入到输出的证据。

### 4.4 更换程序和调试

当前受管理的 desktop 已提供保持 Ubuntu 运行、替换目标卡镜像并重启该卡 Spike 的能力。例如在 Ubuntu 内：

```sh
sudo python3 /mnt/hostshare/device_reload.py --card 0 \
  --mcu-bin /home/t100/firmware/mcu.bin \
  --npu-bin /home/t100/firmware/npu.bin
```

此操作需先停止 Host 设备使用者并排空任务/DMA；它通过目标函数复位与后端重启更换程序，不是往运行中 MCU 地址直接写入即可无缝执行。默认重启 MCU+NPU，未指定的一份镜像沿用该卡上次选择。传输恢复和业务 ready 分开判断；具体 IPC 等待、失败处理见主教程 1.5。

Host 软件错误可用来宾内 GDB 定位，设备程序用 Spike 调试器查看 PC、寄存器和单步；联机调试通过 `cli/debug.py --backends ... --card N` 选卡连接。暂停设备执行可能导致 Host 等待超时。

### 4.5 给出一份可复现的验收结果

至少记录输入/程序摘要、卡/BDF/hart、运行参数、任务号、完成状态和输出比对。成功不能只看“VM 启动了”或“命令退出码为 0”。参考区分如下：

| 信号 | 证明什么 |
| --- | --- |
| `DESKTOP_READY` | Ubuntu 的服务和设备节点可用 |
| 传输 ready / BAR0 状态 | QEMU 与后端的模型会话可用 |
| 固件 SCU/IPC ready | 对应固件业务可以接受约定请求 |
| 任务完成 + 输出正确 | 本次任务在约定范围内完成并校验通过 |

## 5. 仿真器组可以探索什么

| 方向 | 可以开展的实验 | 需要观察/比较的结果 |
| --- | --- | --- |
| 指令与程序模型 | 同一输入在独立 simulator 与 PCIe 联仿中运行；增加 NPU 指令用例 | 指令、参数、输出差异和 fence 前后数据可见性 |
| MCU/NPU 协作 | 改变任务提交频率、mailbox 通知和完成处理；探索多 NPU 调度 | 消息是否丢失/重复、状态覆盖、完成次序与超时 |
| 地址与 DMA | Host IOVA、peer 地址、跨页、窗口变更、非法权限和长度 | 路由、IOMMU fault、DMA 状态、实际搬运字节 |
| 多设备扩展 | 从双卡扩大到八卡，覆盖 56 个有向卡对，组合 Host 与 peer 流量 | 数据正确性、共享资源争用、无关卡隔离 |
| PCIe 事务参数 | 改 MPS/MRRS、tag 数、Gen/lane、credit、仲裁及读写比例 | 分片数、credit stall、排队、虚拟延迟和端口利用率 |
| 故障恢复 | 服务断连、在途 reset、程序退出、映射撤销、迟到响应 | 旧请求不会复活、错误明确、目标卡恢复、其他卡影响范围 |
| 调度设计 | 用当前通信原语搭建分块/流水/分阶段执行原型 | 依赖、缓冲生命周期、队列压力和结果一致性 |
| 多 die 接入设计 | 将内部 die 模型接到设备边界，定义资源暴露和外部通信协议 | die 地址/编号映射、同步契约及端到端可观察性 |

其中多 NPU 调度、内部 die 接入和更高层通信算法需要自行实现相应业务；表格表示可开展的研发方向，不表示已有完整实现或通过验证。

### 一个可直接开展的参数实验

在外层复制默认配置，以相同请求比较不同参数，避免修改基线：

```sh
mkdir -p /tmp/zc-fabric-study
cp zc_simulator/tools/p5/profiles/gen4-eight.json /tmp/zc-fabric-study/baseline.json
cp /tmp/zc-fabric-study/baseline.json /tmp/zc-fabric-study/candidate.json

python3 zc_simulator/tools/p5/run_model.py \
  --config /tmp/zc-fabric-study/baseline.json \
  --requests zc_simulator/tools/p5/profiles/requests.json \
  --out /tmp/zc-fabric-study/baseline-result.json
```

修改 `candidate.json` 的 `tags`、`mps` 或 `default` 链路参数后，以相同请求再运行，将输出改为 `candidate-result.json`。先只改一个因素，比较虚拟耗时、完成状态、credit 和等待统计。

该入口是独立事务模型，不执行 MCU/NPU 程序或真实 DMA。若某个参数方案有价值，还需放进联仿验证功能和故障行为，并最终用目标硬件或更精细模型校准性能。

## 6. 能得出什么结论，哪些需要继续验证

平台适合给出功能和软件协议结论：程序有没有执行、DMA 是否访问正确地址、Host/设备能否闭环、peer 是否直达、错误是否上报、复位后能否继续运行，以及模型设定下资源参数如何影响通信。

性能结论必须保留口径。当前 P5 fabric 使用软件事务和虚拟链路时间；QEMU/Spike 的宿主墙钟速度还受 TCG、模型实现和宿主调度影响。它们没有统一为 CPU 指令和 PCIe 的同一周期轴，也未完成物理硬件校准，不能将运行耗时直接换算成芯片吞吐、功耗或真实延迟。

同样，平台的软件流控、拓扑和 DMA 用例不构成完整 PCIe 电气/链路协议认证；内部 UCIe/NoC、缓存一致性、所有启动外设以及全部 NPU 核业务覆盖，都需相应模型、协议与专项证据。现有基础通信接口也不等于已交付完整 collective/算子运行库。

## 7. 推荐的三方协作方式

| 参与方 | 主要交付 | 出现问题时提供的材料 |
| --- | --- | --- |
| 工具链/固件组 | 可构建程序、链接布局、任务协议、输入和参考结果、匹配 Host 调用 | 最小 BIN/ELF、任务号、输入摘要、输出差异 |
| PCIe 平台维护方 | Host/设备连接、拓扑、BAR/DMA/IOMMU、会话及复位、可复现入口 | QEMU trace、映射、会话代次、实际请求和错误 |
| 仿真器组 | 指令/设备模型、固件派发、内存可见性、模型错误与调试能力 | PC/寄存器、模型日志、描述符与内存快照 |

建议共同维护一个最小闭环用例，再扩大到多卡和故障场景。先固定程序、输入和协议版本，按 Host 请求 → QEMU 路由/DMA → MCU → NPU → 输出的边界寻找首次偏差；修复后把用例加入回归，保存结果与版本摘要。

当前运行方式以 [完整构建与运行指南](完整构建与运行指南.md) 为准；进一步了解单次访问如何追踪，可读 [最小内存读写逐步复现与日志追踪](最小内存读写逐步复现.md)。历史能力范围可参考 [P4 架构说明](p4/README.md) 和 [P5 需求覆盖](p5/P5需求覆盖与接口基线.md)，其中旧路径和旧入口应按主教程换用当前版本。
