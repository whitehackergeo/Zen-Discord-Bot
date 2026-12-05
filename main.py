# main.py — Zed Bot (Full Suite + AutoMod / Bot Regex / User Allow Toggles + Giveaway Engine)
import os
import json
import asyncio
import re
import random
import datetime
import discord
from discord.ext import commands, tasks
from discord import app_commands
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.getenv("ZED_TOKEN")
DEFAULT_PREFIX = os.getenv("ZED_PREFIX", "!")
CONFIG_PATH = "servers-config.json"


def _build_automod_actions(guild: discord.Guild, config, guild_id: int) -> list[discord.AutoModRuleAction]:
    actions = config.get(guild_id, "automod_actions", ["delete"]) or ["delete"]
    log_ch_id = config.get(guild_id, "automod_log")

    rule_actions: list[discord.AutoModRuleAction] = [
        discord.AutoModRuleAction(type=discord.AutoModRuleActionType.block_message)
    ]

    if log_ch_id:
        try:
            ch_id = int(log_ch_id)
            if guild.get_channel(ch_id):
                rule_actions.append(
                    discord.AutoModRuleAction(
                        type=discord.AutoModRuleActionType.send_alert_message,
                        channel_id=ch_id,
                    )
                )
        except (ValueError, TypeError):
            pass

    timeout_td: datetime.timedelta | None = None
    if "timeout_24h" in actions:
        timeout_td = datetime.timedelta(days=1)
    elif "timeout_1h" in actions:
        timeout_td = datetime.timedelta(hours=1)
    elif "timeout_10m" in actions:
        timeout_td = datetime.timedelta(minutes=10)

    if timeout_td:
        rule_actions.append(
            discord.AutoModRuleAction(
                type=discord.AutoModRuleActionType.timeout,
                duration=timeout_td,
            )
        )

    return rule_actions


def _collect_regex_strings_from_patterns(enabled_rules: dict) -> list[str]:
    collected: list[str] = []
    for rule_name, is_enabled in enabled_rules.items():
        if not is_enabled:
            continue
        for compiled in PATTERNS.get(rule_name, []):
            raw = compiled.pattern
            if raw.startswith("(?i)"):
                raw = raw[4:]
            raw = raw.strip()
            if raw and len(raw) <= 260 and raw not in collected:
                collected.append(raw)
    return collected


class ConfigManager:
    def __init__(self):
        self.data = {}
        self._lock = asyncio.Lock()

    async def load(self):
        if os.path.exists(CONFIG_PATH):
            try:
                await asyncio.to_thread(self._read_file)
            except Exception:
                self.data = {}

    def _read_file(self):
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            self.data = json.load(f)

    async def save(self):
        async with self._lock:
            await asyncio.to_thread(self._write_file)

    def _write_file(self):
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=2)

    def get(self, guild_id: int | str, key: str, default=None):
        gid = str(guild_id)
        return self.data.get(gid, {}).get(key, default)

    async def set(self, guild_id: int | str, key: str, value):
        gid = str(guild_id)
        if gid not in self.data:
            self.data[gid] = {}
        self.data[gid][key] = value
        await self.save()


PATTERNS = {
    "promoting": [
        re.compile(r"(?i)any(one|body)?\s*(wanna|want\s*to)?\s*join\b.{0,25}\b(server|discord)"),
        re.compile(r"(?i)(bio|profile|about).*(discord|server|link)|discord(\.gg|app\.com\/invite|\.com\/invite)\/\w+|https?:\/\/\S+|join.*(server|now)|free.*(nitro|gift)|earn.*money|crypto|airdrop"),
        re.compile(r"(?i)(free\s*(nitro|giveaway|gift|robux|skin|coins)|airdrop|claim\s*(now|here)|limited\s*time\s*offer|click\s*(here|this)|discord\s*gift|steam\s*gift|http[s]?:\/\/\S+.*(free|gift|nitro|claim)|\bwin\b.*\b(prize|reward)\b)"),
        re.compile(r"d\W*i\W*s\W*c"),
        re.compile(r"s\W*e\W*r\W*v"),
    ],
    "anti_link": [
        re.compile(r"(?i)\b(?:https?:\/\/|www\.)\S+"),
        re.compile(r"(?i)\b[a-z0-9-]+\.(com|net|org|gg|io|ru|xyz|tk|me|co|info)\b"),
    ],
    "anti_dm": [
        re.compile(r"(?i)\b(d\W*m|msg|mess\w*)\W*me\b"),
        re.compile(r"\b(dm|dms|msg|mess)\W*me\b"),
        re.compile(r"[d𝓭𝒅𝖉𝙙][\W_]*[mм𝓶𝒎𝖒𝙢]"),
        re.compile(r"d\W*m"),
        re.compile(r"m\W*e\W*s\W*s"),
        re.compile(r"(?i)\b(dm+|msg+|mess+age)\b"),
        re.compile(r"(?i)\b(d[\W_]?m+|m[\W_]?s+[\W_]?g+|mess+a+g+e+)\b"),
        re.compile(r"(?i)\b(d+m+|m+s+g+|mess+a+g+e+)\b"),
        re.compile(r"b\W*i\W*o"),
        re.compile(r"W\W*h\W*o"),
    ],
}


def parse_duration(d_str: str) -> datetime.timedelta | None:
    if not d_str or d_str.lower() in ("perm", "permanent"):
        return None
    match = re.match(r"^(\d+)([mhd])$", d_str.lower())
    if not match:
        return None
    val, unit = int(match.group(1)), match.group(2)
    if unit == "m":
        return datetime.timedelta(minutes=val)
    if unit == "h":
        return datetime.timedelta(hours=val)
    if unit == "d":
        return datetime.timedelta(days=val)
    return None


class NativeWordsModal(discord.ui.Modal, title="Native AutoMod (Words & Regex)"):
    words_input = discord.ui.TextInput(
        label="Words or Phrases (Comma / Newline Separated)",
        style=discord.TextStyle.paragraph,
        placeholder="badword, scam link, join my server",
        required=False,
        max_length=1000,
    )
    regex_input = discord.ui.TextInput(
        label="Regex Patterns (One per line, max 10 total)",
        style=discord.TextStyle.paragraph,
        placeholder="^b(a|@)d$w(o|0)rd(s|$)",
        required=False,
        max_length=1000,
    )

    def __init__(self, bot, guild: discord.Guild):
        super().__init__()
        self.bot = bot
        self.guild = guild

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)

        raw_words = re.split(r"[,\n]+", self.words_input.value or "")
        words = [w.strip().lower() for w in raw_words if 1 <= len(w.strip()) <= 60]

        raw_regexes = [line.strip() for line in (self.regex_input.value or "").splitlines() if line.strip()]
        valid_regexes: list[str] = []
        for pat in raw_regexes:
            try:
                re.compile(pat)
            except re.error as err:
                return await interaction.followup.send(f"❌ Invalid regex `{pat}`: `{err}`", ephemeral=True)
            if len(pat) > 260:
                return await interaction.followup.send("❌ Regex pattern exceeds 260 characters.", ephemeral=True)
            valid_regexes.append(pat)

        if not words and not valid_regexes:
            return await interaction.followup.send("❌ Provide at least one valid word (1–60 chars) or regex pattern.", ephemeral=True)

        used_in_automod = bool(self.bot.config.get(self.guild.id, "used_in_automod", True))
        await self.bot.config.set(self.guild.id, "native_enabled", used_in_automod)
        rule_actions = _build_automod_actions(self.guild, self.bot.config, self.guild.id)

        try:
            existing_rules = await self.guild.fetch_automod_rules()
            zed_rule = discord.utils.get(existing_rules, name="Zed Native Protection")

            if zed_rule:
                current_words = list(getattr(zed_rule.trigger, "keyword_filter", None) or [])
                for w in words:
                    if w not in current_words:
                        current_words.append(w)
                if len(current_words) > 1000:
                    return await interaction.followup.send("❌ Native AutoMod keyword limit reached (1000 words).", ephemeral=True)

                current_regexes = list(getattr(zed_rule.trigger, "regex_patterns", None) or [])
                for r_pat in valid_regexes:
                    if r_pat not in current_regexes:
                        current_regexes.append(r_pat)
                if len(current_regexes) > 10:
                    return await interaction.followup.send("❌ Native AutoMod regex limit reached (10 patterns max per rule).", ephemeral=True)

                new_trigger = discord.AutoModTrigger(
                    type=discord.AutoModRuleTriggerType.keyword,
                    keyword_filter=current_words,
                    regex_patterns=current_regexes,
                )
                await zed_rule.edit(trigger=new_trigger, actions=rule_actions, enabled=used_in_automod, reason="Zed Native AutoMod Update")
            else:
                if len(valid_regexes) > 10:
                    return await interaction.followup.send("❌ Native AutoMod regex limit reached (10 patterns max per rule).", ephemeral=True)
                await self.guild.create_automod_rule(
                    name="Zed Native Protection",
                    event_type=discord.AutoModRuleEventType.message_send,
                    trigger=discord.AutoModTrigger(type=discord.AutoModRuleTriggerType.keyword, keyword_filter=words, regex_patterns=valid_regexes),
                    actions=rule_actions,
                    enabled=used_in_automod,
                    reason="Zed Native AutoMod Setup",
                )

            state_text = "On (Used in AutoMod)" if used_in_automod else "Off (Used in AutoMod disabled)"
            await interaction.followup.send(f"✅ Saved **{len(words)}** word(s) and **{len(valid_regexes)}** regex pattern(s) — **{state_text}**.", ephemeral=True)
        except discord.Forbidden:
            await interaction.followup.send("❌ I need `Manage Server` permission to create/edit native rules.", ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"❌ Error: `{e}`", ephemeral=True)


class AutomodDashboard(discord.ui.View):
    def __init__(self, bot, guild: discord.Guild):
        super().__init__(timeout=300)
        self.bot = bot
        self.guild = guild

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message("You need `Manage Server`.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Add Native Words / Regex", style=discord.ButtonStyle.success, emoji="🛡️", row=2)
    async def add_native_words(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(NativeWordsModal(self.bot, self.guild))

    @discord.ui.button(label="Used in AutoMod", style=discord.ButtonStyle.secondary, emoji="⚙️", row=2)
    async def toggle_used_in_automod(self, interaction: discord.Interaction, button: discord.ui.Button):
        current_state = bool(self.bot.config.get(self.guild.id, "used_in_automod", True))
        new_state = not current_state
        await self.bot.config.set(self.guild.id, "used_in_automod", new_state)
        await self.bot.config.set(self.guild.id, "native_enabled", new_state)

        try:
            rules = await self.guild.fetch_automod_rules()
            zed_rule = discord.utils.get(rules, name="Zed Native Protection")
            if new_state:
                enabled_rules = self.bot.config.get(self.guild.id, "automod_rules") or {"promoting": True, "anti_link": True, "anti_dm": True}
                candidates = _collect_regex_strings_from_patterns(enabled_rules)[:10]
                rule_actions = _build_automod_actions(self.guild, self.bot.config, self.guild.id)
                if zed_rule:
                    current_words = list(getattr(zed_rule.trigger, "keyword_filter", None) or [])
                    current_regexes = list(getattr(zed_rule.trigger, "regex_patterns", None) or [])
                    for pat in candidates:
                        if pat not in current_regexes and len(current_regexes) < 10:
                            current_regexes.append(pat)
                    trigger = discord.AutoModTrigger(type=discord.AutoModRuleTriggerType.keyword, keyword_filter=current_words, regex_patterns=current_regexes)
                    await zed_rule.edit(trigger=trigger, actions=rule_actions, enabled=True, reason="Zed Used in AutoMod Enabled")
                else:
                    trigger = discord.AutoModTrigger(type=discord.AutoModRuleTriggerType.keyword, keyword_filter=[], regex_patterns=candidates)
                    await self.guild.create_automod_rule(name="Zed Native Protection", event_type=discord.AutoModRuleEventType.message_send, trigger=trigger, actions=rule_actions, enabled=True, reason="Zed Used in AutoMod Created & Enabled")
                await interaction.response.send_message("**Used in AutoMod** is now **On 🟢** (native rule synced & enabled).", ephemeral=True)
            else:
                if zed_rule:
                    await zed_rule.edit(enabled=False, reason="Zed Used in AutoMod Disabled")
                await interaction.response.send_message("**Used in AutoMod** is now **Off 🔴**.", ephemeral=True)
        except discord.Forbidden:
            await interaction.response.send_message("❌ I need `Manage Server` permission to update native AutoMod rules.", ephemeral=True)
        except Exception as e:
            await interaction.response.send_message(f"❌ Error: `{e}`", ephemeral=True)

    @discord.ui.button(label="Used Regex in Bot", style=discord.ButtonStyle.secondary, emoji="🤖", row=2)
    async def toggle_used_regex_in_bot(self, interaction: discord.Interaction, button: discord.ui.Button):
        current_state = bool(self.bot.config.get(self.guild.id, "used_regex_in_bot", True))
        new_state = not current_state
        await self.bot.config.set(self.guild.id, "used_regex_in_bot", new_state)
        state_label = "On 🟢" if new_state else "Off 🔴"
        await interaction.response.send_message(f"**Used Regex in Bot** is now **{state_label}**.", ephemeral=True)

    @discord.ui.button(label="Allow for User", style=discord.ButtonStyle.secondary, emoji="👤", row=3)
    async def toggle_allow_for_user(self, interaction: discord.Interaction, button: discord.ui.Button):
        current_state = bool(self.bot.config.get(self.guild.id, "allow_for_user", False))
        new_state = not current_state
        await self.bot.config.set(self.guild.id, "allow_for_user", new_state)
        if new_state:
            await interaction.response.send_message("**Allow for User** is now **On 🟢** (allowed user bypasses bot regex; use `/automod_allow_user @user` to pick a specific user).", ephemeral=True)
        else:
            await interaction.response.send_message("**Allow for User** is now **Off 🔴** — regex enforcement is **On 🟢** for users.", ephemeral=True)

    @discord.ui.button(label="Clear Native Rule", style=discord.ButtonStyle.danger, emoji="🗑️", row=3)
    async def clear_native_words(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            rules = await self.guild.fetch_automod_rules()
            zed_rule = discord.utils.get(rules, name="Zed Native Protection")
            if zed_rule:
                await zed_rule.delete(reason="Zed Native AutoMod Clear")
                await interaction.response.send_message("✅ Deleted native AutoMod rule completely.", ephemeral=True)
            else:
                await interaction.response.send_message("⚠️ No native Zed rules found.", ephemeral=True)
        except discord.Forbidden:
            await interaction.response.send_message("❌ I need `Manage Server` permission to delete native rules.", ephemeral=True)
        except Exception as e:
            await interaction.response.send_message(f"❌ Failed to clear: `{e}`", ephemeral=True)

    @discord.ui.select(placeholder="Toggle Python Regex Rules...", min_values=0, max_values=3, options=[
        discord.SelectOption(label="Promoting / Invites", value="promoting", emoji="📢"),
        discord.SelectOption(label="Anti-Link", value="anti_link", emoji="🔗"),
        discord.SelectOption(label="Anti-DM", value="anti_dm", emoji="✉️"),
    ])
    async def toggle_rules(self, interaction: discord.Interaction, select: discord.ui.Select):
        current = self.bot.config.get(self.guild.id, "automod_rules", {})
        for val in ["promoting", "anti_link", "anti_dm"]:
            current[val] = val in select.values
        await self.bot.config.set(self.guild.id, "automod_rules", current)
        await interaction.response.send_message("✅ Regex rules updated.", ephemeral=True)

    @discord.ui.select(placeholder="Set Punishment Actions...", min_values=1, max_values=5, options=[
        discord.SelectOption(label="Delete Message", value="delete", emoji="🗑️"),
        discord.SelectOption(label="Timeout 10m", value="timeout_10m", emoji="⏳"),
        discord.SelectOption(label="Timeout 1h", value="timeout_1h", emoji="⏳"),
        discord.SelectOption(label="Timeout 24h", value="timeout_24h", emoji="⏳"),
        discord.SelectOption(label="Kick", value="kick", emoji="👢"),
        discord.SelectOption(label="Ban", value="ban", emoji="🔨"),
    ])
    async def set_punishment(self, interaction: discord.Interaction, select: discord.ui.Select):
        await self.bot.config.set(self.guild.id, "automod_actions", select.values)
        try:
            rules = await self.guild.fetch_automod_rules()
            zed_rule = discord.utils.get(rules, name="Zed Native Protection")
            if zed_rule:
                rule_actions = _build_automod_actions(self.guild, self.bot.config, self.guild.id)
                await zed_rule.edit(actions=rule_actions, reason="Zed Native AutoMod Actions Sync")
        except Exception:
            pass
        await interaction.response.send_message("✅ Actions updated. (Kick/Ban apply to Bot Regex only).", ephemeral=True)

    @discord.ui.select(cls=discord.ui.ChannelSelect, placeholder="Set Automod Log Channel...", channel_types=[discord.ChannelType.text])
    async def set_log_channel(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        channel = select.values[0]
        await self.bot.config.set(self.guild.id, "automod_log", channel.id)
        try:
            rules = await self.guild.fetch_automod_rules()
            zed_rule = discord.utils.get(rules, name="Zed Native Protection")
            if zed_rule:
                rule_actions = _build_automod_actions(self.guild, self.bot.config, self.guild.id)
                await zed_rule.edit(actions=rule_actions, reason="Zed Native AutoMod Alert Channel Sync")
        except Exception:
            pass
        await interaction.response.send_message(f"📍 Automod logs routed to {channel.mention}.", ephemeral=True)


class AutomodCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.hybrid_command(name="automod_allow_user", description="Set or clear the user allowed to bypass bot regex")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def automod_allow_user(self, ctx: commands.Context, user: discord.Member | None = None):
        if user is None:
            await self.bot.config.set(ctx.guild.id, "allowed_regex_user_id", None)
            await self.bot.config.set(ctx.guild.id, "allow_for_user", False)
            return await ctx.send("✅ Cleared allowed user and turned **Allow for User** **Off 🔴** (regex enforcement is **On 🟢**).", ephemeral=True)
        await self.bot.config.set(ctx.guild.id, "allowed_regex_user_id", user.id)
        await self.bot.config.set(ctx.guild.id, "allow_for_user", True)
        await ctx.send(f"✅ Allowed {user.mention} and turned **Allow for User** **On 🟢**.", ephemeral=True)

    @commands.hybrid_command(name="automods", description="Configure auto-moderation")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def automods(self, ctx: commands.Context):
        rules = self.bot.config.get(ctx.guild.id, "automod_rules")
        if rules is None:
            rules = {"promoting": True, "anti_link": True, "anti_dm": True}
            await self.bot.config.set(ctx.guild.id, "automod_rules", rules)

        actions = self.bot.config.get(ctx.guild.id, "automod_actions")
        if not actions:
            old_act = self.bot.config.get(ctx.guild.id, "automod_action", "delete")
            actions = [old_act]
            await self.bot.config.set(ctx.guild.id, "automod_actions", actions)

        log_ch_id = self.bot.config.get(ctx.guild.id, "automod_log")
        log_ch = ctx.guild.get_channel(log_ch_id) if log_ch_id else None

        used_in_automod = bool(self.bot.config.get(ctx.guild.id, "used_in_automod", True))
        used_regex_in_bot = bool(self.bot.config.get(ctx.guild.id, "used_regex_in_bot", True))
        allow_for_user = bool(self.bot.config.get(ctx.guild.id, "allow_for_user", False))
        allowed_user_id = self.bot.config.get(ctx.guild.id, "allowed_regex_user_id")
        allowed_user = ctx.guild.get_member(allowed_user_id) if allowed_user_id else None

        active = [k.replace("_", " ").title() for k, v in rules.items() if v]
        action_str = ", ".join([a.replace("_", " ").title() for a in actions])

        native_status = "❌ Not Created"
        try:
            native_rules = await ctx.guild.fetch_automod_rules()
            zed_rule = discord.utils.get(native_rules, name="Zed Native Protection")
            if zed_rule:
                kw_count = len(getattr(zed_rule.trigger, "keyword_filter", None) or [])
                rx_count = len(getattr(zed_rule.trigger, "regex_patterns", None) or [])
                state_label = "🟢 On" if zed_rule.enabled else "🔴 Off"
                native_status = f"{state_label} ({kw_count} Words, {rx_count}/10 Regex)"
            else:
                native_status = "🟢 On (Waiting for words/regex)" if used_in_automod else "🔴 Off"
        except discord.Forbidden:
            native_status = "⚠️ Missing `Manage Server` permission"
        except Exception as e:
            native_status = f"⚠️ Error fetching status: `{e}`"

        user_allow_text = f"🟢 On ({allowed_user.mention if allowed_user else allowed_user_id or 'All Users'})" if allow_for_user else "🔴 Off (Enforced On)"

        embed = discord.Embed(title="Auto-Moderation Dashboard", color=0x2B2D31)
        embed.add_field(name="Used in AutoMod", value=native_status, inline=False)
        embed.add_field(name="Used Regex in Bot", value=f"{'🟢 On' if used_regex_in_bot else '🔴 Off'} — " + (", ".join(active) if active else "*None*"), inline=False)
        embed.add_field(name="Allow for User", value=user_allow_text, inline=False)
        embed.add_field(name="Punishments", value=action_str, inline=True)
        embed.add_field(name="Log Channel", value=log_ch.mention if log_ch else "*Not set*", inline=True)
        embed.set_footer(text="Native rules persist even when the bot is offline.")
        await ctx.send(embed=embed, view=AutomodDashboard(self.bot, ctx.guild))

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if not message.guild or message.author.bot or message.author.guild_permissions.manage_messages:
            return

        used_regex_in_bot = bool(self.bot.config.get(message.guild.id, "used_regex_in_bot", True))
        if not used_regex_in_bot:
            return

        allow_for_user = bool(self.bot.config.get(message.guild.id, "allow_for_user", False))
        allowed_user_id = self.bot.config.get(message.guild.id, "allowed_regex_user_id")
        if allow_for_user and (allowed_user_id is None or message.author.id == int(allowed_user_id)):
            return

        rules = self.bot.config.get(message.guild.id, "automod_rules")
        if rules is None:
            rules = {"promoting": True, "anti_link": True, "anti_dm": True}
        if not any(rules.values()):
            return

        triggered_type = None
        for rule_name, is_enabled in rules.items():
            if not is_enabled:
                continue
            for pattern in PATTERNS.get(rule_name, []):
                if pattern.search(message.content):
                    triggered_type = rule_name
                    break
            if triggered_type:
                break

        if not triggered_type:
            return

        actions = self.bot.config.get(message.guild.id, "automod_actions")
        if not actions:
            actions = [self.bot.config.get(message.guild.id, "automod_action", "delete")]

        reason = f"Automod: {triggered_type.replace('_', ' ').title()}"

        if "delete" in actions:
            try:
                await message.delete()
            except discord.Forbidden:
                pass

        try:
            if "kick" in actions:
                await message.author.kick(reason=reason)
            elif "ban" in actions:
                await message.author.ban(reason=reason, delete_message_days=1)
            else:
                timeout_dur = None
                if "timeout_24h" in actions:
                    timeout_dur = datetime.timedelta(days=1)
                elif "timeout_1h" in actions:
                    timeout_dur = datetime.timedelta(hours=1)
                elif "timeout_10m" in actions:
                    timeout_dur = datetime.timedelta(minutes=10)
                if timeout_dur:
                    await message.author.timeout(timeout_dur, reason=reason)
        except discord.Forbidden:
            pass

        try:
            warn = await message.channel.send(f"⚠️ {message.author.mention}, your message was removed. ({reason})")
            await asyncio.sleep(5)
            await warn.delete()
        except Exception:
            pass

        log_ch_id = self.bot.config.get(message.guild.id, "automod_log")
        if log_ch_id:
            log_ch = message.guild.get_channel(log_ch_id)
            if log_ch:
                action_str = ", ".join([a.replace("_", " ").title() for a in actions])
                embed = discord.Embed(title="🛡️ Automod Triggered (Python)", color=0xED4245)
                embed.add_field(name="User", value=f"{message.author.mention} (`{message.author.id}`)", inline=False)
                embed.add_field(name="Channel", value=message.channel.mention, inline=True)
                embed.add_field(name="Rule", value=triggered_type.replace("_", " ").title(), inline=True)
                embed.add_field(name="Actions", value=action_str, inline=True)
                embed.add_field(name="Content", value=message.content[:1024] or "*Empty*", inline=False)
                embed.timestamp = discord.utils.utcnow()
                try:
                    await log_ch.send(embed=embed)
                except Exception:
                    pass


class ModerationCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def log_action(self, guild, action, target, mod, reason, duration=None):
        log_ch_id = self.bot.config.get(guild.id, "log_channel")
        if not log_ch_id:
            return
        channel = guild.get_channel(log_ch_id)
        if not channel:
            return
        toggles = self.bot.config.get(guild.id, "log_toggles", {})
        if not toggles.get("mod_action", True):
            return

        embed = discord.Embed(title=f"🔨 Action: {action}", color=0xFEE75C)
        embed.add_field(name="Target", value=f"{target.mention} (`{target.id}`)", inline=True)
        embed.add_field(name="Moderator", value=mod.mention, inline=True)
        if duration:
            embed.add_field(name="Duration", value=duration, inline=True)
        embed.add_field(name="Reason", value=reason or "None", inline=False)
        embed.timestamp = discord.utils.utcnow()
        try:
            await channel.send(embed=embed)
        except Exception:
            pass

    @commands.hybrid_command(name="ban", description="Ban a user")
    @commands.guild_only()
    @commands.has_permissions(ban_members=True)
    @app_commands.default_permissions(ban_members=True)
    async def ban(self, ctx: commands.Context, user: discord.Member, duration: str = "perm", reason: str = "None", dm_message: str = None):
        if user.top_role >= ctx.guild.me.top_role:
            return await ctx.send("❌ Cannot ban someone with a higher/equal role.", ephemeral=True)
        msg = dm_message or reason or "No reason provided."
        try:
            await user.send(f"**{ctx.guild.name}**: You have been Banned. Reason: {msg}")
        except Exception:
            pass
        try:
            await user.ban(reason=reason)
            await ctx.send(f"✅ Banned **{user}**.")
            await self.log_action(ctx.guild, "Ban", user, ctx.author, reason, duration)
        except discord.Forbidden:
            await ctx.send("❌ Missing permissions to ban.")

    @commands.hybrid_command(name="kick", description="Kick a user")
    @commands.guild_only()
    @commands.has_permissions(kick_members=True)
    @app_commands.default_permissions(kick_members=True)
    async def kick(self, ctx: commands.Context, user: discord.Member, reason: str = "None", dm_message: str = None):
        if user.top_role >= ctx.guild.me.top_role:
            return await ctx.send("❌ Cannot kick someone with a higher/equal role.", ephemeral=True)
        msg = dm_message or reason or "No reason provided."
        try:
            await user.send(f"**{ctx.guild.name}**: You have been Kicked. Reason: {msg}")
        except Exception:
            pass
        try:
            await user.kick(reason=reason)
            await ctx.send(f"✅ Kicked **{user}**.")
            await self.log_action(ctx.guild, "Kick", user, ctx.author, reason)
        except discord.Forbidden:
            await ctx.send("❌ Missing permissions to kick.")

    @commands.hybrid_command(name="timeout", description="Timeout a user")
    @commands.guild_only()
    @commands.has_permissions(moderate_members=True)
    @app_commands.default_permissions(moderate_members=True)
    async def timeout(self, ctx: commands.Context, user: discord.Member, duration: str = "1h", reason: str = "None"):
        td = parse_duration(duration)
        if not td:
            return await ctx.send("❌ Invalid duration. Use `15m`, `1h`, `7d`.", ephemeral=True)
        if td > datetime.timedelta(days=28):
            td = datetime.timedelta(days=28)
        try:
            await user.timeout(td, reason=reason)
            await ctx.send(f"✅ Timed out **{user}** for `{duration}`.")
            await self.log_action(ctx.guild, "Timeout", user, ctx.author, reason, duration)
        except discord.Forbidden:
            await ctx.send("❌ Missing permissions to timeout.")

    @commands.hybrid_command(name="warning", description="Warn a user (via DM and log)")
    @commands.guild_only()
    @commands.has_permissions(moderate_members=True)
    @app_commands.default_permissions(moderate_members=True)
    async def warning(self, ctx: commands.Context, user: discord.Member, duration: str = "perm", reason: str = "None", dm_message: str = None):
        msg = dm_message or reason or "No reason provided."
        try:
            await user.send(f"**{ctx.guild.name}**: You have been Warned. Reason: {msg}")
        except Exception:
            pass
        td = parse_duration(duration)
        timeout_msg = ""
        if td:
            if td > datetime.timedelta(days=28):
                td = datetime.timedelta(days=28)
            try:
                await user.timeout(td, reason=f"Warning timeout: {reason}")
                timeout_msg = f" and timed out for `{duration}`"
            except Exception:
                timeout_msg = " (failed to timeout)"
        await ctx.send(f"✅ Warned **{user}**{timeout_msg}.")
        await self.log_action(ctx.guild, "Warning", user, ctx.author, reason, duration)

    @commands.hybrid_command(name="clear", description="Bulk delete messages")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @app_commands.default_permissions(manage_messages=True)
    async def clear(self, ctx: commands.Context, messages: int):
        if not 1 <= messages <= 100:
            return await ctx.send("❌ Must be between 1 and 100.", ephemeral=True)
        deleted = await ctx.channel.purge(limit=messages + 1)
        await ctx.send(f"✅ Cleared `{len(deleted)-1}` messages.", delete_after=3)


class LogsDashboard(discord.ui.View):
    def __init__(self, bot, guild):
        super().__init__(timeout=300)
        self.bot = bot
        self.guild = guild

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.user.guild_permissions.manage_guild and not interaction.user.guild_permissions.manage_channels:
            await interaction.response.send_message("You need `Manage Server` or `Manage Channels`.", ephemeral=True)
            return False
        return True

    @discord.ui.select(cls=discord.ui.ChannelSelect, placeholder="Set the log channel...", channel_types=[discord.ChannelType.text])
    async def channel_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        await self.bot.config.set(self.guild.id, "log_channel", select.values[0].id)
        await interaction.response.send_message(f"📍 Log channel set to {select.values[0].mention}.", ephemeral=True)

    @discord.ui.select(placeholder="Toggle Log Events...", min_values=0, max_values=11, options=[
        discord.SelectOption(label="Member Join", value="join", emoji="📥"),
        discord.SelectOption(label="Member Leave", value="leave", emoji="📤"),
        discord.SelectOption(label="Message Edit", value="msg_edit", emoji="✏️"),
        discord.SelectOption(label="Message Delete", value="msg_delete", emoji="🗑️"),
        discord.SelectOption(label="Mod Actions", value="mod_action", emoji="🔨"),
        discord.SelectOption(label="Member Update", value="member_update", emoji="👤"),
        discord.SelectOption(label="Voice State", value="voice", emoji="🔊"),
        discord.SelectOption(label="Channel C/D", value="channel", emoji="📁"),
        discord.SelectOption(label="Role C/D", value="role", emoji="🛡️"),
        discord.SelectOption(label="Bulk Delete", value="bulk_delete", emoji="🧹"),
        discord.SelectOption(label="Invites", value="invite", emoji="✉️"),
    ])
    async def toggle_logs(self, interaction: discord.Interaction, select: discord.ui.Select):
        keys = ["join", "leave", "msg_edit", "msg_delete", "mod_action", "member_update", "voice", "channel", "role", "bulk_delete", "invite"]
        await self.bot.config.set(self.guild.id, "log_toggles", {k: (k in select.values) for k in keys})
        await interaction.response.send_message("✅ Log toggles updated.", ephemeral=True)


class LogsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.hybrid_command(name="logs", description="Configure server audit logs")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def logs(self, ctx: commands.Context):
        ch_id = self.bot.config.get(ctx.guild.id, "log_channel")
        channel = ctx.guild.get_channel(ch_id) if ch_id else None
        toggles = self.bot.config.get(ctx.guild.id, "log_toggles", {})
        active = [k for k, v in toggles.items() if v]

        embed = discord.Embed(title="Audit Log Dashboard", color=0x2B2D31)
        embed.add_field(name="Log Channel", value=channel.mention if channel else "*Not set*", inline=False)
        embed.add_field(name="Active Logs", value=", ".join(active) if active else "*None*", inline=False)
        embed.set_footer(text="Manage Server or Manage Channels required.")
        await ctx.send(embed=embed, view=LogsDashboard(self.bot, ctx.guild))

    def _check_log(self, guild, toggle_type) -> discord.TextChannel | None:
        toggles = self.bot.config.get(guild.id, "log_toggles", {})
        if not toggles.get(toggle_type):
            return None
        ch_id = self.bot.config.get(guild.id, "log_channel")
        return guild.get_channel(ch_id) if ch_id else None

    async def _send(self, channel, embed):
        try:
            await channel.send(embed=embed)
        except Exception:
            pass

    @commands.Cog.listener()
    async def on_member_join(self, member):
        ch = self._check_log(member.guild, "join")
        if ch:
            embed = discord.Embed(description=f"📥 {member.mention} joined. (Created: <t:{int(member.created_at.timestamp())}:R>)", color=0x57F287).set_thumbnail(url=member.display_avatar.url)
            await self._send(ch, embed)

    @commands.Cog.listener()
    async def on_member_remove(self, member):
        ch = self._check_log(member.guild, "leave")
        if ch:
            await self._send(ch, discord.Embed(description=f"📤 {member.mention} left.", color=0xED4245))

    @commands.Cog.listener()
    async def on_message_edit(self, before, after):
        if before.author.bot or not before.guild or before.content == after.content:
            return
        ch = self._check_log(before.guild, "msg_edit")
        if ch:
            embed = discord.Embed(title="✏️ Message Edited", description=f"**Author:** {before.author.mention}\n**Channel:** {before.channel.mention}\n[Jump]({after.jump_url})", color=0xFEE75C)
            embed.add_field(name="Before", value=before.content[:1024] or "*Empty*", inline=False)
            embed.add_field(name="After", value=after.content[:1024] or "*Empty*", inline=False)
            await self._send(ch, embed)

    @commands.Cog.listener()
    async def on_message_delete(self, message):
        if message.author.bot or not message.guild:
            return
        ch = self._check_log(message.guild, "msg_delete")
        if ch:
            embed = discord.Embed(title="🗑️ Message Deleted", description=f"**Author:** {message.author.mention}\n**Channel:** {message.channel.mention}", color=0xED4245)
            embed.add_field(name="Content", value=message.content[:1024] or "*Empty*", inline=False)
            await self._send(ch, embed)

    @commands.Cog.listener()
    async def on_member_update(self, before, after):
        ch = self._check_log(before.guild, "member_update")
        if not ch:
            return
        if before.nick != after.nick:
            embed = discord.Embed(title="👤 Nickname Changed", color=0x5865F2)
            embed.add_field(name="User", value=after.mention, inline=False)
            embed.add_field(name="Before", value=before.nick or "*None*", inline=True)
            embed.add_field(name="After", value=after.nick or "*None*", inline=True)
            await self._send(ch, embed)
        if before.roles != after.roles:
            added = [r.mention for r in after.roles if r not in before.roles]
            removed = [r.mention for r in before.roles if r not in after.roles]
            if not added and not removed:
                return
            embed = discord.Embed(title="🛡️ Roles Updated", description=f"**User:** {after.mention}", color=0x5865F2)
            if added:
                embed.add_field(name="Added", value=", ".join(added), inline=False)
            if removed:
                embed.add_field(name="Removed", value=", ".join(removed), inline=False)
            await self._send(ch, embed)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        ch = self._check_log(member.guild, "voice")
        if not ch or before.channel == after.channel:
            return
        if not before.channel:
            desc = f"🔊 {member.mention} joined **{after.channel.name}**"
        elif not after.channel:
            desc = f"🔇 {member.mention} left **{before.channel.name}**"
        else:
            desc = f"🔄 {member.mention} moved from **{before.channel.name}** to **{after.channel.name}**"
        await self._send(ch, discord.Embed(description=desc, color=0x5865F2))

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel):
        ch = self._check_log(channel.guild, "channel")
        if ch:
            await self._send(ch, discord.Embed(description=f"📁 Channel created: {channel.mention}", color=0x57F287))

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel):
        ch = self._check_log(channel.guild, "channel")
        if ch:
            await self._send(ch, discord.Embed(description=f"📁 Channel deleted: `#{channel.name}`", color=0xED4245))

    @commands.Cog.listener()
    async def on_guild_role_create(self, role):
        ch = self._check_log(role.guild, "role")
        if ch:
            await self._send(ch, discord.Embed(description=f"🛡️ Role created: {role.mention}", color=0x57F287))

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role):
        ch = self._check_log(role.guild, "role")
        if ch:
            await self._send(ch, discord.Embed(description=f"🛡️ Role deleted: `{role.name}`", color=0xED4245))

    @commands.Cog.listener()
    async def on_bulk_message_delete(self, messages):
        if not messages or not messages[0].guild:
            return
        ch = self._check_log(messages[0].guild, "bulk_delete")
        if ch:
            await self._send(ch, discord.Embed(description=f"🧹 Bulk delete: **{len(messages)}** messages purged in {messages[0].channel.mention}.", color=0xED4245))

    @commands.Cog.listener()
    async def on_invite_create(self, invite):
        ch = self._check_log(invite.guild, "invite")
        if ch:
            await self._send(ch, discord.Embed(description=f"✉️ Invite created by {invite.inviter.mention} for {invite.channel.mention} (`{invite.code}`)", color=0x57F287))

    @commands.Cog.listener()
    async def on_invite_delete(self, invite):
        ch = self._check_log(invite.guild, "invite")
        if ch:
            await self._send(ch, discord.Embed(description=f"✉️ Invite deleted (`{invite.code}`)", color=0xED4245))


class MessageModal(discord.ui.Modal):
    def __init__(self, bot, guild, setting):
        self.bot = bot
        self.guild = guild
        self.setting = setting
        super().__init__(title="Edit Channel Message" if setting == "channel_msg" else "Edit DM Message")
        current = bot.config.get(guild.id, setting, "")
        if setting == "channel_msg" and not current:
            current = "Welcome {mention} to {guild}! Member #{count}."
        elif setting == "dm_msg" and not current:
            current = "Thanks for joining {guild}, {user}!"
        self.text_input = discord.ui.TextInput(label="Message Text", style=discord.TextStyle.paragraph, placeholder="Use {mention}, {user}, {guild}, {count}", default=current, max_length=1500)
        self.add_item(self.text_input)

    async def on_submit(self, interaction: discord.Interaction):
        await self.bot.config.set(self.guild.id, self.setting, self.text_input.value)
        await interaction.response.send_message(f"✅ Updated **{self.setting.replace('_', ' ').title()}**.", ephemeral=True)


class WelcomeDashboard(discord.ui.View):
    def __init__(self, bot, guild):
        super().__init__(timeout=300)
        self.bot = bot
        self.guild = guild

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("You need `Administrator` permission.", ephemeral=True)
            return False
        return True

    @discord.ui.select(placeholder="Edit Message Templates...", options=[
        discord.SelectOption(label="Channel Message", value="channel_msg", emoji="💬"),
        discord.SelectOption(label="DM Message", value="dm_msg", emoji="✉️"),
        discord.SelectOption(label="Toggle DM Welcome", value="toggle_dm", emoji="🔔"),
    ])
    async def select_menu(self, interaction: discord.Interaction, select: discord.ui.Select):
        val = select.values[0]
        if val == "toggle_dm":
            current = self.bot.config.get(self.guild.id, "dm_enabled", True)
            await self.bot.config.set(self.guild.id, "dm_enabled", not current)
            await interaction.response.send_message(f"🔔 DM Welcome: **{'Disabled' if current else 'Enabled'}**.", ephemeral=True)
        else:
            await interaction.response.send_modal(MessageModal(self.bot, self.guild, val))

    @discord.ui.select(cls=discord.ui.ChannelSelect, placeholder="Set the welcome channel...", channel_types=[discord.ChannelType.text])
    async def channel_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        await self.bot.config.set(self.guild.id, "welcome_channel", select.values[0].id)
        await interaction.response.send_message(f"📍 Welcome channel set to {select.values[0].mention}.", ephemeral=True)


class WelcomeCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.hybrid_command(name="welcome", description="Configure the welcome system")
    @commands.guild_only()
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    async def welcome(self, ctx: commands.Context):
        ch_id = self.bot.config.get(ctx.guild.id, "welcome_channel")
        channel = ctx.guild.get_channel(ch_id) if ch_id else None
        dm_enabled = self.bot.config.get(ctx.guild.id, "dm_enabled", True)
        auto_id = self.bot.config.get(ctx.guild.id, "autorole")
        auto_role = ctx.guild.get_role(auto_id) if auto_id else None

        embed = discord.Embed(title="Welcome System Dashboard", color=0x5865F2)
        embed.add_field(name="Channel", value=channel.mention if channel else "*Not set*", inline=True)
        embed.add_field(name="DM Welcome", value="Enabled" if dm_enabled else "Disabled", inline=True)
        embed.add_field(name="Autorole", value=auto_role.mention if auto_role else "*Not set*", inline=True)
        embed.add_field(name="Channel Message", value=f"```{self.bot.config.get(ctx.guild.id, 'channel_msg', 'Welcome {mention}!')[:200]}```", inline=False)
        embed.add_field(name="DM Message", value=f"```{self.bot.config.get(ctx.guild.id, 'dm_msg', 'Thanks for joining {guild}!')[:200]}```", inline=False)
        await ctx.send(embed=embed, view=WelcomeDashboard(self.bot, ctx.guild))

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        auto_id = self.bot.config.get(member.guild.id, "autorole")
        if auto_id:
            role = member.guild.get_role(auto_id)
            if role and role < member.guild.me.top_role:
                try:
                    await member.add_roles(role, reason="Zed Autorole")
                except Exception:
                    pass

        ch_id = self.bot.config.get(member.guild.id, "welcome_channel")
        if ch_id:
            channel = member.guild.get_channel(ch_id)
            if channel and channel.permissions_for(member.guild.me).send_messages:
                msg = self.bot.config.get(member.guild.id, "channel_msg", "Welcome {mention} to {guild}!")
                msg = msg.replace("{mention}", member.mention).replace("{user}", member.name).replace("{guild}", member.guild.name).replace("{count}", str(member.guild.member_count))
                embed = discord.Embed(description=msg, color=0x5865F2).set_thumbnail(url=member.display_avatar.url)
                try:
                    await channel.send(embed=embed)
                except Exception:
                    pass

        if self.bot.config.get(member.guild.id, "dm_enabled", True):
            dm_msg = self.bot.config.get(member.guild.id, "dm_msg", "Thanks for joining {guild}, {user}!")
            dm_msg = dm_msg.replace("{mention}", member.mention).replace("{user}", member.name).replace("{guild}", member.guild.name).replace("{count}", str(member.guild.member_count))
            embed = discord.Embed(description=dm_msg, color=0x5865F2)
            if member.guild.icon:
                embed.set_thumbnail(url=member.guild.icon.url)
            try:
                await member.send(embed=embed)
            except Exception:
                pass


class PrefixCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.hybrid_command(name="prefix", description="Change the bot's command prefix for this server")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def prefix(self, ctx: commands.Context, prefix: str):
        if len(prefix) > 5:
            return await ctx.send("❌ Max 5 characters.", ephemeral=True)
        await self.bot.config.set(ctx.guild.id, "prefix", prefix)
        await ctx.send(f"✅ Prefix updated to `{prefix}`.")


class RoleCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    def _can_manage(self, inter, role: discord.Role) -> bool:
        return role < inter.guild.me.top_role

    @commands.hybrid_command(name="autorole", description="Set the auto-role on join")
    @commands.guild_only()
    @commands.has_permissions(manage_roles=True)
    @app_commands.default_permissions(manage_roles=True)
    async def autorole(self, ctx: commands.Context, role: discord.Role):
        if not self._can_manage(ctx, role):
            return await ctx.send("❌ Role too high.", ephemeral=True)
        await self.bot.config.set(ctx.guild.id, "autorole", role.id)
        await ctx.send(f"✅ Autorole set to {role.mention}.")

    @commands.hybrid_command(name="addrole", description="Add a role to a user")
    @commands.guild_only()
    @commands.has_permissions(manage_roles=True)
    @app_commands.default_permissions(manage_roles=True)
    async def addrole(self, ctx: commands.Context, user: discord.Member, role: discord.Role):
        if not self._can_manage(ctx, role):
            return await ctx.send("❌ Role too high.", ephemeral=True)
        if role in user.roles:
            return await ctx.send(f"⚠️ {user.mention} already has {role.mention}.", ephemeral=True)
        try:
            await user.add_roles(role, reason=f"Added by {ctx.author}")
            await ctx.send(f"✅ Added {role.mention} to {user.mention}.")
        except Exception:
            await ctx.send("❌ Failed to add role.")

    @commands.hybrid_command(name="removedrole", description="Remove a role from a user")
    @commands.guild_only()
    @commands.has_permissions(manage_roles=True)
    @app_commands.default_permissions(manage_roles=True)
    async def removedrole(self, ctx: commands.Context, user: discord.Member, role: discord.Role):
        if not self._can_manage(ctx, role):
            return await ctx.send("❌ Role too high.", ephemeral=True)
        if role not in user.roles:
            return await ctx.send(f"⚠️ {user.mention} does not have {role.mention}.", ephemeral=True)
        try:
            await user.remove_roles(role, reason=f"Removed by {ctx.author}")
            await ctx.send(f"✅ Removed {role.mention} from {user.mention}.")
        except Exception:
            await ctx.send("❌ Failed to remove role.")


class GiveawayCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.check_giveaways_task.start()

    def cog_unload(self):
        self.check_giveaways_task.cancel()

    def format_time(self, dt: datetime.datetime) -> str:
        return f"{dt.hour}:{dt.minute:02d}/{dt.day}/{dt.month}/{dt.year}"

    @tasks.loop(minutes=1.0)
    async def check_giveaways_task(self):
        await self.bot.wait_until_ready()
        now = datetime.datetime.now(datetime.timezone.utc)
        
        for guild_id, data in self.bot.config.data.items():
            giveaways = data.get("giveaways", [])
            updated = False
            for gw in giveaways:
                if gw.get("ended"):
                    continue
                try:
                    end_time = datetime.datetime.fromisoformat(gw["end_time"])
                except Exception:
                    continue
                    
                if now >= end_time:
                    await self.end_giveaway(int(guild_id), gw)
                    gw["ended"] = True
                    updated = True
            if updated:
                await self.bot.config.save()

    async def end_giveaway(self, guild_id: int, gw: dict):
        guild = self.bot.get_guild(guild_id)
        if not guild:
            return
        
        channel = guild.get_channel(gw["channel_id"])
        if not channel:
            return
            
        try:
            msg = await channel.fetch_message(gw["message_id"])
        except discord.NotFound:
            return
            
        reaction = discord.utils.get(msg.reactions, emoji="🎉")
        if not reaction or reaction.count <= 1:
            embed = discord.Embed(description="🎉 Giveaway ended. No valid participants.", color=0xED4245)
            await msg.edit(embed=embed)
            return
            
        users = [u async for u in reaction.users() if not u.bot]
        if not users:
            embed = discord.Embed(description="🎉 Giveaway ended. No valid participants.", color=0xED4245)
            await msg.edit(embed=embed)
            return
            
        winner = random.choice(users)
        
        dm_msg = gw.get("dm_message") or f"You Win in {guild.name} - {gw['prize']} Dm Onwer/Mod For Get it"
        try:
            await winner.send(dm_msg)
        except discord.Forbidden:
            pass
            
        embed = discord.Embed(
            title="🎉 Giveaway Ended 🎉",
            description=f"**Prize:** {gw['prize']}\n**Winner:** {winner.mention}\n**Hosted by:** {guild.me.mention}",
            color=0x57F287
        )
        embed.set_footer(text="Ended at " + self.format_time(datetime.datetime.now(datetime.timezone.utc)))
        await msg.edit(embed=embed)

    @commands.hybrid_command(name="giveaway", description="Start a giveaway")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(
        prize="The prize for the giveaway",
        duration="Duration (e.g., 10m, 2h, 1d)",
        dm_message="Custom DM message for the winner (optional)"
    )
    async def giveaway_cmd(self, ctx: commands.Context, prize: str, duration: str, dm_message: str = None):
        match = re.match(r"^(\d+)([mhd])$", duration.lower())
        if not match:
            return await ctx.send("❌ Invalid duration. Use `10m`, `2h`, `1d`.", ephemeral=True)
        
        val, unit = int(match.group(1)), match.group(2)
        if unit == 'm': td = datetime.timedelta(minutes=val)
        elif unit == 'h': td = datetime.timedelta(hours=val)
        elif unit == 'd': td = datetime.timedelta(days=val)
        else:
            return await ctx.send("❌ Invalid duration unit.", ephemeral=True)
        
        end_dt = datetime.datetime.now(datetime.timezone.utc) + td
        end_str = self.format_time(end_dt)
        
        embed = discord.Embed(
            title="🎉 Giveaway 🎉",
            description=f"**Prize:** {prize}\n**Ends:** {end_str}\n**React with 🎉 to enter!**",
            color=0x5865F2
        )
        embed.set_footer(text=f"Started by {ctx.author.display_name}")
        
        msg = await ctx.send(embed=embed)
        await msg.add_reaction("🎉")
        
        gw_data = {
            "channel_id": ctx.channel.id,
            "message_id": msg.id,
            "prize": prize,
            "end_time": end_dt.isoformat(),
            "dm_message": dm_message,
            "ended": False
        }
        
        guild_data = self.bot.config.data.get(str(ctx.guild.id), {})
        if "giveaways" not in guild_data:
            guild_data["giveaways"] = []
        guild_data["giveaways"].append(gw_data)
        self.bot.config.data[str(ctx.guild.id)] = guild_data
        await self.bot.config.save()
        
        await ctx.send("✅ Giveaway started!", ephemeral=True, delete_after=5)


class ZedBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        intents.voice_states = True
        intents.auto_moderation = True
        super().__init__(command_prefix=self.get_prefix, intents=intents, help_command=None)
        self.config = ConfigManager()

    async def get_prefix(self, message: discord.Message):
        if message.guild:
            return self.config.get(message.guild.id, "prefix", DEFAULT_PREFIX)
        return DEFAULT_PREFIX

    async def setup_hook(self):
        await self.config.load()
        await self.add_cog(WelcomeCog(self))
        await self.add_cog(RoleCog(self))
        await self.add_cog(PrefixCog(self))
        await self.add_cog(ModerationCog(self))
        await self.add_cog(LogsCog(self))
        await self.add_cog(AutomodCog(self))
        await self.add_cog(GiveawayCog(self))
        await self.tree.sync()


bot = ZedBot()


@bot.event
async def on_ready():
    print(f"[Zed] online as {bot.user} — prefix {DEFAULT_PREFIX}, slash synced")


@bot.event
async def on_command_error(ctx, err):
    if isinstance(err, commands.CommandNotFound):
        return
    try:
        if isinstance(err, commands.MissingPermissions):
            await ctx.send("You don't have permission for that.")
        elif isinstance(err, commands.NoPrivateMessage):
            await ctx.send("This command cannot be used in DMs.")
        else:
            await ctx.send(f"Error: `{err}`")
    except discord.NotFound:
        pass


if __name__ == "__main__":
    bot.run(TOKEN)