---
name: Mechanical Librarian
description: A calm editorial workspace for evidence-first library curation.
colors:
  reading-room-paper: "#f4f2ec"
  porcelain-sheet: "#fbfaf6"
  bright-sheet: "#ffffff"
  inkwell: "#17201e"
  quiet-ink: "#56615e"
  archive-teal: "#1b6558"
  archive-teal-deep: "#0f4c42"
  archive-teal-wash: "#dcebe6"
  catalogue-line: "#d9d7cf"
  catalogue-line-strong: "#b9beb9"
  margin-ochre: "#8a5a16"
  margin-ochre-wash: "#f4e7cf"
  correction-red: "#8c3434"
  focus-blue: "#146fba"
  after-hours-paper: "#0f1512"
  deep-stacks: "#151d19"
  raised-night-sheet: "#1b2520"
  night-ink: "#edf2ee"
  night-quiet-ink: "#a9b6b0"
  lamplight-teal: "#61b29f"
  lamplight-teal-bright: "#8ed2c1"
  lamplight-teal-wash: "#203b34"
  night-line: "#2d3933"
  night-line-strong: "#4a5a52"
  gilded-note: "#efbd70"
  gilded-note-wash: "#3b2d1b"
  night-correction-red: "#f39b9b"
  night-focus-blue: "#78bdf2"
typography:
  display:
    fontFamily: "Georgia, Times New Roman, serif"
    fontSize: "clamp(1.65rem, 3vw, 2.5rem)"
    fontWeight: 700
    lineHeight: 1.12
    letterSpacing: "-0.025em"
  headline:
    fontFamily: "Georgia, Times New Roman, serif"
    fontSize: "1.45rem"
    fontWeight: 700
    lineHeight: 1.2
  title:
    fontFamily: "Georgia, Times New Roman, serif"
    fontSize: "0.95rem"
    fontWeight: 700
    lineHeight: 1.3
  body:
    fontFamily: "Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif"
    fontSize: "0.78rem"
    fontWeight: 400
    lineHeight: 1.55
  label:
    fontFamily: "Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif"
    fontSize: "0.75rem"
    fontWeight: 800
    lineHeight: 1.2
    letterSpacing: "0.08em"
rounded:
  field: "0.45rem"
  control: "0.5rem"
  row: "0.65rem"
  choice: "0.7rem"
  panel: "0.75rem"
  surface: "1rem"
  pill: "999px"
spacing:
  tight: "0.25rem"
  xs: "0.35rem"
  sm: "0.5rem"
  md: "0.75rem"
  lg: "1rem"
  xl: "1.25rem"
  page: "2.6rem"
components:
  button-default:
    backgroundColor: "{colors.porcelain-sheet}"
    textColor: "{colors.inkwell}"
    rounded: "{rounded.control}"
    padding: "0.6rem 0.85rem"
    height: "2.75rem"
  button-primary:
    backgroundColor: "{colors.archive-teal-deep}"
    textColor: "{colors.porcelain-sheet}"
    rounded: "{rounded.control}"
    padding: "0.6rem 0.85rem"
    height: "2.75rem"
  button-danger:
    backgroundColor: "transparent"
    textColor: "{colors.correction-red}"
    rounded: "{rounded.control}"
    padding: "0.6rem 0.85rem"
    height: "2.75rem"
  status-pill:
    backgroundColor: "{colors.catalogue-line}"
    textColor: "{colors.quiet-ink}"
    rounded: "{rounded.pill}"
    padding: "0.18rem 0.45rem"
  navigation-active:
    backgroundColor: "{colors.archive-teal-wash}"
    textColor: "{colors.archive-teal-deep}"
    rounded: "{rounded.pill}"
    padding: "0.65rem 0.8rem"
    height: "2.75rem"
  input:
    backgroundColor: "{colors.bright-sheet}"
    textColor: "{colors.inkwell}"
    rounded: "{rounded.field}"
    padding: "0.7rem"
    height: "2.75rem"
  card:
    backgroundColor: "{colors.porcelain-sheet}"
    textColor: "{colors.inkwell}"
    rounded: "{rounded.panel}"
    padding: "1rem"
---

# Design System: Mechanical Librarian

## Overview

**Creative North Star: "The Conservator's Reading Room"**

Mechanical Librarian feels like a carefully kept private reading room where
every book, note, and decision has a precise place. The interface is calm,
exact, editorial, and quietly domestic: warm paper planes, green-black ink,
restrained archive teal, and serif bibliographic emphasis make operational work
feel considered without disguising its technical authority.

The system remains dense enough for serious review, but hierarchy comes from
typography, spacing, borders, and tonal layers rather than dashboard spectacle.
Glossy SaaS chrome, playful consumer-library styling, decorative gradients, and
attention-seeking motion are anti-references.

**Key Characteristics:**

- Warm paper surfaces with a semantic, fully paired dark theme.
- Editorial serif emphasis inside a compact sans-serif operating system.
- Thin catalogue-like rules, restrained controls, and rounded reading surfaces.
- Archive teal for current selection and affirmative action; ochre and red for
  exceptional states.
- Responsive task continuity from wide workspaces to a 320px minimum viewport.

## Colors

The palette treats color as notation on paper: teal marks the current or
affirmative path, ochre annotates consequential attention, and red is reserved
for refusal, failure, or revocation.

### Primary

- **Archive Teal** (`#1b6558`): the light-theme accent for selected borders and
  active state emphasis.
- **Deep Archive Teal** (`#0f4c42`): readable active text, links, and primary
  action fills.
- **Archive Teal Wash** (`#dcebe6`): selected navigation, active rows, and calm
  success or decision backgrounds.
- **Lamplight Teal** (`#61b29f`), **Bright Lamplight Teal** (`#8ed2c1`), and
  **Lamplight Teal Wash** (`#203b34`): dark-theme equivalents that retain the
  same semantic hierarchy.

### Secondary

- **Margin Ochre** (`#8a5a16`) and **Margin Ochre Wash** (`#f4e7cf`): notices,
  review totals, recovery, and caution in the light theme.
- **Gilded Note** (`#efbd70`) and **Gilded Note Wash** (`#3b2d1b`): the paired
  dark-theme notice colors.

### Tertiary

- **Correction Red** (`#8c3434`) and **Night Correction Red** (`#f39b9b`):
  errors, destructive or revocation actions, and blocked status.
- **Focus Blue** (`#146fba`) and **Night Focus Blue** (`#78bdf2`): keyboard
  focus only; this blue is an accessibility signal, not a decorative accent.
- **Correction Wash** (`--danger-soft`): derived, not a new hue. It is 10%
  Correction Red over Porcelain Sheet or Deep Stacks, so each theme resolves its
  own pair, and it backs danger status pills, stopped preparation rows, clear
  confirmations, and read failures.

### Neutral

- **Reading Room Paper** (`#f4f2ec`): the light page canvas.
- **Porcelain Sheet** (`#fbfaf6`) and **Bright Sheet** (`#ffffff`): nested
  light-theme surfaces and stronger fields.
- **Inkwell** (`#17201e`) and **Quiet Ink** (`#56615e`): primary and supporting
  light-theme text.
- **Catalogue Line** (`#d9d7cf`) and **Strong Catalogue Line** (`#b9beb9`):
  dividers and container edges. Neither is a field boundary: against the
  surfaces fields sit on they fall short of 3:1.
- **Field Line** (`--field-line`): derived, not a new hue. It is 64% Strong
  Catalogue Line toward Inkwell (`#7f8581`), or Strong Night Line toward Night
  Ink (`#85918a`), and holds 3:1 on every surface. It is the border of every
  text field, search box, and select, on sign-in and setup as in the workspace.
  A field's hint text is Quiet Ink or Night Quiet Ink at full strength, never
  the browser's own grey.
- **After-Hours Paper** (`#0f1512`), **Deep Stacks** (`#151d19`), and **Raised
  Night Sheet** (`#1b2520`): dark-theme canvas and surface sequence.
- **Night Ink** (`#edf2ee`) and **Night Quiet Ink** (`#a9b6b0`): dark-theme text.
- **Night Line** (`#2d3933`) and **Strong Night Line** (`#4a5a52`): dark-theme
  structural boundaries.

### Named Rules

**The Marginalia Rule.** Color annotates state; it does not decorate empty
space. Archive teal identifies the current or affirmative path, ochre calls for
care, and red is reserved for failure or destructive consequence.

**The Semantic Pairing Rule.** Light and dark themes preserve role and hierarchy,
not literal brightness relationships. Never substitute an unpaired hue when
switching themes.

## Typography

**Display Font:** Georgia (with Times New Roman and serif fallbacks)

**Body Font:** Inter (with system sans-serif fallbacks). The review workspace
self-hosts Inter's variable latin and latin-ext faces (SIL Open Font License),
swapped in when loaded; sign-in and setup load the same faces from the
workspace build and keep the fallback stack only when no build is installed.

**Character:** Georgia gives titles, work identity, values, and metrics the
cadence of a catalogue or reference edition. Inter carries navigation, labels,
controls, diagnostics, and operational copy with compact precision.

### Hierarchy

- **Display** (700, `clamp(1.65rem, 3vw, 2.5rem)`, 1.12): page identity, with
  `-0.025em` tracking so large headings remain composed.
- **Headline** (700, approximately `1.25rem`–`1.45rem`, 1.2): section and work
  headings that need bibliographic emphasis. A section heading—a region the
  owner moves between, such as Works, the ledger or a work's title in Covers—is
  serif at `1.45rem`, `1.25rem` at 760px and below.
- **Sub-section heading** (Inter 700, `0.875rem`, 1.3, ink): a block inside a
  section, such as Other source values or Switch suggested.
- **Title** (700, approximately `0.9rem`–`1.05rem`): work titles, field values,
  and compact editorial emphasis.
- **Body** (400, commonly `0.75rem`–`0.82rem`, 1.45–1.55): bounded operational
  explanation; introductory copy stays near 68–72 characters per line.
- **Label** (750–800, `0.75rem`, up to `0.08em`, uppercase when used as an
  eyebrow): state, category, and compact navigation language. The uppercase
  group label heads a run of list rows.

Every screen uses these steps the same way, whatever element carries them, and
a heading that wraps balances its words between its lines. Library, Policy and
Activity open with their Display title above a 2px ink rule `1.25rem` below
it. The Library toolbar leaves `.6rem` on phones. The view switch sits by
Library's title; at 760px and below one labelled native view picker replaces
the six segments for every Library view. A heading
never repeats the one directly above it: where a tab already names the view,
its heading is kept for screen readers only.

### Named Rules

**The Catalogue Voice Rule.** Use serif type for bibliographic identity,
decision values, and measured emphasis. Use sans-serif type for everything the
owner must operate, scan, or verify.

**The Whole Word Rule.** Words break only where they must: a word wraps to the
next line whole, and breaks inside itself only when it is wider than the whole
line it sits on. Interface labels are never squeezed into a column narrower
than their words. Data tokens—identifiers, paths, addresses, unbroken titles—
may break anywhere.

**The Type Floor Rule.** No text is set below `0.75rem` (12px at the default
size), including labels, counts, marks, and compact layouts; density comes from
weight, spacing, and line length, never smaller type. Sizes are in `rem` so they
follow the owner's text size; only the fixed-size masthead mark caps its
initials at 14px.

## Layout

The application is a bounded editorial workspace rather than an edge-to-edge
dashboard. Main content is capped at `98rem` and padded with
`clamp(1rem, 3vw, 2.6rem)`. A 62px masthead holds identity, four permanent
destinations—Library, Policy, Activity, and Settings—a status slot, and the
theme and sign-out icons. The status slot sits between the destinations and
the actions. It holds the live-update status (shown only while it reconnects)
and the background-work status icon, so whatever it says moves nothing else:
squeezed, the reconnect line wraps within the row rather than clip. The status
icon is a ring that turns and fills while libraries are prepared, with one
centre mark for the first thing that is true: stopped (a red disc), a source
needs you (a red disc with "!"), needs attention (an amber disc with "!"),
paused, lookups waiting (a small amber dot), or idle (a tick). Its spoken name
and tooltip say the same in words. Each masthead icon is a 44px target with a
tooltip on hover and keyboard focus. The masthead is sticky only
while it takes at most a sixth of the viewport; taller—a
phone, a short window, enlarged text—it scrolls away with the page, so it
never covers what the owner reads or focuses, and sticky regions then sit at
the top of the window. Below 1200px of shell width the product name recedes
and the mark remains, and the masthead keeps one row above 760px. Attention
stays contextual to Library instead of competing as a permanent destination.

Duplicates shows incomplete coverage beside the counts. When leaving would
clear selections or Keep choices, the owner can stay or confirm leaving.

Wide task surfaces use asymmetric grids. Library pairs a sticky work index with
a flexible preview: from 1200px the index is up to 300px wide, or `10.5rem`
where enlarged text makes that larger; from 1025px to 1199px it takes about a
third of the workspace. Policy pairs a 230–270px chapter index with notebook
pages, 220px from 761px to 1024px. Activity opens Events, with Write permissions and Progress in the same segmented
control as Library uses. Only the selected view’s body is mounted; compact write
status and urgent controls remain available. The common rhythm is
compact—`0.25rem`, `0.35rem`, `0.5rem`, `0.75rem`, `1rem`, and `1.25rem`—with
larger space reserved for page framing rather than individual controls.

Width breakpoints follow one ladder: 1200px, 1024px, 760px, and 390px, with a
320px floor. Every width query uses one of those steps, written as
`max-width: 1199px` below 1200 and as `min-width` 1025px, 761px, or 391px for the
range above a step. Below 1200px, detail facts move below the field heading
and Activity ledger columns tighten. At 1024px, workspace columns tighten, selected Library work
replaces the index with an explicit back control, cover comparisons fold into
one scrollable row, and a field's two choice sides stack as two boxes. At 760px, grids become
single-column, sticky side regions become inline or compact pickers, the
masthead becomes two rows—identity, status and actions, then the four
destinations in equal columns, the status keeping its place between the mark
and the icons so a reconnect line arriving moves nothing; below a 19rem shell
the status takes a row of its own, held open whether or not anything is in
it—page padding becomes `1rem 1rem 4rem`, a 16px margin on both sides
that 390px keeps (enlarged text keeps its `.75rem` there), and Library's
workspace drops its card frame so the work sits on the page. Works keeps its
search and a compact labelled filter picker together above the book rows, with
routine write status and Attention in the compact toolbar. The selected work uses a
48px cover beside its title, retains field statuses and stacked choices, and
returns directly to the same filtered list and position. File health
uses a labelled finding picker above the list at 760px and below. Focused
refinements at 390px preserve controls and ledger reading order. Nothing
assumes a viewport wider than 320px.

The masthead's arrangements follow the shell's width in rem at the same
steps, through container queries rather than width media queries, so enlarged
text takes the compact arrangements a narrower window would. The shell is the
window less a classic scrollbar's gutter, which is reserved even on a short
page, so a page becoming scrollable never moves the masthead. With such a
scrollbar the masthead therefore steps about 15px wider than the page's width
breakpoints; that offset is an accepted difference. The same holds
for surfaces measured by their own width: the Activity ledger folds its rows
into cards when it is narrower than 47.5rem, Policy's finish tray stacks inside
a narrow editor, and a Settings field's label and control stack inside a narrow
sheet. With text at 200%, every route keeps its controls on screen at each
ladder width.

## Elevation & Depth

The system is flat by default. Depth comes first from paper-toned surface
changes and one-pixel rules. Ambient shadow is reserved for genuinely floating
or consequential layers: the preparation popover, dropdown and More menus, the
notice under a work action, the Settings saved notice,
sticky Policy and Settings finish trays, the Policy notebook above 760px,
dialogs and the focused skip link.
Translucent sticky surfaces use a restrained 12px backdrop blur.

### Shadow Vocabulary

- **Reading-Room Lift** (`0 16px 46px rgb(30 40 37 / 0.08)`): light-theme
  floating surfaces and consequential overlays.
- **After-Hours Lift** (`0 18px 52px rgb(0 0 0 / 0.28)`): dark-theme equivalent.

### Named Rules

**The Borders-Before-Shadows Rule.** Establish grouping with tone and a
one-pixel border. Add shadow only when a surface actually floats, overlaps, or
must remain consequential while content moves beneath it.

## Shapes

Shapes are softly editorial rather than bubbly. Fields and ordinary buttons use
approximately `0.45rem`–`0.5rem` corners; rows and direct choices use
`0.65rem`–`0.7rem`; panels use `0.75rem`; major Library and Policy surfaces use
`1rem`. Pills (`999px`) are reserved for navigation, lenses, compact state
chips, and count summaries—not general containers.

Library's signature book mark uses an asymmetric `2px 5px 5px 2px` silhouette
so a synthetic initial block reads as a book spine without requiring cover
imagery.
Its initials are the first letter of each of the first two words that have one,
so punctuation never stands for a word.
In the dark theme every mark (masthead, Library, and Policy) shares one spine,
`#315c52`, so its paper-colored initial keeps 4.5:1.
A dashed frame marks the current cover; left rules mark notices,
status, recovery, and current ledger events.

## Components

Components feel restrained and tactile: clear enough to operate quickly,
substantial enough to trust, and never ornamental for their own sake.

### Buttons

One `Button` carries three variants: primary, secondary, and danger. It sets no
default type, so every call site states its own.

- **Shape:** compact rounded rectangle (`0.5rem`) with `0.6rem 0.85rem` default
  padding. A button that sets no size of its own uses `0.875rem` (14px) text;
  the Activity pager's buttons take the pager's smaller text so its five
  controls fit one row. Primary task and touch targets are at least
  `2.75rem`/44px; dense desktop inspection and pagination controls may use
  40px before returning to 44px at compact widths. Disclosure summaries and
  owner-authority controls take no dense exception: they are 44px at every
  width.
- **Primary link:** a link styled as the primary action takes the primary
  button's type, weight, and 44px target, without an underline, so the two
  read as one control.
- **Primary:** Deep Archive Teal fill with a paper-colored label; use for the
  next authoritative action, not every available action.
- **Hover / Focus:** hover shifts borders or surfaces toward Archive Teal and
  its wash. The default keyboard focus treatment is a three-pixel Focus Blue
  outline, unmixed so it holds 3:1 on every surface, with a three-pixel
  offset. Compact native fields may use the implemented two-pixel Archive Teal
  outline where their local component contract requires it.
- **Secondary / Ghost:** paper-toned or transparent surfaces with catalogue
  borders; secondary is the plain button.
- **Danger:** transparent with Correction Red text and border until explicitly
  invoked.
- **Disabled:** every variant keeps its structure at 55% strength (a field's
  own value controls at 70%) with a not-allowed cursor. A command marked `aria-disabled` while it runs looks the
  same but keeps keyboard focus, so focus never falls to the page. It mixes
  its own text, fill and border toward the surface instead of using opacity,
  so its focus outline stays unmixed. Rows and pagers kept on screen while a
  read is pending are `aria-disabled` inside busy content and stay at full
  opacity, because the busy mark, not dimming, says the list is updating.

### Chips and Status Pills

- **Style:** fully rounded, compact, and text-led. Lenses have a catalogue-line
  border.
- **Status pills:** one `StatusPill` describes compact state in four tones:
  neutral (Quiet Ink on a softly mixed line background), notice (Margin Ochre
  on its wash), accent (Deep Archive Teal on Archive Teal Wash), and danger
  (Correction Red on Correction Wash). The words carry the state; the tone only
  reinforces it. Counts are not status and keep their own badges.
- **State:** selected chips use Archive Teal borders, Deep Archive Teal text,
  and Archive Teal Wash. Chips filter or describe state; they do not become
  miniature cards.

### Cards / Containers

- **Corner Style:** `0.75rem` for ordinary panels and `1rem` for major reading
  surfaces.
- **Background:** Porcelain Sheet on Reading Room Paper; Bright Sheet marks
  stronger nested fields. Dark mode uses Deep Stacks and Raised Night Sheet.
- **Shadow Strategy:** flat unless the surface overlaps or floats.
- **Border:** one-pixel Catalogue Line, strengthened only for fields, choices,
  or consequential surfaces.
- **Internal Padding:** usually `1rem`, rising to responsive
  `clamp(1rem, 3vw, 2rem)` for ledger-scale regions.

### Inputs / Fields

- **Style:** Bright Sheet, Field Line, `0.45rem` corners, and a minimum 44px
  control height where explicitly sized. Text fields keep `1rem` (16px) text so
  phones do not zoom into them.
- **Focus:** the global Focus Blue outline remains visible outside the field;
  focus is never communicated by color fill alone.
- **Error / Disabled:** error text and boundaries use Correction Red. Disabled
  controls retain structure at 55% opacity and use a not-allowed cursor.

### Navigation

The masthead uses quiet, bold sans-serif labels in 44px pill targets. The
active destination alone receives the Archive Teal Wash and is marked as the
current page; Library stays current while a review or the Attention queue is
open, since both belong to it. At compact widths, the product name and
secondary shell labels recede while Library, Policy, Activity, and Settings
remain visible as four equal targets, never scrolled out of view. Attention is
opened from Library in place of the work list and stays beside the selected
work on desktop. Search stays visible; Filters opens the library, field and
reason selectors together and shows the active count. Clear filters remains
available while the selectors are closed. Counts name matching questions and distinct works, saying “loaded” until every page
has been read. All works restores the full list. At compact widths the queue
and work are separate steps, with Back to Attention preserving the scope.
Previous question, Next question and Skip for now leave undecided fields in
the queue. A confirmed answer advances within the scope. The full field ribbon
stays available, with the current value on the left and alternatives stacked
on the right at desktop widths. Its field rows share one edge; the open one
adds an accent edge and fills its work's number. The theme switch shows a moon in the light theme
and a sun in the dark one, and Sign out shows a door; neither shows a word.

A page still loading says so as a small sans-serif line beside a dot that
pulses when motion is welcome, not as a display headline the page's own then
replaces. The Settings saved notice floats at the bottom of the window, above
any finish tray, so its arrival moves nothing the owner is reading.

### Work Row and Book Mark

Library rows combine an asymmetric initialled book mark, a serif work title,
quiet bibliographic metadata, compact status, and an optional preview action.
Hover uses a subtle page/surface mix; selection adds an Archive Teal boundary
and wash. The mark is identity support, never a fake cover. When a work's report
retains the cover its library holds, that real cover takes the mark's place in
the row and the open work's header, contained whole. In the header it is at
most 60 by 90px; at 760px and below it is up to 84px wide and 132px tall, with
Needs you and Automatic under the title beside it. From 761px, where the shell is 50rem or wider, the work actions (Evidence, Find this book, More) sit under the counts at the header's right in a column of at least 15rem that takes only room the title does not need, Evidence under Needs you and Find this book or its pill under Automatic, where a long link pill wraps inside itself, so they push no field down; narrower, they keep their own line below. In a row it fits the spine's own column, at most 48 by 72px (42
by 63px at 760px and below), centred as the spine is, so every title starts at
the same edge and the cover never sets the row's height. Every other work keeps
its spine, and a cover that fails to load falls back to it.

### Direct Value Choice

A field's question holds its choices in one panel with two sides. "Keep current
value" heads the current value on a lightly tinted side; "Choose a new value"
heads the proposed values, set as rows divided by a line. Above 1024px the
panel is one Strong Catalogue Line frame with 12px corners and the two headings
sit above it, one over each side; at 1024px and below the sides stack as two
boxes, each under its heading. The current value starts level with the first
proposed value, values are serif and left-aligned, and a choice is as tall as
its words. Each choice's foot holds Evidence on the left, a small underlined
link with a 44px target, and the value's pin on the right: an icon button with
a 44px target, an outline when off and filled when pinned, with the word
"Pinned" on the choice. A row of the closed `No change:` panel carries the
same pin beside the field's name, and says "Pinned" when it is on. A field's
choices are one radio group: each states its state with a 20px ring in the
field-line colour, set in a gutter and centred on the value's first line, which hover previews with a dot. The recorded choice fills
the ring, takes the Archive Teal Wash with a 2px inner accent edge, and says
"Your choice" or "Chosen automatically" in words; a recommendation is stated in its label, not by a wash.
A click anywhere on a choice chooses it, a long description's text included, except on its other
controls and its open evidence. Dragging over the text only selects it.
Keyboard focus is a 3px focus-colour outline drawn just inside the whole choice, and inside each field tab, so no edge cuts it off. Automatic,
resolved, or stale fields must not present a false choice. A choice that is refused or not confirmed is
said in Correction Red right under the choices, in Works and in Covers, with its Try the same choice again or Reload this
work, and the page scrolls just far enough to show it. Field tabs name their status in words (Needs you,
Decided, Pinned, Automatic, Optional, No change; while a work waits on its book link, Finding options,
Paused or No options yet), never by a glyph. A notice about the whole work, such as a
provider comparison or a Book matching check, sits above the field tabs, 14px from
what precedes it and from the tabs, so the selected tab stays on its own content.

### Cover Choice

Cover candidates join the same radio model and record in one tap: a card that
says "Match not confirmed" or "Same title and author" is itself the explicit
choice, with no confirming dialog. Each card states its pixel size and every source that offered the image
on their own lines, then its rationale; one image offered by several sources is
one card naming them all, and the merged count is said apart from unavailable
candidates. Each card is one frame around the cover and its Evidence link, and
the frame carries hover, recommended and chosen states. Above 1024px the
current cover takes the first of four equal columns, the same size as the other
covers and level with them. In Covers' picks the cards are shuffled for each
work in one grid, the current cover is marked rather than first, and no
recommendation is shown; above 1024px up to four cards of at most 15rem share
a row, so each card's choice line is in the first screen. Off-screen cover images load lazily.

### Cover Observation Evidence

Whole-cover choice remains primary. Each candidate places one compact visual-
check block after its decision button, so the block cannot become or intercept
the choice control. High-signal defects are always first: a complete all-clear,
an explicit issue count with plain-language flags, an uncertainty state, or an
unavailable-evidence state. Unavailable reviewer evidence never uses the all-
clear treatment.

The exact defect checks and the quieter style/advisory observations live in one
native disclosure below that summary, with defects before preferences in
document order. Existing source evidence stays a separate reachable disclosure;
reviewer observations do not replace deterministic match evidence or source
provenance. At compact widths both disclosures keep 44px targets and travel with
their cover in the same horizontal comparison track. Color reinforces the
written state but never carries it alone.

### Drafts

An unsaved change marks the destination and field with a small notice-colour
dot and an accessible description. The work row and editor name the draft
in words. The marker takes no space from navigation and clears on discard
or confirmation. A draft belongs to one open tab. Credentials stay in their
own editors.

### Policy Notebook and Activity Ledger

At 760px and below, Policy uses a labelled section picker above the content.
Policy uses a chapter-indexed notebook with restrained form controls and a
sticky impact tray so validation, preview, and activation remain one continuous
decision. The tray sits under the chapters only, so the chapter index keeps the
window's whole height and its last controls are never behind the tray. Activity's
Events view uses a denser ruled ledger, with expanded evidence attached to its
event. At compact widths both surfaces preserve document order rather than
compressing their desktop columns. A Policy field says what Automatic does on
ebooks and on audiobooks ("Not offered." for one that has nothing), unless
neither does, when the setting's "Automatic not offered" says it once; its
disclosures sit side by side as underlined links. Curation's own settings (Current covers, Description advice and Book matching) sit on the same field grid: each row's name is level with its control's first line, controls start at the Setting column, and the section's Save sits under its controls, quiet until something changed. Activity’s Progress counts sit in
two rows of three beside its status (fewer a row when enlarged text leaves no
room), its status pill is level with the title, the ledger heading shares a row
with its date range, and the pager appears only when there is more than one
page.

Settings shares the notebook's controls rather than restyling copies:
segmented Off/On choices, dropdowns, native disclosures, change-count badges
and the inset finish tray are the same components on both pages. Each page
keeps its own draft, validation and save.

Use brief, interruptible motion to show a confirmed action, reveal local detail or
maintain continuity between views. Keep the work identity and controls steady.
Either reduced-motion setting removes movement while preserving the final state
and feedback.

## Voice

Copy is as long as it takes to explain the core idea or use case and no
longer. It is plain: no emphasis, no explanation the reader did not need, no
promotion. The first-run walkthrough explains the product; a screen does not
explain itself through labels. Sub-headings are rare.

**The Walkthrough Rule.** A screen carries short labels and the values the
owner acts on. Explanation lives in the first-run walkthrough and the product
pages, not in a caption under every control. A line that reads the same on
every card, an empty section shown anyway, or a reminder on every field that
writes are protected is removed.

**The One Heading Rule.** One screen, one heading. A sub-heading divides
sections the reader moves between; none sits directly under the heading, and
none stands without sibling sections. Headings and labels are short and in
sentence case.

**The Owner's Words Rule.** Everything the owner reads is in the owner's
words: the value, the source, the book, the cover. No field code, internal
state, raw unit or design-document term reaches a screen. A state is said in
words, once, and in the same words on every page.

**The Plain Sentence Rule.** One idea per sentence, in the active voice with
the real actor. An error names what failed and the one thing to do. No
reassurance the reader did not ask for, no hedging around a fact the product
knows, no lists of three for rhythm, no "not X but Y", no em dashes, no bold
for emphasis, no exclamation marks, and no promotional vocabulary (seamless,
powerful, effortless, unlock, leverage). "Learns" and "taught" are said only
of the parts that are, the taste profile and the reviewer; the rest says what
it did.

The working checklist a change is held to, with the full vocabulary and the
scan to run before review, is the development controls' `product-copy.md`,
linked into a checkout as `.codex/product-copy.md`.

## Do's and Don'ts

### Do:

- **Do** use warm paper, ink, and catalogue lines as the default hierarchy.
- **Do** reserve Archive Teal for current selection, affirmative action, and
  calm recorded state.
- **Do** keep primary task and touch targets at least 44px high. Dense desktop
  inspection controls may use 40px when they return to 44px at compact widths;
  disclosure summaries and authority controls never do. Preserve the default
  three-pixel offset focus outline and documented compact field exceptions.
- **Do** keep task identity and direct values in serif type while operational
  controls and evidence remain sans-serif.
- **Do** collapse wide workspaces into explicit, continuous mobile tasks rather
  than squeezing desktop columns.
- **Do** honor `prefers-reduced-motion`; state changes must remain understandable
  with animation effectively removed.

### Don't:

- **Don't** use color as ambient decoration or introduce an unpaired theme hue.
- **Don't** add shadow to a surface that does not float, overlap, or remain
  consequential while scrolling.
- **Don't** turn every control or container into a pill; pills are reserved for
  navigation, lenses, and compact state.
- **Don't** imitate a glossy analytics dashboard, playful bookshelf app, or
  cover-led streaming catalogue.
- **Don't** fabricate cover art where the interface only has initials or target
  identity.
- **Don't** add attention-seeking motion. Motion is a reducible state
  transition, or an in-progress indicator that stops when the work stops,
  such as the masthead ring while libraries are prepared. Either is still
  when the system or Settings asks for reduced motion.
