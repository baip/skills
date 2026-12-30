# Funding source catalog (United States)

Read this for coverage audits, for explaining why a channel exists, and when judging which sources a user in a given field needs. Verification tags: **V** = checked live on the date shown. **S** = supported by a secondary source, not re-checked at the primary source. **U** = unverified. Re-verify S and U items before stating them as fact.

## 1. Why one feed is never enough

- Grants.gov lists assistance awards (grants and cooperative agreements). Department of Defense (DoD) and Defense Advanced Research Projects Agency (DARPA) broad agency announcements (BAAs), requests for information (RFIs), and special notices are procurement notices on SAM.gov.
- National Science Foundation (NSF) Dear Colleague Letters (DCLs) and many program pages appear on nsf.gov without a Grants.gov record.
- The legacy "Grants.gov Opportunities Update" email digest degraded during the move to Simpler.Grants.gov. A thread on forum.simpler.grants.gov (Aug 2026) reports the all-opportunities digest stopping after migration, and one user's inbox showed the digest arriving about weekly from August to October 2026 with mostly unrelated agencies. **V 2026-10-09**
- Private foundations rarely post to any federal system. Institutional research and foundation-relations offices are the main curated route.
- Limited-submission programs depend on internal institutional deadlines that no federal feed shows.

## 2. Machine-readable sources

| Source | Endpoint | Auth | Status |
|---|---|---|---|
| Grants.gov search2 | `POST https://api.grants.gov/v1/api/search2` | none | **V 2026-10-09** |
| Grants.gov fetchOpportunity | `POST https://api.grants.gov/v1/api/fetchOpportunity` | none | **V 2026-10-09** |
| NSF program announcements RSS | `https://www.nsf.gov/rss/rss_www_funding_pgm_annc_inf.xml` | none | **V 2026-10-09**. No per-item dates. Channel date lagged by six weeks on the test date. |
| NSF upcoming due dates RSS | `https://www.nsf.gov/rss/rss_www_funding_upcoming.xml` | none | **V 2026-10-09**. Deadlines in the next 30 days. Contains unescaped ampersands, which scan.py repairs. |
| NIH Guide funding opportunities RSS | `https://grants.nih.gov/grants/guide/newsfeed/fundingopps.xml` | none | **V 2026-10-09** |
| Simpler.Grants.gov API | `POST https://api.simpler.grants.gov/v1/opportunities/search` | `X-API-Key` | 401 without key **V 2026-10-09**. scan.py query path not live-tested. |
| SAM.gov Get Opportunities v2 | `GET https://api.sam.gov/opportunities/v2/search` | `api_key` | Parameters per GSA documentation **V 2026-10-09**. scan.py returned notices with a key in December 2026. |

Grants.gov quirks observed 2026-10-09:

- `keyword` matching is fuzzy and returns unrelated agencies. scan.py scores on title and synopsis instead of trusting query hits.
- `dateRange` takes a day count that includes today, so 8 reaches back 7 days (checked 2026-12-23). scan.py asks for one day more and filters on `openDate`.
- "OR" inside one keyword string is not a Boolean union. Send one term per query.
- Applicant type codes: 06 public higher education, 20 private higher education, 12 nonprofit 501(c)(3), 25 "others, see text", 99 unrestricted.

## 3. Agency pages and portals

| Page | Scrapable | Notes |
|---|---|---|
| DOE Office of Science funding opportunities, `https://science.osti.gov/Funding-Opportunities` | yes | FOA and lab-announcement PDFs match `/grants/pdf/(foas|lab-announcements)/`. **V 2026-10-09**. This page shows only the newest few. The full lists are `/grants/FOAs/Open` and `/grants/Lab-Announcements/Open`, which need `use_section_dates = false`. **V 2026-12-23** |
| ONR announcements, `https://www.onr.navy.mil/work-with-us/funding-opportunities/announcements` | yes | Opportunity pages match `/work-with-us/funding-opportunities/[a-z0-9-]{25,}`. **V 2026-10-09** |
| Strategic Environmental Research and Development Program (SERDP) and Environmental Security Technology Certification Program (ESTCP), `https://serdp-estcp.mil/workwithus` | yes, through the list it loads | The page loads its "Open Solicitations" with JavaScript from `https://serdp-estcp.mil/workwithus/listingcardresults`, which a plain request can read. Each solicitation page states the deadline, and loads its topics from `/workwithus/solicitation/listing?solicitationId=<id>&program=<SERDP or ESTCP>`. SERDP usually releases its solicitations in late October or early November, with Core pre-proposals due in January and SERDP Exploratory Development (SEED) submissions due in March. ESTCP usually releases them in January or February, with pre-proposals due in March. Both also release some at other times. University applicants use the Broad Agency Announcement (BAA), which is on SAM.gov. On the test date the list left out two Open BAAs that take white papers until they are replaced, or for approximately one year from release (SERDP) and one year from release at the latest (ESTCP): SERDP (`https://serdp-estcp.mil/workwithus/callforproposal?id=1b8b4cf3-ecad-4229-a0d9-c60405b0c819`) and ESTCP (`https://serdp-estcp.mil/workwithus/callforproposal?id=d2628333-4886-4f7c-a2f8-0a6414356daf`). They were released on August 21, 2026 "for both small and large businesses", and their instructions name private sector organizations and do not mention universities, so the user should confirm eligibility with the program, and check on SAM.gov that they are still open. robots.txt asks for 10 seconds between requests. **V 2026-12-30** |
| DARPA opportunities, `https://www.darpa.mil/work-with-us/opportunities` | via sitemap or RSS | The listing renders with JavaScript. Two structured routes exist: `https://www.darpa.mil/sitemap.xml` lists every opportunity page with a last-modified date (28 on the test date), and each page states its number and deadline. `https://www.darpa.mil/rss/opportunities.xml` (linked from the DARPAConnect page) carries the latest 10 opportunities with office and summary, but every item links to the general listing and has no number or deadline. `darpa.mil/rss.xml` is a news feed. **V 2026-10-09** |
| DOE Funding Opportunity Exchange, `https://exchange.energy.gov/Default.aspx` | records embedded in the page (`embedded_json = "dbFOAList"`), with a headless browser as fallback | The old EERE eXCHANGE and ARPA-E eXCHANGE addresses now redirect here ("This eXCHANGE site has moved"). The table is built by JavaScript from a data literal in the page (about 25 MB, fields `FoaNumber`, `FoaTitle`, `ApprovedForPublicDate`, `CreatedDate`, `Archived`, `OrganizationName`, `FOATypeName`), so a plain request reads it: about 1,500 announcements, 222 not archived, on 2026-12-06. The template's channel uses `ApprovedForPublicDate` as the posting date, because a record can have a `CreatedDate` while it is still an unpublished draft, and holds back records without a public date (`skip_undated = true`). Each links to `FoaDetails.aspx?FoaId=<FoaId>`. The server omits its intermediate certificate (Entrust OV TLS Issuing RSA CA 2), which scan.py fetches from the certificate's CA Issuers address and verifies. NOFOs, lab calls, notices of intent, RFIs, and teaming partner lists, several of which are not on Grants.gov. **V 2026-12-06** (rendered with Playwright: **V 2026-10-09**) |

A Congressional Research Service brief reports that DOE reorganized EERE functions into an Office of Critical Minerals and Energy Innovation (CMEI) on November 20, 2025. **S**

## 4. Email channels

| Channel | Sender | Notes |
|---|---|---|
| NSF Update | `nsf-update@govdelivery.nsf.gov` | daily digest option, topic selection. Sender **V** from a real inbox. |
| NSF division newsletters | GovDelivery | Chemistry has a monthly newsletter **V**. Others not checked. |
| NIH Guide weekly TOC | `GuideTOC@mail.nih.gov` | Fridays **V**. A university research-office page reports that from fiscal year 2026 NIH publishes NOFOs only on Grants.gov **S**. |
| DOE Office of Science | `updates@info.science.doe.gov` | Mixes FOAs, awards, jobs, town halls **V** |
| DOE applied offices | various `@service.govdelivery.com` and `@public.govdelivery.com` lists | subscribe per office |
| Provider saved searches | Simpler.Grants.gov, SAM.gov, Pivot-RP, GrantForward, Candid | see `api-keys.md` |

## 5. Foundations and aggregators

| Tool | Use | Status |
|---|---|---|
| Institutional foundation-relations office | curated foundation calls, help identifying aligned funders | varies by institution |
| Foundation Directory Online (Candid) | prospecting funders without open calls, RFP alerts | often licensed through university libraries |
| Pivot-RP (Clarivate) | saved searches, weekly email, profile-based recommendations | institutional license |
| GrantForward | saved searches, sponsor alerts, pre-solicitation alerts | institutional license or trial |
| Candid RFP Bulletin | weekly newsletter | public **S** |

Many prestigious foundation programs (for example Keck, Beckman, Dreyfus, Research Corporation, Packard) run through institutional nomination, so the binding date is internal. Open foundation calls are another matter: `references/foundations.md` explains how to watch the foundations themselves (filtered news feeds, program-page sitemaps, newsletters) and lists checked routes.

## 6. Signals that precede solicitations

Report these under "Forecasts and signals", not as opportunities: forecasted Grants.gov items, SAM.gov RFIs, sources-sought and special notices, agency town halls and summits, advisory committee meetings, NSF office hours, DCLs announcing future competitions, and award announcements for annual programs.

## 7. Pages that need JavaScript

Options in order of preference, all tested 2026-10-09 except where noted:

1. A structured source behind the page: sitemap.xml with lastmod (DARPA), an RSS or Atom feed that is not linked from the listing page itself (DARPA's is linked only from its DARPAConnect page), an export view, or the data requests visible in browser developer tools. Data endpoints that need session cookies or signed parameters (InfoReady's) are brittle and not used.
2. The same content through another channel: Exchange NOFOs on Grants.gov, DARPA BAAs on SAM.gov, limited submissions in research-office email.
3. Headless rendering with the `browser` handler (Playwright and Chromium, optional). Heavier and sensitive to layout changes, so a browser channel whose rows or links stop matching is handed to the agent (`agent_checks`, kind `browse`), and so is one scan.py cannot render. The agent then checks the page with its own browser tool (Scan step 4 in SKILL.md). A browser channel with no extraction field is a rendered page watch.
4. A self-hosted page-change monitor such as changedetection.io, which can render JavaScript and send notifications. Not tested here.
5. A browser agent working in the user's own browser session, for pages behind a login. Semi-manual.

Robots rules are ignored by default, since the skill runs at the user's request and does not do search indexing. `umass.infoready4.com/robots.txt` disallows all automated agents (`Disallow: /`), and the UMass limited-submission table is read by the `browser` handler with `ignore_robots = true` (see `institutions/umass-amherst.md`). InfoReady pages are built by JavaScript: a browser agent should load the page, wait about 5 seconds, then read the text. Rows with past dates stay on the page.
