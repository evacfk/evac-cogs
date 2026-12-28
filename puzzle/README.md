# Puzzle cog

A Red-DiscordBot cog for an image-reveal puzzle game. Load it with a pool of
images and it runs itself: it slices each image into pieces, posts random
pieces to a channel on a timer, lets members race to claim them with a
button and build up their own collection, and automatically starts a new
puzzle from a random image in the pool once enough people have completed the
current one.

## Install

Install it through Red's Downloader from this repo, or drop the `puzzle/`
folder into wherever your other local Red cogs live, then in Discord:

```
[p]load puzzle
```

(Requires Pillow, which Red already depends on, so nothing extra to
`pip install`.)

## Setup

1. `[p]puzzle` (admins) — opens the settings panel. Pick the puzzle channel
   first: that's where pieces get posted.
2. In staff chat, use `[p]puzzle addimage 4x4` with images attached.
   Open each button within five minutes. Supply one to three private answers
   separated by |, for example `Hana | Hana the husky | Husky`. The optional
   theme is public. Existing images still rotate. Use Key older image under
   `[p]puzzle settings` to enable guessing for them.
3. In the panel, optionally set the posting interval (random range in hours,
   re-rolled after every post so the schedule can't be camped; defaults to
   4-8), how many winners end a round (defaults to 1), and the winner role:
   a rotating "current champion" role given to each puzzle's winner(s) and
   automatically taken away from whoever held it before.
4. `[p]puzzle start` — starts the rotation. From here it runs itself:
   finishing a puzzle automatically kicks off the next random one from the
   pool.

### Sizing

`[p]puzzle addimage [size]` takes either:

- a **piece count**, e.g. `7` — 2 to 25 pieces, auto-arranged into rows, or
- an explicit **grid**, e.g. `4x4` — each side 2 to 10, an exact rectangle.

Leave it out and the server default is used: whatever the panel's default piece count
set, or 9 pieces if that was never set. All images attached to one
`addimage` command share the same size, and different images in the pool can
have different sizes. Byte-for-byte duplicates of an image already in the
pool are skipped automatically.

## Commands

Everything is under `[p]puzzle`. "Admin" means admin or Manage Server.

**Playing**

- `[p]puzzle status` — progress and per-player standings on the current puzzle.
- `[p]puzzle mypieces [member]` (aliases: `mine`, `collection`) — how many
  distinct pieces you (or someone else) have collected, with an image preview
  showing your claimed pieces in place and the rest blanked out.
- `[p]puzzle leaderboard` (alias: `lb`) — current season and all-time top 10, ranked by most puzzles won,
  then most pieces collected, across every round ever played on the server.
- `[p]puzzle gallery [id]` (aliases: `history`, `halloffame`) — hall of fame of
  completed puzzles, newest first, with winners, date and how long each took.
  Give an image ID to see that puzzle's completed picture again.

**Managing the pool**

- `[p]puzzle addimage [size]` (admin, attach image(s)) — add images to the pool.
- `[p]puzzle delimage <id>` (admin) — remove an image from the pool by ID.
- `[p]puzzle retire <id>` / `[p]puzzle unretire <id>` (admin) — take an image
  out of rotation for good / bring it back. Images are retired automatically
  when someone wins them. If the game paused because nothing eligible was
  left, adding or unretiring an image restarts it on its own.
- `[p]puzzle images [all]` (mod/admin/owner) — shows how many images are still
  playable (plus how many are retired and the total), then lists only the
  playable ones with IDs, piece counts and which one is active, with a labeled
  thumbnail grid. Won and retired images are hidden; `all` includes them. Not
  available to regular members because the preview reveals upcoming puzzles.
- `[p]puzzle next [id|clear]` (admin) — line up which images play next instead of
  a random pick. `next 12` adds #12 to the end of the queue; run it again to
  queue more (up to 10, in order). Each time a puzzle starts (after a win or
  skip, `start`, or a paused game resuming) the front of the queue is used;
  when it's empty, random rotation carries on. `next` alone shows the queue,
  `next clear` empties it. Queued images that were deleted or retired are
  skipped. To switch to the queue right now, the bot owner runs `[p]puzzle skip`.
  A queued image retires like any other once someone wins it.
- `[p]puzzle migratepool` (admin) — one-time cleanup for images added by an
  older version of the cog (converts the old grid format, backfills
  duplicate-detection hashes). Safe to run any time; it only touches entries
  that need it, and `[p]puzzle images` tells you when it's needed.

**Running a round**

- `[p]puzzle start` (admin) — start the rotation.
- `[p]puzzle stop` (admin) — stop and reset the current round (pool and
  settings are untouched).
- `[p]puzzle skip` (bot owner only) — immediately end the current puzzle with
  no winners declared and no full image posted, and move straight on to a
  new random image from the pool. A running test run keeps going against
  the new puzzle without needing to be restarted.
- `[p]puzzle testrun [seconds=10]` (admin) — fast-forward: posts a new piece
  every `seconds` seconds instead of waiting for the real interval, so you
  can watch the flow (pieces, claiming, win announcement) play out quickly.
  Uses the active puzzle if one's running, otherwise starts one from the
  pool. Runs indefinitely (auto-continuing through new puzzles) until you
  run `[p]puzzle teststop` — ignores the posting interval the whole time.
- `[p]puzzle teststop` (admin) — cancel an in-progress test run.

**Settings** (admin; `[p]puzzle` opens the panel, `[p]puzzle settings` prints a summary)

- **Round:** puzzle channel, posting interval, winners needed to end a round,
  winner role, and the default piece count
  (2-25) for images added without an explicit size (only affects images added
  afterwards).
- **Sharing & status:** shared-credit mode and its window (greater than 0, up
  to 60 minutes; defaults to 1), an announcement channel that also receives
  every completion post, and the live status message (pick a channel and it
  posts a standings message that updates on every claim; clear it to stop
  refreshing, the last message is left in place).
- **Pool & rewards:** low-pool warning threshold (default 2, `0` = off), the
  channel those warnings go to (defaults to the puzzle channel), and the win
  payout paid to every winner including all winners in shared mode (default
  20000, `0` = off).

## Playing Puzzle 2

Press Claim on a drop to collect it; you get private feedback. The drop itself
lists everyone who claimed it, split into New piece and Duplicate. The list
updates about two seconds after a claim and stays once the drop closes. More
opens Guess, Catch up, Standings, Season and Submit image. My Puzzle shows the
pieces you've collected (or the team's pieces in a community round), your daily
challenge and bests. The full image is posted when the puzzle is solved.
Use Alerts to opt into pings in the puzzle channel for new puzzles, special drops, positions
you lack, or every piece drop. All drops includes repeat positions and bonus drops, even if
you already own the piece or haven't claimed anything in the round.
Use status to reopen the board between drops.

Positions appear in shuffled cycles with no consecutive repeats. The base
interval scales to 85%, 65% and 50% after one, two and three cycles.
A public theme of Weekend Blitz halves the interval again. Posting checks run
every five minutes. The competitive roll is 75% standard, 10% double, 7%
mystery, 5% extended shared and 3% gold. Mystery and gold are extra shared
drops after at least two positions have appeared. Mystery awards a random
revealed missing piece. Gold lets you choose one except your last. Shared
deadlines are enforced at claim time. When the win threshold is reached on
a shared drop, only that drop remains open until its deadline.

Trades use spares only. Take spare on a recently claimed exclusive drop if
you have one copy. Shared repeats also give spares. The Post offer form lists
your spares and missing positions above the inputs. An offer confirms the
owner's side. Another member confirms with Accept. The bot rechecks both
inventories. No coins or reservations. Each pair can swap once in either
direction per round. An offer expires after 24 hours or when the round ends.
Catch up once per Pacific day when two or more pieces behind. New collectors
joining after the leader reaches halfway can get up to a quarter of a board.
Catch-up cannot tie or pass the leader.

Guess privately once per Pacific day. Capitalization, spacing and punctuation
are normalized. The earliest correct guess wins Detective recognition at
reveal. Image contributors and answer setters cannot guess their own image.
Staff should upload and review in private. Submit image needs discord.py 2.7
file upload support. Review submission under settings lets staff decline or
approve with an answer key. One pending image per member, 25 total, 8 MB each.

Every fifth completed rotation is cooperative. Each member contributes up to
one third of the board per Pacific day, rounded up. Use Trades during a team
round to vote on an upcoming theme if available. Staff queues take priority.
Team contributors earn a badge and season points. Competitive wins retain
the configured payout and rotating role. No new coin rewards or costs.

Monthly Pacific scoring gives one point per new position, two at halfway in
competitive play, two for the daily challenge, ten per win, five for first
correct guess and five for a team finish. Daily challenge points are separate
from Wonderland quests. Only distinct drop claims dispatch quest credit.
Season keeps up to 13 months. Gallery supports image browsing. Badges also
appear in mystats. Integrations can call await cog.get_puzzle_profile(member).

Settings reports the last ten results and two 28-day windows, using up to
100 completed rounds since the update. Repeat means participation in at
least two rounds in that window. A partial set does not establish abandonment.
Skipped puzzles are excluded. Previous participation cannot be reconstructed.
