# Write plan

Before you allow writes, Activity’s Write permissions view shows what would be
written. The plan is computed when you check write permissions and when you
download it. It is never stored, and reading it grants nothing.

## In Write permissions

The lead says how many changes are prepared so far, and that permission also
covers changes prepared after you give it. Under each field of each
library, the field’s changes are grouped as chosen by you or chosen
automatically, each group with its count.

Each library and field shows By you, Automatic and Prepared counts from the
checked plan. These are separate from the live Waiting for permission total.
View fields opens a library independently of selecting it for permission.
The closed row still names included fields, exclusions and holds, including
fields with no prepared change yet. Libraries start closed above 25 changes;
smaller plans start open. Only the library checkbox selects permission.

A row names the work and its authors, the current value beside the new one,
and why: your choice, or the policy setting and option that chose it, followed
by the sources that support it. An empty value reads "Not set". A cover is
named in words, "Current cover" and "Selected cover", never by its image or
identity.

Sources are named as Evidence names them. A value you chose names the sources
of the evidence behind it, and an automatic one those its outcome cites: a
provider, or the kind of file evidence, such as "Audio file tags". A cover
names only the sources its chosen image was found in: each provider that
supplied it, "EPUB file" for the cover inside the book's file, or
"Audiobookshelf record" for the current cover; the evidence that matched the
image to the book is not named. A value you entered or restored names none, and
neither does description advice, which keeps no evidence of its own.

Up to 25 prepared changes, every change is listed and each group starts open;
one missing from a group could not be read, and the file leaves it out too.
Past that, each group starts closed and shows two examples and how many more
are in the file, within 60 rows in all; a later group shows its count only.
The current value is the one the change was prepared against, not a fresh read
from Audiobookshelf.

## The file

Download CSV and Download JSON save the whole plan as one file. The list of
changes is taken at that moment and each change is read as the file is
written, so saving is never held up by a download. A change that moves
meanwhile, because it was written, replaced or withdrawn, is left out and
counted in a note; one prepared after the list was taken is not in the file.
A file lists at most 20,000 changes in at most 16 MiB; when it lists fewer
than are prepared, or a change could not be read, a note inside the file says
how many. Each work's changes sit together,
libraries in their configured order. Values are exact in JSON and written out
in full in CSV, where a cell a spreadsheet would read as a formula starts with
an apostrophe so it reads as text.

A large file takes time in proportion to its size and arrives as it is made;
the panel counts the changes received so far. A file that stops short, because
the connection or the application ended, is never saved as a complete one: the
panel says it was not downloaded. A download nobody is reading, such as one in
a suspended tab, is stopped after a minute, and the panel then says the file
was not downloaded. The page fetches the file rather than linking to it, so
an expired session or a tab on an earlier build is refused as any read is,
and the response is a `private, no-store` attachment.

Neither the panel nor the file carries a work, item or decision identity, a
path, an artifact key or a cover token. How the file is read is in
[SQLite topology](../architecture/sqlite-topology.md#activity-reads).
