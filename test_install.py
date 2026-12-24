import hashlib
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).parent
spec = importlib.util.spec_from_file_location("installer", ROOT / "install.py")
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(prefix="pr-state-install-test-")
        self.addCleanup(self.scratch.cleanup)
        self.prefix = Path(self.scratch.name) / ".local"
        self.source = b'#!/usr/bin/env python3\nprint("fixture-one")\n'

    def download(self, url):
        if url.endswith(".sha256"):
            return (hashlib.sha256(self.source).hexdigest() + "  pr_state.py\n").encode()
        return self.source

    def install(self):
        with patch.object(installer, "download", side_effect=self.download):
            installer.install(self.prefix)

    def test_install_update_and_preserve_unmanaged_files(self):
        self.install()
        launcher = self.prefix / "bin" / "pr-state"
        package = self.prefix / "share" / "pr-state"
        guide = package / "local-notes.txt"
        guide.write_text("keep this")
        self.assertTrue(launcher.is_symlink())
        self.assertFalse(os.path.isabs(os.readlink(launcher)))
        self.assertTrue(os.access(launcher, os.X_OK))
        self.assertEqual(subprocess.check_output([sys.executable, str(launcher)], text=True).strip(), "fixture-one")
        self.source = b'#!/usr/bin/env python3\nprint("fixture-two")\n'
        self.install()
        self.assertEqual(launcher.read_bytes(), self.source)
        self.assertEqual(guide.read_text(), "keep this")
        self.assertEqual(list(package.glob(".install-*")), [])
        self.assertEqual(list(launcher.parent.glob(".pr-state-*")), [])

    def test_bad_download_checksum_or_syntax_preserves_installed_source(self):
        self.install()
        target = self.prefix / "share" / "pr-state" / "pr_state.py"
        previous = target.read_bytes()
        for response in [b"incorrect checksum", b"0" * 64 + b"  pr_state.py\n"]:
            with patch.object(installer, "download", side_effect=[self.source, response]):
                with self.assertRaises(ValueError): installer.install(self.prefix)
            self.assertEqual(target.read_bytes(), previous)
        with patch.object(installer, "download", side_effect=OSError("fixture outage")):
            with self.assertRaises(OSError): installer.install(self.prefix)
        self.source = b"this is not valid python!"
        with self.assertRaises(SyntaxError): self.install()
        self.assertEqual(target.read_bytes(), previous)

    def test_refuses_unrelated_launcher_and_source_symlink(self):
        launcher = self.prefix / "bin" / "pr-state"
        launcher.parent.mkdir(parents=True)
        launcher.write_text("unrelated")
        with self.assertRaisesRegex(ValueError, "unrelated"): self.install()
        self.assertEqual(launcher.read_text(), "unrelated")
        launcher.unlink()
        victim = self.prefix / "keep.txt"
        victim.write_text("keep")
        target = self.prefix / "share" / "pr-state" / "pr_state.py"
        target.symlink_to(victim)
        with self.assertRaisesRegex(ValueError, "symlink"): self.install()
        self.assertEqual(victim.read_text(), "keep")

    def test_published_manifest_matches_source(self):
        expected = hashlib.sha256((ROOT / "pr_state.py").read_bytes()).hexdigest()
        self.assertEqual((ROOT / "pr_state.py.sha256").read_text(), expected + "  pr_state.py\n")

    def test_symlinked_bindir_creates_working_relative_launcher(self):
        real_bin = Path(self.scratch.name) / "real-bin"
        real_bin.mkdir()
        self.prefix.mkdir(parents=True)
        (self.prefix / "bin").symlink_to(real_bin)
        self.install()
        launcher = self.prefix / "bin" / "pr-state"
        self.assertTrue(launcher.is_symlink())
        self.assertEqual(subprocess.check_output([sys.executable, str(launcher)], text=True).strip(), "fixture-one")

    def test_install_reports_version_transitions_and_up_to_date(self):
        def versioned_script(ver):
            return (
                "#!/usr/bin/env python3\n"
                "import hashlib, json, pathlib, sys\n"
                f'VERSION = "{ver}"\n'
                'if "--version" in sys.argv:\n'
                '    d = hashlib.sha256(pathlib.Path(__file__).read_bytes()).hexdigest()\n'
                '    print(json.dumps({"name": "pr-state", "version": VERSION, "sha256": d}))\n'
            ).encode()

        self.source = versioned_script("0.1.0")
        with patch.object(installer, "download", side_effect=self.download):
            first = installer.install(self.prefix)
        self.assertEqual(first["version"], "0.1.0")
        self.assertIsNone(first["previous_version"])
        self.assertTrue(first["updated"])
        with patch.object(installer, "download", side_effect=self.download):
            same = installer.install(self.prefix)
        self.assertEqual(same["version"], "0.1.0")
        self.assertEqual(same["previous_version"], "0.1.0")
        self.assertFalse(same["updated"])
        self.source = versioned_script("0.2.0")
        with patch.object(installer, "download", side_effect=self.download):
            upgraded = installer.install(self.prefix)
        self.assertEqual(upgraded["previous_version"], "0.1.0")
        self.assertEqual(upgraded["version"], "0.2.0")
        self.assertTrue(upgraded["updated"])
        self.assertTrue((self.prefix / "share" / "pr-state" / "pr_state.py.prev").exists())
        # --sha256 mismatch and broken self-check preserve the existing installation.
        target = self.prefix / "share" / "pr-state" / "pr_state.py"
        before = target.read_bytes()
        with patch.object(installer, "download", side_effect=self.download):
            with self.assertRaisesRegex(ValueError, "--sha256"):
                installer.install(self.prefix, expected_sha256="0" * 64)
        self.assertEqual(target.read_bytes(), before)
        self.source = b'#!/usr/bin/env python3\nVERSION = "0.3.0"\nraise SystemExit(1)\n'
        with patch.object(installer, "download", side_effect=self.download):
            with self.assertRaisesRegex(ValueError, "self-check"):
                installer.install(self.prefix)
        self.assertEqual(target.read_bytes(), before)
        # An unreadable prior managed source still allows atomic replacement.
        self.source = versioned_script("0.2.0")
        target.chmod(0o000)
        self.addCleanup(lambda: target.exists() and target.chmod(0o755))
        with patch.object(installer, "download", side_effect=self.download):
            repaired = installer.install(self.prefix)
        self.assertEqual(repaired["version"], "0.2.0")
        self.assertIsNone(repaired["previous_version"])
        self.assertTrue(repaired["updated"])

    def test_resolve_base_url_and_attestation_verification(self):
        self.assertIn("/releases/latest/download", installer.resolve_base_url())
        self.assertTrue(installer.resolve_base_url(version="0.3.0").endswith("/releases/download/v0.3.0"))
        self.assertTrue(installer.resolve_base_url(ref="main").endswith("/main"))
        with self.assertRaises(ValueError):
            installer.resolve_base_url(version="0.3.0", ref="main")
        with self.assertRaises(ValueError):
            installer.resolve_base_url(version="../bad")
        with patch.object(installer.shutil, "which", return_value=None):
            self.assertEqual(installer.verify_attestation(Path("/tmp/x"), required=False), "skipped_no_gh")
            with self.assertRaises(ValueError):
                installer.verify_attestation(Path("/tmp/x"), required=True)


if __name__ == "__main__":
    unittest.main()
