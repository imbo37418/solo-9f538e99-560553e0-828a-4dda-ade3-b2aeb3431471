"""
NFSv3 READDIRPLUS 本地演练核心引擎（仅使用 Python 标准库）。

本模块不是真正的 NFS 线协议服务（不监听 2049 端口、不实现 RPC/XDR），
而是把 RFC 1813 中 READDIRPLUS / LOOKUP / READ 的关键语义做成可通过
Flask HTTP API 驱动的本地演练模型，便于备份程序分批扫描共享目录的场景复现。

语义映射
--------
1. 导出目录 export_dir 是磁盘上的真实目录；a/b/c/d 是其中的真实文件。
   - NFS fileid  -> os.stat().st_ino（inode 号）
   - NFS file handle nfs_fh3 -> 不透明字节串 ``NFS3SIM1`` + dev(8B) + ino(8B)，
     以十六进制经 JSON 传输；句柄解析时按 (st_dev, st_ino) 在目录中找回当前路径，
     因此 rename 不改 inode、旧句柄始终读到原文件；名字被新文件复用则指向新 inode。
2. READDIRPLUS 的 cookie 按“文件名字典序的 1-based 位置”分配：
   排序后第 i 个条目（i 从 0 起）的 cookie = i + 1；首页请求 cookie=0，
   每页 P 条；上一页返回的 next_cookie 即最后一条条目的 cookie（等于已消费条数），
   下一页用 ``entries[cookie:]`` 续读。
3. cookieverf 是 8 字节不透明校验值（十六进制 16 字符），用最高 2 位打标签：
   - tag=00：严格代际令牌，载荷是目录代际号 dir_version。目录项发生
     rename/create/delete/reset 时代际号 +1；续读时与当前代际不符即返回
     NFS3ERR_BAD_COOKIE(10003)，客户端必须 cookie=0 重扫。
   - tag=10：快照令牌，载荷是快照序号。首次 cookie=0 且 policy=snapshot 时
     把整版排序目录（名字/cookie/句柄/属性）冻结进快照；同一扫描的所有分页
     都取自这一版目录，目录后续变化不影响旧游标，保证“一次成功的扫描只取自
     同一版目录”。快照仅保存在进程内存（单 worker 部署），重启即失效 -> BAD_COOKIE。
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import stat
import struct
import tempfile
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# NFSv3 状态码（RFC 1813 / RFC 3010）
# ---------------------------------------------------------------------------
NFS3_OK = 0
NFS3ERR_PERM = 1
NFS3ERR_NOENT = 2
NFS3ERR_IO = 5
NFS3ERR_ACCES = 13
NFS3ERR_EXIST = 17
NFS3ERR_NOTDIR = 20
NFS3ERR_ISDIR = 21
NFS3ERR_INVAL = 22
NFS3ERR_FBIG = 27
NFS3ERR_NOSPC = 28
NFS3ERR_ROFS = 30
NFS3ERR_NAMETOOLONG = 63
NFS3ERR_NOTEMPTY = 66
NFS3ERR_DQUOT = 69
NFS3ERR_STALE = 70
NFS3ERR_BADHANDLE = 10001
# RFC 1813：SETATTR 的 sattrguard3.ctime 守卫与当前 ctime 不一致时返回 10002。
# 备份恢复场景里“LOOKUP 所见 ctime”就是这个守卫；查询后文件被任何改动
# （含等长覆盖写）更新过 ctime，旧条件必须收到 NOT_SYNC 且文件保持现状。
NFS3ERR_NOT_SYNC = 10002
NFS3ERR_BAD_COOKIE = 10003
NFS3ERR_NOTSUPP = 10004
NFS3ERR_TOOMANYARGS = 10005
NFS3ERR_SERVERFAULT = 10006
NFS3ERR_BADTYPE = 10007
NFS3ERR_JUKEBOX = 10008

NFS_STATUS_NAME: dict[int, str] = {
    NFS3_OK: "NFS3_OK",
    NFS3ERR_PERM: "NFS3ERR_PERM",
    NFS3ERR_NOENT: "NFS3ERR_NOENT",
    NFS3ERR_IO: "NFS3ERR_IO",
    NFS3ERR_ACCES: "NFS3ERR_ACCES",
    NFS3ERR_EXIST: "NFS3ERR_EXIST",
    NFS3ERR_NOTDIR: "NFS3ERR_NOTDIR",
    NFS3ERR_ISDIR: "NFS3ERR_ISDIR",
    NFS3ERR_INVAL: "NFS3ERR_INVAL",
    NFS3ERR_FBIG: "NFS3ERR_FBIG",
    NFS3ERR_NOSPC: "NFS3ERR_NOSPC",
    NFS3ERR_ROFS: "NFS3ERR_ROFS",
    NFS3ERR_NAMETOOLONG: "NFS3ERR_NAMETOOLONG",
    NFS3ERR_NOTEMPTY: "NFS3ERR_NOTEMPTY",
    NFS3ERR_DQUOT: "NFS3ERR_DQUOT",
    NFS3ERR_STALE: "NFS3ERR_STALE",
    NFS3ERR_BADHANDLE: "NFS3ERR_BADHANDLE",
    NFS3ERR_NOT_SYNC: "NFS3ERR_NOT_SYNC",
    NFS3ERR_BAD_COOKIE: "NFS3ERR_BAD_COOKIE",
    NFS3ERR_NOTSUPP: "NFS3ERR_NOTSUPP",
    NFS3ERR_TOOMANYARGS: "NFS3ERR_TOOMANYARGS",
    NFS3ERR_SERVERFAULT: "NFS3ERR_SERVERFAULT",
    NFS3ERR_BADTYPE: "NFS3ERR_BADTYPE",
    NFS3ERR_JUKEBOX: "NFS3ERR_JUKEBOX",
}

# ---------------------------------------------------------------------------
# 演练场景的标准参数（网页预填与 scripts/run_scenario.py 共用同一事实来源）
# ---------------------------------------------------------------------------
SCENARIO: dict[str, Any] = {
    "files": ["a", "b", "c", "d"],
    "page_size": 2,
    "rename_src": "b",
    "rename_dst": "0-b",
    "recreate_name": "b",
    "new_b_content": (
        "B-NEW-MARKER-新名复用-2c8e1d\n"
        "这是 b 被改名为 0-b 之后，在旧名字 b 上“新建”的文件正文。\n"
        "它是全新 inode、全新句柄，与首页捕获的 b 旧句柄没有关系；\n"
        "旧句柄 READ 到的仍是改名前的 B-ORIGINAL-MARKER 正文。\n"
    ),
    "old_b_marker": "B-ORIGINAL-MARKER-旧句柄-7f3a9c",
    "new_b_marker": "B-NEW-MARKER-新名复用-2c8e1d",
}

FH_MAGIC = b"NFS3SIM1"  # 8 bytes
FH_STRUCT = struct.Struct(">8sQQ")  # magic + dev + ino = 24 bytes
UINT64_MASK = (1 << 64) - 1
VERIFIER_BITS = 62
VERIFIER_PAYLOAD_MASK = (1 << VERIFIER_BITS) - 1
TAG_GENERATION = 0b00 << VERIFIER_BITS
TAG_SNAPSHOT = 0b10 << VERIFIER_BITS

POLICY_STRICT = "strict"
POLICY_SNAPSHOT = "snapshot"
VALID_POLICIES = (POLICY_STRICT, POLICY_SNAPSHOT)

DEFAULT_PAGE_SIZE = 2
MAX_PAGE_SIZE = 8
MAX_READ_BYTES = 4 * 1024 * 1024

# ---------------------------------------------------------------------------
# SETATTR 暂存区（备份恢复的整文安全备份，内存 + 磁盘合计额度）
# ---------------------------------------------------------------------------
# 网页表单默认额度：1 MiB（演练样例文件都很小，自测时可手动调小到 1 KiB
# 以观察“额度不足提前拒绝”）。
DEFAULT_STAGING_QUOTA = 1024 * 1024
# 单个暂存块不超过 64 KiB 时留在内存（计入 memory_bytes）；
# 超过则写到 state_dir/staging 下的临时文件（计入 disk_bytes）。
DEFAULT_STAGING_SPILL_BYTES = 64 * 1024
# 表单允许填写的额度上限，避免误填天文数字（64 MiB 对演练足够）。
MAX_STAGING_QUOTA = 64 * 1024 * 1024
# SETATTR 新长度的演练保护上限（扩长靠 truncate 零洞，本身不占数据块）。
MAX_SETATTR_SIZE_BYTES = 64 * 1024 * 1024
STAGING_DIRNAME = "staging"

# SETATTR 时间字段（RFC 1813 nfstime3：seconds + nseconds，均为 uint32 语义）
NSEC_PER_SECOND = 1_000_000_000
UINT32_MASK = (1 << 32) - 1


class NfsError(Exception):
    """NFS 过程级错误：RPC 本身成功，NFS 回复携带非 0 status（如 BAD_COOKIE）。"""

    def __init__(
        self,
        nfs_status: int,
        message: str,
        details: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.nfs_status = nfs_status
        self.status_name = NFS_STATUS_NAME.get(nfs_status, f"NFS3ERR_{nfs_status}")
        # 结构化附随信息（如 NOT_SYNC 时的当前属性、SETATTR 回滚后的属性与暂存峰值），
        # 由 HTTP 路由原样放进 JSON 回复。
        self.details = details or {}


class SimHttpError(Exception):
    """Web/操作级错误：映射为合适的 HTTP 状态码，同时携带 NFS 状态码。"""

    def __init__(self, http_status: int, message: str, nfs_status: int = NFS3ERR_INVAL):
        super().__init__(message)
        self.http_status = http_status
        self.nfs_status = nfs_status


class _InjectedSetattrFault(Exception):
    """SETATTR 故障注入钩子：模拟“长度已改、设置 mtime 失败”。仅由 fail_mtime 触发。"""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def encode_fh(dev: int, ino: int) -> str:
    """把 (dev, ino) 编码为不透明 NFS 句柄的十六进制表示。"""
    return FH_STRUCT.pack(FH_MAGIC, dev & UINT64_MASK, ino & UINT64_MASK).hex()


def decode_fh(fh_hex: str) -> tuple[int, int]:
    """解码句柄；非法时抛 NFS3ERR_BADHANDLE。"""
    if not isinstance(fh_hex, str) or not fh_hex:
        raise NfsError(NFS3ERR_BADHANDLE, "缺少文件句柄 fh")
    try:
        raw = bytes.fromhex(fh_hex.strip())
    except ValueError as exc:
        raise NfsError(NFS3ERR_BADHANDLE, f"句柄不是合法十六进制: {exc}") from exc
    if len(raw) != FH_STRUCT.size:
        raise NfsError(NFS3ERR_BADHANDLE, f"句柄长度应为 {FH_STRUCT.size} 字节，实际 {len(raw)}")
    magic, dev, ino = FH_STRUCT.unpack(raw)
    if magic != FH_MAGIC:
        raise NfsError(NFS3ERR_BADHANDLE, "句柄魔数不匹配，不是本演练导出的句柄")
    return dev, ino


def generation_verifier(version: int) -> str:
    return f"{TAG_GENERATION | (version & VERIFIER_PAYLOAD_MASK):016x}"


def snapshot_verifier(seq: int) -> str:
    return f"{TAG_SNAPSHOT | (seq & VERIFIER_PAYLOAD_MASK):016x}"


def parse_verifier(cookieverf: str | None) -> tuple[str, int]:
    """返回 ('zero', 0) / ('gen', version) / ('snap', seq)。"""
    if cookieverf is None:
        return "zero", 0
    s = str(cookieverf).strip().lower()
    if s in ("", "0", "0x0", "0000000000000000"):
        return "zero", 0
    if s.startswith("0x"):
        s = s[2:]
    if len(s) != 16:
        raise NfsError(NFS3ERR_BAD_COOKIE, "cookieverf 必须是 8 字节（16 位十六进制）")
    try:
        value = int(s, 16)
    except ValueError as exc:
        raise NfsError(NFS3ERR_BAD_COOKIE, "cookieverf 不是合法十六进制") from exc
    tag = value >> VERIFIER_BITS
    payload = value & VERIFIER_PAYLOAD_MASK
    if tag == 0b00:
        return "gen", payload
    if tag == 0b10:
        return "snap", payload
    raise NfsError(NFS3ERR_BAD_COOKIE, f"无法识别的 cookieverf 标签 tag={tag:02b}")


def _nfs_time(st: os.stat_result) -> dict[str, int]:
    return {
        "seconds": int(st.st_mtime),
        "nanoseconds": st.st_mtime_ns % 1_000_000_000,
    }


def _ctime_tuple(st: os.stat_result) -> tuple[int, int]:
    """ctime 的 (seconds, nanoseconds)，直接取 st_ctime_ns 以保留纳秒精度。"""
    ns = int(st.st_ctime_ns)
    return ns // NSEC_PER_SECOND, ns % NSEC_PER_SECOND


def _mtime_tuple(st: os.stat_result) -> tuple[int, int]:
    ns = int(st.st_mtime_ns)
    return ns // NSEC_PER_SECOND, ns % NSEC_PER_SECOND


def parse_nfs_time3(value: Any, field: str) -> tuple[int, int] | None:
    """把网页/脚本传入的时间解析为 NFSv3 nfstime3 的 (seconds, nanoseconds)。

    接受：
      - {"seconds": 1700000000, "nanoseconds": 123456789}（主格式，秒+纳秒）
      - [seconds, nanoseconds] / (seconds, nanoseconds)
      - 纯整数秒（纳秒记 0）
    非法值抛 NFS3ERR_INVAL（HTTP 信封里体现为 NFS 状态码 22）。
    """
    if value is None:
        return None
    if isinstance(value, bool):  # bool 是 int 子类，显式拒绝
        raise NfsError(NFS3ERR_INVAL, f"{field} 时间格式非法: {value!r}")
    if isinstance(value, int):
        sec, nsec = value, 0
    elif isinstance(value, dict):
        if "seconds" not in value:
            raise NfsError(NFS3ERR_INVAL, f"{field} 缺少 seconds 字段")
        sec = value.get("seconds")
        nsec = value.get("nanoseconds", value.get("nseconds", 0))
    elif isinstance(value, (list, tuple)) and len(value) == 2:
        sec, nsec = value[0], value[1]
    else:
        raise NfsError(
            NFS3ERR_INVAL,
            f"{field} 时间必须是 {{'seconds': int, 'nanoseconds': int}} 或 [秒, 纳秒]，实际 {value!r}",
        )
    try:
        sec_i = int(sec)
        nsec_i = int(nsec)
    except (TypeError, ValueError) as exc:
        raise NfsError(NFS3ERR_INVAL, f"{field} 的秒/纳秒必须是整数: {exc}") from exc
    if sec_i < 0 or sec_i > UINT32_MASK:
        raise NfsError(NFS3ERR_INVAL, f"{field}.seconds={sec_i} 超出 uint32 范围 [0, 4294967295]")
    if nsec_i < 0 or nsec_i >= NSEC_PER_SECOND:
        raise NfsError(
            NFS3ERR_INVAL,
            f"{field}.nanoseconds={nsec_i} 必须在 [0, 999999999]（纳秒部分不允许进位到秒）",
        )
    return sec_i, nsec_i


def parse_guard_ctime(payload: dict[str, Any]) -> tuple[int, int] | None:
    """从 SETATTR 请求里取 ctime 守卫：优先嵌套 guard_ctime/ctime，其次扁平字段。"""
    for key in ("guard_ctime", "ctime_guard", "ctime"):
        if key in payload and payload[key] is not None:
            return parse_nfs_time3(payload[key], f"sattrguard3.{key}")
    flat = {}
    if payload.get("ctime_seconds") is not None:
        flat["seconds"] = payload.get("ctime_seconds")
        flat["nanoseconds"] = payload.get("ctime_nanoseconds", 0)
    if payload.get("guard_seconds") is not None:
        flat["seconds"] = payload.get("guard_seconds")
        flat["nanoseconds"] = payload.get("guard_nanoseconds", 0)
    return parse_nfs_time3(flat if flat else None, "sattrguard3.ctime")


def _attr_dict(st: os.stat_result) -> dict[str, Any]:
    import stat as stat_mod

    if stat_mod.S_ISDIR(st.st_mode):
        ftype = "NF3DIR"
        type_code = 2
    elif stat_mod.S_ISLNK(st.st_mode):
        ftype = "NF3LNK"
        type_code = 5
    else:
        ftype = "NF3REG"
        type_code = 1
    return {
        "type": ftype,
        "type_code": type_code,
        "mode": st.st_mode & 0o7777,
        "mode_octal": f"{st.st_mode & 0o7777:04o}",
        "nlink": st.st_nlink,
        "uid": st.st_uid,
        "gid": st.st_gid,
        "size": st.st_size,
        "fileid": st.st_ino,
        "atime": _nfs_time(st),
        "mtime": _nfs_time(st),
        "ctime": {
            "seconds": int(st.st_ctime),
            "nanoseconds": st.st_ctime_ns % 1_000_000_000,
        },
    }


@dataclass
class Snapshot:
    seq: int
    verifier: str
    created_at: str
    dir_version_at_create: int
    entries: list[dict[str, Any]] = field(default_factory=list)
    scan_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])


class StagingQuotaError(Exception):
    """暂存额度不足：在任何文件改动之前抛出，调用方映射为 HTTP 413 + NFS3ERR_NOSPC。"""

    def __init__(self, required: int, quota: int, used: int = 0):
        self.required = required
        self.quota = quota
        self.used = used
        super().__init__(
            f"额外暂存正文额度不足：本次需要 {required} 字节，额度上限 {quota} 字节"
            f"（当前已占用 {used} 字节，内存与磁盘合计）；操作在修改文件前已拒绝"
        )


class StagedBlob:
    """一块暂存正文：小数据驻留内存，大数据落盘为 state/staging 下的临时文件。"""

    def __init__(
        self,
        data: bytes | None,
        tmp_path: Path | None,
        size: int,
        memory_bytes: int,
        disk_bytes: int,
    ) -> None:
        self._data = data
        self.tmp_path = tmp_path
        self.size = size
        self.memory_bytes = memory_bytes
        self.disk_bytes = disk_bytes
        self.released = False

    def read(self) -> bytes:
        if self._data is not None:
            return self._data
        assert self.tmp_path is not None
        return self.tmp_path.read_bytes()

    def release(self) -> None:
        if self.released:
            return
        self.released = True
        self._data = None
        if self.tmp_path is not None:
            try:
                self.tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            self.tmp_path = None


class StagingSession:
    """一次 SETATTR 操作的暂存会话：记账内存+磁盘合计用量与峰值，结束即释放。"""

    def __init__(self, staging_dir: Path, quota_bytes: int, spill_bytes: int) -> None:
        self.staging_dir = staging_dir
        self.quota_bytes = int(quota_bytes)
        self.spill_bytes = int(spill_bytes)
        self.memory_bytes = 0
        self.disk_bytes = 0
        self.peak_total = 0
        self.peak_memory = 0
        self.peak_disk = 0
        self.spilled_to_disk = False
        self.blobs: list[StagedBlob] = []
        self.released = False

    @property
    def used_bytes(self) -> int:
        return self.memory_bytes + self.disk_bytes

    def _observe(self) -> None:
        self.peak_total = max(self.peak_total, self.used_bytes)
        self.peak_memory = max(self.peak_memory, self.memory_bytes)
        self.peak_disk = max(self.peak_disk, self.disk_bytes)

    def reserve(self, nbytes: int) -> None:
        """改动前的额度预检：累计（内存+磁盘）不得超过本次填写的上限。"""
        if nbytes < 0:
            raise StagingQuotaError(nbytes, self.quota_bytes, self.used_bytes)
        if self.used_bytes + nbytes > self.quota_bytes:
            raise StagingQuotaError(nbytes, self.quota_bytes, self.used_bytes)

    def stage(self, data: bytes) -> StagedBlob:
        """把一段正文放入暂存区并记账；超阈值的块落盘。"""
        self.reserve(len(data))
        if len(data) <= self.spill_bytes:
            blob = StagedBlob(data=data, tmp_path=None, size=len(data),
                              memory_bytes=len(data), disk_bytes=0)
            self.memory_bytes += len(data)
        else:
            self.staging_dir.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(prefix="setattr-backup-", suffix=".bin", dir=str(self.staging_dir))
            tmp_path = Path(name)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise
            blob = StagedBlob(data=None, tmp_path=tmp_path, size=len(data),
                              memory_bytes=0, disk_bytes=len(data))
            self.disk_bytes += len(data)
            self.spilled_to_disk = True
        self.blobs.append(blob)
        self._observe()
        return blob

    def stats(self) -> dict[str, Any]:
        return {
            "quota_bytes": self.quota_bytes,
            "used_bytes_now": self.used_bytes,
            "peak_bytes": self.peak_total,
            "peak_memory_bytes": self.peak_memory,
            "peak_disk_bytes": self.peak_disk,
            "memory_bytes_now": self.memory_bytes,
            "disk_bytes_now": self.disk_bytes,
            "spilled_to_disk": self.spilled_to_disk,
            "blobs": len(self.blobs),
            "released": self.released,
            "accounting": "内存缓冲 + 磁盘临时文件字节数合计；peak_* 为操作期间高水位",
        }

    def release(self) -> dict[str, Any]:
        """操作结束（成功/失败/回滚后）释放全部暂存并返回最终峰值统计。"""
        stats = self.stats()
        for blob in self.blobs:
            blob.release()
        self.blobs.clear()
        self.memory_bytes = 0
        self.disk_bytes = 0
        self.released = True
        stats["used_bytes_now"] = 0
        stats["memory_bytes_now"] = 0
        stats["disk_bytes_now"] = 0
        stats["released"] = True
        return stats


class StagingLedger:
    """引擎级暂存目录管理：启动时清理上次进程残留的临时备份。"""

    def __init__(self, state_dir: str | Path, quota_default: int, spill_bytes: int) -> None:
        self.staging_dir = Path(state_dir) / STAGING_DIRNAME
        self.quota_default = quota_default
        self.spill_bytes = spill_bytes
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        # 单 worker 部署：启动时没有进行中的 SETATTR，残留临时文件可安全清理。
        for child in self.staging_dir.iterdir():
            if child.is_file() and child.name.startswith("setattr-backup-"):
                try:
                    child.unlink()
                except OSError:
                    pass
        self.last_peak_bytes = 0
        self.last_quota_bytes = quota_default
        self.last_spilled = False

    def new_session(self, quota_bytes: int | None) -> StagingSession:
        if quota_bytes is None:
            quota = self.quota_default
        else:
            try:
                quota = int(quota_bytes)
            except (TypeError, ValueError) as exc:
                raise SimHttpError(400, f"暂存额度必须是整数字节: {quota_bytes!r}", NFS3ERR_INVAL) from exc
        if quota < 0:
            raise SimHttpError(400, "暂存额度不能为负数", NFS3ERR_INVAL)
        if quota > MAX_STAGING_QUOTA:
            raise SimHttpError(
                400,
                f"暂存额度上限为 {MAX_STAGING_QUOTA} 字节（64 MiB），收到 {quota}",
                NFS3ERR_INVAL,
            )
        self.last_quota_bytes = quota
        return StagingSession(self.staging_dir, quota, self.spill_bytes)

    def remember_peak(self, stats: dict[str, Any]) -> None:
        self.last_peak_bytes = max(self.last_peak_bytes, int(stats.get("peak_bytes", 0)))
        self.last_spilled = bool(stats.get("spilled_to_disk"))

    def status(self) -> dict[str, Any]:
        try:
            disk_files = [p for p in self.staging_dir.iterdir() if p.is_file()]
            disk_now = sum(p.stat().st_size for p in disk_files)
        except OSError:
            disk_files, disk_now = [], 0
        return {
            "staging_dir": str(self.staging_dir),
            "quota_default_bytes": self.quota_default,
            "spill_threshold_bytes": self.spill_bytes,
            "disk_temp_files": len(disk_files),
            "disk_bytes_now": disk_now,
            "last_quota_bytes": self.last_quota_bytes,
            "last_peak_bytes": self.last_peak_bytes,
            "last_spilled_to_disk": self.last_spilled,
        }


class NfsSim:
    """演练引擎：持有真实导出目录、目录代际、游标快照与事件日志。"""

    def __init__(
        self,
        export_dir: str | Path,
        state_dir: str | Path,
        seed_dir: str | Path,
        default_policy: str = POLICY_STRICT,
        page_size: int = DEFAULT_PAGE_SIZE,
        staging_quota: int = DEFAULT_STAGING_QUOTA,
        staging_spill: int = DEFAULT_STAGING_SPILL_BYTES,
    ) -> None:
        self.export_dir = Path(export_dir)
        self.state_dir = Path(state_dir)
        self.seed_dir = Path(seed_dir)
        self.default_policy = default_policy if default_policy in VALID_POLICIES else POLICY_STRICT
        self.page_size = int(page_size)
        self.lock = threading.RLock()

        self.meta_path = self.state_dir / "meta.json"
        self.events_path = self.state_dir / "events.jsonl"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.export_dir.mkdir(parents=True, exist_ok=True)

        # SETATTR 暂存区（整文安全备份；内存/磁盘合计额度，按次会话记账）
        self.staging = StagingLedger(self.state_dir, int(staging_quota), int(staging_spill))

        self.dir_version = 0
        self._load_meta()

        self.snapshots: dict[int, Snapshot] = {}
        self.snap_seq = 0
        self.events: deque[dict[str, Any]] = deque(maxlen=120)

        # 首次启动：导出目录为空则播种 a/b/c/d；并让代际号离开 0。
        if not any(self.export_dir.iterdir()):
            self._seed_from_disk()
            self._bump_version(reason="seed-initial")
        elif self.dir_version == 0:
            self._bump_version(reason="state-init")

        self._append_event("system", "引擎初始化", {
            "export_dir": str(self.export_dir),
            "state_dir": str(self.state_dir),
            "seed_dir": str(self.seed_dir),
            "dir_version": self.dir_version,
        })

    # ------------------------------------------------------------------ state
    def _load_meta(self) -> None:
        try:
            data = json.loads(self.meta_path.read_text(encoding="utf-8"))
            self.dir_version = int(data.get("dir_version", 0))
        except (FileNotFoundError, json.JSONDecodeError, ValueError):
            self.dir_version = 0

    def _persist_meta(self) -> None:
        tmp = self.meta_path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps({"dir_version": self.dir_version}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, self.meta_path)

    def _bump_version(self, reason: str, extra: dict[str, Any] | None = None) -> int:
        self.dir_version += 1
        self._persist_meta()
        detail = {"reason": reason, "dir_version": self.dir_version}
        if extra:
            detail.update(extra)
        self._append_event("version", f"目录代际 +1 -> {self.dir_version}（{reason}）", detail)
        return self.dir_version

    def _append_event(self, kind: str, message: str, detail: dict[str, Any] | None = None) -> None:
        evt = {"ts": now_iso(), "kind": kind, "message": message, "detail": detail or {}}
        self.events.append(evt)
        try:
            with self.events_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(evt, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def public_config(self) -> dict[str, Any]:
        return {
            "service": "nfs-readdirplus-drill",
            "nfs_protocol": "NFSv3 (RFC 1813) READDIRPLUS/LOOKUP/READ/SETATTR 语义演练",
            "export_dir": str(self.export_dir),
            "state_dir": str(self.state_dir),
            "seed_dir": str(self.seed_dir),
            "default_policy": self.default_policy,
            "page_size_default": self.page_size,
            "page_size_max": MAX_PAGE_SIZE,
            "staging_quota_default_bytes": self.staging.quota_default,
            "staging_quota_max_bytes": MAX_STAGING_QUOTA,
            "staging_spill_threshold_bytes": self.staging.spill_bytes,
            "setattr_not_sync_code": NFS3ERR_NOT_SYNC,
            "scenario": SCENARIO,
            "nfs_status": {str(k): v for k, v in NFS_STATUS_NAME.items()},
            "verifier_format": "8 字节 opaque，hex 传输；tag=00 代际令牌，tag=10 快照令牌",
            "setattr_guard": "SETATTR 携带 LOOKUP 所见 ctime 的 (seconds,nanoseconds) 作为 sattrguard3；"
                             "ctime 不符（含等长覆盖）返回 NFS3ERR_NOT_SYNC(10002) 且不改文件",
        }

    def state_snapshot(self) -> dict[str, Any]:
        with self.lock:
            root_st = self._root_stat()
            return {
                "ok": True,
                "export_dir": str(self.export_dir),
                "dir_version": self.dir_version,
                "current_cookieverf": generation_verifier(self.dir_version),
                "root_fh": encode_fh(root_st.st_dev, root_st.st_ino),
                "root_fileid": root_st.st_ino,
                "entries": self._live_entries(),
                "staging": self.staging.status(),
                "snapshots": [
                    {
                        "seq": s.seq,
                        "verifier": s.verifier,
                        "scan_id": s.scan_id,
                        "created_at": s.created_at,
                        "dir_version_at_create": s.dir_version_at_create,
                        "names": [e["name"] for e in s.entries],
                        "count": len(s.entries),
                    }
                    for s in sorted(self.snapshots.values(), key=lambda x: x.seq, reverse=True)
                ],
                "events": list(self.events)[-40:],
            }

    # ------------------------------------------------------------- filesystem
    def _root_stat(self) -> os.stat_result:
        return os.stat(self.export_dir)

    def _root_fh(self) -> str:
        st = self._root_stat()
        return encode_fh(st.st_dev, st.st_ino)

    @staticmethod
    def _validate_name(name: Any) -> str:
        if not isinstance(name, str):
            raise SimHttpError(400, "文件名必须是字符串", NFS3ERR_INVAL)
        name = name.strip()
        if not name:
            raise SimHttpError(400, "文件名不能为空", NFS3ERR_INVAL)
        if name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
            raise SimHttpError(400, f"非法文件名: {name!r}（不允许路径分隔符或 . / ..）", NFS3ERR_INVAL)
        if len(name.encode("utf-8")) > 255:
            raise SimHttpError(400, f"文件名过长: {name!r}", NFS3ERR_NAMETOOLONG)
        return name

    def _path_for(self, name: str) -> Path:
        return self.export_dir / name

    def _entry_dict(self, name: str, cookie: int | None, st: os.stat_result) -> dict[str, Any]:
        return {
            "name": name,
            "fileid": st.st_ino,
            "cookie": cookie,
            "fh": encode_fh(st.st_dev, st.st_ino),
            "fh_bytes": FH_STRUCT.pack(FH_MAGIC, st.st_dev & UINT64_MASK, st.st_ino & UINT64_MASK).hex(),
            "attributes": _attr_dict(st),
        }

    def _live_entries(self) -> list[dict[str, Any]]:
        """按文件名字典序返回全部目录项，cookie 为 1-based 排序位置。"""
        names = sorted(os.listdir(self.export_dir))
        entries: list[dict[str, Any]] = []
        for i, name in enumerate(names):
            try:
                st = os.stat(self._path_for(name))
            except FileNotFoundError:
                continue
            entries.append(self._entry_dict(name, i + 1, st))
        return entries

    def _find_name_by_inode(self, dev: int, ino: int) -> str | None:
        for name in sorted(os.listdir(self.export_dir)):
            try:
                st = os.stat(self._path_for(name))
            except FileNotFoundError:
                continue
            if st.st_dev == dev and st.st_ino == ino:
                return name
        return None

    def _seed_from_disk(self) -> list[str]:
        """把 seed_dir 下的普通文件复制进导出目录（仅在目录为空时调用）。"""
        seeded: list[str] = []
        if not self.seed_dir.is_dir():
            self._append_event("seed", f"种子目录不存在，跳过播种: {self.seed_dir}")
            return seeded
        for src in sorted(self.seed_dir.iterdir()):
            if src.is_file() and not src.name.startswith("."):
                dst = self.export_dir / src.name
                shutil.copyfile(src, dst)
                seeded.append(src.name)
        self._append_event("seed", f"已播种样例文件: {', '.join(seeded) or '(空)'}", {"files": seeded})
        return seeded

    # ------------------------------------------------------------- NFS procs
    def readdirplus(
        self,
        cookie: int = 0,
        cookieverf: str | None = None,
        page_size: int | None = None,
        policy: str | None = None,
        dir_fh: str | None = None,
        dircount: int | None = None,
        maxcount: int | None = None,
    ) -> dict[str, Any]:
        with self.lock:
            # --- 目录句柄校验（本演练只导出根目录） ---
            root_st = self._root_stat()
            root_dev_ino = (root_st.st_dev, root_st.st_ino)
            if dir_fh:
                dev, ino = decode_fh(dir_fh)
                if (dev, ino) != root_dev_ino:
                    raise NfsError(NFS3ERR_BADHANDLE, "dir 句柄不是本导出的根目录句柄")
            root_fh = encode_fh(*root_dev_ino)

            try:
                cookie_int = int(cookie)
            except (TypeError, ValueError) as exc:
                raise NfsError(NFS3ERR_INVAL, f"cookie 必须是整数: {cookie!r}") from exc
            if cookie_int < 0:
                raise NfsError(NFS3ERR_INVAL, "cookie 不能为负数")

            ps = int(page_size or self.page_size)
            if ps < 1:
                ps = 1
            if ps > MAX_PAGE_SIZE:
                ps = MAX_PAGE_SIZE

            kind, token_value = parse_verifier(cookieverf)

            # 首次扫描：cookie=0 且无 verifier
            if cookie_int == 0 and kind == "zero":
                pol = (policy or self.default_policy or POLICY_STRICT).strip().lower()
                if pol not in VALID_POLICIES:
                    raise NfsError(NFS3ERR_INVAL, f"未知 policy={policy!r}，可选 {VALID_POLICIES}")
                if pol == POLICY_SNAPSHOT:
                    return self._start_snapshot_scan(root_fh, ps, dircount, maxcount)
                return self._start_generation_scan(root_fh, ps, dircount, maxcount)

            # 续读：verifier 自带模式标签
            if kind == "zero":
                # cookie 非 0 却没有 verifier —— 成对游标缺失
                raise NfsError(NFS3ERR_BAD_COOKIE, "续读必须同时携带上一页返回的 cookieverf")

            if kind == "snap":
                snap = self.snapshots.get(token_value)
                if snap is None:
                    raise NfsError(
                        NFS3ERR_BAD_COOKIE,
                        f"快照 verifier seq={token_value} 不存在（进程重启或快照已回收），请从 cookie=0 重扫",
                    )
                return self._page_from_frozen(snap, cookie_int, ps, root_fh, dircount, maxcount)

            # kind == 'gen'
            if token_value != self.dir_version:
                raise NfsError(
                    NFS3ERR_BAD_COOKIE,
                    f"cookieverf 代际={token_value} 与当前目录代际={self.dir_version} 不一致："
                    "目录在分页之间发生了变更，旧游标失效，客户端应从 cookie=0 重新扫描",
                )
            entries = self._live_entries()
            return self._build_page(
                entries=entries,
                cookie=cookie_int,
                page_size=ps,
                verifier=generation_verifier(self.dir_version),
                verifier_mode="generation",
                root_fh=root_fh,
                scan_id=f"gen-{self.dir_version}",
                dir_version=self.dir_version,
                dircount=dircount,
                maxcount=maxcount,
                note="严格代际模式：verifier 绑定当前目录版本，变更即 BAD_COOKIE",
            )

    def _start_generation_scan(self, root_fh: str, ps: int, dircount, maxcount) -> dict[str, Any]:
        entries = self._live_entries()
        result = self._build_page(
            entries=entries,
            cookie=0,
            page_size=ps,
            verifier=generation_verifier(self.dir_version),
            verifier_mode="generation",
            root_fh=root_fh,
            scan_id=f"gen-{self.dir_version}-{uuid.uuid4().hex[:6]}",
            dir_version=self.dir_version,
            dircount=dircount,
            maxcount=maxcount,
            note="严格代际模式首页：cookieverf=当前目录代际；目录一旦变更，续读返回 NFS3ERR_BAD_COOKIE",
        )
        self._append_event(
            "scan",
            f"开始严格代际扫描 gen={self.dir_version} page_size={ps}，首页 {len(result['entries'])} 条",
            {"policy": "strict", "dir_version": self.dir_version, "page": result},
        )
        return result

    def _start_snapshot_scan(self, root_fh: str, ps: int, dircount, maxcount) -> dict[str, Any]:
        entries = self._live_entries()
        self.snap_seq += 1
        seq = self.snap_seq
        snap = Snapshot(
            seq=seq,
            verifier=snapshot_verifier(seq),
            created_at=now_iso(),
            dir_version_at_create=self.dir_version,
            entries=entries,
        )
        self.snapshots[seq] = snap
        # 简单回收：最多保留 32 个快照
        if len(self.snapshots) > 32:
            oldest = min(self.snapshots.values(), key=lambda s: s.seq)
            self.snapshots.pop(oldest.seq, None)
        result = self._build_page(
            entries=snap.entries,
            cookie=0,
            page_size=ps,
            verifier=snap.verifier,
            verifier_mode="snapshot",
            root_fh=root_fh,
            scan_id=snap.scan_id,
            dir_version=self.dir_version,
            snapshot_seq=seq,
            dircount=dircount,
            maxcount=maxcount,
            note="快照一致模式首页：整版目录已冻结；后续分页始终取自同一版，目录变更不影响旧游标",
        )
        self._append_event(
            "scan",
            f"开始快照扫描 snap#{seq}（冻结 {len(entries)} 条，gen={self.dir_version}）page_size={ps}",
            {"policy": "snapshot", "snapshot_seq": seq, "names": [e["name"] for e in entries]},
        )
        return result

    def _page_from_frozen(
        self, snap: Snapshot, cookie: int, ps: int, root_fh: str, dircount, maxcount
    ) -> dict[str, Any]:
        return self._build_page(
            entries=snap.entries,
            cookie=cookie,
            page_size=ps,
            verifier=snap.verifier,
            verifier_mode="snapshot",
            root_fh=root_fh,
            scan_id=snap.scan_id,
            dir_version=snap.dir_version_at_create,
            snapshot_seq=snap.seq,
            dircount=dircount,
            maxcount=maxcount,
            note=f"快照 #{snap.seq} 续读：列表取自冻结的同一版目录（创建时 gen={snap.dir_version_at_create}）",
        )

    def _build_page(
        self,
        entries: list[dict[str, Any]],
        cookie: int,
        page_size: int,
        verifier: str,
        verifier_mode: str,
        root_fh: str,
        scan_id: str,
        dir_version: int,
        dircount: int | None = None,
        maxcount: int | None = None,
        snapshot_seq: int | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        total = len(entries)
        if cookie > total:
            raise NfsError(
                NFS3ERR_BAD_COOKIE,
                f"cookie={cookie} 超出该版本目录末尾（共 {total} 条，合法边界 0..{total}）",
            )
        page = entries[cookie : cookie + page_size]
        consumed = cookie + len(page)
        eof = consumed >= total
        next_cookie = None if eof else consumed
        return {
            "status": NFS3_OK,
            "status_name": NFS_STATUS_NAME[NFS3_OK],
            "procedure": "READDIRPLUS",
            "rpc": {
                "program": "NFS_PROGRAM",
                "version": 3,
                "procedure_number": 17,  # NFSPROC3_READDIRPLUS（RFC 1813；FSSTAT=18）
                "procedure": "READDIRPLUS",
            },
            "dir_fh": root_fh,
            "cookie": cookie,
            "cookieverf": verifier,
            "cookieverf_uint": int(verifier, 16),
            "verifier_mode": verifier_mode,
            "snapshot_seq": snapshot_seq,
            "scan_id": scan_id,
            "page_size": page_size,
            "dircount_hint": dircount,
            "maxcount_hint": maxcount,
            "entries": page,
            "returned": len(page),
            "total_in_version": total,
            "consumed": consumed,
            "eof": eof,
            "next_cookie": next_cookie,
            "dir_version": dir_version,
            "note": note,
            "nfs_error_help": {
                str(NFS3ERR_BAD_COOKIE): "cookie 与 cookieverf 不配对或目录版本已变；客户端应 cookie=0 重新 READDIRPLUS",
            },
        }

    def lookup(self, name: str) -> dict[str, Any]:
        with self.lock:
            name = self._validate_name(name)
            path = self._path_for(name)
            if not path.exists() and not path.is_symlink():
                raise NfsError(NFS3ERR_NOENT, f"LOOKUP: 目录中不存在名字 {name!r}")
            st = os.stat(path)
            entry = self._entry_dict(name, None, st)
            return {
                "status": NFS3_OK,
                "status_name": NFS_STATUS_NAME[NFS3_OK],
                "procedure": "LOOKUP",
                "dir_fh": self._root_fh(),
                "name": name,
                "entry": entry,
            }

    def read_by_fh(
        self, fh_hex: str, offset: int = 0, count: int | None = None
    ) -> dict[str, Any]:
        with self.lock:
            dev, ino = decode_fh(fh_hex)
            current_name = self._find_name_by_inode(dev, ino)
            if current_name is None:
                raise NfsError(
                    NFS3ERR_STALE,
                    f"句柄 (dev={dev}, ino={ino}) 对应的 inode 已不在导出目录中（可能已被删除）-> NFS3ERR_STALE",
                )
            path = self._path_for(current_name)
            st = os.stat(path)
            if count is None:
                count = MAX_READ_BYTES
            count = max(0, min(int(count), MAX_READ_BYTES))
            offset = max(0, int(offset))
            with open(path, "rb") as fh:
                fh.seek(offset)
                data = fh.read(count)
            full_size = st.st_size
            eof = offset + len(data) >= full_size
            try:
                text = data.decode("utf-8")
                text_utf8 = text
            except UnicodeDecodeError:
                text_utf8 = None
            return {
                "status": NFS3_OK,
                "status_name": NFS_STATUS_NAME[NFS3_OK],
                "procedure": "READ",
                "fh": fh_hex,
                "resolved_name": current_name,
                "handle_preserved": True,
                "fileid": st.st_ino,
                "offset": offset,
                "bytes_read": len(data),
                "count_requested": count,
                "size": full_size,
                "eof": eof,
                "data_b64": base64.b64encode(data).decode("ascii"),
                "text_utf8": text_utf8,
                "attributes": _attr_dict(st),
                "note": (
                    f"句柄解析到当前目录名 {current_name!r}（inode {st.st_ino} 未变）；"
                    "rename 只改目录项，故旧句柄读到的是原 inode 正文"
                ),
            }

    # ------------------------------------------------------------- NFS SETATTR
    def setattr(
        self,
        fh_hex: str,
        guard_ctime: tuple[int, int] | dict[str, Any] | None = None,
        size: int | None = None,
        mtime: tuple[int, int] | dict[str, Any] | None = None,
        fail_mtime: bool = False,
        staging_quota_bytes: int | None = None,
    ) -> dict[str, Any]:
        """NFSv3 SETATTR(2) 演练：带 ctime 守卫修改文件长度与 mtime。

        关键语义（对应题目备份恢复场景）：
        - 句柄按 (dev, ino) 解析当前路径，与 READ/LOOKUP 同一套机制，
          修改的是同一个 inode，成功后原句柄照常 READ；
        - guard_ctime 是客户端 LOOKUP 时所见的 ctime（秒+纳秒），模拟
          sattrguard3.ctime（check=TRUE）。当前 ctime 不符（任何写入/属性
          修改都会推进 ctime，**包括等长覆盖**）一律 NFS3ERR_NOT_SYNC(10002)，
          且在任何写操作之前返回，当前文件原封不动；
        - 长度语义同 POSIX truncate/ftruncate：缩短保留前缀、扩长部分读为零；
        - 操作前把整文备份进按额度记账的暂存区（内存+磁盘合计峰值），
          额度不足在改动前拒绝；注入 fail_mtime 时，长度调整后、设置 mtime
          前模拟故障，并用备份把大小/正文/mtime 恢复到操作开始状态；
        - 整个“校验-暂存-改长度-改 mtime-（失败）回滚”在 self.lock 内完成，
          而 READ/LOOKUP 也获取同一把锁，因此经本演练 API 的观察者不可能看到
          “只改了长度或只改了时间”的中间状态。
        """
        with self.lock:
            # --- 句柄解析（与 READ 相同的 inode 找回路径） ---
            dev, ino = decode_fh(fh_hex)
            current_name = self._find_name_by_inode(dev, ino)
            if current_name is None:
                raise NfsError(
                    NFS3ERR_STALE,
                    f"SETATTR: 句柄 (dev={dev}, ino={ino}) 对应的 inode 已不在导出目录中 -> NFS3ERR_STALE",
                )
            path = self._path_for(current_name)

            # --- 参数解析与校验（时间一律秒 + 纳秒） ---
            guard = parse_nfs_time3(guard_ctime, "sattrguard3.ctime")
            if guard is None:
                raise NfsError(
                    NFS3ERR_INVAL,
                    "SETATTR 必须携带 LOOKUP 所见 ctime 作为守卫 "
                    "（guard_ctime={seconds,nanoseconds}，对应 sattrguard3 check=TRUE）",
                )
            mtime_target = parse_nfs_time3(mtime, "obj_attributes.mtime")

            if size is not None and str(size).strip() == "":
                size = None
            new_size: int | None = None
            if size is not None:
                try:
                    new_size = int(size)
                except (TypeError, ValueError) as exc:
                    raise NfsError(NFS3ERR_INVAL, f"size 必须是整数字节数: {size!r}") from exc
                if new_size < 0:
                    raise NfsError(NFS3ERR_INVAL, "size 不能为负数")
                if new_size > MAX_SETATTR_SIZE_BYTES:
                    raise NfsError(
                        NFS3ERR_INVAL,
                        f"演练限制：新长度 {new_size} 超过 {MAX_SETATTR_SIZE_BYTES} 字节上限",
                    )
            if fail_mtime and mtime_target is None:
                raise SimHttpError(
                    400, "模拟 mtime 设置失败（fail_mtime=true）要求同时给出目标 mtime", NFS3ERR_INVAL
                )
            if new_size is None and mtime_target is None:
                raise NfsError(NFS3ERR_INVAL, "SETATTR 至少要设置 size 或 mtime 之一")

            # --- 操作开始时的实际属性（回滚与“前后对比”的事实来源） ---
            before_st = os.stat(path)
            before_attrs = _attr_dict(before_st)
            old_size = int(before_st.st_size)
            before_atime_ns = int(before_st.st_atime_ns)
            before_mtime_ns = int(before_st.st_mtime_ns)
            cur_ctime = _ctime_tuple(before_st)

            # --- ctime 条件检查：不匹配即 NOT_SYNC，文件保持现状 ---
            if cur_ctime != guard:
                self._append_event(
                    "setattr-denied",
                    f"SETATTR 被拒 NFS3ERR_NOT_SYNC：{current_name} 的 ctime 已变化"
                    f"（守卫 {guard[0]}.{guard[1]:09d}，当前 {cur_ctime[0]}.{cur_ctime[1]:09d}）",
                    {
                        "name": current_name,
                        "fh": fh_hex,
                        "guard_ctime": {"seconds": guard[0], "nanoseconds": guard[1]},
                        "current_ctime": {"seconds": cur_ctime[0], "nanoseconds": cur_ctime[1]},
                        "current_size": old_size,
                    },
                )
                raise NfsError(
                    NFS3ERR_NOT_SYNC,
                    f"ctime 守卫不匹配（NFS3ERR_NOT_SYNC=10002）：LOOKUP 所见 ctime="
                    f"{guard[0]}.{guard[1]:09d}，但 {current_name} 当前 ctime="
                    f"{cur_ctime[0]}.{cur_ctime[1]:09d}。查询后文件已被修改"
                    "（任何内容/属性写入都会推进 ctime，包括等长覆盖）；"
                    "本次 SETATTR 未执行任何写操作，当前文件完整保留。",
                    details={
                        "preserved": True,
                        "procedure": "SETATTR",
                        "name": current_name,
                        "fh": fh_hex,
                        "guard_ctime": {"seconds": guard[0], "nanoseconds": guard[1]},
                        "current_ctime": {"seconds": cur_ctime[0], "nanoseconds": cur_ctime[1]},
                        "current_attributes": before_attrs,
                        "next_action": "重新 LOOKUP 取得最新句柄/ctime/属性后，再带新 ctime 发起 SETATTR",
                    },
                )

            # --- 暂存会话与额度预检（额度不足在此提前拒绝，尚未改动文件） ---
            session = self.staging.new_session(staging_quota_bytes)
            try:
                try:
                    # 整文备份所需字节 = 当前文件长度；纯检查，不记账。
                    session.reserve(old_size)
                except StagingQuotaError as quota_exc:
                    self._append_event(
                        "setattr-quota",
                        f"SETATTR 额度不足提前拒绝：{current_name} 需要暂存 {old_size}B，"
                        f"上限 {session.quota_bytes}B，文件未改动",
                        {"name": current_name, "required": old_size, "quota": session.quota_bytes},
                    )
                    raise SimHttpError(413, str(quota_exc), NFS3ERR_NOSPC) from quota_exc

                original_data = path.read_bytes()
                blob = session.stage(original_data)  # 小文件内存 / 大文件落盘

                size_change: dict[str, Any] | None = None
                injected_fault: str | None = None
                rollback_verify: dict[str, Any] | None = None

                try:
                    # 1) 先改长度（truncate：短截保留前缀；扩长产生零洞）
                    if new_size is not None and new_size != old_size:
                        os.truncate(path, new_size)
                        size_change = {
                            "before": old_size,
                            "after": new_size,
                            "delta": new_size - old_size,
                            "shortened": new_size < old_size,
                            "extension_zero_bytes": max(0, new_size - old_size),
                            "prefix_preserved_bytes": min(old_size, new_size),
                        }

                    # 2) 再改 mtime（秒 + 纳秒；atime 保持操作前值）
                    if mtime_target is not None:
                        if fail_mtime:
                            # 测试钩子：模拟“长度已调整，但设置 mtime 的系统调用失败”。
                            injected_fault = "set-mtime"
                            raise _InjectedSetattrFault(
                                f"注入故障：长度已调整为 {new_size} 字节，"
                                f"但设置 mtime={mtime_target[0]}.{mtime_target[1]:09d} 的操作失败"
                            )
                        mtime_ns = mtime_target[0] * NSEC_PER_SECOND + mtime_target[1]
                        os.utime(path, ns=(before_atime_ns, mtime_ns))
                        mtime_applied_target = mtime_target
                except _InjectedSetattrFault as fault:
                    # --- 故障回滚：用暂存整文恢复大小、正文与 mtime（同 inode/句柄） ---
                    rollback_verify = self._rollback_setattr_file(
                        path, original_data, old_size, before_atime_ns, before_mtime_ns
                    )
                    after_rb_st = os.stat(path)
                    staging_stats = session.release()
                    self.staging.remember_peak(staging_stats)
                    self._append_event(
                        "setattr-rollback",
                        f"SETATTR 注入故障并回滚：{current_name} 已恢复到操作开始状态"
                        f"（size={rollback_verify['size']}，正文一致={rollback_verify['content_match']}，"
                        f"mtime={rollback_verify['mtime_seconds']}.{rollback_verify['mtime_nanoseconds']:09d}）；"
                        f"暂存峰值 {staging_stats['peak_bytes']}B 已释放",
                        {
                            "name": current_name,
                            "injected_failure": injected_fault,
                            "size_change": size_change,
                            "rollback_verify": rollback_verify,
                            "staging": staging_stats,
                        },
                    )
                    raise NfsError(
                        NFS3ERR_IO,
                        f"SETATTR 失败（{fault}）。已执行回滚：{current_name} 的大小、正文、mtime "
                        "均恢复到本次操作开始时的值；原句柄仍指向同一 inode。",
                        details={
                            "ok": False,
                            "rolled_back": True,
                            "injected_failure": injected_fault,
                            "procedure": "SETATTR",
                            "name": current_name,
                            "fh": fh_hex,
                            "guard_ctime": {"seconds": guard[0], "nanoseconds": guard[1]},
                            "requested": {
                                "size": new_size,
                                "mtime": (
                                    {"seconds": mtime_target[0], "nanoseconds": mtime_target[1]}
                                    if mtime_target else None
                                ),
                                "fail_mtime": True,
                                "staging_quota_bytes": session.quota_bytes,
                            },
                            "size_change_applied_then_rolled_back": size_change,
                            "before_attributes": before_attrs,
                            "after_attributes": _attr_dict(after_rb_st),
                            "rollback_verify": rollback_verify,
                            "staging": staging_stats,
                            "atomicity": "回滚与改动在同一把引擎锁内完成，READ/LOOKUP 看不到中间状态",
                        },
                    ) from fault
                except OSError as exc:
                    # 真实系统调用错误同样尝试回滚，保证“失败恢复操作开始状态”。
                    try:
                        rollback_verify = self._rollback_setattr_file(
                            path, original_data, old_size, before_atime_ns, before_mtime_ns
                        )
                    except OSError as rb_exc:
                        self._append_event("setattr-rollback-error",
                                           f"SETATTR 失败且回滚也失败: {exc}; rollback: {rb_exc}",
                                           {"name": current_name})
                        raise NfsError(NFS3ERR_IO, f"SETATTR 失败且回滚失败: {exc}") from exc
                    after_rb_st = os.stat(path)
                    staging_stats = session.release()
                    self.staging.remember_peak(staging_stats)
                    raise NfsError(
                        NFS3ERR_IO,
                        f"SETATTR 系统调用失败: {exc}；已回滚到操作开始状态",
                        details={
                            "ok": False, "rolled_back": True, "injected_failure": None,
                            "procedure": "SETATTR", "name": current_name, "fh": fh_hex,
                            "before_attributes": before_attrs,
                            "after_attributes": _attr_dict(after_rb_st),
                            "rollback_verify": rollback_verify,
                            "staging": staging_stats,
                        },
                    ) from exc

                # --- 成功：读取操作后实际属性并核对请求值 ---
                after_st = os.stat(path)
                after_attrs = _attr_dict(after_st)
                after_mtime = _mtime_tuple(after_st)
                size_verified = new_size is None or after_st.st_size == new_size
                mtime_verified = mtime_target is None or after_mtime == mtime_target
                staging_stats = session.release()
                self.staging.remember_peak(staging_stats)

                self._append_event(
                    "setattr",
                    f"SETATTR 成功：{current_name} size {old_size}->{after_st.st_size}，"
                    f"mtime -> {after_mtime[0]}.{after_mtime[1]:09d}（ctime 由内核推进）；"
                    f"暂存峰值 {staging_stats['peak_bytes']}B（内存 {staging_stats['peak_memory_bytes']}/"
                    f"磁盘 {staging_stats['peak_disk_bytes']}），已释放",
                    {
                        "name": current_name,
                        "fh": fh_hex,
                        "guard_matched": True,
                        "size_change": size_change,
                        "mtime_requested": (
                            {"seconds": mtime_target[0], "nanoseconds": mtime_target[1]}
                            if mtime_target else None
                        ),
                        "staging_peak": staging_stats["peak_bytes"],
                    },
                )
                return {
                    "status": NFS3_OK,
                    "status_name": NFS_STATUS_NAME[NFS3_OK],
                    "procedure": "SETATTR",
                    "rpc": {
                        "program": "NFS_PROGRAM",
                        "version": 3,
                        "procedure_number": 2,  # NFSPROC3_SETATTR（RFC 1813）
                        "procedure": "SETATTR",
                    },
                    "fh": fh_hex,
                    "resolved_name": current_name,
                    "fileid": after_st.st_ino,
                    "handle_preserved": True,
                    "guard": {
                        "check": True,
                        "ctime": {"seconds": guard[0], "nanoseconds": guard[1]},
                        "matched": True,
                    },
                    "requested": {
                        "size": new_size,
                        "mtime": (
                            {"seconds": mtime_target[0], "nanoseconds": mtime_target[1]}
                            if mtime_target else None
                        ),
                        "fail_mtime": bool(fail_mtime),
                        "staging_quota_bytes": session.quota_bytes,
                    },
                    "size_change": size_change,
                    "mtime_change": {
                        "before": _nfs_time(before_st),
                        "requested": (
                            {"seconds": mtime_target[0], "nanoseconds": mtime_target[1]}
                            if mtime_target else None
                        ),
                        "after": _nfs_time(after_st),
                        "verified": mtime_verified,
                    },
                    "before_attributes": before_attrs,
                    "after_attributes": after_attrs,
                    "verification": {"size_verified": size_verified, "mtime_verified": mtime_verified},
                    "staging": staging_stats,
                    "rolled_back": False,
                    "atomicity": (
                        "SETATTR 的守卫检查、长度/mtime 修改与回滚均在引擎单锁临界区内完成；"
                        "并发经 API 的 READ/LOOKUP 只会看到操作前或操作后的完整属性，"
                        "看不到长度与 mtime 只改其一的中间状态"
                    ),
                    "message": (
                        f"已按 ctime 守卫完成 SETATTR：{current_name} 长度 {old_size}->"
                        f"{after_st.st_size}，mtime 已设为 "
                        f"{after_mtime[0]}.{after_mtime[1]:09d}；同 inode 原句柄继续可用；"
                        f"暂存峰值 {staging_stats['peak_bytes']}B 已释放"
                    ),
                }
            finally:
                # 兜底：任何未显式 release 的路径都释放暂存临时文件/内存引用。
                if not session.released:
                    session.release()

    @staticmethod
    def _rollback_setattr_file(
        path: Path,
        data: bytes,
        original_size: int,
        original_atime_ns: int,
        original_mtime_ns: int,
    ) -> dict[str, Any]:
        """把文件正文/长度恢复为备份时状态，并还原 mtime（秒+纳秒）。返回核对结果。"""
        with open(path, "r+b") as fh:
            fh.seek(0)
            view = memoryview(data)
            while view:
                written = fh.write(view)
                if not written:
                    raise OSError("回滚写正文时短写")
                view = view[written:]
            fh.truncate(original_size)
            fh.flush()
            os.fsync(fh.fileno())
        os.utime(path, ns=(original_atime_ns, original_mtime_ns))
        st = os.stat(path)
        restored = path.read_bytes()
        return {
            "size": int(st.st_size),
            "expected_size": original_size,
            "size_match": st.st_size == original_size,
            "content_match": restored == data,
            "mtime_seconds": int(st.st_mtime_ns // NSEC_PER_SECOND),
            "mtime_nanoseconds": int(st.st_mtime_ns % NSEC_PER_SECOND),
            "expected_mtime_seconds": int(original_mtime_ns // NSEC_PER_SECOND),
            "expected_mtime_nanoseconds": int(original_mtime_ns % NSEC_PER_SECOND),
            "mtime_match": st.st_mtime_ns == original_mtime_ns,
        }

    # ------------------------------------------------------------- mutations
    def rename(self, src: str, dst: str, overwrite: bool = False) -> dict[str, Any]:
        with self.lock:
            src = self._validate_name(src)
            dst = self._validate_name(dst)
            src_path = self._path_for(src)
            dst_path = self._path_for(dst)
            if not src_path.exists() and not src_path.is_symlink():
                raise SimHttpError(404, f"改名源 {src!r} 不存在", NFS3ERR_NOENT)
            if dst_path.exists() or dst_path.is_symlink():
                if not overwrite:
                    raise SimHttpError(
                        409, f"目标名 {dst!r} 已存在（NFS3ERR_EXIST）；如需覆盖请显式 overwrite=true",
                        NFS3ERR_EXIST,
                    )
            src_st = os.stat(src_path)
            src_fh = encode_fh(src_st.st_dev, src_st.st_ino)
            os.rename(src_path, dst_path)
            self._bump_version("rename", {"src": src, "dst": dst, "fh": src_fh, "fileid": src_st.st_ino})
            dst_st = os.stat(dst_path)
            return {
                "ok": True,
                "op": "RENAME",
                "src": src,
                "dst": dst,
                "old_handle": src_fh,
                "handle_after_rename": encode_fh(dst_st.st_dev, dst_st.st_ino),
                "handle_unchanged": encode_fh(dst_st.st_dev, dst_st.st_ino) == src_fh,
                "dst_entry": self._entry_dict(dst, None, dst_st),
                "dir_version": self.dir_version,
                "message": f"已改名 {src} -> {dst}；inode/句柄不变，目录代际 -> {self.dir_version}",
            }

    def create_file(self, name: str, content: str, encoding: str = "utf-8") -> dict[str, Any]:
        with self.lock:
            name = self._validate_name(name)
            path = self._path_for(name)
            if path.exists() or path.is_symlink():
                raise SimHttpError(
                    409, f"名字 {name!r} 已存在；新建要求 O_EXCL 语义（请改用写入接口覆盖，或先改名）",
                    NFS3ERR_EXIST,
                )
            if isinstance(content, str):
                data = content.encode(encoding or "utf-8")
            else:
                data = bytes(content)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
            except Exception:
                try:
                    path.unlink()
                except OSError:
                    pass
                raise
            st = os.stat(path)
            self._bump_version("create", {"name": name, "size": st.st_size, "fh": encode_fh(st.st_dev, st.st_ino)})
            return {
                "ok": True,
                "op": "CREATE",
                "name": name,
                "entry": self._entry_dict(name, None, st),
                "dir_version": self.dir_version,
                "message": f"已新建 {name}（{st.st_size} 字节，新 inode {st.st_ino}）；目录代际 -> {self.dir_version}",
            }

    def write_file(self, name: str, content: str) -> dict[str, Any]:
        with self.lock:
            name = self._validate_name(name)
            path = self._path_for(name)
            if not path.exists():
                raise SimHttpError(404, f"写入目标 {name!r} 不存在（新建请用 create）", NFS3ERR_NOENT)
            data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
            with open(path, "wb") as fh:
                fh.write(data)
            st = os.stat(path)
            self._append_event("write", f"覆盖写入 {name}（{st.st_size} 字节，inode {st.st_ino} 不变）",
                               {"name": name, "size": st.st_size, "fileid": st.st_ino})
            return {
                "ok": True,
                "op": "WRITE",
                "name": name,
                "entry": self._entry_dict(name, None, st),
                "dir_version": self.dir_version,
                "message": f"已覆盖写入 {name}（{st.st_size} 字节）；文件内容变、目录项不变，目录代际不变",
            }

    def remove_file(self, name: str) -> dict[str, Any]:
        """NFSv3 REMOVE(12) 的演练映射：删除导出目录中的普通文件/符号链接。

        供 SETATTR 自检清理专用文件使用；删除目录项会 bump 目录代际。
        """
        with self.lock:
            name = self._validate_name(name)
            path = self._path_for(name)
            if not path.exists() and not path.is_symlink():
                raise SimHttpError(404, f"删除目标 {name!r} 不存在（NFS3ERR_NOENT）", NFS3ERR_NOENT)
            st = os.lstat(path)
            if stat.S_ISDIR(st.st_mode) and not path.is_symlink():
                raise SimHttpError(
                    409, f"{name!r} 是目录；REMOVE 只删普通文件/链接，目录请用 RMDIR",
                    NFS3ERR_ISDIR,
                )
            removed_fh = encode_fh(st.st_dev, st.st_ino)
            path.unlink()
            self._bump_version("remove", {"name": name, "fh": removed_fh, "fileid": st.st_ino})
            return {
                "ok": True,
                "op": "REMOVE",
                "name": name,
                "removed_handle": removed_fh,
                "fileid": st.st_ino,
                "dir_version": self.dir_version,
                "message": f"已删除 {name}（inode {st.st_ino}）；目录代际 -> {self.dir_version}",
            }

    def reset(self) -> dict[str, Any]:
        with self.lock:
            removed: list[str] = []
            for child in list(self.export_dir.iterdir()):
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child)
                else:
                    child.unlink()
                removed.append(child.name)
            seeded = self._seed_from_disk()
            self.snapshots.clear()
            self.snap_seq = 0
            # 代际号单调递增，绝不回退：防止重置后旧 verifier 令牌意外“重新匹配”。
            self._bump_version("reset", {"removed": removed, "seeded": seeded})
            entries = self._live_entries()
            self._append_event("reset", f"样例目录已重置为 {seeded}，游标快照已清空", {"files": seeded})
            return {
                "ok": True,
                "reset": True,
                "removed": removed,
                "seeded": seeded,
                "dir_version": self.dir_version,
                "entries": entries,
                "message": f"已重置样例目录：{', '.join(seeded)}；所有游标快照已清空，目录代际 -> {self.dir_version}",
            }
