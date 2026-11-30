# 第八批：8 卡常驻环境、固定映射与 Linux 接入

范围：内部本地功能仿真实验，不用于 QEMU 上游贡献。使用现存隔离 Spike 构建，本批没有更改原 simulator/smart_model 源码或 `simu/current`。不新增 qcow2 镜像，不复制 Spike 源码构建目录。

本批提供两种入口：后台常驻的 QTest 控制环境，以及 Linux 内核实际枚举、P6 实验驱动和用户态程序。后者可以自动验证后退出，也可以保留串口 shell。8 卡均为每卡 8 die、双 x8 EP，每卡一个 Spike；PCIe 为功能路由，未加入 TLP 时序、带宽或拥塞模型。

## 常驻功能环境

在仓库根目录执行：

```bash
python3 zc_simulator/p6/p6_cluster.py start
python3 zc_simulator/p6/p6_cluster.py status
python3 zc_simulator/p6/p6_cluster.py routes
python3 zc_simulator/p6/p6_cluster.py map

# 卡0 chip1 发起，源 DDR 在卡0线性 die4，目的为卡7线性 die7，经对端 EP1 进入。
python3 zc_simulator/p6/p6_cluster.py copy --card 0 --peer 7 --chip 1 --source-die 4 --die 7 --ep 1 --size 544
# 同一目的窗口读取到卡0；较大的逻辑请求按设备报告上限切分；当前新固件不设默认软件限额，受长度字段和有效映射范围约束，见第十批。
python3 zc_simulator/p6/p6_cluster.py copy --card 0 --peer 7 --chip 1 --source-die 4 --die 7 --ep 0 --size 1049120 --read
# 卡内 global 互访。
python3 zc_simulator/p6/p6_cluster.py copy --card 0 --peer 0 --chip 1 --source-die 4 --die 7 --size 65568
python3 zc_simulator/p6/p6_cluster.py stop
```

默认运行目录为 `p6/runs/current`，可以用全局参数 `--run /tmp/my-p6` 隔离多个实例；该参数放在 `start/status/copy/stop` 之前。运行目录须满足 Unix socket 路径长度限制。`start` 返回后环境继续运行，`stop` 等待清理；相同目录重复启动会拒绝，并保留原配置。独立实例使用各自 backing、控制 socket 和服务。

`state.json` 记录进程和 session 日志目录；`addresses.json` 给出十六进制 ATU 表；session 下保存 QEMU 命令/日志、固件编译命令、每卡模型日志、每次成功搬运记录 `copies.jsonl`。`routes` 会读取实际 ATU 寄存器并校验。启动、停止、进程故障测试均检查 QEMU/服务/Spike 回收；独立启动路径设置父进程死亡信号，避免控制进程被 SIGKILL 后遗留运行模型。

控制命令串行处理；长搬运期间其他控制请求会排队。`copy` 是带数据初始化和核对的实验命令：先使用 Host DMA 准备源数据/目的毒值，全部真实 NPU CP 完成后再从两端 EP 读回目的、检查源不变与前后32字节哨兵。分片数据使用带地址/任务身份的 SHAKE256 序列，避免周期数据掩盖分片错位。不能将此命令视为任意业务内存的无损复制接口。

## 固定地址规划

配置入口为 `profiles/8cards-fixed.json`，校验实现为 `p6_layout.py`。拓扑、Gen4/5、BAR大小/基址、每die窗口大小、DDR偏移、外部low39起点/步长、各chip出口EP均可配置。矛盾字段、重复JSON键、重叠/越界/对齐错误在启动资源前拒绝。

默认每EP BAR4为32 GiB；每die开放DDR1偏移32 MiB起的32 MiB数据窗口。8个窗口连续占据256 MiB PCIe空间。每目标EP需要8条inbound；每源EP给其他7卡的14个EP各配置一条outbound，共14条，不超过32条entry。映射在启动时一次安装，任务间无需重配。

设 `j=card*2+ep`，`n=chip*4+die`：

```text
BAR4(j)                 = 0x1000000000 + j * 0x800000000
目的die PCIe窗口起点      = BAR4(j) + 0x100000 + n * 0x2000000
目的die inbound Target  = (0xc000000000 | (n << 40)) + 0x2000000

外部low39窗口起点         = 0x10000000 + j * 0x40000000
CP外部SYS_PA             = (1<<44) | (发起chip<<42) | (1<<39)
                           | (low39窗口起点 + n*0x2000000 + 数据偏移)
outbound输入             = (3<<39) | low39
```

外部地址 sysid=1、chip为发起chip、出口die固定0、global=1；inbound输出 sysid=0、global=1、chip/die为真实目的。卡内跨die只用global SYS_PA。

以前述卡0chip1向卡7die7/EP1写入为例，实际起始地址为：

| 阶段 | 地址 |
|---|---|
| CP源SYS_PA，卡0 chip1/die0 | `0x4c002000000` |
| CP目的SYS_PA，卡0 chip1出口die0 | `0x1483de000000` |
| outbound输入NOC_PA | `0x183de000000` |
| PCIe地址，卡7 EP1 BAR4内部 | `0x880e100000` |
| inbound输出，卡7 chip1/die3 | `0x7c002000000` |

各阶段保留字节偏移。两个目标EP均安装全部die的窗口；固定出口EP约束只作用于发起卡，不限制目标die从哪个EP进入。当前是有限窗口覆盖，不是完整暴露8die全部DDR；扩大窗口还受外部low39总空间和软件窗口布局限制。

QEMU新增EP属性：

```text
peer-bar-size=32G     # 默认不变；本地模型允许1 MiB..2 TiB的2次幂
window-bar-size=32M   # 默认不变；允许4 KiB..32 MiB的2次幂
```

这是模型支持范围，不代表硬件IP上限。BAR4路由边界检查使用实际配置大小。大地址QTest配置同步扩大桥窗口与MMIO空间，必要时使用46位CPU物理地址。64 GiB测试实际将inbound放在BAR内32 GiB以上，2 TiB测试放在1 TiB以上。

## Linux驱动和用户程序

自动验收：

```bash
python3 zc_simulator/p6/run_linux.py --cards 8
python3 zc_simulator/p6/run_linux.py --cards 8 --iommu
python3 zc_simulator/p6/run_linux.py --cards 2 --dies 4 --pcie-gen 5
# 同一地址配置可用于Linux；BAR基址由Linux实际枚举结果决定。
python3 zc_simulator/p6/run_linux.py --layout zc_simulator/p6/profiles/8cards-fixed.json
```

`linux/p6_driver.c` 独立绑定 `16c3:abce`，按设备寄存器里的card-id/ep-id创建 `/dev/p6_cN_eM`，不依赖BDF相邻关系。每EP拥有独立coherent DMA buffer、MSI-X向量和互斥锁；实验ioctl提供身份、Host DMA、ATU配置、CP提交/完成ACK。完成采用有超时轮询并核对id/sequence/card epoch/EP epoch，MSI-X独立计数；未宣称已实现生产级中断驱动队列。

Linux给BAR和DMA IOVA实际分配地址；用户程序读取驱动返回的BAR4基址，再安装固定映射，不能使用QTest的固定PCIe绝对地址。开启`--iommu`后由Linux DMA API创建VT-d映射，并验证同一数据路径。日志打印BAR4与DMA IOVA及CP的各地址域。

8卡Linux启动显式设置每EP `window-bar-size=16M`，以免16个默认32 MiB非预取BAR2加控制BAR，被SeaBIOS向上取整成放不进32位MMIO区域的1 GiB桥窗口。此前错误保留在失败证据中；不是通过跳过Linux枚举绕过。BAR4仍默认32 GiB，旧QTest与旧P0—P5参数保持原行为。

构建复用已固定的 `simu/current` Linux内核和BusyBox，只读提取BusyBox；P6下生成小型initramfs、独立模块和静态用户程序。依赖现存P1固定版本内核headers及本地GCC兼容wrapper，可以用 `--headers`、`--module-cc` 指定。实验wrapper与原Alpine内核编译器不同，详细记录保存在guest构建日志；不代表生产工具链等价。用户态程序使用`-Wall -Wextra -Werror`。

保留Linux交互环境：

```bash
python3 zc_simulator/p6/run_linux.py --cards 8 --interactive --iommu
```

命令持续运行并打印`Console: /tmp/.../console.sock`，另一个终端连接：

```bash
python3 zc_simulator/p6/p6_console.py /tmp/实际路径/console.sock
```

来宾就绪后可执行：

```sh
# 参数为：发起卡、对端卡、发起chip、对端线性die、对端EP、读回标志、字节数
/p6_app copy 0 7 1 7 1 0 65568
/p6_app copy 0 7 1 7 0 1 32768
# 完整用户态矩阵；同一来宾内命令通过文件锁串行化。
/p6_app
/bin/busybox poweroff -f
```

`copy`同样会初始化并覆盖实验数据窗口。发起卡本地缓冲die为`(chip*4+对端die+1)%卡内die数`；从发起chip对应出口的另一个EP提交任务。Ctrl-]只断开串口连接；关机后启动程序清理QEMU和各模型。当前为命令行Linux环境，没有新增桌面镜像。

## 验证与剩余范围

运行入口：

```bash
python3 -m unittest discover -s zc_simulator/p6 -p 'test_*.py'
python3 zc_simulator/p6/run_cluster.py
python3 zc_simulator/p6/run_parallel.py
python3 zc_simulator/p6/run_multicard.py
python3 zc_simulator/p6/run_memory.py
PYTHONPATH=$PWD/zc_simulator/tools/p5 python3 zc_simulator/p5/run_all.py --skip-build
```

固定窗口八卡矩阵包含56个有向卡对、两个发起chip、两个对端EP、8个目的die、读写两个方向，共3584次跨卡搬运，另外覆盖卡0的56个有向跨die、两次1 MiB+544分片、窗口末端、异常清理和恢复后重试；共3645次。它不是64个die两两的全组合。四die/EP1/Gen5为44次，64 GiB BAR为184次，2 TiB BAR为72次。

另有八卡并发环形测试：每张卡发起一项带gate的真实CP，确认8张卡都处于active且无完成后，再逐卡放行；连续3轮push/pull，共48项CP。源/目的/gate使用互不重叠的缓冲区，核对双EP目的数据、源不变、哨兵、完成归属、实际出口字节数和四阶段地址。它证明多卡任务可同时在途，不作为链路性能结果。

Linux八卡包含56卡对、两个发起chip、两个目标EP、读写，外加全部目的die与大块分片，共466次搬运/470个CP任务。所有16个EP读取身份和MSI-X计数；每卡只有一个Spike且执行真实CP。证据汇总见 `evidence/cluster-results.json`，具体运行目录保留成功及失败日志。

第八批当时的 P6 单次软件任务上限为16 KiB，大请求由Host分片；这不是原生CP硬件限制。[第九批](第九批大任务与固件分片验证.md)接入固件拆分CP指令；[第十批](第十批任务长度与进度超时验证.md)进一步取消默认1 MiB限额。每EP仍为一个credit、卡内串行派发。tensor计算、per-die mailbox/IRQ、多项完成队列、业务驱动ABI/SDK、Linux热移除/FLR后的驱动级恢复及互联性能尚未验收，完整`model_ready`仍为0。这里交付的是可运行、可调试的CP开发实验环境。
