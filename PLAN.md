# contrib: build plan

## Goal

One small command-line tool that every agent (and the human) uses to coordinate open-source contribution work in a shared folder of cloned repos. It replaces "the main agent remembers everything" with shared state that any agent can read and update safely.

## Problems it solves

1. **No shared view.** Which repos have open PRs, which merged, which have new review comments: today one agent has to check GitHub by hand.
2. **No locking.** Two agents (or two chats) can start on the same repo without knowing.
3. **Concurrent edits.** Several chats editing one markdown plan at once overwrite each other.
4. **Handing out work.** Starting a new chat needs a hand-written prompt every time.
5. **Safety depends on memory.** "Verify before pushing, ask before anything public" is only a rule in a prompt. Nothing enforces it.

## Design

### Two places

- **The tool** (this repo): `contrib.py`, one file, Python 3.10+ standard library only. No install step.
- **The workspace**: the folder that holds the cloned repos. Its state lives in `<workspace>/.contrib/`:
  - `state.json`: repos, rules, locks, work items, PRs
  - `log.jsonl`: append-only history of every change (who, what, when)
  - `state.lock`: short-lived mutex while a command writes

Keeping state out of the tool repo means the tool stays generic and shareable while the data (repo notes, PRs) stays private and local.

The workspace is found from `--workspace`, then `CONTRIB_WORKSPACE`, then by walking up from the current folder to a folder containing `.contrib/`.

### Safe concurrent writes

Every command that writes takes the mutex (`os.open(..., O_CREAT | O_EXCL)`, works on Windows and POSIX), reads the state, changes it, writes a temp file and `os.replace`s it, appends to the log, then drops the mutex. A mutex older than 60 seconds is treated as stale (a crashed process) and removed. Readers never take the mutex; the atomic replace means they always see a whole file.

### Data model (`state.json`)

```
repos:  name -> { slug, dir, status, company, notes, drop_reason, rules{...} }
        status: candidate | active | dropped | done
        rules:  cla, dco, author_name, ai_policy, ai_disclosure, base_branch,
                issue_first, title_style, test_notes (free text or bool)
locks:  name -> { agent, work, task, claimed_at, heartbeat_at, ttl_min }
work:   id -> { repo, title, issue, branch, stage, agent, pr, approved,
                checks[], pr_title, history[] }
        stage: claimed -> prepared -> verified -> approved -> pr_open -> merged | closed
               (abandoned at any point)
prs:    "owner/repo#N" -> { title, url, state, merged_at, checks, review,
                           comments, last_other_activity, seen_at, attention }
```

### Lock rules

- `claim` fails (exit 3) if another agent holds a live lock.
- A lock is live while `now - heartbeat_at < ttl_min` (default 180 minutes). A stale lock is taken over and the takeover is logged.
- `heartbeat` keeps a long job's lock alive. `release` needs the same agent name, or `--force`.
- The lock points at the work item, so stage commands (`prepared`, `verified`, `opened`) need no extra arguments.

### Gates (the safety part)

- `verified` needs at least one `--check` (the evidence: tests passed, fails on old code, lint clean).
- `approve` works only on a verified work item (or an open PR, for a follow-up push). It is run when the human says yes.
- `opened --pr N` needs an approval and then uses it up, so every later push needs a new approval.
- `contrib hook` is a PreToolUse hook for the agent's shell tools. It blocks `git push`, `gh pr create|comment|review|edit|merge|close`, `gh issue create|comment` and `gh repo fork` for any repo in the workspace unless its current work item is approved. It only acts on repos inside the workspace (by `cd` target, `git -C`, `-R owner/repo`, or the current folder), and it fails open on its own errors so a bug can't block unrelated work.

### GitHub sync

`sync` runs one GraphQL search (`author:<user> is:pr`, paged) through `gh` and stores each PR's state, CI rollup, review decision and the latest comment or review by someone other than the user and bots. A PR gets `attention` when that activity is newer than the last `seen`. Work items whose PR merged or closed move to that stage. PRs in repos the state doesn't know yet are added as repos with status `done`.

### Handing out work

`next` lists free candidate repos (not locked, not dropped, no open work) and prints a ready prompt for a new agent, built from `templates/agent_prompt.md` and the repo's rules. The prompt tells the agent to claim, follow the rules, record its checks, and stop before anything public.

## Commands

| Command | Purpose |
|---|---|
| `init [--github-user U]` | Create `.contrib/` in the current folder |
| `status [--json]` | Repos, locks, work stage, PR counts, attention |
| `repo add NAME --slug O/R [--status S] [--company C] [--note N]` | Register a repo |
| `repo set NAME key=value ...` | Set fields, e.g. `rules.dco=true` |
| `repo drop NAME --reason R` | Mark a repo as dropped |
| `rules NAME` | Show a repo's rules and notes |
| `claim NAME --agent A [--task T \| --pr N] [--ttl M]` | Lock a repo, start or resume a work item |
| `heartbeat NAME --agent A` | Keep a lock alive |
| `release NAME --agent A [--force]` | Leave the lock |
| `prepared NAME --agent A [--branch B] [--issue I] [--note N]` | Fix ready locally |
| `verified NAME --agent A --check C [--check C ...] [--pr-title T]` | Checks passed |
| `approve NAME [--note N]` | Human said yes |
| `opened NAME --pr N` | PR opened, approval used up |
| `abandon NAME --reason R` | Give up on the work item |
| `queue` | Verified work waiting for approval |
| `agents` | Who holds which lock |
| `sync` | Pull PR state from GitHub |
| `prs [--repo NAME] [--attention]` | List PRs |
| `seen REF` | Mark a PR's new activity as read |
| `next [--agent A]` | Free repos and a prompt for a new agent |
| `log [NAME] [-n N]` | History, newest first |
| `render` | Write `.contrib/STATUS.md` |
| `hook` | PreToolUse gate (reads the hook JSON on stdin) |

Every read command takes `--json`. Exit codes: 0 ok, 1 error, 2 usage, 3 lock conflict, 4 gate refused.

## Build order

1. Core: workspace discovery, mutex, atomic state, log. `init`, `status`, `repo`, `rules`, `log`.
2. Locks and work items: `claim`, `heartbeat`, `release`, stage commands, `queue`, `agents`.
3. GitHub: `sync`, `prs`, `seen` (with a fixture hook for tests).
4. `next` and the prompt template.
5. `hook`, then wire it into the workspace's agent settings.
6. `render`.
7. Tests (`python -m unittest`): lock conflicts between real processes, stale takeover, gates, hook allow/deny cases, sync parsing from a fixture.
8. Import the existing repos, rules and PRs into a real workspace, run `sync`, check the numbers against GitHub.

## Later (not in the first version)

- Generate the human plan file from the state instead of keeping it by hand.
- Per-repo candidate issue lists with their own claims.
- A limit on how many agents may hold locks at once (Docker and CPU are the real bottleneck).
