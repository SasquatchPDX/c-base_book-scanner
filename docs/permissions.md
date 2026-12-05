# Library permissions

An active member has an authenticated account, an application profile, and no
local ban. LDAP is the authentication authority. A local application role
grants operational privileges, while Django staff status separately governs
access to Django admin.

| Action | Active member | Application admin |
|---|---|---|
| Browse, search, download, upload, convert, and view intake progress | Yes | Yes |
| Open and resolve metadata reviews across all uploads, registered sources, and scans | Yes | Yes |
| View worker-failure reviews | Yes | Yes |
| Retry or acknowledge failed worker jobs | Requester only | Yes |
| Edit book metadata and genres, read its history, and revert a change | Yes | Yes |
| Merge duplicate authors and read the merge history | Yes | Yes |
| Read a book in the browser and keep their own reading positions | Yes | Yes |
| Undo an author merge | Own merges only | Yes |
| Work on scan pages, request rescans, and finish a cleaned book | Yes | Yes |
| Delete a scan job and its working files | No | Yes |
| Delete a canonical book and its published files | No | Yes |
| Manage sources, storage, and local member access | No | Yes |
| Adjust contribution points, weights, exclusions, or flag decisions | No | Yes |
| Use Django admin | No | With Django staff permissions |
| Control physical capture or abort a scanner job | Scanner device | Scanner device |

Review decisions record the reviewer. Metadata edits and reverts record the
editor and the old and new values. The scanner key is accepted only by the
scanner API.

On a book page, use **Edit metadata** to update its title, authors, ISBNs,
language, publisher, description, or genres. **Metadata history** shows the
editor and previous value. A stale form asks the editor to reload. Reverting a
change records a new entry in the history.

Reading positions belong to the member who read: nobody else, admins included,
sees them in the application, and they earn no contribution points.

On **Authors A–Z**, **Duplicate authors** lists authors whose names differ
only in order, case, accents, punctuation or the spacing of initials. Merging
moves their books to the author you keep and never deletes a record: the other
spellings keep pointing at it. **Merge history** records who merged what, and
offers **Undo merge** to the member who merged and to admins.

Scan deletion runs in a worker and logs the requesting admin. It cannot run
while finalization is publishing a library variant.
