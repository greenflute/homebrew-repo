#!/usr/bin/env python3
"""Sync the Tokcos Homebrew Cask/Formula in this tap with the latest upstream release.

Invoked by .github/workflows/bump-packages.yml.

Checksum policy
---------------
The *served artifact* is the source of truth for every checksum written here,
because that is what users actually download.  Upstream `latest.json` supplies the
version and is cross-checked, but it has been observed to be wrong -- e.g.
tokcos-cli 0.5.9 advertises a win32-x64 `archive` hash and `size` that do not
match the zip actually served.  Any such disagreement is surfaced as a GitHub
warning instead of being silently trusted or silently ignored.

For tokscos-cli the metadata additionally carries the sha256 of the *unpacked*
binary.  That value is treated as an identity check: if it does not match, the
artifact is not the build the metadata describes, and the run fails rather than
publishing an unverified package.

Third-party casks (locmodel, zditor)
------------------------------------
Neither upstream publishes a checksum, so their casks declare `sha256 :no_check`
and this script only moves the version number.  To keep that safe it refuses to
touch a cask that has a real checksum (that would need the artifact downloaded and
re-hashed), and it confirms the DMG that the new version implies is actually
served before writing anything -- a bump that leaves a 404 in the tap is worse
than no bump at all.

Cost
----
Artifacts are downloaded only when the declared version actually changed, so the
daily run normally performs two small JSON fetches, one page fetch and two HEAD
requests, and nothing else.

The packages use different metadata schemas, so they are handled by explicit
functions rather than one generic scraper.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from itertools import zip_longest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
COS = "https://tokcos-1328134559.cos.ap-guangzhou.myqcloud.com"
WORK_COS = "https://tokcos-agent-1328134559.cos.eu-frankfurt.myqcloud.com"
UA = {"User-Agent": "greenflute-homebrew-repo-bump"}

WORK_META_URL = f"{WORK_COS}/tokcos-gui/release/latest.json"
WORK_FILE = REPO / "Casks/tokcos-work.rb"
CLI_META_URL = f"{COS}/tokcos-cli/release/latest.json"
CLI_FILE = REPO / "Formula/tokcos-cli.rb"

# LocModel has no update API. Its official changelog links the current universal
# macOS DMG from dl.locmodel.com, including the release version in the filename.
LOCMODEL_PAGE = "https://locmodel.com/changelog.html"
LOCMODEL_FILE = REPO / "Casks/locmodel.rb"

# Zditor's Tauri updater feed advertises the version and every artifact URL.
ZDITOR_FEED = "https://zditor.com/api/releases"
ZDITOR_FILE = REPO / "Casks/zditor.rb"

# The GitHub release API exposes the latest tag and the versioned macOS asset.
H3_RELEASE_API = "https://api.github.com/repos/nihui/h3-ncnn-vulkan/releases/latest"
H3_FILE = REPO / "Formula/h3-ncnn-vulkan.rb"

VERSION_RE = r'(?m)^(\s*version )"([^"]+)"'
SHA256_RE = r'(?m)^(\s*sha256 )"[0-9a-f]{64}"'
URL_LINE_RE = re.compile(r"^\s*url\s")
HASH_LINE_RE = re.compile(r'^\s*sha256\s+"[0-9a-f]{64}"')


def log(message: str) -> None:
    print(message, flush=True)


def warn(message: str) -> None:
    print(f"::warning::{message}", flush=True)


def fail(message: str) -> None:
    print(f"::error::{message}", flush=True)
    raise SystemExit(1)


def set_output(name: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(f"{name}={value}\n")


#: How many times one request may be attempted before the run gives up.
MAX_ATTEMPTS = 4
#: Backoff before attempt 2, 3 and 4.
BACKOFF_SECONDS = (5, 15, 45)


def is_transient(error: BaseException) -> bool:
    """Whether a failure is worth retrying.

    Client errors are not: a 404 stays a 404, and reporting a wrong URL straight
    away beats discovering it after two minutes of backing off.  Request timeouts
    (408) and rate limits (429) are the exceptions.  Everything else -- TLS
    handshake timeouts, connection resets, 5xx, a truncated body that fails to
    parse -- is a network blip until proven otherwise.
    """
    if isinstance(error, urllib.error.HTTPError):
        return error.code >= 500 or error.code in (408, 429)
    return True


def with_retry(what: str, action):
    """Run `action`, retrying transient failures with a growing backoff.

    Runners intermittently time out the TLS handshake to these CDNs (the same
    class of failure that hit the scoop and chocolatey taps on 2026-11-21:
    `_ssl.c:1063: The handshake operation timed out`).  A single blip used to
    fail the whole run even though an immediate retry succeeds, so every network
    request goes through here.  `SystemExit` from fail() is not an Exception and
    therefore still ends the run immediately.
    """
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return action()
        except Exception as error:  # noqa: BLE001 -- classified by is_transient()
            if attempt == MAX_ATTEMPTS or not is_transient(error):
                raise
            delay = BACKOFF_SECONDS[attempt - 1]
            warn(
                f"{what}: {type(error).__name__}: {error} "
                f"(attempt {attempt}/{MAX_ATTEMPTS}); retrying in {delay}s"
            )
            time.sleep(delay)


def fetch_json(url: str) -> dict:
    def attempt() -> dict:
        request = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.load(response)

    return with_retry(f"GET {url}", attempt)


def fetch_text(url: str) -> str:
    def attempt() -> str:
        request = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read().decode("utf-8", "replace")

    return with_retry(f"GET {url}", attempt)


def _probe_once(url: str) -> int:
    """One probe; return Content-Length, or 0 when the size is not reported.

    HEAD keeps the daily run cheap, but not every CDN answers it, so 405/501
    falls back to a one-byte ranged GET.
    """
    try:
        request = urllib.request.Request(url, headers=UA, method="HEAD")
        with urllib.request.urlopen(request, timeout=120) as response:
            return int(response.headers.get("Content-Length") or 0)
    except urllib.error.HTTPError as error:
        if error.code not in (405, 501):
            raise

    request = urllib.request.Request(url, headers={**UA, "Range": "bytes=0-0"})
    with urllib.request.urlopen(request, timeout=120) as response:
        response.read(1)
    return 0


def probe_artifact(url: str, what: str) -> int:
    """Require url to be downloadable; return its Content-Length (0 if unstated)."""
    try:
        return with_retry(f"HEAD {url}", lambda: _probe_once(url))
    except urllib.error.HTTPError as error:
        fail(f"{what}: {url} answered HTTP {error.code}; refusing to bump")
    except urllib.error.URLError as error:
        fail(f"{what}: cannot reach {url}: {error.reason}")
    raise AssertionError("unreachable")


def sha256_stream(stream) -> str:
    digest = hashlib.sha256()
    while chunk := stream.read(1 << 20):
        digest.update(chunk)
    return digest.hexdigest()


def download(url: str, dest: Path) -> tuple[str, int]:
    """Download url to dest; return (sha256 hex, byte count)."""

    def attempt() -> tuple[str, int]:
        request = urllib.request.Request(url, headers=UA)
        digest = hashlib.sha256()
        size = 0
        # "wb" truncates, so a retry after a half-written body starts clean.
        with urllib.request.urlopen(request, timeout=900) as response, dest.open("wb") as handle:
            while chunk := response.read(1 << 20):
                handle.write(chunk)
                digest.update(chunk)
                size += len(chunk)
        return digest.hexdigest(), size

    return with_retry(f"GET {url}", attempt)


def sha256_tar_member(archive: Path, member: str) -> str:
    with tarfile.open(archive, "r:gz") as tar:
        stream = tar.extractfile(member)
        if stream is None:
            fail(f"{archive.name}: member {member!r} not found")
        with stream:
            return sha256_stream(stream)


def manifest_fragment(filename: str, version: str) -> str:
    """The text a manifest must contain to name this artifact, version templated.

    Used both to prove the cask/formula already points at the file upstream
    publishes, and to bind each digest to that statement.
    """
    return urllib.parse.quote(filename.replace(version, "#{version}"), safe="#{}")


def validate_ruby(path: Path) -> None:
    ruby = shutil.which("ruby")
    if ruby is None:
        warn(f"{path.name}: ruby not on PATH, skipped the syntax check")
        return
    result = subprocess.run([ruby, "-c", str(path)], capture_output=True, text=True)
    if result.returncode != 0:
        fail(f"{path.name}: ruby -c failed\n{result.stdout}{result.stderr}")
    log(f"  {path.name}: ruby -c OK")


def version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version))


def assert_not_a_downgrade(current: str, latest: str, what: str) -> None:
    """Refuse to move backwards if upstream appears to have rolled a release back.

    A downgrade is occasionally the right call after a retracted release, but it
    should be a deliberate edit rather than something a nightly job commits.
    """
    before, after = version_tuple(current), version_tuple(latest)
    if not before or not after:
        warn(f"{what}: cannot compare {current!r} with {latest!r} numerically")
        return
    for old, new in zip_longest(before, after, fillvalue=0):
        if old != new:
            if new < old:
                fail(
                    f"{what}: upstream reports {latest} which is older than the committed "
                    f"{current}; refusing to downgrade. Edit the file by hand if this is intended."
                )
            return


def read_declared_version(text: str, what: str) -> str:
    match = re.search(VERSION_RE, text)
    if match is None:
        fail(f"{what}: no `version \"...\"` line found")
    return match.group(2)


def rewrite(text: str, version: str, artifacts: list[tuple[str, str]], what: str) -> str:
    """Replace the version literal, and bind each digest to the artifact it belongs to.

    Digests are attached by proximity to the `url` line that names the same file,
    never by the order the platform blocks happen to appear in.  Assigning them
    positionally would silently swap the architectures if the blocks were ever
    reordered -- a cask that installs and then fails the checksum for the wrong CPU.
    """
    updated, count = re.subn(VERSION_RE, lambda m: f'{m.group(1)}"{version}"', text)
    if count != 1:
        fail(f"{what}: expected exactly 1 version line, found {count}")

    lines = updated.splitlines(keepends=True)
    url_indexes = [i for i, line in enumerate(lines) if URL_LINE_RE.match(line)]
    hash_indexes = [i for i, line in enumerate(lines) if HASH_LINE_RE.match(line)]
    if len(hash_indexes) != len(artifacts):
        fail(f"{what}: found {len(hash_indexes)} sha256 lines for {len(artifacts)} artifacts")

    assigned: dict[int, str] = {}
    for fragment, digest in artifacts:
        naming = [i for i, line in enumerate(lines) if fragment in line]
        if len(naming) != 1:
            fail(f"{what}: expected exactly 1 line naming {fragment!r}, found {len(naming)}")
        fragment_line = naming[0]

        # A cask may split the url over continuation lines, so anchor on the nearest
        # preceding `url` statement rather than on the fragment's own line.
        anchors = [i for i in url_indexes if i <= fragment_line]
        if not anchors:
            fail(f"{what}: {fragment!r} is not inside a url statement")
        anchor = anchors[-1]

        best: tuple[int, int] | None = None
        for index in hash_indexes:
            if index in assigned:
                continue
            low, high = sorted((anchor, index))
            if any(low < other < high for other in url_indexes):
                continue  # that hash belongs to a different url statement
            distance = abs(anchor - index)
            if best is None or distance < best[0]:
                best = (distance, index)
        if best is None:
            fail(f"{what}: no sha256 line could be bound to {fragment!r}")

        line = lines[best[1]]
        updated_line, count = re.subn(r'"[0-9a-f]{64}"', f'"{digest}"', line, count=1)
        if count != 1:
            fail(f"{what}: could not replace the sha256 literal for {fragment!r}")
        lines[best[1]] = updated_line
        assigned[best[1]] = digest

    if len(assigned) != len(hash_indexes):
        fail(f"{what}: {len(hash_indexes) - len(assigned)} sha256 line(s) were left unassigned")

    result = "".join(lines)

    # Re-derive the binding from the rewritten text and require it to agree, so a
    # digest can never land next to the wrong artifact unnoticed.
    verify_bindings(result, artifacts, what)
    if result.count(f'version "{version}"') != 1:
        fail(f"{what}: rewritten file does not declare exactly one version {version}")
    return result


def verify_bindings(text: str, artifacts: list[tuple[str, str]], what: str) -> None:
    lines = text.splitlines()
    url_indexes = [i for i, line in enumerate(lines) if URL_LINE_RE.match(line)]
    for fragment, digest in artifacts:
        naming = [i for i, line in enumerate(lines) if fragment in line]
        if len(naming) != 1:
            fail(f"{what}: expected exactly 1 line naming {fragment!r} after rewrite")
        anchors = [i for i in url_indexes if i <= naming[0]]
        if not anchors:
            fail(f"{what}: {fragment!r} lost its url statement")
        anchor = anchors[-1]
        candidates = [i for i, line in enumerate(lines) if HASH_LINE_RE.match(line)]
        bound = [
            lines[i]
            for i in candidates
            if not any(sorted((anchor, i))[0] < other < sorted((anchor, i))[1] for other in url_indexes)
        ]
        if not any(digest in line for line in bound):
            fail(f"{what}: {digest} is not bound to {fragment!r} after rewrite")


def validate_no_leftovers(updated: str, previous: str, old_hashes: list[str], what: str) -> None:
    if f'version "{previous}"' in updated:
        fail(f"{what}: old version {previous} still present after rewrite")
    for value in old_hashes:
        if value in updated:
            fail(f"{what}: old sha256 {value} still present after rewrite")


# --------------------------------------------------------------------------- #
# tokscos-work  (Cask, macOS)
#
# metadata: files.<platform>.name / .sha256 / .size, where .sha256 is the hash of
# the downloadable zip itself.
# --------------------------------------------------------------------------- #
def bump_work() -> str | None:
    meta = fetch_json(WORK_META_URL)
    latest = meta["version"]
    text = WORK_FILE.read_text(encoding="utf-8")
    current = read_declared_version(text, "tokcos-work")

    if current == latest:
        log(f"tokcos-work: already at {latest}")
        return None

    log(f"tokcos-work: {current} -> {latest}")
    assert_not_a_downgrade(current, latest, "tokcos-work")
    artifacts: list[tuple[str, str]] = []
    old_hashes = re.findall(r'sha256 "([0-9a-f]{64})"', text)

    with tempfile.TemporaryDirectory() as workdir:
        for platform in ("darwin-arm64", "darwin-x64"):
            info = meta["files"][platform]
            name = info["name"]  # e.g. "1.2.4/Tokcos Work-1.2.4-arm64-mac.zip"
            filename = name.split("/", 1)[-1]
            url = f"{WORK_COS}/tokcos-gui/release/" + urllib.parse.quote(name, safe="/")

            # The cask must reference the very file upstream published.  Compare its
            # `#{version}` template against the metadata name so a rename upstream
            # fails here instead of silently producing a cask pointing at a 404.
            fragment = manifest_fragment(filename, latest)
            if fragment not in text:
                fail(
                    f"tokcos-work {platform}: Cask does not reference {fragment!r}; "
                    "upstream renamed the artifact, update Casks/tokcos-work.rb by hand"
                )

            real, size = download(url, Path(workdir) / filename)
            if real != info["sha256"]:
                warn(
                    f"tokcos-work {platform}: upstream sha256 {info['sha256']} != artifact "
                    f"{real}; using the artifact value"
                )
            if "size" in info and size != info["size"]:
                warn(f"tokcos-work {platform}: upstream size {info['size']} != artifact {size}")
            log(f"  {platform}: {real} ({size} bytes)")
            artifacts.append((fragment, real))

    updated = rewrite(text, latest, artifacts, "tokcos-work")
    validate_no_leftovers(updated, current, old_hashes, "tokcos-work")
    WORK_FILE.write_text(updated, encoding="utf-8")
    validate_ruby(WORK_FILE)
    return latest


# --------------------------------------------------------------------------- #
# tokscos-cli  (Formula, macOS)
#
# metadata: platforms.<platform>.sha256 (hash of the *unpacked* binary),
#           platforms.<platform>.archive (hash of the downloadable tarball),
#           platforms.<platform>.size    (tarball size).
# The Formula needs the tarball hash, i.e. `.archive`, never `.sha256`.
# --------------------------------------------------------------------------- #
def bump_cli() -> str | None:
    meta = fetch_json(CLI_META_URL)
    latest = meta["version"]
    text = CLI_FILE.read_text(encoding="utf-8")
    current = read_declared_version(text, "tokcos-cli")

    if current == latest:
        log(f"tokcos-cli: already at {latest}")
        return None

    log(f"tokcos-cli: {current} -> {latest}")
    assert_not_a_downgrade(current, latest, "tokcos-cli")
    artifacts: list[tuple[str, str]] = []
    old_hashes = re.findall(r'sha256 "([0-9a-f]{64})"', text)

    for platform in ("darwin-arm64", "darwin-x64"):
        info = meta["platforms"][platform]
        filename = f"tokcos-cli-{platform}.tar.gz"
        fragment = manifest_fragment(filename, latest)
        if fragment not in text:
            fail(f"tokcos-cli {platform}: Formula does not reference {filename}")
        url = f"{COS}/tokcos-cli/release/{latest}/{filename}"

        with tempfile.TemporaryDirectory() as workdir:
            archive = Path(workdir) / filename
            real, size = download(url, archive)

            inner = sha256_tar_member(archive, f"{platform}/tokcos-cli")
            if inner != info["sha256"]:
                fail(
                    f"tokcos-cli {platform}: unpacked binary hashes to {inner} but upstream "
                    f"declares {info['sha256']}; the artifact is not the declared build, refusing to bump"
                )

            if real != info["archive"]:
                warn(
                    f"tokcos-cli {platform}: upstream archive {info['archive']} != artifact "
                    f"{real}; using the artifact value"
                )
            if size != info["size"]:
                warn(f"tokcos-cli {platform}: upstream size {info['size']} != artifact {size}")
            log(f"  {platform}: archive {real} ({size} bytes), binary {inner} verified")

        artifacts.append((fragment, real))

    updated = rewrite(text, latest, artifacts, "tokcos-cli")
    validate_no_leftovers(updated, current, old_hashes, "tokcos-cli")
    CLI_FILE.write_text(updated, encoding="utf-8")
    validate_ruby(CLI_FILE)
    return latest


def bump_unchecked_cask(
    path: Path, latest: str, urls: list[str], what: str
) -> str | None:
    """Move the version of a cask that ships `sha256 :no_check`.

    Only the version literal changes.  A cask that has grown a real checksum is
    refused: bumping its version without re-hashing the artifact would publish a
    package that fails its own integrity check.
    """
    text = path.read_text(encoding="utf-8")
    current = read_declared_version(text, what)

    if current == latest:
        log(f"{what}: already at {latest}")
        return None

    log(f"{what}: {current} -> {latest}")
    assert_not_a_downgrade(current, latest, what)

    if "sha256 :no_check" not in text:
        fail(
            f"{what}: this cask now declares a real sha256; bumping the version without "
            "re-hashing the new artifact would ship a package that fails its own check. "
            "Update it by hand and recompute the sha256"
        )

    for url in urls:
        size = probe_artifact(url, what)
        detail = f"{size} bytes" if size else "size not reported"
        log(f"  {url.split('/')[-1]}: reachable ({detail})")

    updated, count = re.subn(VERSION_RE, lambda m: f'{m.group(1)}"{latest}"', text)
    if count != 1:
        fail(f"{what}: expected exactly 1 version line, found {count}")

    validate_no_leftovers(updated, current, [], what)
    path.write_text(updated, encoding="utf-8")
    validate_ruby(path)
    return latest


def check_template(text: str, fragments: list[str], what: str) -> None:
    """Fail when the cask stopped naming the artifact upstream now publishes."""
    for fragment in fragments:
        if fragment not in text:
            fail(
                f"{what}: Cask does not reference {fragment!r}; upstream renamed the "
                f"artifact, update {what} by hand"
            )


# --------------------------------------------------------------------------- #
# locmodel  (Cask, macOS)
#
# The official changelog links the current universal DMG via dl.locmodel.com.
# Use that exact URL as both the version source and the artifact availability
# check; the old homepage JSON-LD and locmodel.com artifact path are no longer
# present after the download site redesign.
# --------------------------------------------------------------------------- #
def bump_locmodel() -> str | None:
    page = fetch_text(LOCMODEL_PAGE)
    artifacts = re.findall(
        r"https://dl\.locmodel\.com/(LocModel_(\d+(?:\.\d+)+)_universal\.dmg)",
        page,
        flags=re.IGNORECASE,
    )
    if not artifacts:
        fail("locmodel: changelog no longer links an official universal macOS DMG")

    filename, latest = artifacts[0]
    url = f"https://dl.locmodel.com/{filename}"

    text = LOCMODEL_FILE.read_text(encoding="utf-8")
    check_template(text, ["LocModel_#{version}_universal.dmg"], "locmodel")
    if 'url "https://dl.locmodel.com/LocModel_#{version}_universal.dmg"' not in text:
        fail("locmodel: Cask URL does not use the official dl.locmodel.com download host")
    return bump_unchecked_cask(LOCMODEL_FILE, latest, [url], "locmodel")


# --------------------------------------------------------------------------- #
# zditor  (Cask, macOS)
#
# The Tauri updater feed lists the release version plus the exact artifact URL
# for every platform, so the CDN path is taken from upstream instead of guesswork.
# --------------------------------------------------------------------------- #
def bump_zditor() -> str | None:
    meta = fetch_json(ZDITOR_FEED)
    latest = meta["version"]
    urls: list[str] = []

    for arch, key in (("aarch64", "darwin-aarch64-dmg"), ("x64", "darwin-x86_64-dmg")):
        url = meta.get("platforms", {}).get(key, {}).get("url")
        if not url:
            fail(f"zditor: release feed has no {key} artifact for {latest}")
        filename = f"zditor_{latest}_{arch}.dmg"
        if not url.endswith(filename):
            fail(f"zditor: {key} points at {url}, expected it to end with {filename}")
        urls.append(url)

    text = ZDITOR_FILE.read_text(encoding="utf-8")
    check_template(
        text,
        ["zditor_#{version}_aarch64.dmg", "zditor_#{version}_x64.dmg"],
        "zditor",
    )
    return bump_unchecked_cask(ZDITOR_FILE, latest, urls, "zditor")


# h3-ncnn-vulkan  (Formula, macOS universal CLI)
#
# Releases are date-tagged. The latest GitHub release API provides the tag and
# exact macOS ZIP URL. Hash the official asset locally and validate its layout
# before updating the Formula.
# --------------------------------------------------------------------------- #
def bump_h3_ncnn_vulkan() -> str | None:
    release = fetch_json(H3_RELEASE_API)
    latest = release.get("tag_name", "")
    if not re.fullmatch(r"\d{8}", latest):
        fail(f"h3-ncnn-vulkan: unexpected release tag {latest!r}; expected YYYYMMDD")

    filename = f"h3-ncnn-vulkan-{latest}-macos.zip"
    assets = [asset for asset in release.get("assets", []) if asset.get("name") == filename]
    if len(assets) != 1:
        fail(f"h3-ncnn-vulkan: release {latest} must have exactly one {filename} asset")
    url = assets[0].get("browser_download_url", "")
    expected_url = f"https://github.com/nihui/h3-ncnn-vulkan/releases/download/{latest}/{filename}"
    if url != expected_url:
        fail(f"h3-ncnn-vulkan: GitHub API returned unexpected macOS asset URL {url!r}")

    text = H3_FILE.read_text(encoding="utf-8")
    current = read_declared_version(text, "h3-ncnn-vulkan")
    if current == latest:
        log(f"h3-ncnn-vulkan: already at {latest}")
        return None

    log(f"h3-ncnn-vulkan: {current} -> {latest}")
    assert_not_a_downgrade(current, latest, "h3-ncnn-vulkan")

    with tempfile.TemporaryDirectory() as workdir:
        archive = Path(workdir) / filename
        digest, size = download(url, archive)
        with zipfile.ZipFile(archive) as package:
            names = set(package.namelist())
        reported_size = assets[0].get("size")
        if reported_size is not None and reported_size != size:
            fail(
                f"h3-ncnn-vulkan: GitHub reports {reported_size} bytes for {filename}, "
                f"but downloaded {size} bytes"
            )
        root = f"h3-ncnn-vulkan-{latest}-macos/"
        required = {
            f"{root}h3-ncnn-vulkan",
            f"{root}share/doc/h3-ncnn-vulkan/README.md",
            f"{root}share/doc/h3-ncnn-vulkan/LICENSE",
        }
        missing = required - names
        if missing:
            fail(f"h3-ncnn-vulkan: {filename} is missing expected layout entries: {sorted(missing)}")
        license_prefix = f"{root}share/licenses/h3-ncnn-vulkan/"
        if not any(name.startswith(license_prefix) and not name.endswith("/") for name in names):
            fail(f"h3-ncnn-vulkan: {filename} contains no third-party license files")
        log(f"  {filename}: sha256 {digest} ({size} bytes), archive layout verified")

    published_digest = assets[0].get("digest")
    if published_digest and published_digest != f"sha256:{digest}":
        fail(
            f"h3-ncnn-vulkan: GitHub reports {published_digest} for {filename}, "
            f"but downloaded asset hashes to sha256:{digest}"
        )

    expected_url_line = (
        'url "https://github.com/nihui/h3-ncnn-vulkan/releases/download/#{version}/'
        'h3-ncnn-vulkan-#{version}-macos.zip"'
    )
    if expected_url_line not in text:
        fail("h3-ncnn-vulkan: Formula URL template changed; review it before bumping")

    updated, count = re.subn(VERSION_RE, lambda match: f'{match.group(1)}"{latest}"', text)
    if count != 1:
        fail(f"h3-ncnn-vulkan: expected exactly 1 version line, found {count}")
    updated, count = re.subn(
        r'(?m)^(\s*sha256 )"[0-9a-f]{64}"',
        lambda match: f'{match.group(1)}"{digest}"',
        updated,
    )
    if count != 1:
        fail(f"h3-ncnn-vulkan: expected exactly 1 sha256 line, found {count}")

    validate_no_leftovers(updated, current, [], "h3-ncnn-vulkan")
    H3_FILE.write_text(updated, encoding="utf-8")
    validate_ruby(H3_FILE)
    return latest



def main() -> int:
    work = bump_work()
    cli = bump_cli()
    locmodel = bump_locmodel()
    zditor = bump_zditor()
    h3 = bump_h3_ncnn_vulkan()

    set_output("work_changed", "true" if work else "false")
    set_output("work_version", work or "")
    set_output("cli_changed", "true" if cli else "false")
    set_output("cli_version", cli or "")
    set_output("locmodel_changed", "true" if locmodel else "false")
    set_output("locmodel_version", locmodel or "")
    set_output("zditor_changed", "true" if zditor else "false")
    set_output("zditor_version", zditor or "")
    set_output("h3_changed", "true" if h3 else "false")
    set_output("h3_version", h3 or "")
    set_output("changed", "true" if (work or cli or locmodel or zditor or h3) else "false")

    if not any((work, cli, locmodel, zditor, h3)):
        log("All Homebrew packages are already up to date.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
