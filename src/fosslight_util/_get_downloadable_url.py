#!/usr/bin/env python
# -*- coding: utf-8 -*-
# Copyright (c) 2020 LG Electronics Inc.
# SPDX-License-Identifier: Apache-2.0
import logging
import re
import requests
import xml.etree.ElementTree as ET
from lastversion import latest
from bs4 import BeautifulSoup
from urllib.parse import quote, unquote
from urllib.request import urlopen
import fosslight_util.constant as constant

logger = logging.getLogger(constant.LOGGER_NAME)

# Probe order for mvnrepository.com → concrete Maven repository hosts.
# Prefer *-sources.jar (then -source.jar / -src.jar) under each base.
# Ordered by how commonly these hosts are used in practice.
MAVEN_REPOSITORY_BASES = (
    "https://repo1.maven.org/maven2",  # Maven Central
    "https://dl.google.com/android/maven2",  # Google Android
    "https://maven.google.com",  # Google Maven
    "https://repo.spring.io/release",  # Spring
    "https://repo.spring.io/artifactory/libs-release",  # Spring libs-release
    "https://repo.spring.io/milestone",  # Spring milestone
    "https://plugins.gradle.org/m2",  # Gradle Plugin Portal
    "https://jitpack.io",  # JitPack (GitHub-based)
    "https://repository.jboss.org/nexus/content/groups/public",  # JBoss public
    "https://repository.jboss.org/nexus/content/repositories/releases",  # JBoss releases
    "https://packages.confluent.io/maven",  # Confluent
    "https://maven.repository.redhat.com/ga",  # Red Hat GA
    "https://oss.sonatype.org/content/repositories/releases",  # Sonatype OSS releases
    "https://repo.clojars.org",  # Clojars
    "https://packages.atlassian.com/content/repositories/atlassian-public",  # Atlassian
    "https://repo.hortonworks.com/repository/releases",  # Hortonworks
)
MAVEN_SOURCE_CLASSIFIERS = ("sources", "source", "src")
# (connect, read) — keep probes snappy; dead hosts must not stall the CLI.
MAVEN_HTTP_TIMEOUT = (2, 2)
# Upper bound for the lookups below, so a stalled server cannot hold up a download.
_HTTP_TIMEOUT = 10
# groupPath prefix → try these hosts before the default popularity order.
_MAVEN_GROUP_REPO_HINTS = (
    ("io/confluent", ("https://packages.confluent.io/maven",)),
    (
        "org/springframework",
        (
            "https://repo.spring.io/milestone",
            "https://repo.spring.io/release",
            "https://repo.spring.io/artifactory/libs-release",
        ),
    ),
    (
        "com/google/android",
        ("https://dl.google.com/android/maven2", "https://maven.google.com"),
    ),
    (
        "androidx",
        ("https://dl.google.com/android/maven2", "https://maven.google.com"),
    ),
    (
        "com/atlassian",
        ("https://packages.atlassian.com/content/repositories/atlassian-public",),
    ),
)
# Cache sources-jar probe results so version_exists + download resolve once.
_MAVEN_SOURCES_PROBE_CACHE: dict[tuple[str, str, str], str] = {}


def _absolute_packages_debian_url(href: str) -> str:
    if not href:
        return ""
    href = href.strip()
    if href.startswith("http://") or href.startswith("https://"):
        return href
    if href.startswith("/"):
        return f"https://packages.debian.org{href}"
    return f"https://packages.debian.org/{href}"


def _version_tokens_for_match(checkout_version: str) -> list[str]:
    v = (checkout_version or "").strip()
    if not v:
        return []
    tokens = [v]
    if ":" in v:
        tokens.append(v.split(":", 1)[1])
    no_epoch = tokens[-1]
    if "-" in no_epoch:
        tokens.append(no_epoch.split("-", 1)[0])
    return [t for t in dict.fromkeys(tokens) if t]


# Search hit anchors look like "bullseye (oldoldstable)" → href="/bullseye/pkg".
_DEBIAN_SUITE_PACKAGE_HREF_RE = re.compile(
    r"^/[a-z0-9.+-]+/[a-z0-9.+-]+/?$", re.IGNORECASE
)
_DEBIAN_SUITE_MARKERS_ORDER = (
    ("oldoldstable", "(oldoldstable)"),
    ("oldstable", "(oldstable)"),
    ("stable", "(stable)"),
    ("testing", "(testing)"),
    ("unstable", "(unstable)"),
)
_DEBIAN_PACKAGE_HEADING_VERSION_RE = re.compile(
    r"^Package:\s+.+?\s+\(([^()]+)\)\s*$",
    re.IGNORECASE,
)


def _collect_debian_suite_package_urls(search_soup) -> list[tuple[str, str]]:
    """Pairs ``(suite_kind, package_page_url)`` for main Debian suites on a search page."""
    found: dict[str, str] = {}
    for a in search_soup.find_all("a", href=True):
        href = a.get("href", "")
        if not _DEBIAN_SUITE_PACKAGE_HREF_RE.match(href):
            continue
        text = a.get_text(strip=True).lower()
        for kind, needle in _DEBIAN_SUITE_MARKERS_ORDER:
            if needle not in text:
                continue
            if kind not in found:
                found[kind] = _absolute_packages_debian_url(href)
            break
    return [(kind, found[kind]) for kind, _ in _DEBIAN_SUITE_MARKERS_ORDER if kind in found]


def _fallback_any_package_page_url(search_soup) -> str:
    for a in search_soup.find_all("a", href=True):
        href = a.get("href", "")
        if _DEBIAN_SUITE_PACKAGE_HREF_RE.match(href):
            return _absolute_packages_debian_url(href)
    return ""


def _normalize_debian_pool_download_from_tarball_hrefs(source_links: list[str]) -> str:
    # Prefer direct debian pool URL and force http:// as requested.
    for href in source_links:
        abs_url = _absolute_packages_debian_url(href)
        if "deb.debian.org/debian/pool/" in abs_url:
            return abs_url.replace(
                "https://deb.debian.org/debian/pool/",
                "http://deb.debian.org/debian/pool/",
            )

    # If relative path to /debian/pool is provided, normalize to deb.debian.org.
    for href in source_links:
        abs_url = _absolute_packages_debian_url(href)
        if "/debian/pool/" in abs_url:
            suffix = abs_url.split("/debian/pool/", 1)[1]
            return f"http://deb.debian.org/debian/pool/{suffix}"
    return ""


def _extract_debian_package_heading_version(package_soup) -> str:
    for heading in package_soup.find_all("h1"):
        heading_text = heading.get_text(" ", strip=True)
        matched = _DEBIAN_PACKAGE_HEADING_VERSION_RE.match(heading_text)
        if matched:
            return matched.group(1).strip()
    return ""


def _resolve_debian_package_page_to_pool_tarball(
    package_url: str, checkout_version: str
) -> tuple[str, str]:
    """Fetch one package page and return ``(pool_tarball_url, matched_version)``."""
    r = requests.get(package_url, timeout=10)
    if r.status_code != 200:
        return "", ""
    package_soup = BeautifulSoup(r.text, "html.parser")
    package_version = _extract_debian_package_heading_version(package_soup)

    source_links = []
    for a in package_soup.find_all("a", href=True):
        href = a.get("href", "")
        lower = href.lower()
        if (
            (".orig.tar." in lower or ".tar." in lower)
            and not lower.endswith(".asc")
        ):
            source_links.append(href)

    if not source_links:
        return "", ""

    version_tokens = _version_tokens_for_match(checkout_version)
    if version_tokens:
        if package_version and any(
            token.lower() in package_version.lower() for token in version_tokens
        ):
            return (
                _normalize_debian_pool_download_from_tarball_hrefs(source_links),
                package_version,
            )

        version_matched = []
        for href in source_links:
            low = href.lower()
            if any(token.lower() in low for token in version_tokens):
                version_matched.append(href)
        source_links = version_matched
        if not source_links:
            return "", ""

    resolved_link = _normalize_debian_pool_download_from_tarball_hrefs(source_links)
    if not resolved_link:
        return "", ""
    return resolved_link, package_version


def _resolve_debian_search_to_source_tarball(
    search_url: str, checkout_version: str = ""
) -> tuple[str, str]:
    """Resolve Debian search URL to ``(pool_tarball_url, matched_version)``.

    Walks package pages for **oldoldstable**, **oldstable**, **stable**, **testing**,
    and **unstable** when those hits appear on the search results, so a binary
    version that only exists in an older suite (e.g. bullseye) still matches.

    If ``checkout_version`` is empty, **stable** is tried first (previous behaviour),
    then the other suites.
    """
    try:
        r = requests.get(search_url, timeout=10)
        if r.status_code != 200:
            return "", ""
        search_soup = BeautifulSoup(r.text, "html.parser")

        pairs = _collect_debian_suite_package_urls(search_soup)
        if pairs:
            ver_nonempty = bool((checkout_version or "").strip())
            if ver_nonempty:
                visit = [url for _, url in pairs]
            else:
                stable_urls = [url for kind, url in pairs if kind == "stable"]
                rest = [url for kind, url in pairs if kind != "stable"]
                visit = stable_urls + rest
        else:
            fb = _fallback_any_package_page_url(search_soup)
            if not fb:
                return "", ""
            visit = [fb]

        seen: set[str] = set()
        for package_url in visit:
            if not package_url or package_url in seen:
                continue
            seen.add(package_url)
            got, matched_version = _resolve_debian_package_page_to_pool_tarball(
                package_url, checkout_version
            )
            if got:
                return got, matched_version
    except Exception as e:
        logger.info(f"Failed to resolve Debian search URL {search_url}: {e}")
    return "", ""


_DEBIAN_TRACKER_PKG_RE = re.compile(
    r"^https?://tracker\.debian\.org/pkg/([^/?#]+)/?$",
    re.IGNORECASE,
)
_DEBIAN_SOURCE_ARCHIVE_SUFFIXES = (".tar.gz", ".tar.xz", ".tar.bz2", ".tar", ".diff.gz")


def _debian_version_tokens(version: str) -> list[str]:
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


def _best_debian_snapshot_name(
    names: list[str], version: str, source_pkg: str = ""
) -> str:
    """Prefer the snapshot filename that matches the longest Debian version token."""
    unique = [name for name in dict.fromkeys(names) if name]
    if not unique:
        return ""
    pool = unique
    for token in sorted(_debian_version_tokens(version), key=len, reverse=True):
        matched = [name for name in unique if token in name.lower()]
        if matched:
            pool = matched
            break
    pkg = (source_pkg or "").strip().lower()
    if pkg:
        prefixed = [name for name in pool if name.lower().startswith(f"{pkg}_")]
        if prefixed:
            pool = prefixed
    return min(pool, key=lambda name: (len(name), name.lower()))


def resolve_debian_tracker(link: str, timeout=_HTTP_TIMEOUT) -> tuple[str, str]:
    """Return ``(source_package, git_url)`` for a tracker.debian.org package URL."""
    matched = _DEBIAN_TRACKER_PKG_RE.match((link or "").strip())
    if not matched:
        return "", ""
    try:
        response = requests.get(link, timeout=timeout, allow_redirects=True)
        if response.status_code != 200:
            return "", ""
        final_url = (response.url or link).split("#", 1)[0].split("?", 1)[0]
        final_match = _DEBIAN_TRACKER_PKG_RE.match(final_url.rstrip("/"))
        source_pkg = unquote((final_match or matched).group(1))
        soup = BeautifulSoup(response.text, "html.parser")
        git_url = ""
        vcs = soup.find("link", rel="vcs-git") or soup.find("a", rel="vcs-git")
        if vcs and vcs.get("href"):
            git_url = vcs.get("href").strip()
        return source_pkg, git_url
    except Exception as e:
        logger.info(f"Failed to resolve Debian tracker URL {link}: {e}")
        return "", ""


def debian_snapshot_source_archives(
    source_pkg: str, version: str, timeout=_HTTP_TIMEOUT
) -> list[tuple[str, str]]:
    """Return ``(filename, file_url)`` source archives for an exact snapshot version."""
    source_pkg = (source_pkg or "").strip()
    version = (version or "").strip()
    if not source_pkg or not version:
        return []
    candidates = [version]
    if ":" in version:
        candidates.append(version.split(":", 1)[1])
    for candidate in candidates:
        url = (
            "https://snapshot.debian.org/mr/package/"
            f"{quote(source_pkg, safe='')}/{quote(candidate, safe='')}/srcfiles?fileinfo=1"
        )
        try:
            response = requests.get(url, timeout=timeout)
        except Exception as e:
            logger.info(f"Failed to query Debian snapshot {url}: {e}")
            continue
        if response.status_code != 200:
            continue
        try:
            payload = response.json()
        except ValueError:
            continue
        archives = []
        seen = set()
        for file_hash, entries in (payload.get("fileinfo") or {}).items():
            debian_names = []
            other_names = []
            for entry in entries or []:
                entry_name = (entry.get("name") or "").strip()
                if not entry_name:
                    continue
                if entry.get("archive_name") == "debian":
                    debian_names.append(entry_name)
                else:
                    other_names.append(entry_name)
            name = _best_debian_snapshot_name(
                debian_names or other_names, candidate, source_pkg
            )
            low = name.lower()
            if (
                not name
                or name in seen
                or low.endswith(".asc")
                or low.endswith(".dsc")
                or not low.endswith(_DEBIAN_SOURCE_ARCHIVE_SUFFIXES)
            ):
                continue
            seen.add(name)
            archives.append((name, f"https://snapshot.debian.org/file/{file_hash}"))
        if archives:
            return archives
    return []


def _fetch_packagist_packages(package_name: str) -> list:
    """Return package version entries from Packagist Composer v2 metadata API."""
    try:
        r = requests.get(f"https://repo.packagist.org/p2/{package_name}.json", timeout=10)
        if r.status_code != 200:
            return []
        return r.json().get("packages", {}).get(package_name, []) or []
    except Exception as e:
        logger.info(f"Fail to fetch packagist metadata ({package_name}): {e}")
        return []


def _packagist_version_candidates(version: str) -> list[str]:
    v = (version or "").strip()
    if not v:
        return []
    no_v = v[1:] if v.lower().startswith("v") else v
    candidates = [v, no_v, f"v{no_v}"]
    return [c for c in dict.fromkeys(candidates) if c]


def _find_packagist_package_entry(packages: list, version: str = ""):
    """Pick a Packagist package entry for version, or the newest entry when version is empty."""
    if not packages:
        return None
    if not version:
        return packages[0]
    candidates = _packagist_version_candidates(version)
    candidate_set = set(candidates)
    candidate_no_v = {c[1:] if c.lower().startswith("v") else c for c in candidates}
    for pkg in packages:
        ver = (pkg.get("version") or "").strip()
        norm = (pkg.get("version_normalized") or "").strip()
        ver_no_v = ver[1:] if ver.lower().startswith("v") else ver
        if ver in candidate_set or norm in candidate_set or ver_no_v in candidate_no_v:
            return pkg
    return None


def _archive_url_from_packagist_source(source: dict) -> str:
    """Build a downloadable archive URL from Composer source metadata when dist is missing."""
    if not source or source.get("type") != "git":
        return ""
    src_url = (source.get("url") or "").strip()
    ref = (source.get("reference") or "").strip()
    if not src_url or not ref:
        return ""

    github = re.match(
        r"https?://(?:www\.)?github\.com/([^/]+)/([^/]+?)(?:\.git)?/?$",
        src_url,
        re.IGNORECASE,
    )
    if github:
        owner, repo = github.group(1), github.group(2)
        if repo.endswith(".git"):
            repo = repo[:-4]
        return f"https://github.com/{owner}/{repo}/archive/{ref}.zip"

    gitlab = re.match(
        r"https?://(?:www\.)?gitlab\.com/([^/]+)/([^/]+?)(?:\.git)?/?$",
        src_url,
        re.IGNORECASE,
    )
    if gitlab:
        owner, repo = gitlab.group(1), gitlab.group(2)
        if repo.endswith(".git"):
            repo = repo[:-4]
        return f"https://gitlab.com/{owner}/{repo}/-/archive/{ref}/{repo}-{ref}.zip"

    return ""


def version_exists(pkg_type, origin_name, version):
    try:
        if pkg_type in ['npm', 'npm2']:
            r = requests.get(f"https://registry.npmjs.org/{origin_name}", timeout=5)
            if r.status_code == 200:
                data = r.json()
                return version in data.get('versions', {})
        elif pkg_type == 'pypi':
            r = requests.get(f"https://pypi.org/pypi/{origin_name}/{version}/json", timeout=5)
            return r.status_code == 200
        elif pkg_type == 'maven':
            # Prefer Central index when available, then probe known Maven hosts for the
            # exact version so non-Central releases (e.g. Spring milestones) are kept.
            if _maven_central_index_has(origin_name, version):
                return True
            group_path, artifact_id = _maven_group_artifact(origin_name)
            if group_path and artifact_id and version:
                return _maven_version_available(group_path, artifact_id, version)
            return False
        elif pkg_type == 'pub':
            r = requests.get(f'https://pub.dev/api/packages/{origin_name}', timeout=5)
            if r.status_code == 200:
                versions = r.json().get('versions', [])
                return any(v.get('version') == version for v in versions if isinstance(v, dict))
        elif pkg_type == 'go':
            if not version.startswith('v'):
                version = f'v{version}'
            module_path = _go_proxy_escape(origin_name)
            r = requests.get(f'https://proxy.golang.org/{module_path}/@v/list', timeout=5)
            if r.status_code == 200:
                listed = r.text.splitlines()
                return version in listed
        elif pkg_type == 'packagist':
            packages = _fetch_packagist_packages(origin_name)
            return _find_packagist_package_entry(packages, version) is not None
    except Exception as e:
        logger.info(f'version_exists check failed ({pkg_type}:{origin_name}:{version}) {e}')
        return True
    return False


def _go_proxy_escape(module_path):
    """Encode a Go module path for proxy.golang.org.

    Each uppercase letter becomes an exclamation mark plus its lowercase form,
    so DataDog is requested as !data!dog.
    """
    escaped = []
    for char in module_path or "":
        if char.isupper():
            escaped.append("!")
            escaped.append(char.lower())
        else:
            escaped.append(char)
    return "".join(escaped)


def _nuget_id(package_id):
    return (package_id or "").strip().lower()


def _nuget_versions(package_id):
    url = f"https://api.nuget.org/v3-flatcontainer/{_nuget_id(package_id)}/index.json"
    response = requests.get(url, timeout=10)
    if response.status_code != 200:
        return []
    versions = response.json().get("versions", [])
    return [version for version in versions if isinstance(version, str) and version]


def _nuget_latest_version(versions):
    """Latest stable version. A hyphen marks a prerelease in NuGet versions."""
    stable = [version for version in versions if "-" not in version]
    pool = stable or list(versions)
    return pool[-1] if pool else ""


def _match_nuget_version(versions, requested):
    wanted = (requested or "").strip().lower()
    if wanted.startswith("v") and wanted[1:2].isdigit():
        wanted = wanted[1:]
    for version in versions:
        if version.lower() == wanted:
            return version
    return ""


def _nuget_repository(package_id, version):
    package = _nuget_id(package_id)
    ver = (version or "").strip().lower()
    url = f"https://api.nuget.org/v3-flatcontainer/{package}/{ver}/{package}.nuspec"
    response = requests.get(url, timeout=10)
    if response.status_code != 200:
        return "", ""
    try:
        root = ET.fromstring(response.content)
    except ET.ParseError:
        return "", ""
    repository = root.find(".//{*}repository")
    if repository is None:
        return "", ""
    return (repository.get("url") or "").strip(), (repository.get("commit") or "").strip()


def resolve_nuget_source(link, checkout_version="", allow_latest=True):
    """Resolve a nuget.org package page to its git repository commit.

    Returns None when link is not a NuGet package page. Otherwise a dict with
    oss_name, version (the NuGet version that was read), repo_url, commit, and
    error. error is empty when url and commit were both found.
    """
    match = re.match(constant.PKG_PATTERN["nuget"], (link or "").strip())
    if not match:
        return None
    package_id = match.group(1)
    oss_name = f"nuget:{package_id}"
    requested = (match.group(2) or "").strip() or (checkout_version or "").strip()
    versions = _nuget_versions(package_id)
    if not versions:
        return {
            "oss_name": oss_name,
            "version": requested,
            "repo_url": "",
            "commit": "",
            "error": f"NuGet package not found: {package_id}",
        }
    chosen = _match_nuget_version(versions, requested) if requested else ""
    if requested and not chosen:
        if allow_latest:
            chosen = _nuget_latest_version(versions)
            logger.info(
                f"Version {requested} not found for {oss_name}; using {chosen}"
            )
        else:
            return {
                "oss_name": oss_name,
                "version": requested,
                "repo_url": "",
                "commit": "",
                "error": f"Version {requested} not found for {oss_name}",
            }
    if not chosen:
        chosen = _nuget_latest_version(versions)
        if chosen:
            logger.info(f"Using latest version {chosen} for {oss_name}")
    if not chosen:
        return {
            "oss_name": oss_name,
            "version": "",
            "repo_url": "",
            "commit": "",
            "error": f"NuGet version is missing: {package_id}",
        }
    repo_url, commit = _nuget_repository(package_id, chosen)
    error = ""
    if not repo_url or not commit:
        error = f"NuGet package {package_id} {chosen} has no repository url or commit"
    return {
        "oss_name": oss_name,
        "version": chosen,
        "repo_url": repo_url,
        "commit": commit,
        "error": error,
    }


def split_pkg_link_version(link):
    """Return (url without version, version) for a recognized package URL.

    The version is empty when the URL has no version component.
    """
    text = (link or "").strip()
    if not text:
        return text, ""
    for key, value in constant.PKG_PATTERN.items():
        if key in ("maven_repo1", "maven_google", "cocoapods", "pypi2"):
            continue
        match = re.match(value, text)
        if not match:
            continue
        if key == "go":
            name = match.group(1)
            if name.endswith("/"):
                name = name[:-1]
            version = (match.group(2) or "").strip()
            if not version:
                return text, ""
            return f"https://pkg.go.dev/{name}", version
        if key == "pypi":
            version = (match.group(2) or "").strip()
            if not version:
                return text, ""
            return f"https://pypi.org/project/{match.group(1)}", version
        if key == "maven":
            version = (match.group(3) or "").strip()
            if not version:
                return text, ""
            return (
                f"https://mvnrepository.com/artifact/{match.group(1)}/{match.group(2)}",
                version,
            )
        if key in ("npm", "npm2"):
            version = (match.group(2) or "").strip()
            if not version:
                return text, ""
            return f"https://www.npmjs.com/package/{match.group(1)}", version
        if key == "pub":
            version = (match.group(2) or "").strip()
            if not version:
                return text, ""
            return f"https://pub.dev/packages/{match.group(1)}", version
        if key == "cargo":
            version = (match.group(2) or "").strip()
            if not version:
                return text, ""
            return f"https://crates.io/crates/{match.group(1)}", version
        if key == "packagist":
            version = (match.group(2) or match.group(3) or "").strip()
            if not version:
                return text, ""
            return f"https://packagist.org/packages/{match.group(1)}", version
        if key == "nuget":
            version = (match.group(2) or "").strip()
            if not version:
                return text, ""
            return f"https://www.nuget.org/packages/{match.group(1)}", version
    return text, ""


def download_version_attempts(link, checkout_to):
    """Plan download attempts as (link, checkout_to, allow_latest).

    A package URL that already has a version is tried as-is, without replacing
    a missing version by the latest release. When that attempt fails and
    checkout_to is set, the version is removed from the URL and checkout_to is
    used. That second attempt may fall back to the latest version.
    """
    bare_link, embedded_version = split_pkg_link_version(link)
    checkout_text = (checkout_to or "").strip()
    if embedded_version and checkout_text:
        return [
            (link, "", False),
            (bare_link, checkout_text, True),
        ]
    return [(link, checkout_to, True)]


def extract_name_version_from_link(link, checkout_version, allow_latest=True):
    oss_name = ""
    oss_version = ""
    matched = False
    direct_maven = False

    if link.startswith("www."):
        link = link.replace("www.", "https://www.", 1)

    if (not matched and (
        link.startswith('https://repo1.maven.org/maven2/') or
        link.startswith('https://dl.google.com/android/maven2/')
    )):
        parsed = parse_direct_maven_url(link)
        if parsed:
            origin_name, parsed_version = parsed
            oss_name = origin_name  # groupId:artifactId
            oss_version = parsed_version or ""
            matched = True
            direct_maven = True
            pkg_type = 'maven'

    for direct_key in ["maven_repo1", "maven_google"]:
        pattern = constant.PKG_PATTERN.get(direct_key)
        if pattern and re.match(pattern, link):
            parsed = parse_direct_maven_url(link)
            if parsed:
                origin_name, parsed_version = parsed
                oss_name = origin_name
                oss_version = parsed_version or ""
                matched = True
                direct_maven = True
                pkg_type = 'maven'
                break

    if not matched:
        for key, value in constant.PKG_PATTERN.items():
            if key in ["maven_repo1", "maven_google"]:
                continue
            if key == "nuget":
                # NuGet source is the nuspec repository commit, resolved in resolve_nuget_source.
                continue
            p = re.compile(value)
            match = p.match(link)
            if match:
                try:
                    pkg_type = key
                    origin_name = match.group(1)
                    if (key == "pypi") or (key == "pypi2"):
                        oss_name = f"pypi:{origin_name}"
                        oss_name = re.sub(r"[-_.]+", "-", oss_name)
                        oss_version = match.group(2)
                        pkg_type = 'pypi'
                    elif key == "maven":
                        artifact = match.group(2)
                        oss_name = f"{origin_name}:{artifact}"
                        origin_name = oss_name
                        oss_version = match.group(3)
                    elif key == "npm" or key == "npm2":
                        oss_name = f"npm:{origin_name}"
                        oss_version = match.group(2)
                    elif key == "pub":
                        oss_name = f"pub:{origin_name}"
                        oss_version = match.group(2)
                    elif key == "cocoapods":
                        oss_name = f"cocoapods:{origin_name}"
                    elif key == "go":
                        if origin_name.endswith('/'):
                            origin_name = origin_name[:-1]
                        oss_name = f"go:{origin_name}"
                        oss_version = match.group(2)
                    elif key == "cargo":
                        oss_name = f"cargo:{origin_name}"
                        oss_version = match.group(2)
                    elif key == "packagist":
                        oss_name = f"packagist:{origin_name}"
                        oss_version = (match.group(2) or match.group(3) or "").strip()
                except Exception as ex:
                    logger.info(f"extract_name_version_from_link {key}:{ex}")
                if oss_name:
                    matched = True
                break

    if not matched:
        return "", "", link, ""
    else:
        need_latest = False
        if not oss_version and checkout_version:
            oss_version = checkout_version.strip()
        if pkg_type in ["pypi", "maven", "npm", "npm2", "pub", "go", "packagist"]:
            if oss_version:
                try:
                    chosen = ""
                    if pkg_type == "maven":
                        # One host at a time: version, then version.RELEASE on that host.
                        chosen = _resolve_maven_published_version(origin_name, oss_version)
                        if (
                            not chosen
                            and oss_version.startswith('v')
                            and version_exists(pkg_type, origin_name, oss_version[1:])
                        ):
                            chosen = oss_version[1:]
                    elif version_exists(pkg_type, origin_name, oss_version):
                        chosen = oss_version
                    elif oss_version.startswith('v') and version_exists(
                        pkg_type, origin_name, oss_version[1:]
                    ):
                        chosen = oss_version[1:]
                    if chosen:
                        if chosen != oss_version:
                            if chosen == oss_version[1:]:
                                logger.info(
                                    f'Version {oss_version} not found; '
                                    f'using without leading v: {chosen}'
                                )
                            else:
                                logger.info(
                                    f'Version {oss_version} not found for {oss_name}; using {chosen}'
                                )
                            oss_version = chosen
                    elif allow_latest:
                        logger.info(f'Version {oss_version} not found for {oss_name}; will attempt latest fallback')
                        need_latest = True
                    else:
                        logger.info(
                            f'Version {oss_version} not found for {oss_name}; '
                            'not replacing it with latest on this attempt'
                        )
                except Exception as e:
                    if allow_latest:
                        logger.info(f'Version validation failed ({oss_name}:{oss_version}) {e}; will attempt latest fallback')
                        need_latest = True
                    else:
                        logger.info(
                            f'Version validation failed ({oss_name}:{oss_version}) {e}; '
                            'not replacing it with latest on this attempt'
                        )
            elif allow_latest:
                need_latest = True
        elif pkg_type == "cargo" and not oss_version and allow_latest:
            # A crates.io download URL needs a version. Look up latest only when none was given.
            need_latest = True
        if need_latest:
            latest_ver = get_latest_package_version(link, pkg_type, origin_name)
            if latest_ver:
                if oss_version and latest_ver != oss_version:
                    logger.info(f'Fallback to latest version {latest_ver} (previous invalid: {oss_version})')
                elif not oss_version:
                    logger.info(f'Using latest version {latest_ver} (no version detected)')
                oss_version = latest_ver

    try:
        if oss_version:
            if pkg_type == 'maven' and direct_maven:
                # Skip if oss_name malformed
                if ':' in oss_name:
                    parts = oss_name.split(':', 1)
                    group_id, artifact_id = parts[0], parts[1]
                    group_path = group_id.replace('.', '/')
                    if (
                        link.startswith('https://repo1.maven.org/maven2/') or
                        link.startswith('http://repo1.maven.org/maven2/')
                    ):
                        if not re.search(r'/\d[^/]*/*$', link.rstrip('/')):
                            link = (
                                f'https://repo1.maven.org/maven2/{group_path}/'
                                f'{artifact_id}/{oss_version}'
                            )
                    elif (
                        link.startswith('https://dl.google.com/android/maven2/') or
                        link.startswith('http://dl.google.com/android/maven2/')
                    ):
                        if not re.search(r'/\d[^/]*/*$', link.rstrip('/')):
                            link = (
                                f'https://dl.google.com/android/maven2/{group_path}/'
                                f'{artifact_id}/{oss_version}/{artifact_id}-{oss_version}-sources.jar'
                            )
                else:
                    logger.debug(f'Skip maven normalization due to invalid oss_name: {oss_name}')
            else:
                link = get_new_link_with_version(link, pkg_type, origin_name, oss_version)
    except Exception as _e:
        logger.info(f'Failed to build versioned link for {oss_name or origin_name}:{oss_version} {_e}')

    return oss_name, oss_version, link, pkg_type


def parse_direct_maven_url(url):
    try:
        clean_url = url.replace('https://', '').replace('http://', '')
        if clean_url.startswith('repo1.maven.org/maven2/'):
            base_path = clean_url[len('repo1.maven.org/maven2/'):]
        elif clean_url.startswith('dl.google.com/android/maven2/'):
            base_path = clean_url[len('dl.google.com/android/maven2/'):]
        else:
            return None

        base_path = base_path.rstrip('/')
        # Strip file name if ends with known artifact extension.
        if any(base_path.endswith(ext) for ext in ['.jar', '.pom', '.aar']):
            base_path = '/'.join(base_path.split('/')[:-1])

        parts = base_path.split('/')
        if len(parts) < 2:
            return None

        version = None
        artifact_id = None
        if len(parts) >= 3:
            potential_version = parts[-1]
            potential_artifact = parts[-2]
            if re.search(r'\d', potential_version):
                version = potential_version
                artifact_id = potential_artifact
                group_parts = parts[:-2]
            else:
                artifact_id = parts[-1]
                group_parts = parts[:-1]
        else:
            artifact_id = parts[-1]
            group_parts = parts[:-1]

        group_id = '.'.join(group_parts)
        if not group_id or not artifact_id:
            return None

        maven_name = f"{group_id}:{artifact_id}"
        return maven_name, version
    except Exception as e:
        logger.debug(f'Failed to parse direct Maven URL {url}: {e}')
        return None


def get_new_link_with_version(link, pkg_type, oss_name, oss_version):
    if pkg_type == "pypi":
        link = f'https://pypi.org/project/{oss_name}/{oss_version}'
    elif pkg_type == "maven":
        oss_name = oss_name.replace(':', '/')
        link = f'https://mvnrepository.com/artifact/{oss_name}/{oss_version}'
    elif pkg_type == "npm" or pkg_type == "npm2":
        link = f'https://www.npmjs.com/package/{oss_name}/v/{oss_version}'
    elif pkg_type == "pub":
        link = f'https://pub.dev/packages/{oss_name}/versions/{oss_version}'
    elif pkg_type == "go":
        if not oss_version.startswith('v'):
            oss_version = f'v{oss_version}'
        link = f'https://pkg.go.dev/{oss_name}@{oss_version}'
    elif pkg_type == "cargo":
        link = f'https://crates.io/crates/{oss_name}/{oss_version}'
    elif pkg_type == "packagist":
        link = f'https://packagist.org/packages/{oss_name}/{oss_version}'
    return link


def get_latest_package_version(link, pkg_type, oss_name):
    find_version = ''

    try:
        if pkg_type in ['npm', 'npm2']:
            npm_response = requests.get(f"https://registry.npmjs.org/{oss_name}", timeout=_HTTP_TIMEOUT)
            if npm_response.status_code == 200:
                find_version = npm_response.json().get("dist-tags", {}).get("latest")
        elif pkg_type == 'pypi':
            find_version = str(latest(oss_name, at='pip', output_format='version', pre_ok=True))
        elif pkg_type == 'maven':
            # Prefer the highest-priority known repository that hosts this package.
            group_path, artifact_id = _maven_group_artifact(oss_name)
            if group_path and artifact_id:
                for repo_base in _maven_repo_bases_for(group_path):
                    find_version = _maven_latest_version_from_repo(
                        repo_base, group_path, artifact_id
                    )
                    if find_version:
                        logger.info(
                            f'Maven latest version {find_version} from {repo_base}'
                        )
                        break
            if not find_version:
                maven_response = requests.get(
                    f'https://api.deps.dev/v3alpha/systems/maven/packages/{oss_name}',
                    timeout=MAVEN_HTTP_TIMEOUT,
                )
                if maven_response.status_code == 200:
                    versions = maven_response.json().get('versions', [])
                    if versions:
                        # Some version entries may miss publishedAt; fallback to semantic version ordering.
                        def sem_key(vstr: str):
                            # Parse semantic version with optional prerelease label
                            # Examples: 1.9.0, 1.10.0-alpha, 2.0.0-rc
                            m = re.match(r'^(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[-.]([A-Za-z0-9]+))?$', vstr)
                            if not m:
                                return (0, 0, 0, 999)
                            major = int(m.group(1) or 0)
                            minor = int(m.group(2) or 0)
                            patch = int(m.group(3) or 0)
                            label = (m.group(4) or '').lower()
                            # Assign label weights: stable > rc > beta > alpha
                            label_weight_map = {
                                'alpha': -3,
                                'beta': -2,
                                'rc': -1
                            }
                            weight = label_weight_map.get(label, 0 if label == '' else -4)
                            return (major, minor, patch, weight)

                        with_pub = [v for v in versions if v.get('publishedAt')]
                        if with_pub:
                            cand = max(with_pub, key=lambda v: v.get('publishedAt'))
                        else:
                            decorated = []
                            for v in versions:
                                vkey = v.get('versionKey', {})
                                ver = vkey.get('version', '')
                                if ver:
                                    decorated.append((sem_key(ver), ver, v))
                            if decorated:
                                decorated.sort(key=lambda t: t[0])
                                stable_candidates = [t for t in decorated if t[0][3] == 0]
                                if stable_candidates:
                                    cand = stable_candidates[-1][2]
                                else:
                                    cand = decorated[-1][2]
                            else:
                                cand = versions[-1]
                        find_version = cand.get('versionKey', {}).get('version', '')
        elif pkg_type == 'pub':
            pub_response = requests.get(f'https://pub.dev/api/packages/{oss_name}', timeout=_HTTP_TIMEOUT)
            if pub_response.status_code == 200:
                find_version = pub_response.json().get('latest').get('version')
        elif pkg_type == 'go':
            module_path = _go_proxy_escape(oss_name)
            go_response = requests.get(
                f'https://proxy.golang.org/{module_path}/@latest', timeout=_HTTP_TIMEOUT
            )
            if go_response.status_code == 200:
                find_version = go_response.json().get('Version')
                if find_version.startswith('v'):
                    find_version = find_version[1:]
        elif pkg_type == 'packagist':
            packages = _fetch_packagist_packages(oss_name)
            latest_pkg = _find_packagist_package_entry(packages)
            if latest_pkg:
                find_version = (latest_pkg.get('version') or '').strip()
        elif pkg_type == 'cargo':
            # crates.io rejects requests that send the default Python User-Agent.
            cargo_response = requests.get(
                f'https://crates.io/api/v1/crates/{oss_name}',
                timeout=_HTTP_TIMEOUT,
                headers={'User-Agent': 'fosslight_util'},
            )
            if cargo_response.status_code == 200:
                crate = cargo_response.json().get('crate') or {}
                find_version = (
                    crate.get('max_stable_version')
                    or crate.get('max_version')
                    or crate.get('newest_version')
                    or ''
                )
    except Exception as e:
        logger.info(f'Fail to get latest package version({link}:{e})')
    return find_version


def get_downloadable_url(link, checkout_version, allow_latest=True):

    ret = False
    result_link = link

    if link.startswith("https://packages.debian.org/search?"):
        resolved, debian_version = _resolve_debian_search_to_source_tarball(
            link, checkout_version
        )
        if resolved:
            return True, resolved, "", debian_version, "deb"

    oss_name, oss_version, new_link, pkg_type = extract_name_version_from_link(
        link, checkout_version, allow_latest=allow_latest
    )
    new_link = new_link.replace('http://', '')
    new_link = new_link.replace('https://', '')

    if pkg_type == "pypi":
        ret, result_link = get_download_location_for_pypi(new_link)
    elif pkg_type == "maven" or new_link.startswith('repo1.maven.org/') or new_link.startswith('dl.google.com/android/maven2/'):
        ret, result_link = get_download_location_for_maven(new_link)
    elif (pkg_type in ["npm", "npm2"]) or new_link.startswith('registry.npmjs.org/'):
        ret, result_link, npm_name, npm_version, npm_pkg_type = get_download_location_for_npm(
            new_link, checkout_version
        )
        if ret:
            if not oss_name and npm_name:
                oss_name = npm_name
            if not oss_version and npm_version:
                oss_version = npm_version
            if not pkg_type and npm_pkg_type:
                pkg_type = npm_pkg_type
    elif pkg_type == "pub":
        ret, result_link = get_download_location_for_pub(new_link)
    elif pkg_type == "go":
        ret, result_link = get_download_location_for_go(new_link)
    elif pkg_type == "cargo":
        ret, result_link = get_download_location_for_cargo(new_link)
    elif pkg_type == "packagist" or new_link.startswith('packagist.org/packages/'):
        ret, result_link = get_download_location_for_packagist(new_link)
    return ret, result_link, oss_name, oss_version, pkg_type


def get_download_location_for_packagist(link):
    """
    Resolve Packagist package page URL to a direct source archive URL.

    Input examples (https:// stripped by caller):
      packagist.org/packages/mustache/mustache
      packagist.org/packages/mustache/mustache/v2.14.2
      packagist.org/packages/mustache/mustache#v2.14.2
    """
    ret = False
    new_link = ''

    try:
        matched = re.search(
            r'packagist\.org/packages/([^/]+/[^/#?]+)(?:/([^/#?]+))?(?:#v?([^/#?]*))?',
            link,
        )
        if not matched:
            return False, ''

        package_name = matched.group(1)
        oss_version = (matched.group(2) or matched.group(3) or '').strip()
        packages = _fetch_packagist_packages(package_name)
        pkg = _find_packagist_package_entry(packages, oss_version)
        if not pkg:
            logger.warning(f'Cannot find packagist package entry ({package_name}:{oss_version or "latest"})')
            return False, ''

        dist = pkg.get('dist') or {}
        dist_url = (dist.get('url') or '').strip()
        if dist_url:
            return True, dist_url

        source_archive = _archive_url_from_packagist_source(pkg.get('source') or {})
        if source_archive:
            return True, source_archive

        logger.warning(
            f'No dist/source archive for packagist package ({package_name}:{pkg.get("version", "")})'
        )
    except Exception as error:
        logger.warning(f'Cannot find the link for packagist (url:{link}) {error}')

    return ret, new_link


def get_download_location_for_cargo(link):
    # get the url for downloading source file: https://crates.io/api/v1/crates/<name>/<version>/download
    ret = False
    new_link = ''
    host = 'https://crates.io/api/v1/crates'

    try:
        dn_loc_re = re.findall(r'crates.io\/crates\/([^\/]+)\/?([^\/]*)', link)
        if dn_loc_re:
            oss_name = dn_loc_re[0][0]
            oss_version = dn_loc_re[0][1]

            new_link = f'{host}/{oss_name}/{oss_version}/download'
            res = urlopen(new_link, timeout=_HTTP_TIMEOUT)
            if res.getcode() == 200:
                ret = True
            else:
                logger.warning(f'Cannot find the valid link for cargo (url:{new_link}')
    except Exception as error:
        ret = False
        logger.warning(f'Cannot find the link for cargo (url:{link}({(new_link)})): {error}')

    return ret, new_link


def get_download_location_for_go(link):
    # get the url for downloading source file: https://proxy.golang.org/<module>/@v/VERSION.zip
    ret = False
    new_link = ''
    host = 'https://proxy.golang.org'

    try:
        dn_loc_re = re.findall(r'pkg.go.dev\/([^\@]+)\@?([^\/]*)', link)
        if dn_loc_re:
            oss_name = dn_loc_re[0][0]
            if oss_name.endswith('/'):
                oss_name = oss_name[:-1]
            oss_version = dn_loc_re[0][1]
            if oss_version and not oss_version.startswith('v'):
                oss_version = f'v{oss_version}'

            new_link = f'{host}/{_go_proxy_escape(oss_name)}/@v/{oss_version}.zip'
        try:
            res = urlopen(new_link, timeout=_HTTP_TIMEOUT)
            if res.getcode() == 200:
                ret = True
            else:
                logger.warning(f'Cannot find the valid link for go (url:{new_link}')
        except Exception as e:
            logger.warning(f'Fail to find the valid link for go (url:{new_link}: {e}')
    except Exception as error:
        ret = False
        logger.warning(f'Cannot find the link for go (url:{link}({(new_link)})): {error}')

    return ret, new_link


def _pypi_api_path(value):
    """Encode one PyPI JSON path segment without changing '.' or '-'."""
    return quote(value or "", safe=".-_")


def _pypi_release_files(name, version):
    """Return the ``urls`` list from the PyPI JSON API for one release."""
    api_url = (
        f"https://pypi.org/pypi/{_pypi_api_path(name)}/{_pypi_api_path(version)}/json"
    )
    response = requests.get(api_url, timeout=_HTTP_TIMEOUT)
    if response.status_code != 200:
        logger.warning(f'Cannot get PyPI API data for {name}({version})')
        return []
    files = response.json().get('urls') or []
    return [item for item in files if isinstance(item, dict)]


def _pypi_file_rank(file_info, suffixes):
    filename = (file_info.get('filename') or file_info.get('url') or '').lower()
    for index, suffix in enumerate(suffixes):
        if filename.endswith(suffix):
            return index
    return len(suffixes)


def _select_pypi_download_url(files):
    """Prefer an sdist URL from the JSON file list, then a wheel."""
    sdists = [
        item for item in files
        if item.get('packagetype') == 'sdist' and item.get('url')
    ]
    if sdists:
        chosen = sorted(sdists, key=lambda item: _pypi_file_rank(item, ('.tar.gz', '.tgz', '.zip')))[0]
        return chosen.get('url'), False

    wheels = [
        item for item in files
        if item.get('packagetype') == 'bdist_wheel' and item.get('url')
    ]
    for wheel in wheels:
        url = wheel.get('url') or ''
        if 'py3-none-any' in url or 'py2.py3-none-any' in url:
            return url, True
    if wheels:
        return wheels[0].get('url'), True
    return '', False


def get_available_wheel_urls(name, version):
    try:
        files = _pypi_release_files(name, version)
        return [
            item.get('url') for item in files
            if item.get('packagetype') == 'bdist_wheel' and item.get('url')
        ]
    except Exception as error:
        logger.warning(f'Failed to get wheel URLs from PyPI API: {error}')
        return []


def get_download_location_for_pypi(link):
    """Resolve a PyPI project URL to the file URL published in the JSON API."""
    ret = False
    new_link = ''

    try:
        dn_loc_re = re.findall(r'pypi.org\/project\/?([^\/]*)\/?([^\/]*)', link)
        if not dn_loc_re:
            return ret, new_link
        oss_name = unquote(dn_loc_re[0][0])
        oss_version = unquote(dn_loc_re[0][1])
        if not oss_name or not oss_version:
            return ret, new_link

        chosen_url, is_wheel = _select_pypi_download_url(
            _pypi_release_files(oss_name, oss_version)
        )
        if chosen_url:
            ret = True
            new_link = chosen_url
            if is_wheel:
                logger.info(f'Using wheel file : {chosen_url}')
            return ret, new_link
        logger.warning(f'Cannot find the link for pypi (url:{link})')
    except Exception as error:
        ret = False
        logger.warning(f'Cannot find the link for pypi (url:{link}({new_link})) e:{str(error)}')

    return ret, new_link


def _maven_http_ok(url: str, timeout=MAVEN_HTTP_TIMEOUT) -> bool:
    try:
        response = requests.head(url, allow_redirects=True, timeout=timeout)
        if response.status_code == 200:
            return True
        # Some Maven hosts reject HEAD; fall back to a streamed GET.
        if response.status_code in (403, 405, 501):
            response = requests.get(url, stream=True, allow_redirects=True, timeout=timeout)
            try:
                return response.status_code == 200
            finally:
                response.close()
    except Exception:
        return False
    return False


def _maven_group_artifact(origin_name: str) -> tuple[str, str]:
    """Return ``(group_path, artifact_id)`` from ``groupId:artifactId``."""
    if not origin_name or ':' not in origin_name:
        return "", ""
    group_id, artifact_id = origin_name.split(':', 1)
    group_id = group_id.strip()
    artifact_id = artifact_id.strip()
    if not group_id or not artifact_id:
        return "", ""
    return group_id.replace('.', '/'), artifact_id


def _maven_repo_bases_for(group_path: str) -> tuple[str, ...]:
    """Prefer host hints matching ``group_path``, then the default popularity order."""
    preferred: list[str] = []
    gp = (group_path or "").strip().strip("/")
    if gp:
        for prefix, repos in _MAVEN_GROUP_REPO_HINTS:
            if gp == prefix or gp.startswith(f"{prefix}/"):
                preferred.extend(repos)
                break
    ordered: list[str] = []
    seen: set[str] = set()
    for base in (*preferred, *MAVEN_REPOSITORY_BASES):
        if base not in seen:
            seen.add(base)
            ordered.append(base)
    return tuple(ordered)


def _maven_central_index_has(origin_name: str, version: str) -> bool:
    """True when deps.dev lists this exact Maven version."""
    try:
        response = requests.get(
            f'https://api.deps.dev/v3alpha/systems/maven/packages/{origin_name}',
            timeout=5,
        )
        if response.status_code == 200:
            for vobj in response.json().get('versions', []):
                vkey = vobj.get('versionKey') or {}
                if vkey.get('version') == version:
                    return True
    except Exception as ex:
        logger.debug(f'Maven Central version index check failed: {ex}')
    return False


def _maven_release_version(version: str) -> str:
    if version and not version.upper().endswith(".RELEASE"):
        return f"{version}.RELEASE"
    return ""


def _maven_pom_on_repo(repo_base: str, group_path: str, artifact_id: str, version: str) -> bool:
    pom_url = (
        f"{repo_base}/{group_path}/{artifact_id}/{version}/"
        f"{artifact_id}-{version}.pom"
    )
    return _maven_http_ok(pom_url)


def _maven_sources_on_repo(repo_base: str, group_path: str, artifact_id: str, version: str) -> str:
    """Sources jar on one host, or empty. Does not cache a miss."""
    cached = _MAVEN_SOURCES_PROBE_CACHE.get((group_path, artifact_id, version))
    if cached and cached.startswith(f"{repo_base}/"):
        return cached
    version_dir = f"{repo_base}/{group_path}/{artifact_id}/{version}"
    for classifier in MAVEN_SOURCE_CLASSIFIERS:
        sources_url = f"{version_dir}/{artifact_id}-{version}-{classifier}.jar"
        if _maven_http_ok(sources_url):
            logger.info(f"Maven sources found: {sources_url}")
            return sources_url
    listed = _maven_sources_from_directory(version_dir, artifact_id, version)
    if listed:
        logger.info(f"Maven sources found via listing: {listed}")
        return listed
    return ""


def _maven_gav_on_repo(repo_base: str, group_path: str, artifact_id: str, version: str) -> bool:
    """True if this host has the GAV as a sources jar or pom."""
    found = _maven_sources_on_repo(repo_base, group_path, artifact_id, version)
    if found:
        _MAVEN_SOURCES_PROBE_CACHE[(group_path, artifact_id, version)] = found
        return True
    return _maven_pom_on_repo(repo_base, group_path, artifact_id, version)


def _resolve_maven_published_version(origin_name: str, version: str) -> str:
    """Return ``version`` or ``version.RELEASE`` from the first host that has either.

    The plain version is checked on a host before ``.RELEASE`` on that same host.
    """
    if not version:
        return ""
    if _maven_central_index_has(origin_name, version):
        return version
    group_path, artifact_id = _maven_group_artifact(origin_name)
    if not group_path or not artifact_id:
        return ""
    release = _maven_release_version(version)
    for repo_base in _maven_repo_bases_for(group_path):
        if _maven_gav_on_repo(repo_base, group_path, artifact_id, version):
            return version
        if release and _maven_gav_on_repo(repo_base, group_path, artifact_id, release):
            return release
    return ""


def _maven_version_available(group_path: str, artifact_id: str, version: str) -> bool:
    """True if a known host has this GAV as sources jar or pom (reuse sources probe cache)."""
    if _probe_maven_sources_jar(group_path, artifact_id, version):
        return True
    for repo_base in _maven_repo_bases_for(group_path):
        if _maven_pom_on_repo(repo_base, group_path, artifact_id, version):
            return True
    return False


def _maven_latest_version_from_repo(repo_base: str, group_path: str, artifact_id: str) -> str:
    """Read ``maven-metadata.xml`` and return release/latest/last listed version."""
    metadata_url = f"{repo_base}/{group_path}/{artifact_id}/maven-metadata.xml"
    try:
        response = requests.get(metadata_url, timeout=MAVEN_HTTP_TIMEOUT)
        if response.status_code != 200:
            return ""
        root = ET.fromstring(response.content)
        for tag in ("release", "latest"):
            value = (root.findtext(f"versioning/{tag}") or "").strip()
            if value:
                return value
        versions = [
            (node.text or "").strip()
            for node in root.findall("versioning/versions/version")
            if (node.text or "").strip()
        ]
        if versions:
            return versions[-1]
    except Exception as ex:
        logger.debug(f"Failed to read Maven metadata ({metadata_url}): {ex}")
    return ""


def _maven_sources_from_directory(version_dir: str, artifact_id: str, version: str) -> str:
    """Parse a Maven version directory listing for a sources jar link."""
    preferred = f"{artifact_id}-{version}-sources.jar"
    try:
        response = requests.get(
            f"{version_dir.rstrip('/')}/",
            timeout=MAVEN_HTTP_TIMEOUT,
        )
        if response.status_code != 200:
            return ""
        bs_obj = BeautifulSoup(response.text, "html.parser")
        found = ""
        for anchor in bs_obj.findAll("a"):
            href = anchor.get("href") or ""
            text = (anchor.text or "").strip()
            if text == preferred or href.rstrip("/").endswith(preferred):
                return f"{version_dir.rstrip('/')}/{href}"
            if href.endswith(("sources.jar", "source.jar", "src.jar")):
                found = f"{version_dir.rstrip('/')}/{href}"
        return found
    except Exception:
        return ""


def _probe_maven_sources_jar(group_path: str, artifact_id: str, version: str) -> str:
    cache_key = (group_path, artifact_id, version)
    if cache_key in _MAVEN_SOURCES_PROBE_CACHE:
        return _MAVEN_SOURCES_PROBE_CACHE[cache_key]

    found = ""
    for repo_base in _maven_repo_bases_for(group_path):
        found = _maven_sources_on_repo(repo_base, group_path, artifact_id, version)
        if found:
            break

    _MAVEN_SOURCES_PROBE_CACHE[cache_key] = found
    return found


def _probe_maven_artifact_base(group_path: str, artifact_id: str) -> str:
    for repo_base in _maven_repo_bases_for(group_path):
        artifact_base = f"{repo_base}/{group_path}/{artifact_id}"
        if _maven_http_ok(artifact_base) or _maven_http_ok(f"{artifact_base}/"):
            logger.info(f"Maven artifact base found: {artifact_base}")
            return artifact_base
    return ""


def get_download_location_for_maven(link):
    # Resolve a downloadable sources jar (or artifact base when version is absent).
    ret = False
    new_link = ''

    try:
        if link.startswith('mvnrepository.com/artifact/'):
            parts = link.replace('mvnrepository.com/artifact/', '').split('/')
            if len(parts) < 2:
                raise Exception('invalid mvnrepository artifact url')
            group_raw = parts[0]
            artifact_id = parts[1]
            version = parts[2] if len(parts) > 2 and parts[2] else ''
            group_path = group_raw.replace('.', '/')

            if version:
                sources_url = _probe_maven_sources_jar(group_path, artifact_id, version)
                if sources_url:
                    return True, sources_url
                raise Exception(
                    f'no sources jar found in known Maven repositories '
                    f'for {group_raw}:{artifact_id}:{version}'
                )

            artifact_base = _probe_maven_artifact_base(group_path, artifact_id)
            if artifact_base:
                return True, artifact_base
            raise Exception(
                f'artifact not found in known Maven repositories for {group_raw}:{artifact_id}'
            )

        elif link.startswith('repo1.maven.org/maven2/'):
            if link.endswith('.tar.gz') or link.endswith('.jar') or link.endswith('.tar.xz'):
                new_link = 'https://' + link
                ret = True
                return ret, new_link
            else:
                dn_loc = 'https://' + link
        elif link.startswith('dl.google.com/android/maven2/'):
            if link.endswith('.jar'):
                new_link = 'https://' + link
                ret = True
                return ret, new_link
            else:
                dn_loc = 'https://' + link
        else:
            raise Exception("not valid url for maven")

        html = urlopen(dn_loc, timeout=_HTTP_TIMEOUT).read().decode('utf8')
        bs_obj = BeautifulSoup(html, 'html.parser')

        file_name = dn_loc.split('/')[-2] + '-' + dn_loc.split('/')[-1] + '-sources.jar'

        for link in bs_obj.findAll("a"):
            if link.text == file_name:
                source_url = link['href']
                new_link = dn_loc + '/' + source_url
                break
            elif link['href'].endswith('sources.jar') or link['href'].endswith('source.jar') or link['href'].endswith('src.jar'):
                source_url = link['href']
                new_link = dn_loc + '/' + source_url

        if new_link != '':
            ret = True

    except Exception as error:
        ret = False
        logger.warning('Cannot find the link for maven (url:'+link+') '+str(error))

    return ret, new_link


def _npm_pkg_type(package_name):
    return 'npm2' if package_name.startswith('@') else 'npm'


def _npm_oss_name(package_name):
    return f'npm:{package_name}' if package_name else ''


def _npm_package_name_from_tarball_link(link):
    path = link.split('registry.npmjs.org/', 1)[-1]
    parts = path.split('/')
    if not parts or not parts[0]:
        return ''
    if parts[0].startswith('@'):
        if len(parts) > 1:
            return f'{parts[0]}/{parts[1]}'
        return parts[0]
    return parts[0]


def _npm_version_from_tarball_link(link):
    match = re.search(r'/([^/]+)\.tgz/?$', link.rstrip('/'))
    if not match:
        return ''
    stem = match.group(1)
    parts = stem.rsplit('-', 1)
    return parts[-1] if len(parts) > 1 else ''


def _parse_npm_package_link(link):
    """Parse npm registry/npmjs.com URL into (package_name, version or None)."""
    parts = link.split('/')
    idx = 2 if len(parts) > 1 and parts[1] == 'package' else 1
    if idx >= len(parts):
        return None, None

    if parts[idx].startswith('@'):
        if idx + 1 >= len(parts):
            return parts[idx], None
        package_name = f'{parts[idx]}/{parts[idx + 1]}'
        version_idx = idx + 2
    else:
        package_name = parts[idx]
        version_idx = idx + 1

    version = None
    remaining = parts[version_idx:]
    if remaining and remaining[0] == 'v' and len(remaining) > 1:
        version = remaining[1].rstrip('/')

    return package_name, version


def get_download_location_for_npm(link, checkout_version=""):
    ret = False
    new_link = ''
    oss_name = ''
    oss_version = ''
    pkg_type = ''

    link = link.replace('%40', '@')
    if not (link.startswith('www.npmjs.com/') or link.startswith('registry.npmjs.org/')):
        return ret, new_link, oss_name, oss_version, pkg_type

    # Type A: already a tarball URL (scoped/unscoped)
    if '/-/' in link and link.rstrip('/').endswith('.tgz'):
        package_name = _npm_package_name_from_tarball_link(link)
        tarball_url = f'https://{link.lstrip("https://").lstrip("http://")}'
        return (
            True,
            tarball_url,
            _npm_oss_name(package_name),
            _npm_version_from_tarball_link(link),
            _npm_pkg_type(package_name) if package_name else '',
        )

    # Type B: package page URL — resolve via registry API
    try:
        package_name, oss_version = _parse_npm_package_link(link)
        if not package_name:
            return ret, new_link, oss_name, oss_version, pkg_type
        oss_name = _npm_oss_name(package_name)
        pkg_type = _npm_pkg_type(package_name)
        if not oss_version and checkout_version:
            oss_version = checkout_version.strip()

        if oss_version:
            api_url = f'https://registry.npmjs.org/{package_name}/{oss_version}'
        else:
            api_url = f'https://registry.npmjs.org/{package_name}'

        npm_response = requests.get(api_url, timeout=5)
        if npm_response.status_code == 200:
            data = npm_response.json()
            if oss_version:
                tarball = data.get('dist', {}).get('tarball', '')
            else:
                latest_ver = data.get('dist-tags', {}).get('latest', '')
                tarball = ''
                if latest_ver:
                    oss_version = latest_ver
                    tarball = data.get('versions', {}).get(latest_ver, {}).get('dist', {}).get('tarball', '')
            if tarball:
                new_link = tarball
                ret = True
    except Exception as error:
        ret = False
        logger.warning('Cannot find the link for npm (url:'+link+') '+str(error))

    return ret, new_link, oss_name, oss_version, pkg_type


def get_download_location_for_pub(link):
    ret = False
    new_link = ''

    # url format : https://pub.dev/packages/(oss_name)/versions/(oss_version)
    # download url format : https://pub.dev/packages/(oss_name)/versions/(oss_version).tar.gz
    try:
        if link.startswith('pub.dev/packages'):
            new_link = f'https://{link}.tar.gz'
            ret = True

    except Exception as error:
        ret = False
        logger.warning('Cannot find the link for pub (url:'+link+') '+str(error))

    return ret, new_link
