"""chips/base.py -- 芯片 profile 的基类

设计原则
--------
1. **一切与芯片相关的常量都进 profile**，machine.py / brom.py 保持通用
2. 新机型只需继承 `ChipProfile` 并填字段，不改任何引擎代码
3. 字段缺失时有保守默认值（能跑起来，但行为可能不准）

贡献新机型的步骤
----------------
    1. 把 dump 放 sources/<chip>/brom.bin
    2. 新建 emu/chips/<chip>.py，继承 ChipProfile，填字段
    3. 在 emu/chips/__init__.py 的 REGISTRY 里登记
    4. 运行 `python -m emu.run --chip <chip>` 看能跑到哪
"""
from __future__ import annotations

from typing import Dict, Optional, Tuple


class MemRegion:
    """一段内存"""
    __slots__ = ("name", "base", "size", "kind")

    def __init__(self, name, base, size, kind="ram"):
        self.name = name
        self.base = base
        self.size = size
        self.kind = kind          # rom / ram / mmio

    def __repr__(self):
        return "MemRegion(%s, 0x%X, 0x%X, %s)" % (
            self.name, self.base, self.size, self.kind)


class ChipProfile:
    """一颗芯片的 BROM 特征

    子类用【类属性】覆盖即可（不要加 @dataclass —— 字段默认值会盖掉子类的覆盖）。
    """

    # ---------- 身份 ----------
    name: str = "unknown"
    description: str = ""

    # ---------- 镜像 ----------
    rom_file: str = "sources/{chip}/brom.bin"
    rom_base: int = 0x00000000
    rom_size: int = 0x00020000

    # ---------- 入口 ----------
    entry: int = 0x28
    init_sp: Optional[int] = None

    def init_cpu(self, mu, entry: int) -> int:
        """复位后、执行前的一次性 CPU 初始化；返回实际入口地址。

        通用引擎只调用这一个钩子，不认识任何芯片细节。需要设置初始 SP、
        切换 ARM/Thumb 状态或预填寄存器的芯片覆盖本方法。默认原样返回。
        """
        return entry

    #: 关键地址 → 旁白文案（仿真时打印；给没有日志的 BootROM "加日志"）
    log_points: dict = {}
    #: 调试字符输出地址：芯片往这里写一个字节，模拟器就打印到终端；None = 不支持
    debug_putc_addr: Optional[int] = None

    #: 是否需要"已执行指令数"作为虚拟时间基准（`machine.insn_count`）。
    #: 打开后会多装一条**每条指令都回调**的 code 钩子，代价明显 ——
    #: 只有用到 `mmio.CountdownTimer`（按指令数递减的定时器）的芯片才置 True。
    wants_insn_count: bool = False

    def drain_deferred(self, machine):
        """在**指令边界**执行设备模型推迟的工作（这里允许读 guest 内存）。

        为什么需要：`UC_HOOK_MEM_WRITE` 回调里调用 `mem_read` 会破坏 ARM IT 块
        状态（2026-12-01 实测，最小复现 `_scratch/20261201-seb-trace/it_repro.py`）。
        需要在写寄存器时读内存的设备（例如 SEB 要按描述符指针取数据算哈希）
        应把工作排进队列，由引擎在每条指令前调用本方法执行。
        """
        return None

    def read_mmio(self, machine, address: int, size: int):
        """芯片专有的 MMIO 读模型。

        返回 int 表示由本芯片提供该值（通用模型不再处理）；
        返回 None 表示交给默认的 `model.read()`。
        用于"每次读都会变"的寄存器（等待位、邮箱、计数器）——静态 device_regs 表达不了。
        """
        return None

    def write_mmio(self, machine, address: int, size: int, value: int) -> bool:
        """芯片专有的 MMIO 写模型；返回 True 表示已处理。"""
        return False

    # ---------- 内存布局 ----------
    regions: list = []

    # ---------- 外设 ----------
    uart_base: int = 0x11002000
    uart_status_off: int = 0x14
    uart_status_value: int = 0x21        # bit0=RX ready, bit5=TX ready
    timer_reg: int = 0x10008048
    usb_base: int = 0x11201000
    usb_ep_fifo_off: int = 0x300         # 端点 0 的 FIFO 偏移
    #: USB bulk 端点的单包上限。BROM 的 RX 缓冲就是这么大；
    #: 主机传输超过它时必须切包（真机由 USB 控制器切，模拟器在这里切）。
    usb_max_packet: int = 512
    efuse_base: int = 0x11C10000

    # ---------- BROM 内部 SRAM 变量 ----------
    bootmode_addr: int = 0x00102884
    rx_len_addr: int = 0x001054D8
    rx_buf_addr: int = 0x001054DC
    rx_idx_addr: int = 0x001027B8
    tx_done_addr: int = 0x001027BC
    usb_cb_ep0_addr: int = 0x001029C8      # EP0 RX 回调指针

    # ---------- 启动源选择器 ----------
    #: 有的芯片用一个 MMIO 寄存器的低位表示"从哪里启动"
    #: MT6853: 0x1000A000 & 0xF —— 1/2/3 继续，7/其它 停机
    boot_selector_addr: Optional[int] = 0x1000A000
    boot_selector_value: int = 1

    # ---------- 刻在内存区间里的设备寄存器 ----------
    #: 某些外设的寄存器并不在 MMIO 区，而是"镜像"在普通内存地址上。
    #: 地址 → 固定返回值。不给值就会在轮询循环里死等。
    #: 例（MT6853 的 0x10210000 外设）：
    #:     0x10210ABC  bit0 = 就绪
    #:     0x10210928  高字节 = 0xDF（版本）
    #:     0x10210A24  外设 ID 魔数
    device_regs: Dict[int, int] = {}

    #: "就绪类"寄存器的默认区间：区间内且 device_regs 没显式指定的，一律返回 1。
    #: None 表示不启用。
    ready_window: Optional[Tuple[int, int]] = None

    # ---------- 协议常量 ----------
    dl_magic: bytes = bytes.fromhex("a00a5005")

    # ---------- eFuse 位说明（仅文档用） ----------
    efuse_bits: Dict[int, str] = {}

    # ---------- 兜底映射（MTK 的别名地址区） ----------
    extra_regions: list = []

    # ---------- 存储（见 emu/storage.py） ----------
    #: 读块原语地址：视为 `read(dst, off, len)`，搬数据并返回 0
    storage_read_prims: Tuple[int, ...] = ()
    #: 存储"准备/就绪"原语地址：不搬数据，直接返回 0（跳过 HCI 轮询）
    storage_prep_prims: Tuple[int, ...] = ()
    #: 默认介质（相对仓库根，支持 `{chip}`）；环境变量（见下）可覆盖
    storage_image: str = ""
    #: 覆盖用环境变量名（如 "VENICE_IMAGE"）；BROMEMU_STORAGE 始终优先级最高
    storage_image_env: str = ""
    #: 越界读的填充字节（擦除态）
    storage_erase: int = 0xFF
    #: 单次读上限（防呆：ROM 若解析出天文数字长度，宁可失败也不要吃爆内存）
    storage_max_read: int = 0x01000000
    #: 是否打印每次读（细节排查时关掉可减少噪声）
    storage_log: bool = True

    def install_storage(self, mu, image=None):
        """把 `storage_*` 声明的原语接到虚拟介质上。

        返回 `StorageHooks`；本机型没有声明任何原语时返回 None（什么也不做）。
        介质按 BROMEMU_STORAGE → storage_image_env → storage_image 的顺序解析。
        """
        if not self.storage_read_prims and not self.storage_prep_prims:
            return None
        from ..storage import StorageHooks, StorageImage, resolve_image_path

        img = image if image is not None else getattr(self, "_storage_img", None)
        if img is None:
            path = resolve_image_path(self)
            if not path:
                print("[storage] 未找到介质文件（%s），跳过"
                      % (self.storage_image or self.storage_image_env), flush=True)
                return None
            img = StorageImage.from_file(path, erase=self.storage_erase,
                                         max_read=self.storage_max_read)
            self._storage_img = img
        hooks = StorageHooks(img, self.storage_read_prims, self.storage_prep_prims,
                             log=self.storage_log).install(mu)
        self._storage_hooks = hooks
        return hooks

    # ---------- CPU ----------
    #: 是否按 **Cortex-M（M-profile）** 语义执行。
    #:
    #: 为什么重要：Unicorn 默认 `UC_MODE_ARM` 是 A/R-profile 语义 —— `bit0=0` 只是
    #: "切到 ARM 态"，合法。而 Cortex-M 没有 ARM 态，把**偶数**地址装进 PC 会
    #: 触发 `UsageFault`（CFSR.INVSTATE）。不区分这一点，仿真会把"劫持到偶数地址"
    #: 误判成"执行成功"（Venice 上曾造成假阳性，见 docs/chips/venice.md）。
    cpu_mode_mclass: bool = False

    # ---------- 方法 ----------
    def region_list(self) -> list:
        if self.regions:
            return self.regions
        return [
            MemRegion("rom", self.rom_base, self.rom_size, "rom"),
            MemRegion("sram", 0x00100000, 0x00040000, "ram"),
            MemRegion("mmio", 0x10000000, 0x10000000, "mmio"),
        ]

    def rom_path(self) -> str:
        return self.rom_file.format(chip=self.name)

    def in_ready_window(self, addr: int) -> bool:
        if self.ready_window is None:
            return False
        lo, hi = self.ready_window
        return lo <= addr < hi
