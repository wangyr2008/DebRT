"""产物行为测试：断言 netgen 生成的**文件内容**，而不是源码长什么样。

这些断言在重构（改结构、改语言、改文件划分）后应当依然成立，
只要生成出来的配置语义没变。
"""
import json
import os
import re
import tempfile
import unittest

import support


class TestPPPoENetwork(unittest.TestCase):
    """25-ppp0.network 的语义（真机踩过两个坑）。"""

    @classmethod
    def setUpClass(cls):
        cls.ng = support.load_netgen()
        cls.cfg = support.pppoe_config()
        cls.body = cls.ng.gen_ppp_network(cls.cfg)

    def test_matches_ppp0(self):
        self.assertIn("Name=ppp0", self.body)

    def test_ipv6_client_enabled(self):
        # 只写 DHCPPrefixDelegation=yes 不会拉起 DHCPv6 客户端（真机 546/547 为零）
        self.assertIn("DHCP=ipv6", self.body)
        self.assertIn("DHCPPrefixDelegation=yes", self.body)
        self.assertIn("WithoutRA=solicit", self.body)

    def test_keep_configuration(self):
        # 缺这条时 networkd 重配 link 会删掉 pppd 的 IPv4 → WAN 断网（真机实测）
        self.assertIn("KeepConfiguration=yes", self.body)

    def test_default_route_without_scope(self):
        # 运营商不发 RA、DHCPv6 不带默认路由，必须自己建
        self.assertIn("Destination=::/0", self.body)
        # IPv6 路由没有 scope 概念，写了 networkd 会忽略并每次开机刷警告
        self.assertNotIn("Scope=", self.body)


class TestPppdPeer(unittest.TestCase):
    """peers/dert 的 MTU。

    1492 是 PPPoE 理论上限，但 RA 宣告 1500 + v6 的 MSS 钳制失效，会让每个
    新连接都先吃一次 PTB（真机 2026-11-13：PTB 20 秒 +5，改后 30 秒 +0）。
    """

    def setUp(self):
        self.ng = support.load_netgen()

    def test_mtu_matches_pppoe_constant(self):
        body = self.ng.gen_pppd(support.pppoe_config(), "pw")
        self.assertIn("mtu %d" % self.ng.PPPOE_MTU, body)
        self.assertIn("mru %d" % self.ng.PPPOE_MTU, body)

    def test_mtu_is_1492(self):
        # PPPoE 上限是 1500 − 8 = 1492，标准值就是 1492。
        # v0.1.105 曾用 1480（理由是「减少 QUIC 的 PTB」），但那个论证不成立：
        # 客户端是 1500 MTU，QUIC 按 1500 发，1480 和 1492 都会超，PTB 一样触发。
        # v0.1.137 改回 1492。
        self.assertEqual(self.ng.PPPOE_MTU, 1492)


class TestLANNetwork(unittest.TestCase):

    def setUp(self):
        self.ng = support.load_netgen()

    def test_forwarding_on(self):
        body = self.ng.gen_lan_network(support.pppoe_config())
        # RT-21：IPForward= 在 systemd 256 起弃用（每次加载打警告），拆成两个键
        self.assertNotIn("IPForward=", body)
        self.assertIn("IPv4Forwarding=yes", body)
        self.assertIn("IPv6Forwarding=yes", body)
        self.assertIn("Address=192.168.10.1/24", body)

    def test_survives_carrier_loss(self):
        """RT-13：LAN 口全都没载波时不能把地址撤掉。

        只插 WAN 线开机、或唯一的 AP 重启时，br-lan 会短暂无载波。默认行为是
        撤掉地址——那期间 dnsmasq 没有可监听的 LAN 地址，dns-split-prepare
        读不到 LAN IP 会回退成写死的 192.168.10.1（改过 LAN IP 就写错）。
        """
        body = self.ng.gen_lan_network(support.pppoe_config())
        self.assertIn("ConfigureWithoutCarrier=yes", body)
        self.assertIn("IgnoreCarrierLoss=yes", body)

    def test_ipv6_on(self):
        body = self.ng.gen_lan_network(support.pppoe_config())
        self.assertIn("DHCPPrefixDelegation=yes", body)
        self.assertIn("IPv6SendRA=yes", body)

    def test_ipv6_off(self):
        cfg = support.pppoe_config()
        cfg["ipv6"]["enabled"] = False
        body = self.ng.gen_lan_network(cfg)
        self.assertNotIn("IPv6SendRA=yes", body)
        self.assertNotIn("DHCPPrefixDelegation=yes", body)
        self.assertNotIn("SubnetId", body)

    def test_subnet_id_default_and_override(self):
        """默认 1（子网 0 被 WAN 占着），允许 0–15 覆盖，非法值退回 1。

        与 status.py 的 pd_too_small 判断必须用同一个默认值，否则
        「生成物说子网 1、告警按子网 0 判」会给出相反的结论。
        """
        self.assertIn("SubnetId=1", self.ng.gen_lan_network(support.pppoe_config()))
        for val, want in ((3, "SubnetId=3"), (0, "SubnetId=0"),
                          ("x", "SubnetId=1"), (99, "SubnetId=1")):
            cfg = support.pppoe_config()
            cfg["ipv6"]["subnet_id"] = val
            self.assertIn(want, self.ng.gen_lan_network(cfg), repr(val))

    def test_pd_subnet_id_avoids_wan_prefix(self):
        """LAN 必须从 PD 里取**第二个** /64，避开 WAN 自己的地址。

        运营商委派的 PD 常常是 /60，而 WAN 的 IA_NA 地址就落在 PD 的第一个
        /64 里。networkd 默认（SubnetId=auto）把第一个 /64 分给 LAN，于是
        WAN 与 LAN 同前缀：路由表两条相同的 /64，选路优先 ppp0，发往 LAN
        客户端的包全被送进 WAN（真机 2026-11-14 08:39：ppp0 与 br-lan 都是
        ...:1fe0::/64，`ip -6 route get <客户端>` 返回 dev ppp0，LAN 的 v6 全断）。
        """
        body = self.ng.gen_lan_network(support.pppoe_config())
        self.assertIn("[DHCPPrefixDelegation]", body)
        self.assertIn("UplinkInterface=ppp0", body)
        self.assertIn("SubnetId=1", body)
        # 段必须独立：不能把 IPv6SendRA=yes 之类吞进 [DHCPPrefixDelegation]
        seg = body.split("[DHCPPrefixDelegation]", 1)[1]
        self.assertNotIn("IPv6SendRA=yes", seg)

    def test_pd_uplink_follows_wan_mode(self):
        cfg = support.pppoe_config()
        cfg["wan"]["mode"] = "dhcp"
        body = self.ng.gen_lan_network(cfg)
        wan = next(p["name"] for p in cfg["ports"] if p.get("wan"))
        self.assertIn("UplinkInterface=%s" % wan, body)

    def test_ra_lifetime_outlasts_interval(self):
        """RA 的寿命必须远大于发送间隔。

        真机 2026-11-13：寿命 600 秒、间隔上限也是 600 秒，15:41 发过一条之后
        15:51 全屋 v6 突然断（默认路由到期，下一条 RA 恰好还没到），
        断开 Wi-Fi 重连才恢复——因为 RS 会立刻触发一次 RA。

        注意：**不能配 `MaxRtrAdvIntervalSec`**——它不是 networkd 支持的键，
        写了会被静默忽略（真机日志 "Unknown key ... ignoring"，v0.1.105 起
        一直无效）。实际间隔是 RFC 4861 默认的 200–600 秒，所以寿命取 1800
        是安全的（≥ 3 倍上限）。
        """
        body = self.ng.gen_lan_network(support.pppoe_config())
        self.assertNotIn("MaxRtrAdvIntervalSec", body,
                         "networkd 不支持这个键，写了只会误导")
        life = int(re.search(r"RouterLifetimeSec=(\d+)", body).group(1))
        self.assertGreaterEqual(life, 1800,
                                "RA 寿命必须 ≥ 3 倍默认间隔上限（600s）")

    def test_ipv6_mtu_matches_pppoe(self):
        """br-lan 的 v6 MTU 要与 ppp0 对齐。

        注意它**不会**进 RA 的 MTU 选项（抓包验证：RA 长度 80，有选项会是 88），
        只影响本机转发和 PTB 里报的值。RA 照常发送——早前"设了它就不发 RA"
        是抓包工具不可用导致的误判。
        """
        body = self.ng.gen_lan_network(support.pppoe_config())
        self.assertIn("IPv6MTUBytes=%d" % self.ng.PPPOE_MTU, body)


class TestDnsmasq(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.ng = support.load_netgen()
        cls.body = cls.ng.gen_dnsmasq(support.pppoe_config())

    def test_bind_dynamic_not_interfaces(self):
        # bind-interfaces 只在启动瞬间静态绑定，PD 委派的 GUA 上 53 永远不监听
        # （真机 6281 个包 connection refused）
        self.assertIn("bind-dynamic", self.body)
        self.assertNotIn("bind-interfaces", self.body)

    def test_upstream_from_runtime_file(self):
        # 上游由钩子写 /run/dert-dns/upstream.conf，配置里不能写死
        self.assertIn("no-resolv", self.body)
        self.assertIn("servers-file=/run/dert-dns/upstream.conf", self.body)

    def test_lan_interfaces(self):
        self.assertIn("interface=br-lan", self.body)
        self.assertIn("interface=lo", self.body)

    def test_dhcp_range(self):
        self.assertIn("dhcp-range=192.168.10.100,192.168.10.200", self.body)

    def test_local_domain(self):
        self.assertIn("domain=lan", self.body)
        self.assertIn("local=/lan/", self.body)


class TestNftBase(unittest.TestCase):

    def setUp(self):
        self.ng = support.load_netgen()
        self.body = self.ng.gen_nft(support.pppoe_config())

    def test_table_and_hooks(self):
        for chain in ("input", "forward", "dstnat", "srcnat"):
            self.assertIn(f"chain {chain}", self.body)

    def test_wan_input_dropped(self):
        # 默认 wan_input_drop=true：WAN 侧一律丢弃（LAN 侧由 policy accept 放行）
        self.assertIn("chain wan_in", self.body)
        self.assertIn("drop", self.body)

    def test_dns_bypass_marks_default_is_legacy(self):
        # 干净环境（无 ip rule / 无 config / 无 sing-box）落 LEGACY。
        # 1.14.7 的 sing-tun e2a9a87 把默认值从 0x04000000 系列退回 0x2023/0x2024，
        # 所以「新版本 = 高位」不成立；默认猜低位，因为当前稳定版就是低位。
        self.assertIn("chain dns_bypass", self.body)
        self.assertIn("meta mark set 0x00002024", self.body)

    def test_dns_bypass_marks_legacy_explicit(self):
        # ≤1.14.4 的旧 OutputMark：显式传 legacy 时产物打旧值——两套 sing-box 都要能用
        body = self.ng.gen_nft(support.pppoe_config(), marks=self.ng.MARKS_LEGACY)
        self.assertIn("meta mark set 0x00002024", body)

    def test_marks_for_version(self):
        # 高位**只属于** 1.14.5/1.14.6。1.14.7 已回退（真机 2026-12-03 判反过），
        # 1.15 未知——未知一律 LEGACY，因为当前稳定版与 ≤1.14.4 都是这一套。
        ng = self.ng
        self.assertEqual(ng.marks_for_version((1, 14, 4)), ng.MARKS_LEGACY)
        self.assertEqual(ng.marks_for_version((1, 14, 5)), ng.MARKS_HIGH)
        self.assertEqual(ng.marks_for_version((1, 14, 6)), ng.MARKS_HIGH)
        self.assertEqual(ng.marks_for_version((1, 14, 7)), ng.MARKS_LEGACY)
        self.assertEqual(ng.marks_for_version((1, 15, 0)), ng.MARKS_LEGACY)
        self.assertEqual(ng.marks_for_version(None), ng.MARKS_LEGACY)

    def test_parse_marks_from_config(self):
        # sub-store 若显式写死 auto_redirect_*_mark，它比版本判代更硬
        ng = self.ng
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "config.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"inbounds": [{"type": "tun",
                                         "auto_redirect_input_mark": "0x2023",
                                         "auto_redirect_output_mark": "0x2024"}]}, f)
            self.assertEqual(ng.parse_marks_from_config(p),
                             ("0x00002023", "0x00002024"))
            # 默认模板没写这两个键 → None，继续往下兜
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"inbounds": [{"type": "tun"}]}, f)
            self.assertIsNone(ng.parse_marks_from_config(p))
            # 文件不存在 / 坏 JSON → None，不抛
            self.assertIsNone(ng.parse_marks_from_config(os.path.join(td, "nope.json")))

    def test_observed_marks_roundtrip(self):
        # 持久化的是「这个二进制上次装出来的值」——开机时 sing-box 还没起来，
        # 就靠它，而不是靠版本表猜。
        ng = self.ng
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "marks.json")
            self.assertTrue(ng.save_observed_marks(ng.MARKS_LEGACY, "iprule",
                                                   (1, 14, 7), path=p))
            marks, meta = ng.load_observed_marks(p)
            self.assertEqual(marks, ng.MARKS_LEGACY)
            self.assertEqual(meta["source"], "iprule")
            self.assertEqual(meta["singbox"], "1.14.7")
            # 坏文件 → (None, None)：调用方继续往下兜，不崩
            with open(p, "w", encoding="utf-8") as f:
                f.write("{")
            self.assertEqual(ng.load_observed_marks(p), (None, None))

    def test_detect_prefers_observed_when_not_running(self):
        # 没有活 ip rule、config 也没写时，用上次观测到的值（而不是版本表）
        ng = self.ng
        with tempfile.TemporaryDirectory() as td:
            state = os.path.join(td, "marks.json")
            ng.save_observed_marks(ng.MARKS_HIGH, "iprule", (1, 14, 6), path=state)
            saved = (ng.MARKS_STATE, ng.SINGBOX_CONFIG, ng._MARKS_CACHE)
            ng.MARKS_STATE = state
            ng.SINGBOX_CONFIG = os.path.join(td, "absent.json")
            ng._MARKS_CACHE = None
            try:
                self.assertEqual(ng.detect_singbox_marks(), ng.MARKS_HIGH)
            finally:
                ng.MARKS_STATE, ng.SINGBOX_CONFIG, ng._MARKS_CACHE = saved

    def test_detect_skips_version_probe_when_observed_unchanged(self):
        """ip rule 命中且观测记录未变时，不再额外 fork 一次 `sing-box version`。"""
        ng = self.ng

        class _R:
            stdout = ("9000:\tfrom all fwmark 0x8000000/0x1c000000 goto 9002\n"
                      "9001:\tfrom all fwmark 0x4000000 lookup 2022\n")

        with tempfile.TemporaryDirectory() as td:
            state = os.path.join(td, "marks.json")
            ng.save_observed_marks(ng.MARKS_HIGH, "iprule", (1, 14, 6), path=state)
            saved = (ng.MARKS_STATE, ng.SINGBOX_CONFIG, ng._MARKS_CACHE,
                     ng._singbox_version_tuple, ng.subprocess.run)
            calls = []
            ng.MARKS_STATE = state
            ng.SINGBOX_CONFIG = os.path.join(td, "absent.json")
            ng._MARKS_CACHE = None
            ng._singbox_version_tuple = lambda: calls.append(1) or (1, 14, 6)
            ng.subprocess.run = lambda *a, **k: _R()
            try:
                self.assertEqual(ng.detect_singbox_marks(), ng.MARKS_HIGH)
                self.assertEqual(calls, [], "观测值未变时不该再探测 sing-box 版本")
            finally:
                (ng.MARKS_STATE, ng.SINGBOX_CONFIG, ng._MARKS_CACHE,
                 ng._singbox_version_tuple, ng.subprocess.run) = saved

    def test_detect_records_when_marks_changed(self):
        """观测值变了（换了 sing-box 版本）→ 重新探测版本并落盘。"""
        ng = self.ng

        class _R:
            stdout = ("9000:\tfrom all fwmark 0x8000000/0x1c000000 goto 9002\n"
                      "9001:\tfrom all fwmark 0x4000000 lookup 2022\n")

        with tempfile.TemporaryDirectory() as td:
            state = os.path.join(td, "marks.json")
            ng.save_observed_marks(ng.MARKS_LEGACY, "iprule", (1, 14, 4), path=state)
            saved = (ng.MARKS_STATE, ng.SINGBOX_CONFIG, ng._MARKS_CACHE,
                     ng._singbox_version_tuple, ng.subprocess.run)
            calls = []
            ng.MARKS_STATE = state
            ng.SINGBOX_CONFIG = os.path.join(td, "absent.json")
            ng._MARKS_CACHE = None
            ng._singbox_version_tuple = lambda: calls.append(1) or (1, 14, 6)
            ng.subprocess.run = lambda *a, **k: _R()
            try:
                self.assertEqual(ng.detect_singbox_marks(), ng.MARKS_HIGH)
                self.assertEqual(calls, [1])
                marks, meta = ng.load_observed_marks(state)
                self.assertEqual(marks, ng.MARKS_HIGH)
                self.assertEqual(meta["singbox"], "1.14.6")
            finally:
                (ng.MARKS_STATE, ng.SINGBOX_CONFIG, ng._MARKS_CACHE,
                 ng._singbox_version_tuple, ng.subprocess.run) = saved

    def test_parse_marks_from_iprules(self):
        # 运行中 sing-box 的绝对真值就在 auto_route 的 ip rule 里（两套方案同构）
        new_rules = ("9000:\tfrom all fwmark 0x8000000/0x1c000000 goto 9002\n"
                     "9001:\tfrom all fwmark 0x4000000 lookup 2022\n")
        self.assertEqual(self.ng.parse_marks_from_iprules(new_rules),
                         ("0x04000000", "0x08000000"))
        legacy_rules = ("9000:\tfrom all fwmark 0x2024 goto 9002\n"
                        "9001:\tfrom all fwmark 0x2023 lookup 2022\n")
        self.assertEqual(self.ng.parse_marks_from_iprules(legacy_rules),
                         ("0x00002023", "0x00002024"))
        # 无 sing-box 规则（没跑/没装 auto_route）→ None，调用方走兜底而不是猜
        self.assertIsNone(
            self.ng.parse_marks_from_iprules("32766:\tfrom all lookup main\n"))
        # 伪装行：有 9000 编号但不是 goto 9002 也不算
        self.assertIsNone(
            self.ng.parse_marks_from_iprules("9000:\tfrom all fwmark 0x1 lookup 1\n"))

    def test_dns_hijack_default_on(self):
        """dns_hijack 缺省时，dstnat 链开头有局域网 DNS 劫持（审计 §3）。

        非白名单设备手动设 8.8.8.8 也要经过 dnsmasq；放在 dert_base 是为了
        sing-box 停了也生效（v0.1.140）。
        """
        self.assertIn("fib daddr type != local", self.body)
        self.assertIn("th dport 53 counter redirect to :53", self.body)

    def test_dns_hijack_off(self):
        cfg = support.pppoe_config()
        cfg["firewall"] = {"dns_hijack": False}
        body = self.ng.gen_nft(cfg)
        self.assertNotIn("fib daddr type != local", body)

    def test_forward_mss_clamp(self):
        self.assertIn("chain forward_mss", self.body)
        # v4 和 v6 都用 rt mtu（v0.1.137 起）。早期 v6 硬编码 1420 的理由是
        # 「rt mtu 在 v6 下压不住客户端的 1440」——真机复测已不成立：
        # 客户端 SYN 1440 → ppp0 出口 1432（MTU 1492）。统一用 rt mtu 后，
        # MTU 一变 MSS 自动跟随，不用再同步改常量。
        self.assertIn("meta nfproto ipv4 oifname $WAN_IFS tcp flags syn "
                      "tcp option maxseg size set rt mtu", self.body)
        self.assertIn("meta nfproto ipv6 oifname $WAN_IFS tcp flags syn "
                      "tcp option maxseg size set rt mtu", self.body)
        # 不允许再出现硬编码的 MSS 数值（1420 / 1432 之类）
        self.assertNotIn("maxseg size set 1", self.body)

    def test_rejects_retired_v6_source(self):
        """RFC 7084 L-14：用已失效前缀作源地址的转发包要回 ICMPv6 不可达。

        只有 L-13（废弃旧前缀）不够——客户端可以一直装作没看见，继续拿旧地址
        发包，而包到上游就被丢。L-14 让它立刻失败并重新选源。
        """
        self.assertIn("set retired_v6", self.body)
        self.assertIn("ip6 saddr @retired_v6 reject with icmpx type no-route", self.body)
        # 必须排在 established 之前：否则旧源地址上的既有连接会被 conntrack 放行，
        # 永远收不到这条纠正。（input 链里也有同样的 accept，所以要截取 forward 段比较）
        fwd = self.body.split("chain forward {", 1)[1]
        self.assertLess(fwd.index("@retired_v6 reject"),
                        fwd.index("ct state established,related accept"))

    def test_port_forward_dnat(self):
        cfg = support.pppoe_config()
        cfg["firewall"]["portfw"] = [
            {"name": "web", "proto": "tcp", "wport": "8080",
             "ip": "192.168.10.50", "lport": "80", "enabled": True}
        ]
        body = self.ng.gen_nft(cfg)
        self.assertIn("192.168.10.50", body)


class TestPortNetworks(unittest.TestCase):
    """端口角色 → 生成的 30-*.network（真机上曾因残留文件差点把 WAN 口塞进桥）。"""

    def setUp(self):
        self.ng = support.load_netgen()

    def test_wan_port_has_no_bridge_file(self):
        cfg = support.pppoe_config()
        pairs = dict(self.ng.gen_port_networks(cfg))
        # WAN 口由 10-wan.network 管理，绝不能生成 Bridge=br-lan 的 30- 文件
        self.assertNotIn("etc/systemd/network/30-enp4s0.network", pairs)

    def test_lan_ports_join_bridge(self):
        cfg = support.pppoe_config()
        pairs = dict(self.ng.gen_port_networks(cfg))
        for iface in ("enp1s0", "enp2s0"):
            key = f"etc/systemd/network/30-{iface}.network"
            self.assertIn(key, pairs)
            self.assertIn("Bridge=br-lan", pairs[key])

    def test_unused_port_disabled(self):
        cfg = support.pppoe_config()
        cfg["ports"] = [{"name": "enp3s0", "wan": False, "lan": False}]
        pairs = dict(self.ng.gen_port_networks(cfg))
        body = pairs["etc/systemd/network/30-enp3s0.network"]
        self.assertIn("LinkLocalAddressing=no", body)
        self.assertNotIn("Bridge=br-lan", body)


class TestFullPipeline(unittest.TestCase):
    """走真实 main() 入口，验证 manifest 契约（面板与部署都依赖它）。"""

    @classmethod
    def setUpClass(cls):
        cls.man = support.run_netgen_full(support.pppoe_config())

    def test_ok(self):
        self.assertTrue(self.man.get("ok"))

    def test_paths_are_relative_and_safe(self):
        for f in self.man["files"]:
            p = f["path"]
            self.assertFalse(p.startswith("/"), f"路径必须相对：{p}")
            self.assertNotIn("..", p, f"路径不能穿越：{p}")

    def test_every_file_has_content_and_mode(self):
        for f in self.man["files"]:
            self.assertTrue(f["content_b64"], f"空内容：{f['path']}")
            self.assertIsInstance(f["mode"], int)
            self.assertGreater(f["mode"], 0)

    def test_expected_artifacts_present(self):
        paths = {f["path"] for f in self.man["files"]}
        for need in (
            "etc/systemd/network/10-wan.network",
            "etc/systemd/network/20-lan.netdev",
            "etc/systemd/network/20-lan.network",
            "etc/systemd/network/25-ppp0.network",
            "etc/dnsmasq.d/dert.conf",
            "etc/nftables.d/dert-base.nft",
        ):
            self.assertIn(need, paths)

    def test_change_hints(self):
        # v0.1.70 删掉了 `restart` 字段：它与 dert-priv 里 plan_for_section 的
        # 语义重复，且全仓库无消费者（旧断言在这里跟着一起删）
        self.assertTrue(self.man.get("pppoe"), "PPPoE 模式应提示需要重启拨号")
        self.assertTrue(self.man.get("networkd"), "生成物含 networkd 配置，应提示重载")

    def test_no_wan_network_for_pppoe(self):
        # PPPoE 下 10-wan.network 应把物理 WAN 口配成"什么都不做"
        text = support.manifest_text(self.man)["etc/systemd/network/10-wan.network"]
        self.assertIn("DHCP=no", text)
        self.assertIn("ConfigureWithoutCarrier=yes", text)


class TestNftNatRules(unittest.TestCase):
    """srcnat 链里的两条伪装规则。

    审计 RT-04：`oifname $LAN_BR ct status dnat masquerade` 这条本意是 hairpin，
    但从 WAN 进来、被 DNAT 到 LAN 的端口转发连接出接口同样是 br-lan、
    ct status dnat 同样为真——于是公网访问的来源 IP 全变成路由器 LAN 地址，
    服务端日志 / fail2ban / 按来源 IP 的访问控制全部失效。
    """

    def setUp(self):
        self.ng = support.load_netgen()
        self.body = self.ng.gen_nft(support.pppoe_config())

    def _srcnat(self):
        i = self.body.index("chain srcnat")
        return self.body[i:self.body.index("\n  }", i)]

    def test_hairpin_excludes_wan_ingress(self):
        seg = [l for l in self._srcnat().splitlines() if "ct status dnat masquerade" in l]
        self.assertEqual(len(seg), 1)
        self.assertIn("iifname != $WAN_IFS", seg[0],
                      "hairpin 伪装必须排除从 WAN 进来的连接，否则端口转发看不到真实来源 IP")

    def test_lan_to_wan_nat_intact(self):
        self.assertIn("ip saddr $LAN_NET oifname $WAN_IFS masquerade", self._srcnat())

    def _input(self):
        i = self.body.index("chain input")
        return self.body[i:self.body.index("\n  }", i)]

    def test_lan_proxy_port_blocked_by_default(self):
        """审计 §5.2：mixed 入站在 7890 上没有认证。

        白名单设备走透明代理（tun + redirect），不需要这个端口；开着等于给
        局域网里任何设备（访客、被入侵的 IoT）一个开放代理。
        """
        seg = self._input()
        self.assertIn("iifname $LAN_BR tcp dport 7890 drop", seg)
        self.assertIn("iifname $LAN_BR udp dport 7890 drop", seg)

    def test_lan_proxy_port_openable(self):
        cfg = support.pppoe_config()
        cfg.setdefault("firewall", {})["allow_lan_proxy"] = True
        body = self.ng.gen_nft(cfg)
        self.assertNotIn("dport 7890 drop", body, "显式打开后不能再丢")


if __name__ == "__main__":
    unittest.main()
