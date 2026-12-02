# Copyright (c) 2026 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0
"""excluding_files() must keep wildcards when stripping a trailing slash."""

from pathlib import Path

import pytest

from fosslight_util.exclude import excluding_files


def _tree(tmp_path: Path) -> Path:
    (tmp_path / "build_out").mkdir()
    (tmp_path / "build_out" / "a.c").write_text("int a;\n", encoding="utf-8")
    (tmp_path / "build_report.c").write_text("int r;\n", encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize(
    "pattern,expected",
    [
        ("build*/", ["build_out/a.c"]),
        ("build*/*", ["build_out/a.c"]),
        ("build*", ["build_out/a.c", "build_report.c"]),
        ("build_out/", ["build_out/a.c"]),
        ("build_out//", ["build_out/a.c"]),
        ("build*//", ["build_out/a.c"]),
        ("build*//*", ["build_out/a.c"]),
    ],
)
def test_excluding_files_keeps_wildcard_when_stripping_slash(tmp_path, pattern, expected):
    root = _tree(tmp_path)
    assert excluding_files([pattern], str(root)) == expected
