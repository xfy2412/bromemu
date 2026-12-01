"""venice_seb.py —— Kirin 970（Venice）SEB 安全引擎模型

**厂商私有，故意不做通用抽象**（寄存器语义/命令集换一颗芯片就变）。

基线值全部取自真机实测（`docs/hardware/02-seb.md` §11，2026-11-29，hunter 在 1.0）：

    0xBDF0F928 = 0xBF400002   版本/身份，高字节 0xBF = 握手通过
    0xBDF0FA24 = 0xD5C63000   外设 ID 魔数
    0xBDF0FAD4 = 0x00000005   安全类型 SECURE
    0xBDF0FABC = 0x00000001   就绪（bit0）
    0xBDF0FE9C = 0x0000000F   六字命令块空闲（bit28-31）
    0xBDF0FA00 = 0x000002D0   结果状态，空闲时 **bit2 = 0**
    0xBDF0FBA0 = 0            结果码，空闲时为 0（完成才置 1）
    0xBDF0FAD0 = 0            收尾/就绪
    0xBDF0FAB0 / +0xAB4 = 0   状态位（空闲）

两级命令接口
------------
① `+0xAA4` 命令寄存器（`docs/11-seb-command-protocol.md`）
       `0x5538(base, cmd, out)`：
           轮询 +0xABC.bit0 → 写 `(cmd<<2)|0x10000` 到 +0xAA4
           → 轮询 +0xAB4.bit0 → 读 +0xAAC
② `+0xE80..+0xE94` 六字命令块（`docs/16`、`docs/17`）
       `0x6934(base, desc)`：轮询 +0xE9C.bit28-31 → 写 6 个字
       描述符 `{数据指针, 操作码, 参数×3, 长度|标志}`，操作码 = `((arg>>24)<<2)|2`
       结果从 `+0xE00` 读回（`0x6BD8`）

⚠️ 本文件目前只实现 **L0 寄存器表面**（第 1 步）。
   哈希运算（第 2 步）留 `_on_block_complete()`，里面已有取描述符的骨架。
"""
from __future__ import annotations

import hashlib
import json
import os
import struct
from typing import Callable, Dict, Optional

from unicorn.arm_const import UC_ARM_REG_PC

#: 真机基线（§11 实测）
BASELINE = {
    0x928: 0xBF400002,
    0xA24: 0xD5C63000,
    0xABC: 0x00000001,
    0xE9C: 0x0000000F,
    0xA00: 0x000002D0,
    0xBA0: 0x00000000,
    0xAD0: 0x00000000,
    0xAB0: 0x00000000,
    0xAB4: 0x00000000,
    0xAA4: 0x00000000,
    0xAA8: 0x00000000,
    0xAAC: 0x00000000,
    0xE00: 0x00000000,      # 结果区（8 个 32 位）
}

#: 六字命令块寄存器基址
BLK_BASE = 0xE80
BLK_WORDS = 6


class SebDevice:
    """SEB 寄存器窗口模型（0xBDF0F000 起）。"""

    def __init__(self, base: int, size: int,
                 results: Dict[int, int],
                 type_getter: Callable[[], object]):
        self.base = base
        self.size = size
        self.results = results
        self.type_getter = type_getter

        self.regs: Dict[int, int] = dict(BASELINE)
        self.cmd = 0
        self.cmd_result: Optional[int] = None

        # 六字命令块：正在收集 / 已收集
        self._blk: list = []
        self.last_block: Optional[list] = None
        #: 最近一次哈希结果（32 字节），None = 还没算
        self.digest: Optional[bytes] = None
        #: manifest（0x4DC90,0x114）的摘要 —— `cmd 0x10..0x17` 回读的就是它
        self.manifest_digest: Optional[bytes] = None
        #: 诊断：把每次六字块的内容打出来
        self.trace_blocks: bool = True
        #: 事件流（VENICE_SEB_TRACE=<path> 时逐行落 JSONL，崩溃也不丢）
        self.trace_path = os.environ.get("VENICE_SEB_TRACE")
        self._trace_f = None
        self.blk_seq = 0
        #: 当前哈希流的累积数据（INIT 清零，FINALIZE 结算）
        self._stream: list = []
        #: 推迟到指令边界执行的工作（写钩子里不能读 guest 内存，见 drain()）
        self._pending: list = []
        #: SEB 内部缓冲区（数据通道）。`+0xF04` = 字节偏移，`+0xF00` = 数据口。
        #: 实测 ROM 通过它搬证书/公钥材料：`[+0x78]=0xD9C`（起点）、`[+0x7C]=0xEA8`（终点）。
        self.fifo = bytearray(0x1000)
        self.fifo_addr = 0
        #: `VENICE_SEB_FIFO_TRACE=1` 时打印每次 `+0xF04` 的设置
        self.trace_fifo = os.environ.get("VENICE_SEB_FIFO_TRACE") == "1"
        #: 实验开关 `VENICE_SEB_FIFO_SRC=manifest`：读 FIFO 时改从 0x4DC00 同偏移取
        self.fifo_src_manifest = (
            os.environ.get("VENICE_SEB_FIFO_SRC") == "manifest")

    # ---------- 推迟执行 ----------
    def defer(self, fn) -> None:
        self._pending.append(fn)

    def drain(self, machine) -> None:
        """由引擎在每条指令前调用 —— 这里读内存是安全的。"""
        while self._pending:
            fn = self._pending.pop(0)
            try:
                fn(machine)
            except Exception as exc:
                print("[seb] 推迟任务失败: %s" % exc, flush=True)

    # ---------- 事件流 ----------
    def _pc(self, machine) -> int:
        try:
            return machine.mu.reg_read(UC_ARM_REG_PC) & 0xFFFFFFFF
        except Exception:
            return 0

    def _emit(self, obj: dict) -> None:
        if not self.trace_path:
            return
        if self._trace_f is None:
            self._trace_f = open(self.trace_path, "w", encoding="utf-8")
        self._trace_f.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self._trace_f.flush()

    # ---------- 地址 ----------
    def contains(self, address: int) -> bool:
        return self.base <= address < self.base + self.size

    #: 装载期摘要预计算（`VENICE_SEB_PRIME=0` 可关）
    PRIME_ADDR = 0x4DC90       # ROM 把 manifest 表拷到 0x4DC00，这里是 +0x90
    PRIME_LEN = 0x114          # = 0x100 证书块 + 0x14 的 20 B 块

    def _prime_from_manifest(self, machine) -> None:
        """模拟"SEB 在装载/解密阶段已经算过摘要"。

        真机依据（2026-12-01）：在下载态调 `0x5538(SEB, 0x10..0x17)` 读回的
        32 字节，与 `sha256(0x4DC90, 0x114)` 逐字节相同；而 ROM 自己是在
        `0x49B8` 里才算的 —— 所以那份值只能是更早阶段（装载/解密）留下的。
        """
        if os.environ.get("VENICE_SEB_PRIME", "1") == "0":
            return
        try:
            raw = bytes(machine.mu.mem_read(self.PRIME_ADDR, self.PRIME_LEN))
        except Exception as exc:
            print("[seb] 装载期摘要预计算失败: %s" % exc, flush=True)
            return
        if not any(raw):
            return                      # 缓冲区还没被拷进来，别算空数据
        self.digest = hashlib.sha256(raw).digest()
        self.manifest_digest = self.digest
        print("[seb] 装载期摘要预计算：sha256(0x%05X, 0x%X) = %s"
              % (self.PRIME_ADDR, self.PRIME_LEN, self.digest[:16].hex()), flush=True)

    def _words(self) -> list:
        """`cmd 0x10..0x17` 的 8 个字。

        有摘要 ⇒ 返回摘要的 8 个 32 位字（真机实测就是这个）；
        没有摘要 ⇒ 回落到 **全 1**（未烧写熔丝态），这样 `0x5028` 的
        popcount 平衡校验（`Σ(32-popcount)`）与 `cmd 0xB` 仍自洽。
        """
        out = []
        for i in range(8):
            if self.digest is not None and i * 4 + 4 <= len(self.digest):
                out.append(int.from_bytes(self.digest[i * 4:i * 4 + 4], "little"))
            else:
                out.append(0xFFFFFFFF)
        return out

    def _cmd_result(self, cmd: int) -> int:
        """简单命令的返回值（写到 +0xAAC）。

        ⚠️ 2026-12-01 真机实测更正：
            `cmd 0x10..0x17` **不只是 eFuse 熔丝字** —— 在"刚算过摘要"的状态下，
            它们返回的是**最近一次算出的 256 位结果**（每次 4 字节），
            实测与 `hashlib.sha256(0x4DC90..+0x114)` 逐字节相同。
            旧模型一律返回 0xFFFFFFFF ⇒ `0x49B8` 的期望摘要变成 32 字节 0xFF ⇒ 必失败。
        """
        if 0x10 <= cmd <= 0x17:
            # 真机证据：返回的是 `sha256(0x4DC90,0x114)`。注意**不能**用 self.digest ——
            # 那是"最近一次任意哈希"，证书链跑过之后会被改写（实测变成 32020301…），
            # 而 ROM 期望的一直是 manifest 那 276 字节的摘要。
            d = self.manifest_digest
            if d is not None and (cmd - 0x10) * 4 + 4 <= len(d):
                return int.from_bytes(d[(cmd - 0x10) * 4:(cmd - 0x10) * 4 + 4], "little")
            return 0xFFFFFFFF
        if cmd == 0x0B:
            # 平衡校验期望值：Σ(32 - popcount(word))，编码成 (r3<<8)|r2
            s = sum(32 - bin(w).count("1") for w in self._words())
            return ((s & 0xFF) | (((s >> 8) & 0xFF) << 8)) & 0xFFFFFFFF
        return int(self.results.get(cmd, 0)) & 0xFFFFFFFF

    # ---------- 读 ----------
    def read(self, machine, offset: int, size: int):
        # 结果区 +0xE00..+0xE1C：吐哈希结果
        if 0xE00 <= offset < 0xE00 + 0x20:
            if self.digest is None:
                return 0
            w = offset - 0xE00
            if w % 4 == 0 and w + 4 <= len(self.digest):
                return int.from_bytes(self.digest[w:w + 4], "little")
            return 0
        if offset == 0xAD4:
            try:
                return int(self.type_getter()) & 0xFFFFFFFF
            except Exception:
                return 5
        #: `+0xB0 / +0xB4 / +0xBC`：状态位 bit0（数据通道/命令就绪）。
        #: 真机由 SEB 置起；恒 1 = 永远就绪。
        #:   0xB4 → `0x6480` 逐字节写的轮询（`0x64A6`）
        #:   0xB0 → `0x6208` 的另一处轮询
        if offset in (0xB0, 0xB4, 0xBC):
            return 1
        #: `+0xF08`：FIFO 状态，bit0 = 可写。
        #: `0x6586` 的循环：先写 `+0xF00`（数据），再轮询 `+0xF08` bit0。
        #: `+0xF04` 是 FIFO 地址寄存器（`0x6572` 用 `[ctx+0x78]` 设）。
        if offset == 0xF08:
            return 1
        #: `+0xF04`：FIFO 字节偏移（可读回）
        if offset == 0xF04:
            return self.fifo_addr & 0xFFFFFFFF
        #: `+0xF00`：数据口，按 32 位读并自动前进 4
        if offset == 0xF00:
            a = self.fifo_addr & 0xFFF
            if self.fifo_src_manifest:
                # 实验假设：SEB 内部缓冲与 ROM 交给它的 manifest 镜像（0x4DC00 起同偏移）
                try:
                    raw = bytes(machine.mu.mem_read((0x4DC00 + a) & 0xFFFFFFFF, 4))
                except Exception:
                    raw = b"\x00" * 4
            else:
                raw = bytes(self.fifo[a:a + 4]).ljust(4, b"\x00")
            w = int.from_bytes(raw, "little")
            self.fifo_addr = (self.fifo_addr + 4) & 0xFFFFFFFF
            return w
        if offset == 0xAAC:
            # 现算（不在写钩子里算）：0x10..0x17 要等推迟的摘要补算完成
            return self._cmd_result(self.cmd) & 0xFFFFFFFF
        if offset == 0xAA4:
            return ((self.cmd << 2) | 0x10000) & 0xFFFFFFFF
        if offset in self.regs:
            return self.regs[offset]
        return None

    # ---------- 写 ----------
    def write(self, machine, offset: int, size: int, value: int) -> bool:
        value &= 0xFFFFFFFF

        # ① 简单命令：+0xAA4
        if offset == 0xAA4:
            self.cmd = (value >> 2) & 0x3FFF
            # 真机：ROM 在读"期望摘要"（cmd 0x10..0x17）时**早于**它自己算哈希，
            # 说明 SEB 在装载/解密阶段已经算过一次（SEB 是透明解密的）。
            # 仿真没建模解密，所以按需补算同一段缓冲区 —— 但**必须推迟**：
            # 写钩子里读 guest 内存会破坏 ARM IT 块（见 drain()）。
            if 0x10 <= self.cmd <= 0x17:
                self.defer(self._prime_from_manifest)
            self.cmd_result = None          # 结果在 read(0xAAC) 时现算
            # 真机：命令完成后 +0xAB4.bit0 置 1，结果码 +0xBA0 = 1
            self.regs[0xAB4] = 1
            self.regs[0xBA0] = 1
            self.regs[0xA00] = 0x000002D4          # bit2 = 1（完成）
            if self.cmd == 0:
                self.regs[0xAB4] = 0
            self._emit({"t": "cmd", "cmd": self.cmd, "res": 0,
                        "pc": self._pc(machine)})
            return True

        if offset == 0xAA8:                        # 带参命令的参数
            self.regs[0xAA8] = value
            return True

        #: `+0xF04`：FIFO 字节偏移
        if offset == 0xF04:
            if self.trace_fifo:
                print("[seb] FIFO addr ← 0x%X" % (value & 0xFFFFFFFF), flush=True)
            self.fifo_addr = value & 0xFFF
            return True
        #: `+0xF00`：数据口，按 32 位写并自动前进 4
        if offset == 0xF00:
            a = self.fifo_addr & 0xFFF
            self.fifo[a:a + 4] = (value & 0xFFFFFFFF).to_bytes(4, "little")
            self.fifo_addr = (self.fifo_addr + 4) & 0xFFFFFFFF
            return True

        # ② 六字命令块
        if BLK_BASE <= offset < BLK_BASE + 4 * BLK_WORDS:
            idx = (offset - BLK_BASE) // 4
            if idx == 0:
                self._blk = []
            self._blk.append(value)
            if len(self._blk) == BLK_WORDS:
                blk = list(self._blk)
                # 同样推迟：算哈希要读 guest 内存
                self.defer(lambda m, b=blk: self._on_block_complete(m, b))
            return True

        # ③ 其它（+0xE9C 状态、+0xA08 启动等）：只记值
        self.regs[offset] = value
        return True

    # ---------- 六字块完成 ----------
    def _on_block_complete(self, machine, blk: list) -> None:
        """第 6 个字写下去 = 硬件开始运算。

        实测（2026-12-01）：**块内槽位随操作变化**，但稳定规律是
        「总线指针 + 紧跟一个 `(len << 2) | 2` 的字」：

            blk = [..., ptr, (len<<2)|2, ...]

        例：`0x00000452` → `0x00000452 >> 2 = 0x114` = 276 字节；
            `0x00000082` → 32 字节（SHA-256 IV）。

        所以不要按固定下标取字段，要**扫**。
        """
        self.last_block = blk
        self.blk_seq += 1
        ptr, length, slot = self._decode_block(blk)

        head = b""
        loc = 0
        if ptr:
            loc = self.bus_to_local(machine, ptr)
            try:
                head = bytes(machine.mu.mem_read(loc, min(length or 32, 32)))
            except Exception:
                head = b""

        if self.trace_blocks:
            print("[seb] blk#%d w=%s → ptr=0x%08X(local 0x%05X) len=0x%X slot=%d"
                  % (self.blk_seq, ["0x%X" % w for w in blk], ptr, loc, length, slot),
                  flush=True)
            if head:
                print("        head: %s" % head[:16].hex(), flush=True)

        self._emit({"t": "blk", "n": self.blk_seq, "w": blk,
                    "ptr": ptr, "loc": loc, "len": length, "slot": slot,
                    "head": head.hex(), "pc": self._pc(machine)})

        # 完成位：+0xE9C 的 bit28-31 已非 0（基线 0x0F），保持即可
        self.regs[0xE9C] = 0x0000000F

        # ---- 哈希流水线（第 2 步）----
        # 实测块序列（2026-12-01，stock 镜像）：
        #   IV(0x1000825) → INIT(0x08000041) → 配置(0x908082B)
        #     → 数据块(裸指针+(len<<2)|2) → FINALIZE(0x80C082B，带输出指针)
        has_high = any(self._is_cmd_magic(w) for w in blk)
        if 0x08000041 in blk:
            self._stream = []
        elif 0x080C082B in blk:
            if ptr:
                data = b"".join(self._stream)
                self.digest = hashlib.sha256(data).digest()
                try:
                    machine.mu.mem_write(loc, self.digest)
                    ok = "写出"
                except Exception as exc:
                    ok = "写出失败(%s)" % exc
                print("[seb] SHA-256(%d B) → 0x%05X %s  %s"
                      % (len(data), loc, ok, self.digest[:16].hex()), flush=True)
        elif not has_high and ptr and length:
            # 裸数据块：累积到流里
            try:
                self._stream.append(bytes(machine.mu.mem_read(loc, length)))
                print("[seb]   ＋数据 0x%05X len=0x%X（累计 %d B）"
                      % (loc, length, sum(len(x) for x in self._stream)), flush=True)
            except Exception as exc:
                print("[seb]   数据读取失败 0x%05X: %s" % (loc, exc), flush=True)

    @staticmethod
    def _is_cmd_magic(w: int) -> bool:
        """是否是"命令魔数"（而不是数据本身或总线指针）。

        实测魔数都在 `0x01xxxxxx` 以上；要排除总线地址（`0xFFF0_0000..`），
        否则 `0xFFF7DC90` 这种指针会被误判成魔数，导致数据块被跳过。
        """
        return w >= 0x01000000 and not (0xFFF00000 <= w < 0xFFFC0000)

    @staticmethod
    def _decode_block(blk: list):
        """在 6 个字里找 `(总线指针, (len<<2)|2)` 这一对。"""
        for i in range(len(blk) - 1):
            w = blk[i] & 0xFFFFFFFF
            nxt = blk[i + 1] & 0xFFFFFFFF
            if 0xFFF00000 <= w < 0xFFFC0000 and (nxt & 3) == 2:
                return w, (nxt >> 2) & 0x3FFFFF, i
        return 0, 0, -1

    def _bus_base(self, machine) -> int:
        """总线基址：ROM 全局 `[0x21F00]`（真机 = 0xFFF30000）。

        `0x4F0C → 0x4224` 就是 `bus = [0x21F00] + local`。**必须读运行时值**，
        不要写死：`docs/16` 记录的 0xFFF30000 只是这台机上的值。
        """
        try:
            return int.from_bytes(bytes(machine.mu.mem_read(0x21F00, 4)), "little")
        except Exception:
            return 0xFFF30000

    def bus_to_local(self, machine, ptr: int) -> int:
        """描述符里的指针是**总线地址**，guest 内存是**本地地址**。"""
        base = self._bus_base(machine)
        if base and base <= ptr < base + 0x00100000:
            return ptr - base
        return ptr

    def _probe_pointer(self, machine, ptr: int, length: int) -> None:
        """诊断：按正确翻译读一次，再列几个错翻译做对照。"""
        try:
            mu = machine.mu
        except Exception:
            return
        base = self._bus_base(machine)
        local = self.bus_to_local(machine, ptr)
        cands = [("bus-0x%X" % (base & 0xFFFFFF) if base else "原值", local)]
        if 0xFFF00000 <= ptr < 0xFFF80000:
            cands.append(("对照 -0xFFF00000", ptr - 0xFFF00000))
        for tag, a in cands:
            try:
                raw = bytes(mu.mem_read(a & 0xFFFFFFFF, min(length or 32, 32)))
                print("       %-18s @0x%05X: %s" % (tag, a & 0xFFFFFFFF, raw[:16].hex()),
                      flush=True)
            except Exception as exc:
                print("       %-18s @0x%05X: <读失败 %s>" % (tag, a & 0xFFFFFFFF, exc),
                      flush=True)
