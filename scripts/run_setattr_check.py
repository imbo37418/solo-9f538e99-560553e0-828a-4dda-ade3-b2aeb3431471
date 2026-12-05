#!/usr/bin/env python3
"""
NFSv3 SETATTR 演练 · 无头端到端自测脚本（仅依赖 Python 标准库）。

对正在运行的 Flask 服务（docker compose up --build 或 python wsgi.py）执行
题目要求的 SETATTR 核对序列，并把实测过程与结果写入 Markdown 记录
（默认 docs/SETATTR实测记录.md）：

  A. 等长覆盖后的旧 ctime 条件 -> 必须 NFS3ERR_NOT_SYNC(10002)，
     当前文件（含等长覆盖后的正文/大小/mtime）完整保留；
  B. 成功缩短 -> 保留前缀，原句柄 READ 到逐字前缀，mtime 秒+纳秒精确生效；
  C. 缩短后模拟“设置 mtime 失败”（fail_mtime=true 注入）-> 操作失败但回滚
     操作开始时的大小、正文（逐字节）与 mtime（秒+纳秒），原句柄仍可用；
  D. 扩长 -> 新长度生效，前缀保留、扩长部分读为零，原句柄/LOOKUP 不变；
  E. 暂存额度不足（1 KiB 上限 vs 200 KiB 整文备份需求）-> HTTP 413 +
     NFS3ERR_NOSPC(28) 提前拒绝，文件一字节不动；
  F. 120 KiB 备份超过 64 KiB 内存阈值 -> 落盘暂存，峰值按内存+磁盘合计
     （peak_disk=120KiB、peak_memory=0），操作结束临时文件清零；
  G. 并发原子性探测：多线程持续 LOOKUP/READ，主线程连续做 10 次
     “改长度+改 mtime”，任何观察者都不得看到“长度已改而 mtime 仍旧”
     （或反之）的中间状态；所有观测到的 (size,mtime) 必须属于已提交状态集合。

用法：
  python3 scripts/run_setattr_check.py
  python3 scripts/run_setattr_check.py --base-url http://127.0.0.1:8000 \
      --out docs/SETATTR实测记录.md --env-note "..."

退出码：全部断言通过为 0，否则为 1（可用于交付前核对 / CI）。
"""

from __future__ import annotations

import argparse
import base64
import json
import platform
import sys
import threading
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = REPO_ROOT / "docs" / "SETATTR实测记录.md"

PASS = "✅ 通过"
FAIL = "❌ 失败"

NFS3ERR_NOSPC = 28
NFS3ERR_NOT_SYNC = 10002
NFS3ERR_IO = 5

SELFTEST_FILES = [
    "sa-guard.txt",
    "sa-shrink.txt",
    "sa-roll.txt",
    "sa-ext.txt",
    "sa-quota.txt",
    "sa-spill.txt",
    "sa-atomic.txt",
]

FIXED_MTIME = {"seconds": 1700000000, "nanoseconds": 111222333}
ROLLBACK_MTIME = {"seconds": 1699999000, "nanoseconds": 987654321}
EXT_MTIME = {"seconds": 1700000123, "nanoseconds": 456789012}


class Client:
    def __init__(self, base_url: str, timeout: int = 30):
        self.base = base_url.rstrip("/")
        self.timeout = timeout

    def call(self, method: str, path: str, payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                return exc.code, json.loads(raw)
            except json.JSONDecodeError:
                return exc.code, {"ok": False, "raw": raw}
        except urllib.error.URLError as exc:
            raise SystemExit(f"无法连接 {self.base}：{exc.reason}\n请先启动服务（docker compose up --build 或 python wsgi.py）。") from exc


class Report:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.failures: list[str] = []
        self.pass_count = 0

    def add(self, text: str = "") -> None:
        self.lines.append(text)

    def code(self, obj: Any, lang: str = "json") -> None:
        if isinstance(obj, str):
            text = obj
        else:
            text = json.dumps(obj, ensure_ascii=False, indent=2)
        self.add(f"```{lang}\n{text}\n```")

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        mark = PASS if ok else FAIL
        self.add(f"- {mark} **{name}**" + (f" — {detail}" if detail else ""))
        if ok:
            self.pass_count += 1
        else:
            self.failures.append(name)
        return bool(ok)


def md_table(headers: list[str], rows: list[list[Any]]) -> str:
    def cell(c: Any) -> str:
        return str(c).replace("\\", "\\\\").replace("|", "\\|").replace("\n", "<br>")
    out = ["| " + " | ".join(headers) + " |",
           "| " + " | ".join(["---"] * len(headers)) + " |"]
    for row in rows:
        out.append("| " + " | ".join(cell(c) for c in row) + " |")
    return "\n".join(out)


def time_str(t: dict[str, Any] | None) -> str:
    if not t:
        return "—"
    return f"{t['seconds']}.{int(t.get('nanoseconds', 0)):09d}"


def attr_rows(attrs: dict[str, Any]) -> list[list[Any]]:
    return [
        ["type", attrs.get("type"), attrs.get("type_code")],
        ["size(B)", attrs.get("size"), ""],
        ["mode", attrs.get("mode_octal"), attrs.get("mode")],
        ["mtime", time_str(attrs.get("mtime")), ""],
        ["ctime", time_str(attrs.get("ctime")), ""],
        ["fileid/inode", attrs.get("fileid"), ""],
    ]


def fmt_attr_value(attrs: dict[str, Any] | None, key: str) -> str:
    if not attrs:
        return "—"
    if key in ("mtime", "ctime"):
        return time_str(attrs.get(key))
    if key == "mode":
        return str(attrs.get("mode_octal", "—"))
    if key == "type":
        return f"{attrs.get('type')}({attrs.get('type_code')})"
    return str(attrs.get(key, "—"))


ATTR_KEYS = [
    ("type", "类型"),
    ("size", "字节长度 size"),
    ("mode", "权限 mode"),
    ("mtime", "mtime（秒.纳秒）"),
    ("ctime", "ctime（秒.纳秒）"),
    ("fileid", "fileid / inode"),
]


def pair_attr_table(before: dict[str, Any] | None, after: dict[str, Any] | None) -> str:
    rows = [[label, fmt_attr_value(before, key), fmt_attr_value(after, key)] for key, label in ATTR_KEYS]
    return md_table(["属性", "操作开始（实际）", "操作结束（实际）"], rows)


def lookup(cli: Client, name: str) -> dict[str, Any]:
    _, res = cli.call("POST", "/api/nfs/lookup", {"name": name})
    if not res.get("ok"):
        raise RuntimeError(f"LOOKUP {name} 失败: {res}")
    return res["entry"]


def read_all(cli: Client, fh: str, count: int = 8 * 1024 * 1024) -> bytes:
    _, res = cli.call("POST", "/api/nfs/read", {"fh": fh, "offset": 0, "count": count})
    if not res.get("ok"):
        raise RuntimeError(f"READ {fh[:16]}… 失败: {res}")
    return base64.b64decode(res["data_b64"])


def remove_quiet(cli: Client, name: str) -> None:
    cli.call("POST", "/api/ops/remove", {"name": name})


def run_concurrency_probe(cli: Client, rep: Report) -> None:
    """G. 并发原子性：读者线程持续 LOOKUP/READ，主线程连续提交 SETATTR。"""
    rep.add("\n---\n\n## 用例 G · 并发原子性探测（READ/LOOKUP 不得见到中间状态）\n")
    name = "sa-atomic.txt"
    remove_quiet(cli, name)
    content = "A" * 80_000
    st, cre = cli.call("POST", "/api/ops/create", {"name": name, "content": content})
    rep.check("F0 准备 80000B 原子性探测文件", cre.get("ok") is True, f"HTTP {st}")
    entry = lookup(cli, name)
    fh = entry["fh"]
    committed: set[tuple[int, int, int]] = {
        (entry["attributes"]["size"], entry["attributes"]["mtime"]["seconds"],
         entry["attributes"]["mtime"]["nanoseconds"])
    }
    observations: list[tuple[int, int, int, str]] = []
    obs_lock = threading.Lock()
    stop = threading.Event()

    def worker(worker_id: int) -> None:
        # 每个线程独立 Client（urllib 连接本身无共享状态）。
        local = Client(cli.base, timeout=15)
        while not stop.is_set():
            try:
                if worker_id % 2 == 0:
                    _, r = local.call("POST", "/api/nfs/lookup", {"name": name})
                    if r.get("ok"):
                        a = r["entry"]["attributes"]
                        with obs_lock:
                            observations.append((a["size"], a["mtime"]["seconds"],
                                                 a["mtime"]["nanoseconds"], "LOOKUP"))
                else:
                    _, r = local.call("POST", "/api/nfs/read", {"fh": fh, "offset": 0, "count": 64})
                    if r.get("ok"):
                        a = r["attributes"]
                        with obs_lock:
                            observations.append((a["size"], a["mtime"]["seconds"],
                                                 a["mtime"]["nanoseconds"], "READ"))
            except Exception:
                pass

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(8)]
    for t in threads:
        t.start()

    rounds = 10
    guard = entry["attributes"]["ctime"]
    round_log: list[dict[str, Any]] = []
    try:
        for i in range(rounds):
            cur = lookup(cli, name)
            guard = cur["attributes"]["ctime"]
            new_size = 70_000 - i * 1_000          # 70000 -> 61000，逐轮缩短
            msec = 1_700_000_000 + i * 1000
            mnsec = ((i + 1) * 123_456_789) % 1_000_000_000
            st, r = cli.call("POST", "/api/nfs/setattr", {
                "fh": fh,
                "guard_ctime": {"seconds": guard["seconds"], "nanoseconds": guard["nanoseconds"]},
                "size": new_size,
                "mtime": {"seconds": msec, "nanoseconds": mnsec},
                "staging_quota_bytes": 1024 * 1024,
            })
            ok = r.get("ok") is True and r.get("status") == 0
            round_log.append({"round": i + 1, "http": st, "ok": ok,
                              "size": new_size, "mtime": time_str({"seconds": msec, "nanoseconds": mnsec}),
                              "status": r.get("status"), "error": r.get("error")})
            if ok:
                committed.add((new_size, msec, mnsec))
            else:
                rep.check(f"F 第 {i + 1} 轮 SETATTR 成功", False, json.dumps(r, ensure_ascii=False)[:300])
    finally:
        stop.set()
        for t in threads:
            t.join(timeout=5)

    rep.add("主线程连续 10 轮 SETATTR（每轮先重新 LOOKUP 取最新 ctime 守卫）：\n")
    rep.add(md_table(
        ["轮次", "HTTP", "成功", "目标 size", "目标 mtime(秒.纳秒)", "NFS status"],
        [[r["round"], r["http"], "✅" if r["ok"] else "❌", r["size"], r["mtime"], r["status"]] for r in round_log],
    ))
    with obs_lock:
        total_obs = len(observations)
        bad = [o for o in observations if (o[0], o[1], o[2]) not in committed]
        seen_states = sorted({(o[0], o[1], o[2]) for o in observations})
        by_kind = {k: sum(1 for o in observations if o[3] == k) for k in ("LOOKUP", "READ")}
    rep.add(f"\n并发读者共记录 **{total_obs}** 次属性观测（LOOKUP {by_kind['LOOKUP']} / READ {by_kind['READ']}），"
            f"观测到 {len(seen_states)} 种 (size,mtime) 状态；已提交状态集合 {len(committed)} 种。\n")
    rep.check("所有 READ/LOOKUP 观测到的 (size,mtime) 都属于某个已提交状态（无长度/时间只改其一的中间态）",
              not bad, f"越界观测 {len(bad)} 条；示例：{bad[:3]}")
    rep.check("并发探测期间至少观测到 2 种以上状态（探测确实覆盖了变更窗口）",
              len(seen_states) >= 2, f"观测状态数={len(seen_states)}")
    remove_quiet(cli, name)


def main() -> int:
    parser = argparse.ArgumentParser(description="NFS SETATTR 演练端到端自测")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--env-note", default="")
    parser.add_argument("--no-concurrency", action="store_true", help="跳过并发原子性探测")
    args = parser.parse_args()

    cli = Client(args.base_url)
    st, health = cli.call("GET", "/api/health")
    if st != 200:
        raise SystemExit(f"健康检查失败 HTTP {st}: {health}")
    st, cfg = cli.call("GET", "/api/config")
    if st != 200:
        raise SystemExit(f"无法获取 /api/config HTTP {st}")

    rep = Report()
    now = datetime.now().astimezone()
    rep.add("# NFSv3 SETATTR 归档修正演练 · 实测记录\n")
    rep.add(f"- 运行时间：{now.strftime('%Y-%m-%d %H:%M:%S %z')}")
    rep.add(f"- 服务地址：`{args.base_url}`（health: {health.get('service')}, dir_version={health.get('dir_version')}）")
    rep.add(f"- Python：{sys.version.split()[0]}（{platform.platform()}）")
    rep.add(f"- 服务器导出目录：`{cfg.get('export_dir')}`；状态目录：`{cfg.get('state_dir')}`")
    rep.add(f"- SETATTR 状态码映射：NFS3ERR_NOT_SYNC=`{cfg.get('setattr_not_sync_code')}`（RFC 1813 = 10002）")
    rep.add(f"- 暂存默认额度：`{cfg.get('staging_quota_default_bytes')}` B；落盘阈值：`{cfg.get('staging_spill_threshold_bytes')}` B；"
            f"额度上限：`{cfg.get('staging_quota_max_bytes')}` B")
    rep.add("- 时间格式：nfstime3 `{seconds(uint32), nanoseconds(0..999999999)}`，与网页/脚本一致")
    if args.env_note:
        rep.add(f"- 本次运行环境说明：{args.env_note}")

    # 清理可能的历史残留
    for n in SELFTEST_FILES:
        remove_quiet(cli, n)

    # ============================ A. 等长覆盖 -> NOT_SYNC ============================
    rep.add("\n---\n\n## 用例 A · 查询后等长覆盖，旧 ctime 守卫必须 NFS3ERR_NOT_SYNC\n")
    g0_prefix = "SA-GUARD-ORIG-"
    g0 = g0_prefix + "g" * (200 - len(g0_prefix))
    g1_prefix = "SA-GUARD-OVERWRITE-"
    g1 = g1_prefix + "x" * (200 - len(g1_prefix))
    rep.check("A0 两版正文均为 200 字节（等长覆盖前提）", len(g0.encode()) == 200 and len(g1.encode()) == 200,
              f"g0={len(g0.encode())}B g1={len(g1.encode())}B")
    st, cre = cli.call("POST", "/api/ops/create", {"name": "sa-guard.txt", "content": g0})
    rep.check("A1 创建 sa-guard.txt", cre.get("ok") is True, f"HTTP {st}")

    lk0 = lookup(cli, "sa-guard.txt")
    fh_g = lk0["fh"]
    ct0 = lk0["attributes"]["ctime"]
    rep.add("\n**LOOKUP（变异前）** 句柄与 ctime：\n")
    rep.add(md_table(["属性", "值", "附加"], attr_rows(lk0["attributes"])))
    rep.add(f"\n- fh：`{fh_g}`")
    rep.add(f"- 守卫 ctime：`{time_str(ct0)}`")

    st, wres = cli.call("POST", "/api/ops/write", {"name": "sa-guard.txt", "content": g1})
    rep.check("A2 等长覆盖写入成功（长度不变、内容变化）",
               wres.get("ok") and wres["entry"]["attributes"]["size"] == 200,
               f"HTTP {st}, size={wres.get('entry', {}).get('attributes', {}).get('size')}")
    lk_w = lookup(cli, "sa-guard.txt")
    mt_after_write = lk_w["attributes"]["mtime"]

    setattr_req_a = {
        "fh": fh_g,
        "guard_ctime": {"seconds": ct0["seconds"], "nanoseconds": ct0["nanoseconds"]},
        "size": 99,
        "mtime": FIXED_MTIME,
        "staging_quota_bytes": 1024 * 1024,
    }
    st, ra = cli.call("POST", "/api/nfs/setattr", setattr_req_a)
    rep.add("\n**SETATTR 请求（携带 LOOKUP 所见旧 ctime，目标 size=99 + 归档 mtime）**：")
    rep.code(setattr_req_a)
    rep.add(f"**响应 HTTP {st}**（NFS 级错误信封）关键字段：")
    rep.code({k: ra.get(k) for k in ("ok", "procedure", "status", "status_name", "error", "preserved", "next_action")})
    rep.add("NOT_SYNC 详情中的当前属性：\n")
    rep.add(md_table(["属性", "值", "附加"], attr_rows(ra.get("current_attributes", {}))))
    rep.check("A3 旧 ctime 条件返回 NFS3ERR_NOT_SYNC(10002)",
              st == 200 and ra.get("ok") is False and ra.get("status") == NFS3ERR_NOT_SYNC,
              f"HTTP {st}, status={ra.get('status')} {ra.get('status_name', '')}")
    rep.check("A4 拒绝详情标记 preserved 并回带当前实际属性",
              ra.get("preserved") is True and ra.get("current_attributes", {}).get("size") == 200,
              f"current size={ra.get('current_attributes', {}).get('size')}")

    lk_a = lookup(cli, "sa-guard.txt")
    body_a = read_all(cli, fh_g)
    rep.check("A5 拒绝后文件保留：大小仍 200", lk_a["attributes"]["size"] == 200,
              f"实际 {lk_a['attributes']['size']}")
    rep.check("A6 拒绝后正文是等长覆盖后的 g1（逐字节）", body_a == g1.encode("utf-8"),
              f"READ {len(body_a)}B，首 32B={body_a[:32]!r}")
    rep.check("A7 拒绝后 mtime 仍是覆盖写入时的值，归档 mtime 未生效",
              lk_a["attributes"]["mtime"]["seconds"] == mt_after_write["seconds"]
              and lk_a["attributes"]["mtime"]["nanoseconds"] == mt_after_write["nanoseconds"]
              and lk_a["attributes"]["mtime"]["seconds"] != FIXED_MTIME["seconds"],
              f"当前 mtime={time_str(lk_a['attributes']['mtime'])}")
    remove_quiet(cli, "sa-guard.txt")

    # ============================ B. 成功缩短（前缀保留） ============================
    rep.add("\n---\n\n## 用例 B · 成功缩短：截短保留前缀，原句柄照常可用\n")
    shrink_body = ("SHRINK-缩短保留前缀-".encode("utf-8") + b"P" * 260)  # 21? 10+9? compute below
    shrink_text = shrink_body.decode("utf-8")
    sb = shrink_text.encode("utf-8")
    st, cre = cli.call("POST", "/api/ops/create", {"name": "sa-shrink.txt", "content": shrink_text})
    rep.check("B0 创建 sa-shrink.txt", cre.get("ok") is True, f"原始 {len(sb)}B / HTTP {st}")
    lk_b = lookup(cli, "sa-shrink.txt")
    fh_b = lk_b["fh"]
    ct_b = lk_b["attributes"]["ctime"]
    old_size_b = lk_b["attributes"]["size"]
    new_size_b = 128
    req_b = {
        "fh": fh_b,
        "guard_ctime": {"seconds": ct_b["seconds"], "nanoseconds": ct_b["nanoseconds"]},
        "size": new_size_b,
        "mtime": {"seconds": 1700000222, "nanoseconds": 222333444},
        "staging_quota_bytes": 1024 * 1024,
    }
    st, rb = cli.call("POST", "/api/nfs/setattr", req_b)
    rep.add("SETATTR 请求：")
    rep.code(req_b)
    rep.add("响应摘要：")
    rep.code({k: rb.get(k) for k in ("ok", "status", "status_name", "message", "verification", "size_change", "staging", "rolled_back")})
    rep.check("B1 缩短 SETATTR 成功（status=0，size/mtime 核对通过）",
              rb.get("ok") is True and rb.get("status") == 0
              and rb.get("verification", {}).get("size_verified") is True
              and rb.get("verification", {}).get("mtime_verified") is True,
              rb.get("message", ""))
    rep.add("\n操作前后实际属性对照：\n")
    rep.add(pair_attr_table(rb.get("before_attributes"), rb.get("after_attributes")))
    body_b = read_all(cli, fh_b)
    rep.check("B2 原句柄 READ 到的正文 == 原正文前 128 字节（前缀保留）",
              body_b == sb[:new_size_b] and len(body_b) == new_size_b,
              f"READ {len(body_b)}B；前缀核对={body_b == sb[:new_size_b]}")
    lk_b2 = lookup(cli, "sa-shrink.txt")
    rep.check("B3 LOOKUP 同句柄/同 inode，size=128，mtime 秒+纳秒精确",
              lk_b2["fh"] == fh_b and lk_b2["attributes"]["fileid"] == lk_b["attributes"]["fileid"]
              and lk_b2["attributes"]["size"] == new_size_b
              and lk_b2["attributes"]["mtime"]["seconds"] == 1700000222
              and lk_b2["attributes"]["mtime"]["nanoseconds"] == 222333444,
              f"mtime={time_str(lk_b2['attributes']['mtime'])}")
    rep.check("B4 暂存峰值=操作前长度且会话已释放",
              rb.get("staging", {}).get("peak_bytes") == old_size_b
              and rb.get("staging", {}).get("released") is True,
              json.dumps(rb.get("staging"), ensure_ascii=False))
    remove_quiet(cli, "sa-shrink.txt")

    # ============================ C. 缩短后 mtime 失败 -> 回滚 ============================
    rep.add("\n---\n\n## 用例 C · 缩短后模拟设置 mtime 失败，必须恢复大小/正文/mtime\n")
    roll_text = "SA-ROLL-原始正文-marker-" + "回" * 40
    roll_bytes = roll_text.encode("utf-8")
    st, cre = cli.call("POST", "/api/ops/create", {"name": "sa-roll.txt", "content": roll_text})
    rep.check("C0 创建 sa-roll.txt（含中文，UTF-8）", cre.get("ok") is True,
              f"正文 {len(roll_bytes)}B / HTTP {st}")
    lk_c = lookup(cli, "sa-roll.txt")
    fh_c = lk_c["fh"]
    ct_c = lk_c["attributes"]["ctime"]
    size_c0 = lk_c["attributes"]["size"]
    mt_c0 = lk_c["attributes"]["mtime"]
    short_c = size_c0 - 63
    req_c = {
        "fh": fh_c,
        "guard_ctime": {"seconds": ct_c["seconds"], "nanoseconds": ct_c["nanoseconds"]},
        "size": short_c,
        "mtime": ROLLBACK_MTIME,
        "fail_mtime": True,
        "staging_quota_bytes": 1024 * 1024,
    }
    st, rc = cli.call("POST", "/api/nfs/setattr", req_c)
    rep.add("SETATTR 请求（fail_mtime=true 注入）：")
    rep.code(req_c)
    rep.add(f"**响应 HTTP {st}**：")
    rep.code({k: rc.get(k) for k in ("ok", "status", "status_name", "error", "rolled_back",
                                     "injected_failure", "rollback_verify", "staging")})
    rep.check("C1 注入故障返回 NFS3ERR_IO(5) 且 rolled_back=true",
              rc.get("ok") is False and rc.get("status") == NFS3ERR_IO and rc.get("rolled_back") is True,
              f"status={rc.get('status')} {rc.get('status_name', '')}")
    rv = rc.get("rollback_verify", {})
    rep.check("C2 回包内回滚核对：size_match / content_match / mtime_match 全部 true",
              rv.get("size_match") is True and rv.get("content_match") is True and rv.get("mtime_match") is True,
              json.dumps(rv, ensure_ascii=False))
    rep.add("\n回滚回包附带的操作前后实际属性（应逐项恢复一致）：\n")
    rep.add(pair_attr_table(rc.get("before_attributes"), rc.get("after_attributes")))
    lk_c2 = lookup(cli, "sa-roll.txt")
    body_c = read_all(cli, fh_c)
    rep.check("C3 磁盘/API 复核：大小恢复为操作开始", lk_c2["attributes"]["size"] == size_c0,
              f"实际 {lk_c2['attributes']['size']} == {size_c0}")
    rep.check("C4 正文逐字节恢复（含中文 UTF-8）", body_c == roll_bytes,
              f"READ {len(body_c)}B vs 原始 {len(roll_bytes)}B")
    rep.check("C5 mtime 秒+纳秒恢复为操作开始值",
              lk_c2["attributes"]["mtime"]["seconds"] == mt_c0["seconds"]
              and lk_c2["attributes"]["mtime"]["nanoseconds"] == mt_c0["nanoseconds"],
              f"恢复后 {time_str(lk_c2['attributes']['mtime'])} vs 开始 {time_str(mt_c0)}")
    rep.check("C6 原句柄不变且 READ 正常", lk_c2["fh"] == fh_c and body_c == roll_bytes)
    rep.check("C7 暂存峰值=原始大小且已释放",
              rc.get("staging", {}).get("peak_bytes") == size_c0 and rc.get("staging", {}).get("released") is True,
              json.dumps(rc.get("staging"), ensure_ascii=False))
    _, state = cli.call("GET", "/api/state")
    rep.check("C8 /api/state 显示暂存目录无残留临时文件",
              state.get("staging", {}).get("disk_temp_files") == 0,
              json.dumps(state.get("staging"), ensure_ascii=False))
    remove_quiet(cli, "sa-roll.txt")

    # ============================ D. 扩长 -> 零填充 ============================
    rep.add("\n---\n\n## 用例 D · 扩长成功：前缀保留，扩长部分读为零，原句柄可用\n")
    ext_text = "SA-EXT-扩长前缀-0123456789"
    ext_bytes = ext_text.encode("utf-8")
    p_ext = len(ext_bytes)
    new_ext = p_ext + 32
    st, cre = cli.call("POST", "/api/ops/create", {"name": "sa-ext.txt", "content": ext_text})
    rep.check("D0 创建 sa-ext.txt（前缀 %d UTF-8 字节）" % p_ext, cre.get("ok") is True, f"HTTP {st}")
    lk_d = lookup(cli, "sa-ext.txt")
    fh_d = lk_d["fh"]
    ct_d = lk_d["attributes"]["ctime"]
    req_d = {
        "fh": fh_d,
        "guard_ctime": {"seconds": ct_d["seconds"], "nanoseconds": ct_d["nanoseconds"]},
        "size": new_ext,
        "mtime": EXT_MTIME,
        "staging_quota_bytes": 1024 * 1024,
    }
    st, rd = cli.call("POST", "/api/nfs/setattr", req_d)
    rep.add("SETATTR 请求：")
    rep.code(req_d)
    rep.add("响应摘要：")
    rep.code({k: rd.get(k) for k in ("ok", "status", "status_name", "message", "verification", "size_change", "staging")})
    rep.check("D1 扩长 SETATTR 成功且核对通过",
              rd.get("ok") is True and rd.get("status") == 0
              and rd.get("verification", {}).get("size_verified") is True
              and rd.get("verification", {}).get("mtime_verified") is True,
              rd.get("message", ""))
    body_d = read_all(cli, fh_d, count=new_ext + 16)
    expected_d = ext_bytes + b"\x00" * 32
    rep.check("D2 原句柄 READ：前缀逐字节保留 + 扩长 32 字节全 0",
              body_d[:new_ext] == expected_d and len(body_d) >= new_ext,
              f"READ {len(body_d)}B；扩展段 hex={body_d[p_ext:new_ext].hex()}")
    lk_d2 = lookup(cli, "sa-ext.txt")
    rep.check("D3 LOOKUP 同句柄/同 inode，size=%d，mtime 精确" % new_ext,
              lk_d2["fh"] == fh_d and lk_d2["attributes"]["fileid"] == lk_d["attributes"]["fileid"]
              and lk_d2["attributes"]["size"] == new_ext
              and lk_d2["attributes"]["mtime"]["seconds"] == EXT_MTIME["seconds"]
              and lk_d2["attributes"]["mtime"]["nanoseconds"] == EXT_MTIME["nanoseconds"],
              f"mtime={time_str(lk_d2['attributes']['mtime'])}")
    rep.add("\n操作前后实际属性对照：\n")
    rep.add(pair_attr_table(rd.get("before_attributes"), rd.get("after_attributes")))
    remove_quiet(cli, "sa-ext.txt")

    # ============================ E. 额度不足提前拒绝 ============================
    rep.add("\n---\n\n## 用例 E · 暂存额度不足：提前拒绝，文件不动\n")
    quota_body = "Q" * (200 * 1024)
    st, cre = cli.call("POST", "/api/ops/create", {"name": "sa-quota.txt", "content": quota_body})
    rep.check("E0 创建 200KiB sa-quota.txt", cre.get("ok") is True, f"HTTP {st}")
    lk_e = lookup(cli, "sa-quota.txt")
    ct_e = lk_e["attributes"]["ctime"]
    mt_e0 = lk_e["attributes"]["mtime"]
    req_e = {
        "fh": lk_e["fh"],
        "guard_ctime": {"seconds": ct_e["seconds"], "nanoseconds": ct_e["nanoseconds"]},
        "size": 10,
        "mtime": {"seconds": 1, "nanoseconds": 1},
        "staging_quota_bytes": 1024,  # 1 KiB < 整文备份需求 200 KiB
    }
    st, re = cli.call("POST", "/api/nfs/setattr", req_e)
    rep.add("SETATTR 请求（额度 1024 B）：")
    rep.code(req_e)
    rep.add(f"响应 HTTP {st}：")
    rep.code(re)
    rep.check("E1 额度不足返回 HTTP 413 且 nfs_status=NFS3ERR_NOSPC(28)",
              st == 413 and re.get("nfs_status") == NFS3ERR_NOSPC,
              f"HTTP {st}, nfs_status={re.get('nfs_status')}")
    lk_e2 = lookup(cli, "sa-quota.txt")
    rep.check("E2 拒绝后文件仍为 200KiB 且 mtime 未变",
              lk_e2["attributes"]["size"] == 200 * 1024
              and lk_e2["attributes"]["mtime"]["seconds"] == mt_e0["seconds"]
              and lk_e2["attributes"]["mtime"]["nanoseconds"] == mt_e0["nanoseconds"],
              f"size={lk_e2['attributes']['size']}, mtime={time_str(lk_e2['attributes']['mtime'])}")
    _, state2 = cli.call("GET", "/api/state")
    rep.check("E3 拒绝路径未产生暂存残留", state2.get("staging", {}).get("disk_temp_files") == 0,
              json.dumps(state2.get("staging"), ensure_ascii=False))
    remove_quiet(cli, "sa-quota.txt")

    # ============================ F. 暂存落盘与合计记账 ============================
    rep.add("\n---\n\n## 用例 F · 暂存超过内存阈值时落盘，峰值按内存+磁盘合计\n")
    spill_size = 120 * 1024  # 120 KiB > 默认落盘阈值 64 KiB
    spill_content = "S" * spill_size
    st, cre = cli.call("POST", "/api/ops/create", {"name": "sa-spill.txt", "content": spill_content})
    rep.check("F0 创建 120KiB sa-spill.txt（超过 64KiB 内存驻留阈值）", cre.get("ok") is True, f"HTTP {st}")
    lk_f = lookup(cli, "sa-spill.txt")
    ct_f = lk_f["attributes"]["ctime"]
    req_f = {
        "fh": lk_f["fh"],
        "guard_ctime": {"seconds": ct_f["seconds"], "nanoseconds": ct_f["nanoseconds"]},
        "size": 1024,
        "mtime": {"seconds": 1700000333, "nanoseconds": 333444555},
        "staging_quota_bytes": 4 * 1024 * 1024,
    }
    st, rf = cli.call("POST", "/api/nfs/setattr", req_f)
    sf = rf.get("staging", {})
    rep.add("SETATTR 请求（120KiB 整文备份，额度 4MiB）响应中的暂存记账：")
    rep.code({k: rf.get(k) for k in ("ok", "status", "message")})
    rep.code(sf)
    rep.check("F1 120KiB 备份触发磁盘暂存（spilled_to_disk=true）",
              rf.get("ok") is True and sf.get("spilled_to_disk") is True,
              json.dumps(sf, ensure_ascii=False))
    rep.check("F2 峰值合计=120KiB，且全部计入磁盘（peak_disk=120KiB，peak_memory=0）",
              sf.get("peak_bytes") == spill_size
              and sf.get("peak_disk_bytes") == spill_size
              and sf.get("peak_memory_bytes") == 0,
              f"peak={sf.get('peak_bytes')} mem={sf.get('peak_memory_bytes')} disk={sf.get('peak_disk_bytes')}")
    rep.check("F3 操作结束暂存会话 released=true", sf.get("released") is True)
    lk_f2 = lookup(cli, "sa-spill.txt")
    body_f = read_all(cli, lk_f["fh"], count=2048)
    rep.check("F4 缩短到 1024B 后前缀保留（1024 个 S）",
              lk_f2["attributes"]["size"] == 1024 and body_f[:1024] == b"S" * 1024,
              f"size={lk_f2['attributes']['size']}")
    _, state_f = cli.call("GET", "/api/state")
    rep.check("F5 释放后 staging 目录无残留临时文件（disk_temp_files=0）",
              state_f.get("staging", {}).get("disk_temp_files") == 0
              and state_f.get("staging", {}).get("disk_bytes_now") == 0,
              json.dumps(state_f.get("staging"), ensure_ascii=False))
    remove_quiet(cli, "sa-spill.txt")

    # ============================ G. 并发原子性 ============================
    if not args.no_concurrency:
        run_concurrency_probe(cli, rep)
    else:
        rep.add("\n---\n\n## 用例 G · 并发原子性探测（已按 --no-concurrency 跳过）\n")

    # 清理兜底
    for n in SELFTEST_FILES:
        remove_quiet(cli, n)

    # ============================ 总结论 ============================
    rep.add("\n---\n\n## 结论汇总\n")
    rep.add("本次 SETATTR 自测覆盖题目点名的三个分支与两项工程约束：\n")
    rep.add("1. **等长覆盖后的拒绝**：LOOKUP 所见 ctime 作为守卫；200B→200B 同长改写后，"
            "旧条件收到 `NFS3ERR_NOT_SYNC(10002)`，响应回带当前属性，文件正文/大小/mtime 全部保留；")
    rep.add("2. **缩短后失败**：`fail_mtime` 注入在长度调整后、mtime 设置前触发故障，"
            "引擎用操作前整文暂存备份回滚，回包 `rollback_verify` 与独立 LOOKUP/READ 双重确认 "
            "大小、逐字节正文、秒+纳秒 mtime 恢复；")
    rep.add("3. **扩长**：新长度生效，原前缀逐字节保留，新增 32 字节 READ 全零，原句柄与 LOOKUP 不变；")
    rep.add("4. 成功缩短同样验证前缀保留与 mtime 纳秒精度；暂存按内存+磁盘合计记账、"
            "峰值回包展示、操作结束释放；额度不足在改动前以 413/`NFS3ERR_NOSPC(28)` 拒绝；"
            "用例 F 另以 120KiB 备份（超过 64KiB 阈值）验证落盘路径：`spilled_to_disk=true`、"
            "峰值全部计入磁盘且结束后临时文件清零；")
    rep.add("5. 并发探测（用例 G）中 READ/LOOKUP 只可能观察到已提交的完整 (size,mtime) 状态，"
            "看不到长度与时间只改其一的中间状态（全部改动在引擎单锁临界区内）。\n")
    if rep.failures:
        rep.add(f"**存在 {len(rep.failures)} 项断言失败：{', '.join(rep.failures)}**")
        verdict = False
    else:
        rep.add(f"**全部 {rep.pass_count} 项断言通过，退出码 0。**")
        verdict = True

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(rep.lines) + "\n", encoding="utf-8")

    print("=" * 72)
    print(f"SETATTR 报告已写入: {out}")
    print(f"通过断言: {rep.pass_count}；失败: {len(rep.failures)}")
    if rep.failures:
        print("FAILED CHECKS:")
        for f in rep.failures:
            print("  -", f)
        return 1
    print("SETATTR ALL CHECKS PASSED")
    return 0 if verdict else 1


if __name__ == "__main__":
    sys.exit(main())
