"""Tests for continue_ingestion.py (no network, no real agent): python3 -I test_continue_ingestion.py"""
import datetime as dt, json, os, subprocess, sys, tempfile, threading, time, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import continue_ingestion as ci

EST = dt.timezone(dt.timedelta(hours=-5))


class ResetText(unittest.TestCase):
    now = dt.datetime(2026, 11, 3, 1, 31, tzinfo=EST)

    def at(self, text):
        e = ci.parse_reset_text(text, self.now)
        return None if e is None else dt.datetime.fromtimestamp(e, EST)

    def test_clock_times(self):
        self.assertEqual(self.at("You've hit your limit · resets 2am").hour, 2)
        self.assertEqual(self.at("limit reached, resets 6:40pm").strftime("%H:%M"), "18:40")
        self.assertEqual(self.at("resets 1am").date(), dt.date(2026, 11, 4))      # already past today
        self.assertEqual(self.at("Try again at 12:15 AM").strftime("%d %H:%M"), "04 00:15")

    def test_zone_and_epoch_and_duration(self):
        t = self.at("resets 7am (America/Chicago)")
        self.assertEqual(t.astimezone(dt.timezone(dt.timedelta(hours=-6))).hour, 7)
        self.assertEqual(ci.parse_reset_text("Claude AI usage limit reached|1793700000", self.now), 1793700000)
        self.assertEqual(self.at("try again in 2 hours 5 minutes"), self.now + dt.timedelta(hours=2, minutes=5))
        self.assertIsNone(self.at("you have reached the end of the queue"))


class Outputs(unittest.TestCase):
    def test_codex(self):
        out = "\n".join(json.dumps(e) for e in [
            {"type": "thread.started", "thread_id": "abc"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "phase done"}},
            {"type": "turn.failed", "error": {"message": "You've hit your usage limit"}}])
        self.assertEqual(ci.parse_output("codex", out), ("abc", "phase done", "You've hit your usage limit"))

    def test_claude(self):
        out = json.dumps({"type": "result", "session_id": "s1", "result": "hit your limit · resets 2am",
                          "is_error": True, "api_error_status": 429})
        sid, final, err = ci.parse_output("claude", out)
        self.assertEqual((sid, final), ("s1", "hit your limit · resets 2am"))
        self.assertIn("429", err)

    def test_line_separators_in_the_text(self):
        """JSON may contain U+2028 and U+0085 unescaped: they do not end the line."""
        text = "limit\u2028resets\u0085 2am"
        self.assertEqual(ci.parse_output("claude", json.dumps({"session_id": "s", "result": text}, ensure_ascii=False))[:2], ("s", text))
        item = {"type": "item.completed", "item": {"type": "agent_message", "text": text}}
        self.assertEqual(ci.parse_output("codex", json.dumps(item, ensure_ascii=False))[1], text)

    def test_codex_limit_reading(self):
        with tempfile.TemporaryDirectory() as d:
            day = Path(d, "2026/11/04"); day.mkdir(parents=True)
            rows = [{"timestamp": "2026-11-04T10:00:00Z", "payload": {"type": "token_count", "rate_limits": {
                        "primary": {"used_percent": 40, "resets_at": 1}, "secondary": {"used_percent": 50, "resets_at": 2}}}},
                    {"timestamp": "2026-11-04T11:00:00Z", "payload": {"type": "token_count", "rate_limits": {
                        "primary": {"used_percent": 100, "resets_at": 1793800000}, "secondary": {"used_percent": 60}}}}]
            (day / "rollout-x.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
            self.assertEqual(ci.codex_limit(0, Path(d)), (True, 1793800000))
            tie = dict(rows[1]); tie["payload"] = {"type": "token_count", "rate_limits": {
                "primary": {"used_percent": 97, "resets_at": 1793800000}, "secondary": {"used_percent": 60}}}
            (day / "rollout-y.jsonl").write_text(json.dumps(tie))     # same second, lower percentage
            self.assertEqual(ci.codex_limit(0, Path(d)), (True, 1793800000))
            (day / "rollout-y.jsonl").unlink()
            rows[1]["payload"]["rate_limits"]["primary"]["used_percent"] = 92
            (day / "rollout-x.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
            self.assertEqual(ci.codex_limit(0, Path(d)), (False, None))
            self.assertEqual(ci.codex_limit(0, Path(d), threshold=90), (True, 1793800000))


FAKE = r'''# fake agent: the file in $PLAN lists one action per run (commit, limit, dirty, idle)
import os, signal, subprocess, sys, time
from pathlib import Path
sys.stdout.reconfigure(encoding="utf-8", newline="\n")
state, e = os.environ["STATE"], os.environ.get
n = int(Path(state).read_text()) + 1 if Path(state).exists() else 1
Path(state).write_text(str(n))
with open(state + ".prompts", "a", encoding="utf-8") as f:
    f.write(" ".join(sys.argv[1:]) + "\n")
with open(state + ".env", "a", encoding="utf-8") as f:
    f.write(":".join(e("LLM_WIKI_" + k, "") for k in ("AGENT", "MAX_SUBAGENTS", "WAIT_IN_SESSION", "REFRESH_SEARCH")) + "\n")
plan = Path(os.environ["PLAN"]).read_text().splitlines()
act = plan[n - 1] if n <= len(plan) else ""
if act in ("commit", "quotes"):
    Path(f"page{n}.md").write_text(str(n))
    subprocess.run(["git", "add", "-A"], check=True)
    subprocess.run(["git", "commit", "-qm", f"phase {n}" + (" \u201cquoted\u201d \u7535\u89e3" if act == "quotes" else "")], check=True)
    print("committed \u201cquoted\u201d \u2192 \u7535\u89e3" if act == "quotes" else "committed")
elif act == "limit":
    print("You've hit your usage limit. Try again in 0h 0m")
elif act == "selflimit":
    Path("stray.md").write_text("x"); print("The reviews were cut off. Usage limit: try again in 0h 0m")
elif act == "interrupt":
    print('{"type":"thread.started","thread_id":"T9"}', flush=True); time.sleep(0.2)
    # Windows: Ctrl-C reaches every process of the console, so the test gives the loop a console of its own
    os.kill(0, signal.CTRL_C_EVENT) if os.name == "nt" else os.kill(os.getppid(), signal.SIGINT)
    time.sleep(1)
elif act in ("deaf", "burst"):          # says nothing and ignores Ctrl-C, pressed once or held down
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    Path(state + ".pid").write_text(str(os.getpid()))
    for _ in range(8 if act == "burst" else 1):
        os.kill(0, signal.CTRL_C_EVENT) if os.name == "nt" else os.kill(os.getppid(), signal.SIGINT)
        time.sleep(0.12)
    time.sleep(90)
    Path(state + ".late").write_text("the loop waited for this agent")
elif act == "credits":
    Path("stray.md").write_text("x"); print("Your workspace is out of credits. Add credits to continue.")
elif act == "dirty":
    Path("stray.md").write_text("x"); print("left a file")
else:
    print("nothing pending \u2192 \u7535\u89e3")
'''


LOG = """2026-11-20T10:00:00 run 1: new session (codex, open-file limit 61440)
2026-11-20T10:00:01 session A1
2026-11-20T11:00:00 phase committed: abc1234 Read batch 7
\u2713 Done! Embedded 453 chunks from 44 documents in 22s
2026-11-20T11:00:30 after-phase 'qmd embed': ok
2026-11-20T11:00:31 run 2: new session (claude, open-file limit 61440)
2026-11-20T11:00:31 session B2
2026-11-20T12:00:00 usage limit: waiting until Fri 13:00, then resuming
2026-11-20T13:00:00 run 3: resume B2 (claude, open-file limit 61440)
2026-11-20T13:00:00 session B2
2026-11-20T13:30:00 stopped: uncommitted changes after run 3 (4 paths). Uncommitted work belongs to session B2
"""


class LastIncomplete(unittest.TestCase):
    def test_finds_newest_uncommitted_session(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d, "loop.log")
            self.assertIsNone(ci.last_incomplete(f))                  # no log yet
            f.write_text(LOG, encoding="utf-8")
            self.assertEqual(ci.last_incomplete(f), ("B2", "claude", "2026-11-20T13:00:00"))
            f.write_text(LOG + "2026-11-20T14:00:00 phase committed: def5678 Integrate batch 7\n", encoding="utf-8")
            self.assertIsNone(ci.last_incomplete(f))
            f.write_text(LOG.split("2026-11-20T11:00:31")[0], encoding="utf-8")
            self.assertIsNone(ci.last_incomplete(f))


class Accounts(unittest.TestCase):
    def test_claude_folder_or_default(self):
        home = str(Path.home())
        self.assertEqual(ci.agent_account("claude", {"CLAUDE_SECURESTORAGE_CONFIG_DIR": home + "/.claude-x"}), "~/.claude-x")
        self.assertEqual(ci.agent_account("claude", {"CLAUDE_CONFIG_DIR": str(Path.home() / ".claude-x")}), "~/.claude-x")
        self.assertEqual(ci.agent_account("claude", {"CLAUDE_CONFIG_DIR": "/opt/c"}), "/opt/c")
        self.assertEqual(ci.agent_account("claude", {"ANTHROPIC_API_KEY": "k"}), "API key")
        self.assertEqual(ci.agent_account("claude", {}), "default login")

    def test_codex_email_from_auth_file(self):
        import base64
        claims = base64.urlsafe_b64encode(json.dumps({"email": "a@b.edu"}).encode()).decode().rstrip("=")
        with tempfile.TemporaryDirectory() as d:
            Path(d, "auth.json").write_text(json.dumps({"tokens": {"id_token": f"h.{claims}.s"}}))
            self.assertEqual(ci.agent_account("codex", {"CODEX_HOME": d}), f"a@b.edu ({ci.short_home(d)})")
            Path(d, "auth.json").write_text(json.dumps({"auth_mode": "apikey", "OPENAI_API_KEY": "k"}))
            self.assertEqual(ci.agent_account("codex", {"CODEX_HOME": d}), f"API key ({ci.short_home(d)})")
            Path(d, "auth.json").unlink()
            self.assertEqual(ci.agent_account("codex", {"CODEX_HOME": d}), f"unknown ({ci.short_home(d)})")

    def test_last_account_and_change(self):
        log = ("2026-12-09T10:00:00 run 1: new session (claude, account ~/.claude-a, open-file limit 9)\n"
               "2026-12-09T10:00:00 session S1\n"
               "2026-12-09T11:00:00 run 2: resume S1 (claude, account ~/.claude-b, open-file limit 9, max subagents 2)\n"
               "2026-12-09T11:00:00 session S1\n"
               "2026-12-09T12:00:00 run 3: new session (claude, open-file limit 9)\n"
               "2026-12-09T12:00:00 session S2\n")
        with tempfile.TemporaryDirectory() as d:
            f = Path(d, "loop.log"); f.write_text(log)
            self.assertEqual(ci.last_account(f, "S1"), "~/.claude-b")
            self.assertIsNone(ci.last_account(f, "S2"))
            self.assertIsNone(ci.last_account(f, "S9"))


class Locks(unittest.TestCase):
    def test_one_loop_per_worktree(self):
        with tempfile.TemporaryDirectory() as d:
            main, other = Path(d, "main"), Path(d, "other"); main.mkdir()
            for c in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"],
                      ["commit", "-q", "--allow-empty", "-m", "start"], ["worktree", "add", "-q", "-b", "o", str(other)]):
                subprocess.run(["git", "-C", str(main), *c], check=True)
            a, b = ci.lock_path(main), ci.lock_path(other)
            self.assertNotEqual(a, b)
            held = [ci.acquire_lock(a),
                    ci.acquire_lock(b)]            # a loop in another worktree of the same repository may start
            with self.assertRaisesRegex(SystemExit, f"pid {os.getpid()}"):
                ci.acquire_lock(a)                 # a second loop in the same worktree may not
            held[0].close()
            ci.acquire_lock(a).close()             # after the first has ended it may
            held[1].close()

    def test_a_killed_loop_leaves_no_lock(self):
        with tempfile.TemporaryDirectory() as d:
            lock = Path(d, "lock")
            code = ("import sys, time; sys.path.insert(0, sys.argv[1]); import continue_ingestion as ci\n"
                    "from pathlib import Path; f = ci.acquire_lock(Path(sys.argv[2])); print('held', flush=True); time.sleep(60)")
            p = subprocess.Popen([sys.executable, "-c", code, str(Path(ci.__file__).parent), str(lock)], stdout=subprocess.PIPE)
            try:
                self.assertEqual(p.stdout.readline().strip(), b"held")
                with self.assertRaisesRegex(SystemExit, "another loop"):
                    ci.acquire_lock(lock)
            finally:
                p.kill(); p.wait(); p.stdout.close()
            ci.acquire_lock(lock).close()

    def test_leftover_text_in_the_lock_file_is_no_loop(self):
        with tempfile.TemporaryDirectory() as d:
            lock = Path(d, "lock")
            for text in (str(os.getppid()), "garbage"):     # a running process's id, or anything else, holds no lock
                lock.write_text(text)
                ci.acquire_lock(lock).close()
                self.assertEqual(lock.read_text(), str(os.getpid()))

    @unittest.skipIf(os.name == "nt", "flock is the lock of macOS and Linux")
    def test_a_filesystem_without_locks_stops_the_loop(self):
        import errno
        real = ci.fcntl.flock

        def refuse(*a):
            raise OSError(errno.ENOLCK, "No locks available")
        ci.fcntl.flock = refuse
        try:
            with tempfile.TemporaryDirectory() as d:
                with self.assertRaisesRegex(SystemExit, "cannot lock"):
                    ci.acquire_lock(Path(d, "lock"))
        finally:
            ci.fcntl.flock = real


class AgentPrograms(unittest.TestCase):
    """Where claude and codex are found, on the system the tests run on."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); d = self.d = self.tmp.name
        env = {"HOME": d, "USERPROFILE": d, "LOCALAPPDATA": str(Path(d, "local")), "PATH": str(Path(d, "bin")),
               "CLAUDE_BIN": "", "CODEX_BIN": ""}
        self.old = {k: os.environ.get(k) for k in env}; os.environ.update(env)
        self.app, ci.CODEX_APP = ci.CODEX_APP, str(Path(d, "app/codex"))      # not the real one of this computer
        self.suffix = ".exe" if os.name == "nt" else ""

    def tearDown(self):
        ci.CODEX_APP = self.app
        for k, v in self.old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.tmp.cleanup()

    def add(self, rel):
        p = Path(self.d, rel); p.parent.mkdir(parents=True, exist_ok=True); p.write_text("x"); p.chmod(0o755); return str(p)

    def finds(self, program, path):
        self.assertEqual(os.path.normcase(program()), os.path.normcase(path))

    def test_same_order_for_both(self):
        system = {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")
        codex_folder = "local/Programs/OpenAI/Codex/bin/" if os.name == "nt" else ".local/bin/"
        for name, program, folder, extension in (
                ("claude", ci.claude_bin, ".local/bin/", "anthropic.claude-code-{}-x64/resources/native-binary/"),
                ("codex", ci.codex_bin, codex_folder, "openai.chatgpt-{}-x64/bin/" + system + "-x86_64/")):
            with self.subTest(name):
                exe, variable = name + self.suffix, name.upper() + "_BIN"
                with self.assertRaisesRegex(SystemExit, "set " + variable):
                    program()
                if os.name == "nt":
                    self.finds(program, self.add(f"bin/{name}.cmd"))
                for v in ("2.1.355", "2.1.99"):                              # by number, not by text or age
                    self.add(".vscode/extensions/" + extension.format(v) + exe)
                self.finds(program, str(Path(self.d, ".vscode/extensions", extension.format("2.1.355"), exe)))
                self.finds(program, self.add(".vscode-server/extensions/" + extension.format("2.1.400") + exe))
                self.finds(program, self.add(folder + exe))
                self.finds(program, self.add(f"bin/{exe}"))
                os.environ[variable] = self.add(f"my/{exe}")
                self.finds(program, os.environ[variable])
                os.environ[variable] = str(Path(self.d, "nowhere", exe))     # not replaced by another copy
                with self.assertRaisesRegex(SystemExit, variable + " is set to .*nowhere.*not an executable program"):
                    program()

    def test_codex_extension_with_several_builds(self):
        real_system, real_machine = sys.platform, ci.platform.machine
        builds = {b: self.add(f".vscode/extensions/openai.chatgpt-26.1/bin/{b}/codex{self.suffix}")
                  for b in ("linux-aarch64", "linux-x86_64", "macos-aarch64", "macos-x86_64", "windows-aarch64", "windows-x86_64")}
        try:
            for system, machine, build in (("win32", "AMD64", "windows-x86_64"), ("win32", "ARM64", "windows-aarch64"),
                                           ("darwin", "arm64", "macos-aarch64"), ("darwin", "x86_64", "macos-x86_64"),
                                           ("linux", "x86_64", "linux-x86_64"), ("linux", "aarch64", "linux-aarch64")):
                sys.platform, ci.platform.machine = system, lambda: machine
                copies = ci.extension_copies(f"openai.chatgpt-*/bin/*/codex{self.suffix}")
                self.assertEqual(str(copies[0]), builds[build])
        finally:
            sys.platform, ci.platform.machine = real_system, real_machine

    @unittest.skipIf(os.name == "nt", "the ChatGPT app's place on macOS")
    def test_codex_in_the_app_bundle(self):
        self.finds(ci.codex_bin, self.add("app/codex"))
        self.finds(ci.codex_bin, self.add(".local/bin/codex"))

    @unittest.skipUnless(os.name == "nt", "folders of Windows")
    def test_codex_folders_on_windows(self):
        self.add(".vscode/extensions/openai.chatgpt-26.1/bin/windows-x86_64/codex.exe")
        old, new, staging = (self.add(f"local/OpenAI/Codex/bin/{f}/codex.exe") for f in ("f00d", "beef", ".staging-cafe-1"))
        for path, age in ((old, 300), (new, 200), (staging, 100)):
            os.utime(Path(path).parent, (time.time() - age,) * 2)
        self.finds(ci.codex_bin, new)                                         # the app's last finished copy
        self.assertEqual(ci.folder_time(Path(self.d, "gone/codex.exe")), 0)
        self.finds(ci.codex_bin, self.add("local/Programs/OpenAI/Codex/bin/codex.exe"))


class RefusedStart(unittest.TestCase):
    """What stops a loop before it starts, and changes nothing."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.wiki, self.log = Path(self.tmp.name, "wiki"), Path(self.tmp.name, "log")
        subprocess.run(["git", "init", "-q", str(self.wiki)], check=True)

    def tearDown(self):
        self.tmp.cleanup()

    def refused(self, why, *args, **env):
        old = {k: os.environ.get(k) for k in env}; os.environ.update(env)
        try:
            with self.assertRaisesRegex(SystemExit, why):
                ci.main([str(self.wiki), "--log-dir", str(self.log), *args])
        finally:
            for k, v in old.items():
                os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)
        self.assertFalse(self.log.exists())

    def test_second_loop_keeps_the_stop_request(self):
        lock = ci.acquire_lock(ci.lock_path(self.wiki))
        try:
            ci.main([str(self.wiki), "--stop"])
            self.refused("another loop", "--agent", "custom", CONTINUE_INGESTION_CMD="x")
            self.assertTrue((self.wiki / ".git/continue-ingestion.stop").exists())
        finally:
            lock.close()

    def test_missing_program(self):
        nowhere = str(Path(self.tmp.name, "nowhere.exe"))
        self.refused("CLAUDE_BIN is set to .*not an executable program", "--agent", "claude", CLAUDE_BIN=nowhere)
        self.refused("CODEX_BIN is set to .*not an executable program", "--agent", "codex", CODEX_BIN=nowhere)

    def test_custom_command_that_cannot_be_split(self):
        self.refused("cannot read CONTINUE_INGESTION_CMD", "--agent", "custom", CONTINUE_INGESTION_CMD="/opt/o'brien/agent.sh")
        self.refused("set CONTINUE_INGESTION_CMD", "--agent", "custom", CONTINUE_INGESTION_CMD=" ")

    @unittest.skipUnless(os.name == "nt", "only cmd.exe reads the command line again")
    def test_prompt_that_cmd_would_garble(self):
        wrapper = Path(self.tmp.name, "codex.cmd"); wrapper.write_text("@exit /b 0\n")
        for prompt in ('Ingest "Heat & Mass"', "100% of X", "one\ntwo", "a&b", "A\u3000&B"):
            with self.subTest(prompt):
                self.refused("cmd.exe", "--agent", "codex", "--start", prompt, CODEX_BIN=str(wrapper))
        real, ci.codex_bin = ci.codex_bin, lambda: str(wrapper)
        try:
            ci.check_program("codex", [r"C:\wiki", "Ingest Heat & Mass"])            # quoted by Python
        finally:
            ci.codex_bin = real
        self.wiki = Path(self.tmp.name, "R&D")
        subprocess.run(["git", "init", "-q", str(self.wiki)], check=True)
        self.refused("cmd.exe", "--agent", "codex", CODEX_BIN=str(wrapper))


class CustomCommand(unittest.TestCase):
    def test_paths(self):
        old = os.environ.get("CONTINUE_INGESTION_CMD")
        try:
            os.environ["CONTINUE_INGESTION_CMD"] = '"/a b/agent" --x'
            self.assertEqual(ci.command("custom", None, None, "p"), ["/a b/agent", "--x", "p"])
            if os.name != "nt":
                os.environ["CONTINUE_INGESTION_CMD"] = r"'/o'\''brien/agent' /opt/a\\b/x"
                self.assertEqual(ci.command("custom", None, None, "p"), ["/o'brien/agent", r"/opt/a\b/x", "p"])
                os.environ["CONTINUE_INGESTION_CMD"] = "/o'brien/agent"
                with self.assertRaisesRegex(SystemExit, "cannot read CONTINUE_INGESTION_CMD"):
                    ci.command("custom", None, None, "p")
            if os.name == "nt":
                os.environ["CONTINUE_INGESTION_CMD"] = r'C:\tools\agent.exe "C:\a b\c.py"'
                self.assertEqual(ci.command("custom", None, None, "p"), [r"C:\tools\agent.exe", r"C:\a b\c.py", "p"])
        finally:
            os.environ.pop("CONTINUE_INGESTION_CMD") if old is None else os.environ.__setitem__("CONTINUE_INGESTION_CMD", old)


@unittest.skipIf(os.name == "nt", "Windows has no such limit")
class OpenFiles(unittest.TestCase):
    def test_raises_soft_limit(self):
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (256, hard))
            self.assertGreaterEqual(ci.raise_open_file_limit(), 4096)
        finally:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


class Loop(unittest.TestCase):
    def run_plan(self, plan, *extra, seed_log=None, own_process=False):
        with tempfile.TemporaryDirectory() as d:
            wiki, aux = Path(d, "wiki"), Path(d, "aux"); wiki.mkdir(); aux.mkdir()
            for c in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"],
                      ["config", "core.autocrlf", "false"], ["commit", "-q", "--allow-empty", "-m", "start"]):
                subprocess.run(["git", "-C", str(wiki), *c], check=True)
            (aux / "agent.py").write_text(FAKE, encoding="utf-8")
            if plan and plan[0] == "dirty-start":
                (wiki / "pending.md").write_text("x"); plan = plan[1:]
            (aux / "plan").write_text("\n".join(plan) + "\n")
            if seed_log:
                (aux / "log").mkdir(); (aux / "log/loop.log").write_text(seed_log, encoding="utf-8")
            env = {"CONTINUE_INGESTION_CMD": f'"{Path(sys.executable).as_posix()}" "{(aux / "agent.py").as_posix()}"',
                   "PLAN": str(aux / "plan"), "STATE": str(aux / "state"), "CONTINUE_INGESTION_QUIET": "1"}
            old = {k: os.environ.get(k) for k in env}; os.environ.update(env)
            agent = [] if "--continue" in extra else ["--agent", "custom"]
            args = [str(wiki), *agent, "--reset-margin", "0", "--log-dir", str(aux / "log"), *extra]
            try:
                if own_process:        # with its output piped, and on Windows with a console of its own, without a window
                    flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
                    clean = {k: v for k, v in os.environ.items() if k not in ("PYTHONIOENCODING", "PYTHONUTF8")}
                    # a program started by an agent may ignore Ctrl-C, and its children with it: a terminal does not
                    code = ("import ctypes, os, runpy, sys; sys.argv = sys.argv[1:]\n"
                            "if os.name == 'nt': ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)\n"
                            "runpy.run_path(sys.argv[0], run_name='__main__')")
                    self.proc = subprocess.run([sys.executable, "-c", code, ci.__file__, *args], env=clean, capture_output=True,
                                               timeout=150, **flags)
                else:
                    ci.main(args)
            finally:
                for k, v in old.items():
                    os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)
            commits = int(subprocess.run(["git", "-C", str(wiki), "rev-list", "--count", "HEAD"],
                                         capture_output=True, text=True).stdout) - 1
            self.prompts = (aux / "state.prompts").read_text(encoding="utf-8").splitlines()
            self.envs = (aux / "state.env").read_text(encoding="utf-8").splitlines()
            self.waited = (aux / "state.late").exists()
            self.agent_pid = int((aux / "state.pid").read_text()) if (aux / "state.pid").exists() else None
            return commits, (aux / "log/loop.log").read_text(encoding="utf-8")

    def test_text_outside_the_ansi_code_page(self):
        """Quotes and CJK in the agent's last message, the commit and the prompt, with the loop's output piped."""
        commits, log = self.run_plan(["quotes", "idle"], "--start", 'Ingest "\u7535\u89e3 \u2192 X"', own_process=True)
        self.assertEqual((commits, self.proc.returncode), (1, 0), self.proc.stderr.decode("utf-8", "replace"))
        self.assertIn("\u201cquoted\u201d \u7535\u89e3", log)
        self.assertIn("\u201cquoted\u201d \u7535\u89e3", self.proc.stdout.decode("utf-8"))
        self.assertIn("nothing pending \u2192 \u7535\u89e3", log)                # the agent's last message
        self.assertEqual(self.prompts[0], 'Ingest "\u7535\u89e3 \u2192 X"')

    def test_commits_until_idle(self):
        commits, log = self.run_plan(["commit", "commit", "idle"])
        self.assertEqual(commits, 2)
        self.assertIn("no new commit and no usage limit: nothing pending", log)

    def test_limit_waits_then_continues(self):
        commits, log = self.run_plan(["commit", "limit", "commit", "idle"])
        self.assertEqual(commits, 2)
        self.assertIn("usage limit: waiting until", log)

    def test_repeated_limits_stop(self):
        commits, log = self.run_plan(["limit", "limit", "limit", "commit"])
        self.assertEqual(commits, 0)
        self.assertIn("after 2 waits", log)

    def test_dirty_stops(self):
        commits, log = self.run_plan(["commit", "dirty", "commit"])
        self.assertEqual(commits, 1)
        self.assertIn("uncommitted changes", log)

    def test_after_phase(self):
        with tempfile.TemporaryDirectory() as d:
            marker = Path(d, "hook")
            commits, log = self.run_plan(["commit", "commit", "idle"], "--after-phase", f"echo x >> {marker}",
                                         "--after-phase", "false")
            self.assertEqual(marker.read_text().count("x"), 2)
        self.assertEqual(commits, 2)
        self.assertIn("failed with 1, continuing", log)

    def test_after_phase_dirty_stops(self):
        commits, log = self.run_plan(["commit", "commit"], "--after-phase", "echo x > stray.md")
        self.assertEqual(commits, 1)
        self.assertIn("--after-phase command left uncommitted changes", log)

    def test_out_of_credits_stops(self):
        commits, log = self.run_plan(["commit", "credits", "commit"])
        self.assertEqual(commits, 1)
        self.assertIn("stopped: out of credits", log)

    def test_resume_allows_dirty_start(self):
        commits, log = self.run_plan(["dirty-start", "commit", "idle"], "--resume", "S1")
        self.assertEqual(commits, 1)

    def test_continue_resumes_last_session(self):
        seed = LOG.replace("(claude,", "(custom,")
        commits, log = self.run_plan(["dirty-start", "commit", "idle"], "--continue", seed_log=seed)
        self.assertEqual(commits, 1)
        self.assertIn("run 1: resume B2 (custom", log.split("stopped: uncommitted")[1])

    def test_continue_checks_agent_and_log(self):
        with self.assertRaises(SystemExit) as e:
            self.run_plan(["commit"], "--continue", "--agent", "codex", seed_log=LOG)
        self.assertIn("ran with --agent claude", str(e.exception))
        with self.assertRaises(SystemExit) as e:
            self.run_plan(["commit"], "--continue", seed_log=LOG.split("2026-11-20T11:00:31")[0])
        self.assertIn("nothing to continue", str(e.exception))
        with self.assertRaises(SystemExit):
            ci.main([".", "--continue", "--resume", "S1"])

    def test_ctrl_c_logs_session(self):
        commits, log = self.run_plan(["commit", "interrupt", "commit"], own_process=os.name == "nt")
        self.assertEqual(commits, 1)
        self.assertIn("session T9", log)
        self.assertIn("stopped: interrupted (Ctrl-C)", log)

    def test_ctrl_c_ends_a_silent_agent(self):
        from prune_sessions import process_alive       # os.kill(pid, 0) is Ctrl-C on Windows
        for act in ("deaf", "burst"):
            with self.subTest(act):
                commits, log = self.run_plan([act], own_process=True)
                self.assertIn("stopped: interrupted (Ctrl-C)", log, self.proc.stderr.decode("utf-8", "replace"))
                self.assertEqual(self.proc.returncode, 0)
                self.assertFalse(self.waited)
                self.assertFalse(process_alive(self.agent_pid))

    def test_program_gone_between_phases(self):
        real, calls = ci.command, []
        def command(*a):
            calls.append(a)
            return real(*a) if len(calls) == 1 else sys.exit("claude not found")
        ci.command = command
        try:
            commits, log = self.run_plan(["commit", "commit"])
        finally:
            ci.command = real
        self.assertEqual(commits, 1)
        self.assertIn("stopped: claude not found", log)

    def test_program_that_does_not_start(self):
        """Half-written during an update, or for another processor."""
        with tempfile.TemporaryDirectory() as d:
            broken = Path(d, "claude.exe"); broken.write_bytes(b"\x00not a program"); broken.chmod(0o755)
            real, calls = ci.command, []
            def command(*a):
                calls.append(a)
                return real(*a) if len(calls) == 1 else [str(broken)]
            ci.command = command
            try:
                commits, log = self.run_plan(["commit", "commit"])
            finally:
                ci.command = real
        self.assertEqual(commits, 1)
        self.assertIn(f"program {broken}", log)
        self.assertRegex(log.splitlines()[-1], r" stopped: \S")

    def test_an_error_during_a_run_names_its_session(self):
        """Not the session of the phase before, whose work is committed."""
        real, calls = (ci.command, ci.read_lines), []
        def lines(stream):
            calls.append(1); got = list(real[1](stream))
            if len(calls) == 2:
                raise OSError(28, "No space left on device")
            return got
        old = os.environ.get("CLAUDE_BIN"); os.environ["CLAUDE_BIN"] = sys.executable       # any program that exists
        ci.command, ci.read_lines = lambda agent, *a: real[0]("custom", *a), lines
        try:
            commits, log = self.run_plan(["commit", "dirty"], "--agent", "claude")
        finally:
            ci.command, ci.read_lines = real
            os.environ.pop("CLAUDE_BIN") if old is None else os.environ.__setitem__("CLAUDE_BIN", old)
        self.assertEqual(commits, 1)
        first, second = [s.split()[-1] for s in log.splitlines() if " session " in s and "run " not in s and "stopped" not in s]
        stopped = log.splitlines()[-1]
        self.assertIn("No space left on device", stopped)
        self.assertIn(f"--resume {second}", stopped)
        self.assertNotIn(first, stopped)

    def test_a_read_error_does_not_hang(self):
        def broken():
            yield "one\n"
            raise OSError("test")
        hook, threading.excepthook = threading.excepthook, lambda *a: None
        try:
            got = []
            reader = threading.Thread(target=lambda: got.extend(ci.read_lines(broken())), daemon=True)
            reader.start(); reader.join(20)
            self.assertFalse(reader.is_alive())
            self.assertEqual(got, ["one\n"])
        finally:
            threading.excepthook = hook

    def test_start_prompt_only_first(self):
        commits, log = self.run_plan(["limit", "commit", "commit", "idle"], "--start", "Ingest the collection X")
        self.assertEqual(commits, 2)
        self.assertEqual(self.prompts, ["Ingest the collection X"] + ["Continue ingestion"] * 3)
        self.assertIn("prompt 'Ingest the collection X'", log)

    def test_start_with_resume_refused(self):
        with self.assertRaises(SystemExit):
            ci.main([".", "--start", "x", "--resume", "S1"])

    def test_session_env_names_agent(self):
        commits, log = self.run_plan(["commit", "idle"])
        self.assertEqual(self.envs, ["custom:::", "custom:::"])
        self.assertIn("(custom, account n/a, open-file limit", log)

    def test_max_subagents_reaches_session(self):
        commits, log = self.run_plan(["commit", "idle"], "--max-subagents", "2")
        self.assertEqual(self.envs, ["custom:2::", "custom:2::"])
        self.assertIn(", max subagents 2)", log)
        self.assertEqual(ci.RUN_LINE.match(log.splitlines()[0]).group(2), "custom")

    def test_max_subagents_must_be_positive(self):
        with self.assertRaises(SystemExit):
            ci.main([".", "--max-subagents", "0"])

    def test_codex_command_caps_threads(self):
        cap = "agents.max_concurrent_threads_per_session=40"
        for k in ("CODEX_BIN", "CLAUDE_BIN"):         # any program that exists
            self.addCleanup(os.environ.__setitem__, k, os.environ[k]) if k in os.environ else self.addCleanup(os.environ.pop, k, None)
            os.environ[k] = sys.executable
        self.assertIn(cap, ci.command("codex", Path("/w"), None, "p", 40))
        resume = ci.command("codex", Path("/w"), "S1", "p", 40)
        self.assertIn(cap, resume)
        self.assertEqual(resume[-2:], ["S1", "p"])
        self.assertFalse(any("max_concurrent" in x for x in ci.command("codex", Path("/w"), None, "p")))
        self.assertFalse(any("max_concurrent" in x for x in ci.command("claude", Path("/w"), None, "p", 2)))

    def test_session_env_drops_stale_cap(self):
        os.environ["LLM_WIKI_MAX_SUBAGENTS"] = "9"
        try:
            env = ci.session_env("claude")
        finally:
            os.environ.pop("LLM_WIKI_MAX_SUBAGENTS")
        self.assertEqual(env["LLM_WIKI_AGENT"], "claude")
        self.assertNotIn("LLM_WIKI_MAX_SUBAGENTS", env)

    def test_wait_in_session_reaches_session(self):
        commits, log = self.run_plan(["commit", "idle"], "--wait-in-session")
        self.assertEqual(self.envs, ["custom::1:", "custom::1:"])
        self.assertIn(", waits in session)", log)

    def test_refresh_search_index_reaches_session(self):
        commits, log = self.run_plan(["commit", "idle"], "--refresh-search-index")
        self.assertEqual(self.envs, ["custom:::1", "custom:::1"])
        self.assertIn(", refreshes search index)", log)

    def test_session_env_drops_stale_switches(self):
        os.environ.update(LLM_WIKI_WAIT_IN_SESSION="1", LLM_WIKI_REFRESH_SEARCH="1")
        try:
            env = ci.session_env("codex")
        finally:
            for k in ("LLM_WIKI_WAIT_IN_SESSION", "LLM_WIKI_REFRESH_SEARCH"):
                os.environ.pop(k)
        self.assertNotIn("LLM_WIKI_WAIT_IN_SESSION", env)
        self.assertNotIn("LLM_WIKI_REFRESH_SEARCH", env)

    def test_session_hands_limit_to_loop(self):
        # a session that ends its turn at a usage limit, work in place, is waited on and resumed like any limit
        commits, log = self.run_plan(["selflimit", "commit", "idle"])
        self.assertEqual(commits, 1)
        self.assertIn("usage limit: waiting until", log)

    def test_run_line_names_account(self):
        commits, log = self.run_plan(["commit", "idle"])
        self.assertIn("(custom, account n/a, open-file limit", log)
        self.assertEqual(ci.RUN_LINE.match(log.splitlines()[0]).group(2), "custom")

    def test_max_phases(self):
        commits, log = self.run_plan(["commit"] * 5, "--max-phases", "3")
        self.assertEqual(commits, 3)


if __name__ == "__main__":
    unittest.main()
