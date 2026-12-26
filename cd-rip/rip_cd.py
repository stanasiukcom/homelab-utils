#!/usr/bin/env python3
"""Rip an audio CD to FLAC, tag it from MusicBrainz and file it into the music library.

Pipeline (everything is local until the final copy, so a flaky share cannot corrupt a rip):
  1. unmount the disc (macOS auto-mounts it, which blocks raw access; not needed elsewhere)
  2. read the TOC, compute the MusicBrainz disc ID and look up matching releases
  3. when AccurateRip knows the disc: read it once at full speed, check every track's
     checksum against AccurateRip and re-rip only mismatches in secure mode; otherwise rip
     every track with cd-paranoia (secure mode). FLAC encoding runs in parallel
  4. seed basic tags from the matched release, then `beet import` into a local staging
     library: full tags, embedded front cover, files named
     <Artist>/<Album> (<Year>)/<Artist> - <Album> - NN - <Title>.flac
  5. verify every FLAC, then copy the album to the library (mounting the SMB share if
     needed), checking each file's SHA-256 after the copy and retrying on mismatch

Requires: cd-paranoia, flac, metaflac and beets (numpy for the AccurateRip fast path)
  macOS:   brew install beets flac libcdio-paranoia
  Windows: MSYS2 (pacman -S mingw-w64-ucrt-x86_64-libcdio-paranoia mingw-w64-ucrt-x86_64-flac)
           + pip install beets
  Linux:   apt install cdparanoia-libcdio flac beets (or the distro equivalents)
"""

from __future__ import annotations

import argparse
import base64
import functools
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

try:
    import numpy as np  # AccurateRip checksums; without it every rip uses secure mode
except ImportError:
    np = None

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


def release_drive(device: str) -> None:
    """Unmount the disc: macOS mounts an audio CD, and remounts it between reads, which
    leaves cd-paranoia unable to open the drive ("Resource busy")."""
    if IS_MAC:
        subprocess.run(["diskutil", "unmountDisk", device], capture_output=True)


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


def releases_in_library(library: Path, releases: list[dict]) -> set[str]:
    """IDs of these candidate releases that other discs in the library are tagged with.

    Discs of one set are looked up separately, and when several releases fit equally
    (pressings with different catalog numbers) each disc could get a different one; a
    media server may then show the discs as separate albums. Only the artist's folder and
    album folders named like the release are looked at, so this stays quick on a share.
    """
    def key(text: str) -> str:                  # "AC/DC" and the folder "AC_DC" compare equal
        return re.sub(r"[\W_]+", "", text.casefold())

    wanted = {r["id"] for r in releases}
    artists = {key(credit(r.get("artist-credit", []))) for r in releases}
    titles = {key(r.get("title", "")) for r in releases}
    found: set[str] = set()
    try:
        for artist_dir in library.iterdir():
            if key(artist_dir.name) not in artists or not artist_dir.is_dir():
                continue
            for album in artist_dir.iterdir():
                if not any(key(album.name).startswith(t) for t in titles if t) or not album.is_dir():
                    continue
                for folder in [album, *(d for d in album.iterdir() if d.is_dir())]:
                    flac = next(folder.glob("*.flac"), None)
                    if not flac:
                        continue
                    out = subprocess.run(["metaflac", "--show-tag=MUSICBRAINZ_ALBUMID", str(flac)],
                                         capture_output=True, text=True).stdout
                    found.update(v for v in re.findall(r"=(\S+)", out) if v in wanted)
    except OSError:
        pass                                     # share not mounted yet: nothing to match
    return found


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
    """WAV -> verified FLAC. The FLAC appears under its final name only once complete, so
    an existing NN.flac always means a finished track (what resuming relies on)."""
    flac = wav.with_suffix(".flac")
    part = wav.with_name(f"{wav.stem}.part.flac")
    run(["flac", "-8", "--verify", "--silent", "-f", "-o", str(part), str(wav)])
    part.replace(flac)
    wav.unlink()
    return flac


def finished_tracks(workdir: Path, n_tracks: int) -> dict[int, Path]:
    return {t: f for t in range(1, n_tracks + 1) if (f := workdir / f"{t:02d}.flac").exists()}


def load_results(workdir: Path) -> dict[int, str]:
    try:
        return {int(k): v for k, v in json.loads((workdir.parent / "results.json").read_text()).items()}
    except (OSError, ValueError):
        return {}


def save_result(workdir: Path, t: int, text: str) -> None:
    results = load_results(workdir)
    results[t] = text
    (workdir.parent / "results.json").write_text(json.dumps(results, indent=1))


SECURE_ATTEMPTS = 3   # fresh cd-paranoia runs per track that must read it perfectly
RETRIES = 20          # paranoia retries without progress before it gives up on a spot


def rip_track(device: str, n: int, sectors: int, wav: Path, secure: bool,
              offset: int = 0) -> str | None:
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
    if offset:
        cmd += ["-O", str(offset)]                 # drive read offset, in samples
    wav.unlink(missing_ok=True)
    release_drive(device)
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
    done = finished_tracks(workdir, len(tracks))
    with ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as pool:
        for n, (_, sectors) in enumerate(tracks, 1):
            if n in done:
                futures.append(pool.submit(lambda f: f, done[n]))
                continue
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
            save_result(workdir, n, "secure rip" if n not in imperfect else "imperfect read")
            futures.append(pool.submit(encode, wav))
        log("Finishing FLAC encodes")
        flacs = [f.result() for f in futures]
    if imperfect:
        print(f"   WARNING: imperfect read on track(s) {', '.join(map(str, imperfect))}: "
              "listen for clicks or dropouts")
    return flacs


# ---------------------------------------------------------------- AccurateRip
#
# Fast path: read the whole disc once at full speed without paranoia's re-reads, then check
# every track against the AccurateRip database of other people's rips of the same pressing.
# A matching checksum proves the track bit-perfect; any track that does not match (or a disc
# AccurateRip does not know) is ripped again in secure mode, so nothing is ever less safe
# than the secure path, only faster when the disc is known.

AR_FRAME = 588                       # samples per CD sector
AR_SKIP = 5 * AR_FRAME               # AccurateRip ignores 5 sectors at the disc's start and end
AR_OFFSET_RANGE = 3000               # drive read offsets searched, in samples (+/-)
OFFSETS_FILE = STAGING_ROOT.parent / "drive-offsets.json"
DRIVE_OFFSETS_URL = "http://www.accuraterip.com/accuraterip/DriveOffsets.bin"


def accuraterip_ids(tracks: list[tuple[int, int]]) -> tuple[int, int, int]:
    offsets = [begin for begin, _ in tracks]
    leadout = tracks[-1][0] + tracks[-1][1]
    id1 = (sum(offsets) + leadout) & 0xFFFFFFFF
    id2 = (sum(max(o, 1) * i for i, o in enumerate(offsets, 1))
           + leadout * (len(tracks) + 1)) & 0xFFFFFFFF
    digits = sum(sum(map(int, str((o + 150) // 75))) for o in offsets)
    seconds = (leadout + 150) // 75 - (offsets[0] + 150) // 75
    cddb = ((digits % 255) << 24) | (seconds << 8) | len(tracks)
    return id1, id2, cddb


def accuraterip_lookup(tracks: list[tuple[int, int]]) -> list[dict[int, int]] | None:
    """Per track, {checksum: confidence} from AccurateRip; None when the disc is unknown."""
    id1, id2, cddb = accuraterip_ids(tracks)
    n = len(tracks)
    url = (f"http://www.accuraterip.com/accuraterip/{id1 & 0xF:x}/{id1 >> 4 & 0xF:x}/"
           f"{id1 >> 8 & 0xF:x}/dBAR-{n:03d}-{id1:08x}-{id2:08x}-{cddb:08x}.bin")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=20) as r:
            data = r.read()
    except (urllib.error.URLError, OSError):
        return None                                    # 404: not in the database
    sums: list[dict[int, int]] = [{} for _ in range(n)]
    pos = 0
    while pos + 13 <= len(data):                       # one block per pressing/submission set
        count = data[pos]
        ids = tuple(int.from_bytes(data[pos + i:pos + i + 4], "little") for i in (1, 5, 9))
        pos += 13
        if count != n or ids != (id1, id2, cddb):
            pos += 9 * count
            continue
        for t in range(n):
            conf = data[pos]
            crc = int.from_bytes(data[pos + 1:pos + 5], "little")
            if conf:
                sums[t][crc] = sums[t].get(crc, 0) + conf
            pos += 9
    return sums if any(sums) else None


def ar_checksums(samples, first: bool, last: bool) -> tuple[int, int]:
    """AccurateRip v1 and v2 checksums of one track (samples: uint32 stereo frames)."""
    n = len(samples)
    lo = AR_SKIP - 1 if first else 0                  # multipliers lo..hi (1-based) count
    hi = n - AR_SKIP if last else n
    v1 = v2hi = 0
    chunk = 1 << 22
    for start in range(max(lo, 1) - 1, hi, chunk):
        stop = min(start + chunk, hi)
        mult = np.arange(start + 1, stop + 1, dtype=np.uint64)
        prod = samples[start:stop].astype(np.uint64) * mult
        v1 += int(prod.sum(dtype=np.uint64))
        v2hi += int((prod >> np.uint64(32)).sum(dtype=np.uint64))
    v1 &= 0xFFFFFFFF
    return v1, (v1 + v2hi) & 0xFFFFFFFF


def ar_v1_all_offsets(disc, begin: int, n: int, radius: int):
    """v1 checksum of a middle track read at every offset in [-radius, radius], in one pass.

    sum_i i*x[a+i-1] over a window starting at a equals S2 - (a-1)*S1, where S1 and S2 are
    window sums of x[j] and j*x[j], so prefix sums give every offset at once.
    """
    x = disc[begin - radius:begin + n + radius].astype(np.uint64)
    j = np.arange(len(x), dtype=np.uint64)
    p1 = np.concatenate(([np.uint64(0)], np.cumsum(x, dtype=np.uint64)))
    p2 = np.concatenate(([np.uint64(0)], np.cumsum(j * x, dtype=np.uint64)))
    a = np.arange(1, 2 * radius + 1, dtype=np.uint64)  # window starts for offsets -radius+1..radius
    s1, s2 = p1[a + np.uint64(n)] - p1[a], p2[a + np.uint64(n)] - p2[a]
    return (s2 - (a - np.uint64(1)) * s1) & np.uint64(0xFFFFFFFF)


def norm_drive(name: str) -> str:
    """'HL-DT-ST -  BD-RE BU40N' (AccurateRip) and 'HL-DT-ST BD-RE BU40N' compare equal."""
    name = re.sub(r"\s+-\s+", " ", name)
    name = re.sub(r"\s+(USB|SCSI CdRom|ATA)\s+Device$", "", name, flags=re.I)
    return " ".join(name.upper().split())


@functools.lru_cache(maxsize=1)
def accuraterip_drive_offsets() -> list[tuple[str, int, int]]:
    """AccurateRip's drive list: (normalised name, read offset, submissions)."""
    try:
        req = urllib.request.Request(DRIVE_OFFSETS_URL, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=20) as r:
            data = r.read()
    except (urllib.error.URLError, OSError):
        return []
    rows = []
    for i in range(0, len(data) - 68, 69):            # 69-byte records
        rec = data[i:i + 69]
        name = rec[2:34].split(b"\0")[0].decode("latin-1")
        rows.append((norm_drive(name), int.from_bytes(rec[0:2], "little", signed=True),
                     int.from_bytes(rec[34:38], "little")))
    return rows


def known_drive_offset(model: str, rows: list[tuple[str, int, int]]) -> int | None:
    """The offset AccurateRip's submitters agree on for this drive model."""
    weights: dict[int, int] = {}
    for name, off, subs in rows:
        if name == norm_drive(model):
            weights[off] = weights.get(off, 0) + max(subs, 1)
    return max(weights, key=weights.get) if weights else None


def find_read_offset(disc, tracks: list[tuple[int, int]], ar: list[dict[int, int]],
                     candidates: list[int] = ()) -> int | None:
    """The drive's read offset: the shift at which middle tracks match AccurateRip.

    v1 checksums are searched at every offset in one pass; discs whose AccurateRip entry
    holds only v2 checksums are tried at the offsets real drives have (candidates). A disc
    often matches at more than one offset (AccurateRip also holds rips made without offset
    correction, or of other pressings); the offset with the most confidence wins.
    """
    middle = [i for i in range(1, len(tracks) - 1) if ar[i]]
    shortest = sorted(middle, key=lambda i: tracks[i][1])     # cheapest to check
    need = min(2, len(middle))

    def pick(votes: dict[int, list[int]]) -> int | None:
        agreed = sorted(((sum(c), o) for o, c in votes.items() if len(c) >= need), reverse=True)
        if not agreed or (len(agreed) > 1 and agreed[0][0] == agreed[1][0]):
            return None
        return agreed[0][1]

    votes: dict[int, list[int]] = {}
    for i in shortest[:4]:
        begin, length = tracks[i][0] * AR_FRAME, tracks[i][1] * AR_FRAME
        crcs = ar_v1_all_offsets(disc, begin, length, AR_OFFSET_RANGE)
        hits = np.nonzero(np.isin(crcs, np.array(list(ar[i]), dtype=np.uint64)))[0]
        for h in hits.tolist():
            votes.setdefault(h - AR_OFFSET_RANGE + 1, []).append(ar[i][int(crcs[h])])
    if (found := pick(votes)) is not None:
        return found
    votes = {}
    for off in dict.fromkeys([0, *candidates]):
        for i in shortest[:2]:
            begin, length = tracks[i][0] * AR_FRAME, tracks[i][1] * AR_FRAME
            if conf := ar[i].get(ar_checksums(shifted(disc, begin, length, off), False, False)[1]):
                votes.setdefault(off, []).append(conf)
    return pick(votes)


def drive_model(device: str) -> str:
    try:
        if IS_MAC:
            out = subprocess.run(["diskutil", "info", device], capture_output=True, text=True).stdout
            m = re.search(r"Device / Media Name:\s*(.+)", out)
            return m.group(1).strip() if m else "default"
        if IS_WIN:
            name = powershell("(Get-CimInstance Win32_CDROMDrive | Where-Object Drive -eq "
                              f"'{device}').Caption").strip()
            return name or "default"
        dev = Path(device).resolve().name
        parts = [Path(f"/sys/block/{dev}/device/{f}").read_text().strip() for f in ("vendor", "model")]
        return " ".join(parts) or "default"
    except OSError:
        return "default"


def load_offsets() -> dict[str, int]:
    try:
        return json.loads(OFFSETS_FILE.read_text())
    except (OSError, ValueError):
        return {}


def save_offset(model: str, offset: int) -> None:
    offsets = load_offsets()
    offsets[model] = offset
    OFFSETS_FILE.parent.mkdir(parents=True, exist_ok=True)
    OFFSETS_FILE.write_text(json.dumps(offsets, indent=2))


def wav_header(n_samples: int) -> bytes:
    size = n_samples * 4
    return (b"RIFF" + (36 + size).to_bytes(4, "little") + b"WAVEfmt "
            + (16).to_bytes(4, "little") + (1).to_bytes(2, "little") + (2).to_bytes(2, "little")
            + (44100).to_bytes(4, "little") + (44100 * 4).to_bytes(4, "little")
            + (4).to_bytes(2, "little") + (16).to_bytes(2, "little")
            + b"data" + size.to_bytes(4, "little"))


def shifted(disc, begin: int, n: int, offset: int):
    """Samples begin+offset .. begin+offset+n of the disc; silence beyond either end."""
    lo, hi = begin + offset, begin + offset + n
    if lo >= 0 and hi <= len(disc):
        return disc[lo:hi]
    out = np.zeros(n, dtype=np.uint32)
    src_lo, src_hi = max(lo, 0), min(hi, len(disc))
    out[src_lo - lo:src_hi - lo] = disc[src_lo:src_hi]
    return out


def read_disc(device: str, tracks: list[tuple[int, int]], wav: Path) -> bool:
    """Read every track in one pass at full speed (no paranoia); True when complete."""
    sectors = tracks[-1][0] + tracks[-1][1] - tracks[0][0]
    expected = 44 + sectors * 2352
    seconds = sectors / 75
    wav.unlink(missing_ok=True)
    release_drive(device)
    proc = subprocess.Popen(["cd-paranoia", "-d", device, "-w", "-Z", f"1-{len(tracks)}", str(wav)],
                            stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + max(600, seconds)
    while proc.poll() is None:
        if time.monotonic() > deadline:
            proc.kill()
            proc.wait()
            print("\n   full-speed read timed out")
            return False
        done = wav.stat().st_size if wav.exists() else 0
        print(f"\r   {100 * done / expected:5.1f}%", end="", flush=True)
        time.sleep(2)
    print(f"\r   100.0%")
    return proc.returncode == 0 and wav.exists() and wav.stat().st_size == expected


def rip_fast(device: str, tracks: list[tuple[int, int]], workdir: Path,
             ar: list[dict[int, int]], offset: int | None) -> list[Path] | None:
    """Full-speed rip verified by AccurateRip; None (nothing written) to use secure mode."""
    model = drive_model(device)
    explicit = offset is not None
    if offset is None:
        offset = load_offsets().get(model)
    n_tracks = len(tracks)
    done = finished_tracks(workdir, n_tracks)
    if len(done) == n_tracks:
        return [done[t] for t in range(1, n_tracks + 1)]
    # beside rip/, not in it: beets imports everything in rip/
    disc_wav, disc_ok = workdir.parent / "disc.wav", workdir.parent / "disc.ok"
    if disc_ok.exists() and disc_wav.exists():
        log("Reusing the full-speed read from the previous run")
    else:
        log("Reading the disc at full speed (verified with AccurateRip afterwards)")
        started = time.monotonic()
        if not read_disc(device, tracks, disc_wav):
            disc_wav.unlink(missing_ok=True)
            print("   full-speed read failed; using secure mode")
            return None
        disc_ok.touch()               # complete: a rerun of this disc can use it again
        print(f"   read in {(time.monotonic() - started) / 60:.1f} min")
    disc = np.memmap(disc_wav, dtype="<u4", mode="r", offset=44)
    base = tracks[0][0] * AR_FRAME                      # the read starts at track 1
    rel = [((b * AR_FRAME) - base, n * AR_FRAME) for b, n in tracks]

    def known_offsets() -> list[int]:
        return sorted({off for _, off, _ in accuraterip_drive_offsets()})

    if offset is None and (offset := known_drive_offset(model, accuraterip_drive_offsets())) is not None:
        save_offset(model, offset)
        print(f"   read offset of {model}: {offset:+d} samples (from AccurateRip's drive list)")
    if offset is None:
        offset = find_read_offset(disc, [(b // AR_FRAME, n // AR_FRAME) for b, n in rel], ar,
                                  known_offsets())
        if offset is None:
            disc = None               # the read is kept for a rerun (e.g. with --read-offset)
            print(f"   could not work out the read offset of {model} from this disc; "
                  "using secure mode")
            return None
        save_offset(model, offset)
        print(f"   read offset of {model}: {offset:+d} samples (saved)")

    def confidence(i: int, samples) -> int:
        return max(ar[i].get(c, 0) for c in ar_checksums(samples, i == 0, i == n_tracks - 1))

    middle = list(enumerate(rel))[1:-1][:2]
    if not explicit and middle and not any(confidence(i, shifted(disc, b, n, offset))
                                           for i, (b, n) in middle):
        # a remembered offset that fits nothing (another drive with the same name?): look again
        found = find_read_offset(disc, [(b // AR_FRAME, n // AR_FRAME) for b, n in rel], ar,
                                 known_offsets())
        if found is not None and found != offset:
            print(f"   read offset {offset:+d} does not fit this disc; using {found:+d} (saved)")
            offset = found
            save_offset(model, offset)
    redo, accurate = [], 0
    for i, (begin, n) in enumerate(rel):
        if i + 1 in done:
            continue
        samples = shifted(disc, begin, n, offset)
        conf = confidence(i, samples)
        wav = workdir / f"{i + 1:02d}.wav"
        if conf:
            with open(wav, "wb") as f:
                f.write(wav_header(n))
                f.write(np.ascontiguousarray(samples).tobytes())
            save_result(workdir, i + 1, f"accurate (confidence {conf})")
            accurate += 1
        else:
            redo.append(i + 1)
    samples = disc = None          # drop the memory map first: Windows cannot delete a mapped file
    todo = n_tracks - len(done)
    print(f"   AccurateRip: {accurate} of {todo} tracks accurate"
          + (f" ({len(done)} finished earlier)" if done else "")
          + (f"; re-ripping {', '.join(map(str, redo))} in secure mode" if redo else ""))

    with ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as pool:
        # encode the accurate tracks while the drive re-reads the others
        pending = [pool.submit(encode, workdir / f"{t:02d}.wav")
                   for t in range(1, n_tracks + 1) if t not in done and t not in redo]
        for t in redo:
            wav = workdir / f"{t:02d}.wav"
            log(f"Re-ripping track {t}/{n_tracks} in secure mode")
            save_result(workdir, t, secure_reread(device, tracks, t, wav, offset, ar[t - 1]))
            pending.append(pool.submit(encode, wav))
        for f in pending:
            f.result()
    disc_wav.unlink(missing_ok=True)
    disc_ok.unlink(missing_ok=True)
    results = load_results(workdir)
    for t in range(1, n_tracks + 1):
        print(f"   {t:2d}: {results.get(t, 'finished earlier')}")
    return [workdir / f"{t:02d}.flac" for t in range(1, n_tracks + 1)]


def secure_reread(device: str, tracks: list[tuple[int, int]], t: int, wav: Path,
                  offset: int, sums: dict[int, int]) -> str:
    """Rip track t in secure mode with the read offset applied; describe the result.

    cd-paranoia cannot shift a read past the disc's edge, so the first track (negative
    offset) and the last (positive) are read unshifted and shifted here, padded with silence.
    """
    n_tracks, sectors = len(tracks), tracks[t - 1][1]
    edge = (t == 1 and offset < 0) or (t == n_tracks and offset > 0)
    for attempt in range(1, SECURE_ATTEMPTS + 1):
        why = rip_track(device, t, sectors, wav, secure=True, offset=0 if edge else offset)
        if not why:
            break
        print(f"   attempt {attempt} failed ({why}); retrying track {t} from scratch")
    else:
        if why := rip_track(device, t, sectors, wav, secure=False, offset=0 if edge else offset):
            sys.exit(f"cd-paranoia could not read track {t}: {why}")
        print(f"   WARNING: track {t} has sectors that could not be read perfectly")
    raw = np.fromfile(wav, dtype="<u4", offset=44)
    if edge:
        raw = shifted(raw, 0, len(raw), offset)
        with open(wav, "wb") as f:
            f.write(wav_header(len(raw)))
            f.write(raw.tobytes())
    v1, v2 = ar_checksums(raw, t == 1, t == n_tracks)
    conf = max(sums.get(v1, 0), sums.get(v2, 0))
    return (f"accurate after secure re-rip (confidence {conf})" if conf
            else "secure rip, does not match AccurateRip (listen for clicks)")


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
    with ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as pool:
        codes = list(pool.map(lambda f: subprocess.run(["flac", "-t", "-s", str(f)],
                                                       capture_output=True).returncode, files))
    bad = [f for f, code in zip(files, codes) if code != 0]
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
    total = sum(src.stat().st_size for src, _ in pairs)
    log(f"Copying {len(pairs)} files ({total / 1e6:.0f} MB) to {library}")
    started = time.monotonic()
    for i, (src, dest) in enumerate(pairs, 1):
        size = src.stat().st_size
        label = f"   {i}/{len(pairs)} {dest.name}"
        t0 = time.monotonic()
        want = sha256(src)
        part = dest.with_name(f".{dest.name}.part")
        for attempt in range(1, 6):
            try:
                print(f"\r{label}: copying\033[K", end="", flush=True)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, part)
                print(f"\r{label}: checking\033[K", end="", flush=True)
                if sha256(part) == want:
                    part.replace(dest)
                    break
                print(f"\r{label}: checksum mismatch (attempt {attempt})\033[K")
            except OSError as e:
                print(f"\r{label}: copy failed (attempt {attempt}): {e}\033[K")
            time.sleep(2 * attempt)
        else:
            part.unlink(missing_ok=True)
            raise SystemExit(f"could not copy {src} to the library")
        secs = max(time.monotonic() - t0, 1e-3)
        print(f"\r{label} ({size / 1e6:.1f} MB, {size / 1e6 / secs:.1f} MB/s)\033[K")
    secs = max(time.monotonic() - started, 1e-3)
    print(f"   {total / 1e6:.0f} MB in {secs:.0f} s ({total / 1e6 / secs:.1f} MB/s, "
          "including the read-back check)")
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
    ap.add_argument("--secure", action="store_true",
                    help="always rip track by track with full paranoia, skipping the "
                         "AccurateRip-verified full-speed read")
    ap.add_argument("--read-offset", type=int,
                    default=int(os.environ["CDRIP_READ_OFFSET"])
                    if os.environ.get("CDRIP_READ_OFFSET") else None,
                    help="drive read offset in samples (default: found from AccurateRip "
                         "and remembered per drive; env CDRIP_READ_OFFSET)")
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
    release_drive(device)

    tracks = read_toc(device)
    disc_id, toc = mb_disc_id(tracks)
    log(f"{len(tracks)} tracks, MusicBrainz disc ID {disc_id}")

    # AccurateRip is asked while MusicBrainz is: both are only network waits
    ar_pool = ThreadPoolExecutor(max_workers=1)
    ar_future = (ar_pool.submit(accuraterip_lookup, tracks)
                 if np is not None and not args.secure and not args.from_dir else None)

    release_ids, releases = args.release, []
    if not release_ids:
        releases = rank_releases(lookup_releases(disc_id, toc), disc_id, tracks)
        for rel in releases:
            print("   " + describe(rel))
        release_ids = [r["id"] for r in releases]
        if not releases:
            print("   no disc-ID match; beets will search by track lengths/names")
        elif have := releases_in_library(args.library, releases):
            # another disc of this set is already filed: tag this one from the same release
            releases = [r for r in releases if r["id"] in have] + \
                       [r for r in releases if r["id"] not in have]
            release_ids = [releases[0]["id"]]
            print(f"   using {releases[0]['id']}: other discs of it are already in the library")

    # Everything up to the final copy happens on local disk; the share is only written once.
    staging = STAGING_ROOT / disc_id
    rip_dir, staged_lib = staging / "rip", staging / "library"
    # a previous run of this disc that got as far as tagging: only the copy is left to do
    tagged = (not args.from_dir and not finished_tracks(rip_dir, len(tracks))
              and len(list(staged_lib.rglob("*.flac"))) == len(tracks))
    if tagged:
        log("Reusing the album tagged by the previous run")
    elif args.from_dir:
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
        # start from untagged files, as after a rip: a release ID already in the tags makes
        # beets refuse any other release in quiet mode, which is the point of re-tagging
        for f in flacs:
            run(["metaflac", "--remove-all-tags", str(f)])
    else:
        # keep what a previous run of this disc finished (whole tracks, a complete full-disc
        # read); drop half-written files and the old tagging attempt
        shutil.rmtree(staged_lib, ignore_errors=True)
        (staging / "beets.db").unlink(missing_ok=True)
        rip_dir.mkdir(parents=True, exist_ok=True)
        for f in [*rip_dir.glob("*.part.flac"), *rip_dir.glob("*.wav")]:
            f.unlink()
        if not (staging / "disc.ok").exists():
            (staging / "disc.wav").unlink(missing_ok=True)
        if done := finished_tracks(rip_dir, len(tracks)):
            print(f"   resuming: {len(done)} of {len(tracks)} tracks finished by a previous run")
        ar = ar_future.result() if ar_future else None
        flacs = None
        if ar:
            flacs = rip_fast(device, tracks, rip_dir, ar, args.read_offset)
        elif ar_future:
            print("   disc not in AccurateRip; ripping in secure mode")
        elif np is None and not args.secure:
            print("   numpy not installed: no AccurateRip check, ripping in secure mode")
        if flacs is None:
            flacs = rip(device, tracks, rip_dir)
    ar_pool.shutdown(wait=False)

    if not tagged:
        verify_flacs(flacs)
        audio_discs, one_of_many = 0, False
        if release_ids:
            try:
                # the disc ID lookup already returned the full release; asking MusicBrainz for
                # it again only adds a request that can fail (it answers 503 when busy)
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
