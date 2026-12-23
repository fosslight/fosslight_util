#!/usr/bin/env python
# -*- coding: utf-8 -*-
# Copyright (c) 2020 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0
import os
import sys
import requests
import tarfile
import zipfile
import logging
import argparse
import shutil
from git import Git
import bz2
import contextlib
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from fosslight_util._get_downloadable_url import (
    debian_snapshot_source_archives,
    download_version_attempts,
    get_downloadable_url,
    resolve_debian_tracker,
    resolve_nuget_source,
)
from fosslight_util.help import print_help_msg_download
import fosslight_util.constant as constant
from fosslight_util.set_log import init_log
import time
import threading
import platform
import subprocess
import re
import socket
from typing import List, Optional, Tuple
import urllib.parse
import json

logger = logging.getLogger(constant.LOGGER_NAME)
compression_extension = {
    ".tar.bz2",
    ".tar.gz",
    ".tar.xz",
    ".tgz",
    ".tar",
    ".zip",
    ".jar",
    ".bz2",
    ".whl",
    ".src.rpm",
    ".rpm",
}
prefix_refs = ["refs/remotes/origin/", "refs/tags/"]
SIGNAL_TIMEOUT = 600
SIZE_CHECK_INTERVAL_SECONDS = 10
# First mid-clone size check. Must stay below SIGNAL_TIMEOUT: the watchdog starts before
# the clone, so an equal budget would always fire first and the size checks below would
# never run.
SIZE_CHECK_AFTER_SECONDS = 60
_BYTES_PER_GB = 1024 ** 3
# Each operation has its own watchdog; nested download steps reuse its context.
_active_download_alarm = ContextVar("active_download_alarm", default=None)
# Track ownership separately so a disabled watchdog stays disabled in nested steps.
_download_watchdog_owned = ContextVar("download_watchdog_owned", default=False)

# Some mirrors (e.g. mirrors.ustc.edu.cn) return 403 for python-requests' default
# User-Agent, or 200 with a small text/html interstitial. Others (e.g.
# maven.egovframe.go.kr) return 400 Request Blocked for a non-browser User-Agent.
# Start with a curl-style UA (widely accepted for file downloads), then browser,
# then default requests as fallback.
_HTTP_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
_HTTP_CURL_LIKE_USER_AGENT = "curl/8.7.1"

# Substrings from actual size-limit error messages only
# (git clone size guard / HTTP-wget size checks).
_SIZE_LIMIT_BLOCK_MARKERS = (
    "temporary directory size exceeded",  # Download aborted: temporary directory size exceeded limit ...
    "Download aborted due to size limit",
)


class _HtmlWhenBinaryExpected(Exception):
    """Server returned HTML for a URL that should be a binary archive; try another client."""


class SizeLimitExceeded(Exception):
    """Raised when an HTTP/wget download exceeds ``size_limit_gb``."""


def _url_looks_like_binary_archive(url: str) -> bool:
    path = urllib.parse.urlparse(url).path.lower()
    return any(path.endswith(ext) for ext in compression_extension)


def _download_http_header_attempts():
    return [
        {"User-Agent": _HTTP_CURL_LIKE_USER_AGENT, "Accept": "*/*"},
        {"User-Agent": _HTTP_BROWSER_USER_AGENT},
        None,
    ]


def _status_retries_with_user_agent(status_code) -> bool:
    """True when another User-Agent may pass a client block.

    403 is the usual block. Some hosts return 400 Request Blocked for a
    non-browser User-Agent instead of 403.
    """
    return status_code in (400, 403)


class Alarm(threading.Thread):
    """Download watchdog; call ``cancel()`` to stop before timeout.

    It only raises a flag when the time runs out. The download loops check it through
    _raise_if_download_timed_out() and stop the download themselves, so the caller gets
    a failure result instead of the whole process being ended.
    """

    def __init__(self, timeout):
        threading.Thread.__init__(self)
        self.timeout = timeout
        self.deadline = time.monotonic() + timeout
        # Called from this thread when the time runs out, to wake a blocked read.
        self.on_timeout = None
        self._cancelled = threading.Event()
        self._timed_out = threading.Event()
        self.daemon = True

    @property
    def timed_out(self):
        # Also true once the deadline is reached but before run() sets the flag: a wait
        # bounded by _download_request_timeout() can return in that short window.
        return self._timed_out.is_set() or time.monotonic() >= self.deadline

    def run(self):
        # Wait until timeout or cancel(); do not use bare time.sleep.
        if self._cancelled.wait(self.timeout):
            return
        self._timed_out.set()
        logger.error("download timeout! (%d sec)", self.timeout)
        callback = self.on_timeout
        if callback is not None:
            callback()

    def cancel(self):
        """Stop the watchdog so a successful download is not killed later."""
        self._cancelled.set()


def _start_download_watchdog(timeout=SIGNAL_TIMEOUT):
    """Start the download watchdog. Return the Alarm, or None when timeout <= 0 (off)."""
    if timeout <= 0:
        return None
    alarm = Alarm(timeout)
    alarm.start()
    _active_download_alarm.set(alarm)
    return alarm


def _cancel_download_watchdog(alarm=None):
    """Cancel the download watchdog."""
    target = alarm if alarm is not None else _active_download_alarm.get()
    if target is not None:
        target.cancel()
    if alarm is None or alarm is _active_download_alarm.get():
        _active_download_alarm.set(None)


def _enter_download_watchdog(timeout, new_operation=False):
    """Start an operation's watchdog, or reuse it for a nested download step.

    cli_download_and_extract always starts a new operation. Direct calls to
    download_git_clone and download_wget own a watchdog only outside an operation.
    Return context tokens for the owner, or None for a nested step.
    """
    if _download_watchdog_owned.get() and not new_operation:
        return None
    owner = (_download_watchdog_owned.set(True), _active_download_alarm.set(None))
    try:
        _start_download_watchdog(timeout)
    except BaseException:
        _exit_download_watchdog(owner)
        raise
    return owner


def _exit_download_watchdog(owner):
    """Cancel this operation's watchdog and restore the caller's context."""
    if owner is not None:
        _cancel_download_watchdog()
        owned_token, alarm_token = owner
        _active_download_alarm.reset(alarm_token)
        _download_watchdog_owned.reset(owned_token)


class TimeOutException(Exception):
    def __init__(self, message, error_code):
        super().__init__(message)
        self.error_code = error_code


def _raise_if_download_timed_out():
    """Raise TimeOutException once the watchdog of the current download has fired."""
    alarm = _active_download_alarm.get()
    if alarm is not None and alarm.timed_out:
        raise TimeOutException(f"Download timeout {alarm.timeout}s", 1)


def _download_request_timeout(default):
    """Bound a blocking requests timeout by what is left of the download deadline.

    Requests' own timeout measures inactivity, not the overall duration, so without
    this a stalled server could keep a connect or read blocked long past the download
    timeout. Returns ``default`` unchanged when no watchdog is running.
    """
    alarm = _active_download_alarm.get()
    if alarm is None:
        return default
    return max(0.1, min(default, alarm.deadline - time.monotonic()))


def _set_download_timeout_callback(callback):
    """Have the running watchdog call ``callback`` when the deadline passes (None clears)."""
    alarm = _active_download_alarm.get()
    if alarm is not None:
        alarm.on_timeout = callback


def _shutdown_response_socket(response):
    """Wake a read blocked on ``response`` by shutting its socket down (best effort).

    A response that keeps sending less than a chunk never lets iter_content() return,
    and closing the response does not wake the read; shutting the socket down does.
    """
    try:
        response.raw._fp.fp.raw._sock.shutdown(socket.SHUT_RDWR)
    except Exception:
        pass


def is_downloadable(url):
    """Probe URL; retry with alternate User-Agents on 400/403 or HTML for archives."""
    attempts = _download_http_header_attempts()
    last_i = len(attempts) - 1
    for i, headers in enumerate(attempts):
        try:
            with requests.get(
                url, stream=True, allow_redirects=True, timeout=10, headers=headers
            ) as r:
                if _status_retries_with_user_agent(r.status_code) and i < last_i:
                    continue
                if r.status_code >= 400:
                    return False
                content_type = r.headers.get('content-type', '').lower()
                if 'text/html' in content_type:
                    if _url_looks_like_binary_archive(url) and i < last_i:
                        continue
                    logger.warning(
                        f"Content-Type is text/html, not a downloadable link: {url}"
                    )
                    return False
                return True
        except Exception as e:
            if i < last_i:
                logger.info(
                    "is_downloadable: %s; retrying with alternate User-Agent", e
                )
                continue
            logger.warning(f"is_downloadable - failed: {e}")
            return False
    return False


def change_src_link_to_https(src_link):
    src_link = src_link.replace("git://", "https://")
    if src_link.endswith(".git"):
        src_link = src_link.replace('.git', '')
    return src_link


def _normalize_git_url_for_clone(git_url):
    if platform.system() == "Windows" and git_url.startswith("git://"):
        return git_url.replace("git://", "https://", 1)
    return git_url


def change_ssh_link_to_https(src_link):
    src_link = src_link.replace("git@github.com:", "https://github.com/")
    return src_link


def _is_size_limit_block_message(msg: str) -> bool:
    if not msg:
        return False
    return any(marker in msg for marker in _SIZE_LIMIT_BLOCK_MARKERS)


def _reject_empty_or_html_download(path: str, link: str) -> None:
    """
    Reject empty or HTML/XML error-page downloads after HTTP fetch.

    Matches former scancode fetch_http post-wget checks so analysis does not
    treat HTML interstitial/error pages as valid input.
    """
    if not path or not os.path.isfile(path):
        raise Exception(f"Download failed: {link}")
    try:
        size = os.path.getsize(path)
    except OSError:
        raise Exception(f"Download failed: {link}")
    if size == 0:
        try:
            os.remove(path)
        except OSError:
            pass
        raise Exception(f"wget downloaded an empty file: {link}")

    try:
        with open(path, "rb") as f:
            raw = f.read(512)
    except OSError as error:
        raise Exception(f"Download failed: {link}") from error

    content_start = raw.lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    html_signatures = (b"<!doctype", b"<html", b"<head", b"<body", b"<?xml")
    suffix = Path(path).suffix.lower()
    if suffix in (".html", ".htm") or any(
        content_start.startswith(sig) for sig in html_signatures
    ):
        try:
            os.remove(path)
        except OSError:
            pass
        raise Exception(
            f"wget downloaded an HTML page instead of the expected file: {link}"
        )


def parse_src_link(src_link):
    src_info = {"url": src_link}
    src_link_changed = ""
    if src_link.startswith("git://") or src_link.startswith("git@") \
            or src_link.startswith("https://") or src_link.startswith("http://"):
        src_link_split = src_link.split(';')
        if src_link.startswith("git://github.com/"):
            src_link_changed = change_src_link_to_https(src_link_split[0])
        elif src_link.startswith("git@github.com:"):
            src_link_changed = src_link_split[0]
        else:
            if "rubygems.org" in src_link:
                src_info["rubygems"] = True
            src_link_changed = src_link_split[0]

        branch_info = [s for s in src_link_split if s.startswith('branch')]
        tag_info = [s for s in src_link_split if s.startswith('tag')]

        src_info["url"] = src_link_changed
        src_info["branch"] = branch_info
        src_info["tag"] = tag_info
    return src_info


_WGET_FINAL_URL = re.compile(r"URL:(https?://\S+)")


def _final_url_from_wget_stderr(stderr: str) -> str:
    """Return the last URL wget printed, which is the file it saved."""
    found = _WGET_FINAL_URL.findall(stderr or "")
    return found[-1] if found else ""


def _download_dir_entries(path: str) -> set:
    """Return absolute paths of the directory's immediate children."""
    if not path or not os.path.isdir(path):
        return set()
    found = set()
    for child in Path(path).iterdir():
        found.add(os.path.abspath(str(child)))
    return found


def _remove_new_download_entries(path: str, keep: set) -> None:
    """Remove children created by this download and leave ``keep`` in place."""
    if not path or not os.path.isdir(path):
        return
    for child in Path(path).iterdir():
        if os.path.abspath(str(child)) in keep:
            continue
        try:
            if child.is_symlink() or child.is_file():
                child.unlink()
            else:
                shutil.rmtree(child)
        except OSError as error:
            logger.warning(f"Failed to clear download directory {child}: {error}")


def _split_gitiles_revision(rest):
    """Split the path after Gitiles '+' into revision segments and a subdirectory.

    ``refs/tags/<name>`` and ``refs/heads/<name>`` use one segment for the ref
    name. ``refs/remotes/<remote>/<name>`` uses those three segments. Any other
    revision is the first segment (tag, branch, HEAD, or object id).
    """
    if not rest or rest[0] != "refs":
        if not rest:
            return [], []
        return rest[:1], rest[1:]
    if len(rest) >= 2 and rest[1] in ("tags", "heads"):
        if len(rest) < 3:
            return [], []
        return rest[:3], rest[3:]
    if len(rest) >= 2 and rest[1] == "remotes":
        if len(rest) < 4:
            return [], []
        return rest[:4], rest[4:]
    return [], []


def _gitiles_checkout_ref(revision) -> str:
    if (
        len(revision) >= 3
        and revision[0] == "refs"
        and revision[1] in ("tags", "heads")
    ):
        return revision[2]
    if len(revision) >= 4 and revision[0] == "refs" and revision[1] == "remotes":
        return revision[3]
    return revision[0] if revision else ""


_GITILES_VERSION_SEGMENT = re.compile(
    r"^(?:v\.?\s*)?\d+(?:\.\d+)*$",
    re.IGNORECASE,
)


def gitiles_link_version(url: str) -> str:
    """Return the version segment in a Chromium Gitiles path.

    The version is the first ``+`` path segment that is a number or dotted
    number, with an optional leading ``v``. ``refs/heads/releases/114/...``
    yields ``114``. A path with no such segment yields ``""``.
    """
    raw = (url or "").strip().split(";", 1)[0]
    parsed = urllib.parse.urlparse(raw)
    segments = [
        urllib.parse.unquote(segment)
        for segment in (parsed.path or "").split("/")
        if segment
    ]
    try:
        plus_at = segments.index("+")
    except ValueError:
        return ""
    for segment in segments[plus_at + 1:]:
        if _GITILES_VERSION_SEGMENT.match(segment):
            return segment
    return ""


def _gitiles_clone_attempts(link_version: str, checkout_to: str):
    """Checkout order for a Gitiles clone: link version, ``-c``, default branch.

    The first two attempts do not fall back to the default branch. The last
    attempt clones that branch and leaves the version empty.
    """
    attempts = []
    version = (link_version or "").strip()
    requested = (checkout_to or "").strip()
    if version:
        attempts.append((version, False))
    if requested and requested != version:
        attempts.append((requested, False))
    attempts.append(("", True))
    return attempts


def _gitiles_ref_kind(revision) -> str:
    """Classify a parsed Gitiles revision as tag, branch, commit, or name."""
    if (
        len(revision) >= 3
        and revision[0] == "refs"
        and revision[1] == "tags"
    ):
        return "tag"
    if (
        len(revision) >= 3
        and revision[0] == "refs"
        and revision[1] == "heads"
    ):
        return "branch"
    if revision and re.fullmatch(r"[0-9a-fA-F]{7,40}", revision[0]):
        return "commit"
    return "name"


def parse_chromium_gitiles_path(url: str):
    """Parse a Chromium Gitiles path URL.

    Returns ``(repo_url, archive_url, checkout_ref, ref_kind)`` when the URL is
    ``https://chromium.googlesource.com/{repo}/+/{revision}/{subdirectory}``.
    ``archive_url`` is the subdirectory ``+archive`` tarball. ``ref_kind`` is
    ``tag``, ``branch``, ``commit``, or ``name``. Other URLs, including a
    revision with no subdirectory, return ``None``.
    """
    raw = (url or "").strip()
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme != "https":
        return None
    if (parsed.hostname or "").lower() != "chromium.googlesource.com":
        return None
    segments = [
        urllib.parse.unquote(segment)
        for segment in (parsed.path or "").split("/")
        if segment
    ]
    try:
        plus_at = segments.index("+")
    except ValueError:
        return None
    if plus_at == 0:
        return None
    repo_segments = segments[:plus_at]
    if repo_segments[-1].endswith(".git"):
        repo_segments[-1] = repo_segments[-1][:-len(".git")]
        if not repo_segments[-1]:
            return None
    revision, subpath = _split_gitiles_revision(segments[plus_at + 1:])
    if not revision or not subpath:
        return None

    def _quote_path(parts):
        return "/".join(urllib.parse.quote(part, safe="+") for part in parts)

    repo_url = "https://chromium.googlesource.com/" + _quote_path(repo_segments)
    archive_url = (
        "https://chromium.googlesource.com/"
        + _quote_path(repo_segments + ["+archive"] + revision + subpath)
        + ".tar.gz"
    )
    checkout_ref = _gitiles_checkout_ref(revision)
    return repo_url, archive_url, checkout_ref, _gitiles_ref_kind(revision)


def _iter_whitelist_items(whitelist):
    """Yield repository URLs from a list or a comma-separated string."""
    if not whitelist:
        return
    items = [whitelist] if isinstance(whitelist, str) else list(whitelist)
    for item in items:
        if item is None:
            continue
        for piece in str(item).split(","):
            piece = piece.strip()
            if piece:
                yield piece


def _git_repo_key(url: str) -> str:
    """Identity of a git repository, ignoring clone-URL spelling.

    ``https``, ``ssh``, and ``git@host:path`` forms of the same GitHub
    repository share one key. A ``.git`` suffix, credentials, and a trailing
    slash do not change the key. GitHub keys use owner/repo only.
    """
    text = (url or "").strip()
    if not text:
        return ""
    text = change_ssh_link_to_https(text)
    scp = re.match(r"^git@([^:]+):(.+)$", text)
    if scp:
        text = f"https://{scp.group(1)}/{scp.group(2).lstrip('/')}"
    if text.startswith("git://"):
        text = "https://" + text[len("git://"):]
    if text.startswith("ssh://"):
        text = "https://" + text[len("ssh://"):]
    parsed = urllib.parse.urlsplit(text)
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = urllib.parse.unquote(parsed.path or "").strip("/")
    if path.endswith(".git"):
        path = path[:-4].strip("/")
    parts = [part for part in path.split("/") if part]
    if host == "github.com" and len(parts) >= 2:
        parts = parts[:2]
    if not host or not parts:
        return ""
    return host + "/" + "/".join(part.lower() for part in parts)


def _whitelist_skip_message(url: str, whitelist) -> str:
    """Message when url's repository is listed. Empty when it is not."""
    key = _git_repo_key(url)
    if not key:
        return ""
    for item in _iter_whitelist_items(whitelist):
        if _git_repo_key(item) == key:
            return (
                "Skipped because the repository is included in the whitelist: "
                f"{item.strip()}"
            )
    return ""


def _one_depth_message(reason: str) -> str:
    """Success text when only repository root files were downloaded."""
    return f"Downloaded 1 depth only. {reason}"


def cli_download_and_extract(link: str, target_dir: str, log_dir: str, checkout_to: str = "",
                             compressed_only: bool = False, ssh_key: str = "",
                             id: str = "", git_token: str = "",
                             called_cli: bool = True,
                             output: bool = False,
                             size_limit_gb: Optional[float] = None,
                             timeout: int = SIGNAL_TIMEOUT,
                             whitelist=None,
                             root_only_on_timeout: bool = False,
                             force_root_only: bool = False,
                             ) -> Tuple[bool, str, str, str, str]:
    global logger

    success = True
    msg = ""
    msg_wget = ""
    oss_name = ""
    oss_version = ""
    clarified_from_git = ""
    downloaded_link = ""
    size_limit_blocked = False
    downloaded_one_depth = False
    one_depth_reason = ""
    attempted_root_only = False
    log_file_name = "fosslight_download_" + \
        datetime.now().strftime('%Y%m%d_%H-%M-%S')+".txt"
    logger, log_item = init_log(os.path.join(log_dir, log_file_name))
    requested_link = link.strip()
    link = requested_link
    before_entries = set()
    is_rubygems = False
    link_version_failure = ""
    # One overall deadline for the whole download: git clone, then HTTP/wget.
    owner = _enter_download_watchdog(timeout, new_operation=True)

    try:
        before_entries = _download_dir_entries(target_dir)
        if not link:
            success = False
            msg = "Need a link to download."
        elif os.path.isfile(target_dir):
            success = False
            msg = f"The target directory exists as a file.: {target_dir}"
        elif os.path.exists(link) or os.path.isdir(link) or os.path.isfile(link):
            success = False
            msg = f"You cannot enter a path instead of a link.: {link}"
        else:
            src_info = parse_src_link(link)
            link = src_info.get("url", "")
            tag = ''.join(src_info.get("tag",  "")).split('=')[-1]
            branch = ''.join(src_info.get("branch", "")).split('=')[-1]
            is_rubygems = src_info.get("rubygems", False)
            debian_snapshot_handled = False
            debian_exact_clone = False
            tracker_source, tracker_git = resolve_debian_tracker(
                link, timeout=_download_request_timeout(10)
            )
            _raise_if_download_timed_out()
            if tracker_source:
                checkout_text = (checkout_to or "").strip()
                exact_git_ref = ""
                if tracker_git and checkout_text:
                    exact_git_ref = _debian_exact_checkout_ref(
                        tracker_git, checkout_text
                    )
                    _raise_if_download_timed_out()
                if exact_git_ref:
                    logger.info(
                        "Debian tracker exact version %s -> %s (%s)",
                        checkout_text, tracker_git, exact_git_ref,
                    )
                    link = tracker_git
                    checkout_to = exact_git_ref
                    debian_exact_clone = True
                elif checkout_text:
                    snapshot_archives = debian_snapshot_source_archives(
                        tracker_source, checkout_text,
                        timeout=_download_request_timeout(10),
                    )
                    _raise_if_download_timed_out()
                    if snapshot_archives:
                        root_only = force_root_only or bool(
                            tracker_git and _whitelist_skip_message(
                                tracker_git, whitelist
                            )
                        )
                        if root_only:
                            success = False
                            msg = (
                                "Debian snapshot root-only download is not supported"
                            )
                            debian_snapshot_handled = True
                        else:
                            logger.info(
                                "Debian tracker exact snapshot version %s %s",
                                tracker_source, checkout_text,
                            )
                            (
                                success, msg, downloaded_link
                            ) = download_debian_snapshot_source(
                                tracker_source, checkout_text, target_dir,
                                size_limit_gb=size_limit_gb,
                                archives=snapshot_archives,
                            )
                            debian_snapshot_handled = True
                            if success:
                                oss_name = tracker_source
                                oss_version = checkout_text
                                msg = ""
                    else:
                        success = False
                        msg = (
                            "Debian snapshot exact version not found: "
                            f"{tracker_source} {checkout_text}"
                        )
                        debian_snapshot_handled = True
                elif tracker_git:
                    logger.info(
                        "Debian tracker git repository: %s", tracker_git
                    )
                    link = tracker_git
            attempts = download_version_attempts(link, checkout_to)

            gitiles = parse_chromium_gitiles_path(link.split(";", 1)[0])
            if debian_snapshot_handled:
                pass
            elif gitiles and not is_rubygems:
                repo_url, archive_url, checkout_ref, _ref_kind = gitiles
                existing_entries = _download_dir_entries(target_dir)
                archive_ok = False
                # A timeout retry wants the repository root, not the subdirectory archive.
                if not force_root_only:
                    logger.info(
                        "Chromium Gitiles path; downloading subdirectory archive: %s",
                        archive_url,
                    )
                    (
                        success, downloaded_file, msg_wget, oss_name, oss_version, resolved_link
                    ) = download_wget(
                        archive_url, target_dir, compressed_only, checkout_to,
                        size_limit_gb=size_limit_gb,
                        allow_latest=False,
                    )
                    if _is_size_limit_block_message(msg_wget):
                        size_limit_blocked = True
                        success = False
                        msg = msg_wget
                    elif success and downloaded_file:
                        archive_ok = extract_compressed_file(
                            downloaded_file, target_dir, True, True
                        )
                        _raise_if_download_timed_out()
                        if archive_ok:
                            downloaded_link = resolved_link
                            success = True
                            oss_version = checkout_ref
                            clarified_from_git = ""
                            msg = ""
                            msg_wget = ""
                        else:
                            msg_wget = (
                                f"Failed to extract downloaded file: {downloaded_file}"
                            )
                            success = False
                            try:
                                if os.path.isfile(downloaded_file):
                                    os.remove(downloaded_file)
                            except OSError:
                                pass
                root_only = False
                if not archive_ok and not size_limit_blocked:
                    root_only = force_root_only or bool(
                        _whitelist_skip_message(repo_url, whitelist)
                    )
                    attempted_root_only = attempted_root_only or root_only
                    if root_only:
                        logger.info("Downloading root files only: %s", repo_url)
                    else:
                        logger.info(
                            "Chromium Gitiles subdirectory archive failed; "
                            "cloning repository: %s",
                            repo_url,
                        )
                if not archive_ok and not size_limit_blocked:
                    link_version = gitiles_link_version(link.split(";", 1)[0])
                    clone_attempts = _gitiles_clone_attempts(link_version, checkout_to)
                    for ref, allow_default in clone_attempts:
                        _remove_new_download_entries(target_dir, existing_entries)
                        if _download_dir_entries(target_dir):
                            success = False
                            msg = (
                                "Target directory is not empty; "
                                "repository clone was not started."
                            )
                            break
                        (
                            success_git, msg, oss_name, oss_version, clarified_from_git
                        ) = download_git_clone(
                            repo_url, target_dir, ref, "", "",
                            ssh_key, id, git_token, called_cli,
                            size_limit_gb=size_limit_gb,
                            allow_default_branch_fallback=allow_default,
                            root_only=root_only,
                        )
                        if _is_size_limit_block_message(msg):
                            size_limit_blocked = True
                            success = False
                            break
                        if success_git:
                            downloaded_link = change_ssh_link_to_https(repo_url)
                            success = True
                            downloaded_one_depth = root_only
                            if root_only:
                                one_depth_reason = "timeout" if force_root_only else "whitelist"
                            msg = ""
                            msg_wget = ""
                            break
                        success = False
            else:
                for attempt_index, (attempt_link, attempt_checkout, allow_latest) in enumerate(attempts):
                    if attempt_index:
                        parts = []
                        if msg:
                            parts.append(f"git fail: {msg}")
                        if msg_wget:
                            parts.append(f"wget fail: {msg_wget}")
                        link_version_failure = ", ".join(parts)
                        logger.info(
                            "Link version download failed; retry with checkout version "
                            f"{attempt_checkout}. {link_version_failure}"
                        )
                        success = True
                        msg = ""
                        msg_wget = ""
                        oss_name = ""
                        oss_version = ""
                        clarified_from_git = ""
                        downloaded_link = ""
                        size_limit_blocked = False
                        downloaded_one_depth = False
                        one_depth_reason = ""
                        attempted_root_only = False

                    # NuGet publishes a binary nupkg. Clone the nuspec repository commit.
                    # If that checkout fails, checkout the NuGet version on the same repo.
                    nuget = resolve_nuget_source(
                        attempt_link, attempt_checkout, allow_latest=allow_latest
                    )
                    if nuget is not None:
                        _raise_if_download_timed_out()
                        oss_name = nuget.get("oss_name") or ""
                        if nuget.get("error"):
                            success = False
                            msg = nuget["error"]
                            oss_version = nuget.get("version") or ""
                        else:
                            root_only = force_root_only or bool(_whitelist_skip_message(
                                nuget["repo_url"], whitelist
                            ))
                            attempted_root_only = attempted_root_only or root_only
                            if root_only:
                                logger.info(
                                    "Whitelisted repository; downloading root files only: %s",
                                    nuget["repo_url"],
                                )
                            before_commit = _download_dir_entries(target_dir)
                            success, msg, repo_url = download_git_at_commit(
                                nuget["repo_url"], nuget["commit"], target_dir,
                                size_limit_gb=size_limit_gb,
                                root_only=root_only,
                            )
                            if success:
                                downloaded_link = repo_url
                                oss_version = nuget["version"]
                                clarified_from_git = ""
                                downloaded_one_depth = root_only
                                if root_only:
                                    one_depth_reason = "timeout" if force_root_only else "whitelist"
                                msg = ""
                                msg_wget = ""
                            else:
                                size_limit_blocked = _is_size_limit_block_message(msg)
                                checkout_ref = (nuget.get("version") or "").strip()
                                # A pre-filled directory was refused before init. Do not delete it.
                                if (
                                    not size_limit_blocked
                                    and checkout_ref
                                    and "not an empty directory" not in (msg or "")
                                ):
                                    logger.info(
                                        "NuGet commit checkout failed; "
                                        "retry checkout %s. %s",
                                        checkout_ref,
                                        msg,
                                    )
                                    _remove_new_download_entries(
                                        target_dir, before_commit
                                    )
                                    (
                                        success_git,
                                        checkout_msg,
                                        _,
                                        checked_out_ref,
                                        _,
                                    ) = download_git_clone(
                                        repo_url,
                                        target_dir,
                                        checkout_ref,
                                        "",
                                        "",
                                        ssh_key,
                                        id,
                                        git_token,
                                        called_cli,
                                        size_limit_gb=size_limit_gb,
                                        allow_default_branch_fallback=False,
                                        root_only=root_only,
                                    )
                                    if _is_size_limit_block_message(checkout_msg):
                                        size_limit_blocked = True
                                        success = False
                                        msg = checkout_msg
                                    elif success_git:
                                        success = True
                                        downloaded_link = repo_url
                                        # Report the tag or branch that was checked out.
                                        oss_version = checked_out_ref or checkout_ref
                                        clarified_from_git = ""
                                        downloaded_one_depth = root_only
                                        if root_only:
                                            one_depth_reason = (
                                                "timeout" if force_root_only else "whitelist"
                                            )
                                        msg = ""
                                        msg_wget = ""
                                    else:
                                        success = False
                                        _remove_new_download_entries(
                                            target_dir, before_commit
                                        )
                                        if checkout_msg:
                                            msg = (
                                                f"{msg}; checkout {checkout_ref} "
                                                f"failed: {checkout_msg}"
                                            )
                        if success or size_limit_blocked:
                            break
                        continue

                    # General download: git clone → requests → system wget.
                    # A whitelisted repository is cloned with only its root files
                    # and is not fetched by wget.
                    root_only = force_root_only or bool(
                        _whitelist_skip_message(attempt_link, whitelist)
                    )
                    attempted_root_only = attempted_root_only or root_only
                    if root_only:
                        logger.info(
                            "Whitelisted repository; downloading root files only: %s",
                            attempt_link,
                        )
                    success_git, msg, oss_name, oss_version, clarified_from_git = download_git_clone(
                        attempt_link, target_dir, attempt_checkout, tag, branch,
                        ssh_key, id, git_token, called_cli, size_limit_gb=size_limit_gb,
                        allow_default_branch_fallback=not debian_exact_clone,
                        root_only=root_only)
                    link = change_ssh_link_to_https(attempt_link)
                    if success_git:
                        downloaded_link = link
                        success = True
                        downloaded_one_depth = root_only
                        if root_only:
                            one_depth_reason = "timeout" if force_root_only else "whitelist"
                    elif root_only:
                        success = False
                    size_limit_blocked = _is_size_limit_block_message(msg)
                    if size_limit_blocked:
                        success = False
                    elif (not is_rubygems) and (not success_git) and not root_only:
                        success, downloaded_file, msg_wget, oss_name, oss_version, resolved_link = download_wget(
                            link, target_dir, compressed_only, attempt_checkout,
                            size_limit_gb=size_limit_gb,
                            allow_latest=allow_latest,
                        )
                        if _is_size_limit_block_message(msg_wget):
                            size_limit_blocked = True
                            success = False
                            msg = msg_wget
                        elif success and downloaded_file:
                            success = extract_compressed_file(
                                downloaded_file, target_dir, True, compressed_only
                            )
                            if success:
                                downloaded_link = resolved_link
                            else:
                                # Extract failed (e.g. non-archive when compressed_only): fail
                                msg_wget = (
                                    f"Failed to extract downloaded file: {downloaded_file}"
                                )
                                try:
                                    if os.path.isfile(downloaded_file):
                                        os.remove(downloaded_file)
                                except OSError:
                                    pass
                    # Download from rubygems.org
                    elif is_rubygems and shutil.which("gem"):
                        _raise_if_download_timed_out()
                        success = gem_download(link, target_dir, attempt_checkout)
                        # Do not accept a gem that finished, or was stopped, after the deadline.
                        _raise_if_download_timed_out()
                        if success:
                            downloaded_link = link
                    if success or size_limit_blocked:
                        break
        if size_limit_blocked:
            # Keep a clear size-limit message (do not wrap as git/wget fail)
            pass
        elif success:
            # wget/gem may succeed after git failed; do not keep leftover git fail text.
            # A root-only download is still a success, and the message says so.
            msg = _one_depth_message(one_depth_reason) if downloaded_one_depth else ""
        elif msg:
            if is_rubygems:
                msg = f'gem download: {success}'
            elif (
                not msg.startswith("NuGet ")
                and not msg.startswith("Version ")
                and not msg.startswith("Debian snapshot")
                and not msg.startswith("Download failed:")
                and not msg.startswith("Failed to extract")
            ):
                msg = f'git fail: {msg}'
                if msg_wget:
                    msg = f'{msg}, wget fail: {msg_wget}'
        elif msg_wget:
            msg = f'wget fail: {msg_wget}'
        if (
            link_version_failure
            and not success
            and not size_limit_blocked
            and msg
        ):
            msg = f"link version failed ({link_version_failure}); {msg}"

    except TimeOutException as error:
        # The deadline already passed. A root-only retry needs its own timeout.
        if root_only_on_timeout and not force_root_only and not attempted_root_only:
            logger.info("Download timed out; retrying 1 depth only: %s", requested_link)
            _remove_new_download_entries(target_dir, before_entries)
            (
                retry_success, retry_msg, retry_name, retry_version, retry_clarified
            ) = cli_download_and_extract(
                requested_link, target_dir, log_dir, checkout_to,
                compressed_only, ssh_key, id, git_token, called_cli,
                output, size_limit_gb=size_limit_gb, timeout=timeout,
                whitelist=whitelist, root_only_on_timeout=False,
                force_root_only=True,
            )
            if retry_success or _is_size_limit_block_message(retry_msg):
                return retry_success, retry_msg, retry_name, retry_version, retry_clarified
            _remove_new_download_entries(target_dir, before_entries)
        success = False
        msg = str(error)
    except Exception as error:
        success = False
        msg = str(error)
    finally:
        _exit_download_watchdog(owner)

    clarified_version = (
        clarified_from_git
        if success and clarified_from_git
        else clarified_version_from_oss_version(oss_version)
    )
    output_link = downloaded_link if success else ""
    output_result = {
        "success": success,
        "message": msg,
        "link": output_link,
        "oss_name": oss_name,
        "oss_version": oss_version,
        "clarified_version": clarified_version,
    }
    if output:
        output_json = os.path.join(log_dir, "fosslight_download_output.json")
        with open(output_json, 'w') as f:
            json.dump(output_result, f, indent=4)

    logger.info(f"\n* FOSSLight Downloader - Result: {output_result})")
    return success, msg, oss_name, oss_version, clarified_version


def get_ref_to_checkout(checkout_to, ref_list):
    ref_to_checkout = checkout_to
    try:
        checkout_to = checkout_to.strip()
        if checkout_to in ref_list:
            return checkout_to

        for prefix in prefix_refs:
            ref_to_checkout = prefix+checkout_to
            if ref_to_checkout in ref_list:
                return ref_to_checkout

        ref_to_checkout = next(
            x for x in ref_list if x.endswith(checkout_to))
    except Exception as error:
        logger.warning(f"git find ref - failed: {error}")
    return ref_to_checkout


def get_remote_refs(git_url: str):
    if not git_url:
        return {"tags": [], "branches": []}
    tags = []
    branches = []
    try:
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GIT_ASKPASS"] = "echo"
        env["GIT_CREDENTIAL_HELPER"] = ""
        if "GIT_SSH_COMMAND" not in env:
            env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes -o StrictHostKeyChecking=no"
        else:
            env["GIT_SSH_COMMAND"] = env["GIT_SSH_COMMAND"] + " -o BatchMode=yes"
        cp = subprocess.run(
            ["git", "-c", "credential.helper=", "-c", "credential.helper=!",
             "ls-remote", "--tags", "--heads", git_url],
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=_download_request_timeout(30),
            stdin=subprocess.DEVNULL)
        if cp.returncode == 0:
            for line in cp.stdout.splitlines():
                parts = line.split('\t')
                if len(parts) != 2:
                    continue
                ref = parts[1]
                if ref.startswith('refs/tags/'):
                    tags.append(ref[len('refs/tags/'):])
                elif ref.startswith('refs/heads/'):
                    branches.append(ref[len('refs/heads/'):])
    except Exception as e:
        logger.debug(f"get_remote_refs - failed: {e}")
    return {"tags": tags, "branches": branches}


_BASE_SEMVER_FOR_CHECKOUT = re.compile(
    r'^(?:v\.? ?)?(\d+)\.(\d+)(?:\.(\d+))?'
    r'(?:(?:-[0-9A-Za-z.-]+)|(?:\.[A-Za-z][0-9A-Za-z.-]*))?'
    r'(?:\+[0-9A-Za-z.-]+)?$',
    re.IGNORECASE,
)
_SEMVER_IN_REF = re.compile(
    r'(?:^v\.? ?|[-_@]v\.? ?|[-_@])'
    r'(\d+)\.(\d+)\.(\d+)'
    r'(?:(?:-[0-9A-Za-z.-]+)|(?:\.[A-Za-z][0-9A-Za-z.-]*))?'
    r'(?:\+[0-9A-Za-z.-]+)?'
    r'(?=[-_@]|$)',
    re.IGNORECASE,
)
_SEMVER_AT_REF_START = re.compile(
    r'^(\d+)\.(\d+)\.(\d+)'
    r'(?:(?:-[0-9A-Za-z.-]+)|(?:\.[A-Za-z][0-9A-Za-z.-]*))?'
    r'(?:\+[0-9A-Za-z.-]+)?'
    r'(?=[-_@]|$)',
    re.IGNORECASE,
)
_SEMVER_DOT_QUALIFIER_IN_STR = re.compile(
    r'(\d+)\.(\d+)\.(\d+)\.[A-Za-z][0-9A-Za-z.-]*',
    re.IGNORECASE,
)
_CLARIFIED_MAJOR_ONLY_FULL = re.compile(r'^(?:v\.? ?)?(\d+)$', re.IGNORECASE)
# PEP 440 epoch (N!version). The release after '!' is not a reliable clarified version.
_PEP440_EPOCH_VERSION = re.compile(r'^\d+!')
# Maven / OSGi style: 1.1.7.7 (more than three numeric segments; not strict semver)
_PURE_DOT_NUMERIC_VERSION = re.compile(r'^\d+(\.\d+)+$')
# Three-part x.y.z anywhere (e.g. R0.3.6, pkg0.3.6) — tried before two-part fallback
_SEMVER_THREE_IN_STR = re.compile(r'(\d+)\.(\d+)\.(\d+)')
# Two-part x.y not preceded by digit. and not followed by .digit
# (avoids taking "3.6" from "0.3.6" or "2.3" from "1.2.3")
_CLARIFIED_TWO_IN_STR = re.compile(r'(?<!\d\.)(\d+)\.(\d+)(?!\.\d)')
_CLARIFIED_MAJOR_IN_STR = re.compile(
    r'(?:^|[-_/])(?:v\.? ?)?(\d+)(?=[^.\d]|$)', re.IGNORECASE
)
# Trailing tarball version: ...-1.2.3 or ...-4.19.1.1-release (GNU / GitHub archive names)
_ARCHIVE_VERSION_TAIL = re.compile(
    r'-((?:\d+\.)+\d+(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?)$',
    re.IGNORECASE,
)
# crates.io: API download URL ends with .../name/VERSION/download (basename must not be used as version)
_CRATES_IO_API_VERSION = re.compile(
    r'/api/v1/crates/[^/]+/([^/]+)/download/?$',
    re.IGNORECASE,
)
# crates.io: .../crates/CRATE_NAME/VERSION
_CRATES_IO_WEB_VERSION = re.compile(
    r'/crates/[^/]+/([^/?#]+)/?(?:$|[?#])',
    re.IGNORECASE,
)
_MAVEN_CLASSIFIER_SUFFIX_VERSION = re.compile(
    r'^(\d+(?:\.\d+){1,3})-(?:sources?|src|javadoc)(?:[-.].*)?$',
    re.IGNORECASE,
)


def _strip_debian_epoch_prefix(s: str) -> str:
    if re.match(r'^\d+:', s):
        return s.split(':', 1)[1]
    return s


def clarified_version_from_oss_version(oss_version: str) -> str:
    """Extract major, major.minor, or major.minor.patch from oss_version/ref string."""
    s = (oss_version or "").strip()
    if not s:
        return ""
    if _PEP440_EPOCH_VERSION.match(s):
        return ""
    core = _strip_leading_v_prefix(_strip_debian_epoch_prefix(s))
    if _PURE_DOT_NUMERIC_VERSION.match(core):
        return core
    m = _BASE_SEMVER_FOR_CHECKOUT.match(core)
    if m:
        if m.group(3):
            return f"{m.group(1)}.{m.group(2)}.{m.group(3)}"
        return f"{m.group(1)}.{m.group(2)}"
    m = _CLARIFIED_MAJOR_ONLY_FULL.match(core)
    if m:
        return m.group(1)
    m = _SEMVER_IN_REF.search(core) or _SEMVER_AT_REF_START.match(core)
    if m:
        return f"{m.group(1)}.{m.group(2)}.{m.group(3)}"
    m = _SEMVER_DOT_QUALIFIER_IN_STR.search(core)
    if m:
        return f"{m.group(1)}.{m.group(2)}.{m.group(3)}"
    m = _SEMVER_THREE_IN_STR.search(core)
    if m:
        return f"{m.group(1)}.{m.group(2)}.{m.group(3)}"
    m = _CLARIFIED_TWO_IN_STR.search(core)
    if m:
        return f"{m.group(1)}.{m.group(2)}"
    m = _CLARIFIED_MAJOR_IN_STR.search(core)
    if m:
        return m.group(1)
    return ""


def _strip_known_archive_suffixes(filename: str) -> str:
    """Remove trailing compression/archive extensions (e.g. bison-3.8.2.tar.xz -> bison-3.8.2)."""
    name = filename
    while name:
        low = name.lower()
        stripped = False
        for ext in sorted(compression_extension, key=len, reverse=True):
            if low.endswith(ext):
                name = name[: -len(ext)]
                stripped = True
                break
        if not stripped:
            break
    return name


def _version_string_from_archive_stem(stem: str) -> str:
    """Take trailing version segment from name-version stems (e.g. bison-3.8.2 -> 3.8.2).

    If the basename itself is a version (e.g. v3.28.3, 1.1.7.7), return it.
    Plain package names without a version (e.g. printf) return "".
    """
    if not stem:
        return ""
    m = _ARCHIVE_VERSION_TAIL.search(stem)
    if m:
        version = m.group(1)
        # Maven source/javadoc artifact names can include classifier suffixes
        # (e.g. 2.12-sources). Keep the base numeric version for checkout hint.
        classifier = _MAVEN_CLASSIFIER_SUFFIX_VERSION.match(version)
        if classifier:
            return classifier.group(1)
        return version
    core = _strip_leading_v_prefix(_strip_debian_epoch_prefix(stem))
    if (
        _PURE_DOT_NUMERIC_VERSION.match(core)
        or _BASE_SEMVER_FOR_CHECKOUT.match(core)
        or _CLARIFIED_MAJOR_ONLY_FULL.match(core)
    ):
        return stem
    return ""


def _oss_version_hint_from_wget_link(link: str, downloaded_file: str) -> str:
    """Version string from last URL path segment or saved filename for clarified_version."""
    if link:
        path = urllib.parse.urlparse(link).path or ""
        m = _CRATES_IO_API_VERSION.search(path)
        if m:
            return m.group(1)
        m = _CRATES_IO_WEB_VERSION.search(path)
        if m:
            return m.group(1)

    for src in (link, downloaded_file):
        if not src:
            continue
        if isinstance(src, str) and src.startswith(("http://", "https://")):
            path = urllib.parse.urlparse(src).path
            base = os.path.basename(path.rstrip("/"))
        else:
            base = os.path.basename(str(src))
        if not base:
            continue
        stem = _strip_known_archive_suffixes(base)
        if not stem or stem.lower() == "download":
            continue
        hint = _version_string_from_archive_stem(stem)
        if hint:
            return hint
    return ""


def _strip_leading_v_prefix(s: str) -> str:
    return re.sub(r'^(?:v\.? ?)?', '', s.strip(), flags=re.IGNORECASE)


def _repo_name_from_git_url(git_url: str) -> str:
    """Extract repository name from common git HTTPS/SSH URLs."""
    if not git_url:
        return ""
    url = git_url.strip().rstrip('/')
    if url.endswith('.git'):
        url = url[:-4]
    m = re.match(r'git@[^:]+:[^/]+/([^/@?#]+)$', url)
    if m:
        return m.group(1)
    path = urllib.parse.urlparse(url).path.strip('/')
    if path:
        segments = path.split('/')
        if len(segments) >= 2:
            return segments[-1]
    return ""


def _repo_prefixed_version_refs(repo_name: str, base: str) -> List[str]:
    """Build {repo}-v{version} style tag candidates from checkout hint."""
    if not repo_name or not base:
        return []
    base = base.strip()
    core = _strip_leading_v_prefix(base)
    if not core:
        return []
    repo = repo_name.strip()
    candidates = [
        f"{repo}-v{core}",
        f"{repo}-v.{core}",
        f"{repo}_{core}",
        f"{repo}-{core}",
    ]
    seen = set()
    result = []
    for candidate in candidates:
        if candidate not in seen:
            seen.add(candidate)
            result.append(candidate)
    return result


def _match_exact_or_v_prefix_ref(base: str, ref_set: set) -> Optional[str]:
    """Exact ref match, or ref equal to base after optional leading v/v./v."""
    if base in ref_set:
        return base
    base_normalized = _strip_leading_v_prefix(base)
    ver_re = re.compile(
        r'^(?:v\.? ?)?' + re.escape(base_normalized) + r'$', re.IGNORECASE
    )
    candidates = [c for c in ref_set if ver_re.match(c)]
    if candidates:
        return min(candidates, key=lambda x: (len(x), x.lower()))
    return None


def _collect_same_major_minor_refs(
    ref_set: set, base_major: int, base_minor: int
) -> List[Tuple[str, int]]:
    same_maj_min: List[Tuple[str, int]] = []
    for c in ref_set:
        s = c.strip()
        m = _SEMVER_IN_REF.search(s) or _SEMVER_AT_REF_START.match(s)
        if m and int(m.group(1)) == base_major and int(m.group(2)) == base_minor:
            same_maj_min.append((c, int(m.group(3))))
    return same_maj_min


def _try_semver_checkout(base: str, ref_set: set) -> Tuple[bool, str, str]:
    """Match ``base`` as SemVer against ``ref_set``.

    Returns ``(resolved, ref_or_empty, clarified_version)``.
    ``base`` is only the checkout hint (major.minor, optional patch).
    ``clarified_version`` comes from ``clarified_version_from_oss_version``
    on the selected ref, not from ``base``.
    """
    _v = _BASE_SEMVER_FOR_CHECKOUT.match(base.strip())
    if not _v:
        return False, "", ""
    base_major, base_minor = int(_v.group(1)), int(_v.group(2))
    base_patch = int(_v.group(3)) if _v.group(3) else 0
    same_maj_min = _collect_same_major_minor_refs(ref_set, base_major, base_minor)
    if same_maj_min:
        exact_patch = [x for x in same_maj_min if x[1] == base_patch]
        if exact_patch:
            ref = min(exact_patch, key=lambda x: (len(x[0]), x[0].lower()))[0]
            return True, ref, clarified_version_from_oss_version(ref)
        if _v.group(3):
            return True, "", ""
        ref = max(same_maj_min, key=lambda x: x[1])[0]
        return True, ref, clarified_version_from_oss_version(ref)
    if _v.group(3):
        return True, "", ""
    return False, "", ""


def _match_boundary_suffix_ref(base: str, ref_set: set) -> Optional[str]:
    """Return the shortest ref that ends with ``base`` at a separator boundary."""
    # Fallback: find refs that end with the input version (case-insensitive),
    # but only when the match starts at a separator boundary (-, _, /, ., @)
    # or covers the entire ref. This prevents "2" from matching "3.02".
    # e.g. input "stable202002" matches branch "edk2-stable202002" (boundary: '-')
    # e.g. input "0.3.6" matches tag "@serenityjs/logger@0.3.6" (boundary: '@')
    _BOUNDARY_CHARS = {'-', '_', '/', '.', '@'}
    base_lower = base.lower()
    containing_refs = []
    for r in ref_set:
        r_lower = r.lower()
        if not r_lower.endswith(base_lower):
            continue
        prefix_len = len(r_lower) - len(base_lower)
        if prefix_len == 0 or r_lower[prefix_len - 1] in _BOUNDARY_CHARS:
            containing_refs.append(r)
    if not containing_refs:
        return None
    # Prefer the shortest ref (most specific match)
    best = min(containing_refs, key=lambda x: (len(x), x.lower()))
    logger.info(f"Partial match: '{base}' found in ref '{best}'")
    return best


def _hint_has_full_debian_or_build_version(base: str) -> bool:
    """True when the hint looks like a Debian version with revision, epoch, or build suffix."""
    text = (base or "").strip()
    if not text or not any(marker in text for marker in ("-", "+", ":")):
        return False
    version = text.split(":", 1)[1] if ":" in text else text
    return bool(version) and version[0].isdigit()


def _try_resolve_checkout_base(base: str, ref_set: set) -> Tuple[Optional[str], Optional[str]]:
    """Match one base against ref_set. Returns (ref, clarified); use (None, None) to try next hint."""
    hit = _match_exact_or_v_prefix_ref(base, ref_set)
    if hit is not None:
        return hit, clarified_version_from_oss_version(hit)

    # Keep the full Debian revision. SemVer would otherwise collapse
    # 3.5.8-5+deb9u3 to patch 3.5.8 and pick a shorter ref such as 3.5.8.orig.
    # Compare the complete version so 1.2.3-1 does not match debian/2.1.2.3-1.
    if _hint_has_full_debian_or_build_version(base):
        suffix_hit = _match_debian_version_ref(base, ref_set)
        if suffix_hit is not None:
            return suffix_hit, clarified_version_from_oss_version(suffix_hit)

    resolved, ref, clar = _try_semver_checkout(base, ref_set)
    if resolved:
        return ref, clar

    # A Debian revision already used the complete-version matcher above.
    if not _hint_has_full_debian_or_build_version(base):
        suffix_hit = _match_boundary_suffix_ref(base, ref_set)
        if suffix_hit is not None:
            return suffix_hit, clarified_version_from_oss_version(suffix_hit)

    return None, None


def _match_debian_version_ref(base: str, ref_set: set) -> Optional[str]:
    """Match a complete Debian version, including a debian/ or path prefix."""
    hit = _match_exact_or_v_prefix_ref(base, ref_set)
    if hit is not None:
        return hit
    base_lower = (base or "").strip().lower()
    if not base_lower:
        return None
    matches = []
    for ref in ref_set:
        ref_lower = ref.lower()
        tail = ref_lower.rsplit("/", 1)[-1]
        if tail == base_lower or tail == f"v{base_lower}":
            matches.append(ref)
            continue
        if not ref_lower.endswith(base_lower):
            continue
        prefix_len = len(ref_lower) - len(base_lower)
        # Do not treat '.' as a boundary: 1.2.3-1 must not match 2.1.2.3-1.
        if prefix_len > 0 and ref_lower[prefix_len - 1] in {"-", "_", "/", "@"}:
            matches.append(ref)
    if not matches:
        return None
    return min(matches, key=lambda item: (len(item), item.lower()))


def _debian_exact_checkout_ref(git_url: str, version: str) -> str:
    """Return a git ref for the exact Debian version, or ''."""
    version = (version or "").strip()
    if not git_url or not version:
        return ""
    ref_dict = get_remote_refs(git_url)
    ref_set = {
        ref for ref in (ref_dict.get("tags", []) + ref_dict.get("branches", []))
        if ref and not ref.endswith("^{}")
    }
    return _match_debian_version_ref(version, ref_set) or ""


def _debian_snapshot_version_tokens(version: str) -> List[str]:
    """Return Debian version strings that may appear in snapshot filenames."""
    text = (version or "").strip().lower()
    if not text:
        return []
    tokens = [text]
    if ":" in text:
        tokens.append(text.split(":", 1)[1])
    upstream_src = tokens[-1]
    if "-" in upstream_src:
        tokens.append(upstream_src.rsplit("-", 1)[0])
    return [token for token in dict.fromkeys(tokens) if token]


def _debian_orig_component(name: str) -> str:
    """Return the addon name from ``.orig-<component>.tar.*``, or ''."""
    match = re.search(
        r"\.orig-([A-Za-z0-9-]+)\.tar(?:\.|$)", name or "", re.IGNORECASE
    )
    return match.group(1) if match else ""


def _pick_debian_snapshot_archives(
    archives: List[Tuple[str, str]], version: str
) -> List[Tuple[str, str]]:
    """Prefer the exact Debian revision archives over a shared .orig tarball."""
    tokens = _debian_snapshot_version_tokens(version)
    orig, components, debian, other = [], [], [], []
    for name, url in archives:
        low = name.lower()
        if _debian_orig_component(name):
            components.append((name, url))
        elif ".orig.tar" in low:
            orig.append((name, url))
        elif ".debian.tar" in low:
            debian.append((name, url))
        else:
            other.append((name, url))

    def _contains_token(items, token_list):
        return [
            item for item in items
            if any(token and token in item[0].lower() for token in token_list)
        ]

    def _best_token_matches(items):
        for token in sorted(tokens, key=len, reverse=True):
            matched = _contains_token(items, [token])
            if matched:
                return matched
        return []

    orig_match = _best_token_matches(orig) or orig
    component_match = _best_token_matches(components)
    debian_exact = _contains_token(debian, tokens[:2] or tokens)
    other_exact = _contains_token(other, tokens[:2] or tokens)
    if debian_exact and orig_match:
        return orig_match[:1] + component_match + debian_exact[:1]
    if other_exact:
        return other_exact[:1]
    if debian_exact:
        return debian_exact[:1]
    if orig_match:
        return orig_match[:1] + component_match
    return archives[:1]


def _single_new_extracted_subdir(target_dir: str, before_entries: set) -> str:
    """Return the only directory created under ``target_dir`` after extraction."""
    try:
        children = [
            os.path.abspath(str(path))
            for path in Path(target_dir).iterdir()
            if path.is_dir() and not path.is_symlink()
        ]
    except OSError:
        return ""
    new_dirs = [path for path in children if path not in before_entries]
    if len(new_dirs) == 1:
        return new_dirs[0]
    return ""


def _extract_debian_component_archive(archive: str, source_dir: str) -> bool:
    """Extract ``.orig-<component>`` into ``source_dir/<component>``."""
    component = _debian_orig_component(os.path.basename(archive))
    if not component or not source_dir:
        return False
    staging = os.path.join(source_dir, f".fosslight-orig-{component}")
    dest = os.path.join(source_dir, component)
    try:
        if os.path.isdir(staging):
            shutil.rmtree(staging)
        os.makedirs(staging)
        if not extract_compressed_file(archive, staging, True, True):
            return False
        children = list(Path(staging).iterdir())
        if os.path.isdir(dest):
            shutil.rmtree(dest)
        elif os.path.exists(dest):
            os.remove(dest)
        # dpkg-source renames a single top-level directory to the component name.
        if (
            len(children) == 1
            and children[0].is_dir()
            and not children[0].is_symlink()
        ):
            os.replace(str(children[0]), dest)
        else:
            os.makedirs(dest)
            for child in children:
                os.replace(str(child), os.path.join(dest, child.name))
        return True
    except OSError as error:
        logger.error(f"Debian component extract failed: {error}")
        return False
    finally:
        if os.path.isdir(staging):
            shutil.rmtree(staging, ignore_errors=True)


def download_debian_snapshot_source(
    source_pkg: str,
    version: str,
    target_dir: str,
    size_limit_gb: Optional[float] = None,
    archives: Optional[List[Tuple[str, str]]] = None,
) -> Tuple[bool, str, str]:
    """Download and extract the exact Debian snapshot source for ``version``.

    Returns ``(success, message, resolved_link)``.
    """
    if archives is None:
        archives = debian_snapshot_source_archives(
            source_pkg, version, timeout=_download_request_timeout(10)
        )
        _raise_if_download_timed_out()
    # shortcut: format 1.0 .diff.gz reconstruction unsupported, upgrade when a caller needs those packages
    if any(name.lower().endswith(".diff.gz") for name, _url in archives):
        return False, "Debian snapshot source format 1.0 is not supported", ""
    archives = _pick_debian_snapshot_archives(archives, version)
    if not archives:
        return False, f"Debian snapshot version not found: {source_pkg} {version}", ""

    Path(target_dir).mkdir(parents=True, exist_ok=True)
    before_entries = _download_dir_entries(target_dir)
    resolved_link = (
        "https://snapshot.debian.org/package/"
        f"{urllib.parse.quote(source_pkg)}/{urllib.parse.quote(version, safe='')}/"
    )
    downloaded = []
    remaining_limit = size_limit_gb
    limit_bytes = _size_limit_bytes(size_limit_gb)
    used_bytes = 0
    try:
        for name, url in archives:
            _raise_if_download_timed_out()
            if limit_bytes is not None:
                left = limit_bytes - used_bytes
                if left <= 0:
                    raise SizeLimitExceeded(
                        _size_limit_abort_message(
                            size_limit_gb, "before download", used_bytes
                        )
                    )
                remaining_limit = left / _BYTES_PER_GB
            logger.info(f"Debian snapshot download: {name}")
            local_path, _final_url = download_file(
                url, target_dir, size_limit_gb=remaining_limit
            )
            if not local_path:
                return False, f"Download failed: {url}", ""
            named_path = os.path.join(target_dir, name)
            if os.path.abspath(local_path) != os.path.abspath(named_path):
                os.replace(local_path, named_path)
            downloaded.append(named_path)
            used_bytes += os.path.getsize(named_path)

        orig_files = [
            path for path in downloaded
            if ".orig.tar" in os.path.basename(path).lower()
            and not _debian_orig_component(os.path.basename(path))
        ]
        component_files = [
            path for path in downloaded
            if _debian_orig_component(os.path.basename(path))
        ]
        debian_files = [
            path for path in downloaded if ".debian.tar" in os.path.basename(path).lower()
        ]
        other_files = [
            path for path in downloaded
            if path not in orig_files
            and path not in component_files
            and path not in debian_files
        ]
        for archive in orig_files or other_files:
            if not extract_compressed_file(archive, target_dir, True, True):
                return False, f"Failed to extract downloaded file: {archive}", ""
            _raise_if_download_timed_out()
        extract_into = _single_new_extracted_subdir(target_dir, before_entries)
        if (component_files or debian_files) and not extract_into:
            new_dirs = [
                path for path in _download_dir_entries(target_dir) - before_entries
                if os.path.isdir(path) and not os.path.islink(path)
            ]
            if new_dirs:
                return False, (
                    "Failed to extract downloaded file: "
                    "unresolved upstream directory"
                ), ""
            extract_into = target_dir
        elif not extract_into:
            extract_into = target_dir
        for archive in component_files:
            if not _extract_debian_component_archive(archive, extract_into):
                return False, f"Failed to extract downloaded file: {archive}", ""
            _raise_if_download_timed_out()
        for archive in debian_files:
            debian_dir = os.path.join(extract_into, "debian")
            if os.path.isdir(debian_dir):
                shutil.rmtree(debian_dir)
            if not extract_compressed_file(archive, extract_into, True, True):
                return False, f"Failed to extract downloaded file: {archive}", ""
            _raise_if_download_timed_out()
    except (SizeLimitExceeded, TimeOutException):
        raise
    except Exception as error:
        return False, str(error), ""
    _raise_if_download_timed_out()
    return True, "", resolved_link


def decide_checkout(checkout_to="", tag="", branch="", git_url=""):
    ref_dict = get_remote_refs(git_url)
    tag_set = set(ref_dict.get("tags", []))
    branch_set = set(ref_dict.get("branches", []))
    ref_set = tag_set | branch_set
    repo_name = _repo_name_from_git_url(git_url)

    for raw in (tag, branch, checkout_to):
        b = (raw or "").strip()
        if not b:
            continue
        for candidate in _repo_prefixed_version_refs(repo_name, b):
            ref, clar = _try_resolve_checkout_base(candidate, ref_set)
            if ref is not None:
                return ref, clar
        ref, clar = _try_resolve_checkout_base(b, ref_set)
        if ref is not None:
            return ref, clar

    return "", ""


def _git_url_with_http_credentials(git_url, credential_id="", git_token=""):
    """Return git_url with HTTP credentials embedded for ls-remote/clone."""
    if not (credential_id and git_token):
        return git_url
    try:
        parsed = urllib.parse.urlparse(git_url)
        if parsed.username or "@" in (parsed.netloc or ""):
            return git_url
        m = re.match(r"^(ht|f)tp(s?)\:\/\/", git_url)
        if not m:
            return git_url
        protocol = m.group()
        encoded_git_token = urllib.parse.quote(git_token, safe='')
        encoded_credential_id = urllib.parse.quote(credential_id, safe='')
        return git_url.replace(
            protocol, f"{protocol}{encoded_credential_id}:{encoded_git_token}@", 1
        )
    except (ValueError, TypeError, AttributeError) as error:
        logger.info(f"Failed to insert id, token to git url:{error}")
        return git_url


def _resolve_refs_to_checkout(
    checkout_to="",
    tag="",
    branch="",
    git_url="",
    credential_id="",
    git_token="",
):
    auth_url = _git_url_with_http_credentials(git_url, credential_id, git_token)

    # Preserve precedence: tag -> branch -> checkout_to
    resolved, clar = decide_checkout(checkout_to, tag, branch, auth_url)
    if resolved:
        return resolved, clar

    # Fallback when no ref is resolved but checkout_to is provided
    if (checkout_to or "").strip():
        ref = checkout_to.strip()
        return ref, clarified_version_from_oss_version(ref)

    return "", ""


def get_github_ossname(link):
    oss_name = ""
    p = re.compile(r'https?:\/\/github.com\/([^\/]+)\/([^\/\.]+)(\.git)?')
    match = p.match(link)
    if match:
        oss_name = f"{match.group(1)}-{match.group(2)}"
    return oss_name


def get_github_token(git_url):
    github_token = ""
    pattern = r'https://(.*?)@'
    search = re.search(pattern, git_url)
    if search:
        github_token = search.group(1)
    return github_token


def _size_limit_bytes(size_limit_gb: Optional[float]) -> Optional[int]:
    if size_limit_gb is None or size_limit_gb <= 0:
        return None
    return int(float(size_limit_gb) * _BYTES_PER_GB)


def _size_limit_abort_message(
    size_limit_gb: float, when: str, observed_bytes: int = 0
) -> str:
    observed = max(0, int(observed_bytes or 0))
    observed_gb = observed / _BYTES_PER_GB
    return (
        f"Download aborted: temporary directory size exceeded "
        f"limit ({float(size_limit_gb):g} GB) {when} "
        f"(observed {observed_gb:.2f}GB, observed_bytes={observed})."
    )


def _content_length_from_headers(headers) -> int:
    try:
        return int(headers.get("Content-Length") or 0)
    except (TypeError, ValueError):
        return 0


def _raise_if_content_length_over_limit(headers, size_limit_gb: Optional[float], when: str) -> None:
    limit = _size_limit_bytes(size_limit_gb)
    if limit is None:
        return
    content_length = _content_length_from_headers(headers)
    if content_length >= limit:
        raise SizeLimitExceeded(
            _size_limit_abort_message(size_limit_gb, when, content_length)
        )


def _raise_if_bytes_over_limit(num_bytes: int, size_limit_gb: Optional[float], when: str) -> None:
    limit = _size_limit_bytes(size_limit_gb)
    if limit is None:
        return
    if num_bytes >= limit:
        raise SizeLimitExceeded(
            _size_limit_abort_message(size_limit_gb, when, num_bytes)
        )


def _dir_size_bytes(path: str) -> int:
    total = 0
    if not path or not os.path.exists(path):
        return 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            fp = os.path.join(root, name)
            try:
                if os.path.islink(fp):
                    continue
                total += os.path.getsize(fp)
            except OSError:
                continue
    return total


def build_shallow_clone_cmd(
    git_url: str,
    target_dir: str,
    refs_to_checkout: str = "",
    root_only: bool = False,
) -> List[str]:
    cmd = [
        "git", "-c", "credential.helper=", "-c", "credential.helper=!",
        "clone", "--depth", "1", "--single-branch",
    ]
    if root_only:
        # Cone sparse checkout starts with the root files. blob:none skips other blobs.
        cmd.extend(["--filter=blob:none", "--sparse"])
    if refs_to_checkout:
        cmd.extend(["--branch", refs_to_checkout])
    cmd.extend([git_url, target_dir])
    return cmd


def run_git_clone_with_size_guard(
    cmd: List[str],
    env: dict,
    target_dir: str,
    size_limit_gb: Optional[float] = None,
    size_check_after_sec: int = SIZE_CHECK_AFTER_SECONDS,
    size_check_interval_sec: int = SIZE_CHECK_INTERVAL_SECONDS,
) -> Tuple[bool, str]:
    """Run git clone via Popen with delayed, periodic, and post-clone size checks.

    After ``size_check_after_sec``, check directory size once while still running.
    If under the limit, re-check every ``size_check_interval_sec``.
    When clone finishes successfully, check the final directory size again.
    Over limit → kill (if needed), fail while preserving the target contents.

    Returns (success, error_message).
    """
    limit = _size_limit_bytes(size_limit_gb)
    try:
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            # git writes UTF-8. Without an explicit encoding a non-UTF-8 locale (cp949 on
            # Korean Windows) fails on a Hangul path and git's output is lost.
            text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL,
        )
    except Exception as e:
        return False, str(e)

    def _fail_for_size(elapsed_hint: str, current: int, kill_proc: bool = True) -> Tuple[bool, str]:
        logger.info(
            f"Clone exceeded size limit after {elapsed_hint} "
            f"({current} bytes >= {limit}); aborting."
        )
        if kill_proc:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.communicate(timeout=60)
            except Exception:
                pass
        return False, _size_limit_abort_message(
            size_limit_gb, f"after {elapsed_hint}", current
        )

    stdout = stderr = ""
    try:
        # Wake up by the download deadline at the latest, so a stalled clone is stopped.
        next_timeout = _download_request_timeout(size_check_after_sec)
        first_check_done = False
        while True:
            try:
                stdout, stderr = proc.communicate(timeout=next_timeout)
                break
            except subprocess.TimeoutExpired:
                _raise_if_download_timed_out()
                if limit is not None:
                    current = _dir_size_bytes(target_dir)
                    if current >= limit:
                        elapsed = (
                            f"{size_check_after_sec} seconds"
                            if not first_check_done
                            else (
                                f"{size_check_after_sec}s + periodic "
                                f"{size_check_interval_sec}s checks"
                            )
                        )
                        return _fail_for_size(elapsed, current, kill_proc=True)
                first_check_done = True
                # Under limit (or no limit): keep waiting in interval slices
                next_timeout = _download_request_timeout(size_check_interval_sec)
    except TimeOutException:
        _stop_process(proc)
        raise
    except Exception as e:
        try:
            proc.kill()
        except Exception:
            pass
        return False, str(e)

    if proc.returncode != 0:
        err = (stderr or "").strip() or f"git clone failed (rc={proc.returncode})"
        logger.info(f"Git clone error: {err}")
        return False, err

    if not os.path.isdir(target_dir) or not any(Path(target_dir).iterdir()):
        logger.info(f"No files found in {target_dir} after clone.")
        return False, "No files found after clone."

    # Clone finished within the first wait (or later): still enforce size_limit_gb
    if limit is not None:
        current = _dir_size_bytes(target_dir)
        if current >= limit:
            return _fail_for_size("clone completed", current, kill_proc=False)

    return True, ""


def download_git_repository(
    refs_to_checkout,
    git_url,
    target_dir,
    tag="",
    called_cli=True,
    size_limit_gb: Optional[float] = None,
    credential_id: str = "",
    git_token: str = "",
    allow_default_branch_fallback: bool = True,
    root_only: bool = False,
):
    success = False
    oss_version = ""
    msg = ""

    logger.info(f"Download git url :{git_url}, version:{refs_to_checkout}")

    env = _git_batch_env()
    before_entries = _download_dir_entries(target_dir)

    cmd = build_shallow_clone_cmd(
        git_url, target_dir, refs_to_checkout, root_only=root_only
    )
    logger.info(f"Shallow clone cmd: {' '.join(cmd)}")
    ok, err = run_git_clone_with_size_guard(
        cmd, env, target_dir, size_limit_gb=size_limit_gb
    )
    if ok:
        success = True
        oss_version = refs_to_checkout or ""
        logger.info(f"Files found in {target_dir} after shallow clone.")
        return success, oss_version, msg

    msg = err
    # A size-limit failure keeps the files it already wrote. Do not clone again.
    if (
        refs_to_checkout
        and allow_default_branch_fallback
        and not _is_size_limit_block_message(err)
    ):
        # The failed ref clone can leave .git behind and block the next clone.
        _remove_new_download_entries(target_dir, before_entries)
        logger.info(
            f"Shallow clone with ref '{refs_to_checkout}' failed; "
            "retrying default branch shallow clone."
        )
        Path(target_dir).mkdir(parents=True, exist_ok=True)
        fallback_cmd = build_shallow_clone_cmd(
            git_url, target_dir, "", root_only=root_only
        )
        ok2, err2 = run_git_clone_with_size_guard(
            fallback_cmd, env, target_dir, size_limit_gb=size_limit_gb
        )
        if ok2:
            success = True
            oss_version = ""
            msg = ""
            logger.info("Fallback shallow clone succeeded (default branch).")
            return success, oss_version, msg
        if err and err2 and err2 != err:
            msg = f"{err}; fallback clone failed: {err2}"
        else:
            msg = err2 or err
    return success, oss_version, msg


def _normalize_git_remote(url):
    return change_ssh_link_to_https(change_src_link_to_https((url or "").strip()))


def _git_batch_env():
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    if platform.system() == "Windows":
        env["GIT_ASKPASS"] = "echo"
    else:
        env["GIT_ASKPASS"] = "/bin/echo"
    env["GIT_CREDENTIAL_HELPER"] = ""
    if "GIT_CONFIG_COUNT" not in env:
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "credential.helper"
        env["GIT_CONFIG_VALUE_0"] = ""
    if "GIT_SSH_COMMAND" not in env:
        env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes -o StrictHostKeyChecking=no"
    else:
        env["GIT_SSH_COMMAND"] = env["GIT_SSH_COMMAND"] + " -o BatchMode=yes"
    return env


def _run_git(args, env):
    completed = subprocess.run(
        args,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        return False, detail or f"git failed ({completed.returncode})"
    return True, ""


def _destination_not_empty(path):
    """True when git clone would reject this path as a destination."""
    if os.path.isfile(path):
        return True
    if not os.path.isdir(path):
        return False
    return any(Path(path).iterdir())


def download_git_at_commit(repo_url, commit, target_dir, size_limit_gb=None, root_only=False):
    """Fetch one commit and check it out. git clone --branch accepts only a branch or tag.

    Returns (success, message, normalized_repo_url).
    """
    repo_url = _normalize_git_remote(repo_url)
    commit = (commit or "").strip()
    if not repo_url or not commit:
        return False, "NuGet repository url or commit is empty", repo_url
    if _destination_not_empty(target_dir):
        return False, (
            f"fatal: destination path '{target_dir}' already exists "
            "and is not an empty directory."
        ), repo_url
    env = _git_batch_env()
    Path(target_dir).mkdir(parents=True, exist_ok=True)
    git = ["git", "-c", "credential.helper=", "-c", "credential.helper=!", "-C", target_dir]
    ok, err = _run_git(["git", "-C", target_dir, "init"], env)
    if not ok:
        return False, err, repo_url
    _run_git(git + ["remote", "remove", "origin"], env)
    ok, err = _run_git(git + ["remote", "add", "origin", repo_url], env)
    if not ok:
        return False, err, repo_url
    fetch_cmd = git + ["fetch", "--depth", "1", "origin", commit]
    if root_only:
        ok, err = _run_git(git + ["sparse-checkout", "set", "--cone"], env)
        if not ok:
            return False, err, repo_url
        fetch_cmd = git + ["fetch", "--filter=blob:none", "--depth", "1", "origin", commit]
    logger.info(f"Fetch commit cmd: {' '.join(fetch_cmd)}")
    ok, err = run_git_clone_with_size_guard(
        fetch_cmd, env, target_dir, size_limit_gb=size_limit_gb
    )
    if not ok:
        return False, err, repo_url
    # Same guard as git clone: deadline while the process runs, then the working tree size.
    ok, err = run_git_clone_with_size_guard(
        git + ["checkout", "--force", "--detach", "FETCH_HEAD"],
        env,
        target_dir,
        size_limit_gb=size_limit_gb,
    )
    if not ok:
        return False, err, repo_url
    return True, "", repo_url


def download_git_clone(git_url, target_dir, checkout_to="", tag="", branch="",
                       ssh_key="", id="", git_token="", called_cli=True,
                       size_limit_gb: Optional[float] = None,
                       allow_default_branch_fallback: bool = True,
                       root_only: bool = False):
    git_url = _normalize_git_url_for_clone(git_url)
    oss_name = get_github_ossname(git_url)
    refs_to_checkout, decided_clarified = _resolve_refs_to_checkout(
        checkout_to, tag, branch, git_url, credential_id=id, git_token=git_token
    )
    msg = ""
    success = True
    oss_version = ""
    owner = _enter_download_watchdog(SIGNAL_TIMEOUT)

    try:
        Path(target_dir).mkdir(parents=True, exist_ok=True)

        if git_url.startswith("ssh:") and not ssh_key:
            msg = "Private git needs ssh_key"
            success = False
        else:
            if ssh_key:
                logger.info(f"Download git with ssh_key:{git_url}")
                git_ssh_cmd = f'ssh -i {ssh_key}'
                with Git().custom_environment(GIT_SSH_COMMAND=git_ssh_cmd):
                    success, oss_version, repo_msg = download_git_repository(
                        refs_to_checkout, git_url, target_dir, tag, called_cli,
                        size_limit_gb=size_limit_gb,
                        credential_id=id, git_token=git_token,
                        allow_default_branch_fallback=allow_default_branch_fallback,
                        root_only=root_only,
                    )
            else:
                git_url = _git_url_with_http_credentials(git_url, credential_id=id, git_token=git_token)
                success, oss_version, repo_msg = download_git_repository(
                    refs_to_checkout, git_url, target_dir, tag, called_cli,
                    size_limit_gb=size_limit_gb,
                    credential_id=id, git_token=git_token,
                    allow_default_branch_fallback=allow_default_branch_fallback,
                    root_only=root_only,
                )
            if repo_msg and not success:
                msg = repo_msg

            logger.info(f"git checkout version: {oss_version}")
            refs_to_checkout = oss_version
    except TimeOutException as error:
        if not owner:
            # Out of time: let cli_download_and_extract report it without trying HTTP/wget.
            raise
        success = False
        msg = str(error)
    except Exception as error:
        success = False
        logger.warning(f"git clone - failed: {error}")
        msg = str(error)
    finally:
        _exit_download_watchdog(owner)

    if oss_version:
        clarified_version = decided_clarified or clarified_version_from_oss_version(
            refs_to_checkout
        )
    else:
        clarified_version = ""
    return success, msg, oss_name, refs_to_checkout, clarified_version


def _stop_process(proc):
    """Terminate a child process and reap it."""
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
    # Drain stderr after exit to avoid leaving a blocked pipe reader.
    try:
        proc.communicate(timeout=5)
    except Exception:
        pass


def _download_with_system_wget(url, target_dir, size_limit_gb=None):
    """
    Download ``url`` with the system ``wget`` binary.

    precheck Content-Length, poll directory size while wget runs, then
    enforce final file size. Raises SizeLimitExceeded on overflow.
    Returns ``(local_path, final_url)``. ``final_url`` is the URL wget logged
    while saving the file, or the request URL when wget printed none.
    On failure, returns ``(None, "")``.
    """
    if not shutil.which("wget"):
        logger.warning("system wget not found; skip wget fallback")
        return None, ""

    Path(target_dir).mkdir(parents=True, exist_ok=True)

    # Before download: best-effort Content-Length check
    try:
        head = requests.head(
            url,
            timeout=_download_request_timeout(10),
            allow_redirects=True,
            headers={"User-Agent": _HTTP_BROWSER_USER_AGENT, "Accept": "*/*"},
        )
        if head.status_code < 400:
            _raise_if_content_length_over_limit(
                head.headers, size_limit_gb, "before download"
            )
    except SizeLimitExceeded:
        raise
    except Exception:
        pass

    before = set()
    try:
        before = {p.resolve() for p in Path(target_dir).iterdir()}
    except OSError:
        pass

    try:
        proc = subprocess.Popen(
            [
                "wget",
                "-nv",
                "--tries=20",
                "--timeout=60",
                "--waitretry=5",
                "--user-agent",
                _HTTP_BROWSER_USER_AGENT,
                "-c",
                "-P", str(target_dir),
                url,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL,
        )
    except Exception as error:
        logger.warning(f"system wget - failed to start: {error}")
        return None, ""

    limit = _size_limit_bytes(size_limit_gb)
    while proc.poll() is None:
        try:
            _raise_if_download_timed_out()
        except TimeOutException:
            _stop_process(proc)
            raise
        if limit is not None:
            current = _dir_size_bytes(target_dir)
            if current >= limit:
                logger.info(
                    "system wget exceeded size limit during progress "
                    f"({current} bytes >= {limit}); aborting."
                )
                _stop_process(proc)
                raise SizeLimitExceeded(
                    _size_limit_abort_message(
                        size_limit_gb, "during download", current
                    )
                )
        time.sleep(SIZE_CHECK_INTERVAL_SECONDS)

    _stdout, stderr = proc.communicate()
    # wget may have exited during the sleep above, after the deadline: the loop then
    # ends without reaching its check, so reject the expired download here.
    _raise_if_download_timed_out()
    if proc.returncode != 0:
        logger.warning(
            f"system wget failed (rc={proc.returncode}): {(stderr or '').strip()}"
        )
        return None, ""

    try:
        candidates = [
            p for p in Path(target_dir).iterdir()
            if p.is_file() and not p.is_symlink()
        ]
    except OSError:
        return None, ""
    new_files = [p for p in candidates if p.resolve() not in before]
    pick_from = new_files or candidates
    if not pick_from:
        return None, ""
    local_path = str(max(pick_from, key=lambda p: p.stat().st_size))

    try:
        _raise_if_bytes_over_limit(
            os.path.getsize(local_path), size_limit_gb, "after download"
        )
    except SizeLimitExceeded:
        raise
    saved_url = _final_url_from_wget_stderr(stderr) or url
    return local_path, saved_url


def download_wget(link, target_dir, compressed_only, checkout_to, size_limit_gb=None,
                  allow_latest=True):
    success = False
    msg = ""
    oss_name = ""
    oss_version = ""
    downloaded_file = ""
    resolved_link = ""
    final_url = ""
    owner = _enter_download_watchdog(SIGNAL_TIMEOUT)

    try:
        Path(target_dir).mkdir(parents=True, exist_ok=True)

        # The git step may have used up the time; the lookup below may use up the rest.
        _raise_if_download_timed_out()
        ret, new_link, oss_name, oss_version, pkg_type = get_downloadable_url(
            link, checkout_to, allow_latest=allow_latest
        )
        _raise_if_download_timed_out()
        if ret and new_link:
            link = new_link
        resolved_link = link

        if compressed_only:
            # Check if link ends with known compression extensions
            for ext in compression_extension:
                if link.endswith(ext):
                    success = True
                    break
        else:
            # If get_downloadable_url found a downloadable file, proceed
            if ret:
                success = True
            else:
                # No downloadable file found in package repositories, verify link is downloadable.
                # Some mirrors (e.g. USTC) may 403 or mis-report Content-Type to short probes, while
                # full GET in download_file() succeeds. Skip the probe for obvious direct archive URLs.
                if is_downloadable(link):
                    success = True
                elif _url_looks_like_binary_archive(link):
                    logger.info(
                        "Direct archive URL: probe not OK; will try full download: %s", link
                    )
                    success = True
                else:
                    raise Exception('Not a downloadable link')

        # Fallback: verify link is downloadable for compressed_only case
        if not success:
            if is_downloadable(link) or _url_looks_like_binary_archive(link):
                success = True
            else:
                raise Exception('Not a downloadable link')

        # 2차: requests HTTP download
        logger.info(f"HTTP(requests) download: {link}")
        try:
            downloaded_file, final_url = download_file(
                link, target_dir, size_limit_gb=size_limit_gb
            )
        except (SizeLimitExceeded, TimeOutException):
            raise
        except Exception as error:
            logger.warning(
                f"requests download failed: {error}; trying system wget"
            )
            downloaded_file = None
            final_url = ""

        # Out of time: do not start the download over with wget.
        _raise_if_download_timed_out()

        # 3차: system wget fallback (former scancode fetch_http wget path)
        if not downloaded_file:
            logger.info(f"system wget fallback: {link}")
            downloaded_file, final_url = _download_with_system_wget(
                link, target_dir, size_limit_gb=size_limit_gb
            )

        if final_url:
            resolved_link = final_url
        if downloaded_file:
            _reject_empty_or_html_download(downloaded_file, link)
            success = True
            hint = _oss_version_hint_from_wget_link(link, downloaded_file)
            # Keep version resolved by get_downloadable_url() when present.
            # File-name hint is only a fallback when no version was detected.
            if hint and not oss_version:
                oss_version = hint
            logger.debug(f"HTTP/wget - downloaded: {downloaded_file}")
        else:
            success = False
            msg = f"Download failed: {link}"
            logger.warning(
                "HTTP/wget - failed: no file after requests and system wget: %s",
                link,
            )
    except SizeLimitExceeded as error:
        success = False
        msg = str(error)
        logger.warning(f"HTTP/wget - size limit: {error}")
    except TimeOutException as error:
        # Leave the partial download in place. Inside cli_download_and_extract, let it
        # report the timeout without trying other download methods.
        if not owner:
            raise
        success = False
        msg = str(error)
    except Exception as error:
        success = False
        msg = str(error)
        logger.warning(f"HTTP/wget - failed: {error}")
    finally:
        _exit_download_watchdog(owner)

    return success, downloaded_file, msg, oss_name, oss_version, resolved_link


def _download_file_once(url, target_dir, request_headers=None, size_limit_gb=None):
    """One HTTP download attempt. Raises requests.HTTPError on HTTP failure."""
    # Also stops download_file() from retrying once the deadline has passed.
    _raise_if_download_timed_out()
    final_url = url
    head_headers = {}
    try:
        h = requests.head(
            url, allow_redirects=True, timeout=_download_request_timeout(30),
            headers=request_headers,
        )
        final_url = h.url or url
        head_headers = h.headers
        if h.status_code >= 400:
            final_url = url
            head_headers = {}
        else:
            # Before download: Content-Length size check
            _raise_if_content_length_over_limit(
                head_headers, size_limit_gb, "before download"
            )
    except SizeLimitExceeded:
        raise
    except Exception:
        final_url = url
        head_headers = {}

    local_path = None
    fetched_url = final_url
    try:
        with requests.get(
            final_url,
            stream=True,
            allow_redirects=True,
            timeout=_download_request_timeout(SIGNAL_TIMEOUT),
            headers=request_headers,
        ) as r:
            fetched_url = r.url or final_url
            _set_download_timeout_callback(lambda: _shutdown_response_socket(r))
            # The deadline may have passed before the callback was set.
            _raise_if_download_timed_out()
            r.raise_for_status()
            # GET headers may also expose Content-Length
            _raise_if_content_length_over_limit(
                r.headers, size_limit_gb, "before download"
            )
            content_type = (r.headers.get("content-type") or "").lower()
            if "text/html" in content_type and _url_looks_like_binary_archive(url):
                raise _HtmlWhenBinaryExpected()

            filename = ""
            cd = r.headers.get("Content-Disposition") or head_headers.get(
                "Content-Disposition"
            )
            if cd:
                m_star = re.search(r"filename\*=(?:UTF-8'')?([^;\r\n]+)", cd)
                if m_star:
                    filename = urllib.parse.unquote(m_star.group(1).strip('"\''))
                else:
                    m = re.search(r"filename=([^;\r\n]+)", cd)
                    if m:
                        filename = m.group(1).strip('"\'')
            if not filename:
                final_for_name = r.url or final_url
                filename = os.path.basename(urllib.parse.urlparse(final_for_name).path)
                if not filename:
                    filename = "downloaded_file"
            filename = os.path.basename(filename) or "downloaded_file"

            if os.path.isdir(target_dir):
                local_path = os.path.join(target_dir, filename)
            else:
                local_path = target_dir

            written = 0
            with open(local_path, 'wb') as f:
                for chunk in r.iter_content(chunk_size=8192):
                    _raise_if_download_timed_out()
                    if not chunk:
                        continue
                    f.write(chunk)
                    written += len(chunk)
                    # During download: abort as soon as written bytes exceed limit
                    try:
                        _raise_if_bytes_over_limit(
                            written, size_limit_gb, "during download"
                        )
                    except SizeLimitExceeded:
                        raise
    except SizeLimitExceeded:
        raise
    finally:
        _set_download_timeout_callback(None)
    # A socket shut down by the watchdog can end the read early without an error, so
    # do not accept the truncated file.
    _raise_if_download_timed_out()

    # After download: final file size check
    if local_path and os.path.exists(local_path):
        try:
            _raise_if_bytes_over_limit(
                os.path.getsize(local_path), size_limit_gb, "after download"
            )
        except SizeLimitExceeded:
            raise
    return local_path, (fetched_url or url)


def download_file(url, target_dir, size_limit_gb=None):
    """Download via HTTP(S); retry on 400/403 or HTML interstitial for archives.

    Returns ``(local_path, final_url)``. ``final_url`` is the URL after redirects.
    On failure, returns ``(None, "")``.
    """
    attempts = _download_http_header_attempts()
    last_i = len(attempts) - 1
    for i, req_headers in enumerate(attempts):
        try:
            return _download_file_once(
                url, target_dir, req_headers, size_limit_gb=size_limit_gb
            )
        except (SizeLimitExceeded, TimeOutException):
            raise
        except requests.exceptions.HTTPError as e:
            status_code = e.response.status_code if e.response is not None else None
            if _status_retries_with_user_agent(status_code) and i < last_i:
                logger.info(
                    "download_file: HTTP %s; retrying with alternate User-Agent",
                    status_code,
                )
                continue
            logger.warning(f"download_file - failed: {e}")
            return None, ""
        except _HtmlWhenBinaryExpected:
            if i < last_i:
                logger.info(
                    "download_file: archive URL returned HTML; retrying with "
                    "alternate User-Agent"
                )
                continue
            logger.warning(
                "download_file: archive URL still returned HTML after retries"
            )
            return None, ""
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            if i < last_i:
                logger.info(
                    "download_file: connection/timeout %s; retrying with "
                    "alternate User-Agent",
                    e,
                )
                continue
            logger.warning(f"download_file - failed: {e}")
            return None, ""
        except Exception as e:
            logger.warning(f"download_file - failed: {e}")
            return None, ""
    logger.warning("download_file: failed after User-Agent retries")
    return None, ""


def extract_rpm_payload(source_file: str, dest_path: str) -> bool:
    """Unpack RPM/SRPM (cpio payload) into dest_path.

    Tries ``rpm2cpio | cpio -idmv`` (common on Linux), then ``bsdtar``/``tar`` if
    libarchive-backed tar can read the RPM.
    """
    abs_src = os.path.abspath(source_file)
    dest_path = os.path.abspath(dest_path)
    Path(dest_path).mkdir(parents=True, exist_ok=True)

    rpm2cpio = shutil.which("rpm2cpio")
    cpio = shutil.which("cpio")
    if rpm2cpio and cpio:
        p1 = subprocess.Popen(
            [rpm2cpio, abs_src],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=dest_path,
        )
        try:
            try:
                r2 = subprocess.run(
                    [cpio, "-idmv"],
                    stdin=p1.stdout,
                    cwd=dest_path,
                    capture_output=True,
                    text=True, encoding="utf-8", errors="replace",
                    timeout=SIGNAL_TIMEOUT,
                )
            finally:
                if p1.stdout:
                    p1.stdout.close()
            try:
                _, err1 = p1.communicate(timeout=120)
            except subprocess.TimeoutExpired:
                logger.error("rpm2cpio did not finish within timeout")
                return False
        except subprocess.TimeoutExpired:
            logger.error("cpio extraction timed out")
            return False
        finally:
            if p1.poll() is None:
                p1.kill()
            p1.wait()
        if p1.returncode != 0:
            logger.error(
                "rpm2cpio failed (rc=%s): %s",
                p1.returncode,
                (err1 or b"").decode(errors="replace"),
            )
            return False
        if r2.returncode != 0:
            logger.error("cpio failed (rc=%s): %s", r2.returncode, r2.stderr)
            return False
        return True

    for cmd0, args in (
        ("bsdtar", ["bsdtar", "-xf", abs_src, "-C", dest_path]),
        ("tar", ["tar", "-xf", abs_src, "-C", dest_path]),
    ):
        if not shutil.which(cmd0):
            continue
        try:
            r = subprocess.run(
                args,
                capture_output=True,
                text=True, encoding="utf-8", errors="replace",
                timeout=SIGNAL_TIMEOUT,
                check=False,
            )
            if r.returncode == 0:
                return True
            logger.debug("%s extract failed (rc=%s): %s", cmd0, r.returncode, r.stderr)
        except Exception as e:
            logger.debug("%s extract error: %s", cmd0, e)

    logger.error(
        "Cannot extract RPM/SRPM: need rpm2cpio+cpio (e.g. rpm/rpmdevtools) "
        "or bsdtar/tar with RPM support"
    )
    return False


def _fix_extracted_permissions(path: str) -> None:
    try:
        os.chmod(path, os.stat(path).st_mode | 0o755)
    except Exception:
        pass
    for root, dirs, files in os.walk(path, topdown=True):
        dirs[:] = [
            d for d in dirs
            if not os.path.islink(os.path.join(root, d))
        ]
        # Fix dirs before os.walk recurses into them.
        for d in dirs:
            dpath = os.path.join(root, d)
            try:
                os.chmod(dpath, os.stat(dpath).st_mode | 0o755)
            except Exception:
                pass
        for f in files:
            fpath = os.path.join(root, f)
            if os.path.islink(fpath):
                continue
            try:
                os.chmod(fpath, os.stat(fpath).st_mode | 0o644)
            except Exception:
                pass


def _tar_member_within_dest(member, dest: str) -> bool:
    """Return False when a tar member or its link target escapes ``dest``."""
    target = os.path.abspath(os.path.join(dest, member.name))
    if target != dest and not target.startswith(dest + os.sep):
        return False
    if member.issym() or member.islnk():
        link_name = member.linkname or ""
        if os.path.isabs(link_name):
            resolved = os.path.abspath(link_name)
        elif member.islnk():
            # Hard-link targets are archive paths, not relative to the member directory.
            resolved = os.path.abspath(os.path.join(dest, link_name))
        else:
            resolved = os.path.abspath(os.path.join(os.path.dirname(target), link_name))
        if resolved != dest and not resolved.startswith(dest + os.sep):
            return False
    return True


def _safe_tar_members(tf, extract_path: str):
    """Return archive members that stay inside ``extract_path``."""
    dest = os.path.abspath(extract_path)
    members = []
    for member in tf.getmembers():
        if not _tar_member_within_dest(member, dest):
            raise ValueError(f"Tar member escapes destination: {member.name}")
        members.append(member)
    return members


def _tar_extractall_safe(fname: str, open_mode: str, extract_path: str) -> None:
    try:
        with contextlib.closing(tarfile.open(fname, open_mode)) as tf:
            tf.extractall(path=extract_path, members=_safe_tar_members(tf, extract_path))
    except PermissionError as perm_err:
        logger.warning(
            f"Permission error while extracting '{fname}': {perm_err}. "
            f"Fixing permissions and retrying."
        )
        _fix_extracted_permissions(extract_path)
        with contextlib.closing(tarfile.open(fname, open_mode)) as tf:
            members = _safe_tar_members(tf, extract_path)
            for m in members:
                if m.isdir():
                    m.mode = m.mode | 0o755
                elif m.isfile():
                    m.mode = m.mode | 0o644
            tf.extractall(path=extract_path, members=members)
    else:
        # extractall() may restore 0o000/0o666 modes from the archive.
        _fix_extracted_permissions(extract_path)


def _extract_top_level_crates_once(extract_path: str, remove_after_extract: bool) -> bool:
    """After RPM/SRPM unpack: extract each ``*.crate`` in extract_path (non-recursive)."""
    if not extract_path or not os.path.isdir(extract_path):
        return True
    ok = True
    for name in os.listdir(extract_path):
        if not name.lower().endswith(".crate"):
            continue
        cp = os.path.join(extract_path, name)
        if not os.path.isfile(cp):
            continue
        try:
            _tar_extractall_safe(cp, "r:gz", extract_path)
            if remove_after_extract:
                os.remove(cp)
        except Exception as e:
            logger.error(f"Extract crate failed ({cp}): {e}")
            ok = False
    return ok


def extract_compressed_dir(src_dir, target_dir, remove_after_extract=True):
    logger.debug(f"Extract Dir: {src_dir}")
    try:
        files_path = [os.path.join(src_dir, x) for x in os.listdir(src_dir)]
        for fname in files_path:
            extract_compressed_file(fname, target_dir, remove_after_extract, True)
    except Exception as error:
        logger.debug(f"Extract files in dir - failed: {error}")
        return False
    return True


def extract_compressed_file(fname, extract_path, remove_after_extract=True, compressed_only=True):
    success = True
    try:
        is_compressed_file = True
        if os.path.isfile(fname):
            if fname.endswith(".tar.bz2"):
                decompress_bz2(fname, extract_path)
                os.remove(fname)
                fname = os.path.splitext(fname)[0]

            if fname.endswith(".tar.gz") or fname.endswith(".tgz"):
                _tar_extractall_safe(fname, "r:gz", extract_path)
            elif fname.endswith(".tar.xz") or fname.endswith(".tar"):
                _tar_extractall_safe(fname, "r:*", extract_path)
            elif fname.endswith(".zip") or fname.endswith(".jar"):
                unzip(fname, extract_path)
            elif fname.endswith(".bz2"):
                decompress_bz2(fname, extract_path)
            elif fname.endswith(".whl"):
                unzip(fname, extract_path)
            elif fname.endswith(".crate"):
                with contextlib.closing(tarfile.open(fname, "r:gz")) as t:
                    t.extractall(path=extract_path)
            elif fname.lower().endswith(".src.rpm"):
                if not extract_rpm_payload(fname, extract_path):
                    success = False
                    is_compressed_file = False
                elif not _extract_top_level_crates_once(
                    extract_path, remove_after_extract
                ):
                    success = False
            elif fname.lower().endswith(".rpm"):
                if not extract_rpm_payload(fname, extract_path):
                    success = False
                    is_compressed_file = False
                elif not _extract_top_level_crates_once(
                    extract_path, remove_after_extract
                ):
                    success = False
            else:
                try:
                    if zipfile.is_zipfile(fname):
                        unzip(fname, extract_path)
                    elif tarfile.is_tarfile(fname):
                        _tar_extractall_safe(fname, "r:*", extract_path)
                    else:
                        is_compressed_file = False
                        if compressed_only:
                            success = False
                        logger.warning(f"Unsupported file extension: {fname}")
                except Exception as e:
                    success = False
                    is_compressed_file = False
                    logger.debug(f"Magic bytes detection failed: {e}")

            if remove_after_extract and is_compressed_file:
                logger.debug(f"Remove - extracted file: {fname}")
                os.remove(fname)
        else:
            logger.warning(f"Not a file: {fname}")
    except Exception as error:
        logger.error(f"Extract - failed: {error}")
        success = False
    return success


def decompress_bz2(source_file, dest_path):
    try:
        fzip = bz2.BZ2File(source_file)
        data = fzip.read()  # get the decompressed data
        with open(os.path.splitext(source_file)[0], 'wb') as f:
            f.write(data)  # write a uncompressed file

    except Exception as error:
        logger.error(f"Decompress bz2 - failed: {error}")
        return False
    return True


def unzip(source_file, dest_path):
    try:
        fzip = zipfile.ZipFile(source_file, 'r')
        for filename in fzip.namelist():
            fzip.extract(filename, dest_path)
        fzip.close()
    except Exception as error:
        logger.error(f"Unzip - failed: {error}")
        return False
    return True


def get_gem_version(checkout_to, ver_in_url=""):
    gem_ver = ""
    ver_found = False
    if checkout_to:
        ver_found = True
        gem_ver = checkout_to
    elif ver_in_url:
        ver_found = True
        gem_ver = ver_in_url
    return gem_ver, ver_found


def gem_download(link, target_dir, checkout_to):
    ver_in_url = ""
    success = True
    try:
        # EX) https://rubygems.org/gems/json/versions/2.6.2 -> get 'json'
        gem_name = link.split("rubygems.org/gems/")[-1].split('/')[0]
        # Ex) if version info. is included in url, json/versions/2.6.2 -> get '2.6.2'
        if 'versions/' in link:
            ver_in_url = link.split('versions/')[-1]
        gem_ver, ver_found = get_gem_version(checkout_to, ver_in_url)

        # gem fetch
        if ver_found:
            fetch_cmd = ['gem', 'fetch', gem_name, '-v', gem_ver]
        else:
            fetch_cmd = ['gem', 'fetch', gem_name]
        # On timeout check_output kills gem; the caller reports the expired deadline.
        fetch_result = subprocess.check_output(
            fetch_cmd, universal_newlines=True, encoding="utf-8", errors="replace",
            timeout=_download_request_timeout(SIGNAL_TIMEOUT),
        )
        fetch_result = fetch_result.replace('\n', '').split(' ')[-1]
        downloaded_gem = f"{fetch_result}.gem"
        if not os.path.isfile(downloaded_gem):
            success = False
        else:
            # gem unpack
            subprocess.check_output(
                ['gem', 'unpack', downloaded_gem], universal_newlines=True, encoding="utf-8", errors="replace",
                timeout=_download_request_timeout(SIGNAL_TIMEOUT),
            )
            # move unpacked file to target directory
            shutil.move(fetch_result, target_dir)
    except Exception as error:
        success = False
        logger.warning(f"gem download - failed: {error}")
    return success


def main():
    parser = argparse.ArgumentParser(description='FOSSLight Downloader', prog='fosslight_download', add_help=False)
    parser.add_argument('-h', '--help', help='Print help message', action='store_true', dest='help')
    parser.add_argument('-s', '--source', help='Source link to download', type=str, dest='source')
    parser.add_argument('-t', '--target_dir', help='Target directory', type=str, dest='target_dir', default="")
    parser.add_argument('-d', '--log_dir', help='Directory to save log file', type=str, dest='log_dir', default="")
    parser.add_argument('-c', '--checkout_to', help='Checkout to  branch or tag', type=str, dest='checkout_to', default="")
    parser.add_argument('-z', '--compressed_only', help='Unzip only compressed file',
                        action='store_true', dest='compressed_only', default=False)
    parser.add_argument('-o', '--output', help='Generate output file', action='store_true', dest='output', default=False)
    parser.add_argument('-l', '--size-limit', help='Max download size in GB (omit for unlimited)',
                        type=float, dest='size_limit', default=None)
    parser.add_argument('--timeout', help='Overall download timeout in seconds (0 for unlimited)',
                        type=int, dest='timeout', default=SIGNAL_TIMEOUT)
    parser.add_argument('--whitelist',
                        help='Download only the files at the root of this git repository. Repeat for each repository.',
                        action='append', dest='whitelist', default=None)
    parser.add_argument('--root-only-on-timeout',
                        help='When the download times out, retry with only the files at the repository root',
                        action='store_true', dest='root_only_on_timeout', default=False)

    src_link = ""
    target_dir = os.getcwd()
    log_dir = os.getcwd()
    checkout_to = ""
    compressed_only = False
    output = False
    size_limit_gb = None

    try:
        args = parser.parse_args()
    except SystemExit:
        sys.exit(0)

    if args.help:
        print_help_msg_download()
    if args.source:
        src_link = args.source
    if args.target_dir:
        target_dir = args.target_dir
    if args.log_dir:
        log_dir = args.log_dir
    if args.checkout_to:
        checkout_to = args.checkout_to
    if args.compressed_only:
        compressed_only = args.compressed_only
    if args.output:
        output = args.output
    if args.size_limit is not None:
        size_limit_gb = args.size_limit

    if not src_link:
        print_help_msg_download()
    else:
        cli_download_and_extract(src_link, target_dir, log_dir, checkout_to,
                                 compressed_only, "", "", "", False,
                                 output, size_limit_gb=size_limit_gb, timeout=args.timeout,
                                 whitelist=args.whitelist,
                                 root_only_on_timeout=args.root_only_on_timeout)


if __name__ == '__main__':
    main()
