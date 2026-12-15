"""`priv/routecheck.py` 的行为测试（v0.1.151）。

流量走向查询的价值全在「结论对不对」，所以这里不查源码长相，只喂输入、看输出：

  · 输入解析：URL / host:port / 裸 IPv6 / 中文域名 / 非法输入
  · 三值逻辑：真、假、**不知道**必须分清——把「不知道」当成「不匹配」会让
    结论悄悄错掉（这正是本功能最危险的失败模式）
  · 规则走查：首个命中即止、sniff 是过程不是终点、match_response 不参与主走查
  · 规则集缓存：{tag} 模板替换、下载失败保留旧文件
  · 端到端：用桩 sing-box（merge / rule-set match）跑完整 lookup

`sing-box` 用桩而不是真二进制：CI 上没有它，而这里要验的是「我们的推导」，
不是 sing-box 自己的匹配（那部分由真二进制保证）。
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

import support


def load():
    if support.PRIV not in sys.path:
        sys.path.insert(0, support.PRIV)
    import privlib  # noqa: E402
    import routecheck  # noqa: E402
    return privlib, routecheck


STUB = r'''#!/usr/bin/env python3
import json, os, shutil, sys
a = sys.argv[1:]
if a and a[0] == "merge":
    shutil.copy(os.environ["T_CFG"], a[1])
    print(a[1])
    sys.exit(0)
if len(a) >= 4 and a[0] == "rule-set" and a[1] == "match":
    path, value = a[-2], a[-1]
    try:
        db = json.load(open(os.environ["T_MATCH"], encoding="utf-8"))
    except Exception:
        db = {}
    if (db.get(os.path.basename(path)) or {}).get(value):
        print("match rules.[0]: domain_suffix=<binary>")
    sys.exit(0)
sys.exit(2)
'''


def base_config(root):
    rs = os.path.join(root, "etc", "sing-box", "rs")
    os.makedirs(rs, exist_ok=True)
    tags = ["geosite-cn", "geosite-apple@cn", "geosite-private", "geosite-google",
            "fakeipfilter-!cn", "geoip-cn", "geoip-telegram"]
    for t in tags:
        with open(os.path.join(rs, t + ".srs"), "wb") as f:
            f.write(b"SRS\x01stub")
    local = lambda t: {"type": "local", "tag": t, "path": os.path.join(rs, t + ".srs")}  # noqa: E731
    return {
        "log": {"level": "info"},
        "dns": {
            "servers": [
                {"type": "udp", "tag": "landns", "server": "127.0.0.1"},
                {"type": "https", "tag": "ali", "server": "223.5.5.5"},
                {"type": "https", "tag": "google", "server": "8.8.8.8", "detour": "🌐 Proxy"},
                {"type": "fakeip", "tag": "fakeip", "inet4_range": "198.19.0.0/16",
                 "inet6_range": "fc00::/18"},
            ],
            "rules": [
                {"domain_suffix": "lan", "server": "landns"},
                {"rule_set": ["geosite-cn", "geosite-apple@cn"], "server": "ali"},
                {"rule_set": "fakeipfilter-!cn", "server": "ali"},
                {"rule_set": "geoip-cn", "match_response": True, "server": "ali"},
                {"query_type": ["A", "AAAA"], "server": "fakeip"},
            ],
            "final": "google",
        },
        "inbounds": [{"type": "tun", "tag": "tun-in"},
                     {"type": "direct", "tag": "dns-in", "listen": "::", "listen_port": 5353}],
        "outbounds": [
            {"type": "selector", "tag": "🌐 Proxy", "outbounds": ["🇭🇰 香港节点", "⚡️ Direct"]},
            {"type": "urltest", "tag": "🇭🇰 香港节点", "outbounds": ["node-hk-01", "node-hk-02"]},
            {"type": "trojan", "tag": "node-hk-01", "server": "hk1.example.com", "server_port": 443},
            {"type": "trojan", "tag": "node-hk-02", "server": "hk2.example.com", "server_port": 443},
            {"type": "direct", "tag": "⚡️ Direct"},
            {"type": "selector", "tag": "🎯 Final", "outbounds": ["⚡️ Direct", "🌐 Proxy"]},
        ],
        "route": {
            "rules": [
                {"inbound": "dns-in", "action": "hijack-dns"},
                {"type": "logical", "mode": "and", "rules": [
                    {"port": [53, 853], "invert": True},
                    {"type": "logical", "mode": "or",
                     "rules": [{"ip_is_private": True}, {"rule_set": "geoip-cn"}]}],
                 "action": "bypass"},
                {"type": "logical", "mode": "or", "invert": True, "action": "sniff",
                 "rules": [{"domain_suffix": "push.apple.com"},
                           {"rule_set": "geoip-telegram"}]},
                {"rule_set": "geosite-private", "outbound": "⚡️ Direct"},
                {"rule_set": "geosite-google", "outbound": "🌐 Proxy"},
                {"rule_set": "geoip-cn", "outbound": "⚡️ Direct"},
            ],
            "rule_set": [local(t) for t in tags],
            "final": "🎯 Final",
        },
    }


class Base(unittest.TestCase):
    def setUp(self):
        self.P, self.R = load()
        self.td = tempfile.mkdtemp(prefix="dert-route-")
        self.addCleanup(shutil.rmtree, self.td, True)
        self.root = os.path.join(self.td, "root")
        for d in ("etc/sing-box", "var/lib/dert", "run/dert"):
            os.makedirs(os.path.join(self.root, d), exist_ok=True)
        self.cfg = base_config(self.root)

        self._saved = {
            "SB_DIR": self.R.SB_DIR, "SB_BIN": self.R.SB_BIN,
            "CACHE_DIR": self.R.CACHE_DIR, "MANIFEST": self.R.MANIFEST,
            "DNS_ADDR": self.R.DNS_ADDR,
            "VAR": self.P.VAR, "RUN": self.P.RUN,
            "dns_query": self.R.dns_query, "clash_state": self.R.clash_state,
            "_fetch": self.R._fetch,
        }
        self.R.SB_DIR = os.path.join(self.root, "etc", "sing-box")
        self.R.CACHE_DIR = os.path.join(self.root, "var", "lib", "dert", "rulesets")
        self.R.MANIFEST = os.path.join(self.R.CACHE_DIR, "manifest.json")
        self.P.VAR = os.path.join(self.root, "var", "lib", "dert")
        self.P.RUN = os.path.join(self.root, "run", "dert")

        # 桩 sing-box：merge 复制夹具，rule-set match 查表
        self.cfg_path = os.path.join(self.td, "merged.json")
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            json.dump(self.cfg, f, ensure_ascii=False)
        self.match_path = os.path.join(self.td, "match.json")
        self.set_matches({})
        stub = os.path.join(self.td, "sing-box")
        with open(stub, "w", encoding="utf-8") as f:
            f.write(STUB)
        os.chmod(stub, 0o755)
        os.environ["T_CFG"] = self.cfg_path
        os.environ["T_MATCH"] = self.match_path
        self.R.SB_BIN = stub

        # DNS / Clash API 一律桩掉：测试不碰网络
        self.R.dns_query = lambda name, qtype, timeout=0: {
            "ok": True, "qtype": qtype, "a": [], "aaaa": [], "cname": [],
            "rcode": 0, "elapsed_ms": 1}
        self.R.clash_state = lambda cfg, timeout=2: {}

    def tearDown(self):
        self.R.SB_DIR = self._saved["SB_DIR"]
        self.R.SB_BIN = self._saved["SB_BIN"]
        self.R.CACHE_DIR = self._saved["CACHE_DIR"]
        self.R.MANIFEST = self._saved["MANIFEST"]
        self.R.DNS_ADDR = self._saved["DNS_ADDR"]
        self.P.VAR = self._saved["VAR"]
        self.P.RUN = self._saved["RUN"]
        self.R.dns_query = self._saved["dns_query"]
        self.R.clash_state = self._saved["clash_state"]
        self.R._fetch = self._saved["_fetch"]
        os.environ.pop("T_CFG", None)
        os.environ.pop("T_MATCH", None)

    def set_matches(self, db):
        with open(self.match_path, "w", encoding="utf-8") as f:
            json.dump(db, f)


# ---------------------------------------------------------------------------
class TestParseTarget(Base):
    def test_url_infers_port(self):
        t = self.R.parse_target("https://www.Google.com:8443/a/b?x=1")
        self.assertEqual(t["kind"], "domain")
        self.assertEqual(t["host"], "www.google.com")     # 统一小写
        self.assertEqual(t["port"], 8443)
        self.assertEqual(t["scheme"], "https")

    def test_scheme_default_ports(self):
        self.assertEqual(self.R.parse_target("http://a.example/x")["port"], 80)
        self.assertEqual(self.R.parse_target("https://a.example")["port"], 443)
        self.assertEqual(self.R.parse_target("a.example")["port"], 443)

    def test_host_port_and_ip(self):
        self.assertEqual(self.R.parse_target("a.example:8080")["port"], 8080)
        self.assertEqual(self.R.parse_target("1.1.1.1")["kind"], "ip")
        self.assertEqual(self.R.parse_target("2606:4700::1111")["kind"], "ip")
        t = self.R.parse_target("[2606:4700::1111]:853")
        self.assertEqual((t["kind"], t["host"], t["port"]), ("ip", "2606:4700::1111", 853))

    def test_trailing_dot_and_idn(self):
        self.assertEqual(self.R.parse_target("www.google.com.")["host"], "www.google.com")
        self.assertTrue(self.R.parse_target("中文.example")["host"].startswith("xn--"))

    def test_rejects_bad_input(self):
        import contextlib
        import io
        for bad in ("", "   ", "1.2.3.0/24", "has space.com", "a.example:notaport"):
            with contextlib.redirect_stdout(io.StringIO()):   # die() 会打印 JSON
                with self.assertRaises(SystemExit):
                    self.R.parse_target(bad)


class TestConditions(Base):
    def test_ip_private_matches_singbox(self):
        f = self.R._ip_private
        self.assertTrue(f("192.168.10.5"))
        self.assertTrue(f("10.1.2.3"))
        self.assertTrue(f("172.20.1.1"))
        self.assertTrue(f("fd7a:115c:a1e0::1"))    # Tailscale ULA：COEXISTENCE.md 的实证
        self.assertFalse(f("100.64.0.1"))          # CGNAT 不算 private
        self.assertFalse(f("8.8.8.8"))
        self.assertFalse(f("198.19.0.42"))         # fakeip 段不算 private

    def test_domain_cond_label_boundary(self):
        f = self.R._domain_cond
        self.assertTrue(f("domain_suffix", "google.com", "www.google.com"))
        self.assertTrue(f("domain_suffix", ".google.com", "google.com"))
        self.assertFalse(f("domain_suffix", "google.com", "notgoogle.com"))
        self.assertTrue(f("domain", "a.example", "a.example"))
        self.assertFalse(f("domain", "a.example", "b.a.example"))
        self.assertTrue(f("domain_keyword", "goog", "www.google.com"))

    def test_port_range(self):
        f = self.R._port_range_cond
        self.assertTrue(f("1000:2000", 1500))
        self.assertTrue(f(":2000", 80))
        self.assertTrue(f("8000:", 9000))
        self.assertFalse(f("1000:2000", 2001))


class TestLogic(Base):
    def setUp(self):
        super().setUp()
        self.m = self.R.Matcher({})

    def ev(self, rule, **ctx):
        base = {"domain": "www.google.com", "ip": "1.2.3.4", "port": 443,
                "network": "tcp", "inbound": "tun-in"}
        base.update(ctx)
        return self.R.eval_rule(rule, base, self.m)

    def test_and_or_invert(self):
        self.assertIs(self.ev({"port": 443, "network": "tcp"}), True)
        self.assertIs(self.ev({"port": 443, "network": "udp"}), False)
        self.assertIs(self.ev({"port": 443, "invert": True}), False)
        self.assertIs(self.ev({"type": "logical", "mode": "or",
                               "rules": [{"port": 1}, {"port": 443}]}), True)
        self.assertIs(self.ev({"type": "logical", "mode": "and", "invert": True,
                               "rules": [{"port": 443}]}), False)

    def test_unknown_is_not_false(self):
        # 协议类条件静态判不了：必须是 None，不能当成「不匹配」
        self.assertIsNone(self.ev({"protocol": "quic"}))
        self.assertIsNone(self.ev({"type": "logical", "mode": "or",
                                   "rules": [{"port": 1}, {"protocol": "quic"}]}))
        # 但已知条件为假时，or 可以定下来
        self.assertIs(self.ev({"type": "logical", "mode": "or",
                               "rules": [{"port": 443}, {"protocol": "quic"}]}), True)
        self.assertIs(self.ev({"type": "logical", "mode": "and",
                               "rules": [{"port": 1}, {"protocol": "quic"}]}), False)

    def test_unknown_field_makes_rule_undecidable(self):
        self.assertIsNone(self.ev({"process_name": "curl"}))

    def test_rule_set_missing_file_is_unknown(self):
        self.assertIsNone(self.ev({"rule_set": "no-such-set"}))

    def test_rule_set_hit(self):
        self.set_matches({"geosite-google.srs": {"www.google.com": True}})
        m = self.R.Matcher({"geosite-google": {
            "path": os.path.join(self.R.SB_DIR, "rs", "geosite-google.srs"),
            "format": "binary"}})
        base = {"domain": "www.google.com", "ip": "1.2.3.4", "port": 443,
                "network": "tcp", "inbound": "tun-in"}
        self.assertIs(self.R.eval_rule({"rule_set": "geosite-google"}, base, m), True)
        base["domain"] = "www.baidu.com"
        self.assertIs(self.R.eval_rule({"rule_set": "geosite-google"}, base, m), False)


class TestWalk(Base):
    def setUp(self):
        super().setUp()
        self.m = self.R.Matcher({})

    def test_first_hit_wins_and_sniff_is_not_terminal(self):
        rules = [
            {"type": "logical", "mode": "or", "invert": True, "action": "sniff",
             "rules": [{"domain_suffix": "push.apple.com"}]},
            {"rule_set": "geosite-private", "outbound": "⚡️ Direct"},
            {"rule_set": "geosite-google", "outbound": "🌐 Proxy"},
            {"rule_set": "geoip-cn", "outbound": "⚡️ Direct"},
        ]
        self.set_matches({"geosite-google.srs": {"www.google.com": True}})
        m = self.R.Matcher({"geosite-google": {
            "path": os.path.join(self.R.SB_DIR, "rs", "geosite-google.srs"),
            "format": "binary"}})
        dec, steps = self.R.walk(rules, {"domain": "www.google.com", "ip": "1.2.3.4",
                                         "port": 443, "network": "tcp",
                                         "inbound": "tun-in"}, m, "route")
        self.assertEqual(dec["rule"], 2)
        self.assertEqual(dec["outbound"], "🌐 Proxy")
        self.assertEqual(steps[0]["state"], "pass")     # sniff 只记过程
        self.assertEqual(steps[-1]["state"], "hit")

    def test_dns_match_response_is_listed_not_walked(self):
        rules = [
            {"rule_set": "geoip-cn", "match_response": True, "server": "ali"},
            {"query_type": ["A", "AAAA"], "server": "fakeip"},
        ]
        dec, steps = self.R.walk(rules, {"domain": "a.example", "qtype": "A"},
                                 self.m, "dns")
        self.assertEqual(dec["server"], "fakeip")
        self.assertEqual(steps[0]["state"], "post")

    def test_no_match_returns_none(self):
        dec, steps = self.R.walk([{"rule_set": "geosite-private", "outbound": "x"}],
                                 {"domain": "a.example", "ip": "", "port": 443,
                                  "network": "tcp", "inbound": "tun-in"}, self.m, "route")
        self.assertIsNone(dec)


class TestOutbound(Base):
    def test_chain_follows_state(self):
        cfg = self.cfg
        chain = self.R.outbound_chain(cfg, "🌐 Proxy",
                                      {"🌐 Proxy": {"now": "🇭🇰 香港节点"},
                                       "🇭🇰 香港节点": {"now": "node-hk-02"}})
        self.assertEqual([n["tag"] for n in chain["chain"]],
                         ["🌐 Proxy", "🇭🇰 香港节点", "node-hk-02"])
        self.assertFalse(chain["guess"])
        self.assertEqual(self.R.classify(chain["chain"]), "proxy")

    def test_chain_guesses_without_state(self):
        chain = self.R.outbound_chain(self.cfg, "🌐 Proxy", {})
        self.assertTrue(chain["guess"])
        self.assertEqual(chain["chain"][1]["tag"], "🇭🇰 香港节点")

    def test_direct_and_missing(self):
        self.assertEqual(self.R.classify(self.R.outbound_chain(self.cfg, "⚡️ Direct", {})["chain"]),
                         "direct")
        self.assertEqual(self.R.classify(self.R.outbound_chain(self.cfg, "nope", {})["chain"]),
                         "unknown")


class TestCache(Base):
    def test_remote_url_tag_template(self):
        calls = []

        def fake_fetch(url, dest, timeout=25):
            calls.append(url)
            with open(dest, "wb") as f:
                f.write(b"SRS\x01stub")
            return "binary", 9

        self.R._fetch = fake_fetch
        reg = {"geosite-a": {"type": "remote", "url": "https://e/rs/{tag}.srs",
                             "format": "", "path": "", "rules": None},
               "geosite-b": {"type": "remote", "url": "https://e/rs/{tag}.srs",
                             "format": "", "path": "", "rules": None}}
        entries, errors = self.R.ensure_cache(reg)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(calls), ["https://e/rs/geosite-a.srs",
                                         "https://e/rs/geosite-b.srs"])
        self.assertEqual(entries["geosite-a"]["format"], "binary")

    def test_failure_keeps_previous_file(self):
        def ok_fetch(url, dest, timeout=25):
            with open(dest, "wb") as f:
                f.write(b"SRS\x01x")
            return "binary", 5

        self.R._fetch = ok_fetch
        reg = {"t": {"type": "remote", "url": "https://e/1.srs", "format": "",
                     "path": "", "rules": None}}
        self.R.ensure_cache(reg)

        def boom(url, dest, timeout=25):
            raise OSError("network down")

        self.R._fetch = boom
        entries, errors = self.R.ensure_cache(reg, force=True)
        self.assertEqual(len(errors), 1)
        self.assertTrue(entries["t"].get("stale"))
        self.assertTrue(os.path.isfile(entries["t"]["path"]))

    def test_local_missing_is_reported(self):
        reg = {"t": {"type": "local", "url": "", "format": "", "path": "/nope/x.srs",
                     "rules": None}}
        entries, errors = self.R.ensure_cache(reg)
        self.assertNotIn("t", entries)
        self.assertEqual(errors[0]["tag"], "t")

    def test_inline_unchanged_is_not_rewritten(self):
        reg = {"inline-a": {"type": "inline", "url": "", "format": "", "path": "",
                            "rules": ["domain:example.com"]}}
        entries, errors = self.R.ensure_cache(reg)
        self.assertEqual(errors, [])
        path = entries["inline-a"]["path"]
        os.utime(path, (1000000000, 1000000000))
        entries, errors = self.R.ensure_cache(reg)
        self.assertEqual(errors, [])
        self.assertEqual(int(os.stat(path).st_mtime), 1000000000,
                         "inline 规则集内容未变时不应重写")
        self.assertEqual(entries["inline-a"]["size"], os.path.getsize(path))
        # 内容变了必须重写
        reg["inline-a"]["rules"] = ["domain:example.org"]
        self.R.ensure_cache(reg)
        self.assertNotEqual(int(os.stat(path).st_mtime), 1000000000)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["rules"], ["domain:example.org"])


class TestDnsPacket(Base):
    def test_parse_a_answer(self):
        # 手搓一个响应：问题 a.example A，回答 1.2.3.4（含压缩指针）
        import struct
        q = b"\x01a\x07example\x00" + struct.pack("!HH", 1, 1)
        ans = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 60, 4) + bytes([1, 2, 3, 4])
        pkt = struct.pack("!HHHHHH", 0x1234, 0x8180, 1, 1, 0, 0) + q + ans
        res = self.R._parse_response(pkt, 0x1234)
        self.assertEqual(res["a"], ["1.2.3.4"])
        self.assertEqual(res["rcode"], 0)

    def test_fakeip_detection(self):
        ranges = self.R.fakeip_ranges(self.cfg)
        self.assertTrue(self.R.is_fakeip("198.19.0.42", ranges))
        self.assertTrue(self.R.is_fakeip("fc00::1", ranges))
        self.assertFalse(self.R.is_fakeip("8.8.8.8", ranges))


class TestLookup(Base):
    def lookup(self, target, ips=(), fake=()):
        def fake_dns(name, qtype, timeout=0):
            return {"ok": True, "qtype": qtype, "cname": [], "rcode": 0, "elapsed_ms": 1,
                    "a": list(ips) if qtype == 1 else [],
                    "aaaa": list(ips) if qtype == 28 else []}
        self.R.dns_query = fake_dns
        return self.R.lookup(target)

    def test_foreign_domain_goes_proxy(self):
        self.set_matches({"geosite-google.srs": {"www.google.com": True}})
        d = self.lookup("https://www.google.com/x", ips=["142.250.1.1"])
        self.assertEqual(d["verdict"]["kind"], "proxy")
        self.assertEqual(d["verdict"]["outbound"], "🌐 Proxy")
        self.assertEqual([n["tag"] for n in d["outbound"]["chain"]][-1], "node-hk-01")
        self.assertEqual(d["input"]["port"], 443)
        self.assertEqual(d["dns"]["tag"], "fakeip")

    def test_cn_ip_is_bypassed(self):
        self.set_matches({"geoip-cn.srs": {"183.2.2.2": True}})
        d = self.lookup("www.baidu.com", ips=["183.2.2.2"])
        self.assertEqual(d["verdict"]["kind"], "bypass")
        self.assertEqual(d["verdict"]["rule"], 1)

    def test_private_ip_is_bypassed(self):
        d = self.lookup("192.168.10.9")
        self.assertEqual(d["verdict"]["kind"], "bypass")

    def test_fakeip_note_and_ip_rules_use_fake_address(self):
        d = self.lookup("www.example.org", ips=["198.19.0.42"])
        self.assertEqual(d["fakeip"], ["198.19.0.42"])
        self.assertTrue(any("fake IP" in n for n in d["notes"]))
        # fakeip 不是内网也不是 CN → 不 bypass
        self.assertEqual(d["verdict"]["kind"], "direct")   # 落到 final 🎯 Final → ⚡️ Direct

    def test_unmatched_domain_falls_to_final(self):
        d = self.lookup("nothing.example", ips=["1.1.1.1"])
        self.assertIsNone(d["verdict"]["rule"])
        self.assertEqual(d["verdict"]["final"], "🎯 Final")

    def test_rule_set_failure_is_reported_not_fatal(self):
        # 规则集全部缺失时，结论仍要给出（final），并把缺失写进 notes
        self.R.SB_DIR = os.path.join(self.root, "etc", "sing-box")
        shutil.rmtree(os.path.join(self.R.SB_DIR, "rs"))
        d = self.lookup("www.google.com", ips=["142.250.1.1"])
        self.assertTrue(d["ok"])
        self.assertEqual(d["verdict"]["final"], "🎯 Final")
        self.assertTrue(any("规则集" in n for n in d["notes"]))


if __name__ == "__main__":
    unittest.main()
