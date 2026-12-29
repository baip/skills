"""Tests for init_wiki.py on a temporary copy of the skill (no Zotero, no network): python3 -I test_init_wiki.py"""
import os, re, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import init_wiki

TOOL_TESTS = "import sys\nprint('ok   one')\nprint('0 failed')\nprint('warning: noise', file=sys.stderr)\n"  # fast stand-in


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
        self.env = {k: v for k, v in os.environ.items() if k not in ("PYTHONIOENCODING", "PYTHONUTF8")}
        self.env.update(ZOTERO_LLM_WIKI_SKILL=str(self.skill), GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_NOSYSTEM="1",
                        HOME=str(t), USERPROFILE=str(t))  # the home folder on macOS and Linux, and on Windows
        self.init(str(self.wiki), "--audience", "a tester", "--library", "user:1", "--git", f"separate:{self.gitdir}")

    def tearDown(self):
        self.tmp.cleanup()

    def init(self, *args):
        """Run the script with its output piped, as an agent does."""
        p = subprocess.run([sys.executable, "-I", str(self.skill / "scripts" / "init_wiki.py"), *args], env=self.env,
                           capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.wiki), *args], env=self.env, check=True, capture_output=True,
                              text=True, encoding="utf-8").stdout

    def test_create(self):
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertNotIn("i/crlf", self.git("ls-files", "--eol"))
        readme = (self.wiki / "tools" / "README.md").read_text(encoding="utf-8")
        commands = re.findall(r'`python3 (?:-I )?"([^"]+)"', readme)
        self.assertEqual(len(commands), 4)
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


class Portable(unittest.TestCase):
    def test_only_paths_in_the_home_folder_use_home(self):
        home = os.path.abspath(os.path.expanduser("~"))
        self.assertEqual(init_wiki.portable(os.path.join(home, "a b", "c")), "$HOME/a b/c")
        self.assertEqual(init_wiki.portable(home + "2"), (home + "2").replace(os.sep, "/"))
        if os.name == "nt":  # paths ignore case
            self.assertEqual(init_wiki.portable(os.path.join(home.swapcase(), "Wiki.git")), "$HOME/Wiki.git")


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

    @unittest.skipUnless(os.name == "nt", "drive letters are a Windows feature")
    def test_on_another_drive(self):
        self.assertEqual(init_wiki.plan_git(r"Y:\no wiki", r"separate:Z:\no-such.git"), ("separate", r"Z:\no-such.git"))

    @unittest.skipUnless(os.name == "nt", "drive letters are a Windows feature")
    def test_git_bash_path(self):
        self.assertEqual(init_wiki.plan_git(r"Y:\no wiki", "separate:/z/a b/no-such.git"), ("separate", r"z:\a b\no-such.git"))


if __name__ == "__main__":
    unittest.main()
