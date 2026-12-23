# Copyright (c) 2026 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0
"""Tests for Debian tracker exact-version download resolution."""

import io
import tarfile
from pathlib import Path

import pytest

from fosslight_util import _get_downloadable_url as downloadable_url
from fosslight_util.download import (
    _pick_debian_snapshot_archives,
    _tar_extractall_safe,
    _try_resolve_checkout_base,
    download_debian_snapshot_source,
)


class _FakeResponse:
    def __init__(self, text="", status_code=200, url="", payload=None):
        self.text = text
        self.status_code = status_code
        self.url = url
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def test_resolve_debian_tracker_follows_binary_package_to_git(monkeypatch):
    html = """
    <html>
      <head>
        <link rel="vcs-git" href="https://salsa.debian.org/gnutls-team/gnutls.git">
      </head>
    </html>
    """

    def fake_get(url, timeout=10, allow_redirects=True):
        assert url == "https://tracker.debian.org/pkg/libgnutls30"
        return _FakeResponse(
            text=html,
            url="https://tracker.debian.org/pkg/gnutls28",
        )

    monkeypatch.setattr(downloadable_url.requests, "get", fake_get)

    source_pkg, git_url = downloadable_url.resolve_debian_tracker(
        "https://tracker.debian.org/pkg/libgnutls30"
    )

    assert source_pkg == "gnutls28"
    assert git_url == "https://salsa.debian.org/gnutls-team/gnutls.git"


def test_checkout_prefers_exact_debian_revision_over_orig_semver():
    ref_set = {
        "3.5.8.orig",
        "3.5.8-1",
        "debian/3.5.8-5+deb9u3",
        "master",
    }

    ref, clar = _try_resolve_checkout_base("3.5.8-5+deb9u3", ref_set)

    assert ref == "debian/3.5.8-5+deb9u3"
    assert clar == "3.5.8"


def test_snapshot_archives_keep_exact_debian_revision():
    archives = [
        ("gnutls28_3.5.8.orig.tar.xz", "https://snapshot.debian.org/file/orig"),
        (
            "gnutls28_3.5.8-5+deb9u3.debian.tar.xz",
            "https://snapshot.debian.org/file/deb",
        ),
    ]

    picked = _pick_debian_snapshot_archives(archives, "3.5.8-5+deb9u3")

    assert picked == archives


def test_checkout_does_not_match_longer_debian_version():
    ref, _clar = _try_resolve_checkout_base("1.2.3-1", {"debian/2.1.2.3-1"})

    assert ref != "debian/2.1.2.3-1"

    ref, _clar = _try_resolve_checkout_base(
        "1.2.3-1", {"debian/2.1.2.3-1", "debian/1.2.3-1"}
    )

    assert ref == "debian/1.2.3-1"


def test_snapshot_archives_keep_component_orig():
    archives = [
        (
            "nodejs_18.13.0+dfsg1.orig.tar.xz",
            "https://snapshot.debian.org/file/orig",
        ),
        (
            "nodejs_18.13.0+dfsg.orig-types-node.tar.xz",
            "https://snapshot.debian.org/file/old-types",
        ),
        (
            "nodejs_18.13.0+dfsg1.orig-types-node.tar.xz",
            "https://snapshot.debian.org/file/types",
        ),
        (
            "nodejs_18.13.0+dfsg1-1.debian.tar.xz",
            "https://snapshot.debian.org/file/deb",
        ),
    ]

    picked = _pick_debian_snapshot_archives(archives, "18.13.0+dfsg1-1")

    assert picked == [archives[0], archives[2], archives[3]]


def test_snapshot_listing_keeps_diff_and_matching_component_name(monkeypatch):
    payload = {
        "fileinfo": {
            "diff": [{"name": "hello_2.4-3.diff.gz", "archive_name": "debian"}],
            "orig": [
                {
                    "name": "hello-debhelper_2.4.orig.tar.gz",
                    "archive_name": "debian",
                },
                {"name": "hello_2.4.orig.tar.gz", "archive_name": "debian"},
            ],
            "types": [
                {
                    "name": "nodejs_18.13.0+dfsg.orig-types-node.tar.xz",
                    "archive_name": "debian",
                },
                {
                    "name": "nodejs_18.13.0+dfsg1.orig-types-node.tar.xz",
                    "archive_name": "debian",
                },
            ],
        }
    }

    def fake_get(url, timeout=10):
        return _FakeResponse(payload=payload)

    monkeypatch.setattr(downloadable_url.requests, "get", fake_get)

    hello = downloadable_url.debian_snapshot_source_archives("hello", "2.4-3")
    nodejs = downloadable_url.debian_snapshot_source_archives(
        "nodejs", "18.13.0+dfsg1-1"
    )

    assert ("hello_2.4-3.diff.gz", "https://snapshot.debian.org/file/diff") in hello
    assert (
        "hello_2.4.orig.tar.gz",
        "https://snapshot.debian.org/file/orig",
    ) in hello
    assert (
        "nodejs_18.13.0+dfsg1.orig-types-node.tar.xz",
        "https://snapshot.debian.org/file/types",
    ) in nodejs


def _write_tar_gz(path: Path, members):
    with tarfile.open(path, "w:gz") as archive:
        for name, content in members:
            data = content.encode("utf-8")
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            archive.addfile(info, fileobj=io.BytesIO(data))


def test_snapshot_extract_uses_new_dir_and_component(tmp_path, monkeypatch):
    target_dir = tmp_path / "cwd"
    target_dir.mkdir()
    (target_dir / "cache").mkdir()
    archives_dir = tmp_path / "archives"
    archives_dir.mkdir()

    orig = archives_dir / "pkg_1.0.orig.tar.gz"
    component = archives_dir / "pkg_1.0.orig-addon.tar.gz"
    debian = archives_dir / "pkg_1.0-1.debian.tar.gz"
    _write_tar_gz(orig, [("pkg-1.0/README", "upstream\n")])
    _write_tar_gz(component, [("wrapper/file.txt", "addon\n")])
    _write_tar_gz(debian, [("debian/changelog", "pkg (1.0-1)\n")])

    files = {
        "https://snapshot.debian.org/file/orig": orig,
        "https://snapshot.debian.org/file/addon": component,
        "https://snapshot.debian.org/file/deb": debian,
    }

    def fake_download(url, dest, size_limit_gb=None):
        src = files[url]
        copied = Path(dest) / src.name
        copied.write_bytes(src.read_bytes())
        return str(copied), url

    monkeypatch.setattr(
        "fosslight_util.download.download_file", fake_download
    )

    success, msg, _link = download_debian_snapshot_source(
        "pkg",
        "1.0-1",
        str(target_dir),
        archives=[
            ("pkg_1.0.orig.tar.gz", "https://snapshot.debian.org/file/orig"),
            (
                "pkg_1.0.orig-addon.tar.gz",
                "https://snapshot.debian.org/file/addon",
            ),
            (
                "pkg_1.0-1.debian.tar.gz",
                "https://snapshot.debian.org/file/deb",
            ),
        ],
    )

    assert success, msg
    assert (target_dir / "pkg-1.0" / "debian" / "changelog").is_file()
    assert (target_dir / "pkg-1.0" / "addon" / "file.txt").read_text() == "addon\n"
    assert not (target_dir / "debian").exists()


def test_snapshot_format_10_is_not_reported_as_success(tmp_path):
    success, msg, _link = download_debian_snapshot_source(
        "hello",
        "2.4-3",
        str(tmp_path),
        archives=[
            ("hello_2.4.orig.tar.gz", "https://snapshot.debian.org/file/orig"),
            ("hello_2.4-3.diff.gz", "https://snapshot.debian.org/file/diff"),
        ],
    )

    assert not success
    assert "format 1.0" in msg


def test_snapshot_lookup_keeps_requested_epoch(monkeypatch):
    requested = []

    def fake_get(url, timeout=10):
        requested.append(url)
        if "999%3A2.10-3" in url:
            return _FakeResponse(status_code=404)
        return _FakeResponse(
            payload={
                "fileinfo": {
                    "orig": [{"name": "hello_2.10.orig.tar.gz", "archive_name": "debian"}],
                }
            }
        )

    monkeypatch.setattr(downloadable_url.requests, "get", fake_get)

    archives = downloadable_url.debian_snapshot_source_archives("hello", "999:2.10-3")

    assert archives == []
    assert requested == [
        "https://snapshot.debian.org/mr/package/hello/999%3A2.10-3/srcfiles?fileinfo=1"
    ]


def test_checkout_keeps_period_suffix_for_non_debian_hint():
    ref, _clar = _try_resolve_checkout_base(
        "stable-202002", {"release.stable-202002", "main"}
    )

    assert ref == "release.stable-202002"


def test_tar_extract_rejects_parent_path(tmp_path):
    archive = tmp_path / "evil.tar.gz"
    extract_dir = tmp_path / "out"
    extract_dir.mkdir()
    _write_tar_gz(archive, [("../escaped.txt", "nope\n")])

    with pytest.raises(ValueError, match="escapes destination"):
        _tar_extractall_safe(str(archive), "r:gz", str(extract_dir))

    assert not (tmp_path / "escaped.txt").exists()
    assert list(extract_dir.iterdir()) == []
