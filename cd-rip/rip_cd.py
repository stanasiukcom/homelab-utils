#!/usr/bin/env python3
"""Rip an audio CD to FLAC, tag it from MusicBrainz and file it into the music library.

Pipeline (everything is local until the final copy, so a flaky share cannot corrupt a rip):
  1. unmount the disc (macOS auto-mounts it, which blocks raw access; not needed elsewhere)
  2. read the TOC, compute the MusicBrainz disc ID and look up matching releases
  3. rip every track with cd-paranoia (secure mode) and encode to FLAC in parallel
  4. seed basic tags from the matched release, then `beet import` into a local staging
     library: full tags, embedded front cover, files named
     <Artist>/<Album> (<Year>)/<Artist> - <Album> - NN - <Title>.flac
  5. verify every FLAC, then copy the album to the library (mounting the SMB share if
     needed), checking each file's SHA-256 after the copy and retrying on mismatch

Requires: cd-paranoia, flac, metaflac and beets
  macOS:   brew install beets flac libcdio-paranoia
  Windows: MSYS2 (pacman -S mingw-w64-ucrt-x86_64-libcdio-paranoia mingw-w64-ucrt-x86_64-flac)
           + pip install beets
  Linux:   apt install cdparanoia-libcdio flac beets (or the distro equivalents)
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

IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform == "win32"

HERE = Path(__file__).resolve().parent
BEETS_CONFIG = HERE / "beets-config.yaml"
SMB_URL = os.environ.get("CDRIP_SMB_URL")  # e.g. smb://nas.local/Media (macOS only)
# elsewhere a share is just a path, e.g. \\nas\Media\library\music on Windows: no mounting
_default_library = ("/Volumes/Media/library/music" if IS_MAC
                    else str(Path.home() / "Music" / "library"))
DEFAULT_LIBRARY = Path(os.environ.get("CDRIP_LIBRARY", _default_library))
MB_WS = "https://musicbrainz.org/ws/2"
USER_AGENT = "cd-rip-script/1.0 (personal use)"
STAGING_ROOT = Path.home() / ".local/share/cd-rip/staging"
BEET: list[str] = ["beet"]  # replaced in main() by beet_cmd()


def log(msg: str) -> None:
    print(f"\033[1m==> {msg}\033[0m", flush=True)


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=True, **kw)


INSTALL_HINT = (
    "brew install beets flac libcdio-paranoia" if IS_MAC else
    "install MSYS2 packages mingw-w64-ucrt-x86_64-libcdio-paranoia and "
    "mingw-w64-ucrt-x86_64-flac, then pip install beets" if IS_WIN else
    "install cd-paranoia (libcdio), flac and beets from your package manager"
)


def add_msys2_to_path() -> None:
    """On Windows, let the MSYS2 tools be found without editing PATH by hand."""
    if not IS_WIN or shutil.which("cd-paranoia"):
        return
    roots = [os.environ.get("CDRIP_MSYS2_BIN", ""), r"C:\msys64\ucrt64\bin", r"C:\msys64\mingw64\bin"]
    for d in roots:
        if d and Path(d, "cd-paranoia.exe").exists():
            # appended, so MSYS2 never shadows the Windows Python or other tools
            os.environ["PATH"] = os.environ.get("PATH", "") + os.pathsep + d
            return


def beet_cmd() -> list[str] | None:
    """`beet`, or `python -m beets` when pip put beet.exe outside PATH (common on Windows)."""
    if shutil.which("beet"):
        return ["beet"]
    probe = subprocess.run([sys.executable, "-m", "beets", "version"], capture_output=True)
    return [sys.executable, "-m", "beets"] if probe.returncode == 0 else None


# ---------------------------------------------------------------- setup


def ensure_share(library: Path, smb_url: str | None) -> None:
    if library.is_dir():
        return
    if smb_url and IS_MAC:
        log(f"Mounting {smb_url}")
        subprocess.run(["osascript", "-e", f'mount volume "{smb_url}"'], check=False)
    if not library.is_dir():
        sys.exit(f"Library folder {library} not available — is the share mounted?")


def powershell(script: str) -> str:
    return subprocess.run(["powershell", "-NoProfile", "-Command", script],
                          capture_output=True, text=True).stdout


def find_device() -> str:
    if IS_WIN:
        # one line per optical drive: "E:|True" (drive letter | disc inserted)
        out = powershell("Get-CimInstance Win32_CDROMDrive | "
                         "ForEach-Object { \"$($_.Drive)|$($_.MediaLoaded)\" }")
        drives = [line.split("|") for line in out.split() if "|" in line]
        loaded = [d for d, media in drives if media.strip().lower() == "true"]
        if not loaded:
            sys.exit("No disc found in the drive." if drives else "No CD drive found.")
        return loaded[0]  # cd-paranoia on Windows takes a drive letter, e.g. E:
    if not IS_MAC:
        for dev in ("/dev/cdrom", "/dev/sr0"):
            if Path(dev).exists():
                return dev
        sys.exit("No CD drive found (tried /dev/cdrom, /dev/sr0); pass --device.")
    out = subprocess.run(["drutil", "status"], capture_output=True, text=True).stdout
    m = re.search(r"Name:\s*(/dev/disk\d+)", out)
    if not m or "No Media" in out:
        sys.exit("No disc found in the drive.")
    return m.group(1)


def eject(device: str) -> None:
    if IS_MAC:
        subprocess.run(["drutil", "eject"])
    elif IS_WIN:
        powershell("(New-Object -ComObject Shell.Application).Namespace(17)"
                   f".ParseName('{device}').InvokeVerb('Eject')")
    else:
        subprocess.run(["eject", device])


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


MB_PATIENCE_S = 300  # keep asking a busy MusicBrainz for this long before giving up


def mb_get(url: str) -> dict:
    """GET from MusicBrainz, waiting out the 502/503 answers it gives when overloaded."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    deadline = time.monotonic() + MB_PATIENCE_S
    delay = 2
    while True:
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code not in (502, 503) or time.monotonic() + delay > deadline:
                raise
            if delay == 2:
                print(f"   MusicBrainz is busy ({e.code}); retrying for up to "
                      f"{MB_PATIENCE_S // 60} minutes", flush=True)
        time.sleep(delay)
        delay = min(delay + 2, 10)


def credit(ac: list[dict]) -> str:
    return "".join(c.get("name", "") + c.get("joinphrase", "") for c in ac)


# A release whose track lengths are on average further than this from the disc's TOC is
# a different album, even when MusicBrainz returns it for the disc (fuzzy TOC lookups and
# wrongly attached disc IDs both happen).
LENGTH_TOLERANCE_S = 3.0


def length_diff(medium: dict, tracks: list[tuple[int, int]]) -> float | None:
    """Mean difference in seconds between a medium's track lengths and the TOC (None: unknown)."""
    mb_tracks = medium.get("tracks", [])
    if len(mb_tracks) != len(tracks):
        return None
    # some releases only have lengths on the recordings, not on the tracks
    lengths = [t.get("length") or (t.get("recording") or {}).get("length") for t in mb_tracks]
    pairs = [(ms / 1000, sectors / 75) for ms, (_, sectors) in zip(lengths, tracks) if ms]
    return sum(abs(a - b) for a, b in pairs) / len(pairs) if pairs else None


def pick_medium(rel: dict, disc_id: str,
                tracks: list[tuple[int, int]]) -> tuple[dict | None, float | None]:
    """The medium of `rel` this disc is: the one carrying its disc ID, else the one whose track
    lengths fit the TOC best (discs of one release often have the same number of tracks)."""
    media = [m for m in rel.get("media", []) if len(m.get("tracks", [])) == len(tracks)]
    for m in media:
        if any(d["id"] == disc_id for d in m.get("discs", [])):
            return m, length_diff(m, tracks)
    scored = [(length_diff(m, tracks), m) for m in media]
    scored.sort(key=lambda x: (x[0] is None, x[0] or 0.0))
    return (scored[0][1], scored[0][0]) if scored else (None, None)


def rank_releases(releases: list[dict], disc_id: str,
                  tracks: list[tuple[int, int]]) -> list[dict]:
    """Order releases by how well their track lengths fit the disc and drop the ones that do
    not fit at all, as long as at least one does."""
    for rel in releases:
        _, rel["_diff"] = pick_medium(rel, disc_id, tracks)
    releases = sorted(releases, key=lambda r: (r["_diff"] is None, r["_diff"] or 0.0))
    fitting = [r for r in releases if r["_diff"] is not None and r["_diff"] <= LENGTH_TOLERANCE_S]
    for rel in releases:
        if rel not in fitting:
            note = "track lengths unknown" if rel["_diff"] is None else "track lengths do not match"
            print(f"   {'skipping' if fitting else 'warning'}: {describe(rel)} ({note})")
    return fitting or releases


# Media formats beets is told to ignore (beets-config.yaml, match.ignored_media)
VIDEO_MEDIA = {"DVD", "DVD-Video", "Blu-ray", "HD-DVD", "VHS", "VCD", "SVCD"}


def fetch_release(release_id: str) -> dict:
    return mb_get(f"{MB_WS}/release/{release_id}?inc=recordings+artist-credits+discids&fmt=json")


def pretag(flacs: list[Path], rel: dict, disc_id: str,
           tracks: list[tuple[int, int]]) -> tuple[int, bool]:
    """Write basic tags from the matched release.

    Untagged files give beets a large match distance even for the exact release, so quiet
    mode would skip them; seeding artist/album/title makes the match strong.
    Returns the number of audio discs in the release (0: unknown) and whether this disc is
    reliably one of several of them.
    """
    medium, diff = pick_medium(rel, disc_id, tracks)
    if not medium:
        print("   could not find the matching medium; leaving files untagged for beets")
        return 0, False
    fits = diff is not None and diff <= LENGTH_TOLERANCE_S
    if diff is not None and not fits:
        print(f"   warning: track lengths differ from {rel['title']} by {diff:.0f} s on average")
    audio_discs = [m for m in rel.get("media", []) if m.get("format") not in VIDEO_MEDIA]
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
    disc = f" (disc {medium.get('position', 1)} of {len(audio_discs)})" if len(audio_discs) > 1 else ""
    log(f"Pre-tagged {len(flacs)} files from {rel['title']}{disc} [{rel['id']}]")
    return len(audio_discs), fits and len(audio_discs) > 1


def lookup_releases(disc_id: str, toc: str) -> list[dict]:
    url = f"{MB_WS}/discid/{disc_id}?toc={toc}&cdstubs=no&inc=artist-credits+recordings&fmt=json"
    try:
        return mb_get(url).get("releases", [])
    except urllib.error.HTTPError as e:
        if e.code != 404:
            print(f"   MusicBrainz lookup failed ({e}); falling back to beets search")
    except urllib.error.URLError as e:
        print(f"   MusicBrainz unreachable ({e.reason}); falling back to beets search")
    return []


def describe(rel: dict) -> str:
    artist = "".join(
        c.get("name", "") + c.get("joinphrase", "") for c in rel.get("artist-credit", [])
    )
    fit = f", ±{rel['_diff']:.1f} s" if rel.get("_diff") is not None else ""
    return (
        f"{artist} — {rel.get('title')} ({rel.get('date', '?')}, "
        f"{rel.get('country', '?')}{fit}) [{rel['id']}]"
    )


# ---------------------------------------------------------------- rip / encode


def encode(wav: Path) -> Path:
    flac = wav.with_suffix(".flac")
    run(["flac", "-8", "--verify", "--silent", "-f", "-o", str(flac), str(wav)])
    wav.unlink()
    return flac


SECURE_ATTEMPTS = 3   # fresh cd-paranoia runs per track that must read it perfectly
RETRIES = 20          # paranoia retries without progress before it gives up on a spot


def rip_track(device: str, n: int, sectors: int, wav: Path, secure: bool) -> str | None:
    """Rip one track; return None on success, else a short reason.

    A plain `-z` retries forever, and cd-paranoia can get stuck re-reading a spot it
    would read fine in a fresh run, so retries are capped and every run has a time limit.
    In secure mode `-X` aborts instead of writing imperfect data.
    """
    expected = 44 + sectors * 2352                 # WAV header + raw CD-DA
    seconds = sectors / 75
    cmd = ["cd-paranoia", "-d", device, "-w", f"-z={RETRIES}"]
    if secure:
        cmd.append("-X")
    wav.unlink(missing_ok=True)
    try:
        res = subprocess.run([*cmd, str(n), str(wav)], stderr=subprocess.PIPE, text=True,
                             timeout=max(300, 1.5 * seconds))
    except subprocess.TimeoutExpired:
        return "timed out"
    if res.returncode != 0:
        return f"exit {res.returncode}: {res.stderr.strip().splitlines()[-1:]}"
    if not wav.exists() or wav.stat().st_size != expected:
        return "incomplete output (unreadable sectors)"
    return None


def rip(device: str, tracks: list[tuple[int, int]], workdir: Path) -> list[Path]:
    futures, imperfect = [], []
    with ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as pool:
        for n, (_, sectors) in enumerate(tracks, 1):
            log(f"Ripping track {n}/{len(tracks)}")
            wav = workdir / f"{n:02d}.wav"
            for attempt in range(1, SECURE_ATTEMPTS + 1):
                if not (why := rip_track(device, n, sectors, wav, secure=True)):
                    break
                print(f"   attempt {attempt} failed ({why}); retrying track {n} from scratch")
            else:
                # Every secure run failed: keep the best effort and say so loudly.
                if why := rip_track(device, n, sectors, wav, secure=False):
                    sys.exit(f"cd-paranoia could not read track {n}: {why}")
                print(f"   WARNING: track {n} has sectors that could not be read perfectly")
                imperfect.append(n)
            futures.append(pool.submit(encode, wav))
        log("Finishing FLAC encodes")
        flacs = [f.result() for f in futures]
    if imperfect:
        print(f"   WARNING: imperfect read on track(s) {', '.join(map(str, imperfect))}: "
              "listen for clicks or dropouts")
    return flacs


# ---------------------------------------------------------------- beets


def beets_import(rip_dir: Path, staged_lib: Path, db: Path, library: Path,
                 release_ids: list[str], interactive: bool, audio_discs: int = 0,
                 one_of_many: bool = False) -> None:
    """Tag, fetch art and rename into a *local* staging library.

    audio_discs: audio discs in the release; set as disctotal, which beets would otherwise
    count with the DVD of a CD+DVD release (and file the CD in a "CD1" folder).
    one_of_many: the disc is one disc of a multi-disc release, so the tracks of the other
    discs must not count as missing (otherwise quiet mode skips even the right release).
    """
    # artistdir (inline field) looks at the real library to reuse existing artist folders
    env = {**os.environ, "CDRIP_LIBRARY": str(library)}
    config = BEETS_CONFIG
    if one_of_many:
        text = BEETS_CONFIG.read_text(encoding="utf-8")
        if "missing_tracks: 0.9" in text:
            config = db.parent / "beets-config.yaml"
            config.write_text(text.replace("missing_tracks: 0.9", "missing_tracks: 0.0"),
                              encoding="utf-8")
    cmd = [*BEET, "-c", str(config), "-l", str(db), "-d", str(staged_lib), "import"]
    if not interactive:
        cmd.append("-q")
    if audio_discs:
        cmd += ["--set", f"disctotal={audio_discs}"]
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
    ap.add_argument("--device", help="CD device, e.g. /dev/disk12, E: or /dev/sr0 (default: autodetect)")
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

    global BEET
    add_msys2_to_path()
    for tool in ("cd-paranoia", "flac", "metaflac"):
        if not shutil.which(tool):
            sys.exit(f"{tool} not found — {INSTALL_HINT}")
    BEET = beet_cmd()
    if not BEET:
        sys.exit(f"beets not found — {INSTALL_HINT}")

    try:  # mounted early only so beets can match existing artist-folder spelling
        ensure_share(args.library, args.smb_url)
    except SystemExit:
        print("   library not reachable yet; will retry before copying")
    device = args.device or find_device()
    if IS_MAC:
        subprocess.run(["diskutil", "unmountDisk", device], capture_output=True)

    tracks = read_toc(device)
    disc_id, toc = mb_disc_id(tracks)
    log(f"{len(tracks)} tracks, MusicBrainz disc ID {disc_id}")

    release_ids, releases = args.release, []
    if not release_ids:
        releases = rank_releases(lookup_releases(disc_id, toc), disc_id, tracks)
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
        flacs = rip(device, tracks, rip_dir)
    verify_flacs(flacs)

    audio_discs, one_of_many = 0, False
    if release_ids:
        try:
            # the disc ID lookup already returned the full release; asking MusicBrainz for it
            # again only adds a request that can fail (it answers 503 when busy)
            rel = releases[0] if releases else fetch_release(release_ids[0])
            audio_discs, one_of_many = pretag(flacs, rel, disc_id, tracks)
        except (urllib.error.URLError, KeyError) as e:
            print(f"   pre-tagging failed ({e}); beets will match on its own")
    beets_import(rip_dir, staged_lib, staging / "beets.db", args.library,
                 release_ids, args.interactive, audio_discs, one_of_many)

    if list(rip_dir.glob("*.flac")):
        script = f"py {sys.argv[0]}" if IS_WIN else sys.argv[0]  # .py files may not run directly
        sys.exit(f"beets did not tag the album; ripped FLACs kept in {rip_dir}\n"
                 f"Retry with: {script} --from-dir {rip_dir} -i")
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
        eject(device)


if __name__ == "__main__":
    main()
