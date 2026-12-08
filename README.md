# hermes-buddy

A lightweight companion profile for [Hermes IDE](https://github.com/QuixThe2nd/hermes-ide).
You already run a full-power agent. This gives you a second, cheap one to talk to:
same server, same gateway, a fraction of the tokens per message.

One command installs it. Nothing here is tied to anyone's machine.

```bash
hermes profile install github.com/QuixThe2nd/hermes-buddy
```

## Why it's cheap

Every turn sends the whole toolbox to the model, so the toolbox is the cost.
Measured on a fresh install through the fork's own schema builder:

| | Stock Discord profile | Buddy |
|---|---|---|
| Tools sent per turn | 30 | 13 |
| Tool schema per turn | 57 KB | 13 KB |
| Skills loaded | full bundled library | 1, plus the agent's own manual |
| Persona file | yours | 1 KB |
| Shell, file access, delegation, cron | yes | none |
| Memory files loaded into the prompt | on | off |
| Session titles from a side-model call | on | off |
| Background skill maintenance (LLM review) | on | off |
| Reasoning effort | provider default | medium |

What's left: web search and page extraction, the browser, and the skills tools.
Image generation and image viewing switch on by themselves once you configure
an image provider. That's enough for questions, lookups and chat, and it cannot
touch your machine.

## Requirements

- Hermes IDE `0.21.0` or newer. The installer checks and says so if yours is
  older.
- A second Discord bot. Make a new application at the
  [Developer Portal](https://discord.com/developers/applications), add a bot,
  enable **Message Content Intent**, and invite it with `Send Messages`,
  `Read Message History`, `Embed Links` and `Attach Files`.

## Setup

1. Install:

   ```bash
   hermes profile install github.com/QuixThe2nd/hermes-buddy
   ```

2. Fill in secrets. The installer left a template at
   `~/.hermes/profiles/buddy/.env.EXAMPLE`. Copy it to `.env` in the same folder
   and add your new bot's token and your own Discord user ID:

   ```bash
   cp ~/.hermes/profiles/buddy/.env.EXAMPLE ~/.hermes/profiles/buddy/.env
   ```

   ```ini
   DISCORD_BOT_TOKEN=...
   DISCORD_ALLOWED_USERS=your-user-id
   ```

   Leave `DISCORD_ALLOWED_USERS` empty and the bot comes online but ignores
   everyone. That's on purpose.

3. Give it a model. Profiles don't inherit credentials, so if your default
   profile holds your model key, set it up for this one too:

   ```bash
   hermes -p buddy setup
   ```

4. Restart the main gateway. One process serves every profile:

   ```bash
   hermes gateway restart
   ```

5. Ping the new bot in any channel it can see.

## Living with it

- **It answers when mentioned.** DMs always get a reply. For a channel where no
  ping is needed, add the channel ID to `discord.free_response_channels` in
  `~/.hermes/profiles/buddy/config.yaml`.
- **It won't talk to other bots.** `discord.allow_bots: none`. Set `mentions` if
  you want bot-to-bot pings.
- **Your edits survive updates.** `hermes profile update buddy` refreshes the
  persona, skills and template, and leaves `config.yaml`, `.env`, sessions and
  memories alone. Pass `--force-config` only if you want the stock config back.
- **Make it yours.** Edit `SOUL.md`. Replace the name, the voice, whatever. It's
  a placeholder on purpose.

## Two things to know

- **One extra tool: `skill_manage`.** The `skills` toolset is two tools glued
  together, `skill_view` and `skill_manage`, and the fork has no switch for
  half a toolset. Keeping it is what lets the profile load its own skill.
  With the shell and file toolsets off, the damage it can do is limited to the
  profile's own `skills/` folder. Drop the `skills` toolset if you'd rather
  have no skill at all.
- **Plugins switch themselves on.** In-tree plugins that ship later add
  toolsets, and a profile with no record of them gets them by default. This
  config ships that record (`known_plugin_toolsets`) so current ones stay off.
  A plugin released after this profile may still appear. After any
  `hermes update`, run `hermes -p buddy tools list` and untick what you don't
  want.

## Uninstall

```bash
hermes profile delete buddy
```

## Adding skills back

The profile ships a marker (`.no-bundled-skills`) that keeps the full skill
library out. To load one more skill, drop its folder under
`~/.hermes/profiles/buddy/skills/`. To get the whole library, delete the
marker and run `hermes update`.

## License

MIT
