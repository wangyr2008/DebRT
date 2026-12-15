"""ppp 钩子（ip-up.d / ip-down.d）与看门狗的行为测试（v0.1.166）。

钉住的坑：
  · ip-up.d 曾往 /run/dert-dns/upstream.conf 写 `# ...` 注释行——dnsmasq 的
    servers-file 语法里 `#` 是端口分隔符（server=1.2.3.4#53），整行解析失败
    → 零上游（v0.1.144 真机事故）。
  · 两个来源都为空时不能拿空文件覆盖旧 CONF（dispatcher 的 v6 回退来源会丢）。
  · 看门狗 C-6：WAN 口无载波时既不清 flag 也不重启。
"""
import json
import os
import shutil
import stat
import subprocess
import tempfile
import time
import unittest

import support

IPUP = os.path.join(support.ROOT, "network", "ppp", "ip-up.d", "dert")
IPDOWN = os.path.join(support.ROOT, "network", "ppp", "ip-down.d", "dert")
WATCHDOG = os.path.join(support.PRIV, "pppoe-watchdog")


class Harness:
    def __init__(self, mode="pppoe", active=True):
        self.td = tempfile.mkdtemp(prefix="dert-ppp-")
        self.root = os.path.join(self.td, "root")
        self.bin = os.path.join(self.td, "bin")
        os.makedirs(self.bin)
        for d in ("etc/dert", "etc/ppp", "run/dert", "run/dert-dns",
                  "usr/local/lib/dert", "sys/class/net/enp1s0"):
            os.makedirs(os.path.join(self.root, d), exist_ok=True)
        cfg = support.pppoe_config() if mode == "pppoe" else support.dhcp_config()
        cfg["ports"] = [{"name": "enp1s0", "wan": True, "lan": False}]
        with open(os.path.join(self.root, "etc/dert/config.json"), "w") as f:
            json.dump(cfg, f)
        self.log = os.path.join(self.td, "calls.log")
        open(self.log, "w").close()
        self._bin("systemctl",
                  '#!/bin/sh\necho "systemctl $*" >> "$FAKELOG"\n'
                  'case "$*" in *is-active*) exit %d ;; esac\nexit 0\n'
                  % (0 if active else 1))
        self._bin("pkill", '#!/bin/sh\necho "pkill $*" >> "$FAKELOG"\nexit 0\n')
        self._bin("logger", '#!/bin/sh\necho "logger $*" >> "$FAKELOG"\nexit 0\n')
        self._bin("ip", '#!/bin/sh\necho "ip $*" >> "$FAKELOG"\nexit 0\n')
        for name in ("qdisc-apply", "wan-addr-sync"):
            p = os.path.join(self.root, "usr/local/lib/dert", name)
            with open(p, "w") as f:
                f.write('#!/bin/sh\necho "%s $*" >> "$FAKELOG"\nexit 0\n' % name)
            os.chmod(p, 0o755)
        self.resolv = os.path.join(self.root, "etc/resolv.conf")
        with open(self.resolv, "w") as f:
            f.write("nameserver 211.138.164.6\n")
        self.conf = os.path.join(self.root, "run/dert-dns/upstream.conf")
        self.flag = os.path.join(self.root, "run/dert/pppoe-watchdog-miss")

    def _bin(self, name, body):
        p = os.path.join(self.bin, name)
        with open(p, "w") as f:
            f.write(body)
        os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)

    def write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def read(self, path):
        with open(path) as f:
            return f.read()

    def env(self):
        e = dict(os.environ)
        e["PATH"] = self.bin + os.pathsep + e.get("PATH", "")
        e["DERT_FSROOT"] = self.root
        e["FAKELOG"] = self.log
        return e

    def run(self, script, *args):
        return subprocess.run(["sh", script, *args], capture_output=True, text=True,
                              env=self.env(), timeout=30)

    def calls(self):
        return [l.strip() for l in self.read(self.log).splitlines() if l.strip()]

    def close(self):
        shutil.rmtree(self.td, True)


class IpUp(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)

    def test_merges_v4_keeps_v6_and_writes_no_comment(self):
        self.h.write(self.h.conf,
                     "server=2409:805e:2000::6666\n# 旧版误写的注释\nserver=1.2.3.4\n")
        self.h.write(os.path.join(self.h.root, "etc/ppp/resolv.conf"),
                     "nameserver 211.138.164.6\nnameserver 221.176.88.95\n")
        r = self.h.run(IPUP, "ppp0")
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = self.h.read(self.h.conf).splitlines()
        self.assertEqual(lines, [
            "server=211.138.164.6",
            "server=221.176.88.95",
            "server=2409:805e:2000::6666",
        ])
        self.assertFalse(any(l.startswith("#") for l in lines),
                         "servers-file 里 # 是端口分隔符，注释行会让 dnsmasq 零上游")
        self.assertTrue(os.path.isfile(os.path.join(self.h.root, "run/dert/ppp-session-start")))
        calls = self.h.calls()
        self.assertTrue(any(c.startswith("qdisc-apply") for c in calls))
        self.assertTrue(any(c.startswith("wan-addr-sync") for c in calls))

    def test_empty_sources_do_not_wipe_old_conf(self):
        """没有 resolv.conf、旧 CONF 也没有 v6 时，不能用空文件覆盖旧 CONF。"""
        self.h.write(self.h.conf, "server=1.2.3.4\n")
        r = self.h.run(IPUP, "ppp0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.h.read(self.h.conf), "server=1.2.3.4\n")

    def test_restores_resolv_conf_when_dnsmasq_active(self):
        self.h.write(self.h.conf, "server=2409:805e:2000::6666\n")
        r = self.h.run(IPUP, "ppp0")
        self.assertEqual(r.returncode, 0, r.stderr)
        txt = self.h.read(self.h.resolv)
        self.assertIn("nameserver 127.0.0.1", txt)
        self.assertNotIn("211.138.164.6", txt)


class IpUpNoDnsmasq(unittest.TestCase):
    def test_resolv_untouched_when_dnsmasq_inactive(self):
        h = Harness(active=False)
        self.addCleanup(h.close)
        h.write(h.conf, "server=2409:805e:2000::6666\n")
        r = h.run(IPUP, "ppp0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(h.read(h.resolv), "nameserver 211.138.164.6\n")


class IpDown(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)

    def test_removes_v4_and_comments_keeps_v6(self):
        self.h.write(self.h.conf,
                     "server=211.138.164.6\nserver=2409:805e:2000::6666\n# 旧注释\n")
        r = self.h.run(IPDOWN, "ppp0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.h.read(self.h.conf).splitlines(),
                         ["server=2409:805e:2000::6666"])

    def test_only_v4_leaves_file_empty(self):
        self.h.write(self.h.conf, "server=211.138.164.6\n")
        r = self.h.run(IPDOWN, "ppp0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.isfile(self.h.conf))
        self.assertEqual(self.h.read(self.h.conf), "")


class Watchdog(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)
        self.carrier = os.path.join(self.h.root, "sys/class/net/enp1s0/carrier")

    def test_no_carrier_keeps_flag_and_does_not_restart(self):
        self.h.write(self.carrier, "0\n")
        self.h.write(self.h.flag, "0\n")
        r = self.h.run(WATCHDOG)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.isfile(self.h.flag), "无载波时不能清掉缺失标记")
        self.assertEqual(self.h.read(self.h.flag), "0\n")
        self.assertFalse(any("restart dert-pppoe" in c for c in self.h.calls()))

    def test_missing_ppp0_after_grace_restarts(self):
        self.h.write(self.carrier, "1\n")
        self.h.write(self.h.flag, "%d\n" % (int(time.time()) - 300))
        r = self.h.run(WATCHDOG)
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.h.calls()
        self.assertTrue(any("restart dert-pppoe.service" in c for c in calls))
        self.assertFalse(os.path.exists(self.h.flag))


class WatchdogNotPppoe(unittest.TestCase):
    def test_non_pppoe_clears_flag(self):
        h = Harness(mode="dhcp")
        self.addCleanup(h.close)
        h.write(h.flag, "0\n")
        r = h.run(WATCHDOG)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(h.flag))
        self.assertFalse(any("restart dert-pppoe" in c for c in h.calls()))


class _Root:
    """最小假根 + PATH 桩（给依赖 DERT_FSROOT 的脚本用）。"""

    def __init__(self, cfg, files=None, bins=None):
        self.td = tempfile.mkdtemp(prefix="dert-seam-")
        self.root = os.path.join(self.td, "root")
        self.bin = os.path.join(self.td, "bin")
        os.makedirs(self.bin)
        self.log = os.path.join(self.td, "calls.log")
        open(self.log, "w").close()
        os.makedirs(os.path.join(self.root, "etc/dert"))
        with open(os.path.join(self.root, "etc/dert/config.json"), "w") as f:
            json.dump(cfg, f)
        for rel, body in (files or {}).items():
            p = os.path.join(self.root, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write(body)
            if body.startswith("#!"):
                os.chmod(p, 0o755)
        for name, body in (bins or {}).items():
            p = os.path.join(self.bin, name)
            with open(p, "w") as f:
                f.write(body)
            os.chmod(p, 0o755)

    def env(self):
        e = dict(os.environ)
        e["PATH"] = self.bin + os.pathsep + e.get("PATH", "")
        e["DERT_FSROOT"] = self.root
        e["FAKELOG"] = self.log
        return e

    def run(self, script, *args):
        return subprocess.run(["bash", script, *args], capture_output=True, text=True,
                              env=self.env(), timeout=30)

    def calls(self):
        with open(self.log) as f:
            return [l.strip() for l in f if l.strip()]

    def close(self):
        shutil.rmtree(self.td, True)


class WaitDnsUpstream(unittest.TestCase):
    """wait-dns-upstream 跟随 DERT_FSROOT（配置 / 钩子 / 载波路径都走测试缝）。"""

    def _make(self, carrier="1", has_addr=True):
        cfg = support.dhcp_config()
        cfg["ports"] = [{"name": "enp1s0", "wan": True, "lan": False}]
        hook = ('#!/bin/sh\necho "hook $1 $2" >> "$FAKELOG"\nexit 0\n')
        ip_body = ('#!/bin/sh\necho "inet 100.64.1.2/24" 2>/dev/null\n'
                   if has_addr else '#!/bin/sh\nexit 0\n')
        r = _Root(cfg, files={
            "etc/networkd-dispatcher/routable.d/70-dert-dns": hook,
            "sys/class/net/enp1s0/carrier": carrier + "\n",
        }, bins={"ip": ip_body})
        self.addCleanup(r.close)
        return r

    def test_waits_for_address_then_calls_hook(self):
        r = self._make(has_addr=True)
        p = r.run(os.path.join(support.PRIV, "wait-dns-upstream"))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(r.calls(), ["hook enp1s0 routable"])

    def test_no_carrier_exits_without_hook(self):
        r = self._make(carrier="0", has_addr=False)
        p = r.run(os.path.join(support.PRIV, "wait-dns-upstream"))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(r.calls(), [])


class WanAddrSync(unittest.TestCase):
    def test_syncs_wan_addr_from_fsroot_config(self):
        cfg = support.dhcp_config()
        cfg["ports"] = [{"name": "enp1s0", "wan": True, "lan": False}]
        nft = """#!/bin/sh
echo "nft $*" >> "$FAKELOG"
case "$*" in
  *"-j list set"*)
    echo '{"nftables":[{"set":{"name":"wan_v4","elem":["1.1.1.1"]}}]}' ;;
  *"-f -"*)
    cat >> "$FAKELOG" ;;
esac
exit 0
"""
        ip = """#!/bin/sh
case "$*" in
  *"-j -4 addr"*) echo '[{"ifname":"enp1s0","addr_info":[{"local":"100.64.1.2"}]}]' ;;
esac
exit 0
"""
        r = _Root(cfg, bins={"nft": nft, "ip": ip})
        self.addCleanup(r.close)
        p = r.run(os.path.join(support.PRIV, "wan-addr-sync"))
        self.assertEqual(p.returncode, 0, p.stderr)
        text = "\n".join(r.calls())
        self.assertIn("flush set inet dert_base wan_v4", text)
        self.assertIn("add element inet dert_base wan_v4 { 100.64.1.2 }", text)


class QdiscApply(unittest.TestCase):
    def test_reads_config_from_fsroot(self):
        cfg = support.dhcp_config()
        cfg["ports"] = [{"name": "enp1s0", "wan": True, "lan": False}]
        cfg["qos"] = {"enabled": True, "down": 300, "up": 30}
        tc = '#!/bin/sh\necho "tc $*" >> "$FAKELOG"\nexit 0\n'
        ip = '#!/bin/sh\nexit 0\n'
        ethtool = '#!/bin/sh\nexit 0\n'
        r = _Root(cfg, bins={"tc": tc, "ip": ip, "ethtool": ethtool})
        self.addCleanup(r.close)
        p = r.run(os.path.join(support.PRIV, "qdisc-apply"))
        self.assertEqual(p.returncode, 0, p.stderr)
        text = "\n".join(r.calls())
        self.assertIn("tc qdisc replace dev enp1s0 root cake bandwidth 30mbit", text)
        self.assertIn("tc qdisc replace dev ifb0 root cake bandwidth 300mbit", text)


class WaitWan(unittest.TestCase):
    def test_reads_config_from_fsroot(self):
        cfg = support.dhcp_config()
        cfg["ports"] = [{"name": "enp9s0", "wan": True, "lan": False}]
        ip = '#!/bin/sh\ncase "$*" in *enp9s0*) echo "inet 100.64.1.2/24" ;; esac\nexit 0\n'
        r = _Root(cfg, bins={"ip": ip})
        self.addCleanup(r.close)
        p = r.run(os.path.join(support.PRIV, "wait-wan"))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("WAN(enp9s0) 已就绪", p.stdout)


class PppoeHotplug(unittest.TestCase):
    SCRIPT = os.path.join(support.ROOT, "network", "dispatcher", "75-dert-pppoe-hotplug")

    def _make(self):
        cfg = support.pppoe_config()
        cfg["ports"] = [{"name": "enp9s0", "wan": True, "lan": False}]
        return _Root(cfg, bins={
            "ip": "#!/bin/sh\nexit 0\n",
            "systemctl": '#!/bin/sh\necho "systemctl $*" >> "$FAKELOG"\nexit 0\n',
        })

    def test_wan_event_pushes_pppoe_from_fsroot_config(self):
        r = self._make()
        self.addCleanup(r.close)
        p = r.run(self.SCRIPT, "enp9s0", "routable")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("systemctl try-restart dert-pppoe.service", r.calls())

    def test_non_wan_event_ignored(self):
        r = self._make()
        self.addCleanup(r.close)
        p = r.run(self.SCRIPT, "enp1s0", "routable")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(r.calls(), [])


if __name__ == "__main__":
    unittest.main()
