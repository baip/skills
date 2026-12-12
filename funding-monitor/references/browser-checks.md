# Live-browser checks

Pages listed here are checked with the agent's browser tool, or with Playwright if the agent installs it, instead of being left as skipped reminders. The scanner's `browser` handler is tried first; these checks run when it falls back, and for pages the scanner does not fetch at all. Merge the results into the digest like any other channel.

Both pages were verified public without sign-in: InfoReady on October 30, 2026, and the Foundation Relations page on December 11, 2026. The check is read-only in all cases. Do not sign in, submit anything, or change anything. If a page ever requires sign-in to see its listings, stop and report that in Coverage notes instead of signing in.

## UMass InfoReady limited submissions (`umass-limited-submissions`)

Page: https://umass.infoready4.com/#limitedsubmissions

Report the full list of entries with Category "Limited Submissions", each with
title, internal deadline, and funder deadline. Also report the total count of
Limited Submissions entries, how many show an internal deadline already past,
and whether any National Science Foundation X-Labs call of interest appears
(search the page when a specific X-Labs topic is being watched). Limited
submission programs go under Act now in the digest. Note that the page keeps
displaying entries whose internal deadlines have passed, so visible does not
mean still open.

## UMass Foundation Relations recurring limited submissions (`umass-fr-recurring-ls`)

Page: https://umassfoundationrelations.org/recurring-limited-submissions

Report the full list of entries in the table, each with sponsor, award range,
grant title, and sponsor deadline as shown, plus the total count. Compare
against the last recorded listing and flag any addition, removal, or changed amount
or deadline. The page lists annually recurring programs, not active
competitions: full details for active competitions are posted in InfoReady.
A program listed here is not necessarily open, so do not report a listed
program as an open call without an active InfoReady entry. The Dreyfus
Teacher-Scholar Award appears here as a recurring program even when InfoReady
has no active Teacher-Scholar competition.

## Coverage notes

If any of these pages cannot be read, say so in Coverage notes with the reason, rather
than implying nothing changed. A failed live-browser check is a coverage gap,
not a clean result.
