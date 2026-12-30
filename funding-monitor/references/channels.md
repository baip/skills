# Adding and editing channels

Read this when the user wants to monitor a new source ("also watch the Dreyfus Foundation page", "add the ACS newsletter", "track this RSS feed") or change how an existing one is monitored.

## Pick the means

Prefer the most structured option the source offers, because structure gives dates, numbers, and reliable dedupe.

1. **api**: only the built-in handlers (`grants_gov`, `simpler`, `sam`). A new API needs code in scan.py. Offer to write the handler if the user wants it, following the pattern of the existing ones.
2. **rss**: look for a feed before scraping. Check the page source for `<link rel="alternate" type="application/rss+xml">` or `application/atom+xml`, and try common paths (`/feed`, `/rss`, `/rss.xml`). Handler `rss` reads RSS 2.0 and Atom, with the full text when the feed carries it. For a news feed that mixes calls with other posts (most foundations and societies), set `item_pattern = "funding-calls"`. A post with an upcoming date near a deadline word is kept in any case. A feed that does not reach back over the whole scan window is handed to the agent, so name the site's news or listing page in `covers`.
3. **email**: newsletters and listservs. The user subscribes (guide them with `references/email-lists.md`), then you record the sender address. Read during the email sweep.
4. **alert**: a saved search at a provider (Simpler.Grants.gov, SAM.gov, Pivot-RP, GrantForward, Candid) that emails results. Record the sender once the first alert arrives.
5. **sitemap**: when a listing page needs JavaScript, check `/sitemap.xml` (or the `Sitemap:` line in robots.txt). Handler `sitemap` keeps URLs matching `loc_pattern` whose `lastmod` falls in the scan window (or that give none) and fetches each page for its title and deadline. With `--state` each page is reported once. `report_updates = true` reports it again when its `lastmod` changes, for program pages that are rewritten each cycle at the same address. Use it only where the `lastmod` dates differ from page to page. Some sites renew them all at once, and then every page would come back each time, so watch the program page instead (`page`). If you use `sitemap` on such a site without `report_updates`, set `max_pages` to at least the number of matching pages and leave dead addresses out of `loc_pattern`, because every page then counts as edited on each scan: those left out keep the channel partly read and are handed over, as are those that fail. Do the same for a sitemap without `lastmod` dates, because pages beyond `max_pages` are not read again once they were reported. The channel is handed to the agent when fewer than `min_matches` pages match, because the site may have moved them, and when the sitemap or a new or edited page cannot be read. When a page's layout misleads the general deadline reader, such as a table with a column for each program, set `deadline_regex`.
6. **web**: scrape links from a page that lists opportunities. Handler `web` collects links whose URL or text matches `link_pattern`, and uses standalone dates on the page (such as weekly section headings) to drop links older than the scan window. It reads one page unless `max_next_pages` is set. Then it follows the page's `rel="next"` links to that many further pages, and on a dated list, newest first, it stops at the first entry more than 7 days older than the window. When links or pages are left over, or every dated link is new, the channel is handed to the agent, because more may follow.
7. **page**: one program page with no feed, listing or useful sitemap (common for company programs). Handler `page` reports the page the first time ("page now watched") and whenever its text changes, quoting the new or changed lines; an unchanged page gives nothing. Clock times, "3 minutes ago", counters and "Last updated" dates are ignored, while years, money amounts, opportunity numbers and dates on lines about a deadline or an opening still count, with or without a year. A page that changes on 3 runs in a row is marked "changes on most runs" (still reported). Page items never sink below "possible". Without `--state`, scan.py saves the page text and hands it to the agent to read against `covers` (kind `read` in `agent_checks`), and still reports an upcoming deadline it finds. A page that comes back with too little text (a JavaScript shell) is "thin": its last good snapshot is kept, the agent checks it with its own browser tool, and after 2 thin runs in a row it is listed with `failing_channels` under kind `thin`, with the advice to try `handler = "browser"`. This threshold of 2 is separate from `alert_after_failed_scans`. Write a `covers` text for every page channel: it is what the agent judges the page against.
8. **browser**: the page needs JavaScript and has no sitemap or feed. First look in the page source for the records themselves: many JavaScript tables are filled from a data literal in the page (`const rows = [ {...}, ... ]`). If so, set `embedded_json` to that variable's name and map its fields, and scan.py reads the records with a plain request, using the browser only if that fails (the DOE Exchange works this way). When the source lists drafts before they are published, map `posted` to the publication date and set `skip_undated = true`: records without that date are held back until they get one. Otherwise handler `browser` renders it with headless Chromium through the optional Playwright package (`pip install playwright`, then `python3 -m playwright install chromium`). Use `row_selector` and `columns` to read table rows from the rendered page (most robust, and it captures each row's link), `row_regex` with named groups when the content is not a table, or `link_pattern` to collect rendered links. With none of the three, the rendered text is watched for changes exactly like a `page` channel (plan calls it "Rendered page watch"). Rendering waits for the page's load event, then up to 10 seconds for the network to go quiet. Pages that keep loading data after the page is shown (single-page apps) need `wait_for` (a CSS selector for the content) or a longer `wait_ms`; without them they may come back thin and be handed to the agent. A rendered page that answers a recognised bot-protection screen is handed to the agent (kind `browse`), because whether a site answers with one depends on the agent's network; one that returns another error status fails. If the screen comes back 3 runs in a row, the channel is listed in `failing_channels` with kind `challenge`, and an agent whose own browser tool is also blocked changes its own profile to a browser check-in, not the shared template. Without Playwright, or when nothing matches, scan.py hands the channel to the agent (kind `browse` in `agent_checks`), which checks the page with its own browser tool (Scan step 4 in SKILL.md). Prefer options 2 to 6 when they work, because rendering is slower and breaks when the layout changes.
9. **manual**: the page requires a login, the site blocks scripts with a bot-protection challenge, or, when the profile honors robots.txt, its robots.txt disallows automated agents. It appears in the plan and digest as a reminder to check by hand. Add `check_in_browser = true` when the site blocks scripts, so a live session opens it in the user's own browser (see "Sites that block scripts" in `references/foundations.md`), and `months` to show the reminder from a month before the call usually opens through its deadline. Blocked channels follow "2a" in `references/setup.md`: a month-limited reminder, scheduled with the host agent where possible, and a re-check now and then with `check --blocked`.

## Test before saving

1. Fetch the URL once with your web-fetch tool or `curl -sL` and look at it.
2. Add the block with `enabled = true`, then run `python3 <skill-dir>/scripts/scan.py --profile <profile> check --channel <id>`.
3. Read the result:
   - `OK (n items)`: look at a few items in a scan without `--state` and with `--out-dir ./out/period`, to confirm the links are real opportunities, not navigation.
   - `OK, but also handed to the agent (n items)`: the channel returned items, but something else needs a look. The reason is in the log line.
   - `REACHABLE, nothing new in the last 30 days`: the source answered but had nothing in the test window. Normal for quiet feeds.
   - `WATCHABLE`, with the text length, line count and first lines: a page watch read real content. Check that the first lines are the page's content, not navigation.
   - `THIN`: the page came back with too little text, usually because it is built by JavaScript. Switch it to `handler = "browser"` (a rendered page watch), or raise or lower `min_text_chars` if the page is genuinely short.
   - `HANDED TO THE AGENT`: scan.py could not settle the channel (for example Playwright is missing); the reason is in the log line.
   - `blocked by bot protection (...)`: the site answers scripts with a challenge page. scan.py does not try to get past it. First open the page with the agent's own browser tool (not one attached to the user's browser). A scripted challenge establishes only that scripts are blocked. It does not establish that the user's own browser is needed. If the agent's browser tool loads the page, use means = "browser" with handler = "browser" and no extraction fields, with a covers text saying what to look for, so the rendered text is watched and the scanner hands the page to the agent when it cannot render. The same happens when the rendered page answers a bot-protection screen. Make a browser check-in only when the agent's browser tool is also blocked. A browser check-in is `means = "manual"` with `check_in_browser = true` and `months`, as "2a" in `references/setup.md` describes. `check --blocked` later re-tests every browser check-in.
   - `refused by this agent's network (proxy answered 403)`: the agent's own network, usually its outbound proxy, would not connect to the host. The site may be up and reachable from the user's own browser. Offer the user a browser check-in, as "Sites this agent's network cannot reach" in `references/foundations.md` describes.
   - `certificate verify failed`: scan.py already tried to complete an incomplete chain from the certificate's CA Issuers address (the check output says so when it worked). If it still fails, the certificate itself is wrong or expired. Never turn verification off. Report the host.
   - `The proxy may have rejected an incomplete certificate chain`: an HTTPS connection through the agent's outbound proxy ended without an answer. Some proxies do this when a site does not send its intermediate certificate, and scan.py then sees no certificate error to repair. An outage or a proxy rule looks the same. Follow "Sites this agent's network cannot reach" in `references/foundations.md`, which starts with the user's own browser. If the site opens there but `check` still fails, its chain can still be incomplete, because browsers usually complete it themselves. Two tests help:
     - The site: look up its host name (and the one the browser ends up at, if different) at https://www.ssllabs.com/ssltest/, or ask the user to. "Chain issues" in the report says whether the chain is incomplete. A complete chain rules this cause out.
     - The proxy: from the agent's machine, request https://badssl.com/ and https://incomplete-chain.badssl.com/ about eight times each, a few seconds apart, because both also close some connections at random. The test counts only if the first opens at least once. Then the cause is likely if the second always closes without an answer, and unlikely if it gives a certificate error or its page even once.

     Give the results to whoever runs the proxy and ask why the connection ends. If the chain is incomplete, ask the site's operator to send the missing certificate, or the proxy's operator to add it. Never turn verification off.
   - `the page was fetched but no links matched`: either adjust `link_pattern`, or the page is JavaScript-rendered (an HTML shell under about 10 KB is a strong sign). Then try a sitemap, then `browser`, then `manual`. A quiet week on a dated page (links matched, all older than the window) is not this. For a listing that is honestly empty at times, set `may_be_empty = true`.
   - `the sitemap was fetched but only N of its M addresses match loc_pattern`: look first whether `config/profile.template.toml` has a newer block with the same `id`. Otherwise find where the pages are now and correct `loc_pattern`. If child sitemaps were left unread, raise `max_sitemaps` or narrow `sitemap_pattern`. For a listing that is honestly empty at times, set `min_matches = 0`.
   - `deadline_regex found no date, but upcoming dates are shown`: the page's layout changed. Correct the pattern, or remove it if the general reader now finds the right date.
   - `robots.txt disallows`: note it in Coverage notes and fetch anyway, since fetching despite robots.txt is the default for a user-directed scan. If the profile honors robots.txt (`respect_robots = true`), switch to `manual` or set `ignore_robots = true` on the channel, keep the frequency weekly or slower, and mention that the site's terms of use may still restrict automated access.
   - dates on the page are deadlines rather than posting dates: set `use_section_dates = false`, otherwise current items are dropped as "old" once the first deadline has passed. A first test can look right, so read the page and decide what its dates are. Text printed after each matching link (deadline, amount, contact columns) is attached to that item, and a sponsor printed above a list of links goes to the first of them. A deadline or a sponsor printed alone above each title is attached to the call before it, so set `capture_context = false` there. Scraped deadlines should be confirmed on the item's own page before they go in a digest.
   - `every dated link on the page is inside the scan window`, scan after scan: the page shows one date for the whole list, not one for each call. Set `use_section_dates = false` and scan with `--state`.
   - many hundreds of links: add `use_section_dates` (default true) if the page has dated sections, or lower `max_links`, or tighten `link_pattern`.
4. Show the user the updated `scan.py plan` row.
5. The next scan with the usual `--state` looks back 60 days for the new channel by itself, so calls that opened earlier and are still open are shown. To see them now, scan with the usual `--state` and `--out-dir` and a copy of the profile that holds only this channel. Leave out `--since-days`. If your files are not kept between sessions, scan that copy once without `--state` and with `--since-days 60 --out-dir ./out/period` instead, and do what its `covers` text says for a new channel.

## Channel fields

```toml
[[channel]]
id = "short-unique-id"          # required, lowercase, used in logs and state
name = "Human-readable name"     # shown in the plan
covers = "What kinds of opportunities this source carries"
means = "rss"                    # api | rss | sitemap | web | page | browser | email | alert | manual
handler = "rss"                  # grants_gov | simpler | sam | rss | sitemap | web | page | browser
url = "https://..."              # rss, web, manual
frequency = "weekly"             # each scan | daily | weekly | biweekly | monthly
enabled = true
# ignore_robots = true            # only to make the choice explicit here; [fetching] already ignores robots.txt by default
agency = "Funder name"           # optional label for items from rss and web channels
agency_code = "NSF"              # optional, used for agency boosts
tags = ["energy"]                # optional, used by setup to suggest channels
min_bucket = "possible"          # optional: items from this channel never fall below this bucket

# rss only
item_pattern = "funding-calls"   # keep only call-like items (apply, call for, new program, launches, LOI, deadline...); or your own regex

# web only
link_pattern = "regex"           # matched against full URL or link text, case-insensitive
min_link_text = 12               # ignore short link texts such as "More". Lower it when link_pattern is specific, because some calls have short names (the log counts the links skipped)
max_links = 400                  # when it is reached, the channel is handed to the agent as incomplete
max_next_pages = 4               # follow the list's rel="next" links to this many further pages (default 0)
use_section_dates = true         # skip links under standalone dates older than the window. Set false when the page's dates are deadlines, not posting dates (then run with --state to get new-only items)
capture_context = false          # do not attach the text around a link to its item, or read a deadline from it (default true)
may_be_empty = true              # the listing is honestly empty at times: no hand-off to the agent when nothing matches

# sitemap only
loc_pattern = '/opportunities/[^/]+$'   # TOML literal string: no doubled backslashes
title_suffix = "| Site Name"     # trimmed from page titles
number_from_slug = true          # use the last URL segment as the opportunity number
min_matches = 4                  # hand the channel to the agent when fewer pages match. Default 1, or 0 with newest_sitemaps. For a loc_pattern that lists fixed pages, their number
report_updates = true            # with --state, report a page again when its lastmod changes (default false)
deadline_regex = 'Nominations due:? ([A-Z][a-z]+ \d{1,2}, \d{4})'   # replaces the general deadline reader. Group 1 is the date, matched against the page text without tags
max_pages = 25                   # pages fetched per run. With --state the rest wait for the next run, without it they are handed to the agent
max_sitemaps = 10                # sitemap files read per run, counting the index
sitemap_pattern = '/sitemap-\d+\.xml$'   # in a sitemap index, follow only these child sitemaps (skip image and video ones)
newest_sitemaps = 2              # with date-named child sitemaps (sitemap-202610.xml), read only the newest N
page_delay = 0.5                 # seconds between page fetches; raise it to honor a robots.txt Crawl-delay

# page, and browser with no row_selector, row_regex or link_pattern: watched for changes
title_suffix = "| Site Name"
min_text_chars = 300             # less text than this means a page shell ("thin"); lower it for genuinely short pages
agent_check = "always"           # any handler: covers asks for more than the watched page (linked pages), so the agent checks it on every run that checks the channel (every scan without --state; with it, as its frequency schedules, starting with the first run)

# manual only
check_in_browser = true          # the site blocks scripts: open it in the user's own browser in a live session
months = [6, 7, 8, 9]            # show the reminder only in these months: from a month before the call opens through its deadline

# browser only. Records embedded in the page are read without a browser when embedded_json is set.
embedded_json = "dbFOAList"     # JavaScript variable the page assigns its records to
fields = { number = "FoaNumber", title = "FoaTitle", posted = "ApprovedForPublicDate", desc = "Description" }  # also due, agency, doc_type
skip_if_true = ["Archived"]      # drop records where any of these fields is true
skip_undated = true              # hold back records with no posted date (drafts) until they get one. If none has a date, the channel is handed to the agent
link_template = "https://example.org/Details.aspx?Id={Id}"   # record fields fill the braces
timeout_s = 180                  # for very large pages
# Rendering (optional Playwright dependency), the fallback. Prefer row_selector over row_regex.
row_selector = "[role=row]"      # CSS selector for table rows in the rendered page
cell_selector = "td, [role=cell], [role=gridcell]"
columns = ["title", "desc", "due", "category"]   # field name per cell; "" skips a cell
filter = { field = "category", regex = "Limited Submission" }
row_regex = '^(?P<number>\S+)\t(?P<title>[^\t\n]+)$'   # named groups: number title desc due posted agency link
keep = "upcoming"                # drop rows whose due date has passed
wait_for = "table"               # optional CSS selector to wait for
wait_ms = 2000
timeout_ms = 90000

# email and alert only
senders = ["list@example.org"]
signup = "https://..."            # where the user subscribes; shown by plan until a sender is recorded
signup_hint = "email the program office and ask to be added"  # when no link is known; plan shows it instead

# keyed api only
key_env = "SAM_API_KEY"          # environment variable that holds the key
queries = ["..."]                # overrides [queries].api for grants_gov or simpler
organizations = ["..."]          # sam only, one request each
ptypes = ["o", "k", "p", "r", "s"]
max_requests_per_run = 4
```

With `--state`, an item is shown once. It comes back, marked, when it shows an upcoming deadline that it did not show at the last scan, even if it was posted before the window. This works for dates with a year on Grants.gov (one extra request lists all open calls), feeds, listings, and sitemap pages whose `lastmod` is inside the window. A new time on the same day, a removed deadline, or a move to a date that the page already showed is not noticed. For SAM.gov, Simpler, and embedded or rendered tables it works only while the scan still returns the record. An address that a feed or a dated list posts again more than 120 days later comes back as a new round. The first scan with a state file from an older version of the skill only records the deadlines and reports no change.

`frequency` controls skipping only when scans run with `--state`. Without a state file every enabled channel runs each scan. A weekly channel is due after 6 days and a monthly one after 27, so a scan run a few hours early does not skip it. `--all-channels` scans every enabled channel, due or not.

Many Grants.gov calls stay open for longer than 60 days. To list those once, scan without `--state`, with a copy of the profile that holds only the Grants.gov channel, and with `--since-days 2500 --out-dir ./out/period`.

A channel can also be read only in part: a search or a page failed, or there were more new or edited pages than `max_pages`. It keeps its items, is named in `partly_failed_channels`, and does not count as run, so the next scan covers the same days again (90 at most).

## Worked examples

A foundation news feed, filtered to calls (more in `references/foundations.md`):

```toml
[[channel]]
id = "foundation-dreyfus-feed"
name = "Camille and Henry Dreyfus Foundation news feed"
covers = "New Dreyfus programs and calls, filtered to call-like posts"
means = "rss"
handler = "rss"
url = "https://www.dreyfus.org/feed/"
item_pattern = "funding-calls"
agency = "Camille and Henry Dreyfus Foundation"
frequency = "weekly"
min_bucket = "possible"
enabled = true
```

A society newsletter:

```toml
[[channel]]
id = "society-funding-news"
name = "Society funding newsletter"
covers = "Society awards and grant calls"
means = "email"
senders = ["<sender address copied from a received issue>"]
frequency = "monthly"
enabled = true
```

Never invent a feed URL or sender address. If a feed URL is missing, add the channel with `enabled = false` and tell the user what to fill in. If the user has joined an email list whose sender is not known yet, keep the channel enabled with `senders = []`, so that `plan` and the email sweep keep it in view.

## Optional request headers

By default scan.py sends one honest User-Agent on every request. A channel can opt in to different headers with `headers`, for a site whose bot filter refuses a bare script request but accepts a normal page request:

```toml
headers = "browser-navigation"      # a named preset: the headers a browser sends when it opens a page
# or a table:  headers = { "Accept-Language" = "en-US" }
```

- Off by default. Only the user may turn it on, per channel, and the profile comment should say so.
- Supported by the `page`, `web` and `rss` handlers and by `check --blocked` for that channel. Sitemap channels do not use it.
- It changes request headers only. It does not run JavaScript, solve challenges or change where requests come from. A challenge or denial page is still reported as blocked.
- Test it with `scan.py check --channel <id>`, and run the same check with the line removed to confirm the headers are what makes the difference.
- Example: `program-sony-research-award`, if the user opts in. Sony's Akamai filter returned 403 for a script with a browser User-Agent and Accept header only, and 200 once the full navigation set above was sent.
