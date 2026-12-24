<div align="center">

# ccim

**Connect the Claude Code / Codex on your Macs to Feishu and WeChat — and manage agents on all your computers from one web page**

Send a message from your phone, and Claude gets to work in the project directory on that computer.

[![License: AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-blue.svg)](LICENSE) ![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white) ![macOS](https://img.shields.io/badge/platform-macOS-000000?logo=apple&logoColor=white) ![Feishu / Lark](https://img.shields.io/badge/IM-Feishu%20%2F%20Lark-3370FF) ![WeChat](https://img.shields.io/badge/IM-WeChat-07C160) ![Claude Code](https://img.shields.io/badge/Claude%20Code-supported-D97757) ![Codex](https://img.shields.io/badge/Codex-supported-10A37F)

[简体中文](README.md) · English

</div>

---

## At a glance

ccim has four parts. Use what you need — each works without the ones after it:

| | How | What you get |
|---|---|---|
| **Chat apps** | `ccim` (Feishu), `ccim --weixin` (WeChat) — just scan a QR code | Talk to Claude Code / Codex on your computer from Feishu or WeChat: assign work, watch progress, send files, approve operations |
| **Web** | `ccim web` | Create agents (name, role, base, working folder) and chat with them in the browser; add more agents to a chat to make it a group; knowledge bases; scheduled tasks; fork, quote and rewind messages |
| **Several computers (LAN)** | On the other computer: `ccim join <address> <code>` | Manage agents and chats on several computers from one page; a group chat can include an agent from another computer |
| **On a server** | `ccim hub` on your server; `ccim join https://<server> <code>` on each computer | Log in from any browser (phone and iPad too) and manage the agents on all your computers |

Wherever you start it from, **the work runs on the computer the agent lives on**: code, conversation history and the
Claude Code login stay there. The web page and the server only display and relay.

```mermaid
flowchart LR
    IM["Feishu · WeChat<br/>(phone)"] <--> A
    B["Browser<br/>computer · phone · iPad"] <-->|"HTTPS + login"| H["ccim hub<br/>your server (optional)"]
    H <--> A
    H <--> M2
    subgraph A["Your Mac"]
        direction TB
        CA["ccim"] <--> CC["Claude Code / Codex<br/>working in the project"]
    end
    subgraph M2["Another Mac"]
        direction TB
        CB["ccim"] <--> CD["Claude Code / Codex"]
    end
```

Without a server, one Mac acts as the hub and the other joins it over the LAN; with a single Mac, just open `ccim web` locally.

## In Feishu and WeChat

- 📱 **Claude Code / Codex wherever you are**: a message in Feishu or WeChat is like typing into it in your project directory. Your CLAUDE.md, skills and slash commands all work, using the login already on your Mac.
- ⚡ **Set up with one scan**: in Feishu, scan a QR code on first run and a bot is created under your account — no developer-console setup, no public URL. In WeChat, scan to log in to ClawBot; one WeChat account can serve several projects.
- 👀 **See what it's doing**: a live "Working" card shows what Claude is reading, editing and running (Feishu).
- ✋ **You approve what matters**: operations that need your sign-off show up as an approval card — one tap to decide (reply y / n in WeChat).
- 🧵 **Threads stay out of the way**: start a thread on any message and the replies stay in that thread. Each thread branches off the main conversation (Feishu).
- 📎 **Files both ways**: send it images and files; ask it to send back screenshots, videos or results.
- 🔁 **Switch between computer and phone**: heading out mid-conversation in Claude Desktop or the terminal? One sentence moves it to Feishu; pick it back up in the terminal when you return.
- 🛡️ **Answers only to you**: it responds to you alone, and you decide whether others in a group can use it. Secrets live in the macOS Keychain.
- ♻️ **Always on**: starts at login and recovers from crashes and network loss. Messages are retried on flaky networks, so replies don't get lost.

## Quick start

**You need:** macOS · Python 3.11+ and [uv](https://docs.astral.sh/uv/) · [Claude Code](https://docs.anthropic.com/en/docs/claude-code), installed and logged in · a Feishu or Lark account

**1. Install**

```bash
uv tool install --compile-bytecode git+https://github.com/lzy2025ai/ccim
```

**2. Run it in your project and scan to pair**

```bash
cd your-project
ccim
```

A QR code appears in the terminal. Scan it with the Feishu / Lark mobile app and confirm — the bot is created. Search for the bot's name in Feishu and send it a direct message to start.

**3. Keep it running (optional)**

```bash
ccim start --always
```

Starts at login and recovers from crashes and network loss. Closing the terminal doesn't affect it.

> Upgrade: `uv tool upgrade ccim`

> Or let an agent do it: give this repo (or the plugin below) to Claude Code, Codex or another agent and say "connect
> this project to Feishu / WeChat". It follows [skills/ccim-setup/SKILL.md](skills/ccim-setup/SKILL.md), and the QR code
> opens in your browser.

**4. Add the "hand off to Feishu" skill (optional)**

In Claude Code, run:

```
/plugin marketplace add lzy2025ai/ccim
/plugin install ccim@ccim
```

Then, in any project, tell Claude "I'm heading out, move this to Feishu" and it hands the current conversation off; when you're back, say "I'm back" and it brings in what happened in Feishu. If the project isn't paired yet, a QR code opens in your browser and pairing happens once you scan it. Other agents can read [skills/feishu-handoff/SKILL.md](skills/feishu-handoff/SKILL.md) directly.

## Web

```bash
ccim web
```

Opens ccim in your browser (only on this Mac); it keeps running in the background after login.

- **Chats**: click "新对话" and start typing; pick Claude Code or Codex, the model, effort level and a working folder
  (optional) below the input box. Answers stream in, each step can be expanded, approvals are buttons, and you can attach
  images and files. Chats from Feishu, WeChat and the terminal show up too; continuing one here starts a branch and
  leaves the original untouched. Messages can be copied and quoted; "分叉" (fork) starts a new chat from any answer,
  and forks are nested under the original in the list (chats forked in the terminal are nested too). "退回到这里"
  (rewind) removes a message and everything after it and puts the text back in the input box; files it changed with its
  edit tools can be restored too (changes made through shell commands can't). Important messages can be marked as
  chapters, listed on the right for jumping back. Chats in the list can be renamed, pinned, archived, marked with an icon
  and color, or deleted; archived chats with no new messages for a set number of days (30 by default) are deleted
  automatically. The model list matches Claude Code's own, with older versions
  under "更多模型" (more models). Type @ to have one or more agents answer too, shown side by side; the chat's own
  assistant sees their answers afterwards. Commands that need admin rights (sudo) show a card with the exact command and
  run only after you enter your Mac password there (every time, never stored); in Feishu / WeChat the Mac shows the
  system's own authorization dialog instead.
- **Agents**: long-lived agents with a name, role description, base (Claude Code / Codex), default model and an optional
  working folder. Existing projects were turned into agents automatically. Chat with them or connect them to Feishu / WeChat.
- **Group chats**: add other agents to a chat with an agent and it becomes a group; agents on another computer can join
  too, and you can create a new agent right there. Without an @ the chat's own agent answers; @ one or more agents and each
  answers, and the answers can be shown side by side. When several agents are asked at once to work in the same git folder on
  this Mac, each @-mentioned member gets its own copy on a separate branch so they don't step on each other; changes stay in
  each copy and are not merged automatically.
- **Scheduled tasks**: have an agent (or several agents in a group chat) do something on a schedule — daily, on workdays,
  on certain weekdays, monthly, or once. Results stay in the web UI and can also be sent through the agent's Feishu /
  WeChat bot. A run missed while the Mac was asleep runs once when it wakes up.
- **Knowledge bases**: save a useful answer (or a selected part of it) with "存到知识库"; each entry links back to its
  chat. Shared by all your computers and synced automatically; the server stores nothing. Attach one or more knowledge
  bases when starting a chat (Claude Code only) and it checks them before answering and names the entries it used,
  or start a chat from the knowledge base page.
- **Settings**: default model and effort level for Claude Code and for Codex; how long archived chats are kept.
- **Two computers**: create a pairing code under 设置 → 电脑 → 添加电脑 (Settings → Computers → Add) on this Mac and run the
  one-line command it shows on the other computer (`curl -fsSL http://<this Mac's address>:8978/join.sh | sh -s <code>`;
  both on the same network). It installs ccim if needed (downloaded from this Mac; dependencies and Python come from mirrors
  in mainland China when PyPI or GitHub can't be reached), switches an older ccim to this Mac's version, joins and sets ccim
  to start at login; the web page shows each step live. With ccim already installed, `ccim join <address> <code>` also works. From then on the web UI on
  either Mac shows and controls the agents, chats and scheduled tasks of both, each labelled with its computer;
  work still runs on the computer it belongs to and files are not copied across. Messages to a computer that is offline
  are kept and sent when it reconnects. `ccim join --leave` disconnects. 设置 → 电脑 also shows each computer's ccim
  version; ones that are behind get an upgrade button that upgrades and restarts ccim on that computer, and goes back to
  the previous version if the new one doesn't start (for installs made with `uv tool install` or the command above).

## In Feishu

| You | What happens |
|---|---|
| Send a direct message | An "OnIt" reaction appears on your message to show it was received. Your DM is one long-running conversation that survives restarts |
| Ask it to do something | A "Working" card shows the latest steps live; it turns green when done, and the answer arrives as a separate message |
| Send another message while it's still working | Just like typing in Claude Code, it's added to the current task, which sees it after the current step. To switch to something else, send `/stop` first, then the new message |
| Hit an operation that needs approval | An approval card appears: Allow / Allow for this session / Deny — or just reply `y` or `n`. Unanswered after 10 minutes counts as Deny |
| Send an image or file | Saved to the project's `.ccim/inbox/`, where Claude can read it |
| "Send me the cover image" | It sends images, videos or files into the chat (images up to 10 MB, files up to 30 MB) |
| Reply in a thread on a message | Replies stay in the thread. The thread remembers what came before; nothing said in it flows back to the main conversation |
| Add it to a group and @mention it | The group is a fresh conversation. By default only your @mentions get a response |

### Slash commands

| Command | What it does |
|---|---|
| `/new` | Start a new conversation |
| `/resume [id]` | Without an id: list this project's recent conversations, including ones started in the terminal. With an id: continue that conversation |
| `/stop` | Stop the current task and clear the queue |
| `/restart` | Safely restart this bot and report back (owner only) |
| `/status` | Current status, model, effort level and quota |
| `/usage` | 5-hour and weekly quota left, plus a usage breakdown (in Chinese) |
| `/model name` | Switch model: `opus` `sonnet` `haiku` `fable`, or a full model name |
| `/effort level` | Effort level: `low` `medium` `high` `xhigh` `max` |
| `/help` | Help |

Any other slash command is passed to Claude as-is, so your project's skills and `/compact` work too. Commands sent in a thread only affect that thread.

## Command line

| Command | What it does |
|---|---|
| `ccim` | Run in the foreground for the current directory (Ctrl+C to quit); pairs first if needed |
| `ccim start [project]` | Run in the background; closing the terminal doesn't affect it |
| `ccim start --always [project]` | Keep it running: starts at login, restarts about 30 seconds after an unexpected exit |
| `ccim stop [project]` | Stop it (and turn off `--always`) |
| `ccim restart [project]` | Restart |
| `ccim restart --safe [project]` | Safe restart: if the new version won't start, the stable version takes over; the result is sent to Feishu |
| `ccim try <issue>` | For ccim development: when reviewing a change, switch the processes running the dev version to that change's worktree; `ccim try main` switches back |
| `ccim promote` | For ccim development: install the latest main as the new stable version and upgrade projects on stable one by one, rolling back any that won't start |
| `ccim list` | All paired projects and whether they're online |
| `ccim show [project]` | Details for one project: bot, status, model, effort level, conversations |
| `ccim handoff` | Run inside a Claude Code conversation: move that conversation to your Feishu DM |
| `ccim handback` | Back at the computer, run in the same conversation: bring in what happened in Feishu |
| `ccim resume [project] [id]` | Continue a Feishu conversation in your terminal; defaults to the most recent one |
| `ccim ask project "task"` | For agents: give the project's Claude / Codex a task and print the answer when done; see below |
| `ccim web` | Open ccim in your browser: chat with Claude Code / Codex, manage agents, connect them to Feishu / WeChat |
| `ccim logs [project] [-f]` | Show background logs |
| `ccim config [project] key=value` | Project settings, see below |
| `ccim unpair [project]` | Unpair |

`[project]` can be the project's directory name, the bot's name, or a path. Leave it out to use the current directory.

## Settings

```bash
ccim config group=all          # respond to everyone's @mentions in groups (default owner: only you)
ccim config model=sonnet       # default model for this project
ccim config effort=high        # default effort level for this project
ccim config reaction=THUMBSUP  # reaction added to incoming messages (default OnIt)
ccim config runtime=dev        # run the code under development (default: stable, once one is installed)
ccim config agent=codex        # use Codex for this project instead (default: claude)
ccim config                    # show current settings
```

You can also pass them when starting: `ccim start --model sonnet --effort high` (same as `ccim config` and then start).

To use the same settings for every project, set a global default once:

```bash
ccim config --global model=sonnet effort=high   # global default (Claude Code projects only)
ccim config --global model= effort=             # clear
ccim config --global                            # show
```

Precedence: `/model` and `/effort` in a chat (that chat only) > the project's `ccim config` > `ccim config --global` >
Claude Code's own settings (the project's `.claude/settings*.json`, then `~/.claude/settings.json` — the same ones your
terminal uses). Send `/model default` or `/effort default` in a chat to go back to the defaults. Run `ccim restart` after
changing settings.

## Using Codex

Pair with `ccim --agent codex` (or `ccim start --always --agent codex`) and the project talks to Codex in Feishu
(requires the ChatGPT desktop app or the Codex CLI, logged in). Switch an existing project with `ccim restart --agent codex`,
and back with `--agent claude`; each keeps its own conversations, so switching back picks up where you left off.
It works much like Claude Code, with a few differences:

- Messages sent while it's working wait until the current task is done (Codex doesn't take mid-task additions); use `/stop` to stop
- Model, effort level and permissions follow Codex's own settings (`~/.codex/config.toml`); project instructions go in `AGENTS.md`
- No `/resume` or handoff from the desktop; `/usage` shows quota only, no breakdown

## Using WeChat

ccim also works with personal WeChat, through WeChat's official ClawBot. A WeChat account can only have one bot,
so **one WeChat account serves several projects** and you switch between them in the chat.

```bash
cd your-project
ccim --weixin          # scan with WeChat: the project goes to whichever WeChat account scans it
```

Scanning with an account that's already logged in doesn't log in again; it adds the project and the chat switches to
it (you're told when you send your next message). To skip scanning, name the account: `ccim --weixin 微信` (the first
account is called 「微信」). The current project stays, and you get a reminder in WeChat.

In WeChat:

| What you do | What happens |
|---|---|
| Send a message | It goes to the current project. While it works you see "typing…"; the answer arrives when it's done |
| `/项目` | Lists the projects, which one is current and which are busy |
| Reply with a number (or `/项目 name`) | Switches to that project. Each project has its own conversation |
| A project you switched away from finishes | Its answer still arrives, prefixed with 「【project name】」 |
| An operation needs approval | You get a message describing it; reply `y` to allow, `n` to deny |
| "What did I discuss in Feishu?" | Claude looks at this project's other conversations (Feishu, other WeChat accounts, terminal), read-only |

Private chat only (the bot can't join groups), and answers are plain text. A directory can be connected to Feishu and
WeChat at the same time; each is a separate conversation.

**Several WeChat accounts:**

```bash
ccim weixin login work        # log in another account and name it (no project added)
ccim --weixin work            # add the current directory to it without scanning
ccim weixin                   # accounts and their projects
ccim weixin rename old new    # rename an account
ccim weixin remove [project]  # remove a project (--from name: only from that account)
ccim weixin logout name       # log out an account
```

Each account runs in the background permanently; use `ccim start / stop / restart / logs <account name>`. If a login
expires, `ccim list` shows it; run `ccim weixin login <name>` to scan again — its projects stay.

## Letting agents assign tasks

Another agent (e.g. Hermes) can give tasks to the Claude Code / Codex in a project through ccim. The task goes into
that project's Feishu or WeChat conversation, starting with 「[who 派的任务]」; progress, approvals and the answer show
up just like your own messages, so you can follow and steer it from your phone. The answer goes back to the agent.

```bash
ccim ask project "task" --from Hermes      # to your private chat with the bot; waits and prints the answer
ccim ask project "task" --to 产品群         # to a group (its name, or a conversation id from ccim show)
ccim ask project "task" --to 微信           # to WeChat (with several WeChat accounts, use the account name)
ccim ask project - < task.txt               # read the task from stdin
ccim ask project "task" --no-wait           # print a task id and return; later: ccim ask --result <id>
```

Exit codes: 0 done, 2 error, 3 stopped (e.g. someone sent /stop in the chat), 4 not finished yet, 1 not sent (the project
isn't running, etc.). If the conversation is busy, the task waits in line. Local only.

## Security

- **Owner only**: it responds only to the person who scanned the QR code when pairing. Direct messages from anyone else are ignored, and groups default to you only.
- **Approvals are yours**: only your taps on approval cards count.
- **No secrets on disk**: the App Secret is stored in the macOS Keychain (service name `ccim`), never in a file.
- **Not wide open**: Claude Code runs in auto permission mode, which blocks obviously dangerous operations.

> [!WARNING]
> Think before turning on `group=all`: people in the group can have Claude read and write files and run commands in this project on your Mac. Auto mode blocks obviously dangerous operations, but it isn't foolproof. In groups, Claude can only send files from inside the project directory.

## FAQ

<details>
<summary><b>The QR scan didn't work. What now?</b></summary>

You can enter an App ID and App Secret manually instead. In the Feishu / Lark developer console, create a custom app, enable the bot capability, choose "persistent connection" for both events and callbacks, and subscribe to the "receive message" and "bot added to group" events and the "card action" callback.

After manual pairing, the terminal shows a claim code. Send that code to the bot in a direct message and it will recognise you as its owner.
</details>

<details>
<summary><b>Will many projects or frequent new conversations eat up resources?</b></summary>

No. Each paired project uses about 110 MB while running. Each active conversation uses about 200 MB, plus any MCP servers you've configured for Claude Code; it's released after 30 minutes of inactivity and picked up again on the next message. `/new` closes the old conversation before starting a new one, so nothing piles up.
</details>

<details>
<summary><b>I'm mid-conversation in Claude Desktop and need to head out. Can I continue in Feishu?</b></summary>

Yes. With the skill installed (step 4 of Quick start), just tell Claude "I'm heading out, move this to Feishu"; without it, ask Claude to run `ccim handoff`. The bot messages you first, with a recap of where you left off — tap the notification on your phone and keep going, with the same model and effort level. A QR code is also shown in the terminal that opens the bot chat directly.

Feishu gets an independent branch of the conversation, and it's your call whether to bring it back. When you send a message in the original conversation and Feishu has new content, Claude first asks whether to bring it over (this reminder comes with the plugin). Say yes and it reads what you said in Feishu and which files changed, then carries on; say no and you just keep chatting — it won't ask again about the same content. You can also just say "I'm back", or ask Claude to run `ccim handback`. If the project isn't paired yet, a pairing QR code opens in your browser first; if ccim isn't running, it's started in the background.
</details>

<details>
<summary><b>Can I continue a Feishu conversation in my terminal, or the other way around?</b></summary>

Both. In the terminal, run `ccim resume` to pick up your most recent Feishu conversation. In Feishu, send `/resume` to list this project's recent conversations (including terminal ones), then `/resume <id>` to continue one.

If the conversation is still open on the other side, you get a branch instead: everything so far is kept, and from then on the two sides don't interfere with each other.
</details>

<details>
<summary><b>Which model and effort level does it use?</b></summary>

By default, the same ones you get with Claude Code in your terminal. Send `/status` to see what's actually in use, and whether it follows your settings or was changed for that chat.
</details>

<details>
<summary><b>Where are the logs?</b></summary>

In the foreground, right in your terminal. In the background or with `--always`, run `ccim logs -f`.
</details>

## Limitations

- macOS and Feishu / Lark only.
- QR pairing uses Feishu's device-code registration endpoint, which isn't in Feishu's public docs and may change. If it stops working, you can enter an App ID and App Secret manually.
- The bot's replies and the command-line output are currently in Chinese only.

## Files

| Location | Contents |
|---|---|
| `~/.ccim/registry.json` | Paired projects |
| `~/.ccim/projects/<id>/` | Each project's runtime state and background log `ccim.log` |
| `<project>/.ccim/inbox/` | Images and files received from Feishu (with its own `.gitignore`, so they're never committed) |

## Development

```bash
git clone https://github.com/lzy2025ai/ccim && cd ccim
uv venv && uv pip install --compile-bytecode -e .
ln -sf "$PWD/.venv/bin/ccim" ~/.local/bin/ccim
```

See [CLAUDE.md](CLAUDE.md) (in Chinese) for code structure, design decisions and how to test locally. To add another IM (e.g. WeCom), implement the `Channel` interface from `ccim/channels/base.py` and register it in `CHANNELS` in `cli.py`. Issues and PRs are welcome.

## Acknowledgements

QR-based bot creation and the persistent-connection card handling were modelled on the Feishu integration in [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent).

## License

[AGPL-3.0](LICENSE)
