#!/usr/bin/env python3
"""性能基线收编（v0.1.145）：sysctl 静态文件与 qdisc-apply 的内容断言。

这些是「跨文件约定」（文件在 network/sysctl 与 priv/，消费方分别是 systemd-sysctl
与 tc），不跑真机没法行为化——用文件内容断言锁住关键值。改任何一个数之前，先想
清楚为什么。
"""

import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SYSCTL = os.path.join(ROOT, "network", "sysctl", "70-dert.conf")
QDISC = os.path.join(ROOT, "priv", "qdisc-apply")


class TestSysctlBaseline(unittest.TestCase):
    """70-dert.conf：sing-box 共存键 + v0.1.145 性能基线。"""

    def setUp(self):
        with open(SYSCTL, encoding="utf-8") as f:
            self.body = f.read()

    def test_bbr_and_fq(self):
        # 只影响本机发起的 TCP（sing-box 隧道/Tailscale）；LAN 转发不经本机栈
        self.assertIn("net.ipv4.tcp_congestion_control = bbr", self.body)
        self.assertIn("net.core.default_qdisc = fq", self.body)

    def test_buffers_4m(self):
        self.assertIn("net.core.rmem_max = 4194304", self.body)
        self.assertIn("net.core.wmem_max = 4194304", self.body)

    def test_softirq_budget_and_backlog(self):
        # softnet_stat 实证 CPU3 dropped 50 / time_squeeze 605，翻倍消除
        self.assertIn("net.core.netdev_budget = 600", self.body)
        self.assertIn("net.core.netdev_max_backlog = 4096", self.body)

    def test_rfs_flow_entries_paired_with_qdisc_apply(self):
        # 32768 与 qdisc-apply 的队列配额（8192×N）配对，见该脚本 RPS 块注释
        self.assertIn("net.core.rps_sock_flow_entries = 32768", self.body)

    def test_mtu_probing(self):
        self.assertIn("net.ipv4.tcp_mtu_probing = 1", self.body)

    def test_keeps_coexistence_keys(self):
        # 收编新键不能把共存必需的旧键挤掉（sing-box 共存要求，见 COEXISTENCE.md）
        self.assertIn("net.ipv4.ip_forward = 1", self.body)
        self.assertIn("net.ipv4.conf.all.rp_filter = 0", self.body)


class TestQdiscApplyBaseline(unittest.TestCase):
    """qdisc-apply：overhead/ack-filter + RPS/ring 基线块。"""

    def setUp(self):
        with open(QDISC, encoding="utf-8") as f:
            self.src = f.read()

    def test_overhead_26_for_pppoe(self):
        # 8B(PPPoE+PPP) 内核可见，线上还有 ETH 14 + FCS 4；无 VLAN 实证（tcpdump）
        self.assertIn('OH="overhead 26"', self.src)
        self.assertNotIn('OH="overhead 8"', self.src)

    def test_ack_filter_on_egress_only(self):
        # 1:9 非对称链路的 ACK 合并；ifb0 ingress 是下行数据方向，滤 ACK 无意义
        self.assertIn("besteffort nat ack-filter $OH", self.src)
        self.assertNotIn("ingress nat ack-filter", self.src)

    def test_rps_block_before_qos_early_exit(self):
        # 性能基线不随 QoS 开关消失：RPS/ring 块必须在 ENABLED 早退之前
        self.assertLess(self.src.index("RPS/RFS + ring buffer"),
                        self.src.index('if [ "$ENABLED" != "on" ]'))

    def test_rps_mask_computed_from_nproc(self):
        # 掩码按机器现算（不同硬件核数不同），不许写死
        self.assertIn("CORES=$(nproc)", self.src)
        self.assertIn("(1 << CORES) - 1", self.src)
        self.assertNotIn("RPS_MASK=", self.src)  # 旧的手工单元写法不许回来

    def test_rps_covers_wan_physical_port(self):
        # pppoe 模式下 WAN_DEV=ppp0 是虚拟口，单队列瓶颈在 WAN 物理口——
        # 设备列表若按 lan 过滤会把物理 WAN 口漏掉（真机 2026-11-30 实录）
        self.assertNotIn('if p.get("lan")', self.src)

    def test_ring_takes_min_of_driver_max(self):
        # 驱动上限各网卡不同，写死 1024 会在小上限驱动上报错
        self.assertIn("TGT=$(( MAX < 1024 ? MAX : 1024 ))", self.src)
        self.assertIn("ethtool -G", self.src)


if __name__ == "__main__":
    unittest.main()
