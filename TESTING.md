# Running the tests

Suites are per cog (`pytest <cog>/ -q`), not repo-wide. The cogs were written against different
test setups, so no single environment runs every suite green. Use the one listed for the cog.

Always also run `pytest test_index.py test_panel_sync.py` (green in A, B and C) and
`python build_index.py` before a push.

## The environments

| Env | What it is | Setup |
|---|---|---|
| **A. Stub** | Python 3.13, no discord.py, no Red. `conftest.py` stubs both. | `pip install --break-system-packages pytest pytest-asyncio pillow jinja2 aiohttp` in a venv that has no discord.py |
| **B. discord.py + stubbed Red** | Python 3.13, real discord.py, Red still stubbed. The default sandbox setup. | `pip install --break-system-packages discord.py pytest pytest-asyncio pillow jinja2` |
| **C. Real Red** | Python 3.11 with Red-DiscordBot installed (Red does not install on 3.13). | `uv venv --python 3.11 /tmp/redvenv`, then `uv pip install --python /tmp/redvenv/bin/python Red-DiscordBot pytest pytest-asyncio pillow jinja2 pip` |

## Which env for which cog

Checked on 2026-12-16. Some stub suites skip integration tests. Use C for full Red coverage where indicated.

| Cog | Use | Notes |
|---|---|---|
| afterdark | A or B | Fails in C (tests call stub command objects via `.func`) |
| bumpreward | B, `bash bumpreward/run_tests.sh` | Own runner loads `_redbot_stub`; plain `pytest bumpreward` errors |
| blackjacktable | C | Needs real `redbot.core.bank` |
| cardcollect | B | Errors in A and C |
| celebrations | A, B or C | |
| characterbuild | C | Tests the Red hybrid command and Discord buttons |
| dailyquests | C | Needs real `commands.Cog.listener` |
| duel | C | Needs real `redbot.core.bank` |
| gamble | C | Needs real `redbot.core.bank` |
| hungergames | B or C | 38 failures in A |
| lumi | C | Uses Red command callbacks. Fish Audio is mocked. |
| lurker | B or C | |
| minigamehub | C | Needs real redbot.core.bank |
| puzzle | C | Needs real `redbot.core.bank` |
| redditfeed | A | 3 tests fail in B and C: they read stub-only attributes (`embed.image_url`, `embed.footer_text`) |
| rejoinwatch | A, B or C | |
| secrethunt | C | Retired cog cleanup tests |
| serverpulse | A | Allow local loopback for the mock HTTP server. 9 tests fail in B and C: they read stub-only attributes (`embed.footer_text`, `modal.box`, `.callback`). `test_dashboard.py` also needs `jinja2` |
| tgfeed | A or B | |
| verdict | B or C | Errors in A |
| wonderdecay | C | Real Red commands with a faked bank |
| wonderevents | A, B or C | |
| wonderland | C | Needs Red’s config_fr fixture |
| wonderlandprofile | C | Real Red commands, Discord views and Pillow rendering |
| wonderpet | B or C | Errors in A |

## Reading a failure

- `cannot import name 'bank' from 'redbot.core'` or `has no attribute 'listener'`: you are in a
  stubbed-Red env but the cog needs real Red. Use C.
- `HTTPException.__init__() missing ... 'message'`: a test built a discord exception with one argument.
  discord.py 2.x wants `(response, message)`; use `discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "msg")`.
- `'Embed' object has no attribute 'footer_text'` (or `image_url`, `box`, `.callback`): the test is
  written for the stub and the env has real discord.py. Run it in A.
- Many errors at setup in cardcollect under C: it needs the stubbed Red data manager. Use B.

A failure that appears in the listed env for a cog is a real failure. A failure in any other env is
most likely this table, not the code.
