# Copyright (c) 2026 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0

from fosslight_util import _get_downloadable_url as downloadable_url


class _CargoResponse:
    status_code = 200

    def json(self):
        return {
            "crate": {
                "max_stable_version": "0.5.17",
                "max_version": "0.6.0-alpha.1",
                "newest_version": "0.6.0-alpha.1",
            }
        }


def test_cargo_blank_version_uses_latest_stable(monkeypatch):
    def fake_get(url, timeout=None, headers=None):
        assert url == "https://crates.io/api/v1/crates/crossbeam-channel"
        assert headers and headers.get("User-Agent")
        return _CargoResponse()

    monkeypatch.setattr(downloadable_url.requests, "get", fake_get)

    name, version, link, pkg_type = downloadable_url.extract_name_version_from_link(
        "https://crates.io/crates/crossbeam-channel",
        "",
    )

    assert pkg_type == "cargo"
    assert name == "cargo:crossbeam-channel"
    assert version == "0.5.17"
    assert link == "https://crates.io/crates/crossbeam-channel/0.5.17"


def test_cargo_checkout_version_skips_latest(monkeypatch):
    def fail_get(*_args, **_kwargs):
        raise AssertionError("latest lookup should not run when checkout version is set")

    monkeypatch.setattr(downloadable_url.requests, "get", fail_get)

    _name, version, link, _pkg_type = downloadable_url.extract_name_version_from_link(
        "https://crates.io/crates/crossbeam-channel",
        "0.5.16",
    )

    assert version == "0.5.16"
    assert link == "https://crates.io/crates/crossbeam-channel/0.5.16"
