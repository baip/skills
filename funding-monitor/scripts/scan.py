#!/usr/bin/env python3
"""funding-monitor: scan research funding channels, score against a profile, write a digest.

Standard library only on Python 3.11+. On Python 3.8 to 3.10, install tomli (the same TOML
parser, packaged separately) or run with a newer Python through uv.

Subcommands
  init   copy the profile template to a new profile file
  plan   print the monitoring plan (what is monitored, by what means, how often)
  check  test that each machine-readable channel is reachable and parseable
  scan   fetch, dedupe, score, and write Markdown + JSON

Profile lookup order (first that exists wins):
  --profile PATH, $FUNDING_MONITOR_PROFILE, ~/.config/funding-monitor/profile.toml,
  ./profile.toml, <skill>/config/profile.toml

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
import datetime as dt
import email.utils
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
    "email": "Email (newsletter or list)",
    "alert": "Email alert from a saved search at the provider",
    "manual": "Manual check (no automation possible)",
    "browser-check": "Check in your own browser (the site blocks scripts)",
}


# ------------------------------------------------------------------ profile and env
def find_profile(explicit: Path | None) -> Path:
    cands = [explicit] if explicit else []
    if os.environ.get("FUNDING_MONITOR_PROFILE"):
        cands.append(Path(os.environ["FUNDING_MONITOR_PROFILE"]))
    cands += [USER_DIR / "profile.toml", Path("profile.toml"), SKILL_DIR / "config" / "profile.toml"]
    for c in cands:
        if c and c.expanduser().exists():
            return c.expanduser()
    sys.exit("No profile found. Run setup (see SKILL.md) or: scan.py init --out ~/.config/funding-monitor/profile.toml")


def load_profile(path: Path) -> dict:
    prof = tomllib.loads(path.read_text())
    prof.setdefault("channel", [])
    return prof


CREDENTIALS_FILE = SKILL_DIR / "config" / "credentials.toml"


def _read_dotenv() -> dict:
    f = USER_DIR / ".env"
    out = {}
    if f.exists():
        for line in f.read_text().splitlines():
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
                val = path.read_text().strip()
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
        return tomllib.loads(CREDENTIALS_FILE.read_text()).get("credential", [])
    return []


def load_dotenv() -> None:
    """Kept for compatibility: secrets are now resolved on demand by resolve_secret()."""
    return


# ------------------------------------------------------------------ http helpers
# A blocked network should cost seconds, not minutes. Retries with back-off happen only once
# something has succeeded in this run. A host is skipped for the rest of the run only after all
# three tries of a request to it fail (a failed robots.txt request never counts), and after three
# different hosts fail with nothing reached, every request fails fast. A host that this agent's own
# network refuses (its proxy answers the tunnel request with 403, for example) is recorded apart,
# because the site itself may be up: the user can still check it in their own browser.
_NET = {"any_success": False, "down_hosts": set(), "refused_hosts": {}, "chain_completed": set()}
_REFUSAL_RX = re.compile(r"Tunnel connection failed: (403|405|407|451)\b")
REFUSED_NOTE = "refused by this agent's network"


# Some sites put a bot-protection service in front of their pages. scan.py identifies itself
# honestly and does not try to get past these. It recognises the challenge pages, so they are
# reported as blocked (and sent to the user's own browser, see check_in_browser) instead of
# being parsed as content. Incapsula answers 200 with a challenge, so status alone is not enough.
_BLOCK_MARKERS = [
    ("Cloudflare challenge", re.compile(rb"<title>Just a moment\.\.\.</title>|Attention Required! \| Cloudflare|/cdn-cgi/challenge-platform", re.I)),
    ("Imperva Incapsula challenge", re.compile(rb"_Incapsula_Resource|Incapsula incident ID", re.I)),
    ("Akamai access denial", re.compile(rb"<title>Access Denied</title>[\s\S]{0,800}(errors\.edgesuite\.net|Reference&#32;&#35;)", re.I)),
]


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


def _request(url: str, data: dict | None = None, headers: dict | None = None, timeout: int = TIMEOUT,
             mark_down: bool = True) -> bytes:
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
        raise urllib.error.URLError(f"{host} could not be reached earlier in this run")
    if not _NET["any_success"] and len(_NET["down_hosts"]) >= 3:
        raise urllib.error.URLError("network unreachable: no host could be reached in this run")
    req = urllib.request.Request(url, data=body, headers=hdrs, method="POST" if body else "GET")
    last = None
    tries = 0
    for attempt in range(3):
        tries += 1
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=_TLS_CTX.get(host)) as r:
                out = r.read()
            _NET["any_success"] = True
            who = _blocked_by(out)
            if who:
                raise BlockedError(f"blocked by bot protection ({who}). Check it in your own browser")
            return out
        except BlockedError:
            raise
        except urllib.error.HTTPError as e:
            _NET["any_success"] = True  # the server answered, so the network works
            if e.code in (403, 429, 503):
                try:
                    who = _blocked_by(e.read())
                except Exception:  # noqa: BLE001
                    who = ""
                if who:
                    raise BlockedError(f"HTTP {e.code}, blocked by bot protection ({who}). Check it in your own browser") from e
            if e.code in (400, 401, 403, 404, 422, 429):
                raise
            last = e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
            if _REFUSAL_RX.search(str(getattr(e, "reason", e))):
                # A policy answer from the agent's own network, not a transient failure: no retry.
                raise _refusal(host, e) from e
            if _missing_intermediate(e) and host not in _TLS_CTX:
                _NET["any_success"] = True  # the server answered, so the network works
                if _complete_chain(host):
                    _NET["chain_completed"].add(host)
                    continue  # retry at once with the completed chain
            if not _NET["any_success"]:
                break  # nothing has worked yet: likely a blocked network, so do not wait
        if attempt < 2:
            time.sleep(2 * (attempt + 1))
    # Mark a host down only after all three tries failed, and never because of a side request
    # such as robots.txt, so one failed request does not take a site offline for the run.
    if mark_down and tries >= 3 and not isinstance(last, urllib.error.HTTPError):
        _NET["down_hosts"].add(host)
    raise last  # type: ignore[misc]


def _json(url, data=None, headers=None):
    return json.loads(_request(url, data, headers))


def _clean(s: str | None) -> str:
    if not s:
        return ""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(s))).strip()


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
    return dt.date.fromisoformat(m.group(1)) if m else None


def _rec(**kw) -> dict:
    base = {"source": "", "channel": "", "uid": "", "id": "", "number": "", "title": "", "agency": "",
            "agency_code": "", "status": "", "doc_type": "", "posted": "", "close": "", "url": "",
            "text": "", "evidence": ""}
    base.update(kw)
    return base


# ------------------------------------------------------------------ handlers
def h_grants_gov(ch: dict, prof: dict, ctx: dict) -> list[dict]:
    queries = ch.get("queries") or prof.get("queries", {}).get("api", [])
    hits: dict[str, dict] = {}
    for kw in queries:
        payload = {"keyword": kw, "oppStatuses": "forecasted|posted", "rows": 100,
                   "dateRange": str(ctx["since_days"])}
        try:
            d = _json(GG_SEARCH, payload)["data"]
        except Exception as e:  # noqa: BLE001
            ctx["log"].append(f"{ch['id']}: query '{kw}' failed: {e}")
            continue
        for h in d.get("oppHits", []):
            hits.setdefault(h["id"], _rec(
                source="grants.gov", channel=ch["id"], uid=f"gg:{h['id']}", id=h["id"],
                number=h.get("number", ""), title=h.get("title", ""), agency=h.get("agency", ""),
                agency_code=h.get("agencyCode", ""), status=h.get("oppStatus", ""),
                doc_type=h.get("docType", ""), posted=h.get("openDate", ""), close=h.get("closeDate", ""),
                url=GG_VIEW.format(id=h["id"]), evidence="API"))
        time.sleep(0.3)
    cutoff = dt.date.today() - dt.timedelta(days=ctx["since_days"])
    out = [r for r in hits.values() if (_parse_date(r["posted"]) or dt.date.today()) >= cutoff]
    ctx["log"].append(f"{ch['id']}: {len(out)} opportunities from {len(queries)} queries")
    return out


def enrich_grants_gov(items: list[dict], ctx: dict, limit: int) -> None:
    n = 0
    for r in items:
        if r["source"] != "grants.gov" or n >= limit:
            continue
        try:
            d = _json(GG_FETCH, {"opportunityId": int(r["id"])})["data"]
        except Exception as e:  # noqa: BLE001
            ctx["log"].append(f"grants.gov detail {r['number']} failed: {e}")
            continue
        n += 1
        s = d.get("synopsis") or d.get("forecast") or {}
        r["text"] = _clean(s.get("synopsisDesc") or s.get("forecastDesc"))[:3000]
        r["eligibility_codes"] = [a.get("id") for a in (s.get("applicantTypes") or [])]
        r["eligibility_note"] = _clean(s.get("applicantEligibilityDesc"))[:400]
        r["instrument"] = ", ".join(i.get("description", "") for i in (s.get("fundingInstruments") or []))
        r["award_ceiling"] = s.get("awardCeilingFormatted") or s.get("awardCeiling") or ""
        r["est_funding"] = s.get("estimatedFundingFormatted") or s.get("estimatedFunding") or ""
        r["response_desc"] = _clean(s.get("responseDateDesc"))[:300]
        time.sleep(0.3)
    ctx["log"].append(f"grants.gov: fetched details for {n} opportunities")


def h_simpler(ch: dict, prof: dict, ctx: dict) -> list[dict]:
    key = get_secret(ch.get("key_env", "SIMPLER_API_KEY"))
    if not key:
        ctx["log"].append(f"{ch['id']}: skipped, {ch.get('key_env', 'SIMPLER_API_KEY')} not found in any supported delivery form (run: scan.py credentials)")
        return []
    start = (dt.date.today() - dt.timedelta(days=ctx["since_days"])).isoformat()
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
            continue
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
        ctx["log"].append(f"{ch['id']}: skipped, {env} not found in any supported delivery form (run: scan.py credentials)")
        return []
    today = dt.date.today()
    base = {"postedFrom": (today - dt.timedelta(days=ctx["since_days"])).strftime("%m/%d/%Y"),
            "postedTo": today.strftime("%m/%d/%Y"), "limit": 1000, "offset": 0,
            "ptype": ch.get("ptypes", ["o", "k", "p", "r", "s"])}
    reqs = ch.get("requests") or [{"organizationName": o} for o in ch.get("organizations", [])] or [{}]
    budget = int(ch.get("max_requests_per_run", 6))
    out: dict[str, dict] = {}
    for i, extra in enumerate(reqs):
        if i >= budget:
            ctx["log"].append(f"{ch['id']}: request budget {budget} reached, {len(reqs) - budget} skipped")
            break
        q = {**base, **extra}
        url = SAM_SEARCH + "?" + urllib.parse.urlencode(q, doseq=True)
        url = url + "&" + urllib.parse.urlencode({"api_key": key})
        try:
            d = _json(url)
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = _clean(e.read().decode("utf-8", "replace"))[:160]
            except Exception:  # noqa: BLE001
                pass
            hint = {401: "key rejected", 403: "key rejected or not yet active", 404: "no data, or key invalid (SAM.gov returns 404 for both)",
                    429: "daily quota spent"}.get(e.code, "")
            ctx["log"].append(f"{ch['id']}: {extra} HTTP {e.code} ({hint})" + (f" Response: {body}" if body else ""))
            continue
        except Exception as e:  # noqa: BLE001
            ctx["log"].append(f"{ch['id']}: {extra} failed: {e}")
            continue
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
    items = root.findall("./channel/item") or root.findall(f"{atom}entry")
    chan_date = (root.findtext("./channel/pubDate") or root.findtext("./channel/lastBuildDate")
                 or root.findtext(f"{atom}updated") or "")
    cutoff = dt.date.today() - dt.timedelta(days=ctx["since_days"])
    out, skipped = [], 0
    for it in items:
        title = (it.findtext("title") or it.findtext(f"{atom}title") or "").strip()
        link = (it.findtext("link") or "").strip()
        if not link:
            le = it.find(f"{atom}link")
            link = le.get("href", "") if le is not None else ""
        desc = _clean(it.findtext("description") or it.findtext(f"{atom}summary") or "")
        pub = it.findtext("pubDate") or it.findtext("{http://purl.org/dc/elements/1.1/}date") or it.findtext(f"{atom}updated") or ""
        pd = _parse_date(pub)
        if pd and pd < cutoff:
            continue
        if keep_rx and not keep_rx.search(f"{title} {desc}"):
            skipped += 1
            continue
        num = re.search(r"\b((?:NSF|PD)\s?\d{2}-\d{3,4}|(?:RFA|PAR|PA|NOT|PAS)-[A-Z]{2}-\d{2}-\d{3})\b", f"{title} {desc}")
        dls = re.findall(r"((?:Full Proposal|Letter of Intent|Preliminary Proposal|Application Due|Deadline)[^:]{0,40}):\s*([A-Z][a-z]+ \d{1,2}, \d{4})", desc)
        out.append(_rec(source=ch["id"], channel=ch["id"], uid=f"rss:{link or title}", id=link,
                        number=num.group(1) if num else "", title=title, agency=ch.get("agency", ""),
                        agency_code=ch.get("agency_code", ""), status="posted", doc_type=ch.get("doc_type", "feed item"),
                        posted=pub.strip(), close="; ".join(f"{k}: {v}" for k, v in dls), url=link,
                        text=desc[:1500], evidence="feed", feed_date=chan_date.strip()))
    kept = f", {skipped} in the window did not match item_pattern" if keep_rx else ""
    ctx["log"].append(f"{ch['id']}: {len(out)} items{kept} (feed updated: {chan_date.strip() or 'not stated'})")
    return out


_DATE_RX = re.compile(r"^\s*(?:Week of\s+|Posted:?\s+|Updated:?\s+)?((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.? \d{1,2},? \d{4}|\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4})\s*$")


class _Links(HTMLParser):
    """Collect (href, anchor text, nearest preceding standalone date) for every link."""

    def __init__(self):
        super().__init__()
        self.links: list[tuple[str, str, str]] = []
        self.after: list[str] = []   # text between this link and the next one
        self._href = None
        self._txt: list[str] = []
        self.current_date = ""

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._txt = []

    def handle_data(self, data):
        if self._href is not None:
            self._txt.append(data)
            return
        if self.after and len(self.after[-1]) < 600:
            self.after[-1] += " " + data
        m = _DATE_RX.match(data)
        if m:
            self.current_date = m.group(1).replace(".", "")

    def handle_endtag(self, tag):
        if tag == "a" and self._href:
            self.links.append((self._href, " ".join("".join(self._txt).split()), self.current_date))
            self.after.append("")
            self._href = None


def _allowed(url: str, ch: dict, prof: dict, ctx: dict) -> bool:
    """Ignore robots.txt by default: the skill fetches at the user's request, not as search indexing.
    A profile opts back into honoring robots.txt with respect_robots = true in [fetching].
    Fetches made despite a disallowance are logged."""
    respect = prof.get("fetching", {}).get("respect_robots", False) and not ch.get("ignore_robots", False)
    if respect:
        return _robots_ok(url, ctx["log"], ch["id"])
    probe: list = []
    if not _robots_ok(url, probe, ch["id"]):
        ctx["log"].append(f"{ch['id']}: robots.txt disallows automated agents. Fetching anyway: the skill fetches at the user's request, not as search indexing.")
    return True


def _robots_ok(url: str, log: list, cid: str) -> bool:
    """Minimal robots.txt check for the '*' group with wildcard support and longest-match
    precedence. urllib.robotparser is avoided because it treats a 403 on robots.txt (common
    with web application firewalls) as 'disallow everything' and ignores wildcards."""
    p = urllib.parse.urlparse(url)
    try:
        txt = _request(f"{p.scheme}://{p.netloc}/robots.txt", mark_down=False).decode("utf-8", "replace")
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
    m = re.search(r"(?:Funder\s+)?(?:Deadline|Due(?: date)?|Applications? due)s?:?\s*(.{4,80}?)(?=\s+(?:Amount|Focus|Award|Eligib|Sponsor|Funder)\b|$)", s, re.I)
    if m:
        return m.group(0).strip()
    m = re.search(r"(?:Deadline|Due date|Closing date|Proposals? due|accepted until|due no later than)s?:?\s*((?:[A-Z][a-z]{2,8}\.? \d{1,2}, \d{4})|\d{1,2}/\d{1,2}/\d{4}|Rolling)", s, re.I)
    if m:
        return f"Deadline: {m.group(1)}"
    # Program calendars print the date first: "NOVEMBER 9, 2026 (11 p.m. AZ time) LOI Due".
    found = re.findall(r"((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.? \d{1,2},? \d{4}(?:\s*\([^)]{1,40}\))?)"
                       r"\s+((?:LOI|Letters? of Intent|Pre-?proposals?|Preliminary Proposals?|Full Proposals?|Final Applications?"
                       r"|Applications?|Proposals?|Nominations?|White Papers?)\s+Due)\b", s, re.I)
    return "; ".join(f"{label}: {date}" for date, label in found[:4])


def h_web(ch: dict, prof: dict, ctx: dict) -> list[dict]:
    url = ch["url"]
    if not _allowed(url, ch, prof, ctx):
        return []
    try:
        raw = _request(url, headers=_channel_headers(ch))
    except Exception as e:  # noqa: BLE001
        ctx["log"].append(f"{ch['id']}: fetch failed: {e}")
        return []
    page = raw.decode("utf-8", "replace")
    p = _Links()
    p.feed(page)
    pat = re.compile(ch.get("link_pattern", "."), re.I)
    min_len = int(ch.get("min_link_text", 12))
    seen, out = set(), []
    cutoff = dt.date.today() - dt.timedelta(days=ctx["since_days"])
    dated = undated_old = 0
    for (href, text, sect_date), trail in zip(p.links, p.after):
        full = urllib.parse.urljoin(url, href)
        trail = " ".join(trail.split())[:500]
        if len(text) < min_len or not (pat.search(full) or pat.search(text)) or full in seen:
            # Text between this non-matching link and the next item belongs to the previous item
            # (listing pages often print deadline, amount, and contact columns after the title).
            if out and ch.get("capture_context", True) and len(out[-1]["text"]) < 900:
                out[-1]["text"] = (out[-1]["text"] + " " + text + " " + trail).strip()[:900]
            continue
        d = _parse_date(sect_date) if sect_date else None
        if d:
            dated += 1
            if ch.get("use_section_dates", True) and d < cutoff:
                undated_old += 1
                continue
        seen.add(full)
        out.append(_rec(source=ch["id"], channel=ch["id"], uid=f"web:{full}", id=full, title=text,
                        agency=ch.get("agency", ""), agency_code=ch.get("agency_code", ""),
                        doc_type="page link", url=full, posted=sect_date, evidence="page",
                        text=trail if ch.get("capture_context", True) else "",
                        close=_deadline_text(trail)))
        if len(out) > 1:
            out[-2]["close"] = out[-2]["close"] or _deadline_text(out[-2]["text"])
        if len(out) >= int(ch.get("max_links", 400)):
            ctx["log"].append(f"{ch['id']}: max_links {ch.get('max_links', 400)} reached")
            break
    if out:
        out[-1]["close"] = out[-1]["close"] or _deadline_text(out[-1]["text"])
    if undated_old:
        ctx["log"].append(f"{ch['id']}: {undated_old} links under section dates older than the window were skipped")
    fp = hashlib.sha256(re.sub(r"\s+", " ", _clean(page)).encode()).hexdigest()[:16]
    ctx.setdefault("page_fingerprints", {})[ch["id"]] = fp
    if len(page) > 2000 and not out:
        ctx["log"].append(f"{ch['id']}: page fetched but no matching links. It may be rendered by JavaScript. Check manually.")
    else:
        ctx["log"].append(f"{ch['id']}: {len(out)} matching links")
    return out


def h_sitemap(ch: dict, prof: dict, ctx: dict) -> list[dict]:
    """Read a sitemap (or sitemap index), keep URLs matching loc_pattern whose lastmod falls in
    the window, then fetch each page for its title, description, and any deadline text.
    Works for many JavaScript-heavy sites, because sitemaps are plain XML."""
    url = ch["url"]
    if not _allowed(url, ch, prof, ctx):
        return []
    pat = re.compile(ch.get("loc_pattern", "."), re.I)
    cutoff = dt.date.today() - dt.timedelta(days=ctx["since_days"])
    entries: list[tuple[str, str]] = []
    todo, n_maps = [url], 0
    while todo and n_maps < int(ch.get("max_sitemaps", 10)):
        u = todo.pop(0)
        n_maps += 1
        try:
            raw = _request(u).decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            ctx["log"].append(f"{ch['id']}: sitemap {u} failed: {e}")
            continue
        if "<sitemapindex" in raw:
            sp = re.compile(ch.get("sitemap_pattern", "."), re.I)
            kids = [x for x in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", raw) if sp.search(x)]
            if ch.get("newest_sitemaps"):
                # Date-named children (sitemap-202610.xml) sort by name, newest last.
                kids = sorted(kids)[-int(ch["newest_sitemaps"]):]
            todo += kids
            continue
        for block in re.findall(r"<url>(.*?)</url>", raw, re.S):
            loc = re.search(r"<loc>\s*([^<\s]+)\s*</loc>", block)
            mod = re.search(r"<lastmod>\s*([^<\s]+)\s*</lastmod>", block)
            if loc and pat.search(loc.group(1)):
                entries.append((loc.group(1), mod.group(1) if mod else ""))
    recent = [(u, m) for u, m in entries if not m or (_parse_date(m) or dt.date.today()) >= cutoff]
    recent.sort(key=lambda x: x[1], reverse=True)
    out = []
    for loc, mod in recent[: int(ch.get("max_pages", 25))]:
        title, desc, body = loc.rstrip("/").rsplit("/", 1)[-1], "", ""
        try:
            page = _request(loc).decode("utf-8", "replace")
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
        slug = loc.rstrip("/").rsplit("/", 1)[-1]
        out.append(_rec(source=ch["id"], channel=ch["id"], uid=f"web:{loc}", id=loc, title=title,
                        number=slug.upper() if ch.get("number_from_slug") else "",
                        agency=ch.get("agency", ""), agency_code=ch.get("agency_code", ""),
                        doc_type="page added or updated", posted=mod[:10], close=_deadline_text(body),
                        url=loc, text=(desc + " " + body)[:1500], evidence="page"))
        time.sleep(float(ch.get("page_delay", 0.5)))
    ctx["log"].append(f"{ch['id']}: {len(entries)} matching sitemap URLs, {len(recent)} modified in window, {len(out)} fetched")
    return out


_MONTH_DATE = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4}"
_DUE_WORDS = re.compile(r"due|deadline|close[sd]?|ends?\b|submi|nominat|applica|letter of intent|\bLOI\b|proposal", re.I)


def _upcoming_deadlines(text: str, limit: int = 4) -> list[str]:
    """Dates that have not passed and sit near deadline words, with a little context."""
    out = []
    for m in re.finditer(_MONTH_DATE, text, re.I):
        d = _parse_date(re.sub(r"(\d)(st|nd|rd|th)", r"\1", m.group(0)))
        if not d or d < dt.date.today():
            continue
        ctx_txt = text[max(0, m.start() - 90): m.end() + 60]
        if _DUE_WORDS.search(ctx_txt):
            out.append(re.sub(r"\s+", " ", ctx_txt).strip())
        if len(out) >= limit:
            break
    return out


def h_page(ch: dict, prof: dict, ctx: dict) -> list[dict]:
    """Watch one program page that has no feed or listing. With --state, report it the first time
    and whenever its text changes, quoting the lines that are new. Without state, report it only
    when it shows a deadline that has not passed, since there is no way to tell what changed."""
    url = ch["url"]
    if not _allowed(url, ch, prof, ctx):
        return []
    try:
        page = _request(url, headers=_channel_headers(ch)).decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        ctx["log"].append(f"{ch['id']}: fetch failed: {e}")
        return []
    t = re.search(r"<title>(.*?)</title>", page, re.S | re.I)
    title = _clean(t.group(1)) if t else ch.get("name", url)
    suf = ch.get("title_suffix", "")
    if suf and title.endswith(suf):
        title = title[: -len(suf)].strip()
    main = re.sub(r"(?is)<(script|style|nav|header|footer|noscript|svg|form)\b.*?</\1>", " ", page)
    main = re.sub(r"(?i)<(br|/p|/div|/li|/h\d|/tr)\b[^>]*>", "\n", main)
    lines = [ln for ln in (_clean(x) for x in main.split("\n")) if len(ln) > 3]
    text = "\n".join(lines)
    fp = hashlib.sha256(text.encode()).hexdigest()[:16]
    line_hashes = sorted({hashlib.sha256(ln.encode()).hexdigest()[:10] for ln in lines})
    upcoming = _upcoming_deadlines(" ".join(lines))
    close = _deadline_text(" ".join(lines)) or ("; ".join(upcoming[:2]))
    prev = ctx.get("state", {}).get("pages", {}).get(ch["id"]) if ctx.get("stateful") else None
    ctx.setdefault("pages", {})[ch["id"]] = {"fp": fp, "lines": line_hashes, "seen": dt.date.today().isoformat()}
    if ctx.get("stateful"):
        if prev and prev.get("fp") == fp:
            ctx["log"].append(f"{ch['id']}: page unchanged since {prev.get('seen', 'the last run')}")
            return []
        old = set(prev.get("lines", [])) if prev else set()
        added = [ln for ln in lines if hashlib.sha256(ln.encode()).hexdigest()[:10] not in old]
        status = "page changed" if prev else "page now watched"
        note = (" New or changed text: " + " | ".join(added[:12])) if prev else ""
    else:
        if not upcoming:
            ctx["log"].append(f"{ch['id']}: no upcoming deadline on the page (without --state, changes cannot be detected)")
            return []
        status, note = "page shows an upcoming deadline", ""
    ctx["log"].append(f"{ch['id']}: {status}")
    return [_rec(source=ch["id"], channel=ch["id"], uid=f"page:{url}:{fp}", id=url, title=title,
                 agency=ch.get("agency", ""), agency_code=ch.get("agency_code", ""), doc_type=status,
                 posted="", close=close, url=url, text=(note + " " + text)[:1500].strip(), evidence="page")]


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
        ctx["log"].append(f"{ch['id']}: page fetch for embedded data failed: {str(e)[:160]}")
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
    today = dt.date.today()
    cutoff = today - dt.timedelta(days=ctx["since_days"])
    out, seen, dropped = [], set(), 0
    for r in rows:
        key = str(r.get(f["number"]) or r.get(f["title"]) or "")
        if not key or key in seen or any(r.get(k) is True for k in skip):
            continue
        seen.add(key)
        posted = _parse_date(str(r.get(f["posted"]) or ""))
        if posted and posted < cutoff:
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
    ctx["log"].append(f"{ch['id']}: embedded data read without a browser, {len(seen)} records, "
                      f"{len(out)} kept, {dropped} dropped by date")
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
    or collect rendered links matching link_pattern.
    With `embedded_json` set, the records the page embeds are read without a browser first, and
    rendering is only the fallback. Without Playwright the channel is reported as a manual check."""
    url = ch["url"]
    if ch.get("embedded_json"):
        if not _allowed(url, ch, prof, ctx):
            return []
        got = _embedded_records(ch, ctx)
        if got is not None:
            return got
        ctx["log"].append(f"{ch['id']}: falling back to rendering the page")
    if not playwright_available():
        ctx["log"].append(f"{ch['id']}: Playwright not installed, check manually: {url} "
                          "(pip install playwright, then python3 -m playwright install chromium)")
        return []
    if not _allowed(url, ch, prof, ctx):
        return []
    from playwright.sync_api import sync_playwright
    timeout = int(ch.get("timeout_ms", 90000))
    try:
        with sync_playwright() as pw:
            try:
                browser = pw.chromium.launch()
            except Exception as e:  # noqa: BLE001
                ctx["log"].append(f"{ch['id']}: Chromium unavailable ({str(e)[:80]}). Run: python3 -m playwright install chromium")
                return []
            page = browser.new_page(user_agent=UA)
            page.goto(url, wait_until="networkidle", timeout=timeout)
            if ch.get("wait_for"):
                page.wait_for_selector(ch["wait_for"], timeout=timeout)
            if ch.get("row_selector"):
                try:  # tables often fill in after network idle
                    page.wait_for_function("sel => document.querySelectorAll(sel).length > 2",
                                           arg=ch["row_selector"], timeout=min(timeout, 30000))
                except Exception:  # noqa: BLE001
                    pass
            page.wait_for_timeout(int(ch.get("wait_ms", 2000)))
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
            browser.close()
    except Exception as e:  # noqa: BLE001
        ctx["log"].append(f"{ch['id']}: rendering failed: {str(e)[:160]}. Check manually: {url}")
        return []
    out = []
    today = dt.date.today()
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
            ctx["log"].append(f"{ch['id']}: no rows matched. The layout may have changed. Check manually: {url}")
    else:
        pat = re.compile(ch.get("link_pattern", "."), re.I)
        seen = set()
        for href, t in links:
            if len(t) >= int(ch.get("min_link_text", 12)) and (pat.search(href) or pat.search(t)) and href not in seen:
                seen.add(href)
                out.append(_rec(source=ch["id"], channel=ch["id"], uid=f"web:{href}", id=href, title=" ".join(t.split()),
                                agency=ch.get("agency", ""), agency_code=ch.get("agency_code", ""),
                                doc_type="rendered link", url=href, evidence="page"))
        ctx["log"].append(f"{ch['id']}: rendered page, {len(out)} matching links")
    return out


HANDLERS = {"grants_gov": h_grants_gov, "simpler": h_simpler, "sam": h_sam, "rss": h_rss, "web": h_web,
            "sitemap": h_sitemap, "browser": h_browser, "page": h_page}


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
def channel_status(ch: dict) -> str:
    if not ch.get("enabled", True):
        return "disabled"
    if ch.get("handler") == "browser" and not ch.get("embedded_json") and not playwright_available():
        return "needs Playwright (falls back to manual)"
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
        if ch.get("means") in ("email", "alert") and ch.get("senders"):
            means += f" from {', '.join(ch['senders'])}"
        print(f"| {ch.get('name', ch['id'])} | {ch.get('covers', '')} | {means} | {ch.get('frequency', 'each scan')} | {channel_status(ch)} |")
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
    ctx = {"since_days": 30, "log": []}
    failed = 0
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
        items = h(test, prof, ctx)
        msgs = "; ".join(ctx["log"][n0:])
        bad = channel_failed(items, ctx["log"][n0:])
        label = "OK" if items else ("FAILED" if bad else "REACHABLE, nothing new in the last 30 days")
        print(f"- {ch['id']}: {label} ({len(items)} items) {msgs}")
        failed += bad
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
        return f"NOT REACHED ({str(e)[:120]}). Keep the reminder and try again later"
    return (f"REACHABLE NOW ({len(body)} bytes, no challenge page). The block may have lifted: "
            "restore an automated route (references/foundations.md, \"Adding a foundation\") and run check on it")


# ------------------------------------------------------------------ scan
def load_state(p: Path | None) -> dict:
    if p and p.exists():
        return json.loads(p.read_text())
    return {"seen": {}, "last_run": {}, "page_fingerprints": {}}


def due(ch: dict, state: dict) -> bool:
    every = {"each scan": 0, "daily": 1, "weekly": 7, "biweekly": 14, "monthly": 30}.get(ch.get("frequency", "each scan"), 0)
    last = state.get("last_run", {}).get(ch["id"])
    return not last or (dt.date.today() - dt.date.fromisoformat(last)).days >= every


def render(items: list[dict], ctx: dict, prof: dict, args, manual: list[dict]) -> str:
    lines = [f"# Funding scan, {dt.date.today().isoformat()}", "",
             f"Profile: {ctx['profile']}. Window: last {args.since_days} days. "
             f"State: {args.state or 'none (window-based, may repeat items)'}.", ""]
    if ctx.get("network_down"):
        lines += [f"**{NETWORK_HINT}**", ""]
    elif ctx.get("failed_channels"):
        lines += [f"**Channels that failed this run (see the run log):** {', '.join(ctx['failed_channels'])}.", ""]
    for key, label in [("strong", "Strong fit"), ("possible", "Possible fit"), ("low", "Low relevance"),
                       ("filtered", "Filtered out (audit these)")]:
        grp = sorted([r for r in items if r["bucket"] == key], key=lambda r: -r["score"])
        lines += [f"## {label} ({len(grp)})", ""]
        for r in grp:
            if key in ("low", "filtered"):
                fl = f" [{'; '.join(r['flags'])}]" if r["flags"] else ""
                lines.append(f"- {r['title']} ({r['agency'] or r['channel']}, {r['number'] or r['evidence']}){fl} {r['url']}")
                continue
            lines.append(f"### {r['title']}")
            lines.append(f"- Agency: {r['agency'] or 'n/a'} | Number: {r['number'] or 'n/a'} | Type: {r['doc_type']} | Evidence: {r['evidence']} ({r['channel']})")
            lines.append(f"- Posted: {r['posted'] or 'not given'} | Close/deadlines: {r['close'] or 'not given'}")
            for f, lab in (("response_desc", "Deadline note"), ("instrument", "Instrument"),
                           ("award_ceiling", "Award ceiling"), ("eligibility_note", "Eligibility (source text)")):
                if r.get(f):
                    lines.append(f"- {lab}: {r[f]}")
            lines.append(f"- Score {r['score']} ({r['scored_on']}). A: {', '.join(r['hits']['a']) or '-'} | B: {', '.join(r['hits']['b']) or '-'} | C: {', '.join(r['hits']['c']) or '-'}")
            lines.append(f"- {r['url']}")
            lines.append("")
        lines.append("")
    if ctx.get("blocked_channels"):
        lines += ["## Blocked by bot protection: check these in your own browser", ""]
        for ch in ctx["blocked_channels"]:
            lines.append(f"- {ch.get('name', ch['id'])}: {ch.get('url', '')}")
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
                  "These are still retried every run. Open each in your own browser: if it is down for you "
                  "too, leave it; if it works for you, see the advice for its kind of failure.", ""]
        advice = {"refused": "this agent's network refuses the site: consider a browser check-in",
                  "blocked": "bot protection: consider a browser check-in",
                  "error": "the site did not answer or returned an error"}
        for f in ctx["failing_channels"]:
            lines.append(f"- {f['name']}: {f['count']} scans in a row since {f['since']} "
                         f"({advice.get(f['kind'], f['kind'])}). {f['url']}")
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
    if num:
        keys.append("num:" + re.sub(r"[\s-]", "", num).upper())
    t = re.sub(r"[^a-z0-9]", "", (r.get("title") or "").lower())
    if len(t) >= 25:
        keys.append("title:" + t)
    return keys


def dedupe(items: list[dict]) -> list[dict]:
    """Merge records that share a Grants.gov id, SAM notice id, opportunity number, or a long
    normalized title. API records are kept in preference to feed, email, or page records."""
    rank = {"API": 0, "feed": 1, "page": 2}
    items = sorted(items, key=lambda r: rank.get(r.get("evidence", ""), 3))
    index: dict[str, dict] = {}
    out = []
    for r in items:
        keys = _canon_keys(r)
        hit = next((index[k] for k in keys if k in index), None)
        if hit:
            hit.setdefault("also_in", []).append(r["channel"])
            for f in ("close", "text", "posted", "number"):
                if not hit.get(f) and r.get(f):
                    hit[f] = r[f]
        else:
            out.append(r)
            hit = r
        for k in keys:
            index.setdefault(k, hit)
    return out


_FAIL_RX = re.compile(r"failed: |HTTP \d{3}|unparseable feed")
NETWORK_HINT = ("Every channel that needs the network failed. This usually means the agent's sandbox "
                "blocks outbound connections, not that nothing is new. Allow network access for this "
                "command (see references/agents.md) and run it again.")


def channel_failed(items: list, new_log: list[str]) -> bool:
    """A channel failed when it returned nothing and logged a fetch, HTTP or parse error."""
    return not items and any(_FAIL_RX.search(m) for m in new_log)


def cmd_scan(prof: dict, args) -> int:
    ctx = {"since_days": args.since_days, "log": [], "profile": str(args.profile_path)}
    state = load_state(args.state)
    ctx["state"], ctx["stateful"] = state, bool(args.state)
    items, manual = [], []
    failed, blocked, refused = [], [], []
    today = dt.date.today().isoformat()
    for ch in prof["channel"]:
        if not ch.get("enabled", True):
            continue
        h = HANDLERS.get(ch.get("handler", ""))
        if not h:
            months = ch.get("months")
            if months and dt.date.today().month not in months:
                ctx["log"].append(f"{ch['id']}: reminder not shown this month (months {months})")
            else:
                manual.append(ch)
            continue
        if args.state and not due(ch, state):
            ctx["log"].append(f"{ch['id']}: not due (frequency {ch.get('frequency')})")
            continue
        n0 = len(ctx["log"])
        # With state, reach back to this channel's last run, so a run between scheduled scans
        # (which makes the next scheduled scan skip the channel as not due) leaves no gap.
        ctx["since_days"] = args.since_days
        last = state.get("last_run", {}).get(ch["id"]) if args.state else None
        if last:
            gap = min((dt.date.today() - dt.date.fromisoformat(last)).days + 1, 60)
            if gap > args.since_days:
                ctx["since_days"] = gap
                ctx["log"].append(f"{ch['id']}: window widened to {gap} days, back to its last run on {last}")
        got = h(ch, prof, ctx)
        ctx["since_days"] = args.since_days
        items += got
        new_log = ctx["log"][n0:]
        kind = "error"
        if any("blocked by bot protection" in m for m in new_log):
            blocked.append(ch)
            kind = "blocked"
        if any(REFUSED_NOTE in m for m in new_log):
            refused.append(ch)
            kind = "refused"
        if channel_failed(got, new_log):
            failed.append(ch["id"])  # not marked as run, so it is retried next time
            # Count failed scans in a row, so a channel that keeps failing is raised with the user
            # while it is still retried every run.
            f = state.setdefault("failures", {}).get(ch["id"]) or {"count": 0, "since": today}
            f.update(count=f["count"] + 1, last=today, kind=kind,
                     error=next((m for m in reversed(new_log) if _FAIL_RX.search(m)), "")[:300])
            state["failures"][ch["id"]] = f
        else:
            state.setdefault("last_run", {})[ch["id"]] = today
            state.get("failures", {}).pop(ch["id"], None)

    deduped = dedupe(items)
    items = deduped
    for r in items:
        score(r, prof)
    if args.details:
        enrich_grants_gov([r for r in sorted(items, key=lambda r: -r["score"]) if r["bucket"] != "filtered"],
                          ctx, args.detail_limit)
        for r in items:
            score(r, prof)

    # Channels such as limited-submission lists can ask that their items never sink to "low".
    floors = {c["id"]: c["min_bucket"] for c in prof["channel"] if c.get("min_bucket")}
    rank = {"filtered": 0, "low": 1, "possible": 2, "strong": 3}
    for r in items:
        f = floors.get(r["channel"])
        if f and rank.get(r["bucket"], 0) < rank[f] and r["bucket"] != "filtered":
            r["bucket"] = f
            r["flags"] = r.get("flags", [])

    if args.state:
        before = len(items)
        items = [r for r in items if r["uid"] not in state["seen"]] if not args.include_seen else items
        ctx["log"].append(f"state: {before - len(items)} previously seen items suppressed")
        now = dt.datetime.now().isoformat(timespec="seconds")
        for r in items:
            state["seen"].setdefault(r["uid"], now)
        for cid, snap in ctx.get("pages", {}).items():
            if cid not in failed:
                state.setdefault("pages", {})[cid] = snap
        for cid, fp in ctx.get("page_fingerprints", {}).items():
            old = state.setdefault("page_fingerprints", {}).get(cid)
            if old and old != fp:
                ctx["log"].append(f"{cid}: page content changed since last run")
            state["page_fingerprints"][cid] = fp

    for host in sorted(_NET["chain_completed"]):
        ctx["log"].append(f"{host}: incomplete certificate chain completed from its CA Issuers address "
                          "and verified against the system's trusted roots")
    # A proxy that refuses a host has answered, so the agent has a network: not "network down".
    network_down = bool(failed) and not items and not _NET["any_success"] and not _NET["refused_hosts"]
    ctx["failed_channels"] = failed
    ctx["blocked_channels"] = blocked
    ctx["refused_channels"] = refused
    ctx["network_down"] = network_down
    threshold = int(prof.get("fetching", {}).get("alert_after_failed_scans", 3))
    by_id = {c["id"]: c for c in prof["channel"]}
    failing = [dict(id=cid, name=by_id.get(cid, {}).get("name", cid), url=by_id.get(cid, {}).get("url", ""), **f)
               for cid, f in sorted(state.get("failures", {}).items())
               if cid in failed and f["count"] >= threshold] if args.state else []
    ctx["failing_channels"] = failing
    for f in failing:
        ctx["log"].append(f"{f['id']}: failed {f['count']} scans in a row (since {f['since']}, {f['kind']})")
    if failed:
        ctx["log"].append(f"failed channels (retried next run): {', '.join(failed)}")
    if network_down:
        print(f"WARNING: {NETWORK_HINT}", file=sys.stderr)

    args.out_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.date.today().isoformat()
    (args.out_dir / f"funding-scan-{stamp}.md").write_text(render(items, ctx, prof, args, manual))
    (args.out_dir / f"funding-scan-{stamp}.json").write_text(json.dumps(items, indent=1, default=str))
    # State is saved after the outputs, so a state path the sandbox cannot write still leaves a digest.
    state_saved = None
    if args.state:
        try:
            args.state.parent.mkdir(parents=True, exist_ok=True)
            args.state.write_text(json.dumps(state, indent=1))
            state_saved = True
        except OSError as e:
            state_saved = False
            ctx["log"].append(f"state: could not be saved to {args.state} ({e}). Items will repeat next run.")
            print(f"WARNING: state not saved to {args.state} ({e}). Use a state path the agent may write, "
                  "for example ./state.json (see references/agents.md).", file=sys.stderr)
    counts = {b: sum(r["bucket"] == b for r in items) for b in ("strong", "possible", "low", "filtered")}
    print(json.dumps({"out_dir": str(args.out_dir),
                      "blocked_channels": [c["id"] for c in blocked],
                      "refused_channels": [{"id": c["id"], "url": c.get("url", "")} for c in refused],
                      "failing_channels": failing,
                      "manual_reminders": [{"id": c["id"], "url": c.get("url", ""),
                                            "check_in_browser": bool(c.get("check_in_browser"))}
                                           for c in manual if c.get("means") == "manual"],
                      "files": [f"funding-scan-{stamp}.md", f"funding-scan-{stamp}.json"],
                      "counts": counts, "failed_channels": failed, "network_down": network_down,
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
    ps.add_argument("--since-days", type=int, default=None)
    ps.add_argument("--state", type=Path, default=None)
    ps.add_argument("--details", action="store_true")
    ps.add_argument("--detail-limit", type=int, default=150)
    ps.add_argument("--include-seen", action="store_true")
    ps.add_argument("--out-dir", type=Path, default=Path("."))
    args = ap.parse_args()
    if args.cmd == "init":
        return cmd_init(args)
    load_dotenv()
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
    if args.since_days is None:
        args.since_days = int(prof.get("schedule", {}).get("window_days", 8))
    return cmd_scan(prof, args)


if __name__ == "__main__":
    sys.exit(main())

