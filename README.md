# contrib

A small command-line tool that lets several agents (and you) work on open-source contributions in the same folder of cloned repos without stepping on each other.

It works like git: plain terminal commands, short output, `--json` when a program reads it, and clear errors with exit codes when something isn't allowed.

## Why it exists

Contributing to many repos at once with several agents broke down in a few predictable ways:

- **Nobody had the full picture.** Which PRs are open, which merged, which got a review comment: one agent had to go and check GitHub by hand every time.
- **Nothing stopped two agents picking the same repo.** Coordination lived in one agent's memory.
- **A shared markdown plan got overwritten.** Two chats editing the same file at once lose each other's changes.
- **Every new chat needed a hand-written prompt** explaining the rules, the repo and the workflow.
- **"Verify before pushing, ask before anything public" was only a sentence in a prompt.** Nothing enforced it.

`contrib` fixes these with one shared state file, repo locks that agents take and leave, a log of every change, a GitHub sync, a prompt generator, and a hook that blocks pushes and PRs until the work is verified and you've approved it.

### Why Python

It's already installed, the standard library covers everything (files, JSON, locking, running `gh`), and it's a single file with no build step, so any agent can read or fix it in seconds. The tool spends its time waiting on GitHub, so a compiled language wouldn't make it noticeably faster, and every change would need a rebuild.

### Why the state isn't in this repo

The tool is generic. The data (which repos, their rules, your PRs) belongs to the workspace, so it lives in `<workspace>/.contrib/` and never gets committed here.

## Setup

Python 3.10+ and the GitHub CLI (`gh`, logged in). No install.

```sh
cd <folder with your cloned repos>
python <path to>/contrib.py init --github-user <your login>
```

`contrib.cmd` (Windows) and `contrib` (sh) are small wrappers so you can put this folder on your `PATH` and type `contrib`.

## Everyday use

```sh
contrib sync                  # pull PR state from GitHub
contrib status                # repos, who's working where, PR counts, new activity
contrib prs --attention       # PRs with new comments or reviews from people
contrib next --agent a3       # a free repo and a ready prompt for a new agent
contrib queue                 # fixes verified and waiting for your OK
contrib approve <repo>        # you said yes: pushing and the PR are now allowed
```

An agent's run through one repo:

```sh
contrib claim zed --agent a1 --task "permission bulk drops the subject relation"
contrib rules zed
# ... fix, test ...
contrib prepared zed --agent a1 --branch fix/bulk --issue none
contrib verified zed --agent a1 -c "go test ./... ok" -c "new test fails on old code" --pr-title "fix: ..."
# user approves -> contrib approve zed
contrib opened zed --pr 736
contrib release zed --agent a1
```

A second agent trying `contrib claim zed` gets `error: zed is locked by a1 ...` and exit code 3. A lock nobody refreshes (`contrib heartbeat`) expires after 3 hours, so a crashed agent can't block a repo forever.

## The safety hook

`contrib hook` is a pre-tool-use hook for coding agents: it reads the tool call as JSON on stdin (`tool_input.command` and `cwd`) and exits with code 2 to block it. For any repo inside the workspace it blocks `git push`, `gh pr create/comment/review/edit/merge/close`, `gh issue create/comment` and `gh repo fork` unless that repo's work item is approved. `opened` uses the approval up, so a later push needs a new yes. The hook only looks at repos in the workspace, and it lets commands through if it hits an error of its own, so it can't break unrelated work. It matches command text, so it's a guard rail, not a sandbox: a raw `gh api` call that posts a comment isn't caught.

Register it as a pre-tool-use hook for the agent's shell tools in the workspace's agent settings, for example:

```json
{
  "hooks": {
    "PreToolUse": [
      { "matcher": "Bash|PowerShell",
        "hooks": [{ "type": "command", "command": "python \"<path to>/contrib.py\" hook" }] }
    ]
  }
}
```

## All commands

`contrib --help` and `contrib <command> --help`. The design and data model are in [PLAN.md](PLAN.md).

## Tests

```sh
python -m unittest discover -s tests
```
