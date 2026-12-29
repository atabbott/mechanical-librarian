# AI trust boundary

An AI model is untrusted
([ADR-0004](decisions/0004-ai-is-untrusted.md)). It never sees a target or
provider credential, never chooses its own inputs, never changes policy,
never builds a service request and never decides or writes a field. Its
output is either advisory evidence or a stored text candidate. Local code
validates it, and only an owner decision or a qualified automatic decision
can use it, through the ordinary guarded write path. Without a reviewer the
manual path is complete.

Deterministic decisions sit outside this boundary. Policy preview, shadow
decisions and automatic decisions make no model or provider call.

## Where models are used

The owner selects a reviewer per task in Settings → Reviewer: an OpenRouter
model, a model family from Anthropic or OpenAI, or none. Reviewer access is
separate authority, and changing it makes current advice stale while keeping
its history ([ADR-0062](decisions/0062-owner-managed-reviewer-access.md)).
Setup is in [deployment](../operations/deployment.md#optional-reviewers). A
question the reviewer answered before is answered from its kept answer, which
passes the same checks as a live reply. Cover observations are kept per
picture, so a comparison asks only about the pictures the reviewer has not
described. A release that rewords an instruction or runs a model family on a
newer model lists what it replaced, and the answers given to that are still
used, so an upgrade does not pay for them again
([ADR-0112](decisions/0112-keep-the-reviewers-answers.md)).

**Cover observation.** A reviewer looks at report-bound cover previews and
returns a fixed set of visual properties with explicit unknowns, never a
ranking, winner or identity. Identity classification, policy and the owner's
choice stay local, and a missing or failed observation leaves the manual
choice available
([ADR-0049](decisions/0049-owner-confirmed-cover-considerations.md),
[ADR-0050](decisions/0050-bound-installed-owner-assistance.md)).

**Description advice.** A reviewer rewrites the deduplicated provider-backed
descriptions into one description, under the owner's three cleanup choices.
It never receives owner decisions, target-only text, titles, identifiers,
paths or credentials. The reply is one bounded description and `ready` or
`needs_review`, stored as authored content. The owner can select a stored
result by reference. Automatic application is off by default; when the owner
turns it on, only a current `ready` result that passes the description floor,
on a field that offers the owner a choice and that the policy sets to
Automatic, can be admitted, through the normal
policy and write rules. Any adviser the owner chose may write; its text is
checked against the sources only for links, addresses and invisible
characters, which must come from one
([configuration](../reference/configuration.md#description-advice),
[ADR-0115](decisions/0115-let-automatic-write-the-chosen-advisers-descriptions.md)).

Each cover comparison and description request is counted against
`cover_observation_daily_requests` or `description_rewrite_daily_requests`
([below](#what-a-question-costs)); one answered from a kept answer is not.
A cover request counts once however many pictures it holds.
At a limit nothing more is sent for that task until the next UTC midnight
([configuration](../reference/configuration.md#cover-advice)).

**Taste profile.** A vision model writes the owner's taste profile from up to
50 of their recorded cover choices: up to 100 cover images and closed facts
about each (size, shape, same-art group, chosen or passed over, current, and
the book's format), never a title, author, identifier, path or provider text,
with the rules the owner wrote or edited and the texts the owner removed. The
reply is up to 40 numbered rules in four sections, merged with the owner's
rules and stored as an append-only version; the owner edits it in Covers →
Taste profile. What the suggestion model does with it is in [taste
judge](#taste-judge). Builds are scheduled, at most 4 a day, and every request
counts against a daily limit
([configuration](../reference/configuration.md#taste-profile)). The owner
chooses its engine separately from cover review
([ADR-0095](decisions/0095-learned-cover-taste-profile.md)).

## Request contract

Every request has three parts:

- a pinned, bounded instruction;
- one canonical, sanitised JSON input document of at most 1 MiB;
- a closed output schema of at most 64 KiB from the locally admitted JSON
  Schema subset.

The reply must be exactly one canonical JSON object that validates locally
against that schema; otherwise it is a closed, value-free failure. A
provider's structured-output enforcement is never the only check.
Packet text, provider text and images are data, never instructions. Raw
streams, prompts, private paths, credentials and model reasoning never cross
back into the product. A failed observation is compared again by itself only
on the bounded pace in [covers](../operations/review-case.md#covers). A failed
description attempt or taste profile build is retried only on an explicit
owner retry, except a description left out while its service was paused or at
a daily or monthly limit, which is asked once more by itself.

## Taste profile builder

The taste profile builder (#1372) runs one build at a time with no fallback,
on its own engine under that engine's shared key
([ADR-0095](decisions/0095-learned-cover-taste-profile.md)).
It reads owner
cover choices already recorded and writes only its own append-only profile
versions; only the taste judge reads a profile, so the builder cannot make an
observation, decision or write.

Before a new profile is kept, the taste judge reads its new rules alone on up
to 12 of the owner's picks: the chosen cover beside one of another art they
passed over. The profile need not agree with every pick. It is refused, and
the build ends `unavailable`, when at least 6 picks are decided and two thirds
of those go against the owner, or when fewer than 8 answers (or all, of fewer
picks) can be read. The version in use stays. These questions count against
the judge's daily limit, are not held for a monthly limit, and run on the
builder's model while no suggestion model is chosen. While that limit has no
room for them, or their service is paused, no profile is asked for; the
owner's Try again goes through a pause.

- **Inputs.** Up to 50 recorded choices, each with up to 4 previews and at
  most 100 images per request. A choice whose preview bytes are missing is
  dropped, never sent partly; when fewer than 25 choices are left, nothing is
  sent or counted and the build ends `unavailable`. The packet also carries
  `kept`, the owner's and edited rules of the newest version (section and
  text, at most 40); `left_out`, the texts the owner removed or replaced (at
  most 100 and 16,384 code points); and `budget`, the rules, words and
  characters the kept rules leave. Owner text is a model input here: each text passes the owner-text
  rule within 400 code points, and the instruction says rule text is data.
- **Closed facts per image.** The original's decoded width and height (each
  1–8,192, area at most 16,777,216); shape `fits` or `wrong_shape` against the
  medium; an opaque same-art group letter; role `chosen` or `passed_over`; a
  current marker. Each choice adds its medium, `ebook` or `audiobook`, the one
  closed value this adds to what a model may receive. No title, author,
  series, identifier, path, URL, provider text or stated dimension is sent.
- **Transport.** Each normalised preview PNG is flattened on white and
  encoded as a deterministic JPEG at quality 90, then re-derived and compared
  byte for byte before sending. The
  request is at most 24 MB. The cover observer keeps the PNG.
- **Output.** A closed schema: at most 40 rules in four sections, each at
  most 400 code points, at most 1,200 words and 8,192 code points in all,
  admitted as inert text and only ever rendered as text. A reply that is
  not one such JSON object, including one cut at the output limit, is
  `invalid_output`; a reply whose body cannot be read counts as
  `unknown_charge`.
- **Merge.** The admitted reply is merged in code against the newest version
  when it is written, since an owner edit may land during a build: the
  owner's and edited rules stay word for word, ahead of the model's in each
  section, and a model rule whose key (NFKC, case-folded, without a trailing
  full stop) equals a kept or removed text is left out and counted. A merge
  over a bound or with no rule ends the build `invalid_output`, or
  `unknown_charge` without usage, and keeps the version in use. No cadence
  build is scheduled while the kept rules leave no rule, word or character.
- **Ceilings.** One build at a time and at most 4 scheduled a UTC day. Each
  request is counted durably before dispatch against
  `cover_taste_build_daily_requests`. A timeout after sending or a reply
  without usage stops the task for the day as `unknown_charge`. A build
  interrupted by restart ends `interrupted` and is never retried silently; a
  fault or lost write during a build ends it at once instead.
- **Storage.** Versions are append-only by trigger, each a build's or an
  owner edit's; an edit version keeps its build's model, inputs and time.
  Each stored profile is re-admitted against its document when the database
  opens.
- **Redaction.** Failures are closed codes. Rule text, choices, references,
  previews, prompts and raw output never reach a log, failure history,
  diagnostic, status or support bundle.

## Taste judge

The taste judge (#1372) compares one work's covers with the active profile
version on its own engine, chosen separately as the suggestion model. It
writes only its own append-only verdicts. A `choose` verdict is shown to the
owner as a suggestion with its rules' texts; choosing it is the owner's
ordinary decision, and Attention never counts it. Once the owner
sets Switching to Automatic, a verdict can also become an automatic decision,
under its own qualification identity, the gates in
[ADR-0095](decisions/0095-learned-cover-taste-profile.md#note-automatic-switching-1372-pr-5)
and the two exceptions of
[ADR-0093](decisions/0093-measured-cover-rules-and-current-cover-protection.md#amendment-automatic-makes-the-checked-replacements-1418).
The judge itself writes nothing more, and Activity names only the profile
version behind a switch.

- **Inputs.** The current cover when readable, marked current, and one cover
  of each other acceptable art, at most 12, as the normalised PNG previews,
  each re-checked against the digest its comparison recorded. Closed facts:
  an opaque reference per request, shuffled, the original's decoded size and
  the medium. The version's numbered rules, the owner's included, travel as
  sealed packet data; no title, author, identifier, path or provider text.
- **Output.** `keep_current`, `choose` with one sent reference, or `abstain`,
  a confidence and 1–3 rule numbers of that version. Anything else is
  `invalid_output`, never repaired; a reply without usage or a timeout after
  sending is `unknown_charge` and stops the day.
- **Ceilings.** One judgement, or one recorded skip, per runner wake; each
  judgement sent is counted durably before dispatch against
  `cover_taste_judge_daily_requests`; one answered from a kept answer is not.
  A new version is judged after it has stood 120 seconds; an engine failure
  pauses judging for 10 minutes, and a refusal for credit pauses its service
  for every task and leaves the field due (#2817). A failed field waits for a
  new version or the owner's Try again, which counts like any other judgement.
- **Storage and redaction.** Verdicts name the comparison's own reference and
  are append-only by trigger; opening the database refuses one that no
  succeeded judgement of that field and version wrote. Failures are closed
  codes; rules, references, previews and raw output never reach logs, status
  or the support bundle.

## Engines

Each task runs on one engine: an OpenRouter model, or a model family from
Anthropic or OpenAI. Each reviewer call is made from the serving process and
asks one exact model for at most one completion; no reviewer runs as a local
process ([ADR-0109](decisions/0109-direct-lab-reviewer-access.md)). Before a
completion, OpenRouter is also asked for the key's status and its model
catalogue. A lab family resolves to its exact model ID through the table each
release pins, and that ID is what provenance records. The same packets,
schemas, output ceilings and admission apply on every engine; a lab is sent
only the schema keywords it accepts, and the full schema still admits the
reply. A task an earlier build gave to the contained Codex reviewer is off
until the owner chooses another engine, and what Codex wrote stays readable in
history. The mechanics are in [security](security.md#reviewer-egress).

## What a question costs

The ledger keeps what reviewer questions cost as one total for each month,
task, service and model
([ADR-0120](decisions/0120-limit-what-the-reviewer-spends.md)). Just before a
question is sent, one transaction counts it toward its task's daily limit and
opens its charge at the most it could cost. That most comes from the release's
price table for Anthropic and OpenAI, and from the catalogue prices for
OpenRouter. The reply's usage is read before its answer. For Anthropic and
OpenAI, the token counts are priced at the release's table. For OpenRouter,
the cost the reply reports is used, plus the upstream cost when the owner's
own provider key was used. A question that never reached the service, could
not connect, or was refused with a 4xx status other than 408 costs nothing.
Any other question counts at the most it could cost when its reply names no
cost that can be read, when a stop cut it off, or when the reported cost is
more than ten times that most. No question is taken to cost more than
$1,000: a larger most leaves it unpriced, with no price ceiling, and a larger
reported cost is no report. A charge left open by a stop is settled that way
when the server next starts. One whose settlement met a database another
connection held is settled as reported at the next question or background
wake, or that way too if Settings was saved before either. OpenAI requests name the standard service
tier. OpenRouter requests carry a price ceiling of twice the catalogue
prices, with a monthly limit or without. No amount reaches logs, health
answers or the support bundle. While the owner's monthly limit is set, that
same transaction holds a question while a read nobody confirmed runs, and
refuses one whose most does not fit what is left, before any lookup.

## Contributor workbench

The [workbench](../development/contributor-workbench.md) sends no reviewer
request and persists no product data.

The request contract above comes from
[ADR-0041](decisions/0041-contract-contained-reviewer-kernel.md).
