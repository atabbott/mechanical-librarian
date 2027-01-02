# Architecture Decision Records

Each ADR records one durable decision and why it was made. Status is
`proposed` (not binding), `accepted` (binding), `superseded`, `deprecated`
(still in force, due for removal) or `rejected`. Start new decisions from
[the template](template.md). Never rewrite an accepted ADR to match a later
preference; supersede or amend it.

Only the owner accepts an ADR. The pull request that implements a decision
leaves it `proposed`; the owner's acceptance is recorded afterwards, with a
status line that says who accepted it and when.

| ADR | Status | Decision |
| --- | --- | --- |
| [0001](0001-single-container.md) | accepted | Ship one self-contained container |
| [0002](0002-audiobookshelf-first.md) | accepted; amendment accepted 2026-12-24 | Build the first adapter for Audiobookshelf |
| [0003](0003-sqlite-default.md) | superseded by 0012; schema rules by 0013 | Use SQLite as the default state store |
| [0004](0004-ai-is-untrusted.md) | accepted | Treat AI as an untrusted reviewer |
| [0005](0005-agpl-3-or-later.md) | accepted | License the project under AGPL-3.0-or-later |
| [0006](0006-port-adapters-and-composition-root.md) | accepted; migration rules superseded by 0012 and 0013; amendment accepted 2026-12-24 | Separate port adapters and use one composition root |
| [0007](0007-transient-epub-package-child.md) | superseded by 0011 | Extract EPUB packages in a transient child |
| [0008](0008-transient-epub-opening-parser.md) | accepted | Parse EPUB openings in the transient child |
| [0009](0009-durable-epub-opening-evidence.md) | superseded by 0012; schema rules by 0013 | Bind EPUB opening evidence to inventory snapshots |
| [0010](0010-0-4-neutral-evidence-baseline.md) | accepted | Set the clean-state neutral evidence baseline |
| [0011](0011-isolated-epub-inspector.md) | accepted; amendment accepted 2026-12-25 | Keep EPUB inspection private to an isolated child |
| [0012](0012-metadata-report-activation.md) | accepted; schema policy superseded by 0013 | Activate the two-table metadata-report runtime |
| [0013](0013-pre-release-clean-schema.md) | accepted; superseded for the application database from the C-minus cutover by 0108; amended by 0103, 0104 and 0105 | Require clean schemas until the first production release |
| [0014](0014-review-case-admission.md) | accepted; amended by 0105 and 0108 | Admit immutable review cases atomically |
| [0015](0015-isolated-shadow-reviewer.md) | superseded by 0016 | Isolate one qualification-only shadow reviewer |
| [0016](0016-freeze-explainable-shadow-reviewer.md) | partly superseded by 0019 and 0026 | Freeze explainable publication-date shadow review |
| [0017](0017-bounded-failure-diagnostics.md) | accepted | Bound provider and reviewer failure diagnostics |
| [0018](0018-closed-title-creator-comparison.md) | accepted; amended for #1880, #1878, #2784, #2790, #2797, #2787 and #2452; amended by 0067, 0068, 0070 and 0096 | Close title and creator comparison |
| [0019](0019-publication-date-precision-comparison.md) | accepted | Compare publication dates by precision |
| [0020](0020-field-specific-acceptable-outcomes.md) | accepted; language rule superseded by 0065 | Model acceptable outcomes per field |
| [0021](0021-coherent-bibliographic-combinations.md) | accepted; amended by 0075 and 0097 | Bind dependent advice to coherent combinations |
| [0022](0022-decision-ready-reviewer-packets.md) | accepted; amended by 0075 | Give reviewers decision summaries, not decisions |
| [0024](0024-contain-qualification-reviewer-provider-state.md) | accepted; Codex reviewer superseded by 0109 | Separate reviewer credentials from disposable provider state |
| [0025](0025-compile-policy-admissible-review-actions.md) | accepted; output mechanism superseded by 0027; amended by 0075 | Compile policy-admissible reviewer actions before dispatch |
| [0026](0026-bind-shadow-recommendation-semantics.md) | accepted; partly superseded by 0027 | Bind candidate, keep-current and manual reviewer semantics |
| [0027](0027-provider-admissible-shadow-output-schema.md) | accepted; partly superseded by 0028 | Use a provider-admissible reviewer output schema |
| [0028](0028-normalize-transient-reviewer-json-and-partition-combinations.md) | accepted | Normalise reviewer JSON and partition actions by combination |
| [0029](0029-provider-independent-shadow-decision-preview.md) | accepted; amended by 0092 | Preview decisions deterministically without a provider |
| [0030](0030-authenticated-review-web-boundary.md) | accepted; partly superseded by 0072; amended by 0085 | Use one authenticated review web boundary |
| [0031](0031-persisted-review-preparation.md) | accepted; partly superseded by 0032; amended by 0105; #2013 amendment accepted 2026-12-07; #2198 amendment accepted 2026-12-14; #1953 amendment accepted 2026-12-24; #1344 amendment accepted 2026-12-27 | Persist progressive review preparation |
| [0032](0032-continuous-review-reconciliation.md) | accepted; amendment accepted 2026-12-24 | Reconcile reviews continuously |
| [0033](0033-versioned-policy-draft-preview.md) | accepted | Persist immutable policy drafts before activation |
| [0034](0034-atomic-policy-generation-cutover.md) | accepted; amendment 1 accepted 2026-12-07; amended by 0108; amendment accepted 2026-12-24; amendment 3 accepted 2026-12-25; amendment 4 accepted 2026-12-27 | Cut over metadata policy in one atomic generation |
| [0035](0035-persist-non-authoritative-policy-preview-outcomes.md) | accepted; #2722 amendment accepted 2026-12-25 | Persist non-authoritative policy Preview outcomes |
| [0036](0036-qualified-decision-only-automatic-policy.md) | accepted | Qualify decision-only automatic policy defaults |
| [0037](0037-origin-neutral-guarded-field-effects.md) | accepted; amended by 0085 | Use one guarded field-effect boundary for every origin |
| [0038](0038-bounded-single-container-operations.md) | accepted; partly superseded by 0072; #2852 amendment accepted 2026-12-27 | Bound operational evidence inside the container |
| [0039](0039-continuous-guarded-application.md) | accepted; amended by 0085 and 0108; #2184 amendment accepted 2026-12-14; amendment accepted 2026-12-24; #2772 amendment accepted 2026-12-25 | Apply guarded changes continuously without target CAS |
| [0040](0040-source-only-contributor-workbench.md) | accepted; partly superseded by 0050 | Separate the runtime launcher from the contributor workbench |
| [0041](0041-contract-contained-reviewer-kernel.md) | accepted; partly superseded by 0045, 0050, 0062 and 0109 | Contract the contained-reviewer kernel |
| [0042](0042-compose-authenticated-browser-operations.md) | accepted | Compose authenticated browser operations before transport |
| [0043](0043-reproducible-react-browser-platform.md) | accepted; partly superseded by 0076; amended by 0091 and 0106 | Build a reproducible React browser platform |
| [0044](0044-activate-persistent-react-workspace.md) | accepted; amended by 0091 | Activate one persistent authenticated React workspace |
| [0045](0045-bind-report-cover-packets.md) | accepted; partly superseded by 0049 | Bind report cover packets to isolated reviewer images |
| [0046](0046-observe-report-bound-covers.md) | accepted; partly superseded by 0049 | Observe covers with a small closed vocabulary |
| [0047](0047-adjudicate-closed-cover-policy.md) | accepted; partly superseded by 0049 | Adjudicate cover policy deterministically |
| [0048](0048-compile-rich-metadata-policy-preview.md) | accepted; #1524 amendment accepted 2026-12-07; #2429 amendment accepted 2026-12-25; #2846 amendment accepted 2026-12-26; amended by 0118 | Compile rich-metadata policy previews |
| [0049](0049-owner-confirmed-cover-considerations.md) | accepted; partly superseded by 0059; amended by 0108 | Activate owner-confirmed cover considerations |
| [0050](0050-bound-installed-owner-assistance.md) | accepted; amendment accepted 2026-12-24 | Bound installed owner-assistance commands |
| [0051](0051-atomic-current-review-packages.md) | accepted | Publish review packages after projection |
| [0052](0052-record-automatic-no-change.md) | accepted | Record automatic no-change outcomes |
| [0053](0053-dormant-provider-recovery.md) | accepted; #2206 amendment accepted 2026-12-15; amendment accepted 2026-12-24; quota hold amendment accepted 2026-12-25; #2676 amendment accepted 2026-12-27 | Gate dormant provider recovery on one scoped canary |
| [0054](0054-scoped-provider-successors.md) | accepted | Bind retried provider lanes to scoped successor evidence |
| [0055](0055-connection-scoped-preparation-recovery.md) | accepted; #2186 amendment accepted 2026-12-14 | Pause review preparation per target connection |
| [0056](0056-edition-overflow-work-witness.md) | accepted; amendment accepted 2026-12-24 | Keep a work-only witness when editions overflow |
| [0057](0057-sustain-explicit-sqlite-aggregate-topology.md) | accepted; partly superseded by 0060; amended by 0108 | Keep the explicit SQLite aggregate topology |
| [0058](0058-settings-authority-and-first-boot.md) | accepted; partly superseded by 0062, 0072 and 0086; #2370 amendment accepted 2026-12-25 | Make the settings store authoritative after first boot |
| [0059](0059-deterministic-cover-election.md) | accepted; partly superseded by 0093 and 0094; amended by 0095, 0096 and 0108; amendment accepted 2026-12-24; #2992 amendment accepted 2026-12-29 | Elect covers deterministically, apart from reviewer advice |
| [0060](0060-dedicated-review-session-database.md) | accepted; partly superseded by 0062; amendment accepted 2026-12-24 | Keep review sessions in a dedicated database |
| [0061](0061-audiobook-provider-posture.md) | accepted; amended by 0088 and 0090 | Admit keyless audiobook providers, Audible catalog first |
| [0062](0062-owner-managed-reviewer-access.md) | accepted; Codex parts superseded by 0109; amended by 0095 and 0120 | Keep reviewer access owner-managed and task-scoped |
| [0063](0063-isolated-audiobook-inspector.md) | accepted; multi-file exclusion superseded by 0066; amendment accepted 2026-12-24 | Read audiobook evidence through two isolated children |
| [0064](0064-audiobook-provider-evidence-vocabularies.md) | accepted; amended by 0088; amendment accepted 2026-12-24 | Admit audiobook evidence vocabularies and corroboration rules |
| [0065](0065-language-equivalence-classes.md) | accepted; amended for display names, automatic respelling, tag case, own names, the two-source fill and the two-source replacement; #2992 amendment accepted 2026-12-29 | Group language codes by base and script |
| [0066](0066-multi-file-audiobook-composition.md) | accepted; amendment accepted 2026-12-25 | Compose multi-file audiobooks into one evidence set |
| [0067](0067-decoration-equivalence-and-compound-admission.md) | accepted; amended for bracketed identifiers; amended by 0070 and 0096; amendment accepted 2026-12-24; #2992 and #2999 amendments accepted 2026-12-29; #3076 amendment accepted 2027-01-01; #3087 amendment proposed | Elect decoration-equivalent titles; admit one author-prefix compound |
| [0068](0068-latin-combining-mark-work-identity.md) | accepted | Admit Latin combining-mark work identity |
| [0069](0069-audiobook-review-cases-and-terminal-outcomes.md) | accepted; amended by 0089; amendment accepted 2026-12-24 | Form audiobook review cases and caseless terminals |
| [0070](0070-isbn-backed-series-identity.md) | accepted; amendment 1 accepted 2026-12-25 | Format source-attested ISBN identity only for automatic series fill |
| [0071](0071-book-media-guarded-application.md) | accepted; amended by 0108 | Extend guarded application to book-media fields and narrators |
| [0072](0072-explicit-local-transport.md) | accepted; amended for #2109; amendment accepted 2026-12-24; #2370 amendment accepted 2026-12-25; #2852 amendment accepted 2026-12-27 | Admit explicit local HTTP and browser HTTPS |
| [0073](0073-audiobook-decision-qualification.md) | accepted; partly superseded by 0087 and 0093; #2429 amendment accepted 2026-12-25; amended for #2898; #2992 amendment accepted 2026-12-29; #3059 amendment accepted 2026-12-31 | Qualify each audiobook decision tranche separately |
| [0074](0074-headers-only-media-health-facts.md) | accepted; amendment accepted 2026-12-26 | State media health from header facts |
| [0075](0075-independent-evidence-led-titles.md) | accepted; amended 2026-12-25 | Elect ISBN-linked ebook titles independently |
| [0076](0076-dependency-build-provenance.md) | accepted; partly superseded by 0073 and 0087 | Separate dependency build provenance from qualification |
| [0077](0077-owned-responsive-review-reads.md) | accepted; amended for #2117; amendment accepted 2026-12-24 | Own responsive review reads with compact currentness checks |
| [0078](0078-preparation-claim-and-crash-recovery.md) | accepted; amendment 1 accepted 2026-11-26; amendment 2 accepted 2026-12-25; amendment 3 accepted 2026-12-28 | Keep preparation ownership and recover from crashes |
| [0079](0079-supported-title-preservation-and-recovery.md) | accepted | Preserve supported titles and requeue explicit recovery |
| [0080](0080-isbn-evidence-without-image.md) | accepted; amended for #2253 and #2898; #2429 amendment accepted 2026-12-25; #2992 amendment accepted 2026-12-29 | Verify ebook ISBNs without image retrieval |
| [0081](0081-image-owned-reviewer-provisioning.md) | superseded by 0109 | Ship and validate the contained reviewer profile |
| [0082](0082-runtime-activity-facts.md) | accepted; amended by 0108 and 0117 | Reuse Activity facts with exact source witnesses |
| [0083](0083-validated-browse-document-reuse.md) | accepted | Reuse validated browse documents by exact bytes |
| [0084](0084-persisted-attention-facts.md) | accepted; amended by 0108 | Persist which fields need the owner |
| [0085](0085-owner-entered-values-withdrawal-and-reselection.md) | accepted; Amendments 1 to 6 accepted 2026-12-07; Amendments 7 and 8 accepted 2026-12-24; Amendment 9 accepted 2026-12-27; Amendment 10 accepted 2026-12-28; amended by 0105, 0108, 0118 and 0119 | Admit owner-entered values, withdrawal and reselection |
| [0086](0086-deployment-held-setup-claim-token.md) | accepted | Require a deployment-held claim token for the first owner |
| [0087](0087-operation-bound-qualification-authority.md) | accepted; amended by 0108; Amendment 1 accepted 2026-12-27; Amendment 2 accepted 2026-12-28; #2992 amendment accepted 2026-12-29 | Bind qualification authority to permitted operations |
| [0088](0088-carried-recording-admission.md) | accepted; amended by 0104 | Carry an admitted audiobook edition into the next preparation |
| [0089](0089-unmatched-audiobook-research.md) | accepted; amended by 0102; #2220 amendment accepted 2026-12-24 | Search an unmatched audiobook again |
| [0090](0090-hardcover-audio-edition-witness.md) | accepted | Hardcover audio editions witness which recording an audiobook is |
| [0091](0091-decode-browser-responses-and-report-uncertain-writes.md) | accepted | Decode every browser response and report uncertain writes truthfully |
| [0092](0092-keep-the-automatic-decision-abstention-gate.md) | accepted; amended by 0096; language relaxation switched on for empty fields and for an ebook language no source names; #2992 amendment accepted 2026-12-29 | Keep the automatic-decision abstention gate and define the would-admit note |
| [0093](0093-measured-cover-rules-and-current-cover-protection.md) | accepted; amended by 0096; two amendments accepted 2026-12-24; #2385 omnibus and #2329 unwritten cover amendments accepted 2026-12-25; #1418 amendment accepted 2026-12-29 | Choose covers by measured rules, protect fault-free current covers, and keep replaced covers for revert |
| [0094](0094-unconfirmed-current-covers-take-part.md) | accepted; amended by 0093 | Let an unconfirmed current cover take part in cover election |
| [0095](0095-learned-cover-taste-profile.md) | accepted 2026-12-07; amended by 0093 and 0108; amendment accepted 2026-12-24 | Learn the owner's cover taste as a readable profile and let a closed judge verdict choose covers |
| [0096](0096-owner-chosen-work-identity-strictness.md) | accepted; amended by 0108; Duplicates amendment accepted 2026-12-07; amendment accepted 2026-12-24; amended for #2899; #2992 amendment accepted 2026-12-29 | Let the owner choose how strictly title and creator agreement establishes work identity |
| [0097](0097-keep-the-bibliographic-combination-gate.md) | accepted; #2252 amendment accepted 2026-12-24; agreed series amendment accepted 2026-12-27; #3000 amendment accepted 2026-12-29 | Keep the bibliographic combination gate and extend the would-admit note to rich-preview fields |
| [0098](0098-revised-cover-observation-vocabulary.md) | proposed | Revise the cover observation vocabulary and keep observations advisory |
| [0099](0099-qualify-automatic-description-advice.md) | accepted 2026-12-07; superseded by 0115 | Qualify automatic description advice on the owner's decisions before it writes without asking |
| [0100](0100-confine-parser-helpers.md) | accepted 2026-12-07 | Confine parser helpers, and keep parsing where Landlock is missing |
| [0101](0101-reuse-stored-provider-answers.md) | accepted 2026-12-07; #2879 amendment accepted 2026-12-27; amended by 0102, 0108, 0112 and 0113 | Reuse stored provider answers, with live fallback |
| [0102](0102-search-every-finished-book-again.md) | accepted 2026-12-07; link, failed-search and outage-reading amendments accepted; #2684 amendment accepted 2026-12-27; amended by 0111 | Search every finished book again every 90 days |
| [0103](0103-keep-the-library-visit-on-the-server.md) | accepted 2026-12-07 | Keep the owner's Library visit on the server and read New from it |
| [0104](0104-owner-identity-links.md) | accepted 2026-12-07; waiting-change amendment accepted; #2220 amendment accepted 2026-12-24; #2429 amendment accepted 2026-12-25; #2893 amendment accepted 2026-12-27 | Link a work to the record that is its book, and read it through that link |
| [0105](0105-going-back-after-a-write.md) | accepted 2026-12-07; amended by 0107 and 0108 | Go back after a write: clear a field, enter names, and keep a written work's case for 30 days |
| [0106](0106-show-description-formatting.md) | accepted 2026-12-07; amended by 0107 | Show a description's formatting from a closed set of tags |
| [0107](0107-write-description-formatting.md) | accepted 2026-12-07; amendment accepted 2026-12-24 | Write a description's formatting from a closed set of tags |
| [0108](0108-ledger-and-derived-state.md) | accepted; plain-index amendment accepted 2026-12-09; upgrade-on-start amendment accepted 2026-12-11; restore-point, read-back, consent and Resume amendments accepted 2026-12-14; three-stores amendment accepted 2026-12-15; kept-answers and upgrade-notice amendments accepted 2026-12-16; chosen-cover amendment accepted; chosen-description amendment accepted 2026-12-16 and 2026-12-24; reset-step amendment accepted 2026-12-24; no-comparison cover amendment accepted 2026-12-24; hand-edit amendment accepted 2026-12-24; regenerate-on-start and altered-ledger amendments accepted 2026-12-25; amended by 0112; three amendments accepted 2026-12-24; restore-point-time amendment accepted 2026-12-25; #2852 amendment accepted 2026-12-27; #2973 amendment accepted 2026-12-29; #2986 amendment accepted 2026-12-29; #3013 amendment accepted 2026-12-30 | Keep owner state in a ledger, regenerate derived state offline, and keep one record of the owner's answer per field |
| [0109](0109-direct-lab-reviewer-access.md) | accepted; two amendments accepted 2026-12-24; two accepted 2026-12-25 (#2279, #2773), the first changed 2026-12-27 (#2817); amended by 0120; #2973 amendment accepted 2026-12-29 | Replace Codex with direct Anthropic and OpenAI access |
| [0110](0110-qualify-model-families-on-a-private-pack.md) | accepted; #2365 amendment accepted 2026-12-24 | Qualify reviewer model families on a frozen private case pack |
| [0111](0111-look-a-matched-record-up-before-letting-it-go.md) | accepted | Look a matched record up before a search lets it go |
| [0112](0112-keep-the-reviewers-answers.md) | accepted; amended by 0108 and 0113; picture-by-picture amendment accepted 2026-12-27; #2973 amendment accepted 2026-12-29 | Keep the reviewer's answers and reuse them, checked like live ones |
| [0113](0113-keep-downloaded-covers.md) | accepted; amended by 0108 | Keep downloaded covers and reuse them, checked like live ones |
| [0114](0114-tell-a-monitor-when-work-waits-on-the-owner.md) | accepted; #2245 amendment accepted 2026-12-16; amendment accepted 2026-12-24; #2211 amendment accepted 2026-12-24; #2676 amendment accepted 2026-12-27; #2852 amendment accepted 2026-12-27; amended by 0120 | Tell an outside monitor when work waits on the owner |
| [0115](0115-let-automatic-write-the-chosen-advisers-descriptions.md) | accepted; #2354 amendment accepted 2026-12-24; #2771 amendment accepted 2026-12-27; #2973 amendment accepted 2026-12-29 | Let Automatic write the chosen adviser's descriptions without per-model approval |
| [0116](0116-cut-releases-from-main-on-a-temporary-release-branch.md) | accepted | Cut releases from main and tag them on a temporary release branch |
| [0117](0117-keep-activity-facts-in-their-own-file.md) | accepted | Keep Activity facts in their own file |
| [0118](0118-a-genre-list-for-each-library.md) | accepted 2026-12-27; Amendment 1 accepted 2026-12-29 | Give each library a genre list, starting from a shipped one |
| [0119](0119-one-identity-for-each-series.md) | accepted; #3074 amendment accepted 2027-01-01 | Give each series one identity and keep every series a source gives |
| [0120](0120-limit-what-the-reviewer-spends.md) | accepted; amendment accepted 2026-12-28 | Limit what the reviewer spends in a month |
| [0121](0121-count-the-files-on-a-mount.md) | accepted 2026-12-27; amendment accepted 2026-12-28 | Count the book files on a mount beside Audiobookshelf's lists |
