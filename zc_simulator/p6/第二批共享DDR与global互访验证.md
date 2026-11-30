# P6 第二批：共享 DDR 与实际 global 互访

日期：2026-11-23。内部本地实验，不用于上游贡献。

本文件保留第二批历史结果；后续探针模型监督和恢复见[第三批验证记录](第三批模型生命周期与恢复验证.md)。

本批已证明：每卡一个 Spike 进程中的真实 MCU/NPU 核，可以通过 global 地址读写所有四/八 die 的 DDR；两个 QEMU EP 的 BAR 与 Host DMA 访问的是同一份 backing。此结论来自实际指令执行与数据核对，已超出第一批的模型构造检查。完整任务协议、NPU 算子和整卡恢复仍待实现。

## 1. 实现与隔离

- `hw/misc/zc-pcie-p6.c` 新增卡级可选 `memory-export-socket`，只在显式 `test-memory-only=on` 下使用。
- `tools/p6/memory_export.py` 接收一次性 DDR 区域表和 memfd。每卡接收一组 DDR0 + 四/八个 DDR1，传给一个 Spike 子进程。
- `p6/spike_shared_memory.h` 通过 `abstract_mem_t` 直接映射 FD，普通核 load/store 和模型直接内存指针均使用同一 backing。没有启动新选项时仍创建原来的 `mem_t`。
- `p6/apply_spike_adapter.py` 只修改 `build_source.py` 创建的隔离源码快照；原 simulator 仓、旧发布 Spike 和 `simu/current` 不变。修改入口为 `spike_main/spike.cc` 加一个头文件，不改 global 编码或 MCU/NPU 数量。
- `build_source.py --p6-shared-ddr` 记录原始提交、归档摘要、适配器与变更后源码摘要、实际编译命令、Spike/动态库摘要。省略该选项仍构建无适配器的基线。

确认 MCU 数量：每 die 是两个 SoC MCU（本地 hart 1、2）、四个 NPU（16～19），另外保留模型固件 hart 0。八 die 共 48 个 MCU/NPU 和 8 个固件 hart，合计 56 个模型处理器实例；不表示硬件有第三个 MCU。

## 2. 一次性共享内存接口

QEMU 在 card realize 时连接已监听的 Unix `SOCK_SEQPACKET` socket，发送一包区域元数据和 `SCM_RIGHTS`，随后关闭连接。未指定属性时不会创建连接。连接、路径、发送失败均让该实验卡创建失败，不回退到私有 DDR。

包头按小端编码：magic 八字节 `ZCP6MEM1`，随后依次为六个 uint32：版本 1、card-id、导出时 card_epoch、chip-num、die-num、区域数量。每区域两个 uint64：base、size；附带 FD 顺序与区域顺序一致。第一项是卡公共 DDR0，其余按 chip/die 顺序为 global DDR1。仅支持内存探针需要的最多九个区域；这不是方案中的包含 mailbox 的完整区域协议。

接收端核对完整包长、截断标记、版本、卡身份、拓扑、地址/大小、FD 数量、读写权限和尺寸密封；拒绝重复 backing。失败会关闭收到的 FD。Spike 的显式新选项为 `--p6-shared-ddr=十六进制base:十六进制size:十进制fd`，再次核对全部 DDR 齐备、合法拓扑、权限、大小、密封及无别名，之后才共享映射。

导出没有 START/STOP、ready、错误广播、epoch 更新或映射撤销握手。连接关闭只表示传输结束，不能据此判定后端退出。整卡 reset、QEMU 退出后自动停止/重建模型的语义尚未实现；当前实验由测试入口统一清理子进程。设备 `model_ready` 始终为 0。不能将这个入口接入旧 host-demo 任务协议。

## 3. 实际执行了什么

入口为 `run_global_p2p.py`，按四 die 再八 die 顺序执行。使用真实 QEMU qtest 配置 BAR、PCI Command 和 DMA，编译并运行 `runtime/global_p2p.S/.c`：

1. 一个 Spike 接收整卡 backing，固件 hart 0 启动每 die 两个 MCU、四个 NPU。其余固件 hart 停在循环，不与 MCU/NPU 共用可写栈。每个工作核按本地 hart ID 分配独立 DDR 栈，不使用共享可写 BSS。
2. Host 通过两个 EP 交替执行 DMA，把每个目标 die 的独立挑战值写入 DDR；由另一 EP 的 BAR 读回核对。
3. 每个工作核读取自己的 local DDR 和全部目标 die 的 global DDR 挑战值，再向每个目标 DDR 写入包含 round/source/target 的独立结果。目标 die 上每个工作核核对本地 DDR 中所有来源的结果。
4. 两个 EP 分别用 BAR 和 DMA 读回完整结果矩阵。八 die 每轮有 `48 × 8 = 384` 个独立结果，其中跨 die 336 个，覆盖两个 Unit 的双向互访；执行两轮并使用不同数据，避免旧结果误判。
5. 两轮之间对 EP0 执行 FLR，恢复该 EP 的 BAR/Command。Spike 不重启，EP1 保留可见数据，第二轮继续由全部核完成。最后通过独立测试控制页和 HTIF 检查固件结束。

探针直接执行 RISC-V 整数 load/store 与 fence，不模拟卡内链路跳数或拥塞。启动复用现有 dispatcher；结束使用探针自己的控制页及 HTIF，未使用旧 32 项完成区或 busy 位图，因此不能据此宣称八 die 的 dispatcher 完成 ABI 已修好。48 个工作核均有独立可判定数据输出。

## 4. 本地验证结果

| 检查 | 结果 |
| --- | --- |
| 带适配器的独立源码构建 | 从原始提交和归档完整 configure/make，通过 |
| 四 die global 实际互访 | 24 个 MCU/NPU，416 项检查通过 |
| 八 die global 实际互访 | 48 个 MCU/NPU，1592 项检查通过 |
| Spike 共享 DDR 拒绝路径 | 四/八 die 共 18 项：有效输入、缺区域、重复基址、FD 别名、只读、未密封、错误大小、拓扑及未知区域，通过 |
| P6 Python 单元检查 | 配置及实际 Unix FD 传输/关闭/截断/别名/权限，6 组通过 |
| QEMU 内存/DMA 回归 | 四/八 die Gen4/5，376 项通过 |
| 适配后 Spike 无共享选项的模型构造 | 四/八 die 拓扑与 global 映射通过 |
| 旧 P5 全套 | protocol、calibration、tasks、irq-errors、faults、communication2/8、linux2/8，通过 |
| P1 服务与发布版 Native 会话 | 3 + 1 组通过 |
| QEMU 构建与静态检查 | 构建通过；checkpatch 0 errors/0 warnings；diff 空白检查通过 |
| 旧发布包与原 simulator 仓 | 发布清单 13 项摘要无变化，原仓无本地修改 |

最终证据：

- 构建：`p6/build/shared-ddr-final/source.json`、`p6-adapter.json`、`build-result.json`。
- 实际互访：`p6/evidence/global-p2p-1795424181914531935/results.json`；各 case 保存编译/启动命令、ELF、Spike/QEMU 日志及逐项检查。
- 适配拒绝路径：`p6/evidence/adapter-errors-1795424333828927583/results.json`。
- QEMU 内存：`p6/evidence/memory-1795424183075522436/results.json`。
- 模型构造：`p6/evidence/model-topology-1795424086767149644/results.json`。
- 旧 P5：`p5/evidence/all-1795423886587467056/results.json`。
- QEMU SHA256：`e3c8143c7e669f5d2ffdae929d7f0ecdf023fe17d140c476c65848b2771e646a`。
- 新 Spike SHA256：`3fa0e86dd301d51f936b9e47b4eaaf1f434b2595ae6b8b0a89211d474540fc15`。

运行命令见 [README](README.md)。完整四 die、八 die 和多卡出口仍为未验收。

## 5. 下一步

1. 在共享 DDR 基础上补齐版本化卡级模型生命周期与故障/整卡重启处理，两个 EP 共享同一模型健康状态。
2. 接入四 die 实际任务、NPU 算子、per-die mailbox/IRQ、EP 来源及两级 epoch 的任务完成通知。
3. 明确并实现八 die 48 槽位完成 ABI，修正 busy 位图宽度，再做完成区 31/32/47 边界与 PC 区不重叠检查。
4. Linux 双 BDF 卡级关联、双 EP fabric 端口和多卡验收。
