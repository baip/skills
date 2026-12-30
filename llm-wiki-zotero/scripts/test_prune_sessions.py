"""Tests for prune_sessions.py on fake Codex and Claude Code homes (no real agent): python3 -I test_prune_sessions.py

Identical copies live in the llm-wiki-zotero, llm-wiki-main and llm-wiki-zotero-chatgpt skills (the last is outside this
repository): change all three.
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
        for cwd in (self.wiki, self.other):                                    # the other one in this wiki, or elsewhere
            copy.write_text(copy.read_text().replace(json.dumps(str(self.wiki)), json.dumps(str(cwd))))
            with self.assertRaisesRegex(SystemExit, "several transcripts"):
                self.run_prune("--session", "c-loop", "--delete")
        self.assertTrue(copy.exists() and (proj / "c-loop.jsonl").exists())

    def test_hours_must_be_a_real_age(self):
        for hours in ("nan", "inf", "-1", "x"):          # nan < cutoff is never true, so everything would look old
            with self.subTest(hours), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.run_prune("--session", "c-new", "--hours", hours)

    def test_unreadable_registration_of_a_live_process(self):
        """Any session may be the open one, so none is deleted. A file that is being rewritten is read again."""
        f, proj = self.claude / "sessions" / f"{os.getpid()}.json", self.claude / "projects" / "-wiki"
        good, before, real = f.read_text(), sorted(proj.glob("*.jsonl")), ps.time.sleep
        naps = []
        ps.time.sleep = naps.append
        try:
            for bad in ("{", "", "{}", "[]"):
                f.write_text(bad)
                for args in (["--session", "c-open", "--hours", "1"], ["--delete"]):
                    with self.subTest(bad, args=args), self.assertRaisesRegex(SystemExit, "any Claude Code session may be"):
                        self.run_prune(*args)
            self.assertEqual(sorted(proj.glob("*.jsonl")), before)
            self.assertFalse(self.log.exists())
            self.assertIn("codex", self.run_prune("--agent", "codex")[1])      # the way out that the message names
            f.write_text("{")
            ps.time.sleep = lambda s: f.write_text(good)
            with self.assertRaisesRegex(SystemExit, "c-open: no session .* may be open"):
                self.run_prune("--session", "c-open")
            f.rename(f.with_name("99999998.json")).write_text("{")             # of a process that has ended
            self.assertIn("Total: 1 named", self.run_prune("--session", "c-open")[1])
        finally:
            ps.time.sleep = real

    def test_a_folder_that_cannot_be_listed(self):
        """The open session, or a second transcript of one, may be in it."""
        proj, real = self.claude / "projects" / "-wiki", ps.os.listdir
        locked = []

        def listdir(path="."):
            if Path(path) in locked:
                raise PermissionError(13, "Access is denied", str(path))
            return real(path)
        ps.os.listdir = listdir
        try:
            for folder in (self.claude / "sessions", self.claude / "projects", proj):
                locked[:] = [folder]
                with self.subTest(folder), self.assertRaisesRegex(SystemExit, "Access is denied.*Nothing was deleted"):
                    self.run_prune("--session", "c-loop", "--delete")
            locked.clear()
            s = next(s for s in ps.claude_sessions(lambda cwd: True)[0] if s.sid == "c-loop")
            self.assertIsNone(ps.claude_in_use(s, time.time() - 86400))
            locked.append(self.claude / "sessions")                # only since the session was selected
            self.assertIn("Access is denied", ps.claude_in_use(s, time.time() - 86400))
        finally:
            ps.os.listdir = real
        shutil.rmtree(self.claude / "sessions")                    # a folder that does not exist is no error
        self.assertIn("Total: 1 named", self.run_prune("--session", "c-open")[1])

    def test_a_subagent_folder_that_cannot_be_listed(self):
        """The session may have written there last, so it is kept, and the others are not."""
        proj, real, cutoff = self.claude / "projects" / "-wiki", ps.os.scandir, time.time() - 86400
        os.utime(proj / "c-loop" / "subagents" / "agent-a.jsonl")
        for path in (proj / "c-loop.jsonl", proj / "c-loop"):
            os.utime(path, (OLD, OLD))
        s = ps.Session("claude", "loop", "c-loop", "", OLD, 2, [], transcript=str(proj / "c-loop.jsonl"))
        self.assertIn("written to", ps.claude_in_use(s, cutoff))

        def scandir(path="."):
            if Path(path) == proj / "c-loop" / "subagents":
                raise PermissionError(13, "Access is denied", str(path))
            return real(path)
        ps.os.scandir = scandir
        try:
            with contextlib.redirect_stderr(io.StringIO()) as err:
                out = self.run_prune("--agent", "claude", "-v")[1]
                with self.assertRaisesRegex(SystemExit, "c-loop: no session"):
                    self.run_prune("--session", "c-loop", "--delete")
            self.assertIn("Access is denied", ps.claude_in_use(s, cutoff))
            self.assertEqual(ps.size_of([proj / "c-loop"]), 0)
        finally:
            ps.os.scandir = real
        self.assertRegex(err.getvalue(), "kept c-loop: .*Access is denied")
        self.assertEqual([line.split()[2] for line in out.splitlines() if "last write" in line], ["c-start"])

    def test_a_transcript_whose_name_is_no_id(self):
        """The ID of "...jsonl" would be "..", whose folders are the Claude home and the one with all projects."""
        proj = self.claude / "projects" / "-wiki"
        for name in ("...jsonl", "..jsonl", ".jsonl", "a b.jsonl", "c-loop.jsonl.jsonl"):
            shutil.copy2(proj / "c-loop.jsonl", proj / name)
        sessions = ps.claude_sessions(lambda cwd: True, True, True)[0]
        self.assertEqual(sorted(s.sid for s in sessions),
                         ["c-ask", "c-away", "c-loop", "c-new", "c-sdk", "c-start", "c-tui", "c-vscode"])
        for s in sessions:
            for p in s.paths:
                self.assertIn(Path(os.path.abspath(p)).name, (s.sid, s.sid + ".jsonl"))

    def test_a_session_used_since_it_was_selected_stays(self):
        proj, real = self.claude / "projects" / "-wiki", ps.size_of

        def size_of(paths):                              # runs between the selection and the deletion
            os.utime(proj / "c-loop" / "subagents" / "agent-a.jsonl")
            (self.claude / "sessions" / f"{os.getpid()}.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": "c-start"}))
            db = sqlite3.connect(self.codex / "state_5.sqlite")
            db.execute("update threads set updated_at = ? where id = 'reader'", (int(time.time()),))
            db.commit()
            db.close()
            return real(paths)
        ps.size_of = size_of
        try:
            with contextlib.redirect_stderr(io.StringIO()) as err:
                code, out = self.run_prune("--delete")
        finally:
            ps.size_of = real
        self.assertEqual(code, 1)
        for text in ("kept c-loop: written to", "kept c-start: opened", "kept loop: written to"):
            self.assertIn(text, err.getvalue())
        self.assertEqual(self.log.read_text().split(), ["lost-g", "lost-s"])
        self.assertTrue((proj / "c-loop.jsonl").exists() and (proj / "c-start.jsonl").exists())
        self.assertTrue((self.claude / "file-history" / "c-loop").exists())

    def test_a_session_with_new_parts_since_it_was_selected_stays(self):
        """A new subagent or auto-review thread, or a transcript with the same ID in another project folder."""
        cutoff = time.time() - 86400
        loop = next(s for s in ps.codex_sessions(lambda cwd: True) if s.sid == "loop")
        self.assertIsNone(ps.codex_in_use(loop, cutoff, lambda cwd: True))
        rollout = self.codex / "sessions" / "rollout-new.jsonl"
        rollout.write_text(json.dumps({"payload": {"parent_thread_id": "reader"}}))
        for source, edge in (('{"subagent":{"thread_spawn":{}}}', True), ('{"subagent":{"other":"guardian"}}', False)):
            with self.subTest(source), contextlib.closing(sqlite3.connect(self.codex / "state_5.sqlite")) as db:
                db.execute("insert into threads values ('new', ?, ?, ?, ?, '')", (str(rollout), int(OLD), source, str(self.wiki)))
                if edge:
                    db.execute("insert into thread_spawn_edges values ('loop', 'new')")
                db.commit()
                self.assertIn("have changed", ps.codex_in_use(loop, cutoff, lambda cwd: True) or "")
                db.execute("delete from threads where id = 'new'")
                db.execute("delete from thread_spawn_edges where child_thread_id = 'new'")
                db.commit()
        c_loop = next(s for s in ps.claude_sessions(lambda cwd: True)[0] if s.sid == "c-loop")
        self.assertIsNone(ps.claude_in_use(c_loop, cutoff))
        copy = self.claude / "projects" / "-other" / "c-loop.jsonl"
        copy.parent.mkdir()
        shutil.copy2(c_loop.transcript, copy)
        self.assertIn("new transcript", ps.claude_in_use(c_loop, cutoff) or "")
        os.remove(c_loop.transcript)                                       # moved: what it shares belongs to the other one now
        self.assertIn("is gone", ps.claude_in_use(c_loop, cutoff) or "")

    def test_a_codex_plan_that_no_longer_holds(self):
        """Each change after the selection, alone. The auto-review thread that cannot be read is in a subfolder of the wiki."""
        cutoff, now = time.time() - 86400, int(time.time())
        path, sub = self.codex / "state_5.sqlite", str(self.wiki / "sub")
        in_wiki = lambda cwd: Path(cwd) == self.wiki or self.wiki in Path(cwd).parents
        found = {s.sid: s for s in ps.codex_sessions(in_wiki)}
        before = path.read_bytes()
        guard = """insert into threads values ('unknown', '', ?, '{"subagent":{"other":"guardian"}}', ?, '')"""
        for sid, why, *changes in (
                ("loop", None, (guard, (now, str(self.other)))),
                ("loop", "written to", (guard, (now, sub))),
                ("loop", "have changed", ("delete from thread_spawn_edges where child_thread_id = 'reader'", ()),
                 ("update threads set updated_at = ? where id = 'reader'", (now,))),
                ("loop", "have changed", ("delete from threads where id = 'reader'", ())),
                ("loop", "is gone", ("delete from threads where id = 'loop'", ())),
                ("lost-g", "is gone", ("insert into threads values ('gone', '', ?, 'exec', ?, '')", (int(OLD), sub)))):
            with self.subTest(changes), contextlib.closing(sqlite3.connect(path)) as db:
                for sql, values in changes:
                    db.execute(sql, values)
                db.commit()
                if why:
                    self.assertIn(why, ps.codex_in_use(found[sid], cutoff, in_wiki) or "")
                else:
                    self.assertIsNone(ps.codex_in_use(found[sid], cutoff, in_wiki))
            path.write_bytes(before)

    def test_special_characters_in_the_codex_home(self):
        """In the address of the database, # starts another part, and %41 is A."""
        home = self.codex.with_name("codex#1 %41" + ("" if os.name == "nt" else "?x=1"))
        before = self.run_prune("--agent", "codex")[1]
        self.codex.rename(home)
        with contextlib.closing(sqlite3.connect(home / "state_5.sqlite")) as db:
            db.execute("update threads set rollout_path = replace(rollout_path, ?, ?)", (str(self.codex), str(home)))
            db.commit()
        os.environ["CODEX_HOME"] = str(home)
        self.assertEqual(self.run_prune("--agent", "codex")[1], before)
        self.assertFalse(self.codex.exists())                      # no new, empty database

    def test_brackets_in_the_home_folder(self):
        home = self.claude.with_name("claude[1]")
        self.claude.rename(self.claude.with_name("claude1"))        # which claude[1] matches as a pattern
        home.mkdir()
        os.environ["CLAUDE_CONFIG_DIR"] = str(home)
        self.assertIn("Total: 0 loop", self.run_prune("--agent", "claude")[1])
        home.rmdir()
        self.claude.with_name("claude1").rename(home)
        self.assertRegex(self.run_prune("--agent", "claude")[1], r"(?s)1 sessions +2 threads.*Total: 2 loop")

    def test_auto_review_thread_that_cannot_be_read(self):
        """Or that names no session. Its session is unknown: while it is recent, what it wrote may count for any session of
        the wiki, and once old it is an orphan."""
        rollout = self.codex / "sessions" / "rollout-guard.jsonl"
        for text in ("{", "{}", "[]", '{"payload": {}}', '{"payload": {"parent_thread_id": null}}', None):
            rollout.write_text(text) if text else rollout.unlink()
            for when, want in ((OLD, ["guard", "loop", "lost-g", "lost-s"]), (time.time(), [])):
                with self.subTest(when=when), contextlib.redirect_stderr(io.StringIO()) as err:
                    db = sqlite3.connect(self.codex / "state_5.sqlite")
                    db.execute("update threads set updated_at = ? where id = 'guard'", (int(when),))
                    db.commit()
                    db.close()
                    out = self.run_prune("--agent", "codex", "-v")[1]
                    self.assertEqual(sorted(line.split()[2] for line in out.splitlines() if "last write" in line), want)
                    self.assertIn("1 subagent or auto-review threads name no session", err.getvalue())
        db = sqlite3.connect(self.codex / "state_5.sqlite")          # now the database names its session
        db.execute("update threads set updated_at = ? where id = 'guard'", (int(OLD),))
        db.execute("insert into thread_spawn_edges values ('loop', 'guard')")
        db.commit()
        db.close()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.run_prune("--session", "loop", "--delete")
        self.assertEqual((self.log.read_text().split(), err.getvalue()), (["reader", "guard", "loop"], ""))

    def test_subagent_thread_that_names_no_session(self):
        """An orphan too, once old: its session, if it names one, decides."""
        rollout = self.codex / "sessions" / "rollout-lost-s.jsonl"
        with contextlib.closing(sqlite3.connect(self.codex / "state_5.sqlite")) as db:
            for source in ('{"subagent":{"thread_spawn":{}}}', '{"subagent":"review"}', "{"):
                db.execute("update threads set source = ? where id = 'lost-s'", (source,))
                db.commit()
                for parent, want in ((None, ["lost-g", "lost-s"]), ("gone", ["lost-g", "lost-s"]), ("loop", ["lost-g"])):
                    rollout.write_text(json.dumps({"payload": {"parent_thread_id": parent}}))
                    ps.rollout_parent.cache_clear()
                    with self.subTest(source, parent=parent), contextlib.redirect_stderr(io.StringIO()):
                        out = self.run_prune("--agent", "codex", "-v")[1]
                        self.assertEqual(sorted(line.split()[2] for line in out.splitlines() if " orphan " in line and "last write" in line), want)
                        self.assertIn(f"{4 if parent == 'loop' else 3:4d} threads", next(line for line in out.splitlines() if "  loop  " in line))

    def test_a_damaged_compressed_rollout(self):
        """Its thread is of unknown session, as one that cannot be opened, and other folders are pruned as before."""
        try:
            from compression import zstd  # noqa: F401
        except ImportError:
            self.skipTest("Python before 3.14 does not read a compressed rollout")
        rollout = self.codex / "sessions" / "rollout-broken.jsonl"
        Path(str(rollout) + ".zst").write_bytes(b"not a zstd frame")
        with contextlib.closing(sqlite3.connect(self.codex / "state_5.sqlite")) as db:
            db.execute("""insert into threads values ('broken', ?, ?, '{"subagent":{"thread_spawn":{}}}', ?, '')""",
                       (str(rollout), int(OLD), str(self.other)))
            db.commit()
        with contextlib.redirect_stderr(io.StringIO()):
            out = self.run_prune("--agent", "codex", "-vv")[1]
        self.assertEqual(sorted(line.split()[2] for line in out.splitlines() if "last write" in line), ["loop", "lost-g", "lost-s"])
        self.assertEqual(ps.codex_prompts(str(rollout)), (None, None))

    def test_a_named_session_of_two_agents(self):
        """An ID that both agents have is ambiguous: --agent says which."""
        proj = self.claude / "projects" / "-wiki"
        shutil.copy2(proj / "c-loop.jsonl", proj / "loop.jsonl")
        with self.assertRaisesRegex(SystemExit, "loop: fits a session of each of claude and codex: give --agent"):
            self.run_prune("--session", "loop", "--delete")
        self.assertTrue((proj / "loop.jsonl").exists())
        self.assertFalse(self.log.exists())
        self.assertEqual(self.run_prune("--session", "loop", "--agent", "codex", "--delete")[0], 0)
        self.assertEqual(self.log.read_text().split(), ["reader", "guard", "loop"])
        self.assertTrue((proj / "loop.jsonl").exists())

    def test_a_thread_of_unknown_session_holds_only_its_own_wiki(self):
        """A recent one in one WIKI folder keeps that folder's sessions, not those of another WIKI folder given with it."""
        (self.codex / "sessions" / "rollout-guard.jsonl").write_text("{")
        with contextlib.closing(sqlite3.connect(self.codex / "state_5.sqlite")) as db:
            db.execute("update threads set updated_at = ?, cwd = ? where id = 'guard'", (int(time.time()), str(self.other)))
            db.commit()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            ps.main([str(self.wiki), str(self.other), "--agent", "codex", "-v"])
        lines = [line for line in out.getvalue().splitlines() if "last write" in line]
        self.assertEqual(sorted(line.split()[2] for line in lines), ["loop", "lost-g", "lost-s"])   # not away, lost-away
        self.assertIn(time.strftime("%Y-%m-%d %H:%M", time.localtime(int(OLD))), next(l for l in lines if " loop " in l))

    def test_a_rollout_rewritten_since_it_was_read(self):
        """The parent it names is read again: the thread may belong to a session now."""
        lost = next(s for s in ps.codex_sessions(lambda cwd: True) if s.sid == "lost-g")
        rollout = self.codex / "sessions" / "rollout-lost-g.jsonl"
        rollout.write_text(rollout.read_text().replace('"gone"', '"loop"'))
        os.utime(rollout, (OLD, OLD))
        self.assertIn("belongs to a session now", ps.codex_in_use(lost, time.time() - 86400, lambda cwd: True) or "")

    def test_a_write_since_the_selection_that_is_still_old(self):
        """Within the second of a cutoff with a fraction (--hours 0), or with a clock that differs: any change counts."""
        cutoff = time.time() - 86400
        loop = next(s for s in ps.codex_sessions(lambda cwd: True) if s.sid == "loop")
        with contextlib.closing(sqlite3.connect(self.codex / "state_5.sqlite")) as db:
            db.execute("update threads set updated_at = ? where id = 'reader'", (int(OLD) + 1,))
            db.commit()
        self.assertIn("written to", ps.codex_in_use(loop, cutoff, lambda cwd: True) or "")
        c_loop = next(s for s in ps.claude_sessions(lambda cwd: True)[0] if s.sid == "c-loop")
        sub = self.claude / "projects" / "-wiki" / "c-loop" / "subagents"
        (sub / "agent-b.jsonl").write_text("{}\n")                    # restored or synced with its old time
        os.utime(sub / "agent-b.jsonl", (OLD, OLD))
        self.assertIn("files have changed", ps.claude_in_use(c_loop, cutoff) or "")
        os.remove(sub / "agent-b.jsonl")
        self.assertIsNone(ps.claude_in_use(c_loop, cutoff))
        os.remove(sub / "agent-a.jsonl")
        self.assertIn("files have changed", ps.claude_in_use(c_loop, cutoff) or "")

    def test_a_registration_that_names_no_session(self):
        """An ID that is not a string of ID characters names no transcript: with a live process, any session may be the open
        one. A process ID that is not a number is the file name's, else none."""
        running, proj, real = self.claude / "sessions", self.claude / "projects" / "-wiki", ps.time.sleep
        f = running / f"{os.getpid()}.json"
        ps.time.sleep = lambda s: None
        try:
            for sid in ("  ", 123, "", ["c-open"], "../c-open"):
                f.write_text(json.dumps({"pid": os.getpid(), "sessionId": sid}))
                with self.subTest(sid), self.assertRaisesRegex(SystemExit, "any Claude Code session may be"):
                    self.run_prune("--session", "c-open", "--hours", "1", "--delete")
            f.write_text(json.dumps({"pid": "not a number", "sessionId": "c-open"}))
            with self.assertRaisesRegex(SystemExit, "c-open: no session .* may be open"):
                self.run_prune("--session", "c-open")
            f.unlink()
            (running / "open.json").write_text(json.dumps({"pid": "12x", "sessionId": "c-open"}))
            self.assertIn("Total: 1 named", self.run_prune("--session", "c-open")[1])
            (running / "open.json").write_text(json.dumps({"pid": 10 ** 30, "sessionId": "c-open"}))
            self.assertIn("Total: 1 named", self.run_prune("--session", "c-open")[1])
        finally:
            ps.time.sleep = real
        self.assertTrue((proj / "c-open.jsonl").exists())

    def test_a_recent_thread_below_a_thread_of_unknown_session(self):
        """It writes for that unknown session too, so it holds the sessions of its WIKI folder."""
        with contextlib.closing(sqlite3.connect(self.codex / "state_5.sqlite")) as db:
            db.execute("delete from thread_spawn_edges where child_thread_id = 'reader'")
            db.execute("update threads set rollout_path = '' where id = 'reader'")
            db.execute("""insert into threads values ('reader-kid', '', ?, '{"subagent":{"thread_spawn":{}}}', ?, '')""",
                       (int(time.time()), str(self.wiki)))
            db.execute("insert into thread_spawn_edges values ('reader', 'reader-kid')")
            db.commit()
        with contextlib.redirect_stderr(io.StringIO()):
            out = self.run_prune("--agent", "codex", "-v")[1]
        self.assertEqual([line.split()[2] for line in out.splitlines() if "last write" in line], [])

    def test_many_sessions_and_threads_of_unknown_session(self):
        """Each folder is resolved once, not once for each pair of a session and such a thread."""
        with contextlib.closing(sqlite3.connect(self.codex / "state_5.sqlite")) as db:
            for i in range(50):
                for source in ("exec", '{"subagent":{"other":"guardian"}}'):
                    db.execute("insert into threads values (?, '', ?, ?, ?, 'Continue ingestion')",
                               (f"{source}{i}", int(OLD), source, str(self.wiki)))
            db.commit()
        real, calls = ps.real_folder, []
        ps.real_folder = lambda path: calls.append(path) or real(path)
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertIn("Total: 103 loop and orphan", self.run_prune("--agent", "codex")[1])
        finally:
            ps.real_folder = real
        self.assertLess(len(calls), 300)

    def test_one_wiki_folder_under_two_spellings(self):
        """On a volume that ignores case, wiki and WIKI are one folder: a thread of unknown session in one holds the other."""
        upper = self.wiki.with_name("WIKI")
        if not upper.exists():
            self.skipTest("this volume tells upper from lower case")
        (self.codex / "sessions" / "rollout-guard.jsonl").write_text("{")
        with contextlib.closing(sqlite3.connect(self.codex / "state_5.sqlite")) as db:
            db.execute("update threads set updated_at = ?, cwd = ? where id = 'guard'", (int(time.time()), str(upper)))
            db.commit()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            ps.main([str(self.wiki), str(upper), "--agent", "codex", "-v"])
        self.assertEqual([line.split()[2] for line in out.getvalue().splitlines() if "last write" in line], [])

    def test_a_claude_file_outside_the_project_folder_or_replaced(self):
        """Every file that the deletion removes is compared: also file-history, and a file replaced with its time and size."""
        cutoff = time.time() - 86400
        c_loop = next(s for s in ps.claude_sessions(lambda cwd: True)[0] if s.sid == "c-loop")
        new = self.claude / "file-history" / "c-loop" / "v2"
        new.write_text("x")
        os.utime(new, (OLD, OLD))
        self.assertIn("files have changed", ps.claude_in_use(c_loop, cutoff) or "")
        new.unlink()
        self.assertIsNone(ps.claude_in_use(c_loop, cutoff))
        sub = self.claude / "projects" / "-wiki" / "c-loop" / "subagents" / "agent-a.jsonl"
        st = sub.stat()
        sub.with_name("tmp").write_text("[]\n")                             # as long as "{}\n"
        os.replace(sub.with_name("tmp"), sub)
        os.utime(sub, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertIn("files have changed", ps.claude_in_use(c_loop, cutoff) or "")

    def test_a_registration_whose_numbers_differ(self):
        """The file is named after a live process, the number in it is of one that ended: the session may be open."""
        f = self.claude / "sessions" / f"{os.getpid()}.json"
        f.write_text(json.dumps({"pid": 99999999, "sessionId": "c-open"}))
        with self.assertRaisesRegex(SystemExit, "c-open: no session .* may be open"):
            self.run_prune("--session", "c-open")
        f.rename(f.with_name("99999998.json")).write_text(json.dumps({"pid": os.getpid(), "sessionId": "c-open"}))
        with self.assertRaisesRegex(SystemExit, "c-open: no session .* may be open"):
            self.run_prune("--session", "c-open")

    def test_a_hidden_project_folder_is_not_a_project(self):
        """Such as a backup: glob("projects/*") skipped it, and the backup is not the session's to delete."""
        proj = self.claude / "projects"
        (proj / ".backup").mkdir()
        os.replace(proj / "-wiki" / "c-loop.jsonl", proj / ".backup" / "c-loop.jsonl")
        self.assertEqual(self.run_prune("--agent", "claude", "--delete")[0], 0)
        self.assertTrue((proj / ".backup" / "c-loop.jsonl").exists() and (self.claude / "file-history" / "c-loop").exists())
        self.assertFalse((proj / "-wiki" / "c-start.jsonl").exists())

    def test_a_guardian_whose_database_parent_is_gone(self):
        """When its rollout names no parent, the database's parent stands: the thread is an orphan, not of unknown session."""
        with contextlib.closing(sqlite3.connect(self.codex / "state_5.sqlite")) as db:
            db.execute("insert into thread_spawn_edges values ('gone', 'lost-g')")
            db.execute("update threads set rollout_path = '' where id = 'lost-g'")
            db.commit()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            out = self.run_prune("--agent", "codex", "-v")[1]
        self.assertEqual(sorted(line.split()[2] for line in out.splitlines() if "last write" in line), ["loop", "lost-g", "lost-s"])
        self.assertNotIn("name no session", err.getvalue())

    def test_a_parent_that_is_no_id(self):
        """A blank parent in a rollout names no session, and one that is not a string in the database's source is no error."""
        (self.codex / "sessions" / "rollout-guard.jsonl").write_text(json.dumps({"payload": {"parent_thread_id": "  "}}))
        with contextlib.closing(sqlite3.connect(self.codex / "state_5.sqlite")) as db:
            db.execute("update threads set updated_at = ? where id = 'guard'", (int(time.time()),))
            db.execute("""update threads set source = '{"subagent":{"thread_spawn":{"parent_thread_id":["gone2"]}}}'
                          where id = 'lost-s'""")
            db.commit()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            out = self.run_prune("--agent", "codex", "-v")[1]
        self.assertEqual([line.split()[2] for line in out.splitlines() if "last write" in line], [])
        self.assertIn("2 subagent or auto-review threads name no session", err.getvalue())

    def test_parents_that_disagree(self):
        """An auto-review thread whose rollout names `loop` and the database `loop2`: while recent, it holds both sessions,
        and once old it goes, once, with the first of them that is deleted. It is no orphan while one of them is there."""
        with contextlib.closing(sqlite3.connect(self.codex / "state_5.sqlite")) as db:
            db.execute("insert into threads values ('loop2', '', ?, 'exec', ?, 'Continue ingestion')", (int(OLD) + 60, str(self.wiki)))
            db.execute("insert into thread_spawn_edges values ('loop2', 'guard')")
            db.execute("update threads set updated_at = ? where id = 'guard'", (int(time.time()),))
            db.commit()
        for sid in ("loop", "loop2"):
            with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaisesRegex(SystemExit, "written to within"):
                self.run_prune("--agent", "codex", "--session", sid, "--delete")
            self.assertNotIn("name no session", err.getvalue())
        self.assertFalse(self.log.exists())
        with contextlib.closing(sqlite3.connect(self.codex / "state_5.sqlite")) as db:
            db.execute("update threads set updated_at = ? where id = 'guard'", (int(OLD),))
            db.commit()
        out = self.run_prune("--agent", "codex", "-v")[1]
        self.assertEqual(sorted(line.split()[2] for line in out.splitlines() if "last write" in line),
                         ["loop", "loop2", "lost-g", "lost-s"])
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.run_prune("--agent", "codex", "--delete")[0], 0)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(self.log.read_text().split(), ["reader", "guard", "loop", "lost-g", "lost-s", "loop2"])

    def test_one_of_two_named_sessions_is_gone(self):
        """The thread still belongs to the other one: no orphan, and deleted with it."""
        with contextlib.closing(sqlite3.connect(self.codex / "state_5.sqlite")) as db:
            db.execute("insert into thread_spawn_edges values ('gone3', 'guard')")
            db.commit()
        out = self.run_prune("--agent", "codex", "-v")[1]
        self.assertNotIn(" guard ", out)
        self.assertIn(f"{3:4d} threads", next(line for line in out.splitlines() if "  loop  " in line))

    def test_an_old_thread_that_names_no_session_is_deleted(self):
        """As on main: once idle for --hours, it is an orphan, and goes with the threads below it."""
        (self.codex / "sessions" / "rollout-guard.jsonl").write_text("{")
        with contextlib.closing(sqlite3.connect(self.codex / "state_5.sqlite")) as db:
            db.execute("""insert into threads values ('guard-kid', '', ?, '{"subagent":{"thread_spawn":{}}}', ?, '')""",
                       (int(OLD), str(self.wiki)))
            db.execute("insert into thread_spawn_edges values ('guard', 'guard-kid')")
            db.commit()
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.run_prune("--agent", "codex", "--delete")[0], 0)
        self.assertEqual(self.log.read_text().split(), ["reader", "loop", "guard-kid", "guard", "lost-g", "lost-s"])

    def test_compressed_rollouts_without_zstd(self):
        """Python before 3.14 cannot read them: one line says how many, and the totals keep their form."""
        rollout = self.codex / "sessions" / "rollout-guard.jsonl"
        os.replace(rollout, str(rollout) + ".zst")
        real = ps.ZSTD
        try:
            ps.ZSTD = False
            ps.rollout_parent.cache_clear()
            with contextlib.redirect_stderr(io.StringIO()) as err:
                out = self.run_prune("--agent", "codex", "-v")[1]
            self.assertIn("1 rollouts are compressed (.zst), which Python", err.getvalue())
            self.assertIn("Python 3.14 or later reads them", err.getvalue())
            self.assertRegex(out, r"(?m)^Total: 4 loop and orphan sessions idle over 24 h, [0-9.]+ GB\. Kept 2 recent sessions\.$")
            self.assertEqual(sorted(line.split()[2] for line in out.splitlines() if "last write" in line),
                             ["guard", "loop", "lost-g", "lost-s"])
            ps.ZSTD = True                         # with it, there is nothing to say (and here nothing that it reads)
            ps.rollout_parent.cache_clear()
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.run_prune("--agent", "codex")
            self.assertNotIn("compressed", err.getvalue())
        finally:
            ps.ZSTD = real
            ps.rollout_parent.cache_clear()

    def test_a_blank_parent_in_the_database(self):
        """An edge with a blank parent names none: with no other parent, the thread's session is not known, and while
        it is recent it holds the sessions of its wiki."""
        with contextlib.closing(sqlite3.connect(self.codex / "state_5.sqlite")) as db:
            db.execute("insert into thread_spawn_edges values (' ', 'lost-g')")
            db.execute("update threads set rollout_path = '', updated_at = ? where id = 'lost-g'", (int(time.time()),))
            db.commit()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.run_prune("--agent", "codex", "--delete")
        self.assertIn("1 subagent or auto-review threads name no session", err.getvalue())
        self.assertFalse(self.log.exists())

    def test_a_codex_tree_in_another_order(self):
        """Children go first: a thread that became the parent of another since the selection is kept."""
        cutoff = time.time() - 86400
        loop = next(s for s in ps.codex_sessions(lambda cwd: True) if s.sid == "loop")
        with contextlib.closing(sqlite3.connect(self.codex / "state_5.sqlite")) as db:
            db.execute("insert into thread_spawn_edges values ('reader', 'guard')")
            db.commit()
        self.assertIn("have changed", ps.codex_in_use(loop, cutoff, lambda cwd: True) or "")

    def test_a_thread_that_cannot_be_deleted_keeps_those_above_it(self):
        run = ps.subprocess.run
        ran = []

        def fail(cmd, **k):
            ran.append(cmd[-1])
            return subprocess.CompletedProcess(cmd, int(cmd[-1] == "guard"), "", "busy")
        ps.subprocess.run = fail
        try:
            with contextlib.redirect_stderr(io.StringIO()) as err:
                code, out = self.run_prune("--agent", "codex", "--delete")
        finally:
            ps.subprocess.run = run
        self.assertEqual((code, ran), (1, ["reader", "guard", "lost-g", "lost-s"]))
        self.assertIn("failed guard, so the rest of loop was kept: busy", err.getvalue())
        self.assertIn("Deleted 2 of 3 sessions, 2 items failed", out)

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
        continue_ingestion.platform.machine()        # cached from here on: on Windows it can run a command to find out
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


class SharedFiles(unittest.TestCase):
    def test_both_skills_have_the_same_copies(self):
        here = Path(__file__).resolve().parent
        others = [d for d in (here.parents[1] / s / "scripts" for s in ("llm-wiki-zotero", "llm-wiki-main")) if d != here and d.is_dir()]
        if not others:
            self.skipTest("the other skill is not beside this one")
        for name in ("continue_ingestion.py", "prune_sessions.py", "test_continue_ingestion.py", "test_prune_sessions.py"):
            for d in others:
                self.assertEqual((here / name).read_bytes(), (d / name).read_bytes(), f"{name} differs in {d}")


if __name__ == "__main__":
    unittest.main()
