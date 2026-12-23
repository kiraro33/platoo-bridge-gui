"""Self-update of PlatooBridge.exe from this repo's GitHub releases.

The new exe is downloaded next to the running one, checked against the SHA-256 GitHub gives for the release
file, and swapped in by renaming: Windows lets a running exe be renamed, not overwritten. The checksum catches a
broken download; that the file is ours rests on HTTPS and on who can publish releases in the repo.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

REPO = "kiraro33/platoo-bridge-gui"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
PAGE = f"https://github.com/{REPO}/releases/latest"
ASSET = "PlatooBridge.exe"
MAX_BYTES = 200 * 1024 * 1024
FROZEN = getattr(sys, "frozen", False)  # running as the exe; from source there is nothing to swap


def _open(url, timeout):
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "platoo-bridge-updater"}),
                                  timeout=timeout)


def version_key(text):
    """'v1.1.0' -> (1, 1, 0); None if it is not a plain release number."""
    return tuple(map(int, text.lstrip("v").split("."))) if re.fullmatch(r"v?\d+(\.\d+){1,3}", text) else None


def newer_release(release, current):
    """{version, url, sha256, size} from GitHub's release JSON if it is newer than `current`, else None."""
    tag = str(release.get("tag_name"))
    new, old = version_key(tag), version_key(current)
    if not new or not old or new <= old:
        return None
    for a in release.get("assets") or []:
        digest = re.fullmatch(r"sha256:([0-9a-f]{64})", a.get("digest") or "")
        url = f"https://github.com/{REPO}/releases/download/{tag}/{ASSET}"
        if a.get("name") == ASSET and a.get("browser_download_url") == url and digest:
            return {"version": tag.lstrip("v"), "url": url, "sha256": digest.group(1), "size": int(a["size"])}
    return None


def check(current):
    with _open(API, 15) as r:
        return newer_release(json.loads(r.read(2_000_000)), current)


def install(rel, exe, progress=lambda percent: None):
    """Downloads the release and puts it in place of `exe`. On any error `exe` is as it was."""
    exe = Path(exe)
    new, old = exe.with_name(exe.name + ".new"), exe.with_name(exe.name + ".old")
    try:
        sha, done = hashlib.sha256(), 0
        with _open(rel["url"], 60) as r, open(new, "wb") as f:
            while chunk := r.read(1 << 18):
                done += len(chunk)
                if done > min(rel["size"], MAX_BYTES):
                    break
                sha.update(chunk)
                f.write(chunk)
                progress(done * 100 // rel["size"])
        if done != rel["size"] or sha.hexdigest() != rel["sha256"]:
            raise OSError("the downloaded file is damaged (wrong size or SHA-256)")
        old.unlink(missing_ok=True)
        exe.rename(old)
        try:
            new.rename(exe)
        except OSError:
            old.rename(exe)
            raise
    finally:
        new.unlink(missing_ok=True)


def restart(exe):
    # PyInstaller: without this the new exe would look for its files in the old one's temporary folder.
    subprocess.Popen([str(exe)], env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}, close_fds=True)


def remove_old(exe, tries=20):
    """Deletes the exe an update replaced; it may still be closing."""
    old = Path(exe).with_name(Path(exe).name + ".old")
    # shortcut: gives up after 10 s; the next start tries again
    for _ in range(tries):
        try:
            old.unlink(missing_ok=True)
            return
        except OSError:
            time.sleep(0.5)
