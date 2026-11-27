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
