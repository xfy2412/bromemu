"""storage.py —— 通用存储模型（把 ROM 的"读块原语"接到一块虚拟介质上）

为什么是这个粒度
----------------
BootROM 的读盘一般长这样：

    rc = read(dst, offset, length)          ; 唯一的"设备事务"
    ... 上层自己做：分几段读、长度字怎么解析、越界怎么判、失败怎么重试 ...

**上层那套策略正是我们要观察的对象**（`0x53C` 会先读 0x8000、解析
`[base+0xFFC]` 的长度字、做范围检查、再读余下部分）。所以本模块只替换
最底下那一次事务：

    · 分几次读 / 每次多大      → ROM 自己决定，完整保留
    · 长度字 / 越界 / 重试     → ROM 自己决定，完整保留
    · "设备到底给了什么字节"    → 本模块决定

接线方式：由 chip profile 声明原语地址，引擎自动装钩子

    storage_read_prims = (0x1680,)           # read(dst, off, len) → 返回 0
    storage_prep_prims = (0x15F4, 0x163C)    # 准备/就绪 → 直接返回 0
    storage_image      = "sources/{chip}/x.bin"

这样换一块介质 = 换一个 `StorageImage`，不用碰 ROM 模型，也与厂商/架构无关。

⚠️ 注意：这些钩子把"命令与 DONE 位之间的硬件时序"整个短路了。
   所以它适合回答"ROM 会读什么、读多少、怎么判断"，**不适合**回答
   "HCI 的某个位什么时候置起"。要后者请单独建模 `mmio` 设备。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

from unicorn import UC_HOOK_CODE
from unicorn.arm_const import (UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0,
                               UC_ARM_REG_R1, UC_ARM_REG_R2)


class StorageReadError(Exception):
    """读请求超出本模块愿意承担的范围（多半是 ROM 解析出了错误的长度）。"""


class StorageImage:
    """一块只读介质：字节 + 越界填充。

    参数
    ----
    data   镜像字节
    erase  越界读的填充字节（擦除态；NAND/NOR 一般是 0xFF）
    name   显示名（日志用）
    max_read 单次读上限，超过抛 `StorageReadError`（防止 ROM 算出天文数字时吃爆内存）
    """

    __slots__ = ("data", "erase", "name", "max_read",
                 "reads", "bytes_read", "overruns")

    def __init__(self, data: bytes, erase: int = 0xFF, name: str = "",
                 max_read: int = 0x01000000):
        self.data = bytes(data)
        self.erase = erase & 0xFF
        self.name = name
        self.max_read = max_read
        self.reads: List[Dict] = []
        self.bytes_read = 0
        self.overruns = 0

    # ---------- 构造 ----------
    @classmethod
    def from_file(cls, path, erase: int = 0xFF, max_read: int = 0x01000000):
        p = Path(path)
        return cls(p.read_bytes(), erase=erase, name=p.name, max_read=max_read)

    # ---------- 查询 ----------
    def __len__(self) -> int:
        return len(self.data)

    # ---------- 读 ----------
    def read(self, offset: int, length: int) -> bytes:
        offset &= 0xFFFFFFFF
        length &= 0xFFFFFFFF
        if length == 0:
            return b""
        if length > self.max_read:
            raise StorageReadError(
                "读长度 0x%X 超过上限 0x%X（offset=0x%X）"
                % (length, self.max_read, offset))
        chunk = self.data[offset:offset + length]
        if len(chunk) < length:
            self.overruns += 1
            chunk = chunk + bytes([self.erase]) * (length - len(chunk))
        self.bytes_read += length
        return chunk

    # ---------- 统计 ----------
    def reset_stats(self) -> None:
        self.reads.clear()
        self.bytes_read = 0
        self.overruns = 0

    def summary(self) -> str:
        return ("StorageImage(%s: %d B, 读 %d 次 / %d B, 越界 %d 次)"
                % (self.name or "?", len(self.data), len(self.reads),
                   self.bytes_read, self.overruns))


class StorageHooks:
    """把 `StorageImage` 接到 chip profile 声明的原语上。

    两种原语
    --------
    read_prim  地址 → 视为 `read(dst, off, len)`：搬数据、`r0 = 0`、返回
    prep_prim  地址 → 视为"准备/就绪"：不搬数据、`r0 = 0`、返回

    返回约定都是 `bl` 调用（用 LR 回跳），所以钩子里把 PC 写成 `LR | 1`。
    """

    def __init__(self, image: StorageImage,
                 read_prims: Sequence[int] = (),
                 prep_prims: Sequence[int] = (),
                 log: bool = True,
                 on_read: Optional[Callable] = None):
        self.image = image
        self.read_prims = tuple(read_prims)
        self.prep_prims = tuple(prep_prims)
        self.log = log
        self.on_read = on_read
        self._handles: List[int] = []

    # ---------- 安装 / 卸载 ----------
    def install(self, mu) -> "StorageHooks":
        for a in self.read_prims:
            self._handles.append(
                mu.hook_add(UC_HOOK_CODE, self._on_read_prim, begin=a, end=a + 2))
        for a in self.prep_prims:
            self._handles.append(
                mu.hook_add(UC_HOOK_CODE, self._on_prep, begin=a, end=a + 2))
        if self.log:
            print("[storage] 已接上：读原语 %s，就绪原语 %s，介质 %s"
                  % (", ".join("0x%X" % a for a in self.read_prims) or "无",
                     ", ".join("0x%X" % a for a in self.prep_prims) or "无",
                     self.image.summary()), flush=True)
        return self

    def uninstall(self, mu) -> None:
        for h in self._handles:
            try:
                mu.hook_del(h)
            except Exception:
                pass
        self._handles.clear()

    # ---------- 钩子 ----------
    def _ret(self, uc, rc: int) -> None:
        uc.reg_write(UC_ARM_REG_R0, rc & 0xFFFFFFFF)
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR) | 1)

    def _on_prep(self, uc, address, size, ud):
        if self.log:
            print("[storage] prep 0x%05X → r0=0" % address, flush=True)
        self._ret(uc, 0)

    def _on_read_prim(self, uc, address, size, ud):
        dst = uc.reg_read(UC_ARM_REG_R0) & 0xFFFFFFFF
        off = uc.reg_read(UC_ARM_REG_R1) & 0xFFFFFFFF
        ln = uc.reg_read(UC_ARM_REG_R2) & 0xFFFFFFFF
        rec = {"prim": address, "dst": dst, "off": off, "len": ln, "rc": 0}
        try:
            data = self.image.read(off, ln)
            uc.mem_write(dst, data)
        except Exception as exc:
            rec["rc"] = 1
            rec["err"] = str(exc)
            if self.log:
                print("[storage] 读失败 dst=0x%05X off=0x%05X len=0x%05X: %s"
                      % (dst, off, ln, exc), flush=True)
        self.image.reads.append(rec)
        if self.on_read is not None:
            try:
                self.on_read(rec)
            except Exception:
                pass
        if self.log:
            print("[storage] read(dst=0x%05X off=0x%06X len=0x%06X) rc=%d"
                  % (dst, off, ln, rec["rc"]), flush=True)
        self._ret(uc, rec["rc"])


# ---------------------------------------------------------------------------
# 辅助：从 chip profile / 环境变量解析出介质路径
# ---------------------------------------------------------------------------
def resolve_image_path(chip) -> Optional[str]:
    """优先级：BROMEMU_STORAGE → chip.storage_image_env → chip.storage_image。

    `chip.storage_image` 支持 `{chip}` 占位，按仓库根解析。
    """
    for env in ("BROMEMU_STORAGE", getattr(chip, "storage_image_env", "") or ""):
        if env:
            v = os.environ.get(env)
            if v:
                p = Path(v)
                return str(p) if p.exists() else None
    rel = getattr(chip, "storage_image", "") or ""
    if rel:
        p = Path(__file__).resolve().parents[1] / rel.format(chip=chip.name)
        if p.exists():
            return str(p)
    return None


__all__ = ["StorageImage", "StorageHooks", "StorageReadError", "resolve_image_path"]
