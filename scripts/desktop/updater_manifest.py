"""Build the Tauri updater manifest (``latest.json``) for a desktop release.

The desktop workflow downloads every platform's signed updater bundle into
one folder and runs this script over it. The result is uploaded to the
``desktop-updater`` release, the fixed URL that installed apps poll (see
``desktop/src-tauri/tauri.conf.json`` and ADR 0041).

Usage::

    python scripts/desktop/updater_manifest.py <bundle-dir> <version> <tag> <repo>
"""

from datetime import datetime, timezone
import json
from pathlib import Path
import sys

PLATFORM_SUFFIXES = {
    "darwin-aarch64": ".app.tar.gz",
    "darwin-x86_64": ".app.tar.gz",
    "linux-x86_64": ".AppImage",
    "windows-x86_64": "-setup.exe",
}


def find_bundle(folder: Path, suffix: str) -> Path | None:
    """Return the first updater bundle in ``folder`` whose name ends with ``suffix``.

    Args:
        folder: Folder holding the downloaded bundles and their ``.sig`` files.
        suffix: File name ending that identifies the platform's bundle.

    Returns:
        The bundle path, or ``None`` when the platform was not built or not signed.
    """
    for path in sorted(folder.rglob(f"*{suffix}")):
        if path.with_name(path.name + ".sig").exists():
            return path
    return None


def build_manifest(folder: Path, version: str, tag: str, repo: str) -> dict:
    """Assemble the manifest for every platform that has a signed bundle.

    Args:
        folder: Folder holding the downloaded bundles and their ``.sig`` files.
        version: App version without the ``v`` prefix, e.g. ``0.1.0``.
        tag: Release tag the bundles are attached to, e.g. ``desktop-v0.1.0``.
        repo: ``owner/name`` of the GitHub repository.

    Returns:
        The manifest as a dict, ready for ``json.dumps``.

    Raises:
        SystemExit: If no platform has a signed bundle.
    """
    platforms = {}
    for platform, suffix in PLATFORM_SUFFIXES.items():
        bundle = find_bundle(folder, suffix)
        if bundle is None:
            continue
        platforms[platform] = {
            "signature": bundle.with_name(bundle.name + ".sig").read_text().strip(),
            "url": f"https://github.com/{repo}/releases/download/{tag}/{bundle.name.replace(' ', '.')}",
        }
    if not platforms:
        raise SystemExit("no signed updater bundles found")
    return {
        "version": version,
        "notes": f"ACTA desktop {version}",
        "pub_date": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "platforms": platforms,
    }


def main() -> None:
    """Print the manifest for the arguments given on the command line."""
    folder, version, tag, repo = sys.argv[1:5]
    print(json.dumps(build_manifest(Path(folder), version, tag, repo), indent=2))


if __name__ == "__main__":
    main()
