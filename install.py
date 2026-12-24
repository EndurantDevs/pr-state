#!/usr/bin/env python3
"""Install or update pr-state from immutable GitHub Releases without changing shell profiles."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request


REPO = "EndurantDevs/pr-state"
BASE_URL = f"https://github.com/{REPO}/releases/latest/download"
RAW_BASE_URL = f"https://raw.githubusercontent.com/{REPO}"
VERSION_RE = re.compile(rb'^VERSION\s*=\s*"([0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?)"', re.MULTILINE)
TAG_RE = re.compile(r"^v?[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?$")
REF_RE = re.compile(r"^[A-Za-z0-9._/-]{1,128}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def extract_version(source):
    """Extract the semantic VERSION constant from pr_state.py source bytes, or None."""
    match = VERSION_RE.search(source)
    return match.group(1).decode("ascii") if match else None


def resolve_base_url(*, version=None, ref=None):
    """Resolve the download base URL for latest release, pinned tag, or explicit git ref."""
    if version and ref:
        raise ValueError("Specify at most one of --version or --ref")
    if version:
        if not TAG_RE.fullmatch(version):
            raise ValueError("Invalid release version; expected X.Y.Z or vX.Y.Z")
        tag = version if version.startswith("v") else f"v{version}"
        return f"https://github.com/{REPO}/releases/download/{tag}"
    if ref:
        if not REF_RE.fullmatch(ref) or ".." in ref or ref.startswith("/") or ref.endswith("/"):
            raise ValueError("Invalid git ref")
        return f"{RAW_BASE_URL}/{ref}"
    return BASE_URL


def download(url):
    """Download raw bytes from a URL with a 30-second timeout."""
    with urllib.request.urlopen(url, timeout=30) as response:
        return response.read()


def verify_staged_binary(staged_path, expected_version, expected_digest):
    """Execute staged pr_state.py --version --json when VERSION is present and verify its digest."""
    if expected_version is None:
        return
    result = subprocess.run(
        [sys.executable, str(staged_path), "--version", "--json"],
        capture_output=True, text=True, timeout=15,
    )
    if result.returncode != 0:
        raise ValueError("Staged pr_state.py failed self-check; existing installation was preserved")
    try:
        info = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise ValueError("Staged pr_state.py returned invalid self-check JSON") from error
    if info.get("version") != expected_version or info.get("sha256") != expected_digest:
        raise ValueError("Staged pr_state.py self-check version or digest mismatch")


def verify_attestation(staged_path, *, required=False):
    """Verify GitHub build provenance via `gh attestation verify` when available and authenticated."""
    gh = shutil.which("gh")
    if not gh:
        if required:
            raise ValueError("Attestation verification requires the GitHub CLI (gh)")
        return "skipped_no_gh"
    auth = subprocess.run([gh, "auth", "status"], capture_output=True, text=True, timeout=10)
    if auth.returncode != 0:
        if required:
            raise ValueError("Attestation verification requires an authenticated gh session")
        return "skipped_unauthenticated"
    verify = subprocess.run(
        [gh, "attestation", "verify", str(staged_path), "--repo", REPO],
        capture_output=True, text=True, timeout=30,
    )
    if verify.returncode != 0:
        raise ValueError("Build provenance attestation verification failed; existing installation was preserved")
    return "verified"


def install(prefix, base_url=BASE_URL, *, expected_sha256=None, verify_provenance=False,
            require_attestation=False):
    """Download, verify, self-check, and atomically install pr_state.py and its launcher."""
    if expected_sha256 is not None and not SHA256_RE.fullmatch(expected_sha256.lower()):
        raise ValueError("Expected SHA-256 must be 64 lowercase hexadecimal characters")
    source = download(f"{base_url}/pr_state.py")
    manifest = download(f"{base_url}/pr_state.py.sha256").decode("ascii")
    digest = hashlib.sha256(source).hexdigest()
    match = re.fullmatch(r"([0-9a-f]{64})  pr_state\.py\n?", manifest)
    if not match or digest != match[1]:
        raise ValueError("Source checksum mismatch; existing installation was preserved")
    if expected_sha256 is not None and digest != expected_sha256.lower():
        raise ValueError("Downloaded digest does not match --sha256; existing installation was preserved")
    compile(source, "pr_state.py", "exec")
    new_version = extract_version(source)

    prefix = Path(prefix)
    package = prefix / "share" / "pr-state"
    bindir = prefix / "bin"
    target = package / "pr_state.py"
    backup = package / "pr_state.py.prev"
    launcher = bindir / "pr-state"
    package.mkdir(parents=True, exist_ok=True, mode=0o700)
    bindir.mkdir(parents=True, exist_ok=True)
    if package.is_symlink() or package.stat().st_uid != os.getuid():
        raise ValueError("Installation directory must be owned by this user and not a symlink")
    if target.is_symlink():
        raise ValueError("Refusing to replace a symlink at the source destination")
    if launcher.exists() or launcher.is_symlink():
        if not launcher.is_symlink() or launcher.resolve() != target.resolve():
            raise ValueError("An unrelated pr-state launcher exists; move it before installing")

    previous_bytes = None
    previous_version = None
    previous_digest = None
    if target.exists():
        try:
            previous_bytes = target.read_bytes()
            previous_version = extract_version(previous_bytes)
            previous_digest = hashlib.sha256(previous_bytes).hexdigest()
        except OSError:
            pass

    attestation_status = "not_checked"
    # Stage both files, self-check, and optionally verify attestation before replacing.
    with tempfile.TemporaryDirectory(prefix=".install-", dir=package) as source_stage:
        with tempfile.TemporaryDirectory(prefix=".pr-state-", dir=bindir) as link_stage:
            staged_source = Path(source_stage) / "pr_state.py"
            staged_source.write_bytes(source)
            staged_source.chmod(0o755)
            verify_staged_binary(staged_source, new_version, digest)
            if verify_provenance:
                attestation_status = verify_attestation(staged_source, required=require_attestation)
            if previous_bytes is not None and previous_digest != digest and not backup.is_symlink():
                staged_backup = Path(source_stage) / "pr_state.py.prev"
                staged_backup.write_bytes(previous_bytes)
                staged_backup.chmod(0o700)
                os.replace(staged_backup, backup)
            staged_link = Path(link_stage) / "pr-state"
            staged_link.symlink_to(os.path.relpath(target.resolve(), bindir.resolve()))
            os.replace(staged_source, target)
            os.replace(staged_link, launcher)
    return {
        "version": new_version,
        "previous_version": previous_version,
        "sha256": digest,
        "previous_sha256": previous_digest,
        "updated": previous_digest != digest,
        "attestation": attestation_status,
    }


def main():
    """Install or update pr-state from an immutable GitHub Release (or explicit ref)."""
    if sys.version_info < (3, 10):
        print("pr-state requires Python 3.10 or newer", file=sys.stderr)
        return 1
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", help="Install a specific release tag (e.g. v0.3.0)")
    parser.add_argument("--ref", help="Install from a git branch or commit SHA instead of a release")
    parser.add_argument("--sha256", help="Require pr_state.py to match this 64-char SHA-256 hex digest")
    parser.add_argument("--prefix", default=str(Path.home() / ".local"), help="Install prefix (default: ~/.local)")
    parser.add_argument("--no-verify-attestation", action="store_true",
                        help="Skip GitHub build-provenance attestation verification")
    parser.add_argument("--require-attestation", action="store_true",
                        help="Fail if gh attestation verification cannot run")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        base_url = resolve_base_url(version=args.version, ref=args.ref)
        use_provenance = (not args.no_verify_attestation) and (args.ref is None)
        info = install(
            Path(args.prefix), base_url=base_url, expected_sha256=args.sha256,
            verify_provenance=use_provenance, require_attestation=args.require_attestation,
        )
    except (OSError, ValueError, SyntaxError, urllib.error.URLError) as error:
        print(f"pr-state installation failed: {error}", file=sys.stderr)
        return 1
    label = f" {info['version']}" if info["version"] else ""
    short = info["sha256"][:12]
    attest = f" [attestation: {info['attestation']}]" if info["attestation"] != "not_checked" else ""
    if info["previous_sha256"] is None:
        print(f"Installed pr-state{label} ({short}){attest}. Re-run the same command to update.")
    elif not info["updated"]:
        print(f"pr-state{label} ({short}){attest} is already up to date.")
    else:
        prev = info["previous_version"] or info["previous_sha256"][:12]
        curr = info["version"] or short
        print(f"Updated pr-state {prev} -> {curr} ({short}){attest}.")
    print('If needed, add to PATH: export PATH="$HOME/.local/bin:$PATH"')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
