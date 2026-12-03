"""`priv/nft-mark-sync` 的行为测试（v0.1.147）。

覆盖一个**静默**故障：sing-box 升级后重启，内核里的 ip rule 换了、盘上的
dert-base.nft 没换，收敛又因「生成物与盘上文件一致」提前返回——dnsmasq 的
上游查询落进 tun0 被 hijack 成 fakeip，非白名单设备的外网域名全断，而所有
服务都是 active（真机 2026-12-03）。

做法与 test_dns_split 一致：假根 + 假命令，把脚本真跑一遍，断言**实际下发**
的 nft 与**最终落盘**的文件，不看源码文本。
"""
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest

import support

SCRIPT = os.path.join(support.PRIV, "nft-mark-sync")

# ip rule 的两种写法：带掩码（≥1.14.5）与不带（≤1.14.4）
IP_RULES_LOW = ("9000:\tfrom all fwmark 0x2024/0x2025 goto 9002\n"
                "9001:\tfrom all fwmark 0x2023 lookup 2022\n")

NFT_TEMPLATE = """#!/usr/sbin/nft -f
table inet dert_base
flush table inet dert_base

table inet dert_base {
  chain dns_bypass {
    type filter hook output priority mangle - 5; policy accept;
    meta l4proto { tcp, udp } th dport 53 counter meta mark set %s
  }
}
"""


class Harness:
    def __init__(self, disk_mark="0x08000000", rules=IP_RULES_LOW, table=True):
        self.td = tempfile.mkdtemp(prefix="dert-marksync-")
        self.root = os.path.join(self.td, "root")
        self.bin = os.path.join(self.td, "bin")
        self.log = os.path.join(self.td, "nft.log")
        os.makedirs(self.bin)
        os.makedirs(os.path.join(self.root, "etc", "dert"))
        os.makedirs(os.path.join(self.root, "etc", "nftables.d"))
        os.makedirs(os.path.join(self.root, "usr", "local", "lib", "dert"))
        open(self.log, "w").close()

        with open(os.path.join(self.root, "etc", "dert", "config.json"), "w") as f:
            json.dump(support.pppoe_config(), f)
        with open(os.path.join(self.root, "etc", "dert", "secrets.json"), "w") as f:
            json.dump({"pppoe_password": "pw"}, f)
        self.nft_file = os.path.join(self.root, "etc", "nftables.d", "dert-base.nft")
        with open(self.nft_file, "w") as f:
            f.write(NFT_TEMPLATE % disk_mark)

        # 脚本用 python3 "$LIB/netgen.py" 重生成——把真实的生成器软链进来
        os.symlink(os.path.join(support.PRIV, "netgen.py"),
                   os.path.join(self.root, "usr", "local", "lib", "dert", "netgen.py"))
        self._write_bin("wan-addr-sync", "#!/bin/sh\nexit 0\n")
        self._write_bin("logger", "#!/bin/sh\nexit 0\n")
        self._write_bin("ip", "#!/bin/sh\ncat <<'EOF'\n%sEOF\nexit 0\n" % rules)
        self._write_bin("nft", (
            "#!/bin/sh\n"
            "printf '=== ARGV: %%s\\n' \"$*\" >> \"$NFT_LOG\"\n"
            "if [ \"$1\" = \"-f\" ]; then cat \"$2\" >> \"$NFT_LOG\"; fi\n"
            "exit %d\n" % (0 if table else 1)))

    def _write_bin(self, name, body):
        p = os.path.join(self.bin, name)
        with open(p, "w") as f:
            f.write(body)
        os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

    def run(self, wait="1"):
        env = dict(os.environ)
        env["PATH"] = self.bin + os.pathsep + env.get("PATH", "")
        env["DERT_FSROOT"] = self.root
        env["NFT_LOG"] = self.log
        env["DERT_MARK_WAIT"] = wait   # 别让「等不到规则」的用例真等 20 秒
        return subprocess.run(["bash", SCRIPT], capture_output=True, text=True,
                              env=env, timeout=120)

    def deployed_mark(self):
        with open(self.nft_file) as f:
            for line in f:
                if "meta mark set" in line:
                    return line.split("set")[-1].strip()
        return ""

    def close(self):
        shutil.rmtree(self.td, True)


class MarkSyncBehavior(unittest.TestCase):
    def test_repairs_drift(self):
        """盘上是 1.14.6 的 0x08000000，内核已是 1.14.7 的 0x2024 → 必须改回并重载。"""
        h = Harness()
        try:
            r = h.run()
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(h.deployed_mark(), "0x00002024")
            with open(h.log) as f:
                log = f.read()
            self.assertIn("ARGV: -f", log, "修完必须真的 nft -f，不能只改文件")
        finally:
            h.close()

    def test_noop_when_consistent(self):
        """一致时一个字节都不该动——否则每次开机都白重载一次防火墙。"""
        h = Harness(disk_mark="0x00002024")
        try:
            before = os.stat(h.nft_file).st_mtime_ns
            r = h.run()
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(os.stat(h.nft_file).st_mtime_ns, before)
            with open(h.log) as f:
                self.assertNotIn("ARGV: -f", f.read(), "一致时不应重载 nft")
        finally:
            h.close()

    def test_skips_when_table_absent(self):
        """dert_base 表还没建（开机早于收敛）→ 交给收敛，不写盘。"""
        h = Harness(table=False)
        try:
            r = h.run()
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(h.deployed_mark(), "0x08000000")
        finally:
            h.close()

    def test_skips_without_rule(self):
        """sing-box 没跑（没有 9000 规则）→ 不猜、不动。"""
        h = Harness(rules="")
        try:
            r = h.run()
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(h.deployed_mark(), "0x08000000")
        finally:
            h.close()


if __name__ == "__main__":
    unittest.main()
