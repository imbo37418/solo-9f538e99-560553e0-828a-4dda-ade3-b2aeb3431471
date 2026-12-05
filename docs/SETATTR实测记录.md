# NFSv3 SETATTR 归档修正演练 · 实测记录

- 运行时间：2026-12-05 22:22:48 +0000
- 服务地址：`http://127.0.0.1:8000`（health: nfs-readdirplus-drill, dir_version=1）
- Python：3.11.2（Linux-7.0.0-44-generic-x86_64-with-glibc2.36）
- 服务器导出目录：`/tmp/nfs-final3/export`；状态目录：`/tmp/nfs-final3/state`
- SETATTR 状态码映射：NFS3ERR_NOT_SYNC=`10002`（RFC 1813 = 10002）
- 暂存默认额度：`1048576` B；落盘阈值：`65536` B；额度上限：`67108864` B
- 时间格式：nfstime3 `{seconds(uint32), nanoseconds(0..999999999)}`，与网页/脚本一致
- 本次运行环境说明：交付最终核对（代码定稿后）：沙箱无 Docker 守护进程/CLI（无 docker 二进制、无 /var/run/docker.sock、GitHub 下载受限），未实际执行 docker compose up；以 /tmp/pylibs 的 Flask 3.1.3 + gunicorn 27.0.1 按 Dockerfile CMD 同形（-w 1 --threads 4 --worker-class gthread，PYTHONDONTWRITEBYTECODE=1）运行 wsgi:app，导出目录 /tmp/nfs-final3/export（全新播种 a/b/c/d，dir_version=1）；docker-compose.yml 经 PyYAML 解析与字段断言通过，docker/entrypoint.sh 经 sh -n 与 dash -n；app.js 经 node --check 与 jsdom 17/17 交互断言。本脚本零第三方依赖。

---

## 用例 A · 查询后等长覆盖，旧 ctime 守卫必须 NFS3ERR_NOT_SYNC

- ✅ 通过 **A0 两版正文均为 200 字节（等长覆盖前提）** — g0=200B g1=200B
- ✅ 通过 **A1 创建 sa-guard.txt** — HTTP 200

**LOOKUP（变异前）** 句柄与 ctime：

| 属性 | 值 | 附加 |
| --- | --- | --- |
| type | NF3REG | 1 |
| size(B) | 200 |  |
| mode | 0644 | 420 |
| mtime | 1796509368.824180180 |  |
| ctime | 1796509368.824180180 |  |
| fileid/inode | 28576994 |  |

- fh：`4e46533353494d3100000000000000450000000001b40ce2`
- 守卫 ctime：`1796509368.824180180`
- ✅ 通过 **A2 等长覆盖写入成功（长度不变、内容变化）** — HTTP 200, size=200

**SETATTR 请求（携带 LOOKUP 所见旧 ctime，目标 size=99 + 归档 mtime）**：
```json
{
  "fh": "4e46533353494d3100000000000000450000000001b40ce2",
  "guard_ctime": {
    "seconds": 1796509368,
    "nanoseconds": 824180180
  },
  "size": 99,
  "mtime": {
    "seconds": 1700000000,
    "nanoseconds": 111222333
  },
  "staging_quota_bytes": 1048576
}
```
**响应 HTTP 200**（NFS 级错误信封）关键字段：
```json
{
  "ok": false,
  "procedure": "SETATTR",
  "status": 10002,
  "status_name": "NFS3ERR_NOT_SYNC",
  "error": "ctime 守卫不匹配（NFS3ERR_NOT_SYNC=10002）：LOOKUP 所见 ctime=1796509368.824180180，但 sa-guard.txt 当前 ctime=1796509368.827939532。查询后文件已被修改（任何内容/属性写入都会推进 ctime，包括等长覆盖）；本次 SETATTR 未执行任何写操作，当前文件完整保留。",
  "preserved": true,
  "next_action": "重新 LOOKUP 取得最新句柄/ctime/属性后，再带新 ctime 发起 SETATTR"
}
```
NOT_SYNC 详情中的当前属性：

| 属性 | 值 | 附加 |
| --- | --- | --- |
| type | NF3REG | 1 |
| size(B) | 200 |  |
| mode | 0644 | 420 |
| mtime | 1796509368.827939532 |  |
| ctime | 1796509368.827939532 |  |
| fileid/inode | 28576994 |  |
- ✅ 通过 **A3 旧 ctime 条件返回 NFS3ERR_NOT_SYNC(10002)** — HTTP 200, status=10002 NFS3ERR_NOT_SYNC
- ✅ 通过 **A4 拒绝详情标记 preserved 并回带当前实际属性** — current size=200
- ✅ 通过 **A5 拒绝后文件保留：大小仍 200** — 实际 200
- ✅ 通过 **A6 拒绝后正文是等长覆盖后的 g1（逐字节）** — READ 200B，首 32B=b'SA-GUARD-OVERWRITE-xxxxxxxxxxxxx'
- ✅ 通过 **A7 拒绝后 mtime 仍是覆盖写入时的值，归档 mtime 未生效** — 当前 mtime=1796509368.827939532

---

## 用例 B · 成功缩短：截短保留前缀，原句柄照常可用

- ✅ 通过 **B0 创建 sa-shrink.txt** — 原始 286B / HTTP 200
SETATTR 请求：
```json
{
  "fh": "4e46533353494d3100000000000000450000000001b40ce2",
  "guard_ctime": {
    "seconds": 1796509368,
    "nanoseconds": 839228430
  },
  "size": 128,
  "mtime": {
    "seconds": 1700000222,
    "nanoseconds": 222333444
  },
  "staging_quota_bytes": 1048576
}
```
响应摘要：
```json
{
  "ok": true,
  "status": 0,
  "status_name": "NFS3_OK",
  "message": "已按 ctime 守卫完成 SETATTR：sa-shrink.txt 长度 286->128，mtime 已设为 1700000222.222333444；同 inode 原句柄继续可用；暂存峰值 286B 已释放",
  "verification": {
    "mtime_verified": true,
    "size_verified": true
  },
  "size_change": {
    "after": 128,
    "before": 286,
    "delta": -158,
    "extension_zero_bytes": 0,
    "prefix_preserved_bytes": 128,
    "shortened": true
  },
  "staging": {
    "accounting": "内存缓冲 + 磁盘临时文件字节数合计；peak_* 为操作期间高水位",
    "blobs": 1,
    "disk_bytes_now": 0,
    "memory_bytes_now": 0,
    "peak_bytes": 286,
    "peak_disk_bytes": 0,
    "peak_memory_bytes": 286,
    "quota_bytes": 1048576,
    "released": true,
    "spilled_to_disk": false,
    "used_bytes_now": 0
  },
  "rolled_back": false
}
```
- ✅ 通过 **B1 缩短 SETATTR 成功（status=0，size/mtime 核对通过）** — 已按 ctime 守卫完成 SETATTR：sa-shrink.txt 长度 286->128，mtime 已设为 1700000222.222333444；同 inode 原句柄继续可用；暂存峰值 286B 已释放

操作前后实际属性对照：

| 属性 | 操作开始（实际） | 操作结束（实际） |
| --- | --- | --- |
| 类型 | NF3REG(1) | NF3REG(1) |
| 字节长度 size | 286 | 128 |
| 权限 mode | 0644 | 0644 |
| mtime（秒.纳秒） | 1796509368.839228430 | 1700000222.222333444 |
| ctime（秒.纳秒） | 1796509368.839228430 | 1796509368.842130244 |
| fileid / inode | 28576994 | 28576994 |
- ✅ 通过 **B2 原句柄 READ 到的正文 == 原正文前 128 字节（前缀保留）** — READ 128B；前缀核对=True
- ✅ 通过 **B3 LOOKUP 同句柄/同 inode，size=128，mtime 秒+纳秒精确** — mtime=1700000222.222333444
- ✅ 通过 **B4 暂存峰值=操作前长度且会话已释放** — {"accounting": "内存缓冲 + 磁盘临时文件字节数合计；peak_* 为操作期间高水位", "blobs": 1, "disk_bytes_now": 0, "memory_bytes_now": 0, "peak_bytes": 286, "peak_disk_bytes": 0, "peak_memory_bytes": 286, "quota_bytes": 1048576, "released": true, "spilled_to_disk": false, "used_bytes_now": 0}

---

## 用例 C · 缩短后模拟设置 mtime 失败，必须恢复大小/正文/mtime

- ✅ 通过 **C0 创建 sa-roll.txt（含中文，UTF-8）** — 正文 148B / HTTP 200
SETATTR 请求（fail_mtime=true 注入）：
```json
{
  "fh": "4e46533353494d3100000000000000450000000001b40ce2",
  "guard_ctime": {
    "seconds": 1796509368,
    "nanoseconds": 852292855
  },
  "size": 85,
  "mtime": {
    "seconds": 1699999000,
    "nanoseconds": 987654321
  },
  "fail_mtime": true,
  "staging_quota_bytes": 1048576
}
```
**响应 HTTP 200**：
```json
{
  "ok": false,
  "status": 5,
  "status_name": "NFS3ERR_IO",
  "error": "SETATTR 失败（注入故障：长度已调整为 85 字节，但设置 mtime=1699999000.987654321 的操作失败）。已执行回滚：sa-roll.txt 的大小、正文、mtime 均恢复到本次操作开始时的值；原句柄仍指向同一 inode。",
  "rolled_back": true,
  "injected_failure": "set-mtime",
  "rollback_verify": {
    "content_match": true,
    "expected_mtime_nanoseconds": 852292855,
    "expected_mtime_seconds": 1796509368,
    "expected_size": 148,
    "mtime_match": true,
    "mtime_nanoseconds": 852292855,
    "mtime_seconds": 1796509368,
    "size": 148,
    "size_match": true
  },
  "staging": {
    "accounting": "内存缓冲 + 磁盘临时文件字节数合计；peak_* 为操作期间高水位",
    "blobs": 1,
    "disk_bytes_now": 0,
    "memory_bytes_now": 0,
    "peak_bytes": 148,
    "peak_disk_bytes": 0,
    "peak_memory_bytes": 148,
    "quota_bytes": 1048576,
    "released": true,
    "spilled_to_disk": false,
    "used_bytes_now": 0
  }
}
```
- ✅ 通过 **C1 注入故障返回 NFS3ERR_IO(5) 且 rolled_back=true** — status=5 NFS3ERR_IO
- ✅ 通过 **C2 回包内回滚核对：size_match / content_match / mtime_match 全部 true** — {"content_match": true, "expected_mtime_nanoseconds": 852292855, "expected_mtime_seconds": 1796509368, "expected_size": 148, "mtime_match": true, "mtime_nanoseconds": 852292855, "mtime_seconds": 1796509368, "size": 148, "size_match": true}

回滚回包附带的操作前后实际属性（应逐项恢复一致）：

| 属性 | 操作开始（实际） | 操作结束（实际） |
| --- | --- | --- |
| 类型 | NF3REG(1) | NF3REG(1) |
| 字节长度 size | 148 | 148 |
| 权限 mode | 0644 | 0644 |
| mtime（秒.纳秒） | 1796509368.852292855 | 1796509368.852292855 |
| ctime（秒.纳秒） | 1796509368.852292855 | 1796509368.857131154 |
| fileid / inode | 28576994 | 28576994 |
- ✅ 通过 **C3 磁盘/API 复核：大小恢复为操作开始** — 实际 148 == 148
- ✅ 通过 **C4 正文逐字节恢复（含中文 UTF-8）** — READ 148B vs 原始 148B
- ✅ 通过 **C5 mtime 秒+纳秒恢复为操作开始值** — 恢复后 1796509368.852292855 vs 开始 1796509368.852292855
- ✅ 通过 **C6 原句柄不变且 READ 正常**
- ✅ 通过 **C7 暂存峰值=原始大小且已释放** — {"accounting": "内存缓冲 + 磁盘临时文件字节数合计；peak_* 为操作期间高水位", "blobs": 1, "disk_bytes_now": 0, "memory_bytes_now": 0, "peak_bytes": 148, "peak_disk_bytes": 0, "peak_memory_bytes": 148, "quota_bytes": 1048576, "released": true, "spilled_to_disk": false, "used_bytes_now": 0}
- ✅ 通过 **C8 /api/state 显示暂存目录无残留临时文件** — {"disk_bytes_now": 0, "disk_temp_files": 0, "last_peak_bytes": 286, "last_quota_bytes": 1048576, "last_spilled_to_disk": false, "quota_default_bytes": 1048576, "spill_threshold_bytes": 65536, "staging_dir": "/tmp/nfs-final3/state/staging"}

---

## 用例 D · 扩长成功：前缀保留，扩长部分读为零，原句柄可用

- ✅ 通过 **D0 创建 sa-ext.txt（前缀 30 UTF-8 字节）** — HTTP 200
SETATTR 请求：
```json
{
  "fh": "4e46533353494d3100000000000000450000000001b40ce2",
  "guard_ctime": {
    "seconds": 1796509368,
    "nanoseconds": 866873073
  },
  "size": 62,
  "mtime": {
    "seconds": 1700000123,
    "nanoseconds": 456789012
  },
  "staging_quota_bytes": 1048576
}
```
响应摘要：
```json
{
  "ok": true,
  "status": 0,
  "status_name": "NFS3_OK",
  "message": "已按 ctime 守卫完成 SETATTR：sa-ext.txt 长度 30->62，mtime 已设为 1700000123.456789012；同 inode 原句柄继续可用；暂存峰值 30B 已释放",
  "verification": {
    "mtime_verified": true,
    "size_verified": true
  },
  "size_change": {
    "after": 62,
    "before": 30,
    "delta": 32,
    "extension_zero_bytes": 32,
    "prefix_preserved_bytes": 30,
    "shortened": false
  },
  "staging": {
    "accounting": "内存缓冲 + 磁盘临时文件字节数合计；peak_* 为操作期间高水位",
    "blobs": 1,
    "disk_bytes_now": 0,
    "memory_bytes_now": 0,
    "peak_bytes": 30,
    "peak_disk_bytes": 0,
    "peak_memory_bytes": 30,
    "quota_bytes": 1048576,
    "released": true,
    "spilled_to_disk": false,
    "used_bytes_now": 0
  }
}
```
- ✅ 通过 **D1 扩长 SETATTR 成功且核对通过** — 已按 ctime 守卫完成 SETATTR：sa-ext.txt 长度 30->62，mtime 已设为 1700000123.456789012；同 inode 原句柄继续可用；暂存峰值 30B 已释放
- ✅ 通过 **D2 原句柄 READ：前缀逐字节保留 + 扩长 32 字节全 0** — READ 62B；扩展段 hex=0000000000000000000000000000000000000000000000000000000000000000
- ✅ 通过 **D3 LOOKUP 同句柄/同 inode，size=62，mtime 精确** — mtime=1700000123.456789012

操作前后实际属性对照：

| 属性 | 操作开始（实际） | 操作结束（实际） |
| --- | --- | --- |
| 类型 | NF3REG(1) | NF3REG(1) |
| 字节长度 size | 30 | 62 |
| 权限 mode | 0644 | 0644 |
| mtime（秒.纳秒） | 1796509368.866873073 | 1700000123.456789012 |
| ctime（秒.纳秒） | 1796509368.866873073 | 1796509368.869131883 |
| fileid / inode | 28576994 | 28576994 |

---

## 用例 E · 暂存额度不足：提前拒绝，文件不动

- ✅ 通过 **E0 创建 200KiB sa-quota.txt** — HTTP 200
SETATTR 请求（额度 1024 B）：
```json
{
  "fh": "4e46533353494d3100000000000000450000000001b40ce2",
  "guard_ctime": {
    "seconds": 1796509368,
    "nanoseconds": 878834440
  },
  "size": 10,
  "mtime": {
    "seconds": 1,
    "nanoseconds": 1
  },
  "staging_quota_bytes": 1024
}
```
响应 HTTP 413：
```json
{
  "error": "额外暂存正文额度不足：本次需要 204800 字节，额度上限 1024 字节（当前已占用 0 字节，内存与磁盘合计）；操作在修改文件前已拒绝",
  "http_status": 413,
  "nfs_status": 28,
  "ok": false,
  "procedure": "SETATTR"
}
```
- ✅ 通过 **E1 额度不足返回 HTTP 413 且 nfs_status=NFS3ERR_NOSPC(28)** — HTTP 413, nfs_status=28
- ✅ 通过 **E2 拒绝后文件仍为 200KiB 且 mtime 未变** — size=204800, mtime=1796509368.878834440
- ✅ 通过 **E3 拒绝路径未产生暂存残留** — {"disk_bytes_now": 0, "disk_temp_files": 0, "last_peak_bytes": 286, "last_quota_bytes": 1024, "last_spilled_to_disk": false, "quota_default_bytes": 1048576, "spill_threshold_bytes": 65536, "staging_dir": "/tmp/nfs-final3/state/staging"}

---

## 用例 F · 暂存超过内存阈值时落盘，峰值按内存+磁盘合计

- ✅ 通过 **F0 创建 120KiB sa-spill.txt（超过 64KiB 内存驻留阈值）** — HTTP 200
SETATTR 请求（120KiB 整文备份，额度 4MiB）响应中的暂存记账：
```json
{
  "ok": true,
  "status": 0,
  "message": "已按 ctime 守卫完成 SETATTR：sa-spill.txt 长度 122880->1024，mtime 已设为 1700000333.333444555；同 inode 原句柄继续可用；暂存峰值 122880B 已释放"
}
```
```json
{
  "accounting": "内存缓冲 + 磁盘临时文件字节数合计；peak_* 为操作期间高水位",
  "blobs": 1,
  "disk_bytes_now": 0,
  "memory_bytes_now": 0,
  "peak_bytes": 122880,
  "peak_disk_bytes": 122880,
  "peak_memory_bytes": 0,
  "quota_bytes": 4194304,
  "released": true,
  "spilled_to_disk": true,
  "used_bytes_now": 0
}
```
- ✅ 通过 **F1 120KiB 备份触发磁盘暂存（spilled_to_disk=true）** — {"accounting": "内存缓冲 + 磁盘临时文件字节数合计；peak_* 为操作期间高水位", "blobs": 1, "disk_bytes_now": 0, "memory_bytes_now": 0, "peak_bytes": 122880, "peak_disk_bytes": 122880, "peak_memory_bytes": 0, "quota_bytes": 4194304, "released": true, "spilled_to_disk": true, "used_bytes_now": 0}
- ✅ 通过 **F2 峰值合计=120KiB，且全部计入磁盘（peak_disk=120KiB，peak_memory=0）** — peak=122880 mem=0 disk=122880
- ✅ 通过 **F3 操作结束暂存会话 released=true**
- ✅ 通过 **F4 缩短到 1024B 后前缀保留（1024 个 S）** — size=1024
- ✅ 通过 **F5 释放后 staging 目录无残留临时文件（disk_temp_files=0）** — {"disk_bytes_now": 0, "disk_temp_files": 0, "last_peak_bytes": 122880, "last_quota_bytes": 4194304, "last_spilled_to_disk": true, "quota_default_bytes": 1048576, "spill_threshold_bytes": 65536, "staging_dir": "/tmp/nfs-final3/state/staging"}

---

## 用例 G · 并发原子性探测（READ/LOOKUP 不得见到中间状态）

- ✅ 通过 **F0 准备 80000B 原子性探测文件** — HTTP 200
主线程连续 10 轮 SETATTR（每轮先重新 LOOKUP 取最新 ctime 守卫）：

| 轮次 | HTTP | 成功 | 目标 size | 目标 mtime(秒.纳秒) | NFS status |
| --- | --- | --- | --- | --- | --- |
| 1 | 200 | ✅ | 70000 | 1700000000.123456789 | 0 |
| 2 | 200 | ✅ | 69000 | 1700001000.246913578 | 0 |
| 3 | 200 | ✅ | 68000 | 1700002000.370370367 | 0 |
| 4 | 200 | ✅ | 67000 | 1700003000.493827156 | 0 |
| 5 | 200 | ✅ | 66000 | 1700004000.617283945 | 0 |
| 6 | 200 | ✅ | 65000 | 1700005000.740740734 | 0 |
| 7 | 200 | ✅ | 64000 | 1700006000.864197523 | 0 |
| 8 | 200 | ✅ | 63000 | 1700007000.987654312 | 0 |
| 9 | 200 | ✅ | 62000 | 1700008000.111111101 | 0 |
| 10 | 200 | ✅ | 61000 | 1700009000.234567890 | 0 |

并发读者共记录 **171** 次属性观测（LOOKUP 86 / READ 85），观测到 11 种 (size,mtime) 状态；已提交状态集合 11 种。

- ✅ 通过 **所有 READ/LOOKUP 观测到的 (size,mtime) 都属于某个已提交状态（无长度/时间只改其一的中间态）** — 越界观测 0 条；示例：[]
- ✅ 通过 **并发探测期间至少观测到 2 种以上状态（探测确实覆盖了变更窗口）** — 观测状态数=11

---

## 结论汇总

本次 SETATTR 自测覆盖题目点名的三个分支与两项工程约束：

1. **等长覆盖后的拒绝**：LOOKUP 所见 ctime 作为守卫；200B→200B 同长改写后，旧条件收到 `NFS3ERR_NOT_SYNC(10002)`，响应回带当前属性，文件正文/大小/mtime 全部保留；
2. **缩短后失败**：`fail_mtime` 注入在长度调整后、mtime 设置前触发故障，引擎用操作前整文暂存备份回滚，回包 `rollback_verify` 与独立 LOOKUP/READ 双重确认 大小、逐字节正文、秒+纳秒 mtime 恢复；
3. **扩长**：新长度生效，原前缀逐字节保留，新增 32 字节 READ 全零，原句柄与 LOOKUP 不变；
4. 成功缩短同样验证前缀保留与 mtime 纳秒精度；暂存按内存+磁盘合计记账、峰值回包展示、操作结束释放；额度不足在改动前以 413/`NFS3ERR_NOSPC(28)` 拒绝；用例 F 另以 120KiB 备份（超过 64KiB 阈值）验证落盘路径：`spilled_to_disk=true`、峰值全部计入磁盘且结束后临时文件清零；
5. 并发探测（用例 G）中 READ/LOOKUP 只可能观察到已提交的完整 (size,mtime) 状态，看不到长度与时间只改其一的中间状态（全部改动在引擎单锁临界区内）。

**全部 39 项断言通过，退出码 0。**
