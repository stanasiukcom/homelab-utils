# cd-rip

Rip an audio CD to verified FLAC, tag it from MusicBrainz (including the embedded front cover)
and move it into a music library as:

```
<Artist>/<Album> (<Year>)/<Artist> - <Album> - NN - <Title>.flac
```

macOS only (uses `drutil`, `diskutil` and `osascript`).

## How it works

Everything happens on local disk until the very last step, so a slow or flaky network
share can never corrupt a rip or leave a half-tagged album behind.

1. Unmounts the disc so it can be read raw.
2. Reads the TOC, computes the MusicBrainz disc ID and looks up the exact release(s).
3. Rips each track with `cd-paranoia` (secure mode, never skips bad sectors) and encodes
   it to FLAC (`-8 --verify`) in parallel with the next track's rip.
4. Seeds basic tags from the disc-ID match (untagged files otherwise score too far from
   even the right release for beets' quiet mode), then runs `beet import` into a local
   staging library: full tags, embedded cover art, final file names. An existing artist
   folder in the real library is reused even when its capitalisation differs.
5. Tests every FLAC, mounts the share if needed (`--smb-url` / `CDRIP_SMB_URL`) and copies
   the album over, comparing SHA-256 checksums after each file and retrying on mismatch.

Staging lives in `~/.local/share/cd-rip/staging/<disc id>/` and is removed after a
successful copy; on any failure it is kept and the script prints how to resume.

## Install

```sh
brew install beets flac libcdio-paranoia
```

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
```

In the default quiet mode an uncertain match is skipped rather than mis-tagged: the ripped
FLACs stay in the staging folder and the script prints the `--from-dir ... -i` command to
tag them interactively.

## Limitations

- Multi-disc releases get no disc number in the path, so the discs share one folder.
- On enhanced CDs (with a data track) the disc ID can miss; beets then falls back to
  matching by track lengths and names.
