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

A change writes nothing to any work. The works whose sources send a name it
makes read otherwise are prepared again, so their genres are offered through
the changed list; until then an answer to such a work's genres is refused, and
Automatic writes none for it. Leaving out a name the list did not know changes
no work's reading, so nothing is prepared again. When the change alters the genres a work is offered, a
genre choice you already made for it is asked again, and one still waiting
to be written is not written. Genres you typed yourself stay. Automatic
still writes genres as the source named them. A name is at most 512
characters, with no web address, file path or hidden characters, and a
library holds at most 2,000 names and genres of your own.
