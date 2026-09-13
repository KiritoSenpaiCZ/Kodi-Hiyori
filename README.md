# Kodi-Hiyori

A Kodi subtitle addon (`service.subtitles.hiyori`) for hiyori.cz — Czech/Slovak anime subtitles.

## What it does

- Searches hiyori.cz using the show title from Kodi's video metadata (or a manual search)
- Lists available subtitles, both direct downloads and external/forwarded ones (hosted on other fansub sites — shown as a link, not auto-downloaded)
- Requires a hiyori.cz account, set in the addon's settings

## Installation

1. Download the repo as a zip, or build `service.subtitles.hiyori-1.0.0.zip` from this repo's contents
2. In Kodi: **Add-ons → Install from zip file**, select the zip
3. Open the addon's settings and enter your hiyori.cz username and password

## How it works

Logs in fresh on every search/download (no session caching). Subtitle table parsing is content-based rather than tied to a fixed column layout, since the site's markup has shifted over time.

## Related

- [Kodi-Wosir](https://github.com/KiritoSenpaiCZ/Kodi-Wosir) — wosir.cz
- [Kodi-Edna](https://github.com/KiritoSenpaiCZ/Kodi-Edna) — edna.cz
- [VLC-Hiyori](https://github.com/KiritoSenpaiCZ/VLC-Hiyori) — a VLC extension version of this same addon
