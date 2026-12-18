"""Verify and publish only the ACE Rust packages from the tagged checkout.

Run publish_crates.sh --assets DIR with the release's .crate files and
SHA256SUMS. Cargo handles dependency ordering and waits for indexing.
Re-running after an interruption checks each indexed checksum before
skipping that version. A rehearsal (--dry-run) needs no tag or token.
"""

import argparse
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from ace_index import verify_source
from release_api import parse_sums, sha256, sums_text
from release_version import release_version

REPO = "ACE-IoT-Solutions/rusty-bacnet"
URL = f"https://github.com/{REPO}"
RETRY_LIMIT = 24
# The initial burst may be exhausted. Wait at least one new-name interval.
REFILL = 600


def packages(metadata):
    """Fail closed if an upstream identity enters the publication set."""
    found = {}
    for package in metadata["packages"]:
        if package["publish"] == []:
            continue
        name = package["name"]
        if not re.fullmatch(r"ace-bacnet-[a-z0-9-]+", name) or package["repository"] != URL:
            raise ValueError(f"refusing non-ACE package {name}")
        if name in found:
            raise ValueError(f"duplicate package {name}")
        found[name] = package["version"]
    if not found:
        raise ValueError("no publishable ACE crates")
    for package in metadata["packages"]:
        if package["name"] not in found:
            continue
        for dep in package["dependencies"]:
            # Cargo strips private, versionless development dependencies.
            if dep["kind"] == "dev" and dep["req"] == "*" and dep.get("path"):
                continue
            name = dep["name"]
            alias = dep.get("rename") or name
            if dep.get("path") or is_bacnet(alias) or is_bacnet(name):
                if name not in found or not dep.get("path") or dep["req"] != "^" + found[name]:
                    raise ValueError(f"unexpected workspace dependency {alias} on {name}")
    return found


def is_bacnet(name):
    return name.lower().replace("_", "-").startswith(("bacnet-", "ace-bacnet-"))


def check_dependencies(manifest, versions):
    """Check Cargo's normalized graph, including optional and platform edges."""
    for section in (manifest, *manifest.get("target", {}).values()):
        for table in ("dependencies", "build-dependencies", "dev-dependencies"):
            for alias, spec in section.get(table, {}).items():
                if isinstance(spec, str):
                    spec = {"version": spec}
                name = spec.get("package", alias)
                if is_bacnet(alias) or is_bacnet(name):
                    if (name not in versions or spec.get("version") != versions[name]
                            or spec.keys() & {"git", "path", "registry", "registry-index"}):
                        raise ValueError(f"unexpected published dependency {alias} on {name}")


def check_assets(directory, versions, commit, *, require_sums):
    expected = {f"{name}-{version}.crate": name for name, version in versions.items()}
    files = {path.name for path in directory.glob("*.crate")}
    if files != expected.keys():
        raise ValueError(f"unexpected or missing crate assets: {sorted(files ^ expected.keys())}")
    sums = None
    manifest = directory / "SHA256SUMS"
    if require_sums or manifest.exists():
        text = manifest.read_text()
        sums = parse_sums(text)
        if sums_text(sums) != text or {n for n in sums if n.endswith('.crate')} != files:
            raise ValueError("noncanonical SHA256SUMS or different set of crates")
    digests = {}
    for filename, name in expected.items():
        path = directory / filename
        digest = sha256(path)
        if sums is not None and sums.get(filename) != digest:
            raise ValueError(f"{filename} differs from SHA256SUMS")
        root = filename.removesuffix(".crate")
        with tarfile.open(path, "r:gz") as archive:
            vcs = json.load(archive.extractfile(f"{root}/.cargo_vcs_info.json"))
            cargo = tomllib.load(archive.extractfile(f"{root}/Cargo.toml"))
            check_dependencies(cargo, versions)
            package = cargo["package"]
        if vcs["git"].get("dirty") or vcs["git"]["sha1"] != commit:
            raise ValueError(f"{filename} was not built from clean commit {commit}")
        if (package["name"], package["version"], package["repository"]) != (name, versions[name], URL):
            raise ValueError(f"{filename} package identity differs from the workspace")
        digests[name] = digest
    return digests


def retry_delay(value):
    """Cargo may report Retry-After as seconds or an HTTP date."""
    if value:
        value = value.strip()
        if value.isdecimal():
            return max(REFILL, int(value))
        until = parsedate_to_datetime(value)
        return max(REFILL, int((until - datetime.now(timezone.utc)).total_seconds()) + 1)
    return REFILL


def indexed_checksum(name, version):
    # Every ACE package name is longer than three characters.
    request = Request(f"https://index.crates.io/{name[:2]}/{name[2:4]}/{name}",
                      headers={"User-Agent": f"ace-bacnet-release (+{URL})"})
    try:
        with urlopen(request, timeout=30) as response:
            for line in response:
                row = json.loads(line)
                if row["vers"] == version:
                    if row["name"] != name or row["yanked"]:
                        raise ValueError(f"unexpected or yanked index entry for {name} {version}")
                    return row["cksum"]
    except HTTPError as error:
        if error.code != 404:
            raise
        error.close()
    return None


def pending(versions, digests, version):
    todo = []
    for name, own in versions.items():
        indexed = indexed_checksum(name, own)
        if indexed is None:
            if own != version:
                raise ValueError(f"{name} {own} requires its own source tag")
            todo.append(name)
        elif indexed != digests[name]:
            raise ValueError(f"published checksum differs for {name} {own}")
        else:
            print(f"verified {name} {own} on crates.io")
    return todo


def confirm_source(version, commit):
    remote = subprocess.check_output(["git", "remote", "get-url", "origin"], text=True).strip()
    if remote.removesuffix(".git") not in (URL, f"git@github.com:{REPO}", f"ssh://git@github.com/{REPO}"):
        raise ValueError("origin must be the ACE fork")
    verify_source(version, commit)


def cargo_publish(names, versions, digests, version, commit):
    flags = [f"--package={name}" for name in names]
    # Rebuild exactly the set Cargo will send, even after a partial run.
    with tempfile.TemporaryDirectory() as temp:
        subprocess.run(["cargo", "package", "--locked", "--no-verify", "--target-dir", temp, *flags],
                       check=True)
        for name in names:
            archive = Path(temp) / "package" / f"{name}-{versions[name]}.crate"
            if sha256(archive) != digests[name]:
                raise ValueError(f"local Cargo package differs from tested archive for {name}")
    confirm_source(version, commit)
    result = subprocess.run(["cargo", "publish", "--registry", "crates-io", "--locked",
                             "--no-verify", *flags], stderr=subprocess.PIPE, text=True)
    print(result.stderr, end="", file=sys.stderr)
    if result.returncode:
        if re.search(r"\b429\b|too many requests", result.stderr, re.I):
            header = re.search(r"^\s*retry-after:\s*(.+)$", result.stderr, re.I | re.M)
            return retry_delay(header[1] if header else None)
        result.check_returncode()
    return None


def publish(versions, digests, version, commit, dry_run):
    if not dry_run:
        confirm_source(version, commit)
    for attempt in range(RETRY_LIMIT + 1):
        try:
            names = pending(versions, digests, version)
            if not names:
                print("All ACE crate checksums match the index.")
                return
            if dry_run:
                print("Would publish with Cargo:", *names)
                return
            delay = cargo_publish(names, versions, digests, version, commit)
            if delay is None:
                remaining = pending(versions, digests, version)
                if remaining:
                    raise ValueError(f"not indexed yet, rerun to verify: {remaining}")
                return
        except HTTPError as error:
            if error.code != 429 or dry_run:
                raise
            with error:
                delay = retry_delay(error.headers.get("Retry-After"))
        if attempt == RETRY_LIMIT:
            raise ValueError("crates.io retry limit reached, rerun after the rate limit resets")
        print(f"crates.io rate limit, waiting {delay}s before checking indexed checksums again")
        time.sleep(delay)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", type=Path, help="release directory with .crate files and SHA256SUMS")
    parser.add_argument("--check-assets", type=Path, help="CI check before assembling SHA256SUMS")
    parser.add_argument("--dry-run", action="store_true", help="read-only release plan")
    args = parser.parse_args()
    if bool(args.assets) == bool(args.check_assets):
        parser.error("supply exactly one of --assets or --check-assets")
    metadata = json.loads(subprocess.check_output(["cargo", "metadata", "--no-deps", "--format-version", "1", "--locked"]))
    versions = packages(metadata)
    version = release_version(metadata)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    digests = check_assets(args.assets or args.check_assets, versions, commit,
                           require_sums=not (args.dry_run or args.check_assets))
    print(f"Verified {len(versions)} ACE packages for {commit}")
    if not args.check_assets:
        publish(versions, digests, version, commit, args.dry_run)


if __name__ == "__main__":
    main()
