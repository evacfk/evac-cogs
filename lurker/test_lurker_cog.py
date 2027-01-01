"""Behavior + import-smoke tests for the Lurker cog class.

redbot is faked (and discord.py topped up with any missing names) *inside a
fixture*, so these run the same with or without the real libraries installed
and never touch the shared root conftest.py.

What this proves: the decision logic (flag/unflag ordering, idempotency, race
guards, sweep, circuit breaker, report buffers) and clean imports. It does NOT
prove live Discord behaviour (real role edits, history scans, embeds rendering).
"""
import asyncio
import copy
import sys
import types
from datetime import datetime, timedelta, timezone

import pytest

NOW = datetime.now(timezone.utc)
DAY = 86400


# ------------------------------------------------------------------ fakes

class _Call:
    """What Red's Value() returns: awaitable AND an async context manager."""

    def __init__(self, val):
        self.val = val

    def __await__(self):
        async def _get():
            return copy.deepcopy(self.val.current())
        return _get().__await__()

    async def __aenter__(self):
        self.obj = copy.deepcopy(self.val.current())
        return self.obj

    async def __aexit__(self, *exc):
        if exc[0] is None:
            self.val.store(self.obj)


class _Val:
    def __init__(self, bucket, key, default):
        self.bucket, self.key, self.default = bucket, key, default

    def current(self):
        return self.bucket.get(self.key, copy.deepcopy(self.default))

    def store(self, value):
        self.bucket[self.key] = copy.deepcopy(value)

    def __call__(self):
        return _Call(self)

    async def set(self, value):
        self.store(value)


class _Group:
    def __init__(self, bucket, defaults):
        self._bucket, self._defaults = bucket, defaults

    def __getattr__(self, name):
        if name not in self._defaults:
            raise AttributeError(name)
        return _Val(self._bucket, name, self._defaults[name])

    def all(self):
        async def _all():
            return {k: _Val(self._bucket, k, d).current() for k, d in self._defaults.items()}
        return _all()

    def clear(self):
        async def _clear():
            self._bucket.clear()
        return _clear()


class FakeConfig:
    def __init__(self):
        self.data = {}
        self.gd, self.md = {}, {}

    @classmethod
    def get_conf(cls, *a, **k):
        return cls()

    def register_guild(self, **d):
        self.gd = d

    def register_member(self, **d):
        self.md = d

    def guild_from_id(self, gid):
        return _Group(self.data.setdefault(("g", gid), {}), self.gd)

    def guild(self, guild):
        return self.guild_from_id(guild.id)

    def member(self, m):
        return _Group(self.data.setdefault(("m", m.guild.id, m.id), {}), self.md)


class FakeRole:
    def __init__(self, rid, name, position, managed=False):
        self.id, self.name, self.position, self.managed = rid, name, position, managed

    def __eq__(self, o):
        return isinstance(o, FakeRole) and o.id == self.id

    def __hash__(self):
        return hash(self.id)

    def __lt__(self, o):
        return self.position < o.position

    def __le__(self, o):
        return self.position <= o.position

    def __gt__(self, o):
        return self.position > o.position

    def __ge__(self, o):
        return self.position >= o.position

    @property
    def mention(self):
        return f"<@&{self.id}>"


class FakeGuild:
    def __init__(self):
        self.id = 1
        self.default_role = FakeRole(1, "@everyone", 0)
        self.me = types.SimpleNamespace(top_role=FakeRole(900, "Bot", 100))
        self.roles = {}
        self.members = []
        self.channels = {}

    def add_role(self, role):
        self.roles[role.id] = role
        return role

    def get_role(self, rid):
        return self.roles.get(rid)

    def get_channel(self, cid):
        return self.channels.get(cid)

    def get_member(self, uid):
        return next((m for m in self.members if m.id == uid), None)


class FakeMember:
    def __init__(self, guild, uid, roles=(), joined_days_ago=400, bot=False):
        self.guild, self.id, self.bot = guild, uid, bot
        self.display_name = f"user{uid}"
        self.roles = [guild.default_role] + list(roles)
        self.joined_at = NOW - timedelta(days=joined_days_ago)
        self.deny = set()  # role ids whose add_roles must raise Forbidden
        guild.members.append(self)

    def __str__(self):
        return self.display_name

    @property
    def mention(self):
        return f"<@{self.id}>"

    async def add_roles(self, *roles, reason=None):
        await asyncio.sleep(0)
        if any(r.id in self.deny for r in roles):
            raise self._forbidden()
        for r in roles:
            if r not in self.roles:
                self.roles.append(r)

    async def remove_roles(self, *roles, reason=None):
        await asyncio.sleep(0)
        self.roles = [r for r in self.roles if r not in roles]

    def _forbidden(self):
        import discord

        class _Denied(discord.Forbidden):
            def __init__(self):
                Exception.__init__(self, "denied")
        return _Denied()

    def role_ids(self):
        return {r.id for r in self.roles if r != self.guild.default_role}


class FakeBot:
    def __init__(self, guild):
        self.guilds = [guild]
        self.cogs = {}
        self.loop = types.SimpleNamespace(create_task=self._create_task)

    def get_cog(self, name):
        return self.cogs.get(name)

    @staticmethod
    def _create_task(coro):
        coro.close()  # never run the background loops in unit tests
        return types.SimpleNamespace(cancel=lambda: None)


# --------------------------------------------------------------- fixture

@pytest.fixture
def mod(monkeypatch):
    import discord

    # top up whatever the installed/stubbed discord is missing (names used at def time)
    for name in ("Message", "Member", "Guild", "Role", "Interaction", "TextChannel",
                 "RawReactionActionEvent", "Reaction", "Thread", "ForumChannel", "User"):
        if not hasattr(discord, name):
            monkeypatch.setattr(discord, name, type(name, (), {}), raising=False)
    for name in ("Forbidden", "HTTPException", "NotFound"):
        if not hasattr(discord, name):
            monkeypatch.setattr(discord, name, type(name, (Exception,), {}), raising=False)
    if not hasattr(discord, "AllowedMentions"):
        monkeypatch.setattr(
            discord, "AllowedMentions",
            type("AllowedMentions", (), {"none": classmethod(lambda cls: cls())}), raising=False,
        )
    if not hasattr(discord, "abc"):
        monkeypatch.setattr(discord, "abc", types.SimpleNamespace(Messageable=object), raising=False)

    class _Cmd:
        def __init__(self, f, **kw):
            self.callback, self.kw = f, kw

        def command(self, *a, **kw):
            return lambda f: _Cmd(f, **kw)

    def _deco(*a, **kw):
        return lambda f: _Cmd(f, **kw)

    class _Cog:
        @staticmethod
        def listener(*a, **kw):
            return lambda f: f

    commands_ns = types.SimpleNamespace(Cog=_Cog, group=_deco, command=_deco)
    checks_ns = types.SimpleNamespace(
        admin_or_permissions=lambda **kw: (lambda f: f),
        mod_or_permissions=lambda **kw: (lambda f: f),
    )
    core = types.ModuleType("redbot.core")
    core.Config, core.checks, core.commands = FakeConfig, checks_ns, commands_ns
    utils = types.ModuleType("redbot.core.utils")
    fmt = types.ModuleType("redbot.core.utils.chat_formatting")
    fmt.humanize_list = lambda items: ", ".join(items)
    root = types.ModuleType("redbot")
    for name, m in (("redbot", root), ("redbot.core", core),
                    ("redbot.core.utils", utils), ("redbot.core.utils.chat_formatting", fmt)):
        monkeypatch.setitem(sys.modules, name, m)
    monkeypatch.delitem(sys.modules, "lurker.lurker", raising=False)

    import importlib
    module = importlib.import_module("lurker.lurker")
    yield module
    sys.modules.pop("lurker.lurker", None)


@pytest.fixture
def env(mod):
    guild = FakeGuild()
    lurker_role = guild.add_role(FakeRole(500, "lurker", 10))
    staff = guild.add_role(FakeRole(501, "Mod", 50))
    a = guild.add_role(FakeRole(601, "RoleA", 20))
    b = guild.add_role(FakeRole(602, "RoleB", 21))
    booster = guild.add_role(FakeRole(603, "Booster", 22, managed=True))
    cog = mod.Lurker(FakeBot(guild))
    return types.SimpleNamespace(
        mod=mod, cog=cog, guild=guild, lurker=lurker_role, staff=staff, a=a, b=b, booster=booster,
        cutoff=NOW.timestamp() - 30 * DAY,
    )


def _stale(env, member):
    """Pretend the member was last seen long ago."""
    env.cog._cache.setdefault(env.guild.id, {})[member.id] = NOW.timestamp() - 90 * DAY
    env.cog._loaded_guilds.add(env.guild.id)


class FakeChannel:
    def __init__(self, cid):
        self.id, self.sent, self.fail = cid, [], None

    @property
    def mention(self):
        return f"<#{self.id}>"

    async def send(self, content=None, **kw):
        if self.fail:
            raise self.fail
        self.sent.append((content, kw))


def _post_in_lurker_channel(env, member, welcome=None, welcome_id=None):
    """Drive the real on_message listener for a flagged member posting in #lurker."""
    lurker_chan = FakeChannel(700)
    env.guild.channels[700] = lurker_chan
    if welcome is not None:
        env.guild.channels[welcome.id] = welcome

    async def _run():
        cfg = env.cog.config.guild(env.guild)
        await cfg.lurker_role_id.set(env.lurker.id)
        await cfg.lurker_channel_id.set(700)
        if welcome_id is not None:
            await cfg.welcome_channel_id.set(welcome_id)
        deleted = []

        async def _delete():
            deleted.append(True)

        msg = types.SimpleNamespace(
            guild=env.guild, author=member, channel=lurker_chan,
            delete=_delete,
        )
        await env.cog.on_message(msg)
        return deleted

    return _run()


@pytest.fixture
def as_member(mod, monkeypatch):
    """on_message only handles discord.Member authors; make FakeMember qualify."""
    import discord
    monkeypatch.setattr(discord, "Member", FakeMember, raising=False)
    monkeypatch.setattr(mod.discord, "Member", FakeMember, raising=False)


# ----------------------------------------------------------------- tests

def test_module_imports_and_defines_cog(mod):
    assert hasattr(mod, "Lurker")
    assert mod.VERSION == "2.8.0"
    for name in ("lurker_version", "lurker_backfill", "lurker_backfill_confirm",
                 "lurker_sweep_preview", "lurker_sweep_run", "lurker_report",
                 "lurker_report_send", "lurker_exempt"):
        assert hasattr(mod.Lurker, name), name


async def test_flag_skips_member_who_is_recently_active(env):
    """REGRESSION (flip-flop): a stale backfill/sweep list must never re-flag someone
    whose live activity is recent."""
    m = FakeMember(env.guild, 10, roles=[env.a])
    env.cog._loaded_guilds.add(env.guild.id)
    env.cog._touch(env.guild.id, m.id)  # they just posted

    result = await env.cog._flag_member(m, env.lurker, set(), cutoff=env.cutoff, source="backfill")

    assert result == "active"
    assert m.role_ids() == {601}  # untouched
    assert await env.cog.config.member(m).flagged() is False


async def test_flag_unflag_roundtrip_then_stale_list_cannot_reflag(env):
    """REGRESSION (flip-flop): flag -> member posts in #lurkers (unflag) -> the
    still-running loop reaches them with its old list -> must be skipped."""
    m = FakeMember(env.guild, 11, roles=[env.a, env.b, env.booster])
    _stale(env, m)

    assert await env.cog._flag_member(m, env.lurker, set(), cutoff=env.cutoff, source="backfill") == "flagged"
    assert m.role_ids() == {500, 603}  # lurker + managed role kept
    assert await env.cog.config.member(m).stored_roles() == [601, 602]

    restored = await env.cog._unflag_member(m, env.lurker, source="post")
    assert restored == 2
    assert m.role_ids() == {601, 602, 603}
    assert await env.cog.config.member(m).flagged() is False

    again = await env.cog._flag_member(m, env.lurker, set(), cutoff=env.cutoff, source="backfill")
    assert again == "active"
    assert 500 not in m.role_ids()


async def test_flag_failure_does_not_strand_member_without_roles(env):
    """Adding Lurker fails -> member must keep every role (old order stripped first)."""
    m = FakeMember(env.guild, 12, roles=[env.a, env.b])
    _stale(env, m)
    m.deny = {500}

    with pytest.raises(env.mod.discord.Forbidden):
        await env.cog._flag_member(m, env.lurker, set(), cutoff=env.cutoff)

    assert m.role_ids() == {601, 602}
    assert await env.cog.config.member(m).flagged() is False

    m.deny = set()  # fixed (e.g. bot role moved) -> retry works and stored roles intact
    assert await env.cog._flag_member(m, env.lurker, set(), cutoff=env.cutoff) == "flagged"
    assert await env.cog.config.member(m).stored_roles() == [601, 602]


async def test_reflagging_flagged_member_never_overwrites_stored_roles(env):
    m = FakeMember(env.guild, 13, roles=[env.a, env.b])
    _stale(env, m)
    await env.cog._flag_member(m, env.lurker, set(), cutoff=env.cutoff)
    before = await env.cog.config.member(m).stored_roles()

    assert await env.cog._flag_member(m, env.lurker, set(), cutoff=env.cutoff) == "already"
    assert await env.cog.config.member(m).stored_roles() == before == [601, 602]


async def test_exempt_role_checked_against_current_roles(env):
    m = FakeMember(env.guild, 14, roles=[env.staff, env.a])
    _stale(env, m)
    assert await env.cog._flag_member(m, env.lurker, {501}, cutoff=env.cutoff) == "exempt"
    assert m.role_ids() == {501, 601}


async def test_concurrent_unflag_records_a_single_restore_event(env):
    m = FakeMember(env.guild, 15, roles=[env.a])
    _stale(env, m)
    await env.cog._flag_member(m, env.lurker, set(), cutoff=env.cutoff, source="manual")
    env.cog._events.clear()

    await asyncio.gather(
        env.cog._unflag_member(m, env.lurker, source="post"),
        env.cog._unflag_member(m, env.lurker, source="post"),
    )
    events = env.cog._events[env.guild.id]
    assert [e["kind"] for e in events] == ["unflag"]
    assert m.role_ids() == {601}


async def test_unflag_tolerates_deleted_role_and_unrestorable_role(env):
    m = FakeMember(env.guild, 16, roles=[env.a])
    _stale(env, m)
    await env.cog._flag_member(m, env.lurker, set(), cutoff=env.cutoff)
    # one stored role gets deleted, one ends up above the bot
    await env.cog.config.member(m).stored_roles.set([601, 9999, 888])
    env.guild.add_role(FakeRole(888, "TooHigh", 500))

    restored = await env.cog._unflag_member(m, env.lurker, source="mod")
    assert restored == 1
    assert m.role_ids() == {601}


async def test_report_events_flush_and_bulk_counts(env):
    m = FakeMember(env.guild, 17, roles=[env.a])
    env.cog._record_event(env.guild.id, "flag", m, "sweep")
    env.cog._record_event(env.guild.id, "flag", m, "backfill")
    env.cog._record_event(env.guild.id, "flag", m, "backfill")

    await env.cog._flush_events(env.guild.id)

    cfg = env.cog.config.guild(env.guild)
    events = await cfg.report_events()
    assert [e["src"] for e in events] == ["sweep"]  # bulk never listed individually
    assert (await cfg.report_counts())["backfill"] == 2
    assert env.cog._events[env.guild.id] == []


async def test_unload_flushes_activity_so_reload_loses_nothing(env):
    env.cog._loaded_guilds.add(env.guild.id)
    env.cog._touch(env.guild.id, 42)
    await env.cog.cog_unload()
    stored = await env.cog.config.guild(env.guild).last_active()
    assert "42" in stored


async def test_partial_cache_is_never_flushed_over_stored_data(env):
    """A touch before the guild's cache is loaded must not wipe stored activity."""
    await env.cog.config.guild(env.guild).last_active.set({"7": 123.0})
    env.cog._touch(env.guild.id, 42)  # NOT loaded yet
    await env.cog._flush_all()
    assert await env.cog.config.guild(env.guild).last_active() == {"7": 123.0}

    await env.cog._ensure_loaded(env.guild.id)  # now merges instead of replacing
    assert 7 in env.cog._cache[env.guild.id] and 42 in env.cog._cache[env.guild.id]


async def _prep_sweep(env, monkeypatch, n_stale):
    real_sleep = asyncio.sleep

    async def fast(_s):
        await real_sleep(0)
    monkeypatch.setattr(asyncio, "sleep", fast)

    cfg = env.cog.config.guild(env.guild)
    await cfg.enabled.set(True)
    await cfg.lurker_role_id.set(500)
    await cfg.exempt_role_ids.set([501])
    stale = [FakeMember(env.guild, 100 + i, roles=[env.a]) for i in range(n_stale)]
    active = FakeMember(env.guild, 200, roles=[env.a])
    mod_user = FakeMember(env.guild, 201, roles=[env.staff])
    newbie = FakeMember(env.guild, 202, roles=[env.a], joined_days_ago=3)
    bot = FakeMember(env.guild, 203, bot=True)
    env.cog._loaded_guilds.add(env.guild.id)
    for m in stale:
        env.cog._cache.setdefault(env.guild.id, {})[m.id] = NOW.timestamp() - 90 * DAY
    env.cog._touch(env.guild.id, active.id)
    return stale, active, mod_user, newbie, bot


async def test_sweep_flags_only_truly_inactive_members(env, monkeypatch):
    stale, active, mod_user, newbie, bot = await _prep_sweep(env, monkeypatch, n_stale=3)

    stats = await env.cog._sweep_guild(env.guild, NOW.timestamp())

    assert stats["flagged"] == 3 and stats["aborted"] is False
    assert all(500 in m.role_ids() for m in stale)
    for safe in (active, mod_user, newbie, bot):
        assert 500 not in safe.role_ids()
    sweeps = [e for e in env.cog._events[env.guild.id] if e["src"] == "sweep"]
    assert len(sweeps) == 3
    cfg = env.cog.config.guild(env.guild)
    assert (await cfg.last_sweep())["flagged"] == 3
    assert await cfg.last_sweep_ts() == pytest.approx(NOW.timestamp())


async def test_sweep_is_gated_to_once_per_24h(env, monkeypatch):
    await _prep_sweep(env, monkeypatch, n_stale=1)
    cfg = env.cog.config.guild(env.guild)
    await cfg.last_sweep_ts.set(NOW.timestamp() - 3600)
    assert await env.cog._sweep_guild(env.guild, NOW.timestamp()) is None


async def test_sweep_circuit_breaker_aborts_mass_flag(env, monkeypatch):
    stale, *_ = await _prep_sweep(env, monkeypatch, n_stale=5)
    cfg = env.cog.config.guild(env.guild)
    await cfg.sweep_max.set(3)

    stats = await env.cog._sweep_guild(env.guild, NOW.timestamp())

    assert stats["aborted"] is True and stats["candidates"] == 5
    assert all(500 not in m.role_ids() for m in stale)  # nobody touched
    assert (await cfg.last_sweep())["aborted"] is True


async def test_digest_quiet_week_and_busy_week(env):
    chan = types.SimpleNamespace(id=700, mention="#lurkers")
    env.guild.channels[700] = chan
    await env.cog.config.guild(env.guild).lurker_role_id.set(500)
    await env.cog.config.guild(env.guild).lurker_channel_id.set(700)
    now = NOW.timestamp()

    quiet, csv_none = await env.cog._build_digest(env.guild, [], {}, now - 7 * DAY, now)
    assert "No lurker activity" in quiet.description
    assert csv_none is None

    events = [
        {"uid": i, "name": f"u{i}", "ts": now, "kind": "flag", "src": "sweep"} for i in range(20)
    ] + [{"uid": 99, "name": "u99", "ts": now, "kind": "unflag", "src": "post"}]
    busy, csv_text = await env.cog._build_digest(env.guild, events, {"backfill": 5}, now - 7 * DAY, now)
    names = [f.name for f in busy.fields]
    assert any(n.startswith("Flagged by daily sweep (20)") for n in names)
    assert "Restored" in names and "Backfill" in names
    assert csv_text and csv_text.count("\n") == 22  # header + 21 events + trailing newline


# ------------------------------------------------- write-reduction (v2.1.0)

async def test_touch_skips_a_fresh_timestamp_and_does_not_mark_dirty(env):
    """REGRESSION: every message used to mark the guild dirty, so the whole
    1.5 MB Config file was rewritten on each flush. A fresh stamp needs no write."""
    gid, uid = env.guild.id, 42
    env.cog._loaded_guilds.add(gid)
    env.cog._cache[gid] = {uid: NOW.timestamp() - 60}  # active a minute ago
    env.cog._dirty.clear()

    env.cog._touch(gid, uid)

    assert gid not in env.cog._dirty
    assert env.cog._cache[gid][uid] == pytest.approx(NOW.timestamp() - 60)  # unchanged


async def test_touch_refreshes_a_stale_timestamp_and_marks_dirty(env):
    gid, uid = env.guild.id, 42
    env.cog._loaded_guilds.add(gid)
    env.cog._cache[gid] = {uid: NOW.timestamp() - 2 * DAY}
    env.cog._dirty.clear()

    env.cog._touch(gid, uid)

    assert gid in env.cog._dirty
    assert env.cog._cache[gid][uid] > NOW.timestamp() - 60


async def test_first_ever_touch_is_recorded(env):
    env.cog._touch(env.guild.id, 7)
    assert 7 in env.cog._cache[env.guild.id]
    assert env.guild.id in env.cog._dirty


def test_flush_interval_is_hourly(mod):
    assert mod.Lurker.FLUSH_INTERVAL == 3600


def _spy_clear(env):
    calls = []
    orig = env.cog.config.member

    def member_spy(m):
        group = orig(m)
        real_clear = group.clear

        def clear():
            calls.append(m.id)
            return real_clear()
        group.clear = clear
        return group
    env.cog.config.member = member_spy
    return calls


async def test_member_leave_without_a_record_does_not_touch_config(env):
    """REGRESSION: on_member_remove used to clear() for every departure, rewriting
    the whole Config file even when the member had nothing stored."""
    m = FakeMember(env.guild, 10, roles=[env.a])
    calls = _spy_clear(env)

    await env.cog.on_member_remove(m)

    assert calls == []


async def test_member_leave_with_a_record_clears_it(env):
    """A flagged member who leaves must not carry stale state back on rejoin."""
    m = FakeMember(env.guild, 10, roles=[env.a])
    await env.cog.config.member(m).stored_roles.set([601, 602])
    await env.cog.config.member(m).flagged.set(True)
    calls = _spy_clear(env)

    await env.cog.on_member_remove(m)

    assert calls == [10]
    assert await env.cog.config.member(m).flagged() is False
    assert await env.cog.config.member(m).stored_roles() == []


async def test_unflag_clears_the_record_in_one_write(env):
    """Restoring a member must leave no default-valued entry behind, and must do it
    with a single clear() rather than two separate sets."""
    m = FakeMember(env.guild, 10, roles=[env.lurker])
    await env.cog.config.member(m).stored_roles.set([601, 602])
    await env.cog.config.member(m).flagged.set(True)
    calls = _spy_clear(env)

    restored = await env.cog._unflag_member(m, env.lurker, source="mod")

    assert restored == 2
    assert m.role_ids() == {601, 602}                    # roles back, Lurker gone
    assert calls == [10]
    assert env.cog.config.data[("m", env.guild.id, 10)] == {}  # no leftover entry


# ---------------------------------------------------------------- year club (v2.2)

def _years_ago(years, extra_days=0):
    """A join timestamp `years` calendar years ago (+extra_days earlier), safely away from today's boundary."""
    from celebrations.constants import TZ
    now_local = datetime.now(TZ)
    try:
        j = now_local.replace(year=now_local.year - years)
    except ValueError:  # Feb 29
        j = now_local.replace(year=now_local.year - years, day=28)
    return j - timedelta(days=extra_days)


class FakeCelebrations:
    """Stands in for the celebrations cog, which now owns the year club roles."""

    def __init__(self, mapping, enabled=True, birthday_role=None):
        self.mapping, self.enabled, self.birthday_role = mapping, enabled, birthday_role

    async def transient_role_ids(self, guild):
        ids = {self.birthday_role} if self.birthday_role else set()
        return ids | (set(self.mapping.values()) if self.enabled else set())

    async def club_role_for(self, member):
        from celebrations import engine as ce
        if not self.enabled or member.joined_at is None:
            return None
        years = ce.years_completed(member.joined_at.timestamp(), datetime.now(timezone.utc).timestamp())
        return ce.club_target(years, self.mapping)


def _club_env(env, enabled=True):
    club = {n: env.guild.add_role(FakeRole(700 + n, f"{n} year club!", 30 + n)) for n in range(1, 13)}
    env.cog.bot.cogs["Celebrations"] = FakeCelebrations({n: r.id for n, r in club.items()}, enabled=enabled)
    env.cog.config.guild(env.guild).lurker_role_id.store(env.lurker.id)
    return club


def _member_joined(env, uid, joined_dt, roles=()):
    m = FakeMember(env.guild, uid, roles=roles)
    m.joined_at = joined_dt
    return m


async def test_flag_never_stores_club_roles_and_unflag_restores_current_year(env):
    """REGRESSION: lurker used to store the year role at flag time and restore that
    stale role later, e.g. a member flagged in year 2 came back holding '2 year club!'
    in year 3 (or stacked with the right one)."""
    club = _club_env(env)
    m = _member_joined(env, 40, _years_ago(3, 2), roles=[env.a, club[2]])
    _stale(env, m)

    assert await env.cog._flag_member(m, env.lurker, set(), cutoff=env.cutoff, source="sweep") == "flagged"
    assert await env.cog.config.member(m).stored_roles() == [env.a.id]

    await env.cog._unflag_member(m, env.lurker, source="post")
    assert m.role_ids() == {env.a.id, club[3].id}


async def test_unflag_filters_stale_club_role_stored_by_older_version(env):
    club = _club_env(env)
    m = _member_joined(env, 41, _years_ago(5, 2), roles=[env.lurker])
    await env.cog.config.member(m).stored_roles.set([env.b.id, club[1].id])
    await env.cog.config.member(m).flagged.set(True)

    await env.cog._unflag_member(m, env.lurker, source="post")
    assert m.role_ids() == {env.b.id, club[5].id}


async def test_club_roles_are_stored_normally_when_yearclub_is_off(env):
    club = _club_env(env, enabled=False)
    m = _member_joined(env, 42, _years_ago(3, 2), roles=[env.a, club[3]])
    _stale(env, m)
    await env.cog._flag_member(m, env.lurker, set(), cutoff=env.cutoff, source="sweep")
    assert await env.cog.config.member(m).stored_roles() == [env.a.id, club[3].id]


# ------------------------------------------------------------ dashboard page

def _dash_user(env, uid, *, manage_guild=False, manage_roles=False, is_mod=False, owner=False):
    m = FakeMember(env.guild, uid)
    m.guild_permissions = types.SimpleNamespace(manage_guild=manage_guild, manage_roles=manage_roles)

    async def is_owner(u):
        return owner

    async def is_mod_(member):
        return is_mod

    env.cog.bot.is_owner, env.cog.bot.is_mod = is_owner, is_mod_
    return m


def test_dashboard_page_registration_params(mod):
    """REGRESSION: name=None registers as 'None' on the dashboard; needs an explicit name."""
    args, kwargs = mod.Lurker.dashboard_lurker.__dashboard_decorator_params__
    assert kwargs["name"] == "overview"
    assert tuple(kwargs["methods"]) == ("GET",)
    assert mod.Lurker.on_dashboard_cog_add  # mixin present
    assert mod.Lurker.__mro__[1].__name__ == "DashboardIntegration"


async def test_dashboard_denies_non_mod_and_shows_no_data(env):
    env.guild.name = "Wonderland"
    user = _dash_user(env, 70)
    out = await env.cog.dashboard_lurker(user, env.guild)
    wc = out["web_content"]
    assert wc["denied"] is True and wc["rows"] == []


async def test_dashboard_overview_for_mod_has_only_settings_and_counts(env):
    env.guild.name = "Wonderland"
    env.lurker.members = [object(), object()]
    env.guild.channels[7] = types.SimpleNamespace(id=7, name="lurkers")
    cfg = env.cog.config.guild(env.guild)
    await cfg.lurker_role_id.set(500)
    await cfg.lurker_channel_id.set(7)
    await cfg.exempt_role_ids.set([501])
    await cfg.last_active.set({"1": 1.0, "2": 2.0, "3": 3.0})
    user = _dash_user(env, 71, is_mod=True)

    out = await env.cog.dashboard_lurker(user, env.guild)
    rows = dict(out["web_content"]["rows"])
    assert out["web_content"]["denied"] is False
    assert rows["Lurker role"] == "lurker"
    assert rows["Reactivation channel"] == "lurkers"
    assert rows["Members currently flagged"] == "2"
    assert rows["Members with tracked activity"] == "3"
    assert rows["Exempt roles"] == "Mod"
    assert rows["Last sweep"] == "never"
    # page view must not write Config or load the cache
    assert env.guild.id not in env.cog._loaded_guilds


async def test_dashboard_allows_manage_roles_and_owner(env):
    env.guild.name = "W"
    for uid, kw in ((72, {"manage_roles": True}), (73, {"manage_guild": True}), (74, {"owner": True})):
        user = _dash_user(env, uid, **kw)
        out = await env.cog.dashboard_lurker(user, env.guild)
        assert out["web_content"]["denied"] is False, kw


def test_dashboard_template_escapes_values():
    jinja2 = pytest.importorskip("jinja2")
    from lurker.dashboard_view import PAGE_TEMPLATE

    html = jinja2.Template(PAGE_TEMPLATE).render(
        denied=False, guild_name="<b>x</b>", rows=[("Lurker role", "<script>alert(1)</script>")]
    )
    assert "<script>" not in html and "&lt;script&gt;" in html and "<b>x</b>" not in html


# ------------------------------------------------------ welcome-back notice

async def _flagged_member(env, uid=21):
    m = FakeMember(env.guild, uid, roles=[env.a, env.b])
    _stale(env, m)
    assert await env.cog._flag_member(m, env.lurker, set(), cutoff=env.cutoff, source="backfill") == "flagged"
    return m


async def test_default_welcome_channel_is_mod_chat(env):
    assert await env.cog.config.guild(env.guild).welcome_channel_id() == 912520841613418596


async def test_reactivation_posts_welcome_back_notice_to_mod_chat(env, as_member):
    m = await _flagged_member(env)
    mod_chat = FakeChannel(912520841613418596)
    await _post_in_lurker_channel(env, m, welcome=mod_chat)

    assert m.role_ids() == {601, 602}  # roles restored, lurker removed
    assert len(mod_chat.sent) == 1
    text, kw = mod_chat.sent[0]
    assert f"<@{m.id}>" in text
    assert "👀" in text
    assert "90 days" in text  # _stale() puts their last activity 90 days back
    assert "allowed_mentions" in kw  # never pings the member


async def test_welcome_back_says_a_while_when_nothing_is_known(env, as_member):
    m = await _flagged_member(env, 27)
    env.cog._cache[env.guild.id].pop(m.id, None)  # no tracked activity
    m.joined_at = None                            # and no join date
    chan = FakeChannel(912520841613418596)
    await _post_in_lurker_channel(env, m, welcome=chan)
    assert len(chan.sent) == 1 and "a while" in chan.sent[0][0]


async def test_welcome_back_falls_back_to_join_date(env, as_member):
    m = await _flagged_member(env, 28)
    env.cog._cache[env.guild.id].pop(m.id, None)
    m.joined_at = NOW - timedelta(days=200)
    chan = FakeChannel(912520841613418596)
    await _post_in_lurker_channel(env, m, welcome=chan)
    assert "200 days" in chan.sent[0][0]


async def test_welcome_notice_only_for_self_reactivation_not_mod_restore(env):
    m = await _flagged_member(env, 22)
    mod_chat = FakeChannel(912520841613418596)
    env.guild.channels[mod_chat.id] = mod_chat
    await env.cog._unflag_member(m, env.lurker, source="mod")
    assert mod_chat.sent == []


async def test_welcome_notice_can_be_disabled_or_redirected(env, as_member):
    m = await _flagged_member(env, 23)
    default_chat, other = FakeChannel(912520841613418596), FakeChannel(42)
    env.guild.channels[other.id] = other
    await _post_in_lurker_channel(env, m, welcome=default_chat, welcome_id=42)
    assert default_chat.sent == [] and len(other.sent) == 1

    m2 = await _flagged_member(env, 24)
    await env.cog.config.guild(env.guild).welcome_channel_id.set(None)  # `.lurkerset welcomechannel` w/ no arg
    await _post_in_lurker_channel(env, m2, welcome=default_chat)
    assert default_chat.sent == [] and len(other.sent) == 1  # off -> nothing anywhere


async def test_missing_or_broken_mod_channel_never_breaks_reactivation(env, as_member):
    m = await _flagged_member(env, 25)
    await _post_in_lurker_channel(env, m)  # channel not in guild
    assert m.role_ids() == {601, 602}

    m2 = await _flagged_member(env, 26)
    broken = FakeChannel(912520841613418596)
    broken.fail = m2._forbidden()
    await _post_in_lurker_channel(env, m2, welcome=broken)
    assert m2.role_ids() == {601, 602}


async def test_blocked_restore_retained_for_staff(env):
    m = FakeMember(env.guild, 11, roles=[env.a, env.b])
    _stale(env, m)
    await env.cog._flag_member(m, env.lurker, set(), cutoff=env.cutoff, source="backfill")
    env.a.position = 150
    await env.cog._unflag_member(m, env.lurker, source="post")
    assert await env.cog.config.member(m).restore_review() == [601]
    assert m.role_ids() == {602}


# ------------------------------------------------------------ .lurkerexempt

UID, UID2, RID = 300000000000000001, 300000000000000002, 400000000000000001


async def _exempt_cmd(env, target=None):
    sent = []

    async def send(content=None, **kw):
        sent.append(content)
    ctx = types.SimpleNamespace(guild=env.guild, author=types.SimpleNamespace(id=77), send=send)
    cfg = env.cog.config

    async def all_members(guild):
        return {k[2]: dict(v) for k, v in cfg.data.items() if k[0] == "m" and k[1] == guild.id}
    cfg.all_members = all_members
    await cfg.guild(env.guild).lurker_role_id.set(500)
    await env.mod.Lurker.lurker_exempt.callback(env.cog, ctx, target=target)
    return "\n".join(sent)


@pytest.mark.parametrize("target", [f"<@{UID}>", f"<@!{UID}>", str(UID)])
async def test_exempt_member_is_skipped_by_sweep_and_toggles_off(env, monkeypatch, target):
    await _prep_sweep(env, monkeypatch, n_stale=1)
    m = FakeMember(env.guild, UID, roles=[env.a])
    _stale(env, m)
    assert "now exempt" in await _exempt_cmd(env, target)
    await env.cog._sweep_guild(env.guild, NOW.timestamp())
    assert m.role_ids() == {601}
    assert await env.cog._flag_member(m, env.lurker, set()) == "exempt"  # backfill / .lurker path

    assert "no longer exempt" in await _exempt_cmd(env, target)
    await env.cog._sweep_guild(env.guild, NOW.timestamp(), force=True)
    assert 500 in m.role_ids()


async def test_exempting_a_lurker_restores_them_and_survives_leaving(env):
    m = FakeMember(env.guild, UID, roles=[env.a, env.b])
    assert await env.cog._flag_member(m, env.lurker, set()) == "flagged"
    assert "restored 2 role" in await _exempt_cmd(env, str(UID))
    assert m.role_ids() == {601, 602}
    await env.cog.on_member_remove(m)
    env.guild.members.remove(m)
    assert "left the server" in await _exempt_cmd(env)
    back = FakeMember(env.guild, UID)
    assert await env.cog._flag_member(back, env.lurker, set()) == "exempt"
    env.guild.members.remove(back)
    assert "no longer exempt" in await _exempt_cmd(env, str(UID))  # removable after leaving


async def test_exempt_restore_refused_by_discord_is_reported(env):
    m = FakeMember(env.guild, UID, roles=[env.a])
    await env.cog._flag_member(m, env.lurker, set())
    m.deny.add(601)
    assert "still have the Lurker role" in await _exempt_cmd(env, str(UID))
    assert "still lurkers (1)" in await _exempt_cmd(env)


async def test_exempt_role_by_mention_and_id_does_not_mass_restore(env):
    vip = env.guild.add_role(FakeRole(RID, "VIP", 30))
    m = FakeMember(env.guild, UID, roles=[vip])
    await env.cog._flag_member(m, env.lurker, set())
    assert "1 member(s)" in await _exempt_cmd(env, f"<@&{RID}>")
    assert 500 in m.role_ids()
    assert await env.cog._flag_member(FakeMember(env.guild, UID2, roles=[vip]), env.lurker, set()) == "exempt"
    assert "no longer exempt" in await _exempt_cmd(env, str(RID))
    assert await env.cog.config.guild(env.guild).exempt_role_ids() == []


async def test_exempt_refuses_bad_targets(env):
    cfg = env.cog.config.guild(env.guild)
    assert "Names don't work" in await _exempt_cmd(env, "Mod")
    assert "No member or role" in await _exempt_cmd(env, str(UID))
    FakeMember(env.guild, UID, bot=True)
    assert "Bots are never" in await _exempt_cmd(env, str(UID))
    for role in (env.guild.default_role, env.lurker):
        assert "can't be exempt" in await env.cog._toggle_exempt_role(env.guild, role, env.lurker)
    await cfg.exempt_role_ids.set(list(range(25)))
    assert "Already at 25" in await env.cog._toggle_exempt_role(env.guild, env.a, env.lurker)
    await cfg.exempt_role_ids.set([RID])
    assert "deleted role" in await _exempt_cmd(env, str(RID))
    assert await cfg.exempt_role_ids() == [] and await cfg.exempt_members() == {}


def test_exempt_list_pages_stay_under_discord_limit(mod):
    lines = [f"line {i} " + "x" * 90 for i in range(100)]
    out = mod.engine.pages(lines)
    assert len(out) > 1 and max(map(len, out)) <= 1900 and "\n".join(out) == "\n".join(lines)
