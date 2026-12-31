# Editing settings

Settings has seven sections. Audiobookshelf, Libraries, Metadata sources,
Reviewer, Background work, Access and diagnostics, and Appearance each have
a `?group=` URL. A message naming a section links there. An index sits beside
the page above 760 pixels. On phones, choose a section from the picker.

## Saving and discarding

The page keeps a single draft in the current tab as you browse. Only sections
with edits show a count, including indirect changes. Reloading, closing the
tab or signing out ends the draft. Keys and passwords stay out of it.
Leaving with unsaved changes to a connection or source key asks you to
confirm that you want to discard those changes.
Leaving during a key save asks for confirmation. The save continues, and
its result appears when you return. If the save was refused, make your key
changes again before saving.

The tray lists before and after values and offers Discard all and Save
settings. A tray taller than a third of the window scrolls with the page.
Save settings checks every value and goes to the first one that needs
fixing. An Audiobookshelf endpoint must include `http://` or `https://` and
a host. A successful save shows “Settings saved and in use.” If another tab
changed settings, newer values replace edits to the same fields. The tray
counts the conflicts. A refused save keeps your other edits. If no answer
comes back, load the saved settings before saving again.

During a save, key controls wait for the answer. Other edits stay in your
draft for the next save, even if you leave Settings and return meanwhile.

In a file-managed deployment the page names `/data/config.json` and offers
no edits ([configuration](../reference/configuration.md),
[ADR-0058](../architecture/decisions/0058-settings-authority-and-first-boot.md)).

## Sources and libraries

Keys show as `Configured · ····xxxx` or `Not configured`. A key under eight
characters shows none of them. Turning a source off keeps its key and
removes its covers and library assignments. Adding or enabling a source
turns on covers and selects every library it serves. Change those selections
under the source or under Libraries. Saving scans each library that gained a
source once, or waits for preparation to resume if paused. The save tray counts
those libraries once across all added sources, from either editor, and Review
changes names each one. Removing an
assignment does not add a scan to that summary. Known cover-review use appears
there without estimating a total.

The compact source status separates waits needing you from automatic retries.
Metadata sources puts each wait's library, reason and next step beside its
saved account when the assignment identifies one account. An ambiguous or
unknown account stays separate. Recovery links select a record only when it
is identifiable. Saving a key does not retry waiting lookups; Retry now acts
on waiting lookups in every library without saving the draft.

Each library lists its languages by name, the first marked Preferred, with
buttons to move, remove or add one, up to eight.

## Reviewer

Reviewer key checks and tests apply at once, outside Save settings. Each
service holds one key. Remove names the tasks it turns off. For each task,
choose Off, a lab family with its prices, or an OpenRouter model. A task
under a monthly limit shows its estimate
([ADR-0120](../architecture/decisions/0120-limit-what-the-reviewer-spends.md)).
Replacing a key keeps every choice
([ADR-0062](../architecture/decisions/0062-owner-managed-reviewer-access.md)).
A service paused for credit offers Check again.

## Access and appearance

Sign out other browsers and, in store mode, changing the owner password
sign out every other browser at once
([deployment](../operations/deployment.md#owner-sessions)). Delete restore
point appears only while one is kept. The foot names the running build,
licence and source.

In Appearance, Follow system, Light or Dark applies at once and stays
in this browser, including in a file-managed deployment.
