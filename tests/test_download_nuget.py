# Copyright (c) 2026 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0
"""NuGet package pages download the nuspec repository commit."""

import logging
import subprocess

from fosslight_util import _get_downloadable_url as downloadable_url
from fosslight_util.download import cli_download_and_extract, download_git_at_commit


NUSPEC_REPO = "https://github.com/Azure/azure-sdk-for-net"
NUSPEC_COMMIT = "8523f10892616eea21961bae699420ddd2366b6a"


def _patch_nuget(monkeypatch, versions, repo=NUSPEC_REPO, commit=NUSPEC_COMMIT):
    monkeypatch.setattr(downloadable_url, "_nuget_versions", lambda _package_id: versions)

    def repository(_package_id, version):
        assert version in versions
        return repo, commit

    monkeypatch.setattr(downloadable_url, "_nuget_repository", repository)


def test_versioned_nuget_link_uses_that_version(monkeypatch):
    _patch_nuget(monkeypatch, ["1.44.1", "1.65.0", "1.66.0-beta.1"])
    resolved = downloadable_url.resolve_nuget_source(
        "https://nuget.org/packages/Azure.Core/1.44.1", ""
    )
    assert resolved["oss_name"] == "nuget:Azure.Core"
    assert resolved["version"] == "1.44.1"
    assert resolved["repo_url"] == NUSPEC_REPO
    assert resolved["commit"] == NUSPEC_COMMIT
    assert resolved["error"] == ""


def test_nuget_without_version_uses_checkout_version(monkeypatch):
    _patch_nuget(monkeypatch, ["1.44.1", "1.65.0"])
    resolved = downloadable_url.resolve_nuget_source(
        "https://www.nuget.org/packages/Azure.Core", "1.44.1", allow_latest=False
    )
    assert resolved["version"] == "1.44.1"
    assert resolved["error"] == ""


def test_nuget_without_version_uses_latest_stable(monkeypatch):
    _patch_nuget(monkeypatch, ["1.0.0", "1.2.0-beta.1", "1.1.0"])
    resolved = downloadable_url.resolve_nuget_source(
        "https://www.nuget.org/packages/Azure.Core/", ""
    )
    assert resolved["version"] == "1.1.0"


def test_nuget_missing_repository_is_an_error(monkeypatch):
    _patch_nuget(monkeypatch, ["1.65.0"], repo="", commit="")
    resolved = downloadable_url.resolve_nuget_source(
        "https://www.nuget.org/packages/Azure.Core/1.65.0", ""
    )
    assert resolved["version"] == "1.65.0"
    assert "no repository url or commit" in resolved["error"]


def test_cli_reports_nuget_version_not_commit(tmp_path, monkeypatch):
    calls = []

    def fake_fetch(repo_url, commit, target_dir, size_limit_gb=None):
        calls.append((repo_url, commit, target_dir))
        return True, "", repo_url

    monkeypatch.setattr(
        "fosslight_util.download.download_git_at_commit", fake_fetch
    )
    monkeypatch.setattr(
        "fosslight_util.download.download_git_clone",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("git clone")),
    )
    monkeypatch.setattr(
        "fosslight_util.download.resolve_nuget_source",
        lambda link, checkout_version="", allow_latest=True: {
            "oss_name": "nuget:Azure.Core",
            "version": "1.65.0",
            "repo_url": NUSPEC_REPO,
            "commit": NUSPEC_COMMIT,
            "error": "",
        },
    )
    monkeypatch.setattr(
        "fosslight_util.download.init_log",
        lambda *args, **kwargs: (logging.getLogger("nuget-test"), None),
    )
    success, msg, oss_name, oss_version, clarified = cli_download_and_extract(
        "https://www.nuget.org/packages/Azure.Core",
        str(tmp_path / "out"),
        str(tmp_path / "log"),
        checkout_to="1.65.0",
        called_cli=False,
    )
    assert success is True
    assert msg == ""
    assert oss_name == "nuget:Azure.Core"
    assert oss_version == "1.65.0"
    assert clarified == "1.65.0"
    assert calls == [(NUSPEC_REPO, NUSPEC_COMMIT, str(tmp_path / "out"))]


def test_download_git_at_commit_checks_out_that_commit(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    subprocess.run(["git", "init", str(origin)], check=True)
    readme = origin / "README"
    readme.write_text("first")
    subprocess.run(["git", "-C", str(origin), "add", "README"], check=True)
    subprocess.run(
        [
            "git", "-C", str(origin),
            "-c", "user.email=test@example.com",
            "-c", "user.name=test",
            "-c", "commit.gpgsign=false",
            "commit", "-m", "first",
        ],
        check=True,
    )
    first = subprocess.check_output(
        ["git", "-C", str(origin), "rev-parse", "HEAD"], text=True
    ).strip()
    readme.write_text("second")
    subprocess.run(["git", "-C", str(origin), "add", "README"], check=True)
    subprocess.run(
        [
            "git", "-C", str(origin),
            "-c", "user.email=test@example.com",
            "-c", "user.name=test",
            "-c", "commit.gpgsign=false",
            "commit", "-m", "second",
        ],
        check=True,
    )
    target = tmp_path / "src"
    success, msg, repo_url = download_git_at_commit(str(origin), first, str(target))
    assert success is True, msg
    assert repo_url == str(origin)
    assert (target / "README").read_text() == "first"


def test_download_git_at_commit_rejects_nonempty_destination(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    subprocess.run(["git", "init", str(origin)], check=True)
    readme = origin / "README"
    readme.write_text("src")
    subprocess.run(["git", "-C", str(origin), "add", "README"], check=True)
    subprocess.run(
        [
            "git", "-C", str(origin),
            "-c", "user.email=test@example.com",
            "-c", "user.name=test",
            "-c", "commit.gpgsign=false",
            "commit", "-m", "first",
        ],
        check=True,
    )
    sha = subprocess.check_output(
        ["git", "-C", str(origin), "rev-parse", "HEAD"], text=True
    ).strip()
    target = tmp_path / "occupied"
    target.mkdir()
    kept = target / "keep.txt"
    kept.write_text("mine")
    success, msg, _repo = download_git_at_commit(str(origin), sha, str(target))
    assert success is False
    assert "not an empty directory" in msg
    assert kept.read_text() == "mine"
    assert not (target / ".git").exists()
