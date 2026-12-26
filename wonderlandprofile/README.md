# Wonderland Profile

Open `.wprofile` or `.wprofile @member`. The original LevelUp profile stays available. Level milestones save when you level up, even if announcements are off. Opening your own profile also saves newly observed achievements. Viewing someone else's profile is read-only. Cards already posted are snapshots. Reopen the command to see the latest avatar and statistics. Interactive controls expire after ten minutes. The tenure badge shows New member under one month, completed months under a year, or completed years. It uses the member's current server join date. Prestige appears after the first prestige.

## Get started

- **Customize > Background** follows your avatar by default. The renderer samples its visible colors, selects one of 40 landscape scenes and coordinates the outline, accent, title and progress bar. Transparent avatars fall back to Moon Palace. The server avatar takes priority. Change to the global avatar under Identity.
- Pick a scene to lock just the background, or use Auto to follow your avatar again. Colors > Avatar colors clears color overrides. Layout > Reset starts a fresh draft.
- Browse both galleries under Adjust. Upload a picture you have permission to use, paste a direct public HTTPS image URL, or choose your Discord banner. **Paste in chat** accepts the next attachment you send in the same channel within 90 seconds. The channel can see that message. **Upload** keeps the upload private. Both load an unsaved draft. Uploads are limited to 5 MB and 12 megapixels. Images are rendered as stills. The editor saves a local image copy only on Save.
- Layout > Import old profile previews the closest layout and compatible colors, font and background. Inspect before saving. No changes go back to LevelUp. Font samples use the bundled DejaVu fonts and readable installed LevelUp fonts.
- The default highlights are Messages, Voice hours, Badges earned, and Wondercoins. Pick up to four to customize them. Showcase describes the unlock requirement for each badge, marks pinned badges, and pins up to three. Badge guide opens the Achievements tab, which explains how to earn badges and highlights up to three close milestones across different stats. Rewards lists the ten frames and requirements. Collections shows your CardCollect showcase artwork, rarity, and any Holo or Prismatic finish. The featured card on the Collector layout shows the same details. Pick one under Featured card to put it on the Collector layout. Cards must still be owned and in your showcase.
- Looks has five presets and five previous appearances. Save commits the draft, slots and earned badges together. Cancel discards changes. Undo and Redo affect appearance edits only.
- Privacy hides selected statistics from future public cards and visitor detail views. Badges can still indicate milestones. Theme sharing is opt-in. A visitor presses Customize to preview a shared style with their own data. Personal uploads, text, frames and achievements never transfer.
- Admins can use `.wprofile settings` to control uploaded images and custom text.

## Integration notes

Providers in providers.py return detached dictionaries. Add a metric to the appropriate reader and define its milestones in engine.py. Keep published achievement names stable as these are the persistence keys. Live progress is derived on demand. LevelUp events archive reached level milestones without waiting for a profile visit. Opening your own profile also archives earned achievements, including retroactive unlocks supported by the current source data. Milestones lost before the profile observed them cannot be reconstructed. Rarity indicates difficulty, not the percentage of server members.

The LevelUp adapter reads existing profiles in db.configs and conf.users. It never calls get_conf, get_profile or LevelUp's profile renderer. Test the installed version against one known member with prestige, one without and a new account. Missing integrations should be absent or display a dash. Seasons shows monthly Puzzle results from Puzzle's retained history. Games > Puzzle shows lifetime totals.

Local validation uses the real Red environment in TESTING.md. Keep distribution assets with the cog, including assets/LICENSE.txt for DejaVu fonts.

## Level-up announcements

Level badge names, thresholds and emoji mirror Wonderland's LevelUp roles. Every level-up animates a short sweep. At role milestones, it also reveals the earned badge with a themed effect. Banners show adjacent roles on the LevelUp ladder, such as Mint Sprout at Level 1 to Bubble Blaster at Level 5. If animation encoding fails or exceeds the upload budget, the bot displays the still card. Previously earned level badges and their pins are carried over to the equivalent role milestones.

Use `.wprofile levelups preview [@member] [level]` in a staff channel to preview the next level or a chosen milestone with current rank. This leaves XP and announcements alone. Use `.wprofile levelups #channel` to choose where the custom announcements go, or `.wprofile levelups off` to disable them. Banners require a LevelUp version that dispatches `member_levelup`. They respect the member's LevelUp notification opt-out and Wonderland LevelUp privacy setting. They do not ping the member.

If the old LevelUp announcement also posts to that channel, remove its fixed notification channel with `.levelset levelchannel` once the new banner is ready. If normal LevelUp announcements are enabled in the source channel, exclude the banner channel using `.levelset ignore notify #channel` if it is not already excluded.

## Profile privacy and live badges

Your first `.wprofile` opens a private privacy review before you can post your card publicly. Coins, casino and duel stats, and LevelUp activity start hidden for unreviewed profiles. Existing saved privacy choices carry over. Automatic showcase picks show the highest badge in each achievement line. For manual pins, use **Customize > Showcase > Use highest tiers** to show the highest earned badge in each pinned achievement line. Selecting **Keep original tiers** restores the original pins.

Level badge names and emoji follow the guild's mapped LevelUp roles. Configured roles are used when available and the bundled Wonderland ladder serves as the fallback. A rename keeps the same milestone and pinned badge. On new banners, **Open profile** opens a private card and respects the member's visibility choices.

CardCollect, Puzzle, Duel, MinigameHub, DailyQuests, WonderPet, HungerGames, Verdict and BumpReward now send saved member progress to the profile. Pending changes are not badge evidence. LevelUp activity milestones such as voice time and stars still reconcile when the member opens their profile.

## Achievement titles

In **Customize > Rewards**, select any earned title. Use **More titles** to browse all pages or pick **No title** to restore the Wonderland heading. An equipped title appears with its badge above the display name. It also appears in level-up banners and profile save replies. Choose **Card only** to keep it off those replies. Custom subtitles and bios can still be edited separately in Identity. Other Hana cogs can opt in through the asynchronous `get_member_title(member)` lookup.

## Preparing the profile command switch

Enable and sync the trial slash command with `.slash enable wprofile` and `.slash sync`. Test `/wprofile` on your own card and on a member who hides their balance. It replies privately and follows the same first-use privacy flow as `.wprofile`.

The existing Wondercasino Profile button can switch in place using its direct reply mode. Run `.gamblehub addgame profile 👤 direct wprofile Profile` when ready, then tap the button as a regular member. Roll it back with `.gamblehub addgame profile 👤 direct profile Profile`.

The existing LevelUp `.profile` and `/profile` commands hold their current names. Before assigning those names to Wonderland Profile, choose a working legacy entry point, verify both prefix and app-command registration after a reload, and test reversing the route. LevelUp remains the source for XP, levels and roles.
