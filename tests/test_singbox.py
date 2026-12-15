"""`priv/singbox.py` 的行为测试（v0.1.85 / P2-5）。

sing-box 是"控制面"域（服务开关、订阅地址、自动更新、面板地址），
DebRT 不管它的流量路径。这里用假根 + 假命令验证它**读对了什么、写对了什么**。

重点覆盖三个踩过的坑：
  · `clash_api` 新版在 `services[type=api]`，且 listen/listen_port 是两个字段
  · `sub-set` 的 URL 必须拒绝内网地址
  · `schedule` 写 cron 要保留其它行，只替换 sb update 那一行
"""
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

import support


def load():
    if support.PRIV not in sys.path:
        sys.path.insert(0, support.PRIV)
    import privlib  # noqa: E402
    import singbox  # noqa: E402
    return privlib, singbox


class Base(unittest.TestCase):
    def setUp(self):
        self.P, self.S = load()
        self.td = tempfile.mkdtemp(prefix="dert-sb-")
        self.addCleanup(shutil.rmtree, self.td, True)
        self.root = os.path.join(self.td, "root")
        self.bin = os.path.join(self.td, "bin")
        for d in ("etc/sing-box", "var/lib/sing-box", "etc/cron.d",
                  "var/lib/dert", "etc/dert"):
            os.makedirs(os.path.join(self.root, d), exist_ok=True)
        os.makedirs(self.bin, exist_ok=True)

        # 让模块内的 _FS / SB / CRON 指向假根。
        # **必须保存原值并在 tearDown 恢复**：这些是模块级变量，不恢复会污染
        # 其它测试模块（privlib 是共享的）。
        self._saved = {
            "S._FS": self.S._FS, "S.SB": self.S.SB,
            "S.SB_VAR": self.S.SB_VAR, "S.CRON": self.S.CRON,
            "P.VAR": self.P.VAR, "P.ETC": self.P.ETC,
            "PATH": os.environ.get("PATH", ""),
        }
        self.S._FS = self.root
        self.S.SB = self.root + "/etc/sing-box"
        self.S.SB_VAR = self.root + "/var/lib/sing-box"
        self.S.CRON = self.root + "/etc/cron.d/sing-box"
        self.P.VAR = self.root + "/var/lib/dert"
        self.P.ETC = self.root + "/etc/dert"

    def tearDown(self):
        sv = self._saved
        self.S._FS = sv["S._FS"]
        self.S.SB = sv["S.SB"]
        self.S.SB_VAR = sv["S.SB_VAR"]
        self.S.CRON = sv["S.CRON"]
        self.P.VAR = sv["P.VAR"]
        self.P.ETC = sv["P.ETC"]
        os.environ["PATH"] = sv["PATH"]

    def fake_bin(self, name, body):
        p = os.path.join(self.bin, name)
        with open(p, "w") as f:
            f.write("#!/bin/sh\n" + body + "\n")
        os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)

    def write(self, rel, content):
        p = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(content if isinstance(content, str) else json.dumps(content))

    def read(self, rel):
        with open(os.path.join(self.root, rel), encoding="utf-8") as f:
            return f.read()

    def call(self, fn, *a, stdin=None):
        old_stdin = sys.stdin
        sys.stdin = io.StringIO(stdin or "")
        buf = io.StringIO()
        try:
            with redirect_stdout(buf):
                fn(*a)
        finally:
            sys.stdin = old_stdin
        return json.loads(buf.getvalue())


class Status(Base):
    def setUp(self):
        super().setUp()
        self.fake_bin("sing-box", 'echo "sing-box version 1.14.4"; echo')
        # systemctl show --property=MainPID 要有输出，否则 uptime 取不到
        self.fake_bin("systemctl",
                      'case "$*" in *"MainPID"*) echo 4242 ;; esac; exit 0')
        self.fake_bin("ps", 'echo 3600')
        os.environ["PATH"] = self.bin + os.pathsep + os.environ.get("PATH", "")

    def test_reports_installed_and_active(self):
        self.write("etc/sing-box/config.json", {})
        d = self.call(self.S.act_status)
        self.assertTrue(d["installed"])
        self.assertTrue(d["active"])
        self.assertEqual(d["version"], "1.14.4")
        self.assertEqual(d["uptime_s"], 3600)

    def test_api_controller_from_services_and_port(self):
        """新版把 API 放 services[type=api]，且 listen 与 listen_port 是两个字段。"""
        self.write("etc/sing-box/config.json", {
            "services": [{"type": "api", "listen": "0.0.0.0", "listen_port": 9090}],
        })
        d = self.call(self.S.act_status)
        self.assertEqual(d["dashboard"]["controller"], "0.0.0.0:9090",
                         "只取 listen 会拼出 host:0.0.0.0 死链")

    def test_api_controller_from_legacy_clash_api(self):
        self.write("etc/sing-box/config.json", {
            "experimental": {"clash_api": {"external_controller": "127.0.0.1:9090"}},
        })
        d = self.call(self.S.act_status)
        self.assertEqual(d["dashboard"]["controller"], "127.0.0.1:9090")

    def test_subscription_url_masked(self):
        self.write("etc/sing-box/config.url",
                   "https://sub.example.com/link/abcdefghijklmnop\n")
        d = self.call(self.S.act_status)
        self.assertTrue(d["url_set"])
        self.assertIn("sub.example.com", d["url_masked"])
        self.assertIn("…", d["url_masked"], "路径中段应被省略")
        self.assertNotIn("abcdefghijklmnop", d["url_masked"])

    def test_autoupdate_time_parsed_from_cron(self):
        self.write("etc/cron.d/sing-box",
                   "SHELL=/bin/sh\n0 4 * * * root /usr/local/bin/sb update\n")
        d = self.call(self.S.act_status)
        self.assertTrue(d["autoupdate"]["on"])
        self.assertEqual(d["autoupdate"]["time"], "04:00")

    def test_tailscale_endpoint_detected(self):
        self.write("etc/sing-box/config.json", {
            "endpoints": [{"type": "tailscale", "hostname": "ts-node"}],
        })
        d = self.call(self.S.act_status)
        self.assertTrue(d["endpoint"]["present"])
        self.assertEqual(d["endpoint"]["hostname"], "ts-node")


class SubSet(Base):
    def test_accepts_public_https(self):
        d = self.call(self.S.act_sub_set, stdin=json.dumps({"url": "https://sub.example.com/x"}))
        self.assertTrue(d["ok"])
        self.assertEqual(self.read("etc/sing-box/config.url").strip(),
                         "https://sub.example.com/x")

    def test_strips_spaces(self):
        self.call(self.S.act_sub_set, stdin=json.dumps({"url": " https://a.example.com/x "}))
        self.assertEqual(self.read("etc/sing-box/config.url").strip(),
                         "https://a.example.com/x")

    def test_rejects_non_http(self):
        with self.assertRaises(SystemExit):
            buf = io.StringIO()
            with redirect_stdout(buf):
                old = sys.stdin
                sys.stdin = io.StringIO(json.dumps({"url": "ftp://x/y"}))
                try:
                    self.S.act_sub_set()
                finally:
                    sys.stdin = old
        self.assertEqual(json.loads(buf.getvalue())["code"], "SB_URL_BAD")

    def test_rejects_private_host(self):
        """URL 指向内网必须拒绝——否则路由器会替内网地址发请求。"""
        buf = io.StringIO()
        with self.assertRaises(SystemExit):
            with redirect_stdout(buf):
                old = sys.stdin
                sys.stdin = io.StringIO(json.dumps({"url": "https://192.168.1.1/x"}))
                try:
                    self.S.act_sub_set()
                finally:
                    sys.stdin = old
        self.assertEqual(json.loads(buf.getvalue())["code"], "SB_URL_BAD")

    def test_rejects_empty(self):
        with self.assertRaises(SystemExit):
            self.call(self.S.act_sub_set, stdin=json.dumps({"url": ""}))


class Schedule(Base):
    def test_sets_cron_entry(self):
        d = self.call(self.S.act_schedule, stdin=json.dumps({"time": "04:30"}))
        self.assertEqual(d["time"], "04:30")
        txt = self.read("etc/cron.d/sing-box")
        self.assertIn("30 4 * * * root /usr/local/bin/sb update", txt)
        self.assertIn("SHELL=/bin/sh", txt)

    def test_off_removes_only_our_line(self):
        self.write("etc/cron.d/sing-box",
                   "SHELL=/bin/sh\n5 6 * * * root /usr/bin/other-job\n"
                   "0 4 * * * root /usr/local/bin/sb update\n")
        self.call(self.S.act_schedule, stdin=json.dumps({"time": "off"}))
        txt = self.read("etc/cron.d/sing-box")
        self.assertNotIn("sb update", txt)
        self.assertIn("other-job", txt, "其它任务的 cron 行必须保留")

    def test_off_deletes_file_when_only_ours(self):
        self.write("etc/cron.d/sing-box", "0 4 * * * root /usr/local/bin/sb update\n")
        self.call(self.S.act_schedule, stdin=json.dumps({"time": "off"}))
        self.assertFalse(os.path.exists(os.path.join(self.root, "etc/cron.d/sing-box")))

    def test_rejects_bad_time(self):
        for bad in ("25:00", "04:60", "4:5", "0400", "abc"):
            with self.subTest(bad=bad):
                with self.assertRaises(SystemExit):
                    self.call(self.S.act_schedule, stdin=json.dumps({"time": bad}))

    def test_on_preserves_other_jobs_and_custom_env(self):
        """开启自动更新不能整文件覆盖：其它任务的 cron 行必须保留。"""
        self.write("etc/cron.d/sing-box",
                   "SHELL=/bin/sh\nPATH=/opt/bin:/usr/bin\n"
                   "5 6 * * * root /usr/bin/other-job\n"
                   "0 4 * * * root /usr/local/bin/sb update\n")
        self.call(self.S.act_schedule, stdin=json.dumps({"time": "03:15"}))
        txt = self.read("etc/cron.d/sing-box")
        self.assertIn("5 6 * * * root /usr/bin/other-job", txt)
        self.assertIn("15 3 * * * root /usr/local/bin/sb update", txt)
        self.assertNotIn("0 4 * * * root /usr/local/bin/sb update", txt)
        self.assertEqual(txt.count("SHELL="), 1)
        self.assertIn("PATH=/opt/bin:/usr/bin", txt, "已有的 PATH 行不能重复/覆盖")

    def test_off_deletes_file_when_only_env_left(self):
        """只剩 SHELL=/PATH= 这类环境变量行时不能留下无任务的孤儿 cron 文件。"""
        self.write("etc/cron.d/sing-box",
                   "SHELL=/bin/sh\n"
                   "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n"
                   "0 4 * * * root /usr/local/bin/sb update\n")
        self.call(self.S.act_schedule, stdin=json.dumps({"time": "off"}))
        self.assertFalse(os.path.exists(
            os.path.join(self.root, "etc/cron.d/sing-box")))


class Check(Base):
    """`check` 必须按版本号比较，不能字符串相等（本地更新时会误报有新版本）。"""

    def _stub(self, cur_ver, latest_tag):
        self.fake_bin("sing-box", 'echo "sing-box version %s"' % cur_ver)
        self.fake_bin("curl",
                      'printf "https://github.com/SagerNet/sing-box/releases/tag/v%s"'
                      % latest_tag)
        os.environ["PATH"] = self.bin + os.pathsep + os.environ.get("PATH", "")

    def test_local_newer_reports_up_to_date(self):
        self._stub("1.15.0", "1.14.7")
        d = self.call(self.S.act_check)
        self.assertTrue(d["up_to_date"])
        self.assertEqual(d["latest"], "1.14.7")

    def test_newer_release_detected(self):
        self._stub("1.14.6", "1.14.7")
        d = self.call(self.S.act_check)
        self.assertFalse(d["up_to_date"])

    def test_same_version_up_to_date(self):
        self._stub("1.14.7", "1.14.7")
        d = self.call(self.S.act_check)
        self.assertTrue(d["up_to_date"])


class DashSet(Base):
    def test_sets_url(self):
        self.call(self.S.act_dash_set, stdin=json.dumps({"url": "https://dash.example.com"}))
        self.assertEqual(self.read("var/lib/dert/singbox-dash-url").strip(),
                         "https://dash.example.com")

    def test_clear_removes_file(self):
        self.write("var/lib/dert/singbox-dash-url", "https://x\n")
        d = self.call(self.S.act_dash_set, stdin=json.dumps({"url": ""}))
        self.assertIn("已清除", d["message"])
        self.assertFalse(os.path.exists(
            os.path.join(self.root, "var/lib/dert/singbox-dash-url")))

    def test_rejects_non_http(self):
        with self.assertRaises(SystemExit):
            self.call(self.S.act_dash_set, stdin=json.dumps({"url": "javascript:alert(1)"}))


class Controls(Base):
    """服务开关：`_require_unit` 必须看输出内容，不只看返回码。"""

    def _path(self):
        os.environ["PATH"] = self.bin + os.pathsep + os.environ.get("PATH", "")

    def test_ctl_rejects_when_unit_not_listed(self):
        # `systemctl list-unit-files <不存在>` 也返回 0，只打印 "0 unit files listed."
        self.fake_bin("systemctl", 'echo "0 unit files listed."; exit 0')
        self._path()
        buf = io.StringIO()
        with self.assertRaises(SystemExit) as cm:
            with redirect_stdout(buf):
                self.S.act_ctl("start")
        self.assertEqual(cm.exception.code, 1)
        self.assertEqual(json.loads(buf.getvalue())["code"], "SB_NOT_INSTALLED")

    def test_autostart_rejects_when_unit_not_listed(self):
        self.fake_bin("systemctl", 'echo "0 unit files listed."; exit 0')
        self._path()
        buf = io.StringIO()
        with self.assertRaises(SystemExit):
            with redirect_stdout(buf):
                self.S.act_autostart("on")
        self.assertEqual(json.loads(buf.getvalue())["code"], "SB_NOT_INSTALLED")

    def test_ctl_succeeds_when_unit_present(self):
        self.fake_bin("systemctl", 'echo "sing-box.service enabled enabled"; exit 0')
        self._path()
        d = self.call(self.S.act_ctl, "start")
        self.assertTrue(d["ok"])

    def test_autostart_reports_enable_failure(self):
        self.fake_bin("systemctl",
                      'case "$1" in list-unit-files) echo "sing-box.service enabled enabled"; exit 0 ;; esac; exit 1')
        self._path()
        buf = io.StringIO()
        with self.assertRaises(SystemExit) as cm:
            with redirect_stdout(buf):
                self.S.act_autostart("on")
        self.assertEqual(cm.exception.code, 1)
        self.assertEqual(json.loads(buf.getvalue())["code"], "SB_CTL_FAIL")


if __name__ == "__main__":
    unittest.main()
