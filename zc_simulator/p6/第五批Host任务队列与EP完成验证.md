# 第五批：Host 任务队列、EP 归属与完成通知

日期：2026-11-24。范围为内部本地功能仿真，不用于 QEMU 上游贡献。

本文记录第五批历史状态。后续第六批已增加 `opcode=2` 的真实 NPU DMA CP，编码、约束和回归结果见[第六批记录](第六批NPU-CP跨die搬运验证.md)；下面第五批的“仅 XOR32”不代表最新接口范围。

本批在第四批 dispatcher v2 之上接入了一个最小 Host 任务控制面。卡级对象仍只启动一个 Spike；两个 EP 各保留一个待提交/完成额度，卡内任务按 EP 轮询串行派发。任务描述符写入共享 DDR，由 firmware 校验后配置 24/48 槽位 dispatcher，实际 MCU/NPU 核完成后将结果返回原提交 EP，并只对该 EP 发送 MSI-X。

## 1. 开关与兼容边界

QEMU 卡级新增显式属性：

```text
task-queue=on
task-timeout-ms=100..60000
```

它们必须和 `session-socket` 一起使用；默认关闭。Spike 监督服务仍需传 `--dispatch-v2`，旧 P0–P5、旧 P6 内存/DMA、旧 dispatcher v1 不经过该路径。生产 `model_ready` 仍保持 0。

启动器对应参数为 `--task-queue --task-timeout-ms`，会把属性附加到卡级设备。任务队列不是两个 Spike：EP0/EP1 的请求进入同一张卡、同一个模型和同一份 epoch backing。

## 2. EP 任务寄存器

相对于 EP BAR0 的 `0x400` 区域，全部访问必须是对齐 32 位：

| 偏移 | 读 | 写 |
| --- | --- | --- |
| `0x400/404` | magic `0x50365451` / 版本 1 | 只读 |
| `0x408` | firmware ready | 只读 |
| `0x40c` | EP 最近一次任务操作错误 | 写 0 清除 |
| `0x410` | task id | 设置 id |
| `0x414` | opcode | 设置；当前仅 `1=XOR32` |
| `0x418/41c` | slot mask 低/高 | 设置 64 位掩码 |
| `0x420/424` | source global 地址低/高 | 设置 |
| `0x428/42c` | destination global 地址低/高 | 设置 |
| `0x430` | word 数 | 设置，1..4096 |
| `0x434` | XOR seed | 设置 |
| `0x438/43c` | gate global 地址低/高 | 设置，0 表示不等待 |
| `0x440` | — | 写 1 提交 |
| `0x444` | 本 EP 是否有提交额度 | 只读 |
| `0x448` | 本 EP 请求是否排队 | 只读 |
| `0x44c` | 本 EP 是否有未确认完成 | 只读 |
| `0x450..46c` | 完成 id、状态、退出码、card/EP epoch、sequence、mask | 只读 |
| `0x470` | — | 写完成 sequence 确认 |
| `0x474` | 本 EP 是否是卡内正在执行者 | 只读 |
| `0x478` | 本 EP 单调 sequence | 只读 |

状态：`1=submitted`、`2=done`、`3=failed`、`4=running`。完成记录在 ACK 前保持；重复读完成头不会再次产生 MSI-X。两个 EP 可以提交相同数值的 task id/request id，sequence 和 `(card epoch, EP epoch, EP id)` 仍各自独立。

任务操作错误：1 未就绪，2 没有提交额度，3 描述符/操作无效，4 sequence 耗尽，5 ACK 不匹配。成功操作不自动清除此错误，Host 可写 0 清除。卡级故障原因 `0x2c` 新增：7 任务协议不一致，8 任务超时；模型正常退出时仍未完成的请求返回原因 9。完整任务身份为 `(card id, EP id, card epoch, EP epoch, sequence, task id)`。

## 3. 共享描述符与内存规则

卡级 DDR0 `0x20200000` 起为 256 字节控制描述符，定义在 `include/hw/misc/zc-p6-task.h`。firmware 先写 `ready=P6T_READY`，QEMU 看到完整 magic/version/card/epoch/capacity 后才接收提交。QEMU 写入任务字段，再以 release store 发布 `state=submitted`；模型只能修改 state/exit，QEMU 完成时检查所有身份和输入字段，任何篡改进入卡级失败。

当前 XOR32 只允许 global DDR1 的对齐 source、destination、gate，长度不超过 4096 words；地址必须完整落在声明的 die DDR 区域内，禁止 DDR0、未知 global、跨区域、部分重叠和 firmware 栈窗口 `[local+0xfa0000, local+0x1000000)`。每个选中 slot 按 rank 分片处理 words，结果为 `destination[i] = source[i] XOR seed`。

这是一个可观察的标量探针，不是 NPU 算子模型，也没有声称达到硬件带宽或时序。真实 NPU tensor/DMA 算子仍需下一阶段接入。

## 4. 归属、复位和错误语义

- EP0/EP1 各有一个 pending/完成额度；第三个同 EP 提交在 ACK 前拒绝。卡内只有一个 active task，另一个 EP 的请求保持排队。
- 完成只写入提交 EP 的完成寄存器并调用该 EP 的 `msix_notify`。MSI-X 屏蔽时 PBA 保留，解屏只触发一次；兄弟 EP 不置 pending。
- 完成 ACK 必须匹配 sequence。错误 ACK、空 ACK、旧 epoch/旧 EP epoch ACK 都保留当前完成。
- EP FLR 清除本 EP 的 staging、pending、完成记录并递增 EP epoch；活动任务的完成因 epoch 不匹配被丢弃，兄弟 EP 的 active/pending 不变。整卡 epoch/restart 会同时取消两 EP，创建新 backing 和新模型。
- session 心跳只代表模型进程存活；任务有独立 `task-timeout-ms`。模型一直回应 PING 但不把任务置为 done/running 的终态时，任务超时使卡失败，不能靠心跳延长 deadline。
- 模型进程失败、描述符身份变化、非法 state 或完成码不符合约束时，两 EP 一致进入 Failed；各自收到自己的失败完成和 MSI-X。新任务需整卡重启后重新提交。firmware 明确返回任务 `failed` 时，只返回该任务失败完成，session 可继续处理下一项。
- EP sequence 在 FLR、整卡重启和 QMP reset 后保持单调；ACK 只携带 sequence，所以必须避免新代次重用旧 sequence。达到 32 位上限后拒绝新提交，不回绕。
- 活动任务在 EP FLR 后仍可能写入原目标内存；这里只丢弃旧代次完成，不提供活动核立即停止、内存回滚或只执行一次保证。调用方不得在旧活动任务排空前重用其 source/destination/gate。

## 5. 实测结果

`run_host_tasks.py` 使用真实 QEMU、双 EP、共享 DDR 和隔离 Spike，四/八 die 都执行：

1. Host DMA 写入 global source，EP0/EP1 用相同 task id 提交，验证单模型、双 EP 额度和 EP1 排队。
2. 四 die 24、八 die 48 槽位真实执行，验证全量掩码、global source/destination、每槽分片、XOR 结果和两 EP DMA 读回。
3. 运行中 staging 改写、第三次提交、兄弟 EP ACK、空 ACK、错误 ACK、未确认完成重用均拒绝。
4. 两 EP 各自的 MSI-X pending、解屏目标和重复读稳定性均核对；EP0/EP1 互不串中断。
5. 八 die 0/31/32/47 稀疏掩码和四 die 稀疏掩码均执行；任务 source/destination/gate 的非法 global、DDR0、栈区、跨区、未对齐、重叠和长度均拒绝。
6. active task 的模型强杀、旧 backing 写入、整卡重启、QMP reset、EP FLR 和排队请求 EP FLR 均验证；旧 ACK 不消费新 epoch/新 EP epoch 完成。

`run_host_task_protocol.py` 不运行真实任务，直接向共享描述符注入错误，四/八 die 共 38 个场景，覆盖身份字段、版本、ready、sequence、EP epoch、opcode、mask、source/destination、words、seed、gate、非法 state、非零 done、firmware 报错和只回应心跳的任务超时。

| 检查 | 结果 |
| --- | --- |
| 四 die Host 任务闭环 | 129 项通过 |
| 八 die Host 任务闭环 | 129 项通过 |
| 四/八 die 任务协议注入 | 38 场景通过 |
| 旧 P6 内存/DMA Gen4/5 | 376 项通过 |
| 旧 global 互访 | 四 die 416、八 die 1592 项通过 |
| 旧 dispatcher v2 | 四 die 913、八 die 2965 项通过 |
| 旧模型生命周期/恢复 | 四 die 116、八 die 188 项通过 |
| dispatcher 任务故障恢复 | 四 die 331、八 die 635 项通过 |
| 旧 P5 全套 | 全部通过 |
| P6 单元、Native、格式、QEMU 构建 | 6 + 1 + 0 errors/0 warnings + 构建通过 |

最新证据：

- Host 任务：`evidence/host-tasks-1795488627230881149/results.json`。
- 协议注入：`evidence/host-task-protocol-1795488335808454426/results.json`。
- 旧路径回归：`evidence/memory-1795488386037935675`、`global-p2p-1795488387921020116`、`session-1795488386041266824`、`dispatch-1795488386043109816`。
- P5：`../p5/evidence/all-1795488386021412493/results.json`。
- 汇总及源码/产物摘要：`evidence/host-task-results.json`。

本批 QEMU SHA256：`204645eb2f0d875964304040593142be24f7b4b223b3310ade6a03263c935e12`。Spike 沿用第四批二进制 `47c018cd8b2da03cf2a25e056736f7b0e2d37f313828047ad8a6fb48f14ed17e`，本批没有再改 Spike 源码或重建 Spike。原 simulator 仓、smart_model 子模块及旧发布包保留。

下一阶段是把 XOR32 探针替换为真实 NPU 算子/模型任务描述符，并将完成队列从每 EP 一个额度扩展为有界多项队列；随后接入 per-die mailbox/ECLIC IRQ 和多卡任务归属。当前实现仍是 P6 内部实验接口，不能用于旧 host-demo 生产驱动。

任务缓冲区之间的同步由调用方负责；gate 用于可重复的暂停实验，地址必须可读且不被任务自身输出覆盖。任务超时会关闭监督连接并回收整个模型，不实施单任务抢占。当前没有 Linux Host 驱动接入或真实 PCIe fabric 性能验收。
