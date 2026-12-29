"""Tests for init_wiki.py on a temporary copy of the skill (no Zotero, no network): python3 -I test_init_wiki.py"""
import os, re, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import init_wiki

TOOL_TESTS = "print('ok   one')\nprint('0 failed')\n"  # fast stand-in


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


if __name__ == "__main__":
    unittest.main()
