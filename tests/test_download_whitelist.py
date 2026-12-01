# Copyright (c) 2026 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0
"""A whitelisted git repository is not cloned or downloaded."""

import logging

from fosslight_util.download import (
    _git_repo_key,
    _whitelist_skip_message,
    cli_download_and_extract,
)


WHITELIST = [
    "https://github.com/Azure/azure-sdk-for-net",
    "https://github.com/dotnet/dotnet",
    "https://github.com/dotnet/roslyn",
    "https://github.com/dotnet/runtime",
]


def test_repo_key_ignores_clone_url_spelling():
    expected = "github.com/dotnet/dotnet"
    assert _git_repo_key("https://github.com/dotnet/dotnet") == expected
    assert _git_repo_key("https://github.com/dotnet/dotnet.git") == expected
    assert _git_repo_key("https://github.com/DotNet/DotNet/") == expected
    assert _git_repo_key("git@github.com:dotnet/dotnet.git") == expected
    assert _git_repo_key("ssh://git@github.com/dotnet/dotnet.git") == expected
    assert _git_repo_key("https://github.com/dotnet/dotnet/tree/main") == expected
    assert _git_repo_key("https://github.com/dotnet/dotnet-watch") != expected


def test_skip_message_uses_the_listed_url():
    msg = _whitelist_skip_message(
        "git@github.com:dotnet/runtime.git", WHITELIST
    )
    assert msg == (
        "Skipped because the repository is included in the whitelist: "
        "https://github.com/dotnet/runtime"
    )
    assert _whitelist_skip_message("https://github.com/fosslight/fosslight", WHITELIST) == ""
    assert _whitelist_skip_message("https://github.com/dotnet/dotnet", None) == ""


def _patch_download(monkeypatch):
    def fail_clone(*_args, **_kwargs):
        raise AssertionError("git clone")

    def fail_fetch(*_args, **_kwargs):
        raise AssertionError("git fetch")

    def fail_wget(*_args, **_kwargs):
        raise AssertionError("wget")

    monkeypatch.setattr("fosslight_util.download.download_git_clone", fail_clone)
    monkeypatch.setattr("fosslight_util.download.download_git_at_commit", fail_fetch)
    monkeypatch.setattr("fosslight_util.download.download_wget", fail_wget)
    monkeypatch.setattr(
        "fosslight_util.download.init_log",
        lambda *args, **kwargs: (logging.getLogger("whitelist-test"), None),
    )


def test_nuget_repository_in_whitelist_is_not_downloaded(tmp_path, monkeypatch):
    _patch_download(monkeypatch)
    monkeypatch.setattr(
        "fosslight_util.download.resolve_nuget_source",
        lambda link, checkout_version="", allow_latest=True: {
            "oss_name": "nuget:Azure.Core",
            "version": "1.50.0",
            "repo_url": "https://github.com/Azure/azure-sdk-for-net.git",
            "commit": "724366b17b92e657d2136d470077c769e89818c7",
            "error": "",
        },
    )
    target = tmp_path / "out"
    success, msg, oss_name, oss_version, _clarified = cli_download_and_extract(
        "https://www.nuget.org/packages/Azure.Core/1.50.0",
        str(target),
        str(tmp_path / "log"),
        called_cli=False,
        whitelist=WHITELIST,
    )
    assert success is False
    assert msg == (
        "Skipped because the repository is included in the whitelist: "
        "https://github.com/Azure/azure-sdk-for-net"
    )
    assert oss_name == "nuget:Azure.Core"
    assert oss_version == "1.50.0"
    assert not target.exists()


def test_nuget_repository_outside_whitelist_is_downloaded(tmp_path, monkeypatch):
    calls = []

    def fake_fetch(repo_url, commit, target_dir, size_limit_gb=None):
        calls.append(repo_url)
        return True, "", repo_url

    monkeypatch.setattr("fosslight_util.download.download_git_at_commit", fake_fetch)
    monkeypatch.setattr(
        "fosslight_util.download.resolve_nuget_source",
        lambda link, checkout_version="", allow_latest=True: {
            "oss_name": "nuget:Newtonsoft.Json",
            "version": "13.0.3",
            "repo_url": "https://github.com/JamesNK/Newtonsoft.Json",
            "commit": "abc",
            "error": "",
        },
    )
    monkeypatch.setattr(
        "fosslight_util.download.init_log",
        lambda *args, **kwargs: (logging.getLogger("whitelist-test"), None),
    )
    success, msg, oss_name, oss_version, _clarified = cli_download_and_extract(
        "https://www.nuget.org/packages/Newtonsoft.Json/13.0.3",
        str(tmp_path / "out"),
        str(tmp_path / "log"),
        called_cli=False,
        whitelist="https://github.com/dotnet/dotnet,https://github.com/dotnet/runtime",
    )
    assert success is True
    assert msg == ""
    assert oss_name == "nuget:Newtonsoft.Json"
    assert oss_version == "13.0.3"
    assert calls == ["https://github.com/JamesNK/Newtonsoft.Json"]


def test_github_repository_in_whitelist_is_not_cloned(tmp_path, monkeypatch):
    _patch_download(monkeypatch)
    target = tmp_path / "out"
    success, msg, oss_name, oss_version, _clarified = cli_download_and_extract(
        "https://github.com/dotnet/roslyn",
        str(target),
        str(tmp_path / "log"),
        called_cli=False,
        whitelist=WHITELIST,
    )
    assert success is False
    assert msg == (
        "Skipped because the repository is included in the whitelist: "
        "https://github.com/dotnet/roslyn"
    )
    assert oss_name == "dotnet-roslyn"
    assert oss_version == ""
    assert not target.exists()
