from __future__ import annotations

import os
import io
import json
import time
import asyncio
import random
import datetime
import re
import discord
from discord.ext import commands, tasks
from discord import app_commands
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.getenv("ZED_TOKEN")
DEFAULT_PREFIX = os.getenv("ZED_PREFIX", "!")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "servers-config.json")
REVIEW_IMAGE_URL = "https://i.ibb.co/VcnhT7dh/Screenshot-2026-12-21-133126.png"


async def _reply(ctx: commands.Context, content=None, embed=None, view=None, ephemeral=False):
    if ctx.interaction is not None:
        if ctx.interaction.response.is_done():
            return await ctx.interaction.followup.send(content=content, embed=embed, view=view, ephemeral=ephemeral)
        return await ctx.interaction.response.send_message(content=content, embed=embed, view=view, ephemeral=ephemeral)
    return await ctx.send(content=content, embed=embed, view=view)


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _clean_text(val: str, max_len: int = 1000) -> str:
    s = str(val or "").strip()[:max_len]
    s = s.replace("@everyone", "@\u200beveryone").replace("@here", "@\u200bhere").replace("```", "`\u200b``")
    return s or "—"


def _sanitize_channel_part(text: str, max_len: int = 32) -> str:
    clean = "".join(ch for ch in str(text).lower() if ch.isalnum() or ch in ("-", "_")).strip("-_")
    return (clean[:max_len].strip("-_") or "user")


def _slugify_ticket_id(text: str) -> str:
    slug = "".join(ch if (ch.isalnum() or ch in ("-", "_")) else "-" for ch in str(text).lower()).strip("-_")
    return slug[:24] or f"cat-{random.randint(100, 999)}"


def parse_duration(d_str: str) -> datetime.timedelta | None:
    if not d_str or d_str.lower() in ("perm", "permanent"):
        return None
    parts = d_str.strip().lower()
    total = datetime.timedelta()
    matched = False
    for val, unit in re.findall(r"(\d+)\s*([mhd])", parts):
        matched = True
        n = int(val)
        if unit == "m":
            total += datetime.timedelta(minutes=n)
        elif unit == "h":
            total += datetime.timedelta(hours=n)
        elif unit == "d":
            total += datetime.timedelta(days=n)
    if not matched:
        return None
    return total


def _member_is_staff(bot: commands.Bot, member: discord.Member, guild_id: int) -> bool:
    if (
        member.guild_permissions.administrator
        or member.guild_permissions.manage_guild
        or member.guild_permissions.manage_roles
        or member.guild_permissions.manage_messages
    ):
        return True
    role_ids = {int(r) for r in (bot.config.get(guild_id, "ticket_staff_roles") or [])}
    return any(r.id in role_ids for r in member.roles)


class ConfigManager:
    """Persistent per-server JSON settings with atomic writes and safe migrations."""
    GUILD_DEFAULTS = {
        "prefix": DEFAULT_PREFIX,
        "welcome_channel": None, "dm_enabled": True, "autorole": None,
        "log_channel": None,
        "log_toggles": {
            "join": True, "leave": True, "msg_edit": True, "msg_delete": True,
            "mod_action": True, "member_update": True, "voice": True,
            "channel": True, "role": True, "role_update": True,
            "bulk_delete": True, "invite": True,
        },
        "ticket_channel_id": None,
        "ticket_category_id": None,
        "ticket_panel_channel_id": None,
        "ticket_log_channel_id": None,
        "ticket_staff_channel_id": None,
        "ticket_staff_roles": [],
        "ticket_meta": {},
        "ticket_log_toggles": {
            "open": True, "claim": True, "unclaim": True,
            "close": True, "delete": True, "transcript": True,
        },
        "ticket_remind_enabled": True,
        "ticket_unclaimed_minutes": 3,
        "apply_panel_channel_id": None,
        "apply_review_channel_id": None,
        "apply_log_channel_id": None,
        "apply_open_roles": [],
        "apply_enabled": False,
        "apply_notes": "Choose a role from the menu to begin.",
        "apply_records": {},
        "apply_active_sessions": {},
    }

    def __init__(self):
        self.data = {}
        self._lock = asyncio.Lock()
        self._dirty = False
        self._flush_task: asyncio.Task | None = None
        self._flush_delay = 0.35

    async def load(self):
        if os.path.exists(CONFIG_PATH):
            try:
                await asyncio.to_thread(self._read_file)
            except (json.JSONDecodeError, OSError, TypeError) as exc:
                # Do not silently replace a damaged config with an empty one.
                raise RuntimeError(f"Could not load {CONFIG_PATH}: {exc}") from exc
        if not isinstance(self.data, dict):
            raise RuntimeError("servers-config.json must contain a JSON object.")
        changed = False
        for gid, config in list(self.data.items()):
            if not isinstance(config, dict):
                self.data[gid] = {}
                config = self.data[gid]
                changed = True
            for key, default in self.GUILD_DEFAULTS.items():
                if key not in config:
                    config[key] = json.loads(json.dumps(default))
                    changed = True
                elif key == "log_toggles" and isinstance(config[key], dict):
                    for toggle, enabled in default.items():
                        if toggle not in config[key]:
                            config[key][toggle] = enabled
                            changed = True
                elif key == "ticket_log_toggles" and isinstance(config[key], dict):
                    for toggle, enabled in default.items():
                        if toggle not in config[key]:
                            config[key][toggle] = enabled
                            changed = True
        if changed:
            self._dirty = True
            await self.save()

    def _read_file(self):
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            self.data = json.load(f)

    async def save(self):
        async with self._lock:
            await asyncio.to_thread(self._write_file)
            self._dirty = False

    def _write_file(self):
        os.makedirs(os.path.dirname(CONFIG_PATH) or ".", exist_ok=True)
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, CONFIG_PATH)

    def schedule_save(self):
        self._dirty = True
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = asyncio.create_task(self._debounced_flush())

    async def _debounced_flush(self):
        try:
            await asyncio.sleep(self._flush_delay)
            if self._dirty:
                await self.save()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[Config] Save failed: {exc}")

    async def flush(self):
        task = self._flush_task
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if self._dirty:
            await self.save()

    def get(self, guild_id: int | str, key: str, default=None):
        gid = str(guild_id)
        config = self.data.get(gid, {})
        if not isinstance(config, dict):
            return default
        return config.get(key, default)

    async def set(self, guild_id: int | str, key: str, value, immediate: bool = False):
        gid = str(guild_id)
        if gid not in self.data or not isinstance(self.data[gid], dict):
            self.data[gid] = {}
        self.data[gid][key] = value
        if immediate:
            await self.save()
        else:
            self.schedule_save()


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


class NativeWordsModal(discord.ui.Modal, title="Native AutoMod Words and Regex"):
    words_input = discord.ui.TextInput(
        label="Words (Comma or Newline)",
        style=discord.TextStyle.paragraph,
        placeholder="badword, scam link, join my server",
        required=False,
        max_length=1000,
    )
    regex_input = discord.ui.TextInput(
        label="Regex Patterns",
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
                return await interaction.followup.send(f"Invalid regex {pat}: {err}", ephemeral=True)
            if len(pat) > 260:
                return await interaction.followup.send("Regex pattern exceeds 260 characters.", ephemeral=True)
            valid_regexes.append(pat)
        if not words and not valid_regexes:
            return await interaction.followup.send("Provide at least one valid word or regex pattern.", ephemeral=True)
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
                    return await interaction.followup.send("Native AutoMod keyword limit reached.", ephemeral=True)
                current_regexes = list(getattr(zed_rule.trigger, "regex_patterns", None) or [])
                for r_pat in valid_regexes:
                    if r_pat not in current_regexes:
                        current_regexes.append(r_pat)
                if len(current_regexes) > 10:
                    return await interaction.followup.send("Native AutoMod regex limit reached.", ephemeral=True)
                new_trigger = discord.AutoModTrigger(
                    type=discord.AutoModRuleTriggerType.keyword,
                    keyword_filter=current_words,
                    regex_patterns=current_regexes,
                )
                await zed_rule.edit(trigger=new_trigger, actions=rule_actions, enabled=used_in_automod, reason="Native AutoMod update")
            else:
                if len(valid_regexes) > 10:
                    return await interaction.followup.send("Native AutoMod regex limit reached.", ephemeral=True)
                await self.guild.create_automod_rule(
                    name="Zed Native Protection",
                    event_type=discord.AutoModRuleEventType.message_send,
                    trigger=discord.AutoModTrigger(type=discord.AutoModRuleTriggerType.keyword, keyword_filter=words, regex_patterns=valid_regexes),
                    actions=rule_actions,
                    enabled=used_in_automod,
                    reason="Native AutoMod setup",
                )
            state_text = "enabled" if used_in_automod else "disabled"
            await interaction.followup.send(f"Saved {len(words)} word(s) and {len(valid_regexes)} regex pattern(s), native rule {state_text}.", ephemeral=True)
        except discord.Forbidden:
            await interaction.followup.send("Manage Server permission required.", ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"Error: {e}", ephemeral=True)


class AutomodDashboard(discord.ui.View):
    def __init__(self, bot, guild: discord.Guild):
        super().__init__(timeout=300)
        self.bot = bot
        self.guild = guild

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message("Manage Server permission required.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Add Words or Regex", style=discord.ButtonStyle.success, emoji="🛡️", row=2)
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
                    await zed_rule.edit(trigger=trigger, actions=rule_actions, enabled=True, reason="Native rule enabled")
                else:
                    trigger = discord.AutoModTrigger(type=discord.AutoModRuleTriggerType.keyword, keyword_filter=[], regex_patterns=candidates)
                    await self.guild.create_automod_rule(name="Zed Native Protection", event_type=discord.AutoModRuleEventType.message_send, trigger=trigger, actions=rule_actions, enabled=True, reason="Native rule created")
                await interaction.response.send_message("Used in AutoMod is now On.", ephemeral=True)
            else:
                if zed_rule:
                    await zed_rule.edit(enabled=False, reason="Native rule disabled")
                await interaction.response.send_message("Used in AutoMod is now Off.", ephemeral=True)
        except discord.Forbidden:
            await interaction.response.send_message("Manage Server permission required.", ephemeral=True)
        except Exception as e:
            await interaction.response.send_message(f"Error: {e}", ephemeral=True)

    @discord.ui.button(label="Used Regex in Bot", style=discord.ButtonStyle.secondary, emoji="🤖", row=2)
    async def toggle_used_regex_in_bot(self, interaction: discord.Interaction, button: discord.ui.Button):
        current_state = bool(self.bot.config.get(self.guild.id, "used_regex_in_bot", True))
        new_state = not current_state
        await self.bot.config.set(self.guild.id, "used_regex_in_bot", new_state)
        await interaction.response.send_message(f"Used Regex in Bot is now {'On' if new_state else 'Off'}.", ephemeral=True)

    @discord.ui.button(label="Allow for User", style=discord.ButtonStyle.secondary, emoji="👤", row=3)
    async def toggle_allow_for_user(self, interaction: discord.Interaction, button: discord.ui.Button):
        current_state = bool(self.bot.config.get(self.guild.id, "allow_for_user", False))
        new_state = not current_state
        await self.bot.config.set(self.guild.id, "allow_for_user", new_state)
        if new_state:
            await interaction.response.send_message("Allow for User is now On. Use /automod_allow_user.", ephemeral=True)
        else:
            await interaction.response.send_message("Allow for User is now Off. Regex enforcement is On.", ephemeral=True)

    @discord.ui.button(label="Clear Native Rule", style=discord.ButtonStyle.danger, emoji="🗑️", row=3)
    async def clear_native_words(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            rules = await self.guild.fetch_automod_rules()
            zed_rule = discord.utils.get(rules, name="Zed Native Protection")
            if zed_rule:
                await zed_rule.delete(reason="Native rule cleared")
                await interaction.response.send_message("Deleted native AutoMod rule.", ephemeral=True)
            else:
                await interaction.response.send_message("No native rule found.", ephemeral=True)
        except discord.Forbidden:
            await interaction.response.send_message("Manage Server permission required.", ephemeral=True)
        except Exception as e:
            await interaction.response.send_message(f"Failed to clear: {e}", ephemeral=True)

    @discord.ui.select(row=0, placeholder="Toggle Python Regex Rules...", min_values=0, max_values=3, options=[
        discord.SelectOption(label="Promoting or Invites", value="promoting", emoji="📢"),
        discord.SelectOption(label="Anti-Link", value="anti_link", emoji="🔗"),
        discord.SelectOption(label="Anti-DM", value="anti_dm", emoji="✉️"),
    ])
    async def toggle_rules(self, interaction: discord.Interaction, select: discord.ui.Select):
        current = self.bot.config.get(self.guild.id, "automod_rules", {})
        for val in ["promoting", "anti_link", "anti_dm"]:
            current[val] = val in select.values
        await self.bot.config.set(self.guild.id, "automod_rules", current)
        await interaction.response.send_message("Regex rules updated.", ephemeral=True)

    @discord.ui.select(row=1, placeholder="Set Punishment Actions...", min_values=1, max_values=5, options=[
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
                await zed_rule.edit(actions=rule_actions, reason="Native rule actions updated")
        except Exception:
            pass
        await interaction.response.send_message("Actions updated.", ephemeral=True)

    @discord.ui.select(row=4, cls=discord.ui.ChannelSelect, placeholder="Set Automod Log Channel...", channel_types=[discord.ChannelType.text])
    async def set_log_channel(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        channel = select.values[0]
        await self.bot.config.set(self.guild.id, "automod_log", channel.id)
        try:
            rules = await self.guild.fetch_automod_rules()
            zed_rule = discord.utils.get(rules, name="Zed Native Protection")
            if zed_rule:
                rule_actions = _build_automod_actions(self.guild, self.bot.config, self.guild.id)
                await zed_rule.edit(actions=rule_actions, reason="Native rule alert channel updated")
        except Exception:
            pass
        await interaction.response.send_message(f"Automod logs routed to {channel.mention}.", ephemeral=True)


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
            return await _reply(ctx, "Cleared allowed user. Regex enforcement is On.", ephemeral=True)
        await self.bot.config.set(ctx.guild.id, "allowed_regex_user_id", user.id)
        await self.bot.config.set(ctx.guild.id, "allow_for_user", True)
        await _reply(ctx, f"Allowed {user.mention}. Regex bypass is On for this user.", ephemeral=True)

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
            actions = [self.bot.config.get(ctx.guild.id, "automod_action", "delete")]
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
        native_status = "Not created"
        try:
            native_rules = await ctx.guild.fetch_automod_rules()
            zed_rule = discord.utils.get(native_rules, name="Zed Native Protection")
            if zed_rule:
                kw_count = len(getattr(zed_rule.trigger, "keyword_filter", None) or [])
                rx_count = len(getattr(zed_rule.trigger, "regex_patterns", None) or [])
                native_status = f"{'On' if zed_rule.enabled else 'Off'} ({kw_count} words, {rx_count}/10 regex)"
            else:
                native_status = "On (waiting for words or regex)" if used_in_automod else "Off"
        except discord.Forbidden:
            native_status = "Missing Manage Server permission"
        except Exception as e:
            native_status = f"Error: {e}"
        user_allow_text = f"On ({allowed_user.mention if allowed_user else allowed_user_id or 'all users'})" if allow_for_user else "Off"
        embed = discord.Embed(title="Auto-Moderation", color=0x2B2D31)
        embed.add_field(name="Used in AutoMod", value=native_status, inline=False)
        embed.add_field(name="Used Regex in Bot", value=f"{'On' if used_regex_in_bot else 'Off'} — " + (", ".join(active) if active else "None"), inline=False)
        embed.add_field(name="Allow for User", value=user_allow_text, inline=False)
        embed.add_field(name="Punishments", value=action_str, inline=True)
        embed.add_field(name="Log Channel", value=log_ch.mention if log_ch else "Not set", inline=True)
        await ctx.send(embed=embed, view=AutomodDashboard(self.bot, ctx.guild))

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if not message.guild or message.author.bot or message.author.guild_permissions.manage_messages:
            return
        if not bool(self.bot.config.get(message.guild.id, "used_regex_in_bot", True)):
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
        actions = self.bot.config.get(message.guild.id, "automod_actions") or ["delete"]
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
            warn = await message.channel.send(f"{message.author.mention}, your message was removed. ({reason})")
            await asyncio.sleep(5)
            await warn.delete()
        except Exception:
            pass
        log_ch_id = self.bot.config.get(message.guild.id, "automod_log")
        if log_ch_id:
            log_ch = message.guild.get_channel(log_ch_id)
            if log_ch:
                action_str = ", ".join([a.replace("_", " ").title() for a in actions])
                embed = discord.Embed(title="Automod triggered", color=0xED4245)
                embed.add_field(name="User", value=f"{message.author.mention} ({message.author.id})", inline=False)
                embed.add_field(name="Channel", value=message.channel.mention, inline=True)
                embed.add_field(name="Rule", value=triggered_type.replace("_", " ").title(), inline=True)
                embed.add_field(name="Actions", value=action_str, inline=True)
                embed.add_field(name="Content", value=message.content[:1024] or "Empty", inline=False)
                embed.timestamp = discord.utils.utcnow()
                try:
                    await log_ch.send(embed=embed)
                except Exception:
                    pass


class ModerationCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    def _staff_cmd_allowed(self, ctx: commands.Context) -> bool:
        if not ctx.guild:
            return False
        if ctx.author.guild_permissions.administrator:
            return True
        meta_all = self.bot.config.get(ctx.guild.id, "ticket_meta") or {}
        if str(ctx.channel.id) in meta_all:
            return True
        allowed_ids = {
            self.bot.config.get(ctx.guild.id, "staff_cmds_channel_id"),
            self.bot.config.get(ctx.guild.id, "ticket_log_channel_id"),
            self.bot.config.get(ctx.guild.id, "ticket_staff_channel_id"),
            self.bot.config.get(ctx.guild.id, "staff_review_channel_id"),
        }
        for i in allowed_ids:
            if i:
                try:
                    if ctx.channel.id == int(i):
                        return True
                except (ValueError, TypeError):
                    pass
        ch_name = getattr(ctx.channel, "name", "") or ""
        return "staff-cmds" in ch_name or "staff-review" in ch_name

    async def _staff_log(self, guild: discord.Guild, title: str, color: int, fields: list[tuple[str, str]], toggle_key: str):
        if not self.bot.config.get(guild.id, toggle_key, True):
            return
        log_id = self.bot.config.get(guild.id, "staff_cmds_log_channel_id")
        if not log_id:
            return
        ch = guild.get_channel(int(log_id))
        if not ch:
            return
        embed = discord.Embed(title=title, color=color, timestamp=discord.utils.utcnow())
        for name, val in fields:
            embed.add_field(name=name, value=str(val)[:1024] or "None", inline=len(str(val)) <= 60)
        try:
            await ch.send(embed=embed)
        except Exception:
            pass

    async def cog_before_invoke(self, ctx: commands.Context):
        if ctx.command and ctx.command.name in {"ban", "kick", "timeout", "warning", "clear"}:
            if not self._staff_cmd_allowed(ctx):
                cmds_id = self.bot.config.get(ctx.guild.id, "staff_cmds_channel_id")
                target_mention = f"<#{cmds_id}>" if cmds_id else "the staff commands channel"
                await _reply(ctx, f"Moderation commands must be used in {target_mention}, staff channels, or an active ticket channel.", ephemeral=True)
                await self._staff_log(
                    ctx.guild,
                    "Blocked Moderation Command",
                    0xED4245,
                    [
                        ("User", f"{ctx.author.mention} ({ctx.author.id})"),
                        ("Command", f"/{ctx.command.name}"),
                        ("Channel", ctx.channel.mention),
                        ("Reason", "Wrong channel"),
                    ],
                    "staff_cmds_log_denied",
                )
                raise commands.CheckFailure("Wrong channel")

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
        embed = discord.Embed(title=f"Action: {action}", color=0xFEE75C)
        embed.add_field(name="Target", value=f"{target.mention} ({target.id})", inline=True)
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
            return await _reply(ctx, "Cannot ban someone with a higher or equal role.", ephemeral=True)
        msg = dm_message or reason or "No reason provided."
        try:
            await user.send(f"{ctx.guild.name}: You have been banned. Reason: {msg}")
        except Exception:
            pass
        try:
            await user.ban(reason=reason)
            await _reply(ctx, f"Banned {user}.")
            await self.log_action(ctx.guild, "Ban", user, ctx.author, reason, duration)
            await self._staff_log(ctx.guild, "Staff Command Used", 0x5865F2, [("Command", "/ban"), ("Staff", str(ctx.author)), ("Target", str(user)), ("Reason", reason)], "staff_cmds_log_used")
        except discord.Forbidden:
            await _reply(ctx, "Missing permissions to ban.", ephemeral=True)

    @commands.hybrid_command(name="kick", description="Kick a user")
    @commands.guild_only()
    @commands.has_permissions(kick_members=True)
    @app_commands.default_permissions(kick_members=True)
    async def kick(self, ctx: commands.Context, user: discord.Member, reason: str = "None", dm_message: str = None):
        if user.top_role >= ctx.guild.me.top_role:
            return await _reply(ctx, "Cannot kick someone with a higher or equal role.", ephemeral=True)
        msg = dm_message or reason or "No reason provided."
        try:
            await user.send(f"{ctx.guild.name}: You have been kicked. Reason: {msg}")
        except Exception:
            pass
        try:
            await user.kick(reason=reason)
            await _reply(ctx, f"Kicked {user}.")
            await self.log_action(ctx.guild, "Kick", user, ctx.author, reason)
            await self._staff_log(ctx.guild, "Staff Command Used", 0x5865F2, [("Command", "/kick"), ("Staff", str(ctx.author)), ("Target", str(user)), ("Reason", reason)], "staff_cmds_log_used")
        except discord.Forbidden:
            await _reply(ctx, "Missing permissions to kick.", ephemeral=True)

    @commands.hybrid_command(name="timeout", description="Timeout a user")
    @commands.guild_only()
    @commands.has_permissions(moderate_members=True)
    @app_commands.default_permissions(moderate_members=True)
    async def timeout(self, ctx: commands.Context, user: discord.Member, duration: str = "1h", reason: str = "None"):
        td = parse_duration(duration)
        if not td:
            return await _reply(ctx, "Invalid duration. Use 15m, 1h, 7d.", ephemeral=True)
        if td > datetime.timedelta(days=28):
            td = datetime.timedelta(days=28)
        try:
            await user.timeout(td, reason=reason)
            await _reply(ctx, f"Timed out {user} for {duration}.")
            await self.log_action(ctx.guild, "Timeout", user, ctx.author, reason, duration)
            await self._staff_log(ctx.guild, "Staff Command Used", 0x5865F2, [("Command", "/timeout"), ("Staff", str(ctx.author)), ("Target", str(user)), ("Duration", duration), ("Reason", reason)], "staff_cmds_log_used")
        except discord.Forbidden:
            await _reply(ctx, "Missing permissions to timeout.", ephemeral=True)

    @commands.hybrid_command(name="warning", description="Warn a user via DM and log")
    @commands.guild_only()
    @commands.has_permissions(moderate_members=True)
    @app_commands.default_permissions(moderate_members=True)
    async def warning(self, ctx: commands.Context, user: discord.Member, duration: str = "perm", reason: str = "None", dm_message: str = None):
        msg = dm_message or reason or "No reason provided."
        try:
            await user.send(f"{ctx.guild.name}: You have been warned. Reason: {msg}")
        except Exception:
            pass
        td = parse_duration(duration)
        timeout_msg = ""
        if td:
            if td > datetime.timedelta(days=28):
                td = datetime.timedelta(days=28)
            try:
                await user.timeout(td, reason=f"Warning timeout: {reason}")
                timeout_msg = f" and timed out for {duration}"
            except Exception:
                timeout_msg = " (failed to timeout)"
        await _reply(ctx, f"Warned {user}{timeout_msg}.")
        await self.log_action(ctx.guild, "Warning", user, ctx.author, reason, duration)
        await self._staff_log(ctx.guild, "Staff Command Used", 0x5865F2, [("Command", "/warning"), ("Staff", str(ctx.author)), ("Target", str(user)), ("Reason", reason)], "staff_cmds_log_used")

    @commands.hybrid_command(name="clear", description="Bulk delete messages")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @app_commands.default_permissions(manage_messages=True)
    async def clear(self, ctx: commands.Context, messages: int):
        if not 1 <= messages <= 100:
            return await _reply(ctx, "Must be between 1 and 100.", ephemeral=True)
        deleted = await ctx.channel.purge(limit=messages + 1)
        await _reply(ctx, f"Cleared {len(deleted)-1} messages.", ephemeral=True)
        await self._staff_log(ctx.guild, "Staff Command Used", 0x5865F2, [("Command", "/clear"), ("Staff", str(ctx.author)), ("Channel", ctx.channel.mention), ("Count", str(len(deleted)-1))], "staff_cmds_log_used")


class LogsDashboard(discord.ui.View):
    def __init__(self, bot, guild):
        super().__init__(timeout=300)
        self.bot = bot
        self.guild = guild

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.user.guild_permissions.manage_guild and not interaction.user.guild_permissions.manage_channels:
            await interaction.response.send_message("Manage Server or Manage Channels permission required.", ephemeral=True)
            return False
        return True

    @discord.ui.select(row=0, cls=discord.ui.ChannelSelect, placeholder="Set the log channel...", channel_types=[discord.ChannelType.text])
    async def channel_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        await self.bot.config.set(self.guild.id, "log_channel", select.values[0].id)
        await interaction.response.send_message(f"Log channel set to {select.values[0].mention}.", ephemeral=True)

    @discord.ui.select(row=1, placeholder="Toggle Log Events...", min_values=0, max_values=12, options=[
        discord.SelectOption(label="Member Join", value="join", emoji="📥"),
        discord.SelectOption(label="Member Leave", value="leave", emoji="📤"),
        discord.SelectOption(label="Message Edit", value="msg_edit", emoji="✏️"),
        discord.SelectOption(label="Message Delete", value="msg_delete", emoji="🗑️"),
        discord.SelectOption(label="Mod Actions", value="mod_action", emoji="🔨"),
        discord.SelectOption(label="Member Update", value="member_update", emoji="👤"),
        discord.SelectOption(label="Voice State", value="voice", emoji="🔊"),
        discord.SelectOption(label="Channel Create or Delete", value="channel", emoji="📁"),
        discord.SelectOption(label="Role Create or Delete", value="role", emoji="🛡️"),
        discord.SelectOption(label="Role Settings Updated", value="role_update", emoji="⚙️"),
        discord.SelectOption(label="Bulk Delete", value="bulk_delete", emoji="🧹"),
        discord.SelectOption(label="Invites", value="invite", emoji="✉️"),
    ])
    async def toggle_logs(self, interaction: discord.Interaction, select: discord.ui.Select):
        keys = ["join", "leave", "msg_edit", "msg_delete", "mod_action", "member_update", "voice", "channel", "role", "role_update", "bulk_delete", "invite"]
        await self.bot.config.set(self.guild.id, "log_toggles", {k: (k in select.values) for k in keys})
        await interaction.response.send_message("Log toggles updated.", ephemeral=True)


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
        embed = discord.Embed(title="Audit Logs", color=0x2B2D31)
        embed.add_field(name="Log Channel", value=channel.mention if channel else "Not set", inline=False)
        embed.add_field(name="Active Logs", value=", ".join(active) if active else "None", inline=False)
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
            embed = discord.Embed(description=f"{member.mention} joined. Account created <t:{int(member.created_at.timestamp())}:R>.", color=0x57F287).set_thumbnail(url=member.display_avatar.url)
            await self._send(ch, embed)

    @commands.Cog.listener()
    async def on_member_remove(self, member):
        ch = self._check_log(member.guild, "leave")
        if ch:
            await self._send(ch, discord.Embed(description=f"{member.mention} left.", color=0xED4245))

    @commands.Cog.listener()
    async def on_message_edit(self, before, after):
        if before.author.bot or not before.guild or before.content == after.content:
            return
        ch = self._check_log(before.guild, "msg_edit")
        if ch:
            embed = discord.Embed(title="Message edited", description=f"Author: {before.author.mention}\nChannel: {before.channel.mention}\n[Jump]({after.jump_url})", color=0xFEE75C)
            embed.add_field(name="Before", value=before.content[:1024] or "Empty", inline=False)
            embed.add_field(name="After", value=after.content[:1024] or "Empty", inline=False)
            await self._send(ch, embed)

    @commands.Cog.listener()
    async def on_message_delete(self, message):
        if message.author.bot or not message.guild:
            return
        ch = self._check_log(message.guild, "msg_delete")
        if ch:
            embed = discord.Embed(title="Message deleted", description=f"Author: {message.author.mention}\nChannel: {message.channel.mention}", color=0xED4245)
            embed.add_field(name="Content", value=message.content[:1024] or "Empty", inline=False)
            await self._send(ch, embed)

    @commands.Cog.listener()
    async def on_member_update(self, before, after):
        ch = self._check_log(before.guild, "member_update")
        if not ch:
            return
        if before.name != after.name or before.global_name != after.global_name:
            embed = discord.Embed(title="User profile updated", description=f"User: {after.mention} ({after.id})", color=0x5865F2)
            if before.name != after.name:
                embed.add_field(name="Username", value=f"{before.name} → {after.name}", inline=False)
            if before.global_name != after.global_name:
                embed.add_field(name="Display name", value=f"{before.global_name or 'None'} → {after.global_name or 'None'}", inline=False)
            await self._send(ch, embed)
        if before.nick != after.nick:
            embed = discord.Embed(title="Nickname changed", color=0x5865F2)
            embed.add_field(name="User", value=f"{after.mention} ({after.id})", inline=False)
            embed.add_field(name="Before", value=before.nick or "None", inline=True)
            embed.add_field(name="After", value=after.nick or "None", inline=True)
            await self._send(ch, embed)
        if before.roles != after.roles:
            added = [r.mention for r in after.roles if r not in before.roles]
            removed = [r.mention for r in before.roles if r not in after.roles]
            if added or removed:
                embed = discord.Embed(title="User roles updated", description=f"User: {after.mention} ({after.id})", color=0x5865F2)
                if added:
                    embed.add_field(name="Added", value=", ".join(added)[:1024], inline=False)
                if removed:
                    embed.add_field(name="Removed", value=", ".join(removed)[:1024], inline=False)
                await self._send(ch, embed)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        ch = self._check_log(member.guild, "voice")
        if not ch or before.channel == after.channel:
            return
        if not before.channel:
            desc = f"{member.mention} joined voice {after.channel.name}"
        elif not after.channel:
            desc = f"{member.mention} left voice {before.channel.name}"
        else:
            desc = f"{member.mention} moved from {before.channel.name} to {after.channel.name}"
        await self._send(ch, discord.Embed(description=desc, color=0x5865F2))

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel):
        ch = self._check_log(channel.guild, "channel")
        if ch:
            await self._send(ch, discord.Embed(description=f"Channel created: {channel.mention}", color=0x57F287))

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel):
        ch = self._check_log(channel.guild, "channel")
        if ch:
            await self._send(ch, discord.Embed(description=f"Channel deleted: {channel.name}", color=0xED4245))

    @commands.Cog.listener()
    async def on_guild_role_create(self, role):
        ch = self._check_log(role.guild, "role")
        if ch:
            await self._send(ch, discord.Embed(description=f"Role created: {role.mention}", color=0x57F287))

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role):
        ch = self._check_log(role.guild, "role")
        if ch:
            await self._send(ch, discord.Embed(description=f"Role deleted: {role.name}", color=0xED4245))

    @commands.Cog.listener()
    async def on_guild_role_update(self, before: discord.Role, after: discord.Role):
        ch = self._check_log(after.guild, "role_update")
        if not ch:
            return
        changes = []
        if before.name != after.name:
            changes.append(f"**Name:** {before.name} → {after.name}")
        if before.color != after.color:
            changes.append(f"**Color:** {before.color} → {after.color}")
        if before.hoist != after.hoist:
            changes.append(f"**Hoisted:** {before.hoist} → {after.hoist}")
        if before.mentionable != after.mentionable:
            changes.append(f"**Mentionable:** {before.mentionable} → {after.mentionable}")
        if before.permissions != after.permissions:
            changes.append("**Permissions:** role permissions changed")
        if changes:
            embed = discord.Embed(
                title="Role settings updated",
                description=f"{after.mention} (`{after.id}`)\\n" + "\\n".join(changes),
                color=0x5865F2,
                timestamp=discord.utils.utcnow(),
            )
            await self._send(ch, embed)

    @commands.Cog.listener()
    async def on_bulk_message_delete(self, messages):
        if not messages or not messages[0].guild:
            return
        ch = self._check_log(messages[0].guild, "bulk_delete")
        if ch:
            await self._send(ch, discord.Embed(description=f"Bulk delete: {len(messages)} messages purged in {messages[0].channel.mention}.", color=0xED4245))

    @commands.Cog.listener()
    async def on_invite_create(self, invite):
        ch = self._check_log(invite.guild, "invite")
        if ch:
            await self._send(ch, discord.Embed(description=f"Invite created by {invite.inviter.mention} for {invite.channel.mention} ({invite.code})", color=0x57F287))

    @commands.Cog.listener()
    async def on_invite_delete(self, invite):
        ch = self._check_log(invite.guild, "invite")
        if ch:
            await self._send(ch, discord.Embed(description=f"Invite deleted ({invite.code})", color=0xED4245))


class MessageModal(discord.ui.Modal):
    def __init__(self, bot, guild, setting):
        self.bot = bot
        self.guild = guild
        self.setting = setting
        super().__init__(title="Edit Channel Message" if setting == "channel_msg" else "Edit DM Message")
        current = bot.config.get(guild.id, setting, "")
        if setting == "channel_msg" and not current:
            current = "Welcome {mention} to {guild}! Member {count}."
        elif setting == "dm_msg" and not current:
            current = "Thanks for joining {guild}, {user}!"
        self.text_input = discord.ui.TextInput(label="Message Text", style=discord.TextStyle.paragraph, placeholder="Use {mention}, {user}, {guild}, {count}", default=current, max_length=1500)
        self.add_item(self.text_input)

    async def on_submit(self, interaction: discord.Interaction):
        await self.bot.config.set(self.guild.id, self.setting, self.text_input.value)
        await interaction.response.send_message(f"Updated {self.setting.replace('_', ' ').title()}.", ephemeral=True)


class WelcomeDashboard(discord.ui.View):
    def __init__(self, bot, guild):
        super().__init__(timeout=300)
        self.bot = bot
        self.guild = guild

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("Administrator permission required.", ephemeral=True)
            return False
        return True

    @discord.ui.select(row=0, placeholder="Edit Message Templates...", options=[
        discord.SelectOption(label="Channel Message", value="channel_msg", emoji="💬"),
        discord.SelectOption(label="DM Message", value="dm_msg", emoji="✉️"),
        discord.SelectOption(label="Toggle DM Welcome", value="toggle_dm", emoji="🔔"),
    ])
    async def select_menu(self, interaction: discord.Interaction, select: discord.ui.Select):
        val = select.values[0]
        if val == "toggle_dm":
            current = self.bot.config.get(self.guild.id, "dm_enabled", True)
            await self.bot.config.set(self.guild.id, "dm_enabled", not current)
            await interaction.response.send_message(f"DM Welcome {'Disabled' if current else 'Enabled'}.", ephemeral=True)
        else:
            await interaction.response.send_modal(MessageModal(self.bot, self.guild, val))

    @discord.ui.select(row=1, cls=discord.ui.ChannelSelect, placeholder="Set the welcome channel...", channel_types=[discord.ChannelType.text])
    async def channel_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        await self.bot.config.set(self.guild.id, "welcome_channel", select.values[0].id)
        await interaction.response.send_message(f"Welcome channel set to {select.values[0].mention}.", ephemeral=True)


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
        embed = discord.Embed(title="Welcome System", color=0x5865F2)
        embed.add_field(name="Channel", value=channel.mention if channel else "Not set", inline=True)
        embed.add_field(name="DM Welcome", value="Enabled" if dm_enabled else "Disabled", inline=True)
        embed.add_field(name="Autorole", value=auto_role.mention if auto_role else "Not set", inline=True)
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
                    await member.add_roles(role, reason="Autorole")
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

    @commands.hybrid_command(name="prefix", description="Change the bot command prefix for this server")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def prefix(self, ctx: commands.Context, prefix: str):
        if len(prefix) > 5:
            return await _reply(ctx, "Max 5 characters.", ephemeral=True)
        await self.bot.config.set(ctx.guild.id, "prefix", prefix)
        await _reply(ctx, f"Prefix updated to {prefix}.")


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
            return await _reply(ctx, "Role too high.", ephemeral=True)
        await self.bot.config.set(ctx.guild.id, "autorole", role.id)
        await _reply(ctx, f"Autorole set to {role.mention}.")

    @commands.hybrid_command(name="addrole", description="Add a role to a user")
    @commands.guild_only()
    @commands.has_permissions(manage_roles=True)
    @app_commands.default_permissions(manage_roles=True)
    async def addrole(self, ctx: commands.Context, user: discord.Member, role: discord.Role):
        if not self._can_manage(ctx, role):
            return await _reply(ctx, "Role too high.", ephemeral=True)
        if role in user.roles:
            return await _reply(ctx, f"{user.mention} already has {role.mention}.", ephemeral=True)
        try:
            await user.add_roles(role, reason=f"Added by {ctx.author}")
            await _reply(ctx, f"Added {role.mention} to {user.mention}.")
        except Exception:
            await _reply(ctx, "Failed to add role.", ephemeral=True)

    @commands.hybrid_command(name="removedrole", description="Remove a role from a user")
    @commands.guild_only()
    @commands.has_permissions(manage_roles=True)
    @app_commands.default_permissions(manage_roles=True)
    async def removedrole(self, ctx: commands.Context, user: discord.Member, role: discord.Role):
        if not self._can_manage(ctx, role):
            return await _reply(ctx, "Role too high.", ephemeral=True)
        if role not in user.roles:
            return await _reply(ctx, f"{user.mention} does not have {role.mention}.", ephemeral=True)
        try:
            await user.remove_roles(role, reason=f"Removed by {ctx.author}")
            await _reply(ctx, f"Removed {role.mention} from {user.mention}.")
        except Exception:
            await _reply(ctx, "Failed to remove role.", ephemeral=True)


class GiveawayCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        if not self.check_giveaways_task.is_running():
            self.check_giveaways_task.start()

    def cog_unload(self):
        self.check_giveaways_task.cancel()

    def format_time(self, dt: datetime.datetime) -> str:
        return f"{dt.hour}:{dt.minute:02d}/{dt.day}/{dt.month}/{dt.year}"

    @tasks.loop(minutes=1.0)
    async def check_giveaways_task(self):
        await self.bot.wait_until_ready()
        now = datetime.datetime.now(datetime.timezone.utc)
        changed = False
        for guild_id, data in list(self.bot.config.data.items()):
            if not isinstance(data, dict):
                continue
            giveaways = data.get("giveaways", [])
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
                    changed = True
        if changed:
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
            embed = discord.Embed(description="Giveaway ended. No valid participants.", color=0xED4245)
            await msg.edit(embed=embed)
            return
        users = [u async for u in reaction.users() if not u.bot]
        if not users:
            embed = discord.Embed(description="Giveaway ended. No valid participants.", color=0xED4245)
            await msg.edit(embed=embed)
            return
        winner = random.choice(users)
        dm_msg = gw.get("dm_message") or f"You won in {guild.name} for {gw['prize']}. Contact staff to claim."
        try:
            await winner.send(dm_msg)
        except discord.Forbidden:
            pass
        embed = discord.Embed(
            title="Giveaway Ended",
            description=f"Prize: {gw['prize']}\nWinner: {winner.mention}\nHosted by: {guild.me.mention}",
            color=0x57F287,
        )
        embed.set_footer(text="Ended at " + self.format_time(datetime.datetime.now(datetime.timezone.utc)))
        await msg.edit(embed=embed)

    @commands.hybrid_command(name="giveaway", description="Start a giveaway")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(prize="The prize", duration="10m, 2h, 1d", dm_message="Optional DM message")
    async def giveaway_cmd(self, ctx: commands.Context, prize: str, duration: str, dm_message: str = None):
        td = parse_duration(duration)
        if not td:
            return await _reply(ctx, "Invalid duration. Use 10m, 2h, 1d.", ephemeral=True)
        end_dt = datetime.datetime.now(datetime.timezone.utc) + td
        end_str = self.format_time(end_dt)
        embed = discord.Embed(
            title="Giveaway",
            description=f"Prize: {prize}\nEnds: {end_str}\nReact with 🎉 to enter.",
            color=0x5865F2,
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
            "ended": False,
        }
        guild_data = self.bot.config.data.get(str(ctx.guild.id), {})
        guild_data.setdefault("giveaways", []).append(gw_data)
        self.bot.config.data[str(ctx.guild.id)] = guild_data
        await self.bot.config.save()
        await _reply(ctx, "Giveaway started.", ephemeral=True)


TICKET_STYLE_MAP = {
    "primary": discord.ButtonStyle.primary,
    "secondary": discord.ButtonStyle.secondary,
    "success": discord.ButtonStyle.success,
    "danger": discord.ButtonStyle.danger,
}
DEFAULT_TICKET_NAME_FORMAT = "{ticket-topic}-{userdiscord}"


def default_ticket_categories() -> list[dict]:
    return [
        {"id": "technical", "label": "Technical Issue", "emoji": "🛠️", "desc": "bugs, errors or something not working", "style": "primary"},
        {"id": "report", "label": "Report a User", "emoji": "🚨", "desc": "rule breakers or abuse", "style": "danger"},
        {"id": "billing", "label": "Billing or Purchase", "emoji": "💰", "desc": "payments, orders and refunds", "style": "success"},
        {"id": "partnership", "label": "Partnership", "emoji": "🤝", "desc": "partner with us", "style": "primary"},
        {"id": "other", "label": "Other", "emoji": "❓", "desc": "anything else", "style": "secondary"},
    ]


def get_guild_ticket_categories(bot: commands.Bot, guild_id: int) -> list[dict]:
    cats = bot.config.get(guild_id, "ticket_categories")
    if not isinstance(cats, list) or not cats:
        return default_ticket_categories()
    cleaned = []
    for item in cats:
        if not isinstance(item, dict):
            continue
        cid = _slugify_ticket_id(str(item.get("id") or item.get("label", "category")))
        cleaned.append({
            "id": cid,
            "label": str(item.get("label") or cid.title())[:80],
            "emoji": str(item.get("emoji") or "🎫")[:16],
            "desc": str(item.get("desc") or "")[:100],
            "style": item.get("style") if item.get("style") in TICKET_STYLE_MAP else "primary",
        })
    return cleaned or default_ticket_categories()


def get_ticket_name_format(bot: commands.Bot, guild_id: int) -> str:
    fmt = bot.config.get(guild_id, "ticket_name_format", DEFAULT_TICKET_NAME_FORMAT)
    return fmt.strip() if isinstance(fmt, str) and fmt.strip() else DEFAULT_TICKET_NAME_FORMAT


def format_ticket_channel_name(bot: commands.Bot, guild_id: int, topic_id: str, user: discord.abc.User, counter: int) -> str:
    fmt = get_ticket_name_format(bot, guild_id)
    topic_part = _sanitize_channel_part(topic_id, 24)
    user_part = _sanitize_channel_part(getattr(user, "name", None) or str(user), 32)
    raw = fmt.replace("{ticket-topic}", topic_part).replace("{userdiscord}", user_part).replace("{counter}", str(counter))
    raw = _sanitize_channel_part(raw, 95)
    return raw or f"{topic_part}-{user_part}"


def build_ticket_panel_embed(bot: commands.Bot, guild: discord.Guild) -> discord.Embed:
    cats = get_guild_ticket_categories(bot, guild.id)
    title = bot.config.get(guild.id, "ticket_panel_title", "Support Center")
    intro = bot.config.get(
        guild.id,
        "ticket_panel_desc",
        "Need help? Click the button that matches your problem and a private ticket will be created for you.",
    )
    footer = bot.config.get(guild.id, "ticket_panel_footer", "Our staff team will be with you shortly.")
    lines = []
    for c in cats:
        emoji = c.get("emoji") or ""
        label = c.get("label") or "Support"
        desc = c.get("desc") or ""
        lines.append(f"{emoji} {label} — {desc}".strip() if desc else f"{emoji} {label}".strip())
    body = f"{intro}\n\n" + "\n".join(lines) + f"\n\n{footer}"
    embed = discord.Embed(title=f"🎫 {title}", description=body[:4000], color=0x5865F2)
    embed.set_footer(text=guild.name)
    return embed


def build_ticket_control_embed(guild: discord.Guild, meta: dict) -> discord.Embed:
    number = meta.get("number", 0)
    user_id = meta.get("user_id")
    topic_label = meta.get("topic_label", "Other")
    claimed_by = meta.get("claimed_by")
    embed = discord.Embed(
        title=f"📥 Ticket {number}",
        description=f"Thanks for contacting support, <@{user_id}>. Please describe your issue in detail and staff will be with you shortly.",
        color=0x2ECC71,
    )
    embed.add_field(name="👤 User", value=f"<@{user_id}>", inline=True)
    embed.add_field(name="🏷️ Topic", value=topic_label, inline=True)
    if claimed_by:
        embed.add_field(name="🙋 Claimed By", value=f"<@{claimed_by}>", inline=True)
    embed.add_field(name="ℹ️ Information", value="Staff can claim this ticket with the buttons below. Issue solved? Click Close Ticket.", inline=False)
    return embed


def build_staff_alert_embed(guild: discord.Guild, meta: dict, claimed: bool = False, reminder: bool = False, closed: bool = False) -> discord.Embed:
    number = meta.get("number", 0)
    user_id = meta.get("user_id")
    topic_label = meta.get("topic_label", "Other")
    ch_id = meta.get("channel_id")
    claimed_by = meta.get("claimed_by")
    if closed:
        embed = discord.Embed(title=f"🔒 Ticket {number} Closed", description=f"Ticket <#{ch_id}> was closed by <@{meta.get('closed_by')}>.", color=0xED4245)
    elif claimed and claimed_by:
        embed = discord.Embed(title=f"🙋 Ticket {number} Claimed", description=f"<@{claimed_by}> claimed ticket <#{ch_id}>.", color=0x5865F2)
    elif reminder:
        embed = discord.Embed(title=f"⏰ Unclaimed Ticket Reminder — {number}", description=f"Ticket <#{ch_id}> is still unclaimed. Please claim it to assist <@{user_id}>.", color=0xFEE75C)
    else:
        embed = discord.Embed(title=f"🚨 New Unclaimed Ticket {number}", description=f"A new ticket needs staff: <#{ch_id}>.", color=0xED4245)
    embed.add_field(name="👤 Opened By", value=f"<@{user_id}>", inline=True)
    embed.add_field(name="🏷️ Topic", value=topic_label, inline=True)
    embed.add_field(name="📂 Channel", value=f"<#{ch_id}>", inline=True)
    if claimed_by and not closed:
        embed.add_field(name="🙋 Claimed By", value=f"<@{claimed_by}>", inline=True)
    embed.timestamp = discord.utils.utcnow()
    return embed


class TicketPanelView(discord.ui.View):
    def __init__(self, bot: commands.Bot, guild_id: int, categories: list[dict]):
        super().__init__(timeout=None)
        self.bot = bot
        self.guild_id = guild_id
        for idx, c in enumerate(categories[:25]):
            style = TICKET_STYLE_MAP.get(c.get("style", "primary"), discord.ButtonStyle.primary)
            btn = discord.ui.Button(
                label=(c.get("label") or "Ticket")[:80],
                emoji=c.get("emoji") or None,
                style=style,
                custom_id=f"ticket_panel:{guild_id}:btn:{c.get('id', idx)}"[:100],
                row=idx // 5,
            )
            btn.callback = self._make_btn_callback(c.get("id", "other"))
            self.add_item(btn)

    def _make_btn_callback(self, cat_id: str):
        async def _cb(interaction: discord.Interaction):
            cog = interaction.client.get_cog("TicketCog")
            if not cog:
                return await interaction.response.send_message("Ticket system unavailable.", ephemeral=True)
            await cog.open_ticket(interaction, cat_id)
        return _cb


class TicketControlView(discord.ui.View):
    def __init__(self, bot: commands.Bot):
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="Claim", style=discord.ButtonStyle.primary, emoji="🙋", custom_id="ticket_ctrl:claim", row=0)
    async def claim(self, interaction: discord.Interaction, button: discord.ui.Button):
        cog = interaction.client.get_cog("TicketCog")
        if not cog:
            return
        if not _member_is_staff(self.bot, interaction.user, interaction.guild.id):
            return await interaction.response.send_message("Only ticket staff can claim.", ephemeral=True)
        async with cog.get_ticket_lock(interaction.guild.id, interaction.channel.id):
            meta_all = dict(self.bot.config.get(interaction.guild.id, "ticket_meta") or {})
            ch_key = str(interaction.channel.id)
            meta = meta_all.get(ch_key)
            if not meta:
                return await interaction.response.send_message("Ticket record not found.", ephemeral=True)
            if meta.get("status") == "closed":
                return await interaction.response.send_message("This ticket is already closed.", ephemeral=True)
            if meta.get("claimed_by") == interaction.user.id:
                return await interaction.response.send_message("You already claimed this ticket.", ephemeral=True)
            if meta.get("claimed_by"):
                prev = interaction.guild.get_member(int(meta["claimed_by"]))
                return await interaction.response.send_message(f"Already claimed by {prev.mention if prev else meta['claimed_by']}.", ephemeral=True)
            meta["claimed_by"] = interaction.user.id
            meta["claimed_at"] = _now_iso()
            meta.setdefault("history", []).append({"action": "claim", "by": interaction.user.id, "at": _now_iso()})
            meta_all[ch_key] = meta
            await self.bot.config.set(interaction.guild.id, "ticket_meta", meta_all)
            embed = build_ticket_control_embed(interaction.guild, meta)
            await interaction.response.edit_message(embed=embed, view=self)
        await cog.sync_staff_alert(interaction.guild, meta, claimed=True)
        await cog.log_ticket_event(
            interaction.guild, "Ticket Claimed", 0x5865F2,
            [("Ticket", f"Ticket {meta.get('number', 0)} (<#{interaction.channel.id}>)"), ("Claimed By", f"{interaction.user.mention} ({interaction.user.id})"), ("Opened By", f"<@{meta['user_id']}>"), ("Topic", meta.get("topic_label", "Other"))],
            toggle_key="claim",
        )

    @discord.ui.button(label="Unclaim", style=discord.ButtonStyle.secondary, emoji="🔓", custom_id="ticket_ctrl:unclaim", row=0)
    async def unclaim(self, interaction: discord.Interaction, button: discord.ui.Button):
        cog = interaction.client.get_cog("TicketCog")
        if not cog:
            return
        async with cog.get_ticket_lock(interaction.guild.id, interaction.channel.id):
            meta_all = dict(self.bot.config.get(interaction.guild.id, "ticket_meta") or {})
            ch_key = str(interaction.channel.id)
            meta = meta_all.get(ch_key)
            if not meta:
                return await interaction.response.send_message("Ticket record not found.", ephemeral=True)
            prev_id = meta.get("claimed_by")
            if not prev_id:
                return await interaction.response.send_message("This ticket is not claimed.", ephemeral=True)
            if prev_id != interaction.user.id and not _member_is_staff(self.bot, interaction.user, interaction.guild.id):
                return await interaction.response.send_message("Only the claimer or staff can unclaim.", ephemeral=True)
            prev_member = interaction.guild.get_member(int(prev_id))
            meta["claimed_by"] = None
            meta["claimed_at"] = None
            meta.setdefault("history", []).append({"action": "unclaim", "by": interaction.user.id, "from": prev_id, "at": _now_iso()})
            meta_all[ch_key] = meta
            await self.bot.config.set(interaction.guild.id, "ticket_meta", meta_all)
            embed = build_ticket_control_embed(interaction.guild, meta)
            await interaction.response.edit_message(embed=embed, view=self)
        await cog.sync_staff_alert(interaction.guild, meta, claimed=False)
        await cog.log_ticket_event(
            interaction.guild, "Ticket Unclaimed", 0xFEE75C,
            [("Ticket", f"Ticket {meta.get('number', 0)} (<#{interaction.channel.id}>)"), ("Unclaimed By", f"{interaction.user.mention} ({interaction.user.id})"), ("Previous Claimer", f"{prev_member.mention if prev_member else prev_id}"), ("Opened By", f"<@{meta['user_id']}>")],
            toggle_key="unclaim",
        )

    @discord.ui.button(label="Close Ticket", style=discord.ButtonStyle.danger, emoji="🔒", custom_id="ticket_ctrl:close", row=0)
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        cog = interaction.client.get_cog("TicketCog")
        if not cog:
            return
        meta_all = dict(self.bot.config.get(interaction.guild.id, "ticket_meta") or {})
        ch_key = str(interaction.channel.id)
        meta = meta_all.get(ch_key)
        if not meta:
            return await interaction.response.send_message("Ticket record not found.", ephemeral=True)
        if meta.get("status") == "closed":
            return await interaction.response.send_message("Already closed.", ephemeral=True)
        if not _member_is_staff(self.bot, interaction.user, interaction.guild.id) and interaction.user.id != int(meta["user_id"]):
            return await interaction.response.send_message("Only staff or the ticket opener can close.", ephemeral=True)
        await interaction.response.defer()
        async with cog.get_ticket_lock(interaction.guild.id, interaction.channel.id):
            meta["status"] = "closed"
            meta["closed_by"] = interaction.user.id
            meta["closed_at"] = _now_iso()
            meta["closed_via_button"] = True
            meta.setdefault("history", []).append({"action": "close", "by": interaction.user.id, "at": _now_iso()})
            meta_all[ch_key] = meta
            await self.bot.config.set(interaction.guild.id, "ticket_meta", meta_all)
            open_users = dict(self.bot.config.get(interaction.guild.id, "ticket_open_users") or {})
            open_users.pop(str(meta["user_id"]), None)
            await self.bot.config.set(interaction.guild.id, "ticket_open_users", open_users)
        await cog.sync_staff_alert(interaction.guild, meta, closed=True)
        transcript = await cog.build_transcript(interaction.channel, meta.get("number", 0))
        fields = [
            ("Ticket", f"Ticket {meta.get('number', 0)} ({interaction.channel.name})"),
            ("Opened By", f"<@{meta['user_id']}>"),
            ("Topic", meta.get("topic_label", "Other")),
            ("Claimed By", f"<@{meta['claimed_by']}>" if meta.get("claimed_by") else "Unclaimed"),
            ("Closed By", f"{interaction.user.mention} ({interaction.user.id})"),
        ]
        hist_lines = []
        for item in meta.get("history", []):
            if item.get("action") in ("claim", "unclaim"):
                extra = f" from <@{item['from']}>" if item.get("from") else ""
                hist_lines.append(f"{item['action'].title()} by <@{item['by']}>{extra}")
        if hist_lines:
            fields.append(("Claim history", "\n".join(hist_lines[-10:])))
        await cog.log_ticket_event(interaction.guild, "Ticket Closed", 0xED4245, fields, file=transcript, toggle_key="close")
        try:
            await interaction.followup.send("Ticket closed. Deleting channel in 3 seconds.")
        except Exception:
            pass
        await asyncio.sleep(3)
        try:
            await interaction.channel.delete(reason=f"Ticket closed by {interaction.user}")
        except Exception:
            pass


class TicketCategoryModal(discord.ui.Modal):
    def __init__(self, bot: commands.Bot, guild: discord.Guild, existing=None, manager_view=None):
        self.bot = bot
        self.guild = guild
        self.existing = existing
        self.manager_view = manager_view
        super().__init__(title="Edit Ticket Category" if existing else "Add Custom Ticket Category")
        self.label_input = discord.ui.TextInput(label="Category Name or Button", placeholder="e.g. Technical Issue", default=(existing or {}).get("label", ""), max_length=80)
        self.emoji_input = discord.ui.TextInput(label="Emoji", placeholder="🛠️", default=(existing or {}).get("emoji", "🎫"), required=False, max_length=16)
        self.desc_input = discord.ui.TextInput(label="Short Description", placeholder="describe the ticket type", default=(existing or {}).get("desc", ""), required=False, max_length=100)
        self.id_input = discord.ui.TextInput(label="Topic Slug", placeholder="e.g. technical", default=(existing or {}).get("id", ""), required=False, max_length=24)
        self.style_input = discord.ui.TextInput(label="Button Style", placeholder="primary, secondary, success, danger", default=(existing or {}).get("style", "primary"), required=False, max_length=16)
        for item in [self.label_input, self.emoji_input, self.desc_input, self.id_input, self.style_input]:
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        cats = get_guild_ticket_categories(self.bot, self.guild.id)
        label = self.label_input.value.strip()
        if not label:
            return await interaction.response.send_message("Category label is required.", ephemeral=True)
        emoji = (self.emoji_input.value or "🎫").strip() or "🎫"
        desc = (self.desc_input.value or "").strip()
        style_raw = (self.style_input.value or "primary").strip().lower()
        if style_raw not in TICKET_STYLE_MAP:
            style_raw = "primary"
        existing_id = (self.existing or {}).get("id")
        cid = _slugify_ticket_id(self.id_input.value.strip()) if (self.id_input.value or "").strip() else existing_id or _slugify_ticket_id(label)
        if not existing_id:
            while any(c["id"] == cid for c in cats):
                cid = f"{cid[:18]}-{random.randint(10, 99)}"
        new_entry = {"id": cid, "label": label[:80], "emoji": emoji[:16], "desc": desc[:100], "style": style_raw}
        if existing_id:
            for i, c in enumerate(cats):
                if c["id"] == existing_id:
                    cats[i] = new_entry
                    break
        else:
            if len(cats) >= 25:
                return await interaction.response.send_message("Max 25 ticket categories reached.", ephemeral=True)
            cats.append(new_entry)
        await self.bot.config.set(self.guild.id, "ticket_categories", cats)
        cog = self.bot.get_cog("TicketCog")
        if cog:
            await cog.sync_panel(self.guild)
        if self.manager_view:
            await self.manager_view.refresh(interaction)
        else:
            await interaction.response.send_message(f"Saved category {label} ({cid}).", ephemeral=True)


class TicketPanelTextModal(discord.ui.Modal, title="Edit Ticket Panel Text"):
    def __init__(self, bot: commands.Bot, guild: discord.Guild):
        self.bot = bot
        self.guild = guild
        super().__init__()
        self.title_input = discord.ui.TextInput(label="Panel Title", default=bot.config.get(guild.id, "ticket_panel_title", "Support Center"), max_length=100)
        self.intro_input = discord.ui.TextInput(label="Intro Text", style=discord.TextStyle.paragraph, default=bot.config.get(guild.id, "ticket_panel_desc", "Need help? Click the button that matches your problem and a private ticket will be created for you."), max_length=500)
        self.footer_input = discord.ui.TextInput(label="Footer Text", style=discord.TextStyle.paragraph, default=bot.config.get(guild.id, "ticket_panel_footer", "Our staff team will be with you shortly."), max_length=300)
        for item in [self.title_input, self.intro_input, self.footer_input]:
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        await self.bot.config.set(self.guild.id, "ticket_panel_title", self.title_input.value.strip() or "Support Center")
        await self.bot.config.set(self.guild.id, "ticket_panel_desc", self.intro_input.value.strip())
        await self.bot.config.set(self.guild.id, "ticket_panel_footer", self.footer_input.value.strip())
        cog = self.bot.get_cog("TicketCog")
        if cog:
            await cog.sync_panel(self.guild)
        await interaction.response.send_message("Ticket panel text updated.", ephemeral=True)


class TicketNamingModal(discord.ui.Modal, title="Ticket Topic and Channel Naming"):
    def __init__(self, bot: commands.Bot, guild: discord.Guild):
        self.bot = bot
        self.guild = guild
        super().__init__()
        self.topic_input = discord.ui.TextInput(label="Default Ticket Topic", placeholder="support", default=bot.config.get(guild.id, "default_ticket_topic", "support"), max_length=24)
        self.format_input = discord.ui.TextInput(label="Channel Name Format", placeholder="{ticket-topic}-{userdiscord}", default=get_ticket_name_format(bot, guild.id), max_length=80)
        self.add_item(self.topic_input)
        self.add_item(self.format_input)

    async def on_submit(self, interaction: discord.Interaction):
        topic = _sanitize_channel_part(self.topic_input.value or "support", 24)
        fmt = (self.format_input.value or DEFAULT_TICKET_NAME_FORMAT).strip() or DEFAULT_TICKET_NAME_FORMAT
        if "{ticket-topic}" not in fmt:
            fmt = "{ticket-topic}-" + fmt
        if "{userdiscord}" not in fmt:
            fmt = fmt + "-{userdiscord}"
        await self.bot.config.set(self.guild.id, "default_ticket_topic", topic)
        await self.bot.config.set(self.guild.id, "ticket_name_format", fmt)
        await interaction.response.send_message(f"Saved. Topic: {topic}. Format: {fmt}.", ephemeral=True)


class TicketRemindModal(discord.ui.Modal, title="Unclaimed Ticket Reminder"):
    def __init__(self, bot: commands.Bot, guild: discord.Guild):
        self.bot = bot
        self.guild = guild
        super().__init__()
        self.minutes_input = discord.ui.TextInput(label="Remind After Minutes", placeholder="3", default=str(bot.config.get(guild.id, "ticket_unclaimed_minutes", 3)), max_length=4)
        self.add_item(self.minutes_input)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            mins = max(1, min(60, int(self.minutes_input.value.strip())))
        except ValueError:
            return await interaction.response.send_message("Enter a number between 1 and 60.", ephemeral=True)
        await self.bot.config.set(self.guild.id, "ticket_unclaimed_minutes", mins)
        await interaction.response.send_message(f"Reminder delay set to {mins} minutes.", ephemeral=True)


class TicketCategoryManagerView(discord.ui.View):
    def __init__(self, bot: commands.Bot, guild: discord.Guild):
        super().__init__(timeout=600)
        self.bot = bot
        self.guild = guild
        self.selected_id = None
        self._build_select()

    def _build_select(self):
        self.select_menu.options = [
            discord.SelectOption(
                label=(c.get("label") or c.get("id"))[:100],
                value=c["id"][:100],
                description=(c.get("desc") or "No description")[:100],
                emoji=c.get("emoji") or None,
            )
            for c in get_guild_ticket_categories(self.bot, self.guild.id)[:25]
        ]

    @discord.ui.select(row=0, placeholder="Select a ticket category to manage...")
    async def select_menu(self, interaction: discord.Interaction, select: discord.ui.Select):
        self.selected_id = select.values[0]
        await interaction.response.send_message(f"Selected {self.selected_id}. Use Edit Selected, Delete Selected, or Add Category.", ephemeral=True)

    @discord.ui.button(label="Add Category", style=discord.ButtonStyle.success, emoji="➕", row=1)
    async def add_category(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(TicketCategoryModal(self.bot, self.guild, existing=None, manager_view=self))

    @discord.ui.button(label="Edit Selected", style=discord.ButtonStyle.primary, emoji="✏️", row=1)
    async def edit_category(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.selected_id:
            return await interaction.response.send_message("Select a category from the dropdown first.", ephemeral=True)
        cats = get_guild_ticket_categories(self.bot, self.guild.id)
        target = next((c for c in cats if c["id"] == self.selected_id), None)
        if not target:
            return await interaction.response.send_message("Category not found.", ephemeral=True)
        await interaction.response.send_modal(TicketCategoryModal(self.bot, self.guild, existing=target, manager_view=self))

    @discord.ui.button(label="Delete Selected", style=discord.ButtonStyle.danger, emoji="🗑️", row=1)
    async def delete_category(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.selected_id:
            return await interaction.response.send_message("Select a category from the dropdown first.", ephemeral=True)
        cats = get_guild_ticket_categories(self.bot, self.guild.id)
        if len(cats) <= 1:
            return await interaction.response.send_message("Must keep at least one ticket category.", ephemeral=True)
        removed_id = self.selected_id
        new_cats = [c for c in cats if c["id"] != removed_id]
        await self.bot.config.set(self.guild.id, "ticket_categories", new_cats)
        self.selected_id = None
        cog = self.bot.get_cog("TicketCog")
        if cog:
            await cog.sync_panel(self.guild)
        await self.refresh(interaction, message=f"Deleted category {removed_id}.")

    @discord.ui.button(label="Reset Defaults", style=discord.ButtonStyle.secondary, emoji="♻️", row=2)
    async def reset_defaults(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.bot.config.set(self.guild.id, "ticket_categories", default_ticket_categories())
        self.selected_id = None
        cog = self.bot.get_cog("TicketCog")
        if cog:
            await cog.sync_panel(self.guild)
        await self.refresh(interaction, message="Ticket categories reset to defaults.")

    @discord.ui.button(label="Sync Panel", style=discord.ButtonStyle.primary, emoji="📤", row=2)
    async def sync_panel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        cog = self.bot.get_cog("TicketCog")
        if not cog:
            return await interaction.response.send_message("Ticket system unavailable.", ephemeral=True)
        ok = await cog.sync_panel(self.guild)
        await interaction.response.send_message("Panel updated." if ok else "No panel found yet. Run /ticket-panel first.", ephemeral=True)

    async def refresh(self, interaction: discord.Interaction, message=None):
        self._build_select()
        embed = self.build_embed()
        if interaction.response.is_done():
            try:
                await interaction.followup.edit_message(interaction.message.id, embed=embed, view=self)
            except Exception:
                pass
            if message:
                await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.edit_message(embed=embed, view=self)

    def build_embed(self) -> discord.Embed:
        cats = get_guild_ticket_categories(self.bot, self.guild.id)
        lines = [f"{c.get('emoji','🎫')} {c.get('label','')} ({c.get('id')}) [{c.get('style')}] — {c.get('desc','')}" for c in cats]
        embed = discord.Embed(title="Ticket Categories", description="\n".join(lines)[:4000] if lines else "No categories", color=0x5865F2)
        embed.set_footer(text=f"Format: {get_ticket_name_format(self.bot, self.guild.id)}")
        return embed


class TicketSetupView(discord.ui.View):
    def __init__(self, bot: commands.Bot, guild: discord.Guild):
        super().__init__(timeout=600)
        self.bot = bot
        self.guild = guild

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message("Manage Server permission required.", ephemeral=True)
            return False
        return True

    @discord.ui.select(cls=discord.ui.ChannelSelect, placeholder="Select Ticket Creation Category", channel_types=[discord.ChannelType.category], row=0)
    async def cat_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        ch = select.values[0]
        await self.bot.config.set(self.guild.id, "ticket_category_id", ch.id)
        await interaction.response.send_message(f"Ticket creation category set to {ch.name}.", ephemeral=True)

    @discord.ui.select(cls=discord.ui.ChannelSelect, placeholder="Select Ticket Log Channel", channel_types=[discord.ChannelType.text], row=1)
    async def log_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        ch = select.values[0]
        await self.bot.config.set(self.guild.id, "ticket_log_channel_id", ch.id)
        await interaction.response.send_message(f"Ticket log channel set to {ch.mention}.", ephemeral=True)

    @discord.ui.select(cls=discord.ui.ChannelSelect, placeholder="Select Panel Channel", channel_types=[discord.ChannelType.text], row=2)
    async def panel_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        ch = select.values[0]
        await self.bot.config.set(self.guild.id, "ticket_panel_channel_id", ch.id)
        await interaction.response.send_message(f"Panel channel set to {ch.mention}.", ephemeral=True)

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Select Ticket Staff Roles", min_values=0, max_values=25, row=3)
    async def role_select(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        role_ids = [r.id for r in select.values]
        await self.bot.config.set(self.guild.id, "ticket_staff_roles", role_ids)
        mentions = ", ".join(r.mention for r in select.values) if select.values else "None"
        await interaction.response.send_message(f"Staff roles updated: {mentions}", ephemeral=True)

    @discord.ui.button(label="Topic and Naming", style=discord.ButtonStyle.primary, emoji="🏷️", row=4)
    async def naming_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(TicketNamingModal(self.bot, self.guild))

    @discord.ui.button(label="Categories", style=discord.ButtonStyle.primary, emoji="⚙️", row=4)
    async def customize_cats(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = TicketCategoryManagerView(self.bot, self.guild)
        await interaction.response.send_message(embed=view.build_embed(), view=view, ephemeral=True)

    @discord.ui.button(label="Panel Text", style=discord.ButtonStyle.secondary, emoji="✏️", row=4)
    async def edit_panel_text(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(TicketPanelTextModal(self.bot, self.guild))

    @discord.ui.button(label="Send Panel", style=discord.ButtonStyle.success, emoji="📤", row=4)
    async def send_panel_now(self, interaction: discord.Interaction, button: discord.ui.Button):
        cog = interaction.client.get_cog("TicketCog")
        if not cog:
            return await interaction.response.send_message("Ticket system unavailable.", ephemeral=True)
        ch_id = self.bot.config.get(self.guild.id, "ticket_panel_channel_id")
        target = self.guild.get_channel(ch_id) if ch_id else interaction.channel
        if not target:
            return await interaction.response.send_message("Panel channel not found. Select one above.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        await cog.send_panel(self.guild, target)
        await interaction.followup.send(f"Ticket panel sent to {target.mention}.", ephemeral=True)

    @discord.ui.button(label="Staff Alerts", style=discord.ButtonStyle.primary, emoji="🚨", row=4)
    async def staff_alerts_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = TicketStaffView(self.bot, self.guild)
        await interaction.response.send_message(embed=view.build_embed(), view=view, ephemeral=True)

    def build_embed(self) -> discord.Embed:
        cat_id = self.bot.config.get(self.guild.id, "ticket_category_id")
        cat = self.guild.get_channel(cat_id) if cat_id else None
        log_id = self.bot.config.get(self.guild.id, "ticket_log_channel_id")
        log_ch = self.guild.get_channel(log_id) if log_id else None
        panel_id = self.bot.config.get(self.guild.id, "ticket_panel_channel_id")
        panel_ch = self.guild.get_channel(panel_id) if panel_id else None
        staff_id = self.bot.config.get(self.guild.id, "ticket_staff_channel_id")
        staff_ch = self.guild.get_channel(staff_id) if staff_id else None
        cmds_id = self.bot.config.get(self.guild.id, "staff_cmds_channel_id")
        cmds_ch = self.guild.get_channel(cmds_id) if cmds_id else None
        role_ids = [int(r) for r in (self.bot.config.get(self.guild.id, "ticket_staff_roles") or [])]
        roles = [self.guild.get_role(r) for r in role_ids]
        roles = [r.mention for r in roles if r]
        cats = get_guild_ticket_categories(self.bot, self.guild.id)
        topic = self.bot.config.get(self.guild.id, "default_ticket_topic", "support")
        name_fmt = get_ticket_name_format(self.bot, self.guild.id)
        embed = discord.Embed(title="Ticket System Setup", description="Choose existing channels and roles for tickets, logs, panel, and alerts.", color=0x5865F2)
        embed.add_field(name="Ticket Category", value=cat.mention if cat else "Not set", inline=True)
        embed.add_field(name="Ticket Log Channel", value=log_ch.mention if log_ch else "Not set", inline=True)
        embed.add_field(name="Panel Channel", value=panel_ch.mention if panel_ch else "Not set", inline=True)
        embed.add_field(name="Ticket Alerts", value=staff_ch.mention if staff_ch else "Not set", inline=True)
        embed.add_field(name="Staff Commands", value=cmds_ch.mention if cmds_ch else "Set with /staff-cmds", inline=True)
        embed.add_field(name="Ticket Topic", value=topic, inline=True)
        embed.add_field(name="Channel Naming", value=name_fmt, inline=True)
        embed.add_field(name="Staff Roles", value=", ".join(roles) if roles else "None configured", inline=False)
        embed.add_field(name="Categories", value=f"{len(cats)} configured", inline=False)
        return embed


class TicketRolesView(discord.ui.View):
    def __init__(self, bot: commands.Bot, guild: discord.Guild):
        super().__init__(timeout=300)
        self.bot = bot
        self.guild = guild

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Select roles that can view, write, and claim tickets", min_values=0, max_values=25, row=0)
    async def role_select(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        role_ids = [r.id for r in select.values]
        await self.bot.config.set(self.guild.id, "ticket_staff_roles", role_ids)
        mentions = ", ".join(r.mention for r in select.values) if select.values else "None"
        await interaction.response.edit_message(embed=self.build_embed(), view=self)
        await interaction.followup.send(f"Ticket roles saved: {mentions}", ephemeral=True)

    @discord.ui.button(label="Clear Roles", style=discord.ButtonStyle.danger, emoji="🧹", row=1)
    async def clear_roles(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.bot.config.set(self.guild.id, "ticket_staff_roles", [])
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    def build_embed(self) -> discord.Embed:
        role_ids = [int(r) for r in (self.bot.config.get(self.guild.id, "ticket_staff_roles") or [])]
        roles = [self.guild.get_role(r) for r in role_ids]
        roles = [r.mention for r in roles if r]
        embed = discord.Embed(title="Ticket Roles", description="Roles with access to ticket channels.", color=0x5865F2)
        embed.add_field(name="Current Roles", value=", ".join(roles) if roles else "None configured", inline=False)
        return embed


class TicketLogView(discord.ui.View):
    def __init__(self, bot: commands.Bot, guild: discord.Guild):
        super().__init__(timeout=300)
        self.bot = bot
        self.guild = guild

    @discord.ui.select(cls=discord.ui.ChannelSelect, placeholder="Select Ticket Log Channel", channel_types=[discord.ChannelType.text], row=0)
    async def log_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        ch = select.values[0]
        await self.bot.config.set(self.guild.id, "ticket_log_channel_id", ch.id)
        await interaction.response.edit_message(embed=self.build_embed(), view=self)
        await interaction.followup.send(f"Ticket logs set to {ch.mention}.", ephemeral=True)

    @discord.ui.select(row=1, placeholder="Toggle Ticket Log Events...", min_values=0, max_values=6, options=[
        discord.SelectOption(label="Opened", value="open", emoji="📥"),
        discord.SelectOption(label="Claimed", value="claim", emoji="🙋"),
        discord.SelectOption(label="Unclaimed", value="unclaim", emoji="🔓"),
        discord.SelectOption(label="Closed", value="close", emoji="🔒"),
        discord.SelectOption(label="Deleted (Audit)", value="delete", emoji="🗑️"),
        discord.SelectOption(label="Transcript Attach", value="transcript", emoji="📄"),
    ])
    async def toggles(self, interaction: discord.Interaction, select: discord.ui.Select):
        keys = ["open", "claim", "unclaim", "close", "delete", "transcript"]
        current = dict(self.bot.config.get(self.guild.id, "ticket_log_toggles") or {k: True for k in keys})
        for k in keys:
            current[k] = k in select.values
        await self.bot.config.set(self.guild.id, "ticket_log_toggles", current)
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    def build_embed(self) -> discord.Embed:
        log_id = self.bot.config.get(self.guild.id, "ticket_log_channel_id")
        log_ch = self.guild.get_channel(log_id) if log_id else None
        toggles = self.bot.config.get(self.guild.id, "ticket_log_toggles") or {"open": True, "claim": True, "unclaim": True, "close": True, "delete": True, "transcript": True}
        active = [k.title() for k, v in toggles.items() if v]
        embed = discord.Embed(title="Ticket Logs", description="Tracks claims, unclaims, closes, and channel deletions.", color=0x5865F2)
        embed.add_field(name="Log Channel", value=log_ch.mention if log_ch else "Not set", inline=False)
        embed.add_field(name="Active Events", value=", ".join(active) if active else "None", inline=False)
        return embed


class TicketStaffView(discord.ui.View):
    def __init__(self, bot: commands.Bot, guild: discord.Guild):
        super().__init__(timeout=300)
        self.bot = bot
        self.guild = guild

    @discord.ui.select(cls=discord.ui.ChannelSelect, placeholder="Select Ticket Alerts Channel", channel_types=[discord.ChannelType.text], row=0)
    async def staff_ch_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        ch = select.values[0]
        await self.bot.config.set(self.guild.id, "ticket_staff_channel_id", ch.id)
        await interaction.response.edit_message(embed=self.build_embed(), view=self)
        await interaction.followup.send(f"Ticket alerts will go to {ch.mention}.", ephemeral=True)

    @discord.ui.button(label="Reminder Delay", style=discord.ButtonStyle.primary, emoji="⏰", row=1)
    async def remind_delay(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(TicketRemindModal(self.bot, self.guild))

    @discord.ui.button(label="Toggle Reminders", style=discord.ButtonStyle.secondary, emoji="🔔", row=1)
    async def toggle_reminders(self, interaction: discord.Interaction, button: discord.ui.Button):
        cur = bool(self.bot.config.get(self.guild.id, "ticket_remind_enabled", True))
        await self.bot.config.set(self.guild.id, "ticket_remind_enabled", not cur)
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="Toggle Open Ping", style=discord.ButtonStyle.secondary, emoji="📣", row=1)
    async def toggle_open_ping(self, interaction: discord.Interaction, button: discord.ui.Button):
        cur = bool(self.bot.config.get(self.guild.id, "ticket_alert_ping_roles", True))
        await self.bot.config.set(self.guild.id, "ticket_alert_ping_roles", not cur)
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    def build_embed(self) -> discord.Embed:
        staff_id = self.bot.config.get(self.guild.id, "ticket_staff_channel_id")
        staff_ch = self.guild.get_channel(int(staff_id)) if staff_id else None
        remind = bool(self.bot.config.get(self.guild.id, "ticket_remind_enabled", True))
        mins = int(self.bot.config.get(self.guild.id, "ticket_unclaimed_minutes", 3) or 3)
        ping = bool(self.bot.config.get(self.guild.id, "ticket_alert_ping_roles", True))
        role_ids = [int(r) for r in (self.bot.config.get(self.guild.id, "ticket_staff_roles") or [])]
        roles = [self.guild.get_role(r).mention for r in role_ids if self.guild.get_role(r)]
        embed = discord.Embed(title="Ticket Alerts", description="Choose the channel for unclaimed ticket pings and claim updates.", color=0x5865F2)
        embed.add_field(name="Ticket Alerts Channel", value=staff_ch.mention if staff_ch else "Not set", inline=True)
        embed.add_field(name="Reminder Loop", value="On" if remind else "Off", inline=True)
        embed.add_field(name="Remind After", value=f"{mins} min", inline=True)
        embed.add_field(name="Ping Staff Roles on Open", value="Yes" if ping else "No", inline=True)
        embed.add_field(name="Pinged Roles", value=", ".join(roles) if roles else "None", inline=False)
        embed.set_footer(text="For moderation command channel use /staff-cmds")
        return embed


class StaffCommandsView(discord.ui.View):
    def __init__(self, bot: commands.Bot, guild: discord.Guild):
        super().__init__(timeout=300)
        self.bot = bot
        self.guild = guild

    @discord.ui.select(cls=discord.ui.ChannelSelect, placeholder="Select Staff Commands Channel", channel_types=[discord.ChannelType.text], row=0)
    async def staff_cmds_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        ch = select.values[0]
        await self.bot.config.set(self.guild.id, "staff_cmds_channel_id", ch.id)
        await interaction.response.edit_message(embed=self.build_embed(), view=self)
        await interaction.followup.send(f"Staff moderation commands locked to {ch.mention}.", ephemeral=True)

    @discord.ui.select(cls=discord.ui.ChannelSelect, placeholder="Select Staff Commands Log Channel", channel_types=[discord.ChannelType.text], row=1)
    async def staff_cmds_log_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        ch = select.values[0]
        await self.bot.config.set(self.guild.id, "staff_cmds_log_channel_id", ch.id)
        await interaction.response.edit_message(embed=self.build_embed(), view=self)
        await interaction.followup.send(f"Staff command logs routed to {ch.mention}.", ephemeral=True)

    @discord.ui.button(label="Toggle Used Logs", style=discord.ButtonStyle.secondary, emoji="📝", row=2)
    async def toggle_used_logs(self, interaction: discord.Interaction, button: discord.ui.Button):
        cur = bool(self.bot.config.get(self.guild.id, "staff_cmds_log_used", True))
        await self.bot.config.set(self.guild.id, "staff_cmds_log_used", not cur)
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="Toggle Blocked Logs", style=discord.ButtonStyle.secondary, emoji="🚫", row=2)
    async def toggle_blocked_logs(self, interaction: discord.Interaction, button: discord.ui.Button):
        cur = bool(self.bot.config.get(self.guild.id, "staff_cmds_log_denied", True))
        await self.bot.config.set(self.guild.id, "staff_cmds_log_denied", not cur)
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="Clear Channel", style=discord.ButtonStyle.danger, emoji="🧹", row=2)
    async def clear_channel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.bot.config.set(self.guild.id, "staff_cmds_channel_id", None)
        await interaction.response.edit_message(embed=self.build_embed(), view=self)
        await interaction.followup.send("Staff commands channel cleared.", ephemeral=True)

    def build_embed(self) -> discord.Embed:
        cmds_id = self.bot.config.get(self.guild.id, "staff_cmds_channel_id")
        cmds_ch = self.guild.get_channel(int(cmds_id)) if cmds_id else None
        log_id = self.bot.config.get(self.guild.id, "staff_cmds_log_channel_id")
        log_ch = self.guild.get_channel(int(log_id)) if log_id else None
        used = bool(self.bot.config.get(self.guild.id, "staff_cmds_log_used", True))
        denied = bool(self.bot.config.get(self.guild.id, "staff_cmds_log_denied", True))
        role_ids = [int(r) for r in (self.bot.config.get(self.guild.id, "ticket_staff_roles") or [])]
        roles = [self.guild.get_role(r).mention for r in role_ids if self.guild.get_role(r)]
        embed = discord.Embed(title="Staff Commands and Command Logs", description="Select the channel where moderation commands are allowed and the channel where command usage or blocked attempts are logged.", color=0x5865F2)
        embed.add_field(name="Staff Commands Channel", value=cmds_ch.mention if cmds_ch else "Not set", inline=True)
        embed.add_field(name="Command Log Channel", value=log_ch.mention if log_ch else "Not set", inline=True)
        embed.add_field(name="Used Logs", value="On" if used else "Off", inline=True)
        embed.add_field(name="Blocked Logs", value="On" if denied else "Off", inline=True)
        embed.add_field(name="Locked Commands", value="/ban /kick /timeout /warning /clear", inline=False)
        embed.add_field(name="Staff Roles", value=", ".join(roles) if roles else "None configured", inline=False)
        return embed


class TicketCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._guild_locks: dict[int, asyncio.Lock] = {}
        self._user_locks: dict[tuple[int, int], asyncio.Lock] = {}
        self._ticket_locks: dict[tuple[int, int], asyncio.Lock] = {}
        self._log_sems: dict[int, asyncio.Semaphore] = {}
        self._cleanup_task: asyncio.Task | None = None
        self._unclaimed_loop_task: asyncio.Task | None = None

    async def cog_load(self):
        self._cleanup_task = asyncio.create_task(self._cleanup_loop())
        self._unclaimed_loop_task = asyncio.create_task(self._unclaimed_reminder_loop())

    def cog_unload(self):
        if self._cleanup_task:
            self._cleanup_task.cancel()
        if self._unclaimed_loop_task:
            self._unclaimed_loop_task.cancel()

    def get_guild_lock(self, guild_id: int) -> asyncio.Lock:
        lock = self._guild_locks.get(guild_id)
        if lock is None:
            lock = asyncio.Lock()
            self._guild_locks[guild_id] = lock
        return lock

    def get_user_lock(self, guild_id: int, user_id: int) -> asyncio.Lock:
        key = (guild_id, user_id)
        lock = self._user_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._user_locks[key] = lock
        return lock

    def get_ticket_lock(self, guild_id: int, channel_id: int) -> asyncio.Lock:
        key = (guild_id, channel_id)
        lock = self._ticket_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._ticket_locks[key] = lock
        return lock

    def get_log_sem(self, guild_id: int) -> asyncio.Semaphore:
        sem = self._log_sems.get(guild_id)
        if sem is None:
            sem = asyncio.Semaphore(5)
            self._log_sems[guild_id] = sem
        return sem

    async def _cleanup_loop(self):
        await self.bot.wait_until_ready()
        while not self.bot.is_closed():
            await asyncio.sleep(1800)
            try:
                cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=7)
                for gid_str, gdata in list(self.bot.config.data.items()):
                    if not isinstance(gdata, dict):
                        continue
                    meta_all = gdata.get("ticket_meta")
                    if not isinstance(meta_all, dict):
                        continue
                    changed = False
                    for ch_id, meta in list(meta_all.items()):
                        if meta.get("deleted_logged") or meta.get("status") == "closed":
                            ts_str = meta.get("closed_at") or meta.get("deleted_at") or meta.get("created_at")
                            if ts_str:
                                try:
                                    ts = datetime.datetime.fromisoformat(ts_str)
                                    if ts < cutoff:
                                        meta_all.pop(ch_id, None)
                                        changed = True
                                except Exception:
                                    pass
                    if changed:
                        gdata["ticket_meta"] = meta_all
                        await self.bot.config.set(gid_str, "ticket_meta", meta_all)
            except Exception:
                pass

    async def _unclaimed_reminder_loop(self):
        await self.bot.wait_until_ready()
        while not self.bot.is_closed():
            await asyncio.sleep(60)
            try:
                now = datetime.datetime.now(datetime.timezone.utc)
                for gid_str, gdata in list(self.bot.config.data.items()):
                    if not isinstance(gdata, dict):
                        continue
                    try:
                        guild = self.bot.get_guild(int(gid_str))
                    except ValueError:
                        continue
                    if not guild or not gdata.get("ticket_remind_enabled", True):
                        continue
                    staff_id = gdata.get("ticket_staff_channel_id")
                    if not staff_id:
                        continue
                    staff_ch = guild.get_channel(int(staff_id))
                    if not staff_ch:
                        continue
                    mins = int(gdata.get("ticket_unclaimed_minutes", 3) or 3)
                    meta_all = gdata.get("ticket_meta")
                    if not isinstance(meta_all, dict):
                        continue
                    for ch_key, meta in list(meta_all.items()):
                        if meta.get("status") != "open" or meta.get("claimed_by"):
                            continue
                        created_str = meta.get("created_at")
                        if not created_str:
                            continue
                        try:
                            created_dt = datetime.datetime.fromisoformat(created_str)
                        except Exception:
                            continue
                        if (now - created_dt).total_seconds() < mins * 60:
                            continue
                        last_alert = meta.get("last_unclaimed_alert_at")
                        if last_alert:
                            try:
                                if (now - datetime.datetime.fromisoformat(last_alert)).total_seconds() < max(300, mins * 120):
                                    continue
                            except Exception:
                                pass
                        ticket_ch = guild.get_channel(int(ch_key))
                        if not ticket_ch:
                            continue
                        role_ids = gdata.get("ticket_staff_roles") or []
                        mentions = []
                        if gdata.get("ticket_alert_ping_roles", True):
                            for rid in role_ids[:10]:
                                r = guild.get_role(int(rid))
                                if r:
                                    mentions.append(r.mention)
                        embed = build_staff_alert_embed(guild, meta, reminder=True)
                        content = " ".join(mentions) if mentions else None
                        try:
                            await staff_ch.send(content=content, embed=embed, allowed_mentions=discord.AllowedMentions(roles=True))
                            meta["last_unclaimed_alert_at"] = _now_iso()
                            meta_all[ch_key] = meta
                            gdata["ticket_meta"] = meta_all
                            await self.bot.config.set(gid_str, "ticket_meta", meta_all)
                        except Exception:
                            pass
            except Exception:
                pass

    def _log_toggles(self, guild_id: int) -> dict:
        defaults = {"open": True, "claim": True, "unclaim": True, "close": True, "delete": True, "transcript": True}
        saved = self.bot.config.get(guild_id, "ticket_log_toggles")
        if isinstance(saved, dict):
            defaults.update(saved)
        return defaults

    def _log_channel(self, guild: discord.Guild) -> discord.TextChannel | None:
        ch_id = self.bot.config.get(guild.id, "ticket_log_channel_id")
        if ch_id:
            ch = guild.get_channel(int(ch_id))
            if ch:
                return ch
        fallback_id = self.bot.config.get(guild.id, "log_channel")
        return guild.get_channel(int(fallback_id)) if fallback_id else None

    async def sync_staff_alert(self, guild: discord.Guild, meta: dict, claimed: bool = False, closed: bool = False):
        staff_id = self.bot.config.get(guild.id, "ticket_staff_channel_id")
        if not staff_id:
            return
        staff_ch = guild.get_channel(int(staff_id))
        msg_id = meta.get("staff_alert_message_id")
        if not staff_ch or not msg_id:
            return
        try:
            msg = await staff_ch.fetch_message(int(msg_id))
        except Exception:
            return
        if closed:
            embed = build_staff_alert_embed(guild, meta, closed=True)
            try:
                await msg.edit(embed=embed, view=None)
            except Exception:
                pass
            return
        embed = build_staff_alert_embed(guild, meta, claimed=claimed)
        try:
            await msg.edit(embed=embed)
        except Exception:
            pass

    async def log_ticket_event(self, guild: discord.Guild, title: str, color: int, fields: list[tuple[str, str]], file: discord.File | None = None, toggle_key: str | None = None):
        toggles = self._log_toggles(guild.id)
        if toggle_key and not toggles.get(toggle_key, True):
            return
        ch = self._log_channel(guild)
        if not ch:
            return
        embed = discord.Embed(title=title, color=color, timestamp=discord.utils.utcnow())
        for name, val in fields:
            sval = str(val)
            embed.add_field(name=name, value=sval[:1024] or "None", inline=len(sval) <= 60)
        sem = self.get_log_sem(guild.id)
        async with sem:
            try:
                if file and toggles.get("transcript", True):
                    await ch.send(embed=embed, file=file)
                else:
                    await ch.send(embed=embed)
            except Exception:
                pass

    async def build_transcript(self, channel: discord.TextChannel, ticket_number: int) -> discord.File:
        lines = [f"Ticket {ticket_number} Transcript", f"Channel: {channel.name} ({channel.id})", f"Exported: {_now_iso()}", "=" * 60]
        count = 0
        try:
            async for msg in channel.history(limit=1500, oldest_first=True):
                count += 1
                ts = msg.created_at.strftime("%Y-%m-%d %H:%M:%S UTC")
                content = (msg.content or "")[:2000]
                lines.append(f"[{ts}] {msg.author} ({msg.author.id}): {content}")
                for att in msg.attachments[:5]:
                    lines.append(f"  [Attachment] {att.url}")
                for emb in msg.embeds[:3]:
                    if emb.title or emb.description:
                        lines.append(f"  [Embed] {emb.title or ''} | {(emb.description or '')[:300]}")
            if count >= 1500:
                lines.append("[Transcript truncated at 1500 messages]")
        except Exception as err:
            lines.append(f"[Transcript error: {err}]")
        data = "\n".join(lines).encode("utf-8", errors="replace")
        return discord.File(io.BytesIO(data), filename=f"ticket-{ticket_number:04d}-transcript.txt")

    async def send_panel(self, guild: discord.Guild, channel: discord.TextChannel) -> discord.Message:
        cats = get_guild_ticket_categories(self.bot, guild.id)
        embed = build_ticket_panel_embed(self.bot, guild)
        view = TicketPanelView(self.bot, guild.id, cats)
        msg = await channel.send(embed=embed, view=view)
        await self.bot.config.set(guild.id, "ticket_panel_channel_id", channel.id)
        await self.bot.config.set(guild.id, "ticket_panel_message_id", msg.id)
        self.bot.add_view(view)
        return msg

    async def sync_panel(self, guild: discord.Guild) -> bool:
        ch_id = self.bot.config.get(guild.id, "ticket_panel_channel_id")
        msg_id = self.bot.config.get(guild.id, "ticket_panel_message_id")
        if not ch_id or not msg_id:
            return False
        ch = guild.get_channel(int(ch_id))
        if not ch:
            return False
        try:
            msg = await ch.fetch_message(int(msg_id))
        except Exception:
            return False
        cats = get_guild_ticket_categories(self.bot, guild.id)
        embed = build_ticket_panel_embed(self.bot, guild)
        view = TicketPanelView(self.bot, guild.id, cats)
        try:
            await msg.edit(embed=embed, view=view)
            self.bot.add_view(view)
            return True
        except Exception:
            return False

    async def open_ticket(self, interaction: discord.Interaction, category_id: str):
        guild = interaction.guild
        if not guild:
            return await interaction.response.send_message("Tickets only work in servers.", ephemeral=True)
        cat_channel_id = self.bot.config.get(guild.id, "ticket_category_id")
        parent_category = guild.get_channel(int(cat_channel_id)) if cat_channel_id else None
        if not parent_category or not isinstance(parent_category, discord.CategoryChannel):
            return await interaction.response.send_message("Ticket category is not configured. Ask staff to run /ticket-setup.", ephemeral=True)
        cats = get_guild_ticket_categories(self.bot, guild.id)
        cat_cfg = next((c for c in cats if c["id"] == category_id), None)
        if not cat_cfg:
            return await interaction.response.send_message("Invalid ticket category.", ephemeral=True)
        open_users = dict(self.bot.config.get(guild.id, "ticket_open_users") or {})
        existing_id = open_users.get(str(interaction.user.id))
        if existing_id:
            existing_ch = guild.get_channel(int(existing_id))
            if existing_ch:
                return await interaction.response.send_message(f"You already have an open ticket: {existing_ch.mention}", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        staff_role_ids = [int(r) for r in (self.bot.config.get(guild.id, "ticket_staff_roles") or [])]
        user_lock = self.get_user_lock(guild.id, interaction.user.id)
        guild_lock = self.get_guild_lock(guild.id)
        async with user_lock:
            open_users = dict(self.bot.config.get(guild.id, "ticket_open_users") or {})
            existing_id = open_users.get(str(interaction.user.id))
            if existing_id:
                existing_ch = guild.get_channel(int(existing_id))
                if existing_ch:
                    return await interaction.followup.send(f"You already have an open ticket: {existing_ch.mention}", ephemeral=True)
                open_users.pop(str(interaction.user.id), None)
                await self.bot.config.set(guild.id, "ticket_open_users", open_users)
            async with guild_lock:
                counter = int(self.bot.config.get(guild.id, "ticket_counter", 0) or 0) + 1
                await self.bot.config.set(guild.id, "ticket_counter", counter)
                base_name = format_ticket_channel_name(self.bot, guild.id, cat_cfg["id"], interaction.user, counter)
                ch_name = base_name[:95]
                if discord.utils.get(guild.channels, name=ch_name):
                    ch_name = f"{base_name[:85]}-{counter}"[:95]
                overwrites = {
                    guild.default_role: discord.PermissionOverwrite(view_channel=False),
                    guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True, attach_files=True, read_message_history=True, manage_channels=True, manage_messages=True),
                    interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True, attach_files=True, read_message_history=True, add_reactions=True),
                }
                for rid in staff_role_ids[:40]:
                    role = guild.get_role(rid)
                    if role:
                        overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True, attach_files=True, read_message_history=True, manage_messages=True)
                try:
                    ticket_ch = await guild.create_text_channel(name=ch_name, category=parent_category, overwrites=overwrites, topic=f"Ticket {counter} | Opened by {interaction.user} | Topic: {cat_cfg['label']}")
                except discord.Forbidden:
                    return await interaction.followup.send("Missing permission to create ticket channel.", ephemeral=True)
                except Exception as err:
                    return await interaction.followup.send(f"Failed to create ticket: {err}", ephemeral=True)
                meta_all = dict(self.bot.config.get(guild.id, "ticket_meta") or {})
                meta = {
                    "number": counter, "channel_id": ticket_ch.id, "user_id": interaction.user.id,
                    "topic": cat_cfg["id"], "topic_label": cat_cfg["label"], "topic_emoji": cat_cfg.get("emoji", "🎫"),
                    "status": "open", "claimed_by": None, "claimed_at": None, "created_at": _now_iso(),
                    "closed_by": None, "closed_at": None,
                    "history": [{"action": "open", "by": interaction.user.id, "at": _now_iso()}],
                }
                meta_all[str(ticket_ch.id)] = meta
                await self.bot.config.set(guild.id, "ticket_meta", meta_all)
                open_users[str(interaction.user.id)] = ticket_ch.id
                await self.bot.config.set(guild.id, "ticket_open_users", open_users)
        embed = build_ticket_control_embed(guild, meta)
        view = TicketControlView(self.bot)
        mentions = [interaction.user.mention]
        for rid in staff_role_ids:
            role = guild.get_role(rid)
            if role:
                mentions.append(role.mention)
        control_msg = await ticket_ch.send(content=" ".join(mentions), embed=embed, view=view, allowed_mentions=discord.AllowedMentions(users=True, roles=True))
        meta["control_message_id"] = control_msg.id
        staff_ch_id = self.bot.config.get(guild.id, "ticket_staff_channel_id")
        if staff_ch_id:
            staff_ch = guild.get_channel(int(staff_ch_id))
            if staff_ch:
                alert_mentions = []
                if self.bot.config.get(guild.id, "ticket_alert_ping_roles", True):
                    for rid in staff_role_ids[:10]:
                        role = guild.get_role(rid)
                        if role:
                            alert_mentions.append(role.mention)
                staff_embed = build_staff_alert_embed(guild, meta, reminder=False)
                try:
                    alert_msg = await staff_ch.send(content=" ".join(alert_mentions) if alert_mentions else None, embed=staff_embed, allowed_mentions=discord.AllowedMentions(roles=True))
                    meta["staff_alert_message_id"] = alert_msg.id
                    meta["last_unclaimed_alert_at"] = _now_iso()
                except Exception:
                    pass
        meta_all = dict(self.bot.config.get(guild.id, "ticket_meta") or {})
        meta_all[str(ticket_ch.id)] = meta
        await self.bot.config.set(guild.id, "ticket_meta", meta_all)
        await interaction.followup.send(f"Ticket created: {ticket_ch.mention}", ephemeral=True)
        await self.log_ticket_event(guild, "Ticket Opened", 0x2ECC71, [("Ticket", f"Ticket {counter} ({ticket_ch.mention})"), ("Opened By", f"{interaction.user.mention} ({interaction.user.id})"), ("Topic", f"{cat_cfg.get('emoji','')} {cat_cfg['label']}")], toggle_key="open")

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel):
        if not isinstance(channel, discord.TextChannel) or not channel.guild:
            return
        asyncio.create_task(self._handle_channel_delete(channel))

    async def _handle_channel_delete(self, channel: discord.TextChannel):
        guild = channel.guild
        meta_all = dict(self.bot.config.get(guild.id, "ticket_meta") or {})
        ch_key = str(channel.id)
        meta = meta_all.get(ch_key)
        if not meta:
            return
        deleter = None
        try:
            async for entry in guild.audit_logs(limit=20, action=discord.AuditLogAction.channel_delete):
                if getattr(entry.target, "id", None) == channel.id:
                    deleter = entry.user
                    break
        except Exception:
            pass
        open_users = dict(self.bot.config.get(guild.id, "ticket_open_users") or {})
        uid_key = str(meta.get("user_id"))
        if uid_key in open_users and int(open_users[uid_key]) == channel.id:
            open_users.pop(uid_key, None)
            await self.bot.config.set(guild.id, "ticket_open_users", open_users)
        if meta.get("deleted_logged"):
            meta_all.pop(ch_key, None)
            await self.bot.config.set(guild.id, "ticket_meta", meta_all)
            return
        meta["deleted_at"] = _now_iso()
        meta["deleted_by"] = deleter.id if deleter else None
        meta["deleted_logged"] = True
        meta_all[ch_key] = meta
        await self.bot.config.set(guild.id, "ticket_meta", meta_all)
        if meta.get("closed_via_button") and deleter and self.bot.user and deleter.id == self.bot.user.id:
            return
        fields = [
            ("Ticket", f"Ticket {meta.get('number', 0)} ({channel.name})"),
            ("Opened By", f"<@{meta.get('user_id')}>"),
            ("Deleted By", f"{deleter.mention} ({deleter.id})" if deleter else "Unknown"),
            ("Claimed By", f"<@{meta['claimed_by']}>" if meta.get("claimed_by") else "Unclaimed"),
            ("Status", meta.get("status", "open")),
        ]
        hist = [f"{item['action'].title()} by <@{item['by']}>" + (f" from <@{item['from']}>" if item.get("from") else "") for item in meta.get("history", []) if item.get("action") in ("claim", "unclaim", "close")]
        if hist:
            fields.append(("History", "\n".join(hist[-10:])))
        await self.log_ticket_event(guild, "Ticket Channel Deleted", 0xED4245, fields, toggle_key="delete")

    @commands.hybrid_command(name="ticket-panel", aliases=["ticket_panel", "panel"], description="Send the Support Center ticket panel")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(channel="Optional channel to send the ticket panel to")
    async def ticket_panel(self, ctx: commands.Context, channel: discord.TextChannel | None = None):
        target = channel or ctx.channel
        if ctx.interaction is not None:
            await ctx.interaction.response.defer(ephemeral=True)
        await self.send_panel(ctx.guild, target)
        await _reply(ctx, f"Ticket panel sent to {target.mention}.", ephemeral=True)

    @commands.hybrid_command(name="ticket-setup", aliases=["ticket_setup"], description="Configure the multi-server ticket system")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def ticket_setup(self, ctx: commands.Context):
        view = TicketSetupView(self.bot, ctx.guild)
        await ctx.send(embed=view.build_embed(), view=view)

    @commands.hybrid_command(name="ticket-staff", aliases=["ticket_staff"], description="Configure ticket alert channel and reminders")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def ticket_staff(self, ctx: commands.Context):
        view = TicketStaffView(self.bot, ctx.guild)
        await ctx.send(embed=view.build_embed(), view=view)

    @commands.hybrid_command(name="staff-cmds", aliases=["staff_cmds", "staff-commands"], description="Set or view the Staff Commands channel and logs")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(channel="Optional text channel for moderation commands")
    async def staff_cmds(self, ctx: commands.Context, channel: discord.TextChannel | None = None):
        if channel is not None:
            await self.bot.config.set(ctx.guild.id, "staff_cmds_channel_id", channel.id)
            return await _reply(ctx, f"Staff moderation commands locked to {channel.mention}.")
        view = StaffCommandsView(self.bot, ctx.guild)
        await ctx.send(embed=view.build_embed(), view=view)

    @commands.hybrid_command(name="ticket-unclaimed", aliases=["ticket_unclaimed"], description="List open unclaimed tickets")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @app_commands.default_permissions(manage_messages=True)
    async def ticket_unclaimed(self, ctx: commands.Context):
        meta_all = self.bot.config.get(ctx.guild.id, "ticket_meta") or {}
        unclaimed = [m for m in meta_all.values() if m.get("status") == "open" and not m.get("claimed_by")]
        unclaimed.sort(key=lambda x: x.get("number", 0))
        if not unclaimed:
            return await _reply(ctx, "No unclaimed open tickets right now.")
        lines = [f"Ticket {m.get('number',0)} | <#{m.get('channel_id')}> | <@{m.get('user_id')}> | {m.get('topic_label','Other')}" for m in unclaimed[:25]]
        embed = discord.Embed(title=f"Unclaimed Tickets ({len(unclaimed)})", description="\n".join(lines), color=0xFEE75C)
        await ctx.send(embed=embed)

    @commands.hybrid_command(name="ticket-roles", aliases=["ticket_roles"], description="Set roles that can see, write, and claim tickets")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(role="Optional single role to add")
    async def ticket_roles(self, ctx: commands.Context, role: discord.Role | None = None):
        if role is not None:
            ids = [int(r) for r in (self.bot.config.get(ctx.guild.id, "ticket_staff_roles") or [])]
            if role.id not in ids:
                ids.append(role.id)
            await self.bot.config.set(ctx.guild.id, "ticket_staff_roles", ids)
            return await _reply(ctx, f"Added {role.mention} to ticket roles.")
        view = TicketRolesView(self.bot, ctx.guild)
        await ctx.send(embed=view.build_embed(), view=view)

    @commands.hybrid_command(name="ticket-log", aliases=["ticket_log"], description="Configure ticket audit logs and transcripts")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(channel="Optional ticket log channel")
    async def ticket_log(self, ctx: commands.Context, channel: discord.TextChannel | None = None):
        if channel is not None:
            await self.bot.config.set(ctx.guild.id, "ticket_log_channel_id", channel.id)
            return await _reply(ctx, f"Ticket log channel set to {channel.mention}.")
        view = TicketLogView(self.bot, ctx.guild)
        await ctx.send(embed=view.build_embed(), view=view)

    @commands.hybrid_command(name="ticket-categories", aliases=["ticket_categories"], description="Manage custom ticket categories")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def ticket_categories(self, ctx: commands.Context):
        view = TicketCategoryManagerView(self.bot, ctx.guild)
        await ctx.send(embed=view.build_embed(), view=view)


APPLY_MAX_QUESTIONS = 5
APPLY_MAX_ROLES_OPEN = 25
APPLY_COOLDOWN_SECONDS = 45
APPLY_MAX_PENDING = 3
APPLY_RECORDS_TTL_DAYS = 14

_apply_dm_sessions: dict[int, dict] = {}
_apply_locks: dict[int, asyncio.Lock] = {}
_apply_review_locks: dict[tuple[int, str], asyncio.Lock] = {}
_apply_cooldowns: dict[int, float] = {}


def _dm_lock(user_id: int) -> asyncio.Lock:
    lock = _apply_locks.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _apply_locks[user_id] = lock
    return lock


def _review_lock(gid: int, app_id: str) -> asyncio.Lock:
    key = (gid, app_id)
    lock = _apply_review_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _apply_review_locks[key] = lock
    return lock


def default_role_presets() -> dict[str, list[dict]]:
    return {
        "trial mod": [
            {"q": "Why do you want to become a Trial Moderator?", "ph": "Explain your motivation"},
            {"q": "Do you have any moderation experience?", "ph": "Past servers and duties"},
            {"q": "How would you handle a rule breaker?", "ph": "Describe your steps"},
            {"q": "How active can you be each week?", "ph": "Hours per day or week"},
            {"q": "Do you accept demotion for power abuse?", "ph": "Yes or No"},
        ],
        "moderator": [
            {"q": "Why do you want to become a Moderator?", "ph": "Tell us why you want this role"},
            {"q": "Do you have moderation experience?", "ph": "Servers, positions, tools"},
            {"q": "How would you handle a rule breaker?", "ph": "Explain your process step by step"},
            {"q": "How active can you be each week?", "ph": "Hours per day or week"},
            {"q": "Do you understand abuse of power leads to demotion?", "ph": "Yes or No"},
        ],
        "admin": [
            {"q": "Why do you want to become an Administrator?", "ph": "Your reason and goals"},
            {"q": "What leadership or admin experience do you have?", "ph": "Past servers and responsibilities"},
            {"q": "How would you handle a staff disagreement?", "ph": "Describe your approach"},
            {"q": "How active can you be each week?", "ph": "Hours per day or week"},
            {"q": "Are you prepared to enforce decisions under pressure?", "ph": "Yes or No + short note"},
        ],
        "helper": [
            {"q": "Why do you want to become a Helper?", "ph": "Tell us about yourself"},
            {"q": "How would you assist new members?", "ph": "Support style"},
            {"q": "Do you have support experience?", "ph": "Past roles or servers"},
            {"q": "How active can you be each week?", "ph": "Hours per day or week"},
            {"q": "Can you follow staff instructions?", "ph": "Yes or No"},
        ],
        "partner": [
            {"q": "What is your server or project about?", "ph": "Short summary"},
            {"q": "What is your current member count?", "ph": "Number of members"},
            {"q": "How will a partnership benefit both communities?", "ph": "Mutual value"},
            {"q": "Who is your main contact?", "ph": "Your username and role"},
            {"q": "Do you agree to follow partnership rules?", "ph": "Yes or No"},
        ],
    }


def _normalize_question(item: dict) -> dict | None:
    if not isinstance(item, dict):
        return None
    label = str(item.get("label") or item.get("q") or "").strip()
    # Users sometimes save their own numbering (for example "2/5.").
    # The DM embed adds the live question number, so remove saved prefixes.
    label = re.sub(r"^\s*\d+\s*/\s*\d+\s*[.)-]?\s*", "", label)
    label = re.sub(r"^\s*\d+\s*[.)-]\s*", "", label)[:45]
    if not label:
        return None
    return {"label": label, "placeholder": str(item.get("placeholder") or item.get("ph") or "")[:100], "required": True}


def get_apply_questions(bot: commands.Bot, guild_id: int, role_id: int | None = None) -> list[dict]:
    per_role = bot.config.get(guild_id, "apply_role_questions")
    if isinstance(per_role, dict) and role_id is not None:
        raw = per_role.get(str(role_id))
        if isinstance(raw, list) and raw:
            cleaned = [q for q in (_normalize_question(x) for x in raw[:APPLY_MAX_QUESTIONS]) if q]
            if cleaned:
                return cleaned
    guild = bot.get_guild(guild_id)
    if guild and role_id is not None:
        role = guild.get_role(role_id)
        if role:
            lname = role.name.lower()
            for key, qs in default_role_presets().items():
                if key in lname:
                    return [{"label": q["q"][:45], "placeholder": q["ph"][:100], "required": True} for q in qs]
    fallback = bot.config.get(guild_id, "apply_questions")
    if isinstance(fallback, list) and fallback:
        cleaned = [q for q in (_normalize_question(x) for x in fallback[:APPLY_MAX_QUESTIONS]) if q]
        if cleaned:
            return cleaned
    return [{"label": q["q"][:45], "placeholder": q["ph"][:100], "required": True} for q in default_role_presets()["moderator"]]


async def set_role_apply_questions(bot: commands.Bot, guild_id: int, role_id: int, questions: list[dict]):
    per_role = dict(bot.config.get(guild_id, "apply_role_questions") or {})
    key = str(role_id)
    if not questions:
        per_role.pop(key, None)
    else:
        per_role[key] = [q for q in (_normalize_question(x) for x in questions[:APPLY_MAX_QUESTIONS]) if q]
    await bot.config.set(guild_id, "apply_role_questions", per_role)


def has_custom_role_questions(bot: commands.Bot, guild_id: int, role_id: int) -> bool:
    per_role = bot.config.get(guild_id, "apply_role_questions")
    return isinstance(per_role, dict) and str(role_id) in per_role and bool(per_role[str(role_id)])


def get_open_apply_roles(bot: commands.Bot, guild_id: int) -> list[int]:
    roles = bot.config.get(guild_id, "apply_open_roles")
    if not isinstance(roles, list):
        return []
    out = []
    for r in roles[:APPLY_MAX_ROLES_OPEN]:
        try:
            out.append(int(r))
        except (ValueError, TypeError):
            pass
    return out


def get_apply_records(bot: commands.Bot, guild_id: int) -> dict:
    recs = bot.config.get(guild_id, "apply_records")
    return dict(recs) if isinstance(recs, dict) else {}


def _count_user_pending(bot: commands.Bot, guild_id: int, user_id: int) -> int:
    return sum(1 for r in get_apply_records(bot, guild_id).values() if r.get("user_id") == user_id and r.get("status") == "pending")


def _apply_cooldown_ok(user_id: int) -> bool:
    last = _apply_cooldowns.get(user_id, 0.0)
    return (time.monotonic() - last) >= APPLY_COOLDOWN_SECONDS


def _apply_mark_cooldown(user_id: int):
    _apply_cooldowns[user_id] = time.monotonic()


def build_dm_question_embed(role_name: str, index: int, total: int, q: dict) -> discord.Embed:
    desc = f"{index}/{total}. {q['label']}"
    if q.get("placeholder"):
        desc += f"\n({q['placeholder']})"
    embed = discord.Embed(title=role_name, description=desc, color=0x5865F2)
    embed.set_footer(text="To answer this question, please send a message to the bot with your response.")
    return embed


def build_apply_review_embed(guild: discord.Guild, rec: dict) -> discord.Embed:
    status = rec.get("status", "pending")
    color = 0x5865F2
    if status == "accepted":
        color = 0x57F287
    elif status == "denied":
        color = 0xED4245
    embed = discord.Embed(
        title=f"Application {rec.get('id', 'APP-0000')}",
        description=f"Role: **{rec.get('role_name', 'Role')}**\nApplicant: <@{rec.get('user_id')}>\nStatus: **{status.title()}**",
        color=color,
        timestamp=discord.utils.utcnow(),
    )
    for i, ans in enumerate(rec.get("answers", [])[:8], 1):
        embed.add_field(name=f"Q{i}: {ans.get('q', '')}"[:256], value=str(ans.get("a", "—"))[:1024], inline=False)
    return embed


class CancelApplicationView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        btn = discord.ui.Button(
            label="Cancel Application",
            style=discord.ButtonStyle.danger,
            custom_id="apply_dm_cancel",
        )
        btn.callback = self.on_cancel
        self.add_item(btn)

    async def on_cancel(self, interaction: discord.Interaction):
        """Acknowledge immediately, then clear the session and persist it."""
        user_id = str(interaction.user.id)
        had_session = _apply_dm_sessions.pop(interaction.user.id, None) is not None

        # Acknowledge first: Discord invalidates an interaction after ~3 seconds.
        try:
            await interaction.response.send_message(
                "Application cancelled. Your answers were discarded."
                if had_session
                else "No active application to cancel.",
                ephemeral=True,
            )
        except discord.InteractionResponded:
            pass
        except discord.HTTPException as exc:
            print(f"[Apply] Could not acknowledge Cancel Application: {exc}")

        # Drop the button from the message that was clicked so it stops looking live.
        if interaction.message is not None:
            try:
                await interaction.message.edit(view=None)
            except discord.HTTPException:
                pass

        config = getattr(interaction.client, "config", None)
        if config is None:
            print("[Apply] Cancel clicked, but bot.config is unavailable.")
            return

        # Remove the user's active session from every guild record. This also
        # handles a stale in-memory session after a restart or partial failure.
        changed = False
        for guild_id, guild_data in list(config.data.items()):
            if not isinstance(guild_data, dict):
                continue
            active = guild_data.get("apply_active_sessions")
            if isinstance(active, dict) and user_id in active:
                active.pop(user_id, None)
                changed = True

        if changed:
            try:
                await config.save()
                print(f"[Apply] Cleared saved application session for user {user_id}.")
            except Exception as exc:
                print(f"[Apply] Failed to save cancelled session for user {user_id}: {exc}")


_cancel_view: CancelApplicationView | None = None


def get_cancel_view() -> CancelApplicationView:
    """Return the shared cancel view, building it inside a running event loop.

    discord.py 2.7 leaves View.__stopped as None when the view is created with
    no running loop, and ViewStore.dispatch_view drops every interaction for
    such a view without acknowledging it. Constructing it lazily keeps the
    persistent view dispatchable for the life of the process.
    """
    global _cancel_view
    if _cancel_view is None:
        _cancel_view = CancelApplicationView()
    return _cancel_view


class ApplyDMSelect(discord.ui.Select):
    def __init__(self, bot: commands.Bot, guild: discord.Guild, open_roles: list[discord.Role]):
        self.bot = bot
        self.guild = guild
        options = [
            discord.SelectOption(
                label=r.name[:100],
                value=str(r.id),
                description=(f"Apply for {r.name}" + (" • custom questions" if has_custom_role_questions(bot, guild.id, r.id) else ""))[:100],
                emoji="📝",
            )
            for r in open_roles[:25]
        ]
        super().__init__(placeholder="👇 Choose the role you want to apply for", min_values=1, max_values=1, options=options, custom_id=f"apply_dm_select:{guild.id}")

    async def callback(self, interaction: discord.Interaction):
        guild = self.guild
        if not guild:
            return await interaction.response.send_message("This application panel is no longer available.", ephemeral=True)
        role_id = int(self.values[0])
        if role_id not in get_open_apply_roles(self.bot, guild.id):
            return await interaction.response.send_message("That role is no longer open.", ephemeral=True)
        role = guild.get_role(role_id)
        if not role:
            return await interaction.response.send_message("Role not found.", ephemeral=True)
        if role >= guild.me.top_role:
            return await interaction.response.send_message("Role is above bot hierarchy.", ephemeral=True)
        if role in interaction.user.roles:
            return await interaction.response.send_message(f"You already have {role.mention}.", ephemeral=True)
        if interaction.user.id in _apply_dm_sessions:
            return await interaction.response.send_message("You already have an active application in DMs.", ephemeral=True)
        if not _apply_cooldown_ok(interaction.user.id):
            return await interaction.response.send_message("Please wait before submitting another application.", ephemeral=True)
        if _count_user_pending(self.bot, guild.id, interaction.user.id) >= APPLY_MAX_PENDING:
            return await interaction.response.send_message("You already have too many pending applications.", ephemeral=True)
        questions = get_apply_questions(self.bot, guild.id, role.id)
        # Defer now so Discord does not expire the component interaction while JSON is saved or DMs are sent.
        await interaction.response.defer(ephemeral=True, thinking=True)
        session = {
            "guild_id": guild.id,
            "role_id": role.id,
            "role_name": role.name,
            "questions": questions,
            "answers": [],
            "step": 0,
            "started_at": _now_iso(),
        }
        _apply_dm_sessions[interaction.user.id] = session
        active = dict(self.bot.config.get(guild.id, "apply_active_sessions") or {})
        active[str(interaction.user.id)] = session
        await self.bot.config.set(guild.id, "apply_active_sessions", active, immediate=True)
        try:
            dm = await interaction.user.create_dm()
            intro = discord.Embed(
                title="Application Started",
                description=("Answer each question by sending a normal message in this DM. "
                             "Your answer will be saved before the next question appears. "
                             "Use **Cancel Application** at any time to stop."),
                color=0x2ECC71,
            )
            await dm.send(embed=intro)
            q = questions[0]
            await dm.send(embed=build_dm_question_embed(role.name, 1, len(questions), q), view=get_cancel_view())
            await interaction.followup.send("Check your DMs to continue the application.", ephemeral=True)
        except discord.Forbidden:
            _apply_dm_sessions.pop(interaction.user.id, None)
            active.pop(str(interaction.user.id), None)
            await self.bot.config.set(guild.id, "apply_active_sessions", active, immediate=True)
            await interaction.followup.send("Please enable DMs from server members so I can send the questions.", ephemeral=True)
        except discord.HTTPException:
            _apply_dm_sessions.pop(interaction.user.id, None)
            active.pop(str(interaction.user.id), None)
            await self.bot.config.set(guild.id, "apply_active_sessions", active, immediate=True)
            await interaction.followup.send("I couldn't send the application DM. Please try again in a moment.", ephemeral=True)


def build_apply_panel_embed(bot: commands.Bot, guild: discord.Guild, open_roles: list[discord.Role]) -> discord.Embed:
    notes = str(bot.config.get(guild.id, "apply_notes", "Choose a role from the menu to begin."))
    embed = discord.Embed(
        title="📋 Application Roles",
        description=(f"{notes}\n\n**How to apply**\n"
                    "1. Open the dropdown below.\n"
                    "2. Select the role you want to apply for.\n"
                    "3. Check your DMs from **Zed**.\n"
                    "4. Answer each question by sending a message in the DM.\n"
                    "5. Wait for staff to review your application.\n\n"
                    "You can cancel at any time using the **Cancel Application** button in your DMs."),
        color=0x5865F2,
    )
    embed.add_field(name="Available roles", value="\n".join(r.mention for r in open_roles[:25]) or "No roles available.", inline=False)
    embed.set_footer(text="Select one role in the dropdown below to start.")
    return embed


class ApplyDMPanelView(discord.ui.View):
    def __init__(self, bot: commands.Bot, guild: discord.Guild, open_roles: list[discord.Role]):
        super().__init__(timeout=None)
        self.add_item(ApplyDMSelect(bot, guild, open_roles))


class ApplyReviewView(discord.ui.View):
    def __init__(self, bot: commands.Bot, app_id: str, guild_id: int):
        super().__init__(timeout=None)
        self.bot = bot
        self.app_id = app_id
        self.guild_id = guild_id
        accept = discord.ui.Button(label="Accept", style=discord.ButtonStyle.success, emoji="✅", custom_id=f"apply_review:{guild_id}:{app_id}:accept"[:100])
        accept.callback = self.on_accept
        self.add_item(accept)
        deny = discord.ui.Button(label="Deny", style=discord.ButtonStyle.danger, emoji="❌", custom_id=f"apply_review:{guild_id}:{app_id}:deny"[:100])
        deny.callback = self.on_deny
        self.add_item(deny)

    async def _review(self, interaction: discord.Interaction, accepted: bool):
        # Acknowledge the component immediately. Discord invalidates interactions
        # after ~3 seconds; JSON writes and role/channel API calls can take longer.
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)

        guild = interaction.guild
        if not guild:
            return await interaction.followup.send("This review button must be used in the server.", ephemeral=True)
        if not _member_is_staff(self.bot, interaction.user, guild.id):
            return await interaction.followup.send("Staff permission required.", ephemeral=True)

        lock = _review_lock(guild.id, self.app_id)
        async with lock:
            recs = get_apply_records(self.bot, guild.id)
            rec = recs.get(self.app_id)
            if not rec or rec.get("status") != "pending":
                return await interaction.followup.send("This application was already reviewed or could not be found.", ephemeral=True)
            rec["status"] = "accepted" if accepted else "denied"
            rec["reviewed_by"] = interaction.user.id
            rec["reviewed_at"] = _now_iso()
            recs[self.app_id] = rec
            try:
                await self.bot.config.set(guild.id, "apply_records", recs, immediate=True)
            except Exception as exc:
                # Do not continue with role assignment or notify the applicant if
                # the decision could not be persisted.
                return await interaction.followup.send(f"Could not save this decision: `{type(exc).__name__}`. Please try again.", ephemeral=True)

        member = guild.get_member(int(rec["user_id"]))
        role = guild.get_role(int(rec["role_id"]))
        assign_ok = False
        if accepted and member and role and guild.me and role < guild.me.top_role and not role.managed:
            try:
                await member.add_roles(role, reason=f"Application accepted ({self.app_id})")
                assign_ok = True
            except discord.HTTPException:
                pass

        review_ch = guild.get_channel(int(rec["review_channel_id"])) if rec.get("review_channel_id") else None
        if review_ch and rec.get("review_message_id"):
            try:
                msg = await review_ch.fetch_message(int(rec["review_message_id"]))
                new_embed = build_apply_review_embed(guild, rec)
                new_embed.add_field(name="Decision", value=f"{'Accepted' if accepted else 'Denied'} by {interaction.user.mention}", inline=False)
                await msg.edit(embed=new_embed, view=None)
            except discord.HTTPException:
                pass

        if member:
            try:
                if accepted:
                    dm = f"Your application **{self.app_id}** for **{rec['role_name']}** in **{guild.name}** was **accepted**."
                    dm += " Role assigned." if assign_ok else " Contact staff to receive your role."
                else:
                    dm = f"Your application **{self.app_id}** for **{rec['role_name']}** in **{guild.name}** was **denied**."
                await member.send(dm)
            except discord.HTTPException:
                pass

        log_id = self.bot.config.get(guild.id, "apply_log_channel_id")
        log_ch = guild.get_channel(int(log_id)) if log_id else None
        if log_ch:
            embed = discord.Embed(
                title=f"Application {'Accepted' if accepted else 'Denied'}",
                description=f"ID: **{self.app_id}**\nApplicant: <@{rec['user_id']}>\nRole: **{rec['role_name']}**\nReviewer: {interaction.user.mention}",
                color=0x57F287 if accepted else 0xED4245,
                timestamp=discord.utils.utcnow(),
            )
            try:
                await log_ch.send(embed=embed)
            except discord.HTTPException:
                pass

        suffix = ""
        if accepted and not assign_ok:
            suffix = " Note: the bot could not assign the role; check role hierarchy and permissions."
        await interaction.followup.send(f"{'Accepted' if accepted else 'Denied'} {self.app_id}.{suffix}", ephemeral=True)

    async def on_accept(self, interaction):
        await self._review(interaction, True)

    async def on_deny(self, interaction):
        await self._review(interaction, False)


class ApplyRoleQuestionsModal(discord.ui.Modal):
    def __init__(self, bot: commands.Bot, guild: discord.Guild, role: discord.Role):
        self.bot = bot
        self.guild = guild
        self.role = role
        super().__init__(title=f"Questions: {role.name}"[:45])
        existing = get_apply_questions(bot, guild.id, role.id)
        for i in range(APPLY_MAX_QUESTIONS):
            default_label = existing[i]["label"] if i < len(existing) else ""
            self.add_item(discord.ui.TextInput(
                label=f"Q{i+1}",
                placeholder="Leave empty to remove",
                default=default_label[:45] if default_label else "",
                required=False,
                style=discord.TextStyle.short,
                max_length=45,
            ))

    async def on_submit(self, interaction: discord.Interaction):
        existing = get_apply_questions(self.bot, self.guild.id, self.role.id)
        new_qs = []
        for i in range(APPLY_MAX_QUESTIONS):
            val = (self.children[i].value or "").strip()
            if not val:
                continue
            placeholder = ""
            if i < len(existing) and existing[i]["label"] == val[:45]:
                placeholder = existing[i].get("placeholder", "")
            new_qs.append({"label": val[:45], "placeholder": placeholder, "required": True})
        await set_role_apply_questions(self.bot, self.guild.id, self.role.id, new_qs)
        if not new_qs:
            await interaction.response.send_message(f"Cleared custom questions for {self.role.mention}. Falls back to preset or default.", ephemeral=True)
        else:
            await interaction.response.send_message(f"Saved {len(new_qs)} question(s) for {self.role.mention}.", ephemeral=True)


class ApplyRoleQuestionSelect(discord.ui.Select):
    def __init__(self, bot: commands.Bot, guild: discord.Guild, roles: list[discord.Role]):
        self.bot = bot
        self.guild = guild
        options = []
        for r in roles[:25]:
            has_custom = has_custom_role_questions(bot, guild.id, r.id)
            options.append(discord.SelectOption(
                label=r.name[:100],
                value=str(r.id),
                description="Custom questions" if has_custom else "Uses preset or default questions",
                emoji="📝" if has_custom else "📋",
            ))
        super().__init__(placeholder="Select a role to edit its questions...", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        role = self.guild.get_role(int(self.values[0]))
        if not role:
            return await interaction.response.send_message("Role no longer exists.", ephemeral=True)
        await interaction.response.send_modal(ApplyRoleQuestionsModal(self.bot, self.guild, role))


class ApplyRoleQuestionManagerView(discord.ui.View):
    def __init__(self, bot: commands.Bot, guild: discord.Guild):
        super().__init__(timeout=600)
        self.bot = bot
        self.guild = guild
        roles = [guild.get_role(rid) for rid in get_open_apply_roles(bot, guild.id)]
        roles = [r for r in roles if r][:25]
        if roles:
            self.add_item(ApplyRoleQuestionSelect(bot, guild, roles))

    def build_embed(self) -> discord.Embed:
        roles = [self.guild.get_role(rid) for rid in get_open_apply_roles(self.bot, self.guild.id)]
        roles = [r for r in roles if r]
        if not roles:
            return discord.Embed(title="Per-Role Questions", description="No open roles configured. Set roles in /apply-setup first.", color=0xED4245)
        lines = [f"{r.mention} — {len(get_apply_questions(self.bot, self.guild.id, r.id))} Q [{'custom' if has_custom_role_questions(self.bot, self.guild.id, r.id) else 'preset/default'}]" for r in roles[:25]]
        return discord.Embed(title="Per-Role Questions", description="Pick a role below to edit its questions.\n\n" + "\n".join(lines)[:3800], color=0x5865F2)


class ApplyNotesModal(discord.ui.Modal, title="Edit Application Notes"):
    def __init__(self, bot, guild):
        self.bot = bot
        self.guild = guild
        super().__init__()
        current = bot.config.get(guild.id, "apply_notes", "Select a role below to start your application.")
        self.note_input = discord.ui.TextInput(label="Panel Description", style=discord.TextStyle.paragraph, default=current[:1000], max_length=2000, required=False)
        self.add_item(self.note_input)

    async def on_submit(self, interaction):
        await self.bot.config.set(self.guild.id, "apply_notes", self.note_input.value.strip())
        await interaction.response.send_message("Notes updated.", ephemeral=True)


class ApplySetupView(discord.ui.View):
    def __init__(self, bot: commands.Bot, guild: discord.Guild):
        super().__init__(timeout=600)
        self.bot = bot
        self.guild = guild

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message("Manage Server permission required.", ephemeral=True)
            return False
        return True

    @discord.ui.select(cls=discord.ui.ChannelSelect, placeholder="Select Review Channel", channel_types=[discord.ChannelType.text], row=0)
    async def review_select(self, interaction, select):
        await self.bot.config.set(self.guild.id, "apply_review_channel_id", select.values[0].id)
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.select(cls=discord.ui.ChannelSelect, placeholder="Select Log Channel", channel_types=[discord.ChannelType.text], row=1)
    async def log_select(self, interaction, select):
        await self.bot.config.set(self.guild.id, "apply_log_channel_id", select.values[0].id)
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.select(cls=discord.ui.ChannelSelect, placeholder="Select Apply Panel", channel_types=[discord.ChannelType.text], row=2)
    async def panel_channel_select(self, interaction, select):
        await self.bot.config.set(self.guild.id, "apply_panel_channel_id", select.values[0].id)
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Select Roles Open for Applications", min_values=0, max_values=25, row=3)
    async def roles_select(self, interaction, select):
        role_ids = [r.id for r in select.values][:APPLY_MAX_ROLES_OPEN]
        await self.bot.config.set(self.guild.id, "apply_open_roles", role_ids)
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="Toggle Enabled", style=discord.ButtonStyle.secondary, emoji="🔔", row=4)
    async def toggle_enabled(self, interaction, button):
        cur = bool(self.bot.config.get(self.guild.id, "apply_enabled", False))
        await self.bot.config.set(self.guild.id, "apply_enabled", not cur)
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="Role Questions", style=discord.ButtonStyle.primary, emoji="📝", row=4)
    async def edit_questions(self, interaction, button):
        view = ApplyRoleQuestionManagerView(self.bot, self.guild)
        await interaction.response.send_message(embed=view.build_embed(), view=view, ephemeral=True)

    @discord.ui.button(label="Edit Notes", style=discord.ButtonStyle.primary, emoji="✏️", row=4)
    async def edit_notes(self, interaction, button):
        await interaction.response.send_modal(ApplyNotesModal(self.bot, self.guild))

    @discord.ui.button(label="Send Panel", style=discord.ButtonStyle.success, emoji="📤", row=4)
    async def send_panel(self, interaction, button):
        open_roles = [self.guild.get_role(rid) for rid in get_open_apply_roles(self.bot, self.guild.id)]
        open_roles = [r for r in open_roles if r and r < self.guild.me.top_role]
        if not open_roles:
            return await interaction.response.send_message("No assignable roles are open. Select application roles first.", ephemeral=True)
        panel_channel_id = self.bot.config.get(self.guild.id, "apply_panel_channel_id")
        target = self.guild.get_channel(int(panel_channel_id)) if panel_channel_id else None
        if not isinstance(target, discord.TextChannel):
            return await interaction.response.send_message("First choose a text channel using the **Select Apply Panel** dropdown.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        embed = build_apply_panel_embed(self.bot, self.guild, open_roles)
        view = ApplyDMPanelView(self.bot, self.guild, open_roles)
        try:
            await target.send(embed=embed, view=view)
        except discord.Forbidden:
            return await interaction.followup.send(f"I cannot send messages in {target.mention}. Check my View Channel, Send Messages, and Embed Links permissions.", ephemeral=True)
        except discord.HTTPException as exc:
            return await interaction.followup.send(f"Discord could not send the application panel: {exc}", ephemeral=True)
        await interaction.followup.send(f"Application Roles panel sent to {target.mention}.", ephemeral=True)

    def build_embed(self) -> discord.Embed:
        review_id = self.bot.config.get(self.guild.id, "apply_review_channel_id")
        review_ch = self.guild.get_channel(int(review_id)) if review_id else None
        log_id = self.bot.config.get(self.guild.id, "apply_log_channel_id")
        log_ch = self.guild.get_channel(int(log_id)) if log_id else None
        panel_id = self.bot.config.get(self.guild.id, "apply_panel_channel_id")
        panel_ch = self.guild.get_channel(int(panel_id)) if panel_id else None
        enabled = bool(self.bot.config.get(self.guild.id, "apply_enabled", False))
        roles = [self.guild.get_role(r) for r in get_open_apply_roles(self.bot, self.guild.id)]
        roles = [r for r in roles if r]
        embed = discord.Embed(title="Application Setup", description="Configure review channel, log channel, open roles, and per-role questions.", color=0x5865F2)
        embed.add_field(name="Enabled", value="Yes" if enabled else "No", inline=True)
        embed.add_field(name="Review Channel", value=review_ch.mention if review_ch else "Not set", inline=True)
        embed.add_field(name="Log Channel", value=log_ch.mention if log_ch else "Not set", inline=True)
        embed.add_field(name="Apply Panel Channel", value=panel_ch.mention if panel_ch else "Not set", inline=True)
        if roles:
            lines = [f"{r.mention} — {len(get_apply_questions(self.bot, self.guild.id, r.id))} Q [{'custom' if has_custom_role_questions(self.bot, self.guild.id, r.id) else 'preset/default'}]" for r in roles[:25]]
            embed.add_field(name=f"Open Roles ({len(roles)})", value="\n".join(lines)[:1024], inline=False)
        else:
            embed.add_field(name="Open Roles", value="None", inline=False)
        return embed


class ApplyDMCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._cleanup_task: asyncio.Task | None = None
        self._registered_panel_guilds: set[int] = set()

    @commands.Cog.listener()
    async def on_ready(self):
        # Guilds are cached by on_ready; register each guild's persistent application
        # dropdown here (not in TicketCog). This avoids the missing-attribute crash.
        for guild in self.bot.guilds:
            if guild.id in self._registered_panel_guilds:
                continue
            open_roles = [guild.get_role(rid) for rid in get_open_apply_roles(self.bot, guild.id)]
            open_roles = [role for role in open_roles if role]
            if open_roles:
                self.bot.add_view(ApplyDMPanelView(self.bot, guild, open_roles))
                self._registered_panel_guilds.add(guild.id)

    async def cog_load(self):
        self._cleanup_task = asyncio.create_task(self._cleanup_loop())

    def cog_unload(self):
        if self._cleanup_task:
            self._cleanup_task.cancel()

    def register_persistent_views(self):
        self.bot.add_view(get_cancel_view())
        for gid_str, gdata in self.bot.config.data.items():
            if not isinstance(gdata, dict):
                continue
            try:
                gid = int(gid_str)
            except ValueError:
                continue
            guild = self.bot.get_guild(gid)
            if guild:
                open_roles = [guild.get_role(rid) for rid in get_open_apply_roles(self, gid)]
                open_roles = [r for r in open_roles if r]
                if open_roles and gid not in self._registered_panel_guilds:
                    self.bot.add_view(ApplyDMPanelView(self, guild, open_roles))
                    self._registered_panel_guilds.add(gid)
            saved_sessions = gdata.get("apply_active_sessions")
            if isinstance(saved_sessions, dict):
                for uid, session in saved_sessions.items():
                    if not isinstance(session, dict):
                        continue
                    try:
                        user_id = int(uid)
                        step = int(session.get("step", 0))
                        questions = session.get("questions", [])
                        if questions and 0 <= step < len(questions):
                            _apply_dm_sessions[user_id] = session
                    except (TypeError, ValueError):
                        continue
            recs = gdata.get("apply_records")
            if isinstance(recs, dict):
                for aid, rec in recs.items():
                    if rec.get("status") == "pending":
                        self.bot.add_view(ApplyReviewView(self.bot, aid, gid))

    async def _cleanup_loop(self):
        await self.bot.wait_until_ready()
        while not self.bot.is_closed():
            await asyncio.sleep(3600)
            try:
                cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=APPLY_RECORDS_TTL_DAYS)
                now_mono = time.monotonic()
                for uid in list(_apply_cooldowns.keys()):
                    if now_mono - _apply_cooldowns[uid] > APPLY_COOLDOWN_SECONDS * 2:
                        _apply_cooldowns.pop(uid, None)
                for gid_str, gdata in list(self.bot.config.data.items()):
                    if not isinstance(gdata, dict):
                        continue
                    recs = gdata.get("apply_records")
                    if not isinstance(recs, dict):
                        continue
                    changed = False
                    for aid, rec in list(recs.items()):
                        if rec.get("status") == "pending":
                            continue
                        ts_str = rec.get("reviewed_at") or rec.get("created_at")
                        if ts_str:
                            try:
                                if datetime.datetime.fromisoformat(ts_str) < cutoff:
                                    recs.pop(aid, None)
                                    changed = True
                            except Exception:
                                pass
                    if changed:
                        gdata["apply_records"] = recs
                        await self.bot.config.set(gid_str, "apply_records", recs)
            except Exception:
                pass

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.guild or message.author.bot:
            return
        session = _apply_dm_sessions.get(message.author.id)
        if not session:
            return
        question = session["questions"][session["step"]]
        session["answers"].append({"q": question["label"], "a": _clean_text(message.content)})
        session["step"] += 1
        gid = int(session["guild_id"])
        active = dict(self.bot.config.get(gid, "apply_active_sessions") or {})
        if session["step"] >= len(session["questions"]):
            active.pop(str(message.author.id), None)
            await self.bot.config.set(gid, "apply_active_sessions", active, immediate=True)
            await self._finish_application(message.author, session)
            return
        active[str(message.author.id)] = session
        await self.bot.config.set(gid, "apply_active_sessions", active, immediate=True)
        q = session["questions"][session["step"]]
        await message.channel.send(embed=build_dm_question_embed(session["role_name"], session["step"] + 1, len(session["questions"]), q), view=get_cancel_view())

    async def _finish_application(self, user: discord.User, session: dict):
        _apply_dm_sessions.pop(user.id, None)
        guild_id = session["guild_id"]
        guild = self.bot.get_guild(guild_id)
        if not guild:
            return
        _apply_mark_cooldown(user.id)
        counter = int(self.bot.config.get(guild_id, "apply_counter", 0) or 0) + 1
        await self.bot.config.set(guild_id, "apply_counter", counter)
        app_id = f"APP-{counter:04d}"
        record = {
            "id": app_id,
            "user_id": user.id,
            "role_id": session["role_id"],
            "role_name": session["role_name"],
            "answers": session["answers"],
            "created_at": _now_iso(),
            "status": "pending",
            "reviewed_by": None,
            "reviewed_at": None,
        }
        recs = get_apply_records(self.bot, guild_id)
        recs[app_id] = record
        await self.bot.config.set(guild_id, "apply_records", recs, immediate=True)
        review_ch_id = self.bot.config.get(guild_id, "apply_review_channel_id")
        review_ch = guild.get_channel(int(review_ch_id)) if review_ch_id else None
        if review_ch:
            embed = build_apply_review_embed(guild, record)
            view = ApplyReviewView(self.bot, app_id, guild_id)
            msg = await review_ch.send(embed=embed, view=view)
            record["review_channel_id"] = review_ch.id
            record["review_message_id"] = msg.id
            recs[app_id] = record
            await self.bot.config.set(guild_id, "apply_records", recs, immediate=True)
        log_id = self.bot.config.get(guild_id, "apply_log_channel_id")
        log_ch = guild.get_channel(int(log_id)) if log_id else None
        if log_ch:
            try:
                await log_ch.send(embed=discord.Embed(title="Application Submitted", description=f"{user.mention} applied for **{session['role_name']}** ({app_id})", color=0x5865F2))
            except Exception:
                pass
        try:
            await user.send(embed=discord.Embed(title="Application submitted.", description="Your application has been submitted and is now being reviewed.", color=0x57F287))
        except Exception:
            pass

    @commands.hybrid_command(name="apply", description="Open the role application panel in DMs")
    @commands.guild_only()
    async def apply(self, ctx: commands.Context):
        if not self.bot.config.get(ctx.guild.id, "apply_enabled", False):
            return await _reply(ctx, "Applications are currently closed.", ephemeral=True)
        open_role_ids = get_open_apply_roles(self.bot, ctx.guild.id)
        open_roles = [ctx.guild.get_role(rid) for rid in open_role_ids]
        open_roles = [r for r in open_roles if r and r < ctx.guild.me.top_role]
        if not open_roles:
            return await _reply(ctx, "No roles are open for applications.", ephemeral=True)
        embed = build_apply_panel_embed(self.bot, ctx.guild, open_roles)
        view = ApplyDMPanelView(self.bot, ctx.guild, open_roles)
        if ctx.interaction is not None:
            await ctx.interaction.response.send_message(embed=embed, view=view, ephemeral=True)
        else:
            await ctx.send(embed=embed, view=view)

    @commands.hybrid_command(name="apply-panel", aliases=["apply_panel"], description="Send the DM application panel")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(channel="Optional channel for the panel")
    async def apply_panel(self, ctx: commands.Context, channel: discord.TextChannel | None = None):
        target = channel or ctx.channel
        open_role_ids = get_open_apply_roles(self.bot, ctx.guild.id)
        open_roles = [ctx.guild.get_role(rid) for rid in open_role_ids]
        open_roles = [r for r in open_roles if r and r < ctx.guild.me.top_role]
        if not open_roles:
            return await _reply(ctx, "No roles open for applications.", ephemeral=True)
        embed = build_apply_panel_embed(self.bot, ctx.guild, open_roles)
        view = ApplyDMPanelView(self.bot, ctx.guild, open_roles)
        await target.send(embed=embed, view=view)
        await _reply(ctx, f"Application panel sent to {target.mention}.", ephemeral=True)

    @commands.hybrid_command(name="apply-setup", aliases=["apply_setup"], description="Configure the application system")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def apply_setup(self, ctx: commands.Context):
        view = ApplySetupView(self.bot, ctx.guild)
        await ctx.send(embed=view.build_embed(), view=view)

    @commands.hybrid_command(name="apply-preset", aliases=["apply_preset"], description="Apply question presets for Trial Mod, Moderator, Admin, Helper, Partner")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def apply_preset(self, ctx: commands.Context):
        presets = default_role_presets()
        per_role = dict(self.bot.config.get(ctx.guild.id, "apply_role_questions") or {})
        open_roles = list(get_open_apply_roles(self.bot, ctx.guild.id))
        matched = []
        for role in ctx.guild.roles:
            lname = role.name.lower()
            for key, qs in presets.items():
                if key in lname:
                    per_role[str(role.id)] = [{"label": q["q"][:45], "placeholder": q["ph"][:100], "required": True} for q in qs]
                    if role.id not in open_roles and len(open_roles) < APPLY_MAX_ROLES_OPEN:
                        open_roles.append(role.id)
                    matched.append(role.mention)
        await self.bot.config.set(ctx.guild.id, "apply_role_questions", per_role)
        await self.bot.config.set(ctx.guild.id, "apply_open_roles", open_roles)
        if not matched:
            return await _reply(ctx, "No roles containing Trial Mod, Moderator, Admin, Helper, or Partner found.", ephemeral=True)
        await _reply(ctx, f"Preset applied to: {', '.join(matched)}", ephemeral=True)

    @commands.hybrid_command(name="apply-roles", aliases=["apply_roles"], description="View open application roles")
    @commands.guild_only()
    async def apply_roles(self, ctx: commands.Context):
        open_role_ids = get_open_apply_roles(self.bot, ctx.guild.id)
        roles = [ctx.guild.get_role(r) for r in open_role_ids if ctx.guild.get_role(r)]
        lines = [f"{r.mention} — {len(get_apply_questions(self.bot, ctx.guild.id, r.id))} Q [{'custom' if has_custom_role_questions(self.bot, ctx.guild.id, r.id) else 'preset/default'}]" for r in roles]
        embed = discord.Embed(title="Open Application Roles", description="\n".join(lines) if lines else "None open.", color=0x5865F2)
        await ctx.send(embed=embed)

    @commands.hybrid_command(name="apply-questions", aliases=["apply_questions"], description="Manage per-role application questions")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def apply_questions(self, ctx: commands.Context):
        view = ApplyRoleQuestionManagerView(self.bot, ctx.guild)
        await ctx.send(embed=view.build_embed(), view=view)

    @commands.hybrid_command(name="apply-status", aliases=["apply_status"], description="Check your applications")
    @commands.guild_only()
    async def apply_status(self, ctx: commands.Context):
        recs = get_apply_records(self.bot, ctx.guild.id)
        user_apps = [(aid, rec) for aid, rec in recs.items() if rec.get("user_id") == ctx.author.id]
        if not user_apps:
            return await _reply(ctx, "You have no applications.", ephemeral=True)
        user_apps.sort(key=lambda x: x[1].get("created_at", ""), reverse=True)
        lines = [f"**{aid}** — {rec.get('role_name', 'Unknown')} — {rec.get('status', 'pending').title()}" for aid, rec in user_apps[:10]]
        await ctx.send(embed=discord.Embed(title="Your Applications", description="\n".join(lines), color=0x5865F2), ephemeral=True)

    @commands.hybrid_command(name="apply-pending", aliases=["apply_pending"], description="List pending applications")
    @commands.guild_only()
    @commands.has_permissions(manage_roles=True)
    @app_commands.default_permissions(manage_roles=True)
    async def apply_pending(self, ctx: commands.Context):
        recs = get_apply_records(self.bot, ctx.guild.id)
        pending = [(aid, rec) for aid, rec in recs.items() if rec.get("status") == "pending"]
        if not pending:
            return await _reply(ctx, "No pending applications.", ephemeral=True)
        pending.sort(key=lambda x: x[1].get("created_at", ""))
        lines = [f"**{aid}** — <@{rec.get('user_id')}> — {rec.get('role_name', 'Unknown')}" for aid, rec in pending[:20]]
        await ctx.send(embed=discord.Embed(title=f"Pending Applications ({len(pending)})", description="\n".join(lines), color=0x5865F2), ephemeral=True)


_REVIEW_FORMAT_RE = re.compile(
    r"(?is)^\s*(?:\*{1,2})?name(?:\*{1,2})?\s*:\s*(.+?)\s*(?:\r?\n|$)"
    r"(?:\s*(?:\*{1,2})?rate(?:\*{1,2})?\s*:\s*(\d{1,2}\s*/\s*10|\d{1,2})[^\r\n]*)?"
    r"(?:\s*(?:\*{1,2})?reason(?:\*{1,2})?\s*:\s*(.+))?",
)

_STRICT_REVIEW_RE = re.compile(
    r"(?im)^[ \t]*(?:\*{1,2})?name(?:\*{1,2})?\s*:\s*(.+?)[ \t]*\r?\n"
    r"[ \t]*(?:\*{1,2})?rate(?:\*{1,2})?\s*:\s*(\d{1,2}\s*/\s*10|\d{1,2})[^\r\n]*\r?\n"
    r"[ \t]*(?:\*{1,2})?reason(?:\*{1,2})?\s*:\s*(.+)",
    re.DOTALL,
)


def get_review_channels(bot: commands.Bot, guild_id: int) -> dict:
    data = bot.config.get(guild_id, "review_channels")
    return dict(data) if isinstance(data, dict) else {}


async def save_review_channels(bot: commands.Bot, guild_id: int, data: dict):
    await bot.config.set(guild_id, "review_channels", data)


def _review_slug(name: str) -> str:
    return _slugify_ticket_id(name) or "review"


def _default_review_instructions(slug: str, label: str) -> str:
    topic_slug = _review_slug(slug or label)
    return (
        f"Other message that is not related to {topic_slug}-reviews will be removed/deleted.\n"
        "-medinaaaaa"
    )


def build_review_guide_content_and_embed(label: str, slug: str | None = None) -> tuple[str, discord.Embed]:
    topic_slug = _review_slug(slug or label)
    content = (
        "__FORMAT__:\n\n"
        f"{label} Review\n"
        "**Name:**\n"
        "**Rate:** /10\n"
        "**Reason:**"
    )
    embed = discord.Embed(
        description=(
            "**Drop your review so it can help staff to discuss and help to improve.**\n\n"
            f"Other message that is not related to {topic_slug}-reviews will be removed/deleted.\n"
            "-medinaaaaa"
        ),
        color=0x2B2D31,
    )
    embed.set_image(url=REVIEW_IMAGE_URL)
    return content, embed


def parse_review_message(content: str) -> tuple[str, str, str] | None:
    """Parse review fields in plain, bold, multiline, or single-line format."""
    if not content or not content.strip():
        return None

    # Accept labels such as:
    # Example formats are accepted whether labels are bold or plain,
    # and whether fields are on separate lines or one line.
    # **Name**: @user **Rate**: 6/10 **Reason**: text
    label_pattern = re.compile(
        r"(?i)(?<![A-Za-z0-9_])\*{0,2}\s*(name|rate|reason)\s*\*{0,2}\s*:\s*"
    )
    matches = list(label_pattern.finditer(content))
    if len(matches) < 3:
        return None

    fields: dict[str, str] = {}
    for index, match in enumerate(matches):
        field = match.group(1).lower()
        value_start = match.end()
        value_end = matches[index + 1].start() if index + 1 < len(matches) else len(content)
        value = content[value_start:value_end].strip()
        # Remove markdown markers surrounding a value without damaging mentions.
        value = re.sub(r"^\*+|\*+$", "", value).strip()
        if field not in fields or field == "reason":
            if field == "reason" and fields.get("reason"):
                fields["reason"] += "\n" + value
            else:
                fields[field] = value

    name_val = fields.get("name", "").strip()
    rate_raw = fields.get("rate", "").strip()
    reason_val = fields.get("reason", "").strip()

    # Trim line breaks/spacing left around fields when labels share a message.
    name_val = name_val.strip(" *\t\r\n")
    rate_raw = rate_raw.strip(" *\t\r\n")
    reason_val = reason_val.strip(" *\t\r\n")

    rate_match = re.fullmatch(r"(10|[1-9])\s*(?:/\s*10)?", rate_raw)
    if not name_val or not reason_val or not rate_match:
        return None

    return name_val, f"{rate_match.group(1)}/10", reason_val


class ReviewMessageRateSelect(discord.ui.Select):
    def __init__(self, bot: commands.Bot, slug: str, label: str):
        self.bot = bot
        self.slug = slug
        self.label = label
        options = [
            discord.SelectOption(
                label=f"{n}/10",
                value=str(n),
                description="Perfect" if n >= 9 else "Good" if n >= 7 else "Average" if n >= 5 else "Low",
            )
            for n in range(10, 0, -1)
        ]
        super().__init__(
            placeholder="7/10",
            min_values=1,
            max_values=1,
            options=options,
            custom_id=f"review_msg_rate:{slug}"[:100],
            row=0,
        )

    async def callback(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild or not interaction.message:
            return
        rate = int(self.values[0])
        lines = (interaction.message.content or "").splitlines()
        updated_lines = []
        replaced = False
        for line in lines:
            if re.match(r"^[ \t]*(?:\*{1,2})?rate(?:\*{1,2})?\s*:", line, flags=re.IGNORECASE):
                updated_lines.append(f"Rate: {rate}/10")
                replaced = True
            else:
                updated_lines.append(line)
        if not replaced:
            updated_lines.append(f"Rate: {rate}/10")

        updated_content = "\n".join(updated_lines).strip()[:2000]
        try:
            await interaction.message.edit(content=updated_content)
        except Exception:
            return await interaction.response.send_message("Could not update rating on that message.", ephemeral=True)

        log_id = self.bot.config.get(guild.id, "review_log_channel_id")
        log_ch = guild.get_channel(int(log_id)) if log_id else None
        if log_ch:
            log_embed = discord.Embed(
                title="Review Rated",
                description=(
                    f"Type: **{self.label}**\n"
                    f"Updated By: {interaction.user.mention} (`{interaction.user.id}`)\n"
                    f"Rate: **{rate}/10**\n"
                    f"Message: [Jump to Review]({interaction.message.jump_url})"
                ),
                color=0x5865F2,
                timestamp=discord.utils.utcnow(),
            )
            try:
                await log_ch.send(embed=log_embed)
            except Exception:
                pass

        await interaction.response.send_message(f"Set rating to **{rate}/10**.", ephemeral=True)


class ReviewMessageRateView(discord.ui.View):
    def __init__(self, bot: commands.Bot, slug: str, label: str):
        super().__init__(timeout=None)
        self.add_item(ReviewMessageRateSelect(bot, slug, label))


class ReviewBatchFollowUpView(discord.ui.View):
    def __init__(self, bot, guild: discord.Guild):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild = guild

    @discord.ui.button(label="Create Another", style=discord.ButtonStyle.success)
    async def create_another(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(ReviewCreateModal(self.bot, self.guild))


class ReviewCreateModal(discord.ui.Modal, title="Create or Rename Review Type"):
    def __init__(self, bot, guild, target_slug: str | None = None):
        self.bot = bot
        self.guild = guild
        self.target_slug = target_slug
        super().__init__()
        existing = get_review_channels(bot, guild.id).get(target_slug, {}) if target_slug else {}
        default_instr = existing.get("instructions") or _default_review_instructions(
            target_slug or existing.get("label", "review"),
            existing.get("label", "Review"),
        )
        self.name_input = discord.ui.TextInput(
            label="Review Name(s) (Comma or Newline)",
            placeholder="e.g. Staff, Community, Builder, Support",
            style=discord.TextStyle.paragraph if not target_slug else discord.TextStyle.short,
            default=existing.get("label", ""),
            max_length=400 if not target_slug else 40,
        )
        self.instructions_input = discord.ui.TextInput(
            label="Instructions Sent After Messages",
            placeholder="Sent after every message in the review channel",
            style=discord.TextStyle.paragraph,
            default=default_instr,
            max_length=400,
        )
        self.add_item(self.name_input)
        self.add_item(self.instructions_input)

    async def on_submit(self, interaction: discord.Interaction):
        raw_text = (self.name_input.value or "").strip()
        if not raw_text:
            return await interaction.response.send_message("Name is required.", ephemeral=True)

        channels = get_review_channels(self.bot, self.guild.id)
        custom_instr = (self.instructions_input.value or "").strip()

        if self.target_slug and self.target_slug in channels:
            label = raw_text[:40]
            new_slug = _review_slug(label)
            old_entry = channels.pop(self.target_slug)
            instructions = custom_instr or _default_review_instructions(new_slug, label)
            channels[new_slug] = {
                "label": label,
                "channel_id": old_entry.get("channel_id"),
                "instructions": instructions,
            }
            await save_review_channels(self.bot, self.guild.id, channels)
            self.bot.add_view(ReviewMessageRateView(self.bot, new_slug, label))
            if interaction.message and interaction.message.embeds and interaction.message.embeds[0].title == "Review Setup":
                view = ReviewSetupView(self.bot, self.guild, selected_slug=new_slug)
                await interaction.response.edit_message(embed=view.build_embed(), view=view)
                await interaction.followup.send(f"Renamed review type to **{label}** (`{new_slug}`).", ephemeral=True)
            else:
                await interaction.response.send_message(f"Renamed review type to **{label}** (`{new_slug}`).", ephemeral=True)
            return

        raw_names = re.split(r"[,\n]+", raw_text)
        labels = [n.strip()[:40] for n in raw_names if n.strip()]
        if not labels:
            return await interaction.response.send_message("Provide at least one valid review name.", ephemeral=True)

        created: list[str] = []
        last_slug = None
        for label in labels:
            slug = _review_slug(label)
            existing = channels.get(slug, {})
            instructions = custom_instr or _default_review_instructions(slug, label)
            channels[slug] = {
                "label": label,
                "channel_id": existing.get("channel_id"),
                "instructions": instructions,
            }
            self.bot.add_view(ReviewMessageRateView(self.bot, slug, label))
            created.append(f"**{label}** (`{slug}`)")
            last_slug = slug

        await save_review_channels(self.bot, self.guild.id, channels)
        summary = ", ".join(created)

        if interaction.message and interaction.message.embeds and interaction.message.embeds[0].title == "Review Setup":
            view = ReviewSetupView(self.bot, self.guild, selected_slug=last_slug)
            await interaction.response.edit_message(embed=view.build_embed(), view=view)
            await interaction.followup.send(
                f"Saved {len(created)} review type(s): {summary}.",
                view=ReviewBatchFollowUpView(self.bot, self.guild),
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                f"Saved {len(created)} review type(s): {summary}. Use `/review-setup` to pick channels.",
                view=ReviewBatchFollowUpView(self.bot, self.guild),
                ephemeral=True,
            )


class ReviewTypeChooseSelect(discord.ui.Select):
    def __init__(self, bot, guild, selected_slug: str | None = None):
        self.bot = bot
        self.guild = guild
        channels = get_review_channels(bot, guild.id)
        options = [
            discord.SelectOption(
                label=entry.get("label", slug.title())[:100],
                value=slug[:100],
                description=f"Selected ({slug})"[:100] if slug == selected_slug else f"Choose {entry.get('label', slug.title())} ({slug})"[:100],
                default=(slug == selected_slug),
            )
            for slug, entry in list(channels.items())[:25]
        ] or [discord.SelectOption(label="No review types", value="none", description="Create one first")]
        super().__init__(
            placeholder="Choose a review type...",
            min_values=1,
            max_values=1,
            options=options,
            row=2,
        )

    async def callback(self, interaction: discord.Interaction):
        chosen = self.values[0]
        if chosen == "none":
            return await interaction.response.send_message("No review types to choose.", ephemeral=True)
        view = ReviewSetupView(self.bot, self.guild, selected_slug=chosen)
        await interaction.response.edit_message(embed=view.build_embed(), view=view)


class ReviewChannelPick(discord.ui.ChannelSelect):
    def __init__(self, bot, guild, slug: str, row: int, selected_slug: str | None = None):
        self.bot = bot
        self.guild = guild
        self.slug = slug
        self.selected_slug = selected_slug
        channels = get_review_channels(bot, guild.id)
        label = channels.get(slug, {}).get("label", slug.title())
        super().__init__(
            placeholder=f"Select channel for {label}...",
            channel_types=[discord.ChannelType.text],
            row=row,
        )

    async def callback(self, interaction: discord.Interaction):
        channels = get_review_channels(self.bot, self.guild.id)
        if self.slug not in channels:
            channels[self.slug] = {
                "label": self.slug.title(),
                "channel_id": None,
                "instructions": _default_review_instructions(self.slug, self.slug.title()),
            }
        ch = self.values[0]
        channels[self.slug]["channel_id"] = ch.id
        await save_review_channels(self.bot, self.guild.id, channels)
        view = ReviewSetupView(self.bot, self.guild, selected_slug=self.selected_slug)
        await interaction.response.edit_message(embed=view.build_embed(), view=view)
        await interaction.followup.send(f"{channels[self.slug]['label']} channel set to {ch.mention}.", ephemeral=True)


class ReviewLogSelect(discord.ui.ChannelSelect):
    def __init__(self, bot, guild, selected_slug: str | None = None):
        self.bot = bot
        self.guild = guild
        self.selected_slug = selected_slug
        super().__init__(placeholder="Select Review Log Channel...", channel_types=[discord.ChannelType.text], row=3)

    async def callback(self, interaction: discord.Interaction):
        ch = self.values[0]
        await self.bot.config.set(self.guild.id, "review_log_channel_id", ch.id)
        view = ReviewSetupView(self.bot, self.guild, selected_slug=self.selected_slug)
        await interaction.response.edit_message(embed=view.build_embed(), view=view)
        await interaction.followup.send(f"Review logs routed to {ch.mention}.", ephemeral=True)


class ReviewSetupView(discord.ui.View):
    def __init__(self, bot, guild, selected_slug: str | None = None):
        super().__init__(timeout=300)
        self.bot = bot
        self.guild = guild
        channels = get_review_channels(bot, guild.id)
        if selected_slug and selected_slug not in channels:
            selected_slug = None
        if selected_slug is None and channels:
            selected_slug = next(iter(channels.keys()))
        self.selected_slug = selected_slug
        self._build()

    def _build(self):
        for child in list(self.children):
            self.remove_item(child)
        channels = get_review_channels(self.bot, self.guild.id)
        row = 0
        for slug in list(channels.keys())[:2]:
            self.add_item(ReviewChannelPick(self.bot, self.guild, slug, row, selected_slug=self.selected_slug))
            row += 1
        self.add_item(ReviewTypeChooseSelect(self.bot, self.guild, selected_slug=self.selected_slug))
        self.add_item(ReviewLogSelect(self.bot, self.guild, selected_slug=self.selected_slug))

        new_btn = discord.ui.Button(label="New Review Type", style=discord.ButtonStyle.success, row=4)
        new_btn.callback = self._new_type_cb
        self.add_item(new_btn)

        rename_btn = discord.ui.Button(
            label="Rename Selected",
            style=discord.ButtonStyle.secondary,
            disabled=not bool(self.selected_slug),
            row=4,
        )
        rename_btn.callback = self._rename_selected_cb
        self.add_item(rename_btn)

        remove_btn = discord.ui.Button(
            label="Remove Review Type",
            style=discord.ButtonStyle.danger,
            disabled=not bool(self.selected_slug),
            row=4,
        )
        remove_btn.callback = self._remove_selected_cb
        self.add_item(remove_btn)

        post_btn = discord.ui.Button(
            label="Posting Review",
            style=discord.ButtonStyle.primary,
            disabled=not bool(self.selected_slug),
            row=4,
        )
        post_btn.callback = self._posting_review_cb
        self.add_item(post_btn)

    async def _new_type_cb(self, interaction: discord.Interaction):
        await interaction.response.send_modal(ReviewCreateModal(self.bot, self.guild))

    async def _rename_selected_cb(self, interaction: discord.Interaction):
        if not self.selected_slug:
            return await interaction.response.send_message("Choose a review type first.", ephemeral=True)
        await interaction.response.send_modal(ReviewCreateModal(self.bot, self.guild, target_slug=self.selected_slug))

    async def _remove_selected_cb(self, interaction: discord.Interaction):
        if not self.selected_slug:
            return await interaction.response.send_message("Choose a review type first.", ephemeral=True)
        channels = get_review_channels(self.bot, self.guild.id)
        removed_entry = channels.pop(self.selected_slug, None)
        if not removed_entry:
            return await interaction.response.send_message("Review type not found.", ephemeral=True)
        await save_review_channels(self.bot, self.guild.id, channels)
        removed_label = removed_entry.get("label", self.selected_slug.title())
        next_slug = next(iter(channels.keys()), None)
        view = ReviewSetupView(self.bot, self.guild, selected_slug=next_slug)
        await interaction.response.edit_message(embed=view.build_embed(), view=view)
        await interaction.followup.send(f"Removed review type **{removed_label}**.", ephemeral=True)

    async def _posting_review_cb(self, interaction: discord.Interaction):
        if not self.selected_slug:
            return await interaction.response.send_message("Choose a review type first.", ephemeral=True)
        channels = get_review_channels(self.bot, self.guild.id)
        entry = channels.get(self.selected_slug)
        if not entry:
            return await interaction.response.send_message("Review type not found.", ephemeral=True)

        ch_id = entry.get("channel_id")
        target = self.guild.get_channel(int(ch_id)) if ch_id else None
        if not target:
            return await interaction.response.send_message(
                "Select a channel for this review type first in the setup menu.",
                ephemeral=True,
            )

        label = entry.get("label", self.selected_slug.title())
        content, embed = build_review_guide_content_and_embed(label, slug=self.selected_slug)

        try:
            sent_msg = await target.send(content=content, embed=embed)
        except Exception:
            return await interaction.response.send_message(
                f"Failed to send the review format message in {target.mention}.",
                ephemeral=True,
            )

        log_id = self.bot.config.get(self.guild.id, "review_log_channel_id")
        log_ch = self.guild.get_channel(int(log_id)) if log_id else None
        if log_ch:
            log_embed = discord.Embed(
                title="Review Guide Posted",
                description=(
                    f"Type: **{label}**\n"
                    f"Posted By: {interaction.user.mention} (`{interaction.user.id}`)\n"
                    f"Channel: {target.mention}\n"
                    f"Message: [Jump to Message]({sent_msg.jump_url})"
                ),
                color=0x5865F2,
                timestamp=discord.utils.utcnow(),
            )
            try:
                await log_ch.send(embed=log_embed)
            except Exception:
                pass

        await interaction.response.send_message(
            f"Sent the **{label}** review format message to {target.mention}.",
            ephemeral=True,
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message("Manage Server permission required.", ephemeral=True)
            return False
        return True

    def build_embed(self) -> discord.Embed:
        channels = get_review_channels(self.bot, self.guild.id)
        lines = []
        for slug, entry in channels.items():
            ch = self.guild.get_channel(int(entry["channel_id"])) if entry.get("channel_id") else None
            marker = " (selected)" if slug == self.selected_slug else ""
            lines.append(f"**{entry.get('label', slug.title())}** (`{slug}`){marker} → {ch.mention if ch else 'Not set'}")
        log_id = self.bot.config.get(self.guild.id, "review_log_channel_id")
        log_ch = self.guild.get_channel(int(log_id)) if log_id else None
        embed = discord.Embed(
            title="Review Setup",
            description="\n".join(lines) if lines else "No review types yet. Click **New Review Type**.",
            color=0x2B2D31,
        )
        embed.add_field(name="Review Log Channel", value=log_ch.mention if log_ch else "Not set", inline=False)
        return embed


class ReviewCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._channel_msg_counts: dict[int, int] = {}

    def register_persistent_views(self):
        for gid_str, gdata in self.bot.config.data.items():
            if not isinstance(gdata, dict):
                continue
            channels = gdata.get("review_channels") or {}
            if not isinstance(channels, dict):
                continue
            for slug, entry in channels.items():
                label = entry.get("label", slug.title())
                self.bot.add_view(ReviewMessageRateView(self.bot, slug, label))

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if not message.guild or message.author.bot:
            return
        channels = get_review_channels(self.bot, message.guild.id)
        matched = None
        for slug, entry in channels.items():
            if entry.get("channel_id") and int(entry["channel_id"]) == message.channel.id:
                matched = (slug, entry)
                break
        if not matched:
            return
        slug, entry = matched
        label = entry.get("label", slug.title())

        instructions = entry.get("instructions") or _default_review_instructions(slug, label)
        parsed = parse_review_message(message.content)

        if not parsed:
            try:
                await message.delete()
            except Exception as e:
                print(f"[ReviewCog] Could not delete message in {message.channel.id}: {e}")
            try:
                await message.channel.send(content=f"{message.author.mention}\n{instructions}")
            except Exception as e:
                print(f"[ReviewCog] Could not send instructions in {message.channel.id}: {e}")
        else:
            name_val, rate_val, reason_val = parsed
            # Discord does not allow bots to edit messages authored by members.
            # Keep the original review untouched; record it in the configured log channel.
            log_id = self.bot.config.get(message.guild.id, "review_log_channel_id")
            log_ch = message.guild.get_channel(int(log_id)) if log_id else None
            if log_ch:
                log_embed = discord.Embed(
                    title="Review Detected",
                    description=(
                        f"Type: **{label}**\n"
                        f"Author: {message.author.mention} (`{message.author.id}`)\n"
                        f"Channel: {message.channel.mention}\n"
                        f"Name: **{name_val}**\n"
                        f"Rate: **{rate_val}**\n"
                        f"Reason: {reason_val}\n"
                        f"Message: [Jump to Review]({message.jump_url})"
                    ),
                    color=0x5865F2,
                    timestamp=discord.utils.utcnow(),
                )
                try:
                    await log_ch.send(embed=log_embed)
                except Exception as e:
                    print(f"[ReviewCog] Could not send log embed: {e}")

        next_count = self._channel_msg_counts.get(message.channel.id, 0) + 1
        if next_count >= 2:
            self._channel_msg_counts[message.channel.id] = 0
            guide_content, guide_embed = build_review_guide_content_and_embed(label, slug=slug)
            try:
                await message.channel.send(content=guide_content, embed=guide_embed)
            except Exception as e:
                print(f"[ReviewCog] Could not resend guide: {e}")
        else:
            self._channel_msg_counts[message.channel.id] = next_count

    @commands.hybrid_command(name="review-setup", aliases=["review_setup"], description="Configure review types, channels, and log channel")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def review_setup(self, ctx: commands.Context):
        if not get_review_channels(self.bot, ctx.guild.id):
            await save_review_channels(self.bot, ctx.guild.id, {
                "staff": {
                    "label": "Staff",
                    "channel_id": None,
                    "instructions": _default_review_instructions("staff", "Staff"),
                },
                "community": {
                    "label": "Community",
                    "channel_id": None,
                    "instructions": _default_review_instructions("community", "Community"),
                },
            })
        view = ReviewSetupView(self.bot, ctx.guild)
        await ctx.send(embed=view.build_embed(), view=view)

    @commands.hybrid_command(name="review-create", aliases=["review_create"], description="Create one or more custom review types")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def review_create(self, ctx: commands.Context, names: str | None = None):
        if names:
            raw_names = re.split(r"[,\n]+", names)
            labels = [n.strip()[:40] for n in raw_names if n.strip()]
            if not labels:
                return await _reply(ctx, "Provide at least one valid review name.", ephemeral=True)
            channels = get_review_channels(self.bot, ctx.guild.id)
            created = []
            for label in labels:
                slug = _review_slug(label)
                existing = channels.get(slug, {})
                channels[slug] = {
                    "label": label,
                    "channel_id": existing.get("channel_id"),
                    "instructions": existing.get("instructions") or _default_review_instructions(slug, label),
                }
                self.bot.add_view(ReviewMessageRateView(self.bot, slug, label))
                created.append(f"**{label}** (`{slug}`)")
            await save_review_channels(self.bot, ctx.guild.id, channels)
            view = ReviewBatchFollowUpView(self.bot, ctx.guild) if ctx.interaction is not None else None
            return await _reply(
                ctx,
                f"Saved {len(created)} review type(s): {', '.join(created)}. Use `/review-setup` to pick channels.",
                view=view,
                ephemeral=True,
            )

        if ctx.interaction is not None:
            await ctx.interaction.response.send_modal(ReviewCreateModal(self.bot, ctx.guild))
        else:
            await _reply(ctx, "Pass names like `!review-create Staff, Builder, Support` or use `/review-create`.", ephemeral=True)

    @commands.hybrid_command(name="review-log", aliases=["review_log"], description="Set or view the Review Log channel")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(channel="Optional channel for review logs")
    async def review_log(self, ctx: commands.Context, channel: discord.TextChannel | None = None):
        if channel:
            await self.bot.config.set(ctx.guild.id, "review_log_channel_id", channel.id)
            return await _reply(ctx, f"Review logs routed to {channel.mention}.", ephemeral=True)
        log_id = self.bot.config.get(ctx.guild.id, "review_log_channel_id")
        log_ch = ctx.guild.get_channel(int(log_id)) if log_id else None
        await ctx.send(embed=discord.Embed(title="Review Log Channel", description=f"Current: {log_ch.mention if log_ch else 'Not set'}", color=0x2B2D31))


async def setup(bot: commands.Bot):
    cog = ReviewCog(bot)
    await bot.add_cog(cog)
    cog.register_persistent_views()

async def log_owner_event(bot: commands.Bot, guild: discord.Guild, title: str, color: int, fields: list[tuple[str, str]]):
    log_id = bot.config.get(guild.id, "owner_log_channel_id")
    if not log_id:
        return
    ch = guild.get_channel(int(log_id))
    if not ch:
        return
    embed = discord.Embed(title=title, color=color, timestamp=discord.utils.utcnow())
    for name, val in fields:
        sval = str(val)
        embed.add_field(name=name, value=sval[:1024] or "None", inline=len(sval) <= 60)
    try:
        await ch.send(embed=embed)
    except Exception:
        pass


class OwnerTicketControlView(discord.ui.View):
    def __init__(self, bot: commands.Bot):
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="Close Request", style=discord.ButtonStyle.danger, emoji="🔒", custom_id="owner_ticket:close", row=0)
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = interaction.guild
        if not guild:
            return
        meta_all = dict(self.bot.config.get(guild.id, "owner_tickets") or {})
        ch_key = str(interaction.channel.id)
        meta = meta_all.get(ch_key)
        opener_id = meta.get("user_id") if meta else None
        is_owner = interaction.user.guild_permissions.administrator
        role_id = self.bot.config.get(guild.id, "owner_role_id")
        if role_id:
            r = guild.get_role(int(role_id))
            if r and r in interaction.user.roles:
                is_owner = True
        if not is_owner and opener_id != interaction.user.id:
            return await interaction.response.send_message("Only the owner or ticket opener can close.", ephemeral=True)
        await interaction.response.send_message("Closing owner request in 3 seconds...", ephemeral=True)
        if meta:
            meta["status"] = "closed"
            meta["closed_by"] = interaction.user.id
            meta["closed_at"] = _now_iso()
            meta_all[ch_key] = meta
            await self.bot.config.set(guild.id, "owner_tickets", meta_all)
            await self.bot.config.set(guild.id, f"owner_apply_open_{meta['user_id']}", None, immediate=True)
        await log_owner_event(self.bot, guild, "🔒 Owner Request Closed", 0xED4245, [
            ("Ticket", f"Owner Application {meta.get('number', 0)} ({interaction.channel.name})" if meta else interaction.channel.name),
            ("Opened By", f"<@{opener_id}>" if opener_id else "Unknown"),
            ("Closed By", f"{interaction.user.mention} ({interaction.user.id})"),
            ("Channel ID", interaction.channel.id),
        ])
        await asyncio.sleep(3)
        try:
            await interaction.channel.delete(reason=f"Owner ticket closed by {interaction.user}")
        except Exception:
            pass


class OwnerApplyPanelView(discord.ui.View):
    def __init__(self, bot: commands.Bot):
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="Apply to Owner", style=discord.ButtonStyle.primary, emoji="👑", custom_id="owner_apply:open", row=0)
    async def open_owner_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        cog = interaction.client.get_cog("OwnerCog")
        if not cog:
            return await interaction.response.send_message("Owner system unavailable.", ephemeral=True)
        await cog.open_owner_application(interaction)


class OwnerSetupView(discord.ui.View):
    def __init__(self, bot: commands.Bot, guild: discord.Guild):
        super().__init__(timeout=300)
        self.bot = bot
        self.guild = guild

    @discord.ui.select(cls=discord.ui.ChannelSelect, placeholder="Select Owner Category", channel_types=[discord.ChannelType.category], row=0)
    async def cat_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        await self.bot.config.set(self.guild.id, "owner_category_id", select.values[0].id)
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.select(cls=discord.ui.ChannelSelect, placeholder="Select Owner Alerts Channel", channel_types=[discord.ChannelType.text], row=1)
    async def alerts_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        await self.bot.config.set(self.guild.id, "owner_alerts_channel_id", select.values[0].id)
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.select(cls=discord.ui.ChannelSelect, placeholder="Select Owner Logs Channel", channel_types=[discord.ChannelType.text], row=2)
    async def logs_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        await self.bot.config.set(self.guild.id, "owner_log_channel_id", select.values[0].id)
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Select Owner Role", min_values=0, max_values=1, row=3)
    async def role_select(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        await self.bot.config.set(self.guild.id, "owner_role_id", select.values[0].id if select.values else None)
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    def build_embed(self) -> discord.Embed:
        cat_id = self.bot.config.get(self.guild.id, "owner_category_id")
        cat = self.guild.get_channel(int(cat_id)) if cat_id else None
        alert_id = self.bot.config.get(self.guild.id, "owner_alerts_channel_id")
        alert_ch = self.guild.get_channel(int(alert_id)) if alert_id else None
        log_id = self.bot.config.get(self.guild.id, "owner_log_channel_id")
        log_ch = self.guild.get_channel(int(log_id)) if log_id else None
        role_id = self.bot.config.get(self.guild.id, "owner_role_id")
        role = self.guild.get_role(int(role_id)) if role_id else None
        embed = discord.Embed(title="👑 Owner Application Setup", description="Pick existing channels and owner role. No channels are created automatically.", color=0xFFD700)
        embed.add_field(name="Owner Ticket Category", value=cat.mention if cat else "Not set", inline=True)
        embed.add_field(name="Owner Alerts Channel", value=alert_ch.mention if alert_ch else "Not set", inline=True)
        embed.add_field(name="Owner Logs Channel", value=log_ch.mention if log_ch else "Not set", inline=True)
        embed.add_field(name="Owner Role", value=role.mention if role else "Not set", inline=True)
        return embed


class OwnerCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def open_owner_application(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return await interaction.response.send_message("Server only.", ephemeral=True)
        existing_id = self.bot.config.get(guild.id, f"owner_apply_open_{interaction.user.id}")
        if existing_id:
            ch = guild.get_channel(int(existing_id))
            if ch:
                return await interaction.response.send_message(f"You already have an open owner request: {ch.mention}", ephemeral=True)
        owner_category_id = self.bot.config.get(guild.id, "owner_category_id")
        parent_cat = guild.get_channel(int(owner_category_id)) if owner_category_id else None
        if not parent_cat or not isinstance(parent_cat, discord.CategoryChannel):
            return await interaction.response.send_message("Owner category not configured. Run /owner-setup first.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        owner_role_id = self.bot.config.get(guild.id, "owner_role_id")
        owner_role = guild.get_role(int(owner_role_id)) if owner_role_id else None
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, manage_channels=True, embed_links=True, attach_files=True),
            interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, attach_files=True),
        }
        if owner_role:
            overwrites[owner_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, manage_messages=True, manage_channels=True)
        counter = int(self.bot.config.get(guild.id, "owner_ticket_counter", 0) or 0) + 1
        await self.bot.config.set(guild.id, "owner_ticket_counter", counter)
        safe_user = _sanitize_channel_part(interaction.user.name, 24)
        ch_name = f"owner-{counter:02d}-{safe_user}"[:95]
        try:
            ticket_ch = await guild.create_text_channel(name=ch_name, category=parent_cat, overwrites=overwrites, topic=f"Owner Application {counter} | Opened by {interaction.user}")
        except discord.Forbidden:
            return await interaction.followup.send("Missing permission to create owner ticket channel.", ephemeral=True)
        except Exception as err:
            return await interaction.followup.send(f"Failed to create owner channel: {err}", ephemeral=True)
        meta_all = dict(self.bot.config.get(guild.id, "owner_tickets") or {})
        meta = {"number": counter, "channel_id": ticket_ch.id, "user_id": interaction.user.id, "created_at": _now_iso(), "status": "open", "closed_by": None, "closed_at": None}
        meta_all[str(ticket_ch.id)] = meta
        await self.bot.config.set(guild.id, "owner_tickets", meta_all)
        await self.bot.config.set(guild.id, f"owner_apply_open_{interaction.user.id}", ticket_ch.id)
        embed = discord.Embed(title=f"👑 Owner Application {counter}", description=f"Hi {interaction.user.mention}, describe your request in detail.\nOnly you and the server owner can see this channel.", color=0xFFD700)
        embed.add_field(name="User", value=f"{interaction.user.mention} ({interaction.user.id})", inline=True)
        embed.add_field(name="Ticket", value=str(counter), inline=True)
        embed.add_field(name="Opened", value=f"<t:{int(datetime.datetime.now(datetime.timezone.utc).timestamp())}:R>", inline=True)
        await ticket_ch.send(content=interaction.user.mention, embed=embed, view=OwnerTicketControlView(self.bot), allowed_mentions=discord.AllowedMentions(users=True))
        alerts_id = self.bot.config.get(guild.id, "owner_alerts_channel_id")
        alerts_ch = guild.get_channel(int(alerts_id)) if alerts_id else None
        if alerts_ch:
            alert_embed = discord.Embed(title="🚨 New Owner Request", description=f"{interaction.user.mention} opened {ticket_ch.mention}.", color=0xFFD700, timestamp=discord.utils.utcnow())
            alert_embed.add_field(name="User ID", value=str(interaction.user.id), inline=True)
            alert_embed.add_field(name="Ticket", value=str(counter), inline=True)
            alert_embed.add_field(name="Channel", value=ticket_ch.mention, inline=True)
            try:
                await alerts_ch.send(content=owner_role.mention if owner_role else None, embed=alert_embed, allowed_mentions=discord.AllowedMentions(roles=True))
            except Exception:
                pass
        await log_owner_event(self.bot, guild, "👑 Owner Request Opened", 0xFFD700, [("Ticket", f"Owner Application {counter} ({ticket_ch.mention})"), ("Opened By", f"{interaction.user.mention} ({interaction.user.id})"), ("Channel ID", ticket_ch.id)])
        await interaction.followup.send(f"Owner request {counter} created: {ticket_ch.mention}", ephemeral=True)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel):
        if not isinstance(channel, discord.TextChannel) or not channel.guild:
            return
        asyncio.create_task(self._handle_owner_channel_delete(channel))

    async def _handle_owner_channel_delete(self, channel: discord.TextChannel):
        guild = channel.guild
        meta_all = dict(self.bot.config.get(guild.id, "owner_tickets") or {})
        ch_key = str(channel.id)
        meta = meta_all.get(ch_key)
        if not meta:
            return
        if meta.get("deleted_logged"):
            meta_all.pop(ch_key, None)
            await self.bot.config.set(guild.id, "owner_tickets", meta_all)
            return
        deleter = None
        try:
            async for entry in guild.audit_logs(limit=15, action=discord.AuditLogAction.channel_delete):
                if getattr(entry.target, "id", None) == channel.id:
                    deleter = entry.user
                    break
        except Exception:
            pass
        meta["deleted_at"] = _now_iso()
        meta["deleted_by"] = deleter.id if deleter else None
        meta["deleted_logged"] = True
        meta_all[ch_key] = meta
        await self.bot.config.set(guild.id, "owner_tickets", meta_all)
        await self.bot.config.set(guild.id, f"owner_apply_open_{meta.get('user_id')}", None)
        if meta.get("status") == "closed" and deleter and self.bot.user and deleter.id == self.bot.user.id:
            return
        await log_owner_event(self.bot, guild, "🗑️ Owner Request Channel Deleted", 0xED4245, [
            ("Ticket", f"Owner Application {meta.get('number', 0)} ({channel.name})"),
            ("Opened By", f"<@{meta.get('user_id')}>"),
            ("Deleted By", f"{deleter.mention} ({deleter.id})" if deleter else "Unknown"),
            ("Status Before Delete", meta.get("status", "open")),
        ])

    @commands.hybrid_command(name="owner-panel", aliases=["owner_panel"], description="Send the Owner Application panel")
    @commands.guild_only()
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(channel="Optional channel for the owner panel")
    async def owner_panel(self, ctx: commands.Context, channel: discord.TextChannel | None = None):
        target = channel or ctx.channel
        embed = discord.Embed(title="👑 Direct Owner Application", description="Submit a private request directly to the server owner.\nExamples: ownership transfer, custom feature requests, partnership deals, urgent disputes.\n\nClick the button below to open a private channel.", color=0xFFD700)
        embed.set_footer(text="Visible only to the owner and you")
        view = OwnerApplyPanelView(self.bot)
        await target.send(embed=embed, view=view)
        await _reply(ctx, f"Owner panel sent to {target.mention}.", ephemeral=True)

    @commands.hybrid_command(name="owner-setup", aliases=["owner_setup"], description="Configure Owner category, alerts, logs, and role")
    @commands.guild_only()
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    async def owner_setup(self, ctx: commands.Context):
        view = OwnerSetupView(self.bot, ctx.guild)
        await ctx.send(embed=view.build_embed(), view=view)

    @commands.hybrid_command(name="owner-logs", aliases=["owner_logs"], description="Set or view the Owner Logs channel")
    @commands.guild_only()
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(channel="Optional channel for owner audit logs")
    async def owner_logs(self, ctx: commands.Context, channel: discord.TextChannel | None = None):
        if channel:
            await self.bot.config.set(ctx.guild.id, "owner_log_channel_id", channel.id)
            return await _reply(ctx, f"Owner logs routed to {channel.mention}.")
        log_id = self.bot.config.get(ctx.guild.id, "owner_log_channel_id")
        log_ch = ctx.guild.get_channel(int(log_id)) if log_id else None
        await ctx.send(embed=discord.Embed(title="👑 Owner Logs Channel", description=f"Current: {log_ch.mention if log_ch else 'Not set'}", color=0xFFD700))

    @commands.hybrid_command(name="owner-requests", aliases=["owner_requests"], description="List open owner requests")
    @commands.guild_only()
    @commands.has_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    async def owner_requests(self, ctx: commands.Context):
        meta_all = self.bot.config.get(ctx.guild.id, "owner_tickets") or {}
        open_reqs = [m for m in meta_all.values() if m.get("status") == "open"]
        if not open_reqs:
            return await _reply(ctx, "No open owner requests.", ephemeral=True)
        open_reqs.sort(key=lambda x: x.get("number", 0))
        lines = [f"**{m.get('number', 0)}** — <#{m.get('channel_id')}> — <@{m.get('user_id')}>" for m in open_reqs[:20]]
        await ctx.send(embed=discord.Embed(title=f"👑 Open Owner Requests ({len(open_reqs)})", description="\n".join(lines), color=0xFFD700))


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
        await self.add_cog(TicketCog(self))
        await self.add_cog(ApplyDMCog(self))
        await self.add_cog(ReviewCog(self))
        await self.add_cog(OwnerCog(self))
        

        self.add_view(TicketControlView(self))
        self.add_view(OwnerApplyPanelView(self))
        self.add_view(OwnerTicketControlView(self))

        for gid_str, gdata in self.config.data.items():
            if not isinstance(gdata, dict):
                continue
            try:
                gid = int(gid_str)
            except ValueError:
                continue
            cats = get_guild_ticket_categories(self, gid)
            self.add_view(TicketPanelView(self, gid, cats))

        apply_cog = self.get_cog("ApplyDMCog")
        if apply_cog:
            apply_cog.register_persistent_views()

        review_cog = self.get_cog("ReviewCog")
        if review_cog:
            review_cog.register_persistent_views()

        await self.tree.sync()

    async def close(self):
        try:
            await self.config.flush()
        except Exception:
            pass
        await super().close()


bot = ZedBot()


@bot.event
async def on_ready():
    print(f"[Zed] online as {bot.user} — prefix {DEFAULT_PREFIX}, slash synced")


@bot.event
async def on_command_error(ctx, err):
    if isinstance(err, commands.CommandNotFound):
        return
    try:
        if isinstance(err, commands.CheckFailure):
            return
        if isinstance(err, commands.MissingPermissions):
            await _reply(ctx, "You don't have permission for that.", ephemeral=True)
        elif isinstance(err, commands.NoPrivateMessage):
            await _reply(ctx, "This command cannot be used in DMs.", ephemeral=True)
        else:
            await _reply(ctx, f"Error: `{err}`", ephemeral=True)
    except discord.NotFound:
        pass


if __name__ == "__main__":
    if not TOKEN:
        raise RuntimeError("ZED_TOKEN is missing. Add it to your .env file.")
    bot.run(TOKEN)
