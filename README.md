# welcome to kamp

your music, beautiful

your artists, loved

your kamp, free

![meters n albums](./docs/kamp.gif)

---

## features

**love your library** - kamp celebrates the experience of listening with prominent album art, a configurable home page, and fast search. kamp will watch a folder for new files and tag them using musicbrainz. before it looks anything up, it makes an album's own tags agree (one album name, one year, track numbers from the file names, disc numbers from "Disc 1"/"Disc 2" folders or a "(Disc 2)" in the album title, which is then dropped), so an album shows up as one album even when musicbrainz can't help. then it weighs what it found, album by album: a confident match is written, a doubtful one is written and flagged (matched by album name only, a short ep, years that disagree, and so on), and an album musicbrainz can't find, can't be reached for, or refuses is held: it's imported with only its own tags tidied, no musicbrainz tags and no cover art fetched, instead of being set aside in the errors folder. albums whose files already carry a musicbrainz release id (picard-tagged ones, say) are looked up by that id and rewritten with musicbrainz's own titles. flagged and held albums wait in **needs review**, a tab of their own: it groups them by reason and shows which fields differ from the closest musicbrainz releases and what kamp already changed. press enter to accept the release shown, c to see another one, e to edit the album yourself, s to leave it for later, or d to dismiss it, and kamp moves on to the next album while it writes the last one. select several with shift to accept or dismiss them together. undo (ctrl+z, or cmd+z on a mac) takes your last action back until you close kamp, and restores the tags only: not the cover art, the release-group id, track and disc totals or the original date. if a file can't be written, its album stays on the list and says which track. the header counts what's left, and when the list is done kamp says that's the lot, with a short tally of the sitting. albums already in your library can get the same treatment, musicbrainz lookup and all: in edit mode, **re-check tags** shows what it would change before it changes anything, how sure it is and which release it matched. a flagged or held album goes to needs review when you apply it, even when there is nothing to write; one you dismissed there stays dismissed. re-check may change a field you edited yourself: those changes are marked, and counted next to apply. if musicbrainz can't be reached it says so, and counts down until you can check again. when the new tags rename the album, its page follows. run `kamp recheck --all` to preview the whole library (it looks every album up on musicbrainz, up to about 17 seconds an album, less when the files are well tagged, so it prints an estimate first), or `kamp recheck --all --local-only` for the quick local repair alone. if you don't like what you see, it's easy to edit album and track info. **quick edit** changes a title, an artist or the album's own fields right on the page. **advanced** puts every track in a grid, with every tag kamp keeps: titles, artists, album artist, album, year, release date, genres and label, plus column groups you switch on for disc and track numbers and their totals, the original date, musicbrainz ids, isrc and catalog number, the compilation flag, sort names and composer. set one value for every track in any column, or number tracks in order; nothing is written until you save. ids start locked, so you can copy one without changing it by accident. a number can't go past its total, and kamp warns, without stopping you, when the totals don't add up. the musicbrainz lookup in edit mode can write disc and track numbers too. drop an album you already have into the watch folder again (to upgrade the files, say) and it replaces the old files in place, keeping your edits to a track's artist and recording id and an album's genres, label and release date. the new files' release id, track numbers and cover art win over yours, and a track or album you renamed comes back as a second copy for now, as does a picard-tagged album imported before musicbrainz rewrote its titles; a bandcamp download replaces the files as before. a dropped-again album is decided like any other import, and one already flagged keeps its first review. 

**support your artists** - kamp integrates with bandcamp to help you get access to the music you support. just sign in to bandcamp and choose how often you want kamp to check, or press the sync button whenever you want to grab your latest acquisitions. your bandcamp wishlist gets a tab of its own, so the records you've been eyeing are never far away, sorted however you like. open one to see its tracks and play it, queue it, or play it next, right alongside your library. changed your mind? take it off your wishlist from kamp, and bandcamp hears about it too. kamp respects each artist's streaming limit: when you've used your free listens, it's time to buy.

**free as in freedom** - kamp will never cost anything and will never spy on you. your data stays local, we will never serve you ads, and never collect analytics. it's your library, not ours.

---

## installation

the latest release is always live at [kamp.fm](https://kamp.fm).

---

## development

wanna contribute? [developer docs are right here](./docs/development.md).