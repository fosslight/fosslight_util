# Copyright (c) 2021 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0

import os

import pytest

from fosslight_util.write_yaml import create_yaml_with_ossitem, write_yaml
from tests import constants


def test_write_yaml(scan_item):
    # given
    output_dir = os.path.join(constants.TEST_RESULT_DIR, "yaml")
    output_file = os.path.join(output_dir, 'FL-TEST_yaml.yaml')

    # when
    success, _, output = write_yaml(output_file, scan_item)

    # then
    assert success is True
    assert output_file in output


@pytest.mark.parametrize("paths, expected", [
    ([None, "src/a.c"], "src/a.c"),
    (["src/a.c", None], "src/a.c"),
    ([None, None], None),
    (["src/a.c", None, "src/b.c"], ["src/a.c", "src/b.c"]),
])
def test_merge_source_paths(paths, expected):
    result = {}
    for path in paths:
        item = {"name": "demo"}
        if path is not None:
            item["source path"] = path
        create_yaml_with_ossitem(item, result)

    assert result == {"demo": [{} if expected is None else {"source path": expected}]}
