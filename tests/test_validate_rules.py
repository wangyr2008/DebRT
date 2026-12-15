"""校验规则行为测试：断言「输入 → 拒绝码」，不断言源码。

覆盖两类：
  · CLI 级（raw 输入经 norm_* 规范化）—— 用 run_validate 走真实入口
  · 跨段级（已规范化结果）—— 直接调 cross_validate
"""
import unittest

import support

V6_OFF = {"enabled": False, "mode": "native", "dns_mode": "auto", "dns": []}
V6_NATIVE = {"enabled": True, "mode": "native", "dns_mode": "auto", "dns": []}
V6_NAT6 = {"enabled": True, "mode": "nat6", "dns_mode": "auto", "dns": []}
V6_STATIC = {"enabled": True, "mode": "static", "dns_mode": "auto", "dns": [],
             "addr": "2001:db8:1::2/64", "gw": "2001:db8:1::1"}


class TestCrossValidate(unittest.TestCase):
    """组合合法性：上网方式 × IPv6 模式。"""

    def test_native_requires_non_static_wan(self):
        self.assertEqual(
            support.cross_error("ipv6", V6_NATIVE, {"wan": {"mode": "static"}}),
            "V6_NATIVE_STATIC_WAN")

    def test_nat6_rejected_on_static_wan(self):
        self.assertEqual(
            support.cross_error("ipv6", V6_NAT6, {"wan": {"mode": "static"}}),
            "V6_NAT6_STATIC_UNSUPPORTED")

    def test_static_ipv6_rejected_on_pppoe(self):
        self.assertEqual(
            support.cross_error("ipv6", V6_STATIC, {"wan": {"mode": "pppoe"}}),
            "V6_STATIC_PPPPOE_UNSUPPORTED")

    def test_switching_to_pppoe_blocked_by_static_ipv6(self):
        self.assertEqual(
            support.cross_error("wan", {"mode": "pppoe"}, {"wan": {}, "ipv6": V6_STATIC}),
            "V6_STATIC_PPPPOE_UNSUPPORTED")

    def test_valid_combo_passes(self):
        self.assertIsNone(
            support.cross_error("ipv6", V6_NATIVE, {"wan": {"mode": "pppoe"}}))
        self.assertIsNone(
            support.cross_error("wan", {"mode": "pppoe"}, {"wan": {}, "ipv6": V6_NATIVE}))


class TestLANRules(unittest.TestCase):

    def test_network_address_rejected(self):
        rc, err = support.run_validate("lan", {"ip": "192.168.10.0", "mask": "255.255.255.0"})
        self.assertNotEqual(rc, 0)
        self.assertEqual(err.get("code"), "LAN_IP_BAD")

    def test_broadcast_address_rejected(self):
        rc, err = support.run_validate("lan", {"ip": "192.168.10.255", "mask": "255.255.255.0"})
        self.assertNotEqual(rc, 0)
        self.assertEqual(err.get("code"), "LAN_IP_BAD")

    def test_non_24_mask_rejected(self):
        rc, err = support.run_validate("lan", {"ip": "192.168.10.1", "mask": "255.255.255.192"})
        self.assertNotEqual(rc, 0)
        self.assertIn(err.get("code"), ("LAN_MASK_BAD", "LAN_MASK_TOO_WIDE"))

    def test_valid_lan_accepted(self):
        rc, err = support.run_validate("lan", {"ip": "192.168.10.1", "mask": "255.255.255.0"})
        self.assertEqual(rc, 0, f"合法 LAN 被拒：{err}")

    def test_loopback_and_link_local_rejected(self):
        """审计 RT-17：Python 的 is_private 对 127/8 与 169.254/16 也返回 True，
        这两类地址以前都能保存成功——保存后整机不可达。"""
        for ip in ("127.0.0.1", "169.254.1.1"):
            rc, err = support.run_validate("lan", {"ip": ip, "mask": "255.255.255.0"})
            self.assertNotEqual(rc, 0, f"{ip} 应被拒")
            self.assertEqual(err.get("code"), "LAN_IP_BAD", ip)


class TestFirewallRules(unittest.TestCase):
    """审计 RT-16：外部是端口范围、内部写了别的端口时，会整段转到同一个端口。"""

    def _fw(self, wport, lport):
        return support.run_validate("firewall", {
            "enabled": True,
            "portfw": [{"enabled": True, "name": "web", "wport": wport,
                        "lport": lport, "ip": "192.168.10.50", "proto": "tcp"}]})

    def test_range_with_mismatched_inner_port_rejected(self):
        rc, err = self._fw("8000-8010", "80")
        self.assertNotEqual(rc, 0)
        self.assertEqual(err.get("code"), "FW_PORT_BAD")

    def test_range_with_matching_inner_port_accepted(self):
        rc, err = self._fw("8000-8010", "8000")
        self.assertEqual(rc, 0, f"合法范围转发被拒：{err}")

    def test_single_port_remap_still_allowed(self):
        rc, err = self._fw("8080", "80")
        self.assertEqual(rc, 0, f"单端口重映射被拒：{err}")


class TestAllowLanProxy(unittest.TestCase):
    """面板防火墙表单没有 allow_lan_proxy，保存时必须保留原值。"""

    def test_preserved_when_absent(self):
        rc, out = support.run_validate("firewall", {"wan_input_drop": True, "portfw": []},
                                       current={"firewall": {"allow_lan_proxy": True}})
        self.assertEqual(rc, 0, out)
        self.assertTrue(out["data"].get("allow_lan_proxy"),
                        "保存防火墙设置把 allow_lan_proxy 静默关回去了")

    def test_default_false(self):
        rc, out = support.run_validate("firewall", {"wan_input_drop": True, "portfw": []})
        self.assertEqual(rc, 0, out)
        self.assertFalse(out["data"].get("allow_lan_proxy"))


class TestStaticBinding(unittest.TestCase):
    """静态绑定必须落在 LAN 子网内且不能占用路由器 LAN IP（此前只在 netgen 拦）。"""

    CUR = {"lan": {"ip": "192.168.10.1", "mask": "255.255.255.0"},
           "wan": {"mode": "dhcp"},
           "ipv6": {"enabled": False, "mode": "native"}}

    def test_outside_lan_subnet_rejected(self):
        rc, out = support.run_validate("static", {"list": [
            {"name": "nas", "ip": "192.168.20.5", "mac": "AA:BB:CC:DD:EE:FF"}]},
            self.CUR)
        self.assertEqual(rc, 1)
        self.assertEqual(out["code"], "STATIC_NOT_IN_LAN")

    def test_router_lan_ip_rejected(self):
        rc, out = support.run_validate("static", {"list": [
            {"name": "nas", "ip": "192.168.10.1", "mac": "AA:BB:CC:DD:EE:FF"}]},
            self.CUR)
        self.assertEqual(rc, 1)
        self.assertEqual(out["code"], "STATIC_NOT_IN_LAN")

    def test_in_lan_subnet_accepted(self):
        rc, out = support.run_validate("static", {"list": [
            {"name": "nas", "ip": "192.168.10.50", "mac": "aa:bb:cc:dd:ee:ff"}]},
            self.CUR)
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["data"][0]["mac"], "AA:BB:CC:DD:EE:FF")


class TestWanLanOverlap(unittest.TestCase):
    """审计 RT-17：静态 WAN 与 LAN 同网段 → 路由冲突、整机不通。"""

    CUR = {"lan": {"ip": "192.168.10.1", "mask": "255.255.255.0"},
           "wan": {"mode": "static"}}

    def test_overlap_rejected(self):
        got = support.cross_error("wan", {
            "mode": "static", "ip": "192.168.10.5", "mask": "255.255.255.0",
            "gw": "192.168.10.1", "dns_mode": "manual", "dns": ["223.5.5.5"]}, self.CUR)
        self.assertEqual(got, "WAN_LAN_OVERLAP")

    def test_no_overlap_accepted(self):
        got = support.cross_error("wan", {
            "mode": "static", "ip": "100.64.1.5", "mask": "255.255.255.0",
            "gw": "100.64.1.1", "dns_mode": "manual", "dns": ["223.5.5.5"]}, self.CUR)
        self.assertIsNone(got)

    # ---- 保存 LAN 段（审计 N1）----
    # 以前这里比对的是 cur 里的**旧 LAN**，本次提交的 result 完全没参与。

    def test_lan_changed_into_wan_subnet_rejected(self):
        """把 LAN 改到 WAN 所在网段必须拦住（旧代码拿旧 LAN 比对，漏报）。"""
        got = support.cross_error("lan", {"ip": "10.0.0.1", "mask": "255.255.255.0"},
                                  {"lan": {"ip": "192.168.10.1", "mask": "255.255.255.0"},
                                   "wan": {"mode": "static", "ip": "10.0.0.5",
                                           "mask": "255.255.255.0"}})
        self.assertEqual(got, "WAN_LAN_OVERLAP")

    def test_lan_changed_out_of_overlap_allowed(self):
        """存量已经重叠时，用户把 LAN 改到别的网段是唯一的脱困路径。

        旧代码用旧 LAN（仍重叠）比对，于是永远拒绝——用户没有任何办法改出来。
        """
        got = support.cross_error("lan", {"ip": "192.168.11.1", "mask": "255.255.255.0"},
                                  {"lan": {"ip": "10.0.0.1", "mask": "255.255.255.0"},
                                   "wan": {"mode": "static", "ip": "10.0.0.5",
                                           "mask": "255.255.255.0"}})
        self.assertIsNone(got)


class TestDHCPRules(unittest.TestCase):

    def test_pool_start_must_be_int(self):
        rc, err = support.run_validate("dhcp", {"enabled": True, "pool_start": "abc",
                                                "pool_end": 200, "lease": 120})
        self.assertNotEqual(rc, 0)
        self.assertEqual(err.get("code"), "DHCP_POOL_BAD")

    def test_pool_bounds(self):
        rc, err = support.run_validate("dhcp", {"enabled": True, "pool_start": 0,
                                                "pool_end": 200, "lease": 120})
        self.assertNotEqual(rc, 0)
        self.assertEqual(err.get("code"), "DHCP_POOL_BAD")

    def test_valid_pool_accepted(self):
        rc, err = support.run_validate("dhcp", {"enabled": True, "pool_start": 100,
                                                "pool_end": 200, "lease": 120})
        self.assertEqual(rc, 0, f"合法地址池被拒：{err}")


class TestWANRules(unittest.TestCase):

    def test_control_chars_in_username_rejected(self):
        rc, err = support.run_validate("wan", {"mode": "pppoe", "username": "user\nname"})
        self.assertNotEqual(rc, 0)
        self.assertEqual(err.get("code"), "WAN_USER_BAD")

    def test_static_wan_requires_dns_or_manual(self):
        rc, err = support.run_validate("wan", {
            "mode": "static", "ip": "10.10.10.2", "mask": "255.255.255.0",
            "gw": "10.10.10.1", "dns_mode": "auto", "dns": [],
        })
        self.assertNotEqual(rc, 0)
        self.assertEqual(err.get("code"), "WAN_DNS_STATIC_AUTO")

    def test_static_gateway_must_be_in_subnet(self):
        rc, err = support.run_validate("wan", {
            "mode": "static", "ip": "10.10.10.2", "mask": "255.255.255.0",
            "gw": "192.168.1.1", "dns_mode": "manual",
            "dns1": "223.5.5.5", "dns2": "119.29.29.29",
        })
        self.assertNotEqual(rc, 0)
        self.assertEqual(err.get("code"), "WAN_STATIC_BAD")


class TestIPv6Rules(unittest.TestCase):

    def test_static_addr_requires_prefix_len(self):
        rc, err = support.run_validate("ipv6", {
            "enabled": True, "mode": "static", "addr": "2001:db8:1::2",
            "gw": "2001:db8:1::1", "dns_mode": "auto", "dns": [],
        })
        self.assertNotEqual(rc, 0)
        self.assertEqual(err.get("code"), "V6_STATIC_BAD")


class TestFirewallRules(unittest.TestCase):

    def test_unknown_proto_rejected(self):
        rc, err = support.run_validate("firewall", {
            "wan_input_drop": True,
            "portfw": [{"name": "web", "proto": "sctp", "wport": "8080",
                        "ip": "192.168.10.5", "lport": "80", "enabled": True}],
        })
        self.assertNotEqual(rc, 0)
        self.assertEqual(err.get("code"), "FW_BAD")


class TestUpgradeSourceRules(unittest.TestCase):

    def test_private_host_blacklisted(self):
        v = support.load_validate()
        for host in ("127.0.0.1", "192.168.10.1", "localhost", "10.0.0.1", "::1"):
            self.assertTrue(v.url_host_blacklisted(host), f"{host} 应被拒")

    def test_public_host_allowed(self):
        v = support.load_validate()
        for host in ("github.com", "example.com", "1.1.1.1"):
            self.assertFalse(v.url_host_blacklisted(host), f"{host} 应放行")


class TestLanMigration(unittest.TestCase):
    """改 LAN 网段时旧静态绑定/端口转发不在新网段内 → 保存层直接拦。

    v0.1.166 把「静态绑定必须在 LAN 子网内」提前到 norm_static 后出现死锁：
    lan 保存先过 validate，再由 netgen 报 STATIC_NOT_IN_LAN 回滚（用户看到
    「保存失败并回滚」）；反过来先把静态绑定改到新网段又被按旧 LAN 拒绝。
    现在保存层给出 LAN_CHANGE_CONFLICT 与可操作路径。
    """

    CUR = {"lan": {"ip": "192.168.10.1", "mask": "255.255.255.0"},
           "wan": {"mode": "dhcp"},
           "static": [{"name": "nas", "ip": "192.168.10.50", "mac": "AA:BB:CC:DD:EE:FF"}],
           "firewall": {"portfw": [
               {"name": "web", "ip": "192.168.10.60", "enabled": True}]}}

    def test_lan_change_blocked_by_old_static(self):
        rc, out = support.run_validate(
            "lan", {"ip": "192.168.20.1", "mask": "255.255.255.0"}, self.CUR)
        self.assertEqual(rc, 1)
        self.assertEqual(out["code"], "LAN_CHANGE_CONFLICT")
        self.assertIn("nas", out["message"])
        self.assertIn("静态", out["hint"])

    def test_lan_change_blocked_by_old_portfw(self):
        cur = dict(self.CUR, static=[])
        rc, out = support.run_validate(
            "lan", {"ip": "192.168.20.1", "mask": "255.255.255.0"}, cur)
        self.assertEqual(rc, 1)
        self.assertEqual(out["code"], "LAN_CHANGE_CONFLICT")
        self.assertIn("web", out["message"])

    def test_lan_change_blocked_when_new_lan_ip_is_static(self):
        rc, out = support.run_validate(
            "lan", {"ip": "192.168.10.50", "mask": "255.255.255.0"}, self.CUR)
        self.assertEqual(rc, 1)
        self.assertEqual(out["code"], "LAN_CHANGE_CONFLICT")

    def test_lan_change_allowed_without_conflicts(self):
        cur = {"lan": {"ip": "192.168.10.1", "mask": "255.255.255.0"},
               "wan": {"mode": "dhcp"}, "static": [],
               "firewall": {"portfw": []}}
        rc, out = support.run_validate(
            "lan", {"ip": "192.168.20.1", "mask": "255.255.255.0"}, cur)
        self.assertEqual(rc, 0, out)


if __name__ == "__main__":
    unittest.main()


class UpgradeSignaturePolicy(unittest.TestCase):
    """require_signature 在「保存升级设置」时不能被静默清掉。

    面板表单里没有这个字段，所以用户点一次保存就会提交 {source: ...}。
    如果 norm_upgrade 不保留原值，强制验签会被悄悄关掉——这比没有开关更危险。
    """

    def test_preserved_when_form_omits_it(self):
        cur = support.base_config()
        cur["upgrade"] = {"source": "wangyr2008/DebRT", "require_signature": True}
        rc, out = support.run_validate("upgrade", {"source": "wangyr2008/DebRT"}, current=cur)
        self.assertEqual(rc, 0)
        self.assertTrue(out["data"].get("require_signature"),
                        "保存升级设置时把 require_signature 丢了")

    def test_can_be_set_explicitly(self):
        cur = support.base_config()
        cur["upgrade"] = {"source": "wangyr2008/DebRT"}
        rc, out = support.run_validate(
            "upgrade", {"source": "wangyr2008/DebRT", "require_signature": True}, current=cur)
        self.assertEqual(rc, 0)
        self.assertTrue(out["data"].get("require_signature"))

    def test_absent_stays_absent(self):
        # 从未设置过的设备：不要凭空多出这个字段（保持 config 干净）
        cur = support.base_config()
        cur["upgrade"] = {"source": "wangyr2008/DebRT"}
        rc, out = support.run_validate("upgrade", {"source": "wangyr2008/DebRT"}, current=cur)
        self.assertEqual(rc, 0)
        self.assertNotIn("require_signature", out["data"])
