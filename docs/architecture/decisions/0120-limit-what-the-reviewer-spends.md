# ADR-0120: Limit what the reviewer spends in a month

- Status: accepted (2026-12-27, the owner's own answer); amendment to
  decision 12 accepted 2026-12-28
- Date: 2026-12-27
- Owners: project maintainers
- Issues: #2278
- Amends: ADR-0109 (the family table; what a reply's usage is read for; the
  service pause; when a question left at a daily limit is asked again, while
  a monthly limit is set), ADR-0062 (what an OpenRouter request says about price),
  ADR-0114 (one more condition that is not counted)
- Supersedes: none
- Superseded by: none

## Context

Every reviewer question is paid for on the owner's own key. A first read of
one library of 1,722 works asked about 1,860 questions and cost about $30
with Claude Sonnet. After an upgrade that reused the kept answers, several
hundred cover questions were still new and cost over $20 (#2278). The app
gives no figure before a read, and nothing in it limits the cost.

What limits exist count requests, not money: a daily limit for each task
(ADR-0095, ADR-0109's #2773 amendment). A pause for a service without credit
(#2279) acts only after the service has refused.

What was checked on 2026-12-27:

- Anthropic and OpenAI report the tokens a reply used and never an amount of
  money. OpenRouter reports the amount in every reply.
- The app reads none of this. For the two taste tasks it notes only that a
  usage report was present.
- The prices in Settings are the release's own table (ADR-0109 section 2).
  They matched both labs' price pages on that day. Neither lab returns a
  price through the API the app uses, so an installed release cannot notice a
  price change.
- OpenAI stores part of a prompt for reuse by default on these models and
  charges 1.25 times the input price for the stored part. The table has no
  such price.
- A setting on the owner's account can change the price of a request that
  does not mention it: a faster tier at OpenAI costs twice as much, and
  processing in one region costs a tenth more at both labs.
- The table's image rule is `unknown` for the GPT families. OpenAI's rule for
  the closest documented models allows at most 3,000 tokens an image.
- Neither lab's documentation says what a request that timed out, or that was
  answered with a server error, costs.

The owner chose on 2026-12-27: one amount for each calendar month across
every reviewer task, off until set; ask first when the estimate is more than
what is left, and at the limit stop new questions while books go on being
prepared; cost as the service reports it, else the stated prices, with an
unknown charge at its worst case; the daily limits unchanged underneath.

## Decision

### The limit

1. The owner can set one monthly limit in Settings → Reviewer: whole US
   dollars, 1 to 10,000, or none. None is the default and the state after an
   upgrade. It covers cover review, description advice, taste profile builds
   and suggestions, on every service together. A month is a UTC calendar
   month, as the daily limits use UTC days. It is application state in both
   configuration modes, outside the reviewer access document, so changing it
   ends no pause, makes no answer stale and starts no scan.
2. **Counted before it is sent.** Just before a question is sent, after any
   price lookup, one committed ledger transaction takes its daily count, a
   paused service's check if it is one, and an open charge for its worst-case
   cost, or none of the three. It refuses, and nothing is sent, when the
   month's settled charges, open charges and this worst case together pass
   the limit. If the transaction cannot be recorded, the question is not
   sent. When the limit is already used up, a question is refused before any
   lookup.
   Charges are recorded whether or not a limit is set, so the month's figure
   is right when the owner sets one. With no limit, a model with no usable
   price is still asked, and the month's figure is said to be incomplete.
3. **Settled when it is answered.** The open charge becomes:
   - nothing, when the request was never sent or the service refused it with
     a 4xx status other than 408;
   - the reported cost, when the reply reports one that is well formed;
   - the worst case, in every other case: a timeout after sending, a lost
     connection, a server error, an unreadable reply, missing or malformed
     usage. These are counted and shown apart as charges the service did not
     confirm.
   A charge still open when the server starts was cut off, so it settles at
   its worst case. A charge belongs to the month it was opened in. A reported
   cost above the worst case, up to ten times it, is recorded as reported;
   above that it is no report.
4. **The daily limits stay** as they are. A question refused at either limit
   costs nothing and counts toward neither.
5. A kept answer (ADR-0112) costs nothing and is used at the limit too. The
   key and model checks in Settings ask no paid question and are not counted.
   Neither is use of the same key outside the app.

### Cost

6. **Reported usage.** Each adapter reads the reply's usage inside the
   adapter, before it looks at the answer, so an unusable answer is still
   charged. Only bounded whole numbers and one bounded decimal leave it. A
   negative, missing or mistyped figure is no report.
   - OpenRouter: the reported cost, plus the upstream cost when the owner's
     own provider key was used.
   - Anthropic and OpenAI: the reported tokens at the table's prices: input,
     input read from the service's cache, input stored in it, and output,
     with the long-prompt prices where they apply. Every token of a request a
     lab says it processed in one region costs a tenth more. OpenAI requests
     name the standard tier. A reply that names a tier or region the table has
     no price for is no report.
7. **The table.** The family table gains each model's price for stored input
   and the date its prices were last checked against the labs' pages.
   Settings shows that date. A release is not cut when the check is more than
   30 days old. A price a lab changes after a release is counted at the old
   price until the owner upgrades.
8. **Worst case.** One token for each UTF-8 byte of text and schema sent,
   plus a fixed allowance; the table's image rule for each image, or 3,000
   tokens where the rule is `unknown`; and the task's whole output ceiling;
   all at the dearest prices that can apply, the long-prompt, stored-input
   and one-region prices included. For OpenRouter it uses twice the dearest
   price the catalogue entry just read lists for each kind of charge, its
   higher bands included, and the request carries the matching price ceiling.
   An OpenRouter model of a family in the table takes that family's image
   rule; any other takes 10,000 tokens an image, above the 8,500 that is the
   most found documented. While a limit is set, a model with no usable price
   is not asked, and Settings says so when the model is chosen or the limit is
   set. Neither the price ceiling nor the tier enters the reviewer profile, so
   no kept answer is lost.
9. Amounts are whole billionths of a dollar, rounded up.
10. **A service that keeps not confirming.** While a limit is set, unconfirmed
    charges for three different questions in a row on one service pause it,
    with a reason of its own, on the pace of ADR-0109's #2279 amendment. The
    question let through is not one of those three while another waits. An
    outage then uses up little of the month's limit.

### Asking first

11. **Estimate.** The number of new questions times the cost of one. The cost
    is this installation's own average for that task and model once 20
    questions are settled, else the release's measured figure scaled to the
    model's price. It is always called an estimate. An estimate fits when it,
    and the worst case of the dearest question in it, are both within what is
    left. A question that 14 says needs a higher limit is left out of both.
    Before any book is read, the release's measured worst case stands in.
12. **At a click that starts paid work** (starting preparation, choosing a
    model, adding a library, changing a cover or description preference that
    asks again), the number is a rough one: the library's works times the
    questions a work needs, from this installation's last read or the
    release's measured ratio. If the estimate does not fit, the app asks
    before it starts: ask until the limit, prepare books without new
    questions, or cancel.

    Amendment (accepted by the owner on 2026-12-28): only a model change
    asks at the click. Preparation starts before a limit can exist, a
    new library's works are not counted until it is read, and a cover
    preference asks almost nothing again since #2277, so those reads
    follow decision 13. A clock set back to an earlier month counts
    questions against that month, as one set forward does.
13. **A read nobody confirmed that way** (after an upgrade, an automatic
    scan, Scan now) never asks a new question as it goes while a limit is
    set. It prepares every book, uses the kept answers, and leaves out each
    new question with the code `spending_held`. A failed answer due another
    try, and a question a daily limit left out, are new questions here. When
    the read ends the new questions have been counted; that number is the most
    that will be sent for them. If their estimate fits, they are asked without
    a press. If it does not, Activity and Attention say how many there are and
    what they would cost, and they wait for one press, **ask until the
    limit**, or for a changed limit.
14. **At the limit** a question is left out with the code `spending_limit`,
    and the read goes on without its advice, as at a daily limit. Activity
    and Settings → Reviewer say how many questions were left out, when they
    can resume and how to continue sooner. A question whose worst case is
    more than the whole limit is said to need a higher limit, with no date.
15. **Resuming.** When a month starts or the limit is raised or removed, the
    questions left out by 13 and 14 are treated as one group under the same
    rule: they go out by themselves if their estimate fits, and otherwise wait
    for the press. A press covers the group for that month. A question
    refused at the limit after going out without a press does not go out that
    way again until the month or the limit changes. Every other question left
    out, a paused service's due check included, goes out under 13 when the
    next read ends. Questions left out by the owner's choice under 12 join the
    group. Removing the limit first says how many questions that
    sends and their estimate.
16. Suggestions follow the same rule, over the number that are due. A single
    question the owner asks for (Retry cover review, Retry, Try again) and a
    taste profile build are not asked about first; only the limit stops them.
17. Neither code counts toward a failed answer's 1–16 hour pace, and neither
    spends a paused service's check. While a read goes on, its real count and
    cost replace the estimate.
18. With no limit set, nothing is held and nothing asks. The estimates and
    the month's figure are still shown.

### Not a wait on the owner

19. Under ADR-0114, reaching the limit and an unanswered ask do not count.
    Both follow from a limit the owner chose, books go on being prepared, and
    the app says so itself. The unanswered ask is an exception to that ADR's
    rule, since a group larger than a whole month's limit waits for the owner.

### Storage

20. The ledger gains the limit, the owner's latest answer under 12, 13 and 15
    with its month, the open charges, and one total for each month, task,
    service and model: a new ledger format with a migration step. A regeneration keeps them. Which questions were left out is derived.
    No question, title, reply or key is stored with a charge.
21. Reading amounts needs the owner session. Changing the limit, and an
    answer that lets questions be asked, need the session and its request
    token. Amounts and the limit are in no log, health answer or support
    bundle.

## Consequences

### Positive

- A read cannot pass the limit without the app knowing, through a restart, a
  crash or an upgrade.
- An upgrade that makes many questions new spends nothing beyond the limit
  and says what it would cost before it asks.
- The number shown after an upgrade is a count of real questions, not a
  guess.

### Negative

- The limit is on what the app works out, not on the bill. Tax, fees for
  buying credit, a price changed since the release and use of the key
  elsewhere are outside it. A limit set on the service's own site is the
  stronger one, and the documentation says so.
- Questions stop slightly before the limit, since each needs its worst case
  to fit: about 13 cents for a cover question on Claude Sonnet. A taste
  profile build on GPT Sol can need over a dollar until its image rule is
  verified. An OpenRouter model that
  lists no price cannot be used with a limit.
- With a limit set, advice after an upgrade comes when the read has ended, and
  each book with a new question is prepared a second time.
- An owner who sets a limit and never opens the app keeps books without
  advice until the new questions fit a month's limit.
- Restoring an earlier copy of the database loses the charges since that
  copy. A clean rebuild loses the limit too, and leaves it off.
- A clock set forward to another month starts another month's amount.

### Neutral or deferred

- GPT's image rule can be verified with OpenAI's token-count request when the
  build starts. Until then the 3,000 stands and the table says `unknown`.
- The build confirms that naming OpenAI's standard tier overrides an
  account's faster default, and what OpenRouter's price ceiling covers. Where
  either does not hold, the worst case takes the dearer price.
- Fewer questions for the same library is #2277.
- A limit for each service or task, and a currency other than US dollars, are
  not part of this.

## Alternatives considered

### Count the cost only after each reply

It passes the limit by every question in flight, and a crash loses the
charge.

### Ask the labs what was spent

Both offer spending reports only to an administrator's key, which reads far
more than the app should be able to. They also arrive late.

### Fetch prices from the labs' pages

The pages have no stable form. A parse that goes wrong would silently change
what the limit means, and it is a new outbound address.

### Ask before an upgrade's read, from a rough number

The app cannot tell which kept answers still apply until each book is read.
The rough number could be wrong many times over. Reading the books costs
nothing.

### Hold the whole read until the owner answers

It stops unattended work that costs nothing.

### Treat the limit as permission and never ask

Simpler, and a month's limit would already bound the cost. The owner chose to
be asked.

## Validation

- Two questions racing for the last amount send one. A kill before sending,
  after sending and before settling leaves the month at or above the truth.
- Every row of decision 3 for each service and all four tasks, with usage
  that is missing, negative, a boolean, a string, NaN and too large.
- No question of any task reaches a transport without an open charge: an
  architecture test on the one place a completion is sent.
- The worst case is at least the reported cost for every recorded reply.
- A question refused at the monthly limit leaves the daily count and a paused
  service's check unchanged, and a suggestion refused there stays due.
- A question refused at the limit is not released again at every scan. A new
  book after such a release, and an outage in the middle of one, still have
  their questions asked without a press when they fit.
- An upgrade with a limit set sends nothing during the read; the count shown
  is at least the questions then sent; one that fits goes out without a press.
- Limit reached mid-read: the read ends, and each question left out is asked
  once after the month starts or the limit is raised.
- The migration keeps every earlier row, and the upgrade to this format makes
  no kept answer unusable.
- Amounts are absent from logs, health answers and the support bundle.
