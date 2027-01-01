# ADR-0119: One identity for each series, and every series a source gives

- Status: accepted (2026-12-27, the owner's own answer)
- Date: 2026-12-27
- Owners: project maintainers
- Issues: #987 (this record), #988 and #989 (build on it), #2110 (typed entry)
- Amends: [ADR-0085](0085-owner-entered-values-withdrawal-and-reselection.md) (an automatic series value may be emptied again, in one case)
- Supersedes: none
- Superseded by: none

## Context

Sources name one series in several ways, and one book is often in several
series. Today both cost answers.

- On the 2,026-work census library, 242 works (12%) carry two or more different
  series names across sources. 14 groups are only naming variants. The rest are
  a sub-series beside the series around it, translations, or another reading
  order of the same books (#987).
- On a 1,634-work library, one source lists two or more series for 204 works.
  Nothing any source states says which series contains which. Guessing it from
  library subsets or numbers is wrong for a third of the pairs. Taking the first
  listed puts books of one cycle under different series.
- An automatic fill once wrote a provider's grouping of an author's whole
  output ("<Author>verse #4") as the series of a standalone novel.

In the code at 0dca2ab:

- Hardcover's series identifier is read and dropped, and Inventaire's series
  entity is turned into its label. Neither reaches a claim.
- The three fill options of `series` (`primary_narrative`, `source_order`,
  `all_qualified`) each write only the first series of the chosen list.
- `series_name_equivalence_key` ignores a leading "The" and a last "Trilogy" or
  "Series". So "Mistborn" and "The Mistborn Trilogy", a series and one inside
  it, share a key.
- Proposals compare numbers as written, so `1` and `1.0` differ.
- A write may carry 32 series and a report 16.

Audiobookshelf 2.26.0 and 3.0.1 keep the series a book already has first, in
their own order and capitals, and add new ones after them. A new series that
another book in the library already has takes that book's capitals (#2110).

## Decision

1. **Identity.** A series claim keeps the provider's series identifier beside
   its label (Hardcover series id, Wikidata or Inventaire entity). Two claims
   are one series when they share an identifier, or else when their names match
   under the name grammar. The raw label, the matched name, the rule and its
   version stay on the record. Identity holds within one library.
2. **Name grammar.** One closed, versioned vocabulary: a leading article; a
   last "Saga", "Trilogy" or "Series"; case; `-`, `:` and `&`; and a reading
   order in brackets, such as "(Chronological)". Translated names join only
   through a shared identifier. An unknown variant stays a separate series.
3. **The grammar joins sources, never one source's list.** A source that lists
   two series means two, so "Mistborn" and "The Mistborn Trilogy", or a series
   and its "(Chronological)" list, both stay with their own numbers. Where one
   list holds two names the grammar would join, each matches another source
   only by identifier or by its name ignoring case.
4. **Numbers.** Plain numbers are equal by value (`1` and `1.0`). Any other
   text is compared as written. What is written stays as its source gives it.
5. **Every series is kept.** Automatic writes the whole list of the source it
   chose, in that source's order, leaving out only series marked "don't use".
   There is no main, innermost or outermost series. `primary_narrative`,
   `source_order` and `all_qualified` become one choice.
6. **Adding.** Where the field already has series and the chosen list has all
   of them with the same numbers, Automatic may add the rest and keep the
   owner's names and numbers. A list that would rename, renumber or drop one
   asks. This is the existing `add_qualified` choice, for ebooks as well as
   audiobooks. The default still fills only empty fields, and
   `replace_qualified` is unchanged.
7. **Don't use.** After the owner removes a series in the typed list (#2110),
   Library offers "Don't use this series on other books". The mark is an entry
   in the library's policy. The series is then left out of every offer and
   automatic value. Automatic removes it only from values Automatic wrote, never
   from a list the owner entered.
8. **Emptying, one case.** If Automatic filled an empty field with only that
   series, removing it returns the field to empty. That undoes Automatic's own
   write. Nothing else empties a series, and the owner still cannot clear one.
9. **Same series.** When two sources name one series differently, neither
   rule 1 nor rule 2 joins them, and the owner picks one, Library offers to use
   that name on the other books offered both. A name has at most one such entry;
   a newer one replaces it, and entries do not chain.
10. **Policy lists both kinds of entry** under Series, each removable. Adding or
    removing one is a policy change: previewed, re-evaluated and recorded.
11. **Author groupings.** Where a source marks a grouping as a universe or fan
    grouping, that mark is kept and Automatic does not fill from it. Without a
    mark, Automatic asks when the only series offered is an author's name
    followed by "verse" or "universe" and one source alone gives it. No other
    name pattern is used; "don't use" covers the rest.
12. **Writing.** A write is planned in the form Audiobookshelf leaves: the
    book's series first in their own order, new ones after. Read-back matches
    series by name ignoring case, with the exact number, in any order, and the
    audit keeps the spelling read back. The write bound becomes 16.

## Consequences

### Positive

- Naming variants stop asking, and a source's full list survives, which #988
  needs to count a series and #989 to read contained works.
- One removal and one press deal with a grouping the owner never wants.

### Negative

- An owner who chose the first or main series gets every series on new fills.
  The policy preview shows this before it applies.
- More books carry two or three series in Audiobookshelf.

### Neutral or deferred

- Upgrading: reports and proposals are derived, so they regenerate; the policy
  gains a new version with both lists empty. No clean rebuild is planned. If the
  build finds one is needed, it goes back to the owner first.
- Series fills change, so their qualification is run again at the current
  precision bar. An option that misses it stays on Ask me.
- Until this ships, an ebook fill offered several series is not written with
  only the first. The amendment below ends this for an empty ebook field.
- Reordering authors has the same Audiobookshelf limit and is not part of this.

## Alternatives considered

### Keep only the innermost or outermost series

No source states nesting, and inferring it was wrong for 33% of 324 pairs.

### Keep "first series only" as an option

It splits one cycle across series: among empty ebook fields offered several
ordinary series, the first was the narrowest for 45, the umbrella for 22 and a
middle level for 14. "Don't use" gives the owner the same control by name.

### Join names by similarity or a model

It could join two real series, and the owner could not see why. A closed
grammar names the rule it applied.

### Give series their own entity in the store

#988 needs an identifier and a name, not a parent tree that no source states.

## Validation

- Tests: a three-series write with a missing number and a partial read-back; a
  source list whose names the grammar would join; adding for an ebook and an
  audiobook; "don't use" down to one series, to none, and beside an
  owner-entered list; two "same series" entries that disagree.
- A replay of the retained library before and after, over the 242 works, with
  author groupings counted. Only totals are published. Behaviour outside series
  is identical.
- A real write to the pinned Audiobookshelf versions.

## Amendment: the whole list for ebooks first (#3074)

- Status: accepted (2027-01-01, the owner's own answer after the replay)

Decisions 5 and 11, and the read-back of decision 12, are built first for one
case: an ebook with no series. The rest of decision 12 stays in #987: keeping
the spelling read back, and the write bound of 16.

- **What is written.** The three fill options each write the whole list to it,
  in the source's order. They stay three choices for now. An audiobook still
  gets the first series of its list, until the rest of #987.
- **What proves it.** Every record that gives the list is proven to be this
  book, by the strict rule of ADR-0070.
- **What still asks.** Another list holds a series this one lacks, the title or
  another record of the book gives a series another number, or two names in the
  list are one to Audiobookshelf.
- **Author groupings.** Decision 11 asks when the only series offered is an
  author's name with "verse" or "universe" and one source alone gives it. It
  now also asks when such a series stands in a list that one source alone
  gives, and a word of the author's name is enough. A series that holds the
  author's whole name asks as before, however many sources give it (ADR-0070).
- **Other editions.** Beside decision 11's patterns, a list asks when a series
  name says it lists another edition of the books: "dramatised" or "Graphic
  Audio" in it, or a label such as "(Adapted)", "(Full Cast)" or "(Alternate
  Split)". The words are a fixed list. This holds for one series alone too.
- **Several books in one volume.** A list of several that gives the book one
  number asks when its title or subtitle, or that of a record proven to be it,
  says "omnibus", "boxed set", "the first half of", "Books 1 and 2", "two
  novels in one" or "in one volume", or when a description joins several books
  that way in one sentence. It also asks when the book is number 1 of a series
  with its own name, because a volume of several parts is listed the same way.
  That costs some right lists.
- **Reading it back.** Decision 12's match applies to every series write, on
  both media: any order, names ignoring case, exact numbers. A list that comes
  back this way is not read as the owner's change, and the owner's next answer
  may replace it. A write that would change only order or capitals is not
  called written, because Audiobookshelf ignores it.
- **Checking it.** For this rule only, a replay over a full library copy, with
  the values checked and the owner's acceptance, replaces the owner labels of
  ADR-0097's Decision 6 and ADR-0092.
