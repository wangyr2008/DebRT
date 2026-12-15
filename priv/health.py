#!/usr/bin/env python3
"""DebRT 健康检查（v0.1.81 / P4）。

一条命令给出结构化健康状态，供面板、外部监控（systemd timer / cron / Zabbix /
node_exporter textfile）直接消费。**只读，不改任何东西。**

为什么单独做一个子命令，而不是让调用方自己拼 `systemctl` / `nft`：
  1. "健康"的判据散落在多处（服务、nft 表、v6 目标是否跟当前前缀、DNS 双路径、
     收敛失败标记、磁盘余量），每处都有坑（见下面各 check 的注释）；
  2. 判据要能**一起演进**——比如以后新增一项检查，所有调用方自动受益；
  3. 需要**可测试**：喂假根 + 假命令就能断言判定结果。

退出码：0 = 全部通过；1 = 有失败项（监控可以直接看退出码）。

用法：
    health.py            输出 JSON
    health.py --quiet    只输出失败项
"""

import ipaddress
import json
import os
import shutil
import subprocess
import sys
import time

# 从 DERT_FSROOT 推导数据根（与 lib.sh 的推导方式一致，未设时即生产路径）
_FS = os.environ.get("DERT_FSROOT", "")
E = _FS + "/etc/dert"
V = _FS + "/var/lib/dert"
R = _FS + "/run/dert"

SERVICES = ("dert-panel", "dert-pppoe", "dnsmasq", "sing-box", "dert-netwatch")


def run(args, timeout=8):
    """跑一条命令，返回 (rc, stdout)。任何异常都当成失败，不抛。"""
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout
    except Exception:
        return 127, ""


def check(checks, name, ok, detail=""):
    checks.append({"name": name, "ok": bool(ok), "detail": detail})
    return bool(ok)


def _pppoe_mode():
    """是否 PPPoE 上网：True/False；读不到配置返回 None（按可选项处理）。"""
    try:
        with open(E + "/config.json", encoding="utf-8") as f:
            return (json.load(f).get("wan") or {}).get("mode") == "pppoe"
    except Exception:
        return None


def service_checks(checks):
    # dert-pppoe 只在 PPPoE 接入时才是必须项（与 applyops.degraded_services 同判据）。
    # 此前无条件检查：DHCP/静态 WAN 用户永远 healthy=false，告警被淹。
    pppoe = _pppoe_mode()
    for s in SERVICES:
        if s == "dert-pppoe" and pppoe is not True:
            check(checks, f"service:{s}", True,
                  "跳过（非 PPPoE 上网）" if pppoe is False else "跳过（读不到配置）")
            continue
        rc, _ = run(["systemctl", "is-active", "--quiet", s])
        check(checks, f"service:{s}", rc == 0, "active" if rc == 0 else "inactive")


def failed_units(checks):
    rc, out = run(["systemctl", "--failed", "--no-legend", "--plain"])
    n = len([l for l in out.splitlines() if l.strip()])
    check(checks, "systemd:failed_units", n == 0, f"{n} 个失败单元")


def nft_checks(checks):
    """分流表存在且规则数正确。

    v0.1.64 起分流用 `redirect to :5353`（目标地址由内核按入接口选，前缀变了
    不用改表），正常是 3 条：pre 链的白名单 1 条 + out 链的 127.0.0.1 / ::1 各 1 条。
    条数仍是回归信号——`nft -f` 对已存在的表是**追加**而非替换（真机曾堆到 20 条）。
    """
    rc, out = run(["nft", "list", "table", "inet", "dert_dns"])
    if rc != 0:
        check(checks, "nft:dert_dns", False, "表不存在（DNS 分流未生效）")
        return
    n = sum(1 for l in out.splitlines() if "redirect to :5353" in l)
    check(checks, "nft:dert_dns_rules", n == 3, f"{n} 条（应为 3）")


def mark_checks(checks):
    """盘上 dert-base.nft 的 dns_bypass mark 必须等于内核里 ip rule 9000 的 OutputMark。

    覆盖一个**静默**故障：sing-box 升级后重启，内核的 mark 换了、盘上的 nft 没换，
    收敛又因「生成物与盘上文件一致」提前返回——dnsmasq 的上游查询落进 tun0 被
    hijack 成 fakeip，非白名单设备的外网域名全断，而所有服务都是 active
    （真机 2026-12-03）。健康检查是唯一能在面板上看见它的地方。

    两端任一缺失就跳过（不是故障）：sing-box 没跑时内核里没有 9000 规则；新装机
    器上还没有 dert-base.nft。只读，不改任何东西。
    """
    have = ""
    try:
        with open(_FS + "/etc/nftables.d/dert-base.nft", encoding="utf-8") as f:
            in_chain = False
            for line in f:
                if "chain dns_bypass" in line:
                    in_chain = True
                    continue
                if in_chain and "meta mark set" in line:
                    parts = line.split()
                    if "set" in parts:
                        have = parts[parts.index("set") + 1]
                        break
                if in_chain and line.strip() == "}":
                    break
    except OSError:
        return
    rc, out = run(["ip", "rule", "show"])
    live = ""
    if rc == 0:
        for line in (out or "").splitlines():
            if not line.startswith("9000:"):
                continue
            parts = line.split()
            if "fwmark" in parts:
                live = parts[parts.index("fwmark") + 1].split("/")[0]
                break
    if not have or not live:
        check(checks, "nft:dns_bypass_mark", True, "跳过（sing-box 未运行或文件缺失）")
        return
    try:
        same = int(have, 16) == int(live, 16)
    except ValueError:
        same = False
    check(checks, "nft:dns_bypass_mark", same,
          "一致 %s" % have if same else
          "盘上 %s ≠ 内核 %s：dnsmasq 上游会被 hijack 成 fakeip，执行一次收敛"
          % (have, live))


def radv_checks(checks):
    """sd-radv 的 ICMPv6 raw socket 必须还在（v0.1.149）。

    覆盖一个**静默**故障：systemd 257.13 的 `radv_timeout()` 在单次 `sendmsg`
    失败时直接 `sd_radv_stop()`——销毁周期 RA 与 RS 收包的 event source、关闭
    ICMPv6 socket、状态置 IDLE；而 `radv_add_prefix()` 只在 `sd_radv_is_running()`
    为真时才发 RA，从不重启引擎。结果是 RA 永久停发，客户端保留旧 GUA
    （valid 2.4 天）但默认路由 30 分钟后过期 →「Wi-Fi 里有 IPv6 地址但上不了网」，
    而所有服务都是 active（真机 2026-12-01 换前缀后复现）。

    判据是零成本且确定性的：`sd_radv_start()` 会 `icmp6_bind(br-lan)` 打开一个
    `SOCK_RAW/IPPROTO_ICMPV6`，`sd_radv_stop()` 会 `safe_close()` 它；br-lan 没有
    开 IPv6AcceptRA，所以 networkd 在 br-lan 上唯一的 ipv6-icmp raw socket 就是
    radv 的。socket 消失 == 引擎停机。不需要 root（`ss` 不带 `-p` 即可）。
    """
    # 没有全局 v6 说明 IPv6 关着，不检查（不是故障）
    rc, out = run(["ip", "-6", "addr", "show", "dev", "br-lan", "scope", "global"])
    if rc != 0 or not any("inet6" in l for l in out.splitlines()):
        return
    rc, out = run(["ss", "-H", "-A", "raw"])
    if rc != 0:
        return  # ss 不可用（测试环境/极简系统）：不误报
    alive = any("%br-lan:ipv6-icmp" in l for l in out.splitlines())
    check(checks, "ipv6:radv_socket", alive,
          "radv 在跑" if alive else
          "sd-radv 已停机（RA 不再发送，客户端默认路由 30 分钟后失效；"
          "`networkctl reconfigure br-lan` 可重建）")


def prefix_checks(checks):
    """nft 里的 v6 DNAT 目标必须等于 br-lan 当前 GUA。

    前缀变化后若没跟上，白名单设备的 v6 DNS 会全部打向不存在的地址
    （真机 2026-11-12 实测 437 个包落空）。
    """
    rc, out = run(["ip", "-6", "addr", "show", "dev", "br-lan", "scope", "global"])
    gua = ""
    for line in out.splitlines():
        if "inet6" in line and "dynamic" in line:
            gua = line.split()[1].split("/")[0]
            break
    if not gua:
        for line in out.splitlines():
            if "inet6" in line and "temporary" not in line:
                gua = line.split()[1].split("/")[0]
                break
    if not gua:
        check(checks, "ipv6:br_lan_gua", True, "无全局 v6（可能已关闭 v6）")
        return

    # LAN 与 WAN 同前缀 → 路由表出现两条相同的 /64，选路优先 ppp0，发往 LAN
    # 客户端的包全被送进 WAN，LAN 的 v6 彻底不通（真机 2026-11-14 08:39：
    # ppp0 与 br-lan 都是 ...:1fe0::/64，`ip -6 route get <客户端>` 返回 dev ppp0）。
    # 成因是运营商委派的 PD 是 /60，而 WAN 的 IA_NA 地址就落在第一个 /64 里。
    rc, wan_out = run(["ip", "-6", "addr", "show", "dev", "ppp0", "scope", "global"])
    wan_gua = ""
    for line in wan_out.splitlines():
        if "inet6" in line and "temporary" not in line:
            wan_gua = line.split()[1].split("/")[0]
            break
    if wan_gua:
        try:
            same = (ipaddress.ip_network(gua + "/64", strict=False) ==
                    ipaddress.ip_network(wan_gua + "/64", strict=False))
        except ValueError:
            same = False
        check(checks, "ipv6:lan_wan_prefix", not same,
              f"LAN 与 WAN 同前缀 {gua}/64（发往客户端的包会被送到 ppp0）"
              if same else "不同前缀")

    # v0.1.64 起分流表用 `redirect to :5353` 而不是 `dnat ip6 to [<LAN GUA>]:5353`
    # ——目标地址由内核按入接口选，前缀变了也不用改表。原来的 `nft:v6_target`
    # 检查（表里的 v6 目标必须等于当前 GUA）因此永远找不到目标、长期误报，
    # 已于 v0.1.147 删除；「白名单 DNS 确实指向 5353」由 nft_checks 的条数覆盖。


def dns_checks(checks):
    """5353 在监听 + resolv.conf 指回本机 dnsmasq。

    resolv.conf 被 pppd 的 usepeerdns 改写后，路由器自身会绕过 dnsmasq，
    局域网主机名（.lan）解析不了（真机 2026-11-12 实测）。
    """
    # 查 TCP 而不是 UDP：mDNS 也占 UDP 5353，`ss -lnu` 会在 sing-box 没就绪时
    # 误报「在监听」。dns-in 同时监听 TCP+UDP，mDNS 不用 TCP（审计 §5）。
    rc, out = run(["ss", "-Hltn", "sport = :5353"])
    listening = bool(out.strip())
    check(checks, "dns:5353_listening", listening,
          "白名单 DNS 入口在监听" if listening else "5353 未监听（fakeip 不可用）")

    try:
        with open(_FS + "/etc/resolv.conf", encoding="utf-8", errors="replace") as f:
            txt = f.read()
    except OSError:
        txt = ""
    # 与 applyops.sync_dns_upstream 同判据：有效行必须**恰好**是
    # `nameserver 127.0.0.1` 一条。子串匹配会被 `127.0.0.10` 或「前面/后面
    # 还挂着运营商 DNS」骗过——pppd usepeerdns 追加第二条时路由器仍会绕过 dnsmasq。
    ns = [l.strip() for l in txt.splitlines()
          if l.strip() and not l.strip().startswith("#")]
    resolv_ok = ns == ["nameserver 127.0.0.1"]
    check(checks, "dns:resolv_conf", resolv_ok,
          "指向本机 dnsmasq" if resolv_ok
          else "未指向 127.0.0.1（.lan 解析会失败）")


def state_checks(checks):
    """收敛失败标记 + 磁盘余量。"""
    check(checks, "state:converge_failed",
          not os.path.exists(R + "/converge-failed"),
          "上次收敛失败" if os.path.exists(R + "/converge-failed") else "正常")

    try:
        du = shutil.disk_usage(_FS or "/")
        free_gb = du.free / (1024 ** 3)
        check(checks, "disk:free", free_gb >= 1.0, f"{free_gb:.1f} GB 可用")
    except Exception:
        pass


def config_check(checks):
    """配置可解析 + 版本可读。"""
    try:
        with open(E + "/config.json", encoding="utf-8") as f:
            json.load(f)
        check(checks, "config:parsable", True)
    except Exception as e:
        check(checks, "config:parsable", False, str(e)[:80])

    ver = ""
    # 先看假根下的路径（测试用），再退回真实安装路径
    for p in (_FS + "/usr/local/lib/dert/VERSION", "/usr/local/lib/dert/VERSION"):
        try:
            with open(p, encoding="utf-8") as f:
                ver = f.read().strip()
            break
        except OSError:
            continue
    check(checks, "version:readable", bool(ver), ver or "读不到 VERSION")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    quiet = "--quiet" in argv

    checks = []
    service_checks(checks)
    failed_units(checks)
    nft_checks(checks)
    mark_checks(checks)
    prefix_checks(checks)
    radv_checks(checks)
    dns_checks(checks)
    state_checks(checks)
    config_check(checks)

    bad = [c for c in checks if not c["ok"]]
    healthy = not bad

    if quiet:
        for c in bad:
            print(f"{c['name']}: {c['detail']}")
    else:
        print(json.dumps({
            "ok": True,
            "healthy": healthy,
            "checked_at": int(time.time()),
            "passed": len(checks) - len(bad),
            "total": len(checks),
            "failed": [c["name"] for c in bad],
            "checks": checks,
        }, ensure_ascii=False))

    return 0 if healthy else 1


if __name__ == "__main__":
    sys.exit(main())
