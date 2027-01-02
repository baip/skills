#!/usr/bin/env python3
"""funding-monitor: scan research funding channels, score against a profile, write a digest.

Standard library only on Python 3.11+. On Python 3.8 to 3.10, install tomli (the same TOML
parser, packaged separately) or run with a newer Python through uv.

Subcommands
  init   copy the profile template to a new profile file
  plan   print the monitoring plan (what is monitored, by what means, how often)
  check  test that each machine-readable channel is reachable and parseable
  scan   fetch, dedupe, score, and write Markdown + JSON

Profile lookup: --profile PATH if given, otherwise $FUNDING_MONITOR_PROFILE if set. A profile
named in one of these ways must exist, or the command stops with an error. With neither, the
first of these that exists is used:
  ~/.config/funding-monitor/profile.toml, ./profile.toml, <skill>/config/profile.toml

API keys come from environment variables named in the profile (never from the profile itself):
  SAM_API_KEY, SIMPLER_API_KEY by default. A ~/.config/funding-monitor/.env file with
  KEY=value lines is also read if present.

Exit status
  0  finished (scan: <out-dir>/funding-scan-<date>.md and .json written)
  1  error, for example no profile found or a file that could not be written
  2  no channel could be reached, usually a sandbox without network (see references/agents.md)
  3  scan refused: the profile still has is_template = true

Examples
  python3 scan.py init --out ~/.config/funding-monitor/profile.toml
  python3 scan.py plan
  python3 scan.py check
  python3 scan.py scan --since-days 8 --details --out-dir ./out
  cd ~/funding-monitor && python3 <skill-dir>/scripts/scan.py scan --details --state ./state.json --out-dir ./out
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as dt
import email.utils
import errno
import gzip
import hashlib
import html
import http.client
import json
import os
import re
import shutil
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from html.parser import HTMLParser
from pathlib import Path

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:
    try:
        import tomli as tomllib  # the same parser, packaged for Python 3.8 to 3.10
    except ModuleNotFoundError:
        sys.exit(
            "funding-monitor needs a TOML parser: Python 3.11+ has one built in (tomllib).\n"
            f"This is Python {sys.version.split()[0]}. Either install the backport for this Python:\n"
            "    python3 -m pip install --user tomli\n"
            "or run the script with a newer Python, for example through uv:\n"
            f"    uv run --python 3.11 {os.path.abspath(__file__)} ...")

HERE = Path(__file__).resolve().parent
SKILL_DIR = HERE.parent
TEMPLATE = SKILL_DIR / "config" / "profile.template.toml"
USER_DIR = Path.home() / ".config" / "funding-monitor"
UA = "funding-monitor/2.0 (+research funding scan; contact in profile)"
TIMEOUT = 40
PAGES_MARKER = ".funding-monitor-pages"

GG_SEARCH = "https://api.grants.gov/v1/api/search2"
GG_FETCH = "https://api.grants.gov/v1/api/fetchOpportunity"
GG_VIEW = "https://www.grants.gov/search-results-detail/{id}"
SIMPLER_SEARCH = "https://api.simpler.grants.gov/v1/opportunities/search"
SAM_SEARCH = "https://api.sam.gov/opportunities/v2/search"
SAM_PTYPES = {"o": "Solicitation", "k": "Combined synopsis/solicitation", "p": "Presolicitation",
              "r": "Sources sought", "s": "Special notice", "a": "Award notice"}

MEANS_LABEL = {
    "api": "API query",
    "rss": "RSS feed",
    "web": "Web page check (link scraping)",
    "sitemap": "Sitemap check (new or updated pages)",
    "page": "Program page watch (reports changes)",
    "browser": "Web page check (headless browser rendering)",
    "browser-watch": "Rendered page watch (reports changes)",
    "email": "Email (newsletter or list)",
    "alert": "Email alert from a saved search at the provider",
    "manual": "Manual check (no automation possible)",
    "browser-check": "Check in your own browser (the site blocks scripts)",
}


def _today() -> dt.date:
    """Today's date. Every date comparison goes through here, so tests can fix the date."""
    return dt.date.today()


def _now() -> dt.datetime:
    return dt.datetime.now()


# ------------------------------------------------------------------ profile and env
def find_profile(explicit: Path | None) -> Path:
    named = explicit or (Path(os.environ["FUNDING_MONITOR_PROFILE"]) if os.environ.get("FUNDING_MONITOR_PROFILE") else None)
    if named:  # a mistyped path must not fall back to another profile
        if named.expanduser().exists():
            return named.expanduser()
        sys.exit(f"No profile at {named}")
    cands = [USER_DIR / "profile.toml", Path("profile.toml"), SKILL_DIR / "config" / "profile.toml"]
    for c in cands:
        if c and c.expanduser().exists():
            return c.expanduser()
    sys.exit("No profile found. Run setup (see SKILL.md) or: scan.py init --out ~/.config/funding-monitor/profile.toml")


def load_profile(path: Path) -> dict:
    prof = tomllib.loads(path.read_text(encoding="utf-8"))
    prof.setdefault("channel", [])
    return prof


CREDENTIALS_FILE = SKILL_DIR / "config" / "credentials.toml"


def _read_dotenv() -> dict:
    f = USER_DIR / ".env"
    out = {}
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def resolve_secret(name: str) -> tuple[str | None, str]:
    """Return (value, source) for a credential, trying host-neutral delivery forms in order.
    The value is never logged or printed. See config/credentials.toml."""
    v = os.environ.get(name)
    if v:
        return v.strip(), "environment variable"
    candidates = []
    if os.environ.get(f"{name}_FILE"):
        candidates.append((Path(os.environ[f"{name}_FILE"]).expanduser(), f"file from {name}_FILE"))
    if os.environ.get("CREDENTIALS_DIRECTORY"):
        candidates.append((Path(os.environ["CREDENTIALS_DIRECTORY"]) / name, "systemd credentials directory"))
    candidates.append((Path("/run/secrets") / name.lower(), "/run/secrets mount"))
    for path, label in candidates:
        try:
            if path.is_file():
                val = path.read_text(encoding="utf-8").strip()
                if val:
                    return val, label
        except OSError:
            continue
    val = _read_dotenv().get(name)
    if val:
        return val, "~/.config/funding-monitor/.env"
    return None, "not found"


def get_secret(name: str) -> str | None:
    return resolve_secret(name)[0]


def load_credential_specs() -> list[dict]:
    if CREDENTIALS_FILE.exists():
        return tomllib.loads(CREDENTIALS_FILE.read_text(encoding="utf-8")).get("credential", [])
    return []


# ------------------------------------------------------------------ http helpers
# A blocked network should cost seconds, not minutes. Retries with back-off happen only once
# something has succeeded in this run. A host is skipped for the rest of the run only after all
# three tries of a request to it fail (a failed robots.txt request never counts), and after three
# different hosts fail with nothing reached, every request fails fast. A host that this agent's own
# network refuses (its proxy answers the tunnel request with 403, for example) is recorded apart,
# because the site itself may be up: the user can still check it in their own browser.
_NET = {"any_success": False, "down_hosts": set(), "refused_hosts": {}, "misses": {}, "chain_completed": set(),
        "hinted": set()}
_REFUSAL_RX = re.compile(r"Tunnel connection failed: (403|405|407|451)\b")
REFUSED_NOTE = "refused by this agent's network"


# Some sites put a bot-protection service in front of their pages. scan.py identifies itself
# honestly and does not try to get past these. It recognises the challenge pages, so they are
# reported as blocked and handed to the agent, whose own browser tool may load them, instead of being
# parsed as content. Incapsula answers 200 with a challenge, so status alone is not enough.
# Whether a site answers with one depends on the network the request comes from.
# Normal pages behind these services carry some of the same names, so the markers are narrow:
# Cloudflare's bot-detection script (/cdn-cgi/challenge-platform/scripts/jsd/) sits on ordinary
# pages, and Incapsula injects _Incapsula_Resource into every page it serves.
_BLOCK_MARKERS = [
    ("Cloudflare challenge", re.compile(rb"<title>Just a moment\.\.\.</title>|Attention Required! \| Cloudflare|_cf_chl_opt|/cdn-cgi/challenge-platform/h/", re.I)),
    ("Imperva Incapsula challenge", re.compile(rb"Incapsula incident ID", re.I)),
    ("Akamai access denial", re.compile(rb"<title>Access Denied</title>[\s\S]{0,800}(errors\.edgesuite\.net|Reference&#32;&#35;|Reference \d)", re.I)),
]
_INCAPSULA_SMALL = re.compile(rb"_Incapsula_Resource", re.I)  # a challenge only in a small body
# The "One moment, please..." page names no vendor, so it is reported by its title. Its script and
# ids change with every visit. A normal page can have this title or quote this sentence, so the title,
# the sentence as the whole text of an element, and the absence of any link must all hold.
_ONE_MOMENT = (re.compile(rb"<html\b", re.I), re.compile(rb"<title>\s*One moment, please\.\.\.\s*</title>", re.I),
               re.compile(rb">\s*Please wait while your request is being verified\.\.\.\s*<", re.I))


class BlockedError(urllib.error.URLError):
    """The site answered with a bot-protection page instead of the content."""


class NetworkRefusedError(urllib.error.URLError):
    """The agent's own network (usually its outbound proxy) refused to connect to the host.
    The site may be up and reachable from the user's own browser."""


def _refusal(host: str, e: BaseException | None = None) -> NetworkRefusedError:
    m = _REFUSAL_RX.search(str(getattr(e, "reason", e))) if e is not None else None
    if m:
        _NET["refused_hosts"][host] = m.group(1)
    code = f" (proxy answered {_NET['refused_hosts'][host]})" if _NET["refused_hosts"].get(host) else ""
    return NetworkRefusedError(f"{host} {REFUSED_NOTE}{code}. The site may be up: check it in your own browser")


# Optional per-channel request headers, OFF by default. A channel may set `headers = "browser-navigation"`
# (a named preset) or a TOML table of header names and values. The preset sends the headers a browser
# sends for a normal page visit, for a site whose bot filter refuses a bare script request but accepts
# a plain page request. It does not run JavaScript, solve challenges or hide where requests come from,
# and a challenge or denial page is still reported as blocked. Only the user may turn it on for a
# channel. See references/channels.md ("Optional request headers").
HEADER_PRESETS = {
    "browser-navigation": {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
    },
}


def _channel_headers(ch: dict) -> dict | None:
    """Headers a channel asks for, or None (the default: scan.py's own honest User-Agent)."""
    h = ch.get("headers")
    if not h:
        return None
    if isinstance(h, str):
        if h not in HEADER_PRESETS:
            raise ValueError(f"{ch.get('id', '?')}: unknown headers preset {h!r} (known: {', '.join(HEADER_PRESETS)})")
        return dict(HEADER_PRESETS[h])
    return {str(k): str(v) for k, v in dict(h).items()}


def _blocked_by(body: bytes) -> str:
    if len(body) > 150_000:  # challenge pages are small; real pages may mention these words
        return ""
    for name, rx in _BLOCK_MARKERS:
        if rx.search(body):
            return name
    if len(body) < 10_000 and _INCAPSULA_SMALL.search(body):
        return "Imperva Incapsula challenge"
    if all(rx.search(body) for rx in _ONE_MOMENT) and not re.search(rb"<a\s", body, re.I):
        return '"One moment, please..." verification page'
    return ""


# Some servers send their own certificate without the intermediate certificate that links it to a
# trusted root. Browsers fill the gap from the certificate's "CA Issuers" address (Authority
# Information Access, AIA), and Python does not, so verification fails with "unable to get local
# issuer certificate". scan.py does what a browser does: it reads the server certificate once
# without trusting it, downloads the intermediate from its CA Issuers address, and retries with
# that intermediate added to the usual trust store. Partial chains are switched off for the retry,
# so the connection still verifies only if the intermediate chains up to a root the system already
# trusts. Nothing is sent to the server on the untrusted read. Verification is never turned off.
_TLS_CTX: dict = {}  # host -> SSLContext with the fetched intermediate, or None when repair failed
_CA_ISSUERS_OID = bytes.fromhex("06082b06010505073002")  # id-ad-caIssuers, 1.3.6.1.5.5.7.48.2


def _missing_intermediate(e: BaseException) -> bool:
    err = getattr(e, "reason", e)
    return isinstance(err, ssl.SSLCertVerificationError) and getattr(err, "verify_code", 0) in (20, 21)


def _peer_cert_der(host: str, port: int = 443) -> bytes:
    """The server's own certificate, read through the HTTPS proxy when one is set."""
    raw = ssl.create_default_context()
    raw.check_hostname = False
    raw.verify_mode = ssl.CERT_NONE  # only to read the certificate; no request is sent
    proxy = urllib.request.getproxies().get("https")
    if proxy and not urllib.request.proxy_bypass(host):
        pu = urllib.parse.urlsplit(proxy if "://" in proxy else "http://" + proxy)
        conn = http.client.HTTPSConnection(pu.hostname, pu.port or 80, context=raw, timeout=TIMEOUT)
        hdrs = {}
        if pu.username:
            cred = f"{urllib.parse.unquote(pu.username)}:{urllib.parse.unquote(pu.password or '')}"
            hdrs["Proxy-Authorization"] = "Basic " + base64.b64encode(cred.encode()).decode()
        conn.set_tunnel(host, port, headers=hdrs)
    else:
        conn = http.client.HTTPSConnection(host, port, context=raw, timeout=TIMEOUT)
    try:
        conn.connect()
        return conn.sock.getpeercert(binary_form=True) or b""
    finally:
        conn.close()


def _ca_issuer_urls(der: bytes) -> list[str]:
    urls, i = [], 0
    while (i := der.find(_CA_ISSUERS_OID, i)) >= 0:
        j = i + len(_CA_ISSUERS_OID)
        if der[j:j + 1] == b"\x86" and der[j + 1] < 0x80:  # uniformResourceIdentifier, short length
            u = der[j + 2:j + 2 + der[j + 1]].decode("ascii", "replace")
            if u.startswith(("http://", "https://")):
                urls.append(u)
        i = j
    return urls


def _complete_chain(host: str) -> bool:
    _TLS_CTX[host] = None
    try:
        urls = _ca_issuer_urls(_peer_cert_der(host))
        ctx = ssl.create_default_context()
        ctx.verify_flags &= ~getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", 0)  # must reach a trusted root
        added = 0
        for u in urls[:2]:
            req = urllib.request.Request(u, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                data = r.read(65537)
            if len(data) > 65536:
                continue
            pem = data.decode("ascii", "replace") if b"-----BEGIN CERTIFICATE-----" in data else ssl.DER_cert_to_PEM_cert(data)
            try:
                ctx.load_verify_locations(cadata=pem)
                added += 1
            except ssl.SSLError:
                continue  # not a single certificate (for example a PKCS#7 bundle)
        if added:
            _TLS_CTX[host] = ctx
    except Exception:  # noqa: BLE001
        pass
    return _TLS_CTX[host] is not None


# An outbound proxy that opens the TLS connection itself can meet the same incomplete chain. Some
# proxies then close the connection without an answer, so there is no certificate error here and the
# repair above never starts. Many other faults end a connection this way too, so the message only
# names the possibility and where to find the test for it.
_NO_ANSWER = (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, ssl.SSLEOFError, ssl.SSLZeroReturnError)
PROXY_HINT = ("The proxy may have rejected an incomplete certificate chain. "
              "To confirm, see references/channels.md")


def _tld(host: str) -> str:
    """The last part of a host name. When three hosts give no answer, the network counts as down only for
    hosts with the same endings, because .gov sites, for example, can refuse a whole address range."""
    return host.split(":")[0].rsplit(".", 1)[-1]


class DamagedAnswer(http.client.HTTPException):
    """The compressed data of an answer is damaged or cut short. Another try may bring all of it."""


def _decompress(body: bytes, headers=None) -> bytes:
    """The answer without its gzip compression. urllib asks for uncompressed answers, but some servers
    compress now and then all the same. The first bytes tell, also for a sitemap stored as .xml.gz,
    which can arrive compressed twice."""
    for _ in range(2):
        if not body.startswith(b"\x1f\x8b\x08"):
            break
        try:
            body = gzip.decompress(body)
        except (OSError, EOFError, zlib.error) as e:
            raise DamagedAnswer(f"the gzip-compressed answer is damaged or cut short ({e})") from e
    other = {x.strip().lower() for x in ((headers.get("Content-Encoding") if headers else "") or "").split(",")}
    if body and (other := sorted(other & {"br", "compress", "deflate", "zstd"})):
        raise ValueError(f"the server sent a compressed answer that scan.py cannot read (Content-Encoding: {', '.join(other)})")
    return body


def _request(url: str, data: dict | None = None, headers: dict | None = None, timeout: int = TIMEOUT,
             mark_down: bool = True, attempts: int = 3) -> bytes:
    hdrs = {"User-Agent": UA}
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        hdrs["Content-Type"] = "application/json"
    hdrs.update(headers or {})
    host = urllib.parse.urlsplit(url).netloc
    if host in _NET["refused_hosts"]:
        raise _refusal(host)
    if host in _NET["down_hosts"]:
        raise urllib.error.URLError(f"{host} could not be reached earlier in this run"
                                    + (f". {PROXY_HINT}" if host in _NET["hinted"] else ""))
    unreached = _NET["down_hosts"] | set(_NET["misses"])
    if not _NET["any_success"] and len(unreached) >= 3 and _tld(host) in {_tld(h) for h in unreached}:
        raise urllib.error.URLError("network unreachable: no host could be reached in this run")
    last = None
    tries = 0
    cut = False  # whether an answer arrived damaged or in part, so the host is not down
    for attempt in range(attempts):
        tries += 1
        # Each try needs a new Request. urllib changes the one it sends through a proxy, and used a third
        # time it goes to port 80 of the site, unencrypted, with any API key in it.
        req = urllib.request.Request(url, data=body, headers=hdrs, method="POST" if body else "GET")
        answered = False
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=_TLS_CTX.get(host)) as r:
                answered = _NET["any_success"] = True
                out = r.read()
            out = _decompress(out, getattr(r, "headers", None))
            who = _blocked_by(out)
            if who:
                raise BlockedError(f"blocked by bot protection ({who})")
            return out
        except BlockedError:
            raise
        except urllib.error.HTTPError as e:
            _NET["any_success"] = True  # the server answered, so the network works
            if e.code in (403, 429, 503):
                try:
                    e.body = e.read()  # kept for the caller, because it can be read only once
                    e.body = _decompress(e.body, e.headers)
                    who = _blocked_by(e.body)
                except Exception:  # noqa: BLE001
                    who = ""
                if who:
                    raise BlockedError(f"HTTP {e.code}, blocked by bot protection ({who})") from e
            if e.code in (400, 401, 403, 404, 422, 429):
                raise
            last = e
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as e:
            last = e
            cut = cut or answered and not isinstance(e, TimeoutError)
            if _REFUSAL_RX.search(str(getattr(e, "reason", e))):
                # A policy answer from the agent's own network, not a transient failure: no retry.
                raise _refusal(host, e) from e
            if _missing_intermediate(e) and host not in _TLS_CTX:
                _NET["any_success"] = True  # the server answered, so the network works
                if _complete_chain(host):
                    _NET["chain_completed"].add(host)
                    continue  # retry at once with the completed chain
            if not _NET["any_success"]:
                if mark_down:
                    _NET["misses"][host] = _NET["misses"].get(host, 0) + 1
                break  # nothing has worked yet: likely a blocked network, so do not wait
        if attempt < attempts - 1:
            time.sleep(2 * (attempt + 1))
    why = getattr(last, "reason", last)
    # When several hosts failed and none answered, the network itself is the likely cause: no hint.
    hint = (isinstance(why, _NO_ANSWER) and not answered and url.lower().startswith("https:")
            and req.host != host  # urllib puts the proxy's address here when it used one
            and (_NET["any_success"] or not unreached - {host}))
    # Mark a host down only after all three tries failed, and never because of a side request
    # such as robots.txt, so one failed request does not take a site offline for the run.
    if mark_down and max(tries, _NET["misses"].get(host, 0)) >= 3 and not cut and not isinstance(last, urllib.error.HTTPError):
        _NET["down_hosts"].add(host)
        if hint:
            _NET["hinted"].add(host)
    if hint:
        raise urllib.error.URLError(f"{why}. {PROXY_HINT}") from last
    raise last  # type: ignore[misc]


def _json(url, data=None, headers=None):
    return json.loads(_request(url, data, headers))


def _clean(s: str | None) -> str:
    if not s:
        return ""
    return re.sub(r"\s+", " ", re.sub(r"<[a-zA-Z/!?][^>]*>", " ", html.unescape(s))).strip()


def _parse_date(s: str | None) -> dt.date | None:
    s = (s or "").strip()
    if not s:
        return None
    try:  # RFC 822 dates in RSS
        return email.utils.parsedate_to_datetime(s).date()
    except (TypeError, ValueError, IndexError):
        pass
    for fmt in ("%m/%d/%Y", "%b %d, %Y", "%B %d, %Y"):
        try:
            return dt.datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
    try:
        return dt.date.fromisoformat(m.group(1)) if m else None
    except ValueError:  # an impossible date, such as 2027-02-30
        return None


def _rec(**kw) -> dict:
    base = {"source": "", "channel": "", "uid": "", "id": "", "number": "", "title": "", "agency": "",
            "agency_code": "", "status": "", "doc_type": "", "posted": "", "close": "", "url": "",
            "text": "", "evidence": ""}
    base.update(kw)
    base["title"] = html.unescape(base["title"] or "")
    for k, v in base.items():  # a line break in a source's field must not start a line of the report
        if isinstance(v, str) and k not in ("uid", "text"):
            base[k] = " ".join(v.split())
    return base


# ------------------------------------------------------------------ outcomes and hand-offs
# Each handler may set one outcome per channel: ok, handed_off, thin or failed (the strongest wins).
# Handlers that set none are judged by their log lines (_FAIL_RX), as before.
_OUTCOME_RANK = {"ok": 0, "handed_off": 1, "thin": 2, "failed": 3}


def _set_outcome(ctx: dict, ch: dict, outcome: str) -> None:
    cur = ctx.setdefault("outcome", {}).get(ch["id"])
    if cur is None or _OUTCOME_RANK[outcome] > _OUTCOME_RANK[cur]:
        ctx["outcome"][ch["id"]] = outcome


def _partly_failed(ctx: dict, ch: dict) -> None:
    """A channel was read only in part. It keeps its items, is named in the report, and does not
    count as run, so the next run covers the same days again."""
    ctx.setdefault("partial", set()).add(ch["id"])


def _no_key(ctx: dict, ch: dict, env: str) -> None:
    ctx["log"].append(f"{ch['id']}: skipped, {env} not found in any supported delivery form (run: scan.py credentials)")
    ctx.setdefault("no_key", set()).add(ch["id"])
    _set_outcome(ctx, ch, "failed")


def _hand_off(ctx: dict, ch: dict, reason: str, kind: str = "browse", path=None, size: int | None = None) -> None:
    """Give a channel to the agent or the user, in a structured list instead of a log phrase.
    kind "browse": the agent checks the page with its own browser tool. kind "read": the agent
    reads the text scan.py saved at `path` against the channel's covers. kind "user": the user
    checks it in their own browser.
    The log line keeps the words "check manually" that older instructions look for."""
    url = ch.get("url", "")
    ctx["log"].append(f"{ch['id']}: check manually: {reason}. {url}".rstrip())
    entry = {"id": ch["id"], "name": ch.get("name", ch["id"]), "url": url,
             "covers": ch.get("covers", ""), "reason": reason, "kind": kind}
    if path:
        entry["path"] = str(path)
    if size is not None:
        entry["size"] = size
    ctx.setdefault("user_checks" if kind == "user" else "agent_checks", []).append(entry)
    _set_outcome(ctx, ch, "handed_off")


# What the log says when a site turned the scripted request away: a block page that _blocked_by
# recognizes, or a plain HTTP 403, because some sites refuse scripts without saying why.
_BLOCK_PAGE_RX = re.compile(r"blocked by bot protection \(([^()]+)\)")
_PLAIN_403_RX = re.compile(r"failed: .*?HTTP (?:Error )?403\b")


def _look_back(ch: dict, ctx: dict, days: int) -> str:
    """How far back the agent has to read in place of the scanner."""
    watch = ch.get("handler") == "page" or _is_browser_watch(ch)  # another handler leaves its old snapshot unused
    seen = ctx.get("state", {}).get("pages", {}).get(ch["id"], {}).get("seen") if watch else ""
    return f"The scanner last read it on {seen}" if seen else \
        f"Look for anything since {(_today() - dt.timedelta(days=days)).isoformat()}"


def _hand_off_blocked(ch: dict, ctx: dict, new_log: list[str], days: int) -> bool:
    """Whether the site turned away the request of a channel that failed. Its page then goes to the
    agent, whose own browser tool may load it. The channel stays failed, so it is retried every run."""
    if ch.get("handler") not in ("rss", "web", "page", "sitemap", "browser"):
        return False  # an API has no page to open, and its plain 403 is about the key
    who = next((m.group(1) for m in map(_BLOCK_PAGE_RX.search, new_log) if m), "")
    who = who or ("HTTP 403" if any(map(_PLAIN_403_RX.search, new_log)) else "")
    if not who:
        return False
    if any((e["id"], e["url"]) == (ch["id"], ch.get("url", "")) for e in ctx.get("agent_checks", [])):
        return True
    what = {"rss": ". This address is a feed, so open the site's page for the same posts, such as its news or program page",
            "sitemap": ". This address is a sitemap, so open the site's own pages that list its programs"}.get(ch["handler"], "")
    _hand_off(ctx, ch, f"the site turned away the scripted request ({who}), so open it with your own browser tool{what}. "
                      f"{_look_back(ch, ctx, days)}")
    return True


AGENT_CHECK_REASON = ("covers asks for more than the watched page (such as linked pages), so the agent checks it "
                      "on every run that checks this channel")


def _agent_check(ch: dict, ctx: dict) -> None:
    """agent_check = "always": the channel's covers asks the agent for more than scan.py can do
    (such as pages linked from the watched page), so hand it over on every run that checks the channel:
    every scan without a state file, and with one, every run its frequency schedules (the first run always).
    One entry per channel: an existing browse entry gains the reason, and a read entry becomes
    browse (keeping its path, so the agent reads that text and opens only what covers adds)."""
    if ch.get("agent_check") != "always" or ctx.get("check_mode"):
        return
    for e in ctx.get("agent_checks", []):
        if e["id"] == ch["id"]:
            e["kind"] = "browse"
            if AGENT_CHECK_REASON not in e["reason"]:
                e["reason"] = f"{e['reason']}; {AGENT_CHECK_REASON}"
            return
    url = ch.get("url", "")
    ctx["log"].append(f"{ch['id']}: check manually: {AGENT_CHECK_REASON}. {url}".rstrip())
    ctx.setdefault("agent_checks", []).append(
        {"id": ch["id"], "name": ch.get("name", ch["id"]), "url": url, "covers": ch.get("covers", ""),
         "reason": AGENT_CHECK_REASON, "kind": "browse"})


# ------------------------------------------------------------------ handlers
def h_grants_gov(ch: dict, prof: dict, ctx: dict) -> list[dict]:
    queries = ch.get("queries") or prof.get("queries", {}).get("api", [])

    def search(payload: dict, what: str) -> list[dict]:
        try:
            d = _json(GG_SEARCH, payload)["data"]
            found = d["oppHits"]  # an error answer has none
        except Exception as e:  # noqa: BLE001
            ctx["log"].append(f"{ch['id']}: {what} failed: {e}")
            _partly_failed(ctx, ch)
            return []
        if int(d.get("hitCount") or 0) > payload["rows"]:
            _hand_off(ctx, ch, f"{what} has {d['hitCount']} hits, only {payload['rows']} read")
        return found

    def rec(h: dict) -> dict:
        return _rec(source="grants.gov", channel=ch["id"], uid=f"gg:{h['id']}", id=h["id"],
                    number=h.get("number", ""), title=h.get("title", ""), agency=h.get("agency", ""),
                    agency_code=h.get("agencyCode", ""), status=h.get("oppStatus", ""),
                    doc_type=h.get("docType", ""), posted=h.get("openDate", ""), close=h.get("closeDate", ""),
                    url=GG_VIEW.format(id=h["id"]), evidence="API")
    hits: dict[str, dict] = {}
    for kw in queries:
        for h in search({"keyword": kw, "oppStatuses": "forecasted|posted", "rows": 1000,
                         "dateRange": str(ctx["since_days"] + 1)},  # N reaches back only N - 1 days (seen 2026-12-23)
                        f"query '{kw}'"):
            hits.setdefault(h["id"], rec(h))
        time.sleep(0.3)
    cutoff = _today() - dt.timedelta(days=ctx["since_days"])
    out = [r for r in hits.values() if (_parse_date(r["posted"]) or _today()) >= cutoff]
    ctx["log"].append(f"{ch['id']}: {len(out)} opportunities from {len(queries)} queries")
    if ctx.get("seen"):
        # A deadline can move long after the posting date, so every open call is listed once, in one request.
        # Followed are those shown before, also from another source whose address holds the number (nsf26-518)
        # or leads to the call on Grants.gov.
        addresses = "|".join(ctx["seen"]).lower()
        shown = re.sub(r"[\s-]", "", addresses)
        linked = set(re.findall(r"grants\.gov/\S*?(?:search-results-detail/|oppid=)(\d+)", " ".join(ctx["seen"]), re.I))

        def followed(h: dict) -> bool:
            num = re.sub(r"[\s-]", "", h.get("number") or "").lower()
            if re.fullmatch(r"\d\d-\d{3,4}", h.get("number") or ""):  # NSF numbers carry no letters here
                num = "nsf" + num
            if f"gg:{h['id']}" in ctx["seen"] or str(h["id"]) in linked:
                return True
            # The address must hold the whole number: HHS-2027-ACF-1 is not the call of .../HHS-2027-ACF-10.
            return len(num) >= 7 and num in shown and bool(re.search(r"[\s-]*".join(map(re.escape, num)) + r"(?!\d)", addresses))
        payload = {"keyword": "", "oppStatuses": "forecasted|posted", "rows": 5000}
        found = search(payload, "all open calls")
        new = {r["id"] for r in out}
        out += [dict(rec(h), old=True) for h in found if h["id"] not in new and followed(h)]
    for r in out:
        if r["status"] == "posted":  # so a forecast that opens later is news (see _is_news)
            r["modified"] = r["posted"]
    return out


def enrich_grants_gov(items: list[dict], ctx: dict, limit: int) -> tuple[int, list[dict]]:
    """Add the synopsis and eligibility of each call. Returns the number of calls that got them, and,
    when the service is down (five failures in a row, or no answer at all), the calls that did not."""
    calls = [r for r in items if r["source"] == "grants.gov"]
    n = failures = 0
    left = []
    for i, r in enumerate(calls[:limit]):
        try:
            d = _json(GG_FETCH, {"opportunityId": int(r["id"])})["data"]
            s = d.get("synopsis") or d.get("forecast") or {}
        except Exception as e:  # noqa: BLE001
            ctx["log"].append(f"grants.gov detail {r['number']} failed: {e}")
            left.append(r)
            failures += 1
            if failures == 5:
                left += calls[i + 1:limit]
                break
            continue
        failures = 0
        n += 1
        r["text"] = _clean(s.get("synopsisDesc") or s.get("forecastDesc"))[:3000]
        r["eligibility_codes"] = [a.get("id") for a in (s.get("applicantTypes") or [])]
        r["eligibility_note"] = _clean(s.get("applicantEligibilityDesc"))[:400]
        r["instrument"] = ", ".join(i.get("description", "") for i in (s.get("fundingInstruments") or []))
        r["award_ceiling"] = s.get("awardCeilingFormatted") or s.get("awardCeiling") or ""
        r["est_funding"] = s.get("estimatedFundingFormatted") or s.get("estimatedFunding") or ""
        r["response_desc"] = _clean(s.get("responseDateDesc"))[:300]
        if s.get("estApplicationResponseDate") and not r["close"]:  # a forecast has estimates only
            r["close"] = (f"forecast: opens about {(s.get('estSynopsisPostingDate') or 'not stated')[:12]}, "
                          f"applications due about {s['estApplicationResponseDate'][:12]}")
        time.sleep(0.3)
    ctx["log"].append(f"grants.gov: fetched details for {n} opportunities"
                      + (f", {len(calls) - limit} more are scored by title only (--detail-limit)" if len(calls) > limit else ""))
    return n, left if failures == 5 or not n else []


def h_simpler(ch: dict, prof: dict, ctx: dict) -> list[dict]:
    key = get_secret(ch.get("key_env", "SIMPLER_API_KEY"))
    if not key:
        _no_key(ctx, ch, ch.get("key_env", "SIMPLER_API_KEY"))
        return []
    start = (_today() - dt.timedelta(days=ctx["since_days"])).isoformat()
    out: dict[str, dict] = {}
    for kw in ch.get("queries") or prof.get("queries", {}).get("api", []):
        payload = {"query": kw,
                   "filters": {"opportunity_status": {"one_of": ["posted", "forecasted"]},
                               "post_date": {"start_date": start}},
                   "pagination": {"page_offset": 1, "page_size": 100,
                                  "sort_order": [{"order_by": "post_date", "sort_direction": "descending"}]}}
        try:
            d = _json(SIMPLER_SEARCH, payload, {"X-API-Key": key})
        except Exception as e:  # noqa: BLE001
            ctx["log"].append(f"{ch['id']}: query '{kw}' failed: {e}")
            _partly_failed(ctx, ch)
            continue
        total = int((d.get("pagination_info") or {}).get("total_records") or 0)
        if total > payload["pagination"]["page_size"]:
            _hand_off(ctx, ch, f"query '{kw}' has {total} hits, only {payload['pagination']['page_size']} read")
        for o in d.get("data", []):
            oid = str(o.get("opportunity_id") or o.get("legacy_opportunity_id") or "")
            s = o.get("summary") or {}
            out.setdefault(oid, _rec(
                source="simpler.grants.gov", channel=ch["id"], uid=f"sg:{oid}", id=oid,
                number=o.get("opportunity_number", ""), title=o.get("opportunity_title", ""),
                agency=o.get("agency_name") or "", agency_code=o.get("agency_code") or "",
                status=o.get("opportunity_status", ""), posted=s.get("post_date") or "",
                close=s.get("close_date") or "", url=f"https://simpler.grants.gov/opportunity/{oid}",
                text=_clean(s.get("summary_description"))[:2000], evidence="API"))
        time.sleep(1.1)
    ctx["log"].append(f"{ch['id']}: {len(out)} opportunities")
    return list(out.values())


def h_sam(ch: dict, prof: dict, ctx: dict) -> list[dict]:
    """One request per entry in ch['requests'] (default: one per organization), because
    non-federal SAM.gov keys have a small daily request quota. Keyword filtering is local.

    The key comes from the delivered key forms in config/credentials.toml."""
    env = ch.get("key_env", "SAM_API_KEY")
    key = get_secret(env)
    if not key:
        _no_key(ctx, ch, env)
        return []
    today = _today()
    base = {"postedFrom": (today - dt.timedelta(days=ctx["since_days"])).strftime("%m/%d/%Y"),
            "postedTo": today.strftime("%m/%d/%Y"), "limit": 1000, "offset": 0,
            "ptype": ch.get("ptypes", ["o", "k", "p", "r", "s"])}
    reqs = ch.get("requests") or [{"organizationName": o} for o in ch.get("organizations", [])] or [{}]
    budget = int(ch.get("max_requests_per_run", 6))
    out: dict[str, dict] = {}
    for i, extra in enumerate(reqs):
        if i >= budget:
            _hand_off(ctx, ch, f"request budget {budget} reached, {len(reqs) - budget} of the profile's requests skipped")
            break
        q = {**base, **extra}
        url = SAM_SEARCH + "?" + urllib.parse.urlencode(q, doseq=True)
        url = url + "&" + urllib.parse.urlencode({"api_key": key})
        try:
            d = _json(url)
            if d.get("totalRecords", 1) and not d.get("opportunitiesData"):
                raise ValueError(f"the answer holds no list of notices: {_clean(json.dumps(d))[:160]}")
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = _clean(_decompress(getattr(e, "body", None) or e.read()).decode("utf-8", "replace"))[:160]
            except Exception:  # noqa: BLE001
                pass
            hint = {401: "key rejected", 403: "key rejected or not yet active", 404: "no data, or key invalid (SAM.gov returns 404 for both)",
                    429: "daily quota spent"}.get(e.code, "")
            ctx["log"].append(f"{ch['id']}: {extra} HTTP {e.code} ({hint})" + (f" Response: {body}" if body else ""))
            if e.code != 404:  # 404 is also the answer when there is no data
                _partly_failed(ctx, ch)
            continue
        except Exception as e:  # noqa: BLE001
            ctx["log"].append(f"{ch['id']}: {extra} failed: {e}")
            _partly_failed(ctx, ch)
            continue
        if int(d.get("totalRecords") or 0) > base["limit"]:
            _hand_off(ctx, ch, f"{extra} has {d['totalRecords']} notices, only {base['limit']} read")
        for o in d.get("opportunitiesData") or []:
            nid = o.get("noticeId", "")
            out.setdefault(nid, _rec(
                source="sam.gov", channel=ch["id"], uid=f"sam:{nid}", id=nid,
                number=(o.get("solicitationNumber") or "").strip(), title=o.get("title", ""),
                agency=o.get("fullParentPathName", ""), agency_code=o.get("fullParentPathCode", ""),
                status="active" if o.get("active") == "Yes" else (o.get("active") or ""),
                doc_type=o.get("type", ""), posted=o.get("postedDate", ""),
                close=o.get("responseDeadLine") or o.get("reponseDeadLine") or "",
                url=f"https://sam.gov/opp/{nid}/view", evidence="API"))
        time.sleep(1)
    out = dict(sorted(out.items(), key=lambda x: x[1]["posted"] or "", reverse=True))  # the newest notice leads a merge
    ctx["log"].append(f"{ch['id']}: {len(out)} notices from {min(len(reqs), budget)} requests")
    return list(out.values())


def _fix_xml(raw: bytes) -> bytes:
    return re.sub(rb"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)", b"&amp;", raw)


# Foundation and society news feeds mix calls with award news, staff news and stories. A channel
# with item_pattern = "funding-calls" keeps only items whose title or summary reads like a call
# or a new program. Any other item_pattern value is used as the regular expression itself.
FUNDING_CALL_RX = (r"\b(apply|applications?|calls? for|requests? for (proposals|applications|information)|RFPs?"
                   r"|funding (opportunit\w*|program\w*)|new (funding )?(program|initiative|award)s?"
                   r"|launch(es|ed|ing)?|open call|now accepting|nominations?|letters? of intent|LOIs?"
                   r"|deadline|accepting)\b")


def h_rss(ch: dict, prof: dict, ctx: dict) -> list[dict]:
    keep_rx = None
    if ch.get("item_pattern"):
        keep_rx = re.compile(FUNDING_CALL_RX if ch["item_pattern"] == "funding-calls" else ch["item_pattern"], re.I)
    try:
        raw = _request(ch["url"], headers=_channel_headers(ch))
    except Exception as e:  # noqa: BLE001
        ctx["log"].append(f"{ch['id']}: fetch failed: {e}")
        return []
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        try:
            root = ET.fromstring(_fix_xml(raw))
            ctx["log"].append(f"{ch['id']}: malformed XML repaired")
        except ET.ParseError as e:
            ctx["log"].append(f"{ch['id']}: unparseable feed: {e}")
            return []
    atom = "{http://www.w3.org/2005/Atom}"
    if root.tag not in ("rss", f"{atom}feed"):  # for example a maintenance page
        ctx["log"].append(f"{ch['id']}: unparseable feed: the answer is not RSS 2.0 or Atom (it starts with {root.tag[:80]})")
        return []
    items = root.findall("./channel/item") or root.findall(f"{atom}entry")
    chan_date = (root.findtext("./channel/pubDate") or root.findtext("./channel/lastBuildDate")
                 or root.findtext(f"{atom}updated") or "")
    cutoff = _today() - dt.timedelta(days=ctx["since_days"])
    out, skipped = [], 0
    dates = []

    def link_of(it):
        hrefs: dict[str, str] = {}
        for x in it.findall(f"{atom}link"):
            hrefs.setdefault(x.get("rel", "alternate"), x.get("href", ""))
        return (it.findtext("link") or "").strip() or hrefs.get("alternate") or next(iter(hrefs.values()), "")
    links = {link_of(it) for it in items}
    for it in items:
        title = (it.findtext("title") or it.findtext(f"{atom}title") or "").strip()
        link = link_of(it)
        desc = _clean(it.findtext("description") or it.findtext(f"{atom}summary") or "")
        body = " ".join(_clean("".join(x.itertext())) for x in it
                        if x.tag in ("{http://purl.org/rss/1.0/modules/content/}encoded", f"{atom}content"))
        full = f"{desc} {body}".strip()  # many feeds give a deadline only in the full text
        due, all_dates = _due_dates(f"{title} {full}")
        pub = it.findtext("pubDate") or it.findtext("{http://purl.org/dc/elements/1.1/}date") or it.findtext(f"{atom}updated") or ""
        pd = _parse_date(pub)
        dates.append(pd)
        old = bool(pd) and pd < cutoff
        uid = f"rss:{link or title}"
        if link and len(items) > 1 and len(links) == 1:  # every item links to the same general page
            uid += f" {title}"
        if old and uid not in ctx.get("seen", ()):
            continue
        if keep_rx and not keep_rx.search(f"{title} {desc or body}") and not due:
            skipped += 1
            continue
        num = re.search(r"\b((?:NSF|PD)\s?\d{2}-\d{3,4}|(?:RFA|PAR|PA|NOT|PAS)-[A-Z]{2}-\d{2}-\d{3})\b", f"{title} {desc or body}")
        dls = re.findall(r"((?:Full Proposal|Letter of Intent|Preliminary Proposal|Application Due|Deadline)[^:]{0,40}):\s*([A-Z][a-z]+ \d{1,2}, \d{4})", full)
        out.append(_rec(source=ch["id"], channel=ch["id"], uid=uid, id=link,
                        number=num.group(1) if num else "", title=title, agency=ch.get("agency", ""),
                        agency_code=ch.get("agency_code", ""), status="posted", doc_type=ch.get("doc_type", "feed item"),
                        posted=pub.strip(), close=_close_text(full, "; ".join(f"{k}: {v}" for k, v in dls)), url=link,
                        text=full[:1500], evidence="feed", feed_date=chan_date.strip(),
                        listed=pd.isoformat() if pd else "", **({"old": True} if old else {})))
        out[-1]["due"], out[-1]["dates"] = due, all_dates
    if dates and all(dates) and min(dates) >= cutoff:
        _hand_off(ctx, ch, f"the feed reaches back only to {min(dates)}, so posts from {cutoff} on may be missing: see the site's news or funding pages")
    kept = f", {skipped} in the window did not match item_pattern" if keep_rx else ""
    ctx["log"].append(f"{ch['id']}: {sum('old' not in r for r in out)} items{kept} (feed updated: {chan_date.strip() or 'not stated'})")
    return out


_DATE_RX = re.compile(r"^\s*(?:Week of\s+|Posted:?\s+|Updated:?\s+)?((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.? \d{1,2},? \d{4}|\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4})\s*$")


_BOXES = {"div", "li", "article", "section", "ul", "ol", "table"}


class _Links(HTMLParser):
    """Collect (href, anchor text, nearest preceding standalone date) for every link."""

    def __init__(self, posting_dates: bool = True):
        super().__init__()
        self.posting_dates = posting_dates  # whether the page's standalone dates say when calls were posted
        self.links: list[tuple[str, str, str]] = []
        self.after: list[str] = []   # text between this link and the next one or the next heading
        self.section: list[int] = []  # the number of headings before each link
        self.row: list[int] = []  # the number of table rows before each link
        self.opens: list[bool] = []  # whether the link opens a list that has a line of its own above it, such as a sponsor
        self._rows = 0
        self._cells = self._link_cell = 0
        self._in_row = False
        self._row_text = ""  # text of a row before its first link: that link's, or the last link's if the row has none
        self._lists: list[int] = []  # the number of links before each open list
        self._ahead = False  # whether text goes to the next link: after a list of links, up to the next link
        self._ahead_text = ""
        self._block = None  # where the text of the open block starts in after[-1], once one opened after the link
        self.lines: list[tuple | None] = []  # for each link, the line of a posting date between it and the link before (see _date_lines)
        self._line = None
        self._boxes: list[str] = []  # the open elements that can hold an entry
        # The fewest boxes that were open since the last link, the last date line, and the first text ahead. So the
        # text between two links is known to be in the box of the one before or of the next.
        self._least = {"link": 0, "line": 0, "ahead": 0}
        self._ahead_box = 0
        self._headings = 0
        self._new_heading = False
        self._level = 0  # the level of the open heading, such as 3 for <h3>
        self._title_level = 9  # the level of the heading that holds the last link
        self._href = None
        self._txt: list[str] = []
        self.current_date = ""
        self.next = ""  # the address of the listing's next page (rel="next")

    def handle_starttag(self, tag, attrs):
        if tag in ("a", "link") and "next" in (dict(attrs).get("rel") or "").lower().split():
            self.next = self.next or dict(attrs).get("href") or ""
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._txt = []
        elif tag == "tr":
            self._end_row()
            self._rows += 1
            self._in_row = True
        elif tag in ("td", "th"):
            self._cells += 1
        elif re.fullmatch(r"h[1-6]", tag):
            self._new_heading, self._level = True, int(tag[1])
        elif tag in ("ul", "ol"):
            self._lists.append(len(self.links))
        if tag == "li" and self._boxes[-1:] == ["li"]:  # an item without an end tag
            self._close("li")
        if tag in _BOXES:
            self._boxes.append(tag)
        if tag in ("p", "div", "li", "section") and self.after:
            self._block = len(self.after[-1])

    def _close(self, tag):
        if tag in self._boxes:
            del self._boxes[len(self._boxes) - 1 - self._boxes[::-1].index(tag):]
            self._least = {k: min(n, len(self._boxes)) for k, n in self._least.items()}
            if self._ahead_text.strip() and self._ahead_box > self._least["ahead"]:  # it was in the box of the link before
                self.after[-1] += self._ahead_text
                self._ahead_text = ""

    def _end_row(self):
        if self.after and self.section[-1] == self._headings and len(self.after[-1]) < 600:
            self.after[-1] += self._row_text
        self._row_text, self._in_row = "", False

    def handle_data(self, data):
        if self._new_heading and data.strip():
            self._new_heading = False
            # A heading below the title's level, or one such as "Deadline", is part of the entry of the link before it.
            if self._href is not None or not (self._level > self._title_level or _DUE_WORDS.search(data)):
                self._headings += 1
        if self._href is not None:
            self._txt.append(data)
            return
        data = " ".join(data.split())  # indentation must not count against the length limits
        if not data:
            return
        same_row = self.after and self.row[-1] == self._rows
        if self._ahead and _DUE_WORDS.search(data):  # a deadline belongs to the link before it
            self.after[-1] += self._ahead_text
            self._ahead, self._ahead_text = False, ""
        if self._ahead and not self._in_row:
            if not self._ahead_text:
                self._ahead_box, self._least["ahead"] = self._least["link"], len(self._boxes)
            if len(self._ahead_text) < 600:
                self._ahead_text += " " + data
        elif self._in_row and not same_row:
            if len(self._row_text) < 600:
                self._row_text += " " + data
        elif same_row and self.section[-1] == self._headings and len(self.after[-1]) < 600:
            self.after[-1] += " " + data
        m = _DATE_RX.match(data)
        if m and not (same_row and self._cells > self._link_cell):  # not a column of the link's table row
            self.current_date = m.group(1).replace(".", "")
            d = _parse_date(self.current_date)
            if self.posting_dates and self.after and not self._ahead and not self._in_row and d and d <= _today():
                # The line of a posting date ("Sponsor (posted December 14, 2026)") may open the next entry.
                if self._block is not None and not _DUE_WORDS.search(self.after[-1][self._block:]):
                    self._line = (self._block, len(self.after[-1]), self._least["link"])
                    self._least["line"] = len(self._boxes)

    def handle_endtag(self, tag):
        if tag in _BOXES:
            self._close(tag)
        elif re.fullmatch(r"h[1-6]", tag):
            self._level = 0
        if tag == "table":
            self._end_row()
            self._rows += 1
        if tag in ("ul", "ol") and self._lists:
            self._ahead = self._lists.pop() < len(self.links) or self._ahead
        if tag == "a" and self._href:
            before = self._ahead_text + self._row_text
            if len(before) >= 200:  # in a table that lays out the page, or a paragraph of its own
                before = ""
            self._row_text, self._link_cell = "", self._cells
            self.opens.append(bool(self._ahead_text.strip() or self._line) and self._lists[-1:] == [len(self.links)])
            self.lines.append(self._line and (*self._line, self._least["line"] - self._line[2]))
            self._line, self._least["link"] = None, len(self._boxes)
            self._ahead, self._ahead_text, self._block = False, "", None
            self.links.append((self._href, " ".join("".join(self._txt).split()), self.current_date))
            self.after.append(before)
            self.section.append(self._headings)
            self.row.append(self._rows)
            self._href, self._title_level = None, self._level or 9


def _allowed(url: str, ch: dict, prof: dict, ctx: dict) -> bool:
    """Ignore robots.txt by default: the skill fetches at the user's request, not as search indexing.
    A profile opts back into honoring robots.txt with respect_robots = true in [fetching].
    Fetches made despite a disallowance are logged."""
    respect = prof.get("fetching", {}).get("respect_robots", False) and not ch.get("ignore_robots", False)
    if respect:
        if _robots_ok(url, [], ch["id"], attempts=3):
            return True
        _hand_off(ctx, dict(ch, url=url), "robots.txt disallows automated fetching and this profile honors it",
                  kind="user")
        return False
    probe: list = []
    if not _robots_ok(url, probe, ch["id"]):
        ctx["log"].append(f"{ch['id']}: robots.txt disallows automated agents. Fetching anyway: the skill fetches at the user's request, not as search indexing.")
    return True


def _robots_ok(url: str, log: list, cid: str, attempts: int = 1) -> bool:
    """Minimal robots.txt check for the '*' group with wildcard support and longest-match
    precedence. urllib.robotparser is avoided because it treats a 403 on robots.txt (common
    with web application firewalls) as 'disallow everything' and ignores wildcards."""
    p = urllib.parse.urlparse(url)
    try:
        txt = _request(f"{p.scheme}://{p.netloc}/robots.txt", timeout=10, mark_down=False, attempts=attempts).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return True  # no readable robots.txt
    rules, active, saw_agent, active_group_open = [], False, False, False
    for line in txt.splitlines():
        line = line.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        k, v = (x.strip() for x in line.split(":", 1))
        k = k.lower()
        if k == "user-agent":
            if saw_agent and not active_group_open:
                active = False
            active = active or v == "*" or v.lower().startswith("funding-monitor")
            saw_agent, active_group_open = True, True
        elif k in ("allow", "disallow"):
            active_group_open = False
            if active and v:
                rx = "^" + re.escape(v).replace(r"\*", ".*").replace(r"\$", "$")
                rules.append((len(v), k == "allow", re.compile(rx)))
    target = p.path or "/"
    if p.query:
        target += "?" + p.query
    match = max((r for r in rules if r[2].match(target)), default=None, key=lambda r: (r[0], r[1]))
    ok = match is None or match[1]
    if not ok:
        log.append(f"{cid}: robots.txt disallows automated fetching of this URL. Skipped. Check it manually.")
    return ok


def _deadline_text(s: str) -> str:
    """Pull 'Deadline: ...' style text that listing pages often print after each link."""
    for m in re.finditer(r"\b(?:Funder\s+)?(?:Deadline|Due(?! to\b)(?: date)?|Applications? due)s?\b:?\s*(.{4,80}?)(?=\s+(?:Amount|Focus|Award|Eligib|Sponsor|Funder)\b|$)", s, re.I):
        if re.search(r"\d|rolling|open|ongoing|any ?time|continuous|varies|TB[AD]|none", m.group(1), re.I):
            return m.group(0).strip()
    m = re.search(r"\b(?:Deadline|Due date|Clos(?:e|ing) date|Proposals? due|accepted until|due no later than)s?:?\s*(?:[a-z]{3,6}day,?\s+)?((?:[A-Z][a-z]{2,8}\.? \d{1,2}, \d{4})|\d{1,2} [A-Z][a-z]{2,8}\.? \d{4}|\d{1,2}/\d{1,2}/\d{4}|Rolling)", s, re.I)
    if m:
        return f"Deadline: {m.group(1)}"
    # Program calendars print the date first: "NOVEMBER 9, 2026 (11 p.m. AZ time) LOI Due".
    found = re.findall(r"((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.? \d{1,2},? \d{4}(?:\s*\([^)]{1,40}\))?)"
                       r"\s+((?:LOI|Letters? of Intent|Pre-?proposals?|Preliminary Proposals?|Full Proposals?|Final Applications?"
                       r"|Applications?|Proposals?|Nominations?|White Papers?)\s+Due)\b", s, re.I)
    return "; ".join(f"{label}: {date}" for date, label in found[:4])


def _close_text(s: str, found: str = "") -> str:
    """The deadline to show for a page or listing text: the usual forms, unless they give only dates that
    have passed, and up to two other upcoming dates near deadline words, with their context."""
    found = found or _deadline_text(s)
    shown = _all_dates(found)
    more = []
    for near in _upcoming_deadlines(s):
        new = {d for d in _all_dates(near) if d >= _today()} - shown
        if new and len(more) < 2:
            more.append(near)
            shown |= new
    if more and _all_dates(found) and max(_all_dates(found)) < _today():
        found = ""
    return "; ".join([found] * bool(found) + [f"near deadline words: {m}" for m in more])


def h_web(ch: dict, prof: dict, ctx: dict) -> list[dict]:
    """Read the links of a listing page. With max_next_pages, also read up to that many further pages, found
    through each page's rel="next" link."""
    url = ch["url"]
    if not url:
        ctx["log"].append(f"{ch['id']}: fetch failed: the channel has no url")
        return []
    if not _allowed(url, ch, prof, ctx):
        return []
    pat = re.compile(ch.get("link_pattern", "."), re.I)
    min_len = int(ch.get("min_link_text", 12))
    limit = int(ch.get("max_next_pages", 0))
    cutoff = _today() - dt.timedelta(days=ctx["since_days"])
    out: list[dict] = []
    seen: set[str] = set()
    counts = dict.fromkeys(("dated", "older", "matched", "short", "new"), 0)
    pages: list[str] = []
    why = ""  # what is known to be missing
    while url:
        try:
            page = _request(url, headers=_channel_headers(ch)).decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            ctx["log"].append(f"{ch['id']}: fetch failed: {e}" + (f" (page {len(pages) + 1}, {url})" if pages else ""))
            if not pages:
                return []
            _partly_failed(ctx, ch)
            why = f"page {len(pages) + 1} ({url}) could not be read ({str(e)[:160]}). {_look_back(ch, ctx, ctx['since_days'])}"
            break
        pages.append(url)
        p = _Links(ch.get("use_section_dates", True))
        p.feed(page)
        matched = counts["matched"]
        if _listing_links(p, url, ch, ctx, pat, min_len, cutoff, seen, counts, out):
            why = f"max_links = {ch.get('max_links', 400)} was reached"
            break
        if len(pages) > 1 and counts["matched"] == matched:
            why = f"page {len(pages)} ({url}) has no matching link that the pages before it do not have"
            break
        following = urllib.parse.urljoin(url, p.next) if p.next else ""
        if not following or counts["older"]:  # a dated list is newest first, so older entries end it
            break
        if following in pages or urllib.parse.urlparse(following).netloc != urllib.parse.urlparse(url).netloc:
            why = f"the next-page link of page {len(pages)} leads back or to another site"
            break
        if len(pages) > limit:
            if limit:
                why = f"it has more pages than the {limit + 1} that max_next_pages = {limit} allows"
            else:
                ctx["log"].append(f"{ch['id']}: the page links to a next page, which is not read (max_next_pages)")
            break
        if prof.get("fetching", {}).get("respect_robots") and not _allowed(following, ch, prof, ctx):
            break
        url = following
        time.sleep(0.5)
    for r in out:
        r["close"] = _close_text(r["text"], r["close"]) or _close_text(r["title"])
        r["due"], r["dates"] = _due_dates(f"{r['title']} {r['text']}")
        if not ch.get("use_section_dates", True):  # the page's dates are deadlines, also without a deadline word near them
            r["due"] = r["dates"]
            r["close"] = r["close"] or ", ".join(r["dates"])
    if why:
        _hand_off(ctx, ch, f"the list is incomplete: {why}")
    elif counts["dated"] and counts["dated"] == counts["matched"] and not counts["older"]:
        _hand_off(ctx, ch, "every dated link on the page is inside the scan window, so older ones may be on its next page")
    if counts["short"]:
        ctx["log"].append(f"{ch['id']}: {counts['short']} matching links were skipped because their text is under {min_len} characters (min_link_text)")
    if counts["older"]:
        ctx["log"].append(f"{ch['id']}: {counts['older']} links under section dates older than the window were skipped")
    if not counts["matched"] and not ch.get("may_be_empty"):
        # Nothing matched at all, before any date filtering: the page may be built by JavaScript or
        # its layout changed. A quiet week on a dated page (links matched, all older) is not this.
        _hand_off(ctx, ch, "the page was fetched but no links matched; it may be built by JavaScript or its layout changed")
    else:
        ctx["log"].append(f"{ch['id']}: {counts['new']} matching links" + (f" on {len(pages)} pages" if len(pages) > 1 else ""))
    return out


def _full_url(base: str, href: str) -> str:
    """The address a link leads to, or "" for a malformed one, such as http://[x/"""
    try:
        full = urllib.parse.urljoin(base, href)
        wrapped = urllib.parse.urlparse(full)
        if (wrapped.hostname or "").endswith(".safelinks.protection.outlook.com"):  # pasted from an Outlook mail
            full = urllib.parse.parse_qs(wrapped.query).get("url", [full])[0]
        return full
    except ValueError:
        return ""


def _date_lines(p: _Links, above: bool) -> None:
    """Give the line of a posting date ("Sponsor (posted December 14, 2026)") to the link after it when it stands
    above the titles. It does when it shares a box, such as a <div>, with that link and not with the one before.
    On a page without such boxes, above says so."""
    for i in range(len(p.links) - 1, 0, -1):
        if p.lines[i]:
            start, end, _, nearer = p.lines[i]
            line = p.after[i - 1][start:end]
            if (nearer > 0 or nearer == 0 and above) and len(line) < 200:
                p.after[i - 1] = p.after[i - 1][:start] + p.after[i - 1][end:]
                p.after[i] = line + p.after[i]


def _listing_links(p: _Links, url: str, ch: dict, ctx: dict, pat: re.Pattern, min_len: int, cutoff: dt.date,
                   seen: set[str], counts: dict[str, int], out: list[dict]) -> bool:
    """Add the matching links of one page to out. Returns whether max_links was reached."""
    entries = [(line, _parse_date(d)) for (href, text, d), line in zip(p.links, p.lines[1:] + [p._line])
               if len(text) >= min_len and (pat.search(_full_url(url, href)) or pat.search(text))]
    # A date before the first title may head the page. If a line follows the last title just as it follows the first,
    # the lines stand below the titles.
    (first, d), (final, _) = (entries[0], entries[-1]) if entries else ((None, None), (None, None))
    _date_lines(p, above=bool(d and d <= _today()) and not (first and final and first[2] == final[2]))
    last = None  # (item, section and table row) that the text of non-matching links belongs to
    for (href, text, sect_date), trail, opens, *place in zip(p.links, p.after, p.opens, p.section, p.row):
        full = _full_url(url, href)
        if not full:
            continue
        trail = " ".join(trail.split())[:700]
        if len(text) < min_len or not (pat.search(full) or pat.search(text)) or full in seen:
            # Text between this non-matching link and the next item belongs to the previous item
            # (listing pages often print deadline, amount, and contact columns after the title),
            # unless the link opens another list.
            if opens:
                last = None
            if last and last[1] == place and ch.get("capture_context", True) and len(last[0]["text"]) < 1100:
                last[0]["text"] = (last[0]["text"] + " " + text + " " + trail).strip()[:1100]
            d = _parse_date(sect_date) if ch.get("use_section_dates", True) else None
            counts["short"] += 0 < len(text) < min_len and bool(pat.search(full)) and full not in seen and not (d and d < cutoff)
            continue
        counts["matched"] += 1
        if not ch.get("use_section_dates", True):
            sect_date = ""  # the page's dates are not posting dates
        d = _parse_date(sect_date) if sect_date else None
        if d and d > _today():  # a deadline on a line of its own, not a posting date
            d, sect_date = None, ""
        counts["dated"] += bool(d)
        old = bool(d) and d < cutoff
        # A list can gain an entry under a date from before the last run. With state, one that was never read is
        # still new for 7 more days.
        late = bool(old and ctx.get("stateful") and d >= cutoff - dt.timedelta(days=7))
        counts["older"] += old and not late
        if old and f"web:{full}" not in ctx.get("seen", ()):
            old = not late
            if old:
                last = None
                continue
        seen.add(full)
        out.append(_rec(source=ch["id"], channel=ch["id"], uid=f"web:{full}", id=full, title=text,
                        agency=ch.get("agency", ""), agency_code=ch.get("agency_code", ""),
                        doc_type="page link", url=full, posted=sect_date, evidence="page",
                        text=trail if ch.get("capture_context", True) else "",
                        close=_deadline_text(trail) if ch.get("capture_context", True) else "", listed=d.isoformat() if d else "", **({"old": True} if old else {})))
        last = (out[-1], place)
        counts["new"] += not old
        if counts["new"] >= int(ch.get("max_links", 400)):
            return True
    return False


def _page_deadline(body: str, ch: dict) -> str:
    """Deadline text of a fetched page. deadline_regex (group 1 is the date) is for pages whose
    layout _deadline_text misreads, such as a table with a deadline column for each program."""
    if not ch.get("deadline_regex"):
        return _close_text(body)
    m = re.search(ch["deadline_regex"], body, re.I)
    return f"Deadline: {(m.re.groups and m.group(1)) or m.group(0)}" if m else ""


# Sitemap generators may wrap a value in CDATA: <loc><![CDATA[https://...]]></loc>.
_SITEMAP_LOC = re.compile(r"<loc>\s*(?:<!\[CDATA\[\s*)?([^<\s]+?)\s*(?:\]\]>\s*)?</loc>")
_SITEMAP_MOD = re.compile(r"<lastmod>\s*(?:<!\[CDATA\[\s*)?([^<\s]+?)\s*(?:\]\]>\s*)?</lastmod>")


def h_sitemap(ch: dict, prof: dict, ctx: dict) -> list[dict]:
    """Read a sitemap (or sitemap index), keep URLs matching loc_pattern whose lastmod falls in
    the window, then fetch each page for its title, description, and any deadline text.
    Works for many JavaScript-heavy sites, because sitemaps are plain XML.
    A sitemap that was fetched but holds no readable address, or fewer than min_matches matching
    ones, is handed to the agent, because the site may have changed. min_matches is 1 by default. It
    is 0 with newest_sitemaps, which reads only part of the sitemap. For a loc_pattern that lists
    fixed pages, set it to their number, so one page that moves is noticed.
    With a state file each address is reported once. report_updates = true reports it again when its
    lastmod changes (see _is_news). Without it, an edited page is still read, because it may show a new
    deadline, so one that cannot be fetched is retried and handed over like a new page."""
    url = ch["url"]
    if not _allowed(url, ch, prof, ctx):
        return []
    pat = re.compile(ch.get("loc_pattern", "."), re.I)
    cutoff = _today() - dt.timedelta(days=ctx["since_days"])
    entries: list[tuple[str, str]] = []
    todo, n_maps, n_locs = [url], 0, 0
    fetch_failed, no_child, missed, unread = [], "", [], []
    while todo and n_maps < int(ch.get("max_sitemaps", 10)):
        u = todo.pop(0)
        n_maps += 1
        try:
            raw = _request(u).decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            ctx["log"].append(f"{ch['id']}: sitemap {u} failed: {e}")
            fetch_failed.append(f"{u}: {str(e)[:160]}")
            continue
        if "<sitemapindex" in raw:
            sp = re.compile(ch.get("sitemap_pattern", "."), re.I)
            children = _SITEMAP_LOC.findall(raw)
            kids = [x for x in children if sp.search(x)]
            if children and not kids:
                no_child = f"none of the {len(children)} child sitemaps matches sitemap_pattern"
            if ch.get("newest_sitemaps"):
                # Date-named children (sitemap-202610.xml) sort by name, newest last.
                kids = sorted(kids)[-int(ch["newest_sitemaps"]):]
            todo += kids
            continue
        for block in re.findall(r"<url>(.*?)</url>", raw, re.S):
            loc = _SITEMAP_LOC.search(block)
            mod = _SITEMAP_MOD.search(block)
            n_locs += bool(loc)
            if loc and pat.search(loc.group(1)):
                entries.append((loc.group(1), mod.group(1) if mod else ""))
    newest: dict[str, str] = {}
    for u, m in entries:  # one entry for each address
        newest[u] = max(m, newest.get(u, ""))
    recent = [(u, m) for u, m in newest.items() if not m or (_parse_date(m) or _today()) >= cutoff]
    recent.sort(key=lambda x: x[1], reverse=True)
    tracked = bool(ch.get("report_updates"))
    mods = ctx["state"].get("page_mods", {}) if ctx.get("stateful") else {}  # each page's lastmod when last read

    def handled(u: str, m: str) -> bool:
        return ctx.get("stateful", False) and not _is_news({"uid": f"web:{u}", "modified": m if tracked else ""}, ctx["state"])

    def settled(u: str, m: str) -> bool:
        """Whether the page was read before, also as part of another item, and not edited since."""
        if not m:  # a page merged into another record has no "seen" entry, but its deadlines were kept
            return handled(u, m) or ctx.get("stateful", False) and f"{ch['id']} web:{u}" in ctx["state"].get("deadlines", {})
        if tracked:
            return handled(u, m)
        if last := mods.get(u):
            return (_local_time(m) or m) == (_local_time(last) or last)
        return handled(u, m) and not _edited_after(m, ctx["state"]["seen"][f"web:{u}"])
    if ctx.get("stateful"):
        # A reported page edited before the window is read too, for example an edit from before
        # report_updates was turned on, or one that an older version failed to fetch.
        inside = {u for u, _ in recent}
        recent += [(u, m) for u, m in newest.items()
                   if u not in inside and f"web:{u}" in ctx["state"]["seen"] and not settled(u, m)]
        recent.sort(key=lambda x: x[1], reverse=True)

    def reported(u: str) -> bool:
        return u in mods or ctx.get("stateful", False) and f"web:{u}" in ctx["state"]["seen"]

    def turn(x: tuple[str, str]) -> tuple:
        """The reading order, because max_pages cuts the rest: pages never read, then edited ones,
        the one with the oldest edit when last read first, then the others."""
        if settled(*x):
            return (2, "")
        return (1, mods.get(x[0], "")) if reported(x[0]) else (0, "")
    recent.sort(key=turn)
    out = []
    for loc, mod in recent[: int(ch.get("max_pages", 25))]:
        title, desc, body, again = loc.rstrip("/").rsplit("/", 1)[-1], "", "", False
        try:
            page = _request(loc).decode("utf-8", "replace")
            if len(page) < 2000 and re.search(r"<meta[^>]+http-equiv=[\"']?refresh", page, re.I):
                raise ValueError("it only redirects")
            t = re.search(r"<title>(.*?)</title>", page, re.S | re.I)
            if t:
                title = _clean(t.group(1))
                suf = ch.get("title_suffix", "")
                if suf and title.endswith(suf):
                    title = title[: -len(suf)].strip()
            d = re.search(r'<meta[^>]+name="description"[^>]+content="([^"]*)"', page, re.I)
            desc = _clean(d.group(1)) if d else ""
            body = _clean(re.sub(r"(?is)<(script|style|nav|header|footer)\b.*?</\1>", " ", page))
        except Exception as e:  # noqa: BLE001
            ctx["log"].append(f"{ch['id']}: page {loc} failed: {e}")
            if not settled(loc, mod):
                turned_away = isinstance(e, BlockedError) or getattr(e, "code", 0) == 403
                unread.append(f"{loc} ({str(e)[:160]})" if turned_away else loc)
                # An address that is gone, blocked or a bare redirect gives the same answer next
                # time. Any other error may pass, so the page is kept for up to two more runs.
                tries = ctx.get("state", {}).get("page_tries", {}).get(loc, 0) + 1
                again = (not isinstance(e, (BlockedError, NetworkRefusedError, ValueError)) and tries < 3
                         and getattr(e, "code", 500) in (429, *range(500, 600)))
            if again:
                ctx.setdefault("page_tries", {})[loc] = tries
                _partly_failed(ctx, ch)
        ctx.setdefault("page_tries", {}).setdefault(loc, 0)  # read, or given up
        if mod and not again:
            ctx.setdefault("page_mods", {})[loc] = mod
        close = _page_deadline(body, ch)
        if ch.get("deadline_regex") and not close and _upcoming_deadlines(body):
            missed.append(loc)
        slug = loc.rstrip("/").rsplit("/", 1)[-1]
        out.append(_rec(source=ch["id"], channel=ch["id"], uid=f"web:{loc}", id=loc, title=title,
                        number=slug.upper() if ch.get("number_from_slug") else "",
                        agency=ch.get("agency", ""), agency_code=ch.get("agency_code", ""),
                        doc_type="page added or updated", posted=mod[:10], close=close,
                        url=loc, text=(desc + " " + body)[:1500], evidence="page"))
        out[-1]["due"], out[-1]["dates"] = _due_dates(close if ch.get("deadline_regex") else body)
        if mod and tracked:
            out[-1]["modified"] = mod
        if body and ctx.get("state", {}).get("page_tries", {}).get(loc):
            out[-1]["retried"] = True  # its dates were not known when it failed (see _new_dates)
        if again:
            out[-1]["unread"] = True  # not recorded as seen, so the next run reports it properly
        time.sleep(float(ch.get("page_delay", 0.5)))
    ctx["log"].append(f"{ch['id']}: {len(newest)} matching sitemap URLs, {len(recent)} modified in window, {len(out)} fetched")
    if missed:
        _hand_off(ctx, ch, f"deadline_regex found no date, but upcoming dates are shown on {', '.join(missed[:5])}")
    skipped = [u for u, m in recent[len(out):] if not settled(u, m)]
    if skipped and ctx.get("stateful"):
        ctx["log"].append(f"{ch['id']}: {len(skipped)} new or edited pages wait for the next run (max_pages)")
        _partly_failed(ctx, ch)
        skipped = [u for u in skipped if reported(u)]  # an edit can bring a deadline that passes before its turn
    if skipped:
        _hand_off(ctx, ch, f"{len(skipped)} {'edited' if ctx.get('stateful') else 'new or edited'} pages were left out by max_pages: {', '.join(skipped)}")
    if unread:
        _hand_off(ctx, ch, f"{len(unread)} new or edited pages could not be fetched: {', '.join(unread)}")
    need = int(ch.get("min_matches", 0 if ch.get("newest_sitemaps") else 1))
    matched = list(newest)
    why = ""
    if fetch_failed and not out and not n_locs:
        pass  # logged above, and counted as a failed channel
    elif fetch_failed:
        _partly_failed(ctx, ch)
        why = (f"{len(fetch_failed)} of its child sitemaps could not be read, so pages beyond the {len(matched)} matching ones may be "
               f"missing ({', '.join(fetch_failed)}). {_look_back(ch, ctx, ctx['since_days'])}")
    elif not n_locs:
        why = no_child or "no address could be read from it, so its format may have changed"
    elif len(matched) < need:
        cause = (f"{len(todo)} child sitemaps were left unread by max_sitemaps" if todo
                 else "the site may have moved its pages")
        why = (f"only {len(matched)} of its {n_locs} addresses match loc_pattern, and at least {need} should: {cause}"
               + (f". Matched: {', '.join(matched[:5])}" if matched else ""))
    elif todo:
        why = f"{len(todo)} child sitemaps were left unread by max_sitemaps"
    if why:
        _hand_off(ctx, ch, f"the sitemap was fetched but {why}")
    return out


_MONTH_DATE = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4}"
_NUM_DATE = r"\b\d{1,2}/\d{1,2}/\d{4}\b|\b\d{4}-\d{2}-\d{2}(?!\d)"
_ANY_DATE = re.compile(f"{_MONTH_DATE}|{_NUM_DATE}", re.I)  # page snapshots depend on it, so new forms go in _DATE
_DATE = re.compile(r"\b\d{1,2}(?:st|nd|rd|th)?\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?,?\s+\d{4}\b|" + _ANY_DATE.pattern, re.I)
_DUE_WORDS = re.compile(r"due|deadline|close[sd]?|ends?\b|submi|nominat|applica|letter of intent|\bLOI\b|proposal", re.I)


def _parse_any_date(s: str) -> dt.date | None:
    """Month-name dates in their loose page forms ("Sept. 3 2027", "March 15th, 2027", "15 March 2027")
    and numeric ones (07/01/2027, 2027-07-01)."""
    s = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", s.strip())
    s = re.sub(r"^(\d{1,2})\s+([A-Za-z]+\.?),?\s+(\d{4})$", r"\2 \1, \3", s)
    s = re.sub(r"^([A-Za-z]{3})[a-z]*\.?", lambda m: m.group(1), s)  # "Sept." -> "Sep"
    s = re.sub(r"(\d{1,2}),?\s+(\d{4})$", r"\1, \2", s)
    return _parse_date(s)


def _all_dates(s: str) -> set[dt.date]:
    return {d for d in (_parse_any_date(m.group(0)) for m in _DATE.finditer(s)) if d}


def _upcoming_deadlines(text: str, limit: int = 4) -> list[str]:
    """Dates that have not passed and sit near deadline words, with a little context."""
    out = []
    for m in _DATE.finditer(text):
        d = _parse_any_date(m.group(0))
        if not d or d < _today():
            continue
        ctx_txt = text[max(0, m.start() - 90): m.end() + 60]
        if _DUE_WORDS.search(ctx_txt):
            out.append(re.sub(r"\s+", " ", ctx_txt).strip())
        if len(out) >= limit:
            break
    return out


def _due_dates(text: str) -> tuple[list[str], list[str]]:
    """ISO dates after today: those near deadline words, and all of them."""
    due, every = set(), set()
    for m in _DATE.finditer(text):
        d = _parse_any_date(m.group(0))
        if d and d > _today():
            every.add(d.isoformat())
            if _DUE_WORDS.search(text[max(0, m.start() - 90): m.end() + 60]):
                due.add(d.isoformat())
    return sorted(due), sorted(every)


# ------------------------------------------------------------------ page watch
# One core for `page` channels (fetched HTML) and for `browser` channels with no extraction field
# (rendered text). Snapshots in the state file carry the comparison scheme `v`; a snapshot with
# another scheme, or made by another handler, becomes a new baseline without a report. After a
# change of handler the agent reads the page once.
PAGE_SCHEME = 2
PAGE_MAX_CHARS = 200_000
PAGE_MAX_LINES = 5_000
_TIME_RX = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\s*(?:[ap]\.?\s?m\.?)?|\b\d+\s+(?:seconds?|minutes?|mins?|hours?|hrs?"
                      r"|days?|weeks?|months?)\s+ago\b", re.I)
_KEEP_RX = re.compile(r"\$\s?\d[\d,]*(?:\.\d+)?(?:\s?(?:million|billion|[MKB])\b)?|\b(?:19|20)\d{2}\b", re.I)
_SHELL_RX = re.compile(r"<noscript\b[^>]*>(?:(?!</noscript>).){0,400}?(?:enable|turn on|requires?)\s+javascript"
                       r"|<div\b[^>]*\bid=[\"'](?:root|app|__next|__nuxt)[\"'][^>]*>\s*</div>", re.I | re.S)


def _deadline_dates(text: str) -> list[str]:
    """ISO dates that sit near deadline words. A "Last updated" date does not count."""
    out = set()
    for m in _ANY_DATE.finditer(text):
        if _DUE_WORDS.search(text[max(0, m.start() - 90): m.end() + 60]):
            d = _parse_any_date(m.group(0))
            if d:
                out.add(d.isoformat())
    return sorted(out)


_LOOSE_DATE = re.compile(r"\b(?:\d{1,2}(?:st|nd|rd|th)?\s+(?:of\s+)?)?(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?"
                         r"(?:\s+\d{1,2}(?:st|nd|rd|th)?\b)?(?:,?\s+\d{4})?|\b(?:0?[1-9]|1[0-2])/(?:[12]\d|3[01]|0?[1-9])\b", re.I)
_OPEN_WORDS = re.compile(r"\bopen(?:s|ing)?\b", re.I)


def _loose_dates(before: str, line: str) -> list[str]:
    """Dates as written on a line with deadline or opening words on it or in the heading before it, in the
    forms that _deadline_dates does not read: without a year ("February 15"), day first ("15 January
    2027"), or an opening date. A "Last updated" date does not count."""
    if not any(rx.search(s) for rx in (_DUE_WORDS, _OPEN_WORDS) for s in (before if len(before) < 80 else "", line)):
        return []
    return [" ".join(m.group(0).lower().split()) for m in _LOOSE_DATE.finditer(line)
            if re.search(r"\d", m.group(0)) and not re.search(r"\bupdated:?(?:\s+on)?\s*$", line[:m.start()], re.I)]


def _dates_in(line: str) -> set[str]:
    return {d.isoformat() for d in (_parse_any_date(m.group(0)) for m in _ANY_DATE.finditer(line)) if d}


def _token(i: int) -> str:
    return "\x00" + "".join(chr(97 + int(c)) for c in str(i)) + "\x00"


def _normalize_line(line: str) -> str:
    """The form a line is compared in: dates, clock times, "3 minutes ago" and loose digits become
    placeholders, while years, money amounts and opportunity numbers are kept, so a new cycle
    ("2027 Call"), a new ceiling ("$500,000") or a new solicitation number still counts as a change.
    Deadline dates are compared separately (_deadline_dates)."""
    kept: list[str] = []

    def keep(m: re.Match) -> str:
        kept.append(m.group(0))
        return _token(len(kept) - 1)

    s = _ANY_DATE.sub("<date>", line)
    s = _TIME_RX.sub("<time>", s)
    s = _NUM_RX.sub(keep, s)
    s = _KEEP_RX.sub(keep, s)
    s = re.sub(r"\d+", "#", s)
    return re.sub("\x00([a-j]+)\x00", lambda m: kept[int("".join(str(ord(c) - 97) for c in m.group(1)))], s)


def _thin_reason(ch: dict, text: str, html_text: str | None) -> str:
    """Why the text looks like a page shell rather than the page, or "" when it looks real."""
    n = len(text)
    floor = int(ch.get("min_text_chars", 300))
    if n < floor:
        return f"only {n} characters of text, under min_text_chars {floor}"
    if n < 1500 and html_text:
        markup = re.sub(r"(?is)<(script|style|svg)\b.*?</\1>", " ", html_text)
        if len(markup) > 50 * n:
            return f"{len(markup)} characters of markup for {n} of text"
        if _SHELL_RX.search(html_text):
            return "the page asks for JavaScript or has an empty app root"
        if re.search(r"\bLoading\s*(?:…|\.\.\.)", text):
            return "the page shows a loading placeholder"
    return ""


def _write_snapshot(ctx: dict, cid: str, text: str) -> Path | None:
    folder = ctx.get("pages_dir")
    if not folder:
        return None
    folder.mkdir(parents=True, exist_ok=True)
    (folder / PAGES_MARKER).write_text("Page texts written by funding-monitor's scan.py for the agent to read.\n", encoding="utf-8")
    path = folder / f"{re.sub(r'[^A-Za-z0-9._-]', '_', cid)}.txt"
    path.write_text(text, encoding="utf-8")
    return path


def _watch_text(ch: dict, ctx: dict, title: str, lines: list[str], url: str, how: str,
                html_text: str | None = None) -> list[dict]:
    cid = ch["id"]
    lines = lines[:PAGE_MAX_LINES]
    text = "\n".join(lines)[:PAGE_MAX_CHARS]
    thin = _thin_reason(ch, text, html_text)
    if ctx.get("check_mode"):
        first = " | ".join(lines[:3])[:240]
        ctx["log"].append(f"{cid}: {len(text)} characters in {len(lines)} lines, "
                          f"{'looks like a page shell (' + thin + ')' if thin else 'looks like real content'}. First lines: {first}")
        if thin:
            _set_outcome(ctx, ch, "thin")
        return []
    if thin:
        hint = ' Try handler = "browser".' if how == "page" else ""
        _hand_off(ctx, ch, f"the page looks built by JavaScript ({thin}).{hint}")
        _set_outcome(ctx, ch, "thin")
        return []
    _set_outcome(ctx, ch, "ok")
    flat = " ".join(lines)
    upcoming = _upcoming_deadlines(flat)
    close = _close_text(flat)
    base = dict(source=cid, channel=cid, id=url, title=title, agency=ch.get("agency", ""),
                agency_code=ch.get("agency_code", ""), posted="", close=close, url=url, evidence="page",
                watch=True, uid=f"page:{cid}:{_today().isoformat()}")
    if not ctx.get("stateful"):
        path = _write_snapshot(ctx, cid, text)
        _hand_off(ctx, ch, "no state file, so changes cannot be detected: read the saved page text against "
                           "the channel's covers", kind="read", path=path, size=len(text))
        if upcoming:
            return [_rec(doc_type="page shows an upcoming deadline", text=text[:1500], **base)]
        return []
    dates = _deadline_dates(flat)
    norm_hashes = [hashlib.sha256(_normalize_line(ln).encode()).hexdigest()[:10] for ln in lines]
    fp = hashlib.sha256(("\n".join(norm_hashes) + "|" + ",".join(dates)).encode()).hexdigest()[:16]
    prev = ctx.get("state", {}).get("pages", {}).get(cid)
    line_dates = [_loose_dates(before, ln) for before, ln in zip([""] + lines, lines)]
    loose = sorted({d for ds in line_dates for d in ds})
    snap = {"v": PAGE_SCHEME, "how": how, "fp": fp, "lines": sorted(set(norm_hashes)), "dates": dates, "loose": loose,
            "seen": _today().isoformat(), "changed_streak": 0, "thin_streak": 0}
    ctx.setdefault("pages", {})[cid] = snap
    if not prev or not prev.get("fp"):
        ctx["log"].append(f"{cid}: page now watched")
        if ctx["state"].get("last_run", {}).get(cid):  # it was a feed or a list before, or could not be read until now
            _hand_off(ctx, ch, "first read of this page, so what is new on it cannot be told: read it against the channel's "
                               f"covers. {_look_back(ch, ctx, ctx['since_days'])}",
                      path=_write_snapshot(ctx, cid, text), size=len(text))
        return [_rec(doc_type="page now watched", text=text[:1500], **base)]
    if prev.get("v") != PAGE_SCHEME or prev.get("how", how) != how:
        ctx["log"].append(f"{cid}: new baseline (the comparison method or handler changed since "
                          f"{prev.get('seen', 'the last run')}), not reported as a change")
        if prev.get("how", how) != how:
            _hand_off(ctx, ch, f"first read with handler {ch.get('handler')!r}, so changes since {prev.get('seen', 'the last run')} "
                               "cannot be told: read the page against the channel's covers",
                      path=_write_snapshot(ctx, cid, text), size=len(text))
        return []
    new_loose = set(loose) - set(prev.get("loose", loose))  # an older snapshot has no "loose"
    if prev["fp"] == fp and not new_loose:
        ctx["log"].append(f"{cid}: page unchanged since {prev.get('seen', 'the last run')}")
        return []
    old = set(prev.get("lines", []))
    new_dates = set(dates) - set(prev.get("dates", []))
    quoted = [ln for ln, h, ds in zip(lines, norm_hashes, line_dates)
              if h not in old or (_dates_in(ln) & new_dates) or new_loose & set(ds)]
    removed = len(old - set(norm_hashes))
    snap["changed_streak"] = int(prev.get("changed_streak", 0)) + 1
    status = "page changed" + (" (changes on most runs)" if snap["changed_streak"] >= 3 else "")
    note = ("New or changed text: " + " | ".join(quoted[:12])) if quoted else \
        f"{removed} lines were removed from the page."
    if new_dates:
        note += f" New deadline dates: {', '.join(sorted(new_dates))}."
    ctx["log"].append(f"{cid}: {status}")
    return [_rec(doc_type=status, text=(note + " " + text)[:1500], **base)]


def _page_title(page: str, ch: dict, url: str) -> str:
    t = re.search(r"<title>(.*?)</title>", page, re.S | re.I)
    title = _clean(t.group(1)) if t else ch.get("name", url)
    suf = ch.get("title_suffix", "")
    if suf and title.endswith(suf):
        title = title[: -len(suf)].strip()
    return title or ch.get("name", url)


def _page_lines(page: str) -> list[str]:
    main = re.sub(r"(?s)<!--.*?-->", " ", page)
    main = re.sub(r"(?is)<(head|script|style|nav|header|footer|noscript|svg|form)\b.*?</\1>", " ", main)
    main = re.sub(r"<[^>]*>", lambda m: m.group(0).replace("\n", " "), main)  # tags that span lines
    main = re.sub(r"(?i)<(br|/p|/div|/li|/h\d|/tr)\b[^>]*>", "\n", main)
    return [ln for ln in (_clean(x) for x in main.split("\n")) if len(ln) > 3]


def h_page(ch: dict, prof: dict, ctx: dict) -> list[dict]:
    """Watch one program page that has no feed or listing (see _watch_text)."""
    url = ch["url"]
    if not _allowed(url, ch, prof, ctx):
        return []
    try:
        page = _request(url, headers=_channel_headers(ch)).decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        ctx["log"].append(f"{ch['id']}: fetch failed: {e}")
        return []
    return _watch_text(ch, ctx, _page_title(page, ch, url), _page_lines(page), url, "page", html_text=page)


def _embedded_records(ch: dict, ctx: dict) -> list[dict] | None:
    """Read the records a page embeds as a JavaScript data literal (`embedded_json` names the
    variable), so a JavaScript-built table needs no browser. Returns None when the page or the
    variable cannot be read, so the caller can fall back to rendering."""
    var = ch.get("embedded_json")
    if not var:
        return None
    url = ch["url"]
    try:
        page = _request(url, timeout=int(ch.get("timeout_s", 120))).decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        ctx["log"].append(f"{ch['id']}: page fetch for embedded data failed: {str(e)[:240]}")
        return None
    m = re.search(r"\b" + re.escape(var) + r"\s*=\s*(?=[\[{])", page)
    if not m:
        ctx["log"].append(f"{ch['id']}: embedded data '{var}' not found on the page. The layout may have changed")
        return None
    try:
        data, _ = json.JSONDecoder().raw_decode(page, m.end())
    except ValueError as e:
        ctx["log"].append(f"{ch['id']}: embedded data '{var}' could not be parsed ({str(e)[:80]})")
        return None
    rows = [r for r in (data if isinstance(data, list) else [data]) if isinstance(r, dict) and "$ref" not in r]
    if not rows:
        ctx["log"].append(f"{ch['id']}: embedded data '{var}' holds no records")
        return None
    f = {"number": "number", "title": "title", "desc": "desc", "posted": "posted", "due": "due",
         "agency": "agency", "doc_type": "doc_type", **ch.get("fields", {})}
    skip = ch.get("skip_if_true", [])
    skip = [skip] if isinstance(skip, str) else skip
    today = _today()
    cutoff = today - dt.timedelta(days=ctx["since_days"])
    out, seen, dropped, undated = [], set(), 0, 0
    for r in rows:
        key = str(r.get(f["number"]) or r.get(f["title"]) or "")
        if not key or key in seen or any(r.get(k) is True for k in skip):
            continue
        seen.add(key)
        posted = _parse_date(str(r.get(f["posted"]) or ""))
        undated += not posted
        if posted and posted < cutoff or not posted and ch.get("skip_undated"):
            dropped += 1
            continue
        due = str(r.get(f["due"]) or "")
        link = url
        if ch.get("link_template"):
            try:
                link = ch["link_template"].format(**{k: urllib.parse.quote(str(v), safe="") for k, v in r.items()
                                                     if isinstance(v, (str, int))})
            except (KeyError, IndexError, ValueError):
                link = url
        out.append(_rec(source=ch["id"], channel=ch["id"], uid=f"br:{ch['id']}:{key}", id=key,
                        number=str(r.get(f["number"]) or ""), title=_clean(str(r.get(f["title"]) or "")),
                        agency=str(r.get(f["agency"]) or ch.get("agency", "")), agency_code=ch.get("agency_code", ""),
                        doc_type=str(r.get(f["doc_type"]) or ch.get("doc_type", "embedded record")),
                        posted=posted.isoformat() if posted else "", close=f"Due: {due}" if due else "",
                        url=link, text=_clean(str(r.get(f["desc"]) or ""))[:1500], evidence="page"))
        if ch.get("skip_undated"):
            out[-1]["modified"] = out[-1]["posted"]  # a draft reported before is news once it has a date
    ctx["log"].append(f"{ch['id']}: embedded data read without a browser, {len(seen)} records, "
                      f"{len(out)} kept, {dropped} dropped by date")
    if ch.get("skip_undated") and seen and undated == len(seen):
        _hand_off(ctx, ch, f"none of the {len(seen)} embedded records has a date in {f['posted']}; the layout may have changed")
    return out


def playwright_available() -> bool:
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except ImportError:
        return False


def h_browser(ch: dict, prof: dict, ctx: dict) -> list[dict]:
    """Render a JavaScript page with headless Chromium (optional Playwright dependency), then
    read table rows from the DOM (row_selector + columns, most robust), parse rows from the
    visible text (row_regex with named groups number, title, desc, due, posted, agency, link),
    or collect rendered links matching link_pattern. With none of the three, the rendered text is
    watched for changes like a `page` channel (_watch_text).
    With `embedded_json` set, the records the page embeds are read without a browser first, and
    rendering is only the fallback. Without Playwright the channel is reported as a manual check."""
    url = ch["url"]
    first = ""  # what the hand-off says about embedded data that could not be read
    then = "" if _is_browser_watch(ch) else f". {_look_back(ch, ctx, ctx['since_days'])}"
    if ch.get("embedded_json"):
        if not _allowed(url, ch, prof, ctx):
            return []
        got = _embedded_records(ch, ctx)
        if got is not None:
            return got
        # The records are kept by date, so the next run has to reach back over these days, unless
        # the rendered page shows them.
        _partly_failed(ctx, ch)
        unread = ctx["log"][-1].split(": ", 1)[1].rstrip(".")
        first = f"{unread}, and "
        ctx["log"].append(f"{ch['id']}: falling back to rendering the page")
    if not playwright_available():
        _hand_off(ctx, ch, f"{first}Playwright is not installed here (pip install playwright, then "
                           f"python3 -m playwright install chromium){then}")
        return []
    if not _allowed(url, ch, prof, ctx):
        return []
    from playwright.sync_api import sync_playwright
    from playwright.sync_api import TimeoutError as PlaywrightTimeout
    timeout = int(ch.get("timeout_ms", 90000))

    def challenged(who: str) -> list:
        # Which sites answer with a bot-protection screen depends on the network the agent runs
        # on, so this is a hand-off for the agent's own browser tool, not a failure. Repeated
        # challenges are counted in cmd_scan (state "challenges", failing kind "challenge").
        ctx.setdefault("challenged", set()).add(ch["id"])
        if not _is_browser_watch(ch):
            _partly_failed(ctx, ch)  # rows are kept by date, and only a watched page has a snapshot to compare with
        _hand_off(ctx, ch, f"the rendered page answered a bot-protection screen ({who}). {_look_back(ch, ctx, ctx['since_days'])}")
        return []
    try:
        with sync_playwright() as pw:
            try:
                browser = pw.chromium.launch()
            except Exception as e:  # noqa: BLE001
                _hand_off(ctx, ch, f"{first}Chromium is not available to Playwright ({str(e)[:80]}); run "
                                   f"python3 -m playwright install chromium{then}")
                return []
            page = browser.new_page(user_agent=UA)
            # Wait for the load event, then give network idle a short chance: pages with tracking
            # scripts that poll never reach network idle.
            resp = page.goto(url, wait_until="load", timeout=timeout)
            status = resp.status if resp else None
            if resp is not None:
                _NET["any_success"] = True  # the server answered, so the network works
            try:
                page.wait_for_load_state("networkidle", timeout=min(10000, timeout))
            except PlaywrightTimeout:
                pass
            who = _blocked_by(page.content().encode("utf-8", "replace"))
            if who:
                browser.close()
                return challenged(who)
            if status is None or status >= 400:
                browser.close()
                ctx["log"].append(f"{ch['id']}: rendering failed: HTTP {status if status else 'no response'}")
                _set_outcome(ctx, ch, "failed")
                return []
            if ch.get("wait_for"):
                page.wait_for_selector(ch["wait_for"], timeout=timeout)
            if ch.get("row_selector"):
                try:  # tables often fill in after network idle
                    page.wait_for_function("sel => document.querySelectorAll(sel).length > 2",
                                           arg=ch["row_selector"], timeout=min(timeout, 30000))
                except Exception:  # noqa: BLE001
                    pass
            page.wait_for_timeout(int(ch.get("wait_ms", 2000)))
            html_text = page.content()
            who = _blocked_by(html_text.encode("utf-8", "replace"))
            if who:
                browser.close()
                return challenged(who)
            title = page.title()
            text = page.inner_text("body")
            links = page.eval_on_selector_all("a", "els => els.map(e => [e.href, (e.innerText || '').trim()])")
            dom_rows = []
            if ch.get("row_selector"):
                dom_rows = page.eval_on_selector_all(
                    ch["row_selector"],
                    "(els, cellSel) => els.map(r => ({cells: [...r.querySelectorAll(cellSel)]"
                    ".map(c => (c.innerText || '').trim().replace(/\\s+/g, ' ')),"
                    " link: (r.querySelector('a[href]') || {}).href || ''}))",
                    ch.get("cell_selector", "td, [role=cell], [role=gridcell]"))
            watched_text = ""
            if not (ch.get("row_selector") or ch.get("row_regex") or ch.get("link_pattern")):
                watched_text = page.evaluate(
                    "() => { for (const e of document.querySelectorAll('nav, header, footer, aside, script, style, noscript'))"
                    " e.remove(); return document.body ? document.body.innerText : ''; }")
            browser.close()
    except Exception as e:  # noqa: BLE001
        ctx["log"].append(f"{ch['id']}: rendering failed: {str(e)[:160]}")
        _set_outcome(ctx, ch, "failed")
        _hand_off(ctx, ch, f"{first}the page could not be rendered here{then}")
        return []
    out = []
    today = _today()
    cutoff = today - dt.timedelta(days=ctx["since_days"])
    if ch.get("row_selector") or ch.get("row_regex"):
        if ch.get("row_selector"):
            cols = ch.get("columns", ["title", "desc", "due"])
            groups = []
            for r in dom_rows:
                if not r["cells"] or not any(r["cells"]):
                    continue
                g = {name: (r["cells"][i] if i < len(r["cells"]) else "") for i, name in enumerate(cols) if name}
                g.setdefault("link", r.get("link", ""))
                groups.append(g)
        else:
            groups = [{k: (v or "").strip() for k, v in m.groupdict().items()}
                      for m in re.finditer(ch["row_regex"], text, re.M)]
        if not groups:
            _partly_failed(ctx, ch)
        elif first:  # the rendered page showed the records that the plain request could not read
            ctx["partial"].discard(ch["id"])
            _set_outcome(ctx, ch, "ok")
        flt = ch.get("filter")  # e.g. {field = "category", regex = "Limited Submission"}
        if flt:
            frx = re.compile(flt["regex"], re.I)
            groups = [g for g in groups if frx.search(g.get(flt["field"], ""))]
        matched = len(groups)
        dropped = 0
        for g in groups:
            due = _parse_date(g.get("due"))
            if ch.get("keep") == "upcoming" and due and due < today:
                dropped += 1
                continue
            posted = _parse_date(g.get("posted"))
            if posted and posted < cutoff:
                dropped += 1
                continue
            key = g.get("number") or g.get("title", "")
            out.append(_rec(source=ch["id"], channel=ch["id"], uid=f"br:{ch['id']}:{key}", id=key,
                            number=g.get("number", ""), title=g.get("title", ""),
                            agency=g.get("agency") or ch.get("agency", ""), agency_code=ch.get("agency_code", ""),
                            doc_type=ch.get("doc_type", "rendered row"), posted=g.get("posted", ""),
                            close=f"Due: {g['due']}" if g.get("due") else "", url=g.get("link") or url,
                            text=g.get("desc", ""), evidence="page"))
        ctx["log"].append(f"{ch['id']}: rendered page, {matched} rows matched, {len(out)} kept, {dropped} dropped by date")
        if not matched:
            _hand_off(ctx, ch, f"{first}no rows matched on the rendered page; the layout may have changed{then}")
    elif ch.get("link_pattern"):
        pat = re.compile(ch["link_pattern"], re.I)
        seen = set()
        for href, t in links:
            if len(t) >= int(ch.get("min_link_text", 12)) and (pat.search(href) or pat.search(t)) and href not in seen:
                seen.add(href)
                out.append(_rec(source=ch["id"], channel=ch["id"], uid=f"web:{href}", id=href, title=" ".join(t.split()),
                                agency=ch.get("agency", ""), agency_code=ch.get("agency_code", ""),
                                doc_type="rendered link", url=href, evidence="page"))
        ctx["log"].append(f"{ch['id']}: rendered page, {len(out)} matching links")
        if not out and not ch.get("may_be_empty"):
            _hand_off(ctx, ch, "no links matched on the rendered page; the layout may have changed")
    else:
        lines = [ln for ln in (" ".join(x.split()) for x in watched_text.split("\n")) if len(ln) > 3]
        suf = ch.get("title_suffix", "")
        title = (title[: -len(suf)].strip() if suf and title.endswith(suf) else title) or ch.get("name", url)
        return _watch_text(ch, ctx, title, lines, url, "rendered", html_text=html_text)
    return out


HANDLERS = {"grants_gov": h_grants_gov, "simpler": h_simpler, "sam": h_sam, "rss": h_rss, "web": h_web,
            "sitemap": h_sitemap, "browser": h_browser, "page": h_page}


def _run_handler(h, ch: dict, prof: dict, ctx: dict) -> list[dict]:
    """Run one channel. An unexpected error fails that channel, not the whole run."""
    try:
        return h(ch, prof, ctx)
    except Exception as e:  # noqa: BLE001
        ctx["log"].append(f"{ch['id']}: handler failed: {type(e).__name__}: {str(e)[:200]}")
        _set_outcome(ctx, ch, "failed")
        return []


# ------------------------------------------------------------------ scoring
def score(rec: dict, prof: dict) -> None:
    kw = prof["keywords"]
    w = kw.get("weights", {"tier_a": 3, "tier_b": 2, "tier_c": 1})
    title = f" {rec['title']} ".lower()
    body = f" {rec.get('text', '')} ".lower()
    hits = {"a": [], "b": [], "c": []}
    total, title_hit = 0, False
    for tier in ("a", "b", "c"):
        for term in kw.get(f"tier_{tier}", []):
            t = term.lower()
            if t in title:
                hits[tier].append(term.strip())
                total += w[f"tier_{tier}"] * 2
                title_hit = True
            elif t in body:
                hits[tier].append(term.strip())
                total += w[f"tier_{tier}"]
    ag = prof.get("agencies", {})
    code = (rec.get("agency_code") or "").upper()
    if any(code.startswith(p) for p in ag.get("boost", [])):
        total += ag.get("boost_points", 1)
    elif code and not any(code.startswith(p) for p in ag.get("neutral", [])) and rec["source"] in ("grants.gov", "simpler.grants.gov"):
        total -= ag.get("other_penalty", 0)
    ex = prof.get("exclude", {})
    flags = [f"excluded term in title: '{t}'" for t in ex.get("title_terms", []) if t in title]
    codes = rec.get("eligibility_codes")
    if codes and ex.get("eligible_codes") and not set(codes) & set(ex["eligible_codes"]):
        flags.append("eligibility codes exclude your applicant type")
    if flags:
        total -= ex.get("penalty", 5)
    distinct = len(set(hits["a"]) | set(hits["b"]))
    th = prof.get("thresholds", {})
    rec.update(score=total, hits=hits, flags=flags,
               scored_on="title+text" if rec.get("text") else "title only")
    if rec["source"] != "grants.gov" and rec["evidence"] == "page" and not distinct and not hits["c"]:
        rec["bucket"] = "low"
    elif flags:
        rec["bucket"] = "filtered"
    elif total >= th.get("strong_min_score", 6) and distinct >= th.get("strong_min_distinct_terms", 2):
        rec["bucket"] = "strong"
    elif total >= th.get("possible_min_score", 3) and (distinct >= 1 or title_hit):
        rec["bucket"] = "possible"
    else:
        rec["bucket"] = "low"


# ------------------------------------------------------------------ plan / check
def _is_browser_watch(ch: dict) -> bool:
    return (ch.get("handler") == "browser" and not ch.get("embedded_json")
            and not (ch.get("row_selector") or ch.get("row_regex") or ch.get("link_pattern")))


def channel_status(ch: dict) -> str:
    if not ch.get("enabled", True):
        return "disabled"
    if ch.get("handler") == "browser" and not ch.get("embedded_json") and not playwright_available():
        return "needs Playwright (until installed, the agent checks it with its own browser tool)"
    env = ch.get("key_env")
    if env and not get_secret(env):
        return f"needs {env}"
    if ch.get("means") in ("email", "alert") and not ch.get("senders"):
        return "sender not recorded (subscribe, then record sender)"
    if ch.get("months"):
        names = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
        return "reminder in " + ", ".join(names[m - 1] for m in ch["months"] if 1 <= m <= 12)
    return "ready"


def cmd_plan(prof: dict, args) -> int:
    sched = prof.get("schedule", {})
    print(f"# Monitoring plan for {prof.get('meta', {}).get('owner', 'this profile')}\n")
    print(f"Scan cadence: {sched.get('scan_every', 'weekly')} (window {sched.get('window_days', 8)} days). "
          f"Email sweep: {sched.get('email_sweep', 'each scan, via an email connector if available')}.")
    labels = prof.get("email_sweep", {}).get("labels", [])
    print(f"Email labels swept: {', '.join(labels) if labels else 'none recorded'}.\n")
    print("| Channel | Covers | Means | Checked | Status |")
    print("|---|---|---|---|---|")
    order = {"api": 0, "rss": 1, "sitemap": 2, "web": 3, "page": 3, "browser": 4, "email": 5, "alert": 6, "manual": 7}
    rows = sorted(prof["channel"], key=lambda c: (not c.get("enabled", True), order.get(c.get("means", ""), 9)))
    for ch in rows:
        means = MEANS_LABEL.get(ch.get("means", ""), ch.get("means", ""))
        if ch.get("check_in_browser"):
            means = MEANS_LABEL["browser-check"]
        elif ch.get("handler") == "browser" and ch.get("embedded_json"):
            means = "Web page check (data embedded in the page, browser rendering as fallback)"
        elif _is_browser_watch(ch):
            means = MEANS_LABEL["browser-watch"]
        if ch.get("means") in ("email", "alert") and ch.get("senders"):
            means += f" from {', '.join(ch['senders'])}"
        if ch.get("agent_check") == "always" and ch.get("handler"):
            means += " + agent check on every run"
        print(f"| {ch.get('name', ch['id'])} | {ch.get('covers', '')} | {means} | {ch.get('frequency', 'each scan')} | {channel_status(ch)} |")
    blind = [c for c in prof["channel"] if c.get("enabled", True) and not c.get("covers")
             and (c.get("handler") == "page" or _is_browser_watch(c))]
    if blind:
        print("\n## Page watches with no covers text\n")
        print("The agent judges a watched page against its channel's covers, so write one for each:")
        for c in blind:
            print(f"- {c.get('name', c['id'])} ({c['id']})")
    odd = [c for c in prof["channel"] if "agent_check" in c and c["agent_check"] != "always"]
    if odd:
        print("\n## Unknown agent_check values\n")
        print('Only agent_check = "always" is understood; these are ignored until fixed:')
        for c in odd:
            print(f"- {c.get('name', c['id'])} ({c['id']}): agent_check = {c['agent_check']!r}")
    todo = [c for c in prof["channel"] if c.get("enabled", True) and c.get("means") in ("email", "alert")
            and not c.get("senders")]
    if todo:
        print("\n## Email lists and alerts still to set up\n")
        for c in todo:
            if c.get("signup"):
                how = f"subscribe at {c['signup']}"
            elif c.get("setup"):
                how = f"set it up following {c['setup']}"
            elif c.get("signup_hint"):
                how = f"no sign-up link known yet, so {c['signup_hint']}"
            else:
                how = ("no sign-up link known yet, so follow 'When no sign-up link is known' "
                       "in references/email-lists.md")
            print(f"- {c.get('name', c['id'])}: {how}, then record the sender address in channel '{c['id']}'.")
    kw = prof.get("keywords", {})
    print(f"\nKeywords: {len(kw.get('tier_a', []))} core, {len(kw.get('tier_b', []))} adjacent, "
          f"{len(kw.get('tier_c', []))} program/mechanism terms. API queries: {len(prof.get('queries', {}).get('api', []))}.")
    return 0


def cmd_credentials(prof: dict) -> int:
    """Machine-readable credential report for any agent host. Prints no secret values."""
    enabled = {c["id"] for c in prof["channel"] if c.get("enabled", True)}
    report = []
    for spec in load_credential_specs():
        val, source = resolve_secret(spec["name"])
        needed = [c for c in spec.get("used_by_channels", []) if c in enabled]
        entry = {
            "name": spec["name"], "secret": spec.get("secret", True), "required": spec.get("required", False),
            "resolved": bool(val), "source": source, "needed_by_enabled_channels": needed,
            "purpose": spec.get("purpose", ""), "sent_to_hosts": spec.get("sent_to_hosts", []),
            "obtain": spec.get("obtain", ""), "without_it": spec.get("without_it", ""),
        }
        report.append(entry)
    print(json.dumps({"credentials_file": str(CREDENTIALS_FILE), "credentials": report}, indent=1))
    return 0


def cmd_check(prof: dict, args) -> int:
    ctx = {"since_days": 30, "log": [], "check_mode": True}
    failed = 0
    if args.channel and args.channel not in [c["id"] for c in prof["channel"]]:
        sys.exit(f"No channel with id {args.channel} in {getattr(args, 'profile_path', 'the profile')}")
    for ch in prof["channel"]:
        if args.channel and ch["id"] != args.channel:
            continue
        if not ch.get("enabled", True) and not args.channel:
            continue
        h = HANDLERS.get(ch.get("handler", ""))
        if not h and ch.get("check_in_browser") and ch.get("url") and (args.blocked or args.channel):
            print(f"- {ch['id']}: {probe_blocked(ch)}")
            continue
        if args.blocked:
            continue
        if not h:
            print(f"- {ch['id']}: {MEANS_LABEL.get(ch.get('means'), ch.get('means'))}, nothing to test automatically")
            continue
        test = dict(ch)
        if ch.get("handler") in ("grants_gov", "simpler"):
            test["queries"] = ["research"]  # generic term, so the test checks reachability, not fit
        if ch.get("handler") == "sam":
            test["max_requests_per_run"] = 1
        n0 = len(ctx["log"])
        ctx.get("outcome", {}).pop(ch["id"], None)  # one ctx is shared across channels
        items = _run_handler(h, test, prof, ctx)
        msgs = "; ".join(ctx["log"][n0:])
        outcome = ctx.get("outcome", {}).get(ch["id"])
        bad = channel_failed(items, ctx["log"][n0:], outcome)
        if outcome == "thin":
            label = "THIN (the agent would check it with its browser tool)"
        elif outcome == "handed_off" and not items:
            label = "HANDED TO THE AGENT"
        elif ch.get("handler") == "page" or _is_browser_watch(ch):
            label = "FAILED" if bad else "WATCHABLE"
        else:
            label = ("OK, but also handed to the agent" if outcome == "handed_off" else "OK") if items else ("FAILED" if bad else "REACHABLE, nothing new in the last 30 days")
        print(f"- {ch['id']}: {label} ({len(items)} items) {msgs}")
        failed += bad and ch["id"] not in ctx.get("no_key", ())
    for host in sorted(_NET["chain_completed"]):
        print(f"note: {host} sent an incomplete certificate chain. The missing intermediate was fetched "
              "from the certificate's CA Issuers address and verified against the system's trusted roots.")
    if failed and not _NET["any_success"]:
        print(f"\nWARNING: {NETWORK_HINT}")
        return 2
    return 0


def probe_blocked(ch: dict) -> str:
    """One honest request to a channel kept as a browser check-in, to see whether the block has
    lifted. It identifies as scan.py, like every other request, and never tries to pass a challenge."""
    try:
        body = _request(ch["url"], headers=_channel_headers(ch))
    except BlockedError as e:
        return f"STILL BLOCKED ({e}). Keep the reminder"
    except urllib.error.HTTPError as e:
        return f"STILL BLOCKED or unavailable (HTTP {e.code}). Keep the reminder"
    except Exception as e:  # noqa: BLE001
        return f"NOT REACHED ({str(e)[:240]}). Keep the reminder and try again later"
    return (f"REACHABLE NOW ({len(body)} bytes, no challenge page). The block may have lifted: "
            "restore an automated route (references/foundations.md, \"Adding a foundation\") and run check on it")


# ------------------------------------------------------------------ scan
def load_state(p: Path | None) -> dict:
    if p and p.exists():
        try:
            state = json.loads(p.read_text(encoding="utf-8"))
        except ValueError as e:
            sys.exit(f"The state file {p} is not readable JSON ({e}). Restore a copy of it, or move it away to "
                     "start over, which reports everything in the window again.")
        if not isinstance(state, dict):
            sys.exit(f"The state file {p} does not hold a scan state.")
        state.setdefault("seen", {})
        state.setdefault("last_run", {})
        state.pop("page_fingerprints", None)  # an older page-change record, replaced by "pages"
        return state
    return {"seen": {}, "last_run": {}}


# Days after which a channel is due again. A weekly scan is sometimes run a few hours early, and
# four weekly scans make a month.
EVERY = {"daily": 1, "weekly": 6, "biweekly": 13, "monthly": 27}


FIRST_DAYS = 60  # how far back the first scan of a channel reaches, because older calls can still be open


def due(ch: dict, state: dict) -> bool:
    every = EVERY.get(ch.get("frequency"), 0)
    last = state.get("last_run", {}).get(ch["id"])
    return not last or (_today() - dt.date.fromisoformat(last)).days >= every


def _merged_notes(r: dict) -> list[str]:
    """What the records merged into r say that r does not: another title, or a date r does not show."""
    def plain(s):
        return re.sub(r"[^a-z0-9]", "", s.lower())
    notes, titles, shown = [], [plain(r["title"])], _all_dates(r["close"])
    for m in r.get("merged", []):
        title, close = plain(m["title"]), m["close"]
        new_title = title and not any(title in t or t in title for t in titles)
        new_dates = _all_dates(close) - shown
        if new_title or new_dates:
            notes.append(f"{m['title']} ({m['channel']})" + (f", close/deadlines: {close}" if close else "") + f" {m['url']}")
            titles.append(title)
            shown |= new_dates
    return notes


def _change(r: dict) -> str:
    """Why an item that was shown before is shown again, or "" for a new item."""
    why = []
    if r.get("new_dates"):
        exact = {d.isoformat() for d in _all_dates(r["close"])}
        why.append(f"shown before, new {'deadline' if exact >= set(r['new_dates']) else 'date'}: {', '.join(r['new_dates'])}")
    if r.get("was_merged"):
        why.append("shown before as part of another item")
    if r.get("listed_again"):
        why.append("shown before, listed again")
    if r.get("edited"):
        kind = r["uid"].split(":", 1)[0]
        if kind not in ("gg", "br") or any(p.get("edited") for p in r.get("merged_pages", [])):
            why.append("edited since it was last shown")
        elif r.get("redated"):
            why.append("shown before, new posting date")
        else:
            why.append("now open, shown before as a forecast" if kind == "gg" else "now published, shown before as a draft")
    return ", ".join(why)


def render(items: list[dict], ctx: dict, prof: dict, args, manual: list[dict]) -> str:
    lines = [f"# Funding scan, {_today().isoformat()}", "",
             f"Profile: {ctx['profile']}. Window: last {args.since_days} days{' (longer for some channels, see the run log)' if ctx.get('wider') else ''}. "
             f"State: {args.state or 'none (window-based, may repeat items)'}.", ""]
    if ctx.get("network_down"):
        lines += [f"**{NETWORK_HINT}**", ""]
    elif ctx.get("failed_banner"):
        lines += [f"**Channels that failed this run (see the run log):** {', '.join(ctx['failed_banner'])}.", ""]
    if ctx.get("partial_banner"):
        lines += ["**Channels only partly read this run, so they may miss items (retried next run, see the run "
                  f"log):** {', '.join(ctx['partial_banner'])}.", ""]
    for key, label in [("strong", "Strong fit"), ("possible", "Possible fit"), ("low", "Low relevance"),
                       ("filtered", "Filtered out (audit these)")]:
        grp = sorted([r for r in items if r["bucket"] == key], key=lambda r: -r["score"])
        lines += [f"## {label} ({len(grp)})", ""]
        for r in grp:
            edited = [p["url"] for p in r.get("merged_pages", []) if p.get("edited")]
            if key in ("low", "filtered"):
                fl = (f" [{_change(r)}]" if _change(r) else "") \
                    + (f" [{'; '.join(r['flags'])}]" if r["flags"] else "")
                lines.append(f"- {r['title']} ({r['agency'] or r['channel']}, {r['number'] or r['evidence']}){fl} {r['url']}"
                             + (f" Edited page: {', '.join(edited)}" if edited else "")
                             + "".join(f" Also: {n}" for n in _merged_notes(r)))
                continue
            lines.append(f"### {r['title']}{f' ({_change(r)})' if _change(r) else ''}")
            lines.append(f"- Agency: {r['agency'] or 'n/a'} | Number: {r['number'] or 'n/a'} | Type: {r['doc_type']} | Evidence: {r['evidence']} ({r['channel']})")
            lines.append(f"- Posted: {r['posted'] or 'not given'} | Close/deadlines: {r['close'] or 'not given'}")
            for f, lab in (("response_desc", "Deadline note"), ("instrument", "Instrument"),
                           ("award_ceiling", "Award ceiling"), ("eligibility_note", "Eligibility (source text)")):
                if r.get(f):
                    lines.append(f"- {lab}: {r[f]}")
            lines.append(f"- Score {r['score']} ({r['scored_on']}). A: {', '.join(r['hits']['a']) or '-'} | B: {', '.join(r['hits']['b']) or '-'} | C: {', '.join(r['hits']['c']) or '-'}")
            lines.append(f"- {r['url']}")
            lines += [f"- Edited page: {u}" for u in edited]
            lines += [f"- Also: {n}" for n in _merged_notes(r)]
            lines.append("")
        lines.append("")
    if ctx.get("agent_checks"):
        lines += ["## For the agent to read", "",
                  "scan.py could not settle these. The agent reads each one against its covers text: kind read "
                  "is a saved page text (path), kind browse is a page for the agent's own browser tool.", ""]
        for e in ctx["agent_checks"]:
            where = f" Text: {e['path']} ({e.get('size', 0)} characters)." if e.get("path") else ""
            lines.append(f"- {e['name']} [{e['kind']}]: {e['reason']}. {e['url']}{where} Covers: {e['covers'] or 'not stated'}")
        lines.append("")
    if ctx.get("user_checks"):
        lines += ["## Check in your own browser", ""]
        for e in ctx["user_checks"]:
            lines.append(f"- {e['name']}: {e['reason']}. {e['url']}")
        lines.append("")
    if ctx.get("blocked_channels"):
        lines += ["## Sites that turned away the scripted request", "",
                  "The agent opens these with its own browser tool first. Check one in your own browser only when "
                  "the agent has no browser tool or is turned away too.", ""]
        for ch in ctx["blocked_channels"]:
            what = {"rss": " (a feed, so open the site's own page)", "sitemap": " (a sitemap, so open the site's own page)"}
            lines.append(f"- {ch.get('name', ch['id'])}: {ch.get('url', '')}{what.get(ch.get('handler'), '')}")
        lines.append("")
    if ctx.get("refused_channels"):
        lines += ["## Refused by this agent's network: check these in your own browser", "",
                  "The agent's own network (usually its outbound proxy) would not connect to these sites. "
                  "They may be up for you. If this keeps happening, make the channel a browser check-in "
                  "(references/foundations.md, \"Sites this agent's network cannot reach\").", ""]
        for ch in ctx["refused_channels"]:
            lines.append(f"- {ch.get('name', ch['id'])}: {ch.get('url', '')}")
        lines.append("")
    if ctx.get("failing_channels"):
        lines += ["## Channels failing several scans in a row", "",
                  "These are still retried every run. Each line says what may help.", ""]
        advice = {"refused": "this agent's network refuses the site: consider a browser check-in",
                  "blocked": "the site turns away scripted requests from here: if the agent can read the page that shows "
                             "the calls, make it a rendered page watch of that page, otherwise a browser check-in "
                             "(\"2a\" in references/setup.md)",
                  "blocked rendering": "the site turns away scan.py's rendering from here: nothing to change while the agent "
                                       "can read the page, otherwise make it a browser check-in",
                  "no key": "its API key was not found (run: scan.py credentials)",
                  "error": "the site did not answer or returned an error: open it in your own browser. If it is down for "
                           "you too, leave it. If it works for you, it needs a different route",
                  "API error": "the service did not answer or returned an error, see the run log",
                  "thin": 'the page looks built by JavaScript: try handler = "browser"',
                  "challenge": "the site answers scan.py's rendering with a bot-protection screen every run "
                               "from here: nothing to change while the agent can read the page, otherwise make it a "
                               "browser check-in in this profile"}
        rendered = {c["id"] for c in prof["channel"] if c.get("handler") == "browser"}
        for f in ctx["failing_channels"]:
            kind = "blocked rendering" if f["kind"] == "blocked" and f["id"] in rendered else \
                "API error" if f["kind"] == "error" and not f["url"] else f["kind"]
            lines.append(f"- {f['name']}: {f['count']} scans in a row since {f['since']} "
                         f"({advice.get(kind, kind)}). {f['url']}")
        lines.append("")
    if manual:
        lines += ["## Channels for the email sweep or manual check", ""]
        for ch in manual:
            s = f" from {', '.join(ch['senders'])}" if ch.get("senders") else ""
            where = f" {ch['url']}" if ch.get("url") and ch.get("means") == "manual" else ""
            how = " (open it in your own browser)" if ch.get("check_in_browser") else ""
            lines.append(f"- {ch.get('name', ch['id'])}: {MEANS_LABEL.get(ch['means'], ch['means'])}{s}{where}{how}")
        lines.append("")
    lines += ["## Run log", ""] + [f"- {m}" for m in ctx["log"]]
    return "\n".join(lines) + "\n"


_NUM_RX = re.compile(
    r"\b(DE-FOA-\d{7}|LAB-\d{2}-\d{3,5}|(?:NSF|PD)\s?\d{2}-\d{3,4}|(?:RFA|PAR|PAS|PA|NOT)-[A-Z]{2}-\d{2}-\d{3}"
    r"|HR\d{7}[A-Z]?\d{0,4}|W911NF-?\d{2}-?S-?\d{4}|N0001\d{2}-?\d{2}-?S-?[A-Z]{0,2}-?\d{3,4})\b", re.I)


def _canon_keys(r: dict) -> list[str]:
    keys = []
    m = re.search(r"grants\.gov/search-results-detail/(\d+)", r.get("url", ""))
    if m:
        keys.append(f"gg:{m.group(1)}")
    if r["source"] == "grants.gov":
        keys.append(f"gg:{r['id']}")
    m = re.search(r"sam\.gov/(?:.*/)?opp/([0-9a-f]{32})", r.get("url", ""))
    if m:
        keys.append(f"sam:{m.group(1)}")
    num = r.get("number") or ""
    if not num:
        m = _NUM_RX.search(f"{r.get('title', '')} {r.get('url', '')}")
        if m:
            num = r["number"] = m.group(1).upper()
    if re.search(r"\d", num):  # not "TBD" or "N/A"
        keys.append("num:" + re.sub(r"[\s-]", "", num).upper())
    t = re.sub(r"[^a-z0-9]", "", (r.get("title") or "").lower())
    if len(t) >= 25:
        keys.append("title:" + t)
    return keys


def _different(a: dict, b: dict) -> bool:
    """Two records with the same title are different opportunities when both carry a number, a
    Grants.gov id or a SAM.gov id and these disagree."""
    def ids(r):
        found = dict(k.split(":", 1) for k in _canon_keys(r) if not k.startswith("title:"))
        if "num" in found:
            found["num"] = re.sub(r"^(NSF|PD)(?=\d)", "", found["num"])
        return found
    x, y = ids(a), ids(b)
    if "num" in x and "num" in y:
        return x["num"] != y["num"]
    return any(x[k] != y[k] for k in x.keys() & y.keys())


def _same_label(a: dict, b: dict) -> bool:
    """Two links of one listing can share a label, such as "View the full funding announcement"."""
    return a["channel"] == b["channel"] and a.get("url") != b.get("url")


def dedupe(items: list[dict]) -> list[dict]:
    """Merge records that share a Grants.gov id, SAM notice id, opportunity number, or a long
    normalized title (unless their numbers or ids differ). API records are kept in preference to feed, email, or page records."""
    rank = {"API": 0, "feed": 1, "page": 2}
    items = sorted(items, key=lambda r: rank.get(r.get("evidence", ""), 3))
    index: dict[str, dict] = {}
    out = []
    for r in items:
        keys = _canon_keys(r)
        hit = next((index[k] for k in keys if k in index
                    and not (k.startswith("title:") and (_different(index[k], r) or _same_label(index[k], r)))), None)
        if hit:
            hit.setdefault("also_in", []).append(r["channel"])
            hit.setdefault("merged", []).append({k: r.get(k) or "" for k in ("uid", "channel", "title", "url", "close", "text", "due")}
                                                | ({"retried": True} if r.get("retried") else {}))
            if r.get("modified"):
                hit.setdefault("merged_pages", []).append({k: r[k] for k in ("uid", "modified", "url", "unread") if k in r})
            for f in ("close", "text", "posted", "number"):
                if not hit.get(f) and r.get(f):
                    hit[f] = r[f]
        else:
            out.append(r)
            hit = r
        for k in keys:
            index.setdefault(k, hit)
    return out


def _local_time(s: str) -> dt.datetime | None:
    """A timestamp such as a sitemap lastmod as local time, or None when it has no time of day."""
    try:
        t = dt.datetime.fromisoformat(re.sub(r"Z$", "+00:00", s)) if "T" in s else None
        return t.astimezone().replace(tzinfo=None) if t and t.tzinfo else t
    except (ValueError, OverflowError, OSError):  # Windows raises OSError for years it cannot convert
        return None


def _edited_after(modified: str, seen: str) -> bool:
    """Whether an edit date is later than the local time an item was reported. A date with no time
    of day counts only from the next day."""
    a, b = _local_time(modified), _local_time(seen)
    if a and b:
        return a > b
    d = _parse_date(modified)
    return bool(d) and d.isoformat() > seen[:10]


def _is_news(r: dict, state: dict) -> bool:
    """Whether an item is new, or was reported before and has changed since then: a new deadline
    (_new_dates), a new posting (_listed_again), or a new "modified" value. Pages of channels with
    report_updates have one (the lastmod), and so do calls that are open on Grants.gov (the posting date, which is later than the report when that was a forecast
    with the same id). Sets "edited" on the item and on the page. state["modified"] holds the value
    last handled. A record reported before that was kept, alone or inside another record, is
    compared by time."""
    seen, known = state["seen"], state.get("modified", {})
    if new := _new_dates(r, state):
        r["new_dates"] = new
    if r["uid"] not in seen:
        if not new and _place(r) in state.get("deadlines", {}):
            r["was_merged"] = True  # shown before inside another item, which is not in the results now
        return True
    if _listed_again(r, seen):
        r["listed_again"] = True
    for p in [r] + r.get("merged_pages", []):
        if not p.get("modified"):
            continue
        last = known.get(p["uid"])
        if last:
            changed = p["modified"] != last and (_local_time(p["modified"]) or p["modified"]) != (_local_time(last) or last)
        else:
            changed = _edited_after(p["modified"], seen.get(p["uid"], seen[r["uid"]]))
        if changed:
            p["edited"] = r["edited"] = True
            p["redated"] = bool(last)  # it had a date before, so a call was no forecast and no draft
    return bool(r.get("edited") or r.get("new_dates") or r.get("listed_again"))


def _new_dates(r: dict, state: dict) -> list[str]:
    """Upcoming deadlines that an item did not show when it was last read. state["deadlines"] holds the
    upcoming dates last read, for each channel and address, also of records that were merged into others.
    A record merged into r counts when it was read before too, or is another document of r's channel:
    another source that begins to list the call is not a change, unless its page failed before. An item that was shown before these
    dates were kept has none, and sets them now."""
    known = state.get("deadlines", {})
    group = [r] + r.get("merged", [])
    before = {d for p in group for d in known.get(_place(p), [])}
    return sorted({d for p in group if _place(p) in known or _place(r) in known and (p["channel"] == r["channel"] or p.get("retried"))
                   for d in p.get("due") or []} - before)


def _place(r: dict) -> str:
    return f"{r.get('channel', '')} {r['uid']}"


def _listed_again(r: dict, seen: dict) -> bool:
    """Whether a feed or a dated list posted the same address again more than 120 days after it was
    reported: a new yearly or half-yearly round."""
    d = _parse_date(r.get("listed"))
    return bool(d) and d <= _today() and (d - dt.date.fromisoformat(seen[r["uid"]][:10])).days > 120


_FAIL_RX = re.compile(r"failed: |HTTP \d{3}|unparseable feed")
NETWORK_HINT = ("Every channel that needs the network failed. This usually means the agent's sandbox "
                "blocks outbound connections, not that nothing is new. Allow network access for this "
                "command (see references/agents.md) and run it again.")


def channel_failed(items: list, new_log: list[str], outcome: str | None = None) -> bool:
    """A channel failed when its handler said so, or (handlers that set no outcome) when it
    returned nothing and logged a fetch, HTTP or parse error."""
    if outcome:
        return outcome == "failed"
    return not items and any(_FAIL_RX.search(m) for m in new_log)


def _prepare_pages_dir(out_dir: Path, stamp: str) -> Path:
    """The folder for page texts handed to the agent. Today's folder is emptied first, so files of
    removed channels do not linger. Only folders that carry the marker file are touched."""
    folder = out_dir / f"funding-scan-{stamp}-pages"
    if (folder / PAGES_MARKER).exists():
        for f in folder.glob("*.txt"):
            f.unlink()
    return folder


def _run_stamp(out_dir: Path) -> str:
    """Today's date for the output names, with -2, -3 and so on when a scan already wrote today. Its
    items are marked as seen, so they would be lost if a second scan replaced its files."""
    base = stamp = _today().isoformat()
    n = 1
    while any((out_dir / f"funding-scan-{stamp}.{ext}").exists() for ext in ("md", "json")):
        n += 1
        stamp = f"{base}-{n}"
    return stamp


def _prune_pages_dirs(out_dir: Path, stamp: str) -> None:
    for folder in out_dir.glob("funding-scan-*-pages"):
        if not folder.name.startswith(f"funding-scan-{stamp[:10]}") and (folder / PAGES_MARKER).exists():
            for f in folder.iterdir():
                if f.is_file() and (f.suffix == ".txt" or f.name == PAGES_MARKER):
                    f.unlink()
            try:
                folder.rmdir()
            except OSError:
                pass  # something else is in it: leave it


def cmd_scan(prof: dict, args) -> int:
    days_given = args.since_days is not None
    if not days_given:
        args.since_days = int(prof.get("schedule", {}).get("window_days", 8))
    ctx = {"since_days": args.since_days, "log": [], "profile": str(args.profile_path)}
    # Resolved before the scan: on a network drive the working folder can no longer be looked up minutes later.
    out_dir, target = args.out_dir.resolve(), args.state.resolve() if args.state else None
    state = load_state(args.state)
    ctx["state"], ctx["stateful"] = state, bool(args.state)
    # Handlers also return the older items that were read before, marked "old".
    ctx["seen"] = {*state["seen"], *(k.split(" ", 1)[1] for k in state.get("deadlines", {}))} if args.state else set()
    items, manual = [], []
    failed, blocked, refused, thin = [], [], [], []
    first: dict[str, int] = {}  # the window of each channel that this state file has no scan of
    ran_ok, challenge_runs, streaks = [], {}, {}  # applied to state once the run knows the network was up
    today = _today().isoformat()
    stamp = _run_stamp(out_dir)
    ctx["pages_dir"] = _prepare_pages_dir(out_dir, stamp)
    for ch in prof["channel"]:
        if not ch.get("enabled", True):
            continue
        h = HANDLERS.get(ch.get("handler", ""))
        if not h:
            months = ch.get("months")
            if months and _today().month not in months:
                ctx["log"].append(f"{ch['id']}: reminder not shown this month (months {months})")
            else:
                manual.append(ch)
            continue
        if args.state and not args.all_channels and not due(ch, state):
            ctx["log"].append(f"{ch['id']}: not due (frequency {ch.get('frequency')})")
            continue
        n0 = len(ctx["log"])
        # With state, reach back to this channel's last run, so a run between scheduled scans
        # (which makes the next scheduled scan skip the channel as not due) leaves no gap.
        ctx["since_days"] = args.since_days
        last = state.get("last_run", {}).get(ch["id"]) if args.state else None
        if args.state and not last and not days_given:
            ctx["since_days"] = first[ch["id"]] = max(args.since_days, FIRST_DAYS)
            ctx["log"].append(f"{ch['id']}: first scan of this channel, so the window is {ctx['since_days']} days")
        if last:
            gap = (_today() - dt.date.fromisoformat(last)).days + 1
            if gap > args.since_days:
                ctx["since_days"] = max(args.since_days, min(gap, 90))
                ctx["log"].append(f"{ch['id']}: window widened to {gap} days, back to {last}" if gap <= 90 else
                                  f"{ch['id']}: last fully read on {last}, but the window is {ctx['since_days']} days, so anything older was not read")
        window = ctx["since_days"]
        ctx.get("outcome", {}).pop(ch["id"], None)  # from another channel, when an id was used twice by mistake
        ctx["wider"] = ctx.get("wider") or window > args.since_days
        got = _run_handler(h, ch, prof, ctx)
        ctx["since_days"] = args.since_days
        items += got
        new_log = ctx["log"][n0:]
        outcome = ctx.get("outcome", {}).get(ch["id"])
        kind = "error"
        did_fail = channel_failed(got, new_log, outcome)
        if did_fail and _hand_off_blocked(ch, ctx, new_log, window):
            blocked.append(ch)
            kind = "blocked"
        if any(REFUSED_NOTE in m for m in new_log):
            refused.append(ch)
            kind = "refused"
        if ch["id"] in ctx.get("no_key", ()):
            kind = "no key"
        if outcome == "thin" and args.state:
            # Keep the last good snapshot; only count thin runs in a row.
            rec = state.setdefault("pages", {}).setdefault(ch["id"], {})
            rec["thin_streak"] = int(rec.get("thin_streak", 0)) + 1
            rec.setdefault("thin_since", today)
        if outcome == "thin":
            thin.append(ch["id"])
        # A challenge streak counts rendered runs answered by a bot-protection screen. A run that
        # ended well clears it; a failed run (counted by "failures") leaves it alone.
        if ch["id"] in ctx.get("challenged", set()):
            challenge_runs[ch["id"]] = "challenge"
        elif not did_fail:
            challenge_runs[ch["id"]] = "clear"
        if not did_fail and outcome != "thin":
            _agent_check(ch, ctx)
        if did_fail:
            failed.append(ch["id"])  # not marked as run, so it is retried next time
            # Count failed scans in a row, so a channel that keeps failing is raised with the user
            # while it is still retried every run.
            f = state.get("failures", {}).get(ch["id"]) or {"count": 0, "since": today}
            errors = [m for m in reversed(new_log) if _FAIL_RX.search(m)]
            streaks[ch["id"]] = dict(f, count=f["count"] + 1, last=today, kind=kind,
                                     error=next((m for m in errors if PROXY_HINT in m), (errors or [""])[0])[:300])
        elif ch["id"] not in ctx.get("partial", ()):
            ran_ok.append(ch["id"])

    read = [r for r in items if not r.get("watch")]
    for r in read:  # records from data fields have their deadlines in "close"
        r.setdefault("due", sorted(d.isoformat() for d in _all_dates(r["close"]) if d > _today()))
    # An item older than the window counts only when it changed. The others stay out of merges.
    items = [r for r in items if not r.get("old") or _new_dates(r, state) or r["uid"] in state["seen"] and _is_news(r, state)]
    # Page-watch items stand for a page, not an opportunity: never merge them with other records.
    items = found = dedupe([r for r in items if not r.get("watch")]) + [r for r in items if r.get("watch")]
    if args.state:
        # Page-watch items skip this: their snapshot already decides whether there is news.
        items = [r for r in found if r.get("watch") or _is_news(r, state) or args.include_seen]
        ctx["log"].append(f"state: {len(found) - len(items)} previously seen items suppressed")
    for r in items:
        score(r, prof)
    if args.details:
        n, left = enrich_grants_gov([r for r in sorted(items, key=lambda r: -r["score"]) if r["bucket"] != "filtered"],
                                    ctx, args.detail_limit)
        runs = state.get("details_down", 0) + 1
        if n:
            state.pop("details_down", None)
        if left:
            state["details_down"] = runs
            grants = next(c for c in prof["channel"] if c["id"] == left[0]["channel"])
            if args.state and runs < 3:  # not recorded as seen, so they come back with details
                ctx["log"].append(f"grants.gov: details are not answering, so {len(left)} calls are scored by title only and come back next run")
                _partly_failed(ctx, grants)
                for r in left:
                    r["unread"] = True
            else:
                _hand_off(ctx, grants, f"details are not answering, so {len(left)} calls are scored by title only: open the ones that may fit")
        for r in items:
            score(r, prof)

    # Channels such as limited-submission lists can ask that their items never sink to "low".
    rank = {"filtered": 0, "low": 1, "possible": 2, "strong": 3}
    floors = {c["id"]: c["min_bucket"] for c in prof["channel"] if c.get("min_bucket") in rank}
    ctx["log"] += [f"{c['id']}: min_bucket {c['min_bucket']!r} is not one of {', '.join(rank)}, so it is ignored"
                   for c in prof["channel"] if c.get("min_bucket") and c["min_bucket"] not in rank]
    for r in items:
        f = max((floors[c] for c in [r["channel"]] + r.get("also_in", []) if c in floors),
                key=rank.get, default="possible" if r.get("watch") else None)
        if f and rank.get(r["bucket"], 0) < rank[f] and r["bucket"] != "filtered":
            r["bucket"] = f
            r["flags"] = r.get("flags", [])

    if args.state:
        now = _now().isoformat(timespec="seconds")
        for r in found:
            for p in [r] + r.get("merged_pages", []):
                if p.get("modified") and not p.get("unread"):
                    state["seen"].setdefault(p["uid"], now)
                    state.setdefault("modified", {})[p["uid"]] = p["modified"]
        for r in items:
            if not r.get("watch") and not r.get("unread"):
                state["seen"].setdefault(r["uid"], now)
                if r.get("listed_again"):
                    state["seen"][r["uid"]] = now
        held = {_place(p) for r in items if r.get("unread") for p in [r] + r.get("merged", [])}
        dates: dict[str, set] = {}
        for r in read:
            if _place(r) not in held and not r.get("unread"):
                dates.setdefault(_place(r), set()).update(r.get("dates") or r["due"])  # one address can be listed twice
        kept = state.setdefault("deadlines", {})
        for k, v in dates.items():
            # A page that shows no date this time may have failed to load, so its last dates are kept.
            kept[k] = sorted(v) or [d for d in kept.get(k, []) if d > today]
        for cid, snap in ctx.get("pages", {}).items():
            if cid not in failed:
                state.setdefault("pages", {})[cid] = snap

    for host in sorted(_NET["chain_completed"]):
        ctx["log"].append(f"{host}: incomplete certificate chain completed from its CA Issuers address "
                          "and verified against the system's trusted roots")
    partial = sorted(ctx.get("partial", set()) - set(failed))
    by_id = {c["id"]: c for c in prof["channel"]}
    # One or two refused hosts say nothing about the network. Three that refuse or do not answer do.
    network_down = (bool(set(failed) - ctx.get("no_key", set())) and not items and not _NET["any_success"]
                    and (not _NET["refused_hosts"] or len(set(_NET["refused_hosts"]) | _NET["down_hosts"] | set(_NET["misses"])) >= 3))
    if network_down:
        ctx["agent_checks"], ctx["user_checks"] = [], []
    else:
        # Only a run with a working network counts as a run: after a network-down run the
        # channels stay due, and their failure and challenge streaks are kept.
        if streaks:
            state.setdefault("failures", {}).update(streaks)
        for cid in partial:
            state.get("failures", {}).pop(cid, None)
        for cid in partial + failed:
            # Without a last run, the next run would look back from its own date and miss these days.
            # Nor would it reach as far back as this one did, for example with --since-days 60.
            days = max(first.get(cid, args.since_days), EVERY.get(by_id[cid].get("frequency"), 0))  # so that it stays due
            start = (_today() - dt.timedelta(days=days)).isoformat()
            state["last_run"][cid] = min(start, state["last_run"].get(cid, start))
        # Pages of channels that this run did not read, as with a split profile, keep their count.
        tries = {**state.pop("page_tries", {}), **ctx.get("page_tries", {})}
        if any(tries.values()):
            state["page_tries"] = {u: n for u, n in tries.items() if n}
        if ctx.get("page_mods"):  # the lastmod of each sitemap page when it was last read, or given up
            state.setdefault("page_mods", {}).update(ctx["page_mods"])
        for cid in set(ran_ok) - set(partial):
            state.setdefault("last_run", {})[cid] = today
            state.get("failures", {}).pop(cid, None)
        for cid, what in challenge_runs.items():
            if what == "challenge":
                c = state.setdefault("challenges", {}).get(cid) or {"count": 0, "since": today}
                c.update(count=c["count"] + 1, last=today)
                state["challenges"][cid] = c
            else:
                state.get("challenges", {}).pop(cid, None)
        if "challenges" in state and not state["challenges"]:
            del state["challenges"]
    handed = {e["id"] for e in ctx.get("agent_checks", []) + ctx.get("user_checks", [])}
    ctx["partial_banner"] = [] if network_down else partial
    ctx["failed_channels"] = failed
    ctx["failed_banner"] = [cid for cid in failed if cid not in handed or cid in {c["id"] for c in blocked}]
    ctx["blocked_channels"] = blocked
    ctx["refused_channels"] = refused
    ctx["network_down"] = network_down
    threshold = int(prof.get("fetching", {}).get("alert_after_failed_scans", 3))
    failing = [dict(id=cid, name=by_id.get(cid, {}).get("name", cid), url=by_id.get(cid, {}).get("url", ""), **f)
               for cid, f in sorted(state.get("failures", {}).items())
               if cid in failed and f["count"] >= threshold] if args.state else []
    # Pages that keep coming back as a shell have their own threshold (2), separate from
    # alert_after_failed_scans, because they answer fine and only the handler is wrong.
    failing += [dict(id=cid, name=by_id.get(cid, {}).get("name", cid), url=by_id.get(cid, {}).get("url", ""),
                     count=rec["thin_streak"], since=rec.get("thin_since", today), kind="thin")
                for cid, rec in sorted(state.get("pages", {}).items())
                if cid in thin and int(rec.get("thin_streak", 0)) >= 2] if args.state else []
    # Rendered pages that answer a bot-protection screen run after run are handed off each time,
    # not failed, so they are raised here on their own (threshold 3).
    failing += [dict(id=cid, name=by_id.get(cid, {}).get("name", cid), url=by_id.get(cid, {}).get("url", ""),
                     count=c["count"], since=c.get("since", today), kind="challenge")
                for cid, c in sorted(state.get("challenges", {}).items())
                if challenge_runs.get(cid) == "challenge" and c["count"] >= 3] if args.state and not network_down else []
    ctx["failing_channels"] = failing
    for f in failing:
        verb = "answered a bot-protection screen" if f["kind"] == "challenge" else "failed"
        ctx["log"].append(f"{f['id']}: {verb} {f['count']} scans in a row (since {f['since']}, {f['kind']})")
    if failed:
        ctx["log"].append(f"failed channels (retried next run): {', '.join(failed)}")
    if network_down:
        print(f"WARNING: {NETWORK_HINT}", file=sys.stderr)

    for r in items:
        if why := _change(r):
            r["change"] = why
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"funding-scan-{stamp}.md").write_text(render(items, ctx, prof, args, manual), encoding="utf-8")
    (out_dir / f"funding-scan-{stamp}.json").write_text(json.dumps(items, indent=1, default=str), encoding="utf-8")
    _prune_pages_dirs(out_dir, stamp)
    # State is saved after the outputs, so a state path the sandbox cannot write still leaves a digest.
    state_saved = None
    if args.state:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            # Written beside the file and moved into place, so an interrupted run cannot leave half a file.
            text = json.dumps(state, indent=1)
            tmp = target.with_name(target.name + ".tmp")
            try:
                tmp.write_text(text, encoding="utf-8")
                os.replace(tmp, target)
            except OSError as e:  # a file that can be written but not replaced, such as a single mounted file
                whole = tmp.exists() and tmp.stat().st_size == len(text.replace("\n", os.linesep).encode("utf-8"))
                if not whole and not isinstance(e, PermissionError) and e.errno != errno.EROFS:
                    raise  # writing itself fails, as on a full disk, and would also cut the good file short
                target.write_text(text, encoding="utf-8")
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
            state_saved = True
        except OSError as e:
            state_saved = False
            ctx["log"].append(f"state: could not be saved to {args.state} ({e}). Items will repeat next run.")
            print(f"WARNING: state not saved to {args.state} ({e}). Use a state path the agent may write, "
                  "for example ./state.json (see references/agents.md).", file=sys.stderr)
    counts = {b: sum(r["bucket"] == b for r in items) for b in ("strong", "possible", "low", "filtered")}
    print(json.dumps({"out_dir": str(args.out_dir),
                      "agent_checks": ctx.get("agent_checks", []),
                      "user_checks": ctx.get("user_checks", []),
                      "blocked_channels": [c["id"] for c in blocked],
                      "refused_channels": [{"id": c["id"], "url": c.get("url", "")} for c in refused],
                      "failing_channels": failing,
                      "manual_reminders": [{"id": c["id"], "url": c.get("url", ""),
                                            "check_in_browser": bool(c.get("check_in_browser"))}
                                           for c in manual if c.get("means") == "manual"],
                      "files": [f"funding-scan-{stamp}.md", f"funding-scan-{stamp}.json"],
                      "counts": counts, "failed_channels": failed, "partly_failed_channels": partial, "thin_channels": thin,
                      "network_down": network_down,
                      "state_saved": state_saved, "log": ctx["log"]}, indent=1))
    return 2 if network_down else 0


def cmd_init(args) -> int:
    out = Path(args.out).expanduser()
    if out.exists() and not args.force:
        sys.exit(f"{out} exists. Use --force to overwrite.")
    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(TEMPLATE, out)
    print(f"Wrote {out}. Edit it (or run the setup conversation) before scanning.")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--profile", type=Path, default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)
    pi = sub.add_parser("init")
    pi.add_argument("--out", default=str(USER_DIR / "profile.toml"))
    pi.add_argument("--force", action="store_true")
    sub.add_parser("plan")
    sub.add_parser("credentials", help="report declared secrets and whether each resolves (never values)")
    pc = sub.add_parser("check")
    pc.add_argument("--channel", default=None, help="test one channel id, even if disabled")
    pc.add_argument("--blocked", action="store_true",
                    help="only re-test the browser check-ins (sites that blocked scripts) to see if they opened")
    ps = sub.add_parser("scan")
    ps.add_argument("--since-days", type=int, default=None,
                    help="days to look back (default: window_days of the profile, and with --state at least "
                         f"{FIRST_DAYS} for a channel that was not scanned before)")
    ps.add_argument("--state", type=Path, default=None)
    ps.add_argument("--details", action="store_true")
    ps.add_argument("--detail-limit", type=int, default=300)
    ps.add_argument("--include-seen", action="store_true")
    ps.add_argument("--all-channels", action="store_true", help="also scan the channels that are not due yet")
    ps.add_argument("--out-dir", type=Path, default=Path("."))
    args = ap.parse_args()
    if args.cmd == "init":
        return cmd_init(args)
    args.profile_path = find_profile(args.profile)
    prof = load_profile(args.profile_path)
    if args.cmd == "credentials":
        return cmd_credentials(prof)
    if args.cmd == "plan":
        return cmd_plan(prof, args)
    if args.cmd == "check":
        return cmd_check(prof, args)
    if prof.get("meta", {}).get("is_template"):
        print(f"{args.profile_path} still has is_template = true, so setup has not been finished. "
              "Finish setup (references/setup.md) before scanning.", file=sys.stderr)
        return 3
    return cmd_scan(prof, args)


if __name__ == "__main__":
    sys.exit(main())

