# University of Massachusetts Amherst

Channel blocks verified on 2026-10-09, including the two URLs most useful for science and engineering faculty: the ORD weekly funding opportunities page and the filtered FR opportunities database. Offer them during setup to UMass Amherst users and paste the accepted blocks into the profile. Re-run `scan.py check` on each, since campus sites change.

Facts worth telling UMass users:

- The Office of Research Development (ORD) publishes a weekly list of federal opportunities, grouped under dated weekly headings, with links to Grants.gov and SAM.gov. Because it includes SAM.gov broad agency announcements, it partly substitutes for a SAM.gov API key.
- ORD's limited-submission page says that opportunities reported to ORD fewer than eight weeks before the sponsor deadline generally get no internal competition, and slots then go in order of time-stamped contact. When a scan finds a limited-submission program missing from the ORD table, tell the user to contact ORD the same day.
- The limited-submission table itself lives in InfoReady (umass.infoready4.com). It renders publicly with a headless browser (33 rows on 2026-10-09, including past internal deadlines). Tested 2026-10-09: the page renders without a login. Its robots.txt disallows all automated agents, but the skill fetches it at the user's request and does not do search indexing, so the browser block below is the default and sets `ignore_robots = true`. ORD's emails and the ORD weekly page are additional automated routes.
- Foundation Relations (FR) runs a searchable opportunities database and a recurring limited-submissions page, and emails a weekly Foundation Funding Guide. The FR FAQ describes the guide as distributed to all faculty, so faculty should not need to subscribe. If it is missing from a faculty member's inbox, check spam filters before contacting FR. The FR FAQ says Foundation Directory Online is available through the UMass Amherst Libraries.

```toml
[[channel]]
id = "umass-ord-weekly"
name = "UMass ORD weekly funding opportunities page"
covers = "Calls picked by ORD each week: Grants.gov and SAM.gov items, including DoD BAAs, and calls on other sites"
means = "web"
handler = "web"
url = "https://www.umass.edu/research/weekly-funding-opportunities"
# Every link that leaves the campus sites, except NIH highlighted topics, which are standing interests and not calls.
# Biomedical groups may want those too: remove the last (?!...) group.
link_pattern = '^https?://(?!(?:[a-z0-9-]+\.)*(?:umass\.edu|uma-foundation\.org|umass\.kuali\.co|umasspress\.com)(?:/|$))(?!grants\.nih\.gov/funding/find-a-fit-for-your-research/highlighted-topics/)'
min_link_text = 4                # some calls have short names
agency = "UMass ORD list"
frequency = "weekly"
enabled = true

[[channel]]
id = "umass-limited-submissions"
name = "UMass ORD limited submissions (InfoReady)"
covers = "Limited-submission programs and internal deadlines"
means = "browser"
handler = "browser"
url = "https://umass.infoready4.com/#limitedsubmissions"
row_selector = "[role=row]"
columns = ["title", "desc", "due", "category"]
filter = { field = "category", regex = "Limited Submission" }
keep = "upcoming"
min_bucket = "possible"         # every limited submission is shown
ignore_robots = true
doc_type = "limited submission (internal deadline)"
frequency = "weekly"
enabled = true

[[channel]]
id = "umass-fr-database"
name = "UMass Foundation Relations opportunities database"
covers = "Private foundation calls, newest first"
means = "web"
handler = "web"
url = "https://umassfoundationrelations.org/opportunities?sort_bef_combine=posted_DESC"
link_pattern = '^https?://(?!(?:[a-z0-9-]+\.)*(?:umassfoundationrelations\.org|uma-foundation\.org|umass\.edu)(?:/|$))'
max_next_pages = 15              # the newest calls come first, and reading stops at the first one more than 7 days past the window
min_link_text = 5                # some calls have short names, such as "Grants", but skip "here"
frequency = "weekly"
enabled = true

[[channel]]
id = "umass-fr-recurring-ls"
name = "UMass FR recurring limited submissions"
covers = "Foundation programs with institutional caps"
means = "page"                   # static HTML (3,641 characters of text, the whole table, checked 2026-12-19): no browser needed
handler = "page"
url = "https://umassfoundationrelations.org/recurring-limited-submissions"
frequency = "weekly"
enabled = true

[[channel]]
id = "umass-fr-email"
name = "UMass FR weekly Foundation Funding Guide"
covers = "Curated foundation calls"
means = "email"
senders = ["foundation.relations@email.uma-foundation.org"]
frequency = "weekly"
enabled = true

[[channel]]
id = "umass-vcre-email"
name = "UMass Research and Engagement mailings"
covers = "Campus research announcements and internal calls"
means = "email"
senders = ["vcre@email.umass.edu"]
frequency = "as delivered"
enabled = true
```

The FR database URL above lists all categories. Users can filter it on the site and paste the filtered URL in its place. For science and engineering faculty, this URL (verified 2026-10-09) keeps open opportunities in three categories: physical sciences, engineering and computer science; life sciences and medical research; and environmental and natural sciences, sustainability and agriculture.

```
https://umassfoundationrelations.org/opportunities?search_api_fulltext=&sort_bef_combine=posted_DESC&field_opportunity_status%5B286%5D=286&field_opportunity_type%5Benvironmental-natural-sciences-sustainability-agriculture%5D=environmental-natural-sciences-sustainability-agriculture&field_opportunity_type%5Blife-sciences-medical-research%5D=life-sciences-medical-research&field_opportunity_type%5Bphysical-sciences-engineering-computer-science%5D=physical-sciences-engineering-computer-science
```

Behavior observed on 2026-10-09 for both FR pages and the ORD weekly page:

- Items sit under posted-date headings, so scan.py keeps only items posted within the scan window.
- Each FR item is followed by "Funder Deadline", "Amount", and "Focus" text, which scan.py captures as the deadline and as scoring text.
- The FR database is curated and incomplete. On 2026-11-04 it listed RCSA's Cottrell and Scialog calls (posted 2026-10-26) but not RCSA's Team Science Accelerator or the Dreyfus Program for Transformative Research. Pair it with direct foundation channels (`references/foundations.md`).
- No UMass Amherst page found on 2026-11-04 says whether the campus licenses Pivot-RP, GrantForward or another funding database (UMass Lowell promotes GrantForward, UMass Dartmouth Pivot). Ask the Office of Research Development.
- FR results come newest first, about 11 to a page. The scan reads further pages until it meets a call more than 7 days older than its window (`max_next_pages`). A weekly scan rarely needs more than the first page, and a longer gap no longer loses calls. Deadlines of older calls beyond that point are not read again. Checked in December 2026: 60 days took 9 pages and about 90 calls with the URL above, and 5 pages and 41 calls with the filtered one.
- The ORD weekly page also lists calls on other sites, such as nsf.gov and eda.gov (8 in 60 days on 2026-12-23). The pattern takes every outside link except NIH highlighted topics (38 in the same 60 days).
- The FR link pattern excludes the site's own navigation links (umassfoundationrelations.org, uma-foundation.org, umass.edu). It is a TOML literal string in single quotes, so backslashes need no doubling.

## Massachusetts state funders

Verified 2026-10-10. Both pages list current opportunities with deadlines (not posting dates), so `use_section_dates = false` and scans should run with `--state` to report only new items. Most MassTech and MassCEC calls target companies, municipalities, or workforce programs, so expect few research fits. The Collaborative Research and Development Matching Grant and MassCEC's InnovateMass and Climatetech Testing and Demonstration Assets programs are the ones most likely to suit university teams with partners.

```toml
[[channel]]
id = "web-masstech"
name = "MassTech procurements and grant opportunities"
covers = "Massachusetts Technology Collaborative RFPs and grant NOFOs (manufacturing, AI, R&D matching grants)"
means = "web"
handler = "web"
url = "https://innovation.masstech.org/procurements-and-grants"
link_pattern = '^(Request for|Notice of Funding|Grant (Notice|Solicitation)|Collaborative Research)'
use_section_dates = false
agency = "Massachusetts Technology Collaborative"
frequency = "weekly"
enabled = true

[[channel]]
id = "web-masscec"
name = "MassCEC funding opportunities"
covers = "Massachusetts Clean Energy Center grants and programs"
means = "web"
handler = "web"
url = "https://www.masscec.com/funding"
link_pattern = '/program/'
max_next_pages = 4               # the list had 2 pages on 2026-12-23
min_link_text = 4                # some programs have short names, such as "2030 Fund"
use_section_dates = false
agency = "Massachusetts Clean Energy Center"
frequency = "weekly"
enabled = true
```

Related email sources seen in a UMass inbox: `noreply@masscec.com` (MassCEC newsletter) and `notifications@mail.commbuys.com` (COMMBUYS state procurement bid notices, which require a COMMBUYS vendor subscription). UMass campus lists that carry funding calls: `coe-faculty@groups.umass.edu` (College of Engineering research and graduate affairs updates), department faculty lists, and `eti@email.umass.edu` (Energy Transition Institute).
