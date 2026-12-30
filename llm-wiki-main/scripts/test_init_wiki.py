"""Tests for init_wiki.py on a temporary copy of the skill (no network): python3 -I test_init_wiki.py"""
import os, re, shlex, shutil, subprocess, sys, tempfile, types, unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import init_wiki

TOOL_TESTS = b"print('ok   one')\nprint('0 failed')\n"  # fast stand-in


def orphan_worktrees():
    """Whether git makes orphan worktrees (2.42+), which --git worktree: needs: setup refuses that layout otherwise. Asked
    in a repository, as git asks for one before it reads the options."""
    if not shutil.which("git"):
        return False
    with tempfile.TemporaryDirectory() as d:
        subprocess.run(["git", "init", "-q", d], capture_output=True)
        p = subprocess.run(["git", "-C", d, "worktree", "add", "-h"], capture_output=True, text=True, encoding="utf-8",
                           errors="replace")
    return "--orphan" in p.stdout + p.stderr


ORPHAN = orphan_worktrees()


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
        self.skill, self.wiki, self.docs = t / "the skill", t / "wiki \u7535", t / "docs"
        shutil.copytree(Path(__file__).resolve().parents[1], self.skill, ignore=shutil.ignore_patterns("__pycache__"))
        (self.skill / "assets/wiki-template/tools/test_tools.py").write_bytes(TOOL_TESTS)
        self.docs.mkdir()
        config = t / "gitconfig"
        config.write_text("[user]\n\tname = t\n\temail = t@t\n[core]\n\tautocrlf = false\n")
        self.env = {k: v for k, v in os.environ.items() if k not in ("PYTHONIOENCODING", "PYTHONUTF8")
                    and not k.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))}
        self.env.update(PROJECT_LLM_WIKI_SKILL=str(self.skill), GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_NOSYSTEM="1",
                        HOME=str(t), USERPROFILE=str(t))  # the home folder on macOS and Linux, and on Windows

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

    def test_create_and_upgrade(self):
        out = self.init(str(self.wiki), "--audience", "a tester", "--raw-root", str(self.docs))
        self.assertIn(f"Created {self.wiki}", out)
        self.assertIn("initial commit: made", out)
        (self.wiki / "tools" / "relink.py").write_text("# old\n")
        self.git("commit", "-qam", "older wiki")
        self.assertIn("commit: made", self.init(str(self.wiki), "--upgrade-tools"))
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual([p.name for p in self.wiki.rglob("*") if p.is_file() and ".git" not in p.parts and b"\r" in p.read_bytes()], [])

    def make_wiki(self):
        self.init(str(self.wiki), "--audience", "a tester", "--raw-root", str(self.docs))

    def test_upgrade_finishes_one_that_stopped_before_its_commit(self):
        self.make_wiki()
        docs = self.skill / "assets/wiki-template/tools/docs.py"
        docs.write_bytes(docs.read_bytes() + b"# newer\n")
        shutil.copyfile(docs, self.wiki / "tools" / "docs.py")
        self.init(str(self.wiki), "--upgrade-tools")
        self.assertIn("tools/docs.py replaced", (self.wiki / "log.md").read_text(encoding="utf-8"))
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertIn("already current", self.init(str(self.wiki), "--upgrade-tools"))

    def upgrade_during_checks(self, edit, code=0):
        """Run --upgrade-tools with a tool test that also runs `edit`, as somebody else could while the checks run."""
        self.make_wiki()
        tests = self.skill / "assets/wiki-template/tools" / "test_tools.py"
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
        self.make_wiki()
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
        self.make_wiki()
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
        self.make_wiki()
        for tools in (self.skill / "assets/wiki-template/tools", self.wiki / "tools"):
            (tools / "test_tools.py").write_text("raise SystemExit('1 failed')\n")
        self.git("commit", "-qam", "tests")
        self.assertIn("already current", self.init(str(self.wiki), "--upgrade-tools", code=1))

    def test_upgrade_whose_commit_fails(self):
        self.make_wiki()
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
        self.make_wiki()
        (self.wiki / "tools" / "relink.py").write_text("# old\n")
        Path(self.git("rev-parse", "--absolute-git-dir").strip(), "index").write_bytes(b"broken")
        self.assertIn("git status failed", self.init(str(self.wiki), "--upgrade-tools", code=1))
        self.assertEqual((self.wiki / "tools" / "relink.py").read_text(), "# old\n")

    @unittest.skipIf(os.name == "nt", "git ignores the executable bit on Windows")
    def test_upgrade_leaves_a_change_of_mode_alone(self):
        """Only content that matches the skill's tells of an upgrade that stopped before its commit."""
        self.make_wiki()
        (self.wiki / "tools" / "relink.py").chmod(0o755)
        self.assertIn("already current", self.init(str(self.wiki), "--upgrade-tools"))
        self.assertEqual(self.git("status", "--porcelain"), " M tools/relink.py\n")
        self.assertNotIn("Tool upgrade", (self.wiki / "log.md").read_text(encoding="utf-8"))

    def test_upgrade_stops_if_the_git_directory_is_not_there(self):
        """As on another computer, where the synced pointer leads nowhere: not a wiki without git."""
        gitdir = Path(self.tmp.name, "wiki.git")
        self.init(str(self.wiki), "--audience", "a tester", "--raw-root", str(self.docs), "--git", f"separate:{gitdir}")
        (self.wiki / "tools" / "relink.py").write_text("# old\n")
        gitdir.rename(gitdir.with_name("moved.git"))
        self.assertIn("git cannot use it", self.init(str(self.wiki), "--upgrade-tools", code=1))
        self.assertEqual((self.wiki / "tools" / "relink.py").read_text(), "# old\n")
        self.assertNotIn("Tool upgrade", (self.wiki / "log.md").read_text(encoding="utf-8"))

    def test_upgrade_leaves_an_untracked_tool_alone(self):
        """A tool that the user stopped tracking is no sign of an upgrade that stopped before its commit."""
        self.make_wiki()
        self.git("rm", "-q", "--cached", "tools/relink.py")
        self.git("commit", "-qm", "untrack relink.py")
        self.assertIn("already current", self.init(str(self.wiki), "--upgrade-tools"))
        self.assertEqual(self.git("ls-files", "tools/relink.py"), "")

    def test_upgrade_finishes_one_that_added_a_tool(self):
        """A tool that no commit ever had, which an upgrade whose checks failed installed: the next upgrade commits it."""
        self.make_wiki()
        self.git("checkout", "-q", "--orphan", "fresh")                          # a history without relink.py
        self.git("rm", "-q", "--cached", "tools/relink.py")
        (self.wiki / "tools" / "relink.py").unlink()
        self.git("commit", "-qm", "older wiki")
        tests = self.skill / "assets/wiki-template/tools/test_tools.py"
        tests.write_text("raise SystemExit('1 failed')\n")
        self.assertIn("Checks failed", self.init(str(self.wiki), "--upgrade-tools", code=1))
        tests.write_bytes(TOOL_TESTS)
        self.assertIn("commit: made", self.init(str(self.wiki), "--upgrade-tools"))
        self.assertEqual((self.git("ls-files", "tools/relink.py"), self.git("status", "--porcelain")), ("tools/relink.py\n", ""))

    def test_upgrade_finishes_one_that_brought_a_tool_back(self):
        """A tool that a commit removed, which an upgrade whose checks failed installed again: it is removed again, so
        that the next upgrade adds and commits it."""
        self.make_wiki()
        self.git("rm", "-q", "tools/relink.py")
        self.git("commit", "-qm", "without relink.py")
        tests = self.skill / "assets/wiki-template/tools/test_tools.py"
        tests.write_text("raise SystemExit('1 failed')\n")
        self.assertIn("removed again", self.init(str(self.wiki), "--upgrade-tools", code=1))
        self.assertFalse((self.wiki / "tools" / "relink.py").exists())
        tests.write_bytes(TOOL_TESTS)
        self.assertIn("commit: made", self.init(str(self.wiki), "--upgrade-tools"))
        self.assertEqual((self.git("ls-files", "tools/relink.py"), self.git("status", "--porcelain")), ("tools/relink.py\n", ""))

    def test_upgrade_leaves_tools_that_were_never_tracked(self):
        """A wiki whose tools nobody committed: current tools are no sign of an upgrade that stopped before its commit."""
        self.make_wiki()
        self.git("checkout", "-q", "--orphan", "fresh")                          # tools that no commit has had
        self.git("rm", "-rq", "--cached", "tools")
        self.git("commit", "-qm", "only the pages")
        self.assertIn("already current", self.init(str(self.wiki), "--upgrade-tools"))
        self.assertEqual(self.git("ls-files", "tools"), "")
        self.assertNotIn("Tool upgrade", (self.wiki / "log.md").read_text(encoding="utf-8"))

    def test_upgrade_stops_if_git_skips_the_wikis_own_git_directory(self):
        """An empty .git, which git passes over for a repository around the wiki: that repository is not the wiki's."""
        self.make_wiki()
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
        self.make_wiki()
        real = subprocess.run

        def run(cmd, **k):
            if cmd[:2] == ["git", "rev-parse"]:
                return subprocess.CompletedProcess(cmd, 128, b"", b"fatal: broken")
            return real(cmd, **k)
        with mock.patch.object(init_wiki.subprocess, "run", run), self.assertRaisesRegex(SystemExit, "fatal: broken"):
            init_wiki.interrupted(str(self.wiki), "tools/relink.py", b"x")

    def test_upgrade_stops_in_a_copy_whose_git_directory_is_another_folder(self):
        """A copy of a wiki with a separate git directory: its pointer leads to the original's history and work tree."""
        gitdir = Path(self.tmp.name, "wiki.git")
        self.init(str(self.wiki), "--audience", "a tester", "--raw-root", str(self.docs), "--git", f"separate:{gitdir}")
        copy = Path(self.tmp.name, "copy")
        shutil.copytree(self.wiki, copy)
        (copy / "tools" / "relink.py").write_text("# old\n")
        (self.wiki / "tools" / "review.py").write_text("# private\n")
        out = self.init(str(copy), "--upgrade-tools", code=1)
        self.assertIn("belongs to another folder", out)
        self.assertEqual(((copy / "tools" / "relink.py").read_text(), self.git("status", "--porcelain")), ("# old\n", " M tools/review.py\n"))

    @unittest.skipIf(os.name == "nt", "a link needs special rights on Windows")
    def test_upgrade_stops_at_a_tool_that_is_a_link(self):
        self.make_wiki()
        other = Path(self.tmp.name, "other.py")
        other.write_text("# somebody's\n")
        (self.wiki / "tools" / "relink.py").unlink()
        os.symlink(other, self.wiki / "tools" / "relink.py")
        self.assertIn("is a link", self.init(str(self.wiki), "--upgrade-tools", code=1))
        self.assertEqual(other.read_text(), "# somebody's\n")

    def test_setup_commits_only_its_own_files(self):
        """Not one that another program, such as a sync client, put in the new wiki meanwhile."""
        tests = self.skill / "assets/wiki-template/tools/test_tools.py"
        tests.write_bytes(b"open('mine.txt', 'w').write('mine')\n" + TOOL_TESTS)
        self.assertIn("initial commit: made", self.init(str(self.wiki), "--audience", "a tester", "--raw-root", str(self.docs)))
        self.assertEqual(self.git("status", "--porcelain"), "?? mine.txt\n")

    def failed_setup(self, wiki, git, name="notes.md", act=None):
        """Run create() with a setup that fails at its last step, after somebody else put a file in the new wiki (or did
        `act`). Returns the message."""
        def fail(*a):
            act(wiki) if act else (wiki / name).write_text("mine")
            raise RuntimeError("test")
        args = types.SimpleNamespace(dest=str(wiki), git=git, audience="x", date=None, next=None, trailer=[], raw_root=str(self.docs))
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
        out = self.init(str(t / "new-wiki"), "--audience", "x", "--raw-root", str(self.docs),
                        "--git", f"separate:{t / 'NEW-WIKI' / 'data.git'}", code=1)
        self.assertIn("would be inside the wiki", out)
        self.assertFalse((t / "new-wiki").exists())

    def test_setup_leaves_out_what_git_ignores(self):
        """A global rule may ignore one of setup's files: the others are committed."""
        (Path(self.tmp.name) / "ignore").write_text("CLAUDE.md\n")
        self.env["GIT_CONFIG_GLOBAL"] = str(Path(self.tmp.name, "gitconfig"))
        with open(self.env["GIT_CONFIG_GLOBAL"], "a") as f:
            f.write(f"[core]\n\texcludesFile = {Path(self.tmp.name, 'ignore').as_posix()}\n")
        wiki = Path(self.tmp.name, "wiki3")
        out = self.init(str(wiki), "--audience", "a tester", "--raw-root", str(self.docs))
        self.assertIn("initial commit: made (git ignores CLAUDE.md", out)
        tree = subprocess.run(["git", "-C", str(wiki), "ls-tree", "-r", "--name-only", "HEAD"], env=self.env, capture_output=True,
                              text=True).stdout.split()
        self.assertIn("AGENTS.md", tree)
        self.assertNotIn("CLAUDE.md", tree)
        with open(self.env["GIT_CONFIG_GLOBAL"], "a") as f:                       # a commit that fails is a failure
            f.write("[user]\n\tname =\n")
        out = self.init(str(Path(self.tmp.name, "wiki4")), "--audience", "a tester", "--raw-root", str(self.docs), code=1)
        self.assertIn("initial commit: not made", out)

    @unittest.skipUnless(ORPHAN, "this git makes no orphan worktrees")
    def test_a_failed_setup_in_a_worktree(self):
        t = Path(self.tmp.name)
        repo, wiki = t / "repo", t / "linked"
        subprocess.run(["git", "init", "-q", str(repo)], env=self.env, check=True)
        lost = t / "lost"                                  # a worktree on a drive that is not there now
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "--orphan", "-b", "lost", str(lost)], env=self.env, check=True)
        lost.rename(t / "elsewhere")
        worktrees = lambda: sorted(p.name for p in (repo / ".git" / "worktrees").iterdir())
        (t / "linked2").mkdir()
        said = self.failed_setup(t / "linked2", f"worktree:{repo}", name="log.md")      # nobody else's file: this one is setup's
        self.assertEqual((os.listdir(t / "linked2"), worktrees(), said[-12:]), ([], ["lost"], "was removed."))
        for name in ("notes.md", "ignored.md"):                                         # git would delete the second one
            with self.subTest(name):
                (repo / ".git" / "info" / "exclude").write_text("ignored.md\n")
                said = self.failed_setup(wiki, f"worktree:{repo}", name=name)
                self.assertEqual((sorted(p.name for p in wiki.iterdir()), worktrees()), ([".git", name], ["linked", "lost"]))
                self.assertIn(f"except the worktree {wiki} (in it: .git, {name}). Look", said)
                subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(wiki)], env=self.env, check=True)

    @unittest.skipUnless(ORPHAN, "this git makes no orphan worktrees")
    def test_a_worktree_that_git_does_not_add(self):
        """Somebody else was faster: the branch and the folder are theirs."""
        repo, wiki, real, ran = Path(self.tmp.name, "repo"), Path(self.tmp.name, "taken"), init_wiki.run, []
        subprocess.run(["git", "init", "-q", str(repo)], env=self.env, check=True)

        def run(cmd, cwd):
            ran.append(cmd[3:5])
            if cmd[3:5] != ["worktree", "add"] or "-h" in cmd:
                return real(cmd, cwd)
            wiki.mkdir()
            (wiki / "notes.md").write_text("mine")
            return 128, "fatal"
        args = types.SimpleNamespace(dest=str(wiki), git=f"worktree:{repo}", audience="x", date=None, raw_root=str(self.docs))
        with mock.patch.dict(os.environ, self.env), mock.patch.object(init_wiki, "run", run), \
                mock.patch.object(init_wiki, "installed_skill", lambda: "skill"), self.assertRaisesRegex(SystemExit, "worktree add failed"):
            init_wiki.create(args)
        self.assertEqual((ran[-1], os.listdir(wiki)), (["worktree", "add"], ["notes.md"]))

    def test_generated_commands(self):
        gitdir, repo, linked = (self.docs.parent / name for name in ("git dirs/wiki.git", "a repo", "linked"))
        subprocess.run(["git", "init", "-q", str(repo)], env=self.env, check=True)
        self.init(str(self.wiki), "--audience", "a tester", "--raw-root", str(self.docs), "--git", f"separate:{gitdir}")
        if ORPHAN:
            self.init(str(linked), "--audience", "a tester", "--raw-root", str(self.docs), "--git", f"worktree:{repo}")
        readme = (self.wiki / "tools" / "README.md").read_text(encoding="utf-8")
        commands = re.findall(r'`python3 (?:-I )?"([^"]+)"', readme)
        self.assertEqual(len(commands), 4)
        for path in commands:
            self.assertTrue(path.startswith("$HOME/the skill/"), path)
            self.assertTrue(os.path.isfile(path.replace("$HOME", str(self.docs.parent))), path)
        self.assertIn('git --git-dir "$HOME/git dirs/wiki.git"', readme)
        if ORPHAN:
            self.assertIn('git -C "$HOME/a repo" worktree', (linked / "tools" / "README.md").read_text(encoding="utf-8"))
        self.assertIn('"~/docs"', (self.wiki / "tools" / "config.json").read_text(encoding="utf-8"))
        for wiki in (self.wiki, linked) if ORPHAN else (self.wiki,):  # the notes do not name the user's home folder
            for name in ("AGENTS.md", "log.md", "tools/README.md", "tools/config.json"):
                self.assertNotIn(self.docs.parent.name, (wiki / name).read_text(encoding="utf-8"), name)

    def test_a_wiki_in_the_raw_root_is_refused(self):
        link(self.docs, self.docs.parent / "link")
        places = [self.docs / "wiki", self.docs.parent / "link" / "wiki"]
        if os.name == "nt":
            places += ["\\\\?\\" + str(self.docs / "wiki")]
        if os.path.exists(self.docs.parent / "DOCS"):                 # a volume that ignores case: Windows, macOS by default
            places += [self.docs.parent / "DOCS" / "wiki"]
        for wiki in places:
            with self.subTest(wiki):
                self.assertIn("inside the raw root", self.init(str(wiki), "--audience", "x", "--raw-root", str(self.docs), code=1))
        self.assertEqual(os.listdir(self.docs), [])

    def test_git_data_in_the_raw_root_is_refused(self):
        link(self.docs, self.docs.parent / "link")
        for git in (f"separate:{self.docs / 'a/x.git'}", f"separate:{self.docs.parent / 'link/x.git'}") + \
                ((f"separate:{self.docs.parent / 'DOCS/x.git'}",) if os.path.exists(self.docs.parent / "DOCS") else ()):
            with self.subTest(git):
                self.assertIn("inside the raw root", self.init(str(self.wiki), "--audience", "x", "--raw-root", str(self.docs), "--git", git, code=1))
        self.assertEqual(os.listdir(self.docs), [])
        subprocess.run(["git", "init", "-q", str(self.docs / "repo")], env=self.env, check=True)
        self.assertIn("inside the raw root", self.init(str(self.wiki), "--audience", "x", "--raw-root", str(self.docs), "--git",
                                                       f"worktree:{self.docs / 'repo'}", code=1))
        self.assertFalse(self.wiki.exists())


class RealSetup(unittest.TestCase):
    def test_the_tools_own_tests_pass_in_a_new_wiki(self):
        """The other tests use a stand-in for test_tools.py, which takes about 15 s. Also without git, at the same time."""
        folders = os.environ.get("PATH", os.defpath).split(os.pathsep)  # a run without PATH searches the default
        no_git = os.pathsep.join(p for p in folders if not shutil.which("git", path=p))
        self.assertIsNone(shutil.which("git", path=no_git or os.devnull))
        with tempfile.TemporaryDirectory() as d:
            skill = Path(__file__).resolve().parents[1]
            Path(d, "docs").mkdir()
            runs = [subprocess.Popen([sys.executable, "-I", str(skill / "scripts" / "init_wiki.py"), str(Path(d, name)), "--audience",
                                      "a tester", "--git", "none", "--raw-root", str(Path(d, "docs"))],
                                     env=dict(os.environ, PROJECT_LLM_WIKI_SKILL=str(skill), **path), stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, text=True, encoding="utf-8")
                    for name, path in (("wiki", {}), ("wiki without git", {"PATH": no_git}))]
            for p, out in [(p, p.communicate()[0]) for p in runs]:
                with self.subTest(p.args[3]):
                    self.assertEqual(p.returncode, 0, out)
                    self.assertRegex(out, r"tool tests: OK \(\d{3} passed, 0 failed\)\n  strict lint: OK")


class InstallAdvice(unittest.TestCase):
    def test_the_command_is_for_this_system(self):
        with mock.patch.dict(os.environ, PROJECT_LLM_WIKI_SKILL=os.path.join(tempfile.gettempdir(), "no-such-skill")):
            with self.assertRaisesRegex(SystemExit, "New-Item -ItemType Junction" if os.name == "nt" else "ln -s"):
                init_wiki.installed_skill()


class Paths(unittest.TestCase):
    def test_inside(self):
        root = os.path.abspath(os.sep)
        a, ab = os.path.join(root, "a"), os.path.join(root, "a", "b")
        for path, folder, want in ((a, a, True), (ab, a, True), (a, ab, False), (a + "b", a, False), (a, root, True)):
            with self.subTest((path, folder)):
                self.assertEqual(init_wiki.inside(path, folder), want)
        if os.name == "nt":
            for path, folder, want in ((r"C:\wiki", r"Y:\docs", False), (r"C:\wiki", "Y:\\", False), (r"y:\wiki", "Y:\\", True),
                                       (r"C:\wiki", r"\\server\share\docs", False), (r"\\server\share\wiki", "\\\\server\\share\\", True)):
                with self.subTest((path, folder)):
                    self.assertEqual(init_wiki.inside(path, folder), want)

    def plan(self, mode, dest=os.path.abspath(os.path.join(os.sep, "no wiki"))):
        """plan_git without git: every repository exists, and has no branch yet."""
        with mock.patch.object(init_wiki.shutil, "which", return_value="git"), \
                mock.patch.object(init_wiki, "run", lambda cmd, cwd: (1 if "--verify" in cmd else 0, "--orphan")):
            return init_wiki.plan_git(dest, mode, os.path.join(tempfile.gettempdir(), "no-such-raw-root"))

    def test_git_directory(self):
        dest = os.path.join(tempfile.gettempdir(), "no-such-wiki")
        for path in (dest, dest + os.sep, os.path.join(dest, "x.git")):
            with self.subTest(path), self.assertRaisesRegex(SystemExit, "inside the wiki"):
                self.plan("separate:" + path, dest)
        with tempfile.TemporaryDirectory() as d:
            Path(d, "real").mkdir()
            link(Path(d, "real"), Path(d, "link"))
            for wiki, gitdir in (("real/wiki", "link/wiki/db"), ("link/wiki", "real/wiki/db")):        # the wiki does not exist yet
                with self.subTest(wiki), self.assertRaisesRegex(SystemExit, "inside the wiki"):
                    self.plan("separate:" + str(Path(d, gitdir)), str(Path(d, wiki)))
        self.assertEqual(self.plan(f"separate:{dest}.git", dest), ("separate", dest + ".git"))  # beside it
        if os.name == "nt":
            for path, want in ((r"Y:\no-such.git", r"Y:\no-such.git"), ("/y/a b/no-such.git", r"y:\a b\no-such.git"),
                               ("//localhost/no-such-share/x.git", r"\\localhost\no-such-share\x.git")):
                with self.subTest(path):
                    self.assertEqual(self.plan("separate:" + path, dest), ("separate", want))

    def test_worktree(self):
        repo = os.path.abspath(os.path.join(os.sep, "a b", "repo"))
        cases = [(repo, repo, "no wiki"), (repo + ":main", repo, "main")]
        if os.name == "nt":
            cases += [("C:/x/repo", r"C:\x\repo", "no wiki"), ("C:/x/repo:a/b", r"C:\x\repo", "a/b"), ("/c/x/repo:b", r"c:\x\repo", "b"),
                      (r"\\server\share\repo:b", r"\\server\share\repo", "b"), ("r:b", os.path.abspath("r"), "b")]
        for text, path, branch in cases:
            with self.subTest(text):
                self.assertEqual(self.plan("worktree:" + text), ("worktree", (path, branch)))

    @unittest.skipUnless(os.name == "nt", "drive letters are a Windows feature")
    def test_git_bash_path_without_a_drive(self):
        for mode in ("separate:/tmp/x.git", "worktree:/tmp/x:b"):
            with self.subTest(mode), self.assertRaisesRegex(SystemExit, "names no drive"):
                self.plan(mode)


if __name__ == "__main__":
    unittest.main()
