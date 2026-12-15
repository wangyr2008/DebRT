#!/usr/bin/env python3
"""审计守卫（2026-11 全量审计四.4 建议，防 P1 类"改一半"回归）：
1) 会话/撤销表一致性：_REVOKE_TTL 必须 ≥ SESSION_TTL（P1-1：曾 12h vs 7d，登出形同虚设）
2) netgen 生成配置引用完整性：三种 WAN 模式 × DNS 模式（P1-2/P1-3 类回归）
3) IPv6 矩阵：WAN 模式 × IPv6 模式的可用/拒绝组合（A-01/A-02/N-02 类回归）
4) PPPoE IPv6：光猫桥接 + 拨号场景（IA_NA/IA_PD 经 networkd DHCPv6 客户端获取）
"""
import json
import glob
import os
import re
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "priv"))
sys.path.insert(0, os.path.join(ROOT, "panel"))

import auth  # noqa: E402  导入即执行模块内撤销表守卫
assert auth._REVOKE_TTL >= auth.SESSION_TTL, "_REVOKE_TTL < SESSION_TTL（P1-1 回归）"

import netgen  # noqa: E402
import validate  # noqa: E402


def base_cfg(mode, dns_mode, v6=None):
    return {
        "ports": [{"name": "eth0", "wan": True, "lan": False},
                  {"name": "eth1", "wan": False, "lan": True}],
        "wan": {"mode": mode, "dns_mode": dns_mode,
                "dns": ["223.5.5.5"] if dns_mode == "manual" else [],
                "username": "user", "password": "pw",
                "ip": "10.10.10.2", "mask": "255.255.255.252", "gw": "10.10.10.1"},
        "lan": {"ip": "192.168.10.1", "mask": "255.255.255.0",
                "dhcp": {"enabled": True, "pool_start": 100, "pool_end": 200, "lease": 120}},
        "static": [],
        "ipv6": v6 or {"enabled": False, "mode": "native", "dns_mode": "auto", "dns": []},
        "firewall": {"wan_input_drop": True, "portfw": []},
    }


def expect_fail(section, result, cur, code):
    try:
        validate.cross_validate(section, result, cur)
        raise AssertionError(f"{section} 未被拒绝（期望 {code}）")
    except SystemExit:
        assert validate.ERR.get("code") == code, f"拒绝码不符: {validate.ERR.get('code')} != {code}"


# ---- IPv6 配置字典 ----
V6OFF = {"enabled": False, "mode": "native", "dns_mode": "auto", "dns": []}
V6N = {"enabled": True, "mode": "native", "dns_mode": "auto", "dns": []}
V6NAT = {"enabled": True, "mode": "nat6", "dns_mode": "auto", "dns": []}
V6S = {"enabled": True, "mode": "static", "addr": "2001:db8:1::2/64", "gw": "2001:db8:1::1",
       "prefix": "2001:db8:abcd::/64", "dns_mode": "auto", "dns": []}

# ---- 1) 手动 DNS：三种模式都出 server=；wan_in 一律含 DHCPv6 放行 ----
for mode in ("dhcp", "pppoe", "static"):
    cfg = base_cfg(mode, "manual")
    dns = netgen.gen_dnsmasq(cfg)
    assert "server=223.5.5.5" in dns, f"{mode}+manual 缺 server="
    assert "use-stale-cache" in dns and "cache-size=5000" in dns, "乐观缓存/缓存容量回归"
    assert "servers-file" not in dns, f"{mode}+manual 不应引用 servers-file"
    assert "udp dport 546 accept" in netgen.gen_nft(cfg), f"{mode} wan_in 缺 DHCPv6 546 放行（P1-2 回归）"

# ---- 2) 自动 DNS：dhcp/pppoe 引用 servers-file；static+auto 被拒绝；static 存量兜底 ----
for mode in ("dhcp", "pppoe"):
    assert "servers-file=/run/dert-dns/upstream.conf" in netgen.gen_dnsmasq(base_cfg(mode, "auto")), \
        f"{mode}+auto 缺 servers-file"

try:
    validate.norm_wan("wan", {"mode": "static", "ip": "10.10.10.2", "mask": "255.255.255.252",
                              "gw": "10.10.10.1", "dns_mode": "auto"})
    raise AssertionError("static+auto 未被 validate 拒绝（P1-3 回归）")
except SystemExit:
    assert validate.ERR.get("code") == "WAN_DNS_STATIC_AUTO", \
        f"static+auto 拒绝码不符: {validate.ERR.get('code')}"

assert "server=223.5.5.5" in netgen.gen_dnsmasq(base_cfg("static", "auto")) \
    and "servers-file" not in netgen.gen_dnsmasq(base_cfg("static", "auto")), \
    "static+auto 兜底缺失（N-03 回归）"

# ---- 3) IPv6 静态 addr/gw 落盘（P2-3/N-02）----
wan_net = netgen.gen_wan_network(base_cfg("static", "manual", v6=V6S))
assert "Address=2001:db8:1::2/64" in wan_net, "IPv6 静态 addr 未落盘（P2-3 回归）"
assert "Gateway=2001:db8:1::1" in wan_net, "IPv6 静态 gw 未落盘（P2-3 回归）"
wan_net_dhcp = netgen.gen_wan_network(base_cfg("dhcp", "manual", v6=V6S))
assert "Address=2001:db8:1::2/64" in wan_net_dhcp, "dhcp+静态v6 addr 未落盘（N-02 回归）"
wan_net_pppoe = netgen.gen_wan_network(base_cfg("pppoe", "manual", v6=V6S))
assert "2001:db8:1::2" not in wan_net_pppoe, "pppoe+静态v6 不应落盘到以太网口（N-02）"

# ---- 4) DHCP+native：PD 新键（A-08）+ LAN 消费（N-02）+ RA DNS（EmitDNS）+ B-14 ----
wan_nat = netgen.gen_wan_network(base_cfg("dhcp", "manual", v6=V6N))
assert "DHCPPrefixDelegation=yes" in wan_nat, "A-08 回归：WAN 侧 PD 新键缺失（[Network] DHCPPrefixDelegation）"
assert "UseDNS=yes" in wan_nat and "UseDNS=no" not in wan_nat, "B-14 回归：DHCPv6 DNS 不应放弃"
lan_nat = netgen.gen_lan_network(base_cfg("dhcp", "manual", v6=V6N))
assert "[IPv6PrefixDelegation]" not in lan_nat, "A-08 回归：废弃段仍在"
assert "DHCPPrefixDelegation=yes" in lan_nat, "N-02 回归：LAN 侧未消费 PD"
assert "EmitDNS=yes" in lan_nat and "DNS=_link_local" in lan_nat, "A-08 回归：RA DNS 宣告缺失"

# ---- 5) B-01：WAN 自动 + v6 手动 DNS 落盘 ----
v6m = {"enabled": True, "mode": "nat6", "dns_mode": "manual", "dns": ["240c::6666"]}
assert "server=240c::6666" in netgen.gen_dnsmasq(base_cfg("dhcp", "auto", v6=v6m)), \
    "B-01 回归：v6 手动 DNS 在 WAN 自动模式下被丢弃"

# ---- 6) 跨段组合拒绝矩阵 ----
# 静态 WAN：native/nat6 均无出口（IPv6AcceptRA=no），仅静态 v6 可用
expect_fail("ipv6", V6N, {"wan": {"mode": "static"}}, "V6_NATIVE_STATIC_WAN")
expect_fail("ipv6", V6NAT, {"wan": {"mode": "static"}}, "V6_NAT6_STATIC_UNSUPPORTED")
expect_fail("wan", {"mode": "static"}, {"wan": {}, "ipv6": V6N}, "V6_NATIVE_STATIC_WAN")
expect_fail("wan", {"mode": "static"}, {"wan": {}, "ipv6": V6NAT}, "V6_NAT6_WAN_UNSUPPORTED")
# PPPoE：native/nat6 已放开（networkd DHCPv6 on ppp0）；仅静态表单不可用
expect_fail("ipv6", V6S, {"wan": {"mode": "pppoe"}}, "V6_STATIC_PPPPOE_UNSUPPORTED")
expect_fail("wan", {"mode": "pppoe"}, {"wan": {}, "ipv6": V6S}, "V6_STATIC_PPPPOE_UNSUPPORTED")

# ---- 7) PPPoE IPv6（真机场景：光猫桥接 + 拨号，运营商经 PPP 下发 IA_NA/IA_PD）----
ppp_cfg = base_cfg("pppoe", "manual", v6=V6N)
ppp_net = netgen.gen_ppp_network(ppp_cfg)
assert "Name=ppp0" in ppp_net, "ppp0 匹配缺失"
assert "DHCPPrefixDelegation=yes" in ppp_net and "WithoutRA=solicit" in ppp_net, "PPPoE ppp0 PD 缺失"
assert "DHCP=ipv6" in ppp_net, "PPPoE ppp0 缺 DHCP=ipv6（DHCPv6 客户端不会启动，真机 546/547 为零）"
# 默认路由必须存在（运营商不发 RA、DHCPv6 也不带默认路由，缺了就只有地址没有出口）。
# 但**不能**靠 Scope=link 来实现：IPv6 路由没有 scope 概念，networkd 每次开机
# 都报 "Scope= is specified for IPv6 route. It will be ignored."（真机 2026-11-12 实测），
# 实际建起默认路由的是 Destination=::/0。
assert "Destination=::/0" in ppp_net, \
    "PPPoE ppp0 缺 ::/0 默认路由（运营商不发 RA，只有地址没有出口）"
assert "Scope=link" not in ppp_net, \
    "P3-22 回归：ppp0 的 IPv6 路由又写了 Scope=link（IPv6 无 scope 概念，networkd 会忽略并刷警告）"

# P3-22：ppp0 必须 KeepConfiguration=yes。
# networkd 重新配置 link 时默认会删掉"不是自己配的"地址，而 ppp0 的 IPv4 是 pppd
# 用 ioctl 加的（外来配置）。真机 2026-11-12 实测：`networkctl reconfigure ppp0`
# 之后 ppp0 只剩 DHCPv6 地址、IPv4 与默认路由全消失，v4 出网 000，必须重拨恢复。
# 触发场景不止手工命令——apply-all 在网络设置变更时会重启 networkd，同样踩到。
assert "KeepConfiguration=yes" in ppp_net, \
    "P3-22 回归：ppp0 缺 KeepConfiguration=yes（networkd 重配/重启会清掉 pppd 的 IPv4，WAN 断）"

# P3-22：本机 resolv.conf 必须指回 dnsmasq。
# pppd 的 usepeerdns 会让 /etc/ppp/ip-up.d/0000usepeerdns 把 resolv.conf 改写成
# 运营商 DNS，路由器自身于是绕过 dnsmasq —— 局域网主机名解析不了（真机 2026-11-12
# 实测：dig <host>.lan 返回空，dig @127.0.0.1 <host>.lan 正常）、缓存也吃不到。
for _h in ("ip-up.d", "ip-down.d"):
    _hs = open(os.path.join(ROOT, "network", "ppp", _h, "dert"), encoding="utf-8").read()
    assert "127.0.0.1" in _hs and "/etc/resolv.conf" in _hs, \
        f"P3-22 回归：{_h}/dert 没把 resolv.conf 指回 dnsmasq（本机将绕过 dnsmasq，.lan 解析失败）"
    # 必须原子写：tmp+mv，避免 dnsmasq/glibc 读到半个文件
    assert "resolv.conf.dert." in _hs and "mv -f" in _hs, \
        f"P3-22 回归：{_h}/dert 写 resolv.conf 不是原子写（可能被读到半个文件）"

# P3-22：面板不能依赖 network-online.target。
# network-online 要等 systemd-networkd-wait-online 判定所有受管接口就绪，
# br-lan 在网线没插时永远不 routable → 面板被拖到超时（默认 90s+）才起来。
# 面板只服务局域网，WAN 通不通与它无关（sing-box drop-in 的 wait-wan 同理）。
_panel_unit = open(os.path.join(ROOT, "systemd", "dert-panel.service"), encoding="utf-8").read()
assert "network-online" not in _panel_unit, \
    "P3-22 回归：面板单元又依赖 network-online.target（无载波时启动被拖到超时）"
assert "After=network.target" in _panel_unit, \
    "P3-22 回归：面板单元丢了 After=network.target"
# R-02：ppp0 必须被 DNS 钩子认作 WAN，且与 ip-up.d 写入的 IPv4 上游合并而非覆盖
_hook = open(os.path.join(ROOT, "network", "dispatcher", "70-dert-dns"), encoding="utf-8").read()
assert 'wans.append("ppp0")' in _hook, "R-02 回归：DNS 钩子不认 ppp0（PPPoE 的 IPv6 上游进不来）"
assert "ppp*)" in _hook, "R-02 回归：ppp0 缺少 v4/v6 合并分支"
# R-01：升级同步块必须覆盖所有 /etc 钩子（曾漏 v0.1.43 新增的热插拔钩子，
# 导致"插网线自愈"只对全新安装生效）
_priv_src = open(os.path.join(ROOT, "priv", "dert-priv"), encoding="utf-8").read()
# v0.1.89：升级通道搬到 priv/upgradeops.py，下面凡是"升级同步"类断言都改看它
_upg_src = open(os.path.join(ROOT, "priv", "upgradeops.py"), encoding="utf-8").read()
assert "75-dert-pppoe-hotplug" in _upg_src, "R-01 回归：升级同步漏了 PPPoE 热插拔钩子"
# PPPoE 看门狗：pppd 对"接口被外部删除"不敏感，服务 active 但 ppp0 消失时必须能自愈
_wd = open(os.path.join(ROOT, "priv", "pppoe-watchdog"), encoding="utf-8").read()
assert "ppp0" in _wd and "systemctl restart" in _wd, "看门狗缺少 ppp0 探测或重启逻辑"
assert os.path.exists(os.path.join(ROOT, "systemd", "dert-pppoe-watchdog.timer")), "看门狗 timer 缺失"
assert "dert-pppoe-watchdog.timer" in _upg_src, "升级同步未覆盖看门狗 timer"
# 看门狗健康判据必须同时认 IPv4 与全局 IPv6（只认 v4 会误杀 IPv6-only 链路，
# 每 3 分钟重启一次拨号，比卡死更糟）
assert "scope global" in _wd, "B-01 回归：看门狗只认 IPv4"
# C-6：看门狗必须有载波探测——无线缆时 pppd persist 本就在重试，
# 此刻重启只是无意义搅动（每 ~4min 一次）
assert "carrier" in _wd, "C-6 回归：看门狗缺载波探测（无线缆时空转重启拨号）"
# A-1：热插拔钩子必须有 WAN 模式守卫——DHCP/静态模式下载波事件绝不能拉起
# 拨号服务（pppd 会用残留 peers 真实拨号，双默认路由劫持 DHCP 模式）。
# watchdog 与 hotplug 是同一逻辑两处存放，守卫必须两侧断言（"改一半"第八次的教训）
_hot = open(os.path.join(ROOT, "network", "dispatcher", "75-dert-pppoe-hotplug"), encoding="utf-8").read()
assert '[ "$MODE" = "pppoe" ] || exit 0' in _hot, "A-1 回归：热插拔缺 WAN 模式守卫"
assert '[ "$MODE" != "pppoe" ]' in _wd, "A-1 回归：看门狗缺 WAN 模式守卫（同一逻辑两处）"
# B-2：DHCP 关闭态必须保留表单数值——此前 disabled 分支返回出厂默认，
# 关一次开关地址池/租期/DNS 就被静默清空（norm_qos 同分支保留，非本意设计）
_d = validate.norm_dhcp("dhcp", {"enabled": False, "pool_start": 55, "pool_end": 150,
                                 "lease": 60, "dns1": "223.5.5.5", "dns2": "", "gw": ""})
assert (_d["pool_start"], _d["pool_end"], _d["lease"], _d["dns1"]) == (55, 150, 60, "223.5.5.5"), \
    "B-2 回归：关闭 DHCP 重置了地址池/租期/DNS"
# enabled 侧池校验不得被连带放松
try:
    validate.norm_dhcp("dhcp", {"enabled": True, "pool_start": 1, "pool_end": 200, "lease": 120})
    raise AssertionError("B-2 回归：enabled 侧池边界校验失效")
except SystemExit:
    assert validate.ERR.get("code") == "DHCP_POOL_BAD", validate.ERR.get("code")
# B-4：撤销表必须落盘——内存态撤销表在面板重启后清零，
# 已登出 cookie 可重放到 7 天过期（登出承诺失效）
assert getattr(auth, "_REVOKE_PATH", "") and hasattr(auth, "_persist_revoked"), \
    "B-4 回归：撤销表落盘缺失（重启后登出承诺失效）"
assert "revoked" in (auth._REVOKE_PATH or ""), "B-4 回归：撤销表路径异常"
# B-02：netgen 的收敛期防线必须与 validate 覆盖同一套 IPv6 × WAN 规则
# （v0.1.42 曾因只改 validate 漏掉 netgen，导致保存放行、收敛回滚）
_V6_STATIC_FULL = {"enabled": True, "mode": "static", "dns_mode": "auto", "dns": [],
                   "prefix": "2001:db8:abcd::/64", "addr": "2001:db8:1::2/64", "gw": "2001:db8:1::1"}
for _wm, _vm, _dm in (("static", "native", "manual"), ("static", "nat6", "manual"), ("pppoe", "static", "auto")):
    _v6 = dict(_V6_STATIC_FULL) if _vm == "static" else {"enabled": True, "mode": _vm, "dns_mode": "auto", "dns": []}
    try:
        netgen.cross_validate(base_cfg(_wm, _dm, v6=_v6))
    except SystemExit:
        pass
    else:
        raise AssertionError("B-02 回归：netgen 未拦截 %s × %s（收敛期会生成空转配置）" % (_wm, _vm))
assert "+ipv6" in netgen.gen_pppd(ppp_cfg, "pw"), "pppd +ipv6 缺失"
assert "UplinkInterface=:self" in ppp_net, "N-05 回归：缺 UplinkInterface=:self（客户端永不启动的真凶）"
lan_ppp = netgen.gen_lan_network(ppp_cfg)
assert "DHCPPrefixDelegation=yes" in lan_ppp, "PPPoE native LAN 侧未消费 PD"
assert "+ipv6" in netgen.gen_pppd(base_cfg("pppoe", "manual", v6=V6NAT), "pw"), "pppd nat6 下 +ipv6 缺失"
# netgen 内嵌 cross_validate（收敛期防线）不得再拦 pppoe×native/nat6——v0.1.41 曾因
# 它漏改导致 validate 放行后 netgen 仍拒绝（同类规则两处存放的教训）
netgen.cross_validate(base_cfg("pppoe", "manual", v6=V6N))
netgen.cross_validate(base_cfg("pppoe", "manual", v6=V6NAT))

# ==================== v0.1.51 外部审计修复守卫（P2-01/P3-01~11/观察②③） ====================
# P2-01：QoS 清扫必须遍历「全部配置网口 + ppp0」——只清当前 WAN_DEV 会在换口后
# 把旧口的 cake/ingress 留在原地（双重整形 / 关闭后仍限速，真机 2026-11-06 实录）
_qa = open(os.path.join(ROOT, "priv", "qdisc-apply"), encoding="utf-8").read()
assert "for d in $CLEAN_DEVS" in _qa and '"ppp0","ifb0"' in _qa, \
    "P2-01 回归：qdisc 清扫未按全部网口+ppp0 遍历"
# P3-01：升级内联收敛必须带锁标记——子进程 acquire_lock 重开 fd9 必 BUSY，
# 无标记时该调用 100% 失败（死代码），收敛全靠 3s 后的 converge.service 兜底
assert 'env["_DERT_LOCK_HELD"] = "1"' in _upg_src and '"--convergent"' in _upg_src, \
    "P3-01 回归：升级内联收敛缺锁标记（子进程必 BUSY）"
# P3-02：升级通道必须同步 network/systemd/dert-pppoe.service（A-04/R-01 同族第三处）
assert '"/network"' in _upg_src and "/systemd/dert-pppoe.service" in _upg_src, \
    "P3-02 回归：升级通道漏同步 PPPoE 单元"
# P3-06：三处 WAN 就绪判据必须同时认 IPv4 与全局 IPv6——同一逻辑三处存放，
# 只改看门狗漏掉 wait-wan 会让 sing-box 在 IPv6-only 链路上永远起不来
for _f in ("priv/wait-wan", "priv/pppoe-watchdog", "priv/wait-dns-upstream"):
    assert "scope global" in open(os.path.join(ROOT, _f), encoding="utf-8").read(), \
        f"P3-06 回归：{_f} 的 WAN 就绪判据只认 IPv4"
# P3-03：静态 WAN 网关必须同网段（跨网段网关 networkd 拒配，回滚提示误导）
try:
    validate.norm_wan("wan", {"mode": "static", "ip": "10.10.10.2", "mask": "255.255.255.0",
                              "gw": "192.168.1.1", "dns_mode": "manual", "dns1": "223.5.5.5"})
    raise AssertionError("P3-03 回归：跨网段静态网关被放行")
except SystemExit:
    assert validate.ERR.get("code") == "WAN_STATIC_BAD", validate.ERR.get("code")
_bad_gw = base_cfg("static", "manual")
_bad_gw["wan"]["gw"] = "192.168.1.1"
try:
    netgen.cross_validate(_bad_gw)
    raise AssertionError("P3-03 回归：netgen 未拦截跨网段静态网关")
except SystemExit:
    assert netgen.ERR.get("code") == "WAN_STATIC_BAD", netgen.ERR.get("code")
# P3-04：静态 IPv6 地址必须带前缀长度（无 /nn 落成 /128，网关不可达）
try:
    validate.norm_ipv6("ipv6", {"enabled": True, "mode": "static", "addr": "2001:db8:1::2",
                                "gw": "2001:db8:1::1", "prefix": "2001:db8:abcd::/64"})
    raise AssertionError("P3-04 回归：无前缀长度的静态 v6 地址被放行")
except SystemExit:
    assert validate.ERR.get("code") == "V6_STATIC_BAD", validate.ERR.get("code")
_no_pfx = base_cfg("static", "manual", v6=dict(V6S, addr="2001:db8:1::2"))
try:
    netgen.cross_validate(_no_pfx)
    raise AssertionError("P3-04 回归：netgen 未拦截无前缀长度的静态 v6 地址")
except SystemExit:
    assert netgen.ERR.get("code") == "V6_STATIC_BAD", netgen.ERR.get("code")
# P3-05：LAN 网段/广播地址按掩码判定（ipaddress 计算，不再只看 .0/.255 字符串）
try:
    validate.norm_lan("lan", {"ip": "192.168.10.0", "mask": "255.255.255.0"})
    raise AssertionError("P3-05 回归：/24 网段地址被放行")
except SystemExit:
    assert validate.ERR.get("code") == "LAN_IP_BAD", validate.ERR.get("code")
# P3-05（更新版）：掩码全站对齐 /24——A-07 只收窄了 UI，validate/README/存量回显
# 三处必须同步（保存层拒非 /24）
try:
    validate.norm_lan("lan", {"ip": "192.168.10.1", "mask": "255.255.255.192"})
    raise AssertionError("P3-05 回归：/26 掩码在保存层被放行")
except SystemExit:
    assert validate.ERR.get("code") == "LAN_MASK_BAD", validate.ERR.get("code")
# netgen 收敛侧同规则：非 /24 → LAN_MASK_TOO_WIDE（do_apply_all 既有迁移自动改为 /24，
# /25–/30 存量的池越界问题随收敛自愈）
_bad_mask = base_cfg("static", "manual")
_bad_mask["lan"]["mask"] = "255.255.255.192"
try:
    netgen.cross_validate(_bad_mask)
    raise AssertionError("P3-05 回归：netgen 未拦非 /24 LAN 掩码（存量 /25–/30 不会被迁移）")
except SystemExit:
    assert netgen.ERR.get("code") == "LAN_MASK_TOO_WIDE", netgen.ERR.get("code")
# P3-10：宽带账号/密码拒绝控制字符（防 peers/chap-secrets 拆行注入）
for _bad in ("user\nplugin evil.so", "pw\rx"):
    try:
        validate.norm_wan("wan", {"mode": "pppoe", "username": _bad, "password": "x" * 8, "dns_mode": "auto"})
        raise AssertionError("P3-10 回归：控制字符账号被放行: %r" % _bad)
    except SystemExit:
        assert validate.ERR.get("code") == "WAN_USER_BAD", validate.ERR.get("code")
# P3-07：卸载清单必须清宽带凭据（chap/pap-secrets 明文密码）与 ppp0 生成物
_un = open(os.path.join(ROOT, "uninstall.sh"), encoding="utf-8").read()
assert "chap-secrets" in _un and "pap-secrets" in _un and "25-ppp0.network" in _un, \
    "P3-07 回归：卸载清单缺 chap/pap-secrets 或 25-ppp0.network（凭据泄漏点）"
# P3-08：notes.json 落盘 tmp 名必须唯一化（并发保存写坏 JSON → 备注全丢）
_si = open(os.path.join(ROOT, "panel", "sysinfo.py"), encoding="utf-8").read()
assert "time.time_ns()" in _si, "P3-08 回归：save_notes 仍用固定 .tmp（并发保存写坏 JSON）"
# 观察②：upstream.conf 双写者的 tmp 必须唯一，ip-up 必须保留 v6 上游（合并而非覆盖）
_ipup = open(os.path.join(ROOT, "network", "ppp", "ip-up.d", "dert"), encoding="utf-8").read()
_hook2 = open(os.path.join(ROOT, "network", "dispatcher", "70-dert-dns"), encoding="utf-8").read()
assert "$$.tmp" in _ipup and "$$.tmp" in _hook2, "观察② 回归：upstream.conf 双写者仍共用固定 .tmp"
assert "grep ':'" in _ipup, "观察② 回归：ip-up 仍全量覆盖（会冲掉 dispatcher 写入的 v6 上游）"
# P3-15：dispatcher 的 ppp* 分支必须同时读 /etc/ppp/resolv.conf——只从 CONF 保留 v4，
# 一旦 CONF 丢了 v4 就再也回不来（真机 2026-11-09：CONF 只剩 v6 后，每次 ppp0 事件
# 都只写 v6，面板「DNS 服务器」里运营商 v4 DNS 一直是空的，而 resolv.conf 里两条都在）
# 必须匹配"命令本身"而不是路径字符串——注释里也提到过这个文件，子串匹配会假绿
# （P3-13 的守卫第一版就这么错过一次，这里同款）。v0.1.150 起路径带 DERT_FSROOT
# 测试缝，用正则要求「同一行里既有命令又有路径」，比整串相等更抗重构。
assert re.search(r"grep -E '\^nameserver'[^\n]*etc/ppp/resolv\.conf", _hook2), \
    "P3-15 回归：ppp* 分支没读 /etc/ppp/resolv.conf（CONF 丢 v4 后无法自愈）"
# P3-17：ppp0 重拨时 routable 事件常早于 DHCPv6 DNS 学到，v6 上游只能从 links 取，
# 一旦 CONF 在链路消失时被清掉就永久丢失（真机 2026-11-09 17:35：links 里两条 v6
# 一直在，CONF 却只剩 v4，面板与 dnsmasq 都看不到 v6，直到下次手工补）。
# 两处必须同时存在：① 链路消失分支不删 CONF；② v4/v6 取不到时回退 CONF 旧值。
_nc = re.search(r"\n  \*\)\n(.*?)\n\s*exit 0 ;;\n", _hook2, re.S)
assert _nc and "rm -f" not in _nc.group(1), \
    "P3-17 回归：链路消失分支又清空了 upstream.conf（v6 上游失去回退来源）"
assert re.search(r'\[ -n "\$V4" \] \|\| V4=\$\(grep', _hook2), \
    "P3-17 回归：ppp* 分支 v4 为空时没有回退 CONF 旧值"
assert re.search(r'\[ -n "\$V6" \] \|\| V6=\$\(grep', _hook2), \
    "P3-17 回归：ppp* 分支 v6 为空时没有回退 CONF 旧值（重拨后运营商 v6 DNS 丢失）"
# 2026-11-29：dnsmasq 的 servers-file 语法里 `#` 是端口分隔符（server=1.2.3.4#53），
# 不是注释符。生成器写 `# 由…` 会让整行解析失败 → no upstream → use-stale-cache
# 回放中毒缓存 → 全网 DNS fakeip（1.14.6 故障链的最后一环）。禁止生成注释行。
assert not re.search(r'echo\s+"#', _hook2), \
    "P3-17 回归：70-dert-dns 又往 upstream.conf 写 # 注释行（servers-file 里 # 是端口分隔符，dnsmasq 会零上游）"
# v0.1.166：ip-up.d 也曾写注释行。只查写 upstream.conf 的那个块——同一脚本后面
# 写 /etc/resolv.conf 的 heredoc 带 `#` 注释是合法的，不能一起误杀。
_ipup_upblk = re.search(r'\{\n(.*?)\n\}\s*>\s*"\$\{CONF\}\.\$\$\.tmp"', _ipup, re.S)
assert _ipup_upblk and not re.search(r'echo\s+"#', _ipup_upblk.group(1)), \
    "P3-17 回归：ip-up.d 往 upstream.conf 写 # 注释行（servers-file 里 # 是端口分隔符，dnsmasq 会零上游）"

# P3-18：WAN 重拨换 IPv6 前缀后有两处陈旧状态必须修——
#   ① sing-box 的 auto_redirect 只在启动时构建 nft 集合 inet6_local_address_set，
#     换前缀后集合仍是旧 /64，发往新 LAN 前缀（含路由器自身新地址）的 v6 被判成
#     "非本地"被劫持进 tun（真机 2026-11-09 17:35：白名单设备"代理全挂"，手动重启
#     sing-box 才恢复）；
#   ② br-lan 上旧前缀的 RA 路由（proto kernel + expires ≈60h）不会被自动清掉。
_hook3 = open(os.path.join(ROOT, "network", "dispatcher", "90-dert-lan-prefix"),
              encoding="utf-8").read()
assert re.search(r'^ +systemctl try-restart sing-box\.service', _hook3, re.M), \
    "P3-18 回归：前缀变更钩子不再重启 sing-box（本地地址集合停在旧前缀）"
# v0.1.59：重启条件从"auto_redirect 在用"改为"sing-box 在运行"。
# v0.1.64 起 00-dert-dns.json 已无前缀相关字段，但重启仍是必需的——
# auto_redirect 只在启动时构建 nft 集合 inet6_local_address_set，换前缀后集合里
# 仍是旧 /64，发往新 LAN 前缀的 v6 会被当成代理流量劫持进 tun（真机 2026-11-09 复现）。
assert re.search(r'systemctl is-active --quiet sing-box\.service', _hook3), \
    "P3-18 回归：重启 sing-box 前未确认它在运行"
# v0.1.146：dnsmasq 的 v6 监听也是「只在启动时 bind」的陈旧状态。PD 换前缀后
# bind-dynamic 不会改绑，socket 继续挂在已经不存在的旧 GUA 上（真机 2026-12-01
# 01:02 运营商侧 LCP 超时重拨后实测：新 GUA → connection refused、旧 GUA → timeout，
# 只有 link-local 与 192.168.10.1 正常）；`ip-up.d/dert` 的 `pkill -HUP dnsmasq`
# 也不足以让它重新 bind（HUP 只重读 servers-file，不动监听 socket）。必须重启进程。
# 这条只能做源码断言：钩子里是硬编码绝对路径的 shell，无 DERT_FSROOT 测试缝，
# 跑起来要 root + 真实 networkd 事件。
assert re.search(r'^ +systemctl try-restart dnsmasq\.service', _hook3, re.M), \
    "P3-18 回归：前缀变更钩子不重启 dnsmasq（v6 监听停在旧 GUA，GUA 上的 DNS 全部 refused）"
# 重启 dnsmasq 会重读 servers-file：上游还没写好时宁可不动，
# 否则带着零上游起来等于全网 DNS 挂掉（比 GUA 上没监听严重得多）
assert re.search(r'\[ -e /run/dert-dns/upstream\.conf \] && '
                 r'\[ ! -s /run/dert-dns/upstream\.conf \]', _hook3), \
    "P3-18 回归：重启 dnsmasq 前未确认上游已写好（servers-file 为空会让 dnsmasq 零上游）"
# v0.1.148：sd-radv 在 PD 换前缀后会停止发送 RA，且不再响应 RS。真机 2026-12-03
# 实测（前缀 12-01 01:02 换过）：抓包 35 秒 0 条 RA；MatePad 连发 3 个 RS 无一回应；
# 设备保留旧 GUA（valid 2.4 天），但默认路由按 RouterLifetimeSec=1800 到期后消失
# → "Wi-Fi 详情里还有 IPv6 地址，但 IPv6 上不了网"。手动 reconfigure 后 3 秒内
# RA 恢复、conntrack 从 4 条涨到 8 条。
# prefix-retire.py 的 reconfigure 只在 drop-in 内容变化时调 reload_networkd()；
# 前缀稳定后 drop-in 不再变，radv 若在此之后停掉就没人管。钩子必须自己补一次。
assert re.search(r'^ +networkctl reconfigure br-lan', _hook3, re.M), \
    "P3-49 回归：前缀变更钩子不重建 radv（sd-radv 停发 RA 后客户端默认路由到期，" \
    "IPv6 静默失效，表现为「有地址但上不了网」）"
# 顺序：reconfigure 让 br-lan 的地址最终落定，dnsmasq 随后重启才能 bind 到最终地址。
# 反过来（先重启 dnsmasq 再 reconfigure）换前缀瞬间可能绑到即将消失的那个地址。
# 比的是 restart_dnsmasq 的**调用点**（函数定义在文件前半段，含同样的 systemctl 字样）。
_idx_radv = _hook3.find("networkctl reconfigure br-lan")
_idx_dns_call = _hook3.find('restart_dnsmasq "dnsmasq')
assert _idx_radv >= 0 and _idx_dns_call >= 0 and _idx_radv < _idx_dns_call, \
    "P3-49 回归：radv reconfigure 必须在 restart_dnsmasq 之前（否则 dnsmasq 可能绑到旧地址）"
# v0.1.149：sd-radv 会**永久**停机（radv_timeout 单次 sendmsg 失败 → sd_radv_stop；
# radv_add_prefix 从不重启引擎），所以「换前缀时重建一次」不够，还需要：
#   ① health 用 raw socket 判据让静默失效可见；
#   ② 15 分钟自愈（< RouterLifetimeSec=1800）。
# 同时消除 prefix-retire 与钩子各做一次 reconfigure 的异步竞态。
_rg = open(os.path.join(ROOT, "priv", "radv-guard"), encoding="utf-8").read()
assert "%br-lan:ipv6-icmp" in _rg, \
    "P3-50 回归：radv-guard 不用 raw socket 判据（抓包/networkctl 都会假阴性）"
assert "networkctl reconfigure br-lan" in _rg, \
    "P3-50 回归：radv-guard 不重建 radv"
_tmr = open(os.path.join(ROOT, "systemd", "dert-radv-guard.timer"), encoding="utf-8").read()
assert "OnUnitActiveSec=15min" in _tmr, \
    "P3-50 回归：radv-guard 周期不是 15 分钟（必须小于 RouterLifetimeSec=1800）"
_hp = open(os.path.join(ROOT, "priv", "health.py"), encoding="utf-8").read()
assert '"ipv6:radv_socket"' in _hp, \
    "P3-50 回归：health 不再检查 sd-radv socket（静默失效会重新看不见）"
assert "--no-reload" in _hook3, \
    "P3-50 回归：钩子调 prefix-retire 没带 --no-reload（会和末尾 reconfigure 撞车）"
_pr = open(os.path.join(ROOT, "priv", "prefix-retire.py"), encoding="utf-8").read()
assert "--no-reload" in _pr, \
    "P3-50 回归：prefix-retire.py 不支持 --no-reload"
# v0.1.66：首次记录分支不再比对 v6 前缀。
# v0.1.59 引入的 cfg_covers() 读的是 00-dert-dns.json 的 dns.rules[].source_ip_cidr，
# 而 v0.1.64 把该字段整个删掉了（白名单 DNS 改由 nft 按 MAC 分流，不再靠源 IP 判断）
# → 该函数恒返回失败 → 「基线缺失」分支每次都无谓地重启一次 sing-box。
# 现在配置里已无任何前缀相关字段，唯一可能过期的是 nft 表里的 v6 DNAT 目标，
# 由 dns-split-sync 按当时地址重算即可。
assert "cfg_covers" not in _hook3, \
    "P3-19 回归：钩子又用 cfg_covers 比对 v6 前缀（v0.1.64 起配置里已无 source_ip_cidr，" \
    "该判断恒失败 → 基线缺失时无谓重启 sing-box）"
assert "source_ip_cidr" not in _hook3, \
    "P3-19 回归：钩子又引用 source_ip_cidr（v0.1.64 起 00-dert-dns.json 不再含该字段）"
assert re.search(r'^    /usr/local/lib/dert/dns-split-sync', _hook3, re.M), \
    "P3-19 回归：首次记录分支没刷新 nft 分流表（v6 DNAT 目标可能停在建表时的旧 GUA）"
# 旧前缀清理只碰带 expires 的 RA 路由，且必须跳过当前前缀（静态/当前前缀路由不能动）
assert re.search(r"awk '/expires/ && \$1 ~ /:/", _hook3), \
    "P3-18 回归：旧前缀路由清理未限定 RA 路由（会误删静态路由）"
assert re.search(r'case " \$NEW " in \*" \$r "\*\) continue', _hook3), \
    "P3-18 回归：旧前缀清理会误删当前前缀的路由"
# exec 的重定向是持久的：这行带 2>/dev/null 会吞掉整个脚本后续的 stderr（第一版踩过）
assert not re.search(r'^exec 9>.*2>/dev/null', _hook3, re.M), \
    "P3-18 回归：锁文件的 exec 重定向吞掉了脚本 stderr"
# 三处通道必须同步（A-04/R-01/P3-02 同族：升级用户拿不到新钩子，面板版本号却是最新）
_inst = open(os.path.join(ROOT, "install.sh"), encoding="utf-8").read()
assert '90-dert-lan-prefix" /etc/networkd-dispatcher/routable.d/' in _inst, \
    "P3-18 回归：install.sh 未安装 90-dert-lan-prefix"
assert "90-dert-lan-prefix" in _upg_src, \
    "P3-18 回归：升级通道未同步 90-dert-lan-prefix（升级用户永远拿不到）"
assert "routable.d/90-dert-lan-prefix" in _un, \
    "P3-18 回归：卸载清单缺 90-dert-lan-prefix"
# 观察③：容器更新必须前置拒绝自定义网络 / privileged（静默丢参数后用户连不上才发现）
# v0.1.82：容器域搬到 priv/container.py；行为测试见 tests/test_container.py
_container_src = open(os.path.join(ROOT, "priv", "container.py"), encoding="utf-8").read()
assert "CT_UPDATE_SKIP" in _container_src, "观察③ 回归：容器更新缺前置拒绝"
# P3-11：硬盘温度只取 temperature.current（遍历全部值会把 drive_trip 阈值当温度）
# v0.1.80：这段逻辑搬到了 priv/status.py（纯 Python 模块，可行为测试）
_status_src = open(os.path.join(ROOT, "priv", "status.py"), encoding="utf-8").read()
assert 'temps.get("current")' in _status_src, "P3-11 回归：硬盘温度仍遍历全部 temperature 值"
# CI 冒烟网关：升级通道的内联收敛与延迟收敛重启必须按 /run/dert/smoke-mode 跳过
# （runner 的网络不能动——CI 实测步骤全绿但 agent 收尾信号传不回，job 被超时标 cancelled）
assert "smoke-mode" in _upg_src \
    and "smoke-mode" in open(os.path.join(ROOT, "install.sh"), encoding="utf-8").read(), \
    "CI 冒烟回归：升级通道收敛未按 smoke-mode 标记跳过"

# P3-12：收敛期结构兜底——残缺 config 不许 traceback，也不许静默生成空转配置。
# 曾经的两种坏结局：缺 lan → KeyError（stderr 被丢弃，用户只看到"配置生成失败"）；
# wan.mode="" → 落进 pppoe 分支，产出 DHCP=no 且无 Address 的 10-wan.network。
def _schema_fail(cfg, label):
    try:
        netgen.schema_check(cfg)
    except SystemExit:
        assert netgen.ERR.get("code") == "CONFIG_SCHEMA", f"{label}: {netgen.ERR.get('code')}"
    else:
        raise AssertionError(f"P3-12 回归：{label} 未被 schema 拦截")


netgen.schema_check(base_cfg("dhcp", "auto"))          # 合法配置必须放行
netgen.schema_check(base_cfg("pppoe", "manual"))
for _mk, _label in (
    (lambda c: c["wan"].__setitem__("mode", ""), "wan.mode 为空"),
    (lambda c: c["wan"].__setitem__("mode", "wireless"), "wan.mode 非法"),
    (lambda c: c.pop("lan"), "缺 lan 段"),
    (lambda c: c.pop("ipv6"), "缺 ipv6 段"),
    (lambda c: c["ports"].__setitem__(0, {"wan": True, "lan": False}), "网口缺 name"),
    (lambda c: c.__setitem__("static", [{"name": "x", "mac": "AA:BB:CC:DD:EE:FF"}]), "静态绑定缺 ip"),
    (lambda c: c.__setitem__("firewall", {"wan_input_drop": True, "portfw": [
        {"name": "x", "proto": "sctp", "wport": "80", "ip": "192.168.10.5", "lport": "80", "enabled": True}]}),
     "转发协议非法"),
    (lambda c: c["lan"].__setitem__("ip", None), "lan.ip 为 null"),
    (lambda c: c["dhcp"].__setitem__("pool_start", "abc"), "DHCP 池非整数"),
):
    _c = base_cfg("dhcp", "auto")
    _c["dhcp"] = {"enabled": True, "pool_start": 100, "pool_end": 200, "lease": 120,
                  "dns1": "", "dns2": "", "gw": ""}
    _mk(_c)
    _schema_fail(_c, _label)
# 收敛路径必须保留生成器 stderr（否则只剩"配置生成失败"，hint 里的"上方错误信息"是空的）
# v0.1.87：收敛流水线搬到 priv/applyops.py，断言跟着搬家
_ap_src = open(os.path.join(ROOT, "priv", "applyops.py"), encoding="utf-8").read()
assert "netgen.err" in _ap_src, "P3-12 回归：收敛路径又丢弃了 netgen 的 stderr"
# 备份恢复必须落盘前做结构预检（只校验 json.load 会把坏配置装进系统）
# v0.1.86：实现搬到 priv/backupops.py，断言跟着搬家；另加一条顺序断言——
# 预检必须排在部署之前，否则"拦住了但已经写进去了"同样算失败
_bk_src = open(os.path.join(ROOT, "priv", "backupops.py"), encoding="utf-8").read()
assert '"--schema", "--config"' in _bk_src, "P3-12 回归：备份恢复缺结构预检"
_restore_body = _bk_src.split("def backup_restore", 1)[1].split("\ndef ", 1)[0]
assert _restore_body.index("_schema_ok") < _restore_body.index("_deploy_tree(stage)"), \
    "P3-12 回归：备份恢复的结构预检被挪到落盘之后（拦住了也已经写进去了）"
# P3-12b / P3-13（v0.1.87 起改为行为断言，见 tests/test_applyops.py）：
#   test_preflight_failure_passthrough —— 预检失败必须原样透传 nft/dnsmasq 的报错
#   test_no_drift_skips_restarts_and_cleans_stage —— 无漂移分支必须删 stage、
#   且不得重启 networkd/dnsmasq
# 这两条原来是对 bash 源码做正则匹配（还踩过"注释里提到命令导致假绿"的坑）。
# 搬到 Python 后可以直接把流水线跑一遍再断言副作用，比看源码文本可靠。
# P3-33：收敛单元必须在 BUSY 上重试（v0.1.90）
# 升级流程会在自己还持有 apply.lock 时安排"3 秒后重启 converge"——那一次必然
# BUSY 退出，把 dert-converge.service 标成 failed，health 的 failed_units 直接变红
# （真机 2026-11-13 实测）。BUSY 不是真故障，重试即可。
_cg = open(os.path.join(ROOT, "systemd", "dert-converge.service"), encoding="utf-8").read()
assert "Restart=on-failure" in _cg and "RestartSec=" in _cg, \
    "P3-33 回归：收敛单元不再重试（升级/保存撞锁时会被标成 failed）"

# P3-34：root 单元硬化只许 ProtectSystem=true（v0.1.92 / v0.1.96）
# full/strict 会把 /etc 挂成只读，而 root 单元的整条流水线都在写 /etc
# （networkd / dnsmasq / nft / ppp）——真机验证过，strict 会让部署全失败，
# 而且 sudo 子进程继承同一命名空间，等于把配置写入整条断掉。
# v0.1.96 起**自动枚举**：任何没有 User= 的 .service 都是 root 单元，
# 新增单元忘了硬化会直接红，不用再手工往名单里加。
def _unit_lines(path):
    return [l.strip() for l in open(path, encoding="utf-8").read().split("\n")
            if l.strip() and not l.strip().startswith(("#", ";"))]


def _unit_bad(path, banned):
    return [l for l in _unit_lines(path) if l.startswith(banned)]


_root_units = []
for _d in ("systemd", os.path.join("network", "systemd")):
    for _f in sorted(glob.glob(os.path.join(ROOT, _d, "*.service"))):
        _lines = _unit_lines(_f)
        if [l for l in _lines if l.startswith("User=")]:
            continue          # 非 root 单元（面板）单独断言
        _root_units.append((os.path.basename(_f), _lines))

assert len(_root_units) >= 7, "P3-34：root 单元数量异常（%d）" % len(_root_units)
for _u, _ul in _root_units:
    assert {"ProtectSystem=true", "NoNewPrivileges=true"} <= set(_ul), \
        "P3-34 回归：%s 的硬化丢了（二进制/单元可被改写）" % _u
    assert [l for l in _ul
            if l in ("ProtectSystem=strict", "ProtectSystem=full")] == [], \
        "P3-34 回归：%s 用了 ProtectSystem=strict/full（/etc 变只读，部署会全失败）" % _u
# 面板相反：不能有 ProtectSystem（sudo 调起的升级要整目录替换 /usr/local/lib/dert），
# 也不能有 NoNewPrivileges（会废掉 setuid sudo，登录与全部特权操作断链）
_panel_unit = os.path.join(ROOT, "systemd", "dert-panel.service")
assert _unit_bad(_panel_unit, "ProtectSystem=") == [], \
    "P3-34 回归：面板加了 ProtectSystem（升级要写 /usr/local/lib/dert，会必失败）"
assert _unit_bad(_panel_unit, "NoNewPrivileges=") == [], \
    "P3-34 回归：面板加了 NoNewPrivileges（会废掉 setuid sudo）"

# P3-35：事件日志必须是结构化格式（v0.1.95 / P4-2）
# 统一成 `event=<snake_case> k=v …` 才能聚合（"最近 24h 签名失败几次"）。
# 自由文本一旦混回来，grep 就只能靠中文标点猜。
_log_bad = []
for _p in ([os.path.join(ROOT, "install.sh"), os.path.join(ROOT, "uninstall.sh")]
           + glob.glob(os.path.join(ROOT, "priv", "*"))
           + glob.glob(os.path.join(ROOT, "network", "**", "*"), recursive=True)):
    if not os.path.isfile(_p):
        continue
    try:
        _lines = open(_p, encoding="utf-8").read().split("\n")
    except (OSError, UnicodeDecodeError):
        continue
    for _i, _l in enumerate(_lines, 1):
        if _l.strip().startswith("#") or "logger -t dert-" not in _l:
            continue
        if "event=" not in _l:
            _log_bad.append("%s:%d" % (os.path.relpath(_p, ROOT), _i))
assert _log_bad == [], "P3-35 回归：这些日志点没走结构化格式：%s" % _log_bad

# P3-36：sudoers 白名单必须与分发表一致（v0.1.97）
# 手写白名单会漂移：新增子命令忘了同步，面板就整条断链（而"新增子命令"正好
# 发生在升级通道里，用户没法从面板自救）。所以改成从 priv/dert-priv 的
# case 分发表生成，这里比对"仓库里的文件是否等于生成结果"。
sys.path.insert(0, os.path.join(ROOT, ".github", "scripts"))
import gen_sudoers  # noqa: E402

_sudo_expect = gen_sudoers.render(gen_sudoers.subcommands())
_sudo_actual = open(os.path.join(ROOT, "sudoers", "dert"), encoding="utf-8").read()
assert _sudo_actual == _sudo_expect, \
    "P3-36 回归：sudoers/dert 与分发表不一致——跑 gen_sudoers.py --write"
_sudo_subs = [n for n, _a in gen_sudoers.subcommands()]
assert len(_sudo_subs) >= 19, "P3-36：分发表解析异常（只认出 %d 个子命令）" % len(_sudo_subs)

# P3-14：dnsmasq 启动前必须预建 servers-file——/run 是 tmpfs，重启后文件不存在，
# 每次开机都会在 dnsmasq 日志里留一条 "cannot read /run/dert-dns/upstream.conf"
_dd = open(os.path.join(ROOT, "systemd", "dnsmasq.service.d", "10-dert-restart.conf"),
           encoding="utf-8").read()
assert "ExecStartPre" in _dd and "upstream.conf" in _dd and "|| : >" in _dd, \
    "P3-14 回归：dnsmasq 缺 servers-file 预建（开机报 cannot read upstream.conf）"

# P3-16：Safari 不认 SVG favicon（只给 data:image/svg+xml 时后台标签显示通用页面图标），
# 必须有 PNG/ICO 兜底；面板还要直接响应 /favicon.ico（浏览器会绕过 <link> 请求它）
_idx = open(os.path.join(ROOT, "panel", "static", "index.html"), encoding="utf-8").read()
assert 'rel="icon" type="image/png"' in _idx, "P3-16 回归：index.html 缺 PNG favicon（Safari 显示通用图标）"
# 按 href 断言具体文件：只查 type="image/png" 的话，删掉 32x32 那一行仍会被 16x16 顶住（假绿）。
# 允许 ?v=N 缓存参数（Safari 按图标 URL 长期缓存，换图标必须改 URL 才会生效）
assert all(re.search(r'href="/static/%s(\?v=[^"]*)?"' % _f, _idx) for _f in (r"favicon-32\.png", r"favicon-16\.png")), \
    "P3-16 回归：index.html 缺 32x32/16x16 PNG favicon 链接"
assert 'rel="apple-touch-icon"' in _idx, "P3-16 回归：index.html 缺 apple-touch-icon"
for _ico in ("favicon.ico", "favicon-32.png", "apple-touch-icon.png"):
    assert os.path.exists(os.path.join(ROOT, "panel", "static", _ico)), f"P3-16 回归：缺 {_ico}"
_panel = open(os.path.join(ROOT, "panel", "dert_panel.py"), encoding="utf-8").read()
assert '"/favicon.ico"' in _panel, "P3-16 回归：面板未直接响应 /favicon.ico（会 302 成 HTML）"

# P3-37：添加到主屏要以独立窗口打开（v0.1.114）
# 没有 apple-mobile-web-app-capable，iOS 只会把页面存成书签，点开仍在 Safari 里
# （带地址栏、每次重新加载）。这类 meta 最容易被"清理无用标签"时误删，
# 删了不报错，只是行为悄悄退化——所以钉死。
# 合并成一条断言：拆成四条只为数数，报错时反而看不出缺了哪个。
_need = ('name="apple-mobile-web-app-capable"', 'name="mobile-web-app-capable"',
         'name="apple-mobile-web-app-title"', 'rel="manifest"')
_missing = [m for m in _need if m not in _idx]
assert _missing == [], "P3-37 回归：index.html 缺 %s（iOS 添加到主屏后会开在 Safari 里）" % _missing

_mani_p = os.path.join(ROOT, "panel", "static", "manifest.json")
assert os.path.exists(_mani_p), "P3-37 回归：缺 manifest.json"
_mani = json.load(open(_mani_p, encoding="utf-8"))
_mani_bad = ([k for k in ("display", "start_url") if not _mani.get(k)]
             + [k for k in ("display",) if _mani.get(k) and _mani[k] != "standalone"]
             + [_ic["src"] for _ic in _mani.get("icons", [])
                if not os.path.exists(os.path.join(ROOT, "panel", "static",
                                                   os.path.basename(_ic["src"])))])
assert _mani_bad == [], "P3-37 回归：manifest 有问题项 %s" % _mani_bad

# P3-38：iOS 聚焦输入框整页放大 + 连不上时要有出口（v0.1.115）
# 三件事一起钉，共同点都是"删了不报错、行为悄悄退化"：
#   ① 触屏输入控件字号必须 ≥16px——Safari 聚焦 <16px 的框会把整页放大，
#      且失焦后经常不缩回（登录页点密码框变大、进后台还保持放大）；
#   ② 启动探测失败要留在启动卡上给原因和重试——以前直接掉登录页，
#      路由器重启中用户面对"密码怎么输都不对"的登录框；
#   ③ 静态资源只发一条 Cache-Control——发两条时浏览器按最保守的 no-store 处理，
#      _file 里的 max-age/no-cache 等于白写。
# 合并成一条：拆成五条只为数数，报错时反而看不出缺了哪个。
_css = open(os.path.join(ROOT, "panel", "static", "app.css"), encoding="utf-8").read()
_app = open(os.path.join(ROOT, "panel", "static", "app.js"), encoding="utf-8").read()
_coarse_i = _css.find("@media (any-pointer:coarse)")
_coarse = _css[_coarse_i:] if _coarse_i >= 0 else ""
_coarse_end = _coarse.find("\n}")
_coarse = _coarse[:_coarse_end] if _coarse_end > 0 else _coarse
# 取的是实际字号数值而不是"文本里有没有 16px"：写 15px 也得拦住
_coarse_fs = [int(v) for v in re.findall(r"\.ru-in[^{]*\{[^}]*font-size:(\d+)px", _coarse)]

_p38_bad = []
if not _coarse:
    _p38_bad.append("app.css 缺 any-pointer:coarse 块")
elif not _coarse_fs or min(_coarse_fs) < 16:
    _p38_bad.append("触屏输入框字号 %s < 16px（Safari 聚焦时放大整页）"
                    % (_coarse_fs or "未设置"))
for _k in ("resetViewportZoom", "maximum-scale=1", '"focusout"'):
    if _k not in _app:
        _p38_bad.append("app.js 缺 %s（登录后页面保持放大）" % _k)
# 下面三条是 v0.1.155/156 为「登录页版本号那行会跳」加的，当时判断是文字自动放大
# （text autosizing）在作怪。订正（v0.1.163）：iPhone 真机逐帧取证否定了这个判断——
# computed font-size、visualViewport.scale、视口宽全程不变，跳的是那一行的字体，
# 真正的修复在本段末尾。这三条留着（改动本身没问题），文案不再说它们修了跳动。
if not re.search(r"-webkit-text-size-adjust:\s*none", _css):
    _p38_bad.append("app.css 缺 -webkit-text-size-adjust:none（浏览器可能自行改动小字号）")
if "visualViewport" not in _app:
    _p38_bad.append("resetViewportZoom 不看 visualViewport.scale（没放大也改 viewport meta，"
                    "每次输入框失焦都白触发一次重排）")
# 会话回调先写副标题、再 setLogged：顺序反了，登录卡会先闪一下不带版本号的「管理后台」。
_sess = re.search(r'API\.get\("/api/session"\)\.then\(function \(s\) \{(.*?)setLogged\(s\.logged\)',
                  _app, re.S)
if not _sess or "ru-lsub" not in _sess.group(1):
    _p38_bad.append("会话回调先 setLogged 再写副标题（登录卡会先闪一下不带版本号的文案）")
# v0.1.163——「登录页版本号停一会儿缩小」的真正修复：副标题的 font-family 必须把
# "PingFang SC" 放在最前。-apple-system 在 WebKit 里是「按元素 locale 解析的系统 UI 字体」，
# 本页 lang="zh-CN"；iPhone 真机上这个字体在加载后约 0.7 秒会换一次（数字段 48.81×17 →
# 47.23×16），就是那一跳。显式苹方让这一行不经过「按 locale 解析」那一步。
# 桌面和模拟器上删掉它也看不出问题，只有真机会复发——所以必须在这里钉住。
# 取的是「规则里 font-family 的第一个家族」：字体表里本来就有 PingFang（排在 -apple-system
# 后面），光看"文本里有没有"拦不住它被挪回后面的情况。
_lsub_rule = re.search(r"#router-ui \.ru-lsub\{([^}]*)\}", _css)
_lsub_ff = (re.search(r"font-family:\s*([^;]+)", _lsub_rule.group(1))
            if _lsub_rule else None)
if not _lsub_ff or not _lsub_ff.group(1).strip().startswith('"PingFang SC"'):
    _p38_bad.append("登录页副标题没把 \"PingFang SC\" 放在 font-family 最前（iOS 真机上这一行"
                    "按 lang 解析系统字体，加载后约 0.7 秒版本号会缩小一下）")
for _k in ('id="ru-boot-text"', 'id="ru-boot-hint"', 'id="ru-boot-retry"'):
    if _k not in _idx:
        _p38_bad.append("启动卡缺 %s（连不上路由器时无路可走）" % _k)
if _panel.count('send_header("Cache-Control"') != 1:
    _p38_bad.append("Cache-Control 发了 %d 条（浏览器按 no-store 处理，静态缓存策略失效）"
                    % _panel.count('send_header("Cache-Control"'))
assert _p38_bad == [], "P3-38 回归：%s" % "；".join(_p38_bad)

# P3-39：设备列表必须包含「只在 ARP 里、从不走 DHCP」的静态 IP 设备（v0.1.116）
# 手工配静态 IP 的设备（mesh 主节点、NAS、打印机）不会出现在 dnsmasq 租约里，
# 以前设备列表看不到它们，而概览数的是 ARP 条目 → 两个数字永远对不上
# （用户实测：概览 12 台、列表 11 条，差额就是主 mesh AP）。
# 这里直接喂假租约 + 假 ARP 跑一遍 leases()，断言产物——不看源码文本。
import sysinfo as _si  # noqa: E402  （panel/ 已在 sys.path 顶部加入）
_td39 = tempfile.mkdtemp(prefix="dert-p339-")
_old39 = (_si._lease_file, _si._arp_file, _si._notes_file)
try:
    _si._lease_file = os.path.join(_td39, "leases")
    _si._arp_file = os.path.join(_td39, "arp")
    _si._notes_file = os.path.join(_td39, "notes.json")
    open(_si._lease_file, "w").close()
    with open(_si._arp_file, "w") as _f:
        _f.write("IP address       HW type     Flags       HW address            "
                 "Mask     Device\n")
        # 静态 IP 设备（br-lan，在线）
        _f.write("192.168.10.128   0x1  0x2  8c:de:f9:32:fb:48  *  br-lan\n")
        # WAN 侧接口的上游网关：不能算内网设备（B-05 判据一致性）
        _f.write("219.142.78.1     0x1  0x2  aa:bb:cc:dd:ee:02  *  enp4s0\n")
        # ARP 未解析完整（0x0）：不能当在线设备
        _f.write("192.168.10.150   0x1  0x0  aa:bb:cc:dd:ee:03  *  br-lan\n")
    _rows39 = _si.leases([])
finally:
    _si._lease_file, _si._arp_file, _si._notes_file = _old39
    shutil.rmtree(_td39, ignore_errors=True)

_macs39 = [r["mac"] for r in _rows39]
assert _macs39 == ["8C:DE:F9:32:FB:48"], \
    "P3-39 回归：静态 IP 设备未进列表，或 WAN/未解析 ARP 条目混入：%s" % _rows39
assert _rows39[0]["no_dhcp"] is True and _rows39[0]["ip"] == "192.168.10.128" \
    and _rows39[0]["online"] is True, "P3-39 回归：静态 IP 设备字段不对：%s" % _rows39

# P3-40：窄屏（手机）头部必须显示版本号（v0.1.117）
# `.ru-narrow .ru-side{display:none}` 把侧边栏整个藏掉，版本号只写在侧栏的
# `ru-sidever` 上时，手机上永远看不到（用户实测）。这类展示元素删了不报错、
# 只是悄悄少一块，所以钉住：元素、样式、统一写入函数三件套。
_p40_bad = []
if 'id="ru-mver"' not in _idx:
    _p40_bad.append("index.html 缺窄屏版本元素 ru-mver")
if "ru-mver" not in _css:
    _p40_bad.append("app.css 缺 .ru-mver 样式（会挤在标题同一行）")
if "setVersion" not in _app:
    _p40_bad.append("app.js 缺 setVersion（三处版本号会各自漂移）")
if "V0.1.0" in _idx:
    _p40_bad.append("index.html 又出现硬编码版本号 V0.1.0（升级后不会变）")
assert _p40_bad == [], "P3-40 回归：%s" % "；".join(_p40_bad)

# P3-41：路由器自身 DNS 必须走 sing-box
# 以前 resolv.conf 指向 dnsmasq(127.0.0.1)，而 dnsmasq 上游是运营商 DNS：路由器
# 自己查 www.google.com 拿到污染结果（真机实测 104.244.42.197，Twitter 的 IP），
# 走代理也连不上。
# v0.1.118~v0.1.135 用 127.0.0.2 的 dns-self inbound；v0.1.136 起改由 dert_dns
# 的 out 链把 127.0.0.1:53 / [::1]:53 redirect 到 5353，resolv.conf 只写 127.0.0.1。
# 四处写入点必须一致：不能再出现 127.0.0.2（那个 inbound 已删，没人监听），
# 也不该写 ::1（out 链已覆盖 v6，多写一行会让人误以为要靠它）。
#
# v0.1.137 把 priv/applyops.py 也纳入检查：升级路径上 sync_dns_upstream() 会重写
# resolv.conf，它漏掉的话，老设备升级后第一行仍是已失效的 127.0.0.2（审计 §C1）。
_p41_bad = []
for _rel41 in ("install.sh",
               os.path.join("network", "ppp", "ip-up.d", "dert"),
               os.path.join("network", "ppp", "ip-down.d", "dert"),
               os.path.join("priv", "applyops.py")):
    _txt41 = open(os.path.join(ROOT, _rel41), encoding="utf-8").read()
    if "nameserver 127.0.0.1" not in _txt41:
        _p41_bad.append("%s 没写 nameserver 127.0.0.1" % _rel41)
    if "nameserver 127.0.0.2" in _txt41:
        _p41_bad.append("%s 还写着 127.0.0.2（dns-self 已删，该地址没人监听）" % _rel41)
    if "nameserver ::1" in _txt41:
        _p41_bad.append("%s 还写着 nameserver ::1" % _rel41)
assert _p41_bad == [], "P3-41 回归：%s" % "；".join(_p41_bad)

# P3-42：WAN 出口质量探测必须真的接上（v0.1.119）
# health 只判「ppp0 在不在」，测不出「在但劣化」——2026-11-17 那次出口劣化 3 分钟，
# 日志里一个字都没有。新增了定时器，但**新单元在升级路径上不会自动安装**：
# 老设备升级完如果只落了文件没 enable，面板会一直显示「暂无数据」，且不报错。
_p42_bad = []
_inst42 = open(os.path.join(ROOT, "install.sh"), encoding="utf-8").read()
for _need42 in ("dert-wanq.service", "dert-wanq.timer", "enable --now dert-wanq.timer"):
    if _need42 not in _inst42:
        _p42_bad.append("install.sh 缺 %s" % _need42)
_up42 = open(os.path.join(ROOT, "priv", "upgradeops.py"), encoding="utf-8").read()
for _need42 in ("dert-wanq.service", "dert-wanq.timer", '"--now", "dert-wanq.timer"'):
    if _need42 not in _up42:
        _p42_bad.append("upgradeops 缺 %s（老设备升级后没有定时器）" % _need42)
_api42 = open(os.path.join(ROOT, "panel", "api.py"), encoding="utf-8").read()
if 'st["wanq"] = _wanq()' not in _api42:
    _p42_bad.append("面板 /api/status 没带 wanq 字段（概览卡片永远空着）")
if "WANQ_FILE" not in _api42:
    _p42_bad.append("api.py 没读 WANQ_FILE")
# 升级路径的死角：新增单元由**旧版**代码落地文件，enable 写在新版里，
# 新版要等下一次升级才跑 —— 所以收敛必须自己再对账一次。
_ap42 = open(os.path.join(ROOT, "priv", "applyops.py"), encoding="utf-8").read()
if "def ensure_own_units" not in _ap42:
    _p42_bad.append("applyops 缺 ensure_own_units（新单元会永远 disabled）")
if _ap42.count("ensure_own_units()") < 2:
    _p42_bad.append("收敛的两条路径（无漂移提前返回 / 全量）都要调用 ensure_own_units")
if '"dert-wanq.timer", True' not in _ap42:
    _p42_bad.append("OWN_UNITS 里没有 dert-wanq.timer")
# journald 上限必须靠收敛补：升级不跑 install.sh，只跑收敛
if "journald.conf.d" not in _ap42:
    _p42_bad.append("applyops 没同步 journald drop-in（升级后上限不会生效）")
if not os.path.isfile(os.path.join(ROOT, "systemd", "journald.conf.d", "dert.conf")):
    _p42_bad.append("缺 systemd/journald.conf.d/dert.conf")
assert _p42_bad == [], "P3-42 回归：%s" % "；".join(_p42_bad)

# P3-43：调试模式的四条硬约束（v0.1.119）
# 这四条都不会让程序报错，只会让功能静默失效或给出**错误结论**：
#   ① 链名不能用 `flow` —— nft 保留字（flowtable），nft -c 报
#      "unexpected flow, expecting string or last"，整条链建不起来；
#   ② `burst 40` 缺 `packets` 单位 → "unexpected log, expecting packets"；
#   ③ 出厂必须关闭 —— 默认开着等于给每台设备每条连接写内核日志；
#   ④ flowops 必须复用 netgen.flow_chain_lines —— 两份实现迟早漂移，
#      判据错一个字节就会把「直连」记成「走代理」。
_p43_bad = []
_ng43 = open(os.path.join(ROOT, "priv", "netgen.py"), encoding="utf-8").read()
_fo43 = open(os.path.join(ROOT, "priv", "flowops.py"), encoding="utf-8").read()
if "def flow_chain_lines" not in _ng43:
    _p43_bad.append("netgen 缺 flow_chain_lines")
if "chain flowlog" not in _ng43:
    _p43_bad.append("链名不是 flowlog")
if "chain flow {" in _ng43:
    _p43_bad.append("又出现 chain flow（nft 保留字，语法错误）")
if "burst 40 packets" not in _ng43:
    _p43_bad.append("burst 缺 packets 单位（nft 语法错误）")
if "netgen.flow_chain_lines()" not in _fo43:
    _p43_bad.append("flowops 自己拼链文本（必须复用 netgen）")
# 面板不再展示记录（v0.1.122）：只留开关，记录在后台看。
# 反过来说，面板里不该再出现记录表格——那会把「实时刷表格」带回来。
if "flow-tbody" in open(os.path.join(ROOT, "panel", "static", "index.html"), encoding="utf-8").read():
    _p43_bad.append("面板又出现了 flow 记录表格（只该留开关）")
if '"flow", "show"' in _api42:
    _p43_bad.append("面板状态接口又去解析日志了（只该读 status）")
_cfg43 = json.load(open(os.path.join(ROOT, "config", "config.json"), encoding="utf-8"))
if (_cfg43.get("debug") or {}).get("flow") is not False:
    _p43_bad.append("出厂配置 debug.flow 必须是 false")
_dp43 = open(os.path.join(ROOT, "priv", "dert-priv"), encoding="utf-8").read()
if "flowops.py" not in _dp43:
    _p43_bad.append("dert-priv 没分发 flow 子命令")
_su43 = open(os.path.join(ROOT, "sudoers", "dert"), encoding="utf-8").read()
if "dert-priv flow *" not in _su43:
    _p43_bad.append("sudoers 没有 flow 条目（面板开关会被拒）")
if '"/flow": get_flow' not in _api42 or '"/flow": post_flow' not in _api42:
    _p43_bad.append("面板缺 /api/flow 路由")
assert _p43_bad == [], "P3-43 回归：%s" % "；".join(_p43_bad)


# P3-19：DNS 按 MAC 分流三件套（v0.1.57）
# 背景：fakeip 是全局 DNS 行为，tun 拦截按 MAC，两者互斥——非白名单设备拿到
# fakeip 却没人接管 = 黑洞（Bing 图片、游戏登录、VS Code 更新全静默失败）。
# 修法：nft 层按 ether saddr 分两路，白名单走 dnsmasq 拿 fakeip、其余走 sing-box 拿真实 IP。
# 之所以不在 sing-box 里用 source_mac_address：实测即使包经 tun 进来、日志已有
# found neighbor，DNS 规则的 MAC 匹配依然不生效（只有 route 规则认）。
_dsp = open(os.path.join(ROOT, "priv", "dns-split-prepare"), encoding="utf-8").read()
_dss = open(os.path.join(ROOT, "priv", "dns-split-sync"), encoding="utf-8").read()
_dst = open(os.path.join(ROOT, "priv", "dns-split-teardown"), encoding="utf-8").read()

# prepare：必须在 sing-box 启动前生成配置（它只在启动时读），且原子写
assert "os.replace" in _dsp, "P3-19 回归：prepare 不是原子写（sing-box 可能读到半个 JSON）"

# v0.1.64：分流完全移到 nft 层，sing-box 只保留「白名单专用 DNS 入口 + hijack-dns」。
# 判定依据从源 IP 换成 nft 的二层 ether saddr —— 不受 DHCP 换 IP、邻居表过期影响。
# 带引号才匹配代码里的 JSON 键，注释里是裸词 source_ip_cidr / carrier，不会误判
assert '"protocol": "dns"' not in _dsp, \
    "P3-19 回归：hijack-dns 带了 protocol 条件（direct inbound 不 sniff → 规则静默不匹配 → " \
    "走默认 direct outbound 转发回 5353 自己，无限循环，真机实测 CPU 130%）"

# sync：数据源必须是 config.json 的 include_mac_address（sub-store 维护的唯一来源）
assert "include_mac_address" in _dss, "P3-19 回归：sync 没读 include_mac_address（数据源分裂）"
# 白名单的 DNS 必须 DNAT 到 5353（sing-box 入口），非白名单留在 53（dnsmasq）
assert "5353" in _dss, "P3-19 回归：sync 没把白名单 DNS 指向 5353（会退回进 tun 再分流）"

# netgen：dnsmasq 的上游查询必须绕过 sing-box 的 auto_redirect
_ng_src = open(os.path.join(ROOT, "priv", "netgen.py"), encoding="utf-8").read()
assert "dns_bypass" in _ng_src, \
    "P3-19 回归：netgen 没生成 dns_bypass 链（dnsmasq 上游会被 InputMark 送进 tun → fakeip → 断网）"
assert "detect_singbox_marks" in _ng_src and "meta mark set %s" in _ng_src, \
    "P3-19 回归：dns_bypass 的 mark 必须运行时探测（OutputMark 随 sing-box 版本漂移：" \
    "≤1.14.4 与 ≥1.14.7=0x2024 / 1.14.5–1.14.6=0x08000000，sing-tun cbdec1b 挪高位、" \
    "e2a9a87 又挪回来；写死任一套都会在另一套上全网 DNS fakeip 化，真机 2026-11-29 / 2026-12-03 实录）"

# v0.1.67：前缀变化改由 dert-netwatch 订阅 rtnetlink 触发，ip-up 不再延迟调用。
# 背景：v0.1.65 用 systemd-run --on-active=20s 去猜 PD 委派耗时——那是把时序
# 不确定性换成猜出来的常数（真机实测委派耗时随 BRAS 波动）。而 networkd-dispatcher
# 结构上做不到：它只看链路 operational state，PD 委派只改地址不改状态
# （Debian 包描述：much more limited in the types of events it supports）。
# 业界（OpenWrt netifd / NetworkManager / dhcpcd）一律订阅 rtnetlink。
_ipup = open(os.path.join(ROOT, "network", "ppp", "ip-up.d", "dert"), encoding="utf-8").read()
assert "systemd-run" not in _ipup and "--on-active" not in _ipup, \
    "P3-19 回归：ip-up 又在用延迟调用猜 PD 委派时序（应交给 dert-netwatch 的事件驱动）"
assert "90-dert-lan-prefix" not in _ipup, \
    "P3-19 回归：ip-up 又直接调前缀钩子（ip-up 时 PD 尚未委派，调了也只会看到旧前缀）"

# netwatch：必须订阅 rtnetlink、必须幂等对账、必须能自愈
_ntw = os.path.join(ROOT, "priv", "netwatch")
assert os.path.isfile(_ntw), "P3-19 回归：priv/netwatch 缺失（前缀变化将无人通知）"
_ntw_src = open(_ntw, encoding="utf-8").read()
assert "ip monitor address link" in _ntw_src, \
    "P3-19 回归：netwatch 没有订阅 rtnetlink（这是唯一能拿到地址变化的稳定接口）"
assert "90-dert-lan-prefix" in _ntw_src and "dns-split-sync" in _ntw_src, \
    "P3-19 回归：netwatch 没把事件分发到前缀钩子 / 分流表重建"
# 必须「每条事件都重新读状态」，不能按事件类型解析或按秒去抖：
# 重拨的事件序列是 旧地址删除 → 新地址 tentative → 新地址 scope global，
# 去抖会把最后那个「地址可用」事件丢掉，前缀就永远补不上（v0.1.65 之前的 bug 形态）
assert "reconcile" in _ntw_src, "P3-19 回归：netwatch 丢了幂等对账入口"
assert "sleep" not in _ntw_src.split("reconcile() {")[1].split("}")[0], \
    "P3-19 回归：netwatch 的对账里出现 sleep（事件驱动不该退化成轮询）"
_ntw_unit = os.path.join(ROOT, "systemd", "dert-netwatch.service")
assert os.path.isfile(_ntw_unit), "P3-19 回归：dert-netwatch.service 缺失"
_ntw_unit_src = open(_ntw_unit, encoding="utf-8").read()
assert "Restart=always" in _ntw_unit_src, \
    "P3-19 回归：netwatch 没有 Restart=always（进程一死事件链就断，且无人发现）"
assert "ExecStart=/usr/local/lib/dert/netwatch" in _ntw_unit_src, \
    "P3-19 回归：netwatch 单元没指向安装后的脚本路径"

# 三通道必须同步（A-04/R-01/P3-02/P3-18 同族：升级用户拿不到新单元，面板版本号却最新）
assert "priv/netwatch" in _inst, "P3-19 回归：install.sh 未部署 priv/netwatch"
assert "dert-netwatch.service" in _inst, "P3-19 回归：install.sh 未安装 netwatch 单元"
assert "systemctl enable --now dert-netwatch.service" in _inst, \
    "P3-19 回归：install.sh 未启用 netwatch（装了但不开等于没装）"
assert "dert-netwatch.service" in _upg_src, \
    "P3-19 回归：升级通道未同步 netwatch（升级用户永远拿不到）"
assert '["systemctl", "enable", "dert-netwatch.service"]' in _upg_src, \
    "P3-19 回归：升级通道未启用 netwatch"
assert "dert-netwatch.service" in _un, "P3-19 回归：卸载清单缺 dert-netwatch.service"

# 分流表的等待判据必须是「5353 在监听」，不是 tun 接口存在——
# 本表目标全在 br-lan 上，不引用 tun，tun 建好也不代表 5353 已 bind
assert "5353" in _dss and "ip link show tun0" not in _dss, \
    "P3-19 回归：sync 又在等 tun 接口而不是等 5353 监听（判据错位，超时也白等）"

# 原子替换：nft -f 里直接写 `table X { ... }` 对已存在的表是**追加规则**，不是替换。
# 真机 2026-11-12 实测：netwatch 在运行期多次触发 sync 后，表里堆到 20 条
# （应为 4 条），最后几条还指向已删除的临时地址。
# RT-08（v0.1.130）：改用 redirect 之后，表里不再写死 LAN 地址，
# 「netwatch 与 sync 各自算地址、算得不一致就反复重建」这个坑从根上没有了。
# 现在要守的是：两边都别再回去比地址。
# 两个检查合成一条断言（预算紧张）：都是「回到按地址 DNAT」这一种退化
assert "redirect to :" in _dss and 'LAN6="::1"' not in _dss, \
    "P3-19 回归：sync 又改回 dnat to <LAN 地址> 或恢复 ::1 兜底（br-lan 没有全局 v6 时 v6 DNS 全丢）"
assert "dnat ip to" not in _ntw_src, \
    "P3-19 回归：netwatch 又在比对表里的地址（redirect 之后没有地址可比，会永远判过期）"
# v0.1.65 死代码清理后不应再出现
assert "TUN4" not in _dss and "TUN6" not in _dss, \
    "P3-19 回归：sync 又读了 tun DNS 地址（新架构白名单走 LAN4:5353，与 tun 无关）"
assert "CARRIER" not in _dsp, \
    "P3-19 回归：prepare 又读了运营商 DNS（非白名单已改为 nft 直连 dnsmasq，不经 sing-box）"
# sync 必须写 lan-prefix 基线：dispatcher 的 routable 事件常早于 PD 委派，
# 钩子的 lan_prefix() 只取 scope global，此刻为空 → 15 秒等待超时后静默 exit 0，
# 基线永久缺失 → 下次换前缀时 OLD 为空，被误判成"首次记录"→ 只写记录就退出，
# 既不 prepare 也不重启 sing-box → 00-dert-dns.json 停在旧前缀
# （真机 2026-11-11 09:19 重启复现：cidr 只剩 192.168.10.0/24）
# 空白名单必须不建表：空 = 不限 MAC = 全部流量进 tun，此时全部 DNS 该走 fakeip；
# 若仍建表会让所有 DNS 走 carrier，而流量走 fakeip → 有地址但连不上
# nft -f 批量加载是原子的；逐条 add rule 中途失败会留下半张表（v6 没建 → 黑洞）
# 必须确认 sing-box 真活着才建表，否则表指向没人监听的地址 → 全网断 DNS。
# 且必须接受 activating：ExecStartPost 执行时 unit 还没到 active，
# 只判 active 会让表永远建不起来（真机首测踩到）
assert "systemctl is-active sing-box.service" in _dss, \
    "P3-19 回归：sync 没确认 sing-box 存活就建表（可能指向死地址）"
assert "activating" in _dss, \
    "P3-19 回归：sync 不接受 activating 状态（ExecStartPost 时表建不起来）"

assert "nft delete table inet dert_dns" in _dst, "P3-19 回归：teardown 没删表"
# grep 不能带 "table " 前缀：nft list tables 输出是 "table inet dert_dns"，
# 带前缀永远匹配不到，表会残留导致 DNS 无法回落（真机首测踩到）
assert not re.search(r'grep -q "table ', _dst), \
    "P3-19 回归：teardown 用 'table xxx' 匹配 nft list tables（永远命中不了）"
assert not re.search(r'grep -q "table ', _cu := open(
    os.path.join(ROOT, "priv", "singbox-cleanup"), encoding="utf-8").read()), \
    "P3-19 回归：cleanup 用 'table xxx' 匹配 nft list tables（永远命中不了）"
# 计数不能用 tr|wc -l：最后一项无换行会少算，日志里的台数就会偏小
assert "awk -F, '{print NF}'" in _dss, \
    "P3-19 回归：白名单计数用 wc -l（末项无换行会少算一台）"

# drop-in：ExecStartPost 建表、ExecStopPost 删表。用 ExecStopPost 而不是只靠
# OnFailure——手动 systemctl stop 不触发 OnFailure，表会残留
_d20 = open(os.path.join(ROOT, "systemd", "sing-box.service.d",
                         "20-dert-dns-split.conf"), encoding="utf-8").read()
assert re.search(r'^ExecStartPre=/usr/local/lib/dert/dns-split-prepare', _d20, re.M), \
    "P3-19 回归：drop-in 缺 ExecStartPre（配置在启动后才写，不生效）"
assert re.search(r'^ExecStartPost=\+/usr/local/lib/dert/dns-split-sync', _d20, re.M), \
    "P3-19 回归：ExecStartPost 缺 + 前缀（sing-box 用户无权限写 nft）"
assert re.search(r'^ExecStopPost=\+/usr/local/lib/dert/dns-split-teardown', _d20, re.M), \
    "P3-19 回归：drop-in 缺 ExecStopPost（手动 stop 后表残留 → 全网断 DNS）"

# cleanup：OnFailure 路径的双保险
_cu = open(os.path.join(ROOT, "priv", "singbox-cleanup"), encoding="utf-8").read()
assert "dert_dns" in _cu, "P3-19 回归：singbox-cleanup 没删 DNS 分流表（崩溃后断 DNS）"

# 安装 / 卸载 / 升级通道三处必须同步（A-04 同族，已经踩过四次）
_inst = open(os.path.join(ROOT, "install.sh"), encoding="utf-8").read()
for _f in ("dns-split-prepare", "dns-split-sync", "dns-split-teardown"):
    assert f'priv/{_f}"' in _inst, f"P3-19 回归：install.sh 没安装 {_f}"
assert "20-dert-dns-split.conf" in _inst, "P3-19 回归：install.sh 没装 DNS 分流 drop-in"

_un = open(os.path.join(ROOT, "uninstall.sh"), encoding="utf-8").read()
assert "20-dert-dns-split.conf" in _un, "P3-19 回归：uninstall.sh 没清 drop-in"
assert "nft delete table inet dert_dns" in _un, "P3-19 回归：uninstall.sh 没清 nft 表"
# 程序目录用 rm -rf "$LIB_DIR" 整体删除（dns-split-*、wait-wan、singbox-cleanup 等都在其下）。
# 逐文件列举在整目录删除之后是冗余的，改为断言整目录删除本身存在——
# 一旦有人把这条删掉改成部分清理，守卫会立刻失败。
assert re.search(r'rm -rf "\$LIB_DIR"', _un), \
    "P3-19 回归：uninstall.sh 没整体删程序目录（dns-split-* 等会残留）"

assert "20-dert-dns-split.conf" in _upg_src, "P3-19 回归：升级通道没同步 DNS 分流 drop-in"
assert "dns-split-prepare" in _upg_src, "P3-19 回归：升级通道没同步 dns-split-prepare"

# 前缀变更钩子必须重新生成配置：source_ip_cidr 里含旧 v6 前缀，
# nft 表里白名单的 v6 DNS 目标也指向 dnsmasq 的旧全局地址
assert "dns-split-prepare" in _hook3, \
    "P3-19 回归：前缀变更后没重新生成 DNS 配置（v6 网段停在旧前缀）"

# P3-20：发布包必须带许可证与变更记录。
# LICENSE 缺失在法律上等于「保留所有权利」，下载源码包的人无从得知授权条款。
# 升级包白名单必须放行**顶层文件**而不是逐个列举——执行校验的是旧版代码，
# 若用允许清单，新版本一加文档就会被旧白名单拒掉，升级包自我阻塞无法自愈
# （v0.1.61 真机实测踩到：UPG_BAD「升级包含不认识的条目」）。
_rel = open(os.path.join(ROOT, ".github", "workflows", "release.yml"), encoding="utf-8").read()
for _f in ("LICENSE", "CHANGELOG.md", "CONTRIBUTING.md", "SECURITY.md"):
    assert _f in _rel, f"P3-20 回归：release 打包清单缺 {_f}（源码包不含该文件）"
# 白名单语义（放行顶层文件、拒绝未知目录、拒绝穿越）已迁到行为测试：
# tests/test_tarcheck.py 用真实恶意 tar 验证。这里只保留"接线"约束——
# dert-priv 必须以 root 解压前调用该模块，不能又写回内联逻辑。
assert "tarcheck" in _upg_src, \
    "P3-20 回归：升级包成员校验未走 priv/tarcheck.py（内联逻辑无法行为测试）"
# 不能把 tar 的 stderr 合进成员清单管道：tar 对含 `..` 的成员会打
# "Removing leading ..."，合并后那行会被当成成员名，拒绝原因变成 tar 的警告原文；
# 反过来正常包若有任何 tar 警告也会被误判为危险条目。两个方向都错（真机实测踩到）。
assert "names = _tar_list(pkg)" in _upg_src, \
    "P3-20 回归：tar 的 stderr 又被合进成员清单管道（警告会被当成成员名）"

# P3-21：dnsmasq 必须用 bind-dynamic，不能用 bind-interfaces。
# 开机时序：dnsmasq 先起（br-lan 只有 fe80::），4 秒后 PD 委派的 GUA 才出现。
# bind-interfaces 是启动瞬间的静态绑定，不会补绑 GUA —— 而 dns-split 的 nft 表把
# 白名单设备的 v6 DNS DNAT 到该 GUA，结果全部 connection refused，iPhone 每次新
# 域名先撞一次 v6 失败再回落 v4（真机 2026-11-11 复现，6281 个包全部落空）。
_ng = open(os.path.join(ROOT, "priv", "netgen.py"), encoding="utf-8").read()
assert '"bind-dynamic"' in _ng, \
    "P3-21 回归：netgen.py 未使用 bind-dynamic（PD 委派的 GUA 上 53 端口不会被监听）"
# 注释里会提到 bind-interfaces 作为反面说明，这里只断言它不是实际输出项
assert '\n             "bind-interfaces"' not in _ng and "\"bind-interfaces\"," not in _ng, \
    "P3-21 回归：netgen.py 仍在生成 bind-interfaces"

# ---- P3-23：行为测试层 + CI 分层（v0.1.69）----
# 这套断言守的是"测试架构"本身：行为测试必须存在、不得依赖 root、
# CI 必须先用秒级的 fast 阶段 gate 住重活。
for _rel in ("tests/support.py", "tests/test_netgen_artifacts.py", "tests/test_validate_rules.py"):
    assert os.path.isfile(os.path.join(ROOT, _rel)), \
        f"P3-23 回归：行为测试缺失 {_rel}"

_sup = open(os.path.join(ROOT, "tests", "support.py"), encoding="utf-8").read()
# 行为测试必须能在无 root 环境跑：不能出现 sudo / 直接写 /etc
assert "sudo" not in _sup, "P3-23 回归：tests/support.py 依赖 sudo（fast 阶段跑不了）"
assert '"/etc/dert' not in _sup.replace('DERT_VALIDATE_CONFIG', ''), \
    "P3-23 回归：tests/support.py 硬编码了 /etc 路径（测试会碰真机配置）"

# 产物式断言优先：新测试文件里不应再出现"对源码做字符串包含"的写法
for _t in ("tests/test_netgen_artifacts.py", "tests/test_validate_rules.py"):
    _src = open(os.path.join(ROOT, _t), encoding="utf-8").read()
    assert "open(os.path.join(ROOT, \"priv\"" not in _src, \
        f"P3-23 回归：{_t} 在直接读源码做字符串断言（应断言产物/输出）"

_smoke = open(os.path.join(ROOT, ".github", "workflows", "smoke.yml"), encoding="utf-8").read()
assert "fast-tests:" in _smoke, "P3-23 回归：CI 缺 fast-tests 阶段"
assert "python3 -m unittest discover -s tests -t ." in _smoke, \
    "P3-23 回归：CI 的 fast 阶段没跑行为测试"
assert "needs: fast-tests" in _smoke, \
    "P3-23 回归：重活阶段没有依赖 fast-tests（快测挂了仍会浪费 25 分钟集成跑）"

# ---- P3-24：升级清单解析不得再用 eval ----
# 只看非注释行：注释里解释"以前用 eval"是合理的，断言源码文本时
# 必须排除注释，否则清理代码时会被自己的说明文字绊倒（已踩过三次）。
_priv_src_all = open(os.path.join(ROOT, "priv", "dert-priv"), encoding="utf-8").read()
_upg_src_all = open(os.path.join(ROOT, "priv", "upgradeops.py"), encoding="utf-8").read()
_priv_code = [l for l in _priv_src_all.split("\n") if not l.strip().startswith("#")]
assert not any("eval " in l for l in _priv_code), \
    "P3-24 回归：dert-priv 又在用 eval 执行动态生成的代码（改用 read 读值）"

# ---- P3-25：收敛侧字段级安全断言（v0.1.70）----
# validate.py 只在「面板写入」路径生效；备份恢复/回滚/升级后收敛直接读
# config.json，绕过它。而这些字段会被原样拼进 dnsmasq/nft/network 文件，
# 一个换行即可注入指令（dnsmasq 的 dhcp-script= 以 root 执行）。
# 断言落在 schema_check 里，因为它在 --schema/--check/--stage 全路径都会跑。
_ng_code = [l for l in open(os.path.join(ROOT, "priv", "netgen.py"),
                            encoding="utf-8").read().split("\n")
            if not l.strip().startswith("#")]
_ng_join = "\n".join(_ng_code)
assert "def scan(" in _ng_join and "ctrl.search" in _ng_join, \
    "P3-25 回归：schema_check 不再扫描控制字符（备份包可注入 dnsmasq/nft 指令）"
assert "scan(cfg, \"\")" in _ng_join, \
    "P3-25 回归：schema_check 没有对整份配置调用 scan()"
assert "dhcp-host" in _ng_join, \
    "P3-25 回归：静态绑定的生成逻辑不见了（守卫需同步更新）"

# ---- P3-26：升级下载加固（v0.1.70）----
# 1) 清单里的 url 只接受 https：curl 会照做 file:// 等协议
# 2) 单文件大小上限：恶意/错误源不能把磁盘写满
assert "--max-filesize" in _upg_src_all, \
    "P3-26 回归：升级下载又没限制文件大小（恶意源可写满磁盘）"
assert "升级源地址必须以 https:// 开头" in _upg_src_all, \
    "P3-26 回归：清单 url 未强制 https（file:// 会被 curl 照做）"

# ---- P3-27：CI 必须有 shell 静态分析（v0.1.70）----
# 1,744 行 bash 是最大风险面，此前只有 `bash -n` 语法检查。
assert "shellcheck" in _smoke, \
    "P3-27 回归：CI 又丢了 shellcheck（bash 静态分析是本项目性价比最高的单项投入）"
assert "xargs -0 shellcheck" in _smoke, \
    "P3-27 回归：shellcheck 步骤没有自动收集脚本（新增脚本会漏检）"

# ---- P3-28：陈旧生成物必须按 manifest 回收（v0.1.71）----
# 旧实现按配置重算「30-<口>.network 的口名是否还在 ports 里」，但生成器对
# WAN 口不产出该文件 → 端口从 LAN 改成 WAN 时旧文件不删 → WAN 口被塞进 LAN 桥。
# 真机 2026-11-12 踩到过。现在改成按 manifest 对账。
# v0.1.88：清理实现整体搬到 priv/applyops.py，bash 侧不再保留副本
# （两份实现迟早漂移，而这正是本条守卫当初要防的事）
_lib_src = open(os.path.join(ROOT, "priv", "lib.sh"), encoding="utf-8").read()
assert "cleanup_stale_port_networks" not in _lib_src + _ap_src, \
    "P3-28 回归：又出现了按配置重算的清理函数（会漏掉 LAN→WAN 的端口角色变更）"
assert "cleanup_stale" in _ap_src, \
    "P3-28 回归：陈旧生成物清理不见了（旧 30-*.network 会永久残留）"
assert '"--apply"' in _ap_src, \
    "P3-28 回归：清理没有调用 cleanup.py --apply"


# 三个调用点：config-set 正常路径 / 回滚路径（configops.py）+ apply-all（applyops.py）
def _calls(path, name):
    """数调用点：排除注释行与 def 定义行（只数真正会执行到的地方）。"""
    return sum(1 for l in open(path, encoding="utf-8").read().split("\n")
               if not l.strip().startswith(("#", "def ")) and name in l)


assert _calls(os.path.join(ROOT, "priv", "configops.py"), "cleanup_stale(") \
    + _calls(os.path.join(ROOT, "priv", "applyops.py"), "cleanup_stale(") == 3, \
    "P3-28 回归：清理调用点不是 3 处（config-set 正常路径 / 回滚路径 / apply-all）"

assert os.path.isfile(os.path.join(ROOT, "priv", "cleanup.py")), \
    "P3-28 回归：priv/cleanup.py 缺失"
_cl_src = open(os.path.join(ROOT, "priv", "cleanup.py"), encoding="utf-8").read()
# 安全边界：清单不可用时必须一个都不删（错误 JSON 也满足 json.load）
assert "not isinstance(files, list) or not files" in _cl_src, \
    "P3-28 回归：cleanup.py 不再校验 files 非空（错误清单会把所有生成物删光）"
assert "由 DebRT 生成" in _cl_src, \
    "P3-28 回归：cleanup.py 不再检查生成标记（会误删用户手写文件）"
assert "由 DebRT 生成" in _cl_src and "PATTERNS" in _cl_src, \
    "P3-28 回归：cleanup.py 缺白名单模式"

# ---- P3-29：PPPoE 看门狗改为事件优先（v0.1.72）----
# 原来 1 分钟轮询：真机实测 24h 1275 次执行，每次起 1 unit + 1 shell + 2 个 python3
# （读同一份 config.json）。而 ppp0 消失这件事 netlink 能立刻收到，不必轮询。
# 现在：事件 → 立即调看门狗打标记 + 一次性 180s 复查；timer 降到 15 分钟做兜底。
_timer = open(os.path.join(ROOT, "systemd", "dert-pppoe-watchdog.timer"),
              encoding="utf-8").read()
assert "OnUnitActiveSec=15min" in _timer, \
    "P3-29 回归：看门狗 timer 周期被改回去了（1 分钟轮询会每天空转 1440 次）"
assert "OnUnitActiveSec=1min" not in _timer, \
    "P3-29 回归：看门狗 timer 又变回每分钟"

_ntw = open(os.path.join(ROOT, "priv", "netwatch"), encoding="utf-8").read()
assert "ip link show ppp0" in _ntw, \
    "P3-29 回归：netwatch 不再检测 ppp0 消失（快速路径失效，只能等 15 分钟兜底）"
# 只断言时长：v0.1.131 起前面多了 --unit=（固定单元名去重，RT-20）
assert "systemd-run" in _ntw and "--on-active=180s" in _ntw, \
    "P3-29 回归：netwatch 缺 180s 有界复查（ppp0 消失后无人判定是否该重启）"
assert "pppoe-watchdog" in _ntw, \
    "P3-29 回归：netwatch 不再调用看门狗"

# 合并 python3：脚本里只应剩 1 处 python3 调用（原先 2 处读同一份 JSON）
assert _wd.count("python3 -c") == 1, \
    f"P3-29 回归：看门狗里的 python3 调用变成 {_wd.count('python3 -c')} 处（应合并为 1）"

# 周期改动必须重启 timer 才生效：enable --now 对已在运行的 timer 是空操作
assert '["systemctl", "restart", "dert-pppoe-watchdog.timer"]' in _upg_src_all, \
    "P3-29 回归：升级通道不重启看门狗 timer（新周期要等下次开机才生效）"

# v0.1.166：卸载清单必须覆盖全部自有单元与 journald drop-in——漏了的话卸载后
# radv-guard / wanq 定时器继续跑（还会去碰已删的脚本），日志上限配置也残留。
_un_bad = []
_un_stop = next((l for l in _un.splitlines() if "systemctl disable --now" in l), "")
for _u in ("dert-radv-guard.service", "dert-radv-guard.timer",
           "dert-wanq.service", "dert-wanq.timer",
           "/etc/systemd/journald.conf.d/dert.conf"):
    if _u not in _un:
        _un_bad.append(_u)
for _u in ("dert-radv-guard.timer", "dert-wanq.timer"):
    if _u not in _un_stop:
        _un_bad.append("disable --now 缺 " + _u)
assert _un_bad == [], "卸载清单缺：%s" % "、".join(_un_bad)

# ---- P3-30：所有 shell 脚本必须有 set -u（v0.1.73）----
# 未定义变量在 bash 里默认为空字符串，`rm -rf "$DIR"/` 这种写法在 DIR 拼错时
# 会变成 `rm -rf /`。set -u 是唯一能挡住这类事故的开关。
_sh_files = []
for _base in ("priv", "network"):
    for _dirpath, _dirs, _files in os.walk(os.path.join(ROOT, _base)):
        _dirs[:] = [d for d in _dirs if d != "__pycache__"]
        for _fn in _files:
            _p = os.path.join(_dirpath, _fn)
            try:
                with open(_p, encoding="utf-8", errors="replace") as _fh:
                    _head = _fh.readline()
            except OSError:
                continue
            if _head.startswith("#!") and ("bash" in _head or "/sh" in _head):
                _sh_files.append(_p)
for _top in ("install.sh", "uninstall.sh"):
    _sh_files.append(os.path.join(ROOT, _top))

_missing_u = []
for _p in _sh_files:
    _src = open(_p, encoding="utf-8", errors="replace").read()
    _has_u = False
    for _l in _src.split("\n"):
        _s = _l.strip()
        if _s.startswith("#"):
            continue
        _s = _s.split("#")[0].strip()   # 去掉行尾注释
        if not _s.startswith("set "):
            continue
        # 匹配 set -u / set -eu / set -euo pipefail 等各种写法
        for _tok in _s.split()[1:]:
            if _tok.startswith("-") and "u" in _tok:
                _has_u = True
                break
        if _has_u:
            break
    if not _has_u:
        _missing_u.append(os.path.relpath(_p, ROOT))
assert not _missing_u, \
    f"P3-30 回归：这些脚本缺 set -u（变量为空时可能做出破坏性操作）：{_missing_u}"

# ---- P3-31：发布签名（v0.1.74）----
# sha256 与产物同通道传输，只能证明"没被改坏"，不能证明"是谁发的"。
# 用 Ed25519 detached signature：CI 签名、设备用 openssl 验签（不引入新二进制）。
_pub = os.path.join(ROOT, "priv", "dert-signing.pub.pem")
assert os.path.isfile(_pub), "P3-31 回归：验签公钥 priv/dert-signing.pub.pem 缺失"
_pub_src = open(_pub, encoding="utf-8").read()
assert "BEGIN PUBLIC KEY" in _pub_src, "P3-31 回归：公钥文件格式不对"

# 公钥必须放在 priv/ 下：升级包的目录白名单由**旧版**校验，新增顶层目录会让
# 旧版拒绝新包（升级自我阻塞，v0.1.62 踩过同类坑）。
_rel = open(os.path.join(ROOT, ".github", "workflows", "release.yml"), encoding="utf-8").read()
assert "openssl pkeyutl -sign" in _rel, "P3-31 回归：release.yml 不再签名"
assert "DERT_SIGNING_KEY" in _rel, "P3-31 回归：release.yml 没读签名密钥 Secret"
assert "signing/dert-signing.pub.pem" not in _rel, \
    "P3-31 回归：release.yml 又引用顶层 signing/ 目录（旧版升级包白名单会拒绝）"
assert "dert-${VER}.tar.gz.sig" in _rel, "P3-31 回归：签名产物未加入 Release"

_priv_sig = open(os.path.join(ROOT, "priv", "upgradeops.py"), encoding="utf-8").read()
assert '"openssl", "pkeyutl", "-verify"' in _priv_sig, \
    "P3-31 回归：upgrade-apply 不再验签（sha256 挡不住镜像劫持）"
assert "UPG_SIG" in _priv_sig, "P3-31 回归：缺签名校验失败的错误码"
assert "require_signature" in _priv_sig, \
    "P3-31 回归：缺 upgrade.require_signature 策略开关"
# 验签必须在解压之前：先确认来源，再碰包内容
assert _priv_sig.index('"openssl", "pkeyutl", "-verify"') < _priv_sig.index("names = _tar_list(pkg)"), \
    "P3-31 回归：验签位置跑到解压之后了（应最先校验来源真实性）"

# ---- P3-32：dert-priv 引用的每个 priv/ 文件都必须真实存在（v0.1.81）----
# 拆分之后 dert-priv 会 `exec python3 "${PRIV_DIR}/status.py"` 这类调用。
# 如果只部署了 dert-priv 而漏了模块，运行期才报 "can't open file"——
# 真机 2026-11-12 就这么把 status 弄坏过一次（我手工部署时先传了调用方）。
# 这条守卫在 CI 阶段就能拦住"引用了不存在的文件"。
import re as _re
_priv_refs = set(_re.findall(r'\$\{PRIV_DIR\}/([A-Za-z0-9_.-]+)', _priv_src_all))
_missing_refs = [r for r in sorted(_priv_refs)
                 if not os.path.exists(os.path.join(ROOT, "priv", r))]
assert not _missing_refs, \
    f"P3-32 回归：dert-priv 引用了 priv/ 下不存在的文件：{_missing_refs}（拆分漏部署会直接坏掉）"
# 反向：priv/ 下每个 .py 都必须能被部署通道带上（install.sh 用 glob，这里确认没被改成列举）
_inst_src = open(os.path.join(ROOT, "install.sh"), encoding="utf-8").read()
assert '"$SRC_DIR/priv/"*.py' in _inst_src, \
    "P3-32 回归：install.sh 不再用 glob 部署 priv/*.py（新增模块会漏装）"

_p44_bad = []

# ---------------------------------------------------------------------------
# P3-44：面板不得直接读 config.json
#
# 真机 2026-11-19：「DNS 服务器」一直显示 —。链路是
#   ① flowops.write_cfg 硬编码 0600（configops 是 0644）→ 开一次调试模式就把
#      config.json 变成 root-only；
#   ② panel/api.py 直接 open(config.json) 取 DNS 上游，面板以 dert 用户运行，
#      PermissionError 被 except 吞掉 → 返回空列表 → 界面显示 —，全程不报错。
# 两个都不能再犯：权限只有一处定义，面板只吃 dert-priv 的输出。
_api44 = open(os.path.join(ROOT, "panel", "api.py"), encoding="utf-8").read()
if 'open(CONFIG_FILE' in _api44 or 'open("/etc/dert/config.json"' in _api44:
    _p44_bad.append("面板直接读 config.json（它可能是 root-only，读失败会静默变成 —）")
_st44 = open(os.path.join(ROOT, "priv", "status.py"), encoding="utf-8").read()
if 'wan["dns"]' not in _st44:
    _p44_bad.append("status.py 没有输出 wan.dns（概览「DNS 服务器」会一直是 —）")
_fo44 = open(os.path.join(ROOT, "priv", "flowops.py"), encoding="utf-8").read()
if "0o600" in _fo44:
    _p44_bad.append("flowops.write_cfg 又硬编码 0600（会把 config.json 降成 root-only）")
if "CONFIG_MODE" not in _fo44:
    _p44_bad.append("flowops 没用 privlib.CONFIG_MODE（权限必须只有一处定义）")
_co44 = open(os.path.join(ROOT, "priv", "configops.py"), encoding="utf-8").read()
if "0o644" in _co44:
    _p44_bad.append("configops 又硬编码 0o644（应统一用 privlib.CONFIG_MODE）")
assert _p44_bad == [], "P3-44 回归：%s" % "；".join(_p44_bad)

# ---------------------------------------------------------------------------
# P3-45：收敛只重启「真正变了」的服务；调试模式开关必须同步盘上的生成物
#
# 真机 2026-11-20：flow off 只删了内核里的链、没改 /etc/nftables.d/dert-base.nft，
# 而 netgen 的输出取决于 debug.flow —— 6 小时收敛发现差异后走全量路径，
# 无条件重启 pppoe，把已连 44 小时的宽带打断。两件事都要钉住：
#   ① 生成物跟着配置走（否则必然产生一次「假漂移」）；
#   ② 漂移范围决定重启范围（否则任何小改动都能打断宽带）。
_p45_bad = []
_ap45 = open(os.path.join(ROOT, "priv", "applyops.py"), encoding="utf-8").read()
if "run_actions(ACTIONS)" in _ap45:
    _p45_bad.append("收敛全量路径又无条件跑 ACTIONS（小改动会打断 PPPoE）")
if "actions_for(drift)" not in _ap45:
    _p45_bad.append("收敛没按漂移推导动作")
if "def drift_list" not in _ap45:
    _p45_bad.append("缺 drift_list（漂移判定与动作推导必须共用同一份结论）")
_fo45 = open(os.path.join(ROOT, "priv", "flowops.py"), encoding="utf-8").read()
# 只数调用行：`def sync_nft_file():` 里也含这个子串，直接 count 会漏掉少一处调用
_calls45 = [l for l in _fo45.splitlines()
            if "sync_nft_file()" in l and not l.strip().startswith("def ")]
if len(_calls45) < 2:
    _p45_bad.append("flow on/off 没有同步 dert-base.nft（会在下次收敛变成假漂移）")
if "NFT_FILE" not in _fo45:
    _p45_bad.append("flowops 没有 dert-base.nft 的路径常量")
assert _p45_bad == [], "P3-45 回归：%s" % "；".join(_p45_bad)

# ---------------------------------------------------------------------------
# P3-46：第三方审计（2026-11-22）确认的几条，逐条钉死
#
# 共同特征：**都不会报错，只会让系统悄悄降级**——读不到前缀就把在用的登记为废弃、
# 服务没起来还报成功、面板永远显示 —。这类只能靠断言锁住。
_p46_bad = []

# ① RT-02：读不到当前前缀时绝不能登记废弃
_pr46 = open(os.path.join(ROOT, "priv", "prefix-retire.py"), encoding="utf-8").read()
if "no_current_prefix" not in _pr46:
    _p46_bad.append("prefix-retire 又允许「当前前缀为空」时登记废弃（会废掉在用的前缀）")

# ② RT-01：前缀解析必须用 ipaddress，不能 awk 取前 4 段（压缩写法会得到 :::/64）
_hook46 = open(os.path.join(ROOT, "network", "dispatcher", "90-dert-lan-prefix"),
               encoding="utf-8").read()
# 必须查调用而不是 import：只 import 不调用同样会退回非法值（反向验证时踩到）
if "ipaddress.ip_interface(" not in _hook46:
    _p46_bad.append("前缀钩子没用 ipaddress.ip_interface 算网段（压缩地址会解析成非法值）")
if "split(a[1], h" in _hook46:
    _p46_bad.append("前缀钩子又回到 awk 取前 4 段")

# ③ RT-07：ip-down 不能删掉 upstream.conf（v6 上游要靠它回退）
_ipd46 = open(os.path.join(ROOT, "network", "ppp", "ip-down.d", "dert"),
              encoding="utf-8").read()
if "rm -f /run/dert-dns/upstream.conf" in _ipd46:
    _p46_bad.append("ip-down 又整份删掉 upstream.conf（重拨后 IPv6 上游会丢）")

# ④ RT-11：flow on/off 必须持锁（读改写 config.json）
_dp46 = open(os.path.join(ROOT, "priv", "dert-priv"), encoding="utf-8").read()
# 按「下一个分支标签」取边界，并剥掉注释行——注释里出现 ";;" 会把
# 分支切碎，这个坑 gen_sudoers 也踩过（同一个原因）。
_dp46_flow = _dp46.split("flow)")[1].split("\n  *)")[0]
_dp46_flow = "\n".join(l for l in _dp46_flow.split("\n")
                       if not l.strip().startswith("#"))
if "acquire_lock" not in _dp46_flow:
    _p46_bad.append("dert-priv 的 flow 分支没加锁（会和 config-set 交错写回旧值）")

# ⑤ RT-06：服务重启失败必须上报，不能吞掉后报成功
_ap46 = open(os.path.join(ROOT, "priv", "applyops.py"), encoding="utf-8").read()
if "failed = run_actions(" not in _ap46:
    _p46_bad.append("apply-all 又丢掉了 run_actions 的返回值（服务没起来也报成功）")
if "APPLY_PARTIAL" not in _ap46:
    _p46_bad.append("apply-all 没有 APPLY_PARTIAL 失败码（备份恢复不会回滚）")

# ⑥ RT-03：失败路径必须先把防火墙装回去
if _ap46.count("failsafe_nft()") < 3:
    _p46_bad.append("失败分支没调用 failsafe_nft（开机失败时 WAN 入站会全开）")
assert _p46_bad == [], "P3-46 回归：%s" % "；".join(_p46_bad)

# ---------------------------------------------------------------------------
# P3-47：审计 P2/P3 批次（RT-04 / RT-05 / RT-09 / RT-10 / RT-12 / RT-14 / RT-17 / RT-19 / RT-20）
_p47_bad = []
# RT-04 / RT-09 已有行为断言（tests/test_netgen_artifacts.TestNftNatRules、
# tests/test_dns_split.SyncBehavior.test_mac_is_normalized）——真跑生成器/脚本
# 断言产物，比断言源码里有没有某段字符串可靠，这里不重复占预算。
# RT-10：改 LAN IP 后必须重启 sing-box（landns 与 auto_redirect 地址集合都是启动时定的）
_co47 = open(os.path.join(ROOT, "priv", "configops.py"), encoding="utf-8").read()
# 从右切：`elif section == "lan":` 里也含 "if section == \"lan\":" 这个子串，
# 从左切会落到 elif 那一支（同一个子串陷阱第三次踩到）
_lan47 = _co47.rsplit('if section == "lan":', 1)[1].split("ok_out(")[0]
if "try-restart" not in _lan47 or "sing-box" not in _lan47:
    _p47_bad.append("改 LAN IP 后没重启 sing-box（*.lan 解析与访问新地址都会异常）")
# ---- P3 批次（运行时）----
# RT-14：纯 IPv6 的 PPPoE 线路上 ppp0 永远没有 v4，只看 v4 会无限重拨
_hp47 = open(os.path.join(ROOT, "network", "dispatcher", "75-dert-pppoe-hotplug"),
             encoding="utf-8").read()
if "scope global" not in _hp47:
    _p47_bad.append("热插拔钩子只看 IPv4（纯 v6 线路会无限重拨）")
# RT-19：cake 钩子必须过滤接口，否则 br-lan/tun0 的每个事件都重建全部 qdisc
_ck47 = open(os.path.join(ROOT, "network", "dispatcher", "80-dert-cake"),
             encoding="utf-8").read()
# 行首精确匹配：子串判断会被 X_IS_WAN 这类改名骗过（反向验证时踩到）
if not re.search(r"^IS_WAN=", _ck47, re.M):
    _p47_bad.append("cake 钩子不过滤接口（每个 routable 事件都重置整形）")
# RT-20：临时定时器要固定单元名，否则拔线期间会越积越多
if "--unit=dert-pppoe-recheck" not in _ntw_src:
    _p47_bad.append("netwatch 的 180s 复查定时器没有固定单元名（会堆积）")
# RT-12：DHCP 换 IP 后 wan_v4 集合不会自己更新
if not re.search(r"^ADDR_SYNC=", _ntw_src, re.M):
    _p47_bad.append("netwatch 的 reconcile 没刷新 wan_v4（hairpin 会失效）")
# RT-05 / RT-17 运行期告警：status 要输出，面板要有对应的位与渲染
# 查「赋值 / 属性」而不是「出现过」：改名成 x_too_small 之后，
# 初始化那行 `v6["pd_too_small"] = False` 仍含原字符串（子串陷阱第 5 次）
_st47 = open(os.path.join(ROOT, "priv", "status.py"), encoding="utf-8").read()
if 'v6["pd_too_small"] = True' not in _st47:
    _p47_bad.append("status.py 不再把 pd_too_small 置真（/64 委派不会告警）")
if 'wan["lan_conflict"] = ipaddress' not in _st47:
    _p47_bad.append("status.py 不再把 lan_conflict 置真（WAN/LAN 同网段不会告警）")
_idx47 = open(os.path.join(ROOT, "panel", "static", "index.html"), encoding="utf-8").read()
_js47 = open(os.path.join(ROOT, "panel", "static", "app.js"), encoding="utf-8").read()
if 'id="ov-pd-warn"' not in _idx47 or "ov-pd-warn" not in _js47:
    _p47_bad.append("面板缺「PD 前缀过短」告警（用户看不到为什么没有 IPv6）")
if 'id="ov-lanconflict-warn"' not in _idx47 or "lan_conflict" not in _js47:
    _p47_bad.append("面板缺「WAN/LAN 网段冲突」告警")
assert _p47_bad == [], "P3-47 回归：%s" % "；".join(_p47_bad)

# ---------------------------------------------------------------------------
# P3-48：第三方审计 v0.1.132（N1~N6 + §4 #1/#2 + §5.2）
#
# 共同特征同样是「不报错、只静默降级」：校验用错基准值、清理删不掉表、
# 兜底规则漏了转发、验签默认关闭、开放代理没认证。
_p48_bad = []

# ① N1：LAN 段校验必须用本次提交的 result，不能用磁盘上的旧 LAN
_va48 = open(os.path.join(ROOT, "priv", "validate.py"), encoding="utf-8").read()
if '_lan_src = (result if section == "lan"' not in _va48:
    _p48_bad.append("WAN/LAN 重叠校验又用旧 LAN 值（改 LAN 会漏报，且存量重叠时无法脱困）")

# ② N6：删表必须带地址族（不带 = 默认 ip，inet 表删不掉）
_sbc48 = open(os.path.join(ROOT, "priv", "singbox-cleanup"), encoding="utf-8").read()
if "nft delete table inet sing-box" not in _sbc48:
    _p48_bad.append("singbox-cleanup 删表没写 inet（崩溃后重定向残留，回落直连失效）")

# ③ §4 #1：backup-create 的输出路径必须限制在备份目录
_bo48 = open(os.path.join(ROOT, "priv", "backupops.py"), encoding="utf-8").read()
if "BACKUP_PATH" not in _bo48:
    _p48_bad.append("backup-create 不再限制输出路径（dert 用户可借 chown 提权到 root）")

# ④ N4：无漂移路径清标记前必须查服务
_ap48 = open(os.path.join(ROOT, "priv", "applyops.py"), encoding="utf-8").read()
# 查调用赋值而不是函数名：`def degraded_services():` 里也含这个子串（子串陷阱第 6 次）
if "_bad = degraded_services()" not in _ap48:
    _p48_bad.append("收敛无漂移路径又不查服务就清标记（开机失败的告警 15 分钟后消失）")
# ⑤ N3：兜底规则必须有 forward 链
if '"  chain forward {\\n"' not in _ap48:
    _p48_bad.append("兜底防火墙没有 forward 链（Native 模式下 LAN 的 IPv6 GUA 暴露给公网）")

# ⑥ N5：wan-addr-sync 必须一条事务提交，不能先 flush 再 add
_wa48 = open(os.path.join(ROOT, "priv", "wan-addr-sync"), encoding="utf-8").read()
if "nft -f -" not in _wa48:
    _p48_bad.append("wan-addr-sync 又分两条命令改集合（中间有空窗，回流连接拿不到 DNAT）")
if 'nft flush set inet dert_base wan_v4 2>/dev/null' in _wa48:
    _p48_bad.append("wan-addr-sync 又直接 flush（应只在比对有变化后、作为事务的一部分）")

# ⑦ N2：PD 长度必须看全部路由（只取第一条会在多 PD 时读错）
_st48 = open(os.path.join(ROOT, "priv", "status.py"), encoding="utf-8").read()
if "def _pd_prefixlens()" not in _st48:
    _p48_bad.append("PD 检测又只看第一条路由（多 PD / 切换上网方式时会误判）")

# ⑧ §4 #2：验签默认必须强制
_uo48 = open(os.path.join(ROOT, "priv", "upgradeops.py"), encoding="utf-8").read()
if 'get("require_signature", True)' not in _uo48:
    _p48_bad.append("升级验签又变成默认关闭（镜像不提供 .sig 就能绕过校验）")

# ⑨ §5.2：LAN 到 sing-box mixed 入站必须默认丢掉；status 要报告 API 风险
_ng48 = open(os.path.join(ROOT, "priv", "netgen.py"), encoding="utf-8").read()
if "dport 7890 drop" not in _ng48:
    _p48_bad.append("netgen 不再拦 LAN→7890（无认证开放代理对局域网全开）")
# 查输出键而不是函数名：`_singbox_api_risk` 里也含这个子串（子串陷阱第 7 次）
# 面板防火墙表单没有 allow_lan_proxy，保存时必须保留原值（否则静默关回去）
if 'if "allow_lan_proxy" in prev:' not in _va48:
    _p48_bad.append("保存防火墙设置会把 allow_lan_proxy 静默重置")
# 面板防火墙表单没有 allow_lan_proxy，保存时必须保留原值（否则静默关回去）
if 'if "allow_lan_proxy" in prev:' not in _va48:
    _p48_bad.append("保存防火墙设置会把 allow_lan_proxy 静默重置")
if '"singbox_api": _api_risk' not in _st48:
    _p48_bad.append("status 不再报告 sing-box API 暴露情况（面板看不到弱口令风险）")

# ---- v0.1.134：审计回应 §2.1 / §2.2 + Tailscale v6 ----
# §2.1：备份目录被换成软链时 realpath 校验会通过，必须用 dirfd + O_NOFOLLOW
if "os.O_NOFOLLOW" not in _bo48 or "dir_fd=dirfd" not in _bo48:
    _p48_bad.append("backup-create 又只靠路径字符串校验（软链换目录即可绕过）")
if "os.path.realpath(out_path)" in _bo48:
    _p48_bad.append("backup-create 又用 realpath 校验（软链目录会被解析成目标目录）")
# §2.2：手动上传必须能带签名，否则默认强制验签后这条路走不通
_api48 = open(os.path.join(ROOT, "panel", "api.py"), encoding="utf-8").read()
if "X-Sig-B64" not in _api48:
    _p48_bad.append("上传接口不接收 .sig（默认强制验签后手动升级不可用）")
# Tailscale v6：片段必须前置 fd7a 规则（config.json 的 bypass 会把它吃掉）
_dsp48 = open(os.path.join(ROOT, "priv", "dns-split-prepare"), encoding="utf-8").read()
if "fd7a:115c:a1e0::/48" not in _dsp48 or '"rules": extra +' not in _dsp48:
    _p48_bad.append("00-dert-dns.json 不再前置 Tailscale v6 规则（tailnet 的 v6 会超时）")
# 片段改了必须重启 sing-box（否则升级后线上还是旧片段，改动静默不生效）
# 数「调用行」而不是出现次数：`def refresh_dns_fragment():` 里也含这个子串
# （子串陷阱第 8 次）
_calls48 = [l for l in _ap48.splitlines() if l.strip() == "refresh_dns_fragment()"]
if len(_calls48) < 2:
    _p48_bad.append("收敛/升级不再刷新 00-dert-dns.json（改了生成逻辑也不生效）")
assert _p48_bad == [], "P3-48 回归：%s" % "；".join(_p48_bad)

# P3-51：面板三处品牌位 = 标签页那张图 + DebRT 文字（v0.1.154）
# 图标换成了 favicon 的矢量版（白底圆角 + 吉祥物 d），而这张图里**没有字**——
# 漏掉文字就只剩一个小方块，且不会报任何错。三份内联 SVG 还各带一组 gradient/mask，
# id 一旦重复，三处会全部引用文档里第一份的渐变与遮罩：颜色看着一样，改一处却不生效。
# 所以断言的是产物本身（XML 能否解析、id 是否唯一、url(#) 是否都能解析到），
# 不是"源码里有没有那段字符串"。
import xml.etree.ElementTree as _ET
_svgs51 = re.findall(r"<svg [^>]*>.*?</svg>", _idx, re.S)
_p51_bad = []
if len(_svgs51) != 3:
    _p51_bad.append("内联 SVG 有 %d 份（侧栏/窄屏头部/登录页各一份）" % len(_svgs51))
_ids51 = []
for _n51, _s51 in enumerate(_svgs51, 1):
    try:
        _ET.fromstring(_s51)
    except Exception as _e51:
        _p51_bad.append("第 %d 份 SVG 不是合法 XML（%s）" % (_n51, _e51))
        continue
    _local51 = re.findall(r'id="([^"]+)"', _s51)
    _ids51 += _local51
    _miss51 = [r for r in re.findall(r"url\(#([^)]+)\)", _s51) if r not in _local51]
    if _miss51:
        _p51_bad.append("第 %d 份 SVG 引用了不存在的 id %s" % (_n51, _miss51))
_dup51 = sorted({x for x in _ids51 if _ids51.count(x) > 1})
if _dup51:
    _p51_bad.append("SVG id 重复：%s（会全部引用第一份的渐变/遮罩）" % _dup51)
for _k51, _why51 in (('class="ru-brandtext"><b>DebRT</b>', "侧栏品牌位缺 DebRT 文字"),
                     ('<div class="ru-mtitle">DebRT</div>', "窄屏头部缺 DebRT 文字"),
                     ('<h2>DebRT</h2>', "登录页缺 DebRT 文字")):
    if _k51 not in _idx:
        _p51_bad.append(_why51)
assert _p51_bad == [], "P3-51 回归：%s" % "；".join(_p51_bad)

# P3-52：侧边栏图标 = Apple SF Symbols（v0.1.164）
# index.html 的侧栏只写 <i data-sf="符号名">，图形在 icons.js 的 SR_SF_ICONS 里按名字查。
# 名字写错、定义被删、path 坐标超出 24×22 画布，页面都不报错——只是图标消失或被裁掉。
# 所以这里解析产物做交叉校验：8 个位置（7 导航 + 退出登录）都要有 data-sf，每个名字都能
# 在 SR_SF_ICONS 里找到非空且合法的 path，坐标不超出渲染器写死的 24×22 视口，CSS 也给了
# 对应尺寸（漏掉 CSS 时 SVG 会按默认尺寸撑开侧栏）。
_sf_js = open(os.path.join(ROOT, "panel", "static", "icons.js"), encoding="utf-8").read()
_p52_bad = []
_sf_used = re.findall(r'<i data-sf="([^"]+)"></i>', _idx)
if len(_sf_used) != 8:
    _p52_bad.append("侧栏 data-sf 有 %d 个（应为 7 个导航项 + 1 个退出登录）" % len(_sf_used))
_sf_defs = {}
_m52 = re.search(r"var SR_SF_ICONS = \{(.*?)\n\};", _sf_js, re.S)
if not _m52:
    _p52_bad.append("icons.js 缺 SR_SF_ICONS")
else:
    for _k52, _d52 in re.findall(r'"([^"]+)":\s*\'<path d="([^"]+)"\s*/>\'', _m52.group(1)):
        _sf_defs[_k52] = _d52
    for _k52, _d52 in _sf_defs.items():
        _bad52 = re.findall(r"[^MLCQZ0-9. \-]", _d52)
        _nums52 = [float(x) for x in re.findall(r"-?(?:\d+\.?\d*|\.\d+)", _d52)]
        _xs52, _ys52 = _nums52[0::2], _nums52[1::2]
        if _bad52:
            _p52_bad.append("%s 的 path 含非法字符 %s" % (_k52, sorted(set(_bad52))))
        elif not _xs52 or min(_xs52) < 0 or max(_xs52) > 24 or min(_ys52) < 0 or max(_ys52) > 22:
            _p52_bad.append("%s 的坐标超出 24×22 画布（会被裁切）" % _k52)
for _n52 in _sf_used:
    if _n52 not in _sf_defs:
        _p52_bad.append('侧栏用了 data-sf="%s"，SR_SF_ICONS 里没有定义' % _n52)
if "[data-sf]" not in _sf_js or "setAttribute('viewBox','0 0 24 22')" not in _sf_js:
    _p52_bad.append("icons.js 没有按 24×22 视口渲染 [data-sf]")
if not re.search(r"\.ru-navitem \.sf-sym\{[^}]*width:24px;height:22px", _css):
    _p52_bad.append("app.css 缺 .ru-navitem .sf-sym 的 24×22 尺寸（SVG 会按默认大小撑开侧栏）")
if not re.search(r"\.ru-navitem\.active \.sf-sym\{[^}]*color:#fff", _css):
    _p52_bad.append("app.css 缺选中态图标颜色（蓝底上看不见图标）")
assert _p52_bad == [], "P3-52 回归：%s" % "；".join(_p52_bad)

print("审计守卫: 撤销表/546/PD新键/nat6矩阵/跨段组合/静态v6落盘/PPPoE-IPv6/热插拔守卫/B-2保留/C-6载波/"
      "P2-01清扫/P3-01锁标记/P3-02升级同步/P3-06三处v6/P3-03~05校验/P3-10控制字符/P3-07卸载/P3-08tmp/"
      "P3-12结构兜底/P3-13stage清理/P3-14servers预建/P3-16图标兜底/P3-17DNS回退/P3-18前缀钩子/"
      "P3-19DNS按MAC分流/P3-20发布包含规/P3-21dnsmasq绑定/P3-22前缀后重启dnsmasq/P3-23测试分层/P3-24无eval/"
      "P3-25字段安全/P3-26下载加固/P3-27shellcheck/P3-28陈旧回收/P3-29看门狗事件化/P3-30全脚本set-u/P3-31发布签名/"
      "P3-32安装glob/P3-34单元硬化/P3-35结构化日志/P3-36sudoers生成/P3-37PWA独立窗口/"
      "P3-38iOS不放大+启动兜底/P3-39静态IP设备进列表/P3-40窄屏版本号/"
      "P3-41本机DNS走sing-box/P3-42出口质量探测装配/P3-43调试模式约束/P3-44面板不读root-only配置/"
      "P3-45~48/P3-49前缀后重建radv/P3-50radv看门狗+raw探针/P3-51品牌位图标+文字/P3-52侧栏SF Symbols 全部通过")
