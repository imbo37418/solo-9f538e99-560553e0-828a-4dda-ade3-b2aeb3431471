# NFSv3 READDIRPLUS 扫描 + SETATTR 归档修正 · Flask 本地演练

备份程序分批扫描共享目录时，目录可能在两页之间被改名、旧名被新文件占用；
备份恢复时还要按归档记录修正共享文件的长度与 mtime，而其他客户端可能刚写过文件、
临时空间也有限。本项目用一个 Flask 网页 + JSON API，把 NFSv3
`READDIRPLUS` / `LOOKUP` / `READ` / **`SETATTR`** 的关键语义做成可复现的本地演练：

- 样例目录固定为 **`a`、`b`、`c`、`d`** 四个文件，网页按**文件名字典序**、
  **每页 2 条**列出文件名与不透明句柄（fileid = inode，fh 编码 dev+ino）；
- 分页严格使用**成对的 `cookie` 与 `cookieverf`** 续读（首页 cookie=0 + 零 verifier）；
- 网页可执行 `b → 0-b` 改名、在旧名 `b` 上新建不同正文的文件；
- 随后用旧游标续读，可观察到两种 NFS 语义分支：
  - **strict（严格代际，默认）**：cookieverf 绑定目录代际，目录一变，旧成对游标
    返回 **`NFS3ERR_BAD_COOKIE`（10003）**，客户端必须从 cookie=0 重扫，
    新顺序为 `[0-b, a, b, c, d]`（3 页）；
  - **snapshot（快照一致）**：首次扫描冻结整版目录，旧 cookie+verifier 继续取
    同一版原列表，第二页返回 `[c, d]` 并 EOF，完整扫描仍是 `[a, b, c, d]`；
- 无论哪种策略，凭首页捕获的 **b 旧句柄 READ** 都解析到改名后的 `0-b`，
  读到改名前的原始正文；新建的 `b` 是全新 inode / 全新句柄 / 新正文；
- **SETATTR 归档修正（新增）**：在③区先用 `LOOKUP` 取句柄与所见 **ctime（秒+纳秒）**，
  带该 ctime 守卫设置新字节长度与 mtime（均用秒和纳秒）：
  - 查询后文件被改过（**包括等长覆盖**）→ 旧条件返回 **`NFS3ERR_NOT_SYNC`（10002）**，
    当前文件完整保留，回包附当前实际属性；
  - 成功时**截短保留前缀、扩长部分读为零**，原句柄照常 READ/LOOKUP（同 inode）；
  - 网页填写**额外暂存正文的字节上限（内存与磁盘合计）**，回包/页面显示**实际峰值**
    （内存峰值 + 磁盘峰值）；额度不足在改动前以 HTTP 413 + `NFS3ERR_NOSPC(28)` 拒绝，
    操作结束释放暂存；超过 64 KiB 的备份自动落盘 `state/staging`；
  - 可勾选**故障注入**：模拟“调整长度后设置 mtime 失败”，引擎用暂存备份回滚
    操作开始时的**大小、正文（逐字节）和 mtime（秒+纳秒）**，回包附回滚核对；
  - 全部检查/修改/回滚在引擎单锁临界区内，并发 READ/LOOKUP 看不到只改长度或
    只改时间的中间状态（无头脚本用 8 线程并发探测验证 0 条越界观测）。

> 这是**语义演练台**，不是真正的 NFS 服务器（不监听 2049、无 RPC/XDR）。
> 实现细节与边界见 [`docs/实现说明.md`](docs/实现说明.md)；
> READDIRPLUS 双策略实测见 [`docs/实测记录.md`](docs/实测记录.md)；
> SETATTR 七组用例实测（39 项断言）见 [`docs/SETATTR实测记录.md`](docs/SETATTR实测记录.md)。

## 快速开始（Docker Compose，推荐交付方式）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

- 样例目录与游标状态保存在命名卷 `nfs-readdirplus-drill-data`（容器内 `/data`），
  首次启动由 `docker/entrypoint.sh` 把镜像内 `seed/` 的 a/b/c/d 播种到 `/data/export`；
- 网页默认策略为 `strict`（可在页面顶部切换为 `snapshot`）；
- 页面右侧「🎬 规定场景一键演练」提供 **按当前策略执行** 与 **双策略对照** 两个按钮，
  自动跑完题目规定的全部步骤并输出核对时间线；
- 页面中部「③ NFSv3 SETATTR」卡片提供归档修正表单（LOOKUP 取 ctime → 填长度/mtime/
  暂存额度 → 执行）与 **「🧪 SETATTR 三分支自检」** 按钮，页内自动跑完
  等长覆盖拒绝 / 缩短后失败回滚 / 扩长零填充 / 额度拒绝共 13 项页面断言；
- 停止：`docker compose down`（加 `-v` 可同时清除数据卷、恢复全新样例）。

容器内跑无头实测脚本（仅标准库）：

```bash
# READDIRPLUS 双策略（生成 /data/实测记录.md）
docker compose exec web python scripts/run_scenario.py \
  --base-url http://127.0.0.1:8000 \
  --out /data/实测记录-in-container.md

# SETATTR 七组用例 A–G（39 项断言，生成 /data/SETATTR实测记录.md）
docker compose exec web python scripts/run_setattr_check.py \
  --base-url http://127.0.0.1:8000 \
  --out /data/SETATTR实测记录.md
```

宿主机跑（需要先 `docker compose up`，宿主机有 Python 3 即可，脚本零第三方依赖）：

```bash
python3 scripts/run_scenario.py          # 默认连接 http://127.0.0.1:8000，报告写到 docs/实测记录.md
python3 scripts/run_setattr_check.py      # SETATTR 自测，报告写到 docs/SETATTR实测记录.md
```

脚本退出码 0 表示全部断言通过；`run_setattr_check.py` 覆盖：A 等长覆盖后
`NFS3ERR_NOT_SYNC` 拒绝并保留文件、B 成功缩短留前缀、C 缩短+注入 mtime 失败后
回滚大小/正文/mtime、D 扩长零填充且原句柄可用、E 额度不足 413/NOSPC 提前拒绝、
F 超阈值备份落盘的内存+磁盘峰值记账与释放、G 8 线程并发原子性探测。

## 不用 Docker，本地直接运行

```bash
pip install -r requirements.txt          # 或 pip install flask gunicorn
python wsgi.py                            # 默认 127.0.0.1:8000
# 然后另开终端：
python3 scripts/run_scenario.py           # READDIRPLUS 双策略回归
python3 scripts/run_setattr_check.py       # SETATTR 三分支 + 暂存 + 并发自测
```

可用环境变量覆盖路径与端口：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `NFS_EXPORT_DIR` | `<repo>/.runtime/export` | 演练用真实导出目录（a/b/c/d 所在） |
| `NFS_STATE_DIR` | `<repo>/.runtime/state` | `meta.json`（目录代际）与 `events.jsonl` |
| `NFS_SEED_DIR` | `<repo>/seed` | 重置/首启播种来源 |
| `NFS_SCAN_POLICY` | `strict` | 网页首次扫描默认策略 |
| `NFS_PAGE_SIZE` | `2` | 默认每页条数 |
| `NFS_STAGING_QUOTA` | `1048576`（1 MiB） | SETATTR 暂存正文默认字节上限（内存+磁盘合计；网页表单可按次覆盖，硬上限 64 MiB） |
| `NFS_STAGING_SPILL_BYTES` | `65536`（64 KiB） | 单个暂存备份块超过该字节即落盘到 `$NFS_STATE_DIR/staging` |
| `NFS_HOST` / `NFS_PORT` | `127.0.0.1` / `8000` | 监听地址（容器内由 compose 设为 `0.0.0.0:8000`） |

## 网页使用指引

1. 顶部选择游标策略（严格代际 / 快照一致），每页条数保持 **2**；
2. 点 **「▶ 开始 / 回到首页」**：表格出现 `a、b`，游标栏显示本次 `cookie=0`
   与返回的 16 位十六进制 `cookieverf`，下方可查看完整 RPC 请求/响应 JSON；
3. 点 **「下一页 →」**：用 `next_cookie=2` + 同一 verifier 续出 `c、d`，显示 EOF；
   「← 上一页」会用原成对游标重放该页；
4. 右侧②区表单执行 **b → 0-b** 改名、**新建 b**（正文已预填新内容）；
5. 回到扫描区点「开始」重扫，或直接点「下一页」用**旧游标**续读，观察
   BAD_COOKIE 红行 / 快照第二页；
6. 表格每行「读正文」或在④区粘贴句柄点 READ，验证旧句柄解析到 `0-b` 且为原文；
7. **SETATTR 归档修正（③区）**：输入文件名（或点扫描表行内「SETATTR」）→
   「LOOKUP 载入」，守卫 ctime 与当前 mtime/size 自动填好；填写新长度与归档
   mtime 的秒/纳秒、暂存额度上限后「执行 SETATTR」：
   - 先在②区对该文件做一次**等长覆盖写入**（可用覆盖表单，保持字节数相同），
     再用旧 ctime 提交 → 结果区显示红色 `NFS3ERR_NOT_SYNC(10002)` 与当前属性，文件不变；
   - 勾选「模拟 mtime 设置失败」并把长度改小 → 提交后显示回滚横幅与
     size/正文/mtime 恢复核对；
   - 把长度改大（如当前 +16）、取消故障注入 → 成功横幅 + 前后属性对照表 +
     暂存峰值计量条；再到④区用原句柄 READ，可见前缀与零填充；
   - 把额度调到 1 KiB 而文件较大时提交 → 413/`NFS3ERR_NOSPC` 提前拒绝；
   - 或直接点 **「🧪 SETATTR 三分支自检」** 一键跑完全部分支并看时间线结论；
8. ⑤区实时显示当前目录项、冻结快照、SETATTR 暂存区状态（当前临时文件/上次峰值）
   与事件流（`setattr` / `setattr-denied` / `setattr-rollback` 等）。

## 主要 HTTP API

| 方法/路径 | 对应 NFS 过程 | 说明 |
| --- | --- | --- |
| `POST /api/nfs/readdirplus` | READDIRPLUS(17) | 入参 `{cookie, cookieverf, page_size, policy, dir_fh}`；返回 `status/status_name/cookieverf/entries/eof/next_cookie`；NFS 级错误（如 10003）HTTP 仍为 200，体现在 `status` |
| `POST /api/nfs/lookup` | LOOKUP(3) | `{name}` → 当前名字的 `{fileid, fh, attributes}`（含 ctime 秒/纳秒，SETATTR 守卫来源） |
| `POST /api/nfs/read` | READ(6) | `{fh, offset?, count?}` → `resolved_name/text_utf8/data_b64/size/eof` |
| `POST /api/nfs/setattr` | **SETATTR(2)** | `{fh, guard_ctime:{seconds,nanoseconds}, size?, mtime?:{seconds,nanoseconds}, fail_mtime?, staging_quota_bytes?}`；成功回 `before_attributes/after_attributes/staging/verification`；ctime 失配回 `status=10002 NFS3ERR_NOT_SYNC` + `current_attributes`（HTTP 200，文件未改）；注入故障回 `status=5, rolled_back=true, rollback_verify`；额度不足 HTTP 413 + `nfs_status=28` |
| `POST /api/ops/rename` | RENAME(14) | `{src,dst,overwrite?}`，返回 `handle_unchanged` |
| `POST /api/ops/create` | CREATE(8)（O_EXCL） | `{name,content}`，重名返回 409 / NFS3ERR_EXIST |
| `POST /api/ops/write` | WRITE(7) | 覆盖已存在文件（同 inode，不动目录代际；等长覆盖会推进 ctime/mtime） |
| `POST /api/ops/remove` | REMOVE(12) | `{name}` 删除普通文件/链接（自检清理用），目录返回 409 / NFS3ERR_ISDIR |
| `POST /api/reset` | — | 清空导出目录并重新播种 a/b/c/d，清空快照，代际单调递增 |
| `GET /api/state` | — | 当前目录项、代际、verifier、快照列表、`staging` 暂存区状态、事件流 |
| `GET /api/config` / `/api/health` | — | 场景常量、状态码表、暂存默认/阈值配置与健康检查 |

## 仓库结构

```
.
├── app/
│   ├── __init__.py        # Flask 工厂 + 环境变量配置（含暂存额度/落盘阈值）
│   ├── nfs_sim.py         # 核心引擎：cookie/verifier/代际/快照/句柄/inode 解析
│   │                        #   + SETATTR(ctime 守卫/长度/mtime) + 暂存记账/故障回滚/REMOVE
│   ├── server.py          # HTTP 路由（NFS 过程 JSON 信封 + 变更操作）
│   ├── templates/index.html
│   └── static/app.js, style.css
├── seed/                  # a b c d 四个样例文件（重置/容器首启播种源）
├── scripts/
│   ├── run_scenario.py        # 零依赖无头双策略 READDIRPLUS 实测 + 生成 docs/实测记录.md
│   └── run_setattr_check.py   # 零依赖无头 SETATTR 七组用例（39 断言）+ 生成 docs/SETATTR实测记录.md
├── docker/entrypoint.sh   # 容器播种 + 启动 gunicorn
├── Dockerfile             # python:3.12-slim + gunicorn 单 worker/gthread
├── docker-compose.yml     # 端口 8000 + 命名卷 /data + 健康检查 + 暂存环境变量
├── requirements.txt
├── docs/实现说明.md        # 实现、语义映射、SETATTR 设计、核对结果、待补项
├── docs/实测记录.md        # 由 run_scenario.py 生成的 READDIRPLUS 实测记录
└── docs/SETATTR实测记录.md # 由 run_setattr_check.py 生成的 SETATTR 实测记录
```
