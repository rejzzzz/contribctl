#!/usr/bin/env python3
"""contrib: coordinate open-source contribution work across agents.

State lives in <workspace>/.contrib/. See README.md and PLAN.md.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import time

VERSION = "0.1.0"
STATE_DIR = ".contrib"
STATE_FILE = "state.json"
LOG_FILE = "log.jsonl"
MUTEX_FILE = "state.lock"
MUTEX_STALE_SEC = 60
DEFAULT_TTL_MIN = 180

REPO_STATUSES = ("candidate", "active", "dropped", "done")
OPEN_STAGES = ("claimed", "prepared", "verified", "approved", "pr_open")
END_STAGES = ("merged", "closed", "abandoned")

EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_LOCKED = 3
EXIT_GATE = 4

TOOL_DIR = os.path.dirname(os.path.abspath(__file__))


class ContribError(Exception):
    def __init__(self, message: str, code: int = EXIT_ERROR):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- time


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def iso(t: dt.datetime | None = None) -> str:
    return (t or now()).isoformat().replace("+00:00", "Z")


def parse_iso(s: str | None) -> dt.datetime | None:
    if not s:
        return None
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def age(s: str | None) -> str:
    t = parse_iso(s)
    if not t:
        return "-"
    sec = int((now() - t).total_seconds())
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m"
    if sec < 86400:
        return f"{sec // 3600}h{(sec % 3600) // 60:02d}m"
    return f"{sec // 86400}d"


# ---------------------------------------------------------------- workspace


def find_workspace(explicit: str | None = None, start: str | None = None) -> str:
    if explicit:
        ws = os.path.abspath(explicit)
        if not os.path.isdir(os.path.join(ws, STATE_DIR)):
            raise ContribError(f"{ws} is not a contrib workspace (no {STATE_DIR}/ folder); run `contrib init` there")
        return ws
    env = os.environ.get("CONTRIB_WORKSPACE")
    if env:
        return find_workspace(env)
    d = os.path.abspath(start or os.getcwd())
    while True:
        if os.path.isdir(os.path.join(d, STATE_DIR)):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            raise ContribError(
                "no contrib workspace found here or above; run `contrib init` in the workspace folder, "
                "pass --workspace, or set CONTRIB_WORKSPACE"
            )
        d = parent


def empty_state(github_user: str = "") -> dict:
    return {"version": 1, "github_user": github_user, "repos": {}, "locks": {}, "work": {}, "prs": {}}


class Store:
    def __init__(self, workspace: str):
        self.ws = workspace
        self.dir = os.path.join(workspace, STATE_DIR)
        self.state_path = os.path.join(self.dir, STATE_FILE)
        self.log_path = os.path.join(self.dir, LOG_FILE)
        self.mutex_path = os.path.join(self.dir, MUTEX_FILE)

    def load(self) -> dict:
        for attempt in range(20):
            try:
                with open(self.state_path, encoding="utf-8") as f:
                    data = json.load(f)
                break
            except FileNotFoundError:
                return empty_state()
            except (PermissionError, json.JSONDecodeError):
                # a writer is replacing the file (Windows) - try again
                if attempt == 19:
                    raise
                time.sleep(0.05)
        base = empty_state()
        base.update(data)
        return base

    def _save(self, data: dict) -> None:
        tmp = f"{self.state_path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.write("\n")
        for attempt in range(40):
            try:
                os.replace(tmp, self.state_path)
                return
            except PermissionError:
                if attempt == 39:
                    raise
                time.sleep(0.05)

    @contextlib.contextmanager
    def mutex(self, timeout: float = 30.0):
        start = time.time()
        while True:
            try:
                fd = os.open(self.mutex_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                break
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(self.mutex_path) > MUTEX_STALE_SEC:
                        os.remove(self.mutex_path)
                        continue
                except FileNotFoundError:
                    continue
                except PermissionError:
                    pass
                if time.time() - start > timeout:
                    raise ContribError("state is busy (another contrib command is writing); try again")
                time.sleep(0.02)
        try:
            yield
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.remove(self.mutex_path)

    @contextlib.contextmanager
    def transaction(self, agent: str | None = None):
        """Read-modify-write under the mutex. Yields (state, log) where log(action, repo, **detail)."""
        with self.mutex():
            data = self.load()
            entries: list[dict] = []

            def log(action: str, repo: str | None = None, **detail):
                e = {"at": iso(), "action": action}
                if agent:
                    e["agent"] = agent
                if repo:
                    e["repo"] = repo
                e.update({k: v for k, v in detail.items() if v is not None})
                entries.append(e)

            yield data, log
            self._save(data)
            if entries:
                with open(self.log_path, "a", encoding="utf-8", newline="\n") as f:
                    for e in entries:
                        f.write(json.dumps(e, sort_keys=True) + "\n")

    def read_log(self) -> list[dict]:
        try:
            with open(self.log_path, encoding="utf-8") as f:
                return [json.loads(line) for line in f if line.strip()]
        except FileNotFoundError:
            return []


# ---------------------------------------------------------------- helpers


def out(args, data, text: str | None = None) -> None:
    if getattr(args, "json", False):
        print(json.dumps(data, indent=2, sort_keys=True))
    elif text is not None:
        print(text)


def table(rows: list[list[str]], headers: list[str]) -> str:
    rows = [[("" if c is None else str(c)) for c in r] for r in rows]
    widths = [len(h) for h in headers]
    for r in rows:
        for i, c in enumerate(r):
            widths[i] = max(widths[i], len(c))
    lines = ["  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)).rstrip()]
    lines.append("  ".join("-" * w for w in widths))
    for r in rows:
        lines.append("  ".join(c.ljust(widths[i]) for i, c in enumerate(r)).rstrip())
    return "\n".join(lines)


def resolve_repo(data: dict, name: str) -> str:
    repos = data["repos"]
    if name in repos:
        return name
    low = name.lower()
    for key, r in repos.items():
        if r.get("slug", "").lower() == low or key.lower() == low:
            return key
    matches = [k for k, r in repos.items() if r.get("slug", "").lower().endswith("/" + low)]
    if len(matches) == 1:
        return matches[0]
    raise ContribError(f"unknown repo '{name}' (see `contrib status`, or add it with `contrib repo add`)")


def lock_live(lock: dict | None) -> bool:
    if not lock:
        return False
    hb = parse_iso(lock.get("heartbeat_at"))
    ttl = lock.get("ttl_min", DEFAULT_TTL_MIN)
    return bool(hb) and (now() - hb).total_seconds() < ttl * 60


def active_work(data: dict, repo: str) -> dict | None:
    items = [w for w in data["work"].values() if w["repo"] == repo and w["stage"] in OPEN_STAGES]
    items.sort(key=lambda w: w["created_at"])
    # prefer work that isn't just waiting on a PR review
    pre_pr = [w for w in items if w["stage"] != "pr_open"]
    if pre_pr:
        return pre_pr[-1]
    return items[-1] if items else None


def new_work_id(data: dict, repo: str) -> str:
    n = 1 + sum(1 for w in data["work"].values() if w["repo"] == repo)
    wid = f"{repo}-{n}"
    while wid in data["work"]:
        n += 1
        wid = f"{repo}-{n}"
    return wid


def parse_value(v: str):
    low = v.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    if low in ("null", "none", ""):
        return None
    if re.fullmatch(r"-?\d+", v):
        return int(v)
    return v


def held_work(data: dict, repo: str, agent: str) -> dict:
    lock = data["locks"].get(repo)
    if not lock_live(lock) or lock["agent"] != agent:
        holder = f"held by {lock['agent']}" if lock_live(lock) else "not claimed"
        raise ContribError(f"{repo} is {holder}; claim it first with `contrib claim {repo} --agent {agent}`", EXIT_LOCKED)
    w = data["work"].get(lock.get("work"))
    if not w:
        raise ContribError(f"lock on {repo} has no work item; release and claim again with --task")
    return w


def add_history(w: dict, stage: str, agent: str | None, note: str | None = None) -> None:
    h = {"at": iso(), "stage": stage}
    if agent:
        h["agent"] = agent
    if note:
        h["note"] = note
    w.setdefault("history", []).append(h)


def pr_counts(data: dict, slug: str) -> dict:
    c = {"open": 0, "merged": 0, "closed": 0, "attention": 0}
    for key, p in data["prs"].items():
        if key.split("#")[0].lower() != slug.lower():
            continue
        st = p.get("state", "").lower()
        if st in c:
            c[st] += 1
        if p.get("attention"):
            c["attention"] += 1
    return c


# ---------------------------------------------------------------- commands: core


def cmd_init(args) -> int:
    ws = os.path.abspath(args.workspace or os.getcwd())
    d = os.path.join(ws, STATE_DIR)
    os.makedirs(d, exist_ok=True)
    store = Store(ws)
    if os.path.exists(store.state_path):
        with store.transaction() as (data, log):
            if args.github_user:
                data["github_user"] = args.github_user
        print(f"workspace already set up at {d}")
        return 0
    with store.transaction() as (data, log):
        data.update(empty_state(args.github_user or ""))
        log("init", github_user=args.github_user)
    print(f"created {d}")
    return 0


def cmd_status(args) -> int:
    store = Store(find_workspace(args.workspace))
    data = store.load()
    rows, js = [], []
    order = {s: i for i, s in enumerate(("active", "candidate", "done", "dropped"))}
    names = sorted(data["repos"], key=lambda k: (order.get(data["repos"][k].get("status"), 9), k))
    if not args.all:
        names = [n for n in names if data["repos"][n].get("status") != "dropped"]
    for name in names:
        r = data["repos"][name]
        lock = data["locks"].get(name)
        live = lock_live(lock)
        w = active_work(data, name)
        c = pr_counts(data, r.get("slug", ""))
        lock_txt = f"{lock['agent']} ({age(lock['claimed_at'])})" if live else ("stale:" + lock["agent"] if lock else "-")
        rows.append([
            name, r.get("status", ""), lock_txt,
            f"{w['stage']}" + (f" #{w['pr']}" if w and w.get("pr") else "") if w else "-",
            c["open"], c["merged"], c["closed"], "!" * c["attention"] if c["attention"] else "",
        ])
        js.append({"name": name, "slug": r.get("slug"), "status": r.get("status"), "lock": lock if live else None,
                   "work": w, "prs": c})
    summary = {
        "repos": len(names),
        "locked": sum(1 for n in names if lock_live(data["locks"].get(n))),
        "awaiting_approval": sum(1 for w in data["work"].values() if w["stage"] == "verified"),
        "prs_open": sum(1 for p in data["prs"].values() if p.get("state") == "OPEN"),
        "prs_merged": sum(1 for p in data["prs"].values() if p.get("state") == "MERGED"),
        "attention": sum(1 for p in data["prs"].values() if p.get("attention")),
        "last_sync": data.get("last_sync"),
    }
    text = table(rows, ["repo", "status", "lock", "work", "open", "merged", "closed", "new"])
    synced = f"last sync {age(summary['last_sync'])} ago" if summary["last_sync"] else "never synced (run `contrib sync`)"
    text += (f"\n\n{summary['repos']} repos, {summary['locked']} locked, {summary['awaiting_approval']} awaiting approval | "
             f"PRs: {summary['prs_open']} open, {summary['prs_merged']} merged, {summary['attention']} with new activity | "
             f"{synced}")
    out(args, {"summary": summary, "repos": js}, text)
    return 0


def cmd_repo_add(args) -> int:
    store = Store(find_workspace(args.workspace))
    if "/" not in args.slug:
        raise ContribError("--slug must look like owner/repo", EXIT_USAGE)
    if args.status not in REPO_STATUSES:
        raise ContribError(f"--status must be one of {', '.join(REPO_STATUSES)}", EXIT_USAGE)
    with store.transaction(args.agent) as (data, log):
        if args.name in data["repos"]:
            raise ContribError(f"{args.name} already exists; use `contrib repo set`")
        data["repos"][args.name] = {
            "slug": args.slug, "dir": args.dir or args.name, "status": args.status,
            "company": args.company or "", "notes": args.note or "", "rules": {}, "added_at": iso(),
        }
        log("repo.add", args.name, slug=args.slug, status=args.status)
    print(f"added {args.name} ({args.slug})")
    return 0


def cmd_repo_set(args) -> int:
    store = Store(find_workspace(args.workspace))
    with store.transaction(args.agent) as (data, log):
        name = resolve_repo(data, args.name)
        r = data["repos"][name]
        for pair in args.pairs:
            if "=" not in pair:
                raise ContribError(f"expected key=value, got '{pair}'", EXIT_USAGE)
            key, val = pair.split("=", 1)
            val = parse_value(val)
            if key == "status" and val not in REPO_STATUSES:
                raise ContribError(f"status must be one of {', '.join(REPO_STATUSES)}", EXIT_USAGE)
            if key.startswith("rules."):
                r.setdefault("rules", {})[key[6:]] = val
            elif key in ("slug", "dir", "status", "company", "notes", "drop_reason"):
                r[key] = val
            else:
                raise ContribError(f"unknown field '{key}' (use slug, dir, status, company, notes or rules.<name>)", EXIT_USAGE)
            log("repo.set", name, key=key, value=val)
    print(f"updated {name}")
    return 0


def cmd_repo_drop(args) -> int:
    store = Store(find_workspace(args.workspace))
    with store.transaction(args.agent) as (data, log):
        name = resolve_repo(data, args.name)
        data["repos"][name]["status"] = "dropped"
        data["repos"][name]["drop_reason"] = args.reason
        log("repo.drop", name, reason=args.reason)
    print(f"dropped {name}: {args.reason}")
    return 0


def cmd_rules(args) -> int:
    store = Store(find_workspace(args.workspace))
    data = store.load()
    name = resolve_repo(data, args.name)
    r = data["repos"][name]
    lines = [f"{name}  ({r.get('slug')})  status: {r.get('status')}", f"folder: {os.path.join(store.ws, r.get('dir', name))}"]
    if r.get("company"):
        lines.append(f"company: {r['company']}")
    if r.get("drop_reason"):
        lines.append(f"dropped: {r['drop_reason']}")
    rules = r.get("rules") or {}
    if rules:
        lines.append("rules:")
        width = max(len(k) for k in rules)
        for k in sorted(rules):
            lines.append(f"  {k.ljust(width)}  {rules[k]}")
    else:
        lines.append("rules: none recorded - read CONTRIBUTING.md and record them with `contrib repo set`")
    if r.get("notes"):
        lines.append(f"notes: {r['notes']}")
    out(args, {"name": name, **r}, "\n".join(lines))
    return 0


def cmd_log(args) -> int:
    store = Store(find_workspace(args.workspace))
    entries = store.read_log()
    if args.name:
        data = store.load()
        name = resolve_repo(data, args.name)
        entries = [e for e in entries if e.get("repo") == name]
    entries = list(reversed(entries))[: args.n]
    lines = []
    for e in entries:
        detail = {k: v for k, v in e.items() if k not in ("at", "action", "agent", "repo")}
        extra = " ".join(f"{k}={v}" for k, v in sorted(detail.items()))
        lines.append(f"{e['at']}  {e['action']:<14} {e.get('repo', ''):<18} {e.get('agent', ''):<12} {extra}".rstrip())
    out(args, entries, "\n".join(lines) if lines else "no history yet")
    return 0


# ---------------------------------------------------------------- commands: locks and work


def cmd_claim(args) -> int:
    store = Store(find_workspace(args.workspace))
    with store.transaction(args.agent) as (data, log):
        name = resolve_repo(data, args.name)
        r = data["repos"][name]
        if r.get("status") == "dropped":
            raise ContribError(f"{name} is dropped: {r.get('drop_reason')}")
        lock = data["locks"].get(name)
        if lock_live(lock) and lock["agent"] != args.agent:
            raise ContribError(
                f"{name} is locked by {lock['agent']} since {lock['claimed_at']} ({lock.get('task') or 'no task'}); pick another repo",
                EXIT_LOCKED,
            )
        if lock and not lock_live(lock) and lock["agent"] != args.agent:
            log("lock.takeover", name, previous=lock["agent"])

        w = None
        if args.pr:
            w = next((x for x in data["work"].values() if x["repo"] == name and x.get("pr") == args.pr), None)
            if not w:
                raise ContribError(f"no work item for {name} PR #{args.pr}")
        elif args.task and lock_live(lock) and lock["agent"] == args.agent and \
                data["work"].get(lock.get("work"), {}).get("stage") == "claimed":
            # re-claiming with a real task before any progress: rename instead of starting new work
            w = data["work"][lock["work"]]
            log("work.rename", name, work=w["id"], old=w.get("title"), title=args.task)
            w["title"] = args.task
        elif args.task:
            cur = active_work(data, name)
            if cur and cur["stage"] != "pr_open" and cur.get("agent") not in (None, args.agent):
                raise ContribError(
                    f"{name} already has unfinished work {cur['id']} ({cur['stage']}) by {cur.get('agent')}; "
                    f"resume it with --work {cur['id']} or abandon it first", EXIT_LOCKED)
            wid = new_work_id(data, name)
            w = {"id": wid, "repo": name, "title": args.task, "stage": "claimed", "agent": args.agent,
                 "created_at": iso(), "approved": False, "checks": [], "history": []}
            add_history(w, "claimed", args.agent)
            data["work"][wid] = w
            log("work.new", name, work=wid, title=args.task)
        elif args.work:
            w = data["work"].get(args.work)
            if not w or w["repo"] != name:
                raise ContribError(f"no work item {args.work} for {name}")
        else:
            w = active_work(data, name)
            if not w:
                raise ContribError(f"{name} has no open work item; pass --task \"what you will fix\"", EXIT_USAGE)
        if w["stage"] in END_STAGES:
            raise ContribError(f"work {w['id']} is {w['stage']}")
        w["agent"] = args.agent
        data["locks"][name] = {"agent": args.agent, "work": w["id"], "task": w.get("title"),
                               "claimed_at": iso(), "heartbeat_at": iso(), "ttl_min": args.ttl}
        if r.get("status") == "candidate":
            r["status"] = "active"
        log("claim", name, work=w["id"], ttl_min=args.ttl)
    out(args, {"repo": name, "work": w["id"], "stage": w["stage"]},
        f"claimed {name} for {args.agent} (work {w['id']}, stage {w['stage']}, lock ttl {args.ttl}m)\n"
        f"rules: contrib rules {name}")
    return 0


def cmd_heartbeat(args) -> int:
    store = Store(find_workspace(args.workspace))
    with store.transaction(args.agent) as (data, log):
        name = resolve_repo(data, args.name)
        lock = data["locks"].get(name)
        if not lock or lock["agent"] != args.agent:
            raise ContribError(f"{args.agent} does not hold the lock on {name}", EXIT_LOCKED)
        if not lock_live(lock):
            log("lock.revive", name)
        lock["heartbeat_at"] = iso()
    print(f"lock on {name} refreshed")
    return 0


def cmd_release(args) -> int:
    store = Store(find_workspace(args.workspace))
    with store.transaction(args.agent) as (data, log):
        name = resolve_repo(data, args.name)
        lock = data["locks"].get(name)
        if not lock:
            print(f"{name} is not locked")
            return 0
        if lock["agent"] != args.agent and not args.force:
            raise ContribError(f"{name} is locked by {lock['agent']}, not {args.agent} (use --force to break it)", EXIT_LOCKED)
        del data["locks"][name]
        log("release", name, forced=True if args.force and lock["agent"] != args.agent else None, holder=lock["agent"])
    print(f"released {name}")
    return 0


def cmd_prepared(args) -> int:
    store = Store(find_workspace(args.workspace))
    with store.transaction(args.agent) as (data, log):
        name = resolve_repo(data, args.name)
        w = held_work(data, name, args.agent)
        for field in ("branch", "issue"):
            if getattr(args, field):
                w[field] = getattr(args, field)
        w["stage"] = "prepared"
        w["approved"] = False
        add_history(w, "prepared", args.agent, args.note)
        data["locks"][name]["heartbeat_at"] = iso()
        log("prepared", name, work=w["id"], branch=args.branch, issue=args.issue)
    print(f"{w['id']} prepared")
    return 0


def cmd_verified(args) -> int:
    store = Store(find_workspace(args.workspace))
    with store.transaction(args.agent) as (data, log):
        name = resolve_repo(data, args.name)
        w = held_work(data, name, args.agent)
        if not args.check:
            raise ContribError("record what you checked: --check \"tests pass\" --check \"new test fails on old code\" ...", EXIT_USAGE)
        w["checks"] = [{"at": iso(), "by": args.agent, "check": c} for c in args.check]
        if args.pr_title:
            w["pr_title"] = args.pr_title
        w["stage"] = "verified" if w["stage"] != "pr_open" else "pr_open"
        w["approved"] = False
        add_history(w, "verified", args.agent, f"{len(args.check)} checks")
        data["locks"][name]["heartbeat_at"] = iso()
        log("verified", name, work=w["id"], checks=len(args.check))
    print(f"{w['id']} verified with {len(args.check)} checks - waiting for approval (`contrib queue`)")
    return 0


def cmd_approve(args) -> int:
    store = Store(find_workspace(args.workspace))
    with store.transaction(args.agent or "human") as (data, log):
        name = resolve_repo(data, args.name)
        w = data["work"].get(args.work) if args.work else active_work(data, name)
        if not w:
            raise ContribError(f"{name} has no open work item to approve")
        if w["stage"] not in ("verified", "pr_open"):
            raise ContribError(f"{w['id']} is '{w['stage']}'; only verified work (or an open PR update) can be approved", EXIT_GATE)
        if not w.get("checks"):
            raise ContribError(f"{w['id']} has no recorded checks; run `contrib verified` first", EXIT_GATE)
        w["approved"] = True
        w["approved_at"] = iso()
        if w["stage"] == "verified":
            w["stage"] = "approved"
        add_history(w, "approved", args.agent or "human", args.note)
        log("approve", name, work=w["id"], note=args.note)
    print(f"{w['id']} approved - push, fork and PR commands for {name} are now allowed until `contrib opened`")
    return 0


def cmd_opened(args) -> int:
    store = Store(find_workspace(args.workspace))
    with store.transaction(args.agent) as (data, log):
        name = resolve_repo(data, args.name)
        w = data["work"].get(args.work) if args.work else active_work(data, name)
        if not w:
            raise ContribError(f"{name} has no open work item")
        if not w.get("approved"):
            raise ContribError(f"{w['id']} was never approved; a PR should not exist yet", EXIT_GATE)
        w["pr"] = args.pr
        w["stage"] = "pr_open"
        w["approved"] = False
        add_history(w, "pr_open", args.agent, f"#{args.pr}")
        slug = data["repos"][name]["slug"]
        key = f"{slug}#{args.pr}"
        data["prs"].setdefault(key, {"state": "OPEN", "title": w.get("pr_title") or w.get("title"),
                                     "url": f"https://github.com/{slug}/pull/{args.pr}", "seen_at": iso()})
        log("opened", name, work=w["id"], pr=args.pr)
    print(f"{w['id']} -> PR #{args.pr}; approval used up. Release the lock when done: contrib release {name} --agent <you>")
    return 0


def cmd_abandon(args) -> int:
    store = Store(find_workspace(args.workspace))
    with store.transaction(args.agent) as (data, log):
        name = resolve_repo(data, args.name)
        w = data["work"].get(args.work) if args.work else active_work(data, name)
        if not w:
            raise ContribError(f"{name} has no open work item")
        w["stage"] = "abandoned"
        w["approved"] = False
        add_history(w, "abandoned", args.agent, args.reason)
        lock = data["locks"].get(name)
        if lock and lock.get("work") == w["id"]:
            del data["locks"][name]
        log("abandon", name, work=w["id"], reason=args.reason)
    print(f"{w['id']} abandoned ({args.reason})")
    return 0


def cmd_queue(args) -> int:
    store = Store(find_workspace(args.workspace))
    data = store.load()
    items = [w for w in data["work"].values() if w["stage"] == "verified"]
    items.sort(key=lambda w: w["history"][-1]["at"] if w.get("history") else "")
    if not items:
        out(args, [], "nothing waiting for approval")
        return 0
    blocks = []
    for w in items:
        b = [f"{w['id']}  [{w['repo']}]  {w.get('title', '')}"]
        if w.get("pr_title"):
            b.append(f"  PR title: {w['pr_title']}")
        for k in ("issue", "branch", "agent"):
            if w.get(k):
                b.append(f"  {k}: {w[k]}")
        for c in w.get("checks", []):
            b.append(f"  check: {c['check']}")
        b.append(f"  approve with: contrib approve {w['repo']}")
        blocks.append("\n".join(b))
    out(args, items, "\n\n".join(blocks))
    return 0


def cmd_agents(args) -> int:
    store = Store(find_workspace(args.workspace))
    data = store.load()
    rows, js = [], []
    for name, lock in sorted(data["locks"].items()):
        live = lock_live(lock)
        w = data["work"].get(lock.get("work"), {})
        rows.append([lock["agent"], name, w.get("stage", "-"), lock.get("task") or "", age(lock["claimed_at"]),
                     age(lock["heartbeat_at"]), "live" if live else "STALE"])
        js.append({"repo": name, "live": live, **lock})
    out(args, js, table(rows, ["agent", "repo", "stage", "task", "claimed", "heartbeat", "lock"]) if rows else "no agents hold locks")
    return 0


# ---------------------------------------------------------------- commands: GitHub


SYNC_QUERY = """
query($q: String!, $after: String) {
  search(query: $q, type: ISSUE, first: 50, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes {
      ... on PullRequest {
        number title url state isDraft createdAt updatedAt mergedAt closedAt
        headRefName baseRefName reviewDecision
        repository { nameWithOwner }
        comments(last: 10) { totalCount nodes { author { __typename login } createdAt } }
        reviews(last: 10) { totalCount nodes { author { __typename login } submittedAt state } }
        commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }
      }
    }
  }
}
"""

BOT_LOGINS = {"github-actions", "dependabot", "codecov", "cla-checker-service", "elasticmachine", "CLAassistant",
              "chatgpt-codex-connector", "coderabbitai", "copilot-pull-request-reviewer", "netlify", "vercel",
              "sonarcloud", "socket-security", "linux-foundation-easycla"}


def find_gh() -> str:
    gh = os.environ.get("CONTRIB_GH") or shutil.which("gh")
    if not gh:
        for cand in (r"C:\Program Files\GitHub CLI\gh.exe", "/usr/local/bin/gh", "/opt/homebrew/bin/gh"):
            if os.path.exists(cand):
                return cand
        raise ContribError("GitHub CLI (gh) not found; install it or set CONTRIB_GH")
    return gh


def fetch_prs(user: str) -> list[dict]:
    fixture = os.environ.get("CONTRIB_SYNC_FIXTURE")
    if fixture:
        with open(fixture, encoding="utf-8") as f:
            return json.load(f)
    gh = find_gh()
    nodes, after = [], None
    for _ in range(20):
        # public repos only, never the user's own repos: private repos are off limits
        cmd = [gh, "api", "graphql", "-f", f"query={SYNC_QUERY}", "-f", f"q=author:{user} is:pr is:public -user:{user}"]
        if after:
            cmd += ["-f", f"after={after}"]
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
        if res.returncode != 0:
            raise ContribError(f"gh api graphql failed: {res.stderr.strip()[:500]}")
        page = json.loads(res.stdout)["data"]["search"]
        nodes += [n for n in page["nodes"] if n]
        if not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]
    return nodes


def is_bot(author: dict | None) -> bool:
    if not author:
        return True
    login = author.get("login", "")
    return author.get("__typename") == "Bot" or login.endswith("[bot]") or login in BOT_LOGINS


def summarize_pr(node: dict, user: str) -> dict:
    events = []
    for c in (node.get("comments") or {}).get("nodes", []):
        events.append((c.get("createdAt"), c.get("author")))
    for r in (node.get("reviews") or {}).get("nodes", []):
        events.append((r.get("submittedAt"), r.get("author")))
    others = [(t, a) for t, a in events if t and not is_bot(a) and (a or {}).get("login", "").lower() != user.lower()]
    others.sort(key=lambda x: x[0])
    rollup = None
    commits = (node.get("commits") or {}).get("nodes") or []
    if commits and commits[0].get("commit", {}).get("statusCheckRollup"):
        rollup = commits[0]["commit"]["statusCheckRollup"]["state"]
    return {
        "title": node.get("title"), "url": node.get("url"), "state": node.get("state"), "draft": node.get("isDraft"),
        "created_at": node.get("createdAt"), "updated_at": node.get("updatedAt"), "merged_at": node.get("mergedAt"),
        "closed_at": node.get("closedAt"), "branch": node.get("headRefName"), "base": node.get("baseRefName"),
        "review": node.get("reviewDecision"), "checks": rollup,
        "comments": (node.get("comments") or {}).get("totalCount", 0),
        "reviews": (node.get("reviews") or {}).get("totalCount", 0),
        "last_other_activity": others[-1][0] if others else None,
        "last_other_by": (others[-1][1] or {}).get("login") if others else None,
    }


def cmd_sync(args) -> int:
    store = Store(find_workspace(args.workspace))
    user = args.user or store.load().get("github_user")
    if not user:
        raise ContribError("no GitHub user set; run `contrib init --github-user <login>` or pass --user", EXIT_USAGE)
    nodes = fetch_prs(user)
    changes = []
    unknown: dict[str, list[int]] = {}
    with store.transaction(args.agent) as (data, log):
        slugs = {r["slug"].lower(): k for k, r in data["repos"].items()}
        for node in nodes:
            slug = node["repository"]["nameWithOwner"]
            key = f"{slug}#{node['number']}"
            if slug.lower() not in slugs:
                # only repos registered in the workspace are tracked
                unknown.setdefault(slug, []).append(node["number"])
                continue
            s = summarize_pr(node, user)
            old = data["prs"].get(key, {})
            s["seen_at"] = old.get("seen_at") or (s["last_other_activity"] if not old else None)
            s["attention"] = bool(s["last_other_activity"] and (not s["seen_at"] or s["last_other_activity"] > s["seen_at"]))
            if old.get("state") != s["state"]:
                changes.append(f"{key}: {old.get('state', 'new')} -> {s['state']}")
            elif s["attention"] and not old.get("attention"):
                changes.append(f"{key}: new activity from {s['last_other_by']}")
            data["prs"][key] = s
            name = slugs[slug.lower()]
            for w in data["work"].values():
                if w["repo"] == name and w.get("pr") == node["number"] and w["stage"] == "pr_open":
                    if s["state"] == "MERGED":
                        w["stage"] = "merged"
                        add_history(w, "merged", "sync")
                    elif s["state"] == "CLOSED":
                        w["stage"] = "closed"
                        add_history(w, "closed", "sync")
        data["last_sync"] = iso()
        log("sync", prs=len(nodes) - sum(len(v) for v in unknown.values()), changes=len(changes))
    tracked = len(nodes) - sum(len(v) for v in unknown.values())
    text = f"synced {tracked} PRs in registered repos"
    if changes:
        text += "\n" + "\n".join("  " + c for c in changes)
    if unknown and args.discover:
        text += "\nPRs in public repos not registered here (add with `contrib repo add`):\n"
        text += "\n".join(f"  {k}: " + ", ".join(f"#{n}" for n in v) for k, v in sorted(unknown.items()))
    elif unknown:
        text += f"\n{len(unknown)} other public repos have PRs by you but aren't registered (see --discover)"
    out(args, {"prs": tracked, "changes": changes, "unregistered": unknown}, text)
    return 0


def cmd_prs(args) -> int:
    store = Store(find_workspace(args.workspace))
    data = store.load()
    items = sorted(data["prs"].items(), key=lambda kv: kv[1].get("created_at") or "", reverse=True)
    if args.repo:
        name = resolve_repo(data, args.repo)
        slug = data["repos"][name]["slug"].lower()
        items = [(k, p) for k, p in items if k.split("#")[0].lower() == slug]
    if args.attention:
        items = [(k, p) for k, p in items if p.get("attention")]
    if args.state:
        items = [(k, p) for k, p in items if p.get("state", "").lower() == args.state.lower()]
    rows = [[k, p.get("state", ""), p.get("checks") or "-", p.get("review") or "-",
             (f"! {p.get('last_other_by')} {age(p.get('last_other_activity'))} ago" if p.get("attention") else ""),
             (p.get("title") or "")[:60]] for k, p in items]
    out(args, [{"ref": k, **p} for k, p in items], table(rows, ["pr", "state", "ci", "review", "new", "title"]) if rows else "no PRs")
    return 0


def cmd_seen(args) -> int:
    store = Store(find_workspace(args.workspace))
    with store.transaction(args.agent) as (data, log):
        keys = []
        if "#" in args.ref:
            keys = [k for k in data["prs"] if k.lower() == args.ref.lower()]
        else:
            name = resolve_repo(data, args.ref)
            slug = data["repos"][name]["slug"].lower()
            keys = [k for k in data["prs"] if k.split("#")[0].lower() == slug]
        if not keys:
            raise ContribError(f"no PRs match '{args.ref}' (use owner/repo#N or a repo name)")
        for k in keys:
            data["prs"][k]["seen_at"] = iso()
            data["prs"][k]["attention"] = False
        log("seen", refs=",".join(keys))
    print(f"marked {len(keys)} PR(s) as seen")
    return 0


# ---------------------------------------------------------------- commands: next, render


def free_repos(data: dict) -> list[str]:
    names = []
    for name, r in sorted(data["repos"].items()):
        if r.get("status") not in ("candidate", "active"):
            continue
        if lock_live(data["locks"].get(name)):
            continue
        w = active_work(data, name)
        if w and w["stage"] != "pr_open":
            continue
        names.append(name)
    # candidates first, then repos that only have PRs waiting for review
    names.sort(key=lambda n: (data["repos"][n].get("status") != "candidate", n))
    return names


def build_prompt(store: Store, data: dict, name: str, agent: str) -> str:
    r = data["repos"][name]
    rules = r.get("rules") or {}
    rules_txt = "\n".join(f"- {k}: {v}" for k, v in sorted(rules.items())) or "- none recorded yet: read CONTRIBUTING.md first and record them with `contrib repo set`"
    open_prs = [k for k, p in data["prs"].items() if k.split("#")[0].lower() == r["slug"].lower() and p.get("state") == "OPEN"]
    tpl_path = os.path.join(TOOL_DIR, "templates", "agent_prompt.md")
    with open(tpl_path, encoding="utf-8") as f:
        tpl = f.read()
    values = {
        "repo": name, "slug": r["slug"], "agent": agent, "workspace": store.ws,
        "folder": os.path.join(store.ws, r.get("dir", name)),
        "contrib": f'python "{os.path.join(TOOL_DIR, "contrib.py")}"',
        "rules": rules_txt, "notes": r.get("notes") or "none",
        "open_prs": ", ".join(open_prs) if open_prs else "none",
    }
    return tpl.format_map(values)


def cmd_next(args) -> int:
    store = Store(find_workspace(args.workspace))
    data = store.load()
    names = free_repos(data)
    if args.repo:
        name = resolve_repo(data, args.repo)
        if name not in names:
            raise ContribError(f"{name} is not free (locked, dropped, done or has unfinished work)", EXIT_LOCKED)
        names = [name] + [n for n in names if n != name]
    if not names:
        out(args, {"free": []}, "no free repos - add candidates with `contrib repo add NAME --slug O/R`")
        return 0
    agent = args.agent or f"agent-{now().strftime('%H%M%S')}"
    prompt = build_prompt(store, data, names[0], agent)
    text = "free repos: " + ", ".join(names) + f"\n\n--- prompt for {names[0]} (agent name: {agent}) ---\n\n" + prompt
    out(args, {"free": names, "repo": names[0], "agent": agent, "prompt": prompt}, text)
    return 0


def cmd_render(args) -> int:
    store = Store(find_workspace(args.workspace))
    data = store.load()
    lines = [f"# Contribution status", "", f"Generated by contrib {VERSION} at {iso()}. Do not edit; run `contrib render`.", ""]
    lines += ["## Agents", ""]
    locks = [(n, l) for n, l in sorted(data["locks"].items()) if lock_live(l)]
    lines += [f"- **{l['agent']}** on `{n}`: {l.get('task') or ''} (since {l['claimed_at']})" for n, l in locks] or ["- none"]
    lines += ["", "## Waiting for approval", ""]
    q = [w for w in data["work"].values() if w["stage"] == "verified"]
    lines += [f"- `{w['id']}`: {w.get('pr_title') or w.get('title')}" for w in q] or ["- none"]
    lines += ["", "## Pull requests", "", "| PR | State | CI | Review | New activity | Title |", "|---|---|---|---|---|---|"]
    for k, p in sorted(data["prs"].items(), key=lambda kv: kv[1].get("created_at") or "", reverse=True):
        new = f"{p.get('last_other_by')}" if p.get("attention") else ""
        lines.append(f"| [{k}]({p.get('url')}) | {p.get('state')} | {p.get('checks') or '-'} | {p.get('review') or '-'} | {new} | {(p.get('title') or '').replace('|', '/')} |")
    lines += ["", "## Repos", "", "| Repo | Status | Open work | Notes |", "|---|---|---|---|"]
    for n, r in sorted(data["repos"].items()):
        w = active_work(data, n)
        note = r.get("drop_reason") or r.get("notes") or ""
        lines.append(f"| {n} ({r['slug']}) | {r.get('status')} | {w['stage'] if w else '-'} | {note.replace('|', '/')[:120]} |")
    path = os.path.join(store.dir, "STATUS.md")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    print(f"wrote {path}")
    return 0


# ---------------------------------------------------------------- hook


GATED = [
    re.compile(r"\bgit(?:\.exe)?\s+(?:(?:-C|-c)\s+(?:\"[^\"]*\"|'[^']*'|\S+)\s+)*push\b"),
    re.compile(r"\b(pr)\s+(create|comment|review|edit|merge|close|reopen|ready)\b"),
    re.compile(r"\b(issue)\s+(create|comment|edit|close|reopen)\b"),
    re.compile(r"\brepo\s+fork\b"),
]
SLUG_RE = re.compile(r"(?:(?:-R|--repo)[=\s]+|\brepo\s+fork\s+)[\"']?([\w.-]+/[\w.-]+)")
CD_RE = re.compile(r"(?:^|[;&|\n]|&&)\s*(?:cd|Set-Location|pushd)\s+(?:-LiteralPath\s+|-Path\s+)?(\"[^\"]+\"|'[^']+'|[^\s;&|]+)")
GIT_C_RE = re.compile(r"\bgit\s+-C\s+(\"[^\"]+\"|'[^']+'|\S+)")


def to_native(p: str, cwd: str) -> str:
    p = p.strip("\"'")
    p = os.path.expandvars(os.path.expanduser(p))
    m = re.match(r"^/([a-zA-Z])(/.*)?$", p)
    if m and os.name == "nt":
        p = f"{m.group(1).upper()}:{m.group(2) or '/'}"
    if not os.path.isabs(p):
        p = os.path.join(cwd, p)
    return os.path.normcase(os.path.abspath(p))


def repo_for_path(data: dict, ws: str, path: str) -> str | None:
    wsn = os.path.normcase(os.path.abspath(ws))
    if not (path == wsn or path.startswith(wsn + os.sep)):
        return None
    rel = path[len(wsn):].lstrip(os.sep)
    if not rel:
        return None
    first = rel.split(os.sep)[0]
    for name, r in data["repos"].items():
        if os.path.normcase(r.get("dir", name)) == first:
            return name
    return f"?{first}"


def hook_decision(payload: dict, ws_override: str | None = None) -> tuple[bool, str]:
    """Return (allowed, reason)."""
    cmd = (payload.get("tool_input") or {}).get("command") or ""
    if not any(p.search(cmd) for p in GATED):
        return True, "not a gated command"
    cwd = payload.get("cwd") or os.getcwd()
    try:
        ws = find_workspace(ws_override, start=cwd)
    except ContribError:
        # try the project dir the agent was started in
        proj = os.environ.get("CONTRIB_PROJECT_DIR")
        if not proj:
            return True, "no workspace"
        try:
            ws = find_workspace(None, start=proj)
        except ContribError:
            return True, "no workspace"
    data = Store(ws).load()
    targets: set[str] = set()
    slugs = {r["slug"].lower(): k for k, r in data["repos"].items()}
    wsn = os.path.normcase(os.path.abspath(ws))
    cwdn = os.path.normcase(os.path.abspath(cwd))
    in_ws = cwdn == wsn or cwdn.startswith(wsn + os.sep)
    found_slugs = SLUG_RE.findall(cmd)
    for s in found_slugs:
        if s.lower() in slugs:
            targets.add(slugs[s.lower()])
        elif in_ws:
            targets.add(f"?{s}")
    paths = [to_native(m, cwd) for m in CD_RE.findall(cmd)] + [to_native(m, cwd) for m in GIT_C_RE.findall(cmd)]
    if not paths and not found_slugs:
        paths = [cwdn]
    for p in paths:
        name = repo_for_path(data, ws, p)
        if name:
            targets.add(name)
    if not targets:
        return True, "not a workspace repo"
    blocked = []
    for name in sorted(targets):
        if name.startswith("?"):
            blocked.append(f"{name[1:]} is not registered in contrib (add it with `contrib repo add`)")
            continue
        w = active_work(data, name)
        approved = [x for x in data["work"].values() if x["repo"] == name and x.get("approved")]
        if not approved:
            stage = w["stage"] if w else "no work item"
            blocked.append(f"{name}: not approved (stage: {stage}). Record checks with `contrib verified`, "
                           f"show the user the diff and PR text, and after they say yes run `contrib approve {name}`")
    if blocked:
        return False, "contrib gate: " + "; ".join(blocked)
    return True, "approved: " + ", ".join(sorted(targets))


def cmd_hook(args) -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        allowed, reason = hook_decision(payload, args.workspace)
    except Exception as e:  # fail open: a bug in the gate must not block unrelated work
        print(f"contrib hook error (allowing): {e}", file=sys.stderr)
        return 0
    if allowed:
        return 0
    print(reason, file=sys.stderr)
    return 2


# ---------------------------------------------------------------- CLI


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="contrib", description="Coordinate open-source contribution work across agents.")
    p.add_argument("--version", action="version", version=f"contrib {VERSION}")
    p.add_argument("--workspace", "-w", help="workspace folder (default: CONTRIB_WORKSPACE or search upwards for .contrib/)")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="command")

    def add(name, fn, help_, agent=False, agent_required=False, json_=False):
        sp = sub.add_parser(name, help=help_, description=help_)
        sp.set_defaults(fn=fn)
        if agent:
            sp.add_argument("--agent", "-a", required=agent_required, help="your agent name")
        if json_:
            sp.add_argument("--json", action="store_true", help="machine-readable output")
        return sp

    sp = add("init", cmd_init, "set up a workspace in the current folder")
    sp.add_argument("--github-user")

    sp = add("status", cmd_status, "repos, locks, work and PR counts", json_=True)
    sp.add_argument("--all", action="store_true", help="include dropped repos")

    rp = sub.add_parser("repo", help="add, change or drop repos")
    rsub = rp.add_subparsers(dest="repo_cmd", required=True, metavar="action")
    sp = rsub.add_parser("add", help="register a repo")
    sp.set_defaults(fn=cmd_repo_add)
    sp.add_argument("name")
    sp.add_argument("--slug", required=True, help="owner/repo on GitHub")
    sp.add_argument("--dir", help="folder name in the workspace (default: name)")
    sp.add_argument("--status", default="candidate", help="candidate | active | done | dropped")
    sp.add_argument("--company")
    sp.add_argument("--note")
    sp.add_argument("--agent", "-a")
    sp = rsub.add_parser("set", help="set fields: status=..., notes=..., rules.<name>=...")
    sp.set_defaults(fn=cmd_repo_set)
    sp.add_argument("name")
    sp.add_argument("pairs", nargs="+", metavar="key=value")
    sp.add_argument("--agent", "-a")
    sp = rsub.add_parser("drop", help="mark a repo as dropped")
    sp.set_defaults(fn=cmd_repo_drop)
    sp.add_argument("name")
    sp.add_argument("--reason", required=True)
    sp.add_argument("--agent", "-a")

    sp = add("rules", cmd_rules, "show a repo's contribution rules", json_=True)
    sp.add_argument("name")

    sp = add("claim", cmd_claim, "lock a repo and start or resume a work item", agent=True, agent_required=True, json_=True)
    sp.add_argument("name")
    g = sp.add_mutually_exclusive_group()
    g.add_argument("--task", help="start new work: what you will fix")
    g.add_argument("--pr", type=int, help="resume the work item for this PR (e.g. review follow-up)")
    g.add_argument("--work", help="resume a specific work item id")
    sp.add_argument("--ttl", type=int, default=DEFAULT_TTL_MIN, help=f"lock lifetime in minutes without heartbeat (default {DEFAULT_TTL_MIN})")

    sp = add("heartbeat", cmd_heartbeat, "keep your lock alive", agent=True, agent_required=True)
    sp.add_argument("name")

    sp = add("release", cmd_release, "leave the lock", agent=True, agent_required=True)
    sp.add_argument("name")
    sp.add_argument("--force", action="store_true", help="break someone else's lock")

    sp = add("prepared", cmd_prepared, "the fix is ready locally (uncommitted)", agent=True, agent_required=True)
    sp.add_argument("name")
    sp.add_argument("--branch")
    sp.add_argument("--issue")
    sp.add_argument("--note")

    sp = add("verified", cmd_verified, "record the checks that passed", agent=True, agent_required=True)
    sp.add_argument("name")
    sp.add_argument("--check", "-c", action="append", help="one check and its result (repeat)")
    sp.add_argument("--pr-title")

    sp = add("approve", cmd_approve, "the human approved going public", agent=True)
    sp.add_argument("name")
    sp.add_argument("--work")
    sp.add_argument("--note")

    sp = add("opened", cmd_opened, "a PR was opened (uses up the approval)", agent=True)
    sp.add_argument("name")
    sp.add_argument("--pr", type=int, required=True)
    sp.add_argument("--work")

    sp = add("abandon", cmd_abandon, "give up on a work item", agent=True)
    sp.add_argument("name")
    sp.add_argument("--reason", required=True)
    sp.add_argument("--work")

    add("queue", cmd_queue, "verified work waiting for approval", json_=True)
    add("agents", cmd_agents, "who holds which lock", json_=True)

    sp = add("sync", cmd_sync, "pull PR state from GitHub", agent=True, json_=True)
    sp.add_argument("--user", help="GitHub login (default: the workspace's github_user)")
    sp.add_argument("--discover", action="store_true", help="list public repos with your PRs that aren't registered")

    sp = add("prs", cmd_prs, "list PRs", json_=True)
    sp.add_argument("--repo")
    sp.add_argument("--state", help="open | merged | closed")
    sp.add_argument("--attention", action="store_true", help="only PRs with new activity from others")

    sp = add("seen", cmd_seen, "mark new PR activity as read", agent=True)
    sp.add_argument("ref", help="owner/repo#N or a repo name (all its PRs)")

    sp = add("next", cmd_next, "free repos and a ready prompt for a new agent", json_=True)
    sp.add_argument("--agent", "-a", help="name to put in the prompt")
    sp.add_argument("--repo", help="build the prompt for this repo instead of the first free one")

    sp = add("log", cmd_log, "history, newest first", json_=True)
    sp.add_argument("name", nargs="?")
    sp.add_argument("-n", type=int, default=30)

    add("render", cmd_render, "write .contrib/STATUS.md")
    add("hook", cmd_hook, "PreToolUse gate for agent shell tools (reads hook JSON on stdin)")
    return p


def main(argv: list[str] | None = None) -> int:
    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.fn(args) or 0
    except ContribError as e:
        print(f"error: {e}", file=sys.stderr)
        return e.code


if __name__ == "__main__":
    sys.exit(main())
