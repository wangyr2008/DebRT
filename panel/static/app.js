/* DebRT 管理后台前端逻辑
 * - 视觉结构对齐 v5 设计稿；数据全部来自 /api/*（真实模式）或内置 mock（--mock 预览）。
 * - 约定：所有变更请求带 X-DebRT 头（CSRF）；错误统一 {code,message,hint}。 */
(function () {
"use strict";

var root = document.getElementById("router-ui");
if (!root) return;
srRenderIcons(root);

/* ===================== 基础工具 ===================== */
function $(sel) { return root.querySelector(sel); }
function $id(id) { return document.getElementById(id); }
function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
    return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
  });
}
function btnBusy(btn, on, label) {
  if (!btn) return;
  if (on) {
    btn.dataset.label = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = '<span class="ru-spin"></span>' + (label ? esc(label) : "");
  } else {
    btn.disabled = false;
    btn.innerHTML = btn.dataset.label || label || "";
  }
  srRenderIcons(btn);
}

var toastBox = $id("ru-toasts");
function toast(kind, title, hint) {
  var el = document.createElement("div");
  el.className = "ru-toast " + (kind === "ok" ? "ok" : "err");
  el.innerHTML = '<i data-lucide="' + (kind === "ok" ? "check" : "info") + '"></i>' +
    '<div><div class="tt">' + esc(title) + "</div>" +
    (hint ? '<div class="th">' + esc(hint) + "</div>" : "") + "</div>";
  toastBox.appendChild(el);
  srRenderIcons(el);
  setTimeout(function () { el.style.opacity = "0"; el.style.transition = "opacity .3s"; }, 4600);
  setTimeout(function () { el.remove(); }, 5000);
}
function showBad(id, msg) {
  var el = $id(id);
  if (!el) return;
  el.textContent = msg || "";
  el.classList.toggle("show", !!msg);
}
/* 版本号在三个位置出现：桌面侧栏（ru-sidever）、窄屏头部（ru-mver）、
   登录页副标题（ru-lsub，格式不同单独写）。统一走这里，别只改一处——
   v0.1.116 之前窄屏头部压根没有版本元素，手机上完全看不到版本。 */
function setVersion(v) {
  var t = v ? "V" + v : "—";
  ["ru-sidever", "ru-mver"].forEach(function (id) {
    var el = $id(id);
    if (el) el.textContent = t;
  });
}
/* ===================== iOS 视口复位 =====================
 * Safari 聚焦 font-size < 16px 的输入框会整页放大，且失焦后经常不缩回：
 * 「登录页点密码框页面变大 → 登录进后台还是放大的」。CSS 已把触屏输入框提到
 * 16px 根治，这里再兜一层——失焦/切页时临时写 maximum-scale=1 强制缩回 1.0，
 * 150ms 后恢复，正常双指缩放不受影响。 */
var VIEWPORT_BASE = "width=device-width, initial-scale=1, viewport-fit=cover";
var zoomTimer = null;
function resetViewportZoom() {
  var m = document.querySelector('meta[name="viewport"]');
  if (!m) return;
  /* 没被放大就别动 meta：改写 viewport 会让 iOS 重新跑一遍文字自动放大，
     小字号（登录页副标题 12.5px）会突然变大且不缩回。scale 已经是 1 时
     本来也没有「复位」这回事，跳过是安全的。 */
  var vv = window.visualViewport;
  if (vv && vv.scale && Math.abs(vv.scale - 1) < 0.01) return;
  if (zoomTimer) clearTimeout(zoomTimer);
  m.setAttribute("content", VIEWPORT_BASE + ", maximum-scale=1");
  zoomTimer = setTimeout(function () {
    m.setAttribute("content", VIEWPORT_BASE);
    zoomTimer = null;
  }, 150);
}
document.addEventListener("focusout", function (e) {
  var t = e.target;
  if (t && (t.tagName === "INPUT" || t.tagName === "SELECT" || t.tagName === "TEXTAREA")) resetViewportZoom();
}, true);

/* ===================== API ===================== */
var API = {
  get: function (path) { return request("GET", path); },
  post: function (path, body, opts) { return request("POST", path, body, opts); },
};
function request(method, path, body, opts) {
  opts = opts || {};
  var headers = { "X-DebRT": "1" };
  if (opts.raw) headers["X-Filename"] = opts.filename || "upload.bin";
  if (opts.confirm) headers["X-DebRT-Confirm"] = "1";   /* B-06：破坏性上传（恢复备份）API 层校验此头 */
  if (opts.headers) Object.keys(opts.headers).forEach(function (k) { headers[k] = opts.headers[k]; });
  var init = { method: method, headers: headers, credentials: "same-origin" };
  if (body !== undefined && body !== null) {
    if (opts.raw) { init.body = body; }
    else { headers["Content-Type"] = "application/json"; init.body = JSON.stringify(body); }
  }
  return fetch(path, init).then(function (res) {
    var ct = res.headers.get("Content-Type") || "";
    if (ct.indexOf("application/json") < 0) {
      if (res.status === 401) { setLogged(false); throw { code: "UNAUTH", message: "登录已过期", hint: "请重新登录" }; }
      if (!res.ok) throw { code: "HTTP_" + res.status, message: "服务器返回异常状态 " + res.status, hint: "请刷新页面重试；若持续出现请查看面板日志 journalctl -u dert-panel" };
      return res.blob();
    }
    return res.json().then(function (data) {
      if (!res.ok || data.ok === false) {
        if (res.status === 423) data.locked = true;
        if (res.status === 401) {
          /* 401 先透传后端消息（登录页错密码是"管理密码不正确"而非"登录已过期"，
             2026-11 自测发现）；仅空消息时兜底。过期登出侧效应照旧（登录页上无副作用） */
          if (path !== "/api/login") setLogged(false);
          if (!data.message) { data.message = "登录已过期"; data.hint = "请重新登录"; }
        }
        throw data;
      }
      return data;
    });
  });
}
function apiFail(err) {
  var msg = (err && err.message) || "请求失败";
  var hint = (err && err.hint) || "";
  toast("err", msg, hint);
  return err;
}

/* ===================== 登录态 ===================== */
var loginEl = $id("ru-login"), shellEl = $id("ru-shell");
function setLogged(v, page) {
  LOGGED = v;  // 登出后停掉轮询（审计 C-10）
  var boot = document.getElementById("ru-boot");
  if (boot) boot.remove();
  loginEl.hidden = v;
  shellEl.hidden = !v;
  if (v) {
    var last = null;
    try { last = localStorage.getItem("sr_page"); } catch (e) {}
    show(page || last || "overview");   // 刷新/重登后回到离开时的页面；
    // 当前页数据由页面 loader 拉取——此处不再调 loadAll()（L7：/api/status 曾双发）
  }
}
var loginBad = $id("ru-loginbad"), loginBtn = $id("ru-loginbtn");
$id("ru-loginform").addEventListener("submit", function (e) {
  e.preventDefault();
  var pwd = $id("ru-loginpwd").value;
  if (!pwd) { loginFail("请输入管理密码", ""); return; }
  btnBusy(loginBtn, true, "登录中…");
  API.post("/api/login", { password: pwd }).then(function (r) {
    btnBusy(loginBtn, false);
    $id("ru-loginpwd").value = "";
    loginBad.classList.remove("show");
    resetViewportZoom();      // 登录页常是"放大状态"的来源，切进后台时一并复位
    setLogged(true);
  }).catch(function (err) {
    btnBusy(loginBtn, false);
    /* 无 code = 网络层失败（fetch 直接 reject），此时说"密码错误"会把人带沟里 */
    if (!err || !err.code) { loginFail("无法连接到路由器", "请确认设备仍在路由器 Wi-Fi 内，稍后重试"); return; }
    loginFail(err.message || "登录失败", err.hint || "");
  });
});
function loginFail(msg, hint) {
  loginBad.textContent = hint ? msg + "：" + hint : msg;
  loginBad.classList.add("show");
}

/* ===================== 页面导航 ===================== */
var titles = { overview: "系统概览", network: "网络设置", devices: "设备列表", security: "安全中心", containers: "容器管理", tools: "其他工具", backup: "备份与升级" };
var loaders = {};
function show(id) {
  if (!titles[id]) return;
  try { localStorage.setItem("sr_page", id); } catch (e) {}   // 刷新后回到当前页
  var pages = root.querySelectorAll(".ru-page");
  for (var i = 0; i < pages.length; i++) pages[i].classList.toggle("active", pages[i].id === "pg-" + id);
  var navs = root.querySelectorAll("[data-nav]");
  for (var j = 0; j < navs.length; j++) navs[j].classList.toggle("active", navs[j].getAttribute("data-nav") === id);
  $id("ru-pagetitle").textContent = titles[id];
  if (loaders[id]) loaders[id]();
}
var navs = root.querySelectorAll("[data-nav]");
for (var i = 0; i < navs.length; i++) (function (n) {
  n.addEventListener("click", function () { show(n.getAttribute("data-nav")); });
})(navs[i]);

/* 手机窄屏：与设计稿一致（无横向滚动、表格堆叠）。类名加在 .ru-shell 上（与设计稿相同）。 */
function applyNarrow() {
  var shell = root.querySelector(".ru-shell");
  if (shell) shell.classList.toggle("ru-narrow", matchMedia("(max-width: 820px)").matches);
}
matchMedia("(max-width: 820px)").addEventListener ? matchMedia("(max-width: 820px)").addEventListener("change", applyNarrow) : matchMedia("(max-width: 820px)").addListener(applyNarrow);
/* resize 兜底：部分环境（如内嵌浏览器快速切视口）matchMedia change 事件不触发，
   窄屏类名丢失会让移动端整页横向溢出（真机截图实测 2026-11） */
window.addEventListener("resize", applyNarrow);
applyNarrow();

/* ===================== 分段控件（DNS 自动/手动等） ===================== */
function bindSeg(segId, onChange) {
  var seg = $id(segId);
  if (!seg) return;
  var btns = seg.querySelectorAll("button");
  for (var b = 0; b < btns.length; b++) (function (btn) {
    btn.addEventListener("click", function () {
      for (var x = 0; x < btns.length; x++) btns[x].classList.toggle("on", btns[x] === btn);
      for (var y = 0; y < btns.length; y++) {
        var tid = btns[y].getAttribute("data-show");
        if (tid) { var el = $id(tid); if (el) el.hidden = !btns[y].classList.contains("on"); }
      }
      if (onChange) onChange(segValue(seg));
    });
  })(btns[b]);
}
function segValue(seg) {
  var on = seg.querySelector("button.on");
  return on ? (on.getAttribute("data-value") || on.textContent.trim()) : null;
}
function setSeg(segId, value) {
  var seg = $id(segId);
  if (!seg) return;
  var btns = seg.querySelectorAll("button");
  for (var b = 0; b < btns.length; b++) {
    var v = btns[b].getAttribute("data-value") || btns[b].textContent.trim();
    var on = (v === value);
    btns[b].classList.toggle("on", on);
    var tid = btns[b].getAttribute("data-show");
    if (tid) { var el = $id(tid); if (el) el.hidden = !on; }
  }
}

/* ===================== 状态缓存 ===================== */
var CFG = null;      // GET /api/config
var STATUS = null;   // GET /api/status
var LOGGED = false;

function loadAll() {
  refreshStatus();
  refreshConfig();
}
function refreshStatus() {
  return API.get("/api/status").then(function (st) {
    STATUS = st; LOGGED = true;
    renderOverview(st);
    return st;
  }).catch(function (e) { if (e.code !== "UNAUTH") apiFail(e); });
}
function refreshConfig() {
  return API.get("/api/config").then(function (cfg) {
    CFG = cfg;
    renderNetwork(cfg);
    renderSecurity(cfg);
    renderBackup(cfg);
    return cfg;
  }).catch(function (e) { if (e.code !== "UNAUTH") apiFail(e); });
}

/* ===================== 1 系统概览 ===================== */
/* 出口质量：数据来自 priv/wanq.py 每 60 秒写的快照，面板只读。
   判定阈值在服务端（丢包 ≥20% 或 平均 RTT ≥200ms），前端不重复实现，
   否则两处判据迟早漂移。 */
function fmtAge(sec) {
  if (sec < 60) return Math.max(0, Math.round(sec)) + " 秒";
  if (sec < 3600) return Math.round(sec / 60) + " 分钟";
  return Math.round(sec / 3600) + " 小时";
}
function renderWanq(q) {
  q = q || {};
  var ids = ["ov-q4-loss", "ov-q4-rtt", "ov-q6-loss", "ov-q6-rtt"];
  var badge = $id("ov-q-badge"), hint = $id("ov-q-hint");
  if (!badge) return;
  if (!q.updated) {
    badge.textContent = "暂无数据";
    badge.className = "ru-badge";
    for (var i = 0; i < ids.length; i++) $id(ids[i]).textContent = "—";
    hint.textContent = "定时器尚未跑过（开机约 2 分钟后出第一份数据）。";
    return;
  }
  var bad = q.state === "degraded";
  badge.textContent = bad ? "出口劣化" : "出口正常";
  badge.className = "ru-badge" + (bad ? " red" : " green");

  var v4 = q.v4 || {}, v6 = q.v6 || {};
  function pct(v) { return v == null ? "—" : v + "%"; }
  function ms(v) { return v == null ? "—" : Math.round(v) + " ms"; }
  var v6off = v6.s6 === "off";
  $id("ov-q4-loss").textContent = v4.s4 === "off" ? "—" : pct(v4.loss);
  $id("ov-q4-rtt").textContent = v4.s4 === "off" ? "—" : ms(v4.avg_ms);
  $id("ov-q6-loss").textContent = v6off ? "未启用" : pct(v6.loss);
  $id("ov-q6-rtt").textContent = v6off ? "未启用" : ms(v6.avg_ms);

  var now = Date.now() / 1000;
  var parts = [];
  if (v4.target) parts.push("v4 目标 " + v4.target);
  if (!v6off && v6.target) parts.push("v6 目标 " + v6.target);
  parts.push("更新于 " + fmtAge(Math.max(0, now - q.updated)) + "前");
  if (bad && q.since) parts.push("已持续 " + fmtAge(Math.max(0, now - q.since)));
  hint.textContent = parts.join(" · ") + "。丢包 ≥20% 或延迟 ≥200ms 判为劣化；只在状态变化时写事件（wan_quality_drop / wan_quality_ok）。";
}
function renderOverview(st) {
  var ok = st.wan && st.wan.state === "up";
  var dot = $id("ov-hero-dot");
  dot.className = "ru-dot" + (ok ? " on" : "");
  $id("ov-hero-text").textContent = ok ? "互联网已连接" : (st.wan && st.wan.connecting ? "正在连接…" : "互联网未连接");
  var modeName = { pppoe: "PPPoE 宽带拨号", dhcp: "DHCP 自动获取", static: "静态 IP" };
  var meta = modeName[st.wan && st.wan.mode] || "—";
  if (st.wan && st.wan.ip) meta += " · IP " + st.wan.ip;
  if (st.wan && st.wan.session_s != null) meta += " · 已连接 " + fmtDur(st.wan.session_s);
  $id("ov-hero-meta").textContent = meta;
  var badge = $id("ov-hero-badge");
  badge.textContent = st.system_ok ? "运行正常" : "部分异常";
  badge.className = "ru-badge" + (st.system_ok ? " green" : " red");
  /* 上次收敛失败提示（converge_failed 标记由 apply/收敛落盘，成功时清除） */
  var warnBox = $id("ov-converge-warn");
  if (warnBox) warnBox.hidden = !st.converge_failed;

  $id("ov-devices").textContent = (st.stats.devices != null ? st.stats.devices : "—") + " 台";
  $id("ov-cpu").textContent = st.stats.cpu != null ? st.stats.cpu + "%" : "—";
  $id("ov-cputemp").textContent = st.stats.cpu_temp != null ? st.stats.cpu_temp + "℃" : "—";
  $id("ov-mem").textContent = st.stats.mem != null ? st.stats.mem + "%" : "—";
  var diskEl = $id("ov-disktemp");
  diskEl.textContent = st.stats.disk_temp != null ? st.stats.disk_temp + "℃" : "—";
  diskEl.title = st.disk_temp_note || (st.stats.disk_temp != null ? "SMART 读取" : "需安装 smartmontools");
  $id("ov-uptime").textContent = st.stats.uptime_s != null ? fmtDur(st.stats.uptime_s) : "—";

  /* 只读上网信息 */
  var w = st.wan || {}, v6 = st.ipv6 || {};
  function kv(k, v, sep) { return '<div class="ru-kv' + (sep ? " sep" : "") + '"><span class="k">' + esc(k) + '</span><span class="v">' + esc(v == null || v === "" ? "—" : v) + "</span></div>"; }
  var dns = (w.dns || []).join("，");
  var html =
    kv("连接类型", modeName[w.mode] || "—") +
    kv("IP 地址", w.ip) + kv("子网掩码", w.mask) + kv("默认网关", w.gw) + kv("DNS 服务器", dns) +
    (v6.enabled ? kv("IPv6 连接类型", { native: "Native（原生）", nat6: "NAT6", static: "静态 IPv6" }[v6.mode] || v6.mode, true) +
      kv("IPv6 地址", v6.addr) + kv("IPv6 DNS", (v6.dns || []).join("，")) : "");
  $id("ov-net").innerHTML = html;

  /* 两条只在「配置看着正常、实际不通」时才出现的告警。放在这里而不是日志里，
     因为这两种情况用户根本不会去翻日志：
       · PD 只给了 /64 → LAN 分不到独立前缀（子网 0 已被 WAN 占用）；
       · DHCP 拿到的 WAN 地址落在 LAN 网段内 → 路由冲突。 */
  var pdw = $id("ov-pd-warn"), pdt = $id("ov-pd-warn-text");
  if (pdw) {
    pdw.hidden = !(v6.enabled && v6.pd_too_small);
    if (!pdw.hidden && pdt) {
      pdt.textContent = "运营商只委派了 /" + (v6.pd_prefixlen || "?") +
        " 前缀，局域网分不到独立的 IPv6 网段（委派里的子网 0 已被 WAN 占用）。" +
        "请到「网络设置 → IPv6 设置」改用 NAT6 模式，或向运营商确认能否下发更长的前缀。";
    }
  }
  /* sing-box API 对局域网开放 + 弱口令。这份配置属 sub-store，DebRT 只读，
     所以只告警不动手——但必须说出来：否则「面板看着一切正常」而局域网里
     任何设备都能改代理节点。 */
  var saw = $id("ov-sbapi-warn"), sal = $id("ov-sbapi-listen");
  if (saw) {
    var api = st.singbox_api || {};
    saw.hidden = !api.weak;
    if (!saw.hidden && sal) sal.textContent = (api.listen || "0.0.0.0") + ":" + (api.port || "?");
  }
  var lcw = $id("ov-lanconflict-warn"), lci = $id("ov-lanconflict-ip");
  if (lcw) {
    lcw.hidden = !(st.wan && st.wan.lan_conflict);
    if (!lcw.hidden && lci) lci.textContent = st.wan.ip || "—";
  }

  var nb = $id("ov-net-badge");
  nb.textContent = ok ? "已联网" : "未联网";
  nb.className = "ru-badge" + (ok ? " green" : "");

  /* 网口状态 */
  $id("ov-ports-sub").textContent = (st.ports || []).length + " 个网口的物理连接与角色";
  var ports = st.ports || [];
  var ph = "";
  for (var i = 0; i < ports.length; i++) {
    var p = ports[i];
    var roleBadge = p.role === "wan" ? '<span class="ru-badge blue">WAN</span>'
      : p.role === "lan" ? '<span class="ru-badge">LAN</span>' : '<span class="ru-badge">未使用</span>';
    var stat = p.link ? '<span class="ru-dot on"></span>' + esc(p.speed || "已连接")
      : '<span class="ru-dot"></span>' + (p.role === "none" ? "未绑定" : "未连接");
    ph += '<div class="ru-port"><i data-lucide="ethernet-port"></i><div class="pname">' + esc(p.name.toUpperCase()) + " " + roleBadge +
      '</div><div class="pstat">' + stat + "</div></div>";
  }
  $id("ov-ports").innerHTML = ph || '<div class="ru-empty">未检测到网口</div>';
  srRenderIcons($id("ov-ports"));
  renderWanq(st.wanq);
  $id("ru-sidefoot-text").textContent = "管理员已登录";
  /* 登录页副标题只显示版本号（会话加载时写一次）；这里不再写 LAN IP——
     状态轮询会覆盖它，登出后登录页就会重新冒出 IP（真机实测） */
  setVersion(st.version);
  $id("ver-now").value = "V" + (st.version || "—") + (st.build ? "（Build " + st.build + "）" : "");
}
loaders.overview = refreshStatus;
loaders.network = refreshConfig;
loaders.security = refreshConfig;
loaders.backup = refreshConfig;
/* 窄屏类三重保险（实测部分内嵌浏览器/异常环境 resize 与 matchMedia change 均不触发）：
   8s 轮询顺带校正一次 applyNarrow，代价可忽略 */
setInterval(function () {
  if (LOGGED && document.visibilityState !== "hidden") { applyNarrow(); refreshStatus(); }
}, 8000);

/* ===================== 2 网络设置 ===================== */
function chipHTML(role, p) {
  return '<label class="ru-check"><input type="checkbox" class="ru-cb" data-role="' + role + '" data-port="' + esc(p.name) + '"' +
    (role === "wan" ? (p.wan ? " checked" : "") : (p.lan ? " checked" : "")) + ">" + esc(p.name.toUpperCase()) + "</label>";
}
function renderNetwork(cfg) {
  /* 网口绑定 */
  var wanHTML = "", lanHTML = "";
  (cfg.ports || []).forEach(function (p) { wanHTML += chipHTML("wan", p); lanHTML += chipHTML("lan", p); });
  $id("bind-wan").innerHTML = wanHTML;
  $id("bind-lan").innerHTML = lanHTML;
  bindExclusiveChecks();

  var w = cfg.wan, v6 = cfg.ipv6, lan = cfg.lan, dh = cfg.dhcp, q = cfg.qos;
  $id("sel-wanmode").value = w.mode;
  onWanModeChange(w.mode);
  $id("pppoe-user").value = w.username || "";
  $id("pppoe-pass").value = ""; $id("pppoe-pass").placeholder = w.has_password ? "已保存，留空保持不变" : "请输入宽带密码";
  $id("wan-ip").value = w.ip || ""; $id("wan-mask").value = w.mask || ""; $id("wan-gw").value = w.gw || "";
  setSeg("seg-wandns", w.dns_mode || "auto");
  $id("wan-dns1").value = (w.dns && w.dns[0]) || ""; $id("wan-dns2").value = (w.dns && w.dns[1]) || "";

  $id("v6-enable").checked = !!v6.enabled;
  var storedV6Mode = v6.mode || "native";
  $id("sel-v6mode").value = storedV6Mode;
  onWanModeChange($id("sel-wanmode").value);   /* A-01/A-02：回显时同步 NAT6 可用性 */
  /* N-07：存量配置与新规则冲突（如旧 nat6 + 现 PPPoE）时下拉被重置——必须显式提示，
     否则用户没动它直接保存会提交重置后的值并被拒，且看不出任何变化 */
  $id("v6-conflict-note").hidden = ($id("sel-v6mode").value === storedV6Mode);
  onV6ModeChange();
  setSeg("seg-v6dns", v6.dns_mode || "auto");
  $id("v6-dns1").value = (v6.dns && v6.dns[0]) || ""; $id("v6-dns2").value = (v6.dns && v6.dns[1]) || "";
  $id("v6-addr").value = v6.addr || ""; $id("v6-gw").value = v6.gw || ""; $id("v6-prefix").value = v6.prefix || "";

  $id("lan-ip").value = lan.ip;
  var _ms = $id("lan-mask");
  _ms.value = lan.mask;
  if (_ms.value !== lan.mask) {
    /* P3-05：存量掩码（/25–/30，v0.1.35 前的下拉选项）不在选项里会让 value 变
       空串——用户什么都没改点保存也会报"掩码 '' 无效"。动态插一项如实回显，
       保存时由后端给出明确指引（改选 255.255.255.0）。 */
    var _opt = document.createElement("option");
    _opt.value = lan.mask;
    _opt.textContent = lan.mask + "（存量掩码，请改选 255.255.255.0）";
    _ms.appendChild(_opt);
    _ms.value = lan.mask;
  }
  $id("dhcp-enable").checked = !!dh.enabled;
  $id("dhcp-start").value = dh.pool_start; $id("dhcp-end").value = dh.pool_end;
  $id("dhcp-lease").value = dh.lease;
  $id("dhcp-pre1").textContent = lanPrefix(lan.ip) + "."; $id("dhcp-pre2").textContent = lanPrefix(lan.ip) + ".";
  $id("dhcp-dns1").value = dh.dns1 || ""; $id("dhcp-dns2").value = dh.dns2 || ""; $id("dhcp-gw").value = dh.gw || "";

  renderStaticTable(cfg.static || []);

  $id("qos-enable").checked = !!q.enabled;
  $id("qos-down").value = q.down || ""; $id("qos-up").value = q.up || "";
  onQosToggle();
  showBad("msg-lanip", "");
}
function lanPrefix(ip) { var m = (ip || "").match(/^(\d+\.\d+)\.(\d+)\.\d+$/); return m ? m[1] + "." + m[2] : "192.168.10"; }

/* WAN/LAN 勾选互斥 + 每侧 ≥1 */
function bindExclusiveChecks() {
  var cbs = root.querySelectorAll('.ru-cb[data-role]');
  for (var i = 0; i < cbs.length; i++) (function (cb) {
    if (cb.dataset.bound) return;
    cb.dataset.bound = "1";
    cb.addEventListener("change", function () {
      var role = cb.getAttribute("data-role"), port = cb.getAttribute("data-port");
      var other = role === "wan" ? "lan" : "wan";
      var oc = root.querySelector('.ru-cb[data-role="' + other + '"][data-port="' + port + '"]');
      if (cb.checked && oc) oc.checked = false;
      /* A-03 前端约束：WAN 仅支持单口——勾第二个 WAN 自动取消第一个（此前保存才报错） */
      if (cb.checked && role === "wan") {
        var wans = root.querySelectorAll('.ru-cb[data-role="wan"]');
        for (var wq = 0; wq < wans.length; wq++) {
          if (wans[wq] !== cb && wans[wq].checked) {
            wans[wq].checked = false;
            showBad("msg-wan", "WAN 仅支持单口（多宽带负载均衡尚未支持）；已自动取消其他口的勾选");
          }
        }
      }
      if (!cb.checked) {
        var sibs = root.querySelectorAll('.ru-cb[data-role="' + role + '"]');
        var any = false;
        for (var q = 0; q < sibs.length; q++) if (sibs[q] !== cb && sibs[q].checked) any = true;
        if (!any) { cb.checked = true; showBad("msg-" + role, role === "wan" ? "至少需要保留 1 个 WAN 口" : "至少需要保留 1 个 LAN 口"); return; }
      }
      showBad("msg-" + role, "");
    });
  })(cbs[i]);
}
$id("btn-bind-save").addEventListener("click", function () {
  var btn = $id("btn-bind-save");
  var ports = [];
  root.querySelectorAll(".ru-cb[data-port]").forEach(function (cb) {
    var name = cb.getAttribute("data-port");
    var item = ports.find(function (p) { return p.name === name; });
    if (!item) { item = { name: name, wan: false, lan: false }; ports.push(item); }
    if (cb.getAttribute("data-role") === "wan") item.wan = cb.checked; else item.lan = cb.checked;
  });
  var wanN = ports.filter(function (p) { return p.wan; }).length;
  var lanN = ports.filter(function (p) { return p.lan; }).length;
  if (!wanN) { showBad("msg-wan", "至少需要保留 1 个 WAN 口"); return; }
  if (!lanN) { showBad("msg-lan", "至少需要保留 1 个 LAN 口"); return; }
  btnBusy(btn, true);
  API.post("/api/config/bind", { ports: ports }).then(function (r) {
    btnBusy(btn, false);
    toast("ok", "网口绑定已保存并生效", r.message || "");
    CFG.ports = ports; renderOverviewPortsOnly();
  }).catch(function (e) { btnBusy(btn, false); apiFail(e); });
});
function renderOverviewPortsOnly() {
  if (!STATUS) return;
  (STATUS.ports || []).forEach(function (p) {
    var np = (CFG.ports || []).find(function (x) { return x.name === p.name; });
    if (np) p.role = np.wan ? "wan" : (np.lan ? "lan" : "none");
  });
  renderOverview(STATUS);
}

function onWanModeChange(mode) {
  root.querySelectorAll("[data-wanblock]").forEach(function (el) {
    el.hidden = el.getAttribute("data-wanblock") !== mode;
  });
  // v6 模式可用性随上网方式联动：静态 WAN→仅静态 v6；PPPoE→Native/NAT6 可选（静态表单不适用）
  var nat = $id("sel-v6mode").querySelector('option[value="nat6"]');
  var sta = $id("sel-v6mode").querySelector('option[value="static"]');
  if (nat) nat.disabled = (mode === "static");
  if (sta) sta.disabled = (mode === "pppoe");
  if (mode === "static" && $id("sel-v6mode").value === "nat6") $id("sel-v6mode").value = "native";
  if (mode === "pppoe" && $id("sel-v6mode").value === "static") $id("sel-v6mode").value = "native";
}
$id("sel-wanmode").addEventListener("change", function () { onWanModeChange(this.value); });
bindSeg("seg-wandns");

$id("btn-wan-save").addEventListener("click", function () {
  var btn = this;
  var mode = $id("sel-wanmode").value;
  var data = {
    mode: mode,
    username: $id("pppoe-user").value.trim(),
    password: $id("pppoe-pass").value || undefined,
    dns_mode: segValue($id("seg-wandns")),
    dns1: $id("wan-dns1").value.trim(), dns2: $id("wan-dns2").value.trim(),
    ip: $id("wan-ip").value.trim(), mask: $id("wan-mask").value.trim(), gw: $id("wan-gw").value.trim(),
  };
  if (mode === "pppoe" && !data.username) { apiFail({ message: "请填写宽带账号", hint: "宽带账号通常为手机号或运营商提供的账号" }); return; }
  if (mode === "pppoe" && !data.password && !CFG.wan.has_password) { apiFail({ message: "请填写宽带密码", hint: "首次配置 PPPoE 需要填写宽带密码" }); return; }
  if (mode === "static") {
    if (!data.ip || !data.mask || !data.gw) { apiFail({ message: "静态 IP 模式需要填写 IP 地址、子网掩码与默认网关", hint: "三项均不能为空" }); return; }
  }
  if (data.dns_mode === "manual" && !data.dns1) { apiFail({ message: "手动配置 DNS 时，DNS 服务器 1 必填", hint: "可填运营商或公共 DNS，如 223.5.5.5" }); return; }
  btnBusy(btn, true);
  API.post("/api/config/wan", data).then(function (r) {
    btnBusy(btn, false);
    $id("pppoe-pass").value = "";
    toast("ok", "上网设置已保存并生效", (r.message || "") + (r.hint_singbox ? " " + r.hint_singbox : ""));
    refreshStatus(); refreshConfig();
  }).catch(function (e) { btnBusy(btn, false); apiFail(e); });
});

$id("v6-enable").addEventListener("change", onV6ModeChange);
$id("sel-v6mode").addEventListener("change", function () { $id("v6-conflict-note").hidden = true; onV6ModeChange(); });
function onV6ModeChange() {
  var en = $id("v6-enable").checked, mode = $id("sel-v6mode").value;
  $id("sel-v6mode").disabled = !en;
  $id("blk-v6static").hidden = !(en && mode === "static");
  $id("blk-v6gw").hidden = !(en && mode === "static");
}
bindSeg("seg-v6dns");
$id("btn-v6-save").addEventListener("click", function () {
  var btn = this;
  var data = {
    enabled: $id("v6-enable").checked,
    mode: $id("sel-v6mode").value,
    dns_mode: segValue($id("seg-v6dns")),
    dns1: $id("v6-dns1").value.trim(), dns2: $id("v6-dns2").value.trim(),
    addr: $id("v6-addr").value.trim(), gw: $id("v6-gw").value.trim(),
    prefix: $id("v6-prefix").value.trim(),
  };
  if (data.enabled && data.dns_mode === "manual" && !data.dns1) { apiFail({ message: "手动配置 DNS 时，DNS 服务器 1 必填", hint: "可填 240c::6666 等公共 IPv6 DNS" }); return; }
  if (data.enabled && data.mode === "static" && !data.prefix) { apiFail({ message: "静态 IPv6 模式需要填写 LAN IPv6 前缀", hint: "填运营商分配或自拟的 /64 前缀，如 2001:db8:abcd::/64" }); return; }
  btnBusy(btn, true);
  API.post("/api/config/ipv6", data).then(function (r) {
    btnBusy(btn, false); toast("ok", "IPv6 设置已保存并生效", r.message || "");
    refreshStatus(); refreshConfig();
  }).catch(function (e) { btnBusy(btn, false); apiFail(e); });
});

$id("btn-lan-save").addEventListener("click", function () {
  var btn = this;
  var ip = $id("lan-ip").value.trim(), mask = $id("lan-mask").value;
  if (ip === CFG.lan.ip && mask === CFG.lan.mask) { toast("ok", "LAN 设置未变化", "无需保存"); return; }
  if (!window.confirm("修改 LAN IP 后管理地址将变为 " + ip + "，本次浏览器需用新地址重新登录。DHCP 地址池将随新子网自动迁移。确定继续吗？")) return;
  btnBusy(btn, true);
  API.post("/api/config/lan", { ip: ip, mask: mask }).then(function (r) {
    btnBusy(btn, false);
    toast("ok", "LAN IP 已更新", "请使用新地址 " + ip + " 重新登录管理后台");
    refreshStatus(); refreshConfig();
  }).catch(function (e) { btnBusy(btn, false); apiFail(e); });
});

$id("dhcp-enable").addEventListener("change", function () { $id("dhcp-body").style.opacity = this.checked ? "1" : ".45"; });
$id("btn-dhcp-save").addEventListener("click", function () {
  var btn = this;
  var data = {
    enabled: $id("dhcp-enable").checked,
    pool_start: parseInt($id("dhcp-start").value, 10),
    pool_end: parseInt($id("dhcp-end").value, 10),
    lease: parseInt($id("dhcp-lease").value, 10),
    dns1: $id("dhcp-dns1").value.trim(), dns2: $id("dhcp-dns2").value.trim(), gw: $id("dhcp-gw").value.trim(),
  };
  if (!data.enabled) { /* 仅切换开关 */ }
  else if (!(data.pool_start >= 2 && data.pool_end <= 254 && data.pool_start <= data.pool_end)) {
    apiFail({ message: "地址池起止 IP 末段无效", hint: "末段需在 2–254 之间且起始 ≤ 结束" }); return;
  } else if (!(data.lease >= 1 && data.lease <= 10080)) {
    apiFail({ message: "租期无效", hint: "租期需在 1–10080 分钟（7 天）之间" }); return;
  }
  btnBusy(btn, true);
  API.post("/api/config/dhcp", data).then(function (r) {
    btnBusy(btn, false); toast("ok", "DHCP 设置已保存并生效", r.message || "");
    refreshConfig();
  }).catch(function (e) { btnBusy(btn, false); apiFail(e); });
});

function renderStaticTable(list) {
  var tb = $id("static-tbody");
  if (!list.length) { tb.innerHTML = '<tr><td colspan="4" class="ru-empty">暂无静态绑定，点击右上角「添加绑定」批量创建</td></tr>'; return; }
  var html = "";
  list.forEach(function (s, idx) {
    html += "<tr><td>" + esc(s.name) + '</td><td data-label="IP 地址">' + esc(s.ip) +
      '</td><td data-label="MAC 地址" class="mono">' + esc(s.mac) +
      '</td><td data-label="操作"><button class="ru-linkbtn" data-del-static="' + idx + '">移除</button></td></tr>';
  });
  tb.innerHTML = html;
  tb.querySelectorAll("[data-del-static]").forEach(function (b) {
    b.addEventListener("click", function () {
      var idx = parseInt(b.getAttribute("data-del-static"), 10);
      if (!window.confirm("确定移除静态绑定「" + list[idx].name + "」？正在使用该 IP 的设备将在租约到期后重新获取地址。")) return;
      var nl = list.slice(); nl.splice(idx, 1);
      API.post("/api/config/static", { list: nl }).then(function () {
        toast("ok", "静态绑定已移除"); CFG.static = nl; renderStaticTable(nl); loadLeases();
      }).catch(apiFail);
    });
  });
}

$id("qos-enable").addEventListener("change", onQosToggle);
function onQosToggle() { $id("qos-body").style.opacity = $id("qos-enable").checked ? "1" : ".45"; }
$id("btn-qos-save").addEventListener("click", function () {
  var btn = this;
  var data = { enabled: $id("qos-enable").checked, down: parseInt($id("qos-down").value, 10), up: parseInt($id("qos-up").value, 10) };
  if (data.enabled && (!(data.down >= 1 && data.down <= 10000) || !(data.up >= 1 && data.up <= 10000))) {
    apiFail({ message: "带宽值无效", hint: "上下行带宽需在 1–10000 Mbps 之间；请按宽带实际速率填写" }); return;
  }
  btnBusy(btn, true);
  API.post("/api/config/qos", data).then(function (r) {
    btnBusy(btn, false); toast("ok", "QoS 设置已保存并生效", r.message || "");
    refreshConfig();
  }).catch(function (e) { btnBusy(btn, false); apiFail(e); });
});

/* ===================== 静态绑定弹窗 ===================== */
var bindModal = $id("ru-bind-modal");
function bindAddRow(name, last, mac, prefix) {
  var row = document.createElement("div");
  row.className = "ru-bindgrid ru-bindrow";
  row.innerHTML =
    '<input class="ru-in" placeholder="如：iPhone 15 Pro" value="' + esc(name || "") + '">' +
    '<span class="ru-ipseg"><span class="bp">' + esc(prefix || "192.168.10.") + '</span><input class="ru-in" placeholder="100" inputmode="numeric" value="' + esc(last || "") + '"></span>' +
    '<input class="ru-in" placeholder="AA:BB:CC:DD:EE:FF" value="' + esc(mac || "") + '" style="text-transform:uppercase">' +
    '<button class="ru-iconbtn" data-delrow aria-label="移除该行"><i data-lucide="x"></i></button>';
  $id("ru-bindrows").appendChild(row);
  srRenderIcons(row);
  row.querySelector("[data-delrow]").addEventListener("click", function () {
    if ($id("ru-bindrows").querySelectorAll(".ru-bindrow").length > 1) row.remove();
  });
  return row;
}
function openBindModal() {
  $id("ru-bindrows").innerHTML = "";
  var prefix = CFG && CFG.lan ? lanPrefix(CFG.lan.ip) + "." : "192.168.10.";
  bindAddRow("", "", "", prefix);  // 前缀跟 LAN 实际网段走（审计 B-11）
  showBad("msg-bind", "");
  $id("bind-hint").textContent = "IP 末段取值 2–254（子网 " + prefix + "0/24），不能与已有绑定冲突；MAC 格式 xx:xx:xx:xx:xx:xx。";
  bindModal.hidden = false;
}
$id("btn-open-bind").addEventListener("click", openBindModal);
$id("btn-dev-addbind").addEventListener("click", openBindModal);
$id("bind-close").addEventListener("click", function () { bindModal.hidden = true; });
$id("bind-cancel").addEventListener("click", function () { bindModal.hidden = true; });
bindModal.addEventListener("click", function (e) { if (e.target === bindModal) bindModal.hidden = true; });
$id("bind-addrow").addEventListener("click", function () {
  var prefix = CFG && CFG.lan ? lanPrefix(CFG.lan.ip) + "." : "192.168.10.";
  bindAddRow("", "", "", prefix);
});
$id("bind-commit").addEventListener("click", function () {
  var rows = $id("ru-bindrows").querySelectorAll(".ru-bindrow");
  var list = (CFG && CFG.static ? CFG.static.slice() : []);
  var errors = [];
  var prefix = CFG && CFG.lan ? lanPrefix(CFG.lan.ip) + "." : "192.168.10.";
  var macRe = /^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$/;
  var seenMac = {}, seenIp = {};
  list.forEach(function (s) { seenMac[s.mac.toUpperCase()] = 1; seenIp[s.ip] = 1; });
  rows.forEach(function (row, i) {
    var ins = row.querySelectorAll("input");
    var name = ins[0].value.trim(), last = ins[1].value.trim(), mac = ins[2].value.trim().toUpperCase();
    if (!name && !last && !mac) return; // 空行跳过
    if (!name) { errors.push("第 " + (i + 1) + " 行：请填写设备名"); return; }
    var lastN = parseInt(last, 10);
    if (!(lastN >= 2 && lastN <= 254)) { errors.push("第 " + (i + 1) + " 行：IP 末段需为 2–254"); return; }
    var ip = prefix + lastN;
    if (!macRe.test(mac)) { errors.push("第 " + (i + 1) + " 行：MAC 地址格式不正确"); return; }
    if (seenMac[mac]) { errors.push("第 " + (i + 1) + " 行：MAC " + mac + " 已存在绑定"); return; }
    if (seenIp[ip]) { errors.push("第 " + (i + 1) + " 行：IP " + ip + " 已被占用"); return; }
    seenMac[mac] = 1; seenIp[ip] = 1;
    list.push({ name: name, ip: ip, mac: mac });
  });
  if (errors.length) { showBad("msg-bind", errors[0] + (errors.length > 1 ? "（共 " + errors.length + " 处问题）" : "")); return; }
  showBad("msg-bind", "");
  var btn = $id("bind-commit");
  btnBusy(btn, true);
  API.post("/api/config/static", { list: list }).then(function () {
    btnBusy(btn, false);
    bindModal.hidden = true;
    toast("ok", "静态绑定已保存", "新绑定的设备重新连接后即获得固定 IP");
    CFG.static = list; renderStaticTable(list); loadLeases();
  }).catch(function (e) { btnBusy(btn, false); apiFail(e); });
});

/* ===================== 3 设备列表 ===================== */
function loadLeases() {
  return API.get("/api/leases").then(function (data) {
    var list = data.leases || [];
    /* no_dhcp = 只在 ARP 里出现、从不走 DHCP 的设备（mesh 主节点、NAS、打印机等）。
       以前这类设备只进概览的 ARP 计数，设备列表永远看不到，两个数字对不上。
       文案里单列「在线 N 台」：概览的「已连接设备」就是在线数，直接可对照；
       记录数会比在线数多——离线但租约未过期的设备也留在表里。 */
    var noDhcp = list.filter(function (d) { return d.no_dhcp; }).length;
    var onlineN = list.filter(function (d) { return d.online; }).length;
    var extra = [];
    if (data.static_count) extra.push(data.static_count + " 条静态绑定");
    if (noDhcp) extra.push(noDhcp + " 台静态 IP（未走 DHCP）");
    $id("dev-count").textContent = "当前共 " + list.length + " 条记录（在线 " + onlineN + " 台）" +
      (extra.length ? "；其中 " + extra.join("、") : "") + "；可填写备注便于识别";
    var tb = $id("dev-tbody");
    if (!list.length) { tb.innerHTML = '<tr><td colspan="5" class="ru-empty">暂无设备连接</td></tr>'; return; }
    var html = "";
    list.forEach(function (d) {
      var leaseCell = d.static ? '<span class="ru-badge blue">静态绑定</span>'
        : d.no_dhcp ? '<span class="ru-badge">静态 IP</span>'
        : esc(d.lease_text || "—");
      html += "<tr><td><span style=\"display:inline-flex;align-items:center;gap:7px\"><span class=\"ru-dot" + (d.online ? " on" : "") + '"></span>' + esc(d.name || d.hostname || "未知设备") + "</span></td>" +
        '<td data-label="IP 地址">' + esc(d.ip) + '</td>' +
        '<td data-label="MAC 地址" class="mono">' + esc(d.mac) + "</td>" +
        '<td data-label="租约">' + leaseCell + "</td>" +
        '<td data-label="备注"><input class="ru-in" style="min-width:130px" maxlength="32" data-note-mac="' + esc(d.mac) + '" value="' + esc(d.note || "") + '" placeholder="添加备注（32 字内）"></td></tr>';
    });
    tb.innerHTML = html;
  }).catch(function (e) { if (e.code !== "UNAUTH") apiFail(e); });
}
loaders.devices = loadLeases;
$id("btn-notes-save").addEventListener("click", function () {
  var btn = this, notes = {};
  var noteBad = false;
  root.querySelectorAll("[data-note-mac]").forEach(function (inp) {
    var v = inp.value.trim();
    if (v.length > 32) {
      apiFail({ message: "备注最长 32 字", hint: "请缩短后再保存" });
      noteBad = true;
    } else {
      notes[inp.getAttribute("data-note-mac")] = v;  // 空值也要提交：语义是"清除备注"
    }
  });
  if (noteBad) return;
  btnBusy(btn, true);
  API.post("/api/notes", { notes: notes }).then(function () {
    btnBusy(btn, false); toast("ok", "设备备注已保存", "备注将同步显示在静态分配列表");
    loadLeases(); refreshConfig();
  }).catch(function (e) { btnBusy(btn, false); apiFail(e); });
});

/* ===================== 4 安全中心 ===================== */
function renderSecurity(cfg) {
  var fw = cfg.firewall || {};
  $id("fw-enable").checked = !!fw.wan_input_drop;
  $id("fw-on-callout").hidden = !fw.wan_input_drop;
  $id("fw-off-callout").hidden = !!fw.wan_input_drop;
  renderPortfw(fw.portfw || []);
}
function renderPortfw(rules) {
  var tb = $id("fw-tbody");
  if (!rules.length) { tb.innerHTML = '<tr><td colspan="7" class="ru-empty">暂无转发规则；公网将无法访问局域网内任何服务</td></tr>'; return; }
  var html = "";
  rules.forEach(function (r, idx) {
    var proto = { tcp: "TCP", udp: "UDP", both: "TCP+UDP" }[r.proto] || r.proto;
    html += "<tr><td>" + esc(r.name) + '</td><td data-label="协议">' + esc(proto) + '</td><td data-label="外部端口">' + esc(r.wport) +
      '</td><td data-label="目标 IP">' + esc(r.ip) + '</td><td data-label="内部端口">' + esc(r.lport) + "</td>" +
      '<td data-label="状态"><label class="ru-switch"><input type="checkbox" data-fw-toggle="' + idx + '"' + (r.enabled ? " checked" : "") + ' aria-label="启用规则"><span></span></label></td>' +
      '<td data-label="操作"><button class="ru-linkbtn" data-fw-edit="' + idx + '">编辑</button> <button class="ru-linkbtn" data-fw-del="' + idx + '">删除</button></td></tr>';
  });
  tb.innerHTML = html;
  tb.querySelectorAll("[data-fw-toggle]").forEach(function (inp) {
    inp.addEventListener("change", function () {
      var idx = parseInt(inp.getAttribute("data-fw-toggle"), 10);
      var nl = ($id("fw-tbody")._rules || rules).slice();
      nl[idx].enabled = inp.checked;
      API.post("/api/portfw", { list: nl }).then(function () {
        toast("ok", "规则已" + (inp.checked ? "启用" : "停用")); CFG.firewall.portfw = nl;
      }).catch(function (e) { inp.checked = !inp.checked; apiFail(e); });
    });
  });
  tb.querySelectorAll("[data-fw-del]").forEach(function (b) {
    b.addEventListener("click", function () {
      var idx = parseInt(b.getAttribute("data-fw-del"), 10);
      var r = rules[idx];
      if (!window.confirm("确定删除转发规则「" + r.name + "」？公网将无法再通过端口 " + r.wport + " 访问 " + r.ip + "。")) return;
      var nl = rules.slice(); nl.splice(idx, 1);
      API.post("/api/portfw", { list: nl }).then(function () {
        toast("ok", "规则已删除"); CFG.firewall.portfw = nl; renderPortfw(nl);
      }).catch(apiFail);
    });
  });
  tb.querySelectorAll("[data-fw-edit]").forEach(function (b) {
    b.addEventListener("click", function () {
      var idx = parseInt(b.getAttribute("data-fw-edit"), 10);
      openFwModal(rules[idx], idx);
    });
  });
  $id("fw-tbody")._rules = rules;
}
$id("fw-enable").addEventListener("change", function () {
  var on = $id("fw-enable").checked;
  if (!on && !window.confirm("关闭后公网将可以直接访问路由器和局域网的所有端口，存在安全风险。确定关闭 WAN 入站拦截吗？")) {
    $id("fw-enable").checked = true; return;
  }
  API.post("/api/config/firewall", { wan_input_drop: on }).then(function () {
    toast("ok", on ? "WAN 入站拦截已开启" : "WAN 入站拦截已关闭（调试完请及时恢复）");
    CFG.firewall.wan_input_drop = on;
    $id("fw-on-callout").hidden = !on; $id("fw-off-callout").hidden = on;
  }).catch(function (e) { $id("fw-enable").checked = !on; apiFail(e); });
});

var fwModal = $id("ru-fw-modal"), fwEditIdx = -1;
function openFwModal(rule, idx) {
  fwEditIdx = (idx == null ? -1 : idx);
  $id("fw-modal-title").textContent = fwEditIdx >= 0 ? "编辑转发规则" : "添加转发规则";
  $id("fw-name").value = rule ? rule.name : "";
  $id("fw-proto").value = rule ? rule.proto : "tcp";
  $id("fw-wport").value = rule ? rule.wport : "";
  $id("fw-ip").value = rule ? rule.ip : "";
  $id("fw-lport").value = rule ? rule.lport : "";
  showBad("msg-fw", "");
  fwModal.hidden = false;
}
$id("btn-fw-add").addEventListener("click", function () { openFwModal(null, -1); });
$id("fw-close").addEventListener("click", function () { fwModal.hidden = true; });
$id("fw-cancel").addEventListener("click", function () { fwModal.hidden = true; });
fwModal.addEventListener("click", function (e) { if (e.target === fwModal) fwModal.hidden = true; });
$id("fw-commit").addEventListener("click", function () {
  var name = $id("fw-name").value.trim(), proto = $id("fw-proto").value,
      wport = $id("fw-wport").value.trim(), ip = $id("fw-ip").value.trim(), lport = $id("fw-lport").value.trim();
  var lanNet = CFG ? lanPrefix(CFG.lan.ip) : "192.168.10";
  function portOk(p) { return /^\d{1,5}$/.test(p) && +p >= 1 && +p <= 65535; }
  function portRangeOk(p) {
    if (portOk(p)) return true;
    var m = p.match(/^(\d{1,5})-(\d{1,5})$/);
    return m && +m[1] >= 1 && +m[2] <= 65535 && +m[1] < +m[2];
  }
  if (!name) { showBad("msg-fw", "请填写规则名称"); return; }
  if (!portRangeOk(wport)) { showBad("msg-fw", "外部端口无效：可填 1–65535 的单端口或 起始-结束 范围"); return; }
  if (!portOk(lport)) { showBad("msg-fw", "内部端口无效：需为 1–65535 的单端口"); return; }
  if (!/^(\d{1,3}\.){3}\d{1,3}$/.test(ip) || ip.indexOf(lanNet + ".") !== 0) {
    showBad("msg-fw", "目标 IP 必须是局域网地址（" + lanNet + ".x.x）"); return;
  }
  var rules = (CFG.firewall && CFG.firewall.portfw ? CFG.firewall.portfw.slice() : []);
  var rule = { id: "r" + Date.now().toString(36), name: name, proto: proto, wport: wport, ip: ip, lport: lport, enabled: true };
  if (fwEditIdx >= 0) rule.enabled = rules[fwEditIdx].enabled;
  /* 端口冲突校验（同协议同外部端口） */
  var protosOf = function (r2) { return r2.proto === "both" ? ["tcp", "udp"] : [r2.proto]; };
  var newProtos = rule.proto === "both" ? ["tcp", "udp"] : [rule.proto];
  var conflict = null;
  rules.forEach(function (r2, i2) {
    if (fwEditIdx >= 0 && i2 === fwEditIdx) return;
    if (r2.wport !== rule.wport) return;
    protosOf(r2).forEach(function (pp) { if (newProtos.indexOf(pp) >= 0) conflict = r2; });
  });
  if (conflict) { showBad("msg-fw", "外部端口 " + rule.wport + " 已被规则「" + conflict.name + "」占用"); return; }
  if (fwEditIdx >= 0) rules[fwEditIdx] = rule; else rules.push(rule);
  var btn = $id("fw-commit");
  btnBusy(btn, true);
  API.post("/api/portfw", { list: rules }).then(function () {
    btnBusy(btn, false); fwModal.hidden = true;
    toast("ok", "转发规则已保存并生效");
    CFG.firewall.portfw = rules; renderPortfw(rules);
  }).catch(function (e) { btnBusy(btn, false); apiFail(e); });
});

$id("btn-pw-save").addEventListener("click", function () {
  var btn = this;
  var oldP = $id("pw-old").value, newP = $id("pw-new").value, newP2 = $id("pw-new2").value;
  showBad("msg-pw", "");
  if (!oldP) { showBad("msg-pw", "请输入当前密码"); return; }
  if (newP.length < 8 || newP.length > 32) { showBad("msg-pw", "新密码需为 8–32 位"); return; }
  if (newP !== newP2) { showBad("msg-pw", "两次输入的新密码不一致"); return; }
  btnBusy(btn, true);
  API.post("/api/admin/password", { old: oldP, new: newP }).then(function () {
    btnBusy(btn, false);
    $id("pw-old").value = $id("pw-new").value = $id("pw-new2").value = "";
    toast("ok", "管理密码已修改", "会话密钥已轮换，即将返回登录页，请用新密码登录");
    // B-05：改密轮换会话密钥后旧 cookie 60s 内必 401——主动登出比被轮询踢回体面
    setTimeout(function () { setLogged(false); }, 1500);
  }).catch(function (e) { btnBusy(btn, false); showBad("msg-pw", e.message || "修改失败"); });
});

/* ===================== 5 容器管理 ===================== */
var ctLoaded = false;
loaders.containers = function () { loadPodman(); loadContainers(); loadImages(); loadCompose(); ctLoaded = true; };
function loadPodman() {
  return API.get("/api/podman/status").then(function (s) {
    $id("ct-podman-sub").textContent = s.installed ? ("Podman " + s.version + " · 容器与镜像运行时") : "Podman 未安装（可在系统上执行 apt install podman podman-compose）";
    var badge = $id("ct-podman-badge");
    badge.textContent = !s.installed ? "未安装" : (s.running ? "运行中" : "已停止");
    badge.className = "ru-badge" + (s.running ? " green" : "");
    $id("ct-podman-autostart").checked = !!s.autostart;
    $id("ct-podman-autostart").disabled = !s.installed;
    $id("btn-podman-toggle").textContent = s.running ? "停止服务" : "启动服务";
    $id("btn-podman-toggle").disabled = !s.installed;
  }).catch(function (e) {
    if (e.code === "UNAUTH") return;
    // 未安装/出错时也要落状态，不能让徽标停在"—"（五审 P-06）
    $id("ct-podman-sub").textContent = "Podman 未安装（可在系统上执行 apt install podman podman-compose）";
    var badge = $id("ct-podman-badge");
    badge.textContent = "未安装";
    badge.className = "ru-badge";
    $id("ct-podman-autostart").disabled = true;
    $id("btn-podman-toggle").disabled = true;
    if (e.code !== "PODMAN_MISSING") apiFail(e);
  });
}
$id("ct-podman-autostart").addEventListener("change", function () {
  var on = $id("ct-podman-autostart").checked;
  API.post("/api/podman/ctl", { action: on ? "enable" : "disable" }).then(function () {
    toast("ok", on ? "已开启开机自启" : "已关闭开机自启");
  }).catch(function (e) { $id("ct-podman-autostart").checked = !on; apiFail(e); });
});
$id("btn-podman-toggle").addEventListener("click", function () {
  var start = $id("btn-podman-toggle").textContent === "启动服务";
  var btn = this;
  btnBusy(btn, true, start ? "启动中…" : "停止中…");
  API.post("/api/podman/ctl", { action: start ? "start" : "stop" }).then(function () {
    btnBusy(btn, false);
    toast("ok", start ? "容器服务已启动" : "容器服务已停止", start ? "" : "容器已退出，镜像与数据卷保留");
    loadPodman(); loadContainers();
  }).catch(function (e) { btnBusy(btn, false); apiFail(e); });
});
$id("btn-ct-refresh").addEventListener("click", function () {
  var btn = this;
  btn.disabled = true;
  Promise.all([loadContainers(), loadImages()]).then(function () {
    btn.disabled = false;
  }).catch(function () { btn.disabled = false; loadPodman(); });
});

function loadContainers() {
  return API.get("/api/podman/containers").then(function (data) {
    var list = data.containers || [];
    var tb = $id("ct-tbody");
    if (!list.length) { tb.innerHTML = '<tr><td colspan="5" class="ru-empty">暂无容器；可在下方「Compose 编排」中部署</td></tr>'; return; }
    var html = "";
    list.forEach(function (c) {
      var running = c.state === "running";
      var ops = [];
      if (running) { ops.push('<button class="ru-linkbtn muted" data-ct="stop" data-name="' + esc(c.name) + '">停止</button>'); }
      else { ops.push('<button class="ru-linkbtn muted" data-ct="start" data-name="' + esc(c.name) + '">启动</button>'); }
      ops.push('<button class="ru-linkbtn muted" data-ct="restart" data-name="' + esc(c.name) + '">重启</button>');
      ops.push('<button class="ru-linkbtn muted" data-ct="update" data-name="' + esc(c.name) + '">更新</button>');
      ops.push('<button class="ru-linkbtn" data-ct="remove" data-name="' + esc(c.name) + '">删除</button>');
      html += "<tr><td>" + esc(c.name) + '</td><td data-label="镜像" class="mono">' + esc(c.image) + "</td>" +
        '<td data-label="状态"><span class="ru-badge' + (running ? " green" : "") + '">' + (running ? "运行中" : "已退出") + "</span></td>" +
        '<td data-label="端口映射">' + esc((c.ports || []).join("，") || "—") + '</td>' +
        '<td data-label="操作">' + ops.join(" ") + "</td></tr>";
    });
    tb.innerHTML = html;
    tb.querySelectorAll("[data-ct]").forEach(function (b) {
      b.addEventListener("click", function () { containerAction(b.getAttribute("data-ct"), b.getAttribute("data-name"), b); });
    });
  }).catch(function (e) { if (e.code !== "UNAUTH") apiFail(e); });
}
function containerAction(action, name, btn) {
  var labels = { stop: "停止", start: "启动", restart: "重启", update: "更新", remove: "删除" };
  if (action === "remove" && !window.confirm("确定删除容器「" + name + "」？容器内未挂载到数据卷的数据将丢失（镜像保留）。")) return;
  if (action === "update" && !window.confirm("更新将拉取「" + name + "」所用镜像的最新版本并按原参数重建容器，期间服务会短暂中断。注意：容器的自定义启动命令（若有）更新后将丢失，此类容器请改用 Compose 管理。继续吗？")) return;
  btnBusy(btn, true, labels[action] + "中…");
  API.post("/api/podman/container", { name: name, action: action }).then(function (r) {
    btnBusy(btn, false, labels[action]);
    toast("ok", "容器已" + labels[action], r.message || "");
    loadContainers(); loadImages();
  }).catch(function (e) {
    btnBusy(btn, false, labels[action]);
    if (e.code !== "UNAUTH") apiFail(e);
  });
}

function loadImages() {
  return API.get("/api/podman/images").then(function (data) {
    var list = data.images || [];
    var tb = $id("img-tbody");
    if (!list.length) { tb.innerHTML = '<tr><td colspan="4" class="ru-empty">暂无镜像</td></tr>'; return; }
    var html = "";
    list.forEach(function (im) {
      var del = im.used_by > 0
        ? '<button class="ru-linkbtn muted" disabled style="opacity:.4;cursor:default">删除</button>'
        : '<button class="ru-linkbtn" data-img-rm="' + esc(im.name) + '">删除</button>';
      html += '<tr><td class="mono">' + esc(im.name) + '</td><td data-label="大小">' + esc(im.size_text) +
        '</td><td data-label="使用状态">' + (im.used_by > 0 ? im.used_by + " 个容器使用中" : "未使用") +
        '</td><td data-label="操作">' + del + "</td></tr>";
    });
    tb.innerHTML = html;
    tb.querySelectorAll("[data-img-rm]").forEach(function (b) {
      b.addEventListener("click", function () {
        var name = b.getAttribute("data-img-rm");
        if (!window.confirm("确定删除镜像「" + name + "」？")) return;
        btnBusy(b, true);
        API.post("/api/podman/image-rm", { image: name }).then(function () {
          btnBusy(b, false); toast("ok", "镜像已删除"); loadImages();
        }).catch(function (e) { btnBusy(b, false); apiFail(e); });
      });
    });
  }).catch(function (e) { if (e.code !== "UNAUTH") apiFail(e); });
}
$id("btn-img-pull").addEventListener("click", function () {
  var image = $id("img-pull-input").value.trim();
  showBad("msg-img", "");
  if (!image) { showBad("msg-img", "请填写要拉取的镜像名，如 docker.io/library/nginx:latest"); return; }
  var btn = this;
  btnBusy(btn, true, "拉取中…");
  toast("ok", "开始拉取镜像", "大镜像可能需要数分钟，请保持页面打开");
  API.post("/api/podman/pull", { image: image }).then(function (r) {
    btnBusy(btn, false);
    $id("img-pull-input").value = "";
    toast("ok", "镜像拉取完成", r.message || "");
    loadImages();
  }).catch(function (e) {
    btnBusy(btn, false);
    showBad("msg-img", (e.message || "拉取失败") + (e.hint ? "。建议：" + e.hint : ""));
  });
});

function loadCompose() {
  return API.get("/api/podman/compose").then(function (d) {
    $id("compose-text").value = d.content || "";
  }).catch(function (e) { if (e.code !== "UNAUTH") apiFail(e); });
}
$id("btn-compose-deploy").addEventListener("click", function () {
  var btn = this, content = $id("compose-text").value;
  showBad("msg-compose", "");
  btnBusy(btn, true, "部署中…");
  API.post("/api/podman/compose", { content: content, action: "deploy" }).then(function (r) {
    btnBusy(btn, false);
    toast("ok", "Compose 已部署", r.message || "");
    var log = $id("compose-logline");
    log.hidden = false;
    log.innerHTML = '<i data-lucide="check"></i>' + esc(r.log_tail || "部署完成");
    srRenderIcons(log);
    loadContainers(); loadImages();
  }).catch(function (e) {
    btnBusy(btn, false);
    showBad("msg-compose", (e.message || "部署失败") + (e.hint ? "。建议：" + e.hint : ""));
    if (e.log_tail) {
      var log = $id("compose-logline");
      log.hidden = false;
      log.innerHTML = '<i data-lucide="info"></i>' + esc(e.log_tail);
      srRenderIcons(log);
    }
  });
});
$id("btn-compose-stop").addEventListener("click", function () {
  var btn = this;
  if (!window.confirm("停止将下线本机全部 Compose 管理的容器，数据卷保留。继续吗？")) return;
  btnBusy(btn, true, "停止中…");
  API.post("/api/podman/compose", { action: "stop" }).then(function (r) {
    btnBusy(btn, false); toast("ok", "Compose 已停止", r.message || "");
    loadContainers();
  }).catch(function (e) { btnBusy(btn, false); apiFail(e); });
});
$id("btn-compose-upload").addEventListener("click", function () { $id("file-compose").click(); });
$id("file-compose").addEventListener("change", function () {
  var f = this.files && this.files[0];
  if (!f) return;
  f.text().then(function (t) { $id("compose-text").value = t; toast("ok", "已载入 " + f.name, "检查内容后点击「部署」生效"); });
  this.value = "";
});

/* ---- 调试模式开关（v0.1.122：面板只留开关，记录在后台日志里看）----
   不做记录表格：实时刷表格既费电，也没人会盯着看；真出问题时 SSH 里
   `dert-priv flow show` 比翻网页快得多。这里只回答一个问题：**现在到底记没记**。 */
function renderFlow(d) {
  d = d || {};
  var badge = $id("flow-badge"), hint = $id("flow-hint"), sw = $id("flow-switch");
  if (sw) sw.checked = !!d.enabled;
  if (!badge || !hint) return;
  /* 三种状态必须分清：配置开着但链没建起来（收敛没跑/被人删了）、真的在记、已关闭。
     只看 enabled 会把「开着却一条都没记」这种最难查的情况盖住。 */
  /* 「在记录」= nft 链真的存在。配置开着但链没建起来（没跑收敛/被人删了）
     是最难查的状态：面板显示开着，实际一条都没记。 */
  var live = !!d.chain_present;
  badge.textContent = live ? "记录中" : (d.enabled ? "已开启·未生效" : "已关闭");
  badge.className = "ru-badge" + (live ? " green" : (d.enabled ? " red" : ""));

  if (!d.enabled) {
    hint.textContent = "关闭时不产生任何日志。开启后每台设备的每条新连接记一行（直连 / 进 tun / 进 sing-box），组播与 DNS 不记。";
    return;
  }
  var p = d.packets || {}, total = 0, parts = [];
  var label = { direct: "直连", tun: "进 tun", singbox: "进 sing-box" };
  Object.keys(label).forEach(function (k) {
    if (p[k]) { total += p[k]; parts.push(label[k] + " " + p[k]); }
  });
  if (live) {
    hint.textContent = "已记录 " + total + " 条" + (parts.length ? "：" + parts.join(" · ") : "") +
      "。记录写在系统日志里，查看用 SSH：dert-priv flow show 10。用完记得关掉。";
  } else {
    hint.textContent = "配置已开启，但 nft 链不存在——多半是没跑收敛。保存任意网络设置触发一次收敛即可。";
  }
}
function loadFlow() {
  return API.get("/api/flow").then(renderFlow).catch(function (e) {
    if (e.code === "UNAUTH") return;
    var h = $id("flow-hint");
    if (h) h.textContent = "读取失败：" + (e.message || "未知错误") + (e.hint ? "（" + e.hint + "）" : "");
  });
}
if ($id("flow-switch")) {
  $id("flow-switch").addEventListener("change", function () {
    var el = this, on = el.checked;
    API.post("/api/flow", { enabled: on }).then(function (r) {
      toast("ok", on ? "调试模式已开启" : "调试模式已关闭",
        on ? "开始记录；需要时告诉我，我登后台看日志" : "nft 链已移除，不再产生任何日志");
      renderFlow(r);
      return loadFlow();
    }).catch(function (e) {
      el.checked = !on;   /* 失败必须回弹，否则开关显示与真实状态相反 */
      apiFail(e);
    });
  });
}

/* ===================== 6 其他工具（sing-box / 配置 / Tailscale 托管） ===================== */
loaders.tools = function () { loadSingbox(); loadFlow(); loadRouteCache(); };

/* ---- 流量走向查询（v0.1.151）----
   后端 priv/routecheck.py 已经把整条链路算完（DNS 服务器 → 地址 → 命中规则 →
   出口节点），前端只做排版。判定逻辑一旦在这里再写一遍，两边迟早给出不同答案。 */
var ROUTE_KIND = {
  proxy:     { label: "走代理", cls: "green" },
  direct:    { label: "直连", cls: "" },
  bypass:    { label: "不进 sing-box · 直连", cls: "" },
  reject:    { label: "被拒绝", cls: "red" },
  tailscale: { label: "走 Tailscale", cls: "green" },
  unknown:   { label: "无法判定", cls: "red" }
};
var ROUTE_STATE = { hit: "命中", pass: "过程", skip: "跳过", unknown: "无法判定", post: "校正" };

function routeChainText(chain) {
  return (chain || []).map(function (n) { return esc(n.tag); })
    .join('<i class="ru-arrow">→</i>');
}
function routeDnsText(d) {
  if (!d) return "—（输入是 IP，不经过 DNS）";
  if (!d.tag) return "—";
  /* 类型与 tag 同名时（fakeip / local / hosts）不重复写一遍 */
  var s = esc(d.tag) + (d.type && d.type !== d.tag ? "（" + esc(d.type) + "）" : "");
  if (d.server) s += " · " + esc(d.server);
  if (d.detour) s += " · 经 " + esc(d.detour);
  if (d.rule != null) s = "规则 #" + d.rule + " → " + s;
  return s;
}
function routeExitText(d) {
  /* 顶部已经给出完整链路，这里补终点节点的类型与地址——「到底从哪台机器出去」 */
  var chain = (d.outbound && d.outbound.chain) || [];
  if (!chain.length) return "—";
  var last = chain[chain.length - 1];
  var s = esc(last.tag);
  if (last.type && last.type !== "bypass" && last.type !== "reject") {
    s += "（" + esc(last.type) + "）";
  }
  if (last.server) s += " · " + esc(last.server) + (last.port ? ":" + esc(last.port) : "");
  if (d.outbound && d.outbound.guess) {
    s += ' <span class="ru-route-dim">（没读到当前选择，按配置第一个成员推算）</span>';
  }
  return s;
}
function routeAnswerText(d) {
  var a = (d && d.answers) || [];
  var ips = [];
  a.forEach(function (x) { (x.a || []).concat(x.aaaa || []).forEach(function (ip) { ips.push(ip); }); });
  if (!ips.length) {
    var bad = a.filter(function (x) { return !x.ok; })[0];
    return bad ? "未取到答案（" + esc(bad.error || "查询失败") + "）" : "无记录";
  }
  var fake = (d.fakeip || []).length > 0;
  return ips.slice(0, 4).map(function (ip) {
    return (fake && (d.fakeip || []).indexOf(ip) >= 0) ? "<b>" + esc(ip) + "</b>（fake IP）" : esc(ip);
  }).join("、") + (ips.length > 4 ? " 等 " + ips.length + " 个" : "");
}
function renderRoute(d) {
  var box = $id("route-result");
  if (!box) return;
  box.hidden = false;
  var kind = ROUTE_KIND[d.verdict && d.verdict.kind] || ROUTE_KIND.unknown;
  var chain = (d.outbound && d.outbound.chain) || [];
  var v = d.verdict || {};
  var ruleLine;
  if (v.rule != null) {
    ruleLine = "规则 #" + v.rule + " · " + esc(v.cond || "");
    if (v.outbound) ruleLine += " → " + esc(v.outbound);
    else if (v.action) ruleLine += " → " + esc(v.action);
  } else {
    ruleLine = "无规则命中 → final " + esc(v.final || "—");
  }
  var html = "";

  html += '<div class="ru-route-head"><span class="ru-badge ' + kind.cls + '">' + kind.label + "</span>" +
    '<div class="ru-route-chain">' + routeChainText(chain) + "</div></div>";

  html += '<div class="ru-kv"><span class="k">DNS</span><span class="v">' + routeDnsText(d.dns) + "</span></div>";
  html += '<div class="ru-kv"><span class="k">解析结果</span><span class="v">' + routeAnswerText(d) + "</span></div>";
  html += '<div class="ru-kv"><span class="k">分流</span><span class="v">' + ruleLine + "</span></div>";
  html += '<div class="ru-kv"><span class="k">出口</span><span class="v">' + routeExitText(d) + "</span></div>";

  var vars = d.variants || [];
  if (vars.length) {
    html += '<div class="ru-route-note"><b>其他地址结论不同：</b>' + vars.map(function (v) {
      return esc(v.ip) + " → " + esc(v.outbound || "—") + "（规则 #" + (v.rule == null ? "—" : v.rule) + "）";
    }).join("；") + "</div>";
  }
  (d.notes || []).forEach(function (n) { html += '<div class="ru-route-note">· ' + esc(n) + "</div>"; });

  var steps = d.steps || [];
  var dnsSteps = (d.dns && d.dns.steps) || [];
  if (steps.length || dnsSteps.length) {
    var hits = steps.filter(function (s) { return s.state === "hit"; }).length;
    var html2 = '<details class="ru-route-details"><summary>规则走查（DNS ' + dnsSteps.length +
      " 条 · 路由 " + steps.length + " 条，命中 " + hits + ' 条）</summary>' +
      /* colgroup 而不是 td:nth-child：表格是 table-layout:fixed，列宽由第一行决定，
         而第一行可能是 colspan=3 的分组行——不给 colgroup 就会退化成等宽 */
      '<table class="ru-route-table"><colgroup><col style="width:34px"><col>' +
      '<col style="width:36%"></colgroup>';
    function rows(list, prefix) {
      return list.map(function (s) {
        var cls = s.state === "hit" ? "hit" : (s.state === "unknown" ? "unknown" : "");
        return '<tr class="' + cls + '"><td>' + prefix + s.i + "</td><td>" + esc(s.cond) + "</td><td>" +
          esc(ROUTE_STATE[s.state] || s.state) + (s.effect ? " " + esc(s.effect) : "") + "</td></tr>";
      }).join("");
    }
    if (dnsSteps.length) {
      html2 += '<tr class="grp"><td colspan="3">DNS 规则（dns.rules）</td></tr>' + rows(dnsSteps, "D");
    }
    if (steps.length) {
      html2 += '<tr class="grp"><td colspan="3">路由规则（route.rules）</td></tr>' + rows(steps, "");
    }
    html += html2 + "</table></details>";
  }
  box.innerHTML = html;
}
function loadRouteCache() {
  if (!$id("route-cache-badge")) return;
  return API.get("/api/route/cache").then(function (c) {
    var b = $id("route-cache-badge");
    var n = c.count || 0;
    if (!n) {
      b.textContent = "规则集未下载";
      b.className = "ru-badge";
      return;
    }
    var oldest = 0;
    (c.rule_sets || []).forEach(function (r) { if (r.age_s > oldest) oldest = r.age_s; });
    b.textContent = "规则集 " + n + " 个 · " + fmtAge(oldest) + "前";
    b.className = "ru-badge green";
  }).catch(function () { /* 未装 sing-box / 未登录：静默，别在工具页弹错 */ });
}
function doRouteLookup() {
  var input = $id("route-input"), btn = $id("btn-route-lookup");
  if (!input || !btn) return;
  var target = input.value.trim();
  if (!target) { toast("err", "请输入网址或 IP", "示例：www.google.com、1.1.1.1"); return; }
  btnBusy(btn, true, "查询中…");
  API.post("/api/route/lookup", { target: target }).then(function (d) {
    btnBusy(btn, false);
    renderRoute(d);
    loadRouteCache();
  }).catch(function (e) {
    btnBusy(btn, false);
    apiFail(e);
  });
}
if ($id("btn-route-lookup")) {
  $id("btn-route-lookup").addEventListener("click", doRouteLookup);
  $id("route-input").addEventListener("keydown", function (e) {
    if (e.key === "Enter") { e.preventDefault(); doRouteLookup(); }
  });
}
if ($id("btn-route-refresh")) {
  $id("btn-route-refresh").addEventListener("click", function () {
    var btn = this;
    btn.disabled = true;
    API.post("/api/route/cache", { action: "refresh" }).then(function (r) {
      btn.disabled = false;
      var bad = (r.errors || []).length;
      toast(bad ? "err" : "ok", r.message || "规则集已刷新",
        bad ? ("失败 " + bad + " 个：" + r.errors[0].tag + "（" + r.errors[0].error + "）") : "");
      loadRouteCache();
    }).catch(function (e) { btn.disabled = false; apiFail(e); });
  });
}
function fmtDur(sec) {  /* 全站唯一定义（B-03：曾两处且语义不一致，后定义覆盖前者） */
  if (sec == null || isNaN(sec) || sec < 0) return "—";
  sec = Math.floor(sec);
  if (sec === 0) return "刚刚";
  var d = Math.floor(sec / 86400), h = Math.floor((sec % 86400) / 3600), m = Math.floor((sec % 3600) / 60);
  if (d > 0) return d + " 天 " + h + " 小时";
  if (h > 0) return h + " 小时 " + m + " 分钟";
  return m + " 分钟";
}
function renderSubState(state) {
  /* 用户要求：成功只显示"多久前更新成功"；自动/手动失败都持久显示原因直到下次成功 */
  var line = $id("sb-sub-state");
  if (!state || state.ts == null || state.ts === 0) {
    line.hidden = false;
    line.className = "ru-okline";
    line.style.color = "var(--ru-text2)";
    line.innerHTML = '<i data-lucide="info"></i>暂无更新记录：新 sb.sh 生效后首次「更新配置」或到点自动更新后开始记录';
    srRenderIcons(line);
    return;
  }
  line.hidden = false;
  if (state.ok) {
    var mins = Math.max(0, Math.round((Date.now() / 1000 - state.ts) / 60));
    var dur = mins < 1 ? "刚刚" : mins < 60 ? mins + " 分钟前" : mins < 1440 ? Math.round(mins / 60) + " 小时前" : Math.round(mins / 1440) + " 天前";
    line.className = "ru-okline";
    line.style.color = "";
    line.innerHTML = '<i data-lucide="check"></i>上次成功更新：' + esc(dur);
  } else {
    var d = new Date((state.ts || 0) * 1000);
    var when = isNaN(d.getTime()) ? "" : "（" + d.toLocaleDateString() + " " + d.toLocaleTimeString() + "）";
    line.className = "ru-okline";
    line.style.color = "var(--ru-red)";
    line.innerHTML = '<i data-lucide="info"></i>上次' + (state.trigger === "manual" ? "手动" : "自动") + "更新失败" + esc(when) + "：" + esc(state.error || "原因未记录");
  }
  srRenderIcons(line);
}
function loadSingbox() {
  return API.get("/api/singbox").then(function (sb) {
    $id("sb-uninstalled").hidden = !!sb.installed;
    $id("sb-service").hidden = !sb.installed;
    $id("sb-subs").hidden = !sb.installed;
    /* 流量走向要读 sing-box 配置：内核没装就没有可查的东西，跟着一起藏 */
    $id("sb-route").hidden = !sb.installed;
    var tsPresent = !!(sb.endpoint && sb.endpoint.present);
    $id("sb-tailscale").hidden = !tsPresent;
    var tsb = $id("sb-ts-badge");
    tsb.textContent = tsPresent ? (sb.active ? "已托管" : "已停止") : "—";
    tsb.className = "ru-badge" + (tsPresent && sb.active ? " green" : "");
    if (!sb.installed) return;
    var badge = $id("sb-badge");
    badge.textContent = sb.active ? "运行中" : "已停止";
    badge.className = "ru-badge" + (sb.active ? " green" : "");
    $id("sb-subtitle").textContent = (sb.version ? "sing-box " + sb.version + " · " : "") + "由 sb.sh 一键安装部署";
    $id("sb-autostart").checked = !!sb.enabled;
    $id("btn-sb-stop").textContent = sb.active ? "停止服务" : "启动服务";
    var dash = $id("sb-dash");
    var custom = (sb.dashboard && sb.dashboard.custom) || "";
    var ctl = sb.dashboard && sb.dashboard.controller;
    var target = "";
    if (custom) {
      target = custom;
    } else if (ctl) {
      var parts = ctl.split(":"), port = parts.pop(), hostonly = parts.join(":");
      /* N-06：services[api] 缺省 listen=127.0.0.1——不替换的话链接指向用户自己的回环口 */
      var shown = (hostonly === "0.0.0.0" || hostonly === "::" || hostonly === "" || hostonly === "127.0.0.1") ? location.hostname : hostonly;
      target = (location.protocol === "https:" ? "https" : "http") + "://" + shown + ":" + port + (sb.dashboard.ui ? "/ui" : "/");
    }
    if (target) { dash.href = target; dash.hidden = false; } else dash.hidden = true;
    $id("sb-dash-url").placeholder = custom || (ctl ? "配置中 clash_api：" + ctl : "https://metacubexd.pages.dev");
    $id("sb-ts-host").textContent = (sb.endpoint && sb.endpoint.hostname) || "—";
    $id("sb-ts-ver").textContent = sb.version || "—";
    $id("sb-uptime").textContent = fmtDur(sb.uptime_s);
    var schedBadge = $id("sb-sched-badge");
    schedBadge.textContent = sb.autoupdate && sb.autoupdate.on ? "每天 " + (sb.autoupdate.time || "04:00") : "已关闭";
    schedBadge.className = "ru-badge" + (sb.autoupdate && sb.autoupdate.on ? " green" : "");
    $id("sb-auto-switch").checked = !!(sb.autoupdate && sb.autoupdate.on);
    $id("sb-sub-url").placeholder = sb.url_set ? sb.url_masked : "https://sub.example.com/link/…";
    renderSubState(sb.update);
  }).catch(function (e) { if (e.code !== "UNAUTH") apiFail(e); });
}
function renderSbVerLine(r) {
  var line = $id("sb-ver-line");
  line.hidden = false;
  if (r.up_to_date) {
    line.className = "ru-okline";
    line.style.color = "";
    line.innerHTML = '<i data-lucide="check"></i>' + esc(r.message || "已是最新版本");
  } else {
    line.className = "ru-okline";
    line.style.color = "var(--ru-blue)";
    line.innerHTML = '<i data-lucide="info"></i>' + esc(r.message || "发现新版本") + '　<button class="ru-btn primary sm" id="btn-sb-upgrade">升级内核</button>';
  }
  srRenderIcons(line);
  var ob = $id("btn-sb-upgrade");
  if (ob) ob.addEventListener("click", function () {
    if (!window.confirm("升级 sing-box 内核到 v" + r.latest + "？配置与节点数据保留；升级期间节点短暂不可用。")) return;
    btnBusy(ob, true, "升级中…");
    API.post("/api/singbox/upgrade", {}).then(function () {
      btnBusy(ob, false);
      toast("ok", "内核已升级");
      loadSingbox();
    }).catch(function (e) { btnBusy(ob, false); apiFail(e); });
  });
}
$id("btn-sb-dash-save").addEventListener("click", function () {
  var btn = this;
  var url = $id("sb-dash-url").value.trim();
  btnBusy(btn, true);
  API.post("/api/singbox/dash", { url: url }).then(function (r) {
    btnBusy(btn, false);
    toast("ok", r.message || "Dashboard 地址已更新");
    $id("sb-dash-url").value = "";
    loadSingbox();
  }).catch(function (e) { btnBusy(btn, false); apiFail(e); });
});
$id("btn-sb-check").addEventListener("click", function () {
  var btn = this;
  var line = $id("sb-ver-line");
  line.hidden = true;
  btnBusy(btn, true, "检查中…");
  API.post("/api/singbox/check", {}).then(function (r) {
    btnBusy(btn, false);
    renderSbVerLine(r);
  }).catch(function (e) { btnBusy(btn, false); apiFail(e); });
});
$id("btn-sb-install").addEventListener("click", function () {
  var btn = this;
  if (!window.confirm("将从官方源安装 sing-box 内核（gh-proxy 加速回退），不改动 DebRT 的路由与防火墙配置。安装完成后请填写配置地址并更新配置。继续吗？")) return;
  showBad("msg-sb-install", "");
  btnBusy(btn, true, "安装中…");
  API.post("/api/singbox/install", {}).then(function (r) {
    btnBusy(btn, false);
    toast("ok", "安装完成", r.message || "");
    loadSingbox();
  }).catch(function (e) {
    btnBusy(btn, false);
    showBad("msg-sb-install", (e.message || "安装失败") + (e.hint ? "。建议：" + e.hint : ""));
  });
});
$id("sb-autostart").addEventListener("change", function () {
  var on = $id("sb-autostart").checked;
  API.post("/api/singbox/autostart", { on: on }).then(function () {
    toast("ok", on ? "已开启开机自启" : "已关闭开机自启");
    loadSingbox();
  }).catch(function (e) { $id("sb-autostart").checked = !on; apiFail(e); });
});
$id("btn-sb-restart").addEventListener("click", function () {
  var btn = this;
  if (!window.confirm("重启 sing-box？重启期间全部代理节点短暂不可用。")) return;
  btnBusy(btn, true);
  API.post("/api/singbox/ctl", { action: "restart" }).then(function () {
    btnBusy(btn, false); toast("ok", "sing-box 已重启"); loadSingbox();
  }).catch(function (e) { btnBusy(btn, false); apiFail(e); });
});
$id("btn-sb-stop").addEventListener("click", function () {
  var btn = this;
  var stopping = $id("btn-sb-stop").textContent.indexOf("停止") === 0;
  if (stopping && !window.confirm("停止服务后全部代理节点不可用（LAN 直连与路由功能不受影响）。确定停止吗？")) return;
  btnBusy(btn, true);
  API.post("/api/singbox/ctl", { action: stopping ? "stop" : "start" }).then(function () {
    btnBusy(btn, false); toast("ok", stopping ? "sing-box 已停止" : "sing-box 已启动"); loadSingbox();
  }).catch(function (e) { btnBusy(btn, false); apiFail(e); });
});
$id("btn-sb-save").addEventListener("click", function () {
  var btn = this;
  var url = $id("sb-sub-url").value.trim();
  if (!url) { showBad("msg-sb-install", ""); toast("err", "配置地址为空", "如需保持不变请留空；首次使用请填写完整链接"); return; }
  btnBusy(btn, true);
  API.post("/api/singbox/sub", { op: "set", url: url }).then(function (r) {
    btnBusy(btn, false);
    $id("sb-sub-url").value = "";
    toast("ok", r.message || "配置地址已保存", "点「更新配置」立即拉取；自动更新按计划进行");
    loadSingbox();
  }).catch(function (e) { btnBusy(btn, false); apiFail(e); });
});
$id("btn-sb-update").addEventListener("click", function () {
  var btn = this;
  btnBusy(btn, true, "更新中…");
  API.post("/api/singbox/sub", { op: "update" }).then(function (r) {
    btnBusy(btn, false);
    toast("ok", r.message || "配置已更新");
    loadSingbox();
  }).catch(function (e) {
    btnBusy(btn, false);
    apiFail(e);
    loadSingbox();  // 失败也刷新：持久失败行立即显示原因
  });
});
$id("sb-auto-switch").addEventListener("change", function () {
  var on = $id("sb-auto-switch").checked;
  if (!on) {
    API.post("/api/singbox/schedule", { time: "off" }).then(function () {
      toast("ok", "配置自动更新已关闭", "手动「更新配置」不受影响");
      loadSingbox();
    }).catch(function (e) { $id("sb-auto-switch").checked = true; apiFail(e); });
    return;
  }
  var t = $id("sb-sched-time").value.trim();
  API.post("/api/singbox/schedule", { time: t || "04:00" }).then(function (r) {
    toast("ok", r.message || "配置自动更新已开启", t ? "" : "未填时间，默认每天 04:00，可在下方修改");
    loadSingbox();
  }).catch(function (e) { $id("sb-auto-switch").checked = false; apiFail(e); });
});
$id("btn-sb-sched").addEventListener("click", function () {
  var btn = this;
  var t = $id("sb-sched-time").value.trim();
  if (!t) { toast("err", "请填写更新时间", "格式 HH:MM；要关闭自动更新请用上方开关"); return; }
  btnBusy(btn, true);
  API.post("/api/singbox/schedule", { time: t }).then(function (r) {
    btnBusy(btn, false);
    toast("ok", r.message || "自动更新时间已更新");
    $id("sb-sched-time").value = "";
    if (!$id("sb-auto-switch").checked) { $id("sb-auto-switch").checked = true; }
    loadSingbox();
  }).catch(function (e) { btnBusy(btn, false); apiFail(e); });
});
$id("btn-sb-uninstall").addEventListener("click", function () {
  if (!window.confirm("卸载 sing-box 将删除内核、配置与全部节点数据，不可恢复（卸载前自动在 /var/lib/dert 留一份配置备份）。确认不再使用时才继续。继续卸载吗？")) return;
  if (!window.confirm("最后确认：真的要卸载 sing-box 吗？全部代理节点将立即不可用。")) return;
  API.post("/api/singbox/uninstall", { confirm: true }).then(function (r) {
    toast("ok", r.message || "sing-box 已卸载");
    loadSingbox();
  }).catch(apiFail);
});

/* ===================== 7 备份与升级 ===================== */
function renderBackup(cfg) {
  $id("upg-source").value = (cfg.upgrade && cfg.upgrade.source) || "";
}
var lastCheck = null;
$id("btn-ver-check").addEventListener("click", function () {
  var btn = this;
  showBad("msg-upg", "");
  var line = $id("ver-line");
  line.hidden = true;
  btnBusy(btn, true, "检查中…");
  API.post("/api/version/check").then(function (r) {
    btnBusy(btn, false);
    lastCheck = r;
    line.hidden = false;
    if (r.up_to_date) {
      line.innerHTML = '<div class="ru-okline"><i data-lucide="check"></i>' + esc(r.message || "已是最新版本") + "</div>";
    } else {
      line.innerHTML = '<div class="ru-okline" style="color:var(--ru-blue)"><i data-lucide="info"></i>发现新版本 V' + esc(r.latest) +
        '　<button class="ru-btn primary sm" id="btn-upg-online">一键升级</button></div>';
      srRenderIcons(line);
      var ob = $id("btn-upg-online");
      if (ob) ob.addEventListener("click", function () {
        if (!window.confirm("将从升级源下载 V" + r.latest + " 升级包（约数 MB），校验后自动完成升级并重启面板，期间管理界面会短暂离线。继续吗？")) return;
        btnBusy(ob, true, "升级中…");
        API.post("/api/upgrade/online", { version: r.latest }).then(function (r2) {
          toast("ok", "升级完成", "面板已重启，稍后自动刷新");
          setTimeout(function () { location.reload(); }, 2500);
        }).catch(function (e) { btnBusy(ob, false); apiFail(e); });
      });
    }
  }).catch(function (e) {
    btnBusy(btn, false);
    showBad("msg-upg", (e.message || "检查更新失败") + (e.hint ? "。建议：" + e.hint : ""));
  });
});
$id("btn-upg-source").addEventListener("click", function () {
  var btn = this;
  var src = $id("upg-source").value.trim();
  API.post("/api/config/upgrade", { source: src }).then(function () {
    toast("ok", "升级源已保存", src ? "检查更新将从该源获取" : "已清空升级源");
  }).catch(apiFail);
});
$id("upg-drop").addEventListener("click", function () { $id("file-upgrade").click(); });
$id("file-upgrade").addEventListener("change", function () {
  /* 可以一次选两个文件：升级包 + 它的 .sig。默认要求验签（v0.1.134），
     只选包会被后端拒成 UPG_SIG——这里先把签名读成 base64 一起带上。 */
  var files = Array.prototype.slice.call(this.files || []);
  this.value = "";
  if (!files.length) return;
  var pkg = files.filter(function (f) { return /\.tar\.gz$|\.tgz$/i.test(f.name); })[0];
  var sig = files.filter(function (f) { return /\.sig$/i.test(f.name); })[0];
  if (!pkg) {
    showBad("msg-upg", "仅支持 .tar.gz 升级包（Debian 系统没有 .bin/.img 固件概念）");
    return;
  }
  var tip = sig ? "" : "（未选择 .sig，若配置要求验签会被拒绝）";
  if (!window.confirm("上传并校验 " + pkg.name + tip + "？校验通过后面板将自动完成升级并重启。")) return;
  showBad("msg-upg", "");
  toast("ok", "升级包上传中…", "升级期间请勿断电或关闭页面");
  var send = function (headers) {
    API.post("/api/upgrade", pkg, { raw: true, filename: pkg.name, headers: headers })
      .then(function () {
        toast("ok", "升级完成", "面板已重启，稍后自动刷新");
        setTimeout(function () { location.reload(); }, 2500);
      }).catch(function (e) {
        showBad("msg-upg", (e.message || "升级失败") + (e.hint ? "。建议：" + e.hint : ""));
      });
  };
  if (!sig) { send({}); return; }
  var fr = new FileReader();
  fr.onload = function () {
    var b64 = String(fr.result || "").replace(/^data:[^,]*,/, "");
    send({ "X-Sig-B64": b64 });
  };
  fr.onerror = function () { showBad("msg-upg", "读取签名文件失败"); };
  fr.readAsDataURL(sig);
});
$id("btn-backup").addEventListener("click", function () {
  var btn = this;
  btnBusy(btn, true, "打包中…");
  fetch("/api/backup", { headers: { "X-DebRT": "1" }, credentials: "same-origin" }).then(function (res) {
    btnBusy(btn, false);
    if (res.status === 401) { setLogged(false); throw { code: "UNAUTH", message: "登录已过期", hint: "请重新登录" }; }  // L8
    if (!res.ok) throw { message: "备份失败（HTTP " + res.status + "）" };
    var cd = res.headers.get("Content-Disposition") || "";
    var m = cd.match(/filename="?([^";]+)"?/);
    return res.blob().then(function (blob) {
      var a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = m ? m[1] : "dert-backup.tar.gz";
      a.click();
      setTimeout(function () { URL.revokeObjectURL(a.href); }, 4000);
      toast("ok", "备份已生成", "请妥善保管备份文件，恢复时需上传同一文件");
    });
  }).catch(function (e) { btnBusy(btn, false); apiFail(e); });
});
$id("btn-restore").addEventListener("click", function () { $id("file-restore").click(); });
$id("file-restore").addEventListener("change", function () {
  var f = this.files && this.files[0];
  this.value = "";
  if (!f) return;
  if (!window.confirm("恢复将覆盖当前全部路由配置（上网方式、绑定、端口转发、静态分配等），恢复后网络会自动应用。确定继续吗？")) return;
  API.post("/api/restore", f, { raw: true, filename: f.name, confirm: true }).then(function (r) {
    toast("ok", "配置已恢复并生效", (r && r.message) || "若管理地址变化，请用新地址重新登录");
    setTimeout(function () { loadAll(); }, 1500);
  }).catch(apiFail);
});
$id("btn-factory").addEventListener("click", function () {
  if (!window.confirm("恢复出厂将清除全部路由配置并重启网络，LAN IP 将恢复为 192.168.10.1（若当前不是该地址，需用新地址重新登录）。此操作不可撤销，确定继续吗？")) return;
  if (!window.confirm("再次确认：真的要恢复出厂设置吗？")) return;
  var btn = this;
  btnBusy(btn, true, "恢复中…");
  API.post("/api/factory-reset", { confirm: true }).then(function () {
    btnBusy(btn, false);
    toast("ok", "已恢复出厂设置", "网络正在重启；若 LAN IP 变为 192.168.10.1，请用新地址重新登录");
    setTimeout(function () { location.href = "http://192.168.10.1/"; }, 4000);
  }).catch(function (e) { btnBusy(btn, false); apiFail(e); });
});

/* ===================== 启动 ===================== */
$id("btn-panel-logout").addEventListener("click", function () {
  API.post("/api/logout", {}).then(function () {
    setLogged(false);
    toast("ok", "已退出登录");
  }).catch(apiFail);
});

/* 启动探测：连不上路由器时不要掉进登录页。
 * v0.1.114 及以前是 .catch(function () { setLogged(false); })——路由器刚升级/重启时
 * 用户会看到一个"密码怎么输都不对"的登录框（其实是网络层压根没通）。现在：
 *   - 有 code（面板活着但 4xx/5xx）→ 进登录页，行为不变；
 *   - 无 code（fetch reject，网络层失败）→ 留在启动卡上说明原因，按退避自动重试，
 *     约 28 秒覆盖一次重启；仍不通则显示「重新连接」按钮交给用户。 */
var BOOT_RETRY_DELAYS = [2000, 3000, 5000, 8000, 10000];
var bootTries = 0, bootTimer = null;

function bootSet(state, text, hint) {
  var el = $id("ru-boot");
  if (!el) return;                       // 已登录：启动卡被 setLogged 移除
  el.classList.toggle("err", state === "err");
  $id("ru-boot-spin").hidden = state === "err";
  $id("ru-boot-retry").hidden = state !== "err";
  var h = $id("ru-boot-hint");
  h.hidden = !hint;
  h.textContent = hint || "";
  $id("ru-boot-text").textContent = text;
}

/* 等系统中文的度量稳定下来（原因见 startSession 里那段注释）。
   做法：拿一个隐藏探针（visibility:hidden 仍然参与排版）量它的行高，连续 3 次不变
   才算稳定；最多等 1 秒。不依赖 document.fonts —— 系统字体不走 FontFaceSet，
   ready 早就 resolve 了，测不出来。 */
function whenFontStable(cb) {
  var probe = document.createElement("span");
  probe.textContent = "管理后台";
  probe.style.cssText = "position:absolute;left:-9999px;top:0;visibility:hidden;" +
    "font-size:12.5px;line-height:normal";
  document.body.appendChild(probe);
  var t0 = Date.now(), last = -1, same = 0;
  (function tick() {
    var h = probe.getBoundingClientRect().height;
    same = (Math.abs(h - last) < 0.01) ? same + 1 : 0;
    last = h;
    if (same >= 3 || Date.now() - t0 > 1000) { probe.remove(); cb(); return; }
    setTimeout(tick, 50);
  })();
}

function startSession() {
  if (bootTimer) { clearTimeout(bootTimer); bootTimer = null; }
  bootSet("busy", bootTries ? "正在重新连接路由器…（第 " + bootTries + " 次）" : "正在连接路由器…");
  API.get("/api/session").then(function (s) {
    bootTries = 0;
    /* 版本号已由面板直出进 HTML（v0.1.161），这里只在内容不同时兜底写一次。 */
    if (s.version) {
      setVersion(s.version);
      var sub = $id("ru-lsub");
      var want = "管理后台 · v" + s.version;
      if (sub && sub.textContent !== want) sub.textContent = want;
    }
    /* 等中文度量稳定再显示（v0.1.162 真机）：iOS 15 Safari 的系统中文是「首次使用才
       激活」的——先按衬线回退排一遍，约 800ms 后才换成苹方，行高从 17 掉到 16。
       衬线那版看着大一圈，整张卡的中文都会跟着缩一下，只是那行最小最显眼。
       稳定了再显示，卡片一出来就是最终样子；最多等 1 秒，超时照常显示。 */
    bootSet("busy", "正在准备界面…");
    whenFontStable(function () { setLogged(s.logged); });
  }).catch(function (err) {
    if (err && err.code) { setLogged(false); return; }
    bootTries++;
    if (bootTries <= BOOT_RETRY_DELAYS.length) {
      bootTimer = setTimeout(startSession, BOOT_RETRY_DELAYS[bootTries - 1]);
      bootSet("busy", "正在重新连接路由器…（第 " + bootTries + " 次）");
      return;
    }
    bootSet("err", "无法连接到路由器",
      "请确认设备已连上路由器 Wi-Fi。路由器重启或升级后通常需要 30 秒左右才能访问，可稍后点下方按钮重试。");
  });
}

$id("ru-boot-retry").addEventListener("click", function () { bootTries = 0; startSession(); });

/* ===================== 现场诊断（?diag=1） =====================
 * iOS 15 Safari 上「管理后台 · vX」那行会先大后小，桌面端、模拟器都复现不出来。
 * 关键是**必须在 startSession 之前开始采样**：上一版放在后面，第一条样本已是 51ms，
 * 变化发生在它之前，什么都没记到。
 * 现在按帧采样（rAF）+ 每 50ms 兜底，并且不只记 font-size —— 浏览器的文字自动放大
 * 是渲染层的调整，getComputedStyle().fontSize 仍然是 12.5px，看不出来；要记**文字实际
 * 渲染出来的宽度**（Range 的 rect）才抓得到。8 秒后停。只在 URL 带 ?diag=1 时执行。
 * 定位完这段就删。 */
if (location.search.indexOf("diag=1") >= 0) {
  var dbox = document.createElement("pre");
  dbox.style.cssText = "position:fixed;left:0;right:0;bottom:0;z-index:99999;margin:0;padding:8px;" +
    "font:11px/1.45 ui-monospace,Menlo,monospace;background:rgba(0,0,0,.85);color:#6f6;white-space:pre-wrap";
  document.body.appendChild(dbox);
  var dT0 = Date.now(), dLast = "", dLines = [], dN = 0;
  var dSample = function () {
    var el = $id("ru-lsub"), vv = window.visualViewport, card = document.querySelector(".ru-lcard");
    var w = "-", h = "-";
    if (el && el.firstChild) {           /* 文字实际渲染尺寸：自动放大/字体替换都会改它 */
      var rg = document.createRange();
      rg.selectNodeContents(el);
      var rc = rg.getBoundingClientRect();
      w = Math.round(rc.width); h = Math.round(rc.height);
    }
    /* lw：同一张卡里另一行静态中文（「管理密码」）。副标题变而它不变 → 是那行自己的
       字体被替换；两行一起变 → 整页字体在换。这一个数就能分开两种病因。 */
    var lw = "-", lb = document.querySelector(".ru-flabel");
    if (lb && lb.firstChild) {
      var rg2 = document.createRange();
      rg2.selectNodeContents(lb);
      lw = Math.round(rg2.getBoundingClientRect().width);
    }
    var cur = "fs=" + (el ? getComputedStyle(el).fontSize : "-") + " tw=" + w + "x" + h +
      " lw=" + lw +
      " fonts=" + (document.fonts ? document.fonts.status : "-") +
      " scale=" + (vv ? vv.scale.toFixed(3) : "-") +
      " vw=" + document.documentElement.clientWidth +
      " cardW=" + (card ? Math.round(card.getBoundingClientRect().width) : "-") +
      " login=" + (loginEl.hidden ? "hidden" : "shown");
    if (cur !== dLast) {
      dLines.push((Date.now() - dT0) + "ms " + cur);
      dLast = cur;
      dbox.textContent = dLines.join("\n");
    }
    dN++;
    if (dN < 180) requestAnimationFrame(dSample);          /* 前 3 秒逐帧 */
  };
  dSample();
  var dTick = setInterval(function () {
    if (Date.now() - dT0 > 8000) { clearInterval(dTick); return; }
    dSample();
  }, 50);
}

startSession();

})();
