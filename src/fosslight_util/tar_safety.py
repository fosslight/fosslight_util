# -*- coding: utf-8 -*-
# Copyright (c) 2026 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0
"""Safe member selection for extracting untrusted tar archives.

``tarfile``'s ``filter="data"`` is not available on every Python 3.10
patch release this project supports, so the checks it performs are
spelled out here: members and link targets must stay inside the
destination, special files are dropped, and setuid/setgid/sticky bits
and archived ownership are not restored.
"""

import logging
import os
import re

logger = logging.getLogger(__name__)

_DRIVE = re.compile(r"^[A-Za-z]:")


def _is_within(base, path):
    return os.path.commonpath([base, path]) == base


def _resolve(base, *parts):
    """Lexically resolve ``parts`` under ``base``; None if it escapes.

    ``os.path.realpath`` also follows symlinks that already exist in the
    destination, so a pre-planted link pointing outside is caught too.
    """
    # No normpath first: "link/.." must resolve through the symlink
    # (to the link target's parent), not lexically back to base.
    real = os.path.realpath(os.path.join(base, *parts))
    if not _is_within(os.path.realpath(base), real):
        return None
    return real


def _unsafe_name(name):
    # Backslashes are separators on Windows, and a ".." component can
    # escape through a symlink member extracted earlier (``link/../x``
    # resolves relative to the link target, not lexically), so neither
    # is allowed in a member name. Link *targets* may use ".." as long
    # as they resolve inside the destination.
    if not name or "\\" in name or _DRIVE.match(name):
        return True
    if name.startswith("/"):
        return True
    return ".." in name.split("/")


def safe_tar_members(tf, extract_path, fix_modes=False):
    """Yield the members of ``tf`` that are safe to extract.

    This is a generator on purpose: ``extractall`` pulls one member at
    a time, so each check runs against the live filesystem after the
    previous members were extracted. A precomputed list would miss
    escapes through symlinks created by the archive itself.

    Unsafe members are skipped with a warning so one crafted entry does
    not discard the rest of a release tarball being scanned.
    """
    base = os.path.abspath(extract_path)
    members = tf.getmembers()
    by_name = {m.name: m for m in members}
    skipped = set()
    for member in members:
        name = member.name
        if name in (".", "./"):
            continue
        if _unsafe_name(name) or _resolve(base, name) is None:
            logger.warning("Skipping tar member outside destination: %r", name)  # noqa: E501
            skipped.add(name)
            continue
        if not (member.isfile() or member.isdir()
                or member.issym() or member.islnk()):
            logger.warning("Skipping special tar member: %r", name)
            skipped.add(name)
            continue
        if member.issym() or member.islnk():
            target = member.linkname or ""
            # Symlink targets are relative to the link's directory;
            # hardlink targets are relative to the archive root.
            anchor = os.path.dirname(name) if member.issym() else ""
            target_member = by_name.get(target)
            if ((_unsafe_name(target) and ".." not in target.split("/"))
                    or _resolve(base, anchor, target) is None
                    or (member.islnk() and (target in skipped
                        or (target_member is not None
                            and target_member.issym())))):
                logger.warning(
                    "Skipping tar link pointing outside destination: %r -> %r",
                    name, target)
                skipped.add(name)
                continue
        member.mode &= 0o777
        if fix_modes:
            if member.isdir():
                member.mode |= 0o755
            elif member.isfile():
                member.mode |= 0o644
        member.uid = member.gid = 0
        member.uname = member.gname = ""
        yield member
