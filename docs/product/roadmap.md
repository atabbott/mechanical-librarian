# Roadmap

[GitHub milestones](https://github.com/atabbott/mechanical-librarian/milestones)
hold the scheduled work. Where this page and a milestone differ, the milestone
is right. Each milestone's description states its outcome, its units in order
and what it leaves out. Work with no milestone is in the backlog of open
issues. This page summarises both. It changes when a milestone opens or is
reordered, and in each milestone's last pull request.

## Delivered

1.0.0 is released. The [changelog](../../CHANGELOG.md) lists each change you
can see, and [scope](scope.md) says what 1.0 leaves out. It has:

- A read-only Audiobookshelf inventory of ebooks (EPUB, AZW3 or MOBI) and
  audiobooks, evidence read from your files, and catalogue evidence from
  eight sources.
- Kept source answers and covers, used again instead of being requested
  again. Every finished book is searched again every 90 days.
- Proposals for each field with the reasons behind them, review cases, and
  your decisions. You can pin a field of a work, so it is not asked or
  changed.
- Automatic decisions for the options that a qualification record names.
- Writes to Audiobookshelf that need your write permission and pass every
  check. Mechanical Librarian reads each one back. Activity's Write
  permissions view shows what permission covers before you give it.
- A search of one source from a work in Library, to link the record that is
  its book. Settings links many works at once from a file of ISBNs or ASINs.
- The workspace you sign in to: Library (with Attention and work detail),
  Policy, Activity and Settings, and a guided first run.
- Three read-only Library views. Duplicates lists the works held more than
  once and the copy to keep. Names lists the authors and the narrators held
  under more than one form of a name. File health lists the works whose
  files have a finding, and the book files Audiobookshelf has not added.
  Mechanical Librarian changes none of those files.
- A Genres view for each library's genre list. Apply writes your answer for
  a name to the works that hold it.
- An optional AI cover reviewer and description advice, with a monthly
  spending limit you can set.
- Upgrades without a command. After the
  [steps before every upgrade](../operations/upgrades.md#before-every-upgrade),
  starting the new release is the whole upgrade. Choices you made carry
  across it when the question is the same, except those the
  [upgrade report](../operations/upgrades.md#the-report) says are asked
  again.
- A signed image and a release bundle for linux/amd64, and a
  [promise for 1.x releases](../reference/compatibility.md#versions-and-upgrades).
- Plain words in the workspace, which is built to WCAG 2.2 AA and holds
  still on phones and at 200% text.

## Next

These themes come from the issues left open after 1.0, most of them in the
backlog with no milestone. They have no dates, and their order here promises
nothing.

- Series. Each series gets one identity, and a read-only view shows what a
  series is missing (#987, #988, #989).
- Pages that sum up. One says what changed and what waits, one says what
  Mechanical Librarian has done, and a library gets a correctness score
  (#1339, #1340, #746).
- File health. Works no source knows, evidence files kept beside a book,
  and PDFs prepared from their document information (#1345, #1480, #1484).
- More sources and matching. LibriVox, Project Gutenberg and LibraryThing as
  sources, and the title and author printed on a cover as evidence (#211,
  #212, #213, #1354).
- Fewer repeat questions. One answer settles the same question on every copy
  of a book (#2254).
- Speed on libraries near and past 10,000 works (#2852, #2699, #2468).

## Later

These directions have no commitment yet:

- Other library services, starting with a Calibre-compatible one.
- Writing metadata into media files, behind backup checks of its own.
- More AI reviewer backends.

See [scope](scope.md) and
[future reviewer backends](future-reviewer-backends.md). Evidence from spoken
opening credits in audiobooks is planned but not scheduled
([opening-audio evidence](opening-audio-evidence.md)).
