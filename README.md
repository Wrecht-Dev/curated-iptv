# curated-iptv

A curated IPTV playlist of US FAST channels and iptv-org sources, grouped
by genre (Cartoons & Kids, True Crime, US News & Weather, History & Docs,
Sci-Fi & Fantasy, Classic Cable & Sitcoms). A GitHub Action probes every
stream daily, replaces dead URLs by re-pulling the sources and
name-matching, quarantines channels it cannot fix, and publishes the
result to GitHub Pages.

## Used by Starhold

This playlist is the Live TV lineup source for the
[Starhold](https://github.com/Wrecht-Dev/starhold) media server: its genre
groups — including US News & Weather, home of ABC 7 New York (WABC) — show
up as channel groups in Starhold's guide. The daily self-healing matters
there: a channel that dies is repaired or quarantined before it reaches
the guide.

## Use in your player

| Setting | Value |
|---|---|
| M3U URL | `https://wrecht-dev.github.io/curated-iptv/curated.m3u` |
| EPG URL | `https://i.mjh.nz/all/epg.xml.gz` |

## How it works

- `build.py` — fetches the source playlists (Pluto/Plex/Samsung/Roku US
  and iptv-org US) into `raw/`, then curates: regex genre groups, dedupe,
  cleaned names.
- `check_streams.py` — concurrent, HLS-aware liveness probe. Dead entries
  get a verified same-name (or fuzzy-matched) replacement from the
  refreshed sources; the rest go to `quarantine.m3u`. Backups land in
  `backups/` and a daily log in `reports/`.
- `epg_match.py` — trims the guide to the playlist's channels and stamps
  `tvg-id`s.
- `gen_site.py` — generates the GitHub Pages site.
- `.github/workflows/daily-refresh.yml` — runs the probe, EPG and site
  steps daily at 05:00 ET (10:00 UTC), commits the results and deploys to
  Pages.

## Local use

```bash
python3 build.py                  # rebuild curated.m3u from raw sources
python3 check_streams.py --dry-run  # report dead streams only
python3 check_streams.py          # probe + repair in place
```

## Licence

No licence has been chosen for this repository. The playlists aggregate stream URLs published by third-party FAST providers and iptv-org; the streams themselves belong to their respective owners.
