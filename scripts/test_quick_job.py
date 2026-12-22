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
    if mode in ("background", "background_done"):
        rows.append({"type": "GENERIC", "status": "RUNNING", "content": "Tool is running as a background task with task id: c1/task-7\nTask Description: make"})
        say(content="started the tests, waiting")
        rows.append({"type": "SYSTEM_MESSAGE", "status": "DONE", "content": "Background command is still running"})
    if mode == "background_done":
        rows.append({"type": "SYSTEM_MESSAGE", "status": "DONE", "content": 'Task id "c1/task-7" finished with result:'})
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
    """`do`/`ship` with the real run_cast and registry; only the member call is faked."""

    def setUp(self):
        super().setUp()
        cfg = self.tmp / "cfg"; cfg.mkdir()
        member = {"kind": "codex", "cmd": ["true"], "short": "x", "label": "x"}
        env = {"HARNESS_LOOP_REGISTRY": str(cfg / "registry.json"), "HARNESS_LOOP_STATE": str(cfg / "state.json"), "HARNESS_LOOP_ALLOW_MAIN": ""}
        self.calls, self.fail, self.problems = [], None, []
        reg = {"members": {"codex": member, "agy": dict(member)}, "tested": {}, "scenes": {}}
        (cfg / "registry.json").write_text(json.dumps(reg))
        for p in (mock.patch.dict(os.environ, env), mock.patch.object(qj.hr, "config_path", lambda: cfg / "registry.json"),
                  mock.patch.object(qj.hr, "state_path", lambda: cfg / "state.json"),
                  mock.patch.object(qj.hr, "load_registry", lambda auto_scan=False: json.loads(json.dumps(reg))),
                  mock.patch.object(qj.sh.hr, "call_registered_member", self.member)):
            p.start(); self.addCleanup(p.stop)

    def member(self, reg, name, *, folder, prompt, resume=None, **kw):
        self.calls.append((name, resume))
        wt = Path(folder)
        (wt / "深 层").mkdir(exist_ok=True)
        (wt / "深 层" / "b.txt").write_text("two" if "TWO" in prompt else "one")
        if self.fail:
            raise self.fail
        return {"answer": "头" + "长" * 5000 + "尾", "session": "s1", "problems": self.problems, "warnings": ["留意"]}

    def job(self, name="j", task="ONE", **kw):
        return qj.do_job(self.repo, name, task, **kw)

    def refuse(self, words, name="j", msg="feat: x"):
        head = git(self.repo, "log", "--all", "--format=%H %s")
        with self.assertRaisesRegex(ValueError, words):
            qj.ship_job(self.repo, name, msg)
        self.assertEqual(git(self.tmp / "origin.git", "branch").strip(), "", "nothing may reach origin")
        return head

    def test_do_again_ship(self):
        r = self.job(check="grep -q two '深 层/b.txt'")
        self.assertEqual((r["exit_code"], r["branch"], r["changed"]), (5, "feat/j", ["深 层/b.txt"]))
        text = qj.format_job(r)
        self.assertLess(len(text), 2500)
        self.assertLess(len(json.dumps(r, ensure_ascii=False)), 3500)
        for words in ("尾", "提醒: 留意", "完整日志"):
            self.assertIn(words, text)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        for kw in ({}, {"to": "agy", "again": True}):
            with self.assertRaises(ValueError):
                self.job(**kw)
        r = qj.do_job(Path(r["worktree"]), "j", "TWO", again=True)  # from inside the worktree; the check is remembered
        self.assertEqual(r["exit_code"], 0, qj.format_job(r))
        self.assertEqual(self.calls[-1], ("codex", "s1"))
        got = qj.ship_job(self.repo, "j", "feat: b")
        self.assertEqual((got["files"], got["pushed"]), (1, True))
        self.assertEqual(git(self.tmp / "origin.git", "branch", "--format=%(refname:short)").split(), ["feat/j"])
        self.assertEqual(git(self.repo, "log", "--format=%s", "main").strip(), "init")

    def test_failure_can_be_retried_at_once_in_the_same_session(self):
        self.fail = qj.hr.RegistryError("boom")
        self.fail.session = "s9"
        self.assertEqual(self.job()["exit_code"], 2)
        with self.assertRaisesRegex(ValueError, "rests for"):
            self.job("other")
        self.assertFalse((self.tmp / "r-other").exists())
        self.fail = None
        self.assertEqual(self.job(again=True)["exit_code"], 0)
        self.assertEqual(self.calls[-1], ("codex", "s9"))

    def test_refused_dispatch_leaves_nothing_behind(self):
        with self.assertRaisesRegex(ValueError, "Unknown member"):
            self.job(to="helum")
        self.assertEqual(self.job(to="agy")["exit_code"], 0)

    def test_check_is_skipped_after_a_boundary_violation(self):
        self.problems = ["made a commit"]
        r = self.job(check="true")
        self.assertEqual((r["exit_code"], r["check"]), (3, None))

    def test_base_head_is_the_callers_checkout(self):
        cur = self.tmp / "cur"
        git(self.repo, "worktree", "add", "-q", "-b", "feat/cur", str(cur))
        (cur / "cur.txt").write_text("x"); git(cur, "add", "cur.txt"); git(cur, "commit", "-qm", "cur")
        self.assertTrue((Path(qj.do_job(cur, "j", "ONE")["worktree"]) / "cur.txt").exists())

    def test_ship_only_touches_its_own_job(self):
        other = self.tmp / "r-server"
        subprocess.run(["git", "init", "-q", "-b", "dev", str(other)], check=True)
        (other / "wip.txt").write_text("x")
        self.refuse("No job", "server")
        self.assertIn("?? wip.txt", git(other, "status", "--porcelain"))
        wt = Path(self.job()["worktree"])
        git(wt, "switch", "-q", "-c", "release")
        self.refuse("belongs to feat/j")
        with self.assertRaisesRegex(ValueError, "belongs to feat/j"):
            self.job(again=True)

    def test_ship_refuses_secrets_anywhere_in_the_push(self):
        wt = Path(self.job()["worktree"])
        self.refuse("AI signature", msg="feat: x\n\nCo-Authored-By: Claude <x@y>")
        (wt / ".env").write_text("A=1")
        self.refuse("secret file")
        (wt / ".env").unlink()
        for token in ("ghp_" + "a1B2" * 9, "github_pat_" + "a1B2_" * 9):
            (wt / "c.py").write_text(f"t = '{token}'\n")
            for cfg in (("color.ui", "always"), ("diff.external", "true")):
                git(wt, "config", *cfg)
                self.refuse("Possible secret in the changes")
                git(wt, "config", "--unset", cfg[0])
        self.assertEqual(git(wt, "log", "--format=%s").split(), ["init"])
        git(wt, "add", "-A"); git(wt, "commit", "-qm", "oops"); git(wt, "rm", "-q", "c.py"); git(wt, "commit", "-qm", "hide")
        self.refuse("commits not yet on origin")

    def test_first_push_scans_the_whole_history(self):
        (self.repo / "old.py").write_text("t = '" + "ghp_" + "a1B2" * 9 + "'\n")
        git(self.repo, "add", "old.py"); git(self.repo, "commit", "-q", "--amend", "--no-edit")  # in the root commit
        git(self.repo, "config", "log.showRoot", "false")
        self.job()
        self.refuse("commits not yet on origin")
        # A stale tracking ref does not prove that origin has the commit; once it really does, it is not news.
        git(self.repo, "update-ref", "refs/remotes/origin/main", "main")
        self.refuse("commits not yet on origin")
        git(self.repo, "push", "-q", "origin", "main")
        qj.ship_job(self.repo, "j", "feat: x")

    def test_ship_pushes_one_branch_and_no_tags(self):
        git(self.repo, "config", "push.followTags", "true")
        git(self.repo, "tag", "-a", "v1", "-m", "v1")
        self.job()
        qj.ship_job(self.repo, "j", "feat: x")
        self.assertEqual(git(self.tmp / "origin.git", "for-each-ref", "--format=%(refname)").split(), ["refs/heads/feat/j"])

    def test_ship_reruns_the_check(self):
        wt = Path(self.job(check="echo WHY; test -e fixed")["worktree"])
        self.refuse("(?s)Check failed.*WHY")
        self.assertEqual(git(wt, "log", "--format=%s").split(), ["init"])
        (wt / "fixed").write_text("x")
        qj.ship_job(self.repo, "j", "feat: x")

    def test_check_sees_the_staged_changes(self):
        wt = Path(self.job(check="! git diff --cached | grep BAD")["worktree"])
        (wt / "m.yaml").write_text("BAD\n")
        self.refuse("Check failed")
        self.assertEqual(git(wt, "diff", "--cached", "--name-only"), "")
        (wt / "m.yaml").write_text("good\n")
        qj.ship_job(self.repo, "j", "feat: x")

    def test_check_that_edits_files_is_not_shipped_unseen(self):
        wt = Path(self.job()["worktree"])
        job = qj._state_dir(self.repo, "j") / "job.json"
        job.write_text(json.dumps({**json.loads(job.read_text()), "check": "echo formatted > a.txt"}))
        self.refuse("The check changed files")
        qj.ship_job(self.repo, "j", "feat: x")  # settled now
        self.assertEqual(git(wt, "show", "HEAD:a.txt"), "formatted\n")

    def test_dirty_submodule_is_not_blamed_on_the_check(self):
        git(self.repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(self.repo), "sub"); git(self.repo, "commit", "-qm", "sub")
        wt = Path(self.job(check="true")["worktree"])
        git(wt, "-c", "protocol.file.allow=always", "submodule", "update", "-q", "--init")
        (wt / "sub" / "junk").write_text("x")
        qj.ship_job(self.repo, "j", "feat: x", push=False)

    def test_scan_leaves_local_refs_alone(self):
        git(self.repo, "push", "-q", "origin", "main")
        other = self.tmp / "other"
        subprocess.run(["git", "clone", "-q", "-b", "main", str(self.tmp / "origin.git"), str(other)], check=True)
        git(other, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "newer"); git(other, "push", "-q", "origin", "HEAD")
        for key in ("fetch.prune", "fetch.pruneTags"):
            git(self.repo, "config", key, "true")
        git(self.repo, "config", "--add", "remote.origin.fetch", "+refs/tags/*:refs/tags/*")
        git(self.repo, "tag", "-a", "v1", "-m", "only here")
        self.job()
        qj.ship_job(self.repo, "j", "feat: x")
        self.assertEqual(git(self.repo, "tag").split(), ["v1"])

    def _published_secret(self):
        """origin has an old commit with a credential; the job starts from there."""
        (self.repo / "old.py").write_text("t = '" + "ghp_" + "a1B2" * 9 + "'\n")
        git(self.repo, "add", "old.py"); git(self.repo, "commit", "-qm", "old")

    def test_scan_asks_the_real_push_destination(self):
        self._published_secret()
        real, decoy = self.tmp / "origin.git", self.tmp / "decoy.git"
        subprocess.run(["git", "init", "-q", "--bare", str(decoy)], check=True)
        git(self.repo, "push", "-q", str(decoy), "main")
        git(self.repo, "remote", "set-url", "origin", "short:x")
        git(self.repo, "config", f"url.{real}.insteadOf", "short:x")
        git(self.repo, "config", f"url.{decoy}.insteadOf", str(real)[:-4])
        self.job()
        self.refuse("commits not yet on origin")
        git(self.repo, "config", f"url.{decoy}.insteadOf", str(real))  # as long as the identity rule
        with self.assertRaisesRegex(ValueError, "rewrites the push URL twice|not yet on origin"):
            qj.ship_job(self.repo, "j", "feat: x")

    def test_each_push_destination_is_scanned_on_its_own(self):
        self._published_secret()
        two = self.tmp / "two.git"
        subprocess.run(["git", "init", "-q", "--bare", str(two)], check=True)
        for url, extra in ((self.tmp / "origin.git", "one"), (two, "two")):
            git(self.repo, "switch", "-q", "--detach", "main"); git(self.repo, "commit", "-q", "--allow-empty", "-m", extra)
            git(self.repo, "push", "-q", str(url), "HEAD:refs/heads/main")
            git(self.repo, "remote", "set-url", "--add", "--push", "origin", str(url))
        git(self.repo, "switch", "-q", "main")
        self.job()
        qj.ship_job(self.repo, "j", "feat: x")
        self.assertIn("feat/j", git(two, "branch"))
        git(two, "update-ref", "-d", "refs/heads/main"); git(two, "update-ref", "-d", "refs/heads/feat/j")
        with self.assertRaisesRegex(ValueError, "not yet on origin"):
            qj.ship_job(self.repo, "j", "feat: x")

    def test_ship_never_drops_index_only_content(self):
        wt = Path(self.job()["worktree"])
        (wt / "n.txt").write_text("only copy"); git(wt, "add", "n.txt"); (wt / "n.txt").unlink()
        self.refuse("differs from the file on disk: n.txt")
        self.assertEqual(git(wt, "show", ":n.txt"), "only copy")
        git(wt, "reset", "-q")
        (wt / "a.txt").write_text("fix"); git(wt, "add", "a.txt"); (wt / "a.txt").write_text("other edit")
        self.refuse("differs from the file on disk: a.txt")
        self.assertEqual(git(wt, "show", ":a.txt"), "fix")
        git(wt, "reset", "-q", "--hard")
        git(wt, "rm", "-q", "--cached", "a.txt")
        self.refuse("differs from the file on disk: a.txt")

    def test_ship_merge_states(self):
        wt = Path(self.job()["worktree"])
        (wt / "a.txt").write_text("job\n"); git(wt, "add", "-A"); git(wt, "commit", "-qm", "job")
        (self.repo / "a.txt").write_text("main\n"); git(self.repo, "commit", "-qam", "main moved")
        subprocess.run(["git", "-C", str(wt), "merge", "main"], capture_output=True)
        self.refuse("merge conflicts")
        (wt / "a.txt").write_text("both\n"); git(wt, "add", "a.txt")
        qj.ship_job(self.repo, "j", "chore: merge main")
        self.assertEqual(len(git(wt, "log", "-1", "--format=%P").split()), 2)

    def test_ship_keeps_the_index_meaning(self):
        (self.repo / ".gitignore").write_text("*.cfg\n*.gen\n")
        (self.repo / "local.cfg").write_text("x"); git(self.repo, "add", "-f", ".gitignore", "local.cfg"); git(self.repo, "commit", "-qm", "cfg")
        wt = Path(self.job()["worktree"])
        git(wt, "mv", "a.txt", "z.txt"); git(wt, "rm", "-q", "--cached", "local.cfg")
        (wt / "n.gen").write_text("x"); git(wt, "add", "-f", "n.gen")
        qj.ship_job(self.repo, "j", "feat: mv", push=False)
        files = git(wt, "-c", "core.quotePath=false", "ls-files").split("\n")
        self.assertEqual(sorted(f for f in files if f), [".gitignore", "n.gen", "z.txt", "深 层/b.txt"])
        (wt / "z.txt").write_text("staged"); git(wt, "add", "z.txt"); (wt / "z.txt").write_text("a\n")
        self.refuse("differs from the file on disk")

    def test_ship_refuses_nested_repo_and_unfinished_gemini(self):
        wt = Path(self.job()["worktree"])
        subprocess.run(["git", "init", "-q", str(wt / "sub")], check=True)
        git(wt / "sub", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
        self.refuse("Nested git repository")
        Path(git(wt, "rev-parse", "--absolute-git-dir").strip(), "agy-worker.json").write_text("{}")
        self.refuse("may still be writing")
        with self.assertRaisesRegex(ValueError, "may still be writing"):
            self.job(again=True)

    def test_hook_verdict_is_visible(self):
        self.job()
        hook = self.repo / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\nfor i in $(seq 1 200); do echo rule $i ok; done\necho BLOCKED rule 201\nexit 1\n"); hook.chmod(0o755)
        self.refuse("BLOCKED rule 201")

    def test_running_job_is_exclusive(self):
        self.job()
        with qj._exclusive(qj._state_dir(self.repo, "j"), "j"):
            self.refuse("still running")

    def test_default_branch_and_tag_named_main_are_protected(self):
        git(self.repo, "tag", "main")
        with self.assertRaises(qj.wops.WorkspaceError):
            qj.wops.require_work_branch(self.repo)
        git(self.repo, "switch", "-q", "-c", "develop")
        qj.wops.require_work_branch(self.repo)
        git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/develop")
        with self.assertRaises(qj.wops.WorkspaceError):
            qj.wops.require_work_branch(self.repo)

    def test_check_timeout_is_a_failure(self):
        r = self.job(check="sleep 30", check_timeout=1)
        self.assertEqual((r["exit_code"], r["check"]["exit_code"]), (5, 124))


class WindowsImportTest(unittest.TestCase):
    def test_cli_loads_without_fcntl(self):
        code = ("import sys; sys.modules['fcntl'] = None; import v2_cli, quick_job as q\n"
                "try: q.ship_job('.', 'x', 'm')\nexcept ValueError as e: print(e)")
        r = subprocess.run([sys.executable, "-B", "-c", code], cwd=Path(__file__).parent, capture_output=True, text=True)
        self.assertIn("need macOS or Linux", r.stdout, r.stderr)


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
        env = {**os.environ, "HOME": str(self.tmp / "home"), "FAKE_MODE": mode, "FAKE_WT": str(self.wt), "FAKE_MAIN": str(self.repo), "AGY_WORKER_QUIET": "1"}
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
        r = self.run_worker("approval", "--timeout", "7", "--json")
        self.assertEqual(r.returncode, 3)
        out = json.loads(r.stdout)
        self.assertEqual((out["conversation_id"], out["response"], out["usage"]), ("c1", "", False))
        r = self.run_worker("ok", "--json")  # Gemini may still be writing there
        self.assertEqual((r.returncode, json.loads(r.stdout)["usage"]), (2, True))

    def test_interrupted_launch_blocks_a_second_one(self):
        api = self.tmp / "home/.gemini/antigravity/bin/agentapi"
        api.write_text("#!/usr/bin/env python3\nimport os, signal\nos.kill(os.getppid(), signal.SIGKILL)\n")
        self.assertEqual(self.run_worker("ok").returncode, -9)
        api.write_text(FAKE_AGENTAPI)
        r = self.run_worker("ok", "--json")
        self.assertEqual((r.returncode, json.loads(r.stdout)["usage"]), (2, True))
        self.assertFalse((self.wt / "new.txt").exists())
        marker = Path(git(self.wt, "rev-parse", "--absolute-git-dir").strip()) / "agy-worker.json"
        marker.unlink()
        api.write_text("#!/bin/sh\necho odd reply; exit 1\n")  # the task may have been accepted before the error
        r = self.run_worker("ok")
        self.assertEqual(r.returncode, 3)
        self.assertIn(f"delete {marker}", r.stderr)
        self.assertEqual(self.run_worker("ok").returncode, 2)

    def test_one_launcher_per_worktree(self):
        import fcntl
        with open(git(self.wt, "rev-parse", "--absolute-git-dir").strip() + "/agy-worker.json.lock", "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            r = self.run_worker("ok")
        self.assertEqual(r.returncode, 2)
        self.assertIn("another agy-worker", r.stderr)

    def test_background_command_must_finish_first(self):
        self.assertEqual(self.run_worker("background_done").returncode, 0)
        self.assertEqual(self.run_worker("background", "--timeout", "7").returncode, 3)

    def test_dirty_non_utf8_main_checkout(self):
        (self.repo / "a.txt").write_bytes("中文\n".encode("gbk"))
        self.assertEqual(self.run_worker("ok").returncode, 0)

    def test_refuses_main_hidden_and_non_worktree(self):
        hidden = self.tmp / ".w" / "y"
        git(self.repo, "worktree", "add", "-q", "-b", "feat/y", str(hidden))
        for wt, words in ((self.repo, "refusing to write on main"), (hidden, "hidden directory"), (self.tmp, "not the top")):
            r = self.run_worker("ok", wt=wt)
            self.assertEqual(r.returncode, 2)
            self.assertIn(words, r.stderr)

    def test_bridge_exit_code_and_long_prompts(self):
        bridge = WORKER.parent / "agy-bridge"
        ask = self.tmp / "home/.local/bin/agy-ask"
        env = {**os.environ, "HOME": str(self.tmp / "home"), "FAKE_MODE": "commit", "FAKE_WT": str(self.wt), "FAKE_MAIN": str(self.repo), "AGY_WORKER_QUIET": "1"}

        def call(*args):
            r = subprocess.run([str(bridge), *args], cwd=self.wt, env=env, capture_output=True, text=True)
            return r.returncode, json.loads(r.stdout)

        write = ("--mode", "accept-edits", "-p", "task", "--output-format")
        self.assertEqual(call(*write, "stream-json")[0], 4)  # delegate only sees the exit code
        rc, out = call(*write, "json")
        self.assertEqual((rc, bool(out["problems"])), (0, True))
        rc, out = call("--mode", "plan", "-p", "q")
        self.assertEqual((rc, out["usage"]), (2, True))  # no agy-ask on this machine
        ask.parent.mkdir(parents=True)
        ask.write_text("#!/usr/bin/env python3\nimport sys\nprint('conversation: c9\\nmodel: flash\\n---\\n' + str(len(sys.argv[-1])) + ' SECRET' * ('MARK' in sys.argv[-1]) + '\\n---')\n")
        ask.chmod(0o755)
        with mock.patch.dict(os.environ, env):
            member = {"kind": "agy", "cmd": [str(bridge)], "model": "gemini-4-carbon-high"}
            def ask_via_registry(prompt):
                return qj.hr.call_registered_member({"members": {"g": member}}, "g", folder=str(self.wt), prompt=prompt, write=False, timeout_minutes=1)
            (self.wt / "big.txt").write_text("MARK\n" + "y" * 200_000)
            git(self.wt, "add", "big.txt")
            own = qj.wops.collect_complete_diff(self.wt)
            self.addCleanup(os.unlink, own["temp_file"])
            got = ask_via_registry("x" * 120_000 + "\n" + own["block"])
            self.assertIn("SECRET", got["answer"])  # a long prompt and our own spilled diff arrive in full
            self.assertIn("model mismatch", got["problems"][0])
            self.assertFalse(got.get("session"))
            private = self.tmp / "hl-diff-private.diff"; private.write_text("MARK")
            for prompt in (f"Diff file (HEAD, 4 bytes): {private}", f"The complete prompt is saved at {private}. Read that file first."):
                with self.assertRaises(qj.hr.RegistryError) as caught:
                    ask_via_registry(prompt)
                self.assertEqual(caught.exception.code, 1)
            (self.wt / ".gitignore").write_text("local.cfg\n"); (self.wt / "local.cfg").write_text("x")
            (self.wt / "link").symlink_to(private); (self.wt / ".env").write_text("x")
            for name in (private, "../r/a.txt", "link", ".env", ".ENV", "local.cfg", "LOCAL.cfg", ".git", ".GIT", "missing.txt"):
                with self.assertRaisesRegex(qj.hr.RegistryError, "附件只能是"):
                    ask_via_registry(f"q\n附件：{name}")
            ask_via_registry("q\n附件：a.txt")
            r = subprocess.run([str(bridge), "--mode", "plan", "-p", "q\n附件：.GIT/config"], cwd=self.repo, capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, r.stdout)


if __name__ == "__main__":
    unittest.main()
