#!/usr/bin/env python3
"""Rip an audio CD to FLAC, tag it from MusicBrainz and file it into the music library.

Pipeline (everything is local until the final copy, so a flaky share cannot corrupt a rip):
  1. unmount the disc (macOS auto-mounts it, which blocks raw access)
  2. read the TOC, compute the MusicBrainz disc ID and look up matching releases
  3. rip every track with cd-paranoia (secure mode) and encode to FLAC in parallel
  4. seed basic tags from the matched release, then `beet import` into a local staging
     library: full tags, embedded front cover, files named
     <Artist>/<Album> (<Year>)/<Artist> - <Album> - NN - <Title>.flac
  5. verify every FLAC, then copy the album to the library (mounting the SMB share if
     needed), checking each file's SHA-256 after the copy and retrying on mismatch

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
STAGING_ROOT = Path.home() / ".local/share/cd-rip/staging"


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


def mb_get(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code not in (502, 503) or attempt == 4:
                raise
        time.sleep(2 * (attempt + 1))
    raise RuntimeError("unreachable")


def credit(ac: list[dict]) -> str:
    return "".join(c.get("name", "") + c.get("joinphrase", "") for c in ac)


def pretag(flacs: list[Path], release_id: str, disc_id: str) -> None:
    """Write basic tags from the disc-ID-matched release.

    Untagged files give beets a large match distance even for the exact release, so quiet
    mode would skip them; seeding artist/album/title makes the match strong.
    """
    rel = mb_get(f"{MB_WS}/release/{release_id}?inc=recordings+artist-credits+discids&fmt=json")
    media = rel.get("media", [])
    medium = next((m for m in media if any(d["id"] == disc_id for d in m.get("discs", []))), None)
    medium = medium or next((m for m in media if len(m.get("tracks", [])) == len(flacs)), None)
    if not medium:
        print("   could not find the matching medium; leaving files untagged for beets")
        return
    albumartist = credit(rel.get("artist-credit", []))
    for flac, track in zip(sorted(flacs), medium["tracks"]):
        tags = {
            "ALBUM": rel["title"],
            "ALBUMARTIST": albumartist,
            "ARTIST": credit(track.get("artist-credit", [])) or albumartist,
            "TITLE": track["title"],
            "TRACKNUMBER": str(track["position"]),
            "TRACKTOTAL": str(len(medium["tracks"])),
            "DISCNUMBER": str(medium.get("position", 1)),
        }
        cmd = ["metaflac", *(f"--remove-tag={k}" for k in tags)]
        cmd += [f"--set-tag={k}={v}" for k, v in tags.items()]
        run([*cmd, str(flac)])
    log(f"Pre-tagged {len(flacs)} files from {rel['title']} [{release_id}]")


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


def beets_import(rip_dir: Path, staged_lib: Path, db: Path, library: Path,
                 release_ids: list[str], interactive: bool) -> None:
    """Tag, fetch art and rename into a *local* staging library."""
    # artistdir (inline field) looks at the real library to reuse existing artist folders
    env = {**os.environ, "CDRIP_LIBRARY": str(library)}
    cmd = ["beet", "-c", str(BEETS_CONFIG), "-l", str(db), "-d", str(staged_lib), "import"]
    if not interactive:
        cmd.append("-q")
    for rid in release_ids:
        cmd += ["-S", rid]
    cmd.append(str(rip_dir))
    log("Tagging with beets: " + " ".join(cmd))
    run(cmd, env=env)


# ---------------------------------------------------------------- verify / publish


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_flacs(files: list[Path]) -> None:
    log(f"Verifying {len(files)} FLAC files")
    bad = [f for f in files if subprocess.run(["flac", "-t", "-s", str(f)],
                                              capture_output=True).returncode != 0]
    if bad:
        raise SystemExit("FLAC verification failed: " + ", ".join(f.name for f in bad))


def publish(staged_lib: Path, library: Path, replace: bool) -> list[Path]:
    """Copy the finished album to the library, checksum-verified, retrying flaky writes."""
    files = sorted(p for p in staged_lib.rglob("*") if p.is_file())
    pairs = [(src, library / src.relative_to(staged_lib)) for src in files]
    existing = [dest for _, dest in pairs if dest.exists()]
    if existing and not replace:
        raise SystemExit(f"{existing[0].parent} already has {len(existing)} of these files; "
                         "re-run with --replace to overwrite")
    log(f"Copying {len(pairs)} files to {library}")
    for src, dest in pairs:
        want = sha256(src)
        part = dest.with_name(f".{dest.name}.part")
        for attempt in range(1, 6):
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, part)
                if sha256(part) == want:
                    part.replace(dest)
                    break
                print(f"   checksum mismatch on {dest.name} (attempt {attempt})")
            except OSError as e:
                print(f"   copy of {dest.name} failed (attempt {attempt}): {e}")
            time.sleep(2 * attempt)
        else:
            part.unlink(missing_ok=True)
            raise SystemExit(f"could not copy {src} to the library")
    return [dest for _, dest in pairs]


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
    ap.add_argument("--replace", action="store_true",
                    help="overwrite files that already exist in the library")
    ap.add_argument("--eject", action="store_true", help="eject the disc when done")
    ap.add_argument("--from-dir", type=Path,
                    help="skip ripping; tag and import FLACs already ripped from the inserted disc")
    args = ap.parse_args()

    for tool in ("cd-paranoia", "flac", "metaflac", "beet"):
        if not shutil.which(tool):
            sys.exit(f"{tool} not found — brew install beets flac libcdio-paranoia")

    try:  # mounted early only so beets can match existing artist-folder spelling
        ensure_share(args.library, args.smb_url)
    except SystemExit:
        print("   library not reachable yet; will retry before copying")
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

    # Everything up to the final copy happens on local disk; the share is only written once.
    staging = STAGING_ROOT / disc_id
    rip_dir, staged_lib = staging / "rip", staging / "library"
    if args.from_dir:
        sources = sorted(args.from_dir.glob("*.flac"))
        if len(sources) != len(tracks):
            sys.exit(f"{args.from_dir} has {len(sources)} FLACs but the disc has {len(tracks)} tracks")
        # copy aside first: --from-dir may point inside the staging folder we reset below
        held = Path(tempfile.mkdtemp(prefix="cdrip-"))
        sources = [Path(shutil.copy2(f, held / f.name)) for f in sources]
        shutil.rmtree(staging, ignore_errors=True)
        rip_dir.mkdir(parents=True)
        flacs = [Path(shutil.move(f, rip_dir / f.name)) for f in sources]
        held.rmdir()
    else:
        shutil.rmtree(staging, ignore_errors=True)
        rip_dir.mkdir(parents=True)
        flacs = rip(device, len(tracks), rip_dir)
    verify_flacs(flacs)

    if release_ids:
        try:
            pretag(flacs, release_ids[0], disc_id)
        except (urllib.error.URLError, KeyError) as e:
            print(f"   pre-tagging failed ({e}); beets will match on its own")
    beets_import(rip_dir, staged_lib, staging / "beets.db", args.library,
                 release_ids, args.interactive)

    if list(rip_dir.glob("*.flac")):
        sys.exit(f"beets did not tag the album; ripped FLACs kept in {rip_dir}\n"
                 f"Retry with: {sys.argv[0]} --from-dir {rip_dir} -i")
    staged = sorted(staged_lib.rglob("*.flac"))
    verify_flacs(staged)

    ensure_share(args.library, args.smb_url)
    try:
        published = publish(staged_lib, args.library, args.replace)
    except SystemExit as e:
        sys.exit(f"{e}\nTagged album kept in {staged_lib}")
    shutil.rmtree(staging, ignore_errors=True)
    log(f"Done: {published[0].parent}")
    if args.eject:
        subprocess.run(["drutil", "eject"])


if __name__ == "__main__":
    main()
