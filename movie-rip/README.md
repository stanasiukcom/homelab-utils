# movie-rip

Rip a DVD or Blu-ray movie to a 10-bit x265 MKV, add metadata and artwork from TMDb and move
it into a movie library as:

```
<Title> (<Year>)/
  <Title> (<Year>).mkv
  <Title> (<Year>).nfo     plot, cast, director, genres, rating, TMDb/IMDb IDs
  poster.jpg  fanart.jpg  clearlogo.png
```

Kodi, Jellyfin and Emby read the `.nfo` and the artwork; Plex reads the artwork.

## How it works

Everything happens on local disk until the very last step, so a slow or flaky network
share can never corrupt a rip.

1. Scans the disc with MakeMKV and picks the main feature: the longest title. When several
   titles are about as long (different cuts, or decoy playlists on some Blu-rays) it lists
   them and asks.
2. Asks for the movie title (`"Heat 1995"`; the year is optional), searches TMDb and lets you
   pick the match. Nothing after this needs you.
3. Rips the main feature losslessly with MakeMKV, checks its duration against the disc, and
   ejects the disc with `--eject`.
4. Encodes with HandBrake's `H.265 MKV 1080p30` preset (`2160p60 4K` for UHD sources):
   x265 10-bit, *slow*, RF 22, automatic crop, deinterlacing (and detelecine on DVDs). Every
   audio track is kept untouched (TrueHD, DTS-HD, AC-3...; LPCM becomes FLAC), along with
   all subtitles and chapters.
5. Checks the encode (duration, HEVC video, audio track count), then decodes all of it to
   catch corruption.
6. Writes the `.nfo` and downloads the artwork from TMDb.
7. Copies the folder to the library, comparing SHA-256 checksums after each file.

Staging lives in `~/.local/share/movie-rip/staging/tmdb-<id>/` and is removed after a
successful copy. If a run fails or is interrupted, run the same command again: a finished
rip or encode is reused. A Blu-ray needs up to ~1.4× the disc size free there.

## Install

macOS:

```sh
brew install handbrake ffmpeg
```

MakeMKV comes from <https://www.makemkv.com> (Homebrew's cask is disabled). DVDs are free.
Blu-rays work during a 30-day trial; after that they need a registration key, a one-time
purchase valid for all versions, or the free beta key posted on the MakeMKV forum, which has
to be replaced when it expires. Enter either in the MakeMKV app under Help → Register;
`makemkvcon` uses the same settings. Without a key, each MakeMKV version also stops working
about 60 days after its release, so keep it updated.

Get a free TMDb API key at <https://www.themoviedb.org/settings/api>; either the v3
"API key" or the v4 "read access token" works.

## Usage

```sh
export TMDB_API_KEY=...                                # required
export RIPMOVIE_LIBRARY=/Volumes/Media/library/movies  # default on macOS
export RIPMOVIE_SMB_URL=smb://nas.local/Media          # optional (falls back to CDRIP_SMB_URL)
export RIPMOVIE_LANGUAGE=en-US                         # metadata language, e.g. pl-PL

./rip_movie.py --eject              # asks for the title after scanning the disc
./rip_movie.py "Heat 1995" -y       # no questions: first TMDb match, longest title
./rip_movie.py --tmdb-id 949        # skip the search
./rip_movie.py --title-id 3         # rip a specific disc title (they are listed after the scan)
./rip_movie.py -q 20 --speed medium # better quality / faster encode than the defaults
./rip_movie.py --from-mkv file.mkv  # encode and file an MKV already ripped with MakeMKV
./rip_movie.py --replace            # redo a movie already in the library
```

Encoding a feature film at the default *slow* x265 preset takes hours; `--speed medium` is
noticeably faster for a slightly larger file.

## Limitations

- Movies only: TV seasons need episode mapping and are not handled. Extras are skipped.
- Copy protection is handled by MakeMKV; bypassing it may not be legal where you live.
- The main-feature guess can be fooled by Blu-rays with many decoy playlists; check the
  title list it prints, or a forum post for that disc, and pass `--title-id`.
