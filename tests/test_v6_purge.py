"""`priv/v6-purge.py` 的行为测试（v0.1.152）。

锁的是三条容易被"顺手优化"掉的边界：

  1. **IPv6 开着时一个都不删**——那时地址是活的，删了就是断网；
  2. **只删 scope global**——`fe80::` 是 ppp0 的 IPv6CP 对端与 br-lan 的
     link-local，删了协议栈就不工作；
  3. **读不到配置就什么都不做**——半套配置时删地址，等于在用户看不见的地方
     把网络改了一半。

真机背景（2026-12-08）：关闭 IPv6 后 ppp0 / br-lan 的 GUA 没人续期
（Δvalid 74896s vs Δ墙钟 74931s，1:1），内核按 valid_lft 自己删。清它是为了
消掉「重开 IPv6 时新旧地址并存」的窗口，不是为了救火。
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

import support

SCRIPT = os.path.join(support.PRIV, "v6-purge.py")

# 真机 2026-12-08 13:25:51 的原样输出（脱敏后），用来锁解析规则
BR_LAN = """6: br-lan: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc noqueue state UP group default qlen 1000
    inet6 2409:8a5e:a68:4941:4083:aaff:fe47:3121/64 metric 256 scope global deprecated dynamic mngtmpaddr 
       valid_lft 18104sec preferred_lft 0sec
    inet6 fd00:1:2:3::1/64 scope global 
       valid_lft forever preferred_lft forever
    inet6 fe80::4083:aaff:fe47:3121/64 scope link proto kernel_ll 
       valid_lft forever preferred_lft forever
"""

PPP0 = """64: ppp0: <POINTOPOINT,MULTICAST,NOARP,UP,LOWER_UP> mtu 1492 qdisc cake state UNKNOWN group default qlen 3
    inet6 2409:8a5e:a68:4940:6a84:dbd:316d:12f1/64 metric 256 scope global deprecated dynamic mngtmpaddr 
       valid_lft 18104sec preferred_lft 0sec
    inet6 fe80::953f:9d9d:4dbd:203f peer fe80::f6de:afff:fe29:ad05/128 scope link nodad 
       valid_lft forever preferred_lft forever
"""

FAKE_IP = """#!/bin/sh
printf 'ip %s\\n' "$*" >> "$IPLOG"
last=""
for a in "$@"; do last="$a"; done
if [ "$1 $2 $3" = "-6 addr show" ]; then
  [ -f "$IPDIR/$last.out" ] || exit 1
  cat "$IPDIR/$last.out"
  exit 0
fi
if [ "$1 $2 $3" = "-6 addr del" ]; then
  [ -f "$IPDIR/del.rc" ] && exit "$(cat "$IPDIR/del.rc")"
  exit 0
fi
exit 0
"""


class Harness:
    def __init__(self, v6=True, have_config=True, br_lan=BR_LAN, ppp0=PPP0):
        self.td = tempfile.mkdtemp(prefix="dert-v6purge-")
        self.root = os.path.join(self.td, "root")
        self.bin = os.path.join(self.td, "bin")
        self.ipdir = os.path.join(self.td, "ipdir")
        self.log = os.path.join(self.td, "ip.log")
        for d in (self.bin, self.ipdir, os.path.join(self.root, "etc/dert")):
            os.makedirs(d, exist_ok=True)
        open(self.log, "w").close()

        if have_config:
            cfg = support.base_config()
            cfg["ipv6"] = dict(cfg.get("ipv6") or {})
            cfg["ipv6"]["enabled"] = v6
            with open(os.path.join(self.root, "etc/dert/config.json"), "w",
                      encoding="utf-8") as f:
                json.dump(cfg, f)

        if br_lan is not None:
            self._w(os.path.join(self.ipdir, "br-lan.out"), br_lan)
        if ppp0 is not None:
            self._w(os.path.join(self.ipdir, "ppp0.out"), ppp0)
        self._w(os.path.join(self.bin, "ip"), FAKE_IP, 0o755)
        self._w(os.path.join(self.bin, "logger"), "#!/bin/sh\nexit 0\n", 0o755)

    def _w(self, path, text, mode=0o644):
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(path, mode)

    def run(self, *args):
        env = dict(os.environ, DERT_FSROOT=self.root,
                   PATH=self.bin + ":" + os.environ.get("PATH", ""),
                   IPDIR=self.ipdir, IPLOG=self.log)
        r = subprocess.run([sys.executable, SCRIPT] + list(args),
                           capture_output=True, text=True, env=env, timeout=30)
        out = json.loads(r.stdout.strip().splitlines()[-1])
        return r.returncode, out

    def dels(self):
        """只取真正执行的删除调用（`-6 addr del ...`）。"""
        try:
            with open(self.log, encoding="utf-8") as f:
                return [ln.split(None, 1)[1].strip() for ln in f
                        if " -6 addr del " in ln]
        except OSError:
            return []

    def close(self):
        shutil.rmtree(self.td, ignore_errors=True)


class Purge(unittest.TestCase):

    def h(self, **kw):
        x = Harness(**kw)
        self.addCleanup(x.close)
        return x

    def test_v6_on_deletes_nothing(self):
        """IPv6 开着时地址是活的——一个都不能删。"""
        x = self.h(v6=True)
        rc, out = x.run()
        self.assertEqual(rc, 0)
        self.assertEqual(out["skipped"], "v6_on")
        self.assertEqual(out["purged"], [])
        self.assertEqual(x.dels(), [], "IPv6 开启时不得删除任何地址")

    def test_v6_off_deletes_global_keeps_link_local(self):
        x = self.h(v6=False)
        rc, out = x.run()
        self.assertEqual(rc, 0, out)
        self.assertEqual(sorted(out["purged"]), [
            "br-lan 2409:8a5e:a68:4941:4083:aaff:fe47:3121/64",
            "br-lan fd00:1:2:3::1/64",          # NAT6 的 ULA 同样是残留
            "ppp0 2409:8a5e:a68:4940:6a84:dbd:316d:12f1/64",
        ])
        dels = x.dels()
        self.assertTrue(all("fe80" not in d for d in dels),
                        "fe80:: 是链路本地，删了协议栈就不工作：%s" % dels)
        self.assertIn("-6 addr del 2409:8a5e:a68:4940:6a84:dbd:316d:12f1/64 dev ppp0",
                      dels)
        self.assertIn("-6 addr del 2409:8a5e:a68:4941:4083:aaff:fe47:3121/64 dev br-lan",
                      dels)

    def test_idempotent_when_clean(self):
        """已经干净了就什么都不做——收敛每 6 小时跑一次，不能每次都报错。"""
        x = self.h(v6=False, br_lan="6: br-lan: <UP>\n"
                                    "    inet6 fe80::1/64 scope link\n",
                   ppp0="64: ppp0: <UP>\n"
                        "    inet6 fe80::2 peer fe80::3/128 scope link nodad\n")
        rc, out = x.run()
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["skipped"], "no_addr")
        self.assertEqual(x.dels(), [])

    def test_dry_run_lists_without_deleting(self):
        x = self.h(v6=False)
        rc, out = x.run("--dry-run")
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(out["purged"]), 3)
        self.assertTrue(out["dry_run"])
        self.assertEqual(x.dels(), [], "--dry-run 不得真的删")

    def test_missing_config_does_nothing(self):
        """配置读不出来时不动手：宁可留着，也不要在看不见的地方改网络。"""
        x = self.h(v6=False, have_config=False)
        rc, out = x.run()
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["skipped"], "no_config")
        self.assertEqual(x.dels(), [])

    def test_absent_interface_is_not_an_error(self):
        """DHCP 模式没有 ppp0：接口不存在是常态，不能报错。"""
        x = self.h(v6=False, ppp0=None)
        rc, out = x.run()
        self.assertEqual(rc, 0, out)
        self.assertIn("ppp0", out["absent"])
        self.assertEqual(len(out["purged"]), 2, "br-lan 的两条照删")

    def test_delete_failure_reported(self):
        x = self.h(v6=False)
        x._w(os.path.join(x.ipdir, "del.rc"), "2")
        rc, out = x.run()
        self.assertEqual(rc, 1)
        self.assertFalse(out["ok"])
        self.assertEqual(len(out["errors"]), 3)


if __name__ == "__main__":
    unittest.main()
