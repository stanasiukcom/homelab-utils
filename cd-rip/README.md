# cd-rip

Rip an audio CD to verified FLAC, tag it from MusicBrainz (including the embedded front cover)
and move it into a music library as:

```
<Artist>/<Album> (<Year>)/<Artist> - <Album> - NN - <Title>.flac
```

Each disc of a multi-disc release gets its own folder, `CD<N>` plus the disc title if it has
one (`Trzy dekady (2016)/CD2 - Elektrycznie/...`); a CD+DVD release counts as a single CD. When several
releases fit a disc equally (pressings with different catalog numbers), the one the set's
other discs in the library are tagged with is used, so a media server sees one album.

Runs on macOS, Windows and Linux. On macOS the disc is found with `drutil` and the share is
mounted with `osascript`; on Windows the drive letter comes from PowerShell and the library can
be a UNC path (`\\nas\Media\library\music`), on Linux the drive is `/dev/cdrom` or `/dev/sr0`.

## How it works

Everything happens on local disk until the very last step, so a slow or flaky network
share can never corrupt a rip or leave a half-tagged album behind.

1. Unmounts the disc so it can be read raw (macOS only).
2. Reads the TOC, computes the MusicBrainz disc ID and looks up the exact release(s).
   Releases whose track lengths do not fit the disc are dropped: the lookup is fuzzy and disc
   IDs are sometimes attached to the wrong album.
3. Rips the disc. When AccurateRip knows it (asked at the same time as MusicBrainz), the
   whole disc is read once at full drive speed and every track's checksum is compared with
   AccurateRip's database of other people's rips: a match proves the track bit-perfect. Only
   tracks that do not match are ripped again in secure mode. The drive's read offset is found
   from the first such disc and remembered in `~/.local/share/cd-rip/drive-offsets.json`.

   Discs AccurateRip does not know (or `--secure`) are ripped track by track in
   `cd-paranoia`'s secure mode: it aborts rather than write imperfect data, with capped
   retries and a time limit so it can never loop forever on one spot. A failed track is
   ripped again from scratch, up to 3 times; only then does a last run accept a best-effort
   read, with a loud warning. Each track is encoded to FLAC (`-8 --verify`) in parallel.
4. Seeds basic tags from the disc-ID match (untagged files otherwise score too far from
   even the right release for beets' quiet mode), then runs `beet import` into a local
   staging library: full tags, embedded cover art, final file names. An existing artist
   folder in the real library is reused even when its capitalisation differs.
5. Tests every FLAC, mounts the share if needed (`--smb-url` / `CDRIP_SMB_URL`) and copies
   the album over, comparing SHA-256 checksums after each file and retrying on mismatch.

Staging lives in `~/.local/share/cd-rip/staging/<disc id>/` and is removed after a
successful copy. On any failure or interruption it is kept, and running the script again on
the same disc resumes: finished tracks are kept (a track counts only once its FLAC is
complete and verified), a complete full-speed read is reused instead of reading the disc
again, and an album that was already tagged goes straight to the copy.

## Install

macOS:

```sh
brew install beets flac libcdio-paranoia
pip install numpy    # for the AccurateRip fast path; without it every rip uses secure mode
```

Windows (PowerShell; [MSYS2](https://www.msys2.org) provides `cd-paranoia` and `flac`):

```powershell
winget install MSYS2.MSYS2
C:\msys64\usr\bin\bash.exe -lc "pacman -S --noconfirm mingw-w64-ucrt-x86_64-libcdio-paranoia mingw-w64-ucrt-x86_64-flac"
py -m pip install beets numpy
```

The script finds the tools in `C:\msys64\ucrt64\bin` without touching `PATH` (another folder:
`CDRIP_MSYS2_BIN`) and runs beets as `py -m beets` when `beet.exe` is not on `PATH`.

## Usage

```sh
export CDRIP_LIBRARY=/Volumes/Media/library/music   # default
export CDRIP_SMB_URL=smb://nas.local/Media           # optional, mounted if needed
./rip_cd.py            # rip the inserted disc
./rip_cd.py --eject    # ...and eject when done
./rip_cd.py -i         # let beets ask when the match is uncertain
./rip_cd.py --release <MusicBrainz release ID>
./rip_cd.py --replace    # overwrite an album already in the library
./rip_cd.py --from-dir <dir>   # re-tag FLACs already ripped from the inserted disc
./rip_cd.py --secure     # skip the fast AccurateRip-verified read
./rip_cd.py --read-offset 6    # set the drive read offset (env CDRIP_READ_OFFSET)
```

One disc of a multi-disc release is filed without asking: the tracks of the other discs do
not count against the match. In the default quiet mode an uncertain match is skipped rather than mis-tagged: the ripped
FLACs stay in the staging folder and the script prints the `--from-dir ... -i` command to
tag them interactively.

## Limitations

- Windows: paths longer than 260 characters fail unless long paths are enabled in Windows.
- On enhanced CDs (with a data track) the disc ID can miss; beets then falls back to
  matching by track lengths and names.
