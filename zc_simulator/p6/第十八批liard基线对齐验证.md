# 第十八批：P6 Spike 对齐 liard_qemu_pcie

本批为内部功能调试实验，不用于 QEMU 上游贡献。

本文记录首次 liard 集成时的版本、摘要与回归。后续格式整理已在同一集成分支追加提交，当前格式、构建和验证见[第十九批记录](第十九批Spike格式化验证.md)；`patches/0001-p6-liard.patch` 现包含完整提交序列。

## 当前版本

实际分支名是 `liard_qemu_pcie`。已将 QEMU P6 Spike 适配迁移到该分支已合入 main 的固定提交上，默认模型入口已经切换，软件启动命令不变。

| 项目 | 值 |
| --- | --- |
| simulator 原仓 | `/data/simulator/seal/sim_bak/simulator` |
| liard 基线 | `fa4b36d1235b589d01e2cc08c090bb09c0b88a9c` |
| smart_model gitlink | `f8bfd8a2804e6160c23c59fb5bf50e5d93d2ccda` |
| 本地集成分支 | `p6/qemu-liard-fa4b36d1` |
| 首次集成提交 | `b151b492654e9a553482d03e68c32f45601a93d0` |
| P6 源码 | `build/liard-fa4b36d1/source/riscv-isa-sim` |
| P6 二进制 | `build/liard-fa4b36d1/objects/spike` |
| 默认选择 | `model_paths.py` |

原 simulator 工作区仍在原 liard 分支，工作区和原索引未改动；集成提交位于独立分支，尚未推送 simulator 远端。本次 QEMU 提交包含基线选择、适配脚本、补丁导出工具、文档与验证记录；尚未推送 GitHub。本批未重编译 QEMU，未新建 qcow2，也未运行长时间稳定性测试。

## 合入软件分支

同一 simulator 原仓可直接合入已验证的集成提交：

```bash
cd /data/simulator/seal/sim_bak/simulator
git switch liard_qemu_pcie
git merge --ff-only p6/qemu-liard-fa4b36d1
```

`--ff-only` 适用于 liard 仍在本次基线的情况；如果软件同事已有其他提交，应在自己的工作分支执行 `git merge p6/qemu-liard-fa4b36d1`，按实际改动处理冲突。其他克隆可以先从这台服务器的 simulator 仓库 fetch 集成分支，或在包含基线的分支用 `git am /path/to/qemu/zc_simulator/p6/patches/0001-p6-liard.patch` 应用 [Git 邮件补丁](patches/0001-p6-liard.patch)。首次补丁为一个提交，父提交是上述 liard 基线。

后续 QEMU 适配开发完成并构建验证后，从 QEMU 仓库导出：

```bash
python3 zc_simulator/p6/export_simulator_patch.py \
  --work zc_simulator/p6/build/liard-fa4b36d1 \
  --branch p6/qemu-liard-fa4b36d1 --update-branch
```

工具核对已安装源码及构建摘要，使用临时 Git 索引生成提交；相同内容不重复提交，变更内容在集成分支追加提交，因此软件后续可继续 merge。集成分支被任何 worktree 检出时拒绝更新，避免改变使用中的工作区。导出的 `.patch` 包含固定基线以来完整邮件序列；已合入初版的软件工作分支应使用 Git merge 获取新增提交，不重复 `git am` 整个序列。工具实测覆盖真实克隆的 `git am`、增量祖先关系、原工作区/索引保护和已检出分支保护。

以后软件 liard 继续前进时，需要重新指定基线、构建和验证；不会自动追踪外部分支 HEAD。以上流程仅包含 simulator 内的 Spike 适配；QEMU 设备模型等仍在 QEMU 仓维护。

## 改动边界

相对 liard：修改 8 个原文件，新增 8 个辅助文件，共 761 行增加、23 行删除，全部位于 `riscv-isa-sim`。`smart_model` 及其他 simulator 代码保留基线内容。完整文件列表见补丁及静态审计的 `isolated_source_delta`。

迁移保留 liard 原生 `--pcie-socket`、FD 共享 DDR 和共享 mailbox/HDMA 轮询路径；P6 共享内存、多 die dispatcher、PCIe 代理与每 die mailbox 通过原有 P6 参数启用。原生 PCIe 协议仍按原设计用于单 die，不能将其理解为自动支持多 die；P6 多 die 使用客户 P6 启动入口。两套 FD/协议不混用。

原 main 基线仍可应用更新后的适配器，生成的 16 个源文件与原验证构建逐字节一致。旧发布 `simu/current` Spike 与 P0—P5 已跟踪源码未修改。

## 构建复现

在 QEMU 仓库根目录执行，`--work` 必须不存在：

```bash
python3 zc_simulator/p6/build_source.py \
  --simulator /data/simulator/seal/sim_bak/simulator \
  --revision fa4b36d1235b589d01e2cc08c090bb09c0b88a9c \
  --work zc_simulator/p6/build/liard-fa4b36d1 --jobs 16 \
  --p6-shared-ddr --p6-dispatch-v2 --p6-pcie-proxy \
  --p6-mailbox --p6-legacy-completion --p6-hardware
```

默认 `--revision` 为 `model_paths.py` 的固定提交；通过归档取源码及对应 smart_model gitlink，不依赖原仓当前检出分支或工作区修改。

## 本轮验证

23 份结果共 **11779 项检查通过**，另有 **229 项静态与原功能保护检查通过**，包括四/八 die 全核 global DDR 全互访、真实 CP 与完成通知、八卡 Gen5、跨卡 CP→mailbox→IRQ→ACK、双 EP ATU/HDMA、24/48 槽调度、旧 BIN、适配器保护、参数拒绝与逐笔地址链核对。

双终端 console、Ubuntu 桌面及双终端 Ubuntu 均实际完成启动与运行；Ubuntu 两入口各验证 Host 下载、CP、IRQ、两轮重载。第一次双终端 Ubuntu 尝试与桌面占用同一镜像发生冲突，被状态保护拒绝；待桌面退出后按顺序重跑通过，该失败尝试保留在 evidence，不计入通过数。未额外安装或更换镜像。

liard 原生协议验证覆盖异常连接、握手、共享 FD 交接、启动、PING、QUIESCE、RESET、再次启动、STOP、子进程回收。独立构建需显式指定 system config，复验：

```bash
ZC_NATIVE_SPIKE=$PWD/zc_simulator/p6/build/liard-fa4b36d1/objects/spike \
ZC_NATIVE_SYSTEM_CONFIG=$PWD/zc_simulator/p6/build/liard-fa4b36d1/source/riscv-isa-sim/smart/sm_system.cfg \
python3 -m unittest discover -s zc_simulator/native/tests -p test_session.py -v
```

该协议测试不代表对软件全部业务 workload 的验收；原 native 模式未专项重跑 Host HDMA/共享 mailbox 全套功能，P6 模式的 ATU、HDMA、mailbox 与原无 P6 flag 的真实 mailbox IRQ 已验证。

本机完整索引为 `evidence/liard-results.json`，静态审计为 `evidence/customer-static-v18.json`。可追溯的小型构建记录与结果副本保存在 [validation/liard-fa4b36d1](validation/liard-fa4b36d1)，大日志、源码副本和对象不进入 Git。

QEMU SHA256：`1560dddd6aeb0bdc8b2d10204a4661322191aa1749b6f9d05e0e5ec54a932d52`。

P6 Spike SHA256：`de9d3651dcb6d6732368e445b2cd0fec371f43021b35f864200ec9090a015a69`。
