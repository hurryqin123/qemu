# 第十二批：Host CP 任务接入 mailbox 完成通知

2026-11-27，内部本地实验，不用于 QEMU 上游贡献。本批按要求只做有限次数功能与恢复验证，不做长时间运行。

## 已实现

在现有 Host 下发任务固件中新增显式 `--task-mailbox` 模式：Host 仍按原 CP 协议提交，实际 NPU 完成 CP 和增强 fence 后发送卡内 global mailbox 通知，chip0/die0 的 MCU0 处理真实 IRQ、汇总本任务完成槽位，core0 管理核再完成结果检查及槽位回收，QEMU 向归属 EP 写完成记录并产生 MSI-X。

改动限于 P6 固件、编译/运行脚本。没有修改 QEMU 设备源码、原 simulator 仓或隔离 Spike 源码，没有重建 Spike、复制完整构建或新增 qcow2。使用第十一批已有 mailbox 适配器和 Spike 二进制。

默认不开启新模式，旧轮询固件仍可编译运行。任务版本、Host mask、任务 ID/sequence/epoch、完成 ACK、进度计数、长度能力和 EP MSI-X 接口均保持原值。XOR32 仍走原流程，可在同一会话与 CP 交替。

## 实际执行流程

core0 没有 mailbox bank，因此本批让 `chip0,die0,core1`（MCU0，hart1，dispatcher slot0）接收通知。它是本 CP 任务的辅助 receiver：仅在 CP 期间占用，结束后与全部 NPU worker 一起 COMPLETE/ACK 回收，不减少 CP 的 16/32 个 NPU 槽位。CP 只允许 NPU mask，receiver 不会与 Host 指定的 MCU worker 冲突。

1. Host 提交 CP，core0 清除上一任务的私有通知记录，以原 Host sequence 初始化本任务；派发 NPU mask 及辅助 slot0。对 Host 展示的执行/完成 mask 仍为请求的 NPU mask。
2. receiver 开启 MCU ECLIC IRQ，公布 READY 并进入 WFI。NPU 根据原分工执行真实 CP；分到零字节的槽位也必须报完成，保证稀疏/小任务不漏槽位。
3. NPU 写自己的完成序号与实际 hart ID，执行 fence，再写目的 mailbox。每个线性 die 使用一个 channel，同 die 四个 NPU 可以合并为同一 pending。
4. receiver 进入 ISR，先 W1C 清除对应通道，再读取各槽位完成序号和 hart；只汇总本任务选中且身份正确的槽位。每槽位仅一个写入者，DATA0/DATA1 仅作为门铃信息，不作为消息队列，避免并发覆盖导致丢完成。
5. 收齐请求 mask 后，receiver 关闭 mailbox IRQ 并 COMPLETE。core0 等待中断汇总结果，再检查 dispatcher DONE/EXIT、ACK 所有 worker 和辅助 receiver，按原 Host 协议发布任务结果。

**没有完全移除轮询**：core0 仍轮询 Host 共享任务状态及 MCU ISR 汇总的完成 mask；DONE 仍用于通知后的安全退出确认和槽位回收。工作核完成通知已接入真实 mailbox/IRQ，接收 MCU 使用 WFI。没有把没有 bank 的 core0 描述成直接接收 mailbox 中断。

跨卡 CP 的数据仍经原 outbound ATU → switch → inbound SYS_PA 到目的卡。完成门铃由发起卡的 NPU 发给**发起卡本地 MCU0**，该通知本身不跨 PCIe。这不等同于目的卡主动收到跨卡 mailbox。

## 实际地址

门铃目的为卡内 `chip0,die0,bank0`，使用 SYSID0、GA=1。对线性 die `d=0..7`，channel=d：

| 寄存器 | global SYS_PA |
|---|---|
| DATA0 | `0x8018019008 + d*12` |
| DATA1 | `0x801801900c + d*12` |
| TRIGGER | `0x8018019010 + d*12` |

例如 die7 的四个 NPU 分别发布自己的完成序号，写 DATA0=`slot`、DATA1=`sequence`，再写 `0x8018019064=1`，送达 MCU0 的 IRQ137（channel7）。MCU0 通过本地 STATUS `0x18019000` 写 `0x80` 清除。四 die 使用 channel0..3，八 die 使用 channel0..7。

内部诊断区 `0x20200800..0x202009bf` 在原任务区 `0x20200000..0x2020047f` 之外，不扩展 Host 任务 ABI；可经现有本地内存窗口读取。

| 诊断偏移 | 含义 |
|---|---|
| `+0x00/+0x04/+0x08` | magic `0x50364e31`、receiver READY、本任务 sequence |
| `+0x0c` | receiver 实际进入 ISR 的次数，不等于 worker 数 |
| `+0x10/+0x18` | 64 位请求 mask / ISR 已收齐 mask |
| `+0x20` | 实际 dispatcher mask，含辅助 slot0 |
| `+0x28/+0x2c/+0x30` | 已处理 channel 位、receiver hart、协议错误 |
| `+0x38` | ACK 后确认 BUSY/DONE 均为空时记录回收 mask |
| `+0x40+slot*4` | worker 发布的完成 sequence |
| `+0x100+slot*4` | worker 的实际 hart ID |

`+0x34` 仅在独立集成测试以 `P6_NOTIFY_TEST_HOOKS=1` 编译时用于暂缓 IRQ 处理。常驻、多卡、Linux 固件均以该宏为 0 编译，不含此暂停逻辑。

## 验证结果

证据索引：[task-notify-results.json](evidence/task-notify-results.json)。

| 验证 | 结果及证据目录（相对 `evidence/`） |
|---|---|
| 新通知模式四/八 die | 403 / 1063 项通过；`dma-cp-notify-1795770047557379124` |
| 原默认 CP 路径四/八 die | 343 / 1003 项通过；`dma-cp-1795769941391458041` |
| 两卡八 die、Gen5、ATU/FLR 故障恢复 | 343 项通过；`multicard-1795770101294469313` |
| 八卡八 die、VT-d、16 EP | 466 笔 CP，56 个有向卡对，所有 EP MSI-X 通过；`linux-8-8-1795770101308400257` |
| 四/八 die 真实尺寸矩阵 | 四组通过，默认无配额及 64 KiB/16 KiB 显式配额；`task-sizes-1795770101283635727` |
| 常驻 CLI 参数传递、推送/拉取、停止 | 见总索引 `cli` 组 |

通知专项覆盖全部 16/32 个 NPU 实际 hart；32 B 小任务的零工作分区也必须通知；连续任务、不同 EP sequence、全部 die 共用目标 bank、稀疏 mask、CP/XOR 交替、双 EP 排队与 ACK、FLR 丢弃旧 epoch 完成、模型被杀、系统复位及正常退出全部通过。

暂停 receiver IRQ 处理的测试中，全部 NPU 已发布本任务完成序号，而 ISR 次数、汇总 mask 和 Host 完成仍为 0；恢复 IRQ 后任务才完成，证明新路径确实依赖中断。四/八 die 均通过真实 gated CP 无进展超时：活跃和排队的两个 EP 分别返回失败8；重启后通知记录归零，新任务重新收到真实 IRQ 并成功。该短时超时检查不属于长时间运行。

尺寸矩阵中默认单核 `1 MiB+32 B` 仍为一笔任务、65 条 CP 指令；Linux 的 `1 MiB+544 B` 推送/拉取各为一笔任务。没有将测试样本长度变成软件限制。C 固件警告检查、Python 语法、P6 九项单元测试及空白检查通过。

首次专项测试试图从 Host 窗口读取 dispatcher MMIO，因该窗口只提供内存读回而失败（`dma-cp-notify-1795769793991399693`）；改为由固件读取 BUSY/DONE 并记录回收诊断，后续完整运行通过。该失败目录不计入通过证据。

## 使用方式

需要第十一批 mailbox-adapted Spike，运行服务仍开启 `--dispatch-v2`，原发布包不替换。常驻环境显式启用：

```bash
python3 zc_simulator/p6/p6_cluster.py start --task-mailbox
python3 zc_simulator/p6/p6_cluster.py copy --card 0 --peer 7 --die 7 --size 544
python3 zc_simulator/p6/p6_cluster.py stop
```

自动验证入口：

```bash
python3 zc_simulator/p6/run_host_tasks.py --dma-cp --task-mailbox \
  --spike zc_simulator/p6/build/shared-ddr-final/objects/spike \
  --system-config zc_simulator/p6/build/shared-ddr-final/source/riscv-isa-sim/smart/sm_system.cfg
python3 zc_simulator/p6/run_multicard.py --case 8die --pcie-gen 5 --task-mailbox
python3 zc_simulator/p6/run_task_sizes.py --task-mailbox
python3 zc_simulator/p6/run_linux.py --cards 8 --iommu --task-mailbox
```

已启动的常驻实例需停止再按新参数启动，才会编译并装入新固件。去掉 `--task-mailbox` 即使用原任务固件路径。

本批完成 Host CP 任务的卡内中断汇总接入。多项有界完成队列、跨卡目的核主动通知、生产 SDK/driver、tensor 和完整验收仍待开发。长时间运行按本次要求暂不进行；完整 `model_ready` 仍为 0。
