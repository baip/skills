#!/usr/bin/env python3
r"""Run "Continue ingestion" sessions back to back, one batch phase per session, without a person at the keyboard.

  python3 continue_ingestion.py WIKI --agent codex|claude [--max-phases N] [--max-wait-hours H] [--after-phase CMD]
  python3 continue_ingestion.py WIKI --agent codex --start "Ingest the Zotero collection Mathematics"
  python3 continue_ingestion.py WIKI --agent codex --resume SESSION   # continue a session that stopped mid-phase
  python3 continue_ingestion.py WIKI --continue    # resume the loop's last session that did not commit its phase
  python3 continue_ingestion.py WIKI --stop        # end the loop after the current phase
  python3 continue_ingestion.py WIKI --agent claude --max-subagents 2   # cap subagents per session
  python3 continue_ingestion.py WIKI --wait-in-session    # let a session wait out a usage limit itself
  python3 continue_ingestion.py WIKI --refresh-search-index   # let each phase's checks refresh the qmd index

Each run starts a fresh headless session (`codex exec`, `claude -p`) with the prompt "Continue ingestion" in WIKI. The
wiki's schema makes every phase end with a commit, so a new commit means the phase finished and the next one starts.
--start TEXT gives the first session TEXT instead of "Continue ingestion", for example "Ingest the Zotero collection
Mathematics" to begin a batch. Later sessions, and a resume of the first one after a usage limit, get "Continue
ingestion" (or --prompt), so the request is made once.

A run without a new commit is classified:

  - usage limit: wait until the limit resets (Codex logs the reset time with every model call, Claude Code prints it in
    its final message), then resume the same session with the same prompt. If the reset is more than --max-wait-hours
    away (a weekly limit), stop. At most 2 waits in a row without a commit.
  - anything else (nothing pending, the agent asked a question, a check failed, an error): stop and notify.

--after-phase CMD (repeatable) runs a shell command in WIKI after each committed phase, outside the agent's sandbox,
for work the sandbox blocks, such as `qmd embed`, which needs the GPU. A failing command is logged and the loop goes on.
A command that leaves uncommitted changes stops it.

"Out of credits" is waited on like a usage limit when Codex's readings show a full window (a team plan without extra
credits reports a full 5-hour window that way), and stops the loop otherwise. When a run stops with work uncommitted, the stop message names the
session: fix the cause (switch account, add credits), then rerun with --resume SESSION, which continues that session even
though the wiki has its uncommitted work. --continue finds that session in loop.log: the newest run with no "phase
committed" after it. It takes the agent from the same log line, so --agent may be left out. Codex's `codex resume` picker lists only interactive sessions, but
`codex resume SESSION` also opens one the loop started.

The loop also stops when a phase leaves uncommitted changes (the schema asks the user before committing someone else's
work), when the agent exits with an error, after --max-phases commits, or when `--stop` was run. A lock file in the
worktree's own git directory, which the system unlocks when the loop ends, keeps two loops from running in one wiki at
once. Wikis that are worktrees of one repository can each run a loop. The lock does not see interactive sessions: do not
work in a wiki while its loop runs. If the loop itself was killed, its agent may still be working: check that it has
ended before --continue.

The loop ends only the agent, and only if the agent still runs after Ctrl-C or an error of the loop: on Windows with the
programs the agent started, on macOS and Linux without them. It never ends a program that outlives an agent which ended by
itself, since the agent may have meant it to go on. If such a program keeps the agent's output open, the loop waits 5 s
for more output and then goes on. After Ctrl-C, check that nothing the agent started still works in the wiki.

Run the loop in a terminal that stays open, not from an agent session, which can end it, and keep the computer awake.

It looks for claude and codex in the same order on macOS, Linux and Windows: $CLAUDE_BIN or $CODEX_BIN, the PATH, the
folders the installer and the desktop app use, and the newest VS Code extension. Shell aliases and functions are not
seen. The folders are
  - claude: ~/.local/bin
  - codex on macOS and Linux: ~/.local/bin, then on macOS the ChatGPT app
  - codex on Windows: Programs\OpenAI\Codex\bin, then OpenAI\Codex\bin\<hash>, both in %LOCALAPPDATA%
On Windows a .cmd wrapper on the PATH, such as npm's, is used only if no .exe is found anywhere, because cmd.exe can
garble a prompt. Before each run, the loop stops if the program it is about to start is such a wrapper (also one named in
CONTINUE_INGESTION_CMD) and would garble the prompt, the session id or a path. To choose a program yourself, set the
variable. loop.log names the program of each run.

Windows: start a loop with --agent codex from a terminal on the desktop. Codex's sandbox failed to start any program in
an SSH session (exit code 0xC0000142 or similar), while Claude Code ran there. Windows PowerShell 5.1 does not expand ~
in the script's path and drops plain quotes inside an argument, so write as follows (without the backslashes in
PowerShell 7.3 or later), with the name of the installed skill for SKILL
  python "$HOME/.claude/skills/SKILL/scripts/continue_ingestion.py" WIKI --agent claude --start 'Ingest \"A B\"'
Selecting text in a classic console window pauses its output and can stall the loop until a key is pressed. --after-phase
commands run in cmd.exe. Windows has no time zone data for Python: without `python -m pip install tzdata`,
a usage limit's reset time is taken as this computer's time, whatever zone it names. Agents name the computer's own.

The loop raises its open-file limit (a macOS terminal starts at 256) before starting the agent, which inherits it.

Every session starts with LLM_WIKI_AGENT set to the agent (codex, claude or custom), so the session and the batch
scripts it runs can tell which agent they run under, for example to pick the agent's entry in a batch state file's
subagents_at_once_by_agent. --max-subagents N also sets LLM_WIKI_MAX_SUBAGENTS=N, an upper bound on subagents running
at once in each session, and for Codex passes -c agents.max_concurrent_threads_per_session=N, a hard cap that Codex
enforces (whether it counts the orchestrating thread itself is not documented, so allow a margin). Claude Code has no
such setting and relies on the session honoring the variable. Give --max-subagents again with --continue or --resume.

Usage limits are waited out by the loop, not by the session. A session that meets a limit (its own, or its subagents')
ends its turn with the work in place and a final line such as "Usage limit: resets 3pm (America/New_York)", and the
loop waits and resumes it, perhaps after you restarted the loop under another account. A session that waited itself
would keep waiting for a reset that a new account does not have. --wait-in-session sets LLM_WIKI_WAIT_IN_SESSION=1,
which the orchestrator brief reads as permission to wait inside the session instead.

The qmd search index is refreshed before queries, not during ingestion: readers and integrators search with
tools/search.py, which reads the pages themselves, and `qmd cleanup` ends with a VACUUM that rewrites the whole index
(871 MB in the zotero wiki in December 2026, where per-phase refreshes wrote 34 GB in 33 minutes while 40 readers ran).
--refresh-search-index sets LLM_WIKI_REFRESH_SEARCH=1, which the orchestrator brief reads as an instruction to refresh
the index in each phase's checks. In --after-phase, join commands with &&, not &: a single & runs the first command in
the background, into the next phase, and in cmd.exe on Windows it runs the second one even if the first failed.

Each run line in loop.log names the account the session runs under: for Claude Code, the credential folder in
CLAUDE_SECURESTORAGE_CONFIG_DIR or CLAUDE_CONFIG_DIR ("default login" without either, "API key" with
ANTHROPIC_API_KEY), since `claude auth status` does not follow the first; for Codex, the email in
$CODEX_HOME/auth.json (default ~/.codex), or "API key". --continue logs when the account differs from the one the
session last ran under.

Raw output of every run goes to ~/.cache/llm-wiki/continue-ingestion/<wiki folder>/, with a summary in loop.log, which
names each run's session as soon as it starts. After Ctrl-C the loop logs the session to pass to --resume. Wikis whose
folders have the same name share that log folder, and --continue could find the other one's session: give each its own
--log-dir.
Identical copies live in the llm-wiki-zotero, llm-wiki-main and llm-wiki-zotero-chatgpt skills (the last is outside this
repository): change all three.
"""
import argparse, base64, codecs, datetime as dt, io, json, os, platform, queue, re, shlex, shutil, signal, subprocess, sys, threading, time, uuid
from pathlib import Path

try:  # the loop's lock: fcntl on macOS and Linux, msvcrt on Windows
    import fcntl
except ImportError:
    fcntl = None
    import msvcrt

UTF8 = dict(encoding="utf-8", errors="replace")   # agents and git write UTF-8; Windows would read the ANSI code page
NO_WINDOW = dict(creationflags=subprocess.CREATE_NO_WINDOW) if os.name == "nt" else {}   # out of a held Ctrl-C's reach

PROMPT = "Continue ingestion"
CODEX_APP = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
NO_CREDITS = re.compile(r"out of credits|add credits|insufficient (?:credits|quota)|billing", re.I)
LIMIT_WORDS = re.compile(r"usage limit|rate limit|limit reached|hit your limit|limit.{0,40}reset", re.I)
RUN_LINE = re.compile(r"^(\S+) run \d+: .*\((codex|claude|custom)[,)]")
ACCOUNT_IN_RUN = re.compile(r"\((?:codex|claude|custom), account (.+?), open-file limit")
SESSION_LINE = re.compile(r"^(\S+) session (\S+)$")
COMMIT_LINE = re.compile(r"^\S+ phase committed: ")
GRACE = 5          # seconds to wait for more output after the agent has ended, if a program it started keeps the pipe open


def git(wiki, *args):
    return subprocess.run(["git", "-C", str(wiki), *args], capture_output=True, check=True, **UTF8, **NO_WINDOW).stdout.strip()


def git_path(wiki, flag):
    p = Path(git(wiki, "rev-parse", flag))
    return p if p.is_absolute() else (Path(wiki) / p).resolve()


def lock_path(wiki):
    """One loop per worktree: worktrees of one repository have their own branch, index and batch cache, so loops in
    different wikis may run at once (the lock was shared until 2026-11-09)."""
    return git_path(wiki, "--git-dir") / "continue-ingestion.lock"


def notify(msg):
    print(msg, flush=True)
    if sys.platform == "darwin" and not os.environ.get("CONTINUE_INGESTION_QUIET"):
        subprocess.run(["osascript", "-e", f"display notification {json.dumps(msg[:200])} with title \"Continue ingestion\""],
                       capture_output=True)


# ---- reset times ----------------------------------------------------------------------------------------------

def parse_reset_text(text, now, log=print):
    """Epoch seconds of the reset named in a limit message, or None. `now` is an aware datetime."""
    m = re.search(r"\|(\d{10})\b", text)
    if m:
        return int(m.group(1))
    m = re.search(r"\bin\s+(?:(\d+)\s*h(?:ours?)?)?\s*(?:(\d+)\s*m(?:in(?:utes?)?)?)?", text, re.I)
    if m and (m.group(1) or m.group(2)):
        return int(now.timestamp()) + 3600 * int(m.group(1) or 0) + 60 * int(m.group(2) or 0)
    m = re.search(r"(?:resets?|try again)\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*([ap]\.?m\.?)?(?:\s*\(([\w+-]+/[\w+/-]+)\))?",
                  text, re.I)
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2) or 0)
    ampm = (m.group(3) or "").lower().replace(".", "")
    if ampm == "pm" and hour < 12:
        hour += 12
    if ampm == "am" and hour == 12:
        hour = 0
    if hour > 23 or minute > 59:
        return None
    local = now
    if m.group(4):
        try:
            from zoneinfo import ZoneInfo
            local = now.astimezone(ZoneInfo(m.group(4)))
        except Exception as e:                   # an unknown zone, or Windows without the tzdata package
            log(f"no data for the time zone in {m.group(0)!r} ({e}): taken as this computer's time, which agents name"
                + (". `python -m pip install tzdata` adds the data" if os.name == "nt" else ""))
    t = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if t <= local:
        t += dt.timedelta(days=1)
    return int(t.timestamp())


def codex_limit(since, sessions=None, threshold=99.0):
    """(exhausted, reset epoch) from the Codex rate-limit readings written since `since` (epoch).

    Subagents log readings in the same second with different percentages, so each window's peak over the last 10
    minutes of readings counts, not the single newest line. `sessions` defaults to the folder in the Codex home.
    """
    sessions = sessions or Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    readings = []
    for day in sorted(sessions.glob("*/*/*")):
        try:
            if day.stat().st_mtime < since - 86400:
                continue
        except OSError:
            continue
        for f in day.glob("rollout-*.jsonl"):
            if f.stat().st_mtime < since:
                continue
            with open(f, **UTF8) as fh:
                for line in fh:
                    if '"rate_limits"' not in line:
                        continue
                    try:
                        d = json.loads(line)
                        r = d["payload"]["rate_limits"]
                        ts = dt.datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")).timestamp()
                    except (ValueError, KeyError, TypeError, AttributeError):
                        continue
                    if r:
                        readings.append((ts, r))
    if not readings:
        return False, None
    newest = max(ts for ts, _ in readings)
    resets = []
    for name in ("primary", "secondary"):
        windows = [r.get(name) for ts, r in readings if ts >= newest - 600 and r.get(name)]
        if windows and max(w.get("used_percent") or 0 for w in windows) >= threshold:
            resets += [w["resets_at"] for w in windows if w.get("resets_at")][-1:]
    return bool(resets), (max(resets) if resets else None)


# ---- agents ---------------------------------------------------------------------------------------------------

def resolve(name):
    """The absolute path of a program given by name or path, or None: the agent starts in the wiki, not in this folder."""
    if os.name == "nt" and name and not os.path.dirname(name):
        found = on_windows_path(name)
    else:
        found = name and shutil.which(name)
    return os.path.abspath(found) if found else None


def on_windows_path(name):
    """shutil.which for a bare name, but without the current folder, where it looks first on Windows: that may be a wiki."""
    endings = [e for e in (os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD").split(";") if e]
    if name.lower().endswith(tuple(e.lower() for e in endings)):
        endings = [""]
    files = (os.path.join(folder.strip('"'), name + e) for folder in os.environ.get("PATH", "").split(";") if folder for e in endings)
    return next(filter(os.path.isfile, files), None)


def find_program(name, places, bundled):
    """An agent's program, looked for in the same order for every agent and system: $NAME_BIN, the PATH, the folders its
    installer and desktop app use, and its VS Code extension. A NAME_BIN that is wrong is not replaced by another copy. On
    Windows a .cmd wrapper on the PATH comes last: see check_wrapper."""
    variable = name.upper() + "_BIN"
    if os.environ.get(variable):
        found = resolve(os.environ[variable])
        if not found:
            sys.exit(f"{variable} is set to {os.environ[variable]!r}, which is not an executable program: correct it, "
                     f"or unset it to look for {name} in the usual places")
    else:
        found = next(filter(None, (resolve(str(p)) for p in [program_file(name), *places, *bundled, name])), None)
    return found or sys.exit(f"{name} not found on the PATH, in the folders its installer and desktop app use, or in a VS Code "
                             f"extension: install it, or set {variable} to the program")


def program_file(name):
    return name + ".exe" if os.name == "nt" else name


def extension_copies(pattern):
    """Programs two folders below a VS Code extension's own (~/.vscode-server too), newest version first. Of one version's
    builds, the one for this system and processor comes first."""
    system = {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")
    processor = "aarch64" if platform.machine().lower() in ("arm64", "aarch64") else "x86_64"
    return sorted(Path.home().glob(f".vscode*/extensions/{pattern}"), reverse=True,
                  key=lambda p: ([int(n) for n in re.findall(r"\d+", p.parents[2].name)],
                                 system in p.parent.name, processor in p.parent.name))


def folder_time(program):
    try:
        return program.parent.stat().st_mtime
    except OSError:                          # an update removed it a moment ago
        return 0


def codex_bin():
    if os.name == "nt":
        local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
        # The ChatGPT app cannot run the copy in its own package, so it puts one in a folder named by a hash, which changes
        # with each update. A folder whose name starts with a dot is a copy it did not finish.
        copies = [p for p in local.glob("OpenAI/Codex/bin/*/codex.exe") if not p.parent.name.startswith(".")]
        places = [local / "Programs/OpenAI/Codex/bin/codex.exe", *sorted(copies, key=folder_time, reverse=True)]
    else:
        places = [Path.home() / ".local/bin/codex", CODEX_APP]
    return find_program("codex", places, extension_copies(f"openai.chatgpt-*/bin/*/{program_file('codex')}"))


def claude_bin():
    exe = program_file("claude")
    return find_program("claude", [Path.home() / ".local/bin" / exe],
                        extension_copies(f"anthropic.claude-code-*/resources/native-binary/{exe}"))


def command(agent, wiki, session, prompt, max_subagents=None):
    """The command of one run. Exits if its program is missing, or is a wrapper that would garble what it gets."""
    if agent == "codex":
        cap = ["-c", f"agents.max_concurrent_threads_per_session={max_subagents}"] if max_subagents else []
        if session:
            cmd = [codex_bin(), "exec", "resume", "--json", "-c", 'approvals_reviewer="auto_review"',
                   "-c", 'sandbox_mode="workspace-write"', *cap, session, prompt]
        else:
            cmd = [codex_bin(), "exec", "--json", "--cd", str(wiki), "--approve-for-me", *cap, prompt]
    elif agent == "claude":
        cmd = [claude_bin(), "-p", prompt, "--output-format", "json", "--permission-mode", "auto"]
        cmd += ["--resume", session] if session else []
    else:
        cmd = custom_command() + [prompt]
    check_wrapper(cmd[0], cmd if agent == "custom" else [cmd[0], str(wiki), session or "", prompt],
                  "name an .exe program in CONTINUE_INGESTION_CMD" if agent == "custom" else f"set {agent.upper()}_BIN to the .exe program")
    return cmd


def check_wrapper(program, texts, advice):
    """Exit if `program` is a .cmd or .bat file that would garble one of `texts`: cmd.exe reads the command line again, and
    can cut a text off or run a part of it. Python quotes only a text with a space or tab, and quotes protect the
    characters & | < > ^."""
    if os.name == "nt" and program.lower().rstrip(". ").endswith((".cmd", ".bat")):
        for t in texts:
            if re.search(r'["%\r\n]|^[^ \t]*[&|<>^][^ \t]*$', t):
                sys.exit(f"{program} runs in cmd.exe, which would garble {t[:200]!r}: avoid quotes, percent signs, line breaks "
                         f"and &, or {advice}")


def custom_command():
    """The program and arguments of agent "custom" (tests and other agents) in $CONTINUE_INGESTION_CMD, split by the
    quoting rules of a POSIX shell: quote a path with spaces, apostrophes or backslashes. On Windows a backslash is kept
    as it is, in quotes or not, for paths such as C:\\Tools\\agent.exe."""
    custom = os.environ.get("CONTINUE_INGESTION_CMD", "")
    words = shlex.shlex(custom, posix=True)      # as shlex.split does
    words.whitespace_split, words.commenters = True, ""
    if os.name == "nt":
        words.escape = ""
    try:
        cmd = list(words)
    except ValueError as e:
        sys.exit(f"cannot read CONTINUE_INGESTION_CMD {custom!r} ({e}): it is split like a shell command, so quote a path "
                 "with an apostrophe or a backslash in it")
    return cmd or sys.exit("set CONTINUE_INGESTION_CMD to the program of agent custom")


def session_env(agent, max_subagents=None, wait_in_session=False, refresh_search=False):
    """The environment of a session: the loop's own, plus the agent's name, the subagent cap and the switches."""
    env = dict(os.environ, LLM_WIKI_AGENT=agent)
    for k in ("LLM_WIKI_MAX_SUBAGENTS", "LLM_WIKI_WAIT_IN_SESSION", "LLM_WIKI_REFRESH_SEARCH"):
        env.pop(k, None)
    if max_subagents:
        env["LLM_WIKI_MAX_SUBAGENTS"] = str(max_subagents)
    if wait_in_session:
        env["LLM_WIKI_WAIT_IN_SESSION"] = "1"
    if refresh_search:
        env["LLM_WIKI_REFRESH_SEARCH"] = "1"
    return env


def short_home(path):
    home = str(Path.home())
    return "~" + path[len(home):].replace(os.sep, "/") if path == home or path.startswith((home + "/", home + os.sep)) else path


def agent_account(agent, env=None):
    """A label for the account the agent will run under, read locally without a model call."""
    env = os.environ if env is None else env
    if agent == "claude":
        for k in ("CLAUDE_SECURESTORAGE_CONFIG_DIR", "CLAUDE_CONFIG_DIR"):
            if env.get(k):
                return short_home(env[k])
        return "API key" if env.get("ANTHROPIC_API_KEY") else "default login"
    if agent == "codex":
        home = env.get("CODEX_HOME") or str(Path.home() / ".codex")
        where = f" ({short_home(home)})" if env.get("CODEX_HOME") else ""
        try:
            auth = json.loads((Path(home) / "auth.json").read_text(**UTF8))
        except (OSError, ValueError):
            return "unknown" + where
        if (auth.get("auth_mode") or "").lower() == "apikey" or (auth.get("OPENAI_API_KEY") and not auth.get("tokens")):
            return "API key" + where
        token = ((auth.get("tokens") or {}).get("id_token")) or ""
        try:
            part = token.split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
            return (claims.get("email") or "unknown") + where
        except (IndexError, ValueError, TypeError):
            return "unknown" + where
    return "n/a"


def parse_output(agent, out):
    """(session id, final message, error text) from an agent's stdout."""
    session, final, errors = None, "", []
    if agent == "codex":
        for line in out.split("\n"):      # not splitlines(), which also splits at characters that JSON may contain
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("type") == "thread.started":
                session = e.get("thread_id")
            item = e.get("item") or {}
            if item.get("type") == "agent_message":
                final = item.get("text", "")
            err = e.get("error") or (e if e.get("type") == "error" else None)
            if err:
                errors.append(err.get("message", "") if isinstance(err, dict) else str(err))
    elif agent == "claude":
        try:
            d = json.loads(out.strip().split("\n")[-1]) if out.strip() else {}
        except ValueError:
            d = {}
        session, final = d.get("session_id"), d.get("result") or ""
        if d.get("is_error") or d.get("api_error_status"):
            errors.append(f"{d.get('api_error_status') or ''} {final}".strip())
    else:
        final = out.strip().splitlines()[-1] if out.strip() else ""
    return session, final, " | ".join(x for x in errors if x)


def last_incomplete(log_file):
    """(session, agent, start time) of the newest session in loop.log that did not commit its phase, or None.

    A session counts until a "phase committed" line follows it. Lines that --after-phase commands wrote to the log
    match none of the patterns.
    """
    found, agent = None, None
    try:
        lines = Path(log_file).read_text(**UTF8).splitlines()
    except FileNotFoundError:
        return None
    for line in lines:
        m = RUN_LINE.match(line)
        if m:
            agent = m.group(2)
            continue
        m = SESSION_LINE.match(line)
        if m:
            found = (m.group(2), agent, m.group(1))
        elif COMMIT_LINE.match(line):
            found = None
    return found


def last_account(log_file, session):
    """The account label of the last run of `session` in loop.log, or None (also for logs without accounts)."""
    account, found = None, None
    try:
        lines = Path(log_file).read_text(**UTF8).splitlines()
    except FileNotFoundError:
        return None
    for line in lines:
        if RUN_LINE.match(line):
            m = ACCOUNT_IN_RUN.search(line)
            account = m.group(1) if m else None
            continue
        m = SESSION_LINE.match(line)
        if m and m.group(2) == session:
            found = account
    return found


# ---- loop -----------------------------------------------------------------------------------------------------

def acquire_lock(path):
    """Lock `path` and return its open file: the lock lasts until that file is closed, or this process ends in any way,
    so a killed loop leaves no stale lock. The file holds the loop's process id while it runs, for the message a second
    loop gives."""
    fh = open(path, "a+", encoding="utf-8")
    try:
        if fcntl:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:                      # a byte far past the text, which would otherwise be unreadable while locked
            fh.seek(1 << 30)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    except (BlockingIOError, PermissionError):
        fh.seek(0)
        pid = fh.read(20).strip()
        fh.close()
        sys.exit(f"another loop (pid {pid or 'unknown'}) holds {path}")
    except OSError as e:           # a filesystem that refuses locks, such as some network or FUSE mounts
        fh.close()
        sys.exit(f"cannot lock {path}: {e}")
    fh.truncate(0)
    fh.write(str(os.getpid()))
    fh.flush()
    return fh


def raise_open_file_limit():
    """Raise this process's open-file limit, which the agent inherits, and return the new soft limit.

    A terminal on macOS starts with a soft limit of 256 open files. A Codex orchestrator with 8 or more subagents, each
    with shell sessions and log files, ran past it ("Too many open files") and lost a phase.
    """
    try:
        import resource
    except ImportError:            # Windows
        return None
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    for want in (65536, 61440, 10240, 4096):
        if want <= soft:
            break
        if hard != resource.RLIM_INFINITY and want > hard:
            continue
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
            break
        except (ValueError, OSError):
            continue
    return resource.getrlimit(resource.RLIMIT_NOFILE)[0]


def read_lines(proc):
    """The lines of an agent's output (a binary pipe) as they come, read in a thread: on Windows, Ctrl-C cannot interrupt a
    pipe read. They end with the pipe, or GRACE seconds after the agent if a program it started keeps the pipe open. An
    error of the read is raised here."""
    chunks, rest, end, left = queue.Queue(), [], None, threading.Event()
    # \n, \r\n and a bare \r each end a line, as in a text-mode pipe, also when a chunk ends between \r and \n
    decoder = io.IncrementalNewlineDecoder(codecs.getincrementaldecoder("utf-8")(errors="replace"), translate=True)

    def pump():
        try:
            for chunk in iter(lambda: proc.stdout.read1(65536), b""):
                if not left.is_set():          # what such a program writes later is read, so that it can go on, and dropped
                    chunks.put(chunk)
            chunks.put(None)
        except Exception as e:
            chunks.put(e)
    threading.Thread(target=pump, daemon=True).start()
    try:
        while True:
            if end is None and proc.poll() is not None:
                end = time.monotonic() + GRACE
            elif end is not None and time.monotonic() >= end:
                chunks.put(None)               # after all that was read so far
            try:
                chunk = chunks.get(timeout=0.5)
            except queue.Empty:
                continue
            if isinstance(chunk, Exception):
                raise chunk
            text = decoder.decode(chunk or b"", final=chunk is None)
            rest.append(text)
            if chunk and "\n" not in text:     # a part of a long line
                continue
            *lines, last = "".join(rest).split("\n")
            rest = [last]
            for line in lines:
                yield line + "\n"
            if chunk is None:
                if last:                       # a last line without its end, as it is
                    yield last
                return
    finally:
        left.set()


def end_agent(proc):
    """End an agent that still runs when the loop stops early. After Ctrl-C, which a terminal sends to the agent too, it
    has 10 s to finish. A second Ctrl-C ends it at once. On Windows the programs it started are ended with it, but not
    those of an agent that has finished."""
    def finished(seconds):
        end = time.monotonic() + seconds
        while proc.poll() is None and time.monotonic() < end:
            time.sleep(0.2)                    # not proc.wait(), which Ctrl-C cannot interrupt on Windows
        return proc.poll() is not None
    try:
        if finished(10):
            return
        if os.name != "nt":
            proc.terminate()
            if finished(5):
                return
    except KeyboardInterrupt:
        pass
    signal.signal(signal.SIGINT, signal.SIG_IGN)    # a held Ctrl-C must not stop what follows
    failed = None
    if os.name == "nt":                        # with the commands it started
        taskkill = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe")
        try:
            code = subprocess.run([taskkill, "/T", "/F", "/PID", str(proc.pid)], capture_output=True, **NO_WINDOW).returncode
            failed = code and f"exit code {code}"
        except OSError as e:
            failed = e
    proc.kill()
    proc.wait()
    if failed:
        print(f"taskkill failed ({failed}): programs that the agent started may still run", flush=True)


def sleep_until(epoch, stop_file):
    while time.time() < epoch:
        if stop_file.exists():
            return False
        time.sleep(min(60, max(1, epoch - time.time())))
    return True


def main(argv=None):
    ctrl_c = signal.getsignal(signal.SIGINT)
    try:
        return run_loop(argv)
    finally:                                   # run_loop ignores Ctrl-C while it stops
        signal.signal(signal.SIGINT, ctrl_c or signal.SIG_DFL)


def run_loop(argv=None):
    if os.name == "nt" and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("wiki", type=Path)
    ap.add_argument("--agent", choices=["codex", "claude", "custom"],
                    help="default: codex, or with --continue the agent of the session it resumes")
    ap.add_argument("--max-phases", type=int, default=20, help="stop after this many committed phases")
    ap.add_argument("--max-wait-hours", type=float, default=6, help="stop instead of waiting longer for a reset")
    ap.add_argument("--fallback-wait-hours", type=float, default=5, help="wait when a limit's reset time is unknown")
    ap.add_argument("--prompt", default=PROMPT, help="prompt for every session (default: %(default)r)")
    ap.add_argument("--start", metavar="TEXT", help="prompt for the first session only, such as a request to ingest "
                    "a collection; later sessions get --prompt")
    ap.add_argument("--reset-margin", type=int, default=120, help="seconds to wait past a reset")
    ap.add_argument("--log-dir", type=Path)
    ap.add_argument("--after-phase", action="append", default=[], metavar="CMD",
                    help="shell command to run in the wiki after each committed phase (repeatable)")
    ap.add_argument("--resume", metavar="SESSION", help="start by resuming this session (allowed on a dirty wiki)")
    ap.add_argument("--continue", dest="resume_last", action="store_true",
                    help="start by resuming the loop's last session that did not commit its phase (as --resume)")
    ap.add_argument("--max-subagents", type=int, metavar="N",
                    help="most subagents at once per session: sets LLM_WIKI_MAX_SUBAGENTS, and caps Codex's threads")
    ap.add_argument("--wait-in-session", action="store_true",
                    help="let a session wait out a usage limit itself (sets LLM_WIKI_WAIT_IN_SESSION=1); by default "
                    "it ends its turn and the loop waits")
    ap.add_argument("--refresh-search-index", action="store_true",
                    help="have each phase's checks refresh the qmd index (sets LLM_WIKI_REFRESH_SEARCH=1); by default "
                    "it is refreshed before queries instead")
    ap.add_argument("--stop", action="store_true", help="ask a running loop to stop after its current phase")
    a = ap.parse_args(argv)
    if a.start and (a.resume or a.resume_last):
        ap.error("--start begins a new session and cannot be combined with --resume or --continue")
    if a.resume and a.resume_last:
        ap.error("--resume names the session and --continue finds it: give one")
    if a.max_subagents is not None and a.max_subagents < 1:
        ap.error("--max-subagents must be at least 1")
    wiki = a.wiki.expanduser().resolve()
    log_dir = (a.log_dir or Path.home() / ".cache/llm-wiki/continue-ingestion" / wiki.name).expanduser()
    try:
        stop_file, lock = git_path(wiki, "--git-dir") / "continue-ingestion.stop", lock_path(wiki)
    except subprocess.CalledProcessError as e:
        sys.exit(f"cannot read {wiki} as a git repository:\n{e.stderr.strip()}")
    except FileNotFoundError:
        sys.exit("git is not installed, or not on the PATH")
    if a.stop:
        stop_file.write_text(dt.datetime.now().isoformat())
        print(f"stop requested: {stop_file}")
        return 0
    with acquire_lock(lock):                   # first, so that no other loop changes what is read next; any exit releases it
        stop_file.unlink(missing_ok=True)      # an old request: only now, because it may be meant for a loop that runs
        try:
            return run_phases(a, wiki, log_dir, stop_file)
        except subprocess.CalledProcessError as e:     # git, which the loop runs between phases: say why, not where
            sys.exit(f"git {' '.join(e.cmd[3:])} failed in {wiki}, so the loop stopped:\n{(e.stderr or '').strip()}")


def run_phases(a, wiki, log_dir, stop_file):
    if a.resume_last:
        found = last_incomplete(log_dir / "loop.log")
        if not found:
            sys.exit(f"nothing to continue: every session in {log_dir / 'loop.log'} committed its phase")
        a.resume, agent, started = found
        if a.agent and agent and a.agent != agent:
            sys.exit(f"session {a.resume} ({started}) ran with --agent {agent}, not {a.agent}")
        a.agent = a.agent or agent
        print(f"continuing session {a.resume} ({a.agent or 'codex'}, started {started})", flush=True)
    a.agent = a.agent or "codex"
    if git(wiki, "status", "--porcelain") and not a.resume:
        sys.exit("the wiki has uncommitted changes: commit or resolve them first (AGENTS.md, pre-existing changes)")
    for prompt in dict.fromkeys((a.start or a.prompt, a.prompt)):      # say now what would stop a run
        command(a.agent, wiki, a.resume, prompt)
    if os.environ.get("CLAUDECODE"):
        print("warning: started inside a Claude Code session, which may end this loop with it: better use a terminal", flush=True)
    nofile = raise_open_file_limit()
    log_dir.mkdir(parents=True, exist_ok=True)

    def log(msg):
        line = f"{dt.datetime.now().isoformat(timespec='seconds')} {msg}"
        print(line, flush=True)
        with open(log_dir / "loop.log", "a", **UTF8) as fh:
            fh.write(line + "\n")

    phases = waits = runs = 0
    start_prompt = a.start
    session = last_session = a.resume
    reason = ""
    current = proc = None
    try:
        while phases < a.max_phases:
            if stop_file.exists():
                reason = "stop requested"
                break
            before, start = git(wiki, "rev-parse", "HEAD"), time.time()
            runs += 1
            prompt, start_prompt = start_prompt or a.prompt, None
            cmd = command(a.agent, wiki, session, prompt, a.max_subagents)
            current = session
            if a.agent == "claude" and not session:
                current = str(uuid.uuid4())       # Claude Code prints its session id only at the end
                cmd += ["--session-id", current]
            account = agent_account(a.agent)
            before_account = last_account(log_dir / "loop.log", session) if session else None
            log(f"run {runs}: {'resume ' + session if session else 'new session'} ({a.agent}, account {account}, "
                f"open-file limit {nofile}"
                + (f", max subagents {a.max_subagents}" if a.max_subagents else "")
                + (", waits in session" if a.wait_in_session else "")
                + (", refreshes search index)" if a.refresh_search_index else ")")
                + (f", prompt {prompt!r}" if prompt != a.prompt else ""))
            log(f"program {cmd[0]}")
            if current:
                log(f"session {current}")
            if before_account and before_account != account:
                log(f"account changed for session {session}: {before_account} -> {account}")
            out_path = log_dir / f"{dt.datetime.now():%Y%m%d-%H%M%S}-run{runs}.out"
            with open(out_path, "w", **UTF8) as fh:
                proc = subprocess.Popen(cmd, cwd=wiki, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT,
                                        env=session_env(a.agent, a.max_subagents, a.wait_in_session,
                                                        a.refresh_search_index))
                for line in read_lines(proc):
                    fh.write(line)
                    fh.flush()
                    if current is None and '"thread.started"' in line:
                        current = parse_output("codex", line)[0]
                        if current:
                            log(f"session {current}")
                proc.wait()
            out = out_path.read_text(**UTF8)
            sid, final, error = parse_output(a.agent, out)
            session_used, session = session, None
            last_session = sid or session_used or last_session
            after, dirty = git(wiki, "rev-parse", "HEAD"), git(wiki, "status", "--porcelain")

            limited, reset = False, None
            if after == before:
                text = f"{error} {final}"
                no_credits = bool(NO_CREDITS.search(text))
                if a.agent == "codex":
                    # a team plan with no extra credits reports a full 5-hour window as "out of credits"
                    limited, reset = codex_limit(start, threshold=90 if no_credits else 99)
                if no_credits and not limited:
                    reason = f"out of credits, with no usage window full: {error or final}"[:200]
                    break
                if not limited and LIMIT_WORDS.search(text):
                    limited = True
                if limited and reset is None:
                    reset = parse_reset_text(text, dt.datetime.now().astimezone(), log)
            if after != before and not dirty:
                phases, waits = phases + 1, 0
                log(f"phase committed: {git(wiki, 'log', '-1', '--format=%h %s')}")
                for hook in a.after_phase:
                    with open(log_dir / "loop.log", "a") as fh:
                        rc = subprocess.run(hook, shell=True, cwd=wiki, stdin=subprocess.DEVNULL, stdout=fh,
                                            stderr=subprocess.STDOUT).returncode
                    log(f"after-phase {hook!r}: {'ok' if rc == 0 else f'failed with {rc}, continuing'}")
                if git(wiki, "status", "--porcelain"):
                    reason = "an --after-phase command left uncommitted changes"
                    break
                continue
            if limited:
                waits += 1
                if waits > 2:
                    reason = "usage limit again after 2 waits without a commit"
                    break
                if reset is None:
                    reset = int(time.time() + 3600 * a.fallback_wait_hours)
                    log(f"usage limit, reset time unknown: waiting {a.fallback_wait_hours} h")
                if reset - time.time() > 3600 * a.max_wait_hours:
                    reason = f"usage limit resets {dt.datetime.fromtimestamp(reset):%a %H:%M}, beyond --max-wait-hours"
                    break
                log(f"usage limit: waiting until {dt.datetime.fromtimestamp(reset + a.reset_margin):%a %H:%M}, then resuming")
                if not sleep_until(reset + a.reset_margin, stop_file):
                    reason = "stop requested while waiting"
                    break
                session = sid or session_used if a.agent != "custom" else None
                continue
            if dirty:
                reason = f"uncommitted changes after run {runs} ({len(dirty.splitlines())} paths)"
            elif proc.returncode:
                reason = f"agent exited with {proc.returncode}: {error or final}"[:300]
            else:
                reason = f"no new commit and no usage limit: {final}"[:300]
            break
        else:
            reason = f"{phases} phases committed (--max-phases)"
    except KeyboardInterrupt:
        reason = "interrupted (Ctrl-C)"
        last_session = current or last_session
    except (SystemExit, OSError) as e:         # the agent's program is gone or does not start, for example during an update
        reason = str(e)
        last_session = current or last_session
    finally:
        if proc and proc.poll() is None:
            end_agent(proc)
        signal.signal(signal.SIGINT, signal.SIG_IGN)       # the rest is quick, and says how to continue
    if last_session and a.agent != "custom" and git(wiki, "status", "--porcelain"):
        reason += f". Uncommitted work belongs to session {last_session}: continue with --continue or --resume {last_session}"
    log(f"stopped: {reason}")
    notify(f"{wiki.name}: stopped after {phases} phases. {reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
