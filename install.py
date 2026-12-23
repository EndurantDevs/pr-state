#!/usr/bin/env python3
"""Install or update pr-state without changing shell profiles or credentials."""

import hashlib
import os
from pathlib import Path
import re
import sys
import tempfile
import urllib.error
import urllib.request


BASE_URL = "https://raw.githubusercontent.com/EndurantDevs/pr-state/main"


VERSION_RE = re.compile(rb'^VERSION\s*=\s*"([0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?)"', re.MULTILINE)


def extract_version(source):
    """Extract the semantic VERSION constant from pr_state.py source bytes, or None."""
    match = VERSION_RE.search(source)
    return match.group(1).decode("ascii") if match else None


def download(url):
    """Download raw bytes from a URL with a 30-second timeout."""
    with urllib.request.urlopen(url, timeout=30) as response:
        return response.read()


def install(prefix, base_url=BASE_URL):
    """Download, verify, and atomically install pr_state.py and its launcher."""
    source = download(f"{base_url}/pr_state.py")
    manifest = download(f"{base_url}/pr_state.py.sha256").decode("ascii")
    digest = hashlib.sha256(source).hexdigest()
    match = re.fullmatch(r"([0-9a-f]{64})  pr_state\.py\n?", manifest)
    if not match or digest != match[1]:
        raise ValueError("Source checksum mismatch; existing installation was preserved")
    compile(source, "pr_state.py", "exec")
    new_version = extract_version(source)

    prefix = Path(prefix)
    package = prefix / "share" / "pr-state"
    bindir = prefix / "bin"
    target = package / "pr_state.py"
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

    previous_version = None
    previous_digest = None
    if target.exists():
        try:
            previous_bytes = target.read_bytes()
            previous_version = extract_version(previous_bytes)
            previous_digest = hashlib.sha256(previous_bytes).hexdigest()
        except OSError:
            pass

    # Stage both files before replacing the managed source and launcher.
    with tempfile.TemporaryDirectory(prefix=".install-", dir=package) as source_stage:
        with tempfile.TemporaryDirectory(prefix=".pr-state-", dir=bindir) as link_stage:
            staged_source = Path(source_stage) / "pr_state.py"
            staged_source.write_bytes(source)
            staged_source.chmod(0o755)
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
    }


def main():
    """Install or update pr-state into ~/.local."""
    if sys.version_info < (3, 10):
        print("pr-state requires Python 3.10 or newer", file=sys.stderr)
        return 1
    os.umask(0o077)
    try:
        info = install(Path.home() / ".local")
    except (OSError, ValueError, SyntaxError, urllib.error.URLError) as error:
        print(f"pr-state installation failed: {error}", file=sys.stderr)
        return 1
    label = f" {info['version']}" if info["version"] else ""
    short = info["sha256"][:12]
    if info["previous_sha256"] is None:
        print(f"Installed pr-state{label} ({short}). Re-run the same command to update.")
    elif not info["updated"]:
        print(f"pr-state{label} ({short}) is already up to date.")
    else:
        prev = info["previous_version"] or info["previous_sha256"][:12]
        curr = info["version"] or short
        print(f"Updated pr-state {prev} -> {curr} ({short}).")
    print('If needed, add to PATH: export PATH="$HOME/.local/bin:$PATH"')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
