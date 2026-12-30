#!/usr/bin/env python3
"""List or delete the agent sessions that continue_ingestion.py started in a wiki, once they are old.

  python3 prune_sessions.py WIKI [WIKI ...]                 # dry run: loop sessions idle for over 24 hours
  python3 prune_sessions.py WIKI --agent claude --hours 48  # one agent only, a different age
  python3 prune_sessions.py WIKI --interactive               # also interactive and app sessions in the wiki
  python3 prune_sessions.py WIKI --headless                  # also headless sessions with any other prompt
  python3 prune_sessions.py FOLDER --session ID              # only this session, of any kind (repeatable)
  python3 prune_sessions.py WIKI -v                         # list each session (-vv: with its name and first and last prompt)
  python3 prune_sessions.py WIKI --delete                   # delete them

A loop session is selected only if all of these hold:
  - it ran headless, as the loop runs it (`codex exec`, `claude -p`),
  - its folder is one of the WIKI folders or inside one,
  - its first prompt starts with "Continue ingestion" or "Ingest " (the loop's prompt or its --start request), in upper
    or lower case,
  - neither it nor any of its subagents has written anything within --hours. Keep --hours above the loop's
    --max-wait-hours (default 6): a loop waiting for a usage limit to reset resumes the same session.

--session selects only the session with that full ID (-v lists IDs). It may be of any kind, but the folder and age rules
still hold, and an open Claude Code session is still refused, as is one with transcripts in several project folders, and
an ID that both agents have (give --agent). If one of the named sessions cannot be selected, the script stops and
deletes nothing. Use it for ingestion done by hand, in a session that started in a parent folder of the wiki: pass that
folder.

A session keeps the folder it started in: after a wiki moves, pass its old path too (it need not exist).

--interactive also selects the interactive and app sessions in those folders (Codex in a terminal, VS Code or the
ChatGPT app; Claude Code in a terminal or VS Code), whatever their first prompt, by the same folder and age rules.
--headless also selects the other headless sessions in those folders (`codex exec`, `claude -p`, Agent SDK runs),
whatever their first prompt, by the same rules. A Claude Code session that is still open (listed in ~/.claude/sessions/
with a live process) is never selected. If that list, or an entry of it whose process lives, cannot be read, any session
may be the open one, so the script stops and deletes nothing. Codex keeps no such list: an open Codex window whose
session has been idle for --hours is selected, so close it first or raise --hours. Just before a session is deleted, the
script checks again that it is still there and not open, that nothing has written to it, that its subagents and files
are the same, and that no other project folder has a new transcript of it (once, before its first thread or file goes).
A session with a folder that cannot be read is kept.

Codex: the session, its subagents and its auto-review threads are deleted with `codex delete --force`, children first.
Subagent and auto-review threads whose session is already gone (deleted before this script followed them, or by other
means; 1,658 such auto-review threads had piled up by December 2026), or that name no session, are selected too, as
"orphan", by the same folder and age rules and without --interactive or --headless. While a thread that names no session
is recent, no session in the same WIKI folder counts as idle, as its session may be any of them. A thread that names two
sessions counts for both, and is deleted with the first of them that goes. Python before 3.14 cannot read a compressed
rollout (.zst), so a thread whose parent only such a rollout records names no session there: the script says how many.
If a thread cannot be deleted, those above it are kept. The script reads ~/.codex/state_5.sqlite (or $CODEX_HOME) and
the first line of the rollout of each auto-review thread, and of a subagent thread that the database links to no
session. It finds the codex program as continue_ingestion.py does, which must be in the same folder as this script.

Claude Code has no command to delete one session (`claude purge` deletes a whole project). The script deletes the
session's files under ~/.claude (or $CLAUDE_CONFIG_DIR): projects/<project>/<session>.jsonl, the projects/<project>/
<session>/ folder (subagents, tool results), and file-history/, session-env/ and tasks/ entries named after it. Those
entries stay if another project folder has a transcript with the same ID, which may still need them.

Identical copies live in the llm-wiki-zotero, llm-wiki-main and llm-wiki-zotero-chatgpt skills (the last is outside this
repository): change all three.
"""
import argparse
import collections
import contextlib
import functools
import itertools
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))      # python -I leaves it out
from continue_ingestion import codex_bin

PROMPTS = ("continue ingestion", "ingest ")
CODEX_HEADLESS = ("exec", "mcp")
SESSION_ID = re.compile(r"[A-Za-z0-9_-]+")
TRANSCRIPT = re.compile(r"([A-Za-z0-9_-]+)\.jsonl")      # only a plain ID: "...jsonl" would name the folder above
try:                                                      # what reading a damaged rollout can raise
    from compression import zstd as _zstd
    READ_ERRORS, ZSTD = (OSError, EOFError, ValueError, _zstd.ZstdError), True
except ImportError:                                       # Python before 3.14
    READ_ERRORS, ZSTD = (OSError, EOFError, ValueError), False


def is_loop_prompt(msg):
    return (msg or "").strip().lower().startswith(PROMPTS)


def real_folder(path):
    r"""The real path of a folder, without the \\?\ that Codex puts before it on Windows."""
    path = os.path.realpath(path)
    if os.name == "nt" and path.startswith("\\\\?\\"):
        path = "\\\\" + path[8:] if path[4:8].upper() == "UNC\\" else path[4:]
    return path


def stats_under(paths):
    """(path, os.stat()) of these files and of all files in these folders. Unlike rglob(), it raises if one cannot be read:
    what was written last may be in it."""
    def failed(e):
        if not isinstance(e, (FileNotFoundError, NotADirectoryError)):
            raise e
    for p in paths:
        for f in itertools.chain([p], (os.path.join(d, name) for d, _, names in os.walk(p, onerror=failed) for name in names)):
            try:
                st = os.stat(f)
            except (FileNotFoundError, NotADirectoryError):      # deleted a moment ago, or a link to nothing
                continue
            if stat.S_ISREG(st.st_mode):
                yield str(f), st


def size_of(paths):
    """Only to show it, so 0 if it cannot be read."""
    try:
        return sum(st.st_size for _, st in stats_under(paths))
    except OSError:
        return 0


def newest_mtime(paths):
    return max((st.st_mtime for _, st in stats_under(paths)), default=0)


class Session:
    """`last` decides whether it is old enough; `written` is when it was itself last written to. `state` is what the
    check just before deletion compares: for Codex each thread's last write, and that of the threads that name no session
    in its wiki, for Claude Code each file of the session with its time and size."""
    def __init__(self, agent, kind, sid, cwd, last, threads, paths, delete_ids=(), transcript=None, name=None, copies=1,
                 written=None, state=None):
        self.agent, self.kind, self.sid, self.cwd, self.last = agent, kind, sid, cwd, last
        self.transcript, self.name, self.copies = transcript, name, copies
        self.written, self.state = last if written is None else written, state
        self.threads, self.paths, self.delete_ids = threads, list(paths), list(delete_ids)


# ---------- Codex ----------

def open_rollout(path, mode="rb"):
    """The rollout file, or its zstd-compressed copy (Python 3.14+), opened for reading; None if neither opens."""
    if not path:                   # a thread that never wrote a rollout
        return None
    p = Path(path)
    try:
        if p.exists():
            return open(p, mode) if "b" in mode else open(p, mode, encoding="utf-8", errors="replace")
        z = Path(str(p) + ".zst")
        if z.exists():
            from compression import zstd
            return zstd.open(z, mode) if "b" in mode else zstd.open(z, mode, encoding="utf-8", errors="replace")
    except (OSError, ImportError):
        pass
    return None


def first_line(path):
    f = open_rollout(path)
    if f is None:
        return b""
    with f:
        try:
            return f.readline()
        except READ_ERRORS:        # damaged or cut short: like one that cannot be opened
            return b""


def is_prompt_text(t):
    """A prompt the person typed, not text the agent injects (instructions, environment, notices, commands)."""
    return bool(t) and not t.startswith(("<", "# AGENTS.md"))


def codex_prompts(path):
    """(first, last) prompt typed in a Codex session's rollout."""
    first = last = None
    f = open_rollout(path, "rt")
    if f is None:
        return None, None
    with f:
        try:
            for line in f:
                if '"user"' not in line:
                    continue
                try:
                    p = json.loads(line).get("payload") or {}
                except (ValueError, AttributeError):
                    continue
                if not isinstance(p, dict) or p.get("type") != "message" or p.get("role") != "user":
                    continue
                for x in p.get("content") or []:
                    t = (x.get("text") or "").strip() if isinstance(x, dict) else ""
                    if is_prompt_text(t):
                        first, last = first or t, t
        except READ_ERRORS:        # damaged or cut short: what was read so far
            pass
    return first, last


def rollout_state(path):
    """(file, time, size, inode) of the rollout that open_rollout() reads, or None if there is none."""
    for p in (path, path + ".zst") if path else ():
        try:
            st = os.stat(p)
        except OSError:
            continue
        return p, st.st_mtime_ns, st.st_size, st.st_ino
    return None


def rollout_parent(path):
    """The parent thread named in a thread's rollout. Raises ValueError if the rollout cannot be read or names none.
    The threads are read again before each deletion, so the answer is kept while the rollout stays the same file."""
    return _rollout_parent(path, rollout_state(path))


@functools.lru_cache(maxsize=None)
def _rollout_parent(path, state):
    try:
        parent = json.loads(first_line(path))["payload"]["parent_thread_id"]
    except (KeyError, TypeError):
        parent = None
    if not is_id(parent):
        raise ValueError(f"no parent thread in {path}")
    return parent


rollout_parent.cache_clear = _rollout_parent.cache_clear


def is_id(parent):
    """Whether a parent thread named in Codex's data is an ID, and not blank or of another type."""
    return isinstance(parent, str) and bool(parent.strip())


def spawn_parent(source):
    """The parent thread named in a spawned subagent's source, e.g. {"subagent":{"thread_spawn":{"parent_thread_id":…}}}."""
    try:
        spawn = (json.loads(source).get("subagent") or {}).get("thread_spawn") or {}
    except (ValueError, AttributeError):
        return None
    parent = spawn.get("parent_thread_id") if isinstance(spawn, dict) else None
    return parent if is_id(parent) else None


def codex_db():
    dbp = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "state_5.sqlite"
    if not dbp.exists():
        return None
    return sqlite3.connect(f"file:{urllib.parse.quote(str(dbp), safe='')}?mode=ro", uri=True)    # it may have a # or %


def compressed_only(path):
    """Whether a rollout is there only compressed, which this Python cannot read."""
    return not ZSTD and bool(path) and not Path(path).exists() and Path(path + ".zst").exists()


def codex_threads():
    """(rows of the threads by ID, the threads that each thread names as its parent, last write of each subagent or
    auto-review thread that names none and of the threads below it, function that lists the IDs of a thread and all
    below it, children first, and the threads whose compressed rollout this Python could not read).

    A subagent or auto-review thread names a parent in the database, in its source, and in its rollout, which is read
    for each auto-review thread (Codex records its parent there) and else only if nothing names a parent. Only IDs
    count. One that names two belongs to both sessions: it is deleted with the first of them that goes."""
    db, rows, edges = codex_db(), [], []
    if db:
        with contextlib.closing(db):
            cols = {r[1] for r in db.execute("pragma table_info(threads)")}
            rows = db.execute("select id, rollout_path, updated_at, source, cwd, first_user_message"
                              + (", name" if "name" in cols else ", null") + " from threads").fetchall()
            edges = db.execute("select parent_thread_id, child_thread_id from thread_spawn_edges").fetchall()
    info, parents, unread, compressed = {r[0]: r for r in rows}, {}, {}, set()
    for parent, child in edges:
        if is_id(parent):
            parents.setdefault(child, set()).add(parent)
    for tid, path, _, source, *_ in rows:
        if not source.startswith("{"):     # a session, not a subagent or auto-review thread
            continue
        named = parents.setdefault(tid, set())
        named.update({spawn_parent(source)} - {None})
        if '"guardian"' in source or not named:
            try:
                named.add(rollout_parent(path))
            except ValueError:
                if compressed_only(path):
                    compressed.add(tid)
        if not named:
            del parents[tid]
            unread[tid] = info[tid][2]
    children = {}
    for child, named in parents.items():
        for parent in sorted(named):
            children.setdefault(parent, []).append(child)

    def tree(tid, above=()):
        out, above = [], above + (tid,)
        for c in children.get(tid, []):
            if c in info and c not in above:       # a loop in the data names no more threads
                out += tree(c, above)
        return list(dict.fromkeys(out + [tid]))    # a thread below two threads of the tree: first under the first one
    unread = {t: max(info[i][2] for i in tree(t)) for t in unread}      # its subagents write for its unknown session too
    return info, parents, unread, tree, compressed


def same_wiki(in_wiki, a, b):
    """Whether folders a and b are in one of the same WIKI folders. in_wiki() gives the WIKI folders that a folder is in
    (or, in tests, True or False)."""
    ra, rb = in_wiki(a), in_wiki(b)
    return bool(ra and rb) if isinstance(ra, bool) or isinstance(rb, bool) else bool(set(ra) & set(rb))


def unknown_near(unread, info, in_wiki, cwd):
    """{thread: last write} of the threads that name no session in the same WIKI folder as `cwd`."""
    return {t: last for t, last in unread.items() if same_wiki(in_wiki, info[t][4], cwd)}


def codex_sessions(in_wiki, interactive=False, headless=False):
    info, parents, unread, tree, compressed = codex_threads()
    out = []
    unread = {t: last for t, last in unread.items() if in_wiki(info[t][4])}
    if unread:
        print(f"{len(unread)} subagent or auto-review threads name no session: until such a thread has been idle for --hours, "
              "no session in its WIKI folder counts as idle, and then it is selected as an orphan", file=sys.stderr)
    compressed = [t for t in compressed if in_wiki(info[t][4])]
    if compressed:
        print(f"{len(compressed)} rollouts are compressed (.zst), which Python {sys.version_info[0]}.{sys.version_info[1]} "
              "cannot read, so the session that each names is not known here: Python 3.14 or later reads them", file=sys.stderr)
    nears = {}                                     # one for each set of WIKI folders, shared by its sessions
    for tid, _, _, source, cwd, msg, name in info.values():
        if not in_wiki(cwd):
            continue
        if source.startswith("{"):          # subagent or auto-review thread: deleted with its session, if it has one
            if any(p in info for p in parents.get(tid, ())):
                continue
            kind = "orphan"
        elif source in CODEX_HEADLESS:
            kind = "loop" if is_loop_prompt(msg) else "headless" if headless else None
        else:
            kind = "interactive" if interactive else None
        if not kind:
            continue
        ids = tree(tid)
        paths = [p for i in ids if info[i][1] for p in (info[i][1], info[i][1] + ".zst") if Path(p).exists()]
        if in_wiki(cwd) not in nears:
            nears[in_wiki(cwd)] = unknown_near(unread, info, in_wiki, cwd)
        near = nears[in_wiki(cwd)]
        written = max(info[i][2] for i in ids)
        out.append(Session("codex", kind, tid, cwd, max([written, *near.values()]), len(ids), paths, ids,
                           transcript=info[tid][1], name=name or None, written=written,
                           state=({i: info[i][2] for i in ids}, near)))
    return out


def codex_in_use(s, cutoff, in_wiki, deleted=()):
    """Why a selected session must stay after all, or None. `in_wiki` is the rule by which it was selected, and `deleted`
    the threads that this run deleted with other sessions: a thread of two sessions goes with the first. If it may go,
    its threads to delete are set to those that are left."""
    info, parents, unread, tree, _ = codex_threads()
    if s.sid not in info or s.kind == "orphan" and any(p in info for p in parents.get(s.sid, ())):
        return "it is gone, or belongs to a session now"
    ids = [i for i in tree(s.sid) if i not in deleted]
    if ids != [i for i in s.delete_ids if i not in deleted]:     # also in another order: children must go first
        return "its subagent or auto-review threads have changed"
    unread = {t: last for t, last in unread.items() if in_wiki(info[t][4])}
    near = unknown_near(unread, info, in_wiki, s.cwd)
    # also a write in the second of the selection, which a cutoff with a fraction of a second would not see
    if any(info[i][2] >= cutoff for i in ids) or s.state and any(s.state[0].get(i) != info[i][2] for i in ids):
        return "written to since it was selected"
    if any(last >= cutoff for last in near.values()) or s.state and any(s.state[1].get(t) != last for t, last in near.items()):
        return "a thread that names no session in its wiki folder was written to, or appeared, since it was selected"
    s.delete_ids = ids
    return None


def codex_delete(s):
    """Delete the threads, children first, up to one that fails: without its parents a rerun could not find it.
    Returns the number that are left."""
    try:
        codex = codex_bin()
    except (SystemExit, OSError) as e:       # not found: a failure of this session, and the others go on
        print(e, file=sys.stderr)
        return len(s.delete_ids)
    for n, i in enumerate(s.delete_ids):
        try:
            r = subprocess.run([codex, "delete", "--force", i], capture_output=True, encoding="utf-8", errors="replace")
        except OSError as e:
            print(f"cannot run {codex} (set CODEX_BIN): {e}", file=sys.stderr)
            return len(s.delete_ids) - n
        if r.returncode:
            print(f"failed {i}, so the rest of {s.sid} was kept: {(r.stderr or r.stdout).strip()[:200]}", file=sys.stderr)
            return len(s.delete_ids) - n
    return 0


# ---------- Claude Code ----------

def claude_first_prompt(path):
    """(entrypoint, cwd, first prompt) from the head of a transcript; entrypoint is "sdk-cli" for `claude -p`."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for n, line in enumerate(f):
                if n > 200:
                    break
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if d.get("type") != "user" or d.get("isMeta"):
                    continue
                c = (d.get("message") or {}).get("content")
                if isinstance(c, list):
                    c = next((x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text"), "")
                return d.get("entrypoint"), d.get("cwd") or "", c if isinstance(c, str) else ""
    except OSError:
        pass
    return None, "", ""


def claude_prompts(path):
    """(first, last) prompt typed in a Claude Code transcript."""
    first = last = None
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"user"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if d.get("type") != "user" or d.get("isMeta") or d.get("isCompactSummary"):
                    continue
                c = (d.get("message") or {}).get("content")
                if isinstance(c, list):
                    if any(isinstance(x, dict) and x.get("type") == "tool_result" for x in c):
                        continue
                    c = "\n".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text")
                t = c.strip() if isinstance(c, str) else ""
                if is_prompt_text(t):
                    first, last = first or t, t
    except OSError:
        pass
    return first, last


def claude_name(path):
    """(name, generated) of a Claude Code session: the last name set with /rename or --name ("custom-title"), else
    the last title Claude Code generated ("ai-title", generated=True), else (None, False)."""
    custom = ai = None
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"custom-title"' not in line and '"ai-title"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if d.get("type") == "custom-title" and d.get("customTitle"):
                    custom = d["customTitle"]
                elif d.get("type") == "ai-title" and d.get("aiTitle"):
                    ai = d["aiTitle"]
    except OSError:
        pass
    return (custom, False) if custom else (ai, True) if ai else (None, False)


def process_alive(pid):
    """Whether a process runs. Not os.kill(pid, 0) on Windows: signal 0 is Ctrl+C there, which would interrupt it."""
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except PermissionError:
            pass                   # alive, owned by another user
        except OSError:
            return False
        return True
    import ctypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = ctypes.c_void_p
    h = k.OpenProcess(0x1000, False, pid)          # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ctypes.get_last_error() == 5        # access denied: alive, owned by another user
    code = ctypes.c_ulong()
    ok = k.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code))
    k.CloseHandle(ctypes.c_void_p(h))
    return not ok or code.value == 259             # STILL_ACTIVE


def claude_home():
    return Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude"))


def listed(folder):
    """The paths in a folder; none if there is no such folder. Unlike glob(), it raises if the folder cannot be read."""
    try:
        return [Path(folder, name) for name in os.listdir(folder)]
    except (FileNotFoundError, NotADirectoryError):
        return []


def a_pid(value):
    """A process ID from a registration (a number, or digits), else 0."""
    if isinstance(value, str) and value.isascii() and value.isdigit():
        value = int(value)
    return value if type(value) is int and 0 < value < 2 ** 31 else 0


def open_claude_sessions():
    """(ids of the Claude Code sessions whose process is alive, from the sessions/<pid>.json files it keeps; a file of a
    live process that names no session, or None). Claude Code may be rewriting a file, so the read is tried for 1 s."""
    ids, unread = set(), None
    for f in listed(claude_home() / "sessions"):
        if f.suffix != ".json":
            continue
        pids, sid = {a_pid(f.stem)}, None
        alive = lambda: any(process_alive(pid) for pid in pids if pid)     # the file's number or the one in it: either
        for _ in range(10):
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
                pids, sid = {a_pid(f.stem), a_pid(d.get("pid"))}, d.get("sessionId")
                sid = sid if isinstance(sid, str) and SESSION_ID.fullmatch(sid) else None   # no ID names no transcript
            except FileNotFoundError:              # closed a moment ago
                pids = set()
            except (OSError, ValueError, AttributeError):
                pass
            if sid or not alive():
                break
            time.sleep(0.1)
        if alive():
            if sid:
                ids.add(sid)
            else:
                unread = f
    return ids, unread


def claude_transcripts():
    """{session ID: its transcripts, one for each project folder that has it}."""
    out = collections.defaultdict(list)
    for project in listed(claude_home() / "projects"):
        if project.name.startswith("."):           # a hidden folder, such as a backup, as glob("projects/*") skipped it
            continue
        for t in listed(project):
            m = TRANSCRIPT.fullmatch(t.name)
            if m:
                out[m.group(1)].append(str(t))
    return out


def claude_last(transcript):
    """When a session or one of its subagents last wrote."""
    return newest_mtime([transcript, transcript[:-len(".jsonl")]])


def claude_files(paths):
    """{path: (time, size, inode)} of every file that deleting these paths removes."""
    return {p: (st.st_mtime_ns, st.st_size, st.st_ino) for p, st in stats_under(paths)}


def claude_sessions(in_wiki, interactive=False, headless=False):
    """(sessions, number skipped because they are open)."""
    home = claude_home()
    running, unread = open_claude_sessions()
    if unread:
        sys.exit(f"cannot read which session is open in {unread}, whose process is alive, so any Claude Code session may be "
                 "the open one. Nothing was deleted. Close that session and try again, or give --agent codex.")
    out, skipped = [], 0
    transcripts = claude_transcripts()
    for sid, t in ((sid, t) for sid, copies in transcripts.items() for t in copies):
        entry, cwd, prompt = claude_first_prompt(t)
        if not in_wiki(cwd):
            continue
        if (entry or "").startswith("sdk"):      # sdk-cli: `claude -p`; sdk-ts, sdk-py: Agent SDK
            kind = "loop" if entry == "sdk-cli" and is_loop_prompt(prompt) else "headless" if headless else None
        else:
            kind = "interactive" if interactive else None
        if not kind:
            continue
        folder, copies = t[:-len(".jsonl")], len(transcripts[sid])
        if sid in running:
            skipped += 1
            continue
        paths = [t, folder]
        if copies == 1:
            paths += [str(home / d / sid) for d in ("file-history", "session-env", "tasks")]
        paths = [p for p in paths if Path(p).exists()]
        try:
            last, files = claude_last(t), claude_files(paths)
        except OSError as e:
            print(f"kept {sid}: cannot tell when it was last written to: {e}", file=sys.stderr)
            continue
        threads = 1 + len(list(Path(folder, "subagents").glob("*.jsonl")))
        out.append(Session("claude", kind, sid, cwd, last, threads, paths, transcript=t, copies=copies, state=files))
    return out, skipped


def claude_in_use(s, cutoff):
    """Why a selected session must stay after all, or None."""
    try:
        running, unread = open_claude_sessions()
        if s.sid in running or unread:
            return f"cannot read which session is open in {unread}" if unread else "opened since it was selected"
        transcripts = claude_transcripts()[s.sid]
        if s.transcript not in transcripts:                  # perhaps moved to another project folder
            return "its transcript is gone"
        if len(transcripts) > s.copies:                      # which may need the entries that the two share
            return "another project folder has a new transcript with its ID"
        if claude_last(s.transcript) >= cutoff:
            return "written to since it was selected"
        if s.state is not None and claude_files(s.paths) != s.state:   # also a file restored with an old time, or one that went
            return "its files have changed since it was selected"
        return None
    except OSError as e:
        return str(e)


def claude_delete(s):
    """Delete the transcript last, and only if the rest is gone: without it a rerun could not find what is left."""
    failed = 0
    for p in s.paths[1:] + s.paths[:1]:
        if failed and p == s.paths[0]:
            print(f"kept {p}: close what uses the files above, or clear their read-only flag, and run the same "
                  "command again", file=sys.stderr)
            break
        try:
            shutil.rmtree(p) if Path(p).is_dir() else os.remove(p)
        except OSError as e:
            failed += 1
            print(f"failed {p}: {e}", file=sys.stderr)
    return failed


# ---------- main ----------

def named(found, ids, cutoff, hours):
    """The sessions that --session names, or exit: each must be in `found` and idle for long enough."""
    by_id = {s.sid: s for s in found}
    for i in ids:
        if i not in by_id:
            sys.exit(f"--session {i}: no session with this full ID can be selected in these folders. It may be open, or have "
                     "started in another folder (list the IDs with --interactive --headless -v). Nothing was deleted.")
        agents = {s.agent for s in found if s.sid == i}
        if len(agents) > 1:
            sys.exit(f"--session {i}: fits a session of each of {' and '.join(sorted(agents))}: give --agent. Nothing was deleted.")
        if by_id[i].copies > 1 or sum(s.sid == i for s in found) > 1:
            sys.exit(f"--session {i}: fits several transcripts. Nothing was deleted.")
        if by_id[i].last >= cutoff:
            sys.exit(f"--session {i}: written to within the last {hours:g} h (--hours). Nothing was deleted.")
    return [by_id[i] for i in dict.fromkeys(ids)]


def idle_hours(text):
    h = float(text)
    if not (math.isfinite(h) and h >= 0):          # nan would make every session old enough
        raise ValueError
    return h


def main(argv=None):
    if os.name == "nt" and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("wiki", nargs="+", help="wiki folder whose sessions to prune")
    ap.add_argument("--agent", choices=["codex", "claude", "all"], default="all")
    ap.add_argument("--hours", type=idle_hours, default=24, help="minimum idle time (default: %(default)s)")
    ap.add_argument("--interactive", action="store_true",
                    help="also select interactive and app sessions in the wikis, whatever their first prompt")
    ap.add_argument("--headless", action="store_true",
                    help="also select headless sessions in the wikis whose first prompt is not the loop's")
    ap.add_argument("--session", action="append", metavar="ID",
                    help="select only the session with this full ID, of any kind (repeatable)")
    ap.add_argument("--delete", action="store_true", help="delete; without it, only list what would be deleted")
    ap.add_argument("-v", "--verbose", action="count", default=0,
                    help="list every session, not only the totals; -vv also shows its name and first and last prompt")
    a = ap.parse_args(argv)

    roots = [real_folder(os.path.expanduser(w)) for w in a.wiki]

    def folder_id(path):  # one folder under two spellings (case, on macOS) is one WIKI folder
        try:
            st = os.stat(path)
            return st.st_dev, st.st_ino
        except OSError:                            # a folder that moved away: its spelling
            return path
    ids = {os.path.normcase(r): folder_id(r) for r in roots}

    @functools.lru_cache(maxsize=None)             # asked for each pair of a session and a thread that names none
    def in_wiki(cwd):
        """The WIKI folders that `cwd` is in, or none."""
        if not cwd:
            return frozenset()
        cwd = os.path.normcase(real_folder(cwd))
        return frozenset(i for r, i in ids.items() if cwd == r or cwd.startswith(r + os.sep))

    if a.session:
        a.interactive = a.headless = True
    found, open_ = [], 0
    if a.agent in ("codex", "all"):
        found += codex_sessions(in_wiki, a.interactive, a.headless)
    if a.agent in ("claude", "all"):
        try:
            sessions, open_ = claude_sessions(in_wiki, a.interactive, a.headless)
        except OSError as e:
            sys.exit(f"cannot tell which Claude Code sessions are open or old: {e}. Nothing was deleted.")
        found += sessions
    cutoff = time.time() - a.hours * 3600
    selected = sorted(named(found, a.session, cutoff, a.hours) if a.session else
                      (s for s in found if s.last < cutoff), key=lambda s: s.last)

    groups = {}
    for s in selected:
        g = groups.setdefault((s.agent, s.kind, real_folder(s.cwd)), [0, 0, 0])
        g[0] += 1
        g[1] += s.threads
        g[2] += size_of(s.paths)
    for (agent, kind, w), (n, m, b) in sorted(groups.items()):
        print(f"{agent:6s} {kind:11s} {n:5d} sessions {m:6d} threads {b / 1e9:6.2f} GB  {w}")
    kinds = ["named"] if a.session else ["loop"] + ["headless"] * a.headless + ["interactive"] * a.interactive
    kinds += ["orphan"] * (not a.session and any(s.kind == "orphan" for s in selected))
    what = kinds[0] if len(kinds) == 1 else " and ".join(kinds) if len(kinds) == 2 else \
        ", ".join(kinds[:-1]) + ", and " + kinds[-1]
    print(f"Total: {len(selected)} {what} sessions idle over {a.hours:g} h, "
          f"{sum(g[2] for g in groups.values()) / 1e9:.2f} GB. Kept {len(found) - len(selected)} "
          + ("other" if a.session else "recent") + " sessions"
          + (f" and {open_} open Claude Code sessions." if open_ else "."))
    if a.verbose:
        for s in selected:
            t = time.strftime("%Y-%m-%d %H:%M", time.localtime(s.written))
            print(f"  {s.agent:6s} {s.kind:11s} {s.sid}  last write {t}  {s.threads:4d} threads  {real_folder(s.cwd)}")
            if a.verbose > 1:
                name, generated = (s.name, False) if s.agent == "codex" else claude_name(s.transcript)
                print(f"      name: {' '.join(name.split())[:120] + (' (generated title)' if generated else '') if name else '(none)'}")
                first, last = (codex_prompts if s.agent == "codex" else claude_prompts)(s.transcript)
                for label, text in (("first", first), ("last", last)):
                    print(f"      {label} prompt: {' '.join((text or '(none)').split())[:120]}")
    if not a.delete:
        print("Dry run. Add --delete to delete them.")
        return 0

    failed = done = 0
    deleted = set()                                # Codex threads, of which one may belong to two sessions
    for n, s in enumerate(selected, 1):
        why = codex_in_use(s, cutoff, in_wiki, deleted) if s.agent == "codex" else claude_in_use(s, cutoff)
        if why:
            print(f"kept {s.sid}: {why}", file=sys.stderr)
            f = 1
        else:
            f = codex_delete(s) if s.agent == "codex" else claude_delete(s)
            if s.agent == "codex":
                deleted.update(s.delete_ids[:len(s.delete_ids) - f])
        failed += f
        done += not f
        if n % 20 == 0:
            print(f"  {n}/{len(selected)} sessions processed", flush=True)
    print(f"Deleted {done} of {len(selected)} sessions, {failed} items failed.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
