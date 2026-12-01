"""venice.py -- HiSilicon Kirin 970（Venice）BootROM profile

数值来自对 `sources/venice/brom.bin` 的反汇编：ROM 头的 SP/复位向量、
`movw/movt` 扫出的外设基址、以及启动/校验路径的关键地址。
原始逆向笔记属于私有项目，未随本仓库发布；本文件只保留能从 dump 复现的事实。

验证状态
--------
    ✅ 从复位向量（0x48）跑过 2000 万条指令不崩
    ⏸ 未到 USB 下载态 / 命令循环（卡在读盘：UFS HCI 的就绪模型还没补；
       SEB 是空壳模型、不实现哈希，所以验签必然失败）

已知事实（反汇编）
------------------
* ROM 头：`0x0` = 0x0004DBFC（初始 SP）；`0x4` = 0x00000049（复位向量，Thumb @0x48）
* `0x8` 起是一串 `0x000000B1` —— 指向 `0xB0` 的 `b 0xB0` 死循环，即默认异常处理
* 引导主线在 **`0x618`**（不是 0x620）；下载协议本体 `0x350C`（内部帧分发点 `0x35F8`）；
  SEB 哈希校验 `0x40E0`；逐段校验 `0x3F40`（内部 `0x43CC` 逐段 → `0x4A88`）
* 镜像装载区 `0x20000+0x2000`（即 `0x22000`）
* SRAM 全局：状态字 `0x21E04`、`0x21E08`/`0x21E0C`/`0x21E10`、`0x21200`、
  **总线地址基址 `0x21F00`**（= 0xFFF30000；`0x4224` 用它把 ROM 本地地址翻译成总线地址）
* 外设（`movw/movt` 全量扫描：`0x4020xxxx` 只有 6 个页被访问）：
    - **`0x4020A000` = SCTRL**。`+0x3A0` 的 **bit15 = 存储类型**
      （**1 = UFS / 0 = eMMC**）—— **不是"flash 还是 USB 下载"**
    - **`0x40235114 & 3` = 启动源 strap**（真机下载态实测 `0x0D`，`& 3 == 1`；
      ROM 只在 `0x670` 读它）
    - `0x4020A008` = **启动状态字**：ROM 分别测试 **bit15 / bit20 / bit21 / bit23**
      （真机实测 `0x07000000`，四位全 0，只有 bits 24–26 置位）
    - `0x4020A000` 的 `& 0x78` = **校准时基选择**（`0x10` → 6400/640，否则 80000/8000）
    - `0x4020AE00` = **SoC ID**（真机 `0x36701100`，xloader 日志里 chipid 的来源）
    - `0xBC183000` = **eMMC（Synopsys DW MSHC，SoC 名 SDIO0）**，
      `0xBC182000` = `IOC_MMC1`（eMMC 的 pinmux）。
      ⚠️ **这两个不是 USB**；本机走 UFS，这条 eMMC 路径是死代码
    - **USB 控制器基址 `0xBF10C000`**：`+0x100` PHY、`+0x700` 设备控制器、
      `+0x800`、`+0x810`（`0x1CF8` 一次把这四个基址写进 ctx）
    - `0xBF3C0000` = **UFS HCI**（不是 USB）
    - SEB 密码引擎 `0xBDF0F000` 块：命令口 `+0xAA4`、结果 `+0xAAC`、
      就绪 `+0xABC`、完成 `+0xAB4`、安全类型 `+0xAD4`
* **BootROM 没有 UART，也没有 eFuse/OTP 寄存器窗口**（全量常量扫描的结论）
* `0x40201E04` 这个地址 **ROM 从不访问**（曾误以为它是 `0x21E04` 的外设镜像）
"""
from .base import ChipProfile, MemRegion
from .venice_seb import SebDevice

import os

from pathlib import Path

from unicorn import UC_HOOK_CODE, UC_HOOK_MEM_WRITE

from unicorn.arm_const import (UC_ARM_REG_CPSR, UC_ARM_REG_R0, UC_ARM_REG_R1,
                              UC_ARM_REG_PC, UC_ARM_REG_R2, UC_ARM_REG_R3,
                              UC_ARM_REG_LR, UC_ARM_REG_SP)


# 注：SEB 模型已抽到 `venice_seb.py`（厂商私有语义，不做通用抽象）。
# 旧的内联 `SebDevice` 用 `0xFE9C/0xFA00/0xFBA0/0xF928/0xFA24` 当偏移，
# 那其实是**地址低 16 位**不是偏移（+0xE9C = 0xBDF0FE9C）⇒ 那几个分支从没命中过。


class Venice(ChipProfile):
    name = "venice"
    description = "HiSilicon Kirin 970 (Venice) BootROM"

    rom_file = "sources/{chip}/brom.bin"
    rom_base = 0x00000000
    rom_size = 0x00010000          # 64 KB

    #: LPTIMER0 用 `mmio.CountdownTimer`，它以"已执行指令数"为时间基准
    wants_insn_count = True

    # 复位向量：ROM[4] = 0x49 → Thumb @0x48
    entry = 0x48
    # ROM[0] = 0x0004DBFC
    init_sp = 0x0004DBFC

    def init_cpu(self, mu, entry: int) -> int:
        """Kirin BootROM 是 Thumb-2 代码。

        · ROM[0] 给了初始 SP（ROM 本身不设栈）
        · 入口是奇数地址（interworking 约定：LSB=1 表示目标是 Thumb）
        · 同时要置 CPSR.T，否则引擎会按 ARM 解码 → 第一条就崩
        """
        import os as _os_sp
        sp = int(_os_sp.environ.get("VENICE_SP", str(self.init_sp)), 0)
        mu.reg_write(UC_ARM_REG_SP, sp)
        mu.reg_write(UC_ARM_REG_CPSR, mu.reg_read(UC_ARM_REG_CPSR) | 0x20)

        # 调试：VENICE_JUMP="触发地址,目标PC,SP" 时，命中触发地址后跳转到目标并设栈
        import os as _os_j
        _j_spec = _os_j.environ.get("VENICE_JUMP")
        if _j_spec:
            _j_trig_s, _j_pc_s, _j_sp_s = _j_spec.split(",")
            _j_trig = int(_j_trig_s, 0)
            _j_pc = int(_j_pc_s, 0)
            _j_sp = int(_j_sp_s, 0)

            def _jump_hook(uc, address, size, user_data):
                try:
                    uc.reg_write(UC_ARM_REG_PC, _j_pc)
                    uc.reg_write(UC_ARM_REG_SP, _j_sp)
                    print("[venice] jump @0x%X -> pc=0x%X sp=0x%X"
                          % (_j_trig, _j_pc, _j_sp), flush=True)
                except Exception as e:
                    print("[venice] jump 失败:", e, flush=True)

            mu.hook_add(UC_HOOK_CODE, _jump_hook, begin=_j_trig, end=_j_trig + 2)
            print("[venice] jump 注入已启用", flush=True)

        # 优化：VENICE_FASTFORWARD="0xSTART,0xEND,NAME" 时，用 Python 代工大循环
        import os as _os_ff
        _ff_spec = _os_ff.environ.get("VENICE_FASTFORWARD")
        if _ff_spec:
            _ff_start_s, _ff_end_s, _ff_name = _ff_spec.split(",")
            _ff_start = int(_ff_start_s, 0)
            _ff_end = int(_ff_end_s, 0)

            def _ff_hook(uc, address, size, user_data):
                try:
                    if _ff_name == "shift_copy_23000":
                        # 0x310A2 循环：r3 += 4; r1 = *(r3 + r2 + 0xFFC); *(r3-4) = r1
                        r3 = uc.reg_read(UC_ARM_REG_R3) & 0xFFFFFFFF
                        r2 = uc.reg_read(UC_ARM_REG_R2) & 0xFFFFFFFF
                        # 先探测目标范围是否都可读，否则放弃快进（回退真实执行）
                        probe_r3 = r3
                        try:
                            while True:
                                probe_r3 = (probe_r3 + 4) & 0xFFFFFFFF
                                src = (probe_r3 + r2 + 0xFFC) & 0xFFFFFFFF
                                uc.mem_read(src, 4)
                                if probe_r3 == 0x23000:
                                    break
                        except Exception:
                            print("[venice] ff probe fail: r3=0x%X r2=0x%X src=0x%X"
                                  % (probe_r3, r2, src), flush=True)
                            raise
                        while True:
                            r3 = (r3 + 4) & 0xFFFFFFFF
                            src = (r3 + r2 + 0xFFC) & 0xFFFFFFFF
                            val = int.from_bytes(bytes(uc.mem_read(src, 4)), "little")
                            uc.mem_write((r3 - 4) & 0xFFFFFFFF, val.to_bytes(4, "little"))
                            if r3 == 0x23000:
                                break
                        uc.reg_write(UC_ARM_REG_R3, 0x23000)
                        uc.reg_write(UC_ARM_REG_R1, val)
                        uc.reg_write(UC_ARM_REG_PC, _ff_end | 1)
                        print("[venice] fastforward %s 完成" % _ff_name, flush=True)
                    else:
                        print("[venice] 未知 fastforward: %s" % _ff_name, flush=True)
                except Exception as e:
                    print("[venice] fastforward 失败:", e, flush=True)

            mu.hook_add(UC_HOOK_CODE, _ff_hook, begin=_ff_start, end=_ff_start + 2)
            print("[venice] fastforward 已启用 @0x%X (%s)" % (_ff_start, _ff_name), flush=True)

        # 诊断：VENICE_TRACE_CALLS=0xA,0xB,... 时，打印这些地址处的 r0-r3 与栈参数
        import os as _os_tc
        _tc_spec = _os_tc.environ.get("VENICE_TRACE_CALLS")
        if _tc_spec:
            for _tc in _tc_spec.split(","):
                _tc_addr = int(_tc, 0)

                def _mk_tc(a):
                    def _tc_hook(uc, address, size, user_data):
                        try:
                            sp = uc.reg_read(UC_ARM_REG_SP)
                            args = []
                            for i in range(4):
                                args.append(uc.mem_read(sp + 4 * i, 4))
                            words = [int.from_bytes(a2, "little") for a2 in args]
                            print("[call] pc=0x%X r0=0x%X r1=0x%X r2=0x%X r3=0x%X "
                                  "stk=[0x%X,0x%X,0x%X,0x%X]" % (
                                      a,
                                      uc.reg_read(UC_ARM_REG_R0),
                                      uc.reg_read(UC_ARM_REG_R1),
                                      uc.reg_read(UC_ARM_REG_R2),
                                      uc.reg_read(UC_ARM_REG_R3),
                                      words[0], words[1], words[2], words[3]),
                                  flush=True)
                        except Exception:
                            pass
                    return _tc_hook

                mu.hook_add(UC_HOOK_CODE, _mk_tc(_tc_addr),
                            begin=_tc_addr, end=_tc_addr + 2)
            print("[venice] 调用参数追踪已启用", flush=True)

        # 诊断：VENICE_DUMP_SEB=1 时，打印 SEB 命令包装（0x5538）与描述符构造（0x6a70）的入参
        import os as _os_seb
        if _os_seb.environ.get("VENICE_DUMP_SEB"):

            def _dump_seb_cmd(uc, address, size, user_data):
                try:
                    print("[seb] 0x5538 cmd=0x%X out=0x%X"
                          % (uc.reg_read(UC_ARM_REG_R1), uc.reg_read(UC_ARM_REG_R2)),
                          flush=True)
                except Exception:
                    pass

            def _dump_desc(uc, address, size, user_data):
                try:
                    regs = [uc.reg_read(r) for r in (UC_ARM_REG_R0, UC_ARM_REG_R1,
                                                     UC_ARM_REG_R2, UC_ARM_REG_R3)]
                    print("[desc] 0x6a70 r0=0x%X r1=0x%X r2=0x%X r3=0x%X" % tuple(regs),
                          flush=True)
                    for tag, ptr in (("r1", regs[1]), ("r2", regs[2]), ("r3", regs[3])):
                        if 0xFFF00000 <= ptr < 0xFFF80000:
                            ptr = ptr - 0xFFF00000
                        if 0x10000 <= ptr < 0xFFFFFFFF:
                            raw = bytes(uc.mem_read(ptr, 0x40))
                            print("        %s@0x%X: %s" % (tag, ptr, raw.hex()), flush=True)
                except Exception as exc:
                    print("        dump failed:", exc, flush=True)

            mu.hook_add(UC_HOOK_CODE, _dump_seb_cmd, begin=0x5538, end=0x553A)
            mu.hook_add(UC_HOOK_CODE, _dump_desc, begin=0x6A70, end=0x6A72)

            def _dump_submit(uc, address, size, user_data):
                """0x4F0C 是 2 字节跳板 `b.w 0x4224`：
                把 ROM 本地地址翻译成**总线地址**（`[0x21F00] + off`，
                `[0x21F00]` 真机实测 = 0xFFF30000）。所以这里打的是"待翻译的
                缓冲区指针 + 长度"，不是"提交"。"""
                try:
                    ptr = uc.reg_read(UC_ARM_REG_R0)
                    ln = uc.reg_read(UC_ARM_REG_R3)
                    if ln > 0x200:
                        ln = 0x200
                    if 0x10000 <= ptr < 0x80000 and ln:
                        raw = bytes(uc.mem_read(ptr, ln))
                        print("[xlate] 0x%X len=0x%X: %s" % (ptr, ln, raw.hex()), flush=True)
                except Exception:
                    pass

            mu.hook_add(UC_HOOK_CODE, _dump_submit, begin=0x4F0C, end=0x4F0E)
            print("[venice] SEB dump 已启用", flush=True)

        # 诊断：VENICE_SP_ADDR=0x... 时，在该地址打印 sp/lr（可多个，逗号分隔）
        import os as _os_sa
        _sa_spec = _os_sa.environ.get("VENICE_SP_ADDR")
        if _sa_spec:
            for _sa in _sa_spec.split(","):
                _sa_addr = int(_sa, 0)

                def _mk_sp_hook(a):
                    def _sp_hook(uc, address, size, user_data):
                        try:
                            print("[sp@0x%X] sp=0x%X lr=0x%X" % (
                                a, uc.reg_read(UC_ARM_REG_SP),
                                uc.reg_read(UC_ARM_REG_LR)), flush=True)
                        except Exception:
                            pass
                    return _sp_hook

                mu.hook_add(UC_HOOK_CODE, _mk_sp_hook(_sa_addr),
                            begin=_sa_addr, end=_sa_addr + 2)

        # 诊断/建模：VENICE_SKIP_DELAY=1 时，把纯 CPU 延时（0x243B0）的时长清零
        import os as _os_d
        if _os_d.environ.get("VENICE_SKIP_DELAY"):

            def _skip_delay(uc, address, size, user_data):
                try:
                    uc.reg_write(UC_ARM_REG_R0, 0)
                except Exception:
                    pass

            mu.hook_add(UC_HOOK_CODE, _skip_delay, begin=0x243B0, end=0x243B2)
            print("[venice] 延时跳过已启用", flush=True)

        # 诊断：VENICE_PC_HIST=1 时，统计 PC 热点（每 100 万条打印一次 top10）
        import os as _os_ph
        if _os_ph.environ.get("VENICE_PC_HIST"):
            _hist = {}
            _total = [0]

            def _pc_hist(uc, address, size, user_data):
                try:
                    pc = uc.reg_read(UC_ARM_REG_PC)
                    _hist[pc] = _hist.get(pc, 0) + 1
                    _total[0] += 1
                    if _total[0] % 1000000 == 0:
                        top = sorted(_hist.items(), key=lambda kv: -kv[1])[:10]
                        print("[pc-hist] %dM: %s" % (
                            _total[0] // 1000000,
                            ", ".join("0x%X×%d" % (a, c) for a, c in top)), flush=True)
                        _hist.clear()
                except Exception:
                    pass

            mu.hook_add(UC_HOOK_CODE, _pc_hist)
            print("[venice] PC 直方图已启用", flush=True)

        # 诊断：VENICE_DUMP_DIGEST=1 时，在 0x49b8（32 字节摘要比对）打印两侧指针与内容
        import os as _os_dg
        if _os_dg.environ.get("VENICE_DUMP_DIGEST"):

            def _dump_digest(uc, address, size, user_data):
                try:
                    regs = [uc.reg_read(r) for r in (UC_ARM_REG_R0, UC_ARM_REG_R1,
                                                     UC_ARM_REG_R2, UC_ARM_REG_R3)]
                    print("[digest] 0x49b8 r0=0x%X r1=0x%X r2=0x%X r3=0x%X" % tuple(regs),
                          flush=True)
                    for tag, ptr in (("r0", regs[0]), ("r1", regs[1])):
                        if 0x10000 <= ptr < 0x80000:
                            raw = bytes(uc.mem_read(ptr, 0x20))
                            print("        %s@0x%X: %s" % (tag, ptr, raw.hex()), flush=True)
                except Exception as exc:
                    print("        dump failed:", exc, flush=True)

            mu.hook_add(UC_HOOK_CODE, _dump_digest, begin=0x49B8, end=0x49BA)
            print("[venice] digest dump 已启用", flush=True)

        # 诊断：VENICE_WATCH_RD=lo,hi 时，打印该 RAM 区间的读（含 PC）
        import os as _os_wr
        _wr_spec = _os_wr.environ.get("VENICE_WATCH_RD")
        if _wr_spec:
            _wr_lo, _wr_hi = [int(x, 0) for x in _wr_spec.split(",")]

            def _watch_rd(uc, access, address, size, value, user_data):
                try:
                    print("[rd] pc=0x%X addr=0x%X size=%d"
                          % (uc.reg_read(UC_ARM_REG_PC), address, size), flush=True)
                except Exception:
                    pass

            mu.hook_add(UC_HOOK_MEM_READ, _watch_rd, begin=_wr_lo, end=_wr_hi - 1)
            print("[venice] RAM 读监视已启用", flush=True)

        # 诊断：VENICE_DUMP_CTX=0xADDR,<file> 时，在该地址把 0x20000..0x20E38 存盘
        import os as _os_ctx
        _ctx_spec = _os_ctx.environ.get("VENICE_DUMP_CTX")
        if _ctx_spec:
            _ctx_addr_s, _ctx_file = _ctx_spec.split(",", 1)
            _ctx_addr = int(_ctx_addr_s, 0)

            def _dump_ctx(uc, address, size, user_data):
                try:
                    blk = bytes(uc.mem_read(0x20000, 0xE38))
                    with open(_ctx_file, "wb") as fh:
                        fh.write(blk)
                    print("[venice] ctx 已存盘 -> %s" % _ctx_file, flush=True)
                except Exception as e:
                    print("[venice] ctx dump 失败:", e, flush=True)

            mu.hook_add(UC_HOOK_CODE, _dump_ctx, begin=_ctx_addr, end=_ctx_addr + 2)
            print("[venice] ctx dump 已启用 @0x%X" % _ctx_addr, flush=True)

        # 诊断：VENICE_PROBE_SP=1 时，进入 0x450 打印 SP 与 LR
        import os as _os_sp
        if _os_sp.environ.get("VENICE_PROBE_SP"):

            def _probe_sp(uc, address, size, user_data):
                try:
                    print("[sp] 0x450 entry sp=0x%X lr=0x%X"
                          % (uc.reg_read(UC_ARM_REG_SP), uc.reg_read(UC_ARM_REG_LR)),
                          flush=True)
                except Exception:
                    pass

            mu.hook_add(UC_HOOK_CODE, _probe_sp, begin=0x450, end=0x452)
            print("[venice] SP 探针已启用", flush=True)

        # 研究用：VENICE_FORCE_OK=0xADDR 时，在该地址把 r0 置 0（强制"成功"分支）
        import os as _os_ok
        _ok_spec = _os_ok.environ.get("VENICE_FORCE_OK")
        if _ok_spec:
            _ok_addr = int(_ok_spec, 0)

            def _force_ok(uc, address, size, user_data):
                try:
                    uc.reg_write(UC_ARM_REG_R0, 0)
                except Exception:
                    pass

            mu.hook_add(UC_HOOK_CODE, _force_ok, begin=_ok_addr, end=_ok_addr + 2)
            print("[venice] 强制成功钩子 @0x%X" % _ok_addr, flush=True)

        # 差异追踪：VENICE_MEMTRACE=<outfile> 时，记录 ROM 代码(<0x10000)对 MMIO(>=0x40000000)
        # 的每次读写（地址/PC/值），用于对比 flash/USB 两条分支
        import os as _os_mt
        _mt_path = _os_mt.environ.get("VENICE_MEMTRACE")
        if _mt_path:
            _mt_f = open(_mt_path, "w", encoding="utf-8")

            def _mt_read(uc, access, address, size, value, ud):
                try:
                    pc = uc.reg_read(UC_ARM_REG_PC)
                except Exception:
                    return
                if pc < 0x10000 and address >= 0x40000000:
                    try:
                        _mt_f.write("R %08X %X %08X\n" % (address, size, pc))
                    except Exception:
                        pass

            def _mt_write(uc, access, address, size, value, ud):
                try:
                    pc = uc.reg_read(UC_ARM_REG_PC)
                except Exception:
                    return
                if pc < 0x10000 and address >= 0x40000000:
                    try:
                        _mt_f.write("W %08X %X %08X %08X\n" % (address, size, pc, value & 0xFFFFFFFF))
                    except Exception:
                        pass

            mu.hook_add(UC_HOOK_MEM_READ, _mt_read)
            mu.hook_add(UC_HOOK_MEM_WRITE, _mt_write)
            print("[venice] 内存追踪已启用 -> %s" % _mt_path, flush=True)

        # 诊断：VENICE_DUMP_STACK=0xADDR 时，在该地址打印 SP/LR 与栈上 24 个字
        import os as _os_ds
        _ds_spec = _os_ds.environ.get("VENICE_DUMP_STACK")
        if _ds_spec:

            def _dump_stack(uc, address, size, user_data):
                try:
                    sp = uc.reg_read(UC_ARM_REG_SP)
                    lr = uc.reg_read(UC_ARM_REG_LR)
                    print("[stack] @0x%X sp=0x%X lr=0x%X"
                          % (address, sp, lr), flush=True)
                    words = []
                    for k in range(24):
                        a = sp + 4 * k
                        try:
                            w = int.from_bytes(bytes(uc.mem_read(a, 4)), "little")
                        except Exception:
                            w = -1
                        words.append("+%02X:0x%08X" % (4 * k, w))
                    for row in range(0, 24, 4):
                        print("[stack] " + "  ".join(words[row:row + 4]), flush=True)
                except Exception as e:
                    print("[stack] dump 失败:", e, flush=True)

            _ds_addr = int(_ds_spec, 0)
            mu.hook_add(UC_HOOK_CODE, _dump_stack, begin=_ds_addr, end=_ds_addr + 2)
            print("[venice] 栈 dump 钩子已启用 @0x%X" % _ds_addr, flush=True)

        # 诊断：VENICE_WATCH=lo,hi 时，记录该区间内的每次写（默认 0x40000-0x80000 栈区）
        import os as _os_w
        _spec = _os_w.environ.get("VENICE_WATCH")
        if _spec:
            _lo, _hi = (0x40000, 0x80000)
            if _spec != "1":
                _parts = _spec.split(",")
                _lo, _hi = int(_parts[0], 0), int(_parts[1], 0)

            def _watch_write(uc, access, address, size, value, user_data):
                pc = uc.reg_read(UC_ARM_REG_PC)
                try:
                    print("[watch] pc=0x%X wr 0x%X size=%d val=0x%X"
                          % (pc, address, size, value), flush=True)
                except Exception:
                    pass

            mu.hook_add(UC_HOOK_MEM_WRITE, _watch_write, begin=_lo, end=_hi - 1)
            print("[venice] 写监视已启用 0x%X..0x%X" % (_lo, _hi), flush=True)

        # 诊断：VENICE_DUMP_HASH=1 时，打印 0x4964（哈希）的入参
        import os as _os_h
        if _os_h.environ.get("VENICE_DUMP_HASH"):
            def _dump_hash(uc, address, size, user_data):
                print("[hash] 0x4964(r0=0x%X, r1=0x%X, r2=0x%X, r3=0x%X)"
                      % (uc.reg_read(UC_ARM_REG_R0), uc.reg_read(UC_ARM_REG_R1),
                         uc.reg_read(UC_ARM_REG_R2), uc.reg_read(UC_ARM_REG_R3)),
                      flush=True)
                try:
                    for tag, ptr in (("r1", uc.reg_read(UC_ARM_REG_R1)), ("r2", uc.reg_read(UC_ARM_REG_R2))):
                        raw = bytes(uc.mem_read(ptr, 0x30))
                        print("        %s@0x%X: %s" % (tag, ptr, raw.hex()), flush=True)
                except Exception as exc:
                    print("        dump failed:", exc, flush=True)
            mu.hook_add(UC_HOOK_CODE, _dump_hash, begin=0x4964, end=0x4966)

        # 诊断：VENICE_DUMP_MEMCMP=1 时，把 0x47CC 的 (computed, expected, len) 打出来
        import os as _os_dump
        if _os_dump.environ.get("VENICE_DUMP_MEMCMP"):
            def _dump_cmp(uc, address, size, user_data):
                a = uc.reg_read(UC_ARM_REG_R0)
                b = uc.reg_read(UC_ARM_REG_R1)
                n = uc.reg_read(UC_ARM_REG_R2)
                try:
                    da = bytes(uc.mem_read(a, min(n, 64)))
                    db = bytes(uc.mem_read(b, min(n, 64)))
                    print("[memcmp] 0x47CC a=0x%05X b=0x%05X len=%d" % (a, b, n),
                          flush=True)
                    print("  computed(a@0x%05X): %s" % (a, da.hex()), flush=True)
                    print("  expected(b@0x%05X): %s" % (b, db.hex()), flush=True)
                except Exception as e:
                    print("[memcmp] dump failed:", e, flush=True)
            mu.hook_add(UC_HOOK_CODE, _dump_cmp, begin=0x47CC, end=0x47CE)

        # 诊断：VENICE_DUMP_467C=1 时，dump 0x467C 的"期望摘要"结构
        #
        # `0x467C(r0=base, r1=?, r2=struct)`：
        #   [struct+0x24] != 0 → memcpy(sp+0x30, struct+4, 0x20)  ← 期望摘要来自 struct+4
        #   否则走 0x48C8，由 SEB 批量命令填 sp+0x30
        import os as _os_467c
        if _os_467c.environ.get("VENICE_DUMP_467C"):

            def _dump_467c(uc, address, size, user_data):
                try:
                    r2 = uc.reg_read(UC_ARM_REG_R2) & 0xFFFFFFFF
                    w0 = int.from_bytes(bytes(uc.mem_read(r2, 4)), "little")
                    w24 = int.from_bytes(bytes(uc.mem_read(r2 + 0x24, 4)), "little")
                    buf = bytes(uc.mem_read(r2 + 4, 0x20))
                    print("[467C] struct=0x%05X [0]=0x%08X [0x24]=0x%X"
                          % (r2, w0, w24), flush=True)
                    print("       期望摘要@0x%05X: %s" % (r2 + 4, buf.hex()), flush=True)
                except Exception as exc:
                    print("[467C] dump 失败:", exc, flush=True)

            mu.hook_add(UC_HOOK_CODE, _dump_467c, begin=0x467C, end=0x467E)
            print("[venice] 0x467C 结构 dump 已启用", flush=True)

        # 数据通道就绪：`0x6480`（逐字节写）在 `0x64A6..0x64AE` 轮询 `[ctx+0xB4]` bit0，
        # 真机由 SEB 置起；仿真里没人写它 ⇒ 死等。这里在轮询点前把它置 1。
        # （在 code 钩子里写内存是安全的；写钩子里写会破坏 IT 块，见 machine.py 注释）
        # 说明：数据通道就绪位 `SEB+0xB4` 已由 `venice_seb.SebDevice.read` 恒返回 1，
        # 不再需要在这里挂钩子（2026-12-01）。

        # 证书链策略：`VENICE_CERTCHAIN=pass|fail`（默认 pass）
        #
        # 为什么不真实校验：证书/密钥材料只存在于 SEB 的启动期内部状态，
        # 静态镜像与下载态都取不到（4 条路径已实测排除，见 docs/chips/venice.md）。
        # 而它的语义是"这张证书是不是这套设备的"，与"镜像有没有被改"无关 ——
        # 后者由载荷摘要比对负责。所以这里按上层调用者的意思给结论，
        # 并**显式打日志**，避免以后有人把仿真结论当成"证书链已验证"。
        _cc = os.environ.get("VENICE_CERTCHAIN", "pass")
        if _cc in ("pass", "fail"):
            _cc_rc = 0 if _cc == "pass" else 0xF7000001

            def _certchain(uc, address, size, user_data):
                uc.reg_write(UC_ARM_REG_R0, _cc_rc)
                uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR) | 1)

            mu.hook_add(UC_HOOK_CODE, _certchain, begin=0x5E5C, end=0x5E5E)
            print("[venice] 证书链策略=%s（⚠️ 未真实校验 SEB 材料，结论只反映载荷摘要）"
                  % _cc, flush=True)

        # 研究用捷径：VENICE_SKIP_DIGEST=1 时，强制 0x49B8 的哈希比对"相等"
        #
        # 注意（2026-11-29 更正）：ROM 的摘要**不是软件实现的 SHA-256**，而是
        # **SEB 硬件**算的：
        #   · 0x6964 把 SHA-256 IV（ROM 常量 0x6DA4）写进 SEB 的 0xE80..0xE94
        #     （ROM 内没有任何 K 常量表 ⇒ 不可能在本地做轮函数）
        #   · 0x6A70 构造 6 字描述符 {数据指针, 操作码, 参数×3, 长度|标志}
        #   · 结果从 SEB+0xE00 / +0xA00 读回（0x6BD8）
        # 本文件里的 SebDevice 是空壳模型（不实现哈希），所以比对必然失败。
        # 要真正跑通，应给 SebDevice 加"按描述符数据指针算 SHA-256 写回内存"的实现，
        # 而不是用这个开关兜底。
        import os as _os_skip
        if _os_skip.environ.get("VENICE_SKIP_DIGEST"):
            def _force_equal(uc, address, size, user_data):
                uc.reg_write(UC_ARM_REG_R0, 1)
            mu.hook_add(UC_HOOK_CODE, _force_equal, begin=0x49D8, end=0x49DA)
            print("[venice] 已启用跳过摘要比对（VENICE_SKIP_DIGEST）", flush=True)
        return entry | 1

    #: BootROM 没有日志，这里给关键地址配"旁白"
    log_points = {
        0x000048: "BootROM 复位入口  sp=0x{sp:X}",
        0x000420: "SEB 预加载准备（写 [0x21F00] = 0xFFF30000 总线基址）  r0=0x{r0:X}",
        0x000450: "verify 主函数（解析 → 拷贝 → 哈希）  r0=0x{r0:X} len=0x{r1:X}",
        0x0005AC: "读盘分派（按 0x4020A3A0.bit15 选 UFS/eMMC）  r0=0x{r0:X}",
        0x000670: "读启动源 strap（0x40235114 & 3）",
        0x0006AC: "设备初始化（0x4A8）  r0=0x{r0:X}",
        0x000726: "跳转到镜像 entry  0x{r3:X}",
        0x003E68: "解析容器链  base=0x{r0:X}",
        0x004484: "解析容器块（magic/版本/type）  blk=0x{r0:X}",
        0x0040E0: "SEB 哈希校验（骨架；按安全类型分支）  r0=0x{r0:X} limit=0x{r1:X} r2=0x{r2:X}",
        0x004018: "问 SEB「要不要验签」(cmd 0x33)，看返回 bit23",
        0x003F40: "逐段校验  r0=0x{r0:X}",
        0x0043CC: "段循环（逐条 → 0x4A88）  seg=0x{r0:X}",
        0x004F58: "SEB 就绪 / 身份检查（+0x928 高字节须 0xBF、+0xA24 须 0xD5C63000）",
    }

    #: SEB 命令号 → 结果值。结果位域由**消费代码**决定，不是硬件文档。
    #:
    #: ⚠️ `0x33` 是**验签门控**，不是查询（`0x4018`）：
    #:      bit23 = 0 → ROM 直接返回成功，**完全不做逐段校验**
    #:      bit23 = 1 → 才进入 `0x3DD4` → `0x43CC` → `0x4A88`
    #:    所以这里给 0（默认"不用验"）会让验签路径**根本不执行**。
    #:    想跑通验签，得给 `0x00800000`，并且 SebDevice 要真算哈希。
    SEB_RESULTS = {
        0x0A: 0x00030000,   # 取状态：bits16-19 = 3
        0x0B: 0x00000000,   # 熔丝字的累加期望值（与 0x10..0x17 的 popcount 汇总比对）
        0x33: 0x00000000,   # ⚠️ 验签门控：bit23 决定要不要验（见上）
        0x3F: 0x00000000,
        #: 熔丝字（`0x5028` 循环读取 `cmd 0x10..0x17`，共 8 字 / 256 位）：
        #: 全 1 ⇒ 每字 popcount = 32 ⇒ 每条贡献 0 ⇒ 总和 0，与 `cmd 0x0B` 的期望值一致。
        #: 真机这两个值是 0/1 混合，ROM 用它做**完整性自检**（不是选公钥）。
        **{i: 0xFFFFFFFF for i in range(0x10, 0x18)},
    }

    #: 调试字符设备：往 0x90000000 写一个字节 = 打印到终端
    debug_putc_addr = 0x90000000

    # ---------- 动态寄存器模型（等待位/响应寄存器） ----------
    def __init__(self):
        # 0x4023E000 块（LPTIMER0）由 mmio.CountdownTimer 建模，状态在设备里
        # 0x4023E000 / 0x4023E008：触发与命令/掩码
        self._trig = 0
        self._cmd = 0
        self._evt_injected = False
        self._evt_count = 0
        self._dumped = False
        self._img = None
        self._seb_cmd = 0

    def _image(self) -> bytes:
        """flash 里"应该读到"的数据：合成镜像（由 tools/make_xloader_shape.py 生成）。"""
        if self._img is None:
            import os as _os_img
            override = _os_img.environ.get("VENICE_IMAGE")
            p = (Path(override) if override
                 else Path(__file__).resolve().parents[2] / "sources/venice/xloader_synth.bin")
            raw = p.read_bytes() if p.exists() else b""
            # VENICE_LOAD=elf: 模拟真机加载布局
            #   分区 0x0..0x1000 = 容器头；0x1000 起 = ELF（大小 0x21000 主镜像）
            #   BootROM 把 ELF 放到 0x23000 ⇒ 映射成 "0x1000 零 + ELF 前 0x21000"
            mode = _os_img.environ.get("VENICE_LOAD")
            if mode == "elf" and len(raw) > 0x1000:
                body = raw[0x1000:0x1000 + 0x21000]
                raw = raw[:0x1000] + body
            self._img = raw
        return self._img

    # 安全 SRAM 别名窗口：0xFFF00000..0xFFF80000 ↔ 0x00000..0x80000
    ALIAS_BASE = 0xFFF00000
    ALIAS_SIZE = 0x80000

    def _mmio_bus(self):
        """通用 MMIO 设备总线（设备模型见 emu/mmio.py）。"""
        bus = getattr(self, "_bus", None)
        if bus is None:
            import os as _os_bus
            from ..mmio import (AliasWindow, ClockDevice, ConstDevice, CountdownTimer,
                        HandshakeDevice, MmioBus, RegFileDevice, TimerDevice)
            bus = MmioBus()
            # 安全 SRAM 别名：0xFFF00000..0xFFF80000 ↔ 低 512 KB
            bus.map(AliasWindow(self.ALIAS_BASE, self.ALIAS_SIZE, 0x0))
            # 虚拟时间：硬件计数器每次读都前进，避免延时循环永远自旋
            # （0x40208000 这一页 **BootROM 不访问**，只在跑 xloader 时才可能有用；
            #   保留它以免影响 xloader 相关的实验，但别把它当成 BootROM 的时基）
            bus.map(TimerDevice(0x40208000, 0x1000, 0x1000000))
            # **LPTIMER0**（0x4023E000）：LOAD / VALUE / CONTROL 三寄存器递减计数器。
            #   CONTROL = 0xC2 → bit7 使能｜bit6 周期｜bit1 32 位｜预分频 0
            #   输入 32.768 kHz，**递减**（不是递增；以前这里写成自由递增计数器了）
            #   时间基准 = 已执行指令数（见 emu/machine.py 的 insn_count）
            #   `0x3B88` 会写 LOAD/CONTROL 然后轮询 VALUE 变化 ⇒ 走硬件计时分枝
            _tpi = int(_os_bus.environ.get("VENICE_TICKS_PER_INSN", "64"), 0)
            bus.map(CountdownTimer(0x4023E000, 0x1000,
                                   enable_bit=7, ticks_per_insn=_tpi,
                                   load_reset=0xFFFFFFFF,
                                   control_reset=0x00000000))
            # PMU/电源域：真机实测值（2026-11-28）
            bus.map(RegFileDevice(0xA8A00000, 0x10000, {
                0x9064: 0x30118079,
                0x9080: 0x55253455,
                0x918C: 0x0FFFFFFF,
                0x20008: 0x00000000,
            }, default=0xFFFFFFFF))
            # 时钟控制器：默认值取自真机 dump（reg_clock_BFD7E000.bin）
            bus.map(RegFileDevice(0xBFD7E000, 0x20, {
                0x00: 0x3AAAA80A, 0x04: 0x070F1015, 0x08: 0x0100000F,
                0x0C: 0x000024A2, 0x18: 0x08000000,
            }, default=0))
            # PLL 握手：请求 @+0x00 -> 状态 @+0x08 置位 -> 确认 @+0x04 清零
            bus.map(HandshakeDevice(0xBFD7E020, 0x20, 0x08, 0x00, 0x04, 0x08000000))
            bus.map(ConstDevice(0xBF94F000, 0x1000, 0x08000000))
            # 0x238CA 轮询的状态寄存器（真机实测 0x40224200=1、0x402242C0=1）
            bus.map(RegFileDevice(0x40224000, 0x1000, {0x200: 1, 0x2C0: 1}, default=0))
            # 启动源 strap（真机 COM1.0 实测 0xD；ROM 在 0x670 用 val&3 分支）
            bus.map(RegFileDevice(0x40235000, 0x1000, {0x114: 0x0D}, default=0))
            # 早期时钟/复位寄存器（真机实测均为 1）
            bus.map(RegFileDevice(0x4020B000, 0x1000, {0x004: 1, 0x400: 1}, default=0))
            bus.map(RegFileDevice(0x40211000, 0x1000, {0x814: 0x20}, default=0))
            bus.map(RegFileDevice(0x40231000, 0x1000, {
                0x040: 0x04906404, 0x044: 0x02000000, 0x048: 0x04903E04,
                0x04C: 0x02800000, 0x0EC: 0x04A05D05, 0x0F0: 0x06C00000,
                0x460: 1,
            }, default=0))
            # SCTRL（0x4020A000）。数值全部来自真机下载态实测。
            #
            # ⚠️ `+0x3A0` 的 **bit15 是存储类型**（1 = UFS / 0 = eMMC），
            #    **不是"flash 还是 USB 下载"** —— 这一点以前注释写错过。
            #    本机是 UFS，所以 `_bootmode` 的 bit15 恒为 1。
            #    启动源（进不进 USB 下载态）看的是 `0x40235114 & 3`（见上一段 strap）。
            _bootmode = 0x0880C000        # bit15 = 1 → UFS（真机实测值）
            if _os_bus.environ.get("VENICE_BOOTMODE") == "emmc":
                _bootmode = 0x08804000    # bit15 = 0 → eMMC（只在 eMMC 机型上成立）
            bus.map(RegFileDevice(0x4020A000, 0x1000, {
                # +0x000：低字节 & 0x78 = 校准时基选择（0x24 → 0x20 → 80000/8000）
                0x000: 0x00000024,
                0x004: 0x00000000,
                # +0x008：启动状态字。ROM 测 bit15/20/21/23；实测这四位全 0
                0x008: 0x07000000,
                0x010: 0x00000000,
                # +0x10C：USB 时钟就绪轮询（0x388C 要 bit0 == 1；真机实测 0x00000007）
                0x10C: 0x00000007,
                0x378: 0x0002E000,
                # +0x40C = SCBAKDATA0（备份数据 0）
                0x40C: 0x00000000,
                0x534: 0x000DBBF6,
                0x854: 0x80000101,
                0x858: 0x00000000,
                # +0xE00 = SCSOCID0（SoC ID，真机 0x36701100）
                0xE00: 0x36701100,
                # +0xE1C = SCPERSTAT_POR_RESERVED3（上电复位保留）
                0xE1C: 0x00000000,
                # +0x3A0 bit15 = 存储类型
                0x3A0: _bootmode,
            }, default=0))
            # SEB 安全引擎（命令锁存/完成位/结果）
            seb = SebDevice(0xBDF0F000, 0x1000, self.SEB_RESULTS,
                            lambda: __import__("os").environ.get("VENICE_TYPE", "0"))
            bus.map(seb)
            self._seb = seb            # 供 drain_deferred 使用
            bus.trace = bool(_os_bus.environ.get("BROMEMU_MMIO_TRACE")
                             or _os_bus.environ.get("VENICE_MMIO_TRACE"))
            self._bus = bus
        return bus

    def read_mmio(self, machine, address: int, size: int):
        v = self._mmio_bus().read(machine, address, size)
        if v is not None:
            return v
        return self._read_mmio_real(machine, address, size)

    def _read_mmio_real(self, machine, address: int, size: int):
        # 回退路径的 MMIO 追踪（总线设备由 MmioBus 自己统计）
        import os as _os_tr
        if _os_tr.environ.get("VENICE_MMIO_TRACE"):
            try:
                _pc = machine.mu.reg_read(UC_ARM_REG_PC)
                _hits = getattr(self, "_mmio_hits", None)
                if _hits is None:
                    _hits = {}
                    self._mmio_hits = _hits
                _k = (address, _pc)
                _hits[_k] = _hits.get(_k, 0) + 1
                if sum(_hits.values()) % 50000 == 0:
                    _top = sorted(_hits.items(), key=lambda kv: -kv[1])[:5]
                    print("[mmio] top: " + ", ".join(
                        "0x%X@0x%X x%d" % (a, p, c) for (a, p), c in _top), flush=True)
            except Exception:
                pass

        # ---- 回退路径：总线模型没接住的寄存器 ----
        #
        # `0x4023E000`（LPTIMER0：LOAD/VALUE/CONTROL）已经由 `CountdownTimer`
        # 在总线上建模，所以这里**不再**需要给 0x4023E004 做占位递增
        # （原来那段 `self._resp` 自增是死代码：总线先返回，永远走不到）。
        #
        # SEB 命令结果：0x5538 把命令写进 +0xAA4，再从 +0xAAC 读结果
        if address == 0xBDF0FAAC:
            return self.SEB_RESULTS.get(self._seb_cmd, 0)

        # 安全类型可切换：VENICE_TYPE=5 走真机（SECURE）；0/7 走免验分支
        if address == 0xBDF0FAD4:
            import os as _os_t
            return int(_os_t.environ.get("VENICE_TYPE", "0"), 0)

        # 0xBF10C40C：存储控制器的事件队列计数（0x2494 用它决定有没有完成事件）。
        # 真机由控制器 DMA 写入；仿真里注入一条"完成"事件（evt=1），看流程能走多远。
        import os as _os2
        if address == 0xBF10C40C and _os2.environ.get("VENICE_RESP"):
            # 模拟"命令完成、响应已就绪"：填 [ctx+0xe34]+4（0x2494 见此即返回 0）
            try:
                p = int.from_bytes(machine.mu.mem_read(0x20E34, 4), "little")
                if 0x10000 <= p < 0x80000:
                    # 0x4a8 要求返回 0x22000（它把返回值与自己的参数比较）
                    machine.mu.mem_write(p + 4, (0x22000).to_bytes(4, "little"))
                    # 把"flash 里读到的"合成镜像放进装载区
                    img = self._image()
                    if img:
                        machine.mu.mem_write(0x22000, img)
                    return 0
            except Exception:
                pass
        if address == 0xBF10C40C:
            # 注意：必须在 0x221c 的清零循环之后注入（它会把 0x20000-0x20E38 清掉）
            if self._evt_count < 8:
                try:
                    ctx = 0x20000
                    q = int.from_bytes(machine.mu.mem_read(ctx + 0xE30, 4), "little")
                    import os as _os
                    if _os.environ.get("VENICE_DEBUG"):
                        print("[venice] ctx+0xE30 -> q=0x%X" % q)
                    if 0x10000 <= q < 0x80000:
                        import os
                        words = [int(x, 0) for x in os.environ.get("VENICE_EVT", "0x40").split(",")]
                        for i, w in enumerate(words):
                            machine.mu.mem_write(q + 4 * i, w.to_bytes(4, "little"))
                        self._evt_count += 1
                        return len(words)
                except Exception:
                    pass
            return 0
        return None

    def write_mmio(self, machine, address: int, size: int, value: int) -> bool:
        if self._mmio_bus().write(machine, address, size, value):
            return True
        return self._write_mmio_real(machine, address, size, value)

    def drain_deferred(self, machine):
        """把 SEB 推迟的工作放到指令边界做（见 `base.ChipProfile.drain_deferred`）。"""
        seb = getattr(self, "_seb", None)
        if seb is not None:
            seb.drain(machine)

    def _write_mmio_real(self, machine, address: int, size: int, value: int) -> bool:
        # SEB 命令寄存器：记下命令号，供 +0xAAC 的结果查询用
        if address == 0xBDF0FAA4:
            # value = 0x10000/0x20000 | (cmd<<2)；>>2 后要剥掉 0x4000/0x8000 标志
            self._seb_cmd = (value >> 2) & 0x3FFF
            return True

        import os as _os
        if _os.environ.get("VENICE_DUMP") and address in (0xBF10C700, 0xBF10C704) and not self._dumped:
            self._dumped = True
            try:
                blk = machine.mu.mem_read(0x20000, 0x100)
                print("[venice] ctx@0x20000: " + blk.hex(" "))
                blk2 = machine.mu.mem_read(0x20100, 0x100)
                print("[venice] ctx@0x20100: " + blk2.hex(" "))
            except Exception as e:
                print("[venice] dump failed:", e)
        if address == 0x4023E000:
            self._trig = value
            return True
        if address == 0x4023E008:
            self._cmd = value
            return True
        return False

    #: Venice 的 BootROM 跑在 Cortex-M3（LPMCU）上，不是 AP 的 A53/A73。
    #: 实测 CPUID = 0x412FC231（真机）。必须用 M-profile 语义，否则
    #: "把偶数地址装进 PC"会被当成合法的"切 ARM 态"，重现历史上的 w88 假阳性。
    cpu_mode_mclass = True

    # ---------- 存储（UFS 读盘）----------
    # ROM 里只有一个读块原语：`0x1680` = read(dst, off, len)。
    # 路径是 `0x5AC`（按 0x4020A3A0.bit15 选 UFS/eMMC）→ `0x53C`（UFS）→ 两次 `0x1680`：
    #     ① dst=0x22000 off=0x00000 len=0x8000   （首块 32 KB）
    #     ② dst=0x2A000 off=0x08000 len=ceil((length*4-0x6001)/0x1000)*0x1000
    # `0x15F4` / `0x163C` 是"准备/就绪"：真机上它们轮询 UFS HCI 的完成位，
    # 而 `0xBF3C0000` 在仿真里只是裸 RAM（读回 0）⇒ 永久自旋。这里当成设备边界短路。
    #
    # 介质优先级：BROMEMU_STORAGE > VENICE_IMAGE > storage_image
    #   BROMEMU_STORAGE=/path/to/xloader.img python -m emu.run --chip venice
    storage_read_prims = (0x1680,)
    storage_prep_prims = (0x15F4, 0x163C)
    storage_image = "sources/{chip}/xloader_synth.bin"
    storage_image_env = "VENICE_IMAGE"
    storage_erase = 0xFF

    #: **必须**排除写钩子的区间：SEB 的 30 项地址表写窗口（`+0x00..+0x7C`）。
    #: 原因见 `emu/machine.py` 里那段注释 —— Unicorn 在装了 write hook 的地址上
    #: 会把 IT 块状态搞坏，而 ROM 的 `0x6120..0x6134` 正是"IT 块里写 SEB"的循环。
    #: 这段本来也不需要我们接管（写进去的值没人读）。
    mmio_write_hook_skip = (0xBDF0F000, 0xBDF0F080)

    regions = [
        MemRegion("rom", 0x00000000, 0x00010000, "rom"),
        # 0x10000 起是 SRAM：栈顶 0x4DBFC、镜像区 0x22000、全局 0x21eXX
        MemRegion("sram", 0x00010000, 0x001F0000, "ram"),
        MemRegion("mmio", 0x40000000, 0x90000000, "mmio"),
    ]

    # ---------- 已确认"不存在"的外设 ----------
    # UART：BootROM **完全没有 UART**。把 ROM 里所有 movw/movt 配出的 32 位常量
    #       全量扫一遍，落在 0x4020xxxx / 0xFFF3xxxx / 0xFDF0xxxx / 0xFFD7xxxx
    #       的地址只有 SCTRL / GPIO176 / IOC / PMCTRL / PERI_CRG / LPTIMER0 六页，
    #       **没有任何 UART 基址** ⇒ 这台机器的 BootROM 既不打印也不走串口。
    uart_base = 0x00000000           # 不存在（见上）
    uart_status_off = 0x14
    uart_status_value = 0x21

    # 自由运行计数器 = LPTIMER0（0x4023E000 块）
    #   +0x00 LOAD / +0x04 VALUE / +0x08 CONTROL
    #   CONTROL = 0xC2：使能 | 周期模式 | 32 位 | 预分频 0
    #   输入 32.768 kHz，**递减**计数（真机实测 32787 Hz）
    timer_reg = 0x4023E004

    # USB 控制器：基址 **0xBF10C000**（+0x100 PHY / +0x700 设备控制器 / +0x800 / +0x810）
    # ⚠️ 以前这里写的是 0xBC182000 —— 那是 **eMMC（DW MSHC）的 pinmux IOC**，不是 USB。
    usb_base = 0xBF10C000
    usb_ep_fifo_off = 0x300          # UNKNOWN，照 MTK 惯例先占位
    usb_max_packet = 512

    # eFuse：BootROM **没有 eFuse/OTP 的 CPU 直接窗口**（同上全量扫描）。
    # 熔丝内容只能通过 SEB 命令 `cmd 0x10..0x17` 读出 8 个字（256 位），
    # 用途是 popcount 完整性自检，不是选公钥。
    efuse_base = 0x00000000          # 不存在（见上）

    # ---------- BROM 内部 SRAM 变量 ----------
    bootmode_addr = 0x00021E04       # 状态字（INQUIRE 返回它的 4 字节）
    rx_len_addr = 0x00000020         # ctx 内 RX 长度字段的偏移（由 0x3FB0 一带设置）
    rx_buf_addr = 0x00000000         # UNKNOWN
    rx_idx_addr = 0x00000000         # UNKNOWN
    tx_done_addr = 0x00000000        # UNKNOWN
    usb_cb_ep0_addr = 0x00000000     # UNKNOWN

    # ---------- 启动源选择器 ----------
    # ⚠️ 这个"选择器"字段**不是** BootROM 的启动源判据，实际判据是
    #    `0x40235114 & 3`（ROM 在 0x670 读）。这里保留字段只为接口兼容。
    #    顺带：`0x4020A3A0` 的 bit15 = 存储类型（1=UFS / 0=eMMC），
    #    也**不是** flash/USB 的开关。
    boot_selector_addr = 0x4020A3A0
    boot_selector_value = 0

    # ---------- 需要给值的 MMIO（回退路径） ----------
    # 注意：真正生效的是 `_mmio_bus()` 里那些 RegFileDevice/ChipProfile 模型；
    # 这份字典是旧路径，只补它独有的几项，避免和总线模型互相打架。
    device_regs = {
        # 0x3C60 的延时循环：r1 = [0x4020A000] & 0x78；==0x10 走 0x1900 次，否则 0x13880 次
        # 0x3952 的轮询要 (reg & 0x78) == 0x20；0x3C60 的延时循环要 0x10（取 0x20 优先满足轮询）
        0x4020A000: 0x00000020,
        # 0x388C 的轮询要 bit0 == 1（真机实测 0x4020A10C = 0x00000007）
        0x4020A10C: 0x00000007,
        # SEB（0x4F58 的就绪/身份检查）
        0xBDF0FABC: 0x00000001,   # bit0 = 就绪
        0xBDF0FAB4: 0x00000001,   # bit0 = 命令完成（0x554C 的轮询）
        0xBDF0FAAC: 0x00000000,   # 命令结果（0 = 成功）
        0xBDF0FAD4: 0x00000000,   # 安全类型（VENICE_TYPE 可覆盖；真机实测 SECURE = 5）
        0xBDF0FE9C: 0x00000008,
        0xBDF0FA00: 0x00000004,   # 0x6C2E 轮询：非 0 且 bit2=1（哈希/签名完成）
        0xBDF0FBA0: 0x00000001,   # 结果码 1 = 成功（0x6C38 轮询）
        0xBDF0F928: 0xBF000000,   # 高字节须为 0xBF（0x4F58 的握手检查）
        0xBDF0FA24: 0xD5C63000,   # 外设 ID 魔数（0x4F58 的握手检查）
        # 0x4020A3A0：bit15 = 存储类型。1 = UFS（本机），0 = eMMC
        0x4020A3A0: 0x0880C000,
        0x4020A008: 0x07000000,   # 启动状态字（实测；ROM 测 bit15/20/21/23）
    }
