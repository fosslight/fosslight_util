# -*- coding: utf-8 -*-
# Copyright (c) 2026 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0
import io
import os
import tarfile

from fosslight_util.download import _tar_extractall_safe


def _add(tf, name, data=b"x", type_=tarfile.REGTYPE, linkname="", mode=0o644):
    info = tarfile.TarInfo(name)
    info.type = type_
    info.linkname = linkname
    info.mode = mode
    if type_ == tarfile.REGTYPE:
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    else:
        tf.addfile(info)


def test_crafted_tarball_cannot_write_outside_destination(tmp_path):
    archive = tmp_path / "crafted.tar.gz"
    dest = tmp_path / "out"
    dest.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        os.symlink(outside, dest / "planted")
    except (OSError, NotImplementedError):
        pass
    with tarfile.open(archive, "w:gz") as tf:
        _add(tf, "pkg/ok.txt", b"ok")
        _add(tf, "../evil.txt")
        _add(tf, str(tmp_path / "abs.txt"))
        _add(tf, "pkg/../../evil2.txt")
        _add(tf, "planted/evil3.txt")
        _add(tf, "pkg/link", type_=tarfile.SYMTYPE, linkname="../../outside")
        _add(tf, "pkg/hard", type_=tarfile.LNKTYPE, linkname="../outside/secret")
        _add(tf, "pkg/fifo", type_=tarfile.FIFOTYPE)
        _add(tf, "pkg/inner", type_=tarfile.SYMTYPE, linkname="ok.txt")
        _add(tf, "sub/up", type_=tarfile.SYMTYPE, linkname="../pkg/ok.txt")
        _add(tf, "pkg/setuid", mode=0o4755)
    _tar_extractall_safe(str(archive), "r:gz", str(dest))
    assert (dest / "pkg" / "ok.txt").read_bytes() == b"ok"
    assert not (tmp_path / "evil.txt").exists()
    assert not (tmp_path / "abs.txt").exists()
    assert not (tmp_path / "evil2.txt").exists()
    assert not (outside / "evil3.txt").exists()
    assert not os.path.lexists(dest / "pkg" / "link")
    assert not os.path.lexists(dest / "pkg" / "hard")
    assert not os.path.lexists(dest / "pkg" / "fifo")
    assert os.readlink(dest / "pkg" / "inner") == "ok.txt"
    assert os.readlink(dest / "sub" / "up") == "../pkg/ok.txt"
    assert os.stat(dest / "pkg" / "setuid").st_mode & 0o7000 == 0


def test_symlink_chain_created_by_archive_cannot_escape(tmp_path):
    archive = tmp_path / "chain.tar.gz"
    dest = tmp_path / "out"
    dest.mkdir()
    with tarfile.open(archive, "w:gz") as tf:
        _add(tf, "b", type_=tarfile.SYMTYPE, linkname=".")
        _add(tf, "a", type_=tarfile.SYMTYPE, linkname="b/..")
        _add(tf, "a/evil.txt")
        _add(tf, "pkg/link", type_=tarfile.SYMTYPE, linkname="../../outside")
        _add(tf, "pkg/h", type_=tarfile.LNKTYPE, linkname="pkg/link")
        _add(tf, "pkg/h/evil2.txt")
        _add(tf, "ok.txt", b"ok")
    _tar_extractall_safe(str(archive), "r:gz", str(dest))
    assert (dest / "ok.txt").read_bytes() == b"ok"
    assert not (tmp_path / "evil.txt").exists()
    assert not os.path.islink(dest / "a")
    assert not os.path.islink(dest / "pkg" / "h")
    assert not (tmp_path / "outside" / "evil2.txt").exists()
