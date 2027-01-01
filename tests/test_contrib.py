import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.join(os.path.dirname(HERE), "contrib.py")
sys.path.insert(0, os.path.dirname(HERE))
import contrib  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = self.tmp.name
        self.env = {**os.environ, "CONTRIB_WORKSPACE": self.ws, "PYTHONIOENCODING": "utf-8"}
        self.env.pop("CONTRIB_PROJECT_DIR", None)
        self.ok("init", "--github-user", "me", cwd=self.ws, env={k: v for k, v in self.env.items() if k != "CONTRIB_WORKSPACE"})
        self.ok("repo", "add", "zed", "--slug", "authzed/zed")
        self.ok("repo", "add", "nats", "--slug", "nats-io/natscli", "--dir", "natscli")
        os.makedirs(os.path.join(self.ws, "zed"))
        os.makedirs(os.path.join(self.ws, "natscli"))

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *args, cwd=None, env=None, stdin=None):
        return subprocess.run([sys.executable, TOOL, *args], cwd=cwd or self.ws, env=env or self.env,
                              capture_output=True, text=True, encoding="utf-8", input=stdin)

    def ok(self, *args, **kw):
        r = self.run_cli(*args, **kw)
        self.assertEqual(r.returncode, 0, f"{args}: {r.stdout}{r.stderr}")
        return r

    def fails(self, code, *args, **kw):
        r = self.run_cli(*args, **kw)
        self.assertEqual(r.returncode, code, f"{args}: {r.stdout}{r.stderr}")
        return r

    def state(self):
        with open(os.path.join(self.ws, ".contrib", "state.json"), encoding="utf-8") as f:
            return json.load(f)

    def hook(self, command, cwd):
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd})
        return self.run_cli("hook", stdin=payload)


class LockTests(Base):
    def test_claim_conflict_and_release(self):
        self.ok("claim", "zed", "--agent", "a1", "--task", "fix bulk")
        r = self.fails(contrib.EXIT_LOCKED, "claim", "zed", "--agent", "a2", "--task", "other")
        self.assertIn("locked by a1", r.stderr)
        self.fails(contrib.EXIT_LOCKED, "release", "zed", "--agent", "a2")
        self.ok("release", "zed", "--agent", "a1")
        self.ok("claim", "zed", "--agent", "a2", "--work", "zed-1")

    def test_parallel_claims_only_one_wins(self):
        def claim(i):
            return self.run_cli("claim", "zed", "--agent", f"p{i}", "--task", f"t{i}").returncode

        with ThreadPoolExecutor(max_workers=8) as ex:
            codes = list(ex.map(claim, range(8)))
        self.assertEqual(codes.count(0), 1, codes)
        self.assertEqual(codes.count(contrib.EXIT_LOCKED), 7, codes)
        self.assertEqual(len(self.state()["work"]), 1)

    def test_stale_lock_is_taken_over(self):
        self.ok("claim", "zed", "--agent", "a1", "--task", "x", "--ttl", "1")
        st = self.state()
        st["locks"]["zed"]["heartbeat_at"] = "2000-01-01T00:00:00Z"
        with open(os.path.join(self.ws, ".contrib", "state.json"), "w", encoding="utf-8") as f:
            json.dump(st, f)
        self.ok("claim", "zed", "--agent", "a2", "--work", "zed-1")
        self.assertEqual(self.state()["locks"]["zed"]["agent"], "a2")
        with open(os.path.join(self.ws, ".contrib", "log.jsonl"), encoding="utf-8") as f:
            actions = [json.loads(line)["action"] for line in f]
        self.assertIn("lock.takeover", actions)

    def test_reclaim_with_real_task_renames(self):
        self.ok("claim", "zed", "--agent", "a1", "--task", "find a bug")
        self.ok("claim", "zed", "--agent", "a1", "--task", "fix bulk relation")
        st = self.state()
        self.assertEqual(list(st["work"]), ["zed-1"])
        self.assertEqual(st["work"]["zed-1"]["title"], "fix bulk relation")
        self.assertEqual(st["locks"]["zed"]["task"], "fix bulk relation")

    def test_stage_commands_need_the_lock(self):
        self.ok("claim", "zed", "--agent", "a1", "--task", "x")
        self.fails(contrib.EXIT_LOCKED, "prepared", "zed", "--agent", "a2")
        self.ok("prepared", "zed", "--agent", "a1", "--branch", "fix-x")


class GateTests(Base):
    def test_full_flow_and_gates(self):
        self.ok("claim", "zed", "--agent", "a1", "--task", "fix bulk")
        self.fails(contrib.EXIT_GATE, "approve", "zed")
        self.ok("prepared", "zed", "--agent", "a1", "--branch", "fix-bulk")
        self.fails(contrib.EXIT_USAGE, "verified", "zed", "--agent", "a1")
        self.ok("verified", "zed", "--agent", "a1", "-c", "tests pass", "-c", "fails on old code", "--pr-title", "fix: bulk")
        q = json.loads(self.ok("queue", "--json").stdout)
        self.assertEqual([w["id"] for w in q], ["zed-1"])
        self.fails(contrib.EXIT_GATE, "opened", "zed", "--pr", "5")
        self.ok("approve", "zed", "--note", "user said yes")
        self.ok("opened", "zed", "--pr", "5")
        w = self.state()["work"]["zed-1"]
        self.assertEqual((w["stage"], w["pr"], w["approved"]), ("pr_open", 5, False))
        self.ok("release", "zed", "--agent", "a1")

    def test_hook_blocks_until_approved(self):
        repo = os.path.join(self.ws, "zed")
        for cmd in ["git push -u origin fix", 'cd zed && git push', '"$GH" pr create -R authzed/zed --title x',
                    "gh repo fork authzed/zed --clone=false", "git -C zed push origin fix",
                    '"/c/Program Files/GitHub CLI/gh.exe" pr comment 5 -R authzed/zed -b hi']:
            cwd = repo if cmd.startswith("git push") else self.ws
            r = self.hook(cmd, cwd)
            self.assertEqual(r.returncode, 2, f"{cmd}: {r.stderr}")
            self.assertIn("zed", r.stderr)
        self.ok("claim", "zed", "--agent", "a1", "--task", "x")
        self.ok("verified", "zed", "--agent", "a1", "-c", "ok")
        self.ok("approve", "zed")
        self.assertEqual(self.hook("git push -u origin fix", repo).returncode, 0)
        self.assertEqual(self.hook('"$GH" pr create -R authzed/zed', self.ws).returncode, 0)
        # other repos are still blocked
        self.assertEqual(self.hook("cd natscli && git push", self.ws).returncode, 2)
        self.ok("opened", "zed", "--pr", "7")
        self.assertEqual(self.hook("git push", repo).returncode, 2)

    def test_hook_allows_safe_and_outside_commands(self):
        repo = os.path.join(self.ws, "zed")
        for cmd in ["git status", "git stash push -m wip", "gh pr view 5 -R authzed/zed", "gh pr list",
                    "go test ./...", "git commit -m 'push docs'"]:
            self.assertEqual(self.hook(cmd, repo).returncode, 0, cmd)
        outside = tempfile.mkdtemp()
        self.assertEqual(self.hook("git push", outside).returncode, 0)
        # unknown repos inside the workspace are blocked
        os.makedirs(os.path.join(self.ws, "mystery"))
        self.assertEqual(self.hook("git push", os.path.join(self.ws, "mystery")).returncode, 2)
        self.assertEqual(self.hook("gh pr create -R someone/else", self.ws).returncode, 2)

    def test_hook_fails_open_on_garbage(self):
        r = self.run_cli("hook", stdin="not json")
        self.assertEqual(r.returncode, 0)


class SyncTests(Base):
    def test_sync_from_fixture(self):
        nodes = [
            {"number": 736, "title": "fix: bulk", "url": "u1", "state": "OPEN", "isDraft": False,
             "createdAt": "2027-01-01T10:00:00Z", "updatedAt": "2027-01-01T12:00:00Z", "mergedAt": None, "closedAt": None,
             "headRefName": "fix", "baseRefName": "main", "reviewDecision": "REVIEW_REQUIRED",
             "repository": {"nameWithOwner": "authzed/zed"},
             "comments": {"totalCount": 1, "nodes": [{"author": {"__typename": "Bot", "login": "github-actions"}, "createdAt": "2027-01-01T11:00:00Z"}]},
             "reviews": {"totalCount": 0, "nodes": []},
             "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]}},
            {"number": 9, "title": "old", "url": "u2", "state": "MERGED", "isDraft": False,
             "createdAt": "2026-12-01T10:00:00Z", "updatedAt": "2026-12-02T10:00:00Z", "mergedAt": "2026-12-02T10:00:00Z", "closedAt": "2026-12-02T10:00:00Z",
             "headRefName": "x", "baseRefName": "main", "reviewDecision": "APPROVED",
             "repository": {"nameWithOwner": "lancedb/lancedb-go"},
             "comments": {"totalCount": 0, "nodes": []}, "reviews": {"totalCount": 0, "nodes": []}, "commits": {"nodes": []}},
        ]
        fx = os.path.join(self.ws, "fx.json")
        with open(fx, "w", encoding="utf-8") as f:
            json.dump(nodes, f)
        env = {**self.env, "CONTRIB_SYNC_FIXTURE": fx}
        self.ok("claim", "zed", "--agent", "a1", "--task", "x")
        self.ok("verified", "zed", "--agent", "a1", "-c", "ok")
        self.ok("approve", "zed")
        self.ok("opened", "zed", "--pr", "736")
        self.ok("sync", env=env)
        st = self.state()
        self.assertFalse(st["prs"]["authzed/zed#736"]["attention"])  # bot comments don't count
        self.assertNotIn("lancedb-go", st["repos"])  # unregistered repos are not tracked
        self.assertNotIn("lancedb/lancedb-go#9", st["prs"])
        self.assertIn("lancedb/lancedb-go: #9", self.ok("sync", "--discover", env=env).stdout)
        # a human review arrives
        nodes[0]["reviews"] = {"totalCount": 1, "nodes": [{"author": {"__typename": "User", "login": "maint"}, "submittedAt": "2027-01-02T09:00:00Z", "state": "COMMENTED"}]}
        nodes[0]["state"] = "MERGED"
        with open(fx, "w", encoding="utf-8") as f:
            json.dump(nodes, f)
        r = self.ok("sync", env=env)
        self.assertIn("OPEN -> MERGED", r.stdout)
        st = self.state()
        self.assertTrue(st["prs"]["authzed/zed#736"]["attention"])
        self.assertEqual(st["work"]["zed-1"]["stage"], "merged")
        self.ok("seen", "authzed/zed#736")
        self.assertFalse(self.state()["prs"]["authzed/zed#736"]["attention"])
        status = json.loads(self.ok("status", "--json").stdout)
        self.assertEqual(status["summary"]["prs_merged"], 1)


class NextTests(Base):
    def test_next_skips_locked_and_fills_prompt(self):
        self.ok("repo", "set", "nats", "rules.dco=true", "rules.author_name=Jane Doe")
        self.ok("claim", "zed", "--agent", "a1", "--task", "x")
        js = json.loads(self.ok("next", "--agent", "b2", "--json").stdout)
        self.assertEqual(js["free"], ["nats"])
        self.assertIn("claim nats --agent b2", js["prompt"])
        self.assertIn("author_name: Jane Doe", js["prompt"])
        self.assertNotIn("{", js["prompt"].replace("{{", ""))
        self.fails(contrib.EXIT_LOCKED, "next", "--repo", "zed")

    def test_drop_and_render(self):
        self.ok("repo", "drop", "nats", "--reason", "bans AI PRs")
        self.fails(contrib.EXIT_ERROR, "claim", "nats", "--agent", "a", "--task", "x")
        self.ok("render")
        self.assertTrue(os.path.exists(os.path.join(self.ws, ".contrib", "STATUS.md")))


if __name__ == "__main__":
    unittest.main()
