"""`network/dispatcher/70-dert-dns` 的行为测试（v0.1.148）。

覆盖一条会**静默**喂假答案的链路：dnsmasq 的 v6 上游在没有 v6 默认路由时
不可能成功（打标后被 ip rule 9000 放行到 main，而 main 没有 v6 default →
ENETUNREACH；包在打标前已按 32768 的反向规则落到 tun 路由，重路由失败后仍留在
tun → 进 sing-box 被 hijack 成 fakeip）。dnsmasq 的 all-servers 会抢这个本地
假答案，非白名单设备的外网域名全变 198.19.x。

真机 2026-12-07：12-05 关掉 IPv6 后 25-ppp0.network 变成 KeepConfiguration 的
极简形态，v6 默认路由没了，但 upstream.conf 里两条 v6 上游还在 →
google / wikipedia / www.debian.org 全部解析成 198.19.0.x。

做法与 test_dns_split 一致：假根 + 假命令，断言**最终写出的 upstream.conf**。
"""
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest

import support

SCRIPT = os.path.join(support.ROOT, "network", "dispatcher", "70-dert-dns")

V4 = "server=211.138.164.6\nserver=221.176.88.95\n"
V6 = "server=2409:805e:2000::6666\nserver=2409:805e:2000::8888\n"


class Harness:
    def __init__(self, v6_default=True, old_conf=V4 + V6, iface="ppp0"):
        self.td = tempfile.mkdtemp(prefix="dert-upstream-")
        self.root = os.path.join(self.td, "root")
        self.bin = os.path.join(self.td, "bin")
        os.makedirs(self.bin)
        for d in ("etc/dert", "run/dert-dns", "run/systemd/netif/links",
                  "sys/class/net/ppp0", "etc/ppp"):
            os.makedirs(os.path.join(self.root, d))
        self.iface = iface

        cfg = support.pppoe_config()
        with open(os.path.join(self.root, "etc/dert/config.json"), "w") as f:
            json.dump(cfg, f)
        with open(os.path.join(self.root, "sys/class/net/ppp0/ifindex"), "w") as f:
            f.write("64\n")
        # networkd 学到的上游：v4 + v6
        with open(os.path.join(self.root, "run/systemd/netif/links/64"), "w") as f:
            f.write("DNS=211.138.164.6 2409:805e:2000::6666 2409:805e:2000::8888\n")
        with open(os.path.join(self.root, "etc/ppp/resolv.conf"), "w") as f:
            f.write("nameserver 211.138.164.6\nnameserver 221.176.88.95\n")
        self.conf = os.path.join(self.root, "run/dert-dns/upstream.conf")
        with open(self.conf, "w") as f:
            f.write(old_conf)

        self._bin("ip", "#!/bin/sh\n"
                        "case \"$*\" in\n"
                        "  *'-6 route show default'*) %s ;;\n"
                        "esac\nexit 0\n" % ("echo 'default via fe80::1 dev ppp0'"
                                            if v6_default else ":"))
        self._bin("systemctl", "#!/bin/sh\nexit 0\n")
        self._bin("pkill", "#!/bin/sh\nexit 0\n")

    def _bin(self, name, body):
        p = os.path.join(self.bin, name)
        with open(p, "w") as f:
            f.write(body)
        os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)

    def run(self):
        env = dict(os.environ)
        env["PATH"] = self.bin + os.pathsep + env.get("PATH", "")
        env["DERT_FSROOT"] = self.root
        return subprocess.run(["sh", SCRIPT, self.iface, "routable"],
                              capture_output=True, text=True, env=env, timeout=60)

    def servers(self):
        with open(self.conf) as f:
            return [l.strip() for l in f if l.strip()]

    def close(self):
        shutil.rmtree(self.td, True)


class UpstreamGate(unittest.TestCase):
    def test_v6_kept_when_default_route_exists(self):
        h = Harness(v6_default=True)
        self.addCleanup(h.close)
        r = h.run()
        self.assertEqual(r.returncode, 0, r.stderr)
        s = h.servers()
        self.assertIn("server=211.138.164.6", s)
        self.assertIn("server=2409:805e:2000::6666", s)

    def test_v6_dropped_without_default_route(self):
        """没有 v6 默认路由时必须只留 v4——否则 dnsmasq 会拿到 fakeip。"""
        h = Harness(v6_default=False)
        self.addCleanup(h.close)
        r = h.run()
        self.assertEqual(r.returncode, 0, r.stderr)
        s = h.servers()
        self.assertEqual(s, ["server=211.138.164.6", "server=221.176.88.95"])

    def test_old_v6_not_resurrected(self):
        """CONF 里残留的 v6 不能被「空值回退」再写回去。"""
        h = Harness(v6_default=False, old_conf=V6)
        self.addCleanup(h.close)
        h.run()
        self.assertEqual([x for x in h.servers() if ":" in x], [])

    def test_v4_recovers_from_resolv_conf(self):
        """CONF 里丢了 v4 时，必须从 /etc/ppp/resolv.conf 读回来（P3-15 的行为版）。

        真机 2026-11-09：手工把 CONF 换成只剩 v6 后，每次 ppp0 事件都只写 v6，
        运营商 v4 DNS 再也回不来，而 resolv.conf 里两条一直都在。
        """
        h = Harness(v6_default=True, old_conf=V6)
        self.addCleanup(h.close)
        h.run()
        s = h.servers()
        self.assertIn("server=211.138.164.6", s)
        self.assertIn("server=221.176.88.95", s)

    def test_non_wan_iface_untouched(self):
        h = Harness(v6_default=False, iface="enp1s0")
        self.addCleanup(h.close)
        r = h.run()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("server=2409:805e:2000::6666", h.servers(),
                      "非 WAN 口的事件不该动 upstream.conf")


if __name__ == "__main__":
    unittest.main()
