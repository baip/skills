#!/usr/bin/env python3
"""Ranked search over the wiki's pages (AGENTS.md §8.3), so a query reads the pages it needs instead of the
whole index.

  python3 -I tools/search.py TERM… [--phrase TEXT]… [--type source|project|concept|entity|topic|analysis]
                             [--folder PREFIX] [--kind DOC_KIND] [--depth full|partial|metadata-only] [-n 15]

Ranking is BM25 over each page's words, with the title, aliases, tags, authors, sponsor, program, filename and headings
counted extra. Every TERM argument is split into words; a page needs only some of them, and the count of query
words a page matched is printed (e.g. 3/4). `--phrase` (repeatable) requires its words in that order, case- and
whitespace-insensitively, and also ranks by them. Words are lowercased, split at hyphens, and plurals folded
('networks' finds 'network'); there is no other stemming and no embedding, so try synonyms and abbreviations.

Filters: `--type` keeps one page type; `--folder` keeps sources with a file (and topics or projects with a
`folders:` entry) under PREFIX, relative to the raw root; `--kind` keeps sources of one doc_kind; `--depth` keeps
sources read to that depth.

Output: one line per page (score, path, type, title; for sources the read depth), then the line that matches
best. Read-only; standard library only.

`--index-age` instead reports whether the qmd index (where it is set up) is behind the pages: when it was
updated, how many pages changed since, and whether to offer the user `qmd update && qmd embed`. Exit 0
fresh, 1 stale, 2 qmd not set up.
"""
import argparse
import math
import os
import re
import sys
from collections import Counter

sys.dont_write_bytecode = True  # no __pycache__ inside the wiki, which may be cloud-synced
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import wikimeta  # noqa: E402

TYPES = {"source": "sources", "project": "projects", "concept": "concepts", "entity": "entities", "topic": "topics",
         "analysis": "analyses"}
DEPTHS = ("full", "partial", "metadata-only")
WORD = re.compile(r"[^\W_]+")
CAMEL = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+")
WEIGHTS = {"title": 3, "head": 2, "meta": 2, "body": 1}  # repeats per occurrence (BM25F-lite)
K1, B = 1.2, 0.75
TITLE_BOOST = 1.5  # weight of the title-only BM25 term added to the whole-page one


def fold(w):
    """Lowercase plural folding, applied to pages and queries alike."""
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def words(text):
    return [fold(w) for w in WORD.findall(text.lower())]


def camel_words(name):
    """'behlerFourGenerations2021' -> behler, four, generations, 2021 (plus the whole key)."""
    return [fold(w.lower()) for w in CAMEL.findall(name)] + [name.lower()]


def flat(v):
    if isinstance(v, dict):
        return " ".join(str(x) for x in list(v.keys()) + list(v.values()))
    if isinstance(v, list):
        return " ".join(str(x) for x in v)
    return "" if v is None else str(v)


def squash(text):
    return " ".join(text.lower().split())


def heading(body):
    for line in body.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return ""


def title_of(name, page):
    return flat(page["fields"].get("title")) or heading(page["body"]) or name


def page_terms(name, fields, body):
    """(weighted term counts of the whole page, its weighted length, term counts of the title alone, its length).
    The title (title, aliases, first heading, filename) is also ranked on its own, so that a page named after the
    query outranks long pages that only mention it."""
    tf = Counter()
    title = (words(flat(fields.get("title"))) + words(flat(fields.get("aliases"))) + words(heading(body))
             + camel_words(name))
    meta = (words(flat(fields.get("tags"))) + words(flat(fields.get("authors"))) + words(flat(fields.get("venue")))
            + words(flat(fields.get("sponsor"))) + words(flat(fields.get("program"))) + words(flat(fields.get("doc_kind")))
            + words(flat(fields.get("project"))) + words(flat(fields.get("team"))) + words(flat(fields.get("doc_id"))))
    heads, rest = [], []
    for line in wikimeta.strip_code(body).splitlines():
        (heads if line.lstrip().startswith("#") else rest).append(line)
    for part, ws in (("title", title), ("meta", meta), ("head", words("\n".join(heads))),
                     ("body", words("\n".join(rest)))):
        for w in ws:
            tf[w] += WEIGHTS[part]
    tt = Counter(title)
    return tf, sum(tf.values()), tt, sum(tt.values())


def collections_of(page):
    f = page["fields"]
    v = f.get("files") if page["dir"] == "sources" else f.get("folders")
    if isinstance(v, dict):
        return [str(x) for x in v.values()]
    if isinstance(v, list):
        return [str(x) for x in v]
    return [str(v)] if v else []


def keep(page, a):
    if a.type and page["dir"] != TYPES[a.type]:
        return False
    if a.folder and not any(c.startswith(a.folder) for c in collections_of(page)):
        return False
    if getattr(a, "kind", None) and page["fields"].get("doc_kind") != a.kind:
        return False
    if a.depth and (page["dir"] != "sources" or page["fields"].get("read_depth") != a.depth):
        return False
    return True


def snippet(body, qwords, phrases, width=160):
    """The body line with the most distinct query words (a phrase counts double), trimmed around the first hit."""
    best, best_score = "", 0
    for line in wikimeta.strip_code(body).splitlines():
        s = line.strip()
        if not s or s.startswith("---") or s.startswith("# "):
            continue
        lw = set(words(s))
        score = len(lw & qwords) + 2 * sum(p in squash(s) for p in phrases)
        if score > best_score:
            best, best_score = s, score
    if len(best) <= width:
        return best
    low = best.lower()
    hits = [low.find(p) for p in phrases if p in squash(best)] + \
        [m.start() for m in WORD.finditer(low) if fold(m.group()) in qwords]
    start = max(0, min(hits) - width // 4) if hits else 0
    return ("…" if start else "") + best[start:start + width].strip() + "…"


def search(pages, terms, phrases=(), a=None, limit=15):
    """[(score, matched, name, page)] best first. pages: wikimeta.load_pages() output."""
    phrases = [squash(p) for p in phrases if p.strip()]
    query = words(" ".join(list(terms) + phrases))
    qset = set(query)
    docs = []
    for name, vs in pages.items():
        for page in vs:
            if a is None or keep(page, a):
                docs.append((name, page) + page_terms(name, page["fields"], page["body"]))
    if not docs or not qset:
        return []
    avg = sum(d[3] for d in docs) / len(docs)
    avg_t = sum(d[5] for d in docs) / len(docs) or 1
    df = Counter(w for d in docs for w in qset if d[2][w])

    def bm25(f, length, mean, idf):
        return idf * f * (K1 + 1) / (f + K1 * (1 - B + B * length / mean))

    out = []
    for name, page, tf, length, tt, tlen in docs:
        if phrases:
            text = squash(flat(page["fields"].get("title")) + " " + page["body"])
            if not all(p in text for p in phrases):
                continue
        score, matched = 0.0, 0
        for w in qset:
            if not tf[w]:
                continue
            matched += 1
            idf = math.log(1 + (len(docs) - df[w] + 0.5) / (df[w] + 0.5))
            score += bm25(tf[w], length, avg, idf) + (TITLE_BOOST * bm25(tt[w], tlen, avg_t, idf) if tt[w] else 0)
        if matched:
            out.append((score, matched, name, page))
    out.sort(key=lambda r: (-r[0], r[2]))
    return out[:limit]


# ---- --index-age: is the qmd index behind the pages? ---------------------------------------------------------

UNITS = [("mo", 2592000), ("min", 60), ("sec", 1), ("hr", 3600), ("s", 1), ("m", 60), ("h", 3600), ("d", 86400),
         ("w", 604800), ("y", 31536000)]


def parse_age(status):
    """(seconds since the index was updated, seconds of rounding) from `qmd status` text, or (None, None)."""
    m = re.search(r"^\s*Updated:\s*(.+?)\s*$", status, re.M)
    if not m:
        return None, None
    text = m.group(1).lower()
    if text.startswith(("just now", "now")):
        return 0, 60
    m = re.match(r"(\d+)\s*([a-z]+)\s+ago", text)
    if not m:
        return None, None
    for unit, secs in UNITS:
        if m.group(2) == unit or (len(unit) > 1 and m.group(2).startswith(unit)) or \
                (len(unit) == 1 and m.group(2)[0] == unit and not any(m.group(2).startswith(u) for u, _ in UNITS[:4])):
            return int(m.group(1)) * secs, secs
    return None, None


def index_age(root, status, now):
    """What the qmd index misses: age, pages on disk, pages indexed, pages changed since, hashes still to embed."""
    age, unit = parse_age(status)
    indexed = re.search(r"Total:\s*([\d,]+)\s+files? indexed", status)
    pending = re.search(r"([\d,]+)\s+(?:unique\s+)?(?:hashes|documents?|files?|chunks?)\s+need", status)
    since = None if age is None else now - age - unit
    pages = changed = 0
    for d in wikimeta.DIRS:
        try:
            entries = os.scandir(os.path.join(root, d))
        except FileNotFoundError:
            continue
        for e in entries:
            if e.name.endswith(".md") and e.is_file():
                pages += 1
                if since is not None and e.stat().st_mtime > since:
                    changed += 1
    return dict(age=age, pages=pages, changed=changed,
                indexed=int(indexed.group(1).replace(",", "")) if indexed else None,
                pending=int(pending.group(1).replace(",", "")) if pending else 0)


def age_text(seconds):
    for unit, secs in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= secs:
            n = seconds // secs
            return f"{n} {unit}{'s' if n != 1 else ''}"
    return "under a minute"


def report_index_age(root="."):
    """Print whether the qmd index is behind the pages. Exit 0 fresh, 1 stale, 2 qmd not set up."""
    import shutil, subprocess, time
    qmd = shutil.which("qmd")  # run this path: on Windows npm installs qmd.cmd, which subprocess does not find by name
    if os.name == "nt":  # there which() looks first in the current folder, which may be a wiki
        files = (os.path.join(d.strip('"'), "qmd" + e) for d in os.environ.get("PATH", "").split(";") if d for e in (".exe", ".cmd"))
        qmd = next(filter(os.path.isfile, files), None)
    if not qmd or not os.path.exists(os.path.join(root, ".qmd")):
        print("qmd is not set up in this wiki: search with tools/search.py")
        return 2
    try:
        status = subprocess.run([qmd, "status"], cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=120, check=True).stdout
    except (OSError, subprocess.SubprocessError) as e:
        print(f"qmd status failed ({e}): search with tools/search.py")
        return 2
    r = index_age(root, status, time.time())
    gap = (r["indexed"] is not None and r["indexed"] != r["pages"])
    stale = r["age"] is None or r["changed"] or r["pending"] or gap
    when = "at an unknown time" if r["age"] is None else f"{age_text(r['age'])} ago"
    parts = [f"qmd index updated {when}", f"{r['indexed'] if r['indexed'] is not None else '?'} of {r['pages']} pages indexed",
             f"{r['changed']} pages changed since"]
    if r["pending"]:
        parts.append(f"{r['pending']} still to embed")
    print(", ".join(parts) + ".")
    if not stale:
        print("Fresh: qmd covers every page.")
        return 0
    todo = max(r["changed"], r["pending"], abs((r["indexed"] or 0) - r["pages"]) if gap else 0)
    est = f", roughly {max(1, round(todo / 60))} min to embed" if todo else ""
    shell = " (in Windows PowerShell: `qmd update; if ($LASTEXITCODE -eq 0) { qmd embed }`)" if os.name == "nt" else ""
    print(f"Stale: offer the user `qmd update && qmd embed`{shell}{est}. Until it runs, search with tools/search.py, "
          "which reads the pages themselves. `qmd cleanup` is only for now and then.")
    return 1


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("terms", nargs="*", help="search words (any order; a page needs only some)")
    ap.add_argument("--phrase", action="append", default=[], help="exact phrase the page must contain")
    ap.add_argument("--type", choices=sorted(TYPES))
    ap.add_argument("--folder", help="raw-root path prefix of a source's files (or a topic's or project's folders:)")
    ap.add_argument("--kind", help="doc_kind of sources")
    ap.add_argument("--depth", choices=DEPTHS)
    ap.add_argument("-n", type=int, default=15, help="results to show (default 15)")
    ap.add_argument("--index-age", action="store_true",
                    help="report whether the qmd index is behind the pages, and whether to offer a refresh")
    a = ap.parse_args()
    if a.index_age:
        return report_index_age()
    if not a.terms and not a.phrase:
        ap.error("give search words or --phrase")
    pages = wikimeta.load_pages()
    hits = search(pages, a.terms, a.phrase, a, a.n)
    nq = len(set(words(" ".join(a.terms + a.phrase))))
    if not hits:
        print("no matches")
        return 1
    for score, matched, name, page in hits:
        f = page["fields"]
        kind = page["dir"][:-1] if page["dir"] != "entities" else "entity"
        kind = "analysis" if page["dir"] == "analyses" else kind
        depth = f" · {f.get('read_depth')}" if page["dir"] == "sources" and f.get("read_depth") else ""
        title = title_of(name, page)
        print(f"{score:6.1f}  {page['dir']}/{name}.md  [{kind}{depth}] {title}  ({matched}/{nq})")
        snip = snippet(page["body"], set(words(" ".join(a.terms + a.phrase))), [squash(p) for p in a.phrase])
        if snip:
            print(f"        {snip}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
