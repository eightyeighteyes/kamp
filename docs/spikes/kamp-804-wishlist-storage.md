# KAMP-804: Wishlist storage architecture

**Decision:** use a hybrid model, **"tracks yes, albums no"** (option C below):
- **Tracks.** A wishlist track gets real `tracks`, `track_sources` and `track_stats` rows, so the queue, the resolver, Now Playing, queue restore, scrobbling and playlists work unchanged.
- **Albums.** It gets **no `albums` row**. Its album is the `bandcamp_wishlist` row.
- **Sources.** The source is tagged `provider = 'bandcamp_wishlist'`, with a URI whose first segment isn't numeric.
- **When rows exist.** Rows are created only when the user queues or plays a wishlist album, never when they browse it.
- **On purchase.** The stream sync promotes those rows in place *before* it upserts the owned album, so track ids, play counts and playlist entries survive the purchase.

**Prototype and evidence:** `scripts/probe_wishlist_storage.py` (reusable; see "Probe" below). It was run against a credential-scrubbed snapshot of a real library (schema v65, 1,380 albums, 15,736 tracks, a 1,020-item wishlist). The live database was never opened for writing.

**Downstream tickets** are re-estimated at the end.

## The question

KAMP-803 wants wishlist albums queued and played "like normal library items", always streamed, and handed off cleanly when bought. The ticket framed two models:
- **Intermingle**: wishlist albums in `tracks` / `albums` with a discriminator.
- **Isolate**: separate tables.

The probe shows both fail in ways the ticket didn't anticipate. A third shape avoids the worst of each.

## Measurements

| | Value |
|---|---|
| Wishlist items | 1,009 albums, 11 single tracks |
| Collection items | 883 (2 with an empty `tralbum_id`) |
| Wishlist albums named the same as an album already in the library | **14** (13 bought after the last walk; 1 is a local rip with no Bandcamp identity) |
| Wishlist items already in the collection (same `tralbum_id`) | **15**, all bought after the last walk |
| Last wishlist walk | 16 days before the snapshot |
| `tralbum_id` exactly equal to any `sale_item_id` / `provider_item_id` | 0 |
| Value ranges | `sale_item_id` 113M–3.87B, `tralbum_id` 2.4M–4.29B: they **overlap** |
| Wishlist items on custom artist domains | 10 (KAMP-813) |
| Owned-and-wishlisted pairs whose anonymous album page numbers tracks exactly like the owned copy | **15 of 15** (titles agree at the same number for 155 of 156 tracks) |

Two of these change the epic's assumptions:
- **The wishlist walk runs only when a crate is built** (`_warm_wishlist` in `kamp_daemon/__main__.py`). A user who never digs never refreshes it. All 15 "owned and still wishlisted" items are just purchases made since the last walk. KAMP-812 has to handle that window being weeks long, not an hour.
- **The two id spaces don't collide today only by luck.** Nothing keeps a `tralbum_id` from equalling an owned `sale_item_id`, and the probe shows what an older resolver does when they do: it refreshes against the *owned* album's page. A wishlist URI must not be `bandcamp://<tralbum_id>/<n>`.

## Probe

```
poetry run python scripts/probe_wishlist_storage.py --snapshot <copy of library.db>
```

The probe imports this checkout's `kamp_core`. On a branch without a wishlist model, that code is exactly what an older build would run after a downgrade. It plants one wishlist album in a fresh copy per scenario, using an artist the library has never seen so that artist-level surfaces aren't confounded. It then reads the album back through the real `LibraryIndex` and `resolve_playback_uri`.

### Where a wishlist album shows up when read by today's code

| Surface | A: intermingle | C: hybrid |
|---|---|---|
| Album grid `albums()` | leaks | - |
| Home `top_albums` | leaks | - |
| `artists()` | leaks | - |
| `search()` | leaks | - |
| `search()` after the next library scan | leaks | **leaks** |
| `tracks_for_genre()` | leaks | - |
| `top_tracks()` | leaks | **leaks** |
| Magic playlist `source is bandcamp` | leaks | **leaks** |
| `top_artists` (artist play time) | leaks | **leaks** |
| `all_tracks()` (no production caller) | leaks | leaks |

Positive control: model A's album appears in `albums()`. It fired.

### Name collision (model A)

The probe planted three stream tracks for a wishlisted album whose names match an album the user holds as a local rip. **No rows were created. The three wishlist stream sources were attached to the user's own tracks 1 to 3.**

The reason: `_upsert_many` resolves the album by name (`INSERT OR IGNORE`, `UNIQUE(album_artist, album)`). The canonical-track collapse then merges each stream into the local track with the same number. Nothing about it is visible. The rip silently starts carrying unowned streams, and a later "remove from wishlist" that deletes by source would strip sources from owned tracks.

### Resolver behaviour in an older build

| Case | What mpv gets |
|---|---|
| C, cached URL still valid | the cached URL. It plays. |
| C, cached URL expired (CDN answers 410) | the dead cached URL. Refresh is impossible because `get_collection_item("wishlist")` finds nothing. mpv fails, the queue advances, and `ended_cleanly` keeps it from counting as a play (KAMP-732). |
| Bare `bandcamp://<id>/<n>`, where `<id>` equals an owned `sale_item_id` | a refresh against **the owned album's page** with the wrong track number. Positive control fired. |

### Purchase hand-off (model C)

| Sequence | Result |
|---|---|
| Naive: buy, then sync twice | **forks**: 3 wishlist tracks plus 3 new owned tracks for one 3-track album. The wishlist rows are orphaned with their play counts. Positive control fired. |
| Promote before upsert, then sync twice | **same 3 track ids**, one album, `album_id` linked, play counts kept, playlist entry kept |
| Same, the album's `date_added` | **the materialization date, not the purchase date** (see Purchase transition) |

## Feature inventory

Every SQL statement on `tracks`, `albums`, `tracks_with_stats`, `track_sources` and `track_stats` lives in `kamp_core/library.py` and `kamp_core/criteria.py`. A scripted scan maps each one to its enclosing function: about 100 functions, about 51 of which read the base `tracks` table directly rather than the view.

The table groups them by what decides their behaviour under model C. "Safe" means the query is keyed on something a wishlist row can't match (an `album_id`, a `sale_item_id`-shaped URI, a collection row, a file path) and is checked by reading the query, not assumed.

| Area | Functions | Model C | Needs |
|---|---|---|---|
| Album grid, Home modules, artist list | `albums`, `top_albums`, `artists`, `get_playlist_module_content` (albums), `favorite_artists_with_pages`, `played_artists_with_pages`, `taste_labels` | safe: they read the `albums` table, or join it through `album_id` | nothing |
| Album aggregates and pruning | `_refresh_album_aggregates`, `prune_empty_albums`, `_refresh_album_source`, `_refresh_album_genre`, `_album_genre_maps` | safe: keyed on `album_id`, which is NULL for wishlist tracks | nothing |
| Search | `search` (FTS joined to the view), `_rebuild_fts`, `_refresh_track_fts_row` | **leaks after the next scan**: `_rebuild_fts` copies every base `tracks` row | exclude wishlist rows from FTS (KAMP-810) |
| Track lists outside albums | `top_tracks`, `all_tracks`, `tracks_for_genre`, `get_track_by_id`, `get_track_by_path` | `top_tracks` leaks. The id and path lookups must **keep** returning wishlist tracks, because the queue and resolver depend on them. | filter `top_tracks`; leave the lookups alone |
| Smart playlists | `evaluate_magic_playlist`, `get_magic_playlist_tracks`, `count_magic_criteria`, `criteria.py` (`track.source` maps any stream to `bandcamp`) | **leaks** | exclude by provider (KAMP-810). Decide whether the `source` criterion should say `wishlist`. |
| Playlists | `get_playlist_tracks`, `tracks_for_playlist`, `playlists_for_tracks`, `search_playlists` | membership is opt-in: a wishlist track appears only if the user added it | decide whether adding is allowed (recommended: yes) |
| Listening stats | `record_track_started`, `record_played`, `record_play_time`, `top_artists`, `get_stats` | play counts land on the wishlist track's own `track_stats`. The album aggregate is skipped (no `album_id`). Artist play time is credited **by name**, so `top_artists` and the crate's taste seed (`discovery.py`) include wishlist listening. `get_stats` counts the rows. | Decision: is wishlist listening in the user's artist stats? Recommended: yes, it is real listening. Exclude the rows from `track_count`. |
| Bandcamp identity matchers | `_tracks_by_sale_item`, `_heal_repurchased_releases`, `_file_sources_for_item`, `all_downloads_streamable`, `materialize_stream_tracks`, `_reconcile_scanned_tracks` (loose-single branch) | safe **only while** no `provider_item_id` equals a `sale_item_id`: all six match `provider_item_id = ?` with no provider predicate | add `provider = 'bandcamp'` to each (KAMP-810) |
| The view's derived `sale_item_id` | `_create_tracks_with_stats_view` | gives wishlist tracks `sale_item_id = 'a<tralbum_id>'`, because the derivation ignores the provider | scope it to `provider = 'bandcamp'` (KAMP-810) |
| Downloads | `enqueue_download`, the download queue, size backfill, `materialize_stream_tracks` | safe: driven by `bandcamp_collection` and `sale_item_id` | the UI hides download actions (KAMP-808) |
| Stream sync | `sync_collection_stream`, `upsert_collection_item`, `update_remote_track_date_added`, `has_remote_album_tracks` | safe: keyed on the collection. There is no collection prune; only `prune_empty_albums`. | the promotion hook (KAMP-812) |
| Discovery Crate ownership | `in_library`, `attribute_purchases`, seed albums | safe: reads `bandcamp_collection` and `albums` | nothing |
| Genres | `apply_genres`, `remove_genre`, `rename_genre`, `create_genre_merge`, `_set_track_genres` | safe while wishlist tracks get no `track_genres` rows | don't write genres when materializing |
| Album art | `_remote_art_response` (server) | **broken for wishlist tracks**: it parses a `sale_item_id` from the URI, and its fallback matches albums by name, so a name collision serves the *owned* album's art | art by `item_art_id` (KAMP-809) |
| Extensions | `search` (injected), `update_metadata` / `set_artwork` keyed by MusicBrainz id | search inherits the FTS fix. Writes can't reach wishlist tracks, which have no MusicBrainz id. | nothing beyond FTS |
| Queue and restore | `PlaybackQueue`, `queue_state.py`, `resolve_playback_uri`, `resolve_lookahead_uri` | work unchanged by id. The resolver needs an `album_url` lookup for the wishlist provider. | resolver branch (KAMP-809) |
| Migrations and heals | `_migrate`, `_heal_*`, `_collapse_canonical_tracks`, `_backfill_canonical_children`, `_merge_album_pair`, `_attach_loose_local_singles` | safe: they run once on historical shapes, or key on `album_id`, `source='local'` or `album=''` | nothing |

## The three models

### A. Intermingle (rows in `albums` and `tracks`)

- **Every album-level surface leaks.** The grid, Home, artists, genres and search all show the album as owned unless each one learns a filter.
- **Album identity is name-keyed and the namespace is shared.** 14 of 1,009 wishlist albums already collide by name. The probe shows that a collision isn't a duplicate: it's a silent graft onto owned tracks.
- `albums.sale_item_id` is a foreign key to `bandcamp_collection`, so a wishlist album can't carry its identity there. It would need a second identity column and partial unique index on a table that has already needed three heals for forks (KAMP-523, 545, 682).
- **Worst downgrade.** An older build sees the album rows and shows them everywhere.

Rejected.

### B. Isolate (separate tables)

Downgrade-safe by construction, since an older build ignores tables it doesn't know. But the ticket's core requirement, play "like normal library items", runs through code that identifies a track by `tracks.id`, and a track with no library row has no id:
- **The queue persists ids.** `QueueStateWriter` saves `t.id` for every entry, and `Track.id` defaults to 0. Every wishlist entry would save as 0, and restore would drop them, because `get_track_by_id(0)` is `None`.
- **The resolver starts from `preferred_source(track.id)`.** With no id it falls back to the snapshot, which is exactly what KAMP-790 removed.
- **Play recording resolves through `track_sources`.** `record_played`, `record_track_started`, `set_favorite` and `record_play_time` would find nothing and do nothing silently. KAMP-814's play-count nudge would have nothing to count.
- **`playlist_tracks.track_id` is a foreign key to `tracks(id)`**, so a wishlist track can't be added to a playlist.
- The server's 30+ `get_track_by_id` call sites, `TrackOut.id`, and every renderer component keyed on `track.id` (queue rows, Now Playing, art by `trackId`) assume one id space.

Making B work means inventing a second id space (negative ids, or string keys) and teaching every one of those to branch on it. The purchase transition would still have to copy stats into `track_stats`. That is the KAMP-810 inventory, inverted and larger.

### C. Hybrid: "tracks yes, albums no" (recommended)

- **What C gets for free:** ids, so the queue, queue restore, the resolver, Now Playing, lookahead, play counts, scrobbling, favourites and playlists all work.
- **Album-level surfaces are safe by construction,** and stay safe in an older build, because the album entity is the `bandcamp_wishlist` row and no `albums` row exists. That covers the grid, Home, artists, album aggregates, Crate ownership and album art caching.
- **What C must still guard** is the track-level list in the inventory above:
  - FTS
  - `top_tracks`
  - smart playlists
  - `get_stats.track_count`
  - six unscoped identity matchers
  - the view's `sale_item_id` derivation
  - art

  Each is a one-line predicate on `provider`, not a redesign, and the probe gives KAMP-810 a regression test per surface.

## Identity

- **Source row:** `kind = 'stream'`, `provider = 'bandcamp_wishlist'`, `provider_item_id = '<type><tralbum_id>'` (for example `a1003242287`). The type prefix matters: the wishlist holds albums and single tracks, and their numeric ids share a space (`wishlist_album_ids` already warns about this).
- **URI:** `bandcamp://wishlist/<type><tralbum_id>/<n>`. The non-numeric first segment is what keeps an older resolver, and the UI's `trackSaleItemId`, from reading a `tralbum_id` as a `sale_item_id`. It still starts with `bandcamp:`, so every "is this an unresolved stream" check (`resolve_lookahead_uri`, `_canonical_track_uri`, queue restore) keeps working.
- **Album URL for refresh:** the resolver looks up `bandcamp_wishlist.item_url` by the source's `provider_item_id`, alongside the existing collection lookup. Once the wishlist row is gone, the track can no longer refresh (see Lifecycle).
- **Promotion match key:** `bandcamp_collection.tralbum_id` + `track_number`. It matched on all 15 real pairs. Never match on title: one of 156 titles differed at the same number, because tagging edits titles.

## Lifecycle

- **Materialize on queue or play, not on view.** KAMP-808 fetches the track list for display and keeps it out of the database. Rows are written when a wishlist album or track is first queued. That keeps the rows down to what the user has actually listened to, which is also the set worth carrying over on purchase, and it limits the downgrade leak.
- **Garbage collection** runs after a wishlist walk prunes an item, and after KAMP-811 removes one.
  - **Unreferenced tracks are deleted.** A track is referenced if it is in the current queue or a playlist, or has a non-zero play count or a favourite.
  - **Referenced tracks are kept but dimmed (decided at review).** The wishlist source is set to `is_available = 0`, and its cached stream URL is cleared. The tracks then render exactly like an unreleased pre-order track: dimmed in track lists (`TrackList.tsx`) and skipped by album play, which already filters to available tracks. Every play and insert handler must apply the same filter (KAMP-554).
  - **Removal through Kamp warns first.** A removal made from inside Kamp shows a confirmation when the album has tracks in playlists ("N tracks are in M playlists. They'll stay there, unavailable."). A removal made on Bandcamp gets the same outcome without a prompt, since no one is there to ask.
  - **Re-wishlisting or buying revives the same rows.** Matching on `provider_item_id` (`<type><tralbum_id>`) makes a re-wishlisted album flip its sources back to available, and a purchase goes through the promotion step. Either way the track ids, play counts and playlist entries survive.
  - **Garbage collection never deletes a track whose `tralbum_id` is in `bandcamp_collection`**, so a purchase the walk sees before the sync can still be promoted.
- **No stored stream URL outlives its expiry.** `track_sources.stream_url` / `stream_url_expires_at` are the resolver's cache with a TTL, which is compatible with the KAMP-666 rule against persisting URLs in `bandcamp_wishlist`.

## Purchase transition

Order matters, and the probe's naive run is the proof.

1. When `sync_collection_stream` meets a **new** sale item whose `tralbum_id` has materialized wishlist tracks, it **promotes them before calling `upsert_many`**. Each source is rewritten in place: `provider` becomes `'bandcamp'`, `provider_item_id` becomes the `sale_item_id`, the URI becomes `bandcamp://<sale_item_id>/<track_number>`, and the cached URL is cleared. `upsert_many` then finds the URIs in its `id_map`, **updates** the existing track ids, and links them to the owned album by name. This runs in the spawned sync worker, which has its own `LibraryIndex`.
2. **Reset `date_added` to the purchase date during promotion.** `update_remote_track_date_added` is MIN-wins, so the earlier materialization date survives it. The probe shows the purchased album sorting under "date added" as of the day it was first played, not the day it was bought.
3. **Both orders.** If the wishlist walk prunes the row before the sync runs, the materialized tracks must survive until then. Garbage collection must not delete tracks whose `tralbum_id` matches a collection row. If the sync runs first, the later prune finds nothing to collect.
4. **Re-upgrade heal.** A purchase synced by an older build (one with no promotion step) forks: the wishlist tracks with NULL `album_id` sit beside new owned tracks, and `_reconcile_scanned_tracks` can't pair them because their derived `sale_item_id` is `a<tralbum_id>`. KAMP-812 needs a startup heal that merges each such pair through `_merge_track_into`, keeping the wishlist track's id (it is what the queue and playlists reference) and its stats.
5. **Metadata after promotion:** `upsert_many` overwrites the catalogue fields from the owned page, so the owned album's names win. Play counts and favourites carry over, which the ticket asked about.

## Migration and rollback

- **No schema change** is needed: a new `provider` value and a URI shape, nothing more. There is no version bump and no migration to roll back.
- **What an older build does with C's data,** measured by the probe:
  - The album grid, Home, artists, genres and immediate search stay clean.
  - Wishlist tracks appear in `top_tracks`, `source is bandcamp` smart playlists and top artists, and in search after the old build's next scan.
  - Playback of a queued wishlist track works until its cached URL expires, then fails cleanly and is skipped without counting as a play.
  - A purchase synced while downgraded forks (heal in step 4 above).
- **The view-filter trap.** An older build rebuilds `tracks_with_stats` from its own code on every open and never checks for a newer `schema_version`. Any guard that lives *only* in the view disappears on downgrade. That's why C keeps wishlist albums out of `albums` structurally rather than filtering them.

## Recommendation and re-estimates

Adopt C. The epic's open questions, as decided at review:
- **Wishlist plays count and scrobble.** It's real listening, and KAMP-814's nudge needs the count.
- **Wishlist plays credit artist play time**, which also feeds the Crate's taste seed through `top_artists`.
- **Single-track items appear and play, following the Library's single rules.** A wishlisted track is materialized the way `fetch_album_tracks` already shapes a standalone single (KAMP-526): one track, `track_number` 1, the item title as its album.
- **Wishlist tracks can be added to playlists.** When the album later leaves the wishlist, the entries stay but become unavailable (see Lifecycle).

| Ticket | Was | Now | Why |
|---|---|---|---|
| KAMP-808 album page + [Buy] | LP | LP | Generalise `fetch_album_tracks` off `sale_item_id` (take a URI prefix). The page shows the fetched list without writing rows. |
| KAMP-809 play through the queue | 2xLP | **LP** | Under C the queue, restore, Now Playing and scrobbling are free. The remaining work is materializing on queue, the resolver's wishlist `album_url` branch, art by `item_art_id`, and making the add/insert handlers accept a wishlist album (diff them against each other, KAMP-554). |
| KAMP-810 wishlist-aware features | 2xLP | **LP** | Shrinks to the track-level list in the inventory: FTS, `top_tracks`, smart playlists, `get_stats`, six identity matchers, the view's `sale_item_id`, and garbage collection. The probe becomes the regression list. |
| KAMP-811 remove from wishlist | Side | Side | Plus the garbage-collection rule above. |
| KAMP-812 purchase hand-off | LP | LP | Prototype proven. Adds the `date_added` reset, both orders, and the re-upgrade heal. |

Follow-ups:
- **Refresh the wishlist as part of the Bandcamp sync (KAMP-806).** The 16-day-stale walk makes the Wishlist view wrong for anyone who doesn't dig. Constraints from the code:
  - **The walk can't run inside the sync worker.** `BandcampGovernor` refuses to exist in a subprocess (`bandcamp_ratelimit.py`), because a child instance would carry no backoff state. Run it from the sync's existing parent-side completion hook, `Syncer.on_collection_synced` (wired in `__main__.py` for KAMP-654 purchase attribution), on a background thread. Use the existing `WishlistWalker.refresh`, so the 1 h TTL, the single-walk guard and the governor's cooldown all apply unchanged. Because the hook already exists, no new `Syncer` callback is needed, and the KAMP-436 wrapper-setter trap doesn't arise.
  - **Don't stack the walk on the sync's own collection fetch.** Both hit the `fancollection` endpoint family, which allows three walks a minute before a 429, but the subprocess's 429s never reach the parent governor. Defer the walk by a few minutes after the sync, or forward the worker's rate-limit signal to the governor through `result_q`.
  - **The sync runs at every app start** (and on the poll interval, if one is set), so the wishlist is at most one launch plus the TTL stale.
  - **Hide owned items when reading, not by deleting them.** The Wishlist view should filter out `tralbum_id`s present in `bandcamp_collection`. That needs no request, takes effect the moment the sync writes the purchase, and doesn't depend on whether Bandcamp actually drops bought items from the wishlist (unverified). Deleting the row instead would be undone by the next walk if Bandcamp keeps it.
- KAMP-813 is unaffected. 10 wishlist items live on custom domains.
