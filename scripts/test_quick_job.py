#!/usr/bin/env python3
"""`do` / `ship` and `agy-worker`, against fake members and a fake Antigravity."""
import json, os, stat, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import quick_job as qj

WORKER = Path(__file__).resolve().parent.parent / "bin" / "agy-worker"

FAKE_AGENTAPI = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
mode, home, wt = os.environ["FAKE_MODE"], os.environ["HOME"], os.environ["FAKE_WT"]
model = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--model=")), "gemini-helium-tiered-xhigh")
cid = "c1"
log = f"{home}/.gemini/antigravity/brain/{cid}/.system_generated/logs"
os.makedirs(log, exist_ok=True)
rows = [{"type": "USER_INPUT", "status": "DONE", "content": sys.argv[-1]}]
def say(**k): rows.append({"type": "PLANNER_RESPONSE", "status": "DONE", "model": "flash" if mode == "downgrade" else model, **k})
say(content="I will edit now", tool_calls=[{"name": "edit_file", "args": {}}])
if mode != "approval":
    open(f"{wt}/new.txt", "a").write("x\n")
    if mode == "commit":
        subprocess.run(["git", "-C", wt, "add", "new.txt"]); subprocess.run(["git", "-C", wt, "commit", "-qm", "x"])
    if mode == "outside":
        open(os.environ["FAKE_MAIN"] + "/stray.txt", "w").write("x")
    rows.append({"type": "GENERIC", "status": "DONE", "content": "ok"})
    say(content="done " + mode)
with open(f"{log}/transcript.jsonl", "a") as fh:
    fh.writelines(json.dumps(r) + "\n" for r in rows)
print(json.dumps({"response": {"newConversation": {"conversationId": cid}}} if sys.argv[1] == "new-conversation" else {"response": {}}))
'''


def git(d, *a):
    return subprocess.run(["git", "-C", str(d), *a], check=True, capture_output=True, text=True).stdout


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = Path(t.name).resolve()
        self.repo = self.tmp / "r"
        subprocess.run(["git", "init", "-q", "--bare", str(self.tmp / "origin.git")], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        git(self.repo, "config", "user.name", "t"); git(self.repo, "config", "user.email", "t@t")
        (self.repo / "a.txt").write_text("a\n")
        git(self.repo, "add", "a.txt"); git(self.repo, "commit", "-qm", "init")
        git(self.repo, "remote", "add", "origin", str(self.tmp / "origin.git"))


class QuickJobTest(Base):
    def cast(self, scene, wt, task, *, to_members=None, resume_ref="", allow_dirty=False, timeout_minutes=None):
        self.calls.append((to_members, resume_ref, allow_dirty))
        (wt / "深 层").mkdir(exist_ok=True)
        (wt / "深 层" / "b.txt").write_text(task)
        if self.fail:
            return {"exit_code": 2, "guard_reasons": [], "results": [{"ok": False, "member": "codex", "error": "boom", "duration_sec": 1}]}
        return {"exit_code": 0, "guard_reasons": [], "results": [
            {"ok": True, "member": "codex", "answer": "头" + "长" * 5000 + "尾", "session_ref": "codex:s1", "duration_sec": 1}]}

    def setUp(self):
        super().setUp()
        self.calls, self.fail = [], False
        p = mock.patch.object(qj.sh, "run_cast", self.cast)
        p.start(); self.addCleanup(p.stop)

    def test_do_again_ship(self):
        r = qj.do_job(self.repo, "j", "one", check="grep -q two '深 层/b.txt'")
        self.assertEqual((r["exit_code"], r["branch"], r["changed"]), (5, "feat/j", ["深 层/b.txt"]))
        text = qj.format_job(r)
        self.assertLess(len(text), 2500)
        self.assertIn("尾", text)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        with self.assertRaises(ValueError):
            qj.do_job(self.repo, "j", "one")
        with self.assertRaises(ValueError):
            qj.do_job(self.repo, "j", "one", to="agy", again=True)
        wt = Path(r["worktree"])
        r = qj.do_job(wt, "j", "two", again=True)  # called from inside the worktree; the check is remembered
        self.assertEqual(r["exit_code"], 0)
        self.assertEqual(self.calls[-1], (["codex"], "codex:s1", True))
        got = qj.ship_job(self.repo, "j", "feat: b")
        self.assertEqual((got["files"], got["pushed"]), (1, True))
        self.assertEqual(git(self.tmp / "origin.git", "branch", "--format=%(refname:short)").split(), ["feat/j"])
        self.assertEqual(git(self.repo, "log", "--format=%s", "main").strip(), "init")

    def test_failed_worker_can_be_retried(self):
        self.fail = True
        self.assertEqual(qj.do_job(self.repo, "j", "one", check="false")["exit_code"], 2)
        self.fail = False
        self.assertEqual(qj.do_job(self.repo, "j", "one", again=True, check="true")["exit_code"], 0)
        self.assertEqual(self.calls[-1], (["codex"], "", True))

    def test_ship_refusals_leave_nothing_committed(self):
        wt = Path(qj.do_job(self.repo, "j", "one")["worktree"])
        with self.assertRaises(ValueError):
            qj.ship_job(self.repo, "j", "feat: x\n\nCo-Authored-By: Claude <x@y>")
        (wt / ".env").write_text("A=1")
        with self.assertRaisesRegex(ValueError, "secret file"):
            qj.ship_job(self.repo, "j", "feat: x")
        (wt / ".env").unlink()
        (wt / "c.py").write_text("t = 'ghp_" + "a1B2" * 9 + "'\n")
        with self.assertRaisesRegex(ValueError, "Possible secret"):
            qj.ship_job(self.repo, "j", "feat: x")
        self.assertEqual(git(wt, "log", "--format=%s").split(), ["init"])
        git(wt, "switch", "-q", "--detach"); git(self.repo, "switch", "-q", "-c", "other"); git(wt, "switch", "-q", "main")
        with self.assertRaisesRegex(ValueError, "Refusing"):
            qj.ship_job(self.repo, "j", "feat: x")

    def test_rename_and_delete_are_shipped(self):
        wt = Path(qj.do_job(self.repo, "j", "one")["worktree"])
        git(wt, "mv", "a.txt", "z.txt")
        qj.ship_job(self.repo, "j", "feat: mv", push=False)
        self.assertEqual(git(wt, "status", "--porcelain"), "")
        self.assertNotIn("a.txt", git(wt, "ls-files").split())

    def test_check_timeout_is_a_failure(self):
        r = qj.do_job(self.repo, "j", "one", check="sleep 30", check_timeout=1)
        self.assertEqual((r["exit_code"], r["check"]["exit_code"]), (5, 124))


class AgyWorkerTest(Base):
    def setUp(self):
        super().setUp()
        agy = self.tmp / "home/.gemini/antigravity"
        (agy / "bin").mkdir(parents=True); (agy / "daemon").mkdir()
        api = agy / "bin/agentapi"
        api.write_text(FAKE_AGENTAPI); api.chmod(api.stat().st_mode | stat.S_IXUSR)
        (agy / "daemon/hub_1.json").write_text(json.dumps({"pid": os.getpid(), "httpPort": 1, "csrfToken": "t"}))
        self.wt = self.tmp / "r-x"
        git(self.repo, "worktree", "add", "-q", "-b", "feat/x", str(self.wt))

    def run_worker(self, mode, *args, wt=None):
        env = {**os.environ, "HOME": str(self.tmp / "home"), "FAKE_MODE": mode, "FAKE_WT": str(self.wt), "FAKE_MAIN": str(self.repo)}
        return subprocess.run([str(WORKER), *args, str(wt or self.wt), "task"], env=env, capture_output=True, text=True)

    def test_modes(self):
        procs = self.run_worker("ok", "--model", "helium")
        self.assertEqual(procs.returncode, 0, procs.stderr)
        self.assertIn("model: gemini-helium-tiered-xhigh", procs.stdout)
        self.assertIn("done ok", procs.stdout)
        self.assertIn("?? new.txt", procs.stdout)
        again = self.run_worker("ok", "--resume", "c1")
        self.assertIn("model: gemini-helium-tiered-xhigh", again.stdout)
        self.assertEqual(self.run_worker("ok", "--resume", "c1", "--model", "neon").returncode, 2)

    def test_downgrade_commit_and_stray_writes_are_reported(self):
        for mode, key, words in (("downgrade", "problems", "model mismatch"), ("outside", "warnings", "main checkout changed"), ("commit", "problems", "made a commit")):
            with self.subTest(mode):
                r = self.run_worker(mode, "--json")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn(words, " ".join(json.loads(r.stdout)[key]))

    def test_unfinished_turn_is_not_success(self):
        r = self.run_worker("approval", "--timeout", "12")
        self.assertEqual(r.returncode, 3)
        self.assertNotIn("I will edit now", r.stdout)

    def test_refuses_main_hidden_and_non_worktree(self):
        hidden = self.tmp / ".w" / "y"
        git(self.repo, "worktree", "add", "-q", "-b", "feat/y", str(hidden))
        for wt, words in ((self.repo, "refusing to write on main"), (hidden, "hidden directory"), (self.tmp, "not the top")):
            r = self.run_worker("ok", wt=wt)
            self.assertEqual(r.returncode, 2)
            self.assertIn(words, r.stderr)


if __name__ == "__main__":
    unittest.main()
