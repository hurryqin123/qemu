# 第十四批：双入口、Ubuntu 桌面重载与旧 BIN

本批为内部本地实验，不用于 QEMU 上游贡献。验收按客户流程执行：启动环境后，由 Host 软件配置 ATU、下载自己的 BIN、启动、验数和换镜像。启动器不自动运行 CP demo，也不预装测试 ATU。

## 软件使用流程的验收口径

后续状态：本页保留第十四批的历史结果；原 HDMA/ATU 补齐、跨卡 mailbox IRQ/ACK 和当前回归见[第十五批记录](第十五批硬件寄存器与跨卡同步验证.md)。下面标注的当批缺口不代表当前仍未实现。

2026-11-30 用户明确：要求 P6 与 P5 的软件使用流程一致。ATU、HDMA、mailbox、ECLIC 属于硬件驱动接口，寄存器偏移、位定义、读写副作用、完成/清除及中断行为必须保持一致；多 die/双 EP 通过实例选择及 SYS_PA 寻址扩展。允许调整设备枚举、节点、拓扑参数及业务软件约定，不要求整个旧程序原样运行，但不能要求硬件驱动改用实验寄存器。软件应能够自行完成以下流程，不依赖测试 demo 自动配置或运行任务。

| 使用步骤 | 当前验证情况 |
|---|---|
| 启动环境，随后由软件接管 | 双终端 CLI、Ubuntu 桌面均已验证；支持不预装业务 BIN |
| 软件配置 PCIe/ATU | Host 程序自行枚举 BAR 并配置 ATU，已验证 |
| 软件下发自己的 image 并启动目标核 | 独立 BIN 下载、软件 monitor 启动及 cfg 装载已验证；任意客户 image 不据此宣称通过 |
| 等待任务完成并读取结果 | 实际 CP、卡内 mailbox/IRQ、数据读回已验证；业务固件需有自己的 ready/完成约定 |
| 停止业务并换 image，再次运行 | 按卡重载、双 EP 恢复及其他卡保持已验证；重载前需由软件停止业务，任意固件自动 drain 尚未提供 |
| 跨卡传输后通知对端消费并等待应答 | 跨卡 CP 已验证；目的卡 mailbox IRQ 与应答闭环尚未打通 |

硬件接口一致性是发布条件。当前 P6 的 ATU 寄存器位置和 entry 步长沿用既有布局，但转换器仅支持地址匹配子集，尚未支持既有 inbound BAR-match 等模式；P6 的 BAR0 `0x100` DMA 控制是实验接口，尚未提供既有 `0x380000` HDMA 通道寄存器，不能据此认定 HDMA 已兼容。mailbox 保留原寄存器布局并扩展 per-die 状态及目的 IRQ；ECLIC 沿用模型的寄存器实现，但完整一致性仍需对照回归，跨卡 mailbox 尚未接通。原生 `--pcie-socket` 是否需要另行支持，取决于软件是否实际使用该连接方式。历史证据中的“旧程序原样切换验收 false”不等同于所有硬件接口均不兼容；既有 P6 实验驱动测试也不等同于硬件接口一致性验收。此处修正验收口径，不改写历史测试结论。

## 已完成

原 `cli/spike.py` / `cli/qemu.py` 双终端入口支持 P6 串口和 Ubuntu 桌面；原 `desktop/desktop.py` 支持显式选择 P6。P5 默认不变。复用已有 Ubuntu qcow2 和 seed，在来宾中为其实际 6.8 内核构建 P6 驱动；原 P5 驱动、工具和磁盘启动流程保留，不复制新的大磁盘。

`desktop/terminal.py`、`control.py ssh/status/stop` 可继续用于 P6。非默认状态目录须通过 `ZC_DESKTOP_STATE` 指向同一路径。P6 驱动节点仍是 `/dev/p6_cN_eN`，DID 仍为 `16c3:abce`；这不是原 host-demo 驱动 ABI 的兼容声明。

P6 的 `device_reload.py` 增加可选 `--die`（默认 0）。控制器先复制完整输入、校验摘要、映射和重叠，再检查 Host 客户端和 DMA 空闲，最后写入 pending 配置并整卡重启。服务必须先回收旧模型，才接收新 backing、装载并启动新模型。一次重载影响目标卡全部 die；只替换指定 die 的 MCU0/NPU0 BIN，其余 cfg 项保留并重新启动，不是单核热替换。

整卡重启清除两个 EP 的 ATU 和 MSI-X。来宾重绑定两个 EP 的驱动，恢复其 MSI-X；Host 软件须重新配置目标卡 ATU，并按自己固件约定检查 device ready。控制器成功结果只表示配置已被服务确认、传输可用，**不表示任意客户固件的 SCU/IPC 已就绪**。Host 应先停止所有提交及核上任务，避免重载中途访问卡内存；当前检查能发现打开的 Host 客户端、Host DMA 和 P6 任务，但不提供任意客户核程序的自动 drain 协议。超时不承诺回滚。

修复终端 A 不退出、仅重启终端 B 的会话编号问题。epoch 现在按 QEMU 进程身份和创建时间隔离；同一进程仍拒绝非递增 epoch，不同进程可从 1 开始。新进程日志写入 `connection-N/epoch-M`，旧写进程回收后才接受下一会话。

隔离 Spike 增加旧 BIN 完成写法兼容：`0x7c000010 + 4*slot` 可采用 die 内 0..5、连续 0..47，或 die×32 的稀疏编号。实际完成对象由发起 hart 确定，地址不能冒用其他核。修复 P6 ECLIC 向量表访问：本地 DDR1 中的 `mtvt` 表通过发起核地址转换读取，避免误走总线 MMIO。原始 simulator 源码、smart_model 和发布的 `simu/current` 均未修改。

本地 `build/shared-ddr-final` 已增量重建。新构建可在已有 shared-DDR / dispatcher-v2 / PCIe-proxy / mailbox 参数后追加 `build_source.py --p6-legacy-completion`；已有隔离构建按顺序安装 mailbox 后执行 `apply_legacy_completion.py --work <隔离构建目录>`，再在其 `objects` 内执行 `make -j4 spike`。不要在原 simulator 仓安装此适配层。

## 使用方法

桌面入口（没有 cfg 时只启动软件 monitor，等待 Host 下载和启动）：

```bash
python3 zc_simulator/desktop/desktop.py --platform p6 --dies 8 --cards 8
python3 zc_simulator/desktop/terminal.py
python3 zc_simulator/desktop/control.py status
```

可追加 `--cfg /absolute/path/firmware.cfg`，或 `--mcu-bin` / `--npu-bin`。BIN 链接入口须与 cfg 一致；无 cfg 时默认 MCU0 为 `0x40000000`，NPU0 为 `0x4000000000`。软件 monitor 是当前提供的装载器，不是硬件 BootROM 的替代声明。

双终端入口（不指定 cfg/BIN 时先起空闲装载器，业务镜像由 Host 随后下发）：

```bash
python3 zc_simulator/cli/spike.py --platform p6 --dies 8 --cards 8 \
  --mode backend --work zc_simulator/p6/runs/customer-spike
python3 zc_simulator/cli/qemu.py \
  --backends zc_simulator/p6/runs/customer-spike/backends.json \
  --guest desktop --work zc_simulator/p6/runs/customer-qemu
```

已有镜像需要开机自动装载时，终端 A 可追加原有 `--cfg /absolute/path/firmware.cfg`，也可以使用 `--mcu-bin` / `--npu-bin`。

来宾内重载，保留未指定的镜像/入口：

```bash
sudo python3 /opt/t100/p6/device_reload.py --card 0 --die 7 \
  --mcu-bin /path/to/new-mcu.bin
```

需要配置不同 core、不同入口或数据布局时使用完整 cfg；`--die` 仅指定 MCU0/NPU0 的便捷替换。旧 `--ipc-offset` 表示 P5 BAR4 IPC，不可用来冒充 P6 SYS_PA ready 检查。

## 验证与范围

`run_customer_desktop.py` 实际启动 Ubuntu、SSH 和 xrdp，来宾编译 Host 程序，自行枚举 BAR、配置 ATU，运行真实 NPU CP 和 MCU mailbox/IRQ，再读回数据。不是 QTest 预装内存，也不向 P6_TASK 提交。

已通过：桌面入口和双终端桌面入口各自完成 8 卡×8 die，16 个 EP、192 次 CP/IRQ；双终端桌面另测 2 卡×4 die，4 个 EP、24 次 CP/IRQ；2 卡×8 die 桌面首轮也通过。最终双终端八卡测试未指定任何业务镜像，先启动空闲环境，再由 Host 下发。两轮不同 BIN 均真实执行。每轮整卡重载后，两个 EP 都可读回新程序写出的不同结果，DMA MSI-X 恢复；其他卡的 epoch、进程数量和已写数据保持。空 BIN 和打开 Host 客户端的重载会在复位前拒绝。

原 CLI 8 卡×8 die 的所有 384 个业务核执行完成；同一终端 A 下重启 QEMU 后再次完成。旧完成寄存器的 local/flat/sparse 三种编号各验证 48 个业务核，冒用完成地址引发访问异常且不完成其他核。原 simulator 的 split MCU0/NPU3 BIN 由未改动生成器在 P6 目录生成：die0 使用原 cfg；die7 只改 cfg hart 和数据 SYS_PA，不改 BIN。真实 IRQ19 和 DDR 交换结果通过。

同一 Ubuntu 磁盘从 P6 关闭后切回 P5，原双卡驱动、Host DMA、跨卡 HDMA、file IPC、异步轮次、C 库和原重载流程通过。原双终端 P5 回归也通过。桌面仅验证 xrdp 服务和 SSH 内操作，没有把 RDP 图形会话登录列为已验证项。未执行长时间稳定性测试。

证据统一在 `evidence/customer-results.json`。各目录包含 `results.json`、来宾日志、实际命令与服务事件；旧版本证据保留其当时二进制摘要，不覆盖为新摘要。

## 严格 ABI 兼容与其他未验收范围

两种启动入口和上述 P6 使用流程已打通，**客户旧程序原样切换的整体验收仍为 false**。原 host-demo 驱动的 `/dev/test_dma_*` / BAR2 / SCU / IPC / HDMA ABI 尚未移植到 P6；发布版原生 `--pcie-socket` 不识别 P6 会话；cfg 的 L1 文件仍明确拒绝。不能用新驱动和软件 monitor 的测试结果宣称这些接口兼容。跨卡 mailbox、计算算子和长时间稳定性也不在本批结论中。
