# Contribution recognition

Issues #27, #242 and #251. The original design is in
[design/27-contribution-recognition.md](design/27-contribution-recognition.md).

The feature is off by default. Set `BOOK_SCANNER_CONTRIBUTIONS_ENABLED=true`
to record points and show contribution data on member profiles.

All active members can work on metadata reviews from any member, registered
source, or scan. A review records the member who made the decision. The
scorecard counts the shared open metadata reviews, and worker-failure
recovery remains available to the requester and administrators.
See the [library permissions](permissions.md).

## What earns points

Points appear as soon as the corresponding outcome is recorded.

| Outcome | Default points | Recorded when |
|---|---:|---|
| Review resolved (accept candidate, manual entry, merge with existing book) | 3 | A member resolves a review in the web UI |
| Review marked unidentified | 1 | Same |
| New upload | 2 | Validated original is archived for review or linked to the library |
| Metadata correction of a library book | 4 | A member saves an edit (or a history revert) that changes at least one field |
| Automatic identification during upload | 3 additional | Intake identifies the new upload and links it without human review |
| Scan finished into the library | 5 + 0.05 per page of the *final* page set, at most 25 per job | Scan finalization completes and produces the cleaned library variant |

**Metadata corrections.** One saved edit of one book earns one award, however
many fields it changes. Genres count like any other field. Changes in whitespace
or letter case only, and unchanged saves, earn nothing. Further saves of the same
book by the same member within
`BOOK_SCANNER_CONTRIBUTIONS_METADATA_EDIT_WINDOW_MINUTES` (default 10) join the
first award, so a correction made in several steps is paid once. Reverting
another member's change through the history is a correction too; undoing or
restoring your own change earns nothing.

The scan bonus is split between members by their share of the final, active
pages (`ScanPageVersion.uploader`; pages without one count for the operator).

Upload points recognize a new book or a new format of an existing book. An exact
SHA-256 duplicate earns no upload points. If a reviewed upload resolves to a
format the book already had, maintenance reverses the provisional upload award.
Reviews of a member's own uploads and scans use
the standard review weight. Claims, time spent, conversion requests, new
format variants from conversions, and downloads earn no points.

**Daily soft cap.** Once a member has `BOOK_SCANNER_CONTRIBUTIONS_DAILY_SOFT_CAP`
(default 50) points from reviews, uploads and metadata corrections on the same
day, further awards in those categories count at half weight. Batch review
decisions use the same weight and cap as individual decisions. Scans have a
separate per-job cap. Button estimates use current weights and can change before a background job
finishes.

## The ledger and maintenance

`ContributionEvent` records each award with the weight version used to
calculate its points and a key that prevents retries from counting it twice.
An outcome that is later reversed gets a separate negative `CLAWBACK` entry,
which preserves the original award and cancels its points.

Run `manage.py settle_contributions` once after upgrading. It reconciles
existing events that were awaiting points, using their recorded weight versions,
and voids events whose source outcome was reversed. Points already recorded
keep their original amounts.

Enable `deploy/systemd/book-scanner-contributions.timer` or run the command
daily from cron. Maintenance checks outcomes for reversals and folds detail
older than `BOOK_SCANNER_CONTRIBUTIONS_RETENTION_MONTHS` into monthly totals,
then runs a report-only ledger verification. Admins can also run it from the
recognition admin page.

### Ledger verification

Awards are recorded when the outcome happens, so a missed emitter call (a bug,
or an edit through Django admin or SQL) would otherwise go unnoticed.
`manage.py verify_contributions` recomputes what the source tables call for
and reports every difference:

| Category | Meaning | `--fix` |
|---|---|---|
| `stale_award` | A settled award whose outcome no longer stands has no clawback | Claws it back |
| `missing_review_award` | A review resolved by a member has no award (and no later correction) | Records it at the decision time |
| `missing_scan_award` | A scan in the library has no award for a member with final pages | Records it |
| `missing_metadata_award` | A rewarded metadata edit (not undone, not a self-undo) is in no award | Records it at the edit time |
| `unpriced_award` | A settled award has no points | Report only |
| `pending_award` | A legacy award is still pending | Report only; run `settle_contributions` |
| `clawback_mismatch` | A clawback does not cancel its award exactly | Report only; adjust or void on the admin page |

Missing awards are only looked for from the first recorded award (outcomes from
before the feature was enabled are not owed); `--since YYYY-MM-DD` overrides
that. Uploads are only checked for stale awards: whether an upload was owed
points depends on what the library held at the time, which the tables cannot
reconstruct. `--json` prints the report.

The daily maintenance stores a report-only run. The admin page shows the last
result, its categories and the first 200 differences, with **Verify now** and
**Verify and repair**. Repairs go through the normal award and clawback paths,
so the ledger stays append-only and the soft cap applies as it did on the day
of the outcome.

### What counts as a reversal

Because settlement checks the snapshot against the current rows, any change to a
resolved review is caught, whichever code path (or Django admin edit) made it:

- the review is no longer `RESOLVED` (reopened);
- it was decided again, by anyone (a new decision time or reviewer) — the newer
  decision gets its own event, the older one is voided or clawed back;
- the decision type or the resolved book changed, or the book was deleted;
- an admin flagged the decision as wrong;
- for scans: the job is no longer complete, its book changed or was deleted, or
  the cleaned variant was invalidated (for example by a rescan).
- for uploads: the verified original is removed or the import is invalidated.
- for metadata corrections: one of the award's changes is reverted through the
  book's history (at any time), or the field is set back to its old value by
  anyone, including a review decision, within
  `BOOK_SCANNER_CONTRIBUTIONS_METADATA_REVERT_DAYS` (default 30); or the book is
  deleted.

In addition, `ReviewDecisionCorrection` rows record *why* a decision stopped
standing where the code already reverses one:

| Source | Where it is recorded |
|---|---|
| `reopened` | "Edit search terms" on a resolved review |
| `re_resolved` | Accept / manual entry / merge / mark unidentified on an already resolved review |
| `book_deleted` | `book_deletion.delete_book_safely` (for each review that chose the book) |
| `admin` | "Flag a review decision as wrong" on the admin page |
| `metadata_reverted` | A metadata save that reverts or restores a rewarded change; the row names the correction event instead of a review, and the clawback is recorded at once |

## Pages

| URL | Who | What |
|---|---|---|
| `/me/` | the member | Account data, private scorecard, opt-in and display handle, contribution export and erase |
| `/contributions/stats/` | signed-in members | Anonymous totals only: reviews resolved this month, books scanned this week/month, reviews waiting. Cached for 5 minutes |
| `/contributions/leaderboard/` | signed-in members | Opt-in board for the season (`?period=all` for all time). Also needs `BOOK_SCANNER_LEADERBOARD_ENABLED=true` |
| `/contributions/admin/` | admins (`AppUserProfile.role == admin`) | Adjust points, void an event, flag a review wrong, exclude/include a member on the leaderboard, edit weights, run settlement, export/erase a member's data |

The former `/me/contributions/` address redirects to the contribution section
of the profile. The library start page shows the current season's top five
when the leaderboard is enabled.

### Leaderboard

- Off unless `BOOK_SCANNER_LEADERBOARD_ENABLED=true` (and the feature flag).
- Members appear only after opting in on their scorecard, with explicit consent
  and a display handle (2–40 letters, digits, spaces, `.`, `_`, `-`; unique among
  members on the board, ignoring case). The account name is never shown unless a
  member types it as their handle.
- Leaving takes effect immediately; points stay on the private scorecard.
- Admins can exclude a member; the member keeps their scorecard.
- Seasons follow `BOOK_SCANNER_CONTRIBUTIONS_SEASON` (`month` or `quarter`); a
  season counts points settled since it started.
- The board shows "decisions held up" next to points.

## Admin controls

- **Weights** are versioned (`ContributionWeight`). Saving creates a new version;
  past events keep the version they were recorded with.
- **Adjust** adds a settled `ADMIN_ADJUSTMENT` (positive or negative).
  **Void** reverses an award. Both actions record the actor and require a reason.
- **Review spot checks** show up to ten decisions sampled from the 400 most
  recent eligible reviews in the past 30 days. The admin can flag an incorrect
  decision for a clawback.
- Django admin shows the ledger read-only.
- The ledger is never used to judge or ban members; bans stay in
  `AppUserProfile.is_disabled`, and nothing reads the ledger for them.

## Privacy (GDPR)

- Purpose: recognition, not evaluation (stated in the opt-in text and the
  export).
- Leaderboard visibility is consent-based (opt-in, revocable).
- **Export**: members download their own data as JSON from their scorecard;
  admins can export any member's data from the admin page.
- **Erase**: members erase their own contribution history (events, monthly
  totals, preference) from their scorecard; admins can do it for a member. Library
  records (reviews, scans) are not touched. An admin exclusion survives an erase
  so it cannot be used to get back on the board.
- **Retention**: detailed events are folded into monthly totals after
  `BOOK_SCANNER_CONTRIBUTIONS_RETENTION_MONTHS`.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `BOOK_SCANNER_CONTRIBUTIONS_ENABLED` | `false` | Master switch |
| `BOOK_SCANNER_LEADERBOARD_ENABLED` | `false` | Show the opt-in leaderboard |
| `BOOK_SCANNER_CONTRIBUTIONS_DAILY_SOFT_CAP` | `50` | Digital contribution points per day before half weight (0 disables) |
| `BOOK_SCANNER_CONTRIBUTIONS_RETENTION_MONTHS` | `24` | Detail retention (0 keeps everything) |
| `BOOK_SCANNER_CONTRIBUTIONS_SEASON` | `month` | Leaderboard season: `month` or `quarter` |
| `BOOK_SCANNER_CONTRIBUTIONS_METADATA_EDIT_WINDOW_MINUTES` | `10` | Saves of one book by one member within this window count as one correction |
| `BOOK_SCANNER_CONTRIBUTIONS_METADATA_REVERT_DAYS` | `30` | Restoring a field's old value within this period claws back the correction (a history revert always does) |

## Not tracked yet

These parts of the design need prerequisites that do not exist in the codebase:

- **Book merges.** There is no merge-two-Books operation; the
  `book_merged` correction source is reserved for it. (Deleting a Book is
  handled.)
- **ScanTailor stage work.** `ScanTailorStageState` has no user field, so stage
  edits are not attributed (design phase 3).
- **Rescans** count once through each rewarded scan's final page set.
- **Campaigns** and a dedicated queue with assigned spot-check tasks are
  later phases.
- Outcomes from before the feature was enabled are not backfilled.
