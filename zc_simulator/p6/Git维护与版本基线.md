# Git 维护与版本基线

维护目标为私有仓库 `https://github.com/hurryqin123/qemu`。保留原仓提交历史及作者记录，不重写原作者身份，不向 QEMU 上游提交本地实验代码。

## 版本划分

- `p6-before-development`：原 QEMU 项目最后一个 P6 前提交 `b896b64021771703f1fac7b79a20ab177649509b`，包含此前 P0—P5、桌面及双终端流程。本次迁移直接推送该提交及其祖先，无需复制代码或制造一份重复基线提交。
- `p6-main-42ad3662-v1`：在上述基线之上的独立 P6 提交，包含双 EP、四/八 die、共享 DDR、SYS_PA/PCIe 路由、ATU/HDMA、mailbox IRQ/ACK、逐笔日志、软件入口与文档；Spike 基于 simulator main `42ad36622c316875d81fd10b6fdc2921beb72e35`。
- `main`：本账号后续维护分支。

原同事远端保留为 `legacy-origin`，新账号远端使用 `origin`；`upstream` 保留原 QEMU 官方地址。迁移只推送本维护分支及上述两个标签，不使用 `--mirror` 或强制推送。上述说明是版本规划；实际远端是否完成以 `git ls-remote origin` 为准。

## 本次纳入的文件

QEMU P6 模型 `hw/misc/zc-pcie-p6*`、`include/hw/misc/zc-p6-*`，P6 源码/配置/适配器/固件/Host 驱动/回归脚本/文档，`zc_simulator/tools/p6`，现有 CLI/桌面的 P6 接入，以及相关使用说明与互联参考 PDF。

可追溯的小型验证与构建记录保存在 [validation/main-42ad3662](validation/main-42ad3662)。`summary.json` 记录基线、模型版本、二进制摘要和检查数；其他 JSON 为本机实际构建和测试记录的原样副本。索引中 `evidence/` 路径是本机完整日志的位置，不表示这些大日志已提交。源码摘要可核对本提交中的源文件；本机绝对路径及旧 Git 状态属于记录当时的环境。

`build/`、`evidence/`、`runs/`、qcow2、共享 DDR backing、socket、缓存和测试日志不新增进 Git。P5 原已跟踪的发布 runtime 继续作为原历史的一部分保留。

## Spike 源码维护方式

Git 保存 simulator 固定提交信息、P6 适配脚本及新增 C/C++ 辅助源码；完整 simulator 快照和编译对象留在忽略的构建目录，不重复提交。

当前开发改为 `liard_qemu_pcie@fa4b36d1` 基线，按 [第十八批记录](第十八批liard基线对齐验证.md) 在 `zc_simulator/p6/build/liard-fa4b36d1` 重建。simulator 提交和 smart_model gitlink 均固定，不自动跟随外部分支变化。原 `p6-main-42ad3662-v1` 标签仍指向此前 main 基线版本。

simulator 原仓已有本地集成分支 `p6/qemu-liard-fa4b36d1`，基于 liard 基线追加提交；可通过 Git merge 合入软件工作分支。QEMU 保存对应 [Git 补丁](patches/0001-p6-liard.patch) 和 `export_simulator_patch.py`，支持后续在集成分支追加提交；没有推送 simulator 远端。原仓当前检出分支及工作区未改动。集成分支后续增加了 clang-format 格式整理提交，原提交不重写；最新补丁包含完整提交序列，详见[第十九批记录](第十九批Spike格式化验证.md)。

查看版本及后续开发：

```bash
git remote -v
git log --oneline --decorate -5
git show p6-before-development --stat
git diff p6-before-development..main --stat
git switch -c work/my-change main
```

GitHub 授权凭据只存放在本机凭据配置，不加入仓库；本仓新提交使用 `hurryqin123` 与 GitHub noreply 邮箱，原提交作者记录保持不变。
