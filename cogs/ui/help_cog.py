# help_cog.py — Drop into your cogs/ folder
import discord
from discord import app_commands
from discord.ext import commands

# ── Category registry ──────────────────────────────────────────────────────────
CATEGORIES = {
    "start":       {"emoji": "🌟",  "color": 0x2ECC71, "label": "Getting Started"},
    "clans":       {"emoji": "🛡️",  "color": 0x9B59B6, "label": "Clans"},
    "mastery":     {"emoji": "🔰",  "color": 0x1ABC9C, "label": "Mastery & Badges"},
    "story":       {"emoji": "📖",  "color": 0x3498DB, "label": "Story Mode"},
    "boss":        {"emoji": "👹",  "color": 0x8E44AD, "label": "Boss Battles"},
    "battle":      {"emoji": "⚔️",  "color": 0x7B68EE, "label": "Battle"},
    "tournament":  {"emoji": "🏆",  "color": 0x5865F2, "label": "Tournaments"},
    "marketplace": {"emoji": "🛒",  "color": 0x9B59B6, "label": "Marketplace"},
    "shop":        {"emoji": "🎁",  "color": 0x2ECC71, "label": "Shop"},
    "leaderboard": {"emoji": "🏆",  "color": 0xF39C12, "label": "Leaderboard"},
    "boosters":    {"emoji": "📦",  "color": 0x1ABC9C, "label": "Boosters"},
    "spawncog":    {"emoji": "⚙️",  "color": 0xE74C3C, "label": "SpawnCog"},
    "casino":      {"emoji": "🎰",  "color": 0xE91E8C, "label": "Casino"},
    "avatar":      {"emoji": "🖼️",  "color": 0x5B6AE8, "label": "Avatars"},
    "moves":       {"emoji": "⚡",  "color": 0xFFD700, "label": "Battle Moves"},
    "matchups":    {"emoji": "🎯",  "color": 0xF39C12, "label": "Type Matchups"},
    "community":   {"emoji": "🏠",  "color": 0x5865F2, "label": "Community"},
    "tips":        {"emoji": "💡",  "color": 0x2ECC71, "label": "Pro Tips"},
}

# ── Battle Moves ───────────────────────────────────────────────────────────────
BATTLE_MOVES = {
    "attack": {
        "emoji": "⚔️",
        "cost": "-1.5 Stamina",
        "description": "Deals damage to opponent. Main offensive move.",
        "effects": [
            "Deals damage to opponent.",
            "Main offensive move.",
            "Builds Special Gauge when used.",
            "Gets type advantages.",
        ],
        "counters": "✅ Strong against Stamina\n❌ Weak against Defense (damage reduced)\n⚖️ Normal vs Attack",
        "extra": "Attack vs Stamina gets 1.2× damage bonus.",
    },
    "defense": {
        "emoji": "🛡️",
        "cost": "-1.5 Stamina",
        "description": "Reduces incoming Attack damage.",
        "effects": [
            "Reduces incoming Attack damage.",
            "Does NOT completely block attacks.",
            "Helps survive enemy pressure.",
            "Can trigger defensive abilities/passives.",
        ],
        "important": "Defense is NOT a counter attack.\nIt only mitigates damage.",
    },
    "stamina": {
        "emoji": "⚡",
        "cost": "0 Stamina",
        "description": "Recover & keep spinning.",
        "effects": [
            "Recovers +3 Stamina.",
            "Heals HP based on Stamina stat.",
            "Builds Special Gauge.",
        ],
        "battle_purpose": "Keeps your Bey spinning longer.\nHelps prevent Stamina KO.",
        "counter": "❌ Weak against Attack.",
    },
    "charge": {
        "emoji": "🔋",
        "cost": "-1 Stamina",
        "description": "Build your Special Gauge fast.",
        "effects": [
            "Instantly gives +50 Special Gauge.",
            "Helps unlock Special faster.",
        ],
        "special_requirement": "Need 150 Gauge to activate Special.",
        "example": "0 Gauge → Charge → 50 Gauge\n50 Gauge → Charge → 100 Gauge\n100 Gauge → Charge → 150 Gauge ✨",
    },
    "special": {
        "emoji": "🌟",
        "cost": "-3 Stamina",
        "description": "Uses Beyblade's unique special move.",
        "requirement": "Special Gauge must be 150/150",
        "effects": [
            "Uses Beyblade's unique special move.",
            "Can have custom effects:",
            "  • Huge damage",
            "  • Defense ignore",
            "  • Healing",
            "  • Shields",
            "  • Buffs/debuffs",
            "  • Multi-hit attacks",
        ],
        "note": "Special consumes the full gauge.",
    },
}

# ── Type Matchup Matrix ────────────────────────────────────────────────────────
# GENERATED from type_system.ADVANTAGE, never hand-written.
#
# The hand-written version drifted: it claimed Stamina was "Normal" against
# Defense when the engine has Stamina beating Defense, and it had no Balance
# row at all — so a third of the roster's owners were reading a chart that did
# not describe their blade. A table that restates a rule always eventually
# contradicts it, so this one derives it.
from cogs.abilities.type_system import (                        # noqa: E402
    ADVANTAGE as _ADV, ATTACK_STABILITY_STRIP as _ASS,
    STAMINA_COST_CUT as _SCC, DEFENSE_REFLECT as _DR,
)

_TYPE_ORDER = ("Attack", "Defense", "Stamina", "Balance")

# Phrased to follow "it …" in both the Strong and Weak sentences.
_EDGE = {
    "Attack":  f"strips {_ASS} stability every hit it lands",
    "Defense": f"sends back {int(_DR * 100)}% of what it blocks",
    "Stamina": f"pays {int(_SCC * 100)}% less stamina a move",
    "Balance": "keeps half bonuses and takes half of any type edge",
}


def _matchup(mine: str, theirs: str) -> str:
    m, t = mine.lower(), theirs.lower()
    if m == "balance" or t == "balance":
        # Balance is always on and never suppresses — see resolve_active_bonuses.
        return ("⚖️ Both active — Balance is never fully ahead or behind"
                if m == "balance" else
                f"⚖️ Both active — {theirs} never suppresses you")
    if _ADV.get(m) == t:
        return f"✅ Strong — bonus active, and it {_EDGE[mine]}"
    if _ADV.get(t) == m:
        return f"❌ Weak — your bonus is suppressed, and it {_EDGE[theirs]}"
    return "⚖️ Mirror — neither bonus is active"


TYPE_MATCHUPS = {
    mine: {theirs: _matchup(mine, theirs) for theirs in _TYPE_ORDER}
    for mine in _TYPE_ORDER
}

# ── Pro Tips & Tricks ──────────────────────────────────────────────────────────
PRO_TIPS = {
    "early_game": [
        "🔋 **Charge Rush:** Start with 2–3 Charges to get your Special fast",
        "💰 **Economy:** Spam Stamina (free!) to build Gauge and heal",
        "🎯 **Scout:** Watch opponent's first move to predict their type",
    ],
    "mid_game": [
        "⚖️ **Type Triangle:** Attack ▶ Stamina ▶ Defense ▶ Attack — `;help matchups`",
        "🛡️ **Survive:** Use Defense before you drop below 30% health",
        "📊 **Gauge Management:** You need 150 for Special — plan ahead",
    ],
    "late_game": [
        "💣 **Special Timing:** Use your Special when opponent is low",
        "🔄 **Rotation:** Mix moves to avoid predictability",
        "🎪 **Passive Synergy:** Some Beyblades get bonuses on certain moves",
    ],
    "special_mechanics": [
        "🌟 **Special Move Types:** Check your Bey's Special in `;beypedia <name>`",
        "⛓️ **Chains:** Some Specials trigger follow-ups — read tooltips",
        "💚 **Healing Specs:** Some Specials heal instead of damage",
        "🛡️ **Defensive Specs:** Some provide shields or evasion buffs",
    ],
}

# ── Static command data (mirrors the React preview) ────────────────────────────
COMMAND_DATA = {
    "community": [
        # Main server only. Everywhere else these refuse, by design.
        ("/level [@user]",  "✨ Your community level, XP and progress"),
        ("/poll",           "📊 Start a poll — close, cancel and read results"),
        ("/giveaway",       "🎉 [Staff] Create, end now, reroll or cancel one"),
        (";leaderboard chatxp",   "✨ Who talks the most"),
        (";leaderboard commlevel", "🌟 Highest community level"),
        (";notifications",  "🔔 Choose which DMs Beycord sends you"),
        ("/bugs",           "🐛 Report a bug — works in any server"),
        ("/suggest",        "💡 Suggest an improvement"),
        ("/server",         "🏠 [Owner] Pick the main server and tune it"),
        (";reportchannel",  "📥 [Staff] Where /bugs and /suggest land"),
    ],
    "story": [
        (";story",             "📖 Open Story Mode (School League & Visual Story Campaigns)"),
        (";story <n>",         "Jump straight in, e.g. `;story 3` or `;story 3 nightmare`"),
        (";storymap",          "All eight School League battles, your progress and difficulty"),
        (";storyinfo <n>",     "Opponent stats, reward and whether it's unlocked"),
        (";storystats",        "Your School League record on both difficulties"),
        ("/story",             "Open the Story Mode hub menu"),
        (";storystudio",       "✍️ [Storywriter] Build image stories, upload photos & publish"),
        (";storywriter",       "⚙️ [Admin] Assign the Storywriter role or manage writers"),
    ],
    "battle": [
        ("/battle player [bey_level] [avatars] [format]", "Challenge 1v1 or 3v3 Burst Rival, with optional fixed levels & avatars"),
        (";battle @user",   "Challenge another blader to a 1v1 match (blind-pick 1 of your equipped Deck Beys before launch)"),
        (";rivalbattle @user", "Challenge to a 3-on-3 Burst Rival match using Slots 1 → 2 → 3 (;rival, ;3v3)"),
        (";deck [@user]",   "Manage your 3-Beyblade Rival Deck (set Slot 1/2/3, swap, clear; alias: ;rivaldeck)"),
        (";battlestats",    "View your full battle history & win/loss record"),
        (";forfeit",        "Surrender your current ongoing battle"),
    ],
    "marketplace": [
        (";buybey @seller <bey>", "Purchase a Beyblade listed by another player"),
        (";sellbey <bey> <price>", "List a Bey; caps: Common 100k, Rare 250k, Epic 1M, Legendary 5M, Mythic 20M, Ultimate 50M, Exclusive 100M. Over-cap listing: 24h market timeout."),
        (";marketplace",    "Browse all active player listings"),
        ("/trade",          "Offer a 1-for-1 blade swap, no typing"),
        (';trade @user "Mine" "Theirs"', "Same swap from the prefix side"),
    ],
    "shop": [
        (";buy <part>",     "Purchase a Beyblade part from the shop"),
        (";coins",          "Check your current coin balance"),
        (";daily",          "Claim your daily coin reward"),
        (";inventory",      "View your full Beyblade parts inventory"),
    ],
    "leaderboard": [
        (";leaderboard chatxp",    "✨ Community XP (main server)"),
        (";leaderboard commlevel", "🌟 Community level (main server)"),
        ("/leaderboard",          "Every board from one menu, no typing"),
        (";leaderboard rank",     "Top bladers by rank score"),
        (";leaderboard winrate",  "Best ranked win rate (min 10 games)"),
        (";leaderboard wins",     "Most ranked wins"),
        (";leaderboard streak",   "Longest ranked win streak"),
        (";leaderboard catches",  "Most Beyblades caught"),
        (";leaderboard level",    "Highest trainer level"),
        (";leaderboard money",    "Richest bladers"),
        (";rank",                 "Your rank card and board placings"),
        (";battle @user ranked",  "RANKED match — first to 3 pts, one/day vs the same player"),
        (";card",                 "Display your blader profile card"),
    ],
    "boosters": [
        (";booster",        "Purchase and open a booster pack"),
    ],
    "spawncog": [
        (";claim",              "Claim the currently active wild Beyblade spawn"),
        (";setspawnchannel #ch","Lock wild spawns to a specific channel"),
        (";spawninfo",          "Show current spawn configuration for this server"),
    ],
    "casino": [
        # Lobby
        (";casino",                              "🎰 Open the casino lobby — browse & launch every game"),
        (";premium info",                        "Premium passes — bigger bets, bigger dailies, 0% tax"),
        # Wallet
        (";bal",                                 "💳 Both wallets in one card (Beycoins + casino)"),
        (";casinobal",                           "Casino coins only"),
        (";casinodaily",                         "Claim your daily casino coins"),
        (";casinoexchange buy <beycoins>",       "Buy casino coins — 100 Beycoins = 60 casino coins"),
        (";casinoexchange sell <amount>",        "Sell casino coins back (10% tax, 0% with Legend pass)"),
        (";casinolb",                            "Top 10 casino coin holders"),
        (";casinogive @user <amount>",           "(Admin) Give casino coins to a player"),
        (";casinotake @user <amount>",           "(Admin) Remove casino coins from a player"),
        # New Games
        (";wheel <bet>  |  Solo",                "🆕 Wheel of Fortune — one spin, up to 50x"),
        (";plinko <bet> [risk]  |  Solo",        "🆕 Drop a ball through 12 rows — edges pay up to 220x"),
        (";keno <bet>  |  Solo",                 "🆕 Pick up to 10 of 40 numbers, house draws 10"),
        (";videopoker <bet>  |  Solo",           "🆕 Jacks or Better — hold, draw, royal flush pays 400x"),
        (";beyrace <bet>  |  Solo",              "🆕 Bet on one of 5 Beyblades to win the race"),
        (";minesmp <entry> [mines]  |  MP 2-8",  "🆕 Shared-grid Mines — last blade standing takes the pot"),
        # Solo Games
        (";blackjack <bet>  |  Solo",            "vs the dealer — hit / stand / double down / split"),
        (";slots <bet>  |  Solo",                "5-reel slot machine — Beyblade jackpot at 500x"),
        (";roulette  |  Solo",                   "Bet on numbers, colors, or groups then spin"),
        (";dice <bet>  |  Solo",                 "Pick risk tier (70/50/30/10/5%) and roll vs house"),
        (";mines <bet>  |  Solo",                "Reveal tiles, avoid bombs — cash out anytime"),

        (";tower <bet>  |  Solo",                "Climb 10 floors vs RNG enemies — cash out between floors"),
        # Multiplayer Games
        (";poker <buy_in>  |  Multiplayer 2-6",  "Texas Hold'em — host starts table, 2-6 players join"),
        (";crash <bet>  |  Multiplayer",         "Shared channel round — everyone rides the same multiplier"),
        (";roulette_multi  |  Multiplayer",      "Shared wheel — everyone bets, host spins"),
        (";diceduel <bet>  |  Multiplayer 1v1",  "Challenge someone — highest d6 roll wins the pot"),
        (";coinflip <bet>  |  Solo or 1v1",      "Solo vs house OR tag a player to challenge them"),
        (";higherlower <bet>  |  Multiplayer 1v1","Card duel vs another player — first to 3 wins takes pot"),
        (";auction <item> <bid> [mins]  |  Multiplayer", "Host an auction — anyone can bid with casino coins"),
    ],
    "start": [
        (";start",                      "🌟 REQUIRED — pick your free starter Beyblade before anything else works"),
        (";whatnext",                   "The short version of what to do in this bot"),
        (";profile",                    "Your player card — level, record, rank"),
        (";deck [@user]",               "🛡️ Equip up to 3 unique Beys for 1v1 blind picks & 3-on-3 Rival battles"),
        (";inventory",                  "Everything you own"),
        (";list",                       "📖 Browse every blade — rarity dropdown, ✅ marks yours"),
        (";list <rarity>",              "Jump to a tier, e.g. `;list mythic`"),
        (";bal",                        "💳 Both wallets, both dailies, your tax — one card"),
        (";daily",                      "Claim your daily Beycoins"),
        (";surge",                      "⚡ EXP Surge — 10x EXP for an hour"),
        (";beyslots",                   "🎒 Inventory space — and buy more"),
        (";redeem <code>",              "🎟️ Claim an event or giveaway code"),
        (";backup",                     "🔐 Get your account recovery code (by DM)"),
        (";restore <code>",             "🔐 Move a backed-up account onto this one"),
        (";battle @user",               "Challenge someone to a battle"),
        (";casino",                     "Open the casino lobby"),
        (";help <category>",            "Commands for any category"),
    ],
    "clans": [
        (";clan",                       "Your clan — or how to get one"),
        (";clan create <tag> <name>",   "Found a clan (costs 🪙 25,000)"),
        (";clan join <name|tag>",       "Join an open clan"),
        (";clan leave",                 "Leave your clan"),
        (";clan info <name|tag>",       "Look at any clan"),
        (";clan list",                  "Clan leaderboard — tap a clan to inspect it"),
        (";clan invite @user",          "Invite someone (invite-only clans)"),
        (";clan kick @user",            "Owner only — remove a member"),
        (";clan deposit <amount>",      "Put coins into the clan treasury"),
        (";clan withdraw <amount>",     "Owner only — take coins out"),
        (";clan desc <text>",           "Owner only — set the description"),
        (";clan open  /  ;clan closed", "Owner only — toggle who can join"),
        (";clanwar declare <clan> <stake>", "⚔️ Declare war — winner takes both stakes"),
        (";clanwar accept  /  decline",  "Owner only — answer a declaration"),
        (";clanwar status",             "Live war scoreboard"),
        (";clanwar history",            "Past wars"),
    ],
    "boss": [
        (";bossrewards",                "Collect original boss Beys saved while inventory was full"),
        (";bosses",                     "The roster, HP, rewards and your clears"),
        (";bosstiers",                  "⚔️ The five difficulties — what each costs and buys"),
        (";bossinfo <name>",            "📖 Info card for a boss-only blade"),
        (";copies",                     "🧬 Your legacy boss copies"),
        (";copy <number|id>",           "Card for one of your copies"),
    ],
    "tournament": [
        (";tournament", "🏆 Configure a tournament — authorized hosts only"),
        ("/tournament", "The same host panel, as a slash command"),
        ("Edit buttons", "Edit each setting beside its value through a dropdown or modal; the preview updates in place."),
        ("Confirm Setup", "Confirm settings, select a channel, then Publish Registration."),
        ("Join / Leave", "Use the published registration panel. Players and settings survive restarts; battles and fees are deferred."),
        ("Reset / Cancel", "Confirm a reset to defaults, or discard unsaved edits."),
    ],
    "mastery": [
        (";mastery",                    "🔰 Your blades — paged, tap one for detail"),
        (";mastery <blade>",            "Jump straight to one blade"),
        (";achievements",               "🏅 Your badges — pick a category from the dropdown"),
        (";achievements <category>",    "battle · collection · progress · wealth · mastery · social"),
        (";achievements @user",         "Someone else's badges"),
    ],
    "avatar": [
        # Browse
        (";av",                         "Avatar system overview"),
        (";avatarinfo <id>  or  ;ainfo <id>", "Inspect a specific avatar"),
        # Buying
        (";buypack <type>  or  ;bpack <type>", "Open a pack — types: common rare epic legendary"),
        # Inventory
        (";myavatars  or  ;avatars  or  ;avinv", "View your avatar collection"),
        (";equipavatar <name/id>  or  ;equipa <name/id>", "Equip an avatar"),
        (";unequipavatar  or  ;unequipa",        "Unequip current avatar"),
        # Packs
        (";notifications  or  ;notify", "🔔 Choose which DMs Beycord sends you"),
        ("/bugs",                       "🐛 Report a bug — works in any server"),
        ("/suggest",                    "💡 Suggest an improvement"),
        (";reportchannel",              "[Staff] Where /bugs and /suggest land"),
        (";avatarpacks  or  ;apacks",   "View packs and their prices"),
        (";buypack mlbb",              "🌟 MLBB banner — 450,000 coins, MLBB avatars only"),
        (";buypack season1",           "🏫 Beyblade Burst Season 1 — 150,000 coins, available to everyone"),
        (";buypack season2",           "🌍 Evolution — 150,000 coins, one Season 2 Blader"),
        (";buypack season3",           "⚡ Turbo — 150,000 coins, one Season 3 Blader"),
        # Battle skills
        (";avatarskill <1-3>  or  ;askill", "Pick the ONE skill you fight with (25/50/75⚡ of 100)"),
        (";energyrefill  or  ;erefill", "⚡ Refill energy now for 🪙 40,000 — or wait, +25 every 5 min"),
        # Levelling
        (";avatarupgrade [name] [n]  or  ;aup", "Buy levels for an avatar card"),
        (";avatarcost  or  ;acost",     "The full upgrade curve and what it buys"),
        (";avatarreset <name>  or  ;areset", "Reset to Lv1, refund 70% of the spend"),
        # Bit Beast Pokémon Battles
        (";bbbattle [@user] [1v1|3v3] [equal]", "Pokémon-style Bit Beast battle (AI or PvP)"),
        (";bbteam [slots...]",          "View or set your 3-slot Bit Beast team"),
        (";bbmoves <name>  or  ;bbteach", "Customize 4 active moves from 14 unlocked moves"),
        (";bbdex [name]",               "Inspect Bit Beast stats, typing, Ability & moves"),
        ("/bitbeast",                   "Open the Bit Beast Battle Hub"),
    ],
}

# ── Build main overview embed ──────────────────────────────────────────────────
def build_main_embed() -> discord.Embed:
    embed = discord.Embed(
        title="🌀 Beybot Help",
        description=(
            "Select a category below to see its commands.\n"
            "You can also type `;help <category>` directly.\n\n"
            "**New here? Run `;start`.**\n\n"
            "**Categories:** start · story · clans · boss · mastery · battle · marketplace · shop · "
            "leaderboard · boosters · spawncog · casino · avatar\n"
            "**Advanced:** ;help moves · ;help matchups · ;help tips"
        ),
        color=0x7B68EE,
    )
    for key, meta in CATEGORIES.items():
        embed.add_field(
            name=f"{meta['emoji']} {meta['label']}",
            value=f"`{key}`",
            inline=True,
        )
    embed.set_footer(text="⚔️ Beybot Help System · Let it rip!")
    return embed

# ── Build per-category embed ───────────────────────────────────────────────────
def build_category_embed(key: str, meta: dict) -> discord.Embed:
    embed = discord.Embed(
        title=f"{meta['emoji']} {meta['label']} Commands",
        color=meta["color"],
    )
    for cmd_name, cmd_desc in COMMAND_DATA.get(key, []):
        embed.add_field(name=f"`{cmd_name}`", value=cmd_desc, inline=False)
    embed.set_footer(text="Use ;help <category> for any category · ⚔️ Beybot")
    return embed

# ── Build battle moves embed ───────────────────────────────────────────────────
def build_moves_embed(move_name: str = None) -> discord.Embed:
    if move_name and move_name.lower() in BATTLE_MOVES:
        # Single move detail
        move_key = move_name.lower()
        move = BATTLE_MOVES[move_key]
        embed = discord.Embed(
            title=f"{move['emoji']} {move_key.upper()} Button",
            description=move["description"],
            color=0x7B68EE,
        )
        embed.add_field(name="💰 Cost", value=move["cost"], inline=False)
        
        embed.add_field(
            name="Effect:",
            value="\n".join(move["effects"]),
            inline=False,
        )
        
        # Add optional fields based on move type
        if "counters" in move:
            embed.add_field(name="Counters:", value=move["counters"], inline=False)
        
        if "important" in move:
            embed.add_field(name="Important:", value=move["important"], inline=False)
        
        if "battle_purpose" in move:
            embed.add_field(name="Battle purpose:", value=move["battle_purpose"], inline=False)
        
        if "counter" in move:
            embed.add_field(name="Counter:", value=move["counter"], inline=False)
        
        if "special_requirement" in move:
            embed.add_field(name="Special requirement:", value=move["special_requirement"], inline=False)
        
        if "example" in move:
            embed.add_field(name="Example:", value=move["example"], inline=False)
        
        if "requirement" in move:
            embed.add_field(name="Requirement:", value=move["requirement"], inline=False)
        
        if "note" in move:
            embed.add_field(name="Note:", value=move["note"], inline=False)
        
        if "extra" in move:
            embed.add_field(name="Extra:", value=move["extra"], inline=False)
        
        return embed
    else:
        # Overview of all moves
        embed = discord.Embed(
            title="⚔️ Battle Moves Breakdown",
            description="Type `;help moves <move>` to learn more about each move.",
            color=0x7B68EE,
        )
        for move_key, move_data in BATTLE_MOVES.items():
            embed.add_field(
                name=f"{move_data['emoji']} {move_key.upper()}",
                value=f"{move_data['description']}\n*Cost: {move_data['cost']}*",
                inline=False,
            )
        embed.set_footer(text="Available moves: attack, defense, stamina, charge, special")
        return embed

# ── Build type matchups embed ──────────────────────────────────────────────────
def build_matchups_embed() -> discord.Embed:
    embed = discord.Embed(
        title="🎯 Type Matchup Chart",
        description=(
            "Understand how your Beyblade's type interacts with opponents.\n"
            "**Your Type → Opponent Type**"
        ),
        color=0xF39C12,
    )
    
    # Driven by the generated dict, not a hardcoded row order — adding a type
    # to ADVANTAGE must not need an edit here, and indexing a row that a new
    # type had not been added to used to raise KeyError.
    for your_type, matchups in TYPE_MATCHUPS.items():
        lines = [f"• **vs {opp}:** {matchups[opp]}"
                 for opp in TYPE_MATCHUPS if opp in matchups]
        embed.add_field(
            name=f"**{your_type} Type**",
            value="\n".join(lines),
            inline=False,
        )

    embed.add_field(
        name="📊 Quick Reference",
        value=(
            "**Attack** beats **Stamina** · **Stamina** beats **Defense** · "
            "**Defense** beats **Attack**\n"
            "**Balance** sits outside the triangle — half bonuses, but it is "
            "never fully countered.\n\n"
            "✅ **Strong** = your type bonus is active, plus its signature edge\n"
            "❌ **Weak** = your bonus is suppressed and theirs is not\n"
            "⚖️ **Mirror** = neither bonus is active"
        ),
        inline=False,
    )
    embed.set_footer(text="Always check your opponent's type before battling!")
    return embed

# ── Build pro tips embed ───────────────────────────────────────────────────────
def build_tips_embed(category: str = None) -> discord.Embed:
    if category and category.lower() in PRO_TIPS:
        # Specific tip category
        cat_key = category.lower()
        tips = PRO_TIPS[cat_key]
        embed = discord.Embed(
            title=f"💡 {cat_key.replace('_', ' ').title()} Tips",
            color=0x2ECC71,
        )
        for tip in tips:
            embed.add_field(name="🎯", value=tip, inline=False)
        return embed
    else:
        # Overview of all tips
        embed = discord.Embed(
            title="💡 Pro Tips & Tricks",
            description="Type `;help tips <category>` to dive deeper.",
            color=0x2ECC71,
        )
        for cat_key, tips in PRO_TIPS.items():
            cat_name = cat_key.replace('_', ' ').title()
            preview = tips[0][:50] + "..." if len(tips[0]) > 50 else tips[0]
            embed.add_field(
                name=f"📌 {cat_name}",
                value=preview,
                inline=False,
            )
        embed.set_footer(text="Categories: early_game, mid_game, late_game, special_mechanics")
        return embed

# ── Dropdown select menu ───────────────────────────────────────────────────────
class CategorySelect(discord.ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(label=v["label"], value=k, emoji=v["emoji"])
            for k, v in CATEGORIES.items()
        ]
        super().__init__(placeholder="📂 Choose a category…", options=options)

    async def callback(self, interaction: discord.Interaction):
        key  = self.values[0]
        meta = CATEGORIES[key]
        
        # Route to appropriate builder based on category
        if key == "moves":
            embed = build_moves_embed()
            view = MovesView()  # Show battle move buttons
        elif key == "matchups":
            embed = build_matchups_embed()
            view = None
        elif key == "tips":
            embed = build_tips_embed()
            view = None
        else:
            embed = build_category_embed(key, meta)
            view = self.view
        
        await interaction.response.edit_message(embed=embed, view=view)

# ── Battle Move Buttons ────────────────────────────────────────────────────────
class MoveButton(discord.ui.Button):
    def __init__(self, move_key: str, move_data: dict):
        self.move_key = move_key
        super().__init__(
            label=move_key.upper(),
            emoji=move_data["emoji"],
            style=discord.ButtonStyle.primary,
        )

    async def callback(self, interaction: discord.Interaction):
        embed = build_moves_embed(self.move_key)
        await interaction.response.edit_message(embed=embed)

class MovesView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=120)
        for move_key, move_data in BATTLE_MOVES.items():
            self.add_item(MoveButton(move_key, move_data))

# ── View wrapper ───────────────────────────────────────────────────────────────
class HelpView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=120)
        self.add_item(CategorySelect())

# ── The full list, DM'd ──────────────────────────────────────────────────────
# `;help` is a category browser on purpose — see onboarding.py's "three doors,
# not a wall of 160 commands". This is the escape hatch for someone who
# genuinely wants the wall: every category, in a DM, so it doesn't spam the
# channel and stays somewhere they can scroll back to. One embed per
# category, reusing build_category_embed exactly as `;help <category>` does,
# so the two can never list different commands for the same category.
#
# Discord caps a single message at 10 embeds, and there are more categories
# than that, so this sends the intro plus the categories in batches.
async def send_full_command_list(user: discord.abc.User) -> bool:
    """DM every command, organized by category. False if the DM was refused."""
    intro = discord.Embed(
        title="📚  Every Beybot Command",
        description=("Everything below is also one command away any time — "
                     "`;help <category>`.\n\n**Categories:** "
                     + " · ".join(CATEGORIES[k]["label"] for k in COMMAND_DATA
                                 if k in CATEGORIES)),
        color=0x7B68EE,
    )
    embeds = [build_category_embed(key, CATEGORIES[key])
             for key in COMMAND_DATA if key in CATEGORIES]
    try:
        await user.send(embed=intro)
        for i in range(0, len(embeds), 10):
            await user.send(embeds=embeds[i:i + 10])
    except (discord.Forbidden, discord.HTTPException):
        return False
    return True


# ── Cog ───────────────────────────────────────────────────────────────────────
class HelpCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.command(name="help", aliases=["h"])
    async def help_cmd(self, ctx: commands.Context, *args):
        """Show the Beybot help menu.
        
        Usage:
            ;help                    → Main menu
            ;help battle             → Battle commands
            ;help moves              → Battle move breakdown
            ;help moves attack       → Details on Attack move
            ;help matchups           → Type matchup chart
            ;help tips               → All pro tips
            ;help tips early_game    → Early game tips
        """
        if not args:
            # Main menu
            embed = build_main_embed()
            view  = HelpView()
            await ctx.send(embed=embed, view=view)
        
        elif args[0].lower() == "moves":
            # Battle moves
            if len(args) > 1:
                # Specific move
                embed = build_moves_embed(args[1])
            else:
                # All moves overview
                embed = build_moves_embed()
            await ctx.send(embed=embed)
        
        elif args[0].lower() == "matchups":
            # Type matchups
            embed = build_matchups_embed()
            await ctx.send(embed=embed)
        
        elif args[0].lower() == "tips":
            # Pro tips
            if len(args) > 1:
                # Specific category
                embed = build_tips_embed(args[1])
            else:
                # All tips overview
                embed = build_tips_embed()
            await ctx.send(embed=embed)
        
        elif args[0].lower() in CATEGORIES:
            # Category command
            key  = args[0].lower()
            meta = CATEGORIES[key]
            embed = build_category_embed(key, meta)
            await ctx.send(embed=embed)
        
        else:
            await ctx.send(
                f"❌ Unknown help topic: `{args[0]}`\n"
                f"Available: **story** · **battle** · **marketplace** · **shop** · **leaderboard** · **boosters** · **spawncog** · **casino** · **avatar** · **moves** · **matchups** · **tips**"
            )

    @app_commands.command(
        name="commands",
        description="DM you every Beybot command, organized by category")
    async def commands_slash(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        sent = await send_full_command_list(interaction.user)
        if sent:
            await interaction.followup.send(
                "📬 Sent — check your DMs.", ephemeral=True)
        else:
            await interaction.followup.send(
                "❌ I couldn't DM you. Check that direct messages from server "
                "members are allowed, then try again — or use `;help` here instead.",
                ephemeral=True)

async def setup(bot: commands.Bot):
    bot.remove_command("help")   # Remove discord.py default before adding ours
    await bot.add_cog(HelpCog(bot))
