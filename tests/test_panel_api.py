"""`panel/api.py` 的状态/设备缓存行为（并发与失效）。

- 缓存过期瞬间多个请求并发到达：只允许一个线程去跑 `priv status`（single-flight）。
- 缓存里的原始快照不能被每请求字段（version/stats/wanq）原地污染。
- 设备列表的静态绑定短缓存：命中不重复 config-get，保存配置后立刻失效。
"""
import json
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "panel"))

import api  # noqa: E402


class _Patched(unittest.TestCase):
    def setUp(self):
        self._saved = (api.MOCK, api.priv, api.sysinfo.cpu_pct, api.sysinfo.temp_cpu,
                       api.sysinfo.mem_pct, api.sysinfo.uptime_s, api.sysinfo.leases)
        self.calls = []
        self.status_calls = 0
        self._lock = threading.Lock()

        def fake_priv(*args, **kw):
            if args and args[0] == "status":
                with self._lock:
                    self.status_calls += 1
                time.sleep(0.15)
                return {"wan": {"state": "up", "dns": []}, "leases_count": 1}
            if args and args[0] == "config-get":
                self.calls.append(args)
                return {"config": {"static": [{"mac": "aa:bb:cc:dd:ee:ff"}]}}
            if args and args[0] == "config-set":
                return {"ok": True, "message": "已保存"}
            return {"ok": True}

        api.MOCK = False
        api.priv = fake_priv
        api.sysinfo.cpu_pct = lambda: None
        api.sysinfo.temp_cpu = lambda: None
        api.sysinfo.mem_pct = lambda: None
        api.sysinfo.uptime_s = lambda: None
        api.sysinfo.leases = lambda static: []
        api._invalidate_caches()

    def tearDown(self):
        (api.MOCK, api.priv, api.sysinfo.cpu_pct, api.sysinfo.temp_cpu,
         api.sysinfo.mem_pct, api.sysinfo.uptime_s, api.sysinfo.leases) = self._saved
        api._invalidate_caches()


class StatusCache(_Patched):
    def test_concurrent_cold_requests_single_flight(self):
        n = 5
        barrier = threading.Barrier(n)
        out = []

        def worker():
            barrier.wait()
            code, st, _ = api.get_status({}, {})
            out.append((code, st))

        threads = [threading.Thread(target=worker) for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(self.status_calls, 1, "冷缓存并发请求应只采集一次")
        self.assertEqual(len(out), n)
        for code, st in out:
            self.assertEqual(code, 200)
            self.assertEqual(st["wan"]["state"], "up")

    def test_cached_snapshot_is_not_mutated_per_request(self):
        api.get_status({}, {})
        snap = api._status_cache["data"]
        self.assertNotIn("version", snap)
        self.assertNotIn("stats", snap)
        self.assertNotIn("wanq", snap)


class LeasesCache(_Patched):
    def test_static_bindings_cached_and_invalidated_on_save(self):
        api.get_leases({}, {})
        api.get_leases({}, {})
        self.assertEqual(len([c for c in self.calls if c[0] == "config-get"]), 1)
        api.post_config_section("static", json.dumps({"list": []}).encode())
        api.get_leases({}, {})
        self.assertEqual(len([c for c in self.calls if c[0] == "config-get"]), 2,
                         "保存配置后静态绑定缓存应立即失效")


if __name__ == "__main__":
    unittest.main()
