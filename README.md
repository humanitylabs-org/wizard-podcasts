# Podcasts

A private podcast player for [Wizard OS](https://www.aiwizards.com/wizard-apps). Install it from the Wizard App Store (`wam install wizard-podcasts`).

- **Follow shows**: search the free Apple Podcasts directory (iTunes Search API), paste any RSS/Atom feed, or import OPML. Export your list as OPML any time.
- **YouTube channels as shows**: paste a channel URL (`youtube.com/@handle`, `/channel/UC…`) or `@handle`, or pick a channel from search. Episodes are the channel's long-form uploads from YouTube's public feed (`feeds/videos.xml?playlist_id=UULF…`, so no Shorts or live streams), and arrive as **audio only** through the installed **YouTube Music** app (`wizard-youtube-music`, contract `wizard.music-source/1`, `/api/music/audio/<videoId>`, including its home relay). Same feed, download queue, storage cap, saved place and mark played as podcasts; the feed treats podcasts and YouTube as one list. Without YouTube Music the shows still update and say which app to get.
- **Three buttons**: one nav bar with **My feed**, **Discover** and **Filters**, at the top of a wide window (icon + label) and at the bottom of a phone as a full-width switcher (three equal buttons, each icon + label, the chosen one filled), with the compact player bar right above it. My feed and Discover switch with one tap from anywhere; Back closes a show page, episode page or the full player (shell Back, the on-screen arrow or Esc), goes from Discover to My feed, and at My feed leaves the app to Wizard.
- **My feed**: the episodes from the shows you follow, treated like notifications: tap a row to play it, leave it there, or tap its **Skip** (×, or swipe left on a phone) to dismiss it without playing (Undo in the toast; skipped episodes stay on the show's page and under Skipped in the filter, and their unstarted downloads are removed to free space). Newest first (on a phone newest at the bottom, by the thumb), under quiet date labels in your local time (Today, Yesterday, this week's weekdays, Last week, then months). Started episodes stay in place with a thin progress line; played ones are hidden. Each row is artwork, title, show, when it was posted and how long it runs.
- **Search** (top of the Filters sheet, "Search episodes"): filters My feed as you type, matching episode titles, show names and show notes across every episode of the followed shows (Unplayed switches to All while you search and back after). The words show as a pill above the feed; tap it to clear.
- **Filters** (a sheet over My feed): one show or All shows (followed shows with artwork), All / Unplayed / Started / Played / Skipped, Newest / Oldest first (on a phone: at bottom), remembered per device; with a show chosen it also offers Skip all from that show. A chosen show shows as one pill above the feed; tap it to see all shows again.
- **Discover** (0.5.0): a feed of shows you might like, learned on your Wizard like the Music app learns songs. Each card shows the artwork, the show, one short reason ("Like Huberman Lab", "Guest on Modern Wisdom", "More from NPR", "Popular in Technology", "Popular in the UK") and its newest episode; thumbs up (more like it), thumbs down (gone, with Undo; its genre and similar shows count less), Follow, and a tap to preview the newest episode in the player without following. About 7 in 10 cards are similar to what you like, 3 in 10 popular so it never becomes an echo chamber (a new follow refreshes the list within a few minutes; with nothing followed yet, it starts from the Apple Podcasts charts for the US and your own country, taken from your screen's time zone; set `PODCASTS_DISCOVER_COUNTRIES`, e.g. `us,gb`, to choose); never a show you follow or turned down; podcasts and YouTube channels in one list (one card per show). On a phone the best pick is the lowest card, right above the search box; reaching the far end loads more, tapping Discover again refreshes. Typing in the search box (podcasts and YouTube channels, a pasted feed address or `@handle`) replaces the cards with results. The gear at the end of the search row holds settings (storage, feed checks, OPML import/export).
- **Your shows**: managed in Filters (each show: tap to filter, a small Unfollow at the end of the row) and on a show's page (⋯: skip all, auto-download, unfollow). The full player has thumbs up/down for the show too; thumbs down offers Unfollow.
- **Player bar**: title and show, play/pause (in the middle of the bar on a phone), time left and a small × that pauses, saves your place and hides the bar (swipe it down on a phone); the episode stays in My feed as started and the bar comes back when you play something. Tap the bar for the full player.
- **Auto-download** new episodes into the app's own storage, with a storage cap (default 2 GB). When full, played downloads go first, then the oldest unstarted ones. Per-episode limit 1 GB.
- **Play** in the app: speed 0.8–3×, back 15 s / forward 30 s, seeking (HTTP Range), lock-screen controls where the browser supports them. Episodes that are not downloaded yet stream from the publisher through the app.
- **Your place is saved on the Wizard**, so the phone and desktop resume from the same spot. Mark played/unplayed and skips are saved there too, with Undo.
- **Agent tools (MCP)**: `podcasts_status`, `podcasts_search`, `podcasts_subscribe`, `podcasts_list`, `podcasts_episode`, `podcasts_mark`. See `skill/SKILL.md` and `API.md`.

## Try changes (feature switches)

New behaviour lands switched off. The owner turns it on in the gear (Discover) under **Try changes**, or from the
WizardOS Tracker's Try it (`GET/POST /api/switches`, `wizard.app-switches/1`). The state is kept on the Wizard, so every
device sees the same.

`tap-opens-page` (Tap an episode to read about it, #49, off): tapping a row in My feed or on a show's page opens the
episode's page (description, date, length, Play) without starting it, and whatever plays keeps playing. Every row gets a
play button (pause while it plays) next to Skip. Discover cards do the same: a tap opens the newest episode's description,
read from the show's feed when you open it; the card's play button previews it. Back returns to the same place in the list.

`sleep-timer` (Sleep timer, #50, off): a moon on the player bar and beside the main controls. Tap it, tap 15, 30, 45 or
60 minutes or End of episode; the moon then shows the minutes left, and the same row also has +5 min and Off. The sound
fades over the last 10 seconds, the episode pauses and its place is saved. Real minutes at any speed; a pause keeps the
timer, closing the player cancels it. On the phone the phone's own player keeps the timer, also with the screen off
(Wizard Android 0.10.146, iPhone 0.1.2, wizard-ux#3453); an older phone app gets a line saying it needs an update.

`phone-player` (Play through the phone's media player, #30) was approved in 0.5.14 and is always on: on the Wizard
Android app (0.10.57 or newer, shell switch `wizard/lock-screen-player`), episodes play through the phone's own media
player instead of the page: lock screen and notification controls with back 15 s / forward 30 s, headset buttons,
artwork, a scrubbable progress bar, and they keep playing with the screen locked; the notification opens Podcasts and
the player saves your place itself (every 15 s, on pause, marked played at the end). In a browser, on an older app or
for previews nothing changes. A speed other than 1× plays in the page player (0.5.15, #35) until the phone's player
advertises a `rate` command (wizard-ux#2061); then the speed goes to the phone's player.

`episode-media` (Episode pictures, notes and video, #27) was approved in 0.5.13 and is always on: each episode shows
its own picture (its feed image, or a YouTube video's thumbnail, kept 16:9 in Now playing and on the episode page) in
the feed, episode page, Now playing, mini player and lock screen, falling back to the show's art; Now playing shows the
episode's full notes under the controls; YouTube episodes and video enclosures get a Video button that plays the video
in place of the cover from the current second and hands the second back to the audio.

Wizard updates while playing (0.5.19, #45): an episode on the phone's own player keeps playing through a Wizard
update, so Podcasts no longer holds the update for it (no "Podcasts has unsaved work: Playing a podcast" card over the
player). Audio that plays in the page itself (a browser, the desktop, a preview) still holds the update until it pauses.

Artwork that fails (0.5.18, #43): Now playing and the mini player keep the picture they already show instead of setting
it again on every playback tick, so a picture that fails to load no longer flashes on and off; a failed episode picture
falls back to the show art, then to none. Artwork a host serves as `application/octet-stream` is kept when its bytes are a
JPEG, PNG, WebP or GIF (Jack Neel Podcast), show art up to 16 MB is kept (The Asa Park Podcast, 5.3 MB), and a show missing its art retries it on refresh even when the feed is unchanged.

Opens at the newest (0.5.17, #39): on a phone, opening Podcasts (the shell sliding in the copy it preloaded
off-screen, the shell's "came into view" ask, or coming back to the Wizard app) always shows My feed's newest row at the
bottom edge. A scroll the browser makes on its own while the app is out of sight is never taken as the owner scrolling
up; the shell's once-a-minute and to-front refreshes keep his place. Pages above the feed stay where they were.

Pictures load small (0.5.16, #37): the box makes a resized copy of each show and episode picture once (Pillow) and
serves it at the size it is drawn: `api/shows/<id>/art?size=160` (rows, chips, lists), `?size=240` (cards), and the
plain `art` URL (Now playing, episode page, the phone's lock screen) capped at 720 px, never the feed's 3000 px
original. Apple directory pictures in Discover and search are asked for at the same sizes. Episode pictures are fetched
in the background after each feed check (each show's newest 30 episodes, Up next and started ones); a row whose
picture is not fetched yet shows the show's picture at once instead of waiting on the publisher.

`friendly-phone` (Friendlier on a phone, #18) was approved in 0.5.9 and is always on:
on a phone, feed rows give the show name its own line and rows under a day heading show just the time; the full player
fits one phone screen (cover gives way, eight speeds in one row); the Discover hint reads "Search shows or paste a
feed"; 44 px show links on touch screens.

## Safety

- Podcast audio is only the public feed enclosure. YouTube audio comes only from the YouTube Music connector; Podcasts never contacts googlevideo itself. YouTube lookups (channel page, uploads feed, channel search, avatars) go only to youtube.com, ytimg.com, ggpht.com and yt3.googleusercontent.com, checked on every redirect hop on top of the public-address guard.
- Every outbound request (feeds, search, artwork, audio) accepts only `http`/`https`, resolves the host once, refuses loopback, private, link-local, CGNAT/Tailscale, multicast and reserved addresses, connects to that checked address, and re-checks every redirect.
- Feeds ≤ 64 MB (`PODCASTS_MAX_FEED_MB`; parsed as a stream, so memory stays small), redirect chains ≤ 15 hops (each hop re-checked), artwork ≤ 16 MB, OPML ≤ 2 MB, episodes ≤ 1 GB (`PODCASTS_MAX_EPISODE_MB`), and a total storage cap. XML with DTDs/entities is refused.
- Show notes are sanitized on the server (allow-list of text tags and http(s)/mailto links; no scripts, styles, frames, images or attributes) and rebuilt node by node in the browser. The page's CSP allows only its own scripts and styles.
- MCP tools are box-only (refused when tailnet/forwarded headers are present); the gateway owns authentication.

## Transcripts (v2, not built)

TODO(v2): transcribe downloaded episodes with the installed **Transcriber** app (Wizard's shared speech-to-text service, `http://transcriber:8000/v1`, OpenAI-compatible `/audio/transcriptions`). The hook is already in place:

- Every episode detail (`GET /api/episodes/{id}`, MCP `podcasts_episode`) has a `transcript` object: `{status: "not_available", text: null, source: null, feed_transcript_url, planned}`. v2 fills `status` (`queued|running|done|failed`), `text` and `source` (`transcriber` or `feed`) without changing any other field.
- `feed_transcript_url` is already parsed from `<podcast:transcript>` (Podcasting 2.0) when the publisher provides one.
- Input file: `file` (relative to the app data folder) once `download.state` is `done`.

## Develop

```sh
DATA_DIR=.data PORT=9207 BIND=127.0.0.1 python3 app/server.py   # stdlib only
python3 -m pytest -q tests
wam check .                                                     # Wizard builder checks
```

Layout: `app/server.py` (HTTP + MCP), `app/podcasts.py` (service layer, downloads, refresh), `app/feeds.py` (RSS/Atom/OPML parsing, sanitizer), `app/netfetch.py` (SSRF-guarded fetcher), `app/youtube.py` (channel resolve/search, audio through the music-source connector), `web/` (view: vanilla JS on the shared Wizard kit and `WizardApp` client), `runtipi/` (store recipe). The image is built for amd64 and arm64 by the shared Wizard app-image workflow and pinned by digest in `runtipi/docker-compose.yml`.

License: MIT (adapts the Wizard App Manager hello-wizard template; see NOTICE.md).
