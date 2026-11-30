# 第十一批：各 die 独立 mailbox 与真实 IRQ

2026-11-27，内部本地实验，不用于 QEMU 上游贡献。

## 修复结果

此前 Spike 的 mailbox 只有一份 bank 状态，IRQ 目的 hart 使用固定的 `chip0,die0`。本批在现有 P6 隔离快照中修复这两个问题：每个已配置的 chip/die 有独立的 6 个 bank，每 bank 8 个 channel；本地地址访问当前核所在 die，global 地址访问目的 chip/die；触发中断使用目的 die 的实际 MCU/NPU hart。

修改通过 `apply_mailbox_adapter.py` 安装到 `build/shared-ddr-final/source/riscv-isa-sim`，并增量重建该目录的 Spike。原 `/data/simulator/seal/sim_bak/simulator`、P0—P5 源码及 `simu/current` 未修改；本批没有修改 QEMU 设备源码，没有新建完整 Spike 构建或 qcow2 镜像。

只有安装 mailbox 适配器，且运行时开启现有 `--p6-dispatch-v2`，才使用新行为。没有新增运行时开关，没有开启 v2 时保留原 mailbox 行为。隔离安装顺序为共享 DDR → dispatcher v2 → PCIe（如需）→ mailbox。安装器校验固定源码归档及之前适配器的文件摘要，拒绝覆盖本地修改；安装后较早的适配器会拒绝直接覆盖 mailbox 层。

## 寄存器、地址及通知流程

每 die 的本地 mailbox 区域为 `0x18019000..0x18019fff`，寄存器为对齐的 32 位访问。6 个 bank 对应 core ID `1,2,16,17,18,19`，即两个 MCU 和四个 NPU；管理核 core0 不占 mailbox bank。

| 寄存器 | 相对 `0x18019000 + bank*0x68` 的偏移 | 行为 |
|---|---|---|
| STATUS | `0x00` | 通道 pending 位，写 1 清除并更新对应 IRQ |
| INTEN | `0x04` | 每通道独立使能；已有 pending 时使能会送达 IRQ |
| DATA0(channel) | `0x08 + channel*12` | 消息数据 |
| DATA1(channel) | `0x0c + channel*12` | 消息数据 |
| TRIGGER(channel) | `0x10 + channel*12` | 写非零置 pending |

跨 die 必须使用 global SYS_PA：`[45:44]sysid=0`，`[43:42]chip`，`[41:40]die`，`[39]GA=1`，`[38:0]local`。无 GA 却携带非本地身份、高位非法、目标不存在、保留寄存器和非 32 位访问均被拒绝。本批 CPU mailbox 路径拒绝 sysid1，不提供跨卡通知。

例如单卡八 die 的线性 die7 为 `chip1,die3`。向其 NPU0（bank2）的 channel7 通知：

1. 发起核写 `0x7801801912c`（DATA0）和 `0x78018019130`（DATA1）。
2. 执行写入排序后，写 `0x78018019134 = 1`（TRIGGER）。目的 INTEN 对应 global 地址为 `0x780180190d4`，channel7 的使能位为 `0x80`。
3. 模型将 IRQ19 置 pending，送到 `chip1,die3,core16`，即 hart240。
4. 目的核从 WFI 进入真实 ISR；通过本地 `0x1801912c/0x18019130` 读取消息，向本地 STATUS `0x180190d0` 写 `0x80` 清除，再返回。
5. 如需应答，目的核按源 die 的 global 地址发送另一个通道。通知中没有隐含源地址，源身份/序号由软件约定 DATA 字段。

MCU 的 IRQ 为配置的基号（默认137）加 `7-channel`，NPU 为 `19+7-channel`。pending、INTEN、DATA 和清除动作都在目的 die 的 bank 内独立保存。相同通道多次触发会合并为 pending，DATA 可被后写覆盖；这是寄存器通知接口，消息排队和并发生产者协调需要软件协议。

## 真实验证

`run_mailbox.py` 使用实际 QEMU 双 EP 共享 DDR 和 Spike，依次验证四 die、八 die。测试固件启动所有 24/48 个 MCU/NPU worker，开启每核 ECLIC，并执行 WFI；ISR 保存整数寄存器、处理中断、W1C 清除并执行 mret。Host 经两个 EP 分别读回所有目的 hart 的计数和通道状态。

| 项目 | 四 die | 八 die |
|---|---:|---:|
| 参与 mailbox worker | 24 | 48 |
| 有向跨 die 对数 | 12 | 56 |
| 各对覆盖的通知 bank 数 | 6 | 6 |
| CP→通知→目的核验数→源核应答 | 12 | 56 |
| 实际进入 ISR 的次数 | 468 | 1608 |
| 固件检查 | 2236 | 9032 |
| Host 检查（含双 EP 读回） | 102 | 198 |

覆盖各 die 同名 bank/channel 的 DATA 隔离、本地访问归属、INTEN 关闭时保留 pending 且不进 ISR、使能后中断送达、W1C 不清除其他 die、全部 8 通道、中断目的 hart/IRQ 编号，以及 12 个非法地址/宽度访问异常。

每一对 die 的六个 bank 均由**源核实际写目的 global mailbox**、目的核 ISR 应答源核。CP 闭环由源 NPU0 ISR 执行真实 CP 和增强 fence，再由 CPU 写目的 mailbox；目的 NPU0 ISR 验证全部 544 B 并应答，管理核另行逐字检查。544 B 只是测试样本，没有引入新的任务尺寸上限。本批没有验证 DMA 引擎直接写 mailbox 寄存器。

## 回归及证据

本批通过索引为 [mailbox-results.json](evidence/mailbox-results.json)，其中记录各结果文件、摘要、源码和二进制摘要。

| 验证组 | 结果 | 证据目录（相对 `evidence/`） |
|---|---|---|
| 四/八 die 实际 mailbox、IRQ、CP 应答 | 全部通过 | `mailbox-1795765713747391066` |
| mailbox 安装、重装、覆盖保护及非 v2 真实中断 | 19 项通过；原始基线和新 Spike 均处理旧 IRQ | `mailbox-adapter-1795765803605095728` |
| 原 dispatcher 四/八 die | 913 / 2965 项通过 | `dispatch-1795765802441468570` |
| 原真实 CP 四/八 die | 343 / 1003 项通过 | `dma-cp-1795765802441673190` |
| 原 dispatcher 安装与旧 24 核入口 | 18 项通过 | `dispatch-adapter-1795765802429686612` |
| 原 PCIe 适配器 | 7 项通过 | `pcie-adapter-1795765802443202019` |
| 两卡八 die、Gen5 跨卡 CP 与路由恢复 | 343 项通过 | `multicard-1795765856199888834` |
| 八卡八 die Linux、VT-d、16 EP | 466 次搬运/466 个 CP 任务，56 个有向卡对，所有 EP 收到 MSI-X | `linux-8-8-1795765856201671988` |
| 无默认配额及可选配额的实际尺寸矩阵 | 四组通过；默认下单核 1 MiB+32 B 为一笔任务、65 条 CP | `task-sizes-1795765856200450245` |

Linux 的 1 MiB+544 B 跨卡推送、拉取各为一笔任务。上述回归使用本批新 Spike；Linux 每卡服务 manifest 也记录了该 Spike 摘要。P5 的既有全回归记录仍保留在第十批，本批通过旧入口和非 v2 实际 IRQ 做兼容性检查，不将旧 P5 记录冒充本批重跑。

P6 九项 Python 单元测试、Python 语法、mailbox C 固件 `-Wall -Wextra -Werror` 语法检查及空白检查通过。增量构建记录已更新为 `build/shared-ddr-final/build-result.json`，构建日志为该目录的 `mailbox-build.log`。

- 本批隔离 Spike SHA256：`20c235f07de0abb561024b07c86d5d5aa4bf4aee4008cbc49ed6304c91ddd62f`。
- 未变的发布 Spike SHA256：`be5144c299cd8604880db67f36399114df7f505f5f85521393f830fc567940d3`。
- 未变的 QEMU SHA256：`1ce44583a88bbe412cc83f03cbd700f5af6336bedfa76fad879fa457fec1f1ce`。

开发时固件首次编译因编译器生成未提供的 memset 而失败，诊断目录 `mailbox-1795765556661170469` 保留，不计入通过结果。修正为显式清零后，上表完整运行通过。

## 复现与范围

本机已有构建已安装并增量重建。仅复验可运行：

```bash
python3 zc_simulator/p6/run_mailbox.py
python3 zc_simulator/p6/run_mailbox_adapter.py
```

向已有 dispatcher/PCIe 隔离快照安装时，先应用最后一层再重建，不要重跑更早的适配器覆盖它：

```bash
python3 zc_simulator/p6/apply_mailbox_adapter.py \
  --work zc_simulator/p6/build/shared-ddr-final
make -C zc_simulator/p6/build/shared-ddr-final/objects -j8 spike
```

新隔离构建给 `build_source.py` 同时传入 `--p6-shared-ddr --p6-dispatch-v2 --p6-mailbox`，需要跨卡 CP 时再加 `--p6-pcie-proxy`；沿用该脚本的原 simulator 和新 work 参数。运行时 mailbox 功能随 `--p6-dispatch-v2` 开启，旧模式默认不变。

本批已完成卡内 per-die mailbox 模型和真实 IRQ/CP 通知闭环验证。标准 Host 任务固件仍通过 dispatcher DONE 轮询和 EP MSI-X 完成任务，没有切换成 mailbox 中断调度；后续如需以中断替代该轮询，需要单独接入任务协议。跨卡 mailbox、生产 SDK/driver、tensor 算子、多项有界完成队列和完整验收仍待完成，完整 `model_ready` 仍为 0。
