# Copyright (c) 2026 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0

import unittest

from fosslight_util.merge import _ReportSourceItem, merge_results_by_folder


class TestFolderComments(unittest.TestCase):
    def merge(self, comments):
        items = []
        for index, comment in enumerate(comments):
            item = _ReportSourceItem(f"src/{index}.c")
            item.comment = comment
            items.append(item)
        merged, = merge_results_by_folder(items)
        self.assertEqual(merged.source_name_or_path, f"src ({len(items)})")
        return merged.oss_items[0].comment

    def test_overlapping_detections(self):
        base = "Detected: unknown-license-reference"
        comments = [base] * 263 + [base + ", MIT"] + [""] * 3
        self.assertEqual(self.merge(comments), base + ", MIT")

    def test_preserve_expression_and_comment_order(self):
        comments = ["note, one / Detected: MIT OR ISC, MIT / review",
                    "Detected: MIT, Apache-2.0 / note, one"]
        self.assertEqual(self.merge(comments), "note, one / Detected: MIT OR ISC, MIT, Apache-2.0 / review")

    def test_plain_comments(self):
        self.assertEqual(self.merge(["", "one, two / three", "three"]), "one, two / three")
