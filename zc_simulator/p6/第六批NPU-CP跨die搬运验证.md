# 第六批：NPU DMA CP 跨 die 搬运

日期：2026-11-24。内部本地功能仿真实验，不用于 QEMU 上游贡献。

本批按 CP 搬运范围实现：Host 从任一 EP 提交任务，经同一个 Spike 后端的 dispatcher v2 启动真实 NPU 核，执行自定义 DMA CP 指令，完成 global DDR1 到 global DDR1 的拷贝。结果通过两个 EP 的 Host DMA 分别读回。没有新增 Spike 源码适配或重新构建 Spike。

## 指令如何生成

依据原 simulator 的 `riscv-tests/dma/dma.c:store_vector_to_dmacp`、`riscv-tests/multi_chip/mchip_test.c`、`smart/sm_insns.cc:dma_get_params` 和 `smart/sm_common.h:DMACPDesc`。多 chip 示例本身已经给出了 global DDR CP；P6 复用这些编码规则。

新增 [runtime/dma_cp.S](runtime/dma_cp.S) 包装函数，输入是 16 个 uint64_t，共 128 字节的描述符：

```asm
li t0, 0x6600
csrs mstatus, t0                 # 使能向量/浮点状态
li t0, 32
vsetvli zero, t0, e32, m2, ta, ma
vle32.v v0, (a0)                 # 描述符进入 v0/v1
.word 0x4020150b                # DMA CP，矩阵 activation，8 bit，2D
.word 0xf0000e0f                # 增强 fence，等待引擎空闲
fence rw,rw
```

普通 RISC-V 汇编器无需认识 NPU 助记符，自定义指令由 `.word` 生成。C 部分仍以 `rv64imac_zicsr` 编译，包装函数单独 `.option arch,+v`，防止 MCU 的标量路径被编译器自动改为向量指令。

对每个 NPU 核分配的 `B` 个连续 32 字节块，描述符如下；所有未列字段为 0：

| uint64_t 索引 | 数值 | 含义 |
| --- | --- | --- |
| 0 | `1ULL << 54` | normal transport，DDR 到 DDR |
| 1 | source global 地址 | 含 chip/die/global 位的完整地址 |
| 2 | destination global 地址 | 同上 |
| 4、6 | `32ULL << 32` | source/destination stride1 = 32 字节 |
| 5、7 | `B` | stride2 = B |
| 10、11 | `1 | (32ULL<<16) | (B<<40) | (1ULL<<56)` | box dimensions = [1,32,B,1] |

固件按 rank 把总块数分为互不重叠的连续片段；没有分到块的选中核直接完成。每个实际发出 CP 的核在增强 fence 返回后写入自己的字节数，固件汇总诊断 mask，再发布任务完成。这里不使用 CPU memcpy 代替 CP。

模型的 `sm_box.cc:sm_get_dma_cp_box` 已在 `--glb-en` 下对 source/destination 调用 `set_remap_addr`。地址沿用 `(chip<<42)|(die<<40)|(1ULL<<39)|local`。例如 chip0/die0 DDR1 是 `0xc000000000`，chip1/die0 是 `0x4c000000000`；单卡八 die 使用两个 chip/Unit、每个四 die。

## 任务接口与隔离

沿用 [第五批](第五批Host任务队列与EP完成验证.md) 寄存器、身份、额度、ACK、MSI-X 和复位规则；新增 `opcode=2`（`P6T_DMA_CP`），`opcode=1` 的 XOR32 保留。须显式 `task-queue=on`、session supervisor 和 dispatcher v2，旧 P0–P5 默认入口不进入此路径。

CP 输入约束：

- 只允许 NPU 槽位：每组六槽的 2、3、4、5。八 die mask 为 `0xf3cf3cf3cf3c`，四 die 使用其低 24 位。MCU 或混合 MCU mask 拒绝。
- source/destination 都是有效 global DDR1，起始地址和长度必须 32 字节对齐。
- `words` 仍以 4 字节为单位，CP 允许 8..4096、且为 8 的倍数，即 32 字节..16 KiB。
- `seed` 必须为 0。允许完全原地操作，拒绝部分重叠、DDR0、未知 die、越界及固件栈区。
- gate 沿用实验暂停机制。调用方负责缓冲区同步，不能在旧 active task 排空前复用缓冲区；EP FLR 丢弃旧完成但不会立即停止旧核或回滚内存。

共享任务描述符新增可观察诊断：相对 `P6T_BASE=0x20200000` 的 `0x70` 为实际发出 CP 的 64 位 mask；`0x80 + slot*2` 为每槽 uint16_t 搬运字节数。诊断属于当前卡内任务，下次任务会覆盖，读取应在下一任务派发前进行，不代替 EP 持久完成记录。

## 复现与证据

在仓库根目录执行，复用已有隔离 Spike 构建：

```bash
ninja -C build -j4 qemu-system-x86_64
python3 zc_simulator/p6/run_host_tasks.py --dma-cp \
  --spike zc_simulator/p6/build/shared-ddr-final/objects/spike \
  --system-config zc_simulator/p6/build/shared-ddr-final/source/riscv-isa-sim/smart/sm_system.cfg
```

去掉 `--dma-cp` 仍运行原 XOR32 回归。新增模式自动编译固件、启动 supervisor/QEMU、先四 die 后八 die。检查包含：

- 四 die 的 12 条、八 die 的 56 条有向跨 die 路径，包含同 Unit 及跨 Unit 双向搬运。
- 两个 EP 交替提交，两个 EP 均 DMA 读回；源数据不变、目标数据正确、源和目标前后各 32 字节保护数据不变。长度覆盖 32、544、16384 字节。
- 全部 16/32 个 NPU 核真正解码 DMA；检查实际 CP 描述符日志、分片字节计数和 mask，模型没有 warning/error。
- 全 NPU 分工、跨 32 位 mask、同 die 独立缓冲区、原地、小任务中部分选中核没有分片，以及同会话 CP → XOR32（含 MCU）→ CP。
- 两 EP 同号任务、额度/ACK、独立 MSI-X、active/queued EP FLR、模型强杀、整卡重启、QMP reset、旧 backing 和旧 ACK 隔离。
- 非法 CP MCU mask、seed、长度和地址对齐拒绝；原有非法地址、栈区和重叠拒绝检查保留。

最终 CP 证据：[dma-cp-1795492364641974277/results.json](evidence/dma-cp-1795492364641974277/results.json)。四 die 343 项、八 die 1003 项通过；日志分别记录 101、186 次 CP 描述符解码。每个 case 下保存编译命令、固件、QEMU 命令、服务日志及每个 epoch 的 Spike 日志。

原 XOR32：[host-tasks-1795492364643078350/results.json](evidence/host-tasks-1795492364643078350/results.json)，四/八 die 各 129 项通过。协议注入：[host-task-protocol-1795492364639653732/results.json](evidence/host-task-protocol-1795492364639653732/results.json)，38 场景通过。旧 P6 内存/DMA：[memory-1795492378508872765/results.json](evidence/memory-1795492378508872765/results.json)，Gen4/5 共 376 项通过。

旧 P5 全套九步回归：[all-1795492378497974455/results.json](../p5/evidence/all-1795492378497974455/results.json)，协议、校准、任务、中断/错误、故障、两/八卡通信及两/八卡 Linux 全部通过。P6 六项单元、Native 一项单元、固件 `-Wall -Wextra`、Python 编译、QEMU 构建及格式检查通过。

汇总和源码/产物摘要：[dma-cp-results.json](evidence/dma-cp-results.json)。本批 QEMU SHA256 为 `5650e6fb0796f9166cb465deebaaeafba862d38bfa8bec13f0851c6b59b41bfa`；Spike 沿用 `47c018cd8b2da03cf2a25e056736f7b0e2d37f313828047ad8a6fb48f14ed17e`，没有重建。原 simulator 仓及子模块保持干净，旧发布 `simu/current` 和 Spike 摘要核对未变。

本批完成的是 CP 连续 DDR 搬运功能闭环。tensor 计算、L1 传输、复杂 reshape/transpose、per-die mailbox/IRQ、多项完成队列、Linux Host 驱动和多卡任务还未验收；互联时序、带宽和缓存一致性也不在此结果范围。每 EP 仍为一个额度，卡内串行派发，完整 `model_ready` 仍为 0。
