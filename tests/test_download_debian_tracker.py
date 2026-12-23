# Copyright (c) 2026 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0
"""Tests for Debian tracker exact-version download resolution."""

from fosslight_util import _get_downloadable_url as downloadable_url
from fosslight_util.download import (
    _pick_debian_snapshot_archives,
    _try_resolve_checkout_base,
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
