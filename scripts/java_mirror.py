#!/usr/bin/env python3
"""Mirrors Eclipse Temurin JDKs from Adoptium's GitHub releases, unchanged,
so Short Leash can install Java from its own server.

Usage:
  python3 scripts/java_mirror.py mirror <release> <out> [--platforms P,P]
  python3 scripts/java_mirror.py assets <out> <assets>
  python3 scripts/java_mirror.py pending <released tags file> [--also <release>]
  python3 scripts/java_mirror.py latest
  python3 scripts/java_mirror.py missing <assets> <release.json>

`mirror` reads a release (by Adoptium's name, jdk-21.0.13.1+2) from
Adoptium's API, then downloads the JDK archive for each platform in
java.env, and the release's sources tarball, from
github.com/adoptium/temurin<feature>-binaries, each with the .sha256.txt and
.sig beside it. Every file must match the SHA-256 the API lists and the one
in its .sha256.txt, and carry a good signature from Adoptium's key
(scripts/adoptium-key.asc, by the fingerprint pinned in java.env, with gpgv;
there is no way to skip it). It writes:

  <out>/<feature>/<file>                 the archive, byte for byte
  <out>/<feature>/<file>.sha256.txt      Adoptium's checksum file
  <out>/<feature>/<file>.sig             Adoptium's signature
  <out>/java-<version>.json              every file's path, SHA-256, size,
                                         kind and platform

`assets` links every file the indexes list into one flat folder for
`gh release create` (the file names are unique in a release).

`pending` prints, one per line, the release tags (java-<version>) java.env
(and each --also, the newest releases) asks for that aren't in the file of
tags given.

`latest` prints, for each feature version in java.env, the newest release
Adoptium's API lists, once it has a JDK for every platform in java.env; a
feature whose platforms differ prints nothing until they agree, so a release
is never mirrored without one of them.

`missing` prints the files in <assets> that the release described by
<release.json> (`gh api` of a release, `{}` when there is none) doesn't hold
yet, and stops when one it holds has another SHA-256: a release's files
never change once they're released.

Nothing here builds anything: a release is Adoptium's files exactly, so a
JDK installed from it is the one Adoptium publishes.
"""

import argparse
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
# The helpers the Rust mirror already has: reading the .env, a gpgv
# keyring, gpgv's verdict, downloads checked by SHA-256, .sha256 files, and
# which files a release still lacks.
from rust_mirror import dearmor, fetch, list_of, missing, published_sha, read_env, sha256, valid_signer  # noqa: E402

API = "https://api.adoptium.net"
GITHUB = "https://github.com/adoptium"
RELEASE = re.compile(r"jdk-(?P<feature>[1-9][0-9]*)(?:\.[0-9]+)*\+[0-9]+")


def check_release(name: str) -> str:
    """A Temurin release's name, refused unless it's Adoptium's jdk-<version>+<build>.

    >>> check_release("jdk-21.0.13.1+2"), check_release("jdk-25+36"), check_release("jdk-17.0.9+9")
    ('jdk-21.0.13.1+2', 'jdk-25+36', 'jdk-17.0.9+9')
    >>> check_release("21.0.13+11")
    Traceback (most recent call last):
    ...
    SystemExit: Not a Temurin release: 21.0.13+11
    >>> check_release("jdk-21.0.13-ea+1")
    Traceback (most recent call last):
    ...
    SystemExit: Not a Temurin release: jdk-21.0.13-ea+1
    """
    if not RELEASE.fullmatch(name):
        raise SystemExit(f"Not a Temurin release: {name}")
    return name


def feature(name: str) -> str:
    """A release's feature version.

    >>> feature("jdk-21.0.13.1+2"), feature("jdk-25+36")
    ('21', '25')
    """
    return RELEASE.fullmatch(check_release(name))["feature"]


def version_of(name: str) -> str:
    """The version a release's tag and index carry: its name without "jdk-".

    >>> version_of("jdk-21.0.13.1+2")
    '21.0.13.1+2'
    """
    return check_release(name).removeprefix("jdk-")


def order(name: str) -> tuple:
    """How releases sort: by version, padded to five numbers, then build, so
    21.0.13.1+2 (a respin) is newer than 21.0.13+11 and 21.0.13 than 21.0.9.

    >>> sorted(["jdk-21.0.9+10", "jdk-21.0.13+11", "jdk-21.0.13.1+2", "jdk-21+35"], key=order)
    ['jdk-21+35', 'jdk-21.0.9+10', 'jdk-21.0.13+11', 'jdk-21.0.13.1+2']
    """
    numbers, _, build = version_of(name).partition("+")
    parts = [int(p) for p in numbers.split(".")]
    return tuple(parts + [0] * (5 - len(parts))) + (int(build),)


def asset_url(release: str, name: str) -> str:
    """Where a release's file is on GitHub, the address Adoptium's API must
    give for it.

    >>> asset_url("jdk-21.0.13.1+2", "OpenJDK21U-jdk_aarch64_mac_hotspot_21.0.13.1_2.tar.gz")
    'https://github.com/adoptium/temurin21-binaries/releases/download/jdk-21.0.13.1%2B2/OpenJDK21U-jdk_aarch64_mac_hotspot_21.0.13.1_2.tar.gz'
    >>> asset_url("jdk-21.0.13.1+2", "OpenJDK17U-jdk_aarch64_mac_hotspot_17.0.21.1_2.tar.gz")
    Traceback (most recent call last):
    ...
    SystemExit: Not a Temurin 21 archive's name: OpenJDK17U-jdk_aarch64_mac_hotspot_17.0.21.1_2.tar.gz
    """
    if not re.fullmatch(rf"OpenJDK{feature(release)}U-[A-Za-z0-9][A-Za-z0-9._-]*\.(tar\.gz|zip)", name):
        raise SystemExit(f"Not a Temurin {feature(release)} archive's name: {name}")
    tag = urllib.parse.quote(release, safe="")
    return f"{GITHUB}/temurin{feature(release)}-binaries/releases/download/{tag}/{name}"


def platform(name: str) -> tuple:
    """(os, architecture) from java.env's <os>-<architecture>.

    >>> platform("mac-aarch64"), platform("windows-x64")
    (('mac', 'aarch64'), ('windows', 'x64'))
    """
    os_name, _, arch = name.partition("-")
    if os_name not in ("mac", "windows", "linux") or arch not in ("aarch64", "x64"):
        raise SystemExit(f"Not a platform Adoptium publishes: {name}")
    return os_name, arch


def package(binary: dict, release: str) -> dict:
    """A binary's package, checked: its link, checksum and signature are
    where this release's files are on GitHub, and its checksum is a SHA-256.

    >>> name = "OpenJDK21U-jdk_aarch64_mac_hotspot_21.0.13.1_2.tar.gz"
    >>> url = asset_url("jdk-21.0.13.1+2", name)
    >>> p = {"name": name, "link": url, "checksum": "a" * 64, "checksum_link": url + ".sha256.txt",
    ...      "signature_link": url + ".sig", "size": 3}
    >>> package({"package": p}, "jdk-21.0.13.1+2")["size"]
    3
    >>> package({"package": {**p, "link": "https://example.com/" + name}}, "jdk-21.0.13.1+2")
    Traceback (most recent call last):
    ...
    SystemExit: OpenJDK21U-jdk_aarch64_mac_hotspot_21.0.13.1_2.tar.gz: Adoptium lists it at https://example.com/OpenJDK21U-jdk_aarch64_mac_hotspot_21.0.13.1_2.tar.gz, not jdk-21.0.13.1+2's GitHub release
    >>> package({"package": {**p, "signature_link": None}}, "jdk-21.0.13.1+2")
    Traceback (most recent call last):
    ...
    SystemExit: OpenJDK21U-jdk_aarch64_mac_hotspot_21.0.13.1_2.tar.gz: Adoptium lists no signature at its GitHub release
    >>> package({"package": {**p, "checksum": "abc"}}, "jdk-21.0.13.1+2")
    Traceback (most recent call last):
    ...
    SystemExit: OpenJDK21U-jdk_aarch64_mac_hotspot_21.0.13.1_2.tar.gz: 'abc' isn't a SHA-256
    """
    p = binary.get("package") or {}
    name = p.get("name") or ""
    url = asset_url(release, name)
    if p.get("link") != url:
        raise SystemExit(f"{name}: Adoptium lists it at {p.get('link')}, not {release}'s GitHub release")
    if p.get("checksum_link") != url + ".sha256.txt":
        raise SystemExit(f"{name}: Adoptium lists no .sha256.txt at its GitHub release")
    if p.get("signature_link") != url + ".sig":
        raise SystemExit(f"{name}: Adoptium lists no signature at its GitHub release")
    if not re.fullmatch(r"[0-9a-f]{64}", str(p.get("checksum"))):
        raise SystemExit(f"{name}: {p.get('checksum')!r} isn't a SHA-256")
    return p


def files_of(answer: dict, release: str, platforms: list) -> list:
    """(kind, os, arch, package) for each file to mirror: the JDK archive
    (hotspot, not an installer) for each platform, then the sources tarball.
    Refuses an answer for another release or vendor, one that isn't a GA
    release, a platform with no JDK or with two, and a release without
    sources.

    >>> def p(name):
    ...     url = asset_url("jdk-21.0.13.1+2", name)
    ...     return {"name": name, "link": url, "checksum": "a" * 64, "checksum_link": url + ".sha256.txt", "signature_link": url + ".sig", "size": 1}
    >>> mac = {"os": "mac", "architecture": "aarch64", "image_type": "jdk", "jvm_impl": "hotspot",
    ...        "package": p("OpenJDK21U-jdk_aarch64_mac_hotspot_21.0.13.1_2.tar.gz")}
    >>> jre = {**mac, "image_type": "jre", "package": p("OpenJDK21U-jre_aarch64_mac_hotspot_21.0.13.1_2.tar.gz")}
    >>> src = {"os": "linux", "architecture": "x64", "image_type": "sources", "jvm_impl": "hotspot",
    ...        "package": p("OpenJDK21U-jdk-sources_21.0.13.1_2.tar.gz")}
    >>> answer = {"release_name": "jdk-21.0.13.1+2", "vendor": "eclipse", "release_type": "ga", "binaries": [jre, mac, src]}
    >>> [(k, o, a, f["name"]) for k, o, a, f in files_of(answer, "jdk-21.0.13.1+2", ["mac-aarch64"])]
    [('jdk', 'mac', 'aarch64', 'OpenJDK21U-jdk_aarch64_mac_hotspot_21.0.13.1_2.tar.gz'), ('sources', 'any', 'any', 'OpenJDK21U-jdk-sources_21.0.13.1_2.tar.gz')]
    >>> files_of(answer, "jdk-21.0.13.1+2", ["mac-x64"])
    Traceback (most recent call last):
    ...
    SystemExit: jdk-21.0.13.1+2 has no JDK for mac-x64
    >>> files_of({**answer, "binaries": [mac]}, "jdk-21.0.13.1+2", ["mac-aarch64"])
    Traceback (most recent call last):
    ...
    SystemExit: jdk-21.0.13.1+2 has no sources tarball
    >>> files_of({**answer, "release_type": "ea"}, "jdk-21.0.13.1+2", ["mac-aarch64"])
    Traceback (most recent call last):
    ...
    SystemExit: Adoptium's answer is for eclipse's ea release jdk-21.0.13.1+2, not the GA release jdk-21.0.13.1+2
    """
    if (answer.get("release_name"), answer.get("vendor"), answer.get("release_type")) != (release, "eclipse", "ga"):
        raise SystemExit(
            f"Adoptium's answer is for {answer.get('vendor')}'s {answer.get('release_type')} release "
            f"{answer.get('release_name')}, not the GA release {release}"
        )
    binaries = answer.get("binaries") or []
    out = []
    for wanted in platforms:
        os_name, arch = platform(wanted)
        jdks = [
            b
            for b in binaries
            if (b.get("os"), b.get("architecture"), b.get("image_type"), b.get("jvm_impl")) == (os_name, arch, "jdk", "hotspot")
        ]
        if len(jdks) != 1:
            raise SystemExit(f"{release} has {'no' if not jdks else 'more than one'} JDK for {wanted}")
        out.append(("jdk", os_name, arch, package(jdks[0], release)))
    sources = {b["package"]["name"]: b for b in binaries if b.get("image_type") == "sources" and b.get("package")}
    if len(sources) != 1:
        raise SystemExit(f"{release} has {'no' if not sources else 'more than one'} sources tarball")
    out.append(("sources", "any", "any", package(next(iter(sources.values())), release)))
    return out


# A .sha256.txt is one line and a .sig a few hundred bytes; anything
# bigger isn't one.
SMALL = 64 * 1024


def small(path: pathlib.Path) -> None:
    """Stops when a checksum or signature file is over 64 KB, and removes it.

    >>> import tempfile
    >>> p = pathlib.Path(tempfile.mkdtemp()) / "x.sig"
    >>> _ = p.write_bytes(b"s" * 310); small(p)
    >>> _ = p.write_bytes(b"s" * (SMALL + 1)); small(p)
    Traceback (most recent call last):
    ...
    SystemExit: x.sig is 65537 bytes, too big for a checksum or signature
    >>> p.exists()
    False
    """
    size = path.stat().st_size
    if size > SMALL:
        path.unlink()
        raise SystemExit(f"{path.name} is {size} bytes, too big for a checksum or signature")


def verify_signature(data: pathlib.Path, signature: pathlib.Path, fingerprint: str) -> None:
    """Stops unless gpgv finds a good signature on `data` by Adoptium's key."""
    gpgv = shutil.which("gpgv")
    if not gpgv:
        raise SystemExit("gpgv isn't installed, so Adoptium's signatures can't be checked. Install GnuPG and try again.")
    with tempfile.TemporaryDirectory() as tmp:
        keyring = pathlib.Path(tmp) / "adoptium.gpg"
        keyring.write_bytes(dearmor((HERE / "adoptium-key.asc").read_text()))
        run = subprocess.run(
            [gpgv, "--status-fd", "1", "--keyring", str(keyring), str(signature), str(data)],
            capture_output=True,
            text=True,
            env={**os.environ, "GNUPGHOME": tmp},
        )
    signer = valid_signer(run.stdout)
    if run.returncode != 0 or signer != fingerprint.upper():
        raise SystemExit(
            f"{data.name}: no good signature from Adoptium's key {fingerprint} ({run.stderr.strip() or run.stdout.strip()})"
        )


def api(path: str):
    with tempfile.TemporaryDirectory() as tmp:
        dest = pathlib.Path(tmp) / "answer.json"
        fetch(f"{API}{path}", dest)
        return json.loads(dest.read_text())


def mirror(release: str, out: pathlib.Path, platforms: list, env: dict) -> dict:
    release = check_release(release)
    answer = api(f"/v3/assets/release_name/eclipse/{urllib.parse.quote(release, safe='')}?project=jdk")
    files = []
    for kind, os_name, arch, p in files_of(answer, release, platforms):
        folder = out / feature(release)
        name = p["name"]
        print(name, file=sys.stderr)
        fetch(p["checksum_link"], folder / f"{name}.sha256.txt")
        small(folder / f"{name}.sha256.txt")
        published = published_sha((folder / f"{name}.sha256.txt").read_text(), name)
        if published != p["checksum"]:
            raise SystemExit(f"{name}: its .sha256.txt says {published}, Adoptium's API {p['checksum']}")
        fetch(p["link"], folder / name, p["checksum"])
        fetch(p["signature_link"], folder / f"{name}.sig")
        small(folder / f"{name}.sig")
        verify_signature(folder / name, folder / f"{name}.sig", env["ADOPTIUM_KEY_FINGERPRINT"])
        for suffix, what in (("", kind), (".sha256.txt", "sha256"), (".sig", "signature")):
            path = f"{feature(release)}/{name}{suffix}"
            files.append(
                {
                    "asset": f"{name}{suffix}",
                    "path": path,
                    "sha256": sha256(out / path),
                    "size": (out / path).stat().st_size,
                    "kind": what,
                    "os": os_name,
                    "arch": arch,
                }
            )
    index = {
        "name": "java",
        "release": release,
        "version": version_of(release),
        "feature": feature(release),
        "files": files,
    }
    (out / f"java-{version_of(release)}.json").write_text(json.dumps(index, indent=2) + "\n")
    return index


def assets(out: pathlib.Path, folder: pathlib.Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    seen = set()
    for index_file in sorted(out.glob("java-*.json")):
        index = json.loads(index_file.read_text())
        for f in index["files"]:
            if f["asset"] in seen:
                raise SystemExit(f"Two files would be released as {f['asset']}")
            seen.add(f["asset"])
            if sha256(out / f["path"]) != f["sha256"]:
                raise SystemExit(f"{f['path']} changed since it was checked")
            os.link(out / f["path"], folder / f["asset"])
        shutil.copy(index_file, folder / index_file.name)


def pending(env: dict, released: set, also: list = ()) -> list:
    """The release tags java.env (and `also`, the newest releases) ask for
    that aren't released.

    >>> pending({"JAVA_RELEASES": "jdk-25.0.5.1+2 jdk-21.0.13.1+2"}, {"java-21.0.13.1+2"})
    ['java-25.0.5.1+2']
    >>> pending({"JAVA_RELEASES": "jdk-21.0.13.1+2"}, {"java-21.0.13.1+2"}, ["jdk-21.0.14+7", "jdk-21.0.13.1+2"])
    ['java-21.0.14+7']
    """
    names = list(dict.fromkeys(list(also) + list_of(env["JAVA_RELEASES"], "")))
    wanted = [f"java-{version_of(n)}" for n in names]
    return [t for t in wanted if t not in released]


def newest(answer: list, wanted_feature: str, platforms: list) -> str | None:
    """The release every platform's newest JDK is from, in an answer from
    /v3/assets/latest/<feature>/hotspot, or None while they differ (or one
    is missing).

    >>> a = [{"release_name": "jdk-21.0.13.1+2", "binary": {"os": "mac", "architecture": "aarch64", "image_type": "jdk"}},
    ...      {"release_name": "jdk-21.0.13.1+2", "binary": {"os": "windows", "architecture": "x64", "image_type": "jdk"}},
    ...      {"release_name": "jdk-21.0.12.1+1", "binary": {"os": "windows", "architecture": "aarch64", "image_type": "jdk"}}]
    >>> newest(a, "21", ["mac-aarch64", "windows-x64"])
    'jdk-21.0.13.1+2'
    >>> newest(a, "21", ["mac-aarch64", "windows-aarch64"]) is None
    True
    >>> newest(a, "21", ["mac-x64"]) is None
    True
    >>> newest(a, "25", ["mac-aarch64"])
    Traceback (most recent call last):
    ...
    SystemExit: Adoptium lists jdk-21.0.13.1+2 as Java 25's newest
    """
    found = {}
    for item in answer:
        b = item.get("binary") or {}
        if b.get("image_type") != "jdk":
            continue
        found.setdefault(f"{b.get('os')}-{b.get('architecture')}", item.get("release_name"))
    names = {found.get(p) for p in platforms}
    if None in names or len(names) != 1:
        return None
    name = check_release(names.pop())
    if feature(name) != wanted_feature:
        raise SystemExit(f"Adoptium lists {name} as Java {wanted_feature}'s newest")
    return name


def latest(env: dict) -> list:
    """The newest release of each feature version that every platform has."""
    platforms = list_of(env["JAVA_PLATFORMS"], "")
    out = []
    for wanted_feature in list_of(env["JAVA_FEATURES"], ""):
        answer = api(f"/v3/assets/latest/{int(wanted_feature)}/hotspot?image_type=jdk&vendor=eclipse")
        name = newest(answer, wanted_feature, platforms)
        if name:
            out.append(name)
        else:
            print(f"Java {wanted_feature}'s newest JDKs aren't one release on every platform yet; not mirroring it today", file=sys.stderr)
    return out


def main() -> None:
    env = read_env(HERE / "java.env")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    m = sub.add_parser("mirror")
    m.add_argument("release")
    m.add_argument("out", type=pathlib.Path)
    m.add_argument("--platforms")
    a = sub.add_parser("assets")
    a.add_argument("out", type=pathlib.Path)
    a.add_argument("folder", type=pathlib.Path)
    p = sub.add_parser("pending")
    p.add_argument("released", type=pathlib.Path)
    p.add_argument("--also", action="append", default=[], help="another release to mirror (the newest)")
    sub.add_parser("latest")
    mi = sub.add_parser("missing")
    mi.add_argument("folder", type=pathlib.Path)
    mi.add_argument("release", type=pathlib.Path)
    args = parser.parse_args()
    if args.command == "mirror":
        mirror(args.release, args.out, list_of(args.platforms, env["JAVA_PLATFORMS"]), env)
    elif args.command == "assets":
        assets(args.out, args.folder)
    elif args.command == "missing":
        print("\n".join(missing(args.folder, json.loads(args.release.read_text() or "{}"))))
    elif args.command == "latest":
        print("\n".join(latest(env)))
    else:
        released = set(args.released.read_text().split())
        print("\n".join(pending(env, released, args.also)))


if __name__ == "__main__":
    main()
