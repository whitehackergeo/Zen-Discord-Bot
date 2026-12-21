# 🤖 Zed Bot | by whitehackergeo

> Modular, multi-server Discord bot built for server owners who want full control.
> Persistent auto-moderation, DM applications, ticket pipelines, owner alerts, and audit logging — all in one JSON-backed file with zero external databases.

🔗 **Repository:** [https://github.com/whitehackergeo/zed-bot](https://github.com/whitehackergeo/zed-bot)

🤖 Discord Bot Invite: https://discord.com/oauth2/authorize?client_id=1578703001730813992
> If You Like this Bot Function / Open Source / Free | You Can Invite For Your Server For Free Hosting Our 

> ⚠️ Bot In Update Can be Trun off

---

## 🎯 What This Project Does

- 🛡️ Native AutoMod integration with custom regex, keyword filtering, and Python-side fallback enforcement.
- 🎉 Persistent giveaway engine that survives restarts with compressed duration formats (`1m`, `1h`, `1d`).
- 📜 Comprehensive audit logging for every server event (joins, leaves, edits, deletes, voice, roles, channels, invites).
- 👋 Customizable welcome system with autorole and templated DM messages.
- 🎫 Multi-server Ticket System — custom category buttons, private channels named `{ticket-topic}-{userdiscord}`, Claim / Unclaim / Close controls, transcript export, unclaimed reminder loop, and deletion audit logs.
- 📝 DM Application System — step-by-step private questions in DMs, per-role question presets, role assignment on accept, review/deny buttons, and dedicated review + log channels.
- 👑 Owner Application Pipeline — private owner-only request channels with alerts and full owner audit logs.
- 🔨 Staff Commands Lock — moderation commands restricted to staff channel, active tickets, and review channels with command-used / blocked logs.
- ⚙️ Config-driven architecture using a unified JSON store for all guild settings, isolated per server.

---

## 🧩 Core Features

- 🗂️ `main.py` — single-file architecture with all cogs integrated.
- 🔌 `servers-config.json` — persistent storage for all per-server data.
- 🛠️ `ConfigManager` — async-safe configuration handler with debounced atomic writes.
- 📄 `.env` support via `python-dotenv` for secure token management.
- ✅ No database required; runs entirely on local JSON persistence.
- 🏷️ Custom timestamp formatting for giveaways.
- 📄 Automated winner selection and DM delivery for giveaways.
- 🔁 Real-time regex enforcement with toggleable "allow-user" bypasses.
- 🧵 Step-by-step DM application flow with `Cancel Application` button and safe answer escaping.
- 🔐 Per-user, per-guild, and per-ticket locks plus cooldowns for high-traffic multi-server stability.
- 🧹 Automatic cleanup of closed tickets and old application records after TTL expiry.

---

## 📁 Repository Layout

```text
.
├── README.md
├── main.py
├── requirements.txt
├── .env.example
└── servers-config.json
```

---

## 🛠️ Installation & Usage

```powershell
git clone https://github.com/whitehackergeo/zed-bot.git
cd zed-bot
pip install -r requirements.txt
```

**`requirements.txt`:**

```text
discord.py==2.3.2
python-dotenv==1.0.1
aiohttp>=3.9.0
```

**`.env.example`:**

```env
ZED_TOKEN=your_bot_token_here
ZED_PREFIX=!
```

**`servers-config.json` (starts empty):**

```json
{}
```

1. Rename `.env.example` to `.env`.
2. Fill `ZED_TOKEN` and `ZED_PREFIX`.
3. Enable Gateway Intents in the Discord Developer Portal: **Message Content**, **Server Members**, **Voice States**, **Auto Moderation**.
4. Invite the bot with permissions: View Channels, Manage Channels, Manage Roles, Send Messages, Embed Links, Attach Files, Read Message History, Manage Messages, Manage Threads, Pin Messages, Kick Members, Ban Members, Moderate Members, Manage Server, View Audit Log.
5. Run:

```powershell
python main.py
```

---

## ⚙️ Configuration & Commands

Hybrid command system (Slash + Prefix). Every setting is stored per guild in `servers-config.json`.

### AutoMod & Moderation

| Command | Description |
| :--- | :--- |
| `/automods` | Open the full auto-moderation dashboard (Native + Python regex). |
| `/automod_allow_user` | Set or clear the user allowed to bypass bot regex. |
| `/ban` / `/kick` / `/timeout` / `/warning` / `/clear` | Moderation actions with DM notice and log routing. |
| `/staff-cmds [#channel]` | Pick the Staff Commands channel and its command log channel. |

### Audit Logs & Welcome

| Command | Description |
| :--- | :--- |
| `/logs` | Configure audit log channel and event toggles. |
| `/welcome` | Welcome messages, DM template, autorole. |
| `/prefix <new>` | Change server prefix. |
| `/autorole` / `/addrole` / `/removedrole` | Role management. |
| `/giveaway <prize> <duration> [dm]` | Start a timed giveaway. |

### Tickets

| Command | Description |
| :--- | :--- |
| `/ticket-setup` | Configure ticket category, log channel, panel channel, staff roles. |
| `/ticket-panel [#channel]` | Send the Support Center ticket panel. |
| `/ticket-categories` | Add, edit, delete custom ticket button categories. |
| `/ticket-roles [role]` | Set roles that can view, write, and claim tickets. |
| `/ticket-log [#channel]` | Configure ticket log channel and event toggles. |
| `/ticket-staff` | Configure Ticket Alerts channel and unclaimed reminder loop. |
| `/ticket-unclaimed` | List open unclaimed tickets. |

### Applications

| Command | Description |
| :--- | :--- |
| `/apply-setup` | Configure review channel, log channel, open roles, per-role questions. |
| `/apply-panel [#channel]` | Send the public role application panel. |
| `/apply-preset` | Auto-fill Leaker and Moderator question presets. |
| `/apply-questions` | Manage per-role application questions. |
| `/apply-roles` | View open application roles and question counts. |
| `/apply-status` | View your submitted applications. |
| `/apply-pending` | Staff view of all pending applications. |

### Owner

| Command | Description |
| :--- | :--- |
| `/owner-setup` | Configure owner category, alerts channel, logs channel, owner role. |
| `/owner-panel [#channel]` | Send the Direct Owner Application panel. |
| `/owner-logs [#channel]` | Set or view the owner audit log channel. |
| `/owner-requests` | List open owner requests. |

---

## 🎫 Ticket System Flow

1. Run `/ticket-setup` → select **Ticket Creation Category**, **Ticket Log Channel**, **Panel Channel**, and **Staff Roles**.
2. Click **Staff Alerts** → select **Ticket Alerts Channel**, set reminder delay (default `3` min), toggle role pings.
3. Click **Categories** → add or edit ticket buttons (label, emoji, desc, topic slug, style).
4. Run `/ticket-panel #open-ticket` → users click a button to open `{ticket-topic}-{user}` inside the category.
5. Staff use **Claim**, **Unclaim**, and **Close Ticket** buttons inside the ticket.
6. Closing exports a `.txt` transcript to the log channel and deletes the channel after 3 seconds.
7. Manual deletions are audited via Discord Audit Logs and logged with deleter + claim history.

---

## 📝 Application System Flow (DM)

1. Run `/apply-preset` once to fill the 5 Leaker and 5 Moderator questions.
2. Run `/apply-setup` → set Review Channel, Log Channel, Open Roles, toggle **Enabled**.
3. Click **Role Questions** → select a role → edit its 5 question labels per role.
4. Run `/apply-panel #apply` → users pick a role from the dropdown.
5. Bot opens a DM with **Application Started** and sends Q1/5 through Q5/5 one by one with a **Cancel Application** button.
6. User replies in DMs; bot collects answers and posts `Application APP-XXXX` into the Review Channel with **Accept** / **Deny** buttons.
7. Accept assigns the role, sends DM confirmation, and writes an entry to the Log Channel. Deny sends DM denial and logs the decision.

---

## 👑 Owner Application Flow

1. Run `/owner-setup` → pick Owner Category, Owner Alerts Channel, Owner Logs Channel, Owner Role.
2. Run `/owner-panel #owner-apply` → posts the gold **Direct Owner Application** embed with an **Apply to Owner** button.
3. Clicking creates `owner-{counter}-{username}` inside the Owner Category, visible only to opener, bot, and Owner Role.
4. Owner Alerts Channel gets a ping; every open, close, and manual channel delete writes to the Owner Logs Channel.

---

## 🎁 Giveaway Durations

Use compressed formats for ease of use:

- `10m` = 10 minutes
- `2h` = 2 hours
- `7d` = 7 days

---

## ➕ Adding New Features

When extending Zed Bot, follow the cog-based structure in `main.py`:

```python
class NewFeatureCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.hybrid_command(name="new_feature")
    async def new_feature_cmd(self, ctx: commands.Context):
        await ctx.send("Feature active.")
```

Each new feature should:

- 🎯 Use the `ConfigManager` for persistence.
- 🔌 Include error handling for missing permissions.
- 🧵 Use `interaction.response.defer(ephemeral=True)` before long operations.
- 🔐 Scope state by `guild.id` so multi-server isolation stays intact.
- 🧹 Clean up old records in the cog's background loop if the feature stores history.
