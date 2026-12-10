"""面板首页的版本号直出（v0.1.161）。

背景：iOS 15 Safari 上，页面显示之后再由 JS 插入的文字，会先按回退字体排一遍、约 800ms
后才换成目标字体——登录页那行副标题看起来就是「刚打开是大的、一秒内缩回」。改成服务端
把版本号直接写进 HTML，文字在首次排版时就定下来，没有这一跳。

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
