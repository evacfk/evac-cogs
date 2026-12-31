"""Everything the guide says. Plain data, no discord/redbot imports.

An Entry is one command line. `requires` lists commands that must exist on the live bot
(every one) and `expand` lists commands where `{cmds}` in `usage` is replaced by the ones that
exist (the entry is hidden if none do). An entry with neither is always shown. That way a
renamed or unloaded cog quietly drops out of the guide instead of showing a broken line.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Entry:
    usage: str
    desc: str
    requires: tuple = ()
    expand: tuple = ()


@dataclass(frozen=True)
class Page:
    key: str
    emoji: str
    title: str
    blurb: str
    entries: tuple
    mod_only: bool = False
    body: str = ""   # optional text between the blurb and the command lines; `{#slug}` becomes a channel link


@dataclass(frozen=True)
class Channel:
    slug: str       # the channel name without its emoji prefix, used to find the live channel
    emoji: str
    desc: str
    # Channels whose access changes with something the member does (verifying, picking a role):
    public_link: bool = True   # False: the published copy shows the name only, never a link
    unlock: str = ""           # how to get in. A member who can't open it sees the name + this hint,
                               # instead of the channel vanishing ("" = hide it from them)


@dataclass(frozen=True)
class Section:
    title: str
    channels: tuple


PAGES = (
    Page("start", "🌱", "Start here", "New here? Do these first. Nothing is required.", (
        Entry(".birthday set <date>", "add your birthday", requires=("birthday set",)),
        Entry("Daily Cards", "a free card, once a day: tap the Daily Cards button in #wondercasino", requires=("card daily",)),
        Entry("/daily", "privately check what you still have left to do today", requires=("/daily",)),
        Entry(".wld search <word>", "find any command by what it does"),
    ), body="**1.** Introduce yourself in {#intro}\n**2.** Pick your roles in {#role-select}\n**3.** Say hi in {#cuddle}\n\n"
            "**Your daily loop** (buttons in {#wondercasino}, new every midnight Pacific)\n"
            "💵 **Payday**: free coins\n🎴 **Daily Cards**: a free card\n"
            "[[@quests|📜 **Daily Quests**: three small quests a day; each pays a third of your payday plus XP. Do one a day to build a streak with badges and prizes; spend coins to reroll a quest\n]]"
            "[[@play|☀️ **Play card** in {#cuddle}: the same buttons, plus **Your day**, which shows what you still have left today\n]]"
            "\n**When you have a minute**"),
    Page("economy", "💰", "Economy & Shop", "Earn, spend and send wondercoin.", (
        Entry(".bank balance", "check your coins", requires=("bank balance",)),
        Entry(".bank transfer @user <amount>", "send coins to someone", requires=("bank transfer",)),
        Entry(".leaderboard", "the richest members", requires=("leaderboard",)),
        Entry(".shop", "browse and buy items", requires=("shop",)),
    ), body="Claim your free coins with the **Payday** button in {#wondercasino}."),
    Page("casino", "🎰", "Casino",
         "Games happen in {#wondercasino}. Tap **Open a Table** on its menu for a personal table in a **public thread** visible to others with channel access, "
         "or pick a game from its dropdown. The commands below also work.", (
        Entry(".gamble", "same as the Open a Table button", requires=("gamble",)),
        Entry(".endgambling", "close your thread (run it inside the thread)", requires=("endgambling",)),
        Entry(".wonderjack table", "sit at the multiplayer blackjack table", requires=("wonderjack table",)),
        Entry("{cmds}", "table games: pick one and place your bet",
              expand=("slot", "blackjack", "coin", "dice", "craps", "cups", "hilo", "war", "double", "allin")),
        Entry(".dropcoins <amount> [grab|rain]", "drop your own coins in #cuddle (or use the #wondercasino dropdown); 10% is burned, grab = first click takes it, rain = everyone who clicks in 30 seconds splits it",
              requires=("dropcoins",)),
        Entry(".payouts", "what the slot machine pays", requires=("payouts",)),
        Entry(".duel @user <bet>", "challenge someone to a best-of-3 duel for coins. Each round you both secretly pick a move: "
              "Card Toss beats Hat Trick, Hat Trick beats Looking Glass, Looking Glass beats Card Toss, and you only get 3 of each. "
              "The winner takes the pot minus a small house cut. A rematch button appears for the loser", requires=("duel",)),
        Entry("Find a duel", "the button on the Play card in #cuddle and on the #wondercasino hub: say the most you'd wager and get matched with someone else "
              "who's searching. The stake is the lower of your two limits, and nothing is taken until you both press Ready",
              requires=("duel",)),
        Entry(".duel <bet>", "post an open challenge; the first person to press Accept gets the duel", requires=("duel",)),
        Entry(".duelstats [@user]", "a duel record, rank and streak. The Season ladder button shows the top 10; the top 3 each month split a prize pot",
              requires=("duelstats",)),
        Entry("Duel side bets", "watching a duel? Press a ticket button under it to back a fighter before the first result "
              "(one bet each, up to the wager); winners split the other side's pool", requires=("duel",)),
        Entry("Pixel Canvas", "the live canvas is pinned in #cuddle (press Open canvas), or pick it in the #wondercasino "
              "dropdown; every paint makes that pixel pricier and the coins are burned", requires=("gamble",)),
    )),
    Page("games", "🎮", "Games & Activities", "Things to do when you want to play.", (
        Entry(".fish", "go fishing", requires=("fish",)),
        Entry(".fishinfo [@user]", "your catches and fishing stats", requires=("fishinfo",)),
        Entry("Daily Cards", "the button in #wondercasino for a free daily pull and pack offers. Until midnight Pacific at the start of January 15, 2027, open or gift the Regular Pack for 10,000 to unlock the Extra Regular Pack for 50,000. The separate Winter Pack costs 100,000 for three different winter cards. One of each per Pacific day", requires=("card daily",)),
        Entry(".card", "your collection and showcase. Browse Sets with Prev and Next. When one card is missing, use Finish this set to wishlist it or privately review a spare swap before posting. Use Open Pack for pack offers, Trades for mutual wishlist matches, and My Character for Character Builder when loaded. Seasonal sets can still be completed by trading. Press 🔔 under a drop to get drop pings",
              requires=("card",)),
        Entry(".card find <name>", "search the pool with pictures or switch to List view. Open a card to see who has a spare or wishlisted it, wishlist it yourself, or upgrade it to Holo/Prismatic",
              requires=("card find",)),
        Entry(".card sell", "sell duplicate tokens, or trade cards up a rarity", requires=("card sell",)),
        Entry(".card trade @user", "swap cards and wondercoin after both accept. If a trade needs review, contact staff before trying again", requires=("card trade",)),
        Entry(".card give @user <card>", "give a card, or several by number: 810,780", requires=("card give",)),
        Entry(".card leaderboard", "top collectors by collection score", requires=("card leaderboard",)),
        Entry("Who's that?", "a blurry card character drops in #cuddle and sharpens every minute: reply to it with their "
              "name (3 guesses each). The first right answer wins a free card pull", requires=("minigamehub",)),
        Entry(".characterbuild", "test a draft with ten eligible characters you own. Continue adds three minutes of idle time once per draft. Finish for an illustrated result with a View Text option. The test preview skips saving builds and trait discoveries", requires=("characterbuild",)),
        Entry(".puzzle status", "open My Puzzle, trade spares once per pair per round, catch up, submit images or set alerts", requires=("puzzle status",)),
        Entry(".puzzle mypieces [@user]", "the pieces you've collected, with a preview", requires=("puzzle mypieces",)),
        Entry(".puzzle leaderboard", "monthly points and all-time wins", requires=("puzzle leaderboard",)),
        Entry(".puzzle gallery", "browse completed pictures and winners", requires=("puzzle gallery",)),
        Entry(".wonderpet me", "what you can still do for the pet today", requires=("wonderpet me",)),
        Entry(".wonderpet card", "bring the pet's card to the bottom of the chat", requires=("wonderpet card",)),
        Entry(".wonderpet carers", "this week's top carers", requires=("wonderpet carers",)),
        Entry(".connect4 [@user]", "play Connect 4 against the bot or a member", requires=("connect4",)),
        Entry(".tictactoe [@user]", "play Tic-Tac-Toe against the bot or a member", requires=("tictactoe",)),
    )),
    Page("profile", "🌟", "Profile & Levels", "Your progress, your stats and your milestones.", (
        Entry(".wld stats [@user]", "your record across every game"),
        Entry(".wprofile [@user]", "member card, badges and seasons. Hide the default birthday (month/day) in Customize → Privacy. See Rewards for role and style perks", requires=("wprofile",)),
        Entry(".profile", "view your profile", requires=("profile",)),
        Entry(".setprofile", "customize your profile", requires=("setprofile",)),
        Entry(".leveltop", "the level leaderboard", requires=("leveltop",)),
        Entry(".weekly", "this week's leaderboard", requires=("weekly",)),
        Entry(".lastweekly", "last week's leaderboard", requires=("lastweekly",)),
        Entry(".roletop", "leaderboard by role", requires=("roletop",)),
        Entry(".prestige", "reset your rank for a prestige", requires=("prestige",)),
        Entry(".stars @user", "reward a good noodle", requires=("stars",)),
        Entry(".startop", "the star leaderboard", requires=("startop",)),
        Entry(".birthday set <date>", "save your birthday (the year is optional)", requires=("birthday set",)),
        Entry(".birthday upcoming", "birthdays in the next 30 days", requires=("birthday upcoming",)),
        Entry(".yearclub check [@user]", "your years here and your club role", requires=("yearclub check",)),
        Entry(".userinfo [@user]", "details about a member", requires=("userinfo",)),
    )),
    Page("community", "🎉", "Community & Events", "What's happening in the server.", (
        Entry(".event list", "upcoming and live events in your local time", requires=("event list",)),
        Entry(".event mytz", "set the timezone used when you type event times", requires=("event mytz",)),
        Entry(".hg", "The Hunger Games: volunteer, sponsor a tribute or chip in for a group parachute, vote on the next arena "
              "twist, and see your stats, awards and the Hall of Victors",
              requires=("hg",)),
        Entry(".hg wager", "open your private wager panel in #bot-commands during the predictions pilot. "
              "Minimum 10,000 Wondercoins, 10% burn on settled pools. Free picks are on the Training Scores post.",
              requires=("hg wager",)),
        Entry("/rabbitdrop", "Rabbit Drop in the Verdict channel. Pick the number shown on the round, or type three movie titles on movie days. Lock in once before midnight Pacific. Scores and GIFs post in the round’s thread.",
              requires=("rabbitdrop",)),
        Entry(".verdict top", "this month's best crowd-readers", requires=("verdict top",)),
        Entry("/verdict suggest <question> | <a> | <b>", "suggest a daily question, privately (2-4 options)", requires=("verdict suggest",)),
        Entry(".bumpreward top", "top server bumpers", requires=("bumpreward top",)),
        Entry(".lumi compliment [@member]", "hear a warm compliment in Lumi's voice", requires=("lumi compliment",)),
        Entry(".lumi roast [@member]", "get an affectionate roast from Lumi", requires=("lumi roast",)),
        Entry("GM or GN in #gm-and-gn-only", "get a voice greeting from Lumi by DM. Each greeting has its own 12-hour cooldown",
              requires=("lumi greetingstats",)),
        Entry(".star / .unstar", "add or remove a message from the starboard", requires=("star", "unstar")),
    )),
    Page("music", "🎵", "Music & Fun", "Voice-channel music and small time-wasters.", (
        Entry(".play <song or link>", "play or queue a track", requires=("play",)),
        Entry("{cmds}", "control playback",
              expand=("pause", "skip", "stop", "queue", "now", "volume", "search", "shuffle", "repeat")),
        Entry("{cmds}", "just for fun", expand=("8", "choose", "flip", "roll", "rps", "urban")),
    )),
    Page("mod", "🛡️", "Mod Cheat Sheet", "Mods only. Which bot does what.", (
        Entry("Hana (Red)", "games, economy, roles, logging and the cogs listed here"),
        Entry("Alice (YAGPDB)", "automod (accounts under a day old, bad words, invite links) and kick, ban and mute"),
        Entry(".case  .casesfor  .softban  .slowmode  .rename  .names  .voicekick", "moderation on Hana",
              expand=()),
        Entry(".quarantine  .unquarantine  .lastactions", "Security cog tools", requires=("quarantine",)),
        Entry(".introform panel / prune", "repost the intro form, or clean old posts", requires=("introform",)),
        Entry(".introcleanup sweep", "clean intros left by members who left", requires=("introcleanup",)),
        Entry(".pulse", "server activity, heatmap and first-two-week retention. Use `.pulse settings` for setup", requires=("pulse",)),
        Entry(".afterdark", "Rabbit Hole access: opens its settings panel", requires=("afterdark",)),
        Entry(".lumi welcome", "set up or preview Lumi's voice welcomes", requires=("lumi welcome",)),
        Entry(".lumi greetingstats [@member]", "get GM and GN request counts by DM", requires=("lumi greetingstats",)),
        Entry("{cmds}", "post a voice question or story as Lumi",
              expand=("lumi question", "lumi story")),
        Entry(".lumi say <text>", "post a voice announcement as Lumi. Hana removes the command message after the audio posts if it has Manage Messages",
              requires=("lumi say",)),
        Entry(".card diagnostics", "usage report and a read-only card rotation shortlist", requires=("card diagnostics",)),
        Entry(".event adventure", "start The Lost Lantern cooperative pilot in this channel. Add cancel to end it early", requires=("event adventure",)),
        Entry(".event create <kind>", "schedule a movie or game night. Attach an image to the command to use it as the poster", requires=("event create",)),
        Entry(".event edit <ID>", "edit an event or attach a new poster to the command", requires=("event edit",)),
        Entry("{cmds}", "open a settings panel (needs Manage Server)",
              expand=("lurkerset", "minigamehub", "rejoinwatch", "celebrations", "puzzle", "introform", "introcleanup",
                      "gambleset", "duelset", "wonderjackset", "redditfeed", "tgfeed")),
        Entry("{cmds}", "settings panels that sit beside the member command",
              expand=("event settings", "verdict settings", "bumpreward settings", "wonderpet settings", "card settings",
                      "hg admin")),
        Entry(".card grant @user <card>", "admins: give any card, or several by number", requires=("card grant",)),
        Entry(".wld play", "the Play card: on/off, posting times, channels, tap counts; attach images to add banners"),
        Entry(".wld publish #channel", "post the guide or replace missing pages. Existing pages refresh after cog updates"),
        Entry(".wld roomperms [on|off]", "voice room owners' Manage Permissions: status, or switch it"),
        Entry(".wld nickname lock @target <nickname>", "verify the Shop purchase in the log, then apply the approved nickname for 24 hours",
              requires=("wonderland nickname lock",)),
        Entry(".wld nickname unlock @target", "end a purchased nickname lock early",
              requires=("wonderland nickname unlock",)),
        Entry(".dailyquests", "daily quests: on/off switch, rewards, XP weekend, quest pool, payment review and usage counts",
              requires=("dailyquests",)),
        Entry(".wld economy [@member]", "wondercoin report: supply, spread, which cogs add or remove coins, "
                                        "house results, and any coins moved outside the ledger; with a member, their last 25 changes"),
        Entry(".wld version", "version probe for this cog"),
    ), mod_only=True),
)

MAP = (
    Section("important", (
        Channel("announcements", "📣", "official news"),
        Channel("server-updates", "🛠️", "what changed on the server"),
        Channel("server-guide", "📖", "the full guide to features"),
        Channel("rules", "📜", "read before chatting"),
        Channel("role-select", "🌈", "pick your roles"),
        Channel("intro", "💌", "introduce yourself"),
        Channel("shop", "🏪", "browse and buy items"),
        Channel("starboard", "⭐", "the best posts, voted by members"),
        Channel("boosties", "💜", "for server boosters"),
    )),
    Section("chat", (
        Channel("cuddle", "🧸", "main chat"),
        Channel("pillow-talk", "🌙", "an adult version of cuddle where NSFW conversations are permitted",
                public_link=False, unlock="pick the role in role-select"),
        Channel("verified-chat", "✅", "for verified members", public_link=False, unlock="verify first"),
        Channel("bump-us", "🚀", "bump the server and earn rewards"),
        Channel("hunger-games", "🏹", "the weekly Hunger Games: volunteer, train, sponsor, vote, watch"),
        Channel("chat-topics", "🧵", "specific conversation topics"),
    )),
    Section("other", (
        Channel("verify", "🔐", "become a verified Wonderlandian!", public_link=False),
        Channel("qotd", "❓", "question of the day"),
        Channel("selfies", "📸", "selfie sharing"),
        Channel("share-your-pics", "🖼️", "photo sharing"),
        Channel("gm-and-gn-only", "🌗", "good morning and good night only"),
        Channel("counting", "🔢", "count together"),
    )),
    Section("wonderland arcade", (
        Channel("room creator", "🎮", "join it to create your own room"),
    )),
    Section("bots", (
        Channel("wondercasino", "🎰", "casino tables and games"),
        Channel("bot-commands", "🤖", "run bot commands here"),
    )),
)

MAP_KEY = "map"
HOME_KEY = "home"
