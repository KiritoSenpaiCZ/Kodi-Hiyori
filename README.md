# Hiyori Subtitles - Kodi Subtitle Addon

Kodi subtitle service addon for hiyori.cz — Czech/Slovak anime subtitles, through the official [Hiyori API](https://api.hiyori.cz/scalar/v2/).

Compatible with Kodi 19, 20, and 21.

## Current Version
service.subtitles.hiyori - 2.0.0

## Installation Instructions
Recommended: install through the [Highflight Subtitles Repository](https://github.com/KiritoSenpaiCZ/KiritoSenpaiCZ.github.io), which also handles updates.

Manual install:
1. Download `service.subtitles.hiyori-2.0.0.zip` from this repo (or build it from source)
2. In Kodi: **Add-ons > Install from zip file**, select the zip

## Setup Instructions
1. Your hiyori.cz account needs API access with the permissions `anime.read`, `subtitles.read` and `subtitles.download`. For now, ask the Hiyori admins to turn it on for your account (for example on the Hiyori Discord); soon you'll be able to turn it on yourself in your Hiyori profile settings.
2. In Kodi, open this addon's settings
3. Enter your hiyori.cz username and password

## How it works
- Messages and settings are in Czech when Kodi is set to Czech or Slovak, and in English otherwise
- Uses only the official Hiyori API; the Hiyori website itself is never read
- Finds the show by its MyAnimeList ID when the playing video has one (the Otaku addon provides it), otherwise by the show title from Kodi's video metadata (or a manual search)
- Lists the subtitles for the playing episode (or all episodes when there are none for it)
- Czech and Slovak subtitles are shown together when Kodi asks for either language; the one you asked for is listed first
- Subtitles that Hiyori only links to on another fansub group's website are shown as "External - group"; choosing one opens that page in your web browser (on Xbox, where Kodi can't open a browser, the link is shown instead)
- Your username and password are used to get an API key (valid 3 months) and short-lived access tokens; both are kept in the addon's profile folder and renewed automatically. The password itself is only kept in Kodi's addon settings
- Respects Hiyori's request limit (30 requests a minute): a short wait (up to a minute) is waited out automatically, a longer one is reported with how long to wait
- Downloaded files are validated before use (rejects error pages and oversized responses) and old temp files are swept automatically

## Issues
Please open an issue in this repo with a description of the problem and, if possible, a Kodi debug log (Settings > System > Logging > Enable debug logging, then grep `kodi.log` for `[Hiyori]`).
