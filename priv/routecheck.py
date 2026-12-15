#!/usr/bin/env python3
"""流量走向查询（v0.1.151）—— 输入域名 / URL / IP，回答「sing-box 会把它交给谁」。

## 为什么需要它

分流由三份东西共同决定：sub-store 写的 `config.json`（dns.rules / route.rules）、
DebRT 生成的 `00-dert-dns.json`（排在前面抢 bypass）、以及每台设备在不在
`include_mac_address` 白名单里。想知道「某个网址到底走不走代理」，以前只能开
`debug.flow` 看 nft 层结论（没有域名）、再翻 sing-box 日志对连接 ID——事后排查，
而且答不了「如果访问 X 会怎样」。

## 三条原则（决定了实现方式）

1. **用运行时的真配置**。`sing-box -C /etc/sing-box` 是目录合并，`00-dert-dns.json`
   里的 route.rules 会被排到 `config.json` 前面（真机用 `sing-box merge` 验证过）。
   直接读 config.json 数规则序号会整体错位，所以这里跑一次 `sing-box merge` 拿
   合并结果——序号与 sing-box 内部看到的完全一致。

2. **用真规则集判定**。域名/网段是否命中 geosite-cn、geoip-telegram，语义细节
   （domain_suffix 的标签边界、SRS 里的 binary matcher、domain_regex）多到不可能
   在这里重写一遍。改为按配置里的 URL 下载同一份 .srs，交给
   `sing-box rule-set match` 判定：同一个二进制、同一份数据，结论不会漂移。

3. **能观测就观测**。DNS 结果直接问 127.0.0.1:5353（sing-box 的 dns-in，也是
   白名单设备真实的解析入口），节点当前选择读 Clash API。只有「规则走查」是
   静态推导——那部分本来就是确定性的配置解释。

不能判定的情况一律标 `unknown` 并写明原因（协议/进程类条件需要抓包才知道），
**不猜**。

## 已知边界

- 假设流量来自白名单设备（TCP 会被 nft 重定向进 sing-box）。非白名单设备与
  sing-box 零耦合：TCP 不进 tun，DNS 也由 dnsmasq 用运营商上游真实解析
  （`dert_dns` 的 pre 链按 MAC 分流，v0.1.65 起方向就是「白名单进 sing-box、
  其余进 dnsmasq」；dnsmasq 自己的上游查询另由 `dns_bypass` 打标绕过 tun）。
  所以本工具的结论只对白名单设备成立。
- 只按 TCP 求值；ICMP/UDP 的规则（network: icmp）不参与。
- 域名同时有 A 与 AAAA 时会分别求值，结论不一致就都列出来（双栈走不同出口
  是真实存在的情况）。

用法：
    routecheck.py lookup <域名|URL|IP>     查询（也可从 stdin 读 {"target": "..."}）
    routecheck.py refresh                  强制重新下载规则集
    routecheck.py status                   规则集缓存状态
"""

import concurrent.futures
import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import struct
import sys
import tempfile
import time
import urllib.request
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import privlib as P  # noqa: E402

_FS = os.environ.get("DERT_FSROOT", "")
SB_DIR = _FS + "/etc/sing-box"
# 测试缝：真机固定 /usr/bin/sing-box（sb.sh 装的），测试里换成桩
SB_BIN = os.environ.get("DERT_SINGBOX_BIN", "sing-box")
# DNS 观测口：DebRT 的 00-dert-dns.json 固定监听 :5353（nft 把白名单设备的 53
# DNAT 到这里），测试里可以指到自己的假 DNS
DNS_ADDR = os.environ.get("DERT_DNS_PROBE", "127.0.0.1:5353")

CACHE_DIR = P.VAR + "/rulesets"
MANIFEST = CACHE_DIR + "/manifest.json"
CACHE_TTL = 7 * 86400          # 规则集一周一换够了：上游 geosite 的变动远没这么频繁
FAIL_TTL = 300                 # 下载失败后的冷却：断网时不能让每次查询都重试 25 个地址
MAX_FILE = 8 * 1024 * 1024     # 单个规则集上限，防止配置写错时把磁盘塞满
MAX_VALUES = 3                 # 最多同时求值几个地址（A + AAAA 各取一个）

# 规则里「不是条件」的键：动作、输出、以及 sing-box 的元信息。
# 反过来，任何既不在 NON_COND 也不在 COND_FIELDS 里的键都会被当成「不认识的
# 条件」→ 该条规则判 unknown。宁可说不知道，也不能假装它不匹配。
NON_COND = {
    "type", "mode", "rules", "invert", "action", "outbound", "server", "sniffer",
    "timeout", "no_drop", "client_subnet", "match_response", "rewrite_ttl",
    "disable_cache", "strategy", "method", "tag", "override_address",
    "override_port", "network_strategy", "fallback_delay", "udp_disable_domain_unmapping",
    "udp_connect", "udp_timeout", "detour", "domain_resolver", "domain_strategy",
}
COND_FIELDS = {
    "domain", "domain_suffix", "domain_keyword", "domain_regex", "ip_cidr",
    "ip_is_private", "port", "port_range", "network", "inbound", "rule_set",
    "protocol", "query_type", "source_ip_cidr", "source_ip_is_private",
    "process_name", "process_path", "process_package_name", "ip_version",
    "user", "user_id", "clash_mode", "wifi_ssid", "wifi_bssid", "network_type",
    "network_is_expensive", "network_is_constrained", "interface_address",
    "address_filter", "package_name",
}
# 能静态判定的条件（其余一律 unknown）
DECIDABLE = {
    "domain", "domain_suffix", "domain_keyword", "domain_regex", "ip_cidr",
    "ip_is_private", "port", "port_range", "network", "inbound", "rule_set",
    "query_type", "protocol",
}

RE_DOMAIN = re.compile(r"^[A-Za-z0-9._-]+$")
RE_RANGE = re.compile(r"^(\d*):(\d*)$")


def _run(cmd, timeout=20):
    r = P.run(cmd, timeout=timeout)
    if r is None:
        return 127, ""
    return r.returncode, (r.stdout or "") + (r.stderr or "")


# ---------------------------------------------------------------------------
# 输入解析
# ---------------------------------------------------------------------------
def parse_target(raw):
    """域名 / URL / IP → {kind, host, port, scheme, path}。

    接受这些形态（真机上最常被复制粘贴的几种）：
        www.google.com          https://www.google.com/a?b=1
        www.google.com:8443     1.1.1.1:53
        1.1.1.1                 [2606:4700::1111]:443
    """
    s = str(raw or "").strip().strip("'\"")
    if not s:
        P.die("RC_EMPTY", "请输入要查询的网址或 IP",
              "示例：www.google.com、https://github.com、1.1.1.1")
    if len(s) > 2048:
        P.die("RC_TOO_LONG", "输入过长", "请只输入一个域名或 IP")

    scheme, path = "", ""
    if "://" in s:
        try:
            u = urlsplit(s)
        except ValueError:
            P.die("RC_BAD", "网址格式不正确", "示例：https://www.google.com/path")
        scheme = (u.scheme or "").lower()
        host = u.hostname or ""
        try:
            port = u.port
        except ValueError:
            P.die("RC_BAD", "端口不是有效数字", "端口应在 1–65535 之间")
        path = u.path or ""
    else:
        host, port = _split_hostport(s)

    host = (host or "").strip().rstrip(".").lower()
    if not host:
        P.die("RC_BAD", "没有解析出主机名", "示例：www.google.com、1.1.1.1")

    if "/" in host:
        P.die("RC_CIDR", "暂不支持网段查询", "请填写单个域名或 IP，例如 1.1.1.1")

    kind = "domain"
    try:
        ipaddress.ip_address(host)
        kind = "ip"
    except ValueError:
        if not host.isascii():
            # 中文域名：先转 punycode 再校验（sing-box 只认 ASCII 形式）
            try:
                host = host.encode("idna").decode("ascii")
            except UnicodeError:
                P.die("RC_BAD", "中文域名转换失败", "请直接填写 punycode 形式（xn--…）")
        if not RE_DOMAIN.match(host) or host.startswith("-"):
            # 前导 - 会被下游的 `sing-box rule-set match` 当成命令行开关
            P.die("RC_BAD", "主机名包含不支持的字符", "示例：www.google.com")
        if any(len(lb) > 63 for lb in host.split(".")):
            P.die("RC_BAD", "域名标签过长", "单个标签不能超过 63 个字符")

    if port is None:
        port = 80 if scheme == "http" else 443
    if not (1 <= int(port) <= 65535):
        P.die("RC_BAD", "端口超出范围", "端口应在 1–65535 之间")

    return {"kind": kind, "host": host, "port": int(port),
            "scheme": scheme, "path": path, "raw": str(raw).strip()}


def _split_hostport(s):
    """`host[:port]` / `[v6][:port]` → (host, port|None)。"""
    if s.startswith("["):
        host, sep, rest = s[1:].partition("]")
        if not sep:
            P.die("RC_BAD", "IPv6 地址缺少右方括号", "示例：[2606:4700::1111]:443")
        rest = rest.lstrip(":")
        return host, (int(rest) if rest.isdigit() else None)
    if s.count(":") == 1:
        host, _, maybe = s.partition(":")
        if maybe.isdigit():
            return host, int(maybe)
        P.die("RC_BAD", "端口不是有效数字", "示例：www.google.com:8443")
    return s, None   # 无冒号，或裸 IPv6（多个冒号）


# ---------------------------------------------------------------------------
# 运行时真配置
# ---------------------------------------------------------------------------
def effective_config():
    """`sing-box merge -C /etc/sing-box` 的结果。

    为什么不自己读 config.json：目录合并的顺序、数组拼接、标量覆盖都是 sing-box
    的内部约定，重写一遍必然漂移（本项目已因"两处实现"出过事故）。合并结果里
    route.rules 的序号才是 sing-box 眼中的序号。
    """
    if not os.path.isdir(SB_DIR):
        P.die("RC_NO_SB", "未找到 /etc/sing-box 配置目录",
              "请先在「其他工具」页安装 sing-box 并更新配置")
    os.makedirs(P.RUN, exist_ok=True)
    # 合并结果里含全部节点的地址与密码：落在 0700 的私有目录里，
    # 万一进程中途崩了也不会留下一个 world-readable 的凭据文件。
    tmpdir = tempfile.mkdtemp(prefix="routecheck-", dir=P.RUN)
    out = os.path.join(tmpdir, "merged.json")
    try:
        rc, log = _run([SB_BIN, "merge", out, "-C", SB_DIR], timeout=40)
        if rc != 0 or not os.path.isfile(out):
            P.die("RC_MERGE", "读取 sing-box 运行配置失败",
                  "sing-box 可能未安装或配置损坏：%s" % (log.strip().splitlines() or [""])[-1][:160])
        with open(out, encoding="utf-8") as f:
            cfg = json.load(f)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    if not isinstance(cfg, dict):
        P.die("RC_MERGE", "sing-box 配置内容不是对象", "请检查 /etc/sing-box/config.json")
    return cfg


def collect_rule_sets(cfg):
    """tag → 定义。兼容 `rule_set` 写成单个对象或数组、`tag` 写成单个或数组。"""
    out = {}
    for item in ((cfg.get("route") or {}).get("rule_set") or []):
        for ent in (item if isinstance(item, list) else [item]):
            if not isinstance(ent, dict):
                continue
            tags = ent.get("tag")
            tags = tags if isinstance(tags, list) else [tags]
            for t in tags:
                if not t:
                    continue
                out[str(t)] = {
                    "type": str(ent.get("type") or "remote"),
                    "url": str(ent.get("url") or ""),
                    "format": str(ent.get("format") or ""),
                    "path": str(ent.get("path") or ""),
                    "rules": ent.get("rules"),
                }
    return out


# ---------------------------------------------------------------------------
# 规则集缓存
# ---------------------------------------------------------------------------
def _safe_name(tag):
    """tag 里带 `!` `@` 和中文，直接做文件名不保险；用哈希前缀保证唯一。"""
    h = hashlib.sha1(tag.encode("utf-8")).hexdigest()[:8]
    keep = re.sub(r"[^A-Za-z0-9._-]+", "_", tag)[:48]
    return "%s-%s" % (h, keep)


def _sniff_format(data, declared):
    """按内容判二进制/源格式。

    fakeipfilter-* 的 URL 是 `.json` 但配置里没写 format——sing-box 对 remote
    规则集就是按内容自动识别的（真机这套配置能跑起来即是证据）。这里跟随同样的
    行为，比信扩展名可靠。
    """
    if data[:3] == b"SRS":
        return "binary"
    if data.lstrip()[:1] == b"{":
        return "source"
    return declared or "binary"


def _fetch(url, dest, timeout=25):
    if not re.match(r"^https?://", url or ""):
        raise ValueError("规则集地址不是 http(s)：%s" % (url or "（空）"))
    req = urllib.request.Request(url, headers={"User-Agent": "DebRT-routecheck/1"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        raise ValueError("规则集超过 %d MB，已拒绝" % (MAX_FILE // 1024 // 1024))
    if not data:
        raise ValueError("下载内容为空")
    fmt = _sniff_format(data, "")
    tmp = dest + ".tmp." + os.urandom(3).hex()
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, dest)
    return fmt, len(data)


def _load_manifest():
    try:
        with open(MANIFEST, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) and isinstance(d.get("entries"), dict) else {"entries": {}}
    except Exception:
        return {"entries": {}}


def ensure_cache(reg, force=False):
    """确保每个 tag 都有可用的本地规则集文件。返回 (entries, errors)。

    失败**不抛**：少一个规则集只让相关规则变成 unknown，其余照常给结论——
    查询工具因为一个 CDN 超时就整体报错，比给不出答案更糟。
    """
    os.makedirs(CACHE_DIR, exist_ok=True)
    man = _load_manifest()
    failed = man.get("failed") if isinstance(man.get("failed"), dict) else {}
    entries, errors, todo = {}, [], []
    now = int(time.time())

    for tag, d in reg.items():
        cur = man["entries"].get(tag) or {}
        path = cur.get("file") and os.path.join(CACHE_DIR, cur["file"])
        if d["type"] == "inline" or d.get("rules"):
            # inline 规则集：写成 source 文件，交给同一个 matcher
            name = _safe_name(tag) + ".json"
            dest = os.path.join(CACHE_DIR, name)
            payload = {"version": 1, "rules": d["rules"] or []}
            try:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                try:
                    with open(dest, "rb") as f:
                        old = f.read()
                except OSError:
                    old = None
                # 内容没变就不重写：每次查询都重写一遍纯属写放大（还会无谓
                # 刷 mtime，让「缓存何时更新」失真）
                if old != raw:
                    with open(dest, "wb") as f:
                        f.write(raw)
                entries[tag] = {"file": name, "format": "source", "url": "",
                                "ts": now, "size": len(raw)}
            except OSError as e:
                errors.append({"tag": tag, "error": "写入失败：%s" % e})
            continue
        if d["type"] == "local":
            p = d["path"]
            if p and not os.path.isabs(p):
                p = os.path.join(SB_DIR, p)
            if p and os.path.isfile(p):
                with open(p, "rb") as f:
                    head = f.read(8)
                fmt = _sniff_format(head, d["format"])
                entries[tag] = {"file": None, "path": p, "format": fmt, "url": "",
                                "ts": int(os.path.getmtime(p)), "size": os.path.getsize(p)}
            else:
                errors.append({"tag": tag, "error": "本地规则集不存在：%s" % (d["path"] or "（空）")})
            continue
        # remote
        url = d["url"].replace("{tag}", tag)           # 模板变量，多个 tag 共用一个 URL
        fresh = (path and os.path.isfile(path) and not force
                 and cur.get("url") == url
                 and now - int(cur.get("ts") or 0) < CACHE_TTL)
        if fresh:
            entries[tag] = dict(cur, path=path)
            continue
        if not force and now - int(failed.get(tag) or 0) < FAIL_TTL:
            # 刚失败过就别再试：断网时每次查询都重试 25 个地址，一次查询要卡几分钟
            errors.append({"tag": tag, "error": "上次下载失败，%d 分钟内不重试"
                                                % (FAIL_TTL // 60)})
            old = man["entries"].get(tag) or {}
            if old.get("file") and os.path.isfile(os.path.join(CACHE_DIR, old["file"])):
                entries[tag] = dict(old, path=os.path.join(CACHE_DIR, old["file"]), stale=True)
            continue
        todo.append((tag, url, path or os.path.join(CACHE_DIR, _safe_name(tag) + ".srs")))

    if todo:
        def work(item):
            tag, url, dest = item
            try:
                fmt, size = _fetch(url, dest)
                return tag, {"file": os.path.basename(dest), "format": fmt, "url": url,
                             "ts": now, "size": size}, None
            except Exception as e:                     # noqa: BLE001
                return tag, None, str(e)[:200]

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            for tag, ent, err in ex.map(work, todo):
                if ent:
                    entries[tag] = ent
                    man["entries"][tag] = ent
                    failed.pop(tag, None)
                else:
                    errors.append({"tag": tag, "error": err})
                    failed[tag] = now
                    # 旧文件还在就继续用：过期数据也比没有强，但要让调用方知道
                    old = man["entries"].get(tag) or {}
                    if old.get("file") and os.path.isfile(os.path.join(CACHE_DIR, old["file"])):
                        entries[tag] = dict(old, path=os.path.join(CACHE_DIR, old["file"]),
                                            stale=True)
        man["failed"] = failed
        try:
            P.write_atomic(MANIFEST, json.dumps(man, ensure_ascii=False, indent=1), 0o644)
        except Exception:                              # noqa: BLE001
            pass                                       # 清单写不进去只影响下次复用，不影响本次结论

    for tag in entries:
        if not entries[tag].get("path") and entries[tag].get("file"):
            entries[tag]["path"] = os.path.join(CACHE_DIR, entries[tag]["file"])
    return entries, errors


class Matcher:
    """`sing-box rule-set match` 的批处理封装。

    每个 tag×value 是一次子进程（约 100ms），一次查询最多 20 多个 tag，
    串行要 2 秒以上，所以先并发预热再按需取。查不到/文件缺失一律 None
    （= 该条件不可判定），绝不当成 False。
    """

    def __init__(self, entries):
        self.entries = entries
        self.res = {}
        self.failed = {}

    def prefetch(self, values, only=None):
        """并发预热 (tag, value) 组合。

        only 限定只预热这些 tag：走查是按顺序进行的，命中通常发生在第 12–14 条，
        把后面 20 个规则集也跑一遍纯属浪费（真机实测 24 个规则集全跑要 2 秒）。
        """
        tags = [t for t in (only if only is not None else self.entries) if t in self.entries]
        tasks = []
        for tag in tags:
            for v in values:
                if v and (tag, v) not in self.res and (tag, v) not in self.failed:
                    tasks.append((tag, v))
        if not tasks:
            return
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            for (tag, v), got in zip(tasks, ex.map(lambda a: self._one(*a), tasks)):
                if got is None:
                    self.failed[(tag, v)] = True
                else:
                    self.res[(tag, v)] = got

    def _one(self, tag, value):
        ent = self.entries.get(tag) or {}
        path = ent.get("path")
        if not path or not os.path.isfile(path):
            return None
        rc, out = _run([SB_BIN, "rule-set", "match", "-f", ent.get("format") or "binary",
                        path, value], timeout=25)
        if rc != 0:
            return None                                # FATAL：文件坏了/版本不兼容
        return bool(out.strip())

    def match(self, tag, values):
        """任一 value 命中即为真；全部不可判定则 None。"""
        seen_unknown = False
        for v in values:
            if not v:
                continue
            if (tag, v) in self.failed:
                seen_unknown = True
                continue
            if (tag, v) not in self.res:
                self.prefetch([v])
            got = self.res.get((tag, v))
            if got is True:
                return True
            if got is None:
                seen_unknown = True
        return None if seen_unknown else False


# ---------------------------------------------------------------------------
# 条件求值（三值逻辑：True / False / None=不知道）
# ---------------------------------------------------------------------------
def _as_list(v):
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def _domain_cond(kind, want, domain):
    if not domain:
        return False
    d = domain.lower()
    for item in _as_list(want):
        w = str(item).lower().lstrip(".")
        if not w:
            continue
        if kind == "domain" and d == w:
            return True
        if kind == "domain_suffix" and (d == w or d.endswith("." + w)):
            return True
        if kind == "domain_keyword" and w in d:
            return True
        if kind == "domain_regex":
            try:
                if re.search(w, d):
                    return True
            except re.error:
                return None
    return False


def _port_cond(want, port):
    for item in _as_list(want):
        try:
            if int(item) == port:
                return True
        except (TypeError, ValueError):
            return None
    return False


def _port_range_cond(want, port):
    hit = False
    for item in _as_list(want):
        m = RE_RANGE.match(str(item).strip())
        if not m:
            return None
        lo = int(m.group(1)) if m.group(1) else 0
        hi = int(m.group(2)) if m.group(2) else 65535
        if lo <= port <= hi:
            hit = True
    return hit


_PRIVATE_NETS = [ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "169.254.0.0/16",
    "::1/128", "fc00::/7", "fe80::/10")]


def _ip_private(ip):
    """sing-box 的 ip_is_private 覆盖 RFC1918 + 回环 + 链路本地 + fc00::/7。

    真机证据：COEXISTENCE.md 里 Tailscale 的 fd7a::/48 会被 bypass 的
    ip_is_private 命中（这正是 00-dert-dns.json 要抢在它前面加规则的原因）。
    注意 100.64.0.0/10（CGNAT）**不在**其中——所以 Tailscale 的 v4 地址段
    只能靠 ts-ep 规则显式兜住。
    """
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return None
    return any(a in n for n in _PRIVATE_NETS if n.version == a.version)


def _ip_cidr_cond(want, ip):
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return None
    for item in _as_list(want):
        try:
            if a in ipaddress.ip_network(str(item), strict=False):
                return True
        except ValueError:
            return None
    return False


def eval_rule(rule, ctx, matcher):
    """返回 True / False / None。None = 有无法静态判定的条件。"""
    if not isinstance(rule, dict):
        return None
    invert = bool(rule.get("invert"))
    if rule.get("type") == "logical":
        mode = str(rule.get("mode") or "and").lower()
        subs = [eval_rule(r, ctx, matcher) for r in (rule.get("rules") or [])]
        if mode == "or":
            val = True if any(s is True for s in subs) else (None if any(s is None for s in subs) else False)
        else:
            val = False if any(s is False for s in subs) else (None if any(s is None for s in subs) else True)
        if invert:
            val = None if val is None else (not val)
        return val

    result = True
    for key, want in rule.items():
        if key in NON_COND:
            continue
        got = _eval_cond(key, want, ctx, matcher)
        if got is False:
            return False if not invert else True
        if got is None:
            result = None
    if invert:
        return None if result is None else (not result)
    return result


def _eval_cond(key, want, ctx, matcher):
    if key not in DECIDABLE:
        return None                                    # 进程/协议/网卡类条件：静态判不了
    if key in ("domain", "domain_suffix", "domain_keyword", "domain_regex"):
        return _domain_cond(key, want, ctx.get("domain") or "")
    if key == "rule_set":
        vals = [v for v in (ctx.get("domain"), ctx.get("ip")) if v]
        if not vals:
            return None
        agg = False
        for tag in _as_list(want):
            got = matcher.match(str(tag), vals)
            if got is True:
                return True
            if got is None:
                agg = None
        return agg
    if key == "ip_is_private":
        return None if not ctx.get("ip") else _ip_private(ctx["ip"])
    if key == "ip_cidr":
        return None if not ctx.get("ip") else _ip_cidr_cond(want, ctx["ip"])
    if key == "port":
        return _port_cond(want, ctx.get("port") or 0) if ctx.get("port") else None
    if key == "port_range":
        return _port_range_cond(want, ctx.get("port") or 0) if ctx.get("port") else None
    if key == "network":
        return None if not ctx.get("network") else str(ctx["network"]) in [str(x) for x in _as_list(want)]
    if key == "inbound":
        return None if not ctx.get("inbound") else str(ctx["inbound"]) in [str(x) for x in _as_list(want)]
    if key == "query_type":
        return None if not ctx.get("qtype") else str(ctx["qtype"]).upper() in \
            [str(x).upper() for x in _as_list(want)]
    if key == "protocol":
        return None if not ctx.get("protocol") else str(ctx["protocol"]) in \
            [str(x) for x in _as_list(want)]
    return None


# ---------------------------------------------------------------------------
# 规则走查
# ---------------------------------------------------------------------------
TERMINAL_ACTIONS = {"reject", "bypass", "hijack-dns", "predefined"}
STEP_ACTIONS = {"sniff", "resolve", "route-options", "route"}


def describe(rule):
    """规则条件的可读描述（只用于展示，不参与判定）。"""
    if not isinstance(rule, dict):
        return "—"
    if rule.get("type") == "logical":
        mode = " 或 " if str(rule.get("mode")).lower() == "or" else " 且 "
        inner = mode.join(describe(r) for r in (rule.get("rules") or []))
        return ("非(%s)" % inner) if rule.get("invert") else "(%s)" % inner
    parts = []
    for key, want in rule.items():
        if key in NON_COND:
            continue
        items = _as_list(want)
        text = "、".join(str(x) for x in items[:4]) + ("…" if len(items) > 4 else "")
        label = {
            "domain": "域名", "domain_suffix": "域名后缀", "domain_keyword": "域名含",
            "domain_regex": "域名正则", "ip_cidr": "IP 属于", "ip_is_private": "内网地址",
            "port": "端口", "port_range": "端口范围", "network": "协议", "inbound": "入站",
            "rule_set": "规则集", "protocol": "应用协议", "query_type": "查询类型",
        }.get(key, key)
        if key == "ip_is_private":
            parts.append(label)
        else:
            parts.append("%s %s" % (label, text))
    body = "、".join(parts) if parts else "（无条件）"
    return ("非(%s)" % body) if rule.get("invert") else body


def _rule_tags(rule):
    """一条规则（含 logical 子规则）引用了哪些规则集。"""
    if not isinstance(rule, dict):
        return []
    if rule.get("type") == "logical":
        out = []
        for sub in (rule.get("rules") or []):
            out += _rule_tags(sub)
        return out
    return [str(t) for t in _as_list(rule.get("rule_set")) if t]


PREFETCH_WINDOW = 8   # 每次预热往后看几条规则：够覆盖常见命中位置，又不至于全量


def walk(rules, ctx, matcher, kind, values=None):
    """按顺序走规则，返回 (决定, 全部步骤)。

    kind="route"：outbound / reject / bypass 是终点；sniff、resolve 只是过程。
    kind="dns"  ：server / reject / predefined 是终点；route-options 只是过程；
                  match_response 的规则依赖响应内容，单独列出（不能当普通条件）。

    values：用于预热规则集判定的候选值（域名 / IP）。走查命中即止，所以规则集
    判定也按窗口预热——否则每次查询都要为后面用不到的规则集起 20 个子进程。
    """
    rules = rules or []
    steps, decision = [], None
    tags_by_idx = [_rule_tags(r) for r in rules]
    for i, rule in enumerate(rules):
        if not isinstance(rule, dict):
            continue
        if values and i < len(tags_by_idx):
            window = {t for j in range(i, min(i + PREFETCH_WINDOW, len(tags_by_idx)))
                      for t in tags_by_idx[j]}
            if window:
                matcher.prefetch(values, only=window)
        if kind == "dns" and rule.get("match_response"):
            steps.append({"i": i, "state": "post", "cond": describe(rule),
                          "effect": "响应 IP 命中时改用它：%s" % (rule.get("server") or "?")})
            continue
        val = eval_rule(rule, ctx, matcher)
        action = str(rule.get("action") or "")
        if val is True:
            if kind == "route":
                out = rule.get("outbound")
                if out:
                    decision = {"rule": i, "cond": describe(rule), "outbound": out,
                                "action": "outbound"}
                elif action in TERMINAL_ACTIONS:
                    decision = {"rule": i, "cond": describe(rule), "action": action}
                else:
                    steps.append({"i": i, "state": "pass", "cond": describe(rule),
                                  "effect": action or "（无动作）"})
                    continue
            else:
                srv = rule.get("server")
                if srv or action in TERMINAL_ACTIONS:
                    decision = {"rule": i, "cond": describe(rule), "server": srv,
                                "action": action or "route"}
                else:
                    steps.append({"i": i, "state": "pass", "cond": describe(rule),
                                  "effect": action or "（无动作）"})
                    continue
            steps.append({"i": i, "state": "hit", "cond": describe(rule),
                          "effect": _effect(decision)})
            return decision, steps
        steps.append({"i": i, "state": "unknown" if val is None else "skip",
                      "cond": describe(rule), "effect": ""})
    return decision, steps


def _effect(dec):
    if dec.get("outbound"):
        return "→ %s" % dec["outbound"]
    if dec.get("server"):
        return "→ DNS %s" % dec["server"]
    return "→ %s" % dec.get("action", "")


# ---------------------------------------------------------------------------
# DNS：静态判定 + 真实观测
# ---------------------------------------------------------------------------
def dns_servers(cfg):
    return {str(s.get("tag")): s for s in ((cfg.get("dns") or {}).get("servers") or [])
            if isinstance(s, dict) and s.get("tag")}


def dns_decision(cfg, domain, matcher):
    """这个域名会由哪个 DNS 服务器回答。"""
    dns = cfg.get("dns") or {}
    servers = dns_servers(cfg)
    dec, steps = walk(dns.get("rules") or [], {"domain": domain, "qtype": "A"},
                      matcher, "dns", values=[domain])
    tag = (dec or {}).get("server") or dns.get("final") or ""
    srv = servers.get(tag) or {}
    out = {
        "tag": tag,
        "type": str(srv.get("type") or ""),
        "server": str(srv.get("server") or ""),
        "detour": str(srv.get("detour") or ""),
        "rule": (dec or {}).get("rule"),
        "cond": (dec or {}).get("cond") or "",
        "action": (dec or {}).get("action") or "",
        "fakeip": str(srv.get("type") or "") == "fakeip",
        "steps": steps,
    }
    if out["fakeip"]:
        out["ranges"] = [r for r in (srv.get("inet4_range"), srv.get("inet6_range")) if r]
    return out


def fakeip_ranges(cfg):
    out = []
    for s in dns_servers(cfg).values():
        if str(s.get("type")) == "fakeip":
            for key in ("inet4_range", "inet6_range"):
                if s.get(key):
                    try:
                        out.append(ipaddress.ip_network(str(s[key]), strict=False))
                    except ValueError:
                        pass
    return out


def is_fakeip(ip, ranges):
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(a in n for n in ranges if n.version == a.version)


def _dns_addr():
    host, _, port = DNS_ADDR.rpartition(":")
    try:
        return host or "127.0.0.1", int(port or 53)
    except ValueError:
        return "127.0.0.1", 53


def _build_query(name, qtype):
    tid = int.from_bytes(os.urandom(2), "big")
    head = struct.pack("!HHHHHH", tid, 0x0100, 1, 0, 0, 0)
    q = b""
    for label in name.rstrip(".").split("."):
        raw = label.encode("idna")
        if not raw or len(raw) > 63:
            raise ValueError("域名标签不合法")
        q += bytes([len(raw)]) + raw
    return tid, head + q + b"\x00" + struct.pack("!HH", qtype, 1)


def _read_name(buf, off):
    labels, jumped, end = [], False, off
    while True:
        if off >= len(buf):
            raise ValueError("域名越界")
        n = buf[off]
        if n == 0:
            off += 1
            if not jumped:
                end = off
            break
        if n & 0xC0 == 0xC0:
            if off + 1 >= len(buf):
                raise ValueError("指针越界")
            ptr = ((n & 0x3F) << 8) | buf[off + 1]
            if not jumped:
                end = off + 2
            jumped = True
            off = ptr
            continue
        off += 1
        labels.append(buf[off:off + n].decode("latin-1"))
        off += n
        if not jumped:
            end = off
    return ".".join(labels), end


def _parse_response(buf, tid):
    if len(buf) < 12:
        raise ValueError("响应过短")
    rid, flags, qd, an, _, _ = struct.unpack("!HHHHHH", buf[:12])
    if rid != tid:
        raise ValueError("事务号不匹配")
    rcode = flags & 0x000F
    truncated = bool(flags & 0x0200)
    off = 12
    for _ in range(qd):
        _, off = _read_name(buf, off)
        off += 4
    out = {"rcode": rcode, "truncated": truncated, "a": [], "aaaa": [], "cname": []}
    for _ in range(an):
        _, off = _read_name(buf, off)
        if off + 10 > len(buf):
            break
        rtype, _, _, rdlen = struct.unpack("!HHIH", buf[off:off + 10])
        off += 10
        rdata = buf[off:off + rdlen]
        off += rdlen
        if rtype == 1 and rdlen == 4:
            out["a"].append(str(ipaddress.IPv4Address(rdata)))
        elif rtype == 28 and rdlen == 16:
            out["aaaa"].append(str(ipaddress.IPv6Address(rdata)))
        elif rtype == 5:
            try:
                out["cname"].append(_read_name(buf, off - rdlen)[0])
            except ValueError:
                pass
    return out


def dns_query(name, qtype, timeout=2.5):
    """问 sing-box 的 dns-in（127.0.0.1:5353），拿客户端真正会得到的答案。

    截断（TC）时按 RFC 1035 退回 TCP——sing-box 的 dns-in 同时监听 tcp+udp，
    DebRT 的注释里也专门写过"只绑 UDP 会让 TCP DNS 直接 connection refused"。
    """
    host, port = _dns_addr()
    qname = name.rstrip(".")
    tid, pkt = _build_query(qname, qtype)
    t0 = time.time()
    try:
        s = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(timeout)
        try:
            s.sendto(pkt, (host, port))
            data, _ = s.recvfrom(4096)
        finally:
            s.close()
        res = _parse_response(data, tid)
        if res["truncated"]:
            res = _dns_query_tcp(host, port, qname, qtype, timeout)
    except Exception as e:                             # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e), "qtype": qtype}
    res.update({"ok": True, "qtype": qtype, "elapsed_ms": int((time.time() - t0) * 1000)})
    return res


def _dns_query_tcp(host, port, name, qtype, timeout):
    tid, pkt = _build_query(name, qtype)
    with socket.create_connection((host, port), timeout=timeout) as s:
        s.sendall(struct.pack("!H", len(pkt)) + pkt)
        hdr = b""
        while len(hdr) < 2:
            chunk = s.recv(2 - len(hdr))
            if not chunk:
                break
            hdr += chunk
        if len(hdr) < 2:
            raise ValueError("TCP DNS 响应缺少长度前缀")
        n = struct.unpack("!H", hdr)[0]
        data = b""
        while len(data) < n:
            chunk = s.recv(n - len(data))
            if not chunk:
                break
            data += chunk
    return _parse_response(data, tid)


# ---------------------------------------------------------------------------
# 出口
# ---------------------------------------------------------------------------
def outbound_map(cfg):
    out = {}
    for key in ("outbounds", "endpoints"):
        for o in (cfg.get(key) or []):
            if isinstance(o, dict) and o.get("tag"):
                out[str(o["tag"])] = o
    return out


def clash_state(cfg, timeout=2):
    """读 selector/urltest 的当前选择（真值，不猜）。

    读不到不算错：面板可能没开 API、secret 不对、sing-box 刚重启。此时退回
    配置里的第一个成员，并在结果里标注 `guess: true`。
    """
    api = None
    for svc in (cfg.get("services") or []):
        if isinstance(svc, dict) and svc.get("type") == "api" and svc.get("listen_port"):
            api = (str(svc.get("listen") or "127.0.0.1"), svc.get("listen_port"),
                   str(svc.get("secret") or ""))
            break
    if api is None:
        ca = ((cfg.get("experimental") or {}).get("clash_api") or {})
        ctl = str(ca.get("external_controller") or "")
        if ctl:
            host, _, port = ctl.rpartition(":")
            api = (host or "127.0.0.1", port, str(ca.get("secret") or ""))
    if api is None:
        return {}
    host = api[0] if api[0] not in ("", "0.0.0.0", "::") else "127.0.0.1"
    url = "http://%s:%s/proxies" % (host, api[1])
    req = urllib.request.Request(url)
    if api[2]:
        req.add_header("Authorization", "Bearer " + api[2])
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.load(resp)
    except Exception:                                  # noqa: BLE001
        return {}
    out = {}
    for tag, node in (data.get("proxies") or {}).items():
        if isinstance(node, dict):
            out[str(tag)] = {"now": node.get("now") or "", "type": node.get("type") or ""}
    return out


def outbound_chain(cfg, tag, state):
    """tag → 实际出口。selector/urltest 沿当前选择往下钻。"""
    obs = outbound_map(cfg)
    chain, seen, cur = [], set(), str(tag or "")
    guess = False
    while cur and cur not in seen:
        seen.add(cur)
        o = obs.get(cur)
        if not o:
            chain.append({"tag": cur, "type": "", "missing": True})
            break
        node = {"tag": cur, "type": str(o.get("type") or "")}
        if o.get("server"):
            node["server"] = str(o["server"])
            node["port"] = o.get("server_port")
        if o.get("type") == "tailscale" and o.get("hostname"):
            node["hostname"] = str(o["hostname"])
        chain.append(node)
        if node["type"] in ("selector", "urltest", "fallback", "loadbalance"):
            nxt = (state.get(cur) or {}).get("now")
            if not nxt:
                nxt = (o.get("outbounds") or [None])[0]
                guess = True
            cur = nxt
        else:
            break
    return {"chain": chain, "guess": guess}


def classify(chain):
    """终点的语义：direct / reject / proxy / tailscale / unknown。"""
    if not chain:
        return "unknown"
    last = chain[-1]
    t = last.get("type") or ""
    if t in ("direct",):
        return "direct"
    if t in ("block", "reject"):
        return "reject"
    if t == "tailscale":
        return "tailscale"
    if last.get("missing"):
        return "unknown"
    if t in ("selector", "urltest", "fallback", "loadbalance"):
        return "proxy"                                 # 还在选择器上（无成员），按代理算
    return "proxy"


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def lookup(raw):
    t = parse_target(raw)
    cfg = effective_config()
    reg = collect_rule_sets(cfg)
    entries, cache_errors = ensure_cache(reg)
    matcher = Matcher(entries)

    domain = t["host"] if t["kind"] == "domain" else ""
    dns = None
    answers = []
    if domain:
        dns = dns_decision(cfg, domain, matcher)
        qtypes = [1]
        strategy = str((cfg.get("dns") or {}).get("strategy") or "")
        if strategy not in ("ipv4_only",):
            qtypes.append(28)
        for qt in qtypes:
            answers.append(dns_query(domain, qt))
    else:
        answers = [{"ok": True, "qtype": 1 if t["kind"] == "ip" else 0,
                    "a": [t["host"]] if ":" not in t["host"] else [],
                    "aaaa": [t["host"]] if ":" in t["host"] else [],
                    "rcode": 0, "cname": [], "elapsed_ms": 0}]

    fakes = fakeip_ranges(cfg)
    ips = []
    for a in answers:
        if not a.get("ok"):
            continue
        for ip in (a.get("a") or []) + (a.get("aaaa") or []):
            if ip not in ips:
                ips.append(ip)
    fake_ips = [ip for ip in ips if is_fakeip(ip, fakes)]
    real_ips = [ip for ip in ips if ip not in fake_ips]

    # 路由求值：每个候选地址一次（最多 3 个）。
    # fakeip 要**参与**求值：nft 重定向时包上的目的地址就是它，sing-box 的
    # ip_is_private / geoip-cn 看到的也是它（198.19.x.x 既不是内网也不在 CN），
    # 所以这一类规则在 fakeip 下同样是可判定的，不该标 unknown。
    eval_ips = real_ips[:MAX_VALUES] or fake_ips[:1] or [""]
    values = ([domain] if domain else []) + [ip for ip in eval_ips if ip]
    ctxs = [{"domain": domain, "ip": ip, "port": t["port"],
             "network": "tcp", "inbound": "tun-in"} for ip in eval_ips]

    results = []
    for ctx in ctxs:
        dec, steps = walk((cfg.get("route") or {}).get("rules") or [], ctx, matcher,
                          "route", values=values)
        results.append({"ctx": ctx, "decision": dec, "steps": steps})
    primary = results[0]

    state = clash_state(cfg)
    dec = primary["decision"] or {}
    final_tag = (cfg.get("route") or {}).get("final") or ""
    if dec.get("outbound"):
        target_tag = dec["outbound"]
    elif dec.get("action") in ("bypass", "reject"):
        target_tag = ""
    else:
        target_tag = final_tag

    if dec.get("action") == "bypass":
        ob = {"chain": [{"tag": "（内核 NAT 直出）", "type": "bypass"}], "guess": False}
        kind = "bypass"
    elif dec.get("action") == "reject":
        ob = {"chain": [{"tag": "（reject）", "type": "reject"}], "guess": False}
        kind = "reject"
    else:
        ob = outbound_chain(cfg, target_tag, state)
        kind = classify(ob["chain"])

    variants = []
    for r in results[1:]:
        d = r["decision"] or {}
        key = (d.get("outbound") or d.get("action") or final_tag)
        if key != (dec.get("outbound") or dec.get("action") or final_tag):
            variants.append({"ip": r["ctx"].get("ip") or "",
                             "rule": d.get("rule"),
                             "cond": d.get("cond") or "",
                             "outbound": d.get("outbound") or d.get("action") or final_tag})

    notes = []
    if dns and dns.get("fakeip"):
        if fake_ips:
            notes.append("DNS 返回 fake IP（%s）：连接的目的地址就是它，geoip 类规则按它求值"
                         "（不会命中 CN），所以真正决定去向的是域名规则。" % fake_ips[0])
        elif ips:
            # 规则说 fakeip、实测是真地址：多半是 sing-box 的 DNS 缓存还留着旧答案
            notes.append("按 dns.rules 应返回 fake IP，但实际取到真实地址（可能是 DNS 缓存），"
                         "已按真实地址求值。")
        else:
            notes.append("按 dns.rules 判定该域名会拿到 fake IP（本次没取到实际答案），"
                         "决定去向的是域名规则。")
    dns_failed = [a for a in answers if not a.get("ok")]
    if dns_failed:
        notes.append("DNS 观测失败（%s），结论只基于配置推导。" % dns_failed[0].get("error", "")[:80])
    if dns and dns.get("detour"):
        notes.append("DNS 服务器 %s 自身经 %s 出网。" % (dns["tag"], dns["detour"]))
    if ob.get("guess"):
        notes.append("没读到 Clash API 的当前选择，出口节点按配置里的第一个成员推算。")
    if cache_errors:
        notes.append("有 %d 个规则集未能就绪（%s），相关规则判为「无法判定」。"
                     % (len(cache_errors), "、".join(e["tag"] for e in cache_errors[:3])))
    if variants:
        notes.append("同一域名的其他地址结论不同，见 variants。")
    if not domain:
        notes.append("输入是 IP：不经过 DNS，直接按 IP 规则分流。")

    return {
        "ok": True,
        "input": t,
        "verdict": {"kind": kind,
                    "rule": dec.get("rule"),
                    "cond": dec.get("cond") or "",
                    "action": dec.get("action") or "",
                    "outbound": dec.get("outbound") or "",
                    "final": final_tag if not dec else ""},
        "outbound": ob,
        "dns": dns,
        "answers": answers,
        "fakeip": fake_ips,
        "ips": ips,
        "steps": primary["steps"],
        "variants": variants,
        "notes": notes,
        "cache": {"rule_sets": len(entries), "errors": cache_errors},
        "assume": {"inbound": "tun-in", "network": "tcp", "port": t["port"]},
    }


def cache_status():
    man = _load_manifest()
    ents = man.get("entries") or {}
    now = int(time.time())
    rows, total = [], 0
    for tag, e in sorted(ents.items()):
        size = int(e.get("size") or 0)
        total += size
        rows.append({"tag": tag, "ts": int(e.get("ts") or 0),
                     "age_s": max(0, now - int(e.get("ts") or 0)),
                     "size": size, "format": e.get("format") or ""})
    return {"ok": True, "dir": CACHE_DIR, "count": len(rows), "bytes": total,
            "ttl_s": CACHE_TTL, "rule_sets": rows}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    action = argv[0] if argv else "lookup"
    rest = argv[1:]

    if action == "lookup":
        target = rest[0] if rest else ""
        if not target:
            try:
                body = json.loads(sys.stdin.read() or "{}")
                target = str(body.get("target") or "")
            except Exception:
                target = ""
        print(json.dumps(lookup(target), ensure_ascii=False))
        return 0

    if action == "refresh":
        cfg = effective_config()
        reg = collect_rule_sets(cfg)
        entries, errors = ensure_cache(reg, force=True)
        print(json.dumps({"ok": True, "count": len(entries), "errors": errors},
                         ensure_ascii=False))
        return 0

    if action == "status":
        print(json.dumps(cache_status(), ensure_ascii=False))
        return 0

    P.die("USAGE", "未知动作：%s" % action, "合法动作：lookup / refresh / status")


if __name__ == "__main__":
    sys.exit(main())
