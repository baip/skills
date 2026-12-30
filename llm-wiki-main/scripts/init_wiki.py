#!/usr/bin/env python3
"""Create an LLM wiki over the user's own project documents from this skill's template, or upgrade the tools of an
existing one.

New wiki:
  python3 init_wiki.py DEST --audience "TEXT" --raw-root PATH [--git inside|separate[:PATH]|worktree:REPO[:BRANCH]|none]
                       [--next "TEXT"] [--date YYYY-MM-DD] [--trailer "LINE" ...]

  - DEST must not exist yet, or be an empty directory.
  - --audience is one sentence describing the reader, used in the schema's writing-style rule
    (e.g. "a chemical engineering professor who writes NSF and DOE proposals on molecular simulation").
  - --raw-root is the folder that holds the documents (proposals, reports, presentations). The wiki reads it and
    never writes there. It is stored in tools/config.json, with ~ kept so the wiki moves between machines.
  - --next is free text for the `next:` line of the first log entry (default: ask the user what to ingest first).
  - --git: inside (a normal .git folder, the default), separate[:PATH] (the git directory outside the wiki, for wikis
    in Google Drive, Dropbox, OneDrive or iCloud, which corrupt .git folders; PATH defaults to
    ~/.local/share/llm-wiki-main/<folder name>.git), worktree:REPO[:BRANCH] (DEST becomes a linked worktree of the
    existing repository REPO, on a new branch with no history, named BRANCH or after DEST; the git data stays in REPO,
    which also suits synced folders), or none.
  - --trailer adds a line to the end of the commit message (repeatable), e.g. the attribution line your host asks
    for ("Co-Authored-By: ..."), so the commit never needs amending. It applies to --upgrade-tools too.
  Everything is checked before anything is written; if setup still fails, what it created is removed (not a
  folder in which somebody else put a file).

Upgrade the tools of an existing wiki (pages and AGENTS.md are never touched):
  python3 init_wiki.py --upgrade-tools DEST

  Replaces the Python tools, runs the checks, appends a `fix` entry to log.md and, in a git repository, commits the
  changed tools and log.md (only if log.md had no uncommitted edits). It also finishes an upgrade that stopped before its
  log entry, for example because a check failed (such an upgrade removes again the tools that it added, so that the next
  one adds them), and stops if a tool has staged changes. If only the commit fails, it prints the commands to make it by
  hand. Outside git, the previous tools are copied to a temp folder first. It
  prints the template's tools/README.md rows for the tools that changed, to compare by hand.

The skill must be installed (~/.claude/skills/llm-wiki-main, a link to it, or the folder named by
$PROJECT_LLM_WIKI_SKILL), and this script must run from there: the wiki's rule is that tools are changed in the
installed skill and reach the wiki only through --upgrade-tools, and its linter compares tools/ with that copy.

Both modes run the bundled tool tests and the linter in DEST (strict for a new wiki; errors only for an upgrade,
so that open review items from unrelated work do not block it). Only the Python standard library is used.
Nothing is written to the raw root.
"""
import argparse
import contextlib
import datetime
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
if os.name == "nt":  # a piped Windows console defaults to the ANSI code page, which cannot print every path
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="backslashreplace")
HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE = os.path.join(os.path.dirname(HERE), "assets", "wiki-template")
TOOLS = ["docs.py", "wikimeta.py", "wikilint.py", "review.py", "catalog.py", "relink.py", "search.py", "split.py", "test_tools.py"]
DIRS = ["sources", "projects", "concepts", "entities", "topics", "analyses", os.path.join("analyses", "assets")]
FILLED = ["AGENTS.md", "index.md", "log.md", os.path.join("tools", "README.md")]
ENV = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
DEFAULT_INSTALL = os.path.join("~", ".claude", "skills", "llm-wiki-main")


def portable(path):
    """`path` for the generated notes: $HOME for the home folder, and forward slashes. In double quotes it works in sh,
    Git Bash and PowerShell (~ does not expand in quotes), and the notes do not name the user."""
    path, home = os.path.abspath(path), os.path.join(os.path.abspath(os.path.expanduser("~")), "")
    if os.path.normcase(path).startswith(os.path.normcase(home)):
        path = os.path.join("$HOME", path[len(home):])
    return path.replace(os.sep, "/")


def installed_skill():
    """The installed skill folder, or exit with install advice if this script is not running from it."""
    here = os.path.dirname(HERE)
    want = os.path.expanduser(os.environ.get("PROJECT_LLM_WIKI_SKILL") or DEFAULT_INSTALL)
    if not os.path.isdir(want) or real(want) != real(here):
        link = f'ln -s "{here}" {DEFAULT_INSTALL}'
        if os.name == "nt":  # a junction needs no administrator rights
            link = f'New-Item -ItemType Junction -Path "{os.path.expanduser(DEFAULT_INSTALL)}" -Target "{here}"'
        sys.exit(f"This skill must be installed before it creates or upgrades a wiki, because the wiki's tools are\n"
                 f"maintained in the installed skill. Expected it at {want}, but this script runs from {here}.\n"
                 f"Install it there (e.g. {link}, or copy the folder), or set\n"
                 f"PROJECT_LLM_WIKI_SKILL to the folder where it is installed, then run the installed copy.")
    return portable(want)


def raw_root_arg(value):
    """(text for config.json and the schema, absolute path) of --raw-root, or exit. ~ is kept in the stored form."""
    path = os.path.realpath(os.path.expanduser(value))
    if not os.path.isdir(path):
        sys.exit(f"--raw-root {value} is not a folder (is the cloud drive mounted?).")
    home = os.path.expanduser("~")
    shown = value if value.startswith("~") else ("~" + os.path.abspath(value)[len(home):]
                                                  if os.path.abspath(value).startswith(home + os.sep) else os.path.abspath(value))
    return shown.replace(os.sep, "/"), path


def run(cmd, cwd):
    """(exit code, output). Standard error is included only when the command fails: git warns there on success."""
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=ENV)
    return p.returncode, (p.stdout + (p.stderr if p.returncode else "")).strip()


def check(dest, strict=True):
    """Run the tool tests and the linter (strict by default); return a list of (label, ok, summary)."""
    out = []
    code, text = run([sys.executable, "-I", "-B", os.path.join("tools", "test_tools.py")], dest)
    n_ok = sum(1 for l in text.splitlines() if l.startswith("ok "))
    out.append(("tool tests", code == 0, f"{n_ok} passed, {text.splitlines()[-1] if text else 'no output'}"))
    code, text = run([sys.executable, "-I", "-B", os.path.join("tools", "wikilint.py")] + (["--strict"] if strict else []), dest)
    out.append(("strict lint" if strict else "lint (errors only)", code == 0, text.splitlines()[0] if text else "no output"))
    return out


def real(path):
    r"""The real path, through links also where only a folder above it exists, without the \\?\ that Windows paths may have."""
    path = os.path.realpath(path)
    if os.name == "nt" and path.startswith("\\\\?\\"):
        path = "\\\\" + path[8:] if path[4:8].upper() == "UNC\\" else path[4:]
    return path


def inside(path, folder):
    """Whether `path` is `folder` or in it, also on two Windows drives, where os.path.commonpath fails. Elsewhere also
    when `path` or the nearest folder above it that exists is `folder` itself under another spelling: RAW/wiki is in raw
    on a volume that ignores case (macOS by default), where os.path.normcase changes nothing."""
    if os.path.normcase(os.path.join(real(path), "")).startswith(os.path.normcase(os.path.join(real(folder), ""))):
        return True
    if os.name == "nt":  # normcase ignores case there, and a path to an absent share could take long to stat
        return False
    try:
        target = os.stat(folder)
    except OSError:
        return False
    path = real(path)
    while True:
        try:
            if os.path.samestat(os.stat(path), target):
                return True
        except OSError:
            pass
        if os.path.dirname(path) == path:
            return False
        path = os.path.dirname(path)


def git_bash_path(path, option):
    """The path in `--git option:path`. Git Bash turns /c/x into C:/x, but not after a colon. Its /tmp is not C:\\tmp, so a
    path without a drive is refused there; //server/share is a full path."""
    if os.name == "nt":
        path = re.sub(r"^/([A-Za-z])(?=/)", r"\1:", path)
        if re.match(r"/(?!/)", path):
            sys.exit(f"--git {option}:{path} names no drive; give a full path such as {option}:C:/Users/me/wiki.git.")
    return path


def plan_git(dest, mode, raw):
    """Validate the git choice before anything is written. Returns (kind, gitdir or None)."""
    def check_outside_raw(gitdir):
        if inside(gitdir, raw):
            sys.exit(f"The git directory {gitdir} is or would be inside the raw root {raw}, which the wiki never writes to; choose one outside it.")
    if mode in ("none", "inside"):
        if mode == "inside" and shutil.which("git") is None:
            sys.exit("git is not installed; install it or pass --git none.")
        return mode, None
    if mode == "separate" or mode.startswith("separate:"):
        if shutil.which("git") is None:
            sys.exit("git is not installed; install it or pass --git none.")
        path = git_bash_path(mode.split(":", 1)[1], "separate") if ":" in mode else os.path.join(
            "~", ".local", "share", "llm-wiki-main", os.path.basename(dest.rstrip(os.sep)) + ".git")
        gitdir = os.path.abspath(os.path.expanduser(path))
        if os.path.exists(gitdir) and os.listdir(gitdir):
            sys.exit(f"{gitdir} exists and is not empty; choose a new path for the git directory.")
        if inside(gitdir, dest):
            sys.exit(f"The git directory {gitdir} would be inside the wiki; choose a path outside it.")
        check_outside_raw(gitdir)
        return "separate", gitdir
    if mode.startswith("worktree:"):
        if shutil.which("git") is None:
            sys.exit("git is not installed; install it or pass --git none.")
        rest = git_bash_path(mode[len("worktree:"):], "worktree")
        drive = rest[:2] if re.match(r"[A-Za-z]:[\\/]", rest) else ""  # its colon does not start the branch
        repo, _, branch = rest[len(drive):].partition(":")
        repo = os.path.abspath(os.path.expanduser(drive + repo))
        branch = branch or os.path.basename(dest.rstrip(os.sep))
        code, top = run(["git", "-C", repo, "rev-parse", "--git-common-dir"], repo if os.path.isdir(repo) else ".")
        if code:
            sys.exit(f"{repo} is not a git repository: {top}")
        check_outside_raw(os.path.join(repo, top))
        if run(["git", "-C", repo, "rev-parse", "--verify", "--quiet", "refs/heads/" + branch], repo)[0] == 0:
            sys.exit(f"Branch {branch} already exists in {repo}; choose another with worktree:{repo}:<branch>.")
        if run(["git", "check-ref-format", "--branch", branch], repo)[0]:
            sys.exit(f"{branch!r} is not a valid branch name.")
        if run(["git", "-C", repo, "worktree", "add", "-h"], repo)[1].find("--orphan") < 0:
            sys.exit("This git is too old for orphan worktrees (git 2.42+ needed); upgrade git or use --git separate.")
        return "worktree", (repo, branch)
    sys.exit("--git must be inside, separate, separate:PATH, worktree:REPO[:BRANCH] or none")


def git_setup(dest, kind, gitdir):
    """Initialise revision history. Returns (description for the schema, details for tools/README.md)."""
    if kind == "none":
        return ("no revision history yet; propose setting up git before the first large ingest",
                "- Not set up yet. `git init` here, or `git init --separate-git-dir <path outside cloud sync>` if this folder\n"
                "  is synced by Google Drive, Dropbox, OneDrive or iCloud.")
    if kind == "inside":
        code, text = run(["git", "init", "-q"], dest)
        if code:
            raise RuntimeError(f"git init failed: {text}")
        return ("git repository in this folder", "- A normal git repository (`.git/` in this folder).")
    os.makedirs(os.path.dirname(gitdir), exist_ok=True)
    code, text = run(["git", "init", "-q", "--separate-git-dir", gitdir], dest)
    if code:
        raise RuntimeError(f"git init failed: {text}")
    run(["git", "config", "core.worktree", dest], dest)
    gitdir = portable(gitdir)
    return (f"git directory `{gitdir}`, outside this folder, which is its work tree",
            f"- The git directory is `{gitdir}` (`git init --separate-git-dir`); this folder's `.git` is a one-line\n"
            f"  pointer file to it, so cloud sync copies only the pointer, never the object store. `core.worktree`\n"
            f"  points back here, so `git --git-dir \"{gitdir}\" …` works from anywhere. If this folder moves, run\n"
            f"  `git --git-dir \"{gitdir}\" config core.worktree <new path>`.\n"
            f"- On another machine the synced pointer leads nowhere, so git fails in this folder there. Do not replace the\n"
            f"  pointer on that machine: the sync service would copy the replacement back and break this machine's link.\n"
            f"  Edit there without git and commit from this machine (the edits then show up as pre-existing changes,\n"
            f"  AGENTS.md §2.10), or work in a clone outside the synced folder that never touches it. Never let the sync\n"
            f"  service create a real `.git/`.")


def worktree_setup(dest, repo, branch):
    """Make DEST a linked worktree of REPO on a new orphan BRANCH (before any file is written into DEST)."""
    code, text = run(["git", "-C", repo, "worktree", "add", "-q", "--orphan", "-b", branch, dest], repo)
    if code:
        sys.exit(f"git worktree add failed, so nothing was created: {text}")
    repo = portable(repo)
    return (f"branch `{branch}` of the repository `{repo}`, checked out here as a linked worktree",
            f"- This folder is a linked worktree of `{repo}` on branch `{branch}` (`git worktree add --orphan`). Its\n"
            f"  `.git` is a one-line pointer file; the object store stays in `{repo}`, outside any synced folder, and the\n"
            f"  other branches there are other wikis or tools, unrelated to this one.\n"
            f"- If this folder moves, run `git -C \"{repo}\" worktree repair <new path>`. On another machine the synced\n"
            f"  pointer leads nowhere: edit there without git and commit from this machine, or clone the branch outside\n"
            f"  the synced folder. Never let a sync service create a real `.git/` here.\n"
            f"- `git -C \"{repo}\" worktree list` shows every wiki that shares the repository.")


def create(a):
    skill_dir = installed_skill()
    dest = os.path.abspath(os.path.expanduser(a.dest))
    existed = os.path.exists(dest)
    if existed and (not os.path.isdir(dest) or os.listdir(dest)):
        sys.exit(f"{dest} exists and is not empty. Use --upgrade-tools to refresh the tools of an existing wiki.")
    raw_shown, raw_path = raw_root_arg(a.raw_root)
    if inside(dest, raw_path):
        sys.exit(f"The wiki {dest} would be inside the raw root {raw_path}, which the wiki never writes to; choose a folder outside it.")
    kind, gitdir = plan_git(dest, a.git, raw_path)
    audience = a.audience.strip().rstrip(".") + "."
    date = a.date or datetime.date.today().isoformat()
    made, was_there = [], False

    def new(path):
        """`path`, noted for the rollback, which removes only what this run created. Somebody may have used it since."""
        if os.path.lexists(path) and not (os.path.isdir(path) and not os.listdir(path)):
            raise FileExistsError(f"{path} was created by another program")
        made.append(path)
        return path

    def rename(src, dst):
        os.replace(src, new(dst))
        made.remove(src)  # a file of that name now is somebody else's
    if kind == "worktree":  # if it fails, git leaves nothing behind
        git_location, git_details = worktree_setup(dest, *gitdir)
    try:
        os.makedirs(dest, exist_ok=existed or kind == "worktree")
        if kind == "separate" and inside(gitdir, dest):  # now that the wiki exists, also under another spelling of it
            raise RuntimeError(f"the git directory {gitdir} would be inside the wiki; choose a path outside it")
        shutil.copytree(TEMPLATE, dest, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"),
                        copy_function=lambda src, dst: shutil.copyfile(src, new(dst)))  # fresh modes from the umask
        rename(os.path.join(dest, "gitignore"), os.path.join(dest, ".gitignore"))  # shipped without the dot
        rename(os.path.join(dest, "gitattributes"), os.path.join(dest, ".gitattributes"))
        with open(new(os.path.join(dest, "tools", "config.json")), "w", encoding="utf-8", newline="\n") as f:
            json.dump({"raw_root": raw_shown}, f, indent=2)
            f.write("\n")
        for d in DIRS:
            os.makedirs(os.path.join(dest, d), exist_ok=True)
        if kind in ("inside", "separate"):
            new(os.path.join(dest, ".git"))
        if kind == "separate":
            was_there = os.path.isdir(gitdir)  # and empty, as plan_git checked
            new(gitdir)
        if kind != "worktree":
            git_location, git_details = git_setup(dest, kind, gitdir)
        env = f"{platform.system()} {platform.release()}, Python {platform.python_version()}"
        values = {"{{RAW_ROOT}}": raw_shown, "{{AUDIENCE}}": audience, "{{DATE}}": date, "{{GIT_LOCATION}}": git_location,
                  "{{GIT_DETAILS}}": git_details, "{{ENVIRONMENT}}": env, "{{SKILL_DIR}}": skill_dir,
                  "{{NEXT}}": a.next or "ask the user which documents to ingest first (a project folder or a few files), and ingest one in guided mode (AGENTS.md §8.2)."}
        for rel in FILLED:
            p = os.path.join(dest, rel)
            text = open(p, encoding="utf-8").read()
            for k, v in values.items():
                text = text.replace(k, v)
            left = sorted(set(re.findall(r"\{\{[A-Z_]+\}\}", text)))
            if left:
                raise RuntimeError(f"unfilled placeholders in {rel}: {left}")
            open(p, "w", encoding="utf-8", newline="\n").write(text)
    except Exception as e:  # leave nothing half-built behind, and nothing of anybody else's removed
        for p in made:
            if p not in (gitdir, os.path.join(dest, ".git")) or not os.path.isdir(p):
                with contextlib.suppress(OSError):  # a folder now at the name of a file is somebody else's, and stays
                    os.remove(p)
            elif p == gitdir and was_there:  # an empty folder that was there before: only what git put in it goes
                for name in os.listdir(p):
                    shutil.rmtree(os.path.join(p, name), ignore_errors=True)
                    with contextlib.suppress(OSError):
                        os.remove(os.path.join(p, name))
            else:  # what git init made
                shutil.rmtree(p, ignore_errors=True)
        for d in sorted([*DIRS, "tools"], reverse=True) + [""] * (not existed) if made or not existed else ():
            with contextlib.suppress(OSError):  # it is not empty, or was not there yet
                os.rmdir(os.path.join(dest, d))
        # Only an empty worktree: git also deletes files in it that are ignored. The branch has no commit yet.
        if kind == "worktree" and os.path.isdir(dest) and os.listdir(dest) == [".git"]:
            run(["git", "-C", gitdir[0], "worktree", "remove", dest], gitdir[0])
            if existed:
                os.makedirs(dest, exist_ok=True)  # git removed it with the worktree
        left = [p for p in made if os.path.lexists(p) and not inside(p, dest) and not (p == gitdir and was_there)]
        if (made or kind == "worktree") and os.path.isdir(dest) and (os.listdir(dest) or not existed):
            left.append(f"{'the worktree ' if kind == 'worktree' else ''}{dest} (in it: {', '.join(sorted(os.listdir(dest))) or 'nothing'})")
        sys.exit(f"Setup failed: {e}. What it had created was removed" + (
            f", except {' and '.join(left)}. Look at what is there, and remove it by hand if nobody needs it." if left else "."))

    results = check(dest)
    print(f"Created {dest}")
    print(f"  raw root {raw_shown} (read only); revision history: {git_location}")
    for label, ok, line in results:
        print(f"  {label}: {'OK' if ok else 'FAILED'} ({line})")
    if kind != "none" and all(ok for _, ok, _ in results):
        # only the files that this script wrote: a sync client or another program may have added some meanwhile
        files = [os.path.relpath(p, dest) for p in made if os.path.isfile(p) and inside(p, dest)
                 and os.path.relpath(p, dest) != ".git"]
        code, text = run(["git", "check-ignore", "--", *files], dest)  # by a global rule, say: git add would add nothing
        ignored = {os.path.normpath(line) for line in text.splitlines()} if code == 0 else set()
        files = [f for f in files if os.path.normpath(f) not in ignored]
        code, text = run(["git", "add", "--", *files], dest)
        if not code:
            code, text = run(["git", "commit", "-q", "-m", message("setup | Project-document LLM wiki created", a), "--", *files], dest)
        print("  initial commit: " + ("made" if code == 0 else f"not made ({text.splitlines()[-1] if text else 'git error'}); "
                                       "correct the cause, then commit the files that setup wrote")
              + (f" (git ignores {', '.join(sorted(ignored))}, so it was left out)" if ignored else ""))
        if code:
            sys.exit(1)
    sys.exit(0 if all(ok for _, ok, _ in results) else 1)


def message(subject, a):
    """A commit message: the subject, then any --trailer lines after a blank line."""
    return subject + ("\n\n" + "\n".join(a.trailer) if a.trailer else "")


def uncommitted(dest, undone):
    """The names of the tools, and log.md, that differ from the last commit. Exits if git fails, or if a tool has staged
    changes, of which there may be no other copy; `undone` says what was not done then."""
    p = subprocess.run(["git", "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all", "--", "log.md",
                        *(f"tools/{n}" for n in TOOLS)], cwd=dest, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", env=ENV)  # not run(), which strips the space of " M"
    if p.returncode:
        sys.exit(f"git status failed in {dest}, so {undone}: {p.stderr.strip()}")
    # "XY path": X is the state of the index. A tool that is staged for removal but still there has a second record, "??".
    records = [(e[0], os.path.basename(e[3:])) for e in p.stdout.split("\0") if e]
    staged = [n for n in TOOLS if any(name == n and x not in " ?" for x, name in records)]
    if staged:
        sys.exit(f"tools/{', tools/'.join(staged)} in {dest} has staged changes, so {undone}: commit or unstage them, then "
                 "run the same command again.")
    return {name for _, name in records}


def interrupted(dest, rel, want):
    """Whether `rel` (relative to `dest`), whose content is the skill's `want` but which git lists as changed, is a tool
    that an earlier upgrade replaced but never committed: the last commit has it with other content. Not a tool whose
    mode or type alone changed, nor one the last commit lacks (a tool that a failed upgrade added was removed again),
    and nothing before the first commit. Exits if git fails."""
    def git(*args, none=()):
        p = subprocess.run(["git", *args], cwd=dest, capture_output=True, env=ENV)
        if p.returncode and p.returncode not in none:
            sys.exit(f"git {args[0]} failed in {dest}, so nothing was upgraded: {p.stderr.decode('utf-8', 'replace').strip()}")
        return None if p.returncode else p.stdout
    if git("rev-parse", "--verify", "--quiet", "HEAD", none=(1,)) is None:  # no commit yet; another failure stops
        return False
    return bool(git("ls-tree", "HEAD", "--", rel)) and git("cat-file", "blob", f"HEAD:./{rel}") != want


def same_bytes(a, b):
    """Whether files a and b (not links) have the same content; False if either cannot be read."""
    try:
        return not os.path.islink(a) and open(a, "rb").read() == open(b, "rb").read()
    except OSError:
        return False


def outdated(tdir):
    """The names of the tools in the wiki that are missing or differ from the skill's."""
    return [n for n in TOOLS if not os.path.exists(os.path.join(tdir, n)) or
            open(os.path.join(TEMPLATE, "tools", n), "rb").read() != open(os.path.join(tdir, n), "rb").read()]


def readme_rows(text):
    """Table rows of tools/README.md keyed by their first cell (a tool or a command, e.g. `zot.py` or `pdfpath KEY`)."""
    rows = {}
    for line in text.splitlines():
        m = re.match(r"^\| `([^`]+)`", line)
        if m:
            rows[m.group(1)] = line
    return rows


def upgrade(a):
    installed_skill()
    dest = os.path.abspath(os.path.expanduser(a.dest))
    tdir = os.path.join(dest, "tools")
    if not os.path.isfile(os.path.join(dest, "AGENTS.md")) or not os.path.isdir(tdir):
        sys.exit(f"{dest} does not look like a project-document LLM wiki (no AGENTS.md or tools/).")
    code, text = run(["git", "rev-parse", "--is-inside-work-tree"], dest) if shutil.which("git") else (1, "git is not installed")
    in_git = code == 0 and text == "true"  # "false": its git directory has another work tree, as in a copy of the wiki
    if not in_git and os.path.lexists(os.path.join(dest, ".git")):  # not a wiki without git: one whose git cannot be used
        why = "its git directory belongs to another folder" if code == 0 else text.splitlines()[-1] if text else "no message"
        sys.exit(f"{dest} has a .git, but git cannot use it ({why}), so nothing was upgraded. Repair it, or upgrade on the "
                 "computer that has the git directory.")
    if in_git and os.path.lexists(os.path.join(dest, ".git")):  # git may skip a damaged one, for a repository around it
        code, top = run(["git", "rev-parse", "--show-toplevel"], dest)
        if code or not os.path.isdir(top) or not os.path.samefile(top, dest):
            sys.exit(f"{dest} has a .git, but git uses the repository of {top if not code else 'another folder'} (its own "
                     "is damaged or empty), so nothing was upgraded. Repair it, or move it away to use that repository.")
    changed = outdated(tdir)
    if in_git:  # also the tools that an earlier upgrade replaced but never logged, because its checks failed
        dirty = uncommitted(dest, "nothing was upgraded")
        if "log.md" not in dirty:
            changed += [n for n in TOOLS if n in dirty and n not in changed and
                        interrupted(dest, f"tools/{n}", open(os.path.join(TEMPLATE, "tools", n), "rb").read())]
    if not changed:
        print(f"Tools in {tdir} are already current.")
        results = check(dest, strict=False)
        for label, ok, line in results:
            print(f"  {label}: {'OK' if ok else 'FAILED'} ({line})")
        sys.exit(0 if all(ok for _, ok, _ in results) else 1)
    linked = [n for n in changed if os.path.islink(os.path.join(tdir, n))]
    if linked:  # writing through it would change another file
        sys.exit(f"tools/{', tools/'.join(linked)} in {dest} is a link, so nothing was upgraded: replace it with a copy of the "
                 "file, then run the same command again.")
    backup = None
    if not in_git:  # git keeps the old versions otherwise; never leave copies inside the wiki
        backup = tempfile.mkdtemp(prefix="wiki-tools-backup-")
        for n in changed:
            if os.path.exists(os.path.join(tdir, n)):
                shutil.copy2(os.path.join(tdir, n), backup)
    new = [n for n in changed if not os.path.lexists(os.path.join(tdir, n))]
    for n in changed:
        shutil.copyfile(os.path.join(TEMPLATE, "tools", n), os.path.join(tdir, n))
    shutil.rmtree(os.path.join(tdir, "__pycache__"), ignore_errors=True)
    print(f"Upgraded {len(changed)} tool(s): {', '.join(changed)}" + (f"; previous versions in {backup}" if backup else ""))
    try:
        results = check(dest, strict=False)
        for label, ok, line in results:
            print(f"  {label}: {'OK' if ok else 'FAILED'} ({line})")
        ok_all = all(ok for _, ok, _ in results)

        mine = readme_rows(open(os.path.join(tdir, "README.md"), encoding="utf-8").read()) \
            if os.path.exists(os.path.join(tdir, "README.md")) else {}
        tmpl = readme_rows(open(os.path.join(TEMPLATE, "tools", "README.md"), encoding="utf-8").read())
        differ = [k for k in tmpl if mine.get(k) != tmpl[k]]
        if differ:
            print("  tools/README.md table rows (tools and commands) that differ from the template; the README is yours, so")
            print("  show these to the user and update the rows they agree with:")
            for k in differ:
                print(f"    yours:    {mine.get(k, '(no row)')}\n    template: {tmpl[k]}")

        if not ok_all:
            print("  Checks failed: no log entry or commit was made. Fix the failure, or restore the previous tools.")
            sys.exit(1)
        other = outdated(tdir)  # what is logged and committed must be what was installed and checked, and the rest as it was
        if other:
            sys.exit(f"tools/{', tools/'.join(other)} in {dest} changed during the checks, so no log entry or commit was made. "
                     "Keep a copy if you need that version, then run the same command again.")
    except BaseException:  # also Ctrl-C: the tools that it added go again, so that the next run adds and commits them
        gone = [n for n in new if same_bytes(os.path.join(tdir, n), os.path.join(TEMPLATE, "tools", n))]
        for n in gone:
            os.remove(os.path.join(tdir, n))
        if gone:
            print(f"  tools/{', tools/'.join(gone)}, new in this upgrade, removed again: the next run adds them")
        raise
    log = os.path.join(dest, "log.md")
    date = datetime.date.today().isoformat()
    entry = (f"\n## [{date}] fix | Tool upgrade from the llm-wiki-main skill\n"
             f"- ~ tools/{', tools/'.join(changed)} replaced with the skill's current versions; pages and AGENTS.md untouched.\n"
             f"- Checks after the upgrade: {results[0][2]}; {results[1][2]}.\n"
             + (f"- tools/README.md rows to compare with the template: {', '.join(differ)}.\n" if differ else ""))
    log_dirty = in_git and "log.md" in uncommitted(dest, "no log entry or commit was made")  # again: the checks take a while
    with open(log, "a", encoding="utf-8", newline="\n") as f:
        f.write(entry)
    print("  log.md: fix entry appended")
    if in_git and not log_dirty:
        paths, subject = [f"tools/{n}" for n in changed] + ["log.md"], "fix | Tool upgrade from the llm-wiki-main skill"
        code, text = run(["git", "add", "--", *paths], dest)
        if not code:
            code, text = run(["git", "commit", "-q", "-m", message(subject, a), "--", *paths], dest)
        if code:
            how = f'-m "{subject}"'
            if a.trailer:  # the whole message, without quoting it for a shell
                fd, msg = tempfile.mkstemp(prefix="wiki-upgrade-message-", suffix=".txt")
                with open(fd, "w", encoding="utf-8", newline="\n") as f:
                    f.write(message(subject, a) + "\n")
                how = f'-F "{msg}"'
            sys.exit(f"  commit: FAILED ({text.splitlines()[-1] if text else 'git error'}). The tools and log.md are ready: correct the "
                     f"cause, then run in {dest}\n    git add -- {' '.join(paths)}\n    git commit {how} -- {' '.join(paths)}")
        print("  commit: made (tools and log.md only)")
    elif in_git:
        print("  commit: not made, because log.md had uncommitted edits before the upgrade; commit the tools and the log entry by hand")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("dest")
    p.add_argument("--upgrade-tools", action="store_true")
    p.add_argument("--audience")
    p.add_argument("--raw-root")
    p.add_argument("--git", default="inside")
    p.add_argument("--next")
    p.add_argument("--date")
    p.add_argument("--trailer", action="append", default=[])
    a = p.parse_args()
    if a.upgrade_tools:
        upgrade(a)
    elif not a.audience or not a.raw_root:
        p.error("--audience and --raw-root are required for a new wiki")
    else:
        create(a)


if __name__ == "__main__":
    main()
