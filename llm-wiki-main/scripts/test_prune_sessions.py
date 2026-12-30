"""Tests for prune_sessions.py on fake Codex and Claude Code homes (no real agent): python3 -I test_prune_sessions.py

Identical copies live in the llm-wiki-zotero, llm-wiki-main and llm-wiki-zotero-chatgpt skills: change all three.
"""
import contextlib, io, json, os, shutil, sqlite3, subprocess, sys, tempfile, time, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import continue_ingestion, prune_sessions as ps

OLD = time.time() - 3 * 86400


class Prune(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.wiki, self.other = t / "wiki", t / "wiki-other"
        self.wiki.mkdir()
        self.other.mkdir()
        self.codex, self.claude = t / "codex", t / "claude"
        self.log = t / "deleted.txt"
        fake = t / "codex-bin"
        if os.name == "nt":
            fake = t / "codex-bin.cmd"
            fake.write_text(f'@echo %3>>"{self.log}"\n')
        else:
            fake.write_text(f"#!/bin/sh\necho \"$3\" >> '{self.log}'\n")
        fake.chmod(0o755)
        self.env = {"CODEX_HOME": str(self.codex), "CLAUDE_CONFIG_DIR": str(self.claude), "CODEX_BIN": str(fake)}
        self.saved = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        self.make_codex()
        self.make_claude()

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def make_codex(self):
        rollouts = self.codex / "sessions"
        rollouts.mkdir(parents=True)
        db = sqlite3.connect(self.codex / "state_5.sqlite")
        db.execute("create table threads (id text, rollout_path text, updated_at int, source text, cwd text, "
                   "first_user_message text)")
        db.execute("create table thread_spawn_edges (parent_thread_id text, child_thread_id text)")

        def thread(tid, source, cwd, msg, updated, parent=None):
            p = rollouts / f"rollout-{tid}.jsonl"
            lines = [{"type": "session_meta", "payload": {"id": tid, "parent_thread_id": parent}}]
            for text in ("# AGENTS.md instructions", "<environment_context>", msg, f"{msg}, again" if msg else ""):
                if text:
                    lines.append({"type": "response_item", "payload": {"type": "message", "role": "user",
                                                                       "content": [{"type": "input_text", "text": text}]}})
            p.write_text("".join(json.dumps(x) + "\n" for x in lines))
            db.execute("insert into threads values (?,?,?,?,?,?)", (tid, str(p), int(updated), source, str(cwd), msg))

        thread("loop", "exec", self.wiki, "Continue ingestion", OLD)                 # old loop session
        thread("reader", '{"subagent":{"thread_spawn":{}}}', self.wiki, "", OLD)
        db.execute("insert into thread_spawn_edges values ('loop', 'reader')")
        thread("guard", '{"subagent":{"other":"guardian"}}', self.wiki, "", OLD, parent="loop")
        thread("fresh", "exec", self.wiki, "Continue ingestion", OLD)                # loop whose subagent is recent
        thread("fresh-r", '{"subagent":{"thread_spawn":{}}}', self.wiki, "", time.time())
        db.execute("insert into thread_spawn_edges values ('fresh', 'fresh-r')")
        thread("tui", "cli", self.wiki, "Continue ingestion", OLD)                   # interactive
        thread("ask", "exec", self.wiki, "What is in this wiki?", OLD)               # other prompt
        thread("away", "exec", self.other, "Continue ingestion", OLD)                # other folder
        db.execute("insert into threads values ('empty', '', ?, 'cli', ?, '')", (int(OLD), str(self.wiki)))  # no rollout
        # threads whose session is already gone: selected as orphans when old and in the wiki
        thread("lost-g", '{"subagent":{"other":"guardian"}}', self.wiki, "", OLD, parent="gone")
        thread("lost-s", '{"subagent":{"thread_spawn":{"parent_thread_id":"gone2","depth":1}}}', self.wiki, "", OLD)
        thread("lost-new", '{"subagent":{"other":"guardian"}}', self.wiki, "", time.time(), parent="gone")
        thread("lost-away", '{"subagent":{"other":"guardian"}}', self.other, "", OLD, parent="gone")
        thread("kid", '{"subagent":{"thread_spawn":{"parent_thread_id":"ask","depth":1}}}', self.wiki, "", OLD)
        db.commit()
        db.close()

    def make_claude(self):
        proj = self.claude / "projects" / "-wiki"
        proj.mkdir(parents=True)

        def session(sid, entry, cwd, prompt, mtime, subagent=True):
            t = proj / f"{sid}.jsonl"
            later = [{"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "content": "x"}]}},
                     {"type": "user", "isMeta": True, "message": {"role": "user", "content": "meta"}},
                     {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "Thanks, stop"}]}},
                     {"type": "user", "message": {"role": "user", "content": "<task-notification>done"}}]
            t.write_text("".join(json.dumps(x) + "\n" for x in [
                {"type": "user", "entrypoint": entry, "cwd": str(cwd), "message": {"role": "user", "content": prompt}},
                *later]))
            files = [t]
            if subagent:
                s = proj / sid / "subagents" / "agent-a.jsonl"
                s.parent.mkdir(parents=True)
                s.write_text("{}\n")
                files.append(s)
            for d in ("file-history", "session-env"):
                (self.claude / d / sid).mkdir(parents=True)
            for f in files:
                os.utime(f, (mtime, mtime))

        session("c-loop", "sdk-cli", self.wiki, "Continue ingestion, but use 2 subagents", OLD)
        session("c-start", "sdk-cli", self.wiki / "sub", "Ingest the Zotero collection X", OLD, subagent=False)
        session("c-new", "sdk-cli", self.wiki, "Continue ingestion", time.time())
        session("c-tui", "cli", self.wiki, "Continue ingestion", OLD)
        session("c-away", "sdk-cli", self.other, "Continue ingestion", OLD)
        session("c-vscode", "claude-vscode", self.wiki / "sub", "What does this page cite?", OLD)
        session("c-open", "cli", self.wiki, "Fix the lint warnings", OLD)
        session("c-ask", "sdk-cli", self.wiki, "Summarize the log", OLD)            # headless, other prompt
        session("c-sdk", "sdk-py", self.wiki, "Agent SDK task", OLD)                # Agent SDK
        running = self.claude / "sessions"
        running.mkdir()
        (running / f"{os.getpid()}.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": "c-open"}))
        (running / "99999999.json").write_text(json.dumps({"pid": 99999999, "sessionId": "c-tui"}))   # dead

    def run_prune(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = ps.main([str(self.wiki), *args])
        return code, out.getvalue()

    def test_dry_run_selects_only_old_headless_loop_sessions(self):
        code, out = self.run_prune("-v")
        self.assertEqual(code, 0)
        self.assertIn("Total: 5 loop and orphan sessions", out)
        self.assertIn("Kept 3 recent", out)
        for sid in ("loop", "c-loop", "c-start", "lost-g", "lost-s"):
            self.assertIn(f" {sid} ", out)
        for sid in ("fresh", "tui", "ask", "away", "c-new", "c-tui", "c-away", "c-vscode", "c-open", "c-ask",
                    "lost-new", "lost-away", "kid"):
            self.assertNotIn(f" {sid} ", out)
        self.assertFalse(self.log.exists())
        self.assertTrue((self.claude / "projects" / "-wiki" / "c-loop.jsonl").exists())

    def test_delete(self):
        code, _ = self.run_prune("--delete")
        self.assertEqual(code, 0)
        self.assertEqual(self.log.read_text().split(), ["reader", "guard", "loop", "lost-g", "lost-s"])  # children first
        proj = self.claude / "projects" / "-wiki"
        for sid in ("c-loop", "c-start"):
            self.assertFalse((proj / f"{sid}.jsonl").exists())
            self.assertFalse((proj / sid).exists())
            self.assertFalse((self.claude / "file-history" / sid).exists())
            self.assertFalse((self.claude / "session-env" / sid).exists())
        for sid in ("c-new", "c-tui", "c-away"):
            self.assertTrue((proj / f"{sid}.jsonl").exists())
            self.assertTrue((self.claude / "session-env" / sid).exists())

    def test_interactive(self):
        code, out = self.run_prune("--interactive", "-v")
        self.assertIn("Total: 9 loop, interactive, and orphan sessions", out)
        self.assertIn("and 1 open Claude Code sessions", out)
        for sid in ("loop", "tui", "empty", "c-loop", "c-start", "c-tui", "c-vscode"):
            self.assertIn(f" {sid} ", out)
        for sid in ("fresh", "ask", "away", "c-new", "c-away", "c-open", "c-ask", "c-sdk"):
            self.assertNotIn(f" {sid} ", out)
        code, _ = self.run_prune("--interactive", "--delete")
        self.assertEqual(code, 0)
        self.assertEqual(sorted(self.log.read_text().split()), ["empty", "guard", "loop", "lost-g", "lost-s", "reader", "tui"])
        proj = self.claude / "projects" / "-wiki"
        for sid in ("c-tui", "c-vscode"):
            self.assertFalse((proj / f"{sid}.jsonl").exists())
            self.assertFalse((self.claude / "file-history" / sid).exists())
        for sid in ("c-open", "c-ask", "c-new"):
            self.assertTrue((proj / f"{sid}.jsonl").exists())

    def test_session(self):
        """--session selects the named session and nothing else, and refuses what it cannot select safely."""
        code, out = self.run_prune("--session", "c-vscode", "--delete")
        self.assertEqual(code, 0)
        self.assertIn("Total: 1 named sessions", out)
        proj = self.claude / "projects" / "-wiki"
        self.assertEqual(sorted(p.stem for p in proj.glob("*.jsonl")),
                         ["c-ask", "c-away", "c-loop", "c-new", "c-open", "c-sdk", "c-start", "c-tui"])
        self.assertFalse(self.log.exists())
        before = sorted(proj.glob("*.jsonl"))
        for sid, why in (("c-open", "may be open"), ("c-away", "another folder"), ("away", "another folder"),
                         ("reader", "no session"), ("c-loo", "full ID"), ("c-new", "within the last 24 h"),
                         ("fresh", "within the last 24 h")):              # open, elsewhere, a subagent, a prefix, recent
            with self.subTest(sid), self.assertRaisesRegex(SystemExit, why):
                self.run_prune("--session", "c-loop", "--session", sid, "--delete")       # c-loop alone could go
        self.assertEqual(sorted(proj.glob("*.jsonl")), before)
        self.assertFalse(self.log.exists())
        code, out = self.run_prune("--session", "c-new", "--hours", "0")
        self.assertIn("Total: 1 named sessions idle over 0 h", out)
        self.assertIn("other sessions and 1 open", out)
        self.run_prune("--session", "tui", "--delete")
        self.assertEqual(self.log.read_text().split(), ["tui"])
        copy = self.claude / "projects" / "-wiki-sub" / "c-loop.jsonl"        # one ID, two transcripts
        copy.parent.mkdir()
        shutil.copy2(proj / "c-loop.jsonl", copy)
        with self.assertRaisesRegex(SystemExit, "several transcripts"):
            self.run_prune("--session", "c-loop", "--delete")
        self.assertTrue(copy.exists() and (proj / "c-loop.jsonl").exists())

    def test_entries_shared_with_another_transcript_stay(self):
        projects, history = self.claude / "projects", self.claude / "file-history"
        copy = projects / "-other" / "c-loop.jsonl"
        copy.parent.mkdir()
        copy.write_text((projects / "-wiki" / "c-loop.jsonl").read_text().replace(json.dumps(str(self.wiki)),
                                                                                 json.dumps(str(self.other))))
        self.assertEqual(self.run_prune("--agent", "claude", "--delete")[0], 0)
        self.assertFalse((projects / "-wiki" / "c-loop.jsonl").exists())
        self.assertTrue(copy.exists() and (history / "c-loop").exists())
        self.assertFalse((history / "c-start").exists())                      # no other transcript has this ID

    def test_a_failed_delete_keeps_the_transcript(self):
        real = ps.shutil.rmtree
        ps.shutil.rmtree = lambda p: (_ for _ in ()).throw(PermissionError(13, "in use", p))
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                code, out = self.run_prune("--agent", "claude", "--delete")
        finally:
            ps.shutil.rmtree = real
        self.assertEqual(code, 1)
        self.assertIn("Deleted 0 of 2 sessions", out)
        self.assertTrue((self.claude / "projects" / "-wiki" / "c-loop.jsonl").exists())
        self.assertEqual(self.run_prune("--agent", "claude", "--delete")[0], 0)
        self.assertFalse((self.claude / "projects" / "-wiki" / "c-loop").exists())

    @unittest.skipUnless(os.name == "nt", "os.kill(pid, 0) is safe elsewhere")
    def test_windows_sends_no_signal(self):
        real = ps.os.kill
        ps.os.kill = lambda *a: self.fail("signal 0 is Ctrl+C on Windows")
        try:
            self.assertTrue(ps.process_alive(os.getpid()))
            self.assertFalse(ps.process_alive(99999999))
        finally:
            ps.os.kill = real

    def test_missing_codex_is_a_failure_not_a_crash(self):
        os.environ["CODEX_BIN"] = str(self.claude / "no-such-codex")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            code, out = self.run_prune("--delete")
        self.assertEqual(code, 1)
        self.assertIn("CODEX_BIN is set to", err.getvalue())         # names the cause
        self.assertIn("Deleted 2 of 5 sessions", out)                 # the Claude Code ones

    def test_codex_is_found_as_the_loop_finds_it(self):
        exe = "codex.exe" if os.name == "nt" else "codex"
        home = Path(self.tmp.name, "home")
        program = home / ".vscode/extensions/openai.chatgpt-26.1-x64/bin/some-x86_64" / exe
        program.parent.mkdir(parents=True)
        program.write_text("x")
        program.chmod(0o755)
        env = {"CODEX_BIN": "", "PATH": "", "HOME": str(home), "USERPROFILE": str(home), "LOCALAPPDATA": str(home)}
        old = {k: os.environ.get(k) for k in env}
        ran, run, app = [], ps.subprocess.run, continue_ingestion.CODEX_APP
        ps.subprocess.run = lambda cmd, **k: ran.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", "")
        continue_ingestion.CODEX_APP = str(home / "no-app")
        os.environ.update(env)
        try:
            self.assertEqual(ps.codex_delete(ps.Session("codex", "loop", "x", "", 0, 1, [], ["x"])), 0)
        finally:
            ps.subprocess.run, continue_ingestion.CODEX_APP = run, app
            for k, v in old.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.assertEqual(ran, [[str(program), "delete", "--force", "x"]])

    def test_loop_prompt_in_any_case(self):
        for prompt, loop in (('ingest the "ChE 401" Zotero collection', True), ("Continue ingestion", True),
                             ("CONTINUE INGESTION", True), ("ingestion notes", False), ("Please ingest X", False)):
            self.assertEqual(ps.is_loop_prompt(prompt), loop, prompt)

    @unittest.skipUnless(os.name == "nt", "a path form of Windows")
    def test_codex_folder_with_windows_prefix(self):
        _, before = self.run_prune("--agent", "codex")
        db = sqlite3.connect(self.codex / "state_5.sqlite")
        db.execute("update threads set cwd = '\\\\?\\' || cwd where cwd like '_:%'")
        db.commit()
        changed = db.execute("select count(*) from threads where cwd like '\\\\?\\%'").fetchone()[0]
        db.close()
        self.assertGreater(changed, 0)
        self.assertEqual(self.run_prune("--agent", "codex")[1], before)       # the same sessions, and no other folder's
        self.assertEqual(ps.real_folder("\\\\?\\UNC\\server\\share\\wiki"), "\\\\server\\share\\wiki")

    def test_utf8_through_a_pipe(self):
        """Titles outside the ANSI code page are read and printed, as an agent runs the script."""
        t = self.claude / "projects" / "-wiki" / "c-loop.jsonl"
        with open(t, "a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "custom-title", "customTitle": "\u7535\u89e3 \u2192 \u03b1"}, ensure_ascii=False) + "\n")
        os.utime(t, (OLD, OLD))
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONIOENCODING", "PYTHONUTF8")}
        p = subprocess.run([sys.executable, "-I", ps.__file__, str(self.wiki), "-vv"], env=env, capture_output=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("name: \u7535\u89e3 \u2192 \u03b1", p.stdout.decode("utf-8"))

    @unittest.skipUnless(os.name == "nt", "paths ignore case on Windows")
    def test_windows_folder_in_another_case(self):
        shutil.rmtree(self.wiki)                                     # a moved wiki: only the spelling is left to compare
        with contextlib.redirect_stdout(io.StringIO()) as out:
            ps.main([str(self.wiki).swapcase()])
        self.assertIn("Total: 5 loop and orphan sessions", out.getvalue())

    def test_agent_filter(self):
        _, out = self.run_prune("--agent", "claude", "-v")
        self.assertIn("Total: 2 loop sessions", out)
        self.assertNotIn("codex", out)


    def test_headless(self):
        code, out = self.run_prune("--headless", "-v")
        self.assertIn("Total: 8 loop, headless, and orphan sessions", out)
        for sid in ("loop", "ask", "c-loop", "c-start", "c-ask", "c-sdk"):
            self.assertIn(f" {sid} ", out)
        for sid in ("tui", "fresh", "away", "c-tui", "c-vscode", "c-open", "c-new"):
            self.assertNotIn(f" {sid} ", out)
        _, out = self.run_prune("--headless", "--interactive")
        self.assertIn("Total: 12 loop, headless, interactive, and orphan sessions", out)
        self.assertIn("0.00 GB", out)        # the thread without a rollout adds no size
        self.run_prune("--headless", "--delete")
        self.assertEqual(sorted(self.log.read_text().split()), ["ask", "guard", "kid", "loop", "lost-g", "lost-s", "reader"])  # kid goes with its session ask
        self.assertFalse((self.claude / "projects" / "-wiki" / "c-sdk.jsonl").exists())
        self.assertTrue((self.claude / "projects" / "-wiki" / "c-tui.jsonl").exists())

    def test_prompts(self):
        _, out = self.run_prune("-v")
        self.assertNotIn("first prompt", out)
        _, out = self.run_prune("-vv")
        self.assertIn("first prompt: Continue ingestion\n      last prompt: Continue ingestion, again", out)   # codex
        self.assertIn("first prompt: Continue ingestion, but use 2 subagents\n      last prompt: Thanks, stop", out)
        self.assertNotIn("AGENTS.md", out)
        self.assertNotIn("task-notification", out)

    def test_names(self):
        db = sqlite3.connect(self.codex / "state_5.sqlite")
        db.execute("alter table threads add column name text")
        db.execute("update threads set name = 'Batch 7 reading' where id = 'loop'")
        db.commit()
        db.close()
        def append(path, *entries):          # keep the file's age, which decides whether it is selected
            st = path.stat()
            with open(path, "a") as f:
                for e in entries:
                    f.write(json.dumps(e) + "\n")
            os.utime(path, (st.st_atime, st.st_mtime))
        append(self.claude / "projects" / "-wiki" / "c-loop.jsonl",
               {"type": "ai-title", "aiTitle": "Old generated title"},
               {"type": "custom-title", "customTitle": "My loop"},
               {"type": "ai-title", "aiTitle": "Newer generated title"})
        append(next((self.claude / "projects").rglob("c-start.jsonl")),
               {"type": "ai-title", "aiTitle": "Ingest the collection"})
        _, out = self.run_prune("-vv")
        self.assertIn("name: Batch 7 reading", out)                               # codex threads.name
        self.assertIn("name: My loop\n", out)                                     # set name beats generated title
        self.assertIn("name: Ingest the collection (generated title)", out)
        _, out = self.run_prune("-v")
        self.assertNotIn("name:", out)

    def test_names_without_name_column(self):
        _, out = self.run_prune("-vv")
        self.assertIn("name: (none)", out)


if __name__ == "__main__":
    unittest.main()
