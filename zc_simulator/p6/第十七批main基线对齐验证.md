# 第十七批：P6 Spike 对齐 simulator main

本批为内部本地功能调试实验，不用于 QEMU 上游贡献。

## 固定基线与默认入口

P6 已从旧 `lilia_TAM` 快照切换为 simulator **main 的固定提交**：

| 项目 | 值 |
| --- | --- |
| simulator 原仓 | `/data/simulator/seal/sim_bak/simulator` |
| main 提交 | `42ad36622c316875d81fd10b6fdc2921beb72e35` |
| main 提交说明 | `[feat] glb_en local ddr addr` |
| smart_model gitlink | `f8bfd8a2804e6160c23c59fb5bf50e5d93d2ccda` |
| P6 完整源码副本 | `build/main-42ad3662/source/riscv-isa-sim/` |
| P6 Spike | `build/main-42ad3662/objects/spike` |
| 默认版本选择 | `model_paths.py` |
| 版本、归档与编译参数 | `build/main-42ad3662/source.json` |
| 构建产物摘要 | `build/main-42ad3662/build-result.json` |

双终端 CLI、Ubuntu 桌面、常驻多卡环境及相关回归入口统一使用新默认构建。软件启动参数、PCIe/ATU 配置、image 装载与重载流程不变；支持显式模型参数的入口仍可使用 `--spike` / `--system-config`。

旧 `build/shared-ddr-final` 的固定基线是 `cfddbeb12da7b63977785aa27fd732f8c1b5d911`，对应 `lilia_TAM`，保留为历史构建。前十六批文档、日志和索引记录的是各自当时的版本，不能当作新 main 二进制的回归证据。历史 `trace-results.json` 保留；当前默认审计使用本批 `main-results.json`。

## 迁移方式与源码差异

直接从 main 提交归档新建快照，再按原顺序安装 shared-DDR、dispatcher-v2、PCIe proxy、per-die mailbox、旧 BIN completion、硬件寄存器传输六层适配。没有将旧快照目录覆盖到 main；旧分支独有的 mid_perf/HBF/Ramulator 扩展不带入 main 快照。

适配器本身可以直接应用到该 main 基线，不需要更改其功能实现。main 原有的 debug 栈空间扩展、global 模式 local DDR 映射及 DMA 修复随基线保留。

完整源码逐文件核对结果：**修改 8 个原文件、新增 8 个适配文件，无缺失文件、无额外源码差异；smart_model 源码与 main gitlink 对应的归档一致。** 解释器缓存不计为源码。

| 修改的原文件 | 作用 |
| --- | --- |
| `spike_main/spike.cc` | 共享 DDR、P6 参数与 PCIe 代理接入 |
| `smart/sm_dispatch.cc` / `.h` | 多 die 任务槽位、栈及完成状态 |
| `riscv/mmu.cc` | mailbox、硬件寄存器及完成通知分派 |
| `riscv/devices.h` / `mbox.cc` | 每 die mailbox 状态和目标 hart IRQ |
| `riscv/processor.cc` | 当前 die 的中断向量读取 |
| `riscv/sim.cc` | 硬件寄存器代理与通知轮询 |

新增文件是 `spike_shared_memory.h`、`spike_pcie_proxy.h`、`p6_dispatch_abi.h`、`spike_dispatch_v2.inc`、`spike_mailbox_mmio.h`、`spike_legacy_completion.h`、`spike_hardware_proxy.h`、`zc-p6-peripheral.h`。各文件安装摘要在构建目录的 `p6-*-adapter.json`；完整差异名单在 `evidence/customer-static-v17.json` 的 `isolated_source_delta`。

`build_source.py` 新增 `--revision`，默认 `main`，并从选定提交的 gitlink 解析 smart_model 版本，不依赖原仓当前检出的分支和子模块 HEAD。源码通过 `git archive` 获取，工作区修改和未跟踪文件不会进入快照。新增单元检查实际构造了 main、其他检出分支及不同子模块 HEAD，验证选择正确且原仓状态不变。

## 构建复现

以下示例使用新的输出目录；`--work` 必须不存在。省略 `--revision` 时读取执行构建时本地 main 的提交；精确复现本批应使用下面的完整提交号。

```bash
python3 zc_simulator/p6/build_source.py \
  --simulator /data/simulator/seal/sim_bak/simulator \
  --revision 42ad36622c316875d81fd10b6fdc2921beb72e35 \
  --work zc_simulator/p6/build/my-main-42ad3662 --jobs 16 \
  --p6-shared-ddr --p6-dispatch-v2 --p6-pcie-proxy \
  --p6-mailbox --p6-legacy-completion --p6-hardware
```

新目录的 `objects/spike` 与 `source/riscv-isa-sim/smart/sm_system.cfg` 可通过模型参数验证。以后 main 更新不会自动替换已验证的默认模型，需要重新构建、验证并更新 `model_paths.py`。

## 本批实测

QEMU 未重编译或修改，SHA256：`1560dddd6aeb0bdc8b2d10204a4661322191aa1749b6f9d05e0e5ec54a932d52`。

新 main P6 Spike SHA256：`14c01a8b683d270a7f6f790cd8960f86c8d14a0f76937a906f09cf7b6365bd65`。

本批 21 份结果共 **11167 个功能/协议/源码适配检查通过**，另外 **223 个静态、归档和原功能保护检查通过**。精确索引为 [main-results.json](evidence/main-results.json)，审计为 [customer-static-v17.json](evidence/customer-static-v17.json)。

| 验证范围 | 检查数 | 证据 |
| --- | --- | --- |
| 适配器重装、基线核对与本地修改保护 | 14 通过 | [hardware-adapter-1796021779046622450](evidence/hardware-adapter-1796021779046622450/results.json) |
| 四/八 die hart 与 DDR 构造 | 8 通过 | [model-topology-1796021521452876454](evidence/model-topology-1796021521452876454/results.json) |
| 四/八 die MCU/NPU global DDR 全互访 | 2008 通过 | [global-p2p-1796021521459161289](evidence/global-p2p-1796021521459161289/results.json) |
| 真实 CP、Host 任务与 mailbox 完成通知 | 1466 通过 | [dma-cp-notify-1796021531130534082](evidence/dma-cp-notify-1796021531130534082/results.json) |
| 双卡八 die 跨卡 CP → IRQ → ACK（192 轮） | 400 通过 | [crosscard-mailbox-2-8-1796021917179630194](evidence/crosscard-mailbox-2-8-1796021917179630194/results.json) |
| 调度适配器、非法拓扑拒绝及未启用 v2 的旧完成流程 | 18 通过 | [dispatch-adapter-1796021561853986202](evidence/dispatch-adapter-1796021561853986202/results.json) |
| mailbox 适配器及未启用 v2 的真实 IRQ | 19 通过 | [mailbox-adapter-1796021561855204343](evidence/mailbox-adapter-1796021561855204343/results.json) |
| 双终端 console 启动、全八 die cfg BIN 及重启终端 B | 18 通过 | [customer-launch-1-8-1796021605227756628](evidence/customer-launch-1-8-1796021605227756628/results.json) |
| Ubuntu 桌面入口：Host 下载、CP、IRQ、两轮重载 | 23 通过 | [customer-desktop-desktop-2-8-1796021605232065164](evidence/customer-desktop-desktop-2-8-1796021605232065164/results.json) |
| 独立固件 PCIe 失败与恢复 | 26 通过 | [firmware-pcie-1796021605230616316](evidence/firmware-pcie-1796021605230616316/results.json) |
| 八卡×八 die，Gen5，CP/mailbox 完成 | 1815 通过 | [multicard-1796021605224931932](evidence/multicard-1796021605224931932/results.json) |
| PCIe 代理安装与参数拒绝 | 7 通过 | [pcie-adapter-1796021734921023501](evidence/pcie-adapter-1796021734921023501/results.json) |
| 共享 DDR 非法描述符拒绝 | 18 通过 | [adapter-errors-1796021734913235473](evidence/adapter-errors-1796021734913235473/results.json) |
| 原始旧 BIN：die0 | 4 通过 | [legacy-bins-die0-1796021734912937506](evidence/legacy-bins-die0-1796021734912937506/results.json) |
| 原始旧 BIN：die7 | 3 通过 | [legacy-bins-die7-1796021734915632006](evidence/legacy-bins-die7-1796021734915632006/results.json) |
| 逐笔日志地址链、通知、ACK 与失败阶段核对 | 780 通过 | [route-trace-v17.json](evidence/route-trace-v17.json) |
| 四/八 die 各核 mailbox IRQ 与跨 die CP 通知 | 300 通过 | [mailbox-1796021779041318557](evidence/mailbox-1796021779041318557/results.json) |
| 四/八 die 24/48 槽调度与恢复 | 3878 通过 | [dispatch-1796021779039394926](evidence/dispatch-1796021779039394926/results.json) |
| 双 EP ATU/HDMA 全通道、描述符、复位和错误 | 326 通过 | [hardware-1796021779041864939](evidence/hardware-1796021779041864939/results.json) |
| 双终端 Ubuntu 入口：Host 下载、CP、IRQ、两轮重载 | 23 通过 | [customer-desktop-two-terminal-2-8-1796021779048648436](evidence/customer-desktop-two-terminal-2-8-1796021779048648436/results.json) |
| Python 单元检查（含 main 选择及子模块 gitlink） | 13 通过 | [unit-main-v17.json](evidence/unit-main-v17.json) |

原 simulator 仓的已跟踪文件未改动；原有未跟踪测试目录未修改、未纳入归档。P0—P5 已跟踪源码没有改动，发布包摘要核对通过，`simu/current` 的 Spike 仍为 `be5144c299cd8604880db67f36399114df7f505f5f85521393f830fc567940d3`。本批未重跑 P5 全套九组；既有第十六批 P5 回归保留，不计入本批检查数。

## 快速复验

在 QEMU 仓库根目录执行：

```bash
python3 -m unittest discover -s zc_simulator/p6 -p 'test_*.py' -v
python3 zc_simulator/p6/run_hardware_adapter.py
python3 zc_simulator/p6/run_crosscard_mailbox.py --cards 2 --dies 8 --access-trace
python3 zc_simulator/p6/run_multicard.py --case 8cards --pcie-gen 5 --task-mailbox
PYTHONPATH=zc_simulator/tools/p5 python3 zc_simulator/p6/run_customer_launch.py --cards 1 --dies 8 --access-trace
PYTHONPATH=zc_simulator/tools/p5 python3 zc_simulator/p6/run_customer_desktop.py --launch desktop --cards 2 --dies 8 --access-trace
PYTHONPATH=zc_simulator/tools/p5 python3 zc_simulator/p6/run_customer_desktop.py --launch two-terminal --cards 2 --dies 8
python3 zc_simulator/p6/audit_customer.py
```

Ubuntu 两种入口须顺序运行，复用同一已有镜像；本批没有新建 qcow2。这里验证的是短时功能和软件使用流程，不包含性能时序或长时间运行。
