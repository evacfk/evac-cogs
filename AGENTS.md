# AGENTS.md: evac-cogs (Red-DiscordBot cogs for the Wonderland Discord)

## What this repo is
Custom cogs for the Red-DiscordBot "HanaAPP" (prefix `.`), deployed by Red's Downloader straight from GitHub (branch `main`). The owner, Fareed, runs only Discord commands. You handle all git. Never hand him git commands.
- `INDEX.md` is the current list of cogs, versions, commands and links between cogs. Generate it with `python build_index.py`. Read it before changing anything.
- `TESTING.md` says which of three test environments each cog needs (stub, discord.py with stubbed Red, real Red on Python 3.11). A failure in the environment listed for that cog is real; in any other it is probably the environment. Read it first.
- `_panel/settings_panel.py` is copied byte-identically into every cog (`python _panel/sync.py`; `test_panel_sync.py` enforces it). Editing it changes every cog.

## File layout for every cog
- `engine.py`: pure game/business logic, zero discord.py/redbot imports. Fully pytest-able standalone.
- `models.py`: dataclasses, `to_dict()` / `from_dict()` at the Config boundary.
- `<name>.py`: the Cog class: commands, Config wiring, scheduled loops, views.
- `embeds.py` / `views.py`: Discord-facing rendering, kept separate from engine logic.
- `constants.py`: all Config defaults and lookup tables.
- `conftest.py` + `pytest.ini`: dev-only stub for redbot/discord.py, inert on the real host.
- `info.json` must sit flat directly inside the cog folder (`<cogname>/info.json`), never nested.

## Known gotchas: apply proactively
1. Nested command groups need `invoke_without_command=True`. Without it, discord.py's `Group.invoke()` runs the group's callback in addition to the matched subcommand. Check every `.group()`.
2. Every `tasks.loop` must be wrapped in try/except with logging, per guild. An unhandled exception silently kills the loop for every guild.
3. `info.json` nested one level too deep makes Red's Downloader silently report "no cogs available". Verify with `ls` or `git show HEAD --stat`.
4. Never store Discord CDN URLs as the permanent record (they expire in about 24h). Save the bytes to Red's data folder.
5. Day-boundary logic uses `America/Los_Angeles`, not UTC. Prefer a lazy-reset pattern (check on read against a stored date) unless a scheduled loop already exists for another reason.
6. Permission decorators live in `redbot.core.commands`, not `redbot.core.checks`. Check import paths against the installed Red version, not memory.
7. Restart durability is usually an accepted risk for in-memory session/game state (open lobbies, active fights, claim windows). Config-backed state (streaks, collections, schedule timers) is not. Confirm which bucket new state falls into.
8. Grep all installed repos for command-name collisions before naming a new command or group. One top-level group per cog, everything else nested. INDEX.md only covers collisions inside evac-cogs; it can't see Red core, third-party cogs or YAGPDB custom commands.
9. Race conditions on concurrent Discord events are real. Mark claimed/resolved state synchronously before any further `await`, and use a per-guild or per-resource `asyncio.Lock` around any check-then-set.
10. Cache Discord objects (messages, reactions) with extreme caution. `Reaction.count` and `users()` are frozen at fetch time. Prefer event-driven invalidation over a TTL, or don't cache.
11. Changing a registered Config default does not change values already saved for a guild. Existing servers need a one-time migration.
12. discord.py binds a view to the message it was sent with, and that view wins over the cog's persistent view. Old views keep answering with stale logic unless `cog_unload` stops every live view.
13. Red's permission rules go by `ctx.channel`. A hub command run from a button in another channel is refused unless it runs as if in the hub. Use `GambleThreads.run_from_card(interaction, key)`.
14. Hybrid command docstrings become slash descriptions: over 100 characters breaks `.slash sync`.
15. This bot's discord.py fork wants `discord.Poll(duration=timedelta(...))`, not a bare int. Check the API shape against the live fork, not memory.
16. Never `.reload` or unload the dashboard cog (RecursionError). Dashboard web handlers run on their own event loop; move Config writes and Discord calls onto the bot's loop.

## Testing discipline
- Every regression test must be verified revert-then-test: confirm it fails against the old code before trusting that it passes against the fix.
- Pure logic (engine, models, storage, embeds) gets full pytest coverage. Discord-facing code (views, the Cog class) gets at minimum an import smoke test under the stub.
- Passing tests prove logic and clean imports. They do NOT prove live Discord behavior (buttons, polls, role edits, this fork's exact API shape). Say what you could not test, so the owner knows what to try first.

## Deploy workflow
1. Sync to `origin/main`. Read only the cog being changed, plus the cogs on its Links line in INDEX.md.
2. Make the change. New tests must fail on the old code first. Bump the version constant (and `info.json` if it has a version field). If a member-facing command changed, update the `.wld` guide in the same push.
3. Run `python build_index.py`, then `pytest test_index.py test_panel_sync.py`, then the cog's own suite in its TESTING.md environment.
4. `git fetch` again right before pushing, because main moves during sessions. INDEX.md is usually the only conflict: take either side and regenerate it.
5. Commit with a short imperative message and push straight to main. If the push is blocked or refused, give the exact reason in one line and stop; don't retry another way. (If this environment can only open pull requests, say so once and stop; the owner decides.)
6. Confirm the push: fetch and compare the local and `origin/main` hashes.
7. Reply with what changed, what couldn't be tested live, and only the Discord steps:
   - One cog: `.cog update true <cogname>` (updates and reloads in one step)
   - Several cogs, or a change to `_panel/settings_panel.py`: `.cog update`
   - New cog: `.cog install evac-cogs <cogname>`, then `.load <cogname>`
   - Retired cog: `.unload <cogname>`, then `.cog uninstall <cogname>`
   - Gamble changes: also `.gamblehub setup`
   - No cog folder changed: say no Discord steps are needed.
8. No reload step, command recap or version probe in ordinary deploys. A version probe is only for something time-sensitive (a midnight rollover, a scheduled loop).

If `.cog update` claims "no new updates" but that seems wrong: `.unload <cog>`, `.cog uninstall <cog>`, `.cog install evac-cogs <cog>`, `.load <cog>`. Config and data directories persist independently of installed code.
If an update breaks something: revert, push, and give the same Discord steps.

## Working rules
- Audit before you change. If no change or a smaller one will do, say so instead of building.
- Diagnose by elimination with actual output, one candidate at a time. Reproduce before fixing.
- Real members' data is real. Never reset, delete or edit balances, progress or roles to test or fix something without the owner's explicit OK.
- Anything the owner pastes or runs himself: the full file, never a diff, written with `cat > file << 'EOF'`.
- Destructive or irreversible operations come as a dry-run command and a separate confirm command.
- He wants fewer commands and fewer cogs. Prefer folding into an existing cog, and one panel over many commands.
- Before adding to a cog, check its size in INDEX.md. Past about 5,000 lines or 20 commands, say what could be removed or split first.
- Anything that pays out wondercoin states its faucet, its cap and what sinks it.
- Casino and gambling commands run only in #wondercasino table threads and #bot-commands, never #cuddle. minigamehub posts in #cuddle.
- Doc hygiene: a design doc written before a build often drifts from what shipped. Prefer the code or a build log, and say when a doc is historical only.
- Read raw files with `curl -s https://raw.githubusercontent.com/<owner>/<repo>/main/<path>`. It can serve a stale copy for a few minutes after a push.
