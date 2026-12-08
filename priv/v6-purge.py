#!/usr/bin/env python3
"""IPv6 关闭时清掉接口上残留的全局地址（v0.1.152）。

为什么需要（真机 2026-12-08）：

    v0.1.110 起「关闭 IPv6」= 连 WAN 的 DHCPv6 客户端都不启动（面板文案
    「开启后路由器将从运营商获取 IPv6 地址并向下分发」也是这个口径）。于是
    关闭那一刻 ppp0 / br-lan 上还留着的 GUA 就没人续期了：

      · networkd 不再管它们——`networkctl status ppp0` 的 Address 里只有
        `100.132.10.241` 和 `fe80::`，那个 GUA 根本不在管辖列表；
      · `KeepConfiguration=yes` 又让它不主动删（那是给 pppd 加的 IPv4 用的）；
      · 只剩内核按 valid_lft 倒计时。

    真机两次读数：12-07 16:37 valid_lft=93000 → 12-08 13:25:51 =18104，
    Δvalid 74896s vs Δ墙钟 74931s，1:1 —— 一次续期都没有。归零时内核自己删，
    所以**这不是故障**，不需要为它报警。

    要处理的是**重开 IPv6 时的并存窗口**：新协商的地址回来之前旧地址若还没死，
    两个就并排躺着（ppp0 一个、br-lan 一个），这正是 2026-11-14「开关一次
    地址翻倍」的成因。所以关闭状态下每次收敛顺手清一遍，让重开从干净状态起步。

不做什么：

    · IPv6 开启时**一个都不删**——那时地址是活的，删了就是断网；
    · 只删 `scope global`；`fe80::`（scope link）必须留着——ppp0 的 IPv6CP
      对端地址、br-lan 的 link-local 都是协议栈正常工作的前提；
    · 不重启 dnsmasq：它是 `bind-dynamic` + `interface=br-lan`，地址消失由
      netlink 通知自己摘监听，重启只会多一次解析闪断；
    · 不碰 retired_v6 / 前缀废弃那套（那是 prefix-retire.py 的活）。

用法：

    v6-purge.py [--dry-run]

输出：最后一行 JSON，供收敛流水线与测试消费。重复调用幂等。
"""

import json
import os
import subprocess
import sys

FS = os.environ.get("DERT_FSROOT", "")
CONFIG = FS + "/etc/dert/config.json"

# 只清这两个：DebRT 自己管理的出口口与 LAN 桥。WAN 物理口在 PPPoE 下没有全局
# 地址，DHCP/静态模式下它们归 wan-addr-sync 管，别在这里重复伸手。
IFACES = ("br-lan", "ppp0")


def ip(*args):
    try:
        return subprocess.run(["ip"] + list(args), capture_output=True,
                              text=True, timeout=10)
    except Exception:
        return None


def v6_enabled():
    """读配置里的 IPv6 开关。读不到返回 None —— 那种时候什么都不做。

    宁可不动：配置损坏时删掉地址，等于在用户看不见的地方把网络改了一半。
    """
    try:
        with open(CONFIG, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return None
    return bool((cfg.get("ipv6") or {}).get("enabled"))


def global_addrs(iface):
    """接口上的全局 IPv6 地址（CIDR 形式）。接口不存在返回 None。

    只认 `scope global`：`scope link` 的 fe80:: 与 `scope host` 的 ::1 都不动。
    """
    r = ip("-6", "addr", "show", "dev", iface)
    if r is None or r.returncode != 0:
        return None
    out = []
    for line in (r.stdout or "").splitlines():
        s = line.strip()
        if not s.startswith("inet6 "):
            continue
        tok = s.split()
        if len(tok) < 2 or "scope global" not in s:
            continue
        cidr = tok[1]
        if cidr.split("/")[0].lower().startswith("fe80"):
            continue        # 双保险：解析异常时也绝不碰链路本地
        out.append(cidr)
    return out


def log(event, **fields):
    """结构化日志（P3-35）：`log purged n=2` → `event=purged n=2`。"""
    msg = "event=" + event + "".join(" %s=%s" % (k, v) for k, v in fields.items())
    try:
        subprocess.run(["logger", "-t", "dert-v6", msg], timeout=5,
                       capture_output=True)
    except Exception:
        pass


def report(payload, code=0):
    print(json.dumps(payload, ensure_ascii=False))
    return code


def main(argv):
    dry = "--dry-run" in argv[1:]

    on = v6_enabled()
    if on is None:
        return report({"ok": False, "skipped": "no_config", "purged": []})
    if on:
        # IPv6 开着：地址是活的，一个都不能删。这条必须先判，别指望下面兜。
        return report({"ok": True, "skipped": "v6_on", "purged": []})

    purged, errors, absent = [], [], []
    for iface in IFACES:
        addrs = global_addrs(iface)
        if addrs is None:
            absent.append(iface)        # 接口不存在是常态（DHCP 模式没有 ppp0）
            continue
        for cidr in addrs:
            if dry:
                purged.append("%s %s" % (iface, cidr))
                continue
            r = ip("-6", "addr", "del", cidr, "dev", iface)
            if r is not None and r.returncode == 0:
                purged.append("%s %s" % (iface, cidr))
            else:
                err = (r.stderr or "").strip() if r is not None else "ip 不可用"
                errors.append("%s %s: %s" % (iface, cidr, err or "rc!=0"))

    if purged and not dry:
        log("purged", n=len(purged), ifaces=",".join(sorted({p.split()[0] for p in purged})))

    payload = {"ok": not errors, "skipped": "" if purged else "no_addr",
               "purged": purged, "absent": absent, "dry_run": dry}
    if errors:
        payload["errors"] = errors
    return report(payload, 1 if errors else 0)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
