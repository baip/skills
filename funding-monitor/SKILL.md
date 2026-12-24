---
name: funding-monitor
description: Set up and run personalized monitoring of research funding opportunity announcements for any US academic researcher or lab. Builds a research-fit profile from the user's memory or web pages (confirmed with the user), guides them through free API keys and provider alerts, shows exactly what is monitored, by what means, and how often, and lets them add channels. Scans Grants.gov, NSF and NIH feeds, optional Simpler.Grants.gov and SAM.gov APIs, agency and institutional web pages, and funding newsletters in the user's email, then produces a ranked digest with deadlines and eligibility flags. Use this skill whenever the user mentions monitoring or finding grants, funding opportunities, solicitations, NOFOs, FOAs, BAAs, RFAs, RFPs, Dear Colleague Letters, limited submissions, or foundation calls, asks "any new funding?", wants a weekly funding scan, asks whether an opportunity fits them, wants to add a source to monitor, or asks why their alerts miss things, even if they do not say "monitor".
compatibility: Any agent that can run shell commands (Claude Code, Codex, OpenCode, Copilot, Hermes, OpenClaw, Meta Muse and others, see references/agents.md). Python 3.11+, or 3.8+ with tomli, and outbound HTTPS. Optional secrets SAM_API_KEY and SIMPLER_API_KEY, declared host-neutrally in config/credentials.toml. Optional Playwright for browser channels. Whatever scan.py cannot settle (no Playwright, a page that comes back as a JavaScript shell, a page watch without a state file) it hands to the agent in a structured list (see Scan step 4). Email channels need an email MCP server or connector.
metadata:
  openclaw:
    primaryEnv: SAM_API_KEY
---

# Funding monitor

Funding notices reach researchers through channels that overlap only partly: assistance-award databases (Grants.gov), procurement notices (SAM.gov, where DoD and DARPA post broad agency announcements), agency feeds, pages and newsletters, and institutional offices (limited submissions, foundation relations). This skill keeps a per-user profile of research keywords and channels, runs a deterministic scanner for everything machine-readable, sweeps email for the rest, and applies judgment about fit.

## Files

| File | Purpose |
|---|---|
| `scripts/scan.py` | Python 3.11+ (or 3.8+ with `tomli`), standard library only, except the optional Playwright package for `browser` channels. What it cannot settle it hands to the agent in `agent_checks` and to the user in `user_checks` (Scan step 4). Tests: `python3 -I scripts/test_scan.py` (offline). Subcommands `init`, `plan`, `check` (with `--blocked` to re-test sites that blocked scripts), `credentials`, `scan`. A channel can opt in to browser-style request headers with `headers` (off by default, the user's choice, see "Optional request headers" in `references/channels.md`). It completes servers' incomplete certificate chains and verifies them against the system's trusted roots. Its `--help` lists the exit statuses. |
| `config/credentials.toml` | Host-neutral declaration of the optional secrets (name, purpose, where sent, how to obtain, accepted delivery forms). |
| `config/profile.template.toml` | Template with the default channel catalog. Never edit it in place. |
| `references/setup.md` | Setup interview: memory-drafted keywords, channel choice, keys, plan, save. |
| `references/api-keys.md` | Getting and storing keys. Provider saved-search alerts. |
| `references/channels.md` | Adding or changing channels, field reference, testing. |
| `references/email-lists.md` | Which mailing lists to join for a given field, sign-up links, and how to record them. |
| `references/foundations.md` | Private foundations, societies and company programs: why their calls slip through, the layers that catch them, sites that block scripts, adding a foundation, and checked catalogs of foundations and named programs. |
| `references/email-sweep.md` | Reading newsletters and alerts through an email tool. |
| `references/agents.md` | Running under any agent: what the work needs, commands with a time limit, Codex and OpenCode settings, a blocked network, connecting email, unattended runs. |
| `references/sources.md` | Source catalog with verification status. |
| `references/institutions/*.md` | Verified channel blocks for specific institutions. |

The shared skill contains no personal data. Pass `--profile` in every command, so that a stray draft in the current folder never wins. A named profile that does not exist stops the command with "No profile at <path>". Without a name, scan.py takes the first profile in the places that `--help` lists.

## Paths used in commands

- `<skill-dir>` is the folder holding this `SKILL.md`. Run the script as `python3 <skill-dir>/scripts/scan.py` from any folder. In prose, `scan.py` means that command. scan.py never writes into the skill folder, so the folder may stay read-only.
- `<profile>` is the user's profile, normally `~/.config/funding-monitor/profile.toml`.
- The working folder, normally `~/funding-monitor` (create it with `mkdir -p` on first use), holds `out/` (scan output and digests) and `state.json` (which items were already shown and when each channel last ran). Use the same two paths for every run that should count as "the scan", interactive or scheduled, so runs agree on what is new. Under a sandboxed agent such as Codex, start the agent in this folder so it may write there.

## Pick the mode

| The user says something like | Mode |
|---|---|
| first use, no profile found, "set this up", "update my keywords" | Setup |
| "what are you monitoring?", "show my plan" | Plan |
| "also watch X", "add this feed/newsletter/page", "stop monitoring Y" | Add or change a channel |
| "which mailing lists should I join?", "what am I not subscribed to?" | Join email lists |
| "any new funding?", "run the scan", "what came out this week" | Scan |
| a link, NOFO number, or "does this fit us?" | Triage |
| "why do I keep missing calls?", "is my coverage complete?" | Audit |

If a scan or plan is requested and no profile exists, or the profile still has `is_template = true`, start Setup and say why. In an unattended run, do not start Setup: write a note saying setup is needed into the working folder's `out/` (`funding-note-<date>.md`) and stop.

## Before the first command

This skill runs under any agent that can run shell commands. Its steps name capabilities (fetch a web page, search email, ask the user, send a file), not particular tools, so use whatever your agent calls them. Read `references/agents.md` first if any of these holds:

- You are not running in a Claude app, or you are unsure you may use the network, write files or read email.
- Your commands are cut off after less than 10 minutes, or your files do not last between sessions.
- `python3 --version` is older than 3.11. scan.py then needs `tomli` or a newer Python through uv, and says so.
- scan.py exits with status 2. Nothing could be reached, so the run says nothing about whether there is new funding.
- The run is unattended: it was started by a schedule, cron, `codex exec` or `opencode run`, the prompt says it is a scheduled or weekly run, or there is no way to ask the user anything. Then run only Scan, follow "Unattended runs" in that file, and write the digest to a file. Never wait for an answer or an approval.

## Setup

Follow `references/setup.md`. In short, draft keywords from memory and confirm them with the user before saving. Then choose channels (including institution, foundation and email channels), recommend the mailing lists the user should join with `references/email-lists.md`, walk through optional keys with `references/api-keys.md`, present the plan, and save the profile where the environment allows. Keywords drive everything downstream, so never skip the confirmation. Check every channel before saving, and turn any site that stays blocked into a reminder that starts a month before the call opens and runs through its deadline ("2a" in `references/setup.md`).

## Plan

```bash
python3 <skill-dir>/scripts/scan.py --profile <profile> plan
```

Present the table it prints: each channel, what it covers, the means (API query, RSS feed, web page check, email newsletter, provider email alert, or manual reminder), how often it is checked, and its status (ready, disabled, needs KEY, sender not recorded). Add one sentence on scan cadence and what actually triggers it (see Scheduling). Offer the next useful step: a missing key, an unrecorded alert sender, or a channel that tested poorly.

## Add or change a channel

Follow `references/channels.md`: choose the most structured means the source offers (RSS over scraping), test it with `scan.py check --channel <id>`, then show the updated plan row. Edit the user's profile, never the template. Never invent feed URLs or sender addresses.

## Join email lists

Follow `references/email-lists.md`: find what the user already receives (profile channels plus a metadata-only all-mail search when an email tool exists), recommend the missing lists that fit their profile as a checklist with sign-up links, topics to tick, and expected senders, and let the user subscribe. Always recommend every non-redundant list that fits (one that carries Dear Colleague Letters, requests for information, previews, amendments, proposers' days, or other content no structured channel delivers), even when no sign-up link is verified: give the finding steps from that file instead of leaving it out. Offer overlapping lists as optional rather than dropping them. Then add each list as an `email` channel and record its sender once the first issue arrives. Repeat this check after any profile change that adds agencies or fields. Also offer it at the end of a scan when the email sweep shows a list has gone silent or the digest relied on a source the user is not subscribed to.

## Scan

1. **First scan** (no state file and no earlier digest): add `--since-days 60`, in every part if you split it, unless the user named a period. Otherwise calls that opened earlier and are still open are never shown. Leave it out in scheduled runs that keep no files, because they would list the same two months every time.

   **Later scans with a state file:** first find the `funding-scan-<date>` files in `out/` that are newer than the newest `funding-digest-<date>.md`, or all of them when there is no digest (in a live session, ask which ones the user has seen). Compare the dates in the names, then the file times, and in doubt take the file. They come from cron or from a session that ended early, and their items and channels count as shown. Add the items of their `.json` files to today's digest, and do the checks that their `.md` files list. Tell the user about each `funding-note` file newer than that digest, because it reports a run that failed. Then run the scanner:

   ```bash
   mkdir -p ~/funding-monitor && cd ~/funding-monitor
   python3 <skill-dir>/scripts/scan.py --profile <profile> scan --details --state ./state.json --out-dir ./out
   ```

   A scan takes from one to ten minutes and writes nothing before it ends, so give the command a limit of at least 10 minutes or see "Long commands" in `references/agents.md`. After a run that was cut off, make sure that it has stopped, then run it again: the state file is unchanged.

   The window defaults to `[schedule].window_days`. The state file hides items an earlier run already showed unless they changed (step 2), honors per-channel frequencies, and widens a channel's window back to its last run (at most 90 days, and the run log says when that was not enough). For a question about a period ("anything this week?"), leave out `--state` and use `--out-dir ./out/period`, so that nothing changes for the next scan. In a sandbox with no lasting files, use any scratch folder, leave out `--state`, and compare with earlier digests in the conversation. Keys are read from the environment or `~/.config/funding-monitor/.env`.

   Check the exit status before reading anything:
   - **0:** finished. If the summary has `"state_saved": false`, the state path could not be written, so say in Coverage notes that items may repeat.
   - **2:** no channel could be reached, usually because the agent's sandbox blocks the network. Do not write "nothing new". Ask for network access as `references/agents.md` describes and run it again. Unattended, write `out/funding-note-<date>.md` that says only this.
   - **3:** the profile is unfinished (`is_template = true`). Start Setup, or unattended, write the note described above.
   - **1 or anything else:** the scan failed. Report the error. Never present a failed run as a quiet week.

   Name these in Coverage notes:
   - `failed_channels` (retried on every run) and `partly_failed_channels` (some items may be missing, and the next run covers the same days again).
   - `failing_channels`, which failed several scans in a row (3 by default), with count, first date, and kind. Ask the user to open each in their own browser. A site that is down for them too needs nothing, and one that works for them needs a different route. For kind `no key`, point to `references/api-keys.md` instead. For kind `challenge` (a bot-protection screen 3 runs in a row), suggest a browser check-in in the user's own profile if your browser tool is blocked too.
   - A SAM.gov channel with HTTP 429, because its daily quota is spent. Retry it the next day, and do not run `check` on it just before a scan.

2. Read what the scan wrote. The summary it prints names two `files` in `--out-dir`: a `.json` file with every item, its score, and its bucket, and a `.md` file with the same items sorted for a person. Neither is the digest, which you write in step 5. Read the JSON file. Review every "strong" and "possible" item and skim "low" and "filtered" titles for misses. When `close` is empty, look for a date in `text`, because dates without a year are not picked up. Check a date after "near deadline words:" against the text around it, because it was found by position only. An item merged from several records keeps each one's title, link, text, and deadlines in `merged`. Read them, because they can disagree or cover different parts of a call. For an item shown before, `change` says why it is back. Compare it with the earlier digest and say what changed. "Shown before as part of another item" is no change, so list it only if the earlier digest missed something. The scorer is a recall-oriented pre-sort, and Grants.gov keyword search is fuzzy, so final relevance is your call. When fit depends on the solicitation text, fetch it.

3. Sweep email for every enabled `email` and `alert` channel, following `references/email-sweep.md`, which also says how far back to search. The sweep searches all mail and is not inbox-only. If you have no email tool, ask the user to connect their email provider, pointing to "Connecting email" in `references/agents.md`, and list those channels as not checked until they do.

4. Work through what scan.py handed over, and list reminders.
   - **`agent_checks`** (the agent's work, in live and unattended runs alike). Each entry has `id`, `url`, `covers`, `reason` and `kind`. An entry with an empty `url` is about an API search, not a page: name what `reason` says was not read in Coverage notes, and propose a narrower query or a higher limit. Judge each page against its `covers` text and merge what you find into the digest like any other channel:
     - kind `read`: scan.py already read the page and saved its text at `path` (`size` characters), because without a state file it cannot tell what changed. Read that file; do not fetch the page again. For a large text, search it for the `covers` terms and deadline words instead of reading it whole.
     - kind `browse`: scan.py could not get the real content (Playwright missing, the page came back as a JavaScript shell, rendering failed, the rendered page answered a bot-protection screen, no rows or links matched), or the channel sets `agent_check = "always"`, which hands it over on every run that checks the channel (the first run included, then as its `frequency` schedules) so you do what its `covers` asks (such as checking linked pages). Check the page with your own browser tool. If the entry also has `path`, scan.py already read the watched page: read that text instead of reopening it, then open what `covers` asks for beyond it (for example linked pages). Pages built by JavaScript need a few seconds (about 5) to render before the text is read (see `references/sources.md`). If you have no browser tool and the reason is that Playwright is not installed here, you may install Playwright and Chromium, run the scan again without `--state` and with `--out-dir ./out/period`, and take only these channels' results from it; for any other reason, list the page as not checked. Never treat a page shell as "no change". Follow links from the page to program and initiative detail pages where `covers` calls for it, since an open call can sit on a linked page without being shown on the main page. If a challenge screen appears instead of the content, report the check as a coverage gap in Coverage notes, never as no change.
   - **`user_checks`, `manual_reminders`, `blocked_channels` and `refused_channels`** (the user's own browser). List them with their links in the digest under "Check in your own browser". In a live session you may read a `check_in_browser` or blocked page with a browser tool that works in the user's own browser (a browser extension or browser-automation tool attached to the user's browser, for example Claude in Chrome), exactly as the user would check it. A `user_checks` entry is there because of a choice in the user's profile (robots.txt), so never get around it with your own tool. For a channel in `refused_channels`, offer the user to switch it to a browser check-in ("Sites this agent's network cannot reach" in `references/foundations.md`) and change the profile only on their yes.
   - A channel in `thin_channels` answered with too little text, so its last good snapshot was kept. When one also appears in `failing_channels` with kind `thin`, suggest `handler = "browser"` for it.
   - Unattended, read the `agent_checks` yourself and only list the rest (see "Unattended runs" in `references/agents.md`). Say clearly when a page could not be read.

5. Merge (by Grants.gov id, SAM.gov notice id, opportunity number, or title) and write the digest below. In a live session, give it in your reply. In an unattended run, give its path. When the scan used `--state`, or the run is unattended, save it as `out/funding-digest-<date>.md` in the working folder (`-2` for a second one that day), because the next scan uses that file to tell what the user has seen. Say in Coverage notes whether the email sweep was done.

### Digest format

Lead with what needs action. Omit empty sections except Coverage notes.

```
## Check in your own browser
Only when there is something to check: due browser check-ins, `user_checks`, blocked channels and channels this agent's network refused, each with its link.
## Act now
Deadlines (LOI, preproposal, white paper, full) within 6 weeks, and every limited-submission program.
## New and relevant
## Forecasts and signals
## Possible, collaborator-led
## Coverage notes
Channels checked, channels that failed, were read only in part, or were skipped, and why, `agent_checks` you could not complete, keys not set, unverified claims.
```

Each item:

```
**Title** (Funder, number) [evidence tag]
Deadlines: exact text from the source, with time zone if given. Posted date.
Mechanism and size: instrument, ceiling, number of awards, cost share, if stated.
Eligibility: what the source says. Flag lead-applicant limits, institutional caps, citizenship limits.
Fit: one or two sentences tying it to the profile, marked as your assessment.
Link
```

Evidence tags: **[API]**, **[feed]**, **[page]**, **[email]**, **[inferred]**. Notices of intent, teaming partner lists, and RFIs from the DOE Exchange or SAM.gov go under "Forecasts and signals".

## Triage a single opportunity

Fetch the solicitation, then report each point with a section citation:

1. Mechanism (grant, cooperative agreement, contract, other transaction) and any white-paper stage.
2. Eligibility from the text. Never rely on applicant codes alone, since code 25 means "see text".
3. Institutional caps, and whether the user's research office already lists the program.
4. Every deadline in order. Remind the user that institutions require internal routing before the sponsor deadline, and tell them to confirm the lead time with their office rather than inventing one.
5. Budget, duration, and cost share.
6. Fit and needed partners, marked as your assessment.
7. Questions for the program officer.

Offer to draft that email and leave it unsent.

## Audit coverage

Run `plan`, then compare against `references/sources.md` and the user's field. Typical gaps: SAM.gov for defense-relevant work, saved-search alerts that include forecasts, NSF division newsletters and other agency lists from `references/email-lists.md`, the institution's limited-submission list, and the foundations that fund the user's field (`references/foundations.md`). When a call reached the user by some other route, find which layer should have caught it and add that channel. Give each gap a one-time action and point to the matching section of `references/api-keys.md` or `references/channels.md`.

## Scheduling

scan.py runs only when something runs it. Options, in order of automation:

- A server or always-on machine with cron. This only gathers and pre-sorts. The email sweep and the judgment need an agent session, which also does the first scan and turns the files that cron left into a digest (Scan step 1):

  ```bash
  0 7 * * 1  cd ~/funding-monitor && python3 <skill-dir>/scripts/scan.py --profile <profile> scan --details --state ./state.json --out-dir ./out
  ```

- A scheduled task in an agent app that supports them, or a non-interactive agent run from cron (`codex exec`, `opencode run`), pointed at this skill. Follow "Unattended runs" in `references/agents.md`.
- By hand: ask your agent to "run my funding scan" on the cadence in the profile.

## Rules

- Separate documented facts from inference. When a source could not be accessed, say so and do not imply nothing is new there.
- Copy deadlines exactly. When sources disagree, show both and name them.
- Award announcements, job postings, and news are not opportunities.
- Spell out each acronym at its first use in a digest.
- Never send email or create calendar invites with guests without explicit approval. Drafts stay unsent.
- Secrets follow the contract in `config/credentials.toml` and "Storing keys" in `references/api-keys.md`: store them with the host's own secret mechanism, deliver them to whatever process runs scan.py (host, sandbox, or container) in one of the accepted forms, and verify with `scan.py credentials`. This applies on any host, including ones the reference does not name. Never put keys in profiles, presented files, memory, or chat when the host offers a secure entry path.
- Bot protection: scan.py identifies itself honestly (the one exception is a channel whose profile entry has the user's own opt-in `headers` setting, which sends the headers of a normal page visit and nothing more) and reports challenge pages as blocked. A page that scripts cannot fetch is tried with the agent's own browser tool first (as a rendered page watch); it is checked in the user's own browser, or listed for the user, only when that tool is blocked too (see "Sites that block scripts" in `references/foundations.md`). What an agent does about a challenge is governed by the host agent's own policies. When a site cannot be reached (no allowlist entry, no completed certificate chain, no data route without a browser), make it a reminder from a month before the call opens through its deadline, scheduled with whatever the host agent offers, and re-check it now and then with `scan.py check --blocked`, because blocks are often temporary ("2a" in `references/setup.md`).
- Robots: scan.py fetches despite robots.txt by default, because the skill runs at the user's request and does not do search indexing. A profile may opt back into honoring robots.txt with `respect_robots = true` in `[fetching]`. scan.py logs each fetch made despite a disallowance.
- Memory: if your agent has a memory tool, save only durable facts (profile location, confirmed core keywords, a decision to pursue or skip a named opportunity, a subscription change). Do not save digests. Tell the user in one line what was saved. Without a memory tool, the profile is the durable record, so propose profile edits instead.
- When the user's interests change, propose the exact profile edit and apply it after they agree.
