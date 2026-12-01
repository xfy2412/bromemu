# bromemu

用 [Unicorn](https://github.com/unicorn-engine/unicorn) 从**复位向量**开始跑真实的 BootROM 固件，逐条指令观察它的行为。

引擎不含任何厂商常量 —— 目前接了两款**不同厂商、不同代码风格**的固件：

| 芯片 | 厂商 / 平台 | 现在能跑到 |
|---|---|---|
| **Venice**（Kirin 970） | HiSilicon，64 KB Thumb-2 BootROM | 读盘 → 容器解析 → SEB 验签 → 跳进载荷（链路最完整） |
| **MT6853** | MediaTek，128 KB BootROM | 传输层 / 命令循环 / 验签分发；**主线当前会在 `System halt!` 后崩** |

哪个平台、哪些地址、什么协议，全在 `emu/chips/<chip>.py` 的 profile 里。见「[架构](#架构)」。

> **为什么需要它**：BootROM 是平台的信任根。它的很多行为取决于运行时的内存状态 ——
> 同一块 SRAM 会被不同阶段的函数反复覆盖。**纯静态反编译看不到这些覆盖**，
> 只有把固件真正跑起来、逐条指令地观察，才能确认"某个地址在某个时刻到底是什么"。

---

## 目录

- [状态](#状态)
- [快速开始](#快速开始)
- [命令行](#命令行)
- [调试](#调试)
- [传输后端](#传输后端)
- [支持的芯片](#支持的芯片)
- [架构](#架构)
- [贡献新机型](#贡献新机型)
- [只有真机能提供的东西](#-只有真机能提供的东西)
- [已知限制](#已知限制)
- [免责声明](#免责声明)

---

## 状态

分两层看：**引擎能力**（与芯片无关，跨厂商复用）和**各芯片进度**。

### 引擎能力

| 能力 | 状态 | 在哪 |
|---|---|---|
| ARM32 复位向量启动、ARM↔Thumb | ✅ | `machine.py` + profile 的 `init_cpu` |
| 内存映射 + MMIO 钩子 | ✅ | `machine.py` |
| 通用设备总线（递增 / 递减计时器、别名窗口、握手、寄存器组） | ✅ | `mmio.py` |
| UART（数据 + 状态位） | ✅ | `brom.py` |
| 存储模型（读块原语 → 虚拟介质） | ✅ 只替换"设备事务"，ROM 的读策略原样保留 | `storage.py` |
| 对外字节流（script / file / stdio / socket / recording） | ✅ | `transport.py` |
| 调试器（断点 / 内存断点 / 单步 / 步过 / 反汇编 / 回栈） | ✅ | `debug.py` |
| RX 字节流状态机（512 B 分片 + 两层缓冲 + ZLP） | ✅（MTK 侧已验证） | `machine.py` / `brom.py` |
| 关键地址旁白 + 调试字符设备（给没有日志的固件加日志） | ✅ | `machine.py` + profile |
| USB 端点 FIFO（TX） | 🟡 最小建模，不同芯片要补 | `brom.py` |
| USB 事件寄存器 | ✅ 默认一律返回 0（不触发未安装的回调表） | `brom.py` |
| ARM64 BootROM | ⏸ 未支持 | 需要扩展 `machine.py` |
| MMU / cache | ⏸ 不建模（Unicorn 忽略 `mcr p15`） | |

### 芯片进度

| 芯片 | 跑到哪 | 详见 |
|---|---|---|
| `venice`（Kirin 970） | UFS 读盘 → 三层容器解析 → SEB 验签（真算 SHA-256）→ 跳进载荷；**能区分"镜像有没有被改"** | [docs/chips/venice.md](docs/chips/venice.md) |
| `mt6853`（MTK） | 传输层 / 命令循环 / `SEND_AUTH 0xE8` 分发（`tests/run_cmdloop.py` 直达）；主线当前 halt 后崩 | [docs/chips/mt6853.md](docs/chips/mt6853.md) |

> ⚠️ **mt6853 主线现状（2026-12-01 实测）**：`python -m emu.run --chip mt6853` 会走到
> `System halt!`，随后在 `0xE9C` 崩（`UC_ERR_WRITE_UNMAPPED`）。原因链与复现步骤见
> [docs/chips/mt6853.md](docs/chips/mt6853.md)「跑到哪一步」；命令循环本身仍可用。

> ⚠️ **MTK 的代际差异**：MT6853 的 BROM 很可能是 **v5 代授权**，MT6993（天玑 9500）是 **v6 代**。
> 本项目目前只有 MT6853 的 dump，它能提供的是**传输层 / 命令流 / 状态机 / 错误码形状**的参考，
> **不是** MT6993 的具体地址、命令号与验签格式。详见 [docs/chips/mt6853.md](docs/chips/mt6853.md) 顶部。

---

## 快速开始

```bash
pip install -r requirements.txt
# 国内可加镜像：
#   pip install -i https://pypi.tuna.tsinghua.edu.cn/simple unicorn capstone

python -m emu.run --list
python -m emu.run --chip venice --max-ins 600000     # 链路最完整的一款
```

**输出长这样**（venice + 默认合成介质）：

```
[storage] read(dst=0x22000 off=0x000000 len=0x008000) rc=0
[rom] 解析容器链  base=0x22000
[rom] 解析容器块（magic/版本/type）  blk=0x22000
...
[rom] 跳转到镜像 entry  0x23035
XLOADER! from synthetic image

=== 结束 ===
结果：指令数用尽
PC=0x0000006E  CPSR=0x200001F3  Thumb
```

> ⚠️ 每个芯片需要的**指令数下限不同**。跑不够会停在半路（比如 cache 维护循环里），
> 那是正常的 —— 看对应 `docs/chips/<chip>.md` 里的说明。

---

## 命令行

```
python -m emu.run [选项]

  --chip NAME          芯片（见 --list；默认 mt6853）
  --list               列出已支持芯片
  --rom PATH           覆盖 BootROM 镜像路径
  --max-ins N          最大指令数（默认 8,000,000）
  --bootmode 0|1       启动模式（默认 1，仅对用到它的芯片生效）
  --timer-step N       timer 每次读前进多少 tick（调试用）
  --transport T        script | file | stdio | socket
  --chunks A B C       script 模式的数据块（十六进制；默认喂芯片的握手魔数）
  --input PATH         file 模式的输入
  --port N             socket 端口（默认 28734）
  --quiet              不打印串口实时输出
```

> `--chunks` / `--bootmode` / `--timer-step` 目前主要服务 MTK 那套语义；别的厂商用不到就留空。
> 芯片专有的开关走环境变量（如 venice 的 `VENICE_TYPE` / `VENICE_IMAGE` / `BROMEMU_STORAGE`），
> 见各自芯片文档。

---

## 调试

模拟器自带一个调试器（`emu/debug.py`），能力对标 gdb 的常用部分，
但更贴合"观察固件行为"这个场景。

### 快速上手

```python
import sys
from pathlib import Path
sys.path.insert(0, ".")

from emu.chips import get
from emu.brom import BromModel
from emu.machine import BromMachine
from emu.debug import Debugger

chip  = get("venice")                       # 换成你的芯片
rom   = open(chip.rom_path(), "rb").read()
model = BromModel(chip)
m     = BromMachine(rom, chip, model)
dbg   = Debugger(m)

dbg.bp(0x450)                                      # 地址断点
dbg.bp(0x4018, cond=lambda mu: mu.reg_read(0) == 1)  # 条件断点
dbg.watch(0x00021E04, "w")                         # 内存写断点

print(dbg.run(600_000))                   # 跑到命中或指令数用尽
print(dbg.state())                        # 寄存器 + 停止原因 + 反汇编
```

> 上面的地址来自 venice，仅作示例；换成你芯片的关键函数即可。

### 能力

| 方法 | 说明 |
|---|---|
| `dbg.bp(addr, cond=None, text="")` | 地址断点；`cond` 是 `callable(mu) -> bool` |
| `dbg.bp_func(enter_addr)` | 函数入口断点（`bp` 的别名，停止原因标为「函数入口」） |
| `dbg.watch(addr, kind="w", size=4, cond=None)` | 内存断点，`kind` 可为 `"r"` / `"w"` / `"rw"` |
| `dbg.run(max_ins)` | 继续跑，返回停止原因 |
| `dbg.step(n=1)` | 单步 n 条 |
| `dbg.step_over()` | 步过：`bl`/`blx` 时跑到返回地址 |
| `dbg.regs()` | 所有寄存器 + CPSR 标志位 |
| `dbg.disasm(n=8, pc=None)` | 反汇编上下文，自动判断 ARM / Thumb |
| `dbg.mem(addr, n=64)` | 内存查看（hex + ASCII + u32） |
| `dbg.write_mem(addr, data)` | 写内存 |
| `dbg.stack(n=16)` | 栈内容 |
| `dbg.backtrace(depth=8)` | 按 LR 粗判调用位置（当前只输出 PC/LR，对 leaf 函数不准） |
| `dbg.last_trace(n=16)` | 最近执行过的地址 |
| `dbg.clear()` | 清空所有断点 |

### 典型场景

**① 某个地址什么时候被改了**

```python
dbg.watch(0x00021E04, "w")
print(dbg.run(600_000))
# 输出：内存写 0x21E04 = 0x0（PC=<命中那条指令>）
#       ⇒ 就是那条指令改的
```

**② 某段代码为什么进不去**

```python
dbg.bp(0x450)           # 函数入口
dbg.run(600_000)
print(dbg.state())      # 看当时的寄存器和参数
```

**③ 卡在死循环里，想知道在等什么**（下面用 MTK 的 USB 轮询点作示例）

```python
dbg.bp(0x5516)          # 循环体
dbg.run(500_000)
print(dbg.mem(0x11201080, 16))   # 看被轮询的寄存器
```

**④ 从某个中间点开始单步**

```python
dbg.run(500_000)        # 先跑到大概位置
dbg.clear()
for i in range(10):
    print(dbg.disasm(1))
    dbg.step(1)
```

### 调试钩子对性能的影响

`Debugger` 会挂两个钩子（`UC_HOOK_CODE` + `UC_HOOK_MEM_WRITE`），
比不挂慢约 **2~3 倍**。所以：

- **跑长流程**用 `emu.run`（无钩子）
- **定位问题**用 `Debugger`

### 扩展自己的调试钩子

直接挂 Unicorn 钩子也很方便：

```python
from unicorn import UC_HOOK_MEM_READ
from unicorn.arm_const import UC_ARM_REG_PC

def on_read(mu, access, address, size, value, ud):
    if address == 0xBDF0FABC:
        print("读了 SEB 就绪位！PC=0x%X" % mu.reg_read(UC_ARM_REG_PC))

m.mu.hook_add(UC_HOOK_MEM_READ, on_read)
m.run(600_000)
```

### 关键地址旁白（给"没有日志"的固件加日志）

真实 BootROM 往往没有任何文本日志。模拟器可以在**指定地址**打旁白，
文案里可以引用当时的寄存器：

```python
class MyChip(ChipProfile):
    log_points = {
        0x000048: "复位入口  sp=0x{sp:X}",
        0x000450: "verify 主函数  r0=0x{r0:X} len=0x{r1:X}",
        0x000726: "跳转到镜像 entry  0x{r3:X}",
    }
```

可用占位符：`{r0}`…`{r12}`、`{sp}`、`{lr}`、`{pc}`（Python 格式串，可写 `0x{r0:X}`）。
命中的指令会打印成：

```text
[rom] verify 主函数  r0=0x22000 len=0x4DBB8
```

实现上每个地址装一个 `UC_HOOK_CODE`（范围 `addr..addr+1`），命中该指令才触发，
不影响其它指令的执行速度。

### 调试字符设备（让固件自己说话）

profile 里设一个地址，芯片往它写字节就等于 `printf`：

```python
class MyChip(ChipProfile):
    debug_putc_addr = 0x90000000
```

固件侧（ARM 示例；Thumb 下同理）：

```asm
movw r2, #0x0000        ; 0x90000000
movt r2, #0x9000
movs r1, #'O'           ; 每次打印一个字符
strb r1, [r2]
```

模拟器会把字节直接写到 stdout（`machine._on_write` 里处理）。
用它可以让**自造的测试镜像**汇报"我执行到哪了""我的头部长什么样"。

---

## 传输后端

模拟器对外**只暴露一条字节流**，后端可替换。这是它能对接真实工具的关键。

| 后端 | 用途 |
|---|---|
| `script` | 预置一串响应，做回归测试 |
| `file` | 从文件批量喂数据 |
| `stdio` | stdin 敲十六进制，手工调试 |
| `socket` | **给 mtkclient / bromd 之类的真程序连** |
| `recording` | 包住任意后端，记录全部收发 |

**socket 协议**（简单长度前缀）：

```
客户端 → 模拟器：  u32 长度(BE) + 数据
模拟器 → 客户端：  u32 长度(BE) + 数据
```

```bash
# 终端 1
python -m emu.run --chip <chip> --transport socket --port 28734

# 终端 2：任何能连 TCP 的客户端都能当"刷机工具"
```

> ⚠️ **当前 RX 路径是按 MTK 的形状实现的**：`BromModel` 按
> `ChipProfile.usb_max_packet`（MT6853 = 512）切包，`feed_host()` 收主机字节，
> `_feed_rx()` 每次只在 RX 长度字（`ChipProfile.rx_len_addr`，MT6853 = `0x1054D8`）为 0 时
> 搬**一包**。别的平台有自己的一套帧格式（例如 Kirin 970 的 VCOM 帧
> `0xFE/0xDA/0xED/0xCD`），要接就得在 profile 侧另建模型。

**自定义后端**只需继承 `ByteTransport` 并实现两个方法：

```python
from emu.transport import ByteTransport

class MyTransport(ByteTransport):
    def poll_rx(self):          # 模拟器问：有新数据吗？返回 bytes 或 None
        ...
    def tx(self, data: bytes):  # 模拟器说：芯片发出了这些字节
        ...
```

---

## 支持的芯片

| 芯片 | 厂商 / 平台 | 详细文档 |
|---|---|---|
| `venice` | HiSilicon Kirin 970（Nova 4 `VCE-AL00`） | [docs/chips/venice.md](docs/chips/venice.md) |
| `mt6853` | MediaTek MT6853 (Dimensity 700/720) | [docs/chips/mt6853.md](docs/chips/mt6853.md) |

> 每份芯片文档里都有镜像指纹、已确认的内存布局、跑到哪一步、卡在哪个函数、
> 以及该机型自己的环境变量开关。

---

## 架构

```
emu/
  chips/
    base.py        ChipProfile：所有芯片相关字段的定义
    <chip>.py      某个芯片的具体取值（地址 / 协议常量 / 钩子）
    venice_seb.py  仅 Kirin 970：SEB（安全引擎）模型，真算 SHA-256 / FIFO / 熔丝字
    __init__.py    注册表
  brom.py          外设语义（UART / timer / USB FIFO / eFuse）—— 无芯片常量
  mmio.py          ★ 通用 MMIO 设备总线（计时器 / 别名窗口 / 握手 / 寄存器组）
  machine.py       Unicorn 胶水（内存映射、钩子、执行）—— 无芯片常量
  transport.py     对外字节流
  storage.py       ★ 存储模型（读块原语 → 虚拟介质；读策略仍由 ROM 自己跑）
  debug.py         ★ 调试器（断点 / 单步 / 观察）
  run.py           命令行入口
sources/
  <chip>/          镜像 + 反编译 + 笔记（厂商二进制是否入库由各自 README 决定）
docs/
  chips/<chip>.md  每个机型的逆向笔记
tools/
  xref.py          交叉引用工具（callers / disasm / findstr / dword）
  venice_trace.py  PC 热点 + MMIO 读写来源 + 探针
  make_xloader_shape.py  生成"格式正确、签名必然错"的 xloader 形状容器
tests/
  dbgtest.py       调试器冒烟测试
  stream_test.py   RX 字节流状态机（切包 / 两层缓冲 / ZLP）
  run_cmdloop.py   ★ 直接跳命令循环跑 SEND_AUTH（60M 指令 + 全量 PC 钩子，十几分钟）
```

**改动边界**：

| 你要做的事 | 只碰 |
|---|---|
| 加一个机型 | `emu/chips/` + `docs/chips/` |
| 加一种外设 | `emu/brom.py` |
| 加一种通用设备模型（计时器 / 别名 / 握手） | `emu/mmio.py` |
| 接一个机型的读盘/存储原语 | profile 的 `storage_*` 字段（引擎不动） |
| 换 CPU 后端（Unicorn → 别的） | `emu/machine.py` |
| 换对外接口（socket → USB/IP） | `emu/transport.py` |
| 加调试能力 | `emu/debug.py` |

---

## 贡献新机型

**两个文件就够：一个 profile，一份文档。**

### 1. 准备素材

```
sources/<chip>/
  brom.bin         BootROM 镜像（真机 dump，必须有）
  brom.elf         可选：包装成 ELF，IDA/Ghidra 能直接加载
  decompiled.c     可选，但强烈建议：反编译结果对这个项目价值极大
  notes.md         可选：原始笔记
```

### 2. 写 profile

新建 `emu/chips/<chip>.py`，继承 `ChipProfile`。

```python
from .base import ChipProfile, MemRegion


class MyChip(ChipProfile):
    name = "mychip"
    description = "厂商 + 型号"

    # ---- 必填：身份与镜像 ----
    rom_file = "sources/mychip/brom.bin"
    rom_base = 0x00000000
    rom_size = 0x00010000
    entry = 0x48                     # 复位向量跳到哪里
    init_sp = 0x0004DBFC             # 初始 SP（可为 None）

    # ---- 必填：内存布局（不给就只映射 ROM + 一段默认 SRAM + 整个 MMIO 区）----
    regions = [
        MemRegion("rom",  0x00000000, 0x00010000, "rom"),
        MemRegion("sram", 0x00010000, 0x00070000, "ram"),
        MemRegion("mmio", 0x40200000, 0x00100000, "mmio"),
    ]

    # ---- 可选：钩子 ----
    def init_cpu(self, mu, entry):   # 设 SP / 切 Thumb / 预填寄存器
        return entry

    def read_mmio(self, machine, address, size):   # 每次读都会变的寄存器
        return None

    def write_mmio(self, machine, address, size, value):
        return False

    log_points = {0x48: "复位入口 sp=0x{sp:X}"}
    debug_putc_addr = 0x90000000
```

> ⚠️ **`ChipProfile` 里没覆盖的字段会走默认值，而那些默认值是按 MTK 的形状给的**
> （`bootmode_addr=0x102884`、`timer_reg=0x10008048`、`boot_selector_addr=0x1000A000` …）。
> 非 MTK 机型务必**逐个覆盖成自己的值**，或者显式设成 `0` / `None` 关掉 ——
> 否则引擎会往错误地址写启动模式、在错误的地址上等 timer。
> `venice.py` 就是一份"大部分都覆盖掉"的示例。

### 3. 登记

```python
# emu/chips/__init__.py
from .mychip import MyChip
REGISTRY = {"mt6853": MT6853, "venice": Venice, "mychip": MyChip}
```

### 4. 写文档

新建 `docs/chips/<chip>.md`，内容建议包含：

```
- 镜像指纹（SHA-256）
- 内存布局（ROM / SRAM / 外设地址）
- 芯片内部 SRAM 变量（哪个地址存什么）
- 关键函数的反编译摘要
- 跑到哪一步、卡在哪个地址
- 待补的外设模型
- 该机型自己的环境变量开关（如果有）
```

模板见 [`docs/chips/TEMPLATE.md`](docs/chips/TEMPLATE.md)。

### 5. 跑起来，看卡在哪

```bash
python -m emu.run --chip mychip --max-ins 3000000
```

**卡住是正常的** —— 每个新机型都从这里开始。把 `PC=` 和串口日志发到 issue，
通常就能定位缺哪块外设。

---

## ⚠️ 只有真机能提供的东西

这些**无法从固件里推出来**，是社区的贡献重点：

| 项 | 从哪取 | 影响 |
|---|---|---|
| **熔丝 / eFuse 内容** | 芯片的 OTP 区，部分型号有未认证读窗口 | 验签能否通过、启动策略分支 |
| **信任锚（公钥哈希 / 熔丝字）** | eFuse 里的固定字节 | 验签锚点 |
| **启动模式 / 启动源 strap** | 复位配置引脚、boot strap | 模拟里默认强制成"下载态" |
| **存储设备** | eMMC/UFS 的 CID/CSD/EXT_CSD | 没有它 BootROM 会停机 |
| **安全引擎的启动物料** | 只在启动期的 SEB 内部状态（Kirin 970 实测：下载态与静态镜像都取不到） | 证书链能否天然通过 |
| **真机串口日志** | BootROM 的 debug UART | 用来对照模拟输出是否正确 |

**有实机的话，一条 `brom.bin` + 一段串口日志就已经很有价值了。**

---

## 已知限制

1. **只支持 ARM（32 位）BootROM** —— ARM64 需要扩展 `machine.py`
2. **不建模 MMU / cache** —— Unicorn 忽略 `mcr p15`，cache 维护循环是空转
3. **存储的"命令/DONE"时序未建模** —— `storage_prep_prims` 直接短路；能回答
   "ROM 读什么、怎么判断"，回答不了"HCI 位何时置起"
4. **USB 端点寄存器只做了最小建模** —— 事件寄存器默认恒返回 0
5. **熔丝默认全 0** —— 需要实测值才有意义
6. **串口输出是原始字节流** —— 可能含控制字符（乱码是正常的）
7. **Unicorn 的 IT 块缺陷** —— 在某个地址范围装了 `UC_HOOK_MEM_WRITE`（哪怕回调为空）后，
   该范围内 IT 块后的下一条指令会被吞。profile 可用 `mmio_write_hook_skip=(lo, hi)`
   把不需要接管的写区间排除掉（venice 已用，最小复现见代码注释）
8. **各芯片的"跑到哪"不齐** —— 见「[状态](#状态)」；`mt6853` 主线当前会 halt + 崩

---

## 免责声明

本项目用于**安全研究**与**逆向工程学习**：

- 不含任何私钥或密钥材料
- 不提供绕过授权的方法
- 不保证对任何具体设备的适用性
- 厂商固件是否入库由各自 `sources/<chip>/README.md` 说明

**请勿用于未授权的设备。**
