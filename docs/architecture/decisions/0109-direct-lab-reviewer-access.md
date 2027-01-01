# ADR-0109: Replace Codex with direct Anthropic and OpenAI access

- Status: accepted (2026-11-29, the owner's own answer)
- Date: 2026-11-29
- Owners: project maintainers
- Issues: #2090 (this record); follows #2056
- Supersedes: ADR-0081; ADR-0062's Codex engine, image artifacts, seccomp
  profile, Bubblewrap sandbox, reviewer memory ceilings and device sign-in;
  what ADR-0024 and ADR-0041 still keep of the contained Codex reviewer
- Superseded by: none
- Amended by: [ADR-0120](0120-limit-what-the-reviewer-spends.md) (accepted
  2026-12-27: the family table's stored-input prices, what a reply's usage is
  read for, the service pause, and when a question left at a daily limit is
  asked again while a monthly limit is set)

## Context

Codex was offered so owners could pay for AI review with a ChatGPT plan
instead of API credits. It runs the pinned Codex CLI inside a Bubblewrap
sandbox, which needs a custom seccomp profile, a 2 GiB container and a
device sign-in.

The sandbox does not start under Docker's default AppArmor confinement
(#2056). On the owner's TrueNAS host Bubblewrap's mount is refused. On hosted
Ubuntu 24.04 and 26.04 runners, AppArmor and
`kernel.apparmor_restrict_unprivileged_userns=1` are on, and the sandbox fails
under the default profile ("Failed to make / slave") and also with
`apparmor=unconfined` ("setting up uid map: Permission denied"). Evidence:
scratch repository run 46258751158 at product main 7218990. Making it work
would need host changes (a sysctl or a host AppArmor profile).

The owner's rules for AI setup (2026-11-29): it is configured only in the
Compose file or inside the running application. Nothing on the host, and no
separate container. He chose to remove Codex and give Anthropic and OpenAI
direct API access, with every AI task working on models from either lab, and
to keep OpenRouter.

Anthropic and OpenAI now include API credits with some subscriptions (Claude
Max, Ultra and Team; ChatGPT Pro and Business), which covers much of what
Codex was for. Those credits belong to the subscriber's own account and are
used with that account's key.

The four AI tasks are `cover_observation`, `description_rewrite`,
`cover_taste_build` and `cover_taste_judge`. All except `description_rewrite`
send cover images. Each task already has its own engine mapping
(`reviewer-access-v6`), one engine at a time, with no fallback.

## Decision

### 1. Engines

A task mapping is off, or one of three engines:

- `anthropic`: Anthropic's Messages API at `https://api.anthropic.com`.
- `openai`: OpenAI's Responses API at `https://api.openai.com`.
- `openrouter`: unchanged from ADR-0062, with an OpenRouter model ID.

`codex` is removed. One engine runs each request, with no fallback to another
engine or model. The existing capture of mapping, revision and secret in one
snapshot, and the write that rejects a changed revision, are unchanged.

### 2. Model families, not model IDs, for the two labs

For `anthropic` and `openai`, the owner chooses a model family. A family is a
lab plus a named tier: Claude Haiku, Claude Sonnet and Claude Opus for
Anthropic; GPT Luna, GPT Terra and GPT Sol for OpenAI. Each release ships a
pinned family table, `reviewer-model-families-v1`, that gives every family
its exact current model ID, its standard prices per million input, cached
input and output tokens, and its image-token rule. At dispatch the family
resolves to the pinned model ID. Persisted provenance records the exact
model ID that ran, as it does for OpenRouter today.

When a lab releases a newer model in a family, a release updates the table.
The newer model inherits the family's qualification without a new run
(owner, 2026-11-29). A different tier is a different family and is qualified
on its own. The table keeps the model and pins it replaced, and an answer that
model gave is used instead of being paid for again (#2973, accepted 2026-12-29;
[ADR-0112](0112-keep-the-reviewers-answers.md#amendment-a-release-never-asks-an-answered-question-again-2973)).

The table holds only families whose current model accepts image input and
strict structured output. OpenRouter keeps free model IDs for everything
else.

### 3. Qualification and recommendation

A family is "Recommended" for a task only with measured evidence for that
family and task. The evidence comes from the separate model qualifier: a
fixed, privately held case set run through the product's own adapters,
instructions and schemas. Measurements of the same model through OpenRouter
count:

- GPT Luna: cover review, description advice and suggestions
  (`gpt-6-luna`; ADR-0062's comparison and `reviewer-cost-evidence-v2`).
- Claude Sonnet: taste profile builds (`claude-sonnet-5.5`; #1372 R5).

Every family in the table stays selectable for every task. Reviewer output
stays advisory. Automatic decisions that depend on a reviewer (#1418,
ADR-0092, #1886) need pass marks the owner sets, measured per family.

### 4. Transport

Each direct adapter follows the OpenRouter adapter's boundary:

- one fixed origin, no redirects, no proxy or base-URL setting from the
  environment, bounded response reads and one shared deadline per call;
- one attempt per request, with no automatic retry;
- strict structured output: Anthropic `output_config.format` with a JSON
  schema; OpenAI `text.format` with `type: "json_schema"` and `strict: true`;
- the lowest reasoning effort each model accepts, and the same output-token
  ceilings as today;
- images sent inline as base64 in the request, never by URL.

Each lab accepts a different subset of JSON Schema. Anthropic does not accept
string-length or numeric bounds, and the current schemas use `minLength`,
`maxLength`, `minItems` and `maxItems`. So each adapter sends a schema
rendering with only the keywords its lab accepts. The product's existing
admission still validates every reply against the full schema, and a reply
that fails is an unusable reply, as it is today.

Checking a key makes one model-lookup request for the chosen family's model.
It confirms the key and that the model is available. It sends no book data
and is not billed. Ordinary Settings reads do not use the network.

### 5. Keys

Each engine has one write-only key: `anthropic.api_key`, `openai.api_key` and
`openrouter.api_key`. A key is entered in setup or Settings, checked, then
stored, and is never shown again. Views report only whether each key is
present and its last checked status. A key is used only for its own lab's
origin. Clearing a key turns off every task that uses that engine.

Keys are stored and handled as the OpenRouter key is today. A security review
of key storage happens before the adapters merge; its notes stay private.

Nothing about AI access is set in the Compose file. Keys are not read from
environment variables (see Alternatives).

### 6. Removal

Removed: the Codex CLI and Bubblewrap artifacts and their source archive in
the image, the reviewer profile, the custom seccomp profile and its Compose
line, the nested seccomp filter, device sign-in, the auth lease, the reviewer
memory and process gates, `/data/reviewer`, the Codex wire fixtures and views,
and the `reviewer_sandbox_check` and Codex sign-in diagnostics. The supported
Compose file uses Docker's default seccomp profile.

The 2 GiB memory limit was sized for Codex (ADR-0062). It stays until a
measurement without Codex sets a new limit.

### 7. Saved settings

`reviewer-access-v7` replaces v6. On upgrade an OpenRouter mapping and its key
are kept, and a Codex mapping becomes off. The owner picks again. The
mechanism follows ADR-0108 and is fixed in the first implementation unit's
contract.

## Consequences

### Positive

- AI review runs on any Docker host with no host changes and no extra
  container.
- Every task works with either major lab, and with OpenRouter.
- A new model in a qualified family needs a table edit, not a qualification
  run.
- About ten thousand lines of sandbox, sign-in and profile code, plus a
  custom seccomp profile, leave the product.

### Negative

- Owners on a ChatGPT plan without API credits pay per request.
- Two more provider APIs to follow, each with its own schema subset.
- The pinned family table must be updated when a lab changes a model or
  its price.

### Neutral or deferred

- Proposed ADR-0095 (Amendment 1) and ADR-0099 describe Codex as an engine
  and are revised to match before they are accepted.
- Sharing one install owner's API credits with other installs is out of
  scope.
- The memory limit without Codex is measured separately.

## Alternatives considered

### Keep Codex with a shipped AppArmor profile

Rejected. A profile has to be loaded on the host, which breaks the owner's
rule. It also would not lift the Ubuntu user-namespace restriction.

### Keep Codex with `apparmor=unconfined`

Rejected. It still fails on Ubuntu 24.04 and 26.04 at the uid map, and it
widens the container's confinement.

### Direct labs only through OpenRouter

Rejected by the owner. Subscription API credits are spent with the lab's own
key, and OpenRouter adds a broker between the install and the lab.

### Keys from Compose environment variables

Not chosen. One place to enter keys keeps one authority and one status. It
also keeps keys out of the Compose file and the container's environment.
Either place satisfies the owner's rule.

### Official Anthropic and OpenAI SDKs

Not chosen for now. The OpenRouter adapter's fixed origin, single attempt and
bounded reads are already proven. The SDKs would add two dependency trees,
retry by default and read whole responses. Revisit if either API's request
shape grows past what a small adapter can follow.

### Pin exact model IDs per task

Rejected by the owner's family rule. Requalifying every model release does
not scale.

## Validation

- Adapter tests prove each lab's request body, origin, no redirects, one
  attempt, bounded reads, schema rendering and failure mapping for all four
  tasks, with recorded responses and no network.
- Images and descriptions reach only the chosen lab's origin.
- An upgrade test proves an OpenRouter mapping and key survive and a Codex
  mapping becomes off.
- The image contains no Codex, Bubblewrap or seccomp profile files, and the
  Compose file has no seccomp line.
- The qualifier's runs give the evidence each "Recommended" label cites.
- The hosted AppArmor probe (scratch workflow) shows a reviewer request
  completing under Docker's default confinement.

## Amendment: Settings reports only whether a key is present (2026-12-24)

- Status: accepted (accepted by the owner on 2026-12-24)

This amends "Views report only whether each key is present and its last
checked status" in section 5. The words "and its last checked status" no
longer apply. A key is still checked before it is saved, and the reply to that
check says how it went. No status or check time is kept for a key. Choosing
an OpenRouter model, or refreshing the description model, stores that model's
prices and when they were read. A failed refresh of the description model
clears them. A saved key that is
later revoked shows when reviewer work fails or when the owner checks again in
Settings.

The engines have worked this way since they were built (#2113, 2026-12-07).
The record changes because showing a key's health would be a feature of its
own, with something new to store. No owner decision was found on record before
2026-12-24.

## Amendment: the image-token rule is unknown for the GPT families (2026-12-24)

- Status: accepted (accepted by the owner on 2026-12-24)

This amends "gives every family its exact current model ID, its standard
prices ... and its image-token rule" in section 2. The table states an
image-token rule for Claude Haiku, Claude Sonnet and Claude Opus. For GPT
Luna, GPT Terra and GPT Sol it states `unknown`, which means that OpenAI's
rule for the model has not been verified. Every family still has its model ID
and prices.

The table has read this way since it was added (#2113, 2026-12-07). The record
changes because `unknown` is the true statement until the rule is verified. No
owner decision was found on record before 2026-12-24.

## Amendment: a service out of credit (#2279)

Status: accepted (accepted by the owner on 2026-12-25) (#2279); the rule for
taste profile builds and suggestions changed by #2817 (accepted by the owner
on 2026-12-27)

When a service refuses a request because the account has no credit
(`quota_exhausted`) or has reached a spending limit set on it
(`spend_limit_reached`), reviewer access pauses that service for every task.
Each adapter reads the refusal from the service's documented error body inside
the adapter. It keeps one attempt per request, and no provider wording leaves
it. A refusal it does not recognise is `request_refused`; `transport` keeps
meaning a redirect or server error. The pause is derived state, bound to the
access revision it was refused at, so any reviewer save ends it. While it
lasts no question is sent, and preparation goes on without the advice. One
question is let through 1, 2, 4, 8 and 16 hours after successive refusals,
then once a day, never two at once. That question is normally the oldest cover
comparison waiting on that service, or, with none waiting, the next question
the service is asked. Any answer ends the pause. Each cover
comparison left without an answer is then asked once more, and so is each
failed description on that service. Credit refusals do not count toward a
cover answer's 1-16 hour pace. A pause holds back only the cover answers of the
service covers use now; failed answers from a service covers have left are
asked of the current one. A taste profile build or suggestion refused for
credit pauses the service too. None is sent while the pause lasts, except as
the one question let through, or a profile the owner asks for with Try
again, which goes at once. Any answer ends the pause. A suggestion refused
for credit stays due and is asked again. The pause retries by itself, so it
is not an owner stop under
[ADR-0114](0114-tell-a-monitor-when-work-waits-on-the-owner.md).

## Amendment: a daily limit on cover and description requests (#2773)

Status: accepted (accepted by the owner on 2026-12-25) (#2773)

Cover comparisons and description rewrites each have a daily limit,
`review.cover_observation_daily_requests` and
`review.description_rewrite_daily_requests`, from 1 to 50,000, 5,000 by
default and in store mode. Reviewer access counts a request just before it is
sent, in its own committed transaction, whatever the service: a first
question, a retry, Retry cover review, Scan now and a paused service's check
alike. A request that times out after it was sent stays counted. An answer the
reviewer kept is used without a request and is not counted, on a day at the
limit too. A question a paused service refuses is not sent and not counted.
The count is kept per task and UTC day in the ledger beside the taste
profile's (`reviewer_task_requests`, ledger format 11), so a regeneration does
not reset it. At the limit nothing more is sent for that task until the next
UTC midnight, and preparation finishes each book without the advice. A cover
comparison refused this way is unavailable with the code `daily_limit`. It
does not count toward the 1–16 hour pace, and no failed comparison is asked
again while the limit holds. Each is asked once more after midnight, and so is
each description refused after the limit was reached. Activity and Settings →
Reviewer say when a limit was reached and when questions resume. The limit
lifts by itself, so it is not an owner stop under ADR-0114. Settings probes
and model tests, the contributor tools and the scripts are not counted.
