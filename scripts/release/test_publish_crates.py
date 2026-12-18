"""Exercise ACE publication with local fixtures and a simulated registry."""

import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import tomllib
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import publish_crates as pub
from release_api import sums_text

ROOT = Path(__file__).resolve().parents[2]
NAME = "ace-bacnet-types"
VERSION = "0.19.3"
COMMIT = "a" * 40
VERSIONS = {NAME: VERSION}
DIGESTS = {NAME: "e" * 64}


class PublicationTests(unittest.TestCase):
    def test_all_publishable_members_and_imports(self):
        workspace = tomllib.loads((ROOT / "Cargo.toml").read_text())["workspace"]
        found = set()
        for member in workspace["members"]:
            manifest = tomllib.loads((ROOT / member / "Cargo.toml").read_text())
            package = manifest["package"]
            if package.get("publish") is False:
                continue
            alias = Path(member).name
            found.add(alias)
            self.assertEqual(package["name"], "ace-" + alias)
            if alias == "bacnet-cli":
                self.assertEqual(manifest["bin"][0]["name"], "bacnet")
            else:
                self.assertEqual(manifest["lib"]["name"], alias.replace("-", "_"))
                dep = workspace["dependencies"][alias]
                self.assertEqual(dep["package"], package["name"])
                self.assertEqual(dep["path"], member)
        self.assertEqual(len(found), 24)

    def test_unpublished_members_ignored_and_foreign_names_or_repository_refused(self):
        package = dict(name=NAME, version=VERSION, repository=pub.URL, publish=None, dependencies=[])
        private = dict(name="rusty-bacnet", publish=[])
        self.assertEqual(pub.packages(dict(packages=[package, private])), VERSIONS)
        for change in [dict(name="bacnet-types"), dict(repository="https://example.org")]:
            with self.assertRaises(ValueError):
                pub.packages(dict(packages=[{**package, **change}]))

    def test_metadata_rejects_non_ace_dependency_package(self):
        dep = dict(name="bacnet-client", kind=None, req="^" + VERSION, path="/client")
        package = dict(name=NAME, version=VERSION, repository=pub.URL, publish=None, dependencies=[dep])
        with self.assertRaisesRegex(ValueError, "workspace dependency"):
            pub.packages(dict(packages=[package]))

    def test_normalized_manifest_checks_actual_package_and_alias_in_every_table(self):
        alias = {"package": NAME, "version": VERSION}
        for table in ("dependencies", "build-dependencies", "dev-dependencies"):
            pub.check_dependencies({table: {"bacnet-types": alias}}, VERSIONS)
            for edge in ({"bacnet-types": VERSION}, {"alias": {**alias, "package": "bacnet-types"}},
                         {"bacnet-types": {**alias, "registry": "other"}},
                         {"bacnet-types": {**alias, "version": "0.1"}}):
                for cargo in ({table: edge}, {"target": {"cfg(unix)": {table: edge}}}):
                    with self.subTest(cargo=cargo), self.assertRaisesRegex(ValueError, "published dependency"):
                        pub.check_dependencies(cargo, VERSIONS)

    def test_release_archive_identity_commit_and_checksums(self):
        with tempfile.TemporaryDirectory() as temp:
            assets = Path(temp)
            root = f"{NAME}-{VERSION}"
            path = assets / f"{root}.crate"
            cargo = f'[package]\nname="{NAME}"\nversion="{VERSION}"\nrepository="{pub.URL}"\n'
            vcs = json.dumps({"git": {"sha1": COMMIT}})
            with tarfile.open(path, "w:gz") as archive:
                for name, text in [("Cargo.toml", cargo), (".cargo_vcs_info.json", vcs)]:
                    info = tarfile.TarInfo(f"{root}/{name}")
                    info.size = len(text.encode())
                    archive.addfile(info, io.BytesIO(text.encode()))
            check = lambda commit: pub.check_assets(assets, VERSIONS, commit, require_sums=True)
            with self.assertRaises(FileNotFoundError):
                check(COMMIT)
            digest = pub.sha256(path)
            (assets / "SHA256SUMS").write_text(sums_text({path.name: digest, "wheel.whl": "a" * 64}))
            self.assertEqual(check(COMMIT), {NAME: digest})
            with self.assertRaisesRegex(ValueError, "clean commit"):
                check("b" * 40)
            with self.assertRaisesRegex(ValueError, "missing crate"):
                pub.check_assets(assets, {**VERSIONS, "ace-bacnet-time": VERSION}, COMMIT, require_sums=False)
            path.write_bytes(b"different")
            with self.assertRaisesRegex(ValueError, "SHA256SUMS"):
                check(COMMIT)

    @patch.object(pub, "indexed_checksum")
    def test_resume_skips_only_exact_checksums(self, lookup):
        lookup.return_value = DIGESTS[NAME]
        self.assertEqual(pub.pending(VERSIONS, DIGESTS, VERSION), [])
        lookup.return_value = "b" * 64
        with self.assertRaisesRegex(ValueError, "checksum differs"):
            pub.pending(VERSIONS, DIGESTS, VERSION)
        lookup.return_value = None
        self.assertEqual(pub.pending(VERSIONS, DIGESTS, VERSION), [NAME])
        with self.assertRaisesRegex(ValueError, "own source tag"):
            pub.pending(VERSIONS, DIGESTS, "0.19.4")

    @patch.object(pub, "verify_source")
    @patch.object(pub.subprocess, "check_output")
    def test_remote_identity_and_tag(self, git, verify):
        git.return_value = "git@github.com:jscott3201/rusty-bacnet.git"
        with self.assertRaisesRegex(ValueError, "ACE fork"):
            pub.confirm_source(VERSION, COMMIT)
        git.return_value = pub.URL + ".git"
        pub.confirm_source(VERSION, COMMIT)
        verify.assert_called_once_with(VERSION, COMMIT)

    @patch.object(pub, "confirm_source")
    @patch.object(pub, "sha256")
    @patch.object(pub.subprocess, "run")
    def test_verified_package_and_source_before_cargo_upload(self, run, digest, verify):
        digest.return_value = "b" * 64
        with self.assertRaisesRegex(ValueError, "local Cargo package"):
            pub.cargo_publish([NAME], VERSIONS, DIGESTS, VERSION, COMMIT)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0][:2], ["cargo", "package"])
        digest.return_value = DIGESTS[NAME]
        run.return_value = subprocess.CompletedProcess([], 101, stderr="HTTP 429\nRetry-After: 920")
        self.assertEqual(pub.cargo_publish([NAME], VERSIONS, DIGESTS, VERSION, COMMIT), 920)
        verify.assert_called_once_with(VERSION, COMMIT)
        args = run.call_args.args[0]
        self.assertEqual(args[:4], ["cargo", "publish", "--registry", "crates-io"])
        self.assertIn("--package=" + NAME, args)
        run.return_value = subprocess.CompletedProcess([], 101, stderr="publication denied")
        with self.assertRaises(subprocess.CalledProcessError):
            pub.cargo_publish([NAME], VERSIONS, DIGESTS, VERSION, COMMIT)

    @patch.object(pub, "confirm_source")
    @patch.object(pub, "indexed_checksum")
    @patch.object(pub, "cargo_publish")
    @patch.object(pub.time, "sleep")
    def test_rechecks_partial_success_after_rate_limit(self, sleep, cargo, lookup, verify):
        lookup.side_effect = [None, DIGESTS[NAME]]
        cargo.return_value = 700
        pub.publish(VERSIONS, DIGESTS, VERSION, COMMIT, False)
        sleep.assert_called_once_with(700)
        cargo.assert_called_once()
        verify.assert_called_once()

    @patch.object(pub, "RETRY_LIMIT", 1)
    @patch.object(pub, "confirm_source")
    @patch.object(pub, "indexed_checksum")
    @patch.object(pub.time, "sleep")
    def test_index_throttling_is_bounded(self, sleep, lookup, verify):
        lookup.side_effect = [HTTPError("index", 429, "limited", {"Retry-After": "12"}, None) for _ in range(2)]
        with self.assertRaisesRegex(ValueError, "retry limit"):
            pub.publish(VERSIONS, DIGESTS, VERSION, COMMIT, False)
        sleep.assert_called_once_with(600)

    @patch.object(pub, "confirm_source")
    @patch.object(pub, "indexed_checksum", return_value=None)
    @patch.object(pub, "cargo_publish")
    def test_dry_run_never_uploads(self, cargo, lookup, verify):
        pub.publish(VERSIONS, DIGESTS, VERSION, COMMIT, True)
        verify.assert_not_called()
        cargo.assert_not_called()
