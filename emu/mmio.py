"""emu/mmio.py -- 通用 MMIO 设备总线

设计原则
--------
1. **设备模型放这里（或 chips/<chip>/devices/），芯片 profile 只负责"注册"**
2. bus 未命中时返回 None，让 profile 继续走自己的回退逻辑（不破坏现有仿真）
3. 横切能力（追踪/统计）集中在 bus，不再每个芯片各写一遍环境变量钩子

当前提供：
    Device          设备基类（read/write 接收 machine，便于访问内存）
    MmioBus         区间注册 + 分发 + 可选追踪/统计
    TimerDevice     读自动递增的"硬件计数器"（让延时/计时循环能结束）
    CountdownTimer  **通用的** LOAD/VALUE/CONTROL 递减计数器（时间基准=指令数）
    AliasWindow     地址别名窗口（把一段地址转发到另一段物理内存）
"""
from __future__ import annotations

import os

from unicorn.arm_const import UC_ARM_REG_PC


class Device:
    """一个 MMIO 设备模型。"""

    name = "device"

    def __init__(self, base: int, size: int):
        self.base = base
        self.size = size

    def contains(self, address: int) -> bool:
        return self.base <= address < self.base + self.size

    def read(self, machine, offset: int, size: int):
        """返回整数，或 None 表示"不处理"。"""
        return None

    def write(self, machine, offset: int, size: int, value: int) -> bool:
        """返回 True 表示已处理。"""
        return False

    def __repr__(self):
        return "%s(0x%X, 0x%X)" % (self.name, self.base, self.size)


class TimerDevice(Device):
    """读一次就前进一格的硬件计数器（虚拟时间）。

    真机上这类寄存器是自由运行计数器；仿真里没有真实时间，
    每次读都加 `step` 足以让 `while (now - start < delay)` 之类的循环结束。
    """

    name = "timer"

    def __init__(self, base: int, size: int = 0x1000, step: int = 0x100000):
        super().__init__(base, size)
        self.step = step
        self.value = 0

    def read(self, machine, offset: int, size: int):
        self.value = (self.value + self.step) & 0xFFFFFFFF
        if size >= 4:
            return self.value
        mask = (1 << (size * 8)) - 1
        return self.value & mask


class CountdownTimer(Device):
    """通用**递减计数器**定时器（LOAD / VALUE / CONTROL 三寄存器）。

    SoC 上极常见的形状（Kirin 的 LPTIMER、ARM SP804 的单通道、多数
    "preset down-counter" 都是这个样子），所以放在通用层而不是某个芯片里：

        +0x00  LOAD     可读写。计数起点（也可读回最后写入值）
        +0x04  VALUE    只读。当前值，**从 LOAD 递减**
        +0x08  CONTROL  可读写。bit<enable_bit> = 使能

    写 CONTROL 时：
        使能位 0→1：`VALUE := LOAD`，开始递减
        使能位 1→0：冻结（再使能会重新装载）

    时间基准
    --------
    默认用 **已执行指令数**（`machine.insn_count`）换算虚拟时间：

        value = LOAD - (insn_count - anchor) // ticks_per_insn

    好处是"延时 N ms"折算成固定的指令条数 ⇒ 有上界、可复现，
    不随宿主机快慢漂移。若宿主没提供 `insn_count`（别的 harness 直接用这个类），
    退回"每次读前进 step"的老办法，保证延时循环也能结束。

    参数
    ----
    ticks_per_insn : 多少条指令算 1 个计数（越大时间走得越慢）
    step           : 没有 insn_count 时的每读增量
    width          : 计数位宽（32 / 16 / 24…），VALUE 按此掩码
    default        : 未命中的偏移返回它（与 RegFileDevice 语义一致）
    """

    name = "countdown"

    def __init__(self, base: int, size: int = 0x1000, *,
                 load_off: int = 0x00, value_off: int = 0x04,
                 control_off: int = 0x08, enable_bit: int = 7,
                 ticks_per_insn: int = 64, step: int = 0x1000,
                 width: int = 32, load_reset: int = 0xFFFFFFFF,
                 control_reset: int = 0x000000C2, default: int = 0):
        super().__init__(base, size)
        self.mask = (1 << width) - 1
        self.load_off = load_off
        self.value_off = value_off
        self.control_off = control_off
        self.enable_bit = enable_bit
        self.ticks_per_insn = max(1, int(ticks_per_insn))
        self.step = step
        self.default = default

        self.load = load_reset & self.mask
        self.control = control_reset & self.mask
        self.value = load_reset & self.mask
        self._anchor = 0        # 装载那一刻的 insn_count
        self._frozen_at = None  # 冻结时的 VALUE
        self._reads = 0         # 无 insn_count 时的兜底计数

    # ---- 内部 ----
    def _enabled(self) -> bool:
        return bool(self.control >> self.enable_bit & 1)

    def _now(self, machine):
        n = getattr(machine, "insn_count", None)
        if n is None:
            self._reads += 1
            return self._reads * self.step
        return n

    def _current(self, machine) -> int:
        if not self._enabled():
            # 已冻结：返回冻结值；从未启动过则返回 LOAD
            return self._frozen_at if self._frozen_at is not None else self.load
        elapsed = (self._now(machine) - self._anchor) // self.ticks_per_insn
        return (self.load - elapsed) & self.mask

    # ---- 接口 ----
    def read(self, machine, offset: int, size: int):
        if offset == self.load_off:
            v = self.load
        elif offset == self.value_off:
            v = self._current(machine)
        elif offset == self.control_off:
            v = self.control
        else:
            v = self.default
        if size >= 4:
            return v & 0xFFFFFFFF
        return v & ((1 << (size * 8)) - 1)

    def write(self, machine, offset: int, size: int, value: int) -> bool:
        value &= self.mask
        if offset == self.load_off:
            self.load = value
            return True
        if offset == self.control_off:
            was = self._enabled()
            # 先按**旧** control 算当前值，再改 control
            cur = self._current(machine)
            self.control = value
            now = self._enabled()
            if not was and now:                    # 0→1：重新装载并起跑
                self._anchor = self._now(machine)
                self._frozen_at = None
            elif was and not now:                  # 1→0：冻结在 cur
                self._frozen_at = cur
            return True
        if offset == self.value_off:
            # 真机 VALUE 通常只读；写它按"重新装载"处理，避免静默丢写
            self._anchor = self._now(machine)
            self._frozen_at = None
            return True
        return False


class AliasWindow(Device):
    """把 [base, base+size) 转发到物理地址 [target, ...)。

    真机上常见"安全世界别名"：同一块 SRAM 在另一个地址看得见。
    """

    name = "alias"

    def __init__(self, base: int, size: int, target: int):
        super().__init__(base, size)
        self.target = target

    def read(self, machine, offset: int, size: int):
        raw = bytes(machine.mu.mem_read(self.target + offset, size))
        return int.from_bytes(raw, "little")

    def write(self, machine, offset: int, size: int, value: int) -> bool:
        machine.mu.mem_write(self.target + offset,
                             int(value).to_bytes(size, "little"))
        return True


class ConstDevice(Device):
    """恒定返回值（例如“状态位已置起”的电源/时钟寄存器）。"""

    name = "const"

    def __init__(self, base: int, size: int, value: int):
        super().__init__(base, size)
        self.value = value

    def read(self, machine, offset: int, size: int):
        mask = (1 << (size * 8)) - 1
        return self.value & mask

    def write(self, machine, offset: int, size: int, value: int) -> bool:
        return True


class RegFileDevice(Device):
    """按偏移配置默认值的寄存器组；写入会被记住。"""

    name = "regfile"

    def __init__(self, base: int, size: int, defaults=None, default=0):
        super().__init__(base, size)
        self.values = dict(defaults or {})
        self.default = default

    def read(self, machine, offset: int, size: int):
        v = self.values.get(offset, self.default)
        mask = (1 << (size * 8)) - 1
        return int(v) & mask

    def write(self, machine, offset: int, size: int, value: int) -> bool:
        self.values[offset] = int(value)
        return True


class ClockDevice(Device):
    """时钟控制器最小模型：状态寄存器第一次读返回"锁定"位，之后返回 0。

    对应真机语义：请求置位 -> 状态位为 1 -> 确认/清除后变 0。
    """

    name = "clock"

    def __init__(self, base: int, size: int, status_off: int, lock_bit: int):
        super().__init__(base, size)
        self.status_off = status_off
        self.lock_bit = lock_bit
        self.pending = True
        self._seen = set()

    def read(self, machine, offset: int, size: int):
        # 每个偏移第一次读返回"锁定"位（模拟请求后置位），之后返回 0（确认/清除）
        if offset not in self._seen:
            self._seen.add(offset)
            return self.lock_bit
        return 0

    def write(self, machine, offset: int, size: int, value: int) -> bool:
        return True


class HandshakeDevice(Device):
    """握手寄存器模型：写请求寄存器 -> 状态位置起 -> 写确认寄存器清零。

    典型场景：时钟/PLL 使能（写 enable -> 轮询 lock -> 写 ack）。
    """

    name = "handshake"

    def __init__(self, base, size, status_off, req_off, ack_off, bit):
        super().__init__(base, size)
        self.status_off = status_off
        self.req_off = req_off
        self.ack_off = ack_off
        self.bit = bit
        self.locked = False

    def read(self, machine, offset, size):
        if offset == self.status_off:
            return self.bit if self.locked else 0
        return 0

    def write(self, machine, offset, size, value):
        if offset == self.req_off:
            self.locked = True
        elif offset == self.ack_off:
            self.locked = False
        return True


class MmioBus:
    """按地址区间分发读写。未命中的地址返回 None / False。"""

    def __init__(self):
        self._devices = []
        self._hits = {}
        self.trace = bool(os.environ.get("BROMEMU_MMIO_TRACE"))
        self._trace_count = 0

    # ---------- 注册 ----------
    def map(self, device: Device) -> Device:
        self._devices.append(device)
        self._devices.sort(key=lambda d: d.base)
        return device

    def find(self, address: int):
        for d in self._devices:
            if d.contains(address):
                return d
        return None

    # ---------- 分发 ----------
    def read(self, machine, address: int, size: int):
        d = self.find(address)
        if d is None:
            return None
        v = d.read(machine, address - d.base, size)
        if v is None:
            return None
        self._note(machine, d, address, size, "r", v)
        return v

    def write(self, machine, address: int, size: int, value: int) -> bool:
        d = self.find(address)
        if d is None:
            return False
        ok = d.write(machine, address - d.base, size, value)
        if ok:
            self._note(machine, d, address, size, "w", value)
        return ok

    # ---------- 横切：追踪 / 统计 ----------
    def _note(self, machine, device, address, size, kind, value):
        if not self.trace:
            return
        try:
            pc = machine.mu.reg_read(UC_ARM_REG_PC)
        except Exception:
            pc = 0
        key = (device.name, address - device.base, pc)
        self._hits[key] = self._hits.get(key, 0) + 1
        self._trace_count += 1
        if self._trace_count % 50000 == 0:
            top = sorted(self._hits.items(), key=lambda kv: -kv[1])[:5]
            print("[mmio-bus] " + ", ".join(
                "%s@0x%X/pc0x%X x%d" % (n, o, p, c) for (n, o, p), c in top),
                flush=True)

    def poll_stats(self):
        """按 (设备, 偏移, PC) 返回读次数降序列表。"""
        return sorted(self._hits.items(), key=lambda kv: -kv[1])
