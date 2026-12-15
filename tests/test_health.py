"""`priv/health.py` 的行为测试（v0.1.81 / P4）。

健康检查的价值在于**判据本身**：哪几项算健康、哪几项算不健康。
这些判据每一条都对应一个真机踩过的坑，所以用假命令把坑逐个构造出来断言。
"""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

import support

GUA = "2409:8a5e:a57:a080:4083:aaff:fe47:3121"


def fake(name, body):
    return name, "#!/bin/sh\n" + body + "\nexit 0\n"


class Env:
    """假根 + 假命令。默认全部健康，用例只改自己关心的那一项。"""

    def __init__(self, *, services_up=True, nft_rules=3,
                 listening=True, resolv=True, converge_failed=False,
                 wan_mode="dhcp", down_unit=""):
        self.td = tempfile.mkdtemp(prefix="dert-health-")
        self.root = os.path.join(self.td, "root")
        self.bin = os.path.join(self.td, "bin")
        os.makedirs(os.path.join(self.root, "etc", "dert"))
        os.makedirs(os.path.join(self.root, "run", "dert"))
        os.makedirs(self.bin)

        with open(os.path.join(self.root, "etc", "dert", "config.json"), "w") as f:
            json.dump({"version": 1, "wan": {"mode": wan_mode}}, f)
        os.makedirs(os.path.join(self.root, "usr", "local", "lib", "dert"))
        with open(os.path.join(self.root, "usr", "local", "lib", "dert", "VERSION"), "w") as f:
            f.write("0.1.81\n")
        with open(os.path.join(self.root, "etc", "resolv.conf"), "w") as f:
            f.write("nameserver 127.0.0.1\n" if resolv else "nameserver 211.138.164.6\n")
        if converge_failed:
            open(os.path.join(self.root, "run", "dert", "converge-failed"), "w").close()

        # 真机上「规则数」统计的是所有含 "dnat ip" 的行（v4 的 "dnat ip to" 与
        # v6 的 "dnat ip6 to" 都算），总数应为 4。这里按总数生成。
        # v0.1.64 起分流用 redirect（目标地址由内核按入接口选），正常 3 条：
        # 白名单 1 + 本机 127.0.0.1 / ::1 各 1
        nft_out = "table inet dert_dns {\n"
        for _ in range(max(nft_rules, 0)):
            nft_out += ("        iifname \"br-lan\" meta l4proto { tcp, udp } "
                        "th dport 53 redirect to :5353\n")
        nft_out += "}\n"

        sc_body = 'exit %d' % (0 if services_up else 1)
        if down_unit:
            sc_body = ('case "$*" in *is-active*%s*) exit 1 ;; esac; exit %d'
                       % (down_unit, 0 if services_up else 1))
        fakes = [
            fake("systemctl", sc_body),
            fake("nft", 'printf "%s" "$FAKE_NFT"'),
            # v0.1.139 起 health.py 查 TCP（-Hltn）：mDNS 也占 UDP 5353，
            # 用 UDP 判断会误报。按参数区分，TCP 侧单独给 FAKE_SS_TCP。
            # v0.1.149 起还查 `-A raw`（sd-radv 的 ipv6-icmp socket）。
            fake("ss", 'case "$*" in *raw*) printf "%s" "$FAKE_SS_RAW" ;; '
                       '*ltn*) printf "%s" "$FAKE_SS_TCP" ;; '
                       '*) printf "%s" "$FAKE_SS" ;; esac'),
            # 按接口返回不同内容：br-lan 与 ppp0 的前缀要能分别断言
            fake("ip", 'case "$*" in *ppp0*) printf "%s" "$FAKE_IP_WAN" ;; '
                       '*) printf "%s" "$FAKE_IP" ;; esac'),
        ]
        for name, body in fakes:
            p = os.path.join(self.bin, name)
            with open(p, "w") as f:
                f.write(body)
            os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)

        self.env_extra = {
            "FAKE_NFT": nft_out,
            "FAKE_SS": "*:5353 *:*\n" if listening else "*:53 *:*\n",
            # health.py 查 TCP：没监听时必须是空输出（它只判断「有没有输出」）
            "FAKE_SS_TCP": "*:5353 *:*\n" if listening else "",
            # sd-radv 的 ICMPv6 raw socket（`ss -H -A raw` 的真机输出形态）
            "FAKE_SS_RAW": "*%br-lan:ipv6-icmp *:*\n",
            "FAKE_IP": ("    inet6 %s/64 scope global dynamic mngtmpaddr\n" % GUA),
            # WAN 默认给一个**不同**的 /64（真机正常态）
            "FAKE_IP_WAN": ("    inet6 2409:8a5e:a54:1fe0:98e6:5c85:448d:46a0/64 "
                            "scope global dynamic mngtmpaddr\n"),
        }

    def run(self):
        env = dict(os.environ)
        env["DERT_FSROOT"] = self.root
        env["PATH"] = self.bin + os.pathsep + env.get("PATH", "")
        env.update(self.env_extra)
        r = subprocess.run([support.PY, os.path.join(support.PRIV, "health.py")],
                           capture_output=True, text=True, env=env, timeout=60)
        return r

    def report(self):
        r = self.run()
        try:
            return json.loads(r.stdout), r.returncode
        except Exception:
            raise AssertionError(f"输出不是 JSON：{r.stdout!r} / {r.stderr!r}")

    def failed_names(self):
        return set(self.report()[0]["failed"])

    def close(self):
        shutil.rmtree(self.td, True)


class RadvStopped(unittest.TestCase):
    """v0.1.149：sd-radv 停机必须能在面板上看见。

    systemd 257.13 的 radv_timeout() 单次 sendmsg 失败就 sd_radv_stop()，
    引擎永久停机、RA 不再发送；客户端保留旧 GUA 但默认路由 30 分钟后过期，
    表现为「有地址但上不了网」，而所有服务都 active。判据是 br-lan 上的
    ipv6-icmp raw socket 消失（sd_radv_stop 会 safe_close 它）。
    """

    def test_missing_radv_socket_is_unhealthy(self):
        e = Env()
        self.addCleanup(e.close)
        e.env_extra["FAKE_SS_RAW"] = ""
        self.assertIn("ipv6:radv_socket", e.failed_names())

    def test_no_global_v6_skips_check(self):
        """IPv6 关着（br-lan 没有全局地址）时不报错，避免误报。"""
        e = Env()
        self.addCleanup(e.close)
        e.env_extra["FAKE_IP"] = ""
        e.env_extra["FAKE_SS_RAW"] = ""
        self.assertNotIn("ipv6:radv_socket", e.failed_names())


class AllHealthy(unittest.TestCase):
    def test_reports_healthy_and_exit_zero(self):
        e = Env()
        self.addCleanup(e.close)
        d, rc = e.report()
        self.assertTrue(d["healthy"], f"应全绿，实际失败：{d['failed']}")
        self.assertEqual(rc, 0)
        self.assertEqual(d["failed"], [])
        self.assertEqual(d["passed"], d["total"])


class DetectsProblems(unittest.TestCase):
    """每一项失败都要被单独识别出来——这些判据各自对应一个真机踩过的坑。"""

    def _failed(self, **kw):
        e = Env(**kw)
        self.addCleanup(e.close)
        d, rc = e.report()
        self.assertFalse(d["healthy"])
        self.assertEqual(rc, 1, "不健康时退出码必须是 1，监控才看得到")
        return e.failed_names()

    def test_service_down(self):
        self.assertIn("service:dnsmasq", self._failed(services_up=False))

    def test_nft_rule_count_wrong(self):
        # 直接写 table 定义是「追加」不是「替换」，真机曾堆到 20 条
        self.assertIn("nft:dert_dns_rules", self._failed(nft_rules=8))

    def test_v6_target_check_removed(self):
        """v0.1.147：分流改用 redirect 后表里没有 v6 目标，旧检查长期误报，已删。

        真机 2026-12-03：br-lan 有 GUA、表里全是 `redirect to :5353`，
        `nft:v6_target` 永远报「没有 v6 目标」——面板长期显示「部分异常」，
        会把真正的问题（比如 mark 漂移）淹掉。
        """
        e = Env()
        self.addCleanup(e.close)
        self.assertNotIn("nft:v6_target", e.failed_names())

    def test_lan_wan_same_prefix(self):
        """LAN 与 WAN 同前缀必须报红。

        真机 2026-11-14 08:39：运营商委派 PD 是 /60，WAN 的 IA_NA 地址落在
        第一个 /64 里，networkd 又把这个 /64 分给 br-lan。路由表两条相同的
        /64，选路优先 ppp0，发往 LAN 客户端的包全被送进 WAN，LAN 的 v6 全断。
        这种状态从服务状态、nft、DNS 上看都"正常"，只有比对前缀才看得出来。
        """
        e = Env()
        self.addCleanup(e.close)
        # WAN 与 LAN 用同一个 /64
        e.env_extra["FAKE_IP_WAN"] = (
            "    inet6 2409:8a5e:a57:a080:98e6:5c85:448d:46a0/64 "
            "scope global dynamic mngtmpaddr\n")
        d, rc = e.report()
        self.assertIn("ipv6:lan_wan_prefix", d["failed"])
        self.assertEqual(rc, 1)

    def test_5353_not_listening(self):
        self.assertIn("dns:5353_listening", self._failed(listening=False))

    def test_resolv_conf_not_pointing_local(self):
        # pppd 的 usepeerdns 会改写 resolv.conf → 路由器自身绕过 dnsmasq
        self.assertIn("dns:resolv_conf", self._failed(resolv=False))

    def test_resolv_conf_with_extra_nameserver_is_unhealthy(self):
        """子串匹配会被「还挂着运营商 DNS」骗过——glibc 可能用第二条。"""
        e = Env()
        self.addCleanup(e.close)
        with open(os.path.join(e.root, "etc", "resolv.conf"), "w") as f:
            f.write("nameserver 127.0.0.1\nnameserver 211.138.164.6\n")
        self.assertIn("dns:resolv_conf", e.failed_names())

    def test_resolv_conf_prefix_match_is_unhealthy(self):
        e = Env()
        self.addCleanup(e.close)
        with open(os.path.join(e.root, "etc", "resolv.conf"), "w") as f:
            f.write("nameserver 127.0.0.10\n")
        self.assertIn("dns:resolv_conf", e.failed_names())

    def test_converge_failed_marker(self):
        self.assertIn("state:converge_failed", self._failed(converge_failed=True))



class PppoeOptional(unittest.TestCase):
    """dert-pppoe 只在 PPPoE 上网时才是必须项（与 applyops.degraded_services 同判据）。

    此前无条件检查：DHCP/静态 WAN 用户 dert-pppoe 本来就不运行，health 永远
    healthy=false，真正的问题会被这条常驻误报淹掉。
    """

    def test_pppoe_down_is_unhealthy_on_pppoe(self):
        e = Env(wan_mode="pppoe", down_unit="dert-pppoe")
        self.addCleanup(e.close)
        self.assertIn("service:dert-pppoe", e.failed_names())

    def test_pppoe_down_skipped_on_dhcp(self):
        e = Env(wan_mode="dhcp", down_unit="dert-pppoe")
        self.addCleanup(e.close)
        self.assertNotIn("service:dert-pppoe", e.failed_names())


class OutputContract(unittest.TestCase):
    def test_has_expected_fields(self):
        e = Env()
        self.addCleanup(e.close)
        d, _ = e.report()
        for k in ("ok", "healthy", "passed", "total", "failed", "checks", "checked_at"):
            self.assertIn(k, d)
        for c in d["checks"]:
            self.assertIn("name", c)
            self.assertIn("ok", c)

    def test_quiet_mode_prints_only_failures(self):
        e = Env(services_up=False)
        self.addCleanup(e.close)
        env = dict(os.environ)
        env["DERT_FSROOT"] = e.root
        env["PATH"] = e.bin + os.pathsep + env.get("PATH", "")
        env.update(e.env_extra)
        r = subprocess.run([support.PY, os.path.join(support.PRIV, "health.py"), "--quiet"],
                           capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertIn("service:", r.stdout)
        self.assertNotIn("{", r.stdout, "--quiet 不应输出 JSON")


class MarkDrift(unittest.TestCase):
    """盘上 nft 的 dns_bypass mark 必须等于内核 ip rule 9000 的 OutputMark。

    真机 2026-12-03：sing-box 升到 1.14.7 后重启，内核的 mark 换成 0x2024，
    盘上还是 1.14.6 的 0x08000000——dnsmasq 上游落进 tun0 被 hijack 成 fakeip，
    非白名单设备的外网域名全断，而**所有服务都是 active**。这条检查是唯一能在
    面板上看见它的地方。
    """

    def _checks(self, disk, live):
        sys.path.insert(0, support.PRIV)
        import health  # noqa: E402
        td = tempfile.mkdtemp(prefix="dert-mark-")
        self.addCleanup(shutil.rmtree, td, True)
        os.makedirs(os.path.join(td, "etc", "nftables.d"))
        with open(os.path.join(td, "etc", "nftables.d", "dert-base.nft"), "w") as f:
            f.write("table inet dert_base {\n  chain dns_bypass {\n"
                    "    meta l4proto { tcp, udp } th dport 53 meta mark set %s\n"
                    "  }\n}\n" % disk)
        old_fs, old_run = health._FS, health.run
        health._FS = td
        health.run = lambda args, timeout=8: (0, live)
        try:
            checks = []
            health.mark_checks(checks)
            return checks
        finally:
            health._FS, health.run = old_fs, old_run

    def test_drift_is_reported(self):
        c = self._checks("0x08000000",
                         "9000:\tfrom all fwmark 0x2024/0x2025 goto 9002\n")
        self.assertEqual(len(c), 1)
        self.assertFalse(c[0]["ok"], "盘上与内核不一致必须报红")
        self.assertIn("0x08000000", c[0]["detail"])
        self.assertIn("0x2024", c[0]["detail"])

    def test_consistent_is_ok(self):
        c = self._checks("0x00002024",
                         "9000:\tfrom all fwmark 0x2024/0x2025 goto 9002\n")
        self.assertTrue(c[0]["ok"])

    def test_skips_when_singbox_down(self):
        # 没有 9000 规则（sing-box 停着）不是故障，跳过而不是误报
        c = self._checks("0x00002024", "")
        self.assertTrue(c[0]["ok"])
        self.assertIn("跳过", c[0]["detail"])


if __name__ == "__main__":
    unittest.main()
