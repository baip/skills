# Setup

Goal: produce a confirmed `profile.toml` for this user, show them the monitoring plan, and tell them which keys or accounts would add coverage. Work in the order below. Each step ends with the user confirming before you move on, because a wrong keyword list silently hides opportunities for months.

## 0. Look for an existing profile

Check, in order: a `profile.toml` the user uploaded, `$FUNDING_MONITOR_PROFILE`, `~/.config/funding-monitor/profile.toml` (when you have file access to the user's machine), `./profile.toml` in the current folder, `config/profile.toml` inside the installed skill, and the user's memory for a saved funding-monitor summary. If one exists, run `python3 <skill-dir>/scripts/scan.py --profile <path> plan`, show it, and ask whether to keep it, update it, or start over. When you keep or update it, also compare its channels with the blocks of the same `id` in `config/profile.template.toml` and in the institution's file, because a saved profile keeps old addresses and settings after the skill is updated. Propose the differences that matter, and keep the user's own choices, such as `enabled` and `senders`. Paths follow "Paths used in commands" in SKILL.md.

## 1. Draft the research profile from memory

Gather evidence before asking the user to type anything.

1. Memory already in context (user memories, profile summaries, preferences). Read it.
2. Memory tools, if present (for example a memory MCP server or built-in memory search). Search for: research interests, current projects, recent papers, grant proposals, collaborators, department, institution, career stage.
3. Past-conversation search tools, if present. Search for "proposal", "grant", "NSF", "DOE", "NIH", "solicitation", and the user's main research nouns.
4. If memory is empty, thin, or not available (most coding agents have none), ask for one of: a faculty or lab web page URL, a Google Scholar or ORCID profile, or three to five recent paper titles. Fetch the page and extract topics. If the fetch is blocked (a sandbox without network), ask the user to paste the page's text or the paper titles instead, or to allow network access (see `references/agents.md`).

From the evidence, draft:

- **Core terms (tier A):** the group's own methods and systems. Prefer specific multiword terms ("molecular simulation", "ion exchange") over generic ones ("materials").
- **Adjacent terms (tier B):** collaborator-led directions and application areas.
- **Program terms (tier C):** programs and mechanisms worth seeing regardless of topic, adjusted for career stage. For example "CAREER" and "Young Investigator" for pre-tenure faculty, "MURI" and "center" for senior faculty.
- **API queries:** 15 to 30 single terms or short phrases for Grants.gov. One concept per query.
- **Agencies to boost:** from the user's funding history in memory, if any.
- **Exclusions:** mechanisms the user cannot or will not pursue (SBIR-only, K-12, clinical, and so on).
- **Eligibility codes:** from institution type. Public university 06, private university 20. Keep 25 ("see text") and 99 (unrestricted).

Present the draft compactly, grouped by tier, and say where each group came from ("from your memory of the X project", "from your faculty page"). Mark any term you inferred rather than found. Ask the user to add, remove, or move terms. Do not write the file until they confirm. Two short rounds of edits is normal.

Substring matching caveat worth telling the user: short terms match inside longer words. Avoid two-letter terms. Use " ai " with spaces rather than "ai".

Federal agencies are replacing "artificial intelligence" and "AI" with "super intelligence" and "SI" (Executive Order 14434, NIH notice NOT-OD-27-011), and both wordings are in use. When the profile has terms for artificial intelligence, keep them and propose "super intelligence" as a further term and query. " si " is optional, because it also matches silicon and SI units.

## 2. Choose channels

Create the draft profile now, so every later command has a file to read:

```bash
python3 <skill-dir>/scripts/scan.py init --out <draft>
```

`<draft>` is `~/.config/funding-monitor/profile.toml` when the agent may write there, and otherwise `./profile.draft.toml` in the working folder, moved into place in step 5. Write the confirmed keywords from step 1 into it, and pass `--profile <draft>` to every later `plan` and `check`. It keeps `is_template = true` until step 5, so `plan` and `check` work but `scan` refuses (exit status 3).

1. Start from the channel catalog in `config/profile.template.toml`. Propose enabling the field-agnostic defaults (Grants.gov, NSF feeds) plus channels whose tags fit the confirmed profile (energy, defense, biomedical, physical sciences).
2. Institution channels. If `references/institutions/` has a file for the user's institution, offer its channel blocks. Otherwise search the web for "<institution> limited submission", "<institution> research development weekly funding", and "<institution> foundation relations funding opportunities". Fetch each candidate, decide the means (see `references/channels.md`), and run `scan.py --profile <draft> check --channel <id>` after adding it. If the network is blocked, list the institution search as pending in the plan and return to it once network access is allowed.
3. Existing email subscriptions. If an email tool is available (Gmail, Outlook, or Microsoft 365), run one read-only, metadata-only search over the last 90 days, for example `(govdelivery OR grants.gov OR "funding opportunit" OR "foundation relations" OR "limited submission") newer_than:90d -in:sent`. List the distinct senders with counts and ask which to monitor. Also ask whether the user files funding mail under particular labels or folders, record them in `[email_sweep] labels`, and search those labels over the past year for senders the first search missed. Record confirmed senders in `email` channels. If there is no email tool, ask the user to connect their email provider, through the agent's email connector or by adding an email MCP server, as "Connecting email" in `references/agents.md` describes. A newly added server usually loads only in a new session, so do not stop the interview for it. Ask which lists they receive and enable the matching `email` channels, with `senders = []` for any address neither of you knows (never a guessed address, see `references/channels.md`). Then finish setup and save the profile (step 5), and then walk through connecting email. The next session runs this all-mail search with the profile already in place. Tell the user that duplicate deliveries to several addresses are harmless.
4. Foundations and named programs. Follow "Choosing the foundations" in `references/foundations.md`: propose the catalog and "Named programs" rows that fit the profile, leaving out programs the user cannot apply to (for example Texas-only, invited institutions only, or ended), ask which foundations and programs the user has applied to, been funded by, or keeps in their notes, and add a filtered feed, a program-page sitemap or a newsletter for each, running `check` on every new channel. Ask the research office whether the institution licenses an aggregator (Pivot-RP, GrantForward, SPIN, Candid) and, if so, set up a saved search as an `alert` channel.
5. Lists to join. Compare what the user receives against `references/email-lists.md` and recommend the missing lists that fit the confirmed profile, following the procedure there: a checklist with sign-up links, topics to tick, and expected senders. Include every non-redundant list that fits, with finding steps where no link is known, and offer overlapping lists as optional. The user subscribes. Add each list as an `email` channel with its `signup` link, and record the sender once the first issue arrives.

Confirm the enabled set with the user.

## 2a. Check every channel, and turn blocked sites into reminders

Run `scan.py --profile <draft> check` once the channels are chosen, and again after adding any channel. Blocks are normal and often temporary, so handle them the same way on every agent (Claude Code, Codex, OpenCode, Copilot, Hermes, OpenClaw and others):

1. **Try the allowed fixes first.** If the agent's sandbox or network settings block a host, ask the user to allowlist it there. scan.py itself completes a server's incomplete certificate chain from the certificate's CA Issuers address and still verifies it against the system's trusted roots, so a "certificate verify failed: unable to get local issuer certificate" error should not reach you; if it does, report the host. Prefer a data route that needs no browser: a feed, a sitemap, an API, or records the page embeds (`embedded_json`, see `references/channels.md`).
2. **When a site blocks scripts.** If a site still answers with a bot-protection challenge (`blocked by bot protection`) or, on a page, feed, or sitemap, a plain HTTP 403, scripts are blocked. That alone does not establish that the user's own browser is needed, so open the page with the agent's own browser tool (not one attached to the user's browser), or with a web fetch that returns the page's real text.
   - **One of them reads it:** make the channel a rendered page watch: `means = "browser"`, `handler = "browser"`, no extraction fields, and a `covers` text saying what to look for. A channel that already has this handler stays as it is. A `web` listing can keep its `link_pattern`, which reports each new link, but only the first page is rendered (`max_next_pages` has no effect). If the list goes on, add `agent_check = "always"` and say in `covers` to read the next pages too. Its `url` must be the page that shows the calls, so for a feed or a sitemap the site's own page with the same posts or programs. A watched list shows new programs but not edits of the pages it links to. When these matter, as with a sitemap that has `report_updates = true`, watch those pages themselves, or add `agent_check = "always"` and name them in `covers`. With Playwright the rendered text is watched for changes. Without it, or when the rendered page answers a challenge, the scan hands the page to the agent.
   - **Neither can read it, or the agent's network refuses the host:** make it a reminder as step 3 describes, and tell the user.
3. **Make it a reminder that starts before the call opens.** Set the channel to `means = "manual"` and `check_in_browser = true`, remove its `handler` (with one, scan.py keeps fetching the page and shows no reminder), use the program page as `url`, and set `months` running from one month before the call's window opens through its deadline, so the user has time to prepare a letter of intent or an internal application. For example, Beckman Young Investigators is due May through August, so use `months = [4, 5, 6, 7, 8]` (April through August). For a limited submission, start a month before the campus's internal deadline, which often falls weeks before the sponsor's. scan.py then lists it only in those months. When the host agent can schedule (a scheduled task, a routine, a reminder, or cron on the user's machine), also offer one reminder at the start of the first of those months, with the program's link, so it reaches the user even if no scan runs that month. Put an event on the user's calendar only with their approval. With no scheduler, give the user the dates so they can set their own.
4. **Re-check now and then.** Run `scan.py --profile <profile> check --blocked` every few months and when each reminder period starts. It sends one ordinary request per browser check-in and reports `STILL BLOCKED`, `NOT REACHED` or `REACHABLE NOW`. On `REACHABLE NOW`, propose restoring an automated route ("Adding a foundation" in `references/foundations.md`), run `check` on it, and drop the extra reminder once it works. One good response can be luck, so confirm on a second run before removing the reminder.

Tell the user which channels became reminders and why, in the plan you show in step 4.

## 3. Keys and accounts

Run `scan.py --profile <draft> plan`. For every channel whose status is "needs KEY", and for any alert channel the user wants, walk through the matching section of `references/api-keys.md`. Make keys optional: the skill works without any of them. Store each key with the host agent's own secret mechanism, following the contract under "Storing keys" in that file, and confirm with `scan.py credentials`. Recommend SAM.gov only when the profile has defense-relevant work or the user asks about DoD or DARPA.

## 4. Show the monitoring plan

Run `scan.py --profile <draft> plan` again and present the table to the user, including its "Email lists and alerts still to set up" section, with a two-sentence summary: how many channels are automated (API, RSS, web), how many come through email, and how many are manual reminders. Also state the scan cadence and how it will actually run (see "Scheduling" in SKILL.md), because "weekly" means nothing unless something triggers it.

## 5. Save

1. Set `is_template = false` and fill `[meta]`.
2. Validate with `scan.py --profile <draft> plan`, which parses the file and stops on a syntax error.
3. Deliver according to the environment:
   - With access to the user's machine (a coding agent such as Claude Code, Codex or OpenCode, a desktop app with folder access, or a server): make sure the profile ends up at `~/.config/funding-monitor/profile.toml`, moving the draft there if it was elsewhere. A sandboxed agent may need the user's approval to write there (see `references/agents.md`).
   - In a sandbox with no access to the user's files: give `profile.toml` as a file the user can download (or its full path, if your interface cannot send files), and offer a personal copy of the skill with the profile bundled at `config/profile.toml`, packaged under the same name so it replaces the shared copy when installed. Say that the bundled copy is personal and should not be shared onward, because it can contain email senders and institutional details.
4. Offer to run the first scan now, which looks back 60 days (Scan step 1 in SKILL.md).
5. If a memory tool is available, save one short entry: that the user set up funding-monitor, the date, the top core terms, and where the profile lives. Do not save API keys, and do not save digests. Tell the user in one line what was saved.
