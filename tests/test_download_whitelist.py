# Copyright (c) 2026 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0
"""A whitelisted git repository downloads only the files at its root."""

import logging
import subprocess

from fosslight_util.download import (
    TimeOutException,
    _git_repo_key,
    _whitelist_skip_message,
    build_shallow_clone_cmd,
    cli_download_and_extract,
    download_git_repository,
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


def test_nuget_repository_in_whitelist_downloads_root_files_only(tmp_path, monkeypatch):
    calls = []

    def fake_fetch(repo_url, commit, target_dir, size_limit_gb=None, root_only=False):
        calls.append(root_only)
        return True, "", repo_url

    def fail_clone(*_args, **_kwargs):
        raise AssertionError("git clone")

    monkeypatch.setattr("fosslight_util.download.download_git_at_commit", fake_fetch)
    monkeypatch.setattr("fosslight_util.download.download_git_clone", fail_clone)
    monkeypatch.setattr(
        "fosslight_util.download.download_wget",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("wget")),
    )
    monkeypatch.setattr(
        "fosslight_util.download.init_log",
        lambda *args, **kwargs: (logging.getLogger("whitelist-test"), None),
    )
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
    success, msg, oss_name, oss_version, _clarified = cli_download_and_extract(
        "https://www.nuget.org/packages/Azure.Core/1.50.0",
        str(tmp_path / "out"),
        str(tmp_path / "log"),
        called_cli=False,
        whitelist=WHITELIST,
    )
    assert success is True
    assert msg == "Downloaded 1 depth only. whitelist"
    assert oss_name == "nuget:Azure.Core"
    assert oss_version == "1.50.0"
    assert calls == [True]


def test_nuget_repository_outside_whitelist_is_downloaded(tmp_path, monkeypatch):
    calls = []

    def fake_fetch(repo_url, commit, target_dir, size_limit_gb=None, root_only=False):
        calls.append((repo_url, root_only))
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
    assert calls == [("https://github.com/JamesNK/Newtonsoft.Json", False)]


def test_github_repository_in_whitelist_downloads_root_files_only(tmp_path, monkeypatch):
    calls = []

    def fake_clone(*_args, **kwargs):
        calls.append(kwargs.get("root_only"))
        return True, "", "dotnet-roslyn", "", ""

    monkeypatch.setattr("fosslight_util.download.download_git_clone", fake_clone)
    monkeypatch.setattr(
        "fosslight_util.download.download_wget",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("wget")),
    )
    monkeypatch.setattr(
        "fosslight_util.download.init_log",
        lambda *args, **kwargs: (logging.getLogger("whitelist-test"), None),
    )
    success, msg, oss_name, oss_version, _clarified = cli_download_and_extract(
        "https://github.com/dotnet/roslyn",
        str(tmp_path / "out"),
        str(tmp_path / "log"),
        called_cli=False,
        whitelist=WHITELIST,
    )
    assert success is True
    assert msg == "Downloaded 1 depth only. whitelist"
    assert oss_name == "dotnet-roslyn"
    assert oss_version == ""
    assert calls == [True]


def test_whitelist_clone_failure_does_not_use_wget(tmp_path, monkeypatch):
    def fake_clone(*_args, **kwargs):
        assert kwargs.get("root_only") is True
        return False, "clone failed", "dotnet-dotnet", "", ""

    monkeypatch.setattr("fosslight_util.download.download_git_clone", fake_clone)
    monkeypatch.setattr(
        "fosslight_util.download.download_wget",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("wget")),
    )
    monkeypatch.setattr(
        "fosslight_util.download.init_log",
        lambda *args, **kwargs: (logging.getLogger("whitelist-test"), None),
    )
    success, msg, _oss_name, _oss_version, _clarified = cli_download_and_extract(
        "https://github.com/dotnet/dotnet",
        str(tmp_path / "out"),
        str(tmp_path / "log"),
        called_cli=False,
        whitelist=WHITELIST,
    )
    assert success is False
    assert "clone failed" in msg
    assert "wget" not in msg


def _patch_log(monkeypatch):
    monkeypatch.setattr(
        "fosslight_util.download.init_log",
        lambda *args, **kwargs: (logging.getLogger("whitelist-test"), None),
    )


def test_timeout_retries_one_depth_when_requested(tmp_path, monkeypatch):
    calls = []

    def fake_clone(*_args, **kwargs):
        root_only = kwargs.get("root_only")
        calls.append(root_only)
        if root_only:
            return True, "", "dotnet-dotnet", "", ""
        raise TimeOutException("Download timeout 1s", 1)

    monkeypatch.setattr("fosslight_util.download.download_git_clone", fake_clone)
    monkeypatch.setattr(
        "fosslight_util.download.download_wget",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("wget")),
    )
    _patch_log(monkeypatch)
    success, msg, oss_name, _oss_version, _clarified = cli_download_and_extract(
        "https://github.com/dotnet/dotnet",
        str(tmp_path / "out"),
        str(tmp_path / "log"),
        called_cli=False,
        timeout=30,
        root_only_on_timeout=True,
    )
    assert success is True
    assert msg == "Downloaded 1 depth only. timeout"
    assert oss_name == "dotnet-dotnet"
    assert calls == [False, True]


def test_timeout_without_flag_does_not_retry_one_depth(tmp_path, monkeypatch):
    calls = []

    def fake_clone(*_args, **kwargs):
        calls.append(kwargs.get("root_only"))
        raise TimeOutException("Download timeout 1s", 1)

    monkeypatch.setattr("fosslight_util.download.download_git_clone", fake_clone)
    _patch_log(monkeypatch)
    success, msg, *_ = cli_download_and_extract(
        "https://github.com/dotnet/dotnet",
        str(tmp_path / "out"),
        str(tmp_path / "log"),
        called_cli=False,
        timeout=30,
    )
    assert success is False
    assert msg == "Download timeout 1s"
    assert calls == [False]


def test_root_only_clone_command_skips_blobs_and_directories():
    cmd = build_shallow_clone_cmd(
        "https://github.com/dotnet/dotnet", "/tmp/out", root_only=True
    )
    assert "--filter=blob:none" in cmd
    assert "--sparse" in cmd
    plain = build_shallow_clone_cmd("https://github.com/dotnet/dotnet", "/tmp/out")
    assert "--sparse" not in plain


def test_root_only_clone_omits_directories(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    subprocess.run(["git", "init", str(origin)], check=True)
    (origin / "LICENSE").write_text("license")
    (origin / "src").mkdir()
    (origin / "src" / "a.c").write_text("code")
    subprocess.run(["git", "-C", str(origin), "add", "."], check=True)
    subprocess.run(
        [
            "git", "-C", str(origin),
            "-c", "user.email=test@example.com",
            "-c", "user.name=test",
            "-c", "commit.gpgsign=false",
            "commit", "-m", "init",
        ],
        check=True,
    )
    target = tmp_path / "out"
    success, _version, msg = download_git_repository(
        "", str(origin), str(target), root_only=True
    )
    assert success is True, msg
    names = sorted(path.name for path in target.iterdir() if path.name != ".git")
    assert names == ["LICENSE"]
