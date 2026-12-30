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

--session selects only the session with that full ID (-v lists IDs). It may be of any kind, but the folder and age
rules still hold, and an open Claude Code session is still refused. If one of the named sessions cannot be selected, the
script stops and deletes nothing. Use it for ingestion done by hand, in a session that started in a parent folder of the
wiki: pass that folder.

A session keeps the folder it started in: after a wiki moves, pass its old path too (it need not exist).

--interactive also selects the interactive and app sessions in those folders (Codex in a terminal, VS Code or the
ChatGPT app; Claude Code in a terminal or VS Code), whatever their first prompt, by the same folder and age rules.
--headless also selects the other headless sessions in those folders (`codex exec`, `claude -p`, Agent SDK runs),
whatever their first prompt, by the same rules. A Claude Code session that is still open (listed in
~/.claude/sessions/ with a live process) is never selected. Codex keeps no such list: an open Codex window whose session has been idle
for --hours is selected, so close it first or raise --hours.

Codex: the session, its subagents and its auto-review threads are deleted with `codex delete --force`, children first.
Subagent and auto-review threads whose session is already gone (deleted before this script followed them, or by other
means; 1,658 such auto-review threads had piled up by December 2026) are selected too, as "orphan", by the same
folder and age rules and without --interactive or --headless.
The script reads ~/.codex/state_5.sqlite (or $CODEX_HOME) and the first line of each auto-review rollout. It finds the
codex program as continue_ingestion.py does, which must be in the same folder as this script.

Claude Code has no command to delete one session (`claude purge` deletes a whole project). The script deletes the
session's files under ~/.claude (or $CLAUDE_CONFIG_DIR): projects/<project>/<session>.jsonl, the projects/<project>/
<session>/ folder (subagents, tool results), and file-history/, session-env/ and tasks/ entries named after it. Those
entries stay if another project folder has a transcript with the same ID, which may still need them.

Identical copies live in the llm-wiki-zotero, llm-wiki-main and llm-wiki-zotero-chatgpt skills: change all three.
"""
import argparse
import collections
import glob
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))      # python -I leaves it out
from continue_ingestion import codex_bin

PROMPTS = ("continue ingestion", "ingest ")
CODEX_HEADLESS = ("exec", "mcp")


def is_loop_prompt(msg):
    return (msg or "").strip().lower().startswith(PROMPTS)


def real_folder(path):
    r"""The real path of a folder, without the \\?\ that Codex puts before it on Windows."""
    path = os.path.realpath(path)
    if os.name == "nt" and path.startswith("\\\\?\\"):
        path = "\\\\" + path[8:] if path[4:8].upper() == "UNC\\" else path[4:]
    return path


def files_under(paths):
    for p in map(Path, paths):
        if p.is_dir():
            yield from (f for f in p.rglob("*") if f.is_file())
        elif p.exists():
            yield p


def size_of(paths):
    return sum(f.stat().st_size for f in files_under(paths))


def newest_mtime(paths):
    return max((f.stat().st_mtime for f in files_under(paths)), default=0)


class Session:
    def __init__(self, agent, kind, sid, cwd, last, threads, paths, delete_ids=(), transcript=None, name=None):
        self.agent, self.kind, self.sid, self.cwd, self.last = agent, kind, sid, cwd, last
        self.transcript, self.name = transcript, name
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
        return f.readline()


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
        for line in f:
            if '"user"' not in line:
                continue
            try:
                p = json.loads(line).get("payload") or {}
            except ValueError:
                continue
            if p.get("type") != "message" or p.get("role") != "user":
                continue
            for x in p.get("content") or []:
                t = (x.get("text") or "").strip() if isinstance(x, dict) else ""
                if is_prompt_text(t):
                    first, last = first or t, t
    return first, last


def guardian_parent(path):
    try:
        return json.loads(first_line(path) or b"{}").get("payload", {}).get("parent_thread_id")
    except ValueError:
        return None


def spawn_parent(source):
    """The parent thread named in a spawned subagent's source, e.g. {"subagent":{"thread_spawn":{"parent_thread_id":…}}}."""
    try:
        spawn = (json.loads(source).get("subagent") or {}).get("thread_spawn") or {}
    except (ValueError, AttributeError):
        return None
    return spawn.get("parent_thread_id") if isinstance(spawn, dict) else None


def codex_sessions(in_wiki, interactive=False, headless=False):
    home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    dbp = home / "state_5.sqlite"
    if not dbp.exists():
        return []
    db = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True)
    cols = {r[1] for r in db.execute("pragma table_info(threads)")}
    rows = db.execute("select id, rollout_path, updated_at, source, cwd, first_user_message"
                      + (", name" if "name" in cols else ", null") + " from threads").fetchall()
    info = {r[0]: r for r in rows}
    children, parent_of = {}, {}
    for parent, child in db.execute("select parent_thread_id, child_thread_id from thread_spawn_edges"):
        children.setdefault(parent, []).append(child)
        parent_of[child] = parent
    for tid, path, _, source, *_ in rows:
        if '"guardian"' in source:
            parent = guardian_parent(path)
            if parent:
                children.setdefault(parent, []).append(tid)
                parent_of[tid] = parent
        elif source.startswith("{") and tid not in parent_of:
            parent = spawn_parent(source)
            if parent:
                children.setdefault(parent, []).append(tid)
                parent_of[tid] = parent
    db.close()

    def tree(tid):        # children before parents
        out = []
        for c in children.get(tid, []):
            if c in info:
                out += tree(c)
        return out + [tid]

    out = []
    for tid, _, _, source, cwd, msg, name in rows:
        if not in_wiki(cwd):
            continue
        if source.startswith("{"):          # subagent or auto-review thread: deleted with its session, if it has one
            if parent_of.get(tid) in info:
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
        out.append(Session("codex", kind, tid, cwd, max(info[i][2] for i in ids), len(ids), paths, ids,
                           transcript=info[tid][1], name=name or None))
    return out


def codex_delete(s):
    try:
        codex = codex_bin()
    except (SystemExit, OSError) as e:       # not found: a failure of this session, and the others go on
        print(e, file=sys.stderr)
        return len(s.delete_ids)
    failed = 0
    for i in s.delete_ids:
        try:
            r = subprocess.run([codex, "delete", "--force", i], capture_output=True, encoding="utf-8", errors="replace")
        except OSError as e:
            print(f"cannot run {codex} (set CODEX_BIN): {e}", file=sys.stderr)
            return len(s.delete_ids)
        if r.returncode:
            failed += 1
            print(f"failed {i}: {(r.stderr or r.stdout).strip()[:200]}", file=sys.stderr)
    return failed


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


def open_claude_sessions(home):
    """Ids of the Claude Code sessions whose process is alive, from the sessions/<pid>.json files it keeps."""
    ids = set()
    for f in (home / "sessions").glob("*.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            alive = process_alive(int(d.get("pid") or f.stem))
        except (OSError, ValueError, TypeError, AttributeError):
            continue
        if alive and isinstance(d.get("sessionId"), str):
            ids.add(d["sessionId"])
    return ids


def claude_sessions(in_wiki, interactive=False, headless=False):
    """(sessions, number skipped because they are open)."""
    home = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude"))
    running = open_claude_sessions(home)
    out, skipped = [], 0
    transcripts = glob.glob(str(home / "projects" / "*" / "*.jsonl"))
    copies = collections.Counter(Path(t).stem for t in transcripts)
    for t in transcripts:
        entry, cwd, prompt = claude_first_prompt(t)
        if not in_wiki(cwd):
            continue
        if (entry or "").startswith("sdk"):      # sdk-cli: `claude -p`; sdk-ts, sdk-py: Agent SDK
            kind = "loop" if entry == "sdk-cli" and is_loop_prompt(prompt) else "headless" if headless else None
        else:
            kind = "interactive" if interactive else None
        if not kind:
            continue
        sid, folder = Path(t).stem, t[:-len(".jsonl")]
        if sid in running:
            skipped += 1
            continue
        paths = [t, folder]
        if copies[sid] == 1:
            paths += [str(home / d / sid) for d in ("file-history", "session-env", "tasks")]
        paths = [p for p in paths if Path(p).exists()]
        threads = 1 + len(glob.glob(os.path.join(folder, "subagents", "*.jsonl")))
        out.append(Session("claude", kind, sid, cwd, newest_mtime([t, folder]), threads, paths, transcript=t))
    return out, skipped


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
        if sum(s.sid == i for s in found) > 1:
            sys.exit(f"--session {i}: fits several transcripts. Nothing was deleted.")
        if by_id[i].last >= cutoff:
            sys.exit(f"--session {i}: written to within the last {hours:g} h (--hours). Nothing was deleted.")
    return [by_id[i] for i in dict.fromkeys(ids)]


def main(argv=None):
    if os.name == "nt" and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("wiki", nargs="+", help="wiki folder whose sessions to prune")
    ap.add_argument("--agent", choices=["codex", "claude", "all"], default="all")
    ap.add_argument("--hours", type=float, default=24, help="minimum idle time (default: %(default)s)")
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

    def in_wiki(cwd):
        if not cwd:
            return False
        cwd = os.path.normcase(real_folder(cwd))
        return any(cwd == r or cwd.startswith(r + os.sep) for r in map(os.path.normcase, roots))

    if a.session:
        a.interactive = a.headless = True
    found, open_ = [], 0
    if a.agent in ("codex", "all"):
        found += codex_sessions(in_wiki, a.interactive, a.headless)
    if a.agent in ("claude", "all"):
        sessions, open_ = claude_sessions(in_wiki, a.interactive, a.headless)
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
            t = time.strftime("%Y-%m-%d %H:%M", time.localtime(s.last))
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
    for n, s in enumerate(selected, 1):
        f = codex_delete(s) if s.agent == "codex" else claude_delete(s)
        failed += f
        done += not f
        if n % 20 == 0:
            print(f"  {n}/{len(selected)} sessions processed", flush=True)
    print(f"Deleted {done} of {len(selected)} sessions, {failed} items failed.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
