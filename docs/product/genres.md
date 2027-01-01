# Genres

Genres is a Library view, between Names and File health. It shows one
library's genre list: its genres, the names that mean each, the names left
out, and the names your works hold or your sources send that the list does
not know. Every library starts from the shipped list
([ADR-0118](../architecture/decisions/0118-a-genre-list-for-each-library.md));
your changes sit on top of it and are kept for that library.

Unknown names come first, most used first, each with the number of works that
hold it or that a source sends it for. Open a name to map it to one or two
genres, leave it out or add it as a genre. Open a genre to rename or remove
it, or to add or remove one of its names. A renamed genre keeps every name
that meant it, each former name included. Removing a genre makes the names
that meant only it unknown. Undo returns a name or genre to the shipped list,
and a name the shipped list does not hold to unknown.

Reload and Back keep the selected name and library, including an unknown name
beyond the first page. The filter stays in this tab's history, without putting
its text in the address. If the name is gone, the view says so; it never opens a
different name in its place.

Open a name to see the first four works that hold it. Show more to read the
next four, or show fewer to return to the first four. These links open the
works in Library. Expanding the list does not change which works Apply reaches.

A change to the list writes nothing to any work. The works whose sources send a
name it makes read otherwise are prepared again, and so are the works that hold
one where Automatic tidies genres, so their genres are read through the changed
list. Until then an answer to such a work's genres is refused, and Automatic
writes none for it. Leaving out a name the list did not know changes only the
works that hold it where Automatic tidies genres. When the change alters the
genres a work is offered, a genre choice you already made for it is asked
again, and one still waiting to be written is not written. Genres you typed
yourself stay. A name is at most 512 characters, with no web address, file path
or hidden characters, and a library holds at most 2,000 names and genres of
your own.

Once you have answered for a name, Apply writes that answer to the works that
hold it, up to 200 at a time, first by title. Each work's genres keep every
other genre it holds; the name is replaced where it stood by the genre or
genres it means, or removed when you left it out; a work whose only genre is a
name you left out keeps it. Pinned works, works whose genres you chose here or
changed in Audiobookshelf, works in a library without write permission and
works that would hold more than 32 genres are skipped and counted. Each work's
change is your choice for that work, written and checked like any other and
shown in Activity; to go back, choose its previous genres on its review. Apply
again reaches the works not reached yet. A work being prepared again is not
offered until it is ready. Once a work's new genres are written and read back,
it no longer counts as holding the name, until its library sends the name
again. Where Apply says Activity says why, the link opens Activity searched
for that apply's own row.
