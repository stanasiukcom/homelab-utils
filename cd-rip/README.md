# cd-rip

Rip an audio CD to verified FLAC, tag it from MusicBrainz (including the embedded front cover)
and move it into a music library as:

```
<Artist>/<Album> (<Year>)/<Artist> - <Album> - NN - <Title>.flac
```

macOS only (uses `drutil`, `diskutil` and `osascript`).

## How it works

1. Mounts the library share if it is missing (`--smb-url` / `CDRIP_SMB_URL`).
2. Unmounts the disc so it can be read raw.
3. Reads the TOC, computes the MusicBrainz disc ID and looks up the exact release(s).
4. Rips each track with `cd-paranoia` (secure mode, never skips bad sectors) and encodes
   it to FLAC (`-8 --verify`) in parallel with the next track's rip.
5. Runs `beet import` restricted to the disc-ID matches: writes tags, embeds cover art and
   moves the files into the library. An existing artist folder is reused even when its
   capitalisation differs from MusicBrainz.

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
```

In the default quiet mode an uncertain match is skipped rather than mis-tagged: the untagged
FLACs are kept in a temp folder and the script prints the command to tag them later.

Beets keeps its database and import log in `~/.local/share/cd-rip/`.

## Limitations

- Multi-disc releases get no disc number in the path, so the discs share one folder.
- On enhanced CDs (with a data track) the disc ID can miss; beets then falls back to
  matching by track lengths and names.
