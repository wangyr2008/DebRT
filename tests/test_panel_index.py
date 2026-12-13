"""面板首页的版本号直出（v0.1.161）。

背景（v0.1.163 订正）：直出是 v0.1.161 为「登录页副标题加载后约 0.8 秒缩一下」加的，
当时的理由是「JS 插入的文字会先按回退字体排一遍」。iPhone 真机取证证明这个理由不成立
——文字一开始就在 HTML 里照样跳；那一跳的修复在 app.css 的 .ru-lsub（守卫 P3-38）。
直出本身仍然值得留：版本号随 HTML 一起到，登录卡不会先闪一下不带版本号的「管理后台」，
也不依赖 JS 执行。

这里断言的是 `index_html()` 的产物（输入 → 输出），不是源码里有没有某段字符串。
"""
import os
import sys
import unittest

import support

sys.path.insert(0, os.path.join(support.ROOT, "panel"))
import dert_panel  # noqa: E402

MARK = '<div class="ru-lsub" id="ru-lsub">管理后台</div>'


class IndexHtmlTest(unittest.TestCase):
    def test_injects_version(self):
        out = dert_panel.index_html("<p>%s</p>" % MARK, "0.1.161")
        self.assertIn("管理后台 · v0.1.161", out)
        self.assertNotIn(MARK, out)

    def test_empty_version_keeps_markup(self):
        self.assertEqual(dert_panel.index_html(MARK, ""), MARK)

    def test_missing_mark_is_noop(self):
        html = "<div>改版了</div>"
        self.assertEqual(dert_panel.index_html(html, "0.1.161"), html)

    def test_real_index_still_has_mark(self):
        """真实 index.html 必须含这个标记：改版改掉它，直出会静默退回 JS 写入。"""
        p = os.path.join(support.ROOT, "panel", "static", "index.html")
        with open(p, encoding="utf-8") as f:
            html = f.read()
        self.assertIn(MARK, html)


if __name__ == "__main__":
    unittest.main()
