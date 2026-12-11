# KAMP-805: Bandcamp streaming limits for unowned music

**Decision:** Bandcamp's limit is **a per-track play cap that the web player itself counts and enforces in the browser**. The server hands out full stream URLs regardless. Kamp plays those URLs through mpv and never runs that JavaScript, so Bandcamp will never stop Kamp, and its counter never moves for Kamp listening. **Kamp must enforce the cap itself**, with the same rule and the same per-release settings Bandcamp publishes in the page data:
- Count completed plays.
- Nudge on the play that reaches the limit.
- Refuse further plays of a capped track, offering [Buy] instead.

**Evidence:**
- Bandcamp's help center.
- 7 anonymous album pages (5 wishlisted albums, 1 wishlisted single, 1 owned album with streaming disabled on most tracks).
- 2 HEAD requests against stream URLs.
- The web player's own JavaScript bundles.

That's 17 requests to Bandcamp hosts, paced at least 1.6 s apart, with no cookies and the Chrome `_UA`. Nothing was played, and no play was reported. The logged-in half of the ticket was **not** run (see Not measured).

## What Bandcamp says

From [What are streaming limits on Bandcamp?](https://get.bandcamp.help/en/articles/15263360-what-are-streaming-limits-on-bandcamp):

> Before buying, fans can stream tracks in full on Bandcamp only a few times before getting a dialog that prompts them to purchase the release. The default (and minimum) number of full plays before fans get this prompt is 3, but you can increase that limit (or disable it entirely) from the bottom of your Profile page.

The same page says that disabling streaming on individual tracks is the Bandcamp Pro "Optional Streaming" feature. [Are users streaming music for free via playlists?](https://get.bandcamp.help/en/articles/15263401-are-users-streaming-music-for-free-via-playlists) says the same limit applies to logged-in listeners of playlists: "When someone hits a play limit, they'll get a prompt to buy the track."

## What the album page carries

Every page has `data-tralbum.play_cap_data`, and every track carries `play_count` and `is_capped`:

| Page | `play_cap_data` | Tracks with a stream (`file.mp3-128`) | Track `play_count` / `is_capped` |
|---|---|---|---|
| 4 wishlisted albums, 1 wishlisted single | `{"streaming_limits_enabled": true, "streaming_limit": 3}` | all | `0` / `false` |
| 1 wishlisted album | `{"streaming_limits_enabled": false, "streaming_limit": 3}` | all | `null` / `null` |
| 1 owned album, streaming disabled on 10 of 12 tracks | enabled, 3 | 2 of 12 | `0` / `false` |

The tracks the artist disabled carry `file: null` and `streaming: null`, with `unreleased_track: false`, so this isn't a pre-order. The release is bought and fully downloaded in the library, and Bandcamp's collection API reports `num_streamable_tracks = 2` for it. A pre-order track is told apart by `unreleased_track` and the album's `album_is_preorder`. `fetch_album_tracks` currently treats every `file: null` as "pre-order (not yet released)", which conflates the two.

`has_free_download` is a per-track field, and the player exempts those tracks from the cap (below).

An anonymous request receives no identity cookie, only `BACKENDID3`, a load-balancer cookie, and `cart_client_id` on the first page. It gets `play_count: 0` every time. The server can't keep an anonymous count across page loads.

## How the web player enforces it

From `tralbum-*.js` and `global_foot2-*.js` (static bundles on `s4.bcbits.com`, saved in the spike's scratch evidence), condensed:

```js
// tralbum-*.js: after a COMPLETED play, if the fan does not own the release
oncompletedplay(track_id) {
  if (!FanControls.is_owned && TralbumData.play_cap_data?.streaming_limits_enabled) {
    track.play_count += 1;
    $.ajax({ url: "/capture_play", type: "post",
             data: { track_id, phase: "complete" } });
    const capped = !track.has_free_download
                   && track.play_count >= play_cap_data.streaming_limit;
    if (capped) { track.is_capped = true; player.cap_playback_for_track(track_id); }
  }
}
// the nag is shown when starting the play that will reach the limit
nagDue(track) = limits_enabled && !track.has_free_download
                && track.play_count + 1 >= streaming_limit;
// logged-in: server-side counts are pushed into the page
updatePlayCounts(e) { track.play_count = e.play_counts[track.id]?.play_count ?? 0;
                      track.is_capped = track.play_count >= streaming_limit; }

// global_foot2-*.js: Player.Playlist refuses a capped track everywhere
play()        { if (track.is_capped) { reset(); trackcapped(track.id); return; } ... }
seek(t)       { if (track.is_capped) { reset(); trackcapped(track.id); return; } ... }
play_track(i) { if (track.is_capped) { reset(); trackcapped(track.id); return; } ... }
```

`trackcapped` opens the purchase dialog (`limited_tralbum_nag_ap` for an album page, `limited_tralbum_nag_tp` for a track page).

So:
- **What counts:** only a *completed* play, and only while the release is unowned and limits are enabled.
- **Who counts:** the browser. It increments locally and reports to `/capture_play`. The server's count reaches the page only for a logged-in fan (`updatePlayCounts`).
- **Who enforces:** the browser player, which refuses `play`, `seek` and `play_track` on a capped track. A track with a free download is never capped.
- **Nudge versus stop:** the same dialog serves both. It appears when starting the play that reaches the limit, and again on every attempt after that.

## What the stream URL allows

| | Value |
|---|---|
| Host and path | `t4.bcbits.com/stream/<hex>/mp3-128/<track_id>` |
| Query parameters | `p`, `t`, `token`, `ts` (`ts` is the expiry: about 25.6 h after the page fetch) |
| HEAD, no cookies | `200`, `audio/mpeg`, the full `Content-Length`, `Accept-Ranges: bytes`, `Cache-Control: max-age=31536000` |

The CDN is a bearer-token cache with a year-long immutable lifetime. It doesn't count plays and doesn't know who is listening. Nothing at the URL level would stop a capped track from playing.

## Not measured

- **Logged-in behaviour.** The session lives in the macOS keychain, and reading it from the dev interpreter can raise a keychain prompt (see `tests/conftest.py`), so this half was skipped. Two things are unverified as a result:
  - whether the server ever **omits `file`** for a track a logged-in fan has capped (a server-side hard stop)
  - which endpoint feeds `updatePlayCounts`
- **Tripping the cap deliberately** would mean sending `/capture_play` for plays that never happened, which inflates an artist's stats. It wasn't done.
- **The mobile app** wasn't examined. The help center says only that purchases get unlimited streaming in the app.
- **Sample size:** limits were disabled on 1 of 6 unowned releases. That's too small to estimate a rate, but it does show disabled limits occur and must be read per release.

## Recommendation for KAMP-814

1. **Read the rule from the page, per release.** When a wishlist album's page is fetched (KAMP-808/809 already fetch it), store:
   - `streaming_limits_enabled` and `streaming_limit` on the wishlist album, meaning the `bandcamp_wishlist` row (KAMP-804's album entity)
   - `has_free_download` per track

   Don't hard-code 3: artists raise the limit or turn it off.
2. **Count what Bandcamp counts.** A completed play is `ended_cleanly(engine)` (KAMP-732), which already increments `track_stats.play_count`. The KAMP-804 review decided wishlist plays count. A skipped or failed stream doesn't count, which matches Bandcamp's `oncompletedplay`.
3. **Nudge on the play that reaches the limit.** When starting a track where `limits_enabled and not has_free_download and play_count + 1 >= limit`, show a non-blocking "consider buying" with the [Buy] pill, and let the play happen. That's Bandcamp's `nagDue`.
4. **Stop at the limit.** Once `play_count >= limit`, the track is capped:
   - Every play and insert handler, and the engine's auto-advance, refuse it.
   - The queue skips it with a clear reason (a machine reason from the daemon; the renderer writes the words).
   - It shows as capped, with [Buy], wherever it's listed.

   Diff the handler family (KAMP-554), and make the engine-level check the backstop so auto-advance and lookahead can't bypass it.
5. **Unstreamable tracks.** For `file: null` with `unreleased_track: false`, mark the track unplayable ("not streamable") and skip it in the queue, distinct from a pre-order. Fix the pre-order conflation in `fetch_album_tracks` at the same time.
6. **Ownership ends the cap.** A purchase promotes the tracks (KAMP-812) and the limit no longer applies. Key the check on the source provider being `bandcamp_wishlist`, not on a flag that could go stale.

**Open decision for the user: report plays to Bandcamp?** Bandcamp's own player POSTs `/capture_play` on every completed play of a capped release. If Kamp did the same, logged in, through the relay where needed:
- The cap would be shared with the web player and across devices.
- The artist would see the plays.

But it's a new outbound write to `bandcamp.com` on every completed wishlist play, and the format of the logged-in count read-back is unverified. **Recommendation: enforce locally in KAMP-814, and treat reporting as a separate, opt-in follow-up** once someone verifies the logged-in half with a real session.
