"""netwatch 的 dns_table_stale 判定（审计 §1.1、§5）。

v0.1.139 起表结构固定（`set wl` + `chain pre` + `chain out`），判定简化为
「表在不在、是不是旧结构」——不再读白名单推断「该有 pre 却没有」，那套判断
和 dns-split-sync 重复实现过一遍，两边规则还不一致。

5353 就绪判断也从 UDP 改成 TCP（mDNS 也占 UDP 5353）。
"""
import os
import shutil
import stat
import subprocess
import tempfile
import unittest

import support

NETWATCH = os.path.join(support.PRIV, "netwatch")


def _extract_funcs(path, names):
    """按大括号配对提取 bash 函数（函数体里有嵌套 {}，不能按行截）。"""
    with open(path, encoding="utf-8") as f:
        src = f.read()
    out = []
    for name in names:
        start = src.index("%s() {" % name)
        depth = 0
        for i in range(start, len(src)):
            if src[i] == "{":
                depth += 1
            elif src[i] == "}":
                depth -= 1
                if depth == 0:
                    out.append(src[start:i + 1])
                    break
    return "\n".join(out)


TABLE_FIXED = """table inet dert_dns {
    set wl { type ether_addr; elements = { 0c:19:f8:64:7c:ac } }
    chain pre {
        iifname "br-lan" ether saddr @wl meta l4proto { tcp, udp } th dport 53 counter redirect to :5353
    }
    chain out {
        ip daddr 127.0.0.1 meta l4proto { tcp, udp } th dport 53 counter redirect to :5353
    }
}"""

TABLE_OLD_DNAT = """table inet dert_dns {
    chain pre {
        iifname "br-lan" ether saddr { 0c:19:f8:64:7c:ac } meta l4proto { tcp, udp } th dport 53 counter dnat ip to 192.168.10.1:5353
    }
}"""


class DnsTableStale(unittest.TestCase):
    def _run_full(self, table=None, tcp_listening=True):
        td = tempfile.mkdtemp(prefix="dert-nw-")
        self.addCleanup(shutil.rmtree, td, True)
        bindir = os.path.join(td, "bin")
        os.makedirs(bindir)

        def put(name, body):
            p = os.path.join(bindir, name)
            with open(p, "w") as f:
                f.write(body)
            os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

        put("ss", '#!/bin/sh\necho "LISTEN 0 128 *:5353 *:*"\nexit 0\n'
                  if tcp_listening else '#!/bin/sh\nexit 0\n')
        # 表不存在时真实 nft 返回非 0（stderr 被 2>/dev/null 吞掉）
        put("nft", "#!/bin/sh\ncat <<'T'\n%s\nT\nexit %d\n" % (table or "", 1 if table is None else 0))
        put("logger", '#!/bin/sh\nexit 0\n')

        funcs = _extract_funcs(NETWATCH, ["dns_table_stale"])
        env = dict(os.environ)
        env["PATH"] = bindir + os.pathsep + env.get("PATH", "")
        return subprocess.run(["bash", "-c", funcs + "\ndns_table_stale"],
                              env=env, capture_output=True, text=True, timeout=30)

    def _run(self, table=None, tcp_listening=True):
        return self._run_full(table, tcp_listening).returncode   # 0 = stale，1 = 不需要

    def test_missing_table_is_stale(self):
        """表不存在（nft 输出为空）→ 需要重建。"""
        r = self._run_full(table=None)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.strip(), "table_missing")

    def test_fixed_structure_is_not_stale(self):
        """有 set wl 的固定结构 → 不需要重建。"""
        self.assertEqual(self._run(table=TABLE_FIXED), 1)

    def test_old_dnat_is_stale(self):
        """旧的 dnat 写法（升级前）→ 需要重建。"""
        r = self._run_full(table=TABLE_OLD_DNAT)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.strip(), "old_dnat")

    def test_no_set_wl_is_stale(self):
        """升级前的表（无命名集合）→ 需要重建，原因要能区分。"""
        r = self._run_full(table="table inet dert_dns {\n chain pre {\n }\n}")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.strip(), "no_set_wl")

    def test_no_tcp_listener_is_not_stale(self):
        """5353 没在监听（TCP）→ 不谈重建，直接返回「不 stale」。

        mDNS 占 UDP 5353，所以这里只认 TCP（审计 §5）。
        """
        self.assertEqual(self._run(TABLE_FIXED, tcp_listening=False), 1)


class EventCoalesce(unittest.TestCase):
    """事件合并（尾沿）：一次状态迁移连发多行事件只对账一次，且最后一条不丢。"""

    def test_burst_is_coalesced_and_tail_is_reconciled(self):
        td = tempfile.mkdtemp(prefix="dert-nwc-")
        self.addCleanup(shutil.rmtree, td, True)
        bindir = os.path.join(td, "bin")
        os.makedirs(bindir)
        ss_log = os.path.join(td, "ss.log")

        def put(name, body):
            p = os.path.join(bindir, name)
            with open(p, "w") as f:
                f.write(body)
            os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

        # 每次对账都会调一次 dns_table_stale → ss，用 ss 的调用次数数对账次数
        put("ss", '#!/bin/sh\necho x >> "$SS_LOG"\necho "LISTEN 0 128 *:5353 *:*"\nexit 0\n')
        put("nft", "#!/bin/sh\ncat <<'T'\n%s\nT\n" % TABLE_FIXED)
        put("logger", "#!/bin/sh\nexit 0\n")
        put("systemd-run", "#!/bin/sh\nexit 0\n")
        put("systemctl", "#!/bin/sh\nexit 0\n")
        # 模拟一次换前缀：先连吐 3 行，安静 1.3s 后再来最后一行（关键尾事件）。
        # 1.3s > 最长安静窗口（bash 5 为 0.3s，bash 3.2 退回 1s），两种环境都分成两段。
        put("ip", """#!/bin/sh
case "$1" in
  monitor)
    echo "2: br-lan    inet6 2409:1::1/64 scope global"
    echo "3: br-lan    inet6 2409:2::1/64 scope global"
    echo "4: br-lan    inet6 2409:3::1/64 scope global"
    sleep 1.3
    echo "5: br-lan    inet6 2409:4::1/64 scope global"
    ;;
esac
exit 0
""")
        env = dict(os.environ)
        env["PATH"] = bindir + os.pathsep + env.get("PATH", "")
        env["SS_LOG"] = ss_log
        subprocess.run(["bash", NETWATCH], env=env, capture_output=True,
                       text=True, timeout=30)
        with open(ss_log) as f:
            reconciles = len(f.read().splitlines())
        # 1 次启动对账 + 2 次事件对账（每段突发一次）。逐行对账会是 1+4=5。
        self.assertEqual(reconciles, 3)


if __name__ == "__main__":
    unittest.main()
