# 第十九批：Spike 格式整理与可复现构建

本批为内部本地集成，不用于 QEMU 上游贡献。

## 已完成的格式整理

simulator 集成分支 `p6/qemu-liard-fa4b36d1` 已在原 P6 提交 `b151b492` 上追加格式整理提交 `281bf2579d6b245274afda2d59d283e0a7863fc1`，保留原提交及 liard 基线 `fa4b36d1`。

按该基线仓库根目录的 `.clang-format`，使用 `Ubuntu clang-format version 14.0.0-1ubuntu1.1` 执行 `clang-format-14 --style=file -i`。涉及的 16 个适配文件全部检查，12 个文件产生格式差异，其他 4 个原本已满足格式要求。变动为缩进、换行及等价的相邻字符串拆分，没有增加功能或修改接口。`smart_model` 与 simulator 其他文件未改动。

之后使用 `clang-format-14 --style=file --dry-run --Werror` 检查，零格式违规。独立检查同时核对 16 个文件的安装摘要、分支内容与构建源码逐字节一致，且集成分支仅改动适配文件。

| 项目 | 当前值 |
| --- | --- |
| simulator 基线 | `fa4b36d1235b589d01e2cc08c090bb09c0b88a9c` |
| 集成分支 HEAD | `281bf2579d6b245274afda2d59d283e0a7863fc1` |
| 配置 SHA256 | `aad68e013607e319a1608b6c39ab19db5a2eae84b2be688513cd034d0d926e14` |
| P6 默认构建 | `build/liard-fa4b36d1` |
| QEMU | 沿用原二进制，设备模型未改动 |

## 后续构建不会丢失格式

完整 liard P6 构建的最后一层 `apply_hardware_adapter.py` 自动格式化最终 16 个源文件；它从已校验的 simulator 归档中读取 `.clang-format`，使用固定 major 版本 `clang-format-14`。格式化在临时目录进行并先做 dry-run，成功后才安装到快照，工具失败不会覆盖当前源码。文件摘要、工具版本、格式配置及格式工具源码摘要记录在 `p6-hardware-adapter.json`。

构建主机需要：

```bash
sudo apt install clang-format-14
```

既有完整构建命令不增加新参数，仍见[第十八批构建方法](第十八批liard基线对齐验证.md#构建复现)。其他历史基线的适配输出保留原行为；实测原 main 快照的 16 个生成文件仍逐字节一致。

前层适配器的未格式化输入仍保存在硬件层 baseline 文件中，用于重复安装和校验；不能拿这些中间输入当最终源码。最终源码位于 `build/liard-fa4b36d1/source/riscv-isa-sim/`。QEMU 目录内的辅助源码及生成模板是输入，最终输出在硬件适配层统一格式化。

## 复验和合并

在 QEMU 仓库根目录执行：

```bash
python3 zc_simulator/p6/run_spike_format.py
python3 zc_simulator/p6/run_hardware_adapter.py
python3 -m unittest discover -s zc_simulator/p6 -p 'test_*.py' -v
```

`run_spike_format.py` 检查格式、配置、安装摘要及集成分支内容，证据写入 `evidence/spike-format-*.json`。

simulator 工作区未切换，仍在 `liard_qemu_pcie`。合入集成分支的方法不变：

```bash
cd /data/simulator/seal/sim_bak/simulator
git switch liard_qemu_pcie
git merge --ff-only p6/qemu-liard-fa4b36d1
```

如果软件分支已分叉，应按分支实际情况使用普通 merge。已经合入初次 P6 提交的分支，也可以继续 merge 获取这次格式提交。

QEMU 保存的 `patches/0001-p6-liard.patch` 现为两个提交的完整邮件序列；尚未合入的克隆可 `git am` 整个文件，已经合入初版的分支应通过 merge 获取后续提交。没有向 simulator 远端或 GitHub 推送。

## 本批验证

Spike 已重新编译成功。本轮 19 份结果共 **7021 项检查通过**，另有 **227 项静态与原功能保护检查通过**。其中格式与分支一致性 51 项、适配器安装/重装及修改保护 67 项、四/八 die global 全互访 2008 项、真实 CP/通知 1466 项、双卡跨 die mailbox IRQ/ACK 400 项（192 轮）、八卡 Gen5 1815 项、ATU/HDMA 326 项，以及原生协议、旧 flag 关闭路径、补丁应用及 Python 单元检查。

双终端 console、Ubuntu 桌面及双终端 Ubuntu 均验证通过；Ubuntu 两入口各完成 Host 下载、CP、IRQ 与两轮重载，顺序使用同一已有镜像。逐笔地址链及故障恢复检查通过。

新 Spike SHA256：`5570c6d23174d77b51929ff79a3c4bd0a003ff82c451cff71e61dafe40b34bee`。

完整索引是 `evidence/format-results.json`，静态审计是 `evidence/customer-static-v19.json`。小型记录保存在 `validation/liard-format/`；第十八批记录保留为格式整理前的历史证据，不当作本批新二进制的测试结果。

本批不包含软件全部业务 workload、CI 全仓 lint 或长时间稳定性测试；格式要求的检查范围是这次 Spike 适配的 16 个源文件。
