"""Tests for init_wiki.py on a temporary copy of the skill (no Zotero, no network): python3 -I test_init_wiki.py"""
import os, re, shlex, shutil, subprocess, sys, tempfile, types, unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import init_wiki

TOOL_TESTS = "import sys\nprint('ok   one')\nprint('0 failed')\nprint('warning: noise', file=sys.stderr)\n"  # fast stand-in


def link(target, path):
    """A link to a folder that needs no special rights: a junction on Windows."""
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(path))
    else:
        os.symlink(target, path)


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class InitWiki(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name).resolve()
        self.skill, self.wiki, self.gitdir = t / "the skill", t / "wiki", t / "git dirs" / "wiki.git"
        shutil.copytree(Path(__file__).resolve().parents[1], self.skill, ignore=shutil.ignore_patterns("__pycache__"))
        self.template = self.skill / "assets" / "wiki-template"
        (self.template / "tools" / "test_tools.py").write_text(TOOL_TESTS)
        pending = self.template / "pending.md"  # as Git for Windows checks the skill out by default; only .gitattributes makes git store LF
        pending.write_bytes(pending.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
        config = t / "gitconfig"
        config.write_text("[user]\n\tname = t\n\temail = t@t\n[core]\n\tautocrlf = false\n")
        self.env = {k: v for k, v in os.environ.items() if k not in ("PYTHONIOENCODING", "PYTHONUTF8")
                    and not k.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))}
        self.env.update(ZOTERO_LLM_WIKI_SKILL=str(self.skill), GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_NOSYSTEM="1",
                        HOME=str(t), USERPROFILE=str(t))  # the home folder on macOS and Linux, and on Windows
        self.init(str(self.wiki), "--audience", "a tester", "--library", "user:1", "--git", f"separate:{self.gitdir}")

    def tearDown(self):
        self.tmp.cleanup()

    def init(self, *args, code=0):
        """Run the script with its output piped, as an agent does."""
        p = subprocess.run([sys.executable, "-I", str(self.skill / "scripts" / "init_wiki.py"), *args], env=self.env,
                           capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        return p.stdout + p.stderr

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.wiki), *args], env=self.env, check=True, capture_output=True,
                              text=True, encoding="utf-8").stdout

    def test_create(self):
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertNotIn("i/crlf", self.git("ls-files", "--eol"))
        readme = (self.wiki / "tools" / "README.md").read_text(encoding="utf-8")
        commands = re.findall(r'`python3 (?:-I )?"([^"]+)"', readme)
        self.assertEqual(len(commands), 5)
        for path in commands:
            self.assertTrue(path.startswith("$HOME/the skill/"), path)
            self.assertTrue(os.path.isfile(path.replace("$HOME", self.tmp.name)), path)
        self.assertIn('git --git-dir "$HOME/git dirs/wiki.git"', readme)
        for name in ("AGENTS.md", "log.md", "tools/README.md"):  # the notes do not name the user's home folder
            self.assertNotIn(self.skill.parent.name, (self.wiki / name).read_text(encoding="utf-8"))

    def test_upgrade_with_a_changed_readme_row(self):
        readme = self.wiki / "tools" / "README.md"
        text = readme.read_text(encoding="utf-8")
        readme.write_text(re.sub(r"(?m)^\| `relink.py`.*", "| `relink.py` | an old row |", text), encoding="utf-8")
        (self.wiki / "tools" / "relink.py").write_text("# old\n")
        self.git("commit", "-qam", "older wiki")
        self.assertIn("template: | `relink.py`", self.init(str(self.wiki), "--upgrade-tools"))
        log = (self.wiki / "log.md").read_text(encoding="utf-8")
        self.assertIn("Checks after the upgrade: 1 passed, 0 failed;", log)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_upgrade_finishes_one_that_stopped_before_its_commit(self):
        zot = self.template / "tools" / "zot.py"
        zot.write_text(zot.read_text(encoding="utf-8") + "# newer\n", encoding="utf-8")
        shutil.copyfile(zot, self.wiki / "tools" / "zot.py")
        self.init(str(self.wiki), "--upgrade-tools")
        self.assertIn("tools/zot.py replaced", (self.wiki / "log.md").read_text(encoding="utf-8"))
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertIn("already current", self.init(str(self.wiki), "--upgrade-tools"))

    def upgrade_during_checks(self, edit, code=0):
        """Run --upgrade-tools with a tool test that also runs `edit`, as somebody else could while the checks run."""
        tests = self.template / "tools" / "test_tools.py"
        for f in (tests, self.wiki / "tools" / "test_tools.py"):
            f.write_text(f"{edit}\nprint('ok   one')\nprint('0 failed')\n", encoding="utf-8")
        self.git("commit", "-qam", "tests")
        (self.wiki / "tools" / "relink.py").write_text("# old\n")
        self.git("commit", "-qam", "older wiki")
        return self.init(str(self.wiki), "--upgrade-tools", code=code)

    def test_upgrade_leaves_a_log_edited_during_the_checks(self):
        out = self.upgrade_during_checks("open('log.md', 'a', encoding='utf-8').write('mine\\n')")
        self.assertIn("commit: not made, because log.md had uncommitted edits", out)
        self.assertEqual(self.git("log", "-1", "--format=%s").strip(), "older wiki")
        self.assertIn("mine\n\n## [", (self.wiki / "log.md").read_text(encoding="utf-8"))

    def test_upgrade_keeps_staged_tools(self):
        tool = self.wiki / "tools" / "relink.py"
        current = tool.read_bytes()
        for left in (current, b"# also changed\n"):           # the working copy: the template's, or older
            tool.write_bytes(b"# staged\n")
            self.git("add", "tools/relink.py")
            tool.write_bytes(left)
            self.assertIn("tools/relink.py in", self.init(str(self.wiki), "--upgrade-tools", code=1))
            self.assertEqual(self.git("show", ":tools/relink.py"), "# staged\n")
            self.assertEqual(tool.read_bytes(), left)
            self.assertNotIn("Tool upgrade", (self.wiki / "log.md").read_text(encoding="utf-8"))

    def test_upgrade_keeps_a_tool_staged_during_the_checks(self):
        out = self.upgrade_during_checks(
            "import pathlib, subprocess\nt = pathlib.Path('tools/relink.py'); d = t.read_bytes(); t.write_bytes(b'# staged\\n')\n"
            "subprocess.run(['git', 'add', 'tools/relink.py'], check=True); t.write_bytes(d)", code=1)
        self.assertIn("tools/relink.py in", out)
        self.assertEqual(self.git("show", ":tools/relink.py"), "# staged\n")
        self.assertNotIn("Tool upgrade", (self.wiki / "log.md").read_text(encoding="utf-8"))

    def test_upgrade_keeps_a_staged_removal(self):
        self.git("rm", "-q", "--cached", "tools/relink.py")                    # the file stays: "D " and "??" in git status
        self.assertIn("tools/relink.py in", self.init(str(self.wiki), "--upgrade-tools", code=1))
        self.assertEqual(self.git("ls-files", "tools/relink.py"), "")

    def test_upgrade_commits_only_the_tools_that_it_checked(self):
        out = self.upgrade_during_checks("open('tools/relink.py', 'w').write('# not checked\\n')", code=1)
        self.assertIn("tools/relink.py in", out)
        self.assertIn("changed during the checks", out)
        self.assertEqual(self.git("show", "HEAD:tools/relink.py"), "# old\n")
        self.assertNotIn("Tool upgrade", (self.wiki / "log.md").read_text(encoding="utf-8"))

    def test_upgrade_that_is_current_but_fails_its_checks(self):
        for tools in (self.skill / "assets/wiki-template/tools", self.wiki / "tools"):
            (tools / "test_tools.py").write_text("raise SystemExit('1 failed')\n")
        self.git("commit", "-qam", "tests")
        self.assertIn("already current", self.init(str(self.wiki), "--upgrade-tools", code=1))

    def test_upgrade_whose_commit_fails(self):
        (self.wiki / "tools" / "relink.py").write_text("# old\n")
        self.git("commit", "-qam", "older wiki")
        self.git("config", "user.name", "")
        out = self.init(str(self.wiki), "--upgrade-tools", "--trailer", "Reviewed-by: A \"B\" <b@c>", code=1)
        self.assertIn("commit: FAILED", out)
        self.assertIn("has staged changes", self.init(str(self.wiki), "--upgrade-tools", code=1))      # not "already current"
        self.git("config", "--unset", "user.name")
        for line in out.splitlines():                      # the commands that the message gives
            if line.startswith("    git "):            # a path in "", which may hold a backslash
                self.git(*[t[1:-1] if t[:1] == '"' else t for t in shlex.split(line, posix=False)][1:])
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertTrue(self.git("log", "-1", "--format=%B").endswith('\n\nReviewed-by: A "B" <b@c>\n\n'))
        self.assertIn("already current", self.init(str(self.wiki), "--upgrade-tools"))

    def test_upgrade_stops_if_git_fails(self):
        (self.wiki / "tools" / "relink.py").write_text("# old\n")
        Path(self.git("rev-parse", "--absolute-git-dir").strip(), "index").write_bytes(b"broken")
        self.assertIn("git status failed", self.init(str(self.wiki), "--upgrade-tools", code=1))
        self.assertEqual((self.wiki / "tools" / "relink.py").read_text(), "# old\n")

    @unittest.skipIf(os.name == "nt", "git ignores the executable bit on Windows")
    def test_upgrade_leaves_a_change_of_mode_alone(self):
        """Only content that matches the skill's tells of an upgrade that stopped before its commit."""
        (self.wiki / "tools" / "relink.py").chmod(0o755)
        self.assertIn("already current", self.init(str(self.wiki), "--upgrade-tools"))
        self.assertEqual(self.git("status", "--porcelain"), " M tools/relink.py\n")
        self.assertNotIn("Tool upgrade", (self.wiki / "log.md").read_text(encoding="utf-8"))

    def test_upgrade_stops_if_the_git_directory_is_not_there(self):
        """As on another computer, where the synced pointer leads nowhere: not a wiki without git."""
        (self.wiki / "tools" / "relink.py").write_text("# old\n")
        self.gitdir.rename(self.gitdir.with_name("moved.git"))
        self.assertIn("git cannot use it", self.init(str(self.wiki), "--upgrade-tools", code=1))
        self.assertEqual((self.wiki / "tools" / "relink.py").read_text(), "# old\n")
        self.assertNotIn("Tool upgrade", (self.wiki / "log.md").read_text(encoding="utf-8"))

    def test_upgrade_leaves_an_untracked_tool_alone(self):
        """A tool that the user stopped tracking is no sign of an upgrade that stopped before its commit."""
        self.git("rm", "-q", "--cached", "tools/relink.py")
        self.git("commit", "-qm", "untrack relink.py")
        self.assertIn("already current", self.init(str(self.wiki), "--upgrade-tools"))
        self.assertEqual(self.git("ls-files", "tools/relink.py"), "")

    def test_upgrade_finishes_one_that_added_a_tool(self):
        """A tool that no commit ever had, which an upgrade whose checks failed installed: the next upgrade commits it."""
        self.git("checkout", "-q", "--orphan", "fresh")                          # a history without relink.py
        self.git("rm", "-q", "--cached", "tools/relink.py")
        (self.wiki / "tools" / "relink.py").unlink()
        self.git("commit", "-qm", "older wiki")
        tests = self.template / "tools" / "test_tools.py"
        tests.write_text("raise SystemExit('1 failed')\n")
        self.assertIn("Checks failed", self.init(str(self.wiki), "--upgrade-tools", code=1))
        tests.write_text(TOOL_TESTS)
        self.assertIn("commit: made", self.init(str(self.wiki), "--upgrade-tools"))
        self.assertEqual((self.git("ls-files", "tools/relink.py"), self.git("status", "--porcelain")), ("tools/relink.py\n", ""))

    def test_upgrade_finishes_one_that_brought_a_tool_back(self):
        """A tool that a commit removed, which an upgrade whose checks failed installed again: it is removed again, so
        that the next upgrade adds and commits it."""
        self.git("rm", "-q", "tools/relink.py")
        self.git("commit", "-qm", "without relink.py")
        tests = self.template / "tools" / "test_tools.py"
        tests.write_text("raise SystemExit('1 failed')\n")
        self.assertIn("removed again", self.init(str(self.wiki), "--upgrade-tools", code=1))
        self.assertFalse((self.wiki / "tools" / "relink.py").exists())
        tests.write_text(TOOL_TESTS)
        self.assertIn("commit: made", self.init(str(self.wiki), "--upgrade-tools"))
        self.assertEqual((self.git("ls-files", "tools/relink.py"), self.git("status", "--porcelain")), ("tools/relink.py\n", ""))

    def test_upgrade_leaves_tools_that_were_never_tracked(self):
        """A wiki whose tools nobody committed: current tools are no sign of an upgrade that stopped before its commit."""
        self.git("checkout", "-q", "--orphan", "fresh")                          # tools that no commit has had
        self.git("rm", "-rq", "--cached", "tools")
        self.git("commit", "-qm", "only the pages")
        self.assertIn("already current", self.init(str(self.wiki), "--upgrade-tools"))
        self.assertEqual(self.git("ls-files", "tools"), "")
        self.assertNotIn("Tool upgrade", (self.wiki / "log.md").read_text(encoding="utf-8"))

    def test_upgrade_stops_if_git_skips_the_wikis_own_git_directory(self):
        """An empty .git, which git passes over for a repository around the wiki: that repository is not the wiki's."""
        outer = Path(self.tmp.name)
        subprocess.run(["git", "init", "-q", str(outer)], env=self.env, check=True)
        (self.wiki / ".git").rename(self.wiki.with_name("moved.git"))
        (self.wiki / ".git").mkdir()
        (self.wiki / "tools" / "relink.py").write_text("# old\n")
        self.assertIn("git uses the repository of", self.init(str(self.wiki), "--upgrade-tools", code=1))
        self.assertEqual((self.wiki / "tools" / "relink.py").read_text(), "# old\n")

    def test_upgrade_stops_if_another_tool_changes_during_the_checks(self):
        out = self.upgrade_during_checks("open('tools/search.py', 'a').write('# mine\\n')", code=1)
        self.assertIn("tools/search.py in", out)
        self.assertIn("changed during the checks", out)
        self.assertNotIn("Tool upgrade", (self.wiki / "log.md").read_text(encoding="utf-8"))

    def test_a_git_failure_is_not_a_wiki_without_commits(self):
        real = subprocess.run

        def run(cmd, **k):
            if cmd[:2] == ["git", "rev-parse"]:
                return subprocess.CompletedProcess(cmd, 128, b"", b"fatal: broken")
            return real(cmd, **k)
        with mock.patch.object(init_wiki.subprocess, "run", run), self.assertRaisesRegex(SystemExit, "fatal: broken"):
            init_wiki.interrupted(str(self.wiki), "tools/relink.py", b"x")

    def test_upgrade_stops_in_a_copy_whose_git_directory_is_another_folder(self):
        """A copy of a wiki with a separate git directory: its pointer leads to the original's history and work tree."""
        copy = Path(self.tmp.name, "copy")
        shutil.copytree(self.wiki, copy)
        (copy / "tools" / "relink.py").write_text("# old\n")
        (self.wiki / "tools" / "review.py").write_text("# private\n")
        out = self.init(str(copy), "--upgrade-tools", code=1)
        self.assertIn("belongs to another folder", out)
        self.assertEqual(((copy / "tools" / "relink.py").read_text(), self.git("status", "--porcelain")), ("# old\n", " M tools/review.py\n"))

    @unittest.skipIf(os.name == "nt", "a link needs special rights on Windows")
    def test_upgrade_stops_at_a_tool_that_is_a_link(self):
        other = Path(self.tmp.name, "other.py")
        other.write_text("# somebody's\n")
        (self.wiki / "tools" / "relink.py").unlink()
        os.symlink(other, self.wiki / "tools" / "relink.py")
        self.assertIn("is a link", self.init(str(self.wiki), "--upgrade-tools", code=1))
        self.assertEqual(other.read_text(), "# somebody's\n")

    def test_setup_commits_only_its_own_files(self):
        """Not one that another program, such as a sync client, put in the new wiki meanwhile."""
        (self.template / "tools" / "test_tools.py").write_text("open('mine.txt', 'w').write('mine')\n" + TOOL_TESTS)
        wiki = Path(self.tmp.name, "wiki2")
        self.assertIn("initial commit: made", self.init(str(wiki), "--audience", "a tester", "--library", "user:1"))
        status = subprocess.run(["git", "-C", str(wiki), "status", "--porcelain"], env=self.env, capture_output=True, text=True)
        self.assertEqual(status.stdout, "?? mine.txt\n")

    def failed_setup(self, wiki, git, name="notes.md", act=None):
        """Run create() with a setup that fails at its last step, after somebody else put a file in the new wiki (or did
        `act`). Returns the message."""
        def fail(*a):
            act(wiki) if act else (wiki / name).write_text("mine")
            raise RuntimeError("test")
        args = types.SimpleNamespace(dest=str(wiki), git=git, audience="x", date=None, next=None, trailer=[], library="user:1")
        with mock.patch.dict(os.environ, self.env), mock.patch.object(init_wiki.platform, "system", fail), \
                mock.patch.object(init_wiki, "installed_skill", lambda: "skill"), self.assertRaisesRegex(SystemExit, "Setup failed.*test") as cm:
            init_wiki.create(args)
        return str(cm.exception)

    def test_a_failed_setup_removes_only_what_it_created(self):
        t = Path(self.tmp.name)
        (t / "empty").mkdir()
        for wiki, git in ((t / "new", "inside"), (t / "empty", "none"), (t / "new2", f"separate:{t / 'x' / 'new2.git'}")):
            with self.subTest(git):
                said = self.failed_setup(wiki, git)
                self.assertEqual([p.name for p in wiki.rglob("*")], ["notes.md"])
                self.assertIn(f"was removed, except {wiki} (in it: notes.md). Look", said)
        self.assertFalse((t / "x" / "new2.git").exists())
        self.assertTrue(self.failed_setup(t / "new3", "inside", name="log.md").endswith("was removed."))       # a file of setup's
        self.assertFalse((t / "new3").exists())
        said = self.failed_setup(t / "new4", "inside", name="gitignore")          # setup renamed its own to .gitignore
        self.assertEqual([p.name for p in (t / "new4").rglob("*")], ["gitignore"])
        self.assertIn(f"except {t / 'new4'} (in it: gitignore)", said)
        (t / "empty.git").mkdir()                                                   # somebody's: it stays, empty
        (t / "empty.git").chmod(0o750)
        said = self.failed_setup(t / "new5", f"separate:{t / 'empty.git'}")
        self.assertEqual(os.listdir(t / "empty.git"), [])
        self.assertNotIn("empty.git", said)
        if os.name != "nt":
            self.assertEqual((t / "empty.git").stat().st_mode & 0o777, 0o750)

        def folder_for_log(wiki):                                                   # somebody's folder at a file's name
            (wiki / "log.md").unlink()
            (wiki / "log.md").mkdir()
            (wiki / "log.md" / "other").write_text("mine")
        said = self.failed_setup(t / "new6", "inside", act=folder_for_log)
        self.assertEqual((t / "new6" / "log.md" / "other").read_text(), "mine")
        self.assertIn("(in it: log.md)", said)

    def test_a_git_directory_in_the_wiki_under_another_spelling(self):
        t = Path(self.tmp.name)
        (t / "probe").mkdir()
        if not (t / "PROBE").exists():
            self.skipTest("this volume tells upper from lower case")
        out = self.init(str(t / "new-wiki"), "--audience", "x", "--library", "user:1",
                        "--git", f"separate:{t / 'NEW-WIKI' / 'data.git'}", code=1)
        self.assertRegex(out, "would be (the wiki or )?inside (the wiki|it)")
        self.assertFalse((t / "new-wiki").exists())

    def test_setup_leaves_out_what_git_ignores(self):
        """A global rule may ignore one of setup's files: the others are committed."""
        (Path(self.tmp.name) / "ignore").write_text("CLAUDE.md\n")
        self.env["GIT_CONFIG_GLOBAL"] = str(Path(self.tmp.name, "gitconfig"))
        with open(self.env["GIT_CONFIG_GLOBAL"], "a") as f:
            f.write(f"[core]\n\texcludesFile = {Path(self.tmp.name, 'ignore').as_posix()}\n")
        wiki = Path(self.tmp.name, "wiki3")
        out = self.init(str(wiki), "--audience", "a tester", "--library", "user:1")
        self.assertIn("initial commit: made (git ignores CLAUDE.md", out)
        tree = subprocess.run(["git", "-C", str(wiki), "ls-tree", "-r", "--name-only", "HEAD"], env=self.env, capture_output=True,
                              text=True).stdout.split()
        self.assertIn("AGENTS.md", tree)
        self.assertNotIn("CLAUDE.md", tree)
        with open(self.env["GIT_CONFIG_GLOBAL"], "a") as f:                       # a commit that fails is a failure
            f.write("[user]\n\tname =\n")
        out = self.init(str(Path(self.tmp.name, "wiki4")), "--audience", "a tester", "--library", "user:1", code=1)
        self.assertIn("initial commit: not made", out)


class Portable(unittest.TestCase):
    def test_only_paths_in_the_home_folder_use_home(self):
        home = os.path.abspath(os.path.expanduser("~"))
        self.assertEqual(init_wiki.portable(os.path.join(home, "a b", "c")), "$HOME/a b/c")
        self.assertEqual(init_wiki.portable(home + "2"), (home + "2").replace(os.sep, "/"))
        if os.name == "nt":  # paths ignore case
            self.assertEqual(init_wiki.portable(os.path.join(home.swapcase(), "Wiki.git")), "$HOME/Wiki.git")


class RealSetup(unittest.TestCase):
    def test_the_tools_own_tests_pass_in_a_new_wiki(self):
        """The other tests use a stand-in for test_tools.py, which takes about 15 s. Also without git, at the same time."""
        folders = os.environ.get("PATH", os.defpath).split(os.pathsep)  # a run without PATH searches the default
        no_git = os.pathsep.join(p for p in folders if not shutil.which("git", path=p))
        self.assertIsNone(shutil.which("git", path=no_git or os.devnull))
        with tempfile.TemporaryDirectory() as d:
            skill = Path(__file__).resolve().parents[1]
            runs = [subprocess.Popen([sys.executable, "-I", str(skill / "scripts" / "init_wiki.py"), str(Path(d, name)), "--audience",
                                      "a tester", "--git", "none", "--library", "user:1"],
                                     env=dict(os.environ, ZOTERO_LLM_WIKI_SKILL=str(skill), **path), stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, text=True, encoding="utf-8")
                    for name, path in (("wiki", {}), ("wiki without git", {"PATH": no_git}))]
            for p, out in [(p, p.communicate()[0]) for p in runs]:
                with self.subTest(p.args[3]):
                    self.assertEqual(p.returncode, 0, out)
                    self.assertRegex(out, r"tool tests: OK \(\d{3} passed, 0 failed\)\n  strict lint: OK")


class InstallAdvice(unittest.TestCase):
    def test_the_command_is_for_this_system(self):
        with mock.patch.dict(os.environ, ZOTERO_LLM_WIKI_SKILL=os.path.join(tempfile.gettempdir(), "no-such-skill")):
            with self.assertRaisesRegex(SystemExit, "New-Item -ItemType Junction" if os.name == "nt" else "ln -s"):
                init_wiki.installed_skill()


class GitDirectory(unittest.TestCase):
    def test_the_wiki_or_a_folder_in_it_is_refused(self):
        dest = os.path.join(tempfile.gettempdir(), "no-such-wiki")
        inside = [dest, dest + os.sep, os.path.join(dest, "x.git")]
        if os.name == "nt":  # paths ignore case
            inside += [os.path.join(tempfile.gettempdir(), "NO-such-wiki"), os.path.join(tempfile.gettempdir(), "NO-such-wiki", "x.git")]
        for path in inside:
            with self.subTest(path), self.assertRaises(SystemExit):
                init_wiki.plan_git(dest, "separate:" + path)
        self.assertEqual(init_wiki.plan_git(dest, f"separate:{dest}.git"), ("separate", dest + ".git"))  # beside it

    def test_a_link_into_the_wiki_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "real").mkdir()
            link(Path(d, "real"), Path(d, "link"))
            for dest, gitdir in (("real/wiki", "link/wiki/db"), ("link/wiki", "real/wiki/db")):        # the wiki does not exist yet
                with self.subTest(dest), self.assertRaisesRegex(SystemExit, "would be the wiki or inside it"):
                    init_wiki.plan_git(str(Path(d, dest)), "separate:" + str(Path(d, gitdir)))

    @unittest.skipUnless(os.name == "nt", "drive letters are a Windows feature")
    def test_on_another_drive(self):
        self.assertEqual(init_wiki.plan_git(r"Y:\no wiki", r"separate:Z:\no-such.git"), ("separate", r"Z:\no-such.git"))

    @unittest.skipUnless(os.name == "nt", "drive letters are a Windows feature")
    def test_git_bash_path(self):
        self.assertEqual(init_wiki.plan_git(r"Y:\no wiki", "separate:/z/a b/no-such.git"), ("separate", r"z:\a b\no-such.git"))
        for path in ("/tmp/no-such.git", "/no-such.git"):  # /tmp is not C:\tmp there
            with self.subTest(path), self.assertRaisesRegex(SystemExit, "names no drive"):
                init_wiki.plan_git(r"Y:\no wiki", "separate:" + path)
        for path in (r"\\localhost\no-such-share\x.git", "//localhost/no-such-share/x.git"):
            self.assertEqual(init_wiki.plan_git(r"Y:\no wiki", "separate:" + path), ("separate", r"\\localhost\no-such-share\x.git"))


if __name__ == "__main__":
    unittest.main()
