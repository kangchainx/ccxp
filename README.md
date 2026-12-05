<h1 align="center">ccxp</h1>
<h3 align="center">Pair Codex or Grok Build with Claude Code in one workspace.</h3>

<p align="center"><img src="media/hero.jpg" alt="ccxp: Codex, a browser game and Claude Code side by side on a Mac desktop" width="960" /></p>

<p align="center">Bring Claude Code’s review into the Codex or Grok Build turn you’re already in. Pair a host session with Claude Code in the same workspace. Either side can ask for help, send back a finding, and keep working. Grok Bot uses the same path when it drives Grok Build internally.</p>

<p align="center">
  <a href="#try-your-first-handoff"><strong>Get started</strong></a> &nbsp;·&nbsp;
  <a href="examples/linecount/README.md"><strong>Run the example</strong></a> &nbsp;·&nbsp;
  <a href="README.zh-CN.md"><strong>简体中文</strong></a>
</p>

## See ccxp in action

https://github.com/user-attachments/assets/9709ac2e-f5b2-47f4-8b8b-5844a67e1330

**Claude Code plans. Codex executes.** In the 75-second film, Codex asks Claude Code to lead a browser game build. Claude Code splits the work and sends playtesting, asset design and the launch page back to the same Codex thread.

The film dramatizes the workflow with stylized interfaces.

## Three everyday handoffs

**Review a change.** Two tests pass. Claude tries a file whose final line has no newline and spots an undercount. The finding lands in Codex’s active turn, where Codex can add the regression test and fix the change.

![A playtest finding from Codex lands in Claude Code, which fixes the collision rule](media/finding.jpg)

**Debug a failing check.** A command prints `2 lines` locally and fails from a clean runner directory. Codex reproduces the error while Claude checks how the program locates `settings.json`. The same command verifies the fix.

**Verify a clean install.** Claude writes the quickstart and asks Codex to try it. Codex copies the files into a fresh directory, follows the instructions, and sends the observed output back to Claude.

![Claude Code hands three jobs to Codex, which works on them in its in-app browser](media/handoff.jpg)

The two clients keep their own windows and chat histories.

## Try your first handoff

On the same Mac, install Python 3.9+, Claude Code, and the host client you want (Codex CLI and/or Grok Build). Sign in, clone to a directory you intend to keep, then register the skill.

```sh
git clone https://github.com/kangchainx/ccxp.git
cd ccxp
mkdir -p "$HOME/.codex/skills" "$HOME/.claude/skills" "$HOME/.cursor/skills"
ln -s "$PWD" "$HOME/.codex/skills/ccxp"
ln -s "$PWD" "$HOME/.claude/skills/ccxp"
ln -s "$PWD" "$HOME/.cursor/skills/ccxp"
python3 pair.py install
```

`pair.py install` registers Codex/Claude hooks, writes `~/.cursor/hooks.json` for Grok Build (`sessionStart`, `beforeSubmitPrompt`, `postToolUse`, `stop`), and ensures the `~/.cursor/skills/ccxp` symlink.

1. In Codex, open `/hooks` and trust the entry ending in `pair.py hook codex`. Keep Grok Build Third-Party Imports enabled (or rely on native `~/.cursor/hooks.json`).
2. In your project, invoke ccxp from Codex, Grok Build, or `/ccxp` in Claude Code. The skill detects the host first. Choose **create a new session** or **bind an existing session** in the same working directory. Claude → Grok Build only supports binding an existing conversation ID.
3. Try requesting a review from Codex or Grok Build:

   > Ask Claude Code to review my current diff for one edge case. Wait for its finding, add a regression test if needed, and show me the result.

The target Claude Code session must be running to receive a handoff. Rebinding changes the peer for this chat. If the target is paired with a third session, ccxp asks before replacing that pair.

## What crosses between sessions?

| When | What happens |
| --- | --- |
| You submit a normal prompt | The hook adds newly available user messages and final replies from the peer. Codex also receives waiting instructions on paired turns with no new peer text. |
| The host needs a reply in its current turn | `listen --request` opens the listener before sending. Claude sends progress with `--progress-for ID` and the result with `--result-for ID`. The host consumes the matching result and verifies it before concluding. Use `listen --resume ID` after a timeout to read saved replies without resending. |
| Delivery to an idle host | Codex uses `codex queue`. Grok Build stores an inbox row and delivers it via `stop` follow-up or later hook context. |
| An active handoff exceeds 9,000 UTF-8 bytes | The host receives an excerpt. Claude receives a short reference and reads the excerpt locally. Either peer can retrieve omitted text by page when the task needs it. |
| A client compacts its context | The next prompt receives a one-time reminder with the send and history commands. |

The local SQLite store lives at `~/.local/share/codex-claude-pair/pairs.sqlite3`. Synced text enters the other client’s model context. Sending to Claude uses a temporary headless Claude relay and consumes usage. Images, tool output, and private reasoning are excluded from automatic history sync.

## Reference

Run these from the bound workspace using the path to your installed `pair.py`.

| Task | Command |
| --- | --- |
| Ask Claude and receive replies in this host turn | `pair.py listen --request "Review the current diff"` |
| Add evidence that needs another judgment | `pair.py supplement MAIN_ID --message "Two entries were duplicates; reassess the threshold."` |
| Inspect missing results and the peer’s live state | `pair.py status MAIN_ID` |
| Send an informational notice during an audit | `pair.py send --from codex --notify --message "FYI only"` |
| List pending Claude choices from the host (also shown by `listen`) | `pair.py questions` |
| Submit the second option and wait for Claude’s tool receipt | `pair.py answer <form-id> --choice 2` |
| Return the requested result from Claude | `pair.py send --from claude --result-for ID --message "Checks passed: …"` |
| Read the five most recent peer entries from Codex / Grok | `pair.py history --peer-of codex --limit 5` or `--peer-of grok` |
| Remove a pairing and its local index | `pair.py unlink <host-session-id>` |

Each form accepts remote answers for up to 58 minutes and 20 seconds. After that, answer in the Claude Code terminal if the question is still open.

Run the repository tests with `python3 -m unittest -v`. The reader uses the clients’ local JSONL transcript formats. After a client upgrade, a short round trip checks compatibility. [Skill instructions](SKILL.md) · [MIT license](LICENSE)
