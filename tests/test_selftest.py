"""`priv/selftest.py` 的行为测试（v0.1.166）。

自检也要跟随 DERT_FSROOT，且 resolv.conf 判据必须与 health / applyops 一致：
有效行恰好一条 `nameserver 127.0.0.1`（子串匹配会被 127.0.0.10 或多挂的
运营商 DNS 骗过）。
"""
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest

import support

SELFTEST = os.path.join(support.PRIV, "selftest.py")


class Harness:
    def __init__(self, resolv):
        self.td = tempfile.mkdtemp(prefix="dert-selftest-")
        self.root = os.path.join(self.td, "root")
        self.bin = os.path.join(self.td, "bin")
        os.makedirs(self.bin)
        for d in ("etc/dert", "usr/local/lib/dert"):
            os.makedirs(os.path.join(self.root, d), exist_ok=True)
        with open(os.path.join(self.root, "etc/dert/config.json"), "w") as f:
            json.dump({"version": 1}, f)
        open(os.path.join(self.root, "etc/dert/secrets.json"), "w").close()
        with open(os.path.join(self.root, "etc/resolv.conf"), "w") as f:
            f.write(resolv)
        netgen = os.path.join(self.root, "usr/local/lib/dert/netgen.py")
        with open(netgen, "w") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(netgen, 0o755)
        for name in ("nft", "dnsmasq", "pppd", "curl", "python3", "ip"):
            p = os.path.join(self.bin, name)
            with open(p, "w") as f:
                f.write("#!/bin/sh\nexit 0\n")
            os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)

    def run(self):
        env = dict(os.environ)
        env["PATH"] = self.bin + os.pathsep + env.get("PATH", "")
        env["DERT_FSROOT"] = self.root
        r = subprocess.run([support.PY, SELFTEST], capture_output=True, text=True,
                           env=env, timeout=30)
        return json.loads(r.stdout)

    def close(self):
        shutil.rmtree(self.td, True)


def check_of(out, name):
    return next(c for c in out["checks"] if c["name"] == name)


class ResolvConf(unittest.TestCase):
    def test_single_loopback_passes(self):
        h = Harness("nameserver 127.0.0.1\n")
        self.addCleanup(h.close)
        out = h.run()
        self.assertTrue(check_of(out, "/etc/resolv.conf 指向本机 dnsmasq")["ok"])
        self.assertTrue(out["ok"], out)

    def test_extra_nameserver_fails(self):
        h = Harness("nameserver 127.0.0.1\nnameserver 211.138.164.6\n")
        self.addCleanup(h.close)
        out = h.run()
        self.assertFalse(check_of(out, "/etc/resolv.conf 指向本机 dnsmasq")["ok"])

    def test_prefix_match_is_not_enough(self):
        h = Harness("nameserver 127.0.0.10\n")
        self.addCleanup(h.close)
        out = h.run()
        self.assertFalse(check_of(out, "/etc/resolv.conf 指向本机 dnsmasq")["ok"])


if __name__ == "__main__":
    unittest.main()
