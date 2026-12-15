"""`priv/singbox-cleanup` 的行为测试（v0.1.166）。

sing-box 崩溃（OnFailure）后留下的 ip rule 必须按两套 mark 清理：
  · ≤1.14.4 与 ≥1.14.7：0x2023 / 0x2024
  · 1.14.5 / 1.14.6   ：0x04000000 / 0x08000000（sing-tun cbdec1b）
只清低位会在 1.14.5/1.14.6 崩溃后留下高位 mark 的残留规则。
"""
import os
import shutil
import stat
import subprocess
import tempfile
import unittest

import support

SCRIPT = os.path.join(support.PRIV, "singbox-cleanup")


class Harness:
    def __init__(self):
        self.td = tempfile.mkdtemp(prefix="dert-sbclean-")
        self.bin = os.path.join(self.td, "bin")
        os.makedirs(self.bin)
        self.log = os.path.join(self.td, "calls.log")
        open(self.log, "w").close()
        self._bin("systemctl", "#!/bin/sh\nexit 1\n")
        self._bin("logger", '#!/bin/sh\necho "logger $*" >> "$FAKELOG"\nexit 0\n')
        self._bin("nft", '#!/bin/sh\necho "nft $*" >> "$FAKELOG"\nexit 0\n')
        self._bin("ip",
                  '#!/bin/sh\necho "ip $*" >> "$FAKELOG"\n'
                  'case "$*" in\n'
                  '  "link show tun0") exit 1 ;;\n'
                  '  "rule show") printf "%s" "$FAKE_RULES" ;;\n'
                  'esac\nexit 0\n')

    def _bin(self, name, body):
        p = os.path.join(self.bin, name)
        with open(p, "w") as f:
            f.write(body)
        os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)

    def run(self, rules):
        env = dict(os.environ)
        env["PATH"] = self.bin + os.pathsep + env.get("PATH", "")
        env["FAKELOG"] = self.log
        env["FAKE_RULES"] = rules
        return subprocess.run(["bash", SCRIPT], capture_output=True, text=True,
                              env=env, timeout=30)

    def calls(self):
        with open(self.log) as f:
            return [l.strip() for l in f if l.strip()]

    def close(self):
        shutil.rmtree(self.td, True)


class CleanupRules(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)

    def _deleted(self, rules):
        r = self.h.run(rules)
        self.assertEqual(r.returncode, 0, r.stderr)
        return [c for c in self.h.calls() if c.startswith("ip rule del")]

    def test_cleans_high_mark_rules(self):
        rules = ("9000:\tfrom all fwmark 0x08000000/0x10000000 goto 9002\n"
                 "9001:\tfrom all fwmark 0x04000000 lookup 2022\n"
                 "32766:\tfrom all lookup main\n")
        deleted = self._deleted(rules)
        self.assertIn("ip rule del priority 9000", deleted)
        self.assertIn("ip rule del priority 9001", deleted)
        self.assertFalse(any("priority 32766" in c for c in deleted), deleted)

    def test_cleans_legacy_mark_rules(self):
        rules = ("9000:\tfrom all fwmark 0x2024/0x2025 goto 9002\n"
                 "9001:\tfrom all fwmark 0x2023 lookup 2022\n")
        deleted = self._deleted(rules)
        self.assertIn("ip rule del priority 9000", deleted)
        self.assertIn("ip rule del priority 9001", deleted)

    def test_unrelated_rule_untouched(self):
        rules = ("9000:\tfrom all fwmark 0x08000000/0x10000000 goto 9002\n"
                 "9002:\tfrom all fwmark 0x08000000/0x10000000 goto 9002\n")
        deleted = self._deleted(rules)
        self.assertFalse(any("priority 9002" in c for c in deleted), deleted)


if __name__ == "__main__":
    unittest.main()
