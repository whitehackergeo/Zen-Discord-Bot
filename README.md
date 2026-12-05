# 🤖 Zed Bot — by whitehackergeo

[![GitHub](https://img.shields.io/badge/GitHub-whitehackergeo%2Fzed--bot-181717?logo=github)](https://github.com/whitehackergeo/zed-bot)
[![Focus](https://img.shields.io/badge/Focus-Discord%20Automation%20%26%20Moderation-blue)](https://github.com/whitehackergeo/zed-bot)
[![Status](https://img.shields.io/badge/Status-Active-success)](https://github.com/whitehackergeo/zed-bot)

> A modular Discord bot built for server owners who want full control.  
> Goal: provide persistent auto-moderation, robust giveaway engines, and deep audit logging without external dependencies.

🔗 **Repository:** [https://github.com/whitehackergeo/zed-bot](https://github.com/whitehackergeo/Zen-Discord-Bot)

---

## 🎯 What This Project Does

- 🛡️ Native AutoMod integration with custom regex and keyword filtering.
- 🎉 Persistent giveaway engine that survives restarts with compressed duration formats (`1m`, `1h`, `1d`).
- 📜 Comprehensive audit logging for every server event (joins, leaves, edits, deletes, voice states).
- 👋 Customizable welcome system with autorole and templated DM messages.
- ⚙️ Config-driven architecture using a unified JSON store for all guild settings.

---

## 🧩 Core Features

Included in the main build:

- 🗂️ `main.py` — single-file architecture with all cogs integrated.
- 🔌 `servers-config.json` — persistent storage for all server-specific data.
- 🛠️ `ConfigManager` — async-safe configuration handler with file locking.
- 📄 `.env` support via `python-dotenv` for secure token management.

Zed Bot capabilities include:

- ✅ No database required; runs entirely on local JSON persistence.
- 🏷️ Custom timestamp formatting for giveaways (e.g., `4:28/12/5/2026`).
- 📄 Automated winner selection and DM delivery for giveaways.
- 🔁 Real-time regex enforcement with toggleable "allow-user" bypasses.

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

To get started with Zed Bot:

```powershell
git clone [https://github.com/whitehackergeo/zed-bot.git](https://github.com/whitehackergeo/zed-bot.git)
cd zed-bot
pip install -r requirements.txt
```

Configure your environment:

1. Rename `.env.example` to `.env`.
2. Add your bot token: `ZED_TOKEN=your_token_here`.
3. Set your prefix: `ZED_PREFIX=!`.

Run the bot:

```powershell
python main.py
```

---

## ⚙️ Configuration & Commands

The bot uses a hybrid command system (Slash + Prefix). Key commands include:

| Command | Description |
| :--- | :--- |
| `/automods` | Open the full auto-moderation dashboard. |
| `/giveaway` | Start a new giveaway with custom prize and duration. |
| `/logs` | Configure audit log channels and toggles. |
| `/welcome` | Set up welcome messages and autoroles. |
| `/ban` / `/kick` | Moderation actions with optional DM notifications. |

### Giveaway Durations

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
