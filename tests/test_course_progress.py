# -*- coding: utf-8 -*-
"""课程任务点进度解析测试。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from api.decode import decode_course_progress  # noqa: E402


class CourseProgressTestCase(unittest.TestCase):
    def test_parse_done_and_total(self):
        html = '<h2 class="xs_head_name">已完成任务点: <span>13</span>/129</h2>'
        self.assertEqual(
            decode_course_progress(html),
            {"done": 13, "total": 129, "percent": 10},
        )

    def test_parse_without_spaces(self):
        html = '<h2 class="xs_head_name">已完成任务点：8/129</h2>'
        self.assertEqual(
            decode_course_progress(html),
            {"done": 8, "total": 129, "percent": 6},
        )

    def test_missing_header_returns_empty(self):
        self.assertEqual(decode_course_progress("<html></html>"), {})
        self.assertEqual(
            decode_course_progress('<h2 class="xs_head_name">目录</h2>'),
            {},
        )


if __name__ == "__main__":
    unittest.main()
