# Review experience

This is the product contract for the workspace you sign in to.
[PRODUCT.md](../../PRODUCT.md) sets the boundaries, and the
[automation policy](automation-policy.md) decides which work can be automatic.

## Principles

- Items stay available in Audiobookshelf while curation runs in the background.
- Mechanical Librarian settles qualified, non-destructive work without you.
  Attention holds only work your decision can help.
- Review makes no destructive changes ([PRODUCT.md](../../PRODUCT.md)).
- The server holds every decision. A refresh, another device, a restart or
  upgrade cannot lose an acknowledged one, barring a clean rebuild or
  unwritten choices an upgrade
  [asks again](../operations/upgrades.md#the-report). Browser storage holds
  preferences only.

## Review cases

A review case covers one library item as it stood at one moment: its library
connection, its internal identity, its fingerprint and its proposals ([review
cases](../operations/review-case.md)). A new fingerprint or any change to its
proposals replaces an unresolved case. Mechanical Librarian never changes a
recorded case or decision. An item in two libraries is two items; titles and
authors never decide identity.

A case holds the current metadata and cover, and says when either is missing or
not loaded. It holds the field proposals, the cover and series choices,
references to their evidence, the rule-based recommendation and your decision.
Identical proposed values become one choice that keeps every source and
disagreement. A field that needs you never holds back a ready field on the same
item. Rejected and no-change alternatives stay on record and are never written.

An ebook and its audiobook are separate works with separate cases.

Mechanical Librarian keeps these apart: the evidence, the recommendation, what
your policy does with the field, your decision, write permission, and the write
with its check. A recommendation alone never decides a field or allows a write.
An Automatic decision needs its own qualification, tied to the exact case and
policy version
([ADR-0036](../architecture/decisions/0036-qualified-decision-only-automatic-policy.md)).
Every write, yours or automatic, needs write permission, unchanged evidence and
library values and a consistent database, and is read back
([ADR-0037](../architecture/decisions/0037-origin-neutral-guarded-field-effects.md)).

For each field you can keep the current value, choose an eligible proposed
value, [enter your own](#entering-a-value-and-choosing-again) where allowed, or
leave it undecided. Blocked is a state, not a decision.

## First run

An empty data volume opens a six-step setup: your password, the
Audiobookshelf connection, libraries, metadata sources, optional AI advice
and Start. A seventh step, Find library folders, appears only when
setup cannot find a library's folder. [Deployment](../operations/deployment.md)
covers the claim token and container.

- Each step opens on its title and controls, with no checklist before it. A
  refusal sits beside its field until the field changes, gives a safe cause and
  one remedy, never a code, and stays in view at 200% text.
- Completed steps collapse to a row with Change. The step list stays beside
  the step while it fits the window, and otherwise scrolls inside itself.
  Reopening a step removes only the answers and secrets that depend on
  it. Resuming setup returns to the first incomplete step. A change in another
  tab restores the latest recorded step. If that tab finished setup, Start
  and Change open Library.
- The password step shows a one-line plain-HTTP notice only without HTTPS.
- A failed connection names its cause, the address and one remedy. The causes
  include a name that does not resolve, a refused connection, an unverified
  certificate, no answer in time and a rejected key. Setup refuses an address
  with a path, user name, password, query or fragment before it sends any
  request, and warns before sending a key over plain `http://` to an address
  outside your private network.
- Every book library starts ticked under its Audiobookshelf name, and setup
  says once that podcast libraries are not shown. Two libraries cannot share a
  name in any letter case; rename one in Audiobookshelf or untick one.
- On Continue, setup checks each library's folder from the path
  Audiobookshelf reports. When every folder is found, the next step says so
  in one line. Otherwise Find library folders lists only the libraries it
  could not find, each Found or Not found with what to do, and checks again.
  Setup never creates a mount.
- Setup groups metadata sources as Books and ebooks, and Audiobooks. The
  sources that suit the chosen libraries start ticked, and each can be
  unticked before Continue. Hardcover and Google Books need an API key while
  they are on. Without either, setup says most ebooks will wait for your
  review, and lets you continue.
- The AI advice step takes one Anthropic, OpenAI or OpenRouter key and
  names its service from the prefix. Check key points all four tasks at its
  models. A saved key's line shows above Replace key. Other choices wait
  for Settings.
- Secrets live only in their inputs, each with an accessible reveal control.
  A refused reviewer key stays in its input. An expired session keeps
  every recorded step.

Before Start a summary lists each answer in step order, and each row reopens
its step. It says once: `Nothing in your library changes. Writes stay off until
you turn them on in Activity.` Start switches the same address to the
workspace, starts preparation and opens Library, signed in, on the new run
when it is known within a few seconds. Library's write handoff appears once a
prepared change waits for write permission. The
[first review](first-review.md) guide opens when a field first needs you.

## Workspace shell

The destinations are Library (with Attention and work detail), Policy, Activity
and Settings. Every page opens in the saved theme, or the system theme with
none saved, on its first frame.

Sign-in has Show password and says whether the password was wrong or the device
must wait five minutes after too many attempts. The app has no password reset
([Forgotten owner password](../operations/deployment.md#forgotten-owner-password)).
Signing in returns to the page you opened, or to Library, and opening the
address while signed in goes straight to Library. Attention has no page of its
own: an old `/attention` address opens Library with Attention open.

The masthead holds still while the live-update and preparation status change. It
stays at the top unless taller than a sixth of the window, so it never covers
content or focus. It marks the current destination, and Library stays marked
while a review or Attention is open.

Navigation appears without waiting for data. Loading reads as one small line
beside a dot that pulses unless reduced motion is set in your system or
Settings › Appearance. A loading or failed count never shows as zero,
and a failed read keeps a retry. A page that cannot load says why and what to
do. Its status and code are under Technical detail.

An older response never replaces a newer selection. While a newer read is
pending, the last content stays, marked busy with its controls inert. The page
announces the new route only when the read settles. Your actions take priority
over background refreshes. While preparation publishes works, an active tab
refreshes Library and Attention at most once every 1.5 seconds. After 10
seconds without input, a tab refreshes only the preparation panel. It reads
Library again on your next input or when the tab returns to the foreground. An
unknown review path shows a recovery state, not an error.

## Preparation and source status

The preparation panel states one run in five counts: "ready to browse",
"recorded, nothing to decide", "not matched", "could not finish" and "in
progress", which reads "still to prepare" once preparation has stopped. Ready
to browse and in progress always show. The others hide at zero; an unknown
count reads `…`. Counts describe the run's books as they stand. Each stage bar
counts books that first reached it in this run. A book that could not finish
stops at its last stage. Bars glide to each new count. The status line's wipe
plays only when the run's state changes. Recent completions record each book's
first finish in one row: the title, linked into Library, then "Prepared" or
"Couldn't finish". A rate in works a minute appears only while running.

The masthead's background-work icon fills while libraries are prepared and
marks what needs you. Its popover shows each library's scan state and works
checked, or why it stopped and its next automatic scan, marks a library
outside the run, and offers Scan now and Pause. Pause stops new scans. Waiting source lookups keep their schedule. The popover fits the window
below the masthead and scrolls inside itself. `Escape` closes it
and returns focus to its trigger. The popover disables a pending command
instead of removing it, so focus stays put and a second press sends nothing.
When no answer confirms a command's result, the popover shows the refreshed
state, says no answer came back and offers no retry.

These controls retry different things:

- `Scan now` and `Retry` start a new preparation cycle for one library.
- `Retry now` retries every waiting source lookup in every library.
- Retrying a cover or description consideration asks the reviewer about that
  one item again.

The background-work control marks lookups waiting to retry: its popover lists
each source and library with the reason, any lookups waiting and the next
automatic retry, offers Retry now while lookups wait, and says what it did.
Library shows a short source cue when lookups wait on you, or a source’s
lookups have waited 24 hours. It opens the source details in the same popover.
Settings keeps its source notice and Retry now. A refused key is retried once the source answers
another lookup; otherwise fix it, then use Retry now. An entry needing an API
key added or checked links to Settings › Metadata sources. A file-managed
deployment shows the file instruction instead.

A work whose preparation could not finish, including one Audiobookshelf could
not give, stays in Library as a row that does not open, marked Could not
finish. It keeps its title while the catalogue matches. Each failure code has
one reason and one next step: your change and a scan, an
automatic retry, or a new scan. Failed books are retried from their failed step
after an hour, then less often, or at once on Scan now. That retry rereads
what earlier steps saved. So when saved data could
not be read, the row says "Library has no step that fixes this." The row
shows its reason, next step and a copyable reference, never a stage code, path
or raw source response. Once the catalogue no longer matches, the row reads
`Preparation unavailable`.

## Library

Library, the complete work list and the only place you make decisions, opens
with its write handoff in place, so the notice never moves the works. Finished
runs show [Library progress](library-progress.md). On phones a completed run
and a routine Writes are off notice take less space above the works. Open the
run for details or use Write permissions to review what can be written.
Failures and interrupted writes keep their explanations. Below 761px, View
replaces the buttons.

### Counts and lenses

Every library-wide count comes from one summary and names its unit. The
Attention button counts works that need you. Under a search the status
reads `Found m
of n works` and the lens. A search narrows the list and Attention, never the
totals.

The lenses are All (default),
[New](library-progress.md#new-since-your-last-visit) while works are new,
[Looks wrong](looks-wrong.md), Needs you, Settled, Not
matched and Could not finish. Phones pair filters with search;
wider screens use scrolling lenses. Both retain each other’s scope. Lens, search,
page, selected work and field live in the URL. An empty list says so; with
no library connected it links to Settings.

Works that need you come first, under "Every lookup finished" and then
"Some lookups gave no usable answer". Could not finish, Not matched and the
rest follow. The other lenses, except Looks wrong, are alphabetical.

A work with no case, nothing to decide and no source evidence accepted for it
is Not matched, counted beside Works as `7 works · 4 not matched`. Its status
gives the first reason that applies. "Found, but not this work" means sources
found books, but none matched this work. "Sources unavailable" reads
"Sources unavailable, retry scheduled" only while a retry is scheduled.
"Failed in Mechanical Librarian" is never retried. Otherwise the status reads
"No source matched".

iTunes gives an audiobook only its cover, so one only iTunes found reads "No
source matched". An iTunes failure never makes its sources unavailable or puts
it under "Some lookups gave no usable answer".

A work whose latest preparation could not finish reads Could not finish, counted
beside Works as `2 could not finish`, even with an earlier report. An open
decision on its earlier case keeps it in Needs you. An ebook that a
source matched without offering a change worth proposing stays in
Settled.

### Rows and selection

Rows show title, authors, library and format, never internal keys. Long titles
wrap within two lines. A row shows the library cover its report recorded, or
a spine of initials. Search covers title, authors, library, Audiobookshelf item
ID and format, takes wildcards literally, and ignores case, accents and Arabic
and Hebrew vowel marks. Titles sort by base letter: `Ä` with `A`. A work
without a case opens a summary without decision controls. Could not finish rows
with no report do not open. A prepared audiobook with no case counts as
recorded and shows its evidence
([ADR-0069](../architecture/decisions/0069-audiobook-review-cases-and-terminal-outcomes.md)).

Selecting a work never moves the workspace. Above 760 pixels, Library opens
the first reviewable work and records nothing. At 760 or narrower the list
comes first. Compact Back to works and browser Back restore filters, row
and scroll position. The compact heading and field statuses precede stacked
choices. A search or outcome that moves the selected
work off the page leaves it open, reading as not loaded only when its own read
fails.
[Find this book](find-this-book.md), in a work's header, links it to the
record that is its book. With a browser address set, Open in Audiobookshelf is
under More, or in the header of a work with no case.

## Attention

Attention replaces the work list with undecided fields grouped by work, library
and reason. Search stays visible; Filters combines library, field and reason
selectors and shows their active count. Clear filters works while closed.
Scope survives selection, Evidence, History and Back. All works restores the
full list; progress links open matching queues.

Counts distinguish questions and works, saying “loaded” until exhausted.
Filters read bounded batches, including empty pages. Load more attention
continues, focusing the first new row; further pages may introduce reasons.
Empty scopes offer Clear filters without claiming global completion.

Previous question and Next question only navigate. Skip for now sets aside just
that question for this review, including the last one. Put back in this review
restores the open question; Restore skipped questions restores the skipped
questions in this view. Leaving Attention ends this review. Skips are not stored
and change no policy; a refreshed case keeps a skip only when the same field
is still outstanding on its confirmed successor.

This review counts confirmed answers and outstanding skips in the current view.
Answers advance within scope only after exact confirmation; failures stay put.
Review last answer opens the recorded choice with its existing change and
withdraw controls; Return to review restores the open place and filters.
The final answer stays inspectable. The full ribbon and editor remain available.
Asked-again fields and covers show why, with the earlier answer and date.

## Deciding a field

Field tabs remain after decisions and show status:

- Needs you means the field is in Attention, including one where Automatic
  made no choice.
- Decided means you decided the field on this case.
- Pinned means Audiobookshelf shows the value you pinned.
- Automatic means Automatic decided the field, and it is not in Attention.
- Optional fields explain why they do not ask, remain choosable, and are
  excluded from counts and automatic advancement.
- No change means the field is there for reference. Keeping the current value
  is a choice only beside another eligible value or description advice. Each
  such field shows its value, never a selectable `Not set`. In Preview, a
  field Automatic chose earlier reads No change, shows that choice and says
  turning on Automatic decides it, unless your answer or pin holds it. Beside
  another offered value, an earlier read's answer stands only while the same
  choices are offered; a pin taken back reads Decided only in Preview or where
  Automatic decided the field.

Empty fields with no proposal sit behind one `Show N more fields` tab, and
fields with nothing to decide in one closed panel headed `No change:` and their
names. The heading counts any field waiting, unavailable or pinned; each row
gives its value and reason, unchanged rows a pin. An unchanged, nonempty
Subtitle or Publisher with no alternative and with owner entry available adds
Edit beside the pin. Its single-field dialog leaves the ribbon selected where
it was. Close keeps the draft in this tab; Discard draft removes it. If the
field changes, the dialog compares the original, current value and draft and
requires review before recording. Clearing asks for confirmation. Ignored,
pinned, pending and unsupported fields offer no contextual editor.

The canvas shows the question, its reason and choices under Keep current value
and Choose a new value. Cards carry known sources, Evidence and a pin.
`Recommended`, or `Chosen automatically`, appears only on the value selected
by your settings. Other source values appear when available or unreadable.
Writing to your library appears only for a recorded change. Notices do not
repeat reasons or write safeguards; disclosures never choose values.

For a returning question, “Why again?” separates the earlier answer and day,
the recorded cause and the available next action. An open text explanation
replaces the short reason; a cover keeps its picture and reason. It names an
unavailable cause honestly and closes when the field or its evidence changes.

At a wider [Book matching](../reference/configuration.md#book-matching) value,
a field needing you may offer "same title and author" values.

When a field set to Automatic gets no automatic choice, the canvas says why
until the cause goes. An unknown reason reads as unknown. A hold says an
earlier decision keeps Automatic off for the field. Until requested fresh
checks finish, the field says they were requested, also after a reload. If
they fail, it says so, Resume offered or not. If no
answer confirms the request, Library reloads the case and says whether it shows
the request.

### Choosing

A field's choices, and a cover comparison's cards, form one radio group with
one Tab stop and no submit step. Arrow keys move without recording. Space,
Enter or a tap records the choice once and moves to the next field. A recorded
choice says "Your choice", or "Chosen automatically". [Review keys](review-keys.md) lists single keys for
the same steps.

The canvas advances after a fresh case read confirms the decision; counts follow.
Recording does not write. When every
field is recorded, the work lists each field and its outcome and offers Review
next work: the next one in the queue or, at its end, an earlier one that still
asks.

If a choice could not be confirmed, the page keeps it, and Try the same
choice again resends it, never recording it twice. Nothing
resends it unasked. If no answer comes back, the page
reloads the case once and never says the choice was not recorded. If the work
changed first, the page moves to the same field of the current case and says
nothing was recorded.

### Entering a value and choosing again

Edit current title opens with the library title. Use current title puts it
back in the editor. Change opens a value you already recorded. Enter a value
starts an empty title, subtitle or publisher. The editor can suggest up to
four cleaned forms of the current value. A
genre field offers Choose genres over the current and proposed genres.
Authors, and an audiobook's narrators, take up to 32 names, one per line. Series takes up
to 16, each a name and an optional number, and offers each series a source
gives. Audiobookshelf keeps the series a book has first, in its own order and
capitals, and adds new ones after them. Left empty, a subtitle, publisher, genres or narrators records with Clear subtitle,
or that field's name. Title, authors and series cannot be empty. Character and name
counts show only past a limit. Recording, or choosing Withdraw on an
unwritten decision, keeps focus on the field
([ADR-0085](../architecture/decisions/0085-owner-entered-values-withdrawal-and-reselection.md),
[ADR-0105](../architecture/decisions/0105-going-back-after-a-write.md)).

Leave a field, work or page and the unfinished edit stays in this tab. A dot
marks Library and the field, and the work lists the draft. Reopen the work
or choose Resume title draft from another field. Discard draft drops the edit.
A new offer or decision for the field supersedes
the old draft. When you return to Library, a confirmed replacement removes
the old work’s drafts. A failed check keeps them. Only recording your choice
makes a decision.

Settings and Policy also keep drafts while you browse. Reloading the page,
closing the tab or signing out ends these drafts. Keys and passwords stay
out of the shared draft.

A recorded field keeps its choices, and a new choice adds a decision, except
while its write is in progress or once a cover write is verified.

Library has no Undo or bulk decisions. To go back, choose the earlier
value. While a field reads its written value, Change offers what it
replaced ("Use previous value", "Use previous names", "Use previous series", genres marked Previous);
if it was empty, clearing goes back. Elsewhere the card Before your change
writes it back, then reads Keep current value. A description with a link or
formatting Mechanical Librarian can't write has no such card: restore it in
Audiobookshelf. A written work
keeps its case for 30 days with nothing to decide, outside Attention unless a
pin changed. A work returning to earlier content reads as new.

### Pinning a value

Pressing a value's pin chooses that value and pins it, and the page stays on the
field, saying so if only the choice was recorded. A pin never lands on a choice
made since in another tab: it is refused, and the page says your choice changed.
Pressing it again unpins. The
pinned card says Pinned. A field pinned under `No change:` stays there. A
Library row counts its work's pinned fields ([pinned
fields](automation-policy.md#pinned-fields)).

### Audiobooks

An audiobook uses the same tabs, with Narrators and ASIN added, and its writes
need the same checks
([ADR-0071](../architecture/decisions/0071-book-media-guarded-application.md)).
Until its recording qualifies
([ADR-0073](../architecture/decisions/0073-audiobook-decision-qualification.md)),
an undecided field outside Attention offers its choices and reads
Optional. Tag and ASIN fills, a confirmed ASIN and an existing date never
enter Attention alone. A narrator fill enters it only under "Authors and
narrators: Ask me".

When the evidence supports only the book, Recording match says the exact
recording is not known and that a book match cannot set its identifiers or be
used by Automatic. The canvas then offers choices only for series,
title, description, genre, publication date, cover and an empty Narrators
field, never subtitle. When the series field is empty and a series shares the
book's whole title, the canvas keeps the title and can offer the series name
and position separately. A narrator choice comes from a Hardcover audio edition
and has its own sentence in Recording match. Each evidence row names that
edition by number and running time. A description or genre that only trims or
extends the current value reads Optional, unless the current value is a
placeholder, has markup, is cut off or lists only formats.

The cover comparison then holds only the current cover and covers from the
matched book. Each one you can choose reads "Same book · recording not
confirmed" and says it is from the matched book. Choosing one still confirms an
unverified match, and History says so.

When Mechanical Librarian found the matched recording by a title other than the
audiobook's own, a note says how. It appears at the top of the Evidence page, in
Recorded evidence and in Library's Recording match section. Named "How this
recording was matched", it quotes what was searched and, like the chapter note,
has a Recording source:

- "Mechanical Librarian found the matched recording by searching with “…”,
  read from this folder's name, which differs from this audiobook's title."
- "Mechanical Librarian found the matched recording by searching with “…”,
  read from the title tag in this audiobook's audio file, which differs from
  this audiobook's title."
- "Mechanical Librarian found the matched recording by searching with “…”, the
  title of the EPUB in this folder, which differs from this audiobook's title."
- "Mechanical Librarian found the matched recording by searching with the title
  and author(s) of the EPUB in this folder, “…” by …, because this audiobook's
  own title or author is missing or incomplete."
- "Hardcover lists the matched recording as an audio edition of the book with
  ISBN …, which is stated in the EPUB in this folder."

Each is followed by "Its running time closely matches this audiobook's." (for
the ISBN, "The matched recording's running time …"). No note appears there when
the audiobook's own title and authors also found the recording.

On the case's Evidence page the same section appears for every recording whose
stated running time matched. It gives the source's running time and this
audiobook's and says they are within 90 seconds of each other. When they are
that close only because the source gives whole minutes, it says so.

When the titles matched only by one of these rules, a sentence before the
running times names it:

- a series name in brackets is removed, with its number when the brackets held
  one
- a series name and its number before the title are removed
- full stops and spaces in an author's initials are ignored
- "(Unabridged)" is removed
- a series name and book number after a colon are removed
- an author's name at the start is removed and underscores are read as spaces
- accents are ignored
- different spellings such as “ö” and “oe” are read as the same
- the title is close and the narrator or series position agrees

For a series name, the sentence quotes it and says the source lists the
recording in that series. Beside a note above, the running times replace its
last sentence.

When the series name was removed this way and the case offers no Series
choice, a Title choice without that name says "Choosing this removes “…” from
the title. Series already has that name." when the work's Series has it, and
otherwise "Choosing this removes “…” from the title, and no choice here adds
that name to Series." When the number left the title with the name, both say
"removes “…” and its number from the title".

## Covers

Three covers or fewer show side by side, equally. With more, the current cover
is pinned beside a gallery headed Other covers. At 1024 pixels or narrower they
form one scrolling row. Each image sits whole in a 5:8 frame.

When the cover review has run, each cover sums up its defect checks: none
found, the defects found, uncertain checks or no result. Other notes sit under
Cover review details. Nothing the cover review finds confirms a match, changes
the order or lets Automatic choose a cover.

You can choose any other cover whose image loads, even a lower-quality one or
one marked "Match not confirmed" or "Same title and author", with no extra
step. A cover that contradicts the book stays in the
row, but you cannot choose it. It reads "Contradicts this book" and says whether
a source says it belongs to a different book or edition, or names a different
author or contributor. A current cover whose own source names another book
reads "Contradicts this book" too, and you can keep it. A choice against
an outdated comparison shows the current one.

### Covers view

Works, Covers, [Duplicates](duplicates.md), [Names](names.md),
[Genres](genres.md) and [File health](file-health.md), beside Library's title, switch views. Covers groups each work with a case by what its cover asks, under four
counted tabs. To decide lists suggested switches under Switch suggested, then
open choices under Choose. Kept lists works keeping their cover while you can
choose another. All is a wall of every cover with title and author. A cover you
chose that is not yet written shows only under All, as Your choice, with the
cover Audiobookshelf holds now. It stays your choice while each new reading
offers the same cover and the cover in Audiobookshelf is unchanged. Otherwise
it moves to To decide, and your choice is not written. While the work's latest
reading offers no covers, for example soon after the work was written to, it
does not show as Your choice. The choice is kept, and the next reading that
offers covers checks it.

A suggested switch is a cover the measured cover rules would replace
([ADR-0093](../architecture/decisions/0093-measured-cover-rules-and-current-cover-protection.md))
but Automatic does not make, for example because Current covers is Never,
or one your [taste profile](cover-taste-profile.md#suggestions) prefers.
A rule's switch shows its fault in a pill; its work says why. To decide counts
the works whose cover field is in Attention plus the suggested switches;
Library's Needs you counts only the first, and both follow each decision.
A readable, fault-free cover, confirmed or not, is kept without asking under
Kept unless your taste profile suggests another. A held cover's row under
Choose names the hold in a pill. A current cover Audiobookshelf did not return
stays until the next scan. Keeping a current cover that could
not be read lists it under Kept, and covers not shown leave out its own source.

As in Works, a list column holds the tab's count, the tabs, a title or author
search and the pager: 25 works a page, or 50 covers on All's wall. The address
keeps tab, search, page and open work; searching closes the work. Tiles and rows
read "No cover" for an empty field, "Image unavailable" for an unreadable
one.

Above 1024 pixels, To decide and Kept open their first undecided work beside
the list; at 1024 or narrower the list comes first, Back to works returns
to it, and All's wall follows the list. One tap records your choice and opens the next work. Skip for now
decides nothing. In All, a work opens below its row with Close, and a choice
closes it. If a work's covers changed since the page loaded, Covers refuses
the choice and offers Reload; an unconfirmed choice asks you to check first.

Switched lists unanswered automatic cover writes, newest first, and opens one
beside the list, showing Before and Now with their sizes; a fill reads "No cover" under
Before. A replacement names its fault in a pill and says why in one line; an
unreadable one says whether Audiobookshelf had no image or the old cover could
not be read. A taste switch names its profile version and rules, and a Show menu under the
search narrows every page of the list to one version or one fault; a fill has
neither, so it appears only under All.
A replacement stays listed while Mechanical Librarian keeps the old
cover's copy. Keep keeps the current cover, releases that copy and
marks it Kept; Others opens the comparison. Both need another cover.

Once a replaced cover's work is prepared again, its row offers Put back,
and the comparison names the old cover Replaced cover; an unreadable one shows
"Image unavailable" there and under Before. Put back records choosing
the old cover and uploads it from the kept copy. It reads Put back while that write
runs and leaves Switched once it is verified, releasing the copy. If Audiobookshelf changed the cover first, the row says so and offers Keep
and Others again.

A cover field's Covers link opens its work in All. The
fifth tab is [Taste profile](cover-taste-profile.md); its
[picks](cover-taste-profile.md#picks) start from To decide.

## Evidence and History

`/review/{case}` is a read-only page with Evidence and History tabs, and no
internal identifiers.

- Evidence lists what each source said for each field, with each lookup's
  result under Sources. It counts source answers no longer available, and
  never calls a field empty. The ISBN lookup for an audiobook's
  EPUB reads "ISBN lookup (EPUB in this folder)" here, in the work summary
  and comparison footer. An audiobook's iTunes listing, used only for its
  cover, reads "Cover found".
- A value read from your own file quotes its words when they say more:
  `Opening pages: “ISBN 0306406152 (ebook)”`.
- History lists your choices and automatic outcomes for the case with their
  times, and a value only where the record links it exactly. An answer kept
  from an earlier read names that read's day and adds no Activity row. A
  cover choice shows the cover chosen or kept. When the reviewer was
  unavailable, the automatic checks describe only what they checked.

If more evidence fails to load, the pages already shown stay in place.
Try again requests the missing page. History also offers its own retry.

Back to work returns to that work and field in Library. There, History is under
More; Activity holds it across works.

Media health covers audiobook audio, such as an unexpected container or format,
encryption, a running time missing or shorter than the edition, or chapters cut
differently. It blocks no choice, offers no action
([ADR-0074](../architecture/decisions/0074-headers-only-media-health-facts.md))
and appears only with something to report: in Recorded evidence, a case's
Evidence, and beside a Library row whose latest preparation stopped, including
Could not finish rows. [File health](file-health.md) lists every work that has
any. The first two say why a metadata file was not fully used.

## Policy

Policy rules are in the [automation policy](automation-policy.md). Each field
leads with its setting: Automatic, Ask me, Ignore or Not supported. Limits
appear beside each option and in activation review.

The [active policy summary](automation-policy.md#modes-and-suspensions) separates
automatic changes from your choices and write permission. See changes shows
current/new values; returning from Preview requires review.

Use the section picker on a phone. Discard changes asks for confirmation.
Returning to a draft requires a fresh preview before activation. If the active
policy changed elsewhere, its settings replace edits to the same fields.

A preview runs the draft on recorded evidence and changes nothing. Under each
library and field are the works the draft changes, grouped as Filled, Changed,
Left to you or No change. Each sets the current value beside both policies'
results. Results that read the same under both policies are listed apart,
uncounted. "Not previewed" holds what the preview could not reach, each with its
reason. An edited draft is named "Custom policy". Activation names the libraries
that keep write permission, or says none has it and activating gives none.
Retry failed works shows only while some remain.

## Activity

Activity is always in the masthead, with no badge. It opens Events beside
Write permissions and Progress. Switching keeps
the event filters. Each view keeps write status, urgent conditions and Write
controls, which hold pause and revocation. Progress holds preparation, upgrades,
library counts and recovery. View stopped changes clears filters and shows
changes waiting for you from the last 90 days; older ones can still count.
Clear filter returns to all events. Waiting changes never read as no action
needed. An upgrade's notice in Progress and in
Attention says what it kept, asked again and set aside, and names any field
the new version also writes, until dismissed. Questions the monthly limit
holds offer Ask until the limit.

### Write permission

Review write permissions opens from Activity or Library and grants nothing.
Mechanical Librarian checks its database’s consistency (the backup check) and
shows prepared work,
the fields each library can write and the [write plan](write-plan.md). You can
confirm only once that check passes and you include at least one library. The
page checks again by itself when a save interrupts the check, and when a library
gets its first prepared change.

The libraries you include stay included through Activity view switches, page
updates and repeat checks.
A change to the libraries, their fields' write support or permission, or the
active policy clears your choice and says why. Cancel, a successful confirmation or leaving Activity clears it too.
Confirming grants only the libraries you included. If the libraries, their
fields, the policy or the backup check changed since, it grants nothing and
says so. Permission belongs to the Audiobookshelf library ID it was given for.
A different ID in Settings lapses it until you give permission again, and a
new server address for the same ID keeps it. Library and Activity state a
lapse ([ADR-0039](../architecture/decisions/0039-continuous-guarded-application.md)).

Waiting for permission leaves out an automatic field choice decided under
rules that a newer version of Mechanical Librarian has since changed.
Permission never writes one. The permission offer and review leave them out
of their prepared counts too. Activity counts them per library beside Waiting
for permission, as Not written because the rules changed, and Events still
shows each one. An automatic description chosen under description settings
that have since changed is different: it still counts as waiting for
permission.

### Events

Events shows one row per change: the work or setting, the field, the exact
before and after, who chose it, and whether Audiobookshelf confirmed it.
Categories are your choice, automatic choice, policy change, and hold or retry.
Values come from the record made then. A write that stopped trying offers
Try again in Details. Details on an answer asked again say why. A record that was no
change, such as a paused preparation, says what happened. Automatic checks
with nothing to write gather into one row, "Checked N fields, no changes".
Each Details control names its row's
field, work, result and time. Search, filters, a 7, 30 or 90-day range and 25,
50 or 100-row pages run on the server. An unknown filter shows every event and
says so.

## Settings

[Editing settings](settings.md) covers the section picker, pending changes,
save and recovery, provider keys, library assignments and browser preferences.
If the initial read fails, Settings explains what happened and offers the
relevant next step.

## Words and values

`DESIGN.md` states the voice. Mechanical Librarian refuses an unknown code,
never sentence-casing it, though an unknown cover note reads "Another cover
rule applies" and an unknown Activity state "Recorded". Acronyms stay
capitalised, languages read by name with their tag ("English (en)"), and sizes
use MB; Settings adds KB below 1 MB and GB from 1,024 MB. Times within the past
hour are relative, others today show the clock time, and other days add the
date. A time still ahead is never relative.

A title, author or offered value takes the direction of its own text, so a
Hebrew or Arabic one keeps its punctuation and numbers on the correct side.
Search boxes, Find this book and the box for your own value take the direction
of what is typed.

## Responsive and accessible behaviour

- Above 1024 pixels Attention stays beside the work in the work-list position.
  At compact widths, queue and work are separate steps. Back to Attention keeps
  the filters and undecided questions. Tab follows the page without a drawer
  trap; Escape in the queue returns to All works, or first clears a typed
  search. The review keys move between questions while Attention is open and
  between fields in the full work.
  Choosing a work brings its return control just below the masthead.
- No page scrolls sideways at 1440, 884, 390 or 320 pixels in either theme. At
  200% text, Library, Policy, Activity and Settings keep every control
  reachable inside its container at every width, and Activity rows fold into
  cards. A word breaks inside itself only when wider than its line, and data
  tokens can break anywhere.
- Focus never falls to the page. A running command keeps focus, marked
  `aria-disabled`, then moves to its outcome. A failure message sits under its
  control. A failed retry or an unreadable detail focuses Try again, or Reload
  when the tab is on an earlier build. A retry that succeeds focuses what it
  loaded. Opening Attention focuses its heading, and closing it returns focus
  to the toggle. Tab closes a dropdown onto its trigger.
- Every page uses native controls, one heading outline, visible focus and
  polite status announcements. Colour is never the only sign of status.
- Text meets 4.5:1, and boundaries and focus rings 3:1, in both themes. No
  text is smaller than `0.75rem`. Primary targets, lenses, disclosure
  summaries and action links are at least 44 pixels at every width.
- Reduced motion keeps every status and focus change without the movement.

## Performance and privacy

- No page embeds the whole library. Collections come in pages, and detail,
  evidence and covers load on demand.
- Signed-in responses are private, and shared caches never store them.
- A strict content-security policy and React's text rendering stop metadata,
  source content and URLs from becoming markup; descriptions keep bold,
  italics, strikethrough, paragraphs and lists, shown and written.
- Review endpoints never expose raw source responses or copyrighted
  content; Duplicates shows each copy's path.
