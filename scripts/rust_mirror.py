#!/usr/bin/env python3
"""Mirrors Rust releases from static.rust-lang.org, unchanged, in the layout
rustup reads, so RUSTUP_DIST_SERVER can point at a copy of the output folder.

Usage:
  python3 scripts/rust_mirror.py mirror <version> <out> [--hosts T,T] [--extra-targets T,T] [--components C,C]
  python3 scripts/rust_mirror.py rustup <out> [--hosts T,T]
  python3 scripts/rust_mirror.py assets <out> <assets>
  python3 scripts/rust_mirror.py pending <released tags file>
  python3 scripts/rust_mirror.py stable
  python3 scripts/rust_mirror.py missing <assets> <release.json>

`mirror` downloads channel-rust-<version>.toml with its .sha256 and .asc,
checks the manifest against that SHA-256 and its signature against the Rust
release key (scripts/rust-key.asc, by the fingerprint pinned in rust.env,
with gpgv; there is no way to skip it), then downloads each component the
manifest lists for the hosts and targets in rust.env and checks it against
the SHA-256 the manifest lists. It writes:

  <out>/dist/channel-rust-<version>.toml (.sha256, .asc)   byte for byte
  <out>/dist/<date>/<component>-<version>-<target>.tar.xz
  <out>/rust-<version>.json                                every file's path, SHA-256 and size

`rustup` downloads rustup-init for each host at RUSTUP_VERSION, checked
against the SHA-256 pinned in rust.env (upstream's .sha256 must agree), to
<out>/rustup/archive/<version>/<host>/rustup-init[.exe], and writes
<out>/rustup-<version>.json.

`assets` links every file the indexes list into one flat folder under a name
unique in its release (the index's "asset"), for `gh release create`.

`pending` prints, one per line, the release tags (rust-<version>,
rustup-<version>) rust.env asks for that aren't in the file of tags given.

`missing` prints the files in <assets> that the release described by
<release.json> (`gh api` of a release, `{}` when there is none) doesn't
hold yet, and stops when one it holds has another SHA-256: a release's files
never change once they're released.

`stable` prints the newest stable release static.rust-lang.org lists, from
its signed channel-rust-stable.toml, so the daily run mirrors each new stable
without waiting for rust.env to name it.

Nothing here builds anything: a release is upstream's files exactly, so a
toolchain installed from it is the one rustup would install from
static.rust-lang.org.
"""

import argparse
import base64
import hashlib
import http.client
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.request

UPSTREAM = "https://static.rust-lang.org"
HERE = pathlib.Path(__file__).resolve().parent

# Components rustup installs once for every host rather than per target.
ANY_TARGET = {"rust-src"}
# Components a target that isn't a host gets.
TARGET_ONLY = {"rust-std"}


def read_env(path: pathlib.Path) -> dict:
    """KEY=value lines, ignoring comments and blank lines.

    >>> import tempfile, pathlib
    >>> p = pathlib.Path(tempfile.mkdtemp()) / "x.env"
    >>> _ = p.write_text("# note\\nA=1 2\\n\\nB=x\\n")
    >>> read_env(p)
    {'A': '1 2', 'B': 'x'}
    """
    env = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, _, value = line.partition("=")
        env[key.strip()] = value.strip()
    return env


def check_version(version: str) -> str:
    """A stable release's number, refused unless it's exactly X.Y.Z.

    >>> check_version("1.100.1")
    '1.100.1'
    >>> check_version("stable")
    Traceback (most recent call last):
    ...
    SystemExit: Not a stable release: stable
    >>> check_version("1.99")
    Traceback (most recent call last):
    ...
    SystemExit: Not a stable release: 1.99
    """
    if not re.fullmatch(r"1\.[0-9]+\.[0-9]+", version):
        raise SystemExit(f"Not a stable release: {version}")
    return version


def dist_path(url: str) -> str:
    """The path a manifest's URL has under the dist server, which is where
    rustup asks a mirror for it. Only static.rust-lang.org's own
    dist/<date>/<file> URLs are taken.

    >>> dist_path("https://static.rust-lang.org/dist/2026-11-27/rustc-1.100.1-aarch64-apple-darwin.tar.xz")
    'dist/2026-11-27/rustc-1.100.1-aarch64-apple-darwin.tar.xz'
    >>> dist_path("https://example.com/dist/2026-11-27/rustc.tar.xz")
    Traceback (most recent call last):
    ...
    SystemExit: Not a static.rust-lang.org dist URL: https://example.com/dist/2026-11-27/rustc.tar.xz
    >>> dist_path("https://static.rust-lang.org/dist/2026-11-27/../x.tar.xz")
    Traceback (most recent call last):
    ...
    SystemExit: Not a static.rust-lang.org dist URL: https://static.rust-lang.org/dist/2026-11-27/../x.tar.xz
    """
    m = re.fullmatch(
        re.escape(UPSTREAM) + r"/(dist/[0-9]{4}-[0-9]{2}-[0-9]{2}/[A-Za-z0-9][A-Za-z0-9._+-]*\.tar\.xz)", url
    )
    if not m or ".." in m.group(1):
        raise SystemExit(f"Not a static.rust-lang.org dist URL: {url}")
    return m.group(1)


def components(manifest: dict, version: str, hosts: list, extra: list, wanted: list) -> list:
    """(path under the dist server, SHA-256) for each file to mirror: each
    wanted component for every host, rust-std for the extra targets too, and
    rust-src once. Refuses a manifest for another version, and a component
    that isn't there for a target.

    >>> m = {"pkg": {
    ...   "rust": {"version": "1.100.1 (20ddd0171 2026-11-25)"},
    ...   "rustc": {"target": {"aarch64-apple-darwin": {"available": True,
    ...     "xz_url": "https://static.rust-lang.org/dist/2026-11-27/rustc-1.100.1-aarch64-apple-darwin.tar.xz", "xz_hash": "a" * 64}}},
    ...   "rust-std": {"target": {
    ...     "aarch64-apple-darwin": {"available": True,
    ...       "xz_url": "https://static.rust-lang.org/dist/2026-11-27/rust-std-1.100.1-aarch64-apple-darwin.tar.xz", "xz_hash": "b" * 64},
    ...     "wasm32-unknown-unknown": {"available": True,
    ...       "xz_url": "https://static.rust-lang.org/dist/2026-11-27/rust-std-1.100.1-wasm32-unknown-unknown.tar.xz", "xz_hash": "c" * 64}}},
    ...   "rust-src": {"target": {"*": {"available": True,
    ...     "xz_url": "https://static.rust-lang.org/dist/2026-11-27/rust-src-1.100.1.tar.xz", "xz_hash": "d" * 64}}},
    ... }}
    >>> for p, h in components(m, "1.100.1", ["aarch64-apple-darwin"], ["wasm32-unknown-unknown"], ["rustc", "rust-std", "rust-src"]):
    ...     print(p, h[:4])
    dist/2026-11-27/rustc-1.100.1-aarch64-apple-darwin.tar.xz aaaa
    dist/2026-11-27/rust-std-1.100.1-aarch64-apple-darwin.tar.xz bbbb
    dist/2026-11-27/rust-std-1.100.1-wasm32-unknown-unknown.tar.xz cccc
    dist/2026-11-27/rust-src-1.100.1.tar.xz dddd
    >>> components(m, "1.99.1", ["aarch64-apple-darwin"], [], ["rustc"])
    Traceback (most recent call last):
    ...
    SystemExit: The manifest is for Rust 1.100.1, not 1.99.1
    >>> components(m, "1.100.1", ["x86_64-apple-darwin"], [], ["rustc"])
    Traceback (most recent call last):
    ...
    SystemExit: Rust 1.100.1 has no rustc for x86_64-apple-darwin
    """
    listed = manifest.get("pkg", {}).get("rust", {}).get("version", "").split(" ")[0]
    if listed != version:
        raise SystemExit(f"The manifest is for Rust {listed or '?'}, not {version}")
    files = []
    for name in wanted:
        if name in ANY_TARGET:
            targets = ["*"]
        elif name in TARGET_ONLY:
            targets = hosts + extra
        else:
            targets = hosts
        for target in targets:
            entry = manifest["pkg"].get(name, {}).get("target", {}).get(target, {})
            if not entry.get("available") or not entry.get("xz_url") or not entry.get("xz_hash"):
                raise SystemExit(f"Rust {version} has no {name} for {target}")
            if not re.fullmatch(r"[0-9a-f]{64}", entry["xz_hash"]):
                raise SystemExit(f"{name} for {target}: {entry['xz_hash']!r} isn't a SHA-256")
            files.append((dist_path(entry["xz_url"]), entry["xz_hash"]))
    return files


def dearmor(text: str) -> bytes:
    """The binary packets of an ASCII-armored OpenPGP block, for gpgv's
    --keyring (which reads binary keyrings only).

    >>> dearmor("-----BEGIN PGP PUBLIC KEY BLOCK-----\\nVersion: x\\n\\naGVs\\nbG8=\\n=abcd\\n-----END PGP PUBLIC KEY BLOCK-----\\n")
    b'hello'
    """
    lines = text.strip().splitlines()
    if not lines or not lines[0].startswith("-----BEGIN PGP"):
        raise SystemExit("The key isn't an armored OpenPGP block")
    body = lines[lines.index("") + 1 :] if "" in lines else lines[1:]
    data = []
    for line in body:
        if line.startswith("=") or line.startswith("-----END"):
            break
        data.append(line.strip())
    return base64.b64decode("".join(data))


def valid_signer(status: str) -> str | None:
    """The primary key fingerprint gpgv's status output says made a good
    signature (VALIDSIG's last field), or None. It must also say GOODSIG,
    and never that the key or signature expired or the key was revoked.

    >>> good = "[GNUPG:] GOODSIG 85AB96E6FA1BE5FE Rust\\n[GNUPG:] VALIDSIG 108F66205EAEB0AAA8DD5E1C85AB96E6FA1BE5FE 2026-11-27 1 0 4 0 1 10 00 108F66205EAEB0AAA8DD5E1C85AB96E6FA1BE5FE\\n"
    >>> valid_signer(good)
    '108F66205EAEB0AAA8DD5E1C85AB96E6FA1BE5FE'
    >>> valid_signer("[GNUPG:] BADSIG 85AB96E6FA1BE5FE Rust\\n") is None
    True
    >>> valid_signer(good.replace("GOODSIG", "EXPKEYSIG")) is None
    True
    >>> valid_signer(good + "[GNUPG:] REVKEYSIG 85AB96E6FA1BE5FE Rust\\n") is None
    True
    >>> valid_signer(good + "[GNUPG:] EXPSIG 85AB96E6FA1BE5FE Rust\\n") is None
    True
    """
    kinds = {line.split()[1] for line in status.splitlines() if line.startswith("[GNUPG:] ") and len(line.split()) > 1}
    if "GOODSIG" not in kinds or kinds & {"EXPKEYSIG", "REVKEYSIG", "EXPSIG", "BADSIG", "ERRSIG"}:
        return None
    for line in status.splitlines():
        parts = line.split()
        if parts[:2] == ["[GNUPG:]", "VALIDSIG"] and len(parts) >= 3:
            return parts[-1].upper()
    return None


def verify_signature(data: pathlib.Path, signature: pathlib.Path, fingerprint: str) -> None:
    """Stops unless gpgv finds a good signature on `data` by the pinned key."""
    gpgv = shutil.which("gpgv")
    if not gpgv:
        raise SystemExit(
            "gpgv isn't installed, so the channel manifest's signature can't be checked. Install GnuPG and try again."
        )
    with tempfile.TemporaryDirectory() as tmp:
        keyring = pathlib.Path(tmp) / "rust.gpg"
        keyring.write_bytes(dearmor((HERE / "rust-key.asc").read_text()))
        run = subprocess.run(
            [gpgv, "--status-fd", "1", "--keyring", str(keyring), str(signature), str(data)],
            capture_output=True,
            text=True,
            env={**os.environ, "GNUPGHOME": tmp},
        )
    signer = valid_signer(run.stdout)
    if run.returncode != 0 or signer != fingerprint.upper():
        raise SystemExit(
            f"{data.name}: no good signature from the Rust release key {fingerprint} ({run.stderr.strip() or run.stdout.strip()})"
        )


def sha256(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch(url: str, dest: pathlib.Path, want: str | None = None) -> None:
    """Downloads `url` to `dest` (kept when it's already there with `want`),
    checking its SHA-256 when `want` is given; a mismatch removes the file
    and stops."""
    if want and dest.is_file() and sha256(dest) == want:
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_name(dest.name + ".partial")
    for attempt in range(4):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "runtimes-rust-mirror"})
            with urllib.request.urlopen(request, timeout=60) as response, partial.open("wb") as out:
                shutil.copyfileobj(response, out, 1 << 20)
            break
        except (OSError, http.client.HTTPException) as e:
            if attempt == 3:
                raise SystemExit(f"{url}: {e}")
            time.sleep(5 * (attempt + 1))
    if want:
        got = sha256(partial)
        if got != want:
            partial.unlink()
            raise SystemExit(f"{url}: SHA-256 {got} doesn't match {want}")
    partial.replace(dest)


def published_sha(text: str, name: str) -> str:
    """The SHA-256 in a `.sha256` file naming `name` (or nothing).

    >>> published_sha("abc0  channel-rust-1.100.1.toml\\n", "channel-rust-1.100.1.toml")
    'abc0'
    >>> published_sha("abc1 *./rustup-init\\n", "rustup-init")
    'abc1'
    >>> published_sha("abc2\\n", "rustup-init.exe")
    'abc2'
    >>> published_sha("abc3  other.toml\\n", "channel-rust-1.100.1.toml")
    Traceback (most recent call last):
    ...
    SystemExit: The .sha256 names other.toml, not channel-rust-1.100.1.toml
    """
    parts = text.split()
    if not parts:
        raise SystemExit(f"The .sha256 for {name} is empty")
    if len(parts) > 1 and parts[1].lstrip("*").removeprefix("./") != name:
        raise SystemExit(f"The .sha256 names {parts[1]}, not {name}")
    return parts[0].lower()


def list_of(value: str | None, default: str) -> list:
    return [x for x in re.split(r"[,\s]+", value if value is not None else default) if x]


def entry(out: pathlib.Path, path: str, asset: str) -> dict:
    file = out / path
    return {"asset": asset, "path": path, "sha256": sha256(file), "size": file.stat().st_size}


def mirror(version: str, out: pathlib.Path, hosts: list, extra: list, wanted: list, env: dict) -> dict:
    version = check_version(version)
    name = f"channel-rust-{version}.toml"
    dist = out / "dist"
    for suffix in ("", ".sha256", ".asc"):
        # Always fetched again: the manifest is what every other file is checked against.
        fetch(f"{UPSTREAM}/dist/{name}{suffix}", dist / f"{name}{suffix}")
    want = published_sha((dist / f"{name}.sha256").read_text(), name)
    got = sha256(dist / name)
    if got != want:
        raise SystemExit(f"{name}: SHA-256 {got} doesn't match the published {want}")
    verify_signature(dist / name, dist / f"{name}.asc", env["RUST_KEY_FINGERPRINT"])
    manifest = tomllib.loads((dist / name).read_text())
    files = components(manifest, version, hosts, extra, wanted)
    for path, sha in files:
        print(f"{path}", file=sys.stderr)
        fetch(f"{UPSTREAM}/{path}", out / path, sha)
    index = {
        "name": "rust",
        "version": version,
        "date": manifest.get("date"),
        "hosts": hosts,
        "targets": hosts + extra,
        "components": wanted,
        "files": [entry(out, f"dist/{name}{s}", f"{name}{s}") for s in ("", ".sha256", ".asc")]
        + [entry(out, path, path.rsplit("/", 1)[1]) for path, _ in files],
    }
    (out / f"rust-{version}.json").write_text(json.dumps(index, indent=2) + "\n")
    return index


def exe(host: str) -> str:
    """rustup-init's file name on a host.

    >>> exe("x86_64-pc-windows-msvc"), exe("aarch64-apple-darwin")
    ('rustup-init.exe', 'rustup-init')
    """
    return "rustup-init.exe" if "windows" in host else "rustup-init"


def pin_key(host: str) -> str:
    """
    >>> pin_key("aarch64-pc-windows-msvc")
    'RUSTUP_AARCH64_PC_WINDOWS_MSVC_SHA256'
    """
    return "RUSTUP_" + host.upper().replace("-", "_") + "_SHA256"


def rustup(out: pathlib.Path, hosts: list, env: dict) -> dict:
    version = env["RUSTUP_VERSION"]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise SystemExit(f"RUSTUP_VERSION isn't a release: {version}")
    files = []
    for host in hosts:
        pinned = env.get(pin_key(host))
        if not pinned:
            raise SystemExit(f"rust.env pins no SHA-256 for rustup-init on {host} ({pin_key(host)})")
        path = f"rustup/archive/{version}/{host}/{exe(host)}"
        sums = out / (path + ".sha256")
        fetch(f"{UPSTREAM}/{path}.sha256", sums)
        published = published_sha(sums.read_text(), exe(host))
        sums.unlink()
        if published != pinned:
            raise SystemExit(f"{path}: static.rust-lang.org now publishes {published}, not the pinned {pinned}")
        fetch(f"{UPSTREAM}/{path}", out / path, pinned)
        stem, dot, ext = exe(host).partition(".")
        files.append(entry(out, path, f"{stem}-{host}{dot}{ext}"))
    index = {"name": "rustup-init", "version": version, "hosts": hosts, "files": files}
    (out / f"rustup-{version}.json").write_text(json.dumps(index, indent=2) + "\n")
    return index


def assets(out: pathlib.Path, folder: pathlib.Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    seen = set()
    for index_file in sorted(out.glob("rust*-*.json")):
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
    """The release tags rust.env (and `also`, the current stable) ask for
    that aren't released.

    >>> pending({"RUST_VERSIONS": "1.100.1 1.99.1", "RUSTUP_VERSION": "1.29.3"}, {"rust-1.99.1"})
    ['rust-1.100.1', 'rustup-1.29.3']
    >>> pending({"RUST_VERSIONS": "1.100.1", "RUSTUP_VERSION": "1.29.3"}, {"rust-1.100.1", "rustup-1.29.3"}, ["1.101.0", "1.100.1"])
    ['rust-1.101.0']
    """
    versions = list(dict.fromkeys(list(also) + list_of(env["RUST_VERSIONS"], "")))
    wanted = [f"rust-{check_version(v)}" for v in versions]
    wanted.append(f"rustup-{env['RUSTUP_VERSION']}")
    return [t for t in wanted if t not in released]


def stable(env: dict) -> str:
    """The newest stable release, from the signed stable channel manifest."""
    with tempfile.TemporaryDirectory() as tmp:
        folder = pathlib.Path(tmp)
        name = "channel-rust-stable.toml"
        for suffix in ("", ".asc"):
            fetch(f"{UPSTREAM}/dist/{name}{suffix}", folder / f"{name}{suffix}")
        verify_signature(folder / name, folder / f"{name}.asc", env["RUST_KEY_FINGERPRINT"])
        manifest = tomllib.loads((folder / name).read_text())
    return check_version(manifest["pkg"]["rust"]["version"].split(" ")[0])


# Files a run adds that aren't the mirrored files: compared with nothing
# once a release holds them, so a later change to them never stops a
# release from being checked again.
KEPT_ONCE_RELEASED = {"LICENSES.md"}


def missing(folder: pathlib.Path, release: dict) -> list:
    """The files in `folder` a release doesn't hold, by name; stops when it
    holds one with another digest (or none).

    >>> import tempfile
    >>> d = pathlib.Path(tempfile.mkdtemp())
    >>> _ = (d / "a.json").write_text("a"); _ = (d / "b.tar.xz").write_text("b")
    >>> missing(d, {})
    ['a.json', 'b.tar.xz']
    >>> held = {"assets": [{"name": "a.json", "digest": "sha256:" + sha256(d / "a.json")}]}
    >>> missing(d, held)
    ['b.tar.xz']
    >>> held["assets"][0]["digest"] = "sha256:" + "0" * 64
    >>> missing(d, held)
    Traceback (most recent call last):
    ...
    SystemExit: a.json is released with sha256:0000000000000000000000000000000000000000000000000000000000000000, not this run's sha256:ca978112ca1bbdcafac231b39a23dc4da786eff8147c4e72b9807785afee48bb

    LICENSES.md is this repository's, copied in by each run, so a release
    that holds one keeps it, whatever it says now:

    >>> _ = (d / "LICENSES.md").write_text("changed")
    >>> missing(d, {"assets": [{"name": "LICENSES.md", "digest": "sha256:" + "0" * 64}, {"name": "a.json", "digest": "sha256:" + sha256(d / "a.json")}]})
    ['b.tar.xz']
    """
    held = {a["name"]: a.get("digest") or "" for a in release.get("assets", [])}
    out = []
    for path in sorted(folder.iterdir()):
        want = "sha256:" + sha256(path)
        if path.name in KEPT_ONCE_RELEASED and path.name in held:
            continue
        if path.name not in held:
            out.append(path.name)
        elif held[path.name] != want:
            raise SystemExit(f"{path.name} is released with {held[path.name] or 'no digest'}, not this run's {want}")
    return out


def main() -> None:
    env = read_env(HERE / "rust.env")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    m = sub.add_parser("mirror")
    m.add_argument("version")
    m.add_argument("out", type=pathlib.Path)
    m.add_argument("--hosts")
    m.add_argument("--extra-targets")
    m.add_argument("--components")
    r = sub.add_parser("rustup")
    r.add_argument("out", type=pathlib.Path)
    r.add_argument("--hosts")
    a = sub.add_parser("assets")
    a.add_argument("out", type=pathlib.Path)
    a.add_argument("folder", type=pathlib.Path)
    p = sub.add_parser("pending")
    p.add_argument("released", type=pathlib.Path)
    p.add_argument("--also", action="append", default=[], help="another version to mirror (the current stable)")
    sub.add_parser("stable")
    mi = sub.add_parser("missing")
    mi.add_argument("folder", type=pathlib.Path)
    mi.add_argument("release", type=pathlib.Path)
    args = parser.parse_args()
    if args.command == "mirror":
        hosts = list_of(args.hosts, env["RUST_HOSTS"])
        extra = list_of(args.extra_targets, env.get("RUST_EXTRA_TARGETS", ""))
        wanted = list_of(args.components, env["RUST_COMPONENTS"])
        mirror(args.version, args.out, hosts, extra, wanted, env)
    elif args.command == "rustup":
        rustup(args.out, list_of(args.hosts, env["RUST_HOSTS"]), env)
    elif args.command == "assets":
        assets(args.out, args.folder)
    elif args.command == "missing":
        print("\n".join(missing(args.folder, json.loads(args.release.read_text() or "{}"))))
    elif args.command == "stable":
        print(stable(env))
    else:
        released = set(args.released.read_text().split())
        print("\n".join(pending(env, released, args.also)))


if __name__ == "__main__":
    main()
