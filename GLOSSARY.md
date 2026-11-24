# Glossary

Domain language for Giodat. Definitions only: how things are built lives in
the code, `CLAUDE.md` and `docs/`.

## People and tenants

### Tenant

A customer organisation using Giodat. Its users, files and quota are its
own; nothing in one tenant is visible from another.

_Avoid:_ "organisation" (except in text written for customers), "workspace",
"account".

### User

A person who signs in and works with files. A user belongs to exactly one tenant.

_Avoid:_ "account", "member".

### Tenant admin

A user who manages their own tenant: its users, its usage, its billing and its
audit log.

### Operator

A person who runs Giodat for all tenants. Their role is called
platform admin.

_Avoid:_ "platform admin" for the person, "staff" (the name of their sign-in
provider, not of the person).

### Quota

The storage a tenant may use. Every version counts against it until it ends.

### Plan

The name of what a tenant pays for. It doesn't set anything by itself: a
tenant's quota and rate limits are its own settings, which operators keep in
line with its plan.

### Version retention

How many old versions a tenant keeps for each file, besides the current one.
Older ready versions beyond that number are pruned; 0 keeps only the current
version.

_Avoid:_ "retention" alone (it also means how long audit, billing and backup
records are kept).

### Usage

What a tenant used, day by day: uploads, downloads, searches, asks and answer
length, and its storage, files, versions and users at the end of each day.

## Billing

### Billing period

A calendar month (UTC). What a tenant used in it is billed once, after it
closes.

### Meter

One billable quantity a tenant used in a billing period: seats, storage, or
AI input or output tokens.

### Seat

A user who did anything at all in a billing period. They count once, however
much they did.

### Close

Freezing a billing period's meters for every tenant, a few days after the
period ends. After the close, a period's numbers never change.

### Adjustment

A correction to a closed period, recorded separately with its reason. It never
edits the period's numbers.

## Files and versions

### File

Something a user uploaded, under one name, with all its versions. A file has
exactly one owner. Files have no folders, and two files may share a name.

_Avoid:_ "document" (except for a file's text, as search and ask see it),
"upload" (the act of sending contents, not the thing kept), "asset".

### Version

One upload of a file's contents. Versions are numbered from 1, and a number is
never reused.

### Latest version

The newest version uploaded, whether it is still processing, ready, rejected or
failed.

### Current version

The newest version that became ready: the one search, ask and downloads use. A
file has none until its first version is ready.

_Avoid:_ "latest version" for this: the two differ while a new version is
processing, or after one failed.

### Upload

Sending a version's contents. An upload is pending until it is completed; then
the version is processing.

### Cancel

The uploader stops an upload that hasn't completed. Nothing of it is kept.

### Resume

Continuing an unfinished upload of a new file where it stopped, instead of
starting over. Uploading the same file under the same name while its earlier
upload is still pending resumes it. An unfinished upload of a new version starts
over.

### Duplicate

An upload with the same name and the same contents as a file the same user
already has, as its current version or while that file is still processing its
first one. No new file is made: the user gets the existing file back. The same
contents under another name is a new file.

### Restore

Making an old version current again by adding it as a new version.

## Outcomes

### End

A version ends when it is rejected, failed, expired, canceled, deleted or
pruned. An ended version's contents go with it, except content refused after
checking, which is kept for inspection for 30 days, unless it is deleted first.

### Processing

A version being checked and prepared after its upload, until it is ready,
rejected or failed.

### Ready

A file is ready when it has a current version, even while a newer version is
processing or after one was rejected or failed. A version is ready once it can
be searched and downloaded.

### Rejected

A version whose content was refused: malware, a type that doesn't match its
name, or content too large or too complex to process. Uploading the same content
again is refused again.

### Failed

A version the service could not finish processing although nothing was wrong
with it as far as is known. Uploading it again may work.

### Expired

A version whose upload was not completed in time. Nothing of it is kept.

## Sharing

### Share

Permission for one other user of the same tenant to use a file, as a viewer or
an editor.

### Owner

The user who uploaded a file's first version. Adding versions doesn't change it.
Only the owner may share the file, delete it or delete its versions.

### Editor

A user a file is shared with who may also add versions, restore older ones, see
its version history and activity, and download older versions.

### Viewer

A user a file is shared with who may find it, read it and download its current
version.

## Finding and answering

### Search

Finding the files a user may see by their words and their meaning, best matches
first.

### Ask

A question put to the files a user may see, answered from their text alone.

### Answer

What ask returns: a short reply in the question's language, with citations.
When the files don't contain the answer, it says so. When the answer service is
busy or unavailable, the answer is instead the most relevant passages, quoted
with their citations, and says so.

### Citation

A pointer from an answer to the file and page it drew on. An answer without one
is not grounded in the user's files.

## Records

### Activity

What happened to one file and by whom, for its owner and editors.

### Audit log

What happened in a tenant and by whom (uploads, downloads, searches, asks,
shares, admin actions, purges, billing adjustments and exports), for its tenant
admins. A file's activity is its part of the audit log.

_Avoid:_ "history" (a file's version history is its versions, not its activity).

## Removing things

### Delete

A user removes a file with all its versions, or one old version. It disappears
at once, and its contents are removed for good shortly after.

### Prune

The tenant's version retention removes old versions beyond the number the tenant
keeps.

### Purge

A tenant admin removes a user from the tenant: the user is deactivated at once,
and every file they own is then deleted in the background, including versions
other users added to those files, and every share they were given is revoked.

_Avoid:_ "purge" for removing stored contents in general; that is part of
delete, prune and purge alike.

### Deactivate

A tenant admin stops a user from signing in and from being shared with. Their
files stay, open to everyone they were shared with (editors may still add
versions), but nobody can share or delete them until the user is reactivated or
purged.

### Suspend

An operator stops a whole tenant from using Giodat. Nothing is deleted.

## Signing in

### Sign-in session

The period after someone signs in to the user app or the admin console during
which the app acts for them without asking them to sign in again. It ends when
they sign out, or after 8 hours at most, whichever comes first; within it, their
access is renewed quietly. When a session ends, the person signs in again and
lands back where they were.

_Avoid:_ "login" for the period (a login is the act of signing in), "token" (a
token is one short-lived credential inside a session, not the session itself).
