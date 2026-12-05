/* NFSv3 READDIRPLUS 演练台前端（零依赖原生 JS） */
"use strict";

const CFG = JSON.parse(document.getElementById("boot-config").textContent);
const SC = CFG.scenario;

const $ = (id) => document.getElementById(id);

const scan = { history: [], viewIndex: -1 };
let pollTimer = null;

/* ------------------------------------------------------------- utilities */
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}
function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

let toastTimer = null;
function toast(msg, kind = "") {
  const t = document.createElement("div");
  t.className = `toast ${kind}`;
  t.textContent = msg;
  document.body.appendChild(t);
  requestAnimationFrame(() => t.classList.add("show"));
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.classList.remove("show"); setTimeout(() => t.remove(), 300); }, 3200);
}

async function api(path, options = {}) {
  const resp = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
    body: options.body ? JSON.stringify(options.body) : undefined,
  });
  let data = null;
  try { data = await resp.json(); } catch (_) { /* non-json */ }
  if (!resp.ok) {
    throw new Error(data?.error || `HTTP ${resp.status} ${resp.statusText}`);
  }
  return data;
}

async function rpcReadDirPlus(payload) {
  return api("/api/nfs/readdirplus", { method: "POST", body: payload });
}
async function rpcRead(fh) {
  return api("/api/nfs/read", { method: "POST", body: { fh } });
}
async function rpcLookup(name) {
  return api("/api/nfs/lookup", { method: "POST", body: { name } });
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast("句柄 hex 已复制", "ok");
  } catch (_) {
    const ta = document.createElement("textarea");
    ta.value = text; document.body.appendChild(ta); ta.select();
    document.execCommand("copy"); ta.remove();
    toast("句柄 hex 已复制（降级方式）", "ok");
  }
}

function currentPolicy() {
  return document.querySelector('input[name="policy"]:checked')?.value || CFG.default_policy;
}
function currentPageSize() { return parseInt($("page-size").value, 10) || 2; }

/* ------------------------------------------------------------- scan panel */
function renderRaw(req, res) {
  $("raw-request").textContent = JSON.stringify(req, null, 2);
  $("raw-response").textContent = JSON.stringify(res, null, 2);
}

function renderCursor(req, res) {
  $("cur-cookie").textContent = String(req.cookie ?? 0);
  $("cur-verf").textContent = res?.cookieverf || "（零 verifier，首页）";
  $("cur-mode").textContent = res?.verifier_mode
    ? `${res.verifier_mode}${res.verifier_mode === "snapshot" ? ` #${res.snapshot_seq}` : ""}`
    : (res?.status_name || "—");
  $("cur-version").textContent = res?.dir_version != null ? `gen=${res.dir_version}` : "—";
}

function renderEntriesTable(res) {
  const tbody = $("entries-body");
  tbody.innerHTML = "";
  if (!res || res.ok === false) {
    const tr = document.createElement("tr");
    tr.className = "row-bad-cookie";
    tr.innerHTML = `<td colspan="6">
      <strong style="color:var(--bad)">${esc(res?.status_name || "NFS 错误")}（status=${esc(res?.status)}）</strong><br>
      ${esc(res?.error || "请求失败")}<br>
      <span class="hint">${esc(res?.next_action || "请从 cookie=0 重新扫描")}</span>
    </td>`;
    tbody.appendChild(tr);
    return;
  }
  if (!res.entries || res.entries.length === 0) {
    tbody.innerHTML = `<tr class="placeholder"><td colspan="6">本页没有条目（eof=${res.eof}）。</td></tr>`;
    return;
  }
  for (const e of res.entries) {
    const tr = document.createElement("tr");
    const shortFh = e.fh.length > 20 ? `${e.fh.slice(0, 12)}…${e.fh.slice(-8)}` : e.fh;
    tr.innerHTML = `
      <td><span class="cookie-badge">${esc(e.cookie)}</span></td>
      <td class="name-cell">${esc(e.name)}</td>
      <td>${esc(e.fileid)}</td>
      <td><span class="fh-cell" title="${esc(e.fh)}">${esc(shortFh)}</span>
          <button class="btn ghost small copy-fh" data-fh="${esc(e.fh)}">复制</button></td>
      <td>${esc(e.attributes.size)} B</td>
      <td><div class="btn-cell-btns">
        <button class="btn small primary read-fh" data-fh="${esc(e.fh)}" data-name="${esc(e.name)}">读正文</button>
        <button class="btn small warn sa-fill" data-name="${esc(e.name)}">SETATTR</button>
      </div></td>`;
    tbody.appendChild(tr);
  }
  tbody.querySelectorAll(".read-fh").forEach((btn) => {
    btn.addEventListener("click", () => {
      $("read-fh").value = btn.dataset.fh;
      readHandle(btn.dataset.fh);
    });
  });
  tbody.querySelectorAll(".copy-fh").forEach((btn) => {
    btn.addEventListener("click", () => copyText(btn.dataset.fh));
  });
  tbody.querySelectorAll(".sa-fill").forEach((btn) => {
    btn.addEventListener("click", () => {
      $("sa-name").value = btn.dataset.name;
      $("setattr-card").scrollIntoView?.({ behavior: "smooth", block: "start" });
      saLookup().catch((e) => toast(e.message, "err"));
    });
  });
}

function renderScanView() {
  const item = scan.history[scan.viewIndex];
  if (!item) {
    $("page-indicator").textContent = "尚未扫描";
    $("btn-prev").disabled = true;
    $("btn-next").disabled = true;
    return;
  }
  const { req, res } = item;
  renderCursor(req, res);
  renderEntriesTable(res);
  renderRaw(req, res);
  const totalPagesHint = res.ok && res.total_in_version != null
    ? `版本内共 ${res.total_in_version} 条` : "";
  if (res.ok === false) {
    $("page-indicator").textContent = `第 ${scan.viewIndex + 1} 次请求 · ${res.status_name} —— 需重扫`;
  } else {
    const pageNo = scan.viewIndex + 1;
    const tail = res.eof
      ? "EOF（列表结束）"
      : `下一页 cookie=${res.next_cookie}`;
    $("page-indicator").textContent = `第 ${pageNo} 页 · 本页 ${res.returned} 条 · ${totalPagesHint} · ${tail}`;
  }
  $("btn-prev").disabled = scan.viewIndex <= 0;
  $("btn-next").disabled = !(res.ok && !res.eof);
}

async function startScan() {
  const req = { cookie: 0, cookieverf: "", page_size: currentPageSize(), policy: currentPolicy() };
  const res = await rpcReadDirPlus(req);
  scan.history = [{ req, res }];
  scan.viewIndex = 0;
  renderScanView();
  return res;
}

async function nextPage() {
  const cur = scan.history[scan.viewIndex];
  if (!cur || cur.res.ok === false || cur.res.eof) return;
  const req = {
    cookie: cur.res.next_cookie,
    cookieverf: cur.res.cookieverf,
    page_size: currentPageSize(),
  };
  const res = await rpcReadDirPlus(req);
  scan.history.push({ req, res });
  scan.viewIndex = scan.history.length - 1;
  renderScanView();
  if (res.ok === false && res.status === 10003) {
    toast("旧游标被拒：NFS3ERR_BAD_COOKIE，请点「开始 / 回到首页」重扫", "err");
  }
}

async function prevPage() {
  if (scan.viewIndex <= 0) return;
  scan.viewIndex -= 1;
  const item = scan.history[scan.viewIndex];
  // 用原成对游标重新发一次请求（幂等），刷新原始报文
  try {
    const res = await rpcReadDirPlus(item.req);
    scan.history[scan.viewIndex] = { req: item.req, res };
  } catch (e) { /* 保留缓存渲染 */ }
  renderScanView();
}

/* ------------------------------------------------------------- reader */
async function readHandle(fh) {
  const box = $("reader-result");
  box.innerHTML = `<p class="hint">正在 READ ${esc(fh.slice(0, 24))}…</p>`;
  try {
    const res = await rpcRead(fh);
    if (res.ok === false) {
      box.innerHTML = `<div class="error-box">${esc(res.status_name)}（${esc(res.status)}）<br>${esc(res.error)}</div>`;
      return;
    }
    const content = res.text_utf8 != null ? res.text_utf8 : `（非 UTF-8 数据，${res.bytes_read} 字节，base64 已在 API 响应中）`;
    box.innerHTML = `
      <div class="reader-meta">
        <span class="chip">解析到当前名: ${esc(res.resolved_name)}</span>
        <span class="chip">fileid/inode: ${esc(res.fileid)}</span>
        <span class="chip">size: ${esc(res.size)} B</span>
        <span class="chip">eof: ${esc(res.eof)}</span>
        <button class="btn ghost small" id="reader-copy-fh">复制句柄</button>
      </div>
      <pre class="content">${esc(content)}</pre>`;
    $("reader-copy-fh").addEventListener("click", () => copyText(fh));
  } catch (e) {
    box.innerHTML = `<div class="error-box">READ 失败：${esc(e.message)}</div>`;
  }
}

/* ------------------------------------------------------------- SETATTR */
const saState = { fh: null, name: null, attrs: null };

function attrTime(t) {
  return t ? `${t.seconds}.${String(t.nanoseconds ?? 0).padStart(9, "0")}` : "—";
}
function b64ToBytes(b64) {
  const bin = atob(b64);
  const u = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) u[i] = bin.charCodeAt(i);
  return u;
}
async function rpcSetattr(payload) {
  // SETATTR 的 NFS 级错误（10002/5/22）HTTP 仍 200；额度不足是 HTTP 413。
  // 这里不使用会对 !ok 抛错的 api()，把 HTTP 状态与 JSON 一并返回给渲染层。
  const resp = await fetch("/api/nfs/setattr", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  let data = null;
  try { data = await resp.json(); } catch (_) { /* non-json */ }
  return { http: resp.status, data: data || { ok: false, error: `HTTP ${resp.status}` } };
}

async function saLookup() {
  const name = $("sa-name").value.trim();
  if (!name) { toast("请先填写文件名", "err"); return null; }
  $("sa-lookup-state").textContent = `LOOKUP ${name} …`;
  const res = await rpcLookup(name);
  if (res.ok === false) {
    saState.fh = null; saState.attrs = null;
    $("sa-lookup-state").innerHTML = `<span style="color:var(--bad)">LOOKUP 失败：${esc(res.status_name || "")}（${esc(res.status)}）</span>`;
    $("sa-attr-summary").innerHTML = `<div class="error-box">${esc(res.error || "LOOKUP 失败")}</div>`;
    toast(`LOOKUP 失败：${res.error}`, "err");
    return null;
  }
  const e = res.entry;
  const a = e.attributes;
  saState.fh = e.fh; saState.name = e.name; saState.attrs = a;
  // 守卫 ctime 与目标 mtime 默认都取“所见”值；用户可改守卫模拟失配、改 mtime 填归档时间。
  $("sa-guard-sec").value = a.ctime.seconds;
  $("sa-guard-nsec").value = a.ctime.nanoseconds;
  $("sa-mtime-sec").value = a.mtime.seconds;
  $("sa-mtime-nsec").value = a.mtime.nanoseconds;
  $("sa-lookup-state").innerHTML = `已载入 <strong>${esc(e.name)}</strong> · fileid/inode <code>${esc(e.fileid)}</code> · ${a.size} B`;
  $("sa-attr-summary").innerHTML = `
    <span class="chip" title="${esc(e.fh)}">fh ${esc(e.fh.slice(0, 14))}…${esc(e.fh.slice(-8))}
      <button class="btn ghost small" id="sa-copy-fh" type="button">复制</button></span>
    <span class="chip">size: ${a.size} B</span>
    <span class="chip">mtime: ${attrTime(a.mtime)}</span>
    <span class="chip">ctime: ${attrTime(a.ctime)}</span>`;
  $("sa-copy-fh").addEventListener("click", () => copyText(e.fh));
  return res;
}

function attrTablePair(before, after, highlight) {
  const rows = [
    ["type", "类型", (a) => `${a.type} (code=${a.type_code})`],
    ["size", "字节长度 size", (a) => `${a.size} B`],
    ["mode", "权限 mode", (a) => `${a.mode_octal}（${a.mode}）`],
    ["mtime", "mtime（秒.纳秒）", (a) => attrTime(a.mtime)],
    ["ctime", "ctime（秒.纳秒）", (a) => attrTime(a.ctime)],
    ["fileid", "fileid / inode", (a) => String(a.fileid)],
  ];
  let html = `<table class="attr-table"><thead><tr><th>属性</th><th>操作开始（实际）</th><th>操作结束（实际）</th></tr></thead><tbody>`;
  for (const [key, label, fmt] of rows) {
    const bv = before ? fmt(before) : "—";
    const av = after ? fmt(after) : "—";
    const changed = before && after && JSON.stringify(before[key]) !== JSON.stringify(after[key]);
    const cls = changed ? (highlight === "restored" ? "attr-restored" : "attr-changed") : "";
    html += `<tr class="${cls}"><td>${label}</td><td class="mono">${esc(bv)}</td><td class="mono after">${esc(av)}</td></tr>`;
  }
  html += `</tbody></table>`;
  return html;
}

function attrTableSingle(attrs, caption) {
  const rows = [
    ["type", "类型", (a) => `${a.type} (code=${a.type_code})`],
    ["size", "字节长度 size", (a) => `${a.size} B`],
    ["mode", "权限 mode", (a) => `${a.mode_octal}（${a.mode}）`],
    ["mtime", "mtime（秒.纳秒）", (a) => attrTime(a.mtime)],
    ["ctime", "ctime（秒.纳秒）", (a) => attrTime(a.ctime)],
    ["fileid", "fileid / inode", (a) => String(a.fileid)],
  ];
  let html = `<h3>${esc(caption)}</h3><table class="attr-table"><thead><tr><th>属性</th><th>实际值</th></tr></thead><tbody>`;
  for (const [, label, fmt] of rows) {
    html += `<tr><td>${label}</td><td class="mono">${esc(fmt(attrs))}</td></tr>`;
  }
  return html + `</tbody></table>`;
}

function stagingHtml(st) {
  if (!st) return "";
  const peak = Number(st.peak_bytes || 0);
  const quota = Number(st.quota_bytes || 0);
  const mem = Number(st.peak_memory_bytes || 0);
  const disk = Number(st.peak_disk_bytes || 0);
  const pct = quota > 0 ? Math.min(100, (peak / quota) * 100) : 0;
  const memW = peak > 0 ? (mem / peak) * 100 : 0;
  const diskW = peak > 0 ? (disk / peak) * 100 : 0;
  return `
    <div class="staging-box">
      <div class="staging-meter">
        <span>暂存实际峰值 <strong>${peak} B</strong> / 额度 ${quota} B（${pct.toFixed(1)}%）</span>
        <div class="staging-track" title="内存峰值 ${mem}B + 磁盘峰值 ${disk}B">
          <div class="staging-mem" style="width:${memW}%"></div>
          <div class="staging-disk" style="width:${diskW}%"></div>
        </div>
        <span>${st.released ? "操作结束已释放 ✅" : "暂存占用中"}</span>
      </div>
      <div class="staging-legend">
        <span><i style="background:#7aa2ff"></i>内存峰值 ${mem} B</span>
        <span><i style="background:#f0b35e"></i>磁盘峰值 ${disk} B${st.spilled_to_disk ? "（超出内存阈值，落盘）" : "（全部驻留内存）"}</span>
        <span>释放后内存 ${st.memory_bytes_now ?? 0} B / 磁盘临时文件 ${st.disk_bytes_now ?? 0} B</span>
      </div>
    </div>`;
}

function renderSaResult(data, http) {
  const box = $("sa-result");
  const tag = $("setattr-status-tag");
  const raw = JSON.stringify(data, null, 2);
  let banner = "";
  let body = "";
  if (data.ok === true) {
    tag.textContent = "SETATTR 成功";
    tag.style.color = "var(--ok)";
    banner = `<div class="sa-banner ok">✅ <strong>NFS3_OK（0）· SETATTR 完成</strong><br>${esc(data.message || "")}</div>`;
    body = attrTablePair(data.before_attributes, data.after_attributes)
      + stagingHtml(data.staging)
      + `<p class="hint">长度核对：size_verified=${data.verification?.size_verified}；mtime 核对：mtime_verified=${data.verification?.mtime_verified}；`
      + `句柄不变：handle_preserved=${data.handle_preserved}（fileid=${data.after_attributes?.fileid}）。${esc(data.atomicity || "")}</p>`;
  } else if (data.status === 10002) {
    tag.textContent = "NFS3ERR_NOT_SYNC 拒绝";
    tag.style.color = "var(--bad)";
    banner = `<div class="sa-banner bad">❌ <strong>${esc(data.status_name || "NFS3ERR_NOT_SYNC")}（${esc(data.status)}）</strong><br>${esc(data.error || "")}<br>`
      + `<span class="hint">${esc(data.next_action || "重新 LOOKUP 后用新 ctime 重试")}</span></div>`;
    body = attrTableSingle(data.current_attributes || {}, "拒绝时文件的当前实际属性（SETATTR 未做任何写操作）")
      + `<div class="sa-grid">
          <label class="sa-field"><span>请求携带的守卫 ctime</span><code>${esc(attrTime(data.guard_ctime))}</code></label>
          <label class="sa-field"><span>当前实际 ctime</span><code>${esc(attrTime(data.current_ctime))}</code></label>
        </div>`;
  } else if (data.rolled_back) {
    tag.textContent = "注入故障 · 已回滚";
    tag.style.color = "var(--warn)";
    const rv = data.rollback_verify || {};
    banner = `<div class="sa-banner warn">↩️ <strong>SETATTR 失败并已回滚（${esc(data.status_name || "NFS3ERR_IO")}）</strong><br>${esc(data.error || "")}</div>`;
    body = `<div class="reader-meta">
        <span class="chip">size 恢复 ${rv.size_match ? "✅" : "❌"} ${esc(rv.size)}/${esc(rv.expected_size)}</span>
        <span class="chip">正文逐字节一致 ${rv.content_match ? "✅" : "❌"}</span>
        <span class="chip">mtime 纳秒一致 ${rv.mtime_match ? "✅" : "❌"} ${esc(attrTime({ seconds: rv.mtime_seconds, nanoseconds: rv.mtime_nanoseconds }))}</span>
      </div>`
      + attrTablePair(data.before_attributes, data.after_attributes, "restored")
      + stagingHtml(data.staging);
  } else if (http === 413 || data.nfs_status === 28 || data.status === 28) {
    tag.textContent = "暂存额度不足";
    tag.style.color = "var(--warn)";
    banner = `<div class="sa-banner warn">🚫 <strong>暂存额度不足，操作在改动前拒绝（HTTP ${http} / NFS3ERR_NOSPC=28）</strong><br>${esc(data.error || "")}</div>`;
    body = `<p class="hint">可调大「暂存正文字节上限」后重试；额度按本次请求填写，内存缓冲与磁盘临时文件合计记账。</p>`;
  } else {
    tag.textContent = data.status_name || (http ? `HTTP ${http}` : "失败");
    tag.style.color = "var(--bad)";
    banner = `<div class="sa-banner bad">❌ <strong>${esc(data.status_name || `HTTP ${http}`)}${data.status != null ? `（${esc(data.status)}）` : ""}</strong><br>${esc(data.error || "请求失败")}</div>`;
    if (data.before_attributes || data.after_attributes) {
      body = attrTablePair(data.before_attributes, data.after_attributes, data.rolled_back ? "restored" : "");
    }
  }
  box.innerHTML = banner + body
    + `<details class="sa-raw" open><summary>完整 SETATTR 回包 JSON（含请求/前后属性/暂存统计）</summary><pre class="raw">${esc(raw)}</pre></details>`;
}

async function saSubmit() {
  if (!saState.fh) { toast("请先点「LOOKUP 载入」取得句柄与 ctime", "err"); return; }
  const quota = Number($("sa-quota").value);
  if (!Number.isInteger(quota) || quota < 0) { toast("暂存额度必须是非负整数字节", "err"); return; }
  const guardSec = Number($("sa-guard-sec").value);
  const guardNsec = Number($("sa-guard-nsec").value || 0);
  if (!Number.isInteger(guardSec) || guardSec < 0 || guardSec > 4294967295) { toast("守卫 ctime 秒必须是 uint32 整数", "err"); return; }
  if (!Number.isInteger(guardNsec) || guardNsec < 0 || guardNsec >= 1e9) { toast("守卫 ctime 纳秒必须在 0..999999999", "err"); return; }
  const payload = {
    fh: saState.fh,
    guard_ctime: { seconds: guardSec, nanoseconds: guardNsec },
    staging_quota_bytes: quota,
    fail_mtime: $("sa-fail-mtime").checked,
  };
  const msecRaw = $("sa-mtime-sec").value.trim();
  if (msecRaw !== "") {
    const msec = Number(msecRaw);
    const mnsec = Number($("sa-mtime-nsec").value || 0);
    if (!Number.isInteger(msec) || msec < 0 || msec > 4294967295 || !Number.isInteger(mnsec) || mnsec < 0 || mnsec >= 1e9) {
      toast("mtime 秒/纳秒范围不合法", "err"); return;
    }
    payload.mtime = { seconds: msec, nanoseconds: mnsec };
  }
  const sizeRaw = $("sa-size").value.trim();
  if (sizeRaw !== "") {
    const sz = Number(sizeRaw);
    if (!Number.isInteger(sz) || sz < 0) { toast("新长度必须是非负整数", "err"); return; }
    payload.size = sz;
  }
  if (payload.size === undefined && payload.mtime === undefined) {
    toast("请至少填写新长度或目标 mtime 之一", "err"); return;
  }
  const btn = $("btn-sa-submit");
  btn.disabled = true;
  btn.textContent = "SETATTR 执行中…";
  try {
    const { http, data } = await rpcSetattr(payload);
    renderSaResult(data, http);
    if (data.ok) toast("SETATTR 成功：长度/mtime 已按归档记录修正", "ok");
    else if (data.status === 10002) toast("NFS3ERR_NOT_SYNC：ctime 条件失效，当前文件保留", "err");
    else if (data.rolled_back) toast("注入的 mtime 故障已触发，文件已回滚", "warn");
    else toast(data.error || `SETATTR 失败 HTTP ${http}`, "err");
    refreshState();
  } catch (e) {
    $("sa-result").innerHTML = `<div class="sa-banner bad">请求异常：${esc(e.message)}</div>`;
  } finally {
    btn.disabled = false;
    btn.textContent = "⚙ 执行 SETATTR（带 ctime 守卫）";
  }
}

async function runSetattrSelfTest() {
  const tl = $("sa-timeline");
  tl.innerHTML = "";
  const btn = $("btn-sa-selftest");
  btn.disabled = true;
  btn.textContent = "自检执行中…";
  const checks = [];
  const check = (name, ok, detail = "") => {
    checks.push({ name, ok });
    addTlStep(tl, `${ok ? "✅" : "❌"} ${name}`, ok ? "ok" : "bad", detail);
  };
  const quietRemove = async (name) => {
    try { await api("/api/ops/remove", { method: "POST", body: { name } }); } catch (_) { /* 不存在即可 */ }
  };
  try {
    addTlStep(tl, "SETATTR 三分支自检开始", "info",
      "使用专用文件 sa-guard / sa-roll / sa-ext / sa-quota，每轮先删后建，结束自动 REMOVE；不触碰 a/b/c/d。");
    for (const n of ["sa-guard.txt", "sa-roll.txt", "sa-ext.txt", "sa-quota.txt"]) await quietRemove(n);

    // ---------- A. 等长覆盖后的旧 ctime 条件 -> NOT_SYNC ----------
    const g0Prefix = "SA-GUARD-ORIG-";
    const g0 = g0Prefix + "g".repeat(200 - g0Prefix.length);
    const g1Prefix = "SA-GUARD-OVERWRITE-";
    const g1 = g1Prefix + "x".repeat(200 - g1Prefix.length);
    await api("/api/ops/create", { method: "POST", body: { name: "sa-guard.txt", content: g0 } });
    const lkG0 = await rpcLookup("sa-guard.txt");
    const fhG = lkG0.entry.fh;
    const ctG0 = lkG0.entry.attributes.ctime;
    check("A0 两个版本都是 200 字节（等长覆盖前提）",
      new TextEncoder().encode(g0).length === 200 && new TextEncoder().encode(g1).length === 200,
      `g0=${new TextEncoder().encode(g0).length}B, g1=${new TextEncoder().encode(g1).length}B`);
    await api("/api/ops/write", { method: "POST", body: { name: "sa-guard.txt", content: g1 } });
    const mtAfterWrite = (await rpcLookup("sa-guard.txt")).entry.attributes.mtime;
    const rA = await rpcSetattr({
      fh: fhG,
      guard_ctime: { seconds: ctG0.seconds, nanoseconds: ctG0.nanoseconds },
      size: 99,
      mtime: { seconds: 1700000000, nanoseconds: 111222333 },
      staging_quota_bytes: 1048576,
    });
    const dA = rA.data;
    check("A1 等长覆盖后旧 ctime 条件返回 NFS3ERR_NOT_SYNC(10002)",
      dA.ok === false && dA.status === 10002,
      `${dA.status_name || ""}（${dA.status}）— ${dA.error || ""}`);
    const lkA = await rpcLookup("sa-guard.txt");
    const rdA = await rpcRead(fhG);
    check("A2 拒绝后当前文件保留：200B、内容是覆盖版、mtime 仍是覆盖写入时（归档值未生效）",
      lkA.entry.attributes.size === 200
      && (rdA.text_utf8 || "") === g1
      && lkA.entry.attributes.mtime.seconds === mtAfterWrite.seconds
      && lkA.entry.attributes.mtime.nanoseconds === mtAfterWrite.nanoseconds
      && lkA.entry.attributes.mtime.seconds !== 1700000000,
      `size=${lkA.entry.attributes.size}, mtime=${attrTime(lkA.entry.attributes.mtime)}`);
    addTlStep(tl, "A · NOT_SYNC 回包（含当前实际属性）", "bad", dA.error, dA);

    // ---------- B. 缩短后模拟 mtime 失败 -> 回滚 ----------
    const r0 = "SA-ROLL-原始正文-marker-" + "回".repeat(40);
    await api("/api/ops/create", { method: "POST", body: { name: "sa-roll.txt", content: r0 } });
    const lkR = await rpcLookup("sa-roll.txt");
    const fhR = lkR.entry.fh;
    const ctR = lkR.entry.attributes.ctime;
    const sizeR0 = lkR.entry.attributes.size;
    const mtR0 = lkR.entry.attributes.mtime;
    const shortTo = sizeR0 - 47;
    const rB = await rpcSetattr({
      fh: fhR,
      guard_ctime: { seconds: ctR.seconds, nanoseconds: ctR.nanoseconds },
      size: shortTo,
      mtime: { seconds: 1699999000, nanoseconds: 987654321 },
      fail_mtime: true,
      staging_quota_bytes: 1048576,
    });
    const dB = rB.data;
    check("B1 注入「长度后设 mtime 失败」：返回失败 status=5 且 rolled_back=true",
      dB.ok === false && dB.status === 5 && dB.rolled_back === true,
      `status=${dB.status} ${dB.status_name || ""}；${dB.error || ""}`);
    check("B2 回包回滚核对：size_match / content_match / mtime_match 全 true",
      dB.rollback_verify && dB.rollback_verify.size_match && dB.rollback_verify.content_match && dB.rollback_verify.mtime_match,
      JSON.stringify(dB.rollback_verify));
    const lkRB = await rpcLookup("sa-roll.txt");
    const rdRB = await rpcRead(fhR);
    check("B3 原句柄经 LOOKUP/READ 复核：句柄不变，大小/UTF-8 正文/mtime 秒纳秒与操作开始逐字一致",
      lkRB.entry.fh === fhR
      && lkRB.entry.attributes.size === sizeR0
      && (rdRB.text_utf8 || "") === r0
      && lkRB.entry.attributes.mtime.seconds === mtR0.seconds
      && lkRB.entry.attributes.mtime.nanoseconds === mtR0.nanoseconds,
      `size=${lkRB.entry.attributes.size}/${sizeR0}; mtime=${attrTime(lkRB.entry.attributes.mtime)} vs ${attrTime(mtR0)}`);
    check("B4 暂存峰值=原长且操作结束 released=true",
      dB.staging && dB.staging.peak_bytes === sizeR0 && dB.staging.released === true,
      JSON.stringify(dB.staging));
    addTlStep(tl, "B · 缩短后 mtime 注入失败的回滚回包（前后属性 + 回滚核对 + 暂存）", "warn", dB.error, dB);

    // ---------- C. 扩长成功：前缀保留、扩长读零、原句柄可用 ----------
    const e0 = "SA-EXT-扩长前缀-0123456789";
    const e0Bytes = new TextEncoder().encode(e0);
    const P = e0Bytes.length;
    const NEW = P + 24;
    await api("/api/ops/create", { method: "POST", body: { name: "sa-ext.txt", content: e0 } });
    const lkE = await rpcLookup("sa-ext.txt");
    const fhE = lkE.entry.fh;
    const ctE = lkE.entry.attributes.ctime;
    const rC = await rpcSetattr({
      fh: fhE,
      guard_ctime: { seconds: ctE.seconds, nanoseconds: ctE.nanoseconds },
      size: NEW,
      mtime: { seconds: 1700000123, nanoseconds: 456789012 },
      staging_quota_bytes: 1048576,
    });
    const dC = rC.data;
    check("C1 扩长 SETATTR 成功：status=0，size/mtime 服务端核对通过",
      dC.ok === true && dC.status === 0 && dC.verification?.size_verified === true
      && dC.verification?.mtime_verified === true,
      dC.message || JSON.stringify(dC).slice(0, 220));
    const rdC = await api("/api/nfs/read", { method: "POST", body: { fh: fhE, offset: 0, count: NEW + 8 } });
    const got = b64ToBytes(rdC.data_b64);
    const expected = new Uint8Array(NEW);
    expected.set(e0Bytes, 0);
    let zerosOk = got.length === NEW;
    if (zerosOk) {
      for (let i = 0; i < NEW; i++) if (got[i] !== expected[i]) { zerosOk = false; break; }
    }
    check("C2 原句柄 READ：前缀逐字节保留，扩长的 24 字节全部读为 0",
      rdC.ok === true && zerosOk,
      `READ ${got.length}B；扩展段=${Array.from(got.slice(P)).map((b) => b.toString(16).padStart(2, "0")).join(" ")}`);
    const lkE2 = await rpcLookup("sa-ext.txt");
    check("C3 LOOKUP 同句柄/同 inode，after 属性 size=" + NEW + " 且 mtime 秒+纳秒精确",
      lkE2.entry.fh === fhE && lkE2.entry.fileid === lkE.entry.fileid
      && lkE2.entry.attributes.size === NEW
      && lkE2.entry.attributes.mtime.seconds === 1700000123
      && lkE2.entry.attributes.mtime.nanoseconds === 456789012,
      `fhSame=${lkE2.entry.fh === fhE}; mtime=${attrTime(lkE2.entry.attributes.mtime)}`);
    check("C4 成功回包附前后实际属性与暂存峰值/释放",
      dC.before_attributes?.size === P && dC.after_attributes?.size === NEW
      && dC.staging?.peak_bytes === P && dC.staging?.released === true,
      `before=${dC.before_attributes?.size} after=${dC.after_attributes?.size} peak=${dC.staging?.peak_bytes}`);
    addTlStep(tl, "C · 扩长 SETATTR 成功回包（前后属性对照）", "ok", dC.message, dC);
    renderSaResult(dC, 200);

    // ---------- D. 额度不足提前拒绝 ----------
    const qContent = "Q".repeat(200 * 1024);
    await api("/api/ops/create", { method: "POST", body: { name: "sa-quota.txt", content: qContent } });
    const lkQ = await rpcLookup("sa-quota.txt");
    const ctQ = lkQ.entry.attributes.ctime;
    const rD = await rpcSetattr({
      fh: lkQ.entry.fh,
      guard_ctime: { seconds: ctQ.seconds, nanoseconds: ctQ.nanoseconds },
      size: 10,
      mtime: { seconds: 1, nanoseconds: 1 },
      staging_quota_bytes: 1024,
    });
    const dD = rD.data;
    check("D1 额度 1 KiB < 整文暂存需求 200 KiB：HTTP 413 且 nfs_status=28(NOSPC)，提前拒绝",
      rD.http === 413 && dD.nfs_status === 28,
      `http=${rD.http} nfs_status=${dD.nfs_status}；${dD.error || ""}`);
    const lkQ2 = await rpcLookup("sa-quota.txt");
    check("D2 额度拒绝后文件保持 200 KiB，未发生任何改动",
      lkQ2.entry.attributes.size === 200 * 1024, `size=${lkQ2.entry.attributes.size}`);
    addTlStep(tl, "D · 暂存额度不足提前拒绝", "warn", dD.error, dD);

    for (const n of ["sa-guard.txt", "sa-roll.txt", "sa-ext.txt", "sa-quota.txt"]) await quietRemove(n);
    addTlStep(tl, "清理完成", "info", "4 个专用自检文件已 REMOVE；a/b/c/d 与既有扫描状态不受影响。");

    const pass = checks.every((c) => c.ok);
    addConclusion(tl, pass,
      `SETATTR 自检 ${checks.filter((c) => c.ok).length}/${checks.length} 项通过：`
      + "A 等长覆盖后 NOT_SYNC 拒绝并保留当前文件；B 缩短后 mtime 注入失败并回滚大小/正文/mtime；"
      + "C 扩长前缀保留+零填充+原句柄可用；D 额度不足提前拒绝。");
  } catch (e) {
    addTlStep(tl, "SETATTR 自检执行异常", "bad", e.stack || String(e));
    addConclusion(tl, false, `自检脚本异常：${e.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "🧪 SETATTR 三分支自检（等长覆盖拒绝 · 缩短后失败回滚 · 扩长零填充）";
    refreshState();
  }
}

/* ------------------------------------------------------------- state panel */
async function refreshState() {
  try {
    const s = await api("/api/state");
    const badge = $("health-badge");
    badge.className = "health ok";
    $("health-text").textContent = `服务正常 · 目录代际 ${s.dir_version} · ${s.entries.length} 个目录项`;

    const live = $("live-body");
    live.innerHTML = "";
    for (const e of s.entries) {
      const tr = document.createElement("tr");
      tr.innerHTML = `<td>${esc(e.name)}</td><td>${esc(e.fileid)}</td>
        <td><span class="cookie-badge">${esc(e.cookie ?? "—")}</span></td><td>${esc(e.attributes.size)}</td>`;
      live.appendChild(tr);
    }

    const snap = $("snap-list");
    if (!s.snapshots.length) {
      snap.innerHTML = `<p class="hint">暂无快照（选择「快照一致扫描」并开始后出现）。</p>`;
    } else {
      snap.innerHTML = "";
      for (const sn of s.snapshots.slice(0, 8)) {
        const div = document.createElement("div");
        div.className = "snap-item";
        div.innerHTML = `<strong>快照 #${sn.seq}</strong> <span class="tl-tag">${esc(sn.verifier)}</span>
          <div class="hint">${esc(sn.created_at)} · 创建于 gen=${sn.dir_version_at_create} · 冻结 ${sn.count} 条：${esc(sn.names.join(", "))}</div>`;
        snap.appendChild(div);
      }
    }

    const stgBox = $("staging-status");
    if (stgBox && s.staging) {
      const st = s.staging;
      stgBox.innerHTML = `<strong>SETATTR 暂存区</strong> <code>${esc(st.staging_dir)}</code><br>`
        + `默认额度 ${st.quota_default_bytes} B · 内存/落盘阈值 ${st.spill_threshold_bytes} B · `
        + `当前临时文件 ${st.disk_temp_files} 个 / ${st.disk_bytes_now} B<br>`
        + `上次操作峰值 <strong>${st.last_peak_bytes} B</strong>${st.last_spilled_to_disk ? "（曾落盘）" : "（内存）"}`
        + `；每次 SETATTR 结束即释放。`;
    }

    const ev = $("event-list");
    ev.innerHTML = "";
    for (const e of [...s.events].reverse().slice(0, 40)) {
      const li = document.createElement("li");
      li.className = `kind-${esc(e.kind)}`;
      li.innerHTML = `<span class="ev-ts">${esc(e.ts.slice(11, 19))}</span>${esc(e.message)}`;
      ev.appendChild(li);
    }
  } catch (e) {
    $("health-badge").className = "health bad";
    $("health-text").textContent = `连接失败：${e.message}`;
  }
}

/* ------------------------------------------------------------- timeline */
function addTlStep(tl, title, kind = "info", body = "", payload = null) {
  const div = document.createElement("div");
  div.className = `tl-step ${kind}`;
  const titleEl = document.createElement("div");
  titleEl.className = "tl-title";
  titleEl.textContent = title;
  div.appendChild(titleEl);
  if (body) {
    const b = document.createElement("div");
    b.className = "tl-body";
    b.textContent = body;
    div.appendChild(b);
  }
  if (payload != null) {
    const pre = document.createElement("pre");
    pre.textContent = typeof payload === "string" ? payload : JSON.stringify(payload, null, 2);
    div.appendChild(pre);
  }
  tl.appendChild(div);
  tl.scrollTop = tl.scrollHeight;
  return div;
}

function addConclusion(tl, pass, text) {
  const div = document.createElement("div");
  div.className = `tl-conclusion ${pass ? "pass" : "fail"}`;
  div.textContent = `${pass ? "✅ 核对通过" : "❌ 核对失败"}：${text}`;
  tl.appendChild(div);
  tl.scrollTop = tl.scrollHeight;
}

function setScenarioButtonsBusy(busy) {
  $("btn-run-selected").disabled = busy;
  $("btn-run-dual").disabled = busy;
  $("btn-run-selected").textContent = busy ? "执行中…" : "按当前策略执行";
}

async function freshFullScan(policy) {
  const pages = [];
  const reqs = [];
  let cookie = 0;
  let verf = "";
  for (let i = 0; i < 20; i++) {
    const req = { cookie, cookieverf: verf, page_size: 2, policy: i === 0 ? policy : undefined };
    const res = await rpcReadDirPlus(req);
    reqs.push(req);
    if (res.ok === false) { pages.push(res); break; }
    pages.push(res);
    if (res.eof) break;
    cookie = res.next_cookie;
    verf = res.cookieverf;
  }
  return { pages, reqs, names: pages.filter((p) => p.ok).flatMap((p) => p.entries.map((e) => e.name)) };
}

async function runOneRound(policy, tl) {
  const checks = [];
  const check = (name, ok, detail) => { checks.push({ name, ok, detail }); };

  addTlStep(tl, `■ 第一轮 / 策略=${policy}：重置并准备 a/b/c/d`, "info", `标准场景：${SC.files.join(", ")}，每页 ${SC.page_size} 条`);
  const resetRes = await api("/api/reset", { method: "POST", body: {} });
  addTlStep(tl, "步骤 0 · POST /api/reset", "ok",
    `已播种 ${resetRes.seeded.join(", ")}；dir_version=${resetRes.dir_version}；旧快照已清空`);
  await sleep(80);

  // 1) 首页
  const p1Req = { cookie: 0, cookieverf: "", page_size: SC.page_size, policy };
  const p1 = await rpcReadDirPlus(p1Req);
  scan.history = [{ req: p1Req, res: p1 }]; scan.viewIndex = 0; renderScanView();
  const page1Names = (p1.entries || []).map((e) => e.name);
  check("首页返回 [a, b]", p1.ok && page1Names.join(",") === "a,b", `实际：[${page1Names.join(", ")}]，verf=${p1.cookieverf}`);
  addTlStep(tl, "步骤 1 · 读首页 READDIRPLUS(cookie=0)", p1.ok ? "ok" : "bad",
    `条目 [${page1Names.join(", ")}]；next_cookie=${p1.next_cookie}；cookieverf=${p1.cookieverf}（${p1.verifier_mode}）；eof=${p1.eof}`,
    p1);
  const bOld = p1.entries.find((e) => e.name === SC.rename_src);
  const fhOld = bOld.fh;
  const oldRead = await rpcRead(fhOld);
  const oldText = oldRead.text_utf8 || "";
  check("旧 b 句柄可 READ 且含原始标记", oldRead.ok && oldText.includes(SC.old_b_marker),
    `fh=${fhOld.slice(0, 20)}… resolved=${oldRead.resolved_name}，含标记=${oldText.includes(SC.old_b_marker)}`);
  addTlStep(tl, "步骤 2 · 凭 b 旧句柄 READ（变异前）", "ok",
    `fileid=${oldRead.fileid}，${oldRead.size} 字节；正文首行：${oldText.split("\n")[0]}`);

  // 2) 改名
  const ren = await api("/api/ops/rename", { method: "POST", body: { src: SC.rename_src, dst: SC.rename_dst } });
  check("rename 后句柄不变", ren.ok && ren.handle_unchanged === true,
    `${SC.rename_src} -> ${SC.rename_dst}；handle_unchanged=${ren.handle_unchanged}；dir_version=${ren.dir_version}`);
  addTlStep(tl, `步骤 3 · RENAME ${SC.rename_src} -> ${SC.rename_dst}`, "warn",
    `inode/fileid=${ren.dst_entry.fileid} 不变，句柄 ${ren.handle_after_rename.slice(0, 20)}… 与旧句柄相同；目录代际 -> ${ren.dir_version}`);

  // 3) 新建 b
  const cre = await api("/api/ops/create", { method: "POST", body: { name: SC.recreate_name, content: SC.new_b_content } });
  check("新建 b 成功（O_EXCL）", cre.ok && cre.entry.name === "b",
    `新 b fileid=${cre.entry.fileid}，fh=${cre.entry.fh.slice(0, 20)}…，${cre.entry.attributes.size} 字节`);
  addTlStep(tl, `步骤 4 · CREATE 新 ${SC.recreate_name}（不同正文）`, "warn",
    `新 inode=${cre.entry.fileid}；内容标记 ${SC.new_b_marker}`);

  // 4) 句柄对照
  const readOldAfter = await rpcRead(fhOld);
  const lookup0b = await rpcLookup(SC.rename_dst);
  const lookupB = await rpcLookup(SC.recreate_name);
  const readNewB = await rpcRead(lookupB.entry.fh);
  const oldKept = readOldAfter.ok && readOldAfter.resolved_name === SC.rename_dst && readOldAfter.text_utf8 === oldText;
  check("旧句柄读到原文件（现名 0-b，正文逐字不变）", oldKept,
    `resolved=${readOldAfter.resolved_name}；正文与变异前完全一致=${readOldAfter.text_utf8 === oldText}`);
  check("0-b 的句柄 == b 旧句柄", lookup0b.ok && lookup0b.entry.fh === fhOld,
    `lookup(${SC.rename_dst}).fh == 首页 b.fh`);
  check("新 b 的句柄 != 旧 b 句柄", lookupB.ok && lookupB.entry.fh !== fhOld,
    `新 b fh=${lookupB.entry.fh.slice(0, 20)}… vs 旧 fh=${fhOld.slice(0, 20)}…`);
  check("新 b 正文是新内容标记", readNewB.ok && (readNewB.text_utf8 || "").includes(SC.new_b_marker),
    `新 b 正文首行：${(readNewB.text_utf8 || "").split("\n")[0]}`);
  addTlStep(tl, "步骤 5 · 打开 b 的旧句柄 + 对照新 b / 0-b", oldKept ? "ok" : "bad",
    `旧句柄 READ -> 当前名「${readOldAfter.resolved_name}」，正文仍是 ${SC.old_b_marker}\n` +
    `lookup(0-b) 句柄 == 旧句柄；lookup(b) 是新 inode ${lookupB.entry.fileid}，正文含 ${SC.new_b_marker}`,
    { old_handle_read: readOldAfter, lookup_0b: lookup0b, lookup_new_b: lookupB, read_new_b: readNewB });

  // 5) 旧游标续读（关键分叉）
  const contReq = { cookie: p1.next_cookie, cookieverf: p1.cookieverf, page_size: SC.page_size };
  const cont = await rpcReadDirPlus(contReq);
  let rescanHappened = false;
  let cursorPathNames = null; // 走旧游标路径得到的完整列表
  let rescanNames = null;

  if (policy === "strict") {
    const bad = cont.ok === false && cont.status === 10003;
    check("旧 cookie+verf 续读返回 NFS3ERR_BAD_COOKIE(10003)", bad,
      cont.ok ? `意外成功：[${(cont.entries||[]).map(e=>e.name).join(",")}]` : `${cont.status_name}：${cont.error}`);
    addTlStep(tl, "步骤 6 · 用旧成对游标续读（cookie=2 + 旧 verifier）", bad ? "bad" : "warn",
      bad ? `收到 ${cont.status_name}（${cont.status}）：${cont.error}` : "未返回 BAD_COOKIE",
      cont);
    if (bad) {
      rescanHappened = true;
      const fresh = await freshFullScan("strict");
      rescanNames = fresh.names;
      cursorPathNames = null; // 旧游标被拒，原列表未能续完
      scan.history = fresh.reqs.map((req, i) => ({ req, res: fresh.pages[i] }));
      scan.viewIndex = 0; renderScanView();
      const expected = ["0-b", "a", "b", "c", "d"];
      check("重扫完整列表 == [0-b, a, b, c, d]（字典序，0-b 排最前）",
        JSON.stringify(rescanNames) === JSON.stringify(expected),
        `实际重扫列表：[${rescanNames.join(", ")}]`);
      addTlStep(tl, "步骤 7 · 客户端从 cookie=0 重扫并逐页读完", "info",
        `重扫共 ${fresh.pages.filter(p=>p.ok).length} 页，完整列表：[${rescanNames.join(", ")}]\n` +
        `首页即 [0-b, a]（改名后的 0-b 因 '0' < 'a' 排在最前），新 b 与 c、d 在后。`,
        fresh.pages);
    }
  } else {
    const okCont = cont.ok === true && cont.status === 0;
    const contNames = (cont.entries || []).map((e) => e.name);
    check("快照旧游标续读成功，返回原版第二页 [c, d] 且 eof=true",
      okCont && contNames.join(",") === "c,d" && cont.eof === true,
      `实际：[${contNames.join(", ")}] eof=${cont.eof} mode=${cont.verifier_mode}`);
    addTlStep(tl, "步骤 6 · 用旧成对游标续读快照（cookie=2 + 快照 verifier）", okCont ? "ok" : "bad",
      okCont ? `返回 [${contNames.join(", ")}]，eof=true；${cont.note}` : JSON.stringify(cont), cont);
    if (okCont) {
      scan.history.push({ req: contReq, res: cont });
      scan.viewIndex = scan.history.length - 1; renderScanView();
      cursorPathNames = [...page1Names, ...contNames];
      check("一次扫描完整取自同一版目录 == [a, b, c, d]",
        cursorPathNames.join(",") === "a,b,c,d", `旧游标拼出的完整列表：[${cursorPathNames.join(", ")}]`);
      const fresh = await freshFullScan("snapshot");
      rescanNames = fresh.names;
      check("变更后全新扫描反映新目录 == [0-b, a, b, c, d]",
        JSON.stringify(rescanNames) === JSON.stringify(["0-b", "a", "b", "c", "d"]),
        `新扫描列表：[${rescanNames.join(", ")}]`);
      addTlStep(tl, "步骤 7 · 另起全新快照扫描对照当前目录", "info",
        `新列表：[${rescanNames.join(", ")}]；旧快照 #${cont.snapshot_seq} 仍冻结 [a,b,c,d]。`,
        fresh.pages);
    }
  }

  const pass = checks.every((c) => c.ok);
  const summary = { policy, checks, pass, rescanHappened, cursorPathNames, rescanNames,
    oldText, newText: readNewB.text_utf8 || "", fhOld, fhNew: lookupB.entry?.fh };
  addConclusion(tl, pass,
    `策略 ${policy}：${rescanHappened ? "旧游标被拒 → 已重扫" : "旧游标继续原列表，未重扫"}；` +
    `关键核对 ${checks.filter((c) => c.ok).length}/${checks.length} 通过。`);
  return summary;
}

function renderDualConclusion(tl, r1, r2) {
  const allPass = r1.pass && r2.pass;
  const div = document.createElement("div");
  div.className = `tl-conclusion ${allPass ? "pass" : "fail"}`;
  div.innerHTML = "";
  div.textContent =
    `双策略对照完成：严格模式 ${r1.pass ? "✓" : "✗"}（${r1.rescanHappened ? "发生重扫，新列表 [" + r1.rescanNames.join(", ") + "]" : "未重扫"}）；` +
    `快照模式 ${r2.pass ? "✓" : "✗"}（旧游标续完原列表 [${(r2.cursorPathNames || []).join(", ")}]，未重扫；新扫描 [${r2.rescanNames.join(", ")}]）。` +
    `两种模式下旧 b 句柄都读到原始正文，新 b 都是新 inode。`;
  tl.appendChild(div);
}

/* ------------------------------------------------------------- wiring */
function init() {
  $("create-content").value = SC.new_b_content;
  $("write-content").value = "这是通过 WRITE 接口覆盖 a 的演示正文（inode 不变，目录代际不变）。\n";

  $("btn-start").addEventListener("click", async () => {
    try { await startScan(); toast("首页已加载：a、b（每页 2 条）", "ok"); }
    catch (e) { toast(e.message, "err"); }
  });
  $("btn-next").addEventListener("click", () => nextPage().catch((e) => toast(e.message, "err")));
  $("btn-prev").addEventListener("click", () => prevPage().catch((e) => toast(e.message, "err")));
  $("btn-reset-scan").addEventListener("click", () => {
    scan.history = []; scan.viewIndex = -1;
    $("entries-body").innerHTML = `<tr class="placeholder"><td colspan="6">游标显示已清空。点击「开始 / 回到首页」重新扫描。</td></tr>`;
    $("raw-request").textContent = "// 尚无请求";
    $("raw-response").textContent = "// 尚无响应";
    $("cur-cookie").textContent = "—"; $("cur-verf").textContent = "—";
    $("cur-mode").textContent = "—"; $("cur-version").textContent = "—";
    $("page-indicator").textContent = "尚未扫描";
    $("btn-prev").disabled = true; $("btn-next").disabled = true;
  });

  $("btn-read-fh").addEventListener("click", () => {
    const fh = $("read-fh").value.trim();
    if (!fh) return toast("请先填写或选择一个句柄", "err");
    readHandle(fh);
  });
  $("read-fh").addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); $("btn-read-fh").click(); } });

  $("form-rename").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const r = await api("/api/ops/rename", { method: "POST", body: { src: $("rename-src").value, dst: $("rename-dst").value } });
      toast(r.message, "ok"); refreshState();
    } catch (err) { toast(err.message, "err"); }
  });
  $("form-create").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const r = await api("/api/ops/create", { method: "POST", body: { name: $("create-name").value, content: $("create-content").value } });
      toast(r.message, "ok"); refreshState();
    } catch (err) { toast(err.message, "err"); }
  });
  $("form-write").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const r = await api("/api/ops/write", { method: "POST", body: { name: $("write-name").value, content: $("write-content").value } });
      toast(r.message, "ok"); refreshState();
    } catch (err) { toast(err.message, "err"); }
  });
  $("btn-reset").addEventListener("click", async () => {
    try {
      const r = await api("/api/reset", { method: "POST", body: {} });
      toast(r.message, "ok");
      scan.history = []; scan.viewIndex = -1; renderScanView();
      refreshState();
    } catch (err) { toast(err.message, "err"); }
  });
  $("btn-refresh-state").addEventListener("click", refreshState);

  // ------------------------------------------------------- SETATTR 面板接线
  if (CFG.staging_quota_default_bytes) {
    $("sa-quota").value = CFG.staging_quota_default_bytes;
  }
  $("btn-sa-lookup").addEventListener("click", () => {
    saLookup().catch((e) => toast(e.message, "err"));
  });
  $("sa-name").addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); saLookup().catch((err) => toast(err.message, "err")); }
  });
  $("btn-sa-submit").addEventListener("click", () => {
    saSubmit().catch((e) => toast(e.message, "err"));
  });
  $("btn-sa-selftest").addEventListener("click", () => {
    runSetattrSelfTest().catch((e) => {
      addTlStep($("sa-timeline"), "SETATTR 自检异常", "bad", e.stack || String(e));
    });
  });
  document.querySelectorAll(".sa-quota-preset").forEach((b) => {
    b.addEventListener("click", () => { $("sa-quota").value = b.dataset.quota; });
  });
  $("btn-sa-now").addEventListener("click", () => {
    const d = new Date();
    $("sa-mtime-sec").value = Math.floor(d.getTime() / 1000);
    $("sa-mtime-nsec").value = 0;
  });
  $("btn-sa-keep-mtime").addEventListener("click", () => {
    if (!saState.attrs) { toast("请先 LOOKUP 载入文件属性", "err"); return; }
    $("sa-mtime-sec").value = saState.attrs.mtime.seconds;
    $("sa-mtime-nsec").value = saState.attrs.mtime.nanoseconds;
    toast("mtime 已填为 LOOKUP 所见值（秒+纳秒）", "ok");
  });

  $("btn-run-selected").addEventListener("click", async () => {
    const tl = $("timeline");
    try { setScenarioButtonsBusy(true); await runOneRound(currentPolicy(), tl); }
    catch (e) { addTlStep(tl, "场景执行异常", "bad", e.stack || String(e)); }
    finally { setScenarioButtonsBusy(false); refreshState(); }
  });
  $("btn-run-dual").addEventListener("click", async () => {
    const tl = $("timeline");
    tl.innerHTML = "";
    try {
      setScenarioButtonsBusy(true);
      const r1 = await runOneRound("strict", tl);
      await sleep(200);
      const r2 = await runOneRound("snapshot", tl);
      renderDualConclusion(tl, r1, r2);
    } catch (e) { addTlStep(tl, "双策略执行异常", "bad", e.stack || String(e)); }
    finally { setScenarioButtonsBusy(false); refreshState(); }
  });

  refreshState();
  pollTimer = setInterval(refreshState, 3000);
}

document.addEventListener("DOMContentLoaded", init);
