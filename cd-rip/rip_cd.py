#!/usr/bin/env python3
"""Rip an audio CD to FLAC, tag it from MusicBrainz and file it into the music library.

Pipeline:
  1. make sure the SMB library share is mounted
  2. unmount the disc (macOS auto-mounts it, which blocks raw access)
  3. read the TOC, compute the MusicBrainz disc ID and look up matching releases
  4. rip every track with cd-paranoia (secure mode) and encode to FLAC in parallel
  5. `beet import` with the disc-ID matches: full tags, embedded front cover, files
     moved to  <Artist>/<Album> (<Year>)/<Artist> - <Album> - NN - <Title>.flac

Requires: brew install beets flac libcdio-paranoia
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
BEETS_CONFIG = HERE / "beets-config.yaml"
SMB_URL = os.environ.get("CDRIP_SMB_URL")  # e.g. smb://nas.local/Media
DEFAULT_LIBRARY = Path(os.environ.get("CDRIP_LIBRARY", "/Volumes/Media/library/music"))
MB_WS = "https://musicbrainz.org/ws/2"
USER_AGENT = "cd-rip-script/1.0 (personal use)"


def log(msg: str) -> None:
    print(f"\033[1m==> {msg}\033[0m", flush=True)


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=True, **kw)


# ---------------------------------------------------------------- setup


def ensure_share(library: Path, smb_url: str | None) -> None:
    if library.is_dir():
        return
    if smb_url:
        log(f"Mounting {smb_url}")
        subprocess.run(["osascript", "-e", f'mount volume "{smb_url}"'], check=False)
    if not library.is_dir():
        sys.exit(f"Library folder {library} not available — is the share mounted?")


def find_device() -> str:
    out = subprocess.run(["drutil", "status"], capture_output=True, text=True).stdout
    m = re.search(r"Name:\s*(/dev/disk\d+)", out)
    if not m or "No Media" in out:
        sys.exit("No disc found in the drive.")
    return m.group(1)


# ---------------------------------------------------------------- TOC / disc ID


def read_toc(device: str) -> list[tuple[int, int]]:
    """Return [(begin_sector, length_sectors), ...] for each audio track."""
    res = subprocess.run(["cd-paranoia", "-Q", "-d", device], capture_output=True, text=True)
    text = res.stdout + res.stderr
    tracks = [
        (int(m.group(2)), int(m.group(1)))
        for m in re.finditer(r"^\s*\d+\.\s+(\d+)\s+\[[^\]]+\]\s+(\d+)\s+\[", text, re.M)
    ]
    if not tracks:
        sys.exit(f"Could not read the disc TOC:\n{text}")
    return tracks


def mb_disc_id(tracks: list[tuple[int, int]]) -> tuple[str, str]:
    """MusicBrainz disc ID and the matching toc string (for fuzzy lookup)."""
    offsets = [begin + 150 for begin, _ in tracks]
    leadout = tracks[-1][0] + tracks[-1][1] + 150
    data = f"{1:02X}{len(tracks):02X}{leadout:08X}"
    data += "".join(f"{(offsets[i] if i < len(offsets) else 0):08X}" for i in range(99))
    digest = base64.b64encode(hashlib.sha1(data.encode()).digest()).decode()
    disc_id = digest.replace("+", ".").replace("/", "_").replace("=", "-")
    toc = "+".join(map(str, [1, len(tracks), leadout, *offsets]))
    return disc_id, toc


def lookup_releases(disc_id: str, toc: str) -> list[dict]:
    url = f"{MB_WS}/discid/{disc_id}?toc={toc}&cdstubs=no&inc=artist-credits&fmt=json"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r).get("releases", [])
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return []
            if e.code not in (502, 503) or attempt == 4:
                print(f"   MusicBrainz lookup failed ({e}); falling back to beets search")
                return []
        except urllib.error.URLError as e:
            print(f"   MusicBrainz unreachable ({e.reason}); falling back to beets search")
            return []
        time.sleep(2 * (attempt + 1))
    return []


def describe(rel: dict) -> str:
    artist = "".join(
        c.get("name", "") + c.get("joinphrase", "") for c in rel.get("artist-credit", [])
    )
    return (
        f"{artist} — {rel.get('title')} ({rel.get('date', '?')}, "
        f"{rel.get('country', '?')}) [{rel['id']}]"
    )


# ---------------------------------------------------------------- rip / encode


def encode(wav: Path) -> Path:
    flac = wav.with_suffix(".flac")
    run(["flac", "-8", "--verify", "--silent", "-f", "-o", str(flac), str(wav)])
    wav.unlink()
    return flac


def rip(device: str, n_tracks: int, workdir: Path) -> list[Path]:
    futures = []
    with ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as pool:
        for n in range(1, n_tracks + 1):
            log(f"Ripping track {n}/{n_tracks}")
            wav = workdir / f"{n:02d}.wav"
            # -z: retry indefinitely on bad sectors instead of skipping them
            res = subprocess.run(
                ["cd-paranoia", "-d", device, "-w", "-z", str(n), str(wav)],
                stderr=subprocess.PIPE,
                text=True,
            )
            if res.returncode != 0 or not wav.exists():
                sys.exit(f"cd-paranoia failed on track {n}:\n{res.stderr[-2000:]}")
            if re.search(r"(skip|V|!)\s*$", res.stderr, re.M):
                print(f"   warning: paranoia reported read problems on track {n}")
            futures.append(pool.submit(encode, wav))
        log("Finishing FLAC encodes")
        return [f.result() for f in futures]


# ---------------------------------------------------------------- beets


def beets_import(workdir: Path, library: Path, release_ids: list[str], interactive: bool) -> None:
    env = {**os.environ, "CDRIP_LIBRARY": str(library)}
    cmd = ["beet", "-c", str(BEETS_CONFIG), "-d", str(library), "import"]
    if not interactive:
        cmd.append("-q")
    for rid in release_ids:
        cmd += ["-S", rid]
    cmd.append(str(workdir))
    log("Tagging with beets: " + " ".join(cmd))
    run(cmd, env=env)


# ---------------------------------------------------------------- main


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--device", help="CD device, e.g. /dev/disk12 (default: autodetect)")
    ap.add_argument("--library", type=Path, default=DEFAULT_LIBRARY,
                    help="music library root (env CDRIP_LIBRARY)")
    ap.add_argument("--smb-url", default=SMB_URL,
                    help="share to mount if the library is missing (env CDRIP_SMB_URL)")
    ap.add_argument("--release", action="append", default=[], help="force a MusicBrainz release ID")
    ap.add_argument("-i", "--interactive", action="store_true",
                    help="let beets ask when the match is not certain (default: quiet, skip unsure)")
    ap.add_argument("--eject", action="store_true", help="eject the disc when done")
    args = ap.parse_args()

    for tool in ("cd-paranoia", "flac", "beet"):
        if not shutil.which(tool):
            sys.exit(f"{tool} not found — brew install beets flac libcdio-paranoia")

    ensure_share(args.library, args.smb_url)
    device = args.device or find_device()
    subprocess.run(["diskutil", "unmountDisk", device], capture_output=True)

    tracks = read_toc(device)
    disc_id, toc = mb_disc_id(tracks)
    log(f"{len(tracks)} tracks, MusicBrainz disc ID {disc_id}")

    release_ids = args.release
    if not release_ids:
        releases = lookup_releases(disc_id, toc)
        for rel in releases:
            print("   " + describe(rel))
        release_ids = [r["id"] for r in releases]
        if not releases:
            print("   no disc-ID match; beets will search by track lengths/names")

    staging_root = Path(tempfile.mkdtemp(prefix="cdrip-"))
    workdir = staging_root / disc_id
    workdir.mkdir()
    rip(device, len(tracks), workdir)
    beets_import(workdir, args.library, release_ids, args.interactive)

    leftovers = list(workdir.glob("*.flac"))
    if leftovers:
        sys.exit(f"beets did not import the album; untagged FLACs kept in {workdir}\n"
                 f"Re-run tagging with: beet -c {BEETS_CONFIG} import {workdir}")
    shutil.rmtree(staging_root, ignore_errors=True)
    log("Done")
    if args.eject:
        subprocess.run(["drutil", "eject"])


if __name__ == "__main__":
    main()
