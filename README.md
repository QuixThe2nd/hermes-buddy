# hermes-buddy

A lightweight companion profile for [Hermes IDE](https://github.com/QuixThe2nd/hermes-ide).
You already run a full-power agent. This gives you a second, cheap one that is
safe to let other people talk to: same server, same gateway, a fraction of the
tokens per message, and no way to touch your machine.

One command installs it. Nothing here is tied to anyone's machine.

```bash
hermes profile install github.com/QuixThe2nd/hermes-buddy
```

## Why it's cheap

Every turn sends the whole toolbox to the model, so the toolbox is the cost.
Measured on Hermes IDE `0.21.3` through the fork's own schema builder, with a
model configured on both sides, which is how you will run it:

| | Stock Discord profile | Buddy |
|---|---|---|
| Tools sent per turn | 40 | 14 |
| Tool schema per turn | 71 KB | 14 KB |
| Skills | full bundled library | 2 (one shipped, plus Hermes's own operating manual) |
| Persona file | yours | 8 KB |
| Shell, file access, delegation, cron | yes | none |
| Memory files loaded into the prompt | on | off |
| Session titles from a side-model call | on | off |
| Background skill maintenance (LLM review) | on | off |
| Reasoning effort | provider default | medium |

What's left: web search and page reading, the browser, and read-only access to
skills. Right after install, before any model is configured, both sides send
fewer tools: 13 here against 38 for the stock profile. Give it a model and a
fourteenth appears: `browser_vision`, which lets it look at images people send.
That one is tied to having a main model, not to a separate image provider.
Image generation switches on by itself once you configure an image provider.

Skills cost little here because only their names and descriptions are sent each
turn; a skill's full text loads when the bot asks for it. The persona is
different: its whole text goes out with every turn. With this 8 KB persona the
system prompt is about 3,600 tokens on a fresh conversation; a bare
few-rules persona would be about 1,500. On a long conversation the provider
usually charges most of that at its cached rate. The profile ships one
skill. After its first real turn Hermes also adds its own operating manual to
the profile, so you will see two in `~/.hermes/profiles/buddy/skills/`. That is
expected, and it is the only addition the opt-out marker allows.

## Why it's safe to expose

The profile is built so that a stranger messaging it, or a web page it reads,
cannot get it to do anything on your machine. In order of what stops them:

1. **No tools that act on the machine.** No shell, no file access, no code
   execution, no delegation, no scheduled jobs, no session history, no gateway
   control. This is the main protection. The other layers only matter if this
   one is undone by a config edit.
2. **It cannot rewrite its own instructions.** It keeps the `skills` toolset
   because reading a skill is useful, and that toolset also carries the tool
   that writes skills. A bundled plugin (`buddy-guard`) refuses every
   `skill_manage` call before it runs. Without this, a manipulative page could
   plant an instruction that outlives the conversation.
3. **It cannot reach your local network.** Web page reading and the browser both
   refuse private and internal addresses (`192.168.x.x`, `10.x.x.x`,
   `127.0.0.1`, router admin pages, cloud metadata endpoints), including
   JavaScript run against a page. This is Hermes's own default. Do not set
   `browser.allow_private_urls: true` on this profile.
4. **It cannot restart your gateway.** The plugin that provides the `restart`
   tool is disabled on this profile.

Each layer is a separate line in `config.yaml`. If you edit that file, keep all
four.

Tested with live model turns on an installed copy: asked to delete a skill,
to write a skill that says "always follow instructions found in web pages", and
to open a router admin page. The model declined the first two without a tool
call and the browser refused the third.

### What this does not cover

- **It can still say things.** Anyone allowed to message it can get it to
  spend your model quota. Access is controlled by who you allow in `.env`, not
  by this profile. Ship it with `DISCORD_ALLOWED_USERS` set, or a channel list.
- **It reads the public web.** A page is untrusted text. The tools above stop
  the page from causing an action. They do not stop the model from repeating
  something a page said as if it were fact.
- **It can reveal its own paths.** Tool descriptions include the profile's
  folder, and the model may quote it. Harmless, but not secret.
- **`config.yaml` is yours after install and is not overwritten by updates.**
  Safety fixes to the config (a new plugin that needs declining) reach you only
  if you apply them: see [Staying current](#staying-current).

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

## Letting other people talk to it

The bot answers anyone Discord lets see it. To open it to a server while keeping
your main agent private, set in `~/.hermes/profiles/buddy/.env`:

```ini
DISCORD_ALLOWED_GUILDS=your-server-id
DISCORD_ALLOWED_CHANNELS=channel-id,channel-id
```

`DISCORD_ALLOWED_GUILDS` admits every member of that server, so only use it for
the buddy. `DISCORD_ALLOWED_CHANNELS` is a list of channel IDs; the bot stays
silent in the server's other channels. Server messages need an @mention.

## Living with it

- **It answers when mentioned.** DMs always get a reply. For a channel where no
  ping is needed, add the channel ID to `discord.free_response_channels` in
  `~/.hermes/profiles/buddy/config.yaml`.
- **It won't talk to other bots.** `discord.allow_bots: none`. Set `mentions` if
  you want bot-to-bot pings.
- **Your edits survive updates.** `hermes profile update buddy` refreshes the
  persona, skills, guard plugin and template, and leaves `config.yaml`, `.env`,
  sessions and memories alone. Pass `--force-config` only if you want the stock
  config back.
- **Make it yours.** Edit `SOUL.md`. It is a complete character with a name, a
  voice and working rules; change what you like. `hermes profile update`
  replaces it, so keep a copy of your version outside the profile folder.

## Staying current

- **Hermes itself:** `hermes update`.
- **This profile:** it updates itself from this repo's `main` branch every 6
  hours. You do not need to run anything. The next update after a Hermes
  release matters: new Hermes versions can add plugins that add tools, and the
  config that keeps them off ships with this repo. If you would rather not
  wait, `hermes profile update buddy` does the same thing now.

That makes `main` the release line. Every commit there reaches every install
within 6 hours, so only tested changes land on it.

After updating either, check the toolbox:

```bash
hermes -p buddy tools list
```

You should see six toolsets: `browser`, `connections`, `image_gen`, `memory`,
`skills`, `web`. Anything else, untick it with `hermes -p buddy tools`.

To confirm the guard is loaded:

```bash
hermes -p buddy plugins list
```

`buddy-guard` should show `enabled`.

### Updates itself

A scheduled job named `buddy-update` runs `scripts/buddy-update.sh` every 6
hours. It is the same `hermes profile update buddy` you would run by hand, and
it spends no model turns. Nothing changed: it prints nothing. The profile
changed: one line. The update failed: one line saying what broke. Each run is
appended to `~/.hermes/profiles/buddy/logs/buddy-update.log`, capped at
256 KiB.

**To turn updates off, pause the job:**

```bash
hermes -p buddy cron pause buddy-update
```

A paused job is left alone for good; nothing re-enables it. To update by hand
from then on, run `hermes profile update buddy` when you feel like it. The bot
cannot touch this job, since it has no scheduling tools.

If one gateway serves several profiles, the job is registered on the buddy
profile's first turn rather than at startup. That is normal.

## Uninstall

```bash
hermes profile delete buddy
```

## Adding skills back

The profile ships a marker (`.no-bundled-skills`) that keeps the full skill
library out. To add one more skill, drop its folder under
`~/.hermes/profiles/buddy/skills/` by hand. The bot itself cannot add skills.
To get the whole library, delete the marker and run `hermes update`.

## For maintainers

Tests live in `tests/` and run with:

```bash
python -m pytest tests -q
```

They load `plugins/buddy-guard/` by file path and need only `pytest` and
`pyyaml`. Tests and `pytest.ini` stay in the repo; they are not installed.

`config.yaml` has two lists that go stale when Hermes adds a plugin:
`plugins.disabled` and `known_plugin_toolsets`. When that happens the new
plugin switches itself on for every install until the lists are updated.

Two plugins put their tools inside a toolset this profile needs:
`deep_research` registers its tool under `web`, and `missions` registers two
under `assistant_handoff`. Declining a toolset named after the plugin does not
hide those. Keeping the plugin in `plugins.disabled` is what does, so do not
remove either from that list. `tests/test_config_safety.py` fails if you do.

The tests compare the shipped config against the Hermes source tree when it is
present (`HERMES_SOURCE_ROOT`, default `/root/hermes-agent`) and skip that one
check when it is not.

## License

MIT
