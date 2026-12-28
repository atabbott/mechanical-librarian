"""Bootstrap holds wiring and entry points only, and cannot regrow unnoticed.

The composition root once shrank to about 2,000 lines (#660) and regrew past
5,000 because each feature put its behaviour there. This ratchet makes every
such growth an edit to this file in the same PR. It fails when a bootstrap
module's ncnc size passes its CEILING or sits more than SLACK under it, a
non-entry module's def count differs from DEF_COUNT, a non-entry module gains
a class with a method in any listed form or a def over the length bound
outside RESIDUAL, an outermost RESIDUAL key's span passes its pin or sits more
than SPAN_SLACK under it, a bootstrap module is added, a Python module sits
outside the layer packages, or composition passes REVIEWED_NCNC + REVIEW_BAND.

The test checks that these constants agree with the code, not the direction
of an edit. Which edits are acceptable is a review rule (AGENTS.md, "Code
economy"):
- lowering is always allowed;
- raising a span, CEILING or DEF_COUNT is allowed for straight-line wiring,
  stated in the PR body;
- adding a RESIDUAL key or a bootstrap module, adding decisions or closures
  where the layering allows them in application, or raising REVIEWED_NCNC or
  REVIEW_BAND needs the owner's instruction, quoted in the PR body;
- a split keeps only pieces over 60 lines as keys, and the outermost spans of
  the pieces that stay keys sum to at most the old span plus 25 per new key,
  with the decision and nested-def sums that `scripts/measure_bootstrap.py`
  reports not growing.

REVIEWED_NCNC is composition's size at the owner's last review. A stage of the
composition-root refactor lowers it by exactly that stage's own net change to
composition, so growth nobody reviewed carries over; only an owner review sets
it to the measured size.
"""

from __future__ import annotations

import ast
import io
import tokenize
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path

import pytest
from scripts.measure_bootstrap import measure_tree

from tests.architecture.test_import_boundaries import ALLOWED

PACKAGE_ROOT = Path(__file__).parents[2] / "src" / "mechanical_librarian"
BOOTSTRAP_ROOT = PACKAGE_ROOT / "bootstrap"
ROOT_MODULES = {"__init__.py", "__main__.py", "_version.py"}
MAX_FUNCTION_LINES = 60
SPAN_SLACK = 2
SLACK = 10

# Child, probe and container entry points stay in bootstrap by design. They
# are exempt from the construct rules but pinned by ncnc size.
ENTRY_POINTS = {
    # The four parser children each gained one import and one call when
    # confinement moved into adapters/child_confinement.py; the cover child
    # shrank because its own network filter moved there. The EPUB and audio
    # children's resource limits and parent guard moved there too (#2369).
    "audio_child.py": 216,
    # Three lines answer pixels past the address-space limit as oversized.
    "cover_child.py": 119,
    # Seven lines since #751 reads a Kindle header as a capability of this
    # child: two imports, the widened report type and one dispatch to the
    # adapter reader (straight-line wiring, no decision of its own).
    "epub_child.py": 606,
    "probe_shim.py": 70,
    # 107 since #2040 wired regenerate-derived, its upgrade notice and the
    # question check into the container entry point (owner raised, 2026-11-26).
    # 98 since #2056 stopped creating the reviewer directory. 112 since #2163
    # runs the index update on every start and serves the waiting page when it
    # cannot go ahead: two imports, the grace constant, one call and one
    # dispatch (straight-line wiring). 113 since #2155 passes the command's
    # configuration callable to the run on start (one straight-line line).
    # 114 since #2202 sets stores of another schema aside after the upgrade:
    # one import and one call (straight-line wiring). 121 since #2156 hands
    # the upgrade and the waiting page to wait_for_upgrade, which gives a
    # reset's confirmation one more attempt: one import, the store named once
    # and two lambdas (straight-line wiring).
    # 145 since #2379 prints one line instead of a traceback for unreadable
    # settings, an unrecognised volume and a /data the container's user does
    # not own: imports, four except clauses, one exception class and the
    # volume check's try (the lines live in interfaces/cli/regenerate.py).
    # 163 since #2462 also starts the server through start_rebuilding_refused,
    # which holds the rebuild's decisions in application: four imports, the
    # server start named as its own function and one call with two lambdas
    # (straight-line wiring; two import lines are shared with #2379).
    # 166 since #2370 prints a refused compose.yaml variable's own line: one
    # import and one except clause (straight-line wiring).
    # 168 since #2769 samples the clock before the upgrade, so a clock step
    # during it is seen by the restore point's first check: one import and
    # one call (straight-line wiring).
    # 175 since #2769 renews set-aside copies after a clock step before the
    # start deletes old ones: the watcher's import wrapped over four lines and
    # the set-aside call over five, for one more name and one parameter
    # (straight-line wiring).
    "container.py": 175,
    # 115 since the probe reads the store-mode bootstrap from the container's
    # variables when no file is mounted: two imports, the resolver's import
    # wrapped over four lines, and one parameter (straight-line wiring).
    "container_health.py": 115,
}
CEILING = {
    "__init__.py": 8,
    # 3243 since #1363's Put back wired the retained store into the cover
    # write and the owner check, and the coalesced scan request into each
    # guarded application: straight-line construction and keyword arguments.
    # The currentness check also skips a retained source, whose original is
    # in the retained store only (one import). 3245 since #1363's activation
    # passed the two Current covers settings into the cover preferences. 3250
    # since #1355 passed each generation's Book matching alignment to the
    # review application: one keyword argument per mode, straight-line wiring.
    # 3286 since #1372 wired the taste profile build service into the
    # preparation runner's background lane and both review applications, and
    # passed its daily limit to reviewer access: construction and keywords,
    # with its artifact store opened on first read, and its lane's repository
    # leased and closed when the supervisor stops. 3302 since #1372 PR 1c
    # bound the Codex taste build like description advice: one binding and
    # its guarded runner, one import line each and one keyword argument.
    # 3312 since #1385 shared one live owner verifier across a store
    # activation's generations: one holder, its seed, three bound methods and
    # one keyword argument, plus the offline store's purge refusal.
    # 3350 since #1064 opened the provider-response store beside the recovery
    # store, closed it on stop, and passed it and each adapter's reuse binding
    # through the report and retry constructors: imports and keyword arguments.
    # 3354 since #1385's sign-out refusal (2026-11-15): the offline store
    # refuses signing out other browsers too.
    # 3367 since #1336 opened the write plan's export reader beside the
    # permission reader: one more query-only projection, its window and close,
    # and one keyword argument at each review application. 3368 since #1494
    # passed the recovery store's answered sources to the throttling read: one
    # argument. 3370 since #1523 passed the scan's time to admission: one
    # parameter and one argument. 3427 since #1477 composed each generation's
    # owner search: one constructor of the service on the pipeline's own pacers
    # and adapter factory, the pacers built once and passed to the pipeline,
    # and one keyword argument at each review application; and kept owner
    # search's hourly counts on the activation, one argument to each service.
    # 3486 since #1372 PR 4 wired the taste judge: one constructor of the
    # judge service, one opener that binds the cover authority to the lane's
    # repository, the two lanes passed to CoverTasteBackground, and one
    # keyword argument for the judge's daily limit. 3487 since #1372 PR 4b
    # passed that limit to the taste profile read: one keyword argument. 3494
    # since #2024 passed the pipeline's catalogue schema admission to each
    # catalogue open: one constructor, one import and one keyword argument.
    # 3503 since #2033 closes the pipeline's two private stores when its
    # composition fails: one ExitStack around the body and the re-wraps
    # its indent forced (owner's instruction, 2026-11-24). 3276 since #2056
    # removed Codex: its sign-in manager, lease, bindings and runners. 3278
    # since #1342 passed each mount's service path to both review
    # applications: one keyword argument line each, straight-line wiring.
    # 3296 since #2097 wired the Anthropic and OpenAI adapters: two imports,
    # the lab factory keyword and the description identity's lab profile.
    # 3305 since #2122 gated the Activity projector on admission: one
    # parameter on each opener, the history reader's argument, and in each
    # mode one Event, its reader keyword and its admit keyword. 3308 since
    # #1353 passed the scheduled search's two marks and its refresh flag to
    # the report service: one keyword argument line each, straight-line wiring.
    # 3314 since #2115 handed the process's document store to the store
    # generation's repository (one keyword, wrapped over three lines) and, in
    # file mode, created one and passed it to the root and its Activity
    # readers: straight-line wiring. 3316 since #2116 marked the store
    # generation's repository and file mode's root as the request connection:
    # one keyword argument line each. 3334 since #2150 opens the
    # reviewer-answer store beside the provider-answer store and passes it to
    # the three reviewer tasks: straight-line wiring. 3364 since #2151 opens
    # the cover-download store beside them and in each web generation for
    # Find this book, passes it to the observer and the preview, and closes
    # it: straight-line wiring. 3398 since #2163 moved the server's listener
    # loading into _review_listener, shared with serve_upgrade_waiting, which
    # serves the upgrade waiting page on the same listener: one import, one
    # helper and one server, no decision added. The helper returns the
    # loaded bootstrap itself, so the server picks store mode by whether one
    # was loaded, as before, rather than by its type. 3400 since #2187 asks
    # both served generations to delete the restore point after 30 days: one
    # keyword each, no decision added. 3404 since #2208 hands both served
    # generations' provider recovery rows to status: one keyword each. 3390
    # since #2225 moved the description identity to application. 3391 since
    # #2289 passes the cover observer's readiness to the stages: one keyword.
    # 3258 since #1700 built file mode's generation with the store's builder,
    # _compose_review_generation, instead of its own copy. Then +3 since
    # #2432 passes each source's Retry-After hold to the stages and the
    # recovery activation: one import and two keywords, no decision added.
    # Then +17 since #2156 builds a reset's confirmation for the waiting page from
    # the listener's owner password, stops the server through the dispatcher
    # and returns the confirmed digest, in serve_upgrade_waiting: three
    # imports, one constructor call, the dispatcher named once and one
    # return. It adds three conditional expressions, which the measure does
    # not count as decisions: the hash file in file mode or none in store
    # mode, a reset's confirmation or the plain reason as the page, and the
    # confirmed digest or None as the return. It also adds one closure, the
    # lambda that stops the server through the dispatcher. Each picks or
    # passes a value already decided elsewhere, so we count them as wiring.
    # Then +12 since #2108 names the Activity facts file in the private
    # directory and closes it where it is owned: the activation's close, the
    # generation's own file when no activation holds one, and store mode's
    # close once served.
    # Then +12 since #2386's _file_mode_configuration names a missing file for
    # the four by-hand commands and #2380 opens review-activity's recovery
    # store read-only: one helper, one keyword (straight-line wiring). Then
    # -15 since #2588 removed _store_first_preparation: the store answers itself.
    # Then +1 since #2652 passes the pacers' hold reader to a recovery retry:
    # one keyword (straight-line wiring). Then +9 since #2418 binds each
    # library's Audiobookshelf ID for the consent check and marks the
    # Settings a process starts with: one call and a keyword per generation.
    # Then +4 since #751 composes the Kindle header inspector beside the EPUB
    # one: one import and one keyword.
    # Then +6 since #2773 passes the two daily limits to reviewer access and
    # wraps the background wake in application's resume: two keywords, one
    # import, one call (wiring). Then +6 since #2277 builds the kept cover
    # observations once beside the reviewer-answer store and passes them to
    # the comparisons: one import and one construction (wiring).
    # 3282 since #2852 moved the listener's Uvicorn configuration to
    # infrastructure, shared by both modes' servers and the start's page.
    # 3284 since #2278 settles the charges the last stop left open at each
    # start: one call per start.
    # Then +20 since #1344 constructs each generation's file census from the
    # mount walk, its store and the catalogue: three imports and one
    # constructor call (straight-line wiring). Then +4 since #1344 hands it
    # the size-tied file hash: one import and one keyword.
    # Then +1 since #2278 gives the cover reviewer its owner dispatch: one
    # partial (wiring).
    "composition.py": 3309,
    **ENTRY_POINTS,
}
DEF_COUNT = {
    "__init__.py": 1,
    # 111 since #1372's _compose_cover_taste, a one-call constructor; 113
    # since PR 1c's Codex taste binding and its runner; 114 since #1385's
    # _OfflineSessionStore.end_review_sessions_except; 115 since #1385's
    # sign-out refusal, _OfflineSessionStore.end_other_review_sessions
    # (2026-11-15); 116 since #1477's _compose_owner_search, a one-call
    # constructor; 118 since #1372 PR 4's _compose_cover_taste_judge and
    # _open_cover_taste_repository, one-call constructors. 103 since #2056
    # removed the Codex bindings, runners and lease. 105 since #2163's
    # _review_listener and serve_upgrade_waiting. 104 since #2225 moved the
    # description identity to application. 103 since #1700 shared one
    # generation builder between the store and file modes. 104 since #2108's
    # _StoreRuntimeActivation.close, which closes the Activity facts file.
    # 105 since #2386's _file_mode_configuration, a one-call helper; 104 since
    # #2588 removed one.
    "composition.py": 104,
}
# Set to the measured size only by an owner review; lowered by a refactor
# stage's own net change; raised only on the owner's instruction.
REVIEWED_NCNC = 3204
REVIEW_BAND = 300
REVIEWED_MODULE = "composition.py"
_C = "composition.py::"
# The residual the composition-root refactor (stages 1-5, through #1682)
# left. Each key stays in bootstrap for the reason beside it; a later change
# that moves one out deletes its key. Outermost keys carry their span; keys
# nested inside another key carry None (their growth shows in the outermost
# span).
RESIDUAL: dict[str, int | None] = {
    # Builds a store generation at setup completion or a Settings change and
    # swaps it in; it calls compose_store_runtime_generation, so it stays here.
    # 121 since #1385 gave it the live owner verifier its generations share.
    # 123 since #1477 gave it the owner search limits its generations share.
    # 119 since #2056 removed its Codex sign-in manager. 121 since #2108
    # names its Activity facts file in the private directory, over three
    # lines. 125 since it closes that file once its generations have closed.
    _C + "_StoreRuntimeActivation": 125,
    # Builds each configured library's Audiobookshelf target, capability
    # observer and guarded application from adapters: construction only.
    # 103 since #2418 binds the configured library IDs for the consent check,
    # with a keyword for the starting Settings: wiring, no decision added.
    _C + "compose_continuous_guarded_application": 103,
    # Report composer shared by the CLI, run_batch and the review pipeline;
    # builds the target reader, artifact store and provider adapters per call.
    # 187 since #1064 binds each provider factory to the response store.
    # 190 since #1353 passes the scheduled search's two marks and refresh flag.
    # 195 since #2151 passes the observer the cover-download store and the
    # same refresh flag. 198 since #751 passes the Kindle header inspector.
    _C + "run_metadata_report_loaded": 198,
    # Chooses an adapter class per provider configuration; needs the adapters.
    # 107 since #1064 passes each adapter its response reuse.
    _C + "_metadata_provider": 107,
    # Binds adapter-typed callbacks (SQLite repositories, Audiobookshelf reader)
    # into ReviewPipelineStages; the stage logic moved to application in stage 4.
    # 202 since #1372 passed the taste build's wake as the background lane;
    # 203 since it leases that lane's repository and closes it on stop; 216
    # since #1064 opens the provider-response store and closes it on stop;
    # 217 since #1523 passes the scan's time to admission; 219 since #1477
    # accepts the generation's pacers its owner search shares; 236 since
    # #1372 PR 4 passes the taste judge beside the build as the background
    # lane and opens the lane's repository with the cover authority bound;
    # 240 since #2024 builds one catalogue schema admission and passes it to
    # each catalogue open: one constructor and one keyword argument; 251
    # since #2033 closes both private stores when composition fails: one
    # ExitStack around the body, no new decision, and the lines its indent
    # re-wrapped (owner's instruction, 2026-11-24). 262 since #2150 opens and
    # closes the reviewer-answer store and passes it to three stages: wiring.
    # 271 since #2151 opens and closes the cover-download store the same way
    # and passes it to the report composer: wiring. 272 since #2289 passes
    # the cover observer's readiness to the stages: one keyword. 273 since
    # #2432 passes each source's Retry-After hold to the stages: one keyword.
    # 276 since #2773 wraps the background wake in application's resume of
    # the descriptions a daily limit left: one call (wiring). 281 since #2277
    # builds the kept cover observations once beside that store: one
    # construction (wiring).
    _C + "create_review_pipeline": 281,
    # Wires recovery to the built pipeline; catches an adapter error type.
    # 96 since #1064 passes the response store to the retry constructor. 97
    # since #2432 passes each source's Retry-After hold to the activation. 98
    # since #2652 passes the same reader to the retry resolver: one keyword.
    _C + "_provider_recovery_wiring": 98,
    # CLI entries: each opens its own stores and adapters for one command and
    # shapes the result for the CLI (the CLI projections A-U4 kept).
    # run_batch also checks its manifest against configuration and catalogue.
    _C + "run_catalogue": 70,
    _C + "run_batch": 125,
    # 102 since #2056 stopped closing a Codex reviewer it no longer opens.
    _C + "run_cover_review": 102,
    # Build the whole store and setup runtimes from adapters (wiring kept by
    # A-U4); a feature split of composition is A-U6, deferred to stage 7.
    # 247 since #1372 passed the taste build service to the review application.
    # 253 since #1385 read the owner verifier from the activation's holder.
    # 256 since #1336 passed the write plan's export reader to it.
    # 266 since #1477 built the pacers once for the pipeline and the owner
    # search, and passed the owner search to it. 267 since #1477 passed it the
    # activation's owner search limits. 262 since #2056 removed Codex. 263
    # since #1342 passed the mounts' service paths to it. 266 since #2122
    # gated its Activity projector on admission: one Event and two keywords.
    # 269 since #2115 handed the activation's document store to its
    # repository: one keyword, wrapped over three lines. 270 since #2116
    # marked that repository as the request connection: one keyword. 279
    # since #2151 opens the cover-download store for its owner search, passes
    # it, and closes it with the generation. 280 since #2187 asks it to delete
    # the restore point after 30 days: one keyword. 281 since #2208 hands
    # status the provider recovery rows: one keyword. 97 since #1700 moved
    # the generation's body to _compose_review_generation, shared with file
    # mode: what stays opens the store and reads its settings. 93 since
    # #2588 asks the store itself whether this is the first preparation. 94
    # since #2418 says whether it composes the starting Settings: one keyword.
    # 96 since #2278 settles cut-off charges when it activates the starting
    # Settings: one call and its comment.
    _C + "compose_store_runtime_generation": 96,
    # One generation's pipeline, guarded writes, Activity readers and review
    # application over an open repository, for the store and the configuration
    # file alike; all adapter construction (#1700, owner's instruction,
    # 2026-12-24). 230 since #2108 names the Activity facts file when no
    # activation holds one, and that generation owns it: one keyword. 237
    # since #2418 passes whether it composes the starting Settings on to the
    # guarded application: one parameter and one keyword. 251 since #1344
    # constructs the generation's file census: one constructor call. 252
    # since #1344 hands it the size-tied file hash: one keyword.
    _C + "_compose_review_generation": 252,
    # 136 since #2056 removed the setup generation's Codex sign-in.
    _C + "_compose_setup_runtime_generation": 136,
    # Server entry. Its file branch reads the configuration file's
    # credentials, settings and password and builds its generation with
    # _compose_review_generation (#1700); A-U4 had left it a copy.
    # 360 since #1372 passed the taste build service to the review application.
    # 363 since #1336 passed the write plan's export reader to it.
    # 373 since #1477 built the pacers once and passed the owner search to it.
    # 375 since #2122 gated its Activity projector on admission: one Event
    # and two keywords. 380 since #2115 created file mode's one document
    # store and passed it to the root and its Activity readers: one
    # constructor and two keywords. 381 since #2116 marked file mode's root
    # as the request connection: one keyword. 388 since #2151 opens file
    # mode's cover-download store for its owner search, passes it, and closes
    # it with the generation. 368 since #2163 moved its listener loading
    # into _review_listener. 369 since #2187 asks file mode's generation to
    # delete the restore point after 30 days: one keyword. 370 since #2208
    # hands status the provider recovery rows: one keyword. 189 since #1700
    # shares the store's generation builder. 191 since #2108 closes store
    # mode's activation, and its Activity facts file, once served. 167 since
    # #2852 serves file mode with _serve_runtime_dispatcher too. 169 since #2278
    # settles file mode's cut-off charges at start: one call.
    _C + "run_review_server": 169,
    # Opens the cover artifact store and binds the SQLite repository's cover
    # hooks to CoverConsiderationService; both are adapter calls. 84 since
    # #1363 passed the Current covers settings as two keyword arguments. 79
    # since #2150 passes the reviewer-answer store to the service.
    _C + "_compose_cover_considerations": 80,
    # Fail-closed session store for run_cover_review, its only user; the
    # optional move to application was not taken (A-U4). 43 since #1385's
    # end_review_sessions_except refusal; 48 since #1385's sign-out refusal,
    # end_other_review_sessions (2026-11-15).
    _C + "_OfflineSessionStore": 48,
}

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_BINDERS = {
    "property",
    "classmethod",
    "staticmethod",
    "cached_property",
    "partialmethod",
    "partial",
    "MethodType",
}
_PERMITTED_DUNDERS = {"__slots__", "__match_args__"}
_LAYOUT = {
    tokenize.COMMENT,
    tokenize.NL,
    tokenize.NEWLINE,
    tokenize.INDENT,
    tokenize.DEDENT,
    tokenize.ENCODING,
    tokenize.ENDMARKER,
}


# Measurement ---------------------------------------------------------------


def ncnc(source: str) -> int:
    """Lines covered by a non-layout token's start-to-end span, blank ones out.

    A multi-line string covers every line it spans; whitespace-only lines
    inside it do not count. Docstrings count.
    """
    lines = source.splitlines()
    covered: set[int] = set()
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type not in _LAYOUT:
            covered.update(range(token.start[0], token.end[0] + 1))
    return sum(1 for number in covered if lines[number - 1].strip())


def _lambda_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            targets, value = statement.targets, statement.value
        elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
            targets, value = [statement.target], statement.value
        else:
            continue
        if any(isinstance(node, ast.Lambda) for node in ast.walk(value)):
            for target in targets:
                names.update(
                    node.id for node in ast.walk(target) if isinstance(node, ast.Name)
                )
    return names


def def_count(source: str) -> int:
    tree = ast.parse(source)
    defs = sum(isinstance(node, _FUNCTIONS) for node in ast.walk(tree))
    return defs + len(_lambda_names(tree))


def _module_functions(tree: ast.Module) -> set[str]:
    defined = {node.name for node in tree.body if isinstance(node, _FUNCTIONS)}
    return defined | _lambda_names(tree)


def _span(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> int:
    first = min([value.lineno for value in node.decorator_list] + [node.lineno])
    assert node.end_lineno is not None
    return node.end_lineno - first + 1


def _name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript):
        return _name(node.value)
    if isinstance(node, ast.Call):
        return _name(node.func)
    return ""


def _is_docstring_or_pass(statement: ast.stmt) -> bool:
    return isinstance(statement, ast.Pass) or (
        isinstance(statement, ast.Expr)
        and isinstance(statement.value, ast.Constant)
        and isinstance(statement.value.value, str)
    )


def _is_stub(statement: ast.stmt) -> bool:
    if not isinstance(statement, _FUNCTIONS):
        return False
    body = list(statement.body)
    if body and _is_docstring_or_pass(body[0]) and isinstance(body[0], ast.Expr):
        body = body[1:]
    if not body:
        return True
    if len(body) != 1:
        return False
    only = body[0]
    return (
        isinstance(only, ast.Pass)
        or (
            isinstance(only, ast.Expr)
            and isinstance(only.value, ast.Constant)
            and only.value.value is Ellipsis
        )
        or (
            isinstance(only, ast.Raise)
            and only.exc is not None
            and _name(only.exc) == "NotImplementedError"
        )
    )


def _value_nodes(value: ast.AST) -> Iterator[ast.AST]:
    """Every node in a value, skipping `default_factory=` inside `field(...)`."""
    stack = [value]
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, ast.Call) and _name(node.func) == "field":
            stack.append(node.func)
            stack.extend(node.args)
            stack.extend(
                keyword.value
                for keyword in node.keywords
                if keyword.arg != "default_factory"
            )
        else:
            stack.extend(ast.iter_child_nodes(node))


def _carries_behaviour(value: ast.expr | None, callables: set[str]) -> bool:
    """A class attribute whose value is, or builds, a callable member."""
    if value is None:
        return False
    for node in _value_nodes(value):
        if isinstance(node, ast.Lambda):
            return True
        if isinstance(node, ast.Name) and node.id in callables:
            return True
        if isinstance(node, ast.Call) and _name(node.func) in _BINDERS:
            return True
    return False


def _forbidden_target(target: ast.expr) -> bool:
    return any(
        isinstance(node, ast.Name)
        and node.id.startswith("__")
        and node.id.endswith("__")
        and node.id not in _PERMITTED_DUNDERS
        for node in ast.walk(target)
    )


def _init_binds_behaviour(init: ast.FunctionDef, callables: set[str]) -> bool:
    for node in ast.walk(init):
        if node is init:
            continue
        if isinstance(node, (*_DEFS, ast.Lambda)):
            return True
        if isinstance(node, ast.Name) and node.id in callables:
            return True
        if isinstance(node, ast.Call) and _name(node.func) == "MethodType":
            return True
    return False


def _permitted_class(node: ast.ClassDef, functions: set[str]) -> bool:
    if any(_name(decorator) != "dataclass" for decorator in node.decorator_list):
        return False
    protocol = any(_name(base) == "Protocol" for base in node.bases)
    # A Name of a def in this class body (an `__init__` or a Protocol stub) is
    # as much a method alias as a module function.
    callables = functions | {
        statement.name for statement in node.body if isinstance(statement, _FUNCTIONS)
    }
    inits = 0
    for statement in node.body:
        if _is_docstring_or_pass(statement):
            continue
        if isinstance(statement, ast.AnnAssign):
            if _forbidden_target(statement.target) or _carries_behaviour(
                statement.value, callables
            ):
                return False
            continue
        if isinstance(statement, ast.Assign):
            if any(_forbidden_target(target) for target in statement.targets):
                return False
            if _carries_behaviour(statement.value, callables):
                return False
            continue
        if isinstance(statement, ast.FunctionDef) and statement.name == "__init__":
            inits += 1
            if statement.decorator_list or _init_binds_behaviour(statement, callables):
                return False
            continue
        if protocol and _is_stub(statement):
            continue
        return False
    return inits <= 1


def _module_level_bindings(tree: ast.Module, module: str) -> dict[str, int]:
    """`A.run = ...`, `setattr(A, ...)` on a module class, and 3-argument type()."""
    classes = {node.name for node in ast.walk(tree) if isinstance(node, ast.ClassDef)}
    found: dict[str, int] = {}
    for node in ast.walk(tree):
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets = [node.target]
        for target in targets:
            for part in ast.walk(target):
                if (
                    isinstance(part, ast.Attribute)
                    and isinstance(part.value, ast.Name)
                    and part.value.id in classes
                ):
                    found[f"{module}::<{part.value.id}.{part.attr} =>"] = 1
        if isinstance(node, ast.Call):
            callee = _name(node.func)
            if (
                callee == "setattr"
                and node.args
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id in classes
            ):
                found[f"{module}::<setattr {node.args[0].id}>"] = 1
            if (
                isinstance(node.func, ast.Name)
                and callee == "type"
                and len(node.args) == 3
            ):
                found[f"{module}::<type() at {node.lineno}>"] = 1
    return found


def violations(source: str, module: str) -> dict[str, int]:
    """Every behaviour-bearing class and over-long def: qualname -> span."""
    tree = ast.parse(source)
    functions = _module_functions(tree)
    found: dict[str, int] = {}

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, _FUNCTIONS):
                qualname = prefix + child.name
                if _span(child) > MAX_FUNCTION_LINES:
                    found[f"{module}::{qualname}"] = _span(child)
                visit(child, qualname + ".")
            elif isinstance(child, ast.ClassDef):
                qualname = prefix + child.name
                if not _permitted_class(child, functions):
                    found[f"{module}::{qualname}"] = _span(child)
                visit(child, qualname + ".")
            else:
                visit(child, prefix)

    visit(tree, "")
    found.update(_module_level_bindings(tree, module))
    return found


def is_nested(key: str, keys: Iterable[str]) -> bool:
    """Whether another key is an enclosing qualname of this one."""
    module, _, qualname = key.partition("::")
    parts = qualname.split(".")
    enclosing = {f"{module}::{'.'.join(parts[:n])}" for n in range(1, len(parts))}
    return bool(enclosing & set(keys))


# Rules, as pure functions so the controls exercise the same code ------------


def ceiling_problems(sizes: Mapping[str, int], ceiling: Mapping[str, int]) -> list[str]:
    problems = []
    for module, size in sorted(sizes.items()):
        allowed = ceiling.get(module, 0)
        if size > allowed:
            problems.append(f"{module}: {size} ncnc > CEILING {allowed}")
        elif allowed - size > SLACK:
            problems.append(f"{module}: CEILING {allowed} stale ({size} ncnc)")
    return problems


def def_count_problems(
    measured: Mapping[str, int], pinned: Mapping[str, int]
) -> list[str]:
    return [
        f"{module}: {count} defs != DEF_COUNT {pinned.get(module, 0)}"
        for module, count in sorted(measured.items())
        if count != pinned.get(module, 0)
    ]


def residual_problems(
    found: Mapping[str, int], residual: Mapping[str, int | None]
) -> list[str]:
    problems = [
        f"unlisted: {key} (span {found[key]})"
        for key in sorted(found.keys() - residual.keys())
    ]
    problems += [
        f"gone, delete it: {key}" for key in sorted(residual.keys() - found.keys())
    ]
    for key in sorted(found.keys() & residual.keys()):
        pin, span = residual[key], found[key]
        if is_nested(key, found):
            if pin is not None:
                problems.append(f"nested: {key} pin must be None")
        elif pin is None:
            problems.append(f"outermost: {key} needs its span ({span})")
        elif span > pin:
            problems.append(f"grew: {key} {span} > {pin}")
        elif pin - span > SPAN_SLACK:
            problems.append(f"stale: {key} pin {pin}, measured {span}")
    return problems


def review_band_problems(size: int, reviewed: int, band: int) -> list[str]:
    if size > reviewed + band:
        return [
            f"{REVIEWED_MODULE}: {size} ncnc > REVIEWED_NCNC {reviewed} + "
            f"REVIEW_BAND {band}: owner review required; do not raise without "
            "the owner's instruction"
        ]
    return []


def layout_problems(paths: Iterable[str]) -> list[str]:
    problems = []
    for path in sorted(paths):
        parts = path.split("/")
        if len(parts) == 1:
            if path not in ROOT_MODULES:
                problems.append(f"{path}: module outside the layer packages")
        elif parts[0] not in ALLOWED:
            problems.append(f"{path}: module outside the layer packages")
    return problems


# The tree ------------------------------------------------------------------


def _modules() -> dict[str, str]:
    return {
        path.relative_to(BOOTSTRAP_ROOT).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(BOOTSTRAP_ROOT.rglob("*.py"))
    }


def test_every_package_module_is_under_a_layer() -> None:
    paths = [
        path.relative_to(PACKAGE_ROOT).as_posix() for path in PACKAGE_ROOT.rglob("*.py")
    ]
    assert layout_problems(paths) == []


def test_bootstrap_module_set_is_closed() -> None:
    modules = sorted(_modules())
    assert modules == sorted(CEILING)
    assert sorted(DEF_COUNT) == [m for m in modules if m not in ENTRY_POINTS]


def test_bootstrap_sizes_hold_their_ncnc_ceilings() -> None:
    sizes = {module: ncnc(source) for module, source in _modules().items()}
    assert ceiling_problems(sizes, CEILING) == []


def test_bootstrap_def_counts_are_exact() -> None:
    measured = {
        module: def_count(source)
        for module, source in _modules().items()
        if module not in ENTRY_POINTS
    }
    assert def_count_problems(measured, DEF_COUNT) == []


def test_bootstrap_gains_no_behaviour_and_residual_holds_its_spans() -> None:
    found: dict[str, int] = {}
    for module, source in _modules().items():
        if module not in ENTRY_POINTS:
            found.update(violations(source, module))
    assert residual_problems(found, RESIDUAL) == []


def test_composition_is_within_its_review_band() -> None:
    size = ncnc((BOOTSTRAP_ROOT / REVIEWED_MODULE).read_text(encoding="utf-8"))
    assert review_band_problems(size, REVIEWED_NCNC, REVIEW_BAND) == []


def test_measure_bootstrap_agrees_with_the_ratchet_spans() -> None:
    """The split rule reads `scripts/measure_bootstrap.py`, so it may not drift."""
    shapes = measure_tree(BOOTSTRAP_ROOT)
    for module, source in _modules().items():
        for key, span in violations(source, module).items():
            if "::<" not in key:
                assert shapes[key]["span"] == span, key


# Controls ------------------------------------------------------------------


def _lines(count: int, indent: str = "    ") -> str:
    return "".join(f"{indent}value_{index} = {index}\n" for index in range(count))


def _flagged(source: str) -> set[str]:
    return {key.split("::", 1)[1] for key in violations(source, "probe.py")}


@pytest.mark.parametrize(
    ("source", "flagged"),
    [
        # From the stage-1 probe.
        pytest.param("class A:\n    def run(self):\n        pass\n", True, id="method"),
        pytest.param(
            "from dataclasses import dataclass\n"
            "@dataclass\nclass A:\n    '''Doc.'''\n    x: int\n    y: str = 'a'\n",
            False,
            id="dataclass-fields",
        ),
        pytest.param(
            "@dataclass\nclass A:\n    x: int\n    def __init__(self, x):\n"
            "        self.x = x\n",
            False,
            id="init-only",
        ),
        pytest.param(
            "@dataclass\nclass A:\n    x: int\n    @classmethod\n"
            "    def build(cls):\n        return cls(1)\n",
            True,
            id="dataclass-classmethod",
        ),
        pytest.param(
            "class A:\n    @staticmethod\n    def __init__():\n        pass\n",
            True,
            id="decorated-init",
        ),
        pytest.param(
            "class P(Protocol):\n    def run(self) -> None: ...\n"
            "    def stop(self) -> None:\n        '''Doc.'''\n"
            "        raise NotImplementedError\n",
            False,
            id="protocol-stub",
        ),
        pytest.param(
            "class P(typing.Protocol):\n    def run(self) -> int:\n        return 1\n",
            True,
            id="protocol-body",
        ),
        pytest.param(
            "class T(TypedDict, total=False):\n    a: int\n    b: str\n",
            False,
            id="typeddict",
        ),
        pytest.param(
            "class T(TypedDict):\n    a: int\n    def m(self):\n        return 1\n",
            True,
            id="typeddict-with-method",
        ),
        pytest.param("class E(Exception):\n    pass\n", False, id="bodyless-exception"),
        pytest.param(
            "class S(ctypes.Structure):\n    _fields_ = [('a', ctypes.c_int)]\n",
            False,
            id="ctypes-structure",
        ),
        pytest.param(
            "class A:\n    def __init__(self):\n        pass\n"
            "    start = status = __init__\n",
            True,
            id="alias-in-class",
        ),
        pytest.param(
            "def helper(self):\n    return 1\nclass A:\n    run = helper\n",
            True,
            id="alias-module-function",
        ),
        pytest.param(
            "class A:\n    run = property(lambda self: 1)\n", True, id="lambda-in-call"
        ),
        pytest.param(
            "class A:\n    run: Callable[[], int] = lambda self: 1\n",
            True,
            id="annotated-lambda",
        ),
        pytest.param(
            "class A:\n    run = staticmethod(print)\n", True, id="descriptor-factory"
        ),
        pytest.param(
            "class A:\n    class B:\n        x: int\n", True, id="nested-class"
        ),
        pytest.param(
            "def f():\n    class A:\n        def run(self):\n            pass\n",
            True,
            id="class-in-function",
        ),
        pytest.param("def f():\n" + _lines(59), False, id="def-60-lines"),
        pytest.param("@decorator\ndef f():\n" + _lines(59), True, id="decorated-61"),
        # Revision 3: new evasion forms.
        pytest.param(
            "class A:\n    def __init__(self):\n        def run():\n"
            "            return 1\n        self.run = run\n",
            True,
            id="def-in-init",
        ),
        pytest.param(
            "class A:\n    def __init__(self):\n        self.run = lambda: 1\n",
            True,
            id="lambda-in-init",
        ),
        pytest.param(
            "import types\nclass A:\n    def __init__(self, f):\n"
            "        self.run = types.MethodType(f, self)\n",
            True,
            id="methodtype-in-init",
        ),
        pytest.param(
            "def helper():\n    return 1\nclass A:\n    def __init__(self):\n"
            "        self.run = helper\n",
            True,
            id="module-function-in-init",
        ),
        pytest.param(
            "class A:\n    def __init__(self):\n        pass\n"
            "    def __init__(self, x):\n        self.x = x\n",
            True,
            id="duplicate-init",
        ),
        pytest.param(
            "@functools.total_ordering\nclass A:\n    x: int\n",
            True,
            id="class-decorator",
        ),
        pytest.param(
            "def f(self):\n    return 1\nclass A:\n    x: int\nA.run = f\n",
            True,
            id="assign-class-attribute",
        ),
        pytest.param(
            "def f(self):\n    return 1\nclass A:\n    x: int\nsetattr(A, 'run', f)\n",
            True,
            id="setattr-class",
        ),
        pytest.param("B = type('A', (), {'run': print})\n", True, id="three-arg-type"),
        pytest.param("class A:\n    __call__ = print\n", True, id="dunder-assign"),
        pytest.param(
            "h = lambda self: 1\nclass A:\n    run = h\n",
            True,
            id="module-lambda-alias",
        ),
        # Revision 3: permitted forms.
        pytest.param(
            "def _make():\n    return []\n@dataclass(frozen=True)\nclass A:\n"
            "    x: list[int] = field(default_factory=_make)\n",
            False,
            id="default-factory",
        ),
        pytest.param(
            "from x import imported_fn\nclass A:\n    run = imported_fn\n",
            False,
            id="imported-callable-is-a-stated-limit",
        ),
        pytest.param(
            "class A:\n    __slots__ = ('x',)\n    __match_args__ = ('x',)\n",
            False,
            id="slots-and-match-args",
        ),
    ],
)
def test_construct_rules_flag_behaviour_and_long_functions(
    source: str, flagged: bool
) -> None:
    assert bool(violations(source, "probe.py")) is flagged


def test_a_field_default_named_like_a_method_or_closure_is_permitted() -> None:
    source = (
        "class B:\n    def timeout(self):\n        return 1\n"
        "def outer(timeout):\n    def retry():\n        return 2\n"
        "    @dataclass\n    class A:\n        timeout: float = timeout\n"
        "        retry: int = 3\n"
    )
    assert _flagged(source) == {"B"}


def test_ncnc_counts_code_and_docstrings_not_comments_or_blanks() -> None:
    source = (
        '"""Doc.\n\n    \nMore."""\n\n# comment\nx = 1  # trailing\n\ny = (\n    2\n)\n'
    )
    assert ncnc(source) == 6


_ENTRY = "def wiring(a):\n    if a:\n        x = 1\n" + _lines(58)
_NESTED = "def wiring(a):\n    def inner():\n" + _lines(60, "        ")


def _found(source: str) -> dict[str, int]:
    return violations(source, "m.py")


def test_an_exact_span_holds_and_a_nested_key_is_none() -> None:
    assert _found(_ENTRY) == {"m.py::wiring": 61}
    assert residual_problems(_found(_ENTRY), {"m.py::wiring": 61}) == []
    assert _found(_NESTED) == {"m.py::wiring": 62, "m.py::wiring.inner": 61}
    pins = {"m.py::wiring": 62, "m.py::wiring.inner": None}
    assert residual_problems(_found(_NESTED), pins) == []


def test_span_growth_by_one_and_stale_by_three_fail() -> None:
    assert residual_problems(_found(_ENTRY + "    y = 2\n"), {"m.py::wiring": 61}) == [
        "grew: m.py::wiring 62 > 61"
    ]
    assert residual_problems(_found(_ENTRY), {"m.py::wiring": 63}) == []
    assert residual_problems(_found(_ENTRY), {"m.py::wiring": 64}) == [
        "stale: m.py::wiring pin 64, measured 61"
    ]


def test_nested_growth_shows_in_the_outermost_span() -> None:
    grown = _NESTED + "        extra = 1\n"
    pins = {"m.py::wiring": 62, "m.py::wiring.inner": None}
    assert residual_problems(_found(grown), pins) == ["grew: m.py::wiring 63 > 62"]


def test_nested_and_outermost_keys_need_the_right_pin_kind() -> None:
    assert residual_problems(
        _found(_NESTED), {"m.py::wiring": 62, "m.py::wiring.inner": 61}
    ) == ["nested: m.py::wiring.inner pin must be None"]
    assert residual_problems(
        _found(_NESTED), {"m.py::wiring": None, "m.py::wiring.inner": None}
    ) == ["outermost: m.py::wiring needs its span (62)"]


def test_a_new_nested_violator_without_a_key_fails() -> None:
    grown = _ENTRY + "    class Helper:\n        def run(self):\n            pass\n"
    assert residual_problems(_found(grown), {"m.py::wiring": 64}) == [
        "unlisted: m.py::wiring.Helper (span 3)"
    ]


def test_a_new_long_def_is_unlisted() -> None:
    grown = _ENTRY + "def other():\n" + _lines(60)
    assert residual_problems(_found(grown), {"m.py::wiring": 61}) == [
        "unlisted: m.py::other (span 61)"
    ]
    assert residual_problems({}, {"m.py::wiring": 61}) == [
        "gone, delete it: m.py::wiring"
    ]


def test_ncnc_growth_by_one_and_stale_beyond_slack_fail() -> None:
    assert ceiling_problems({"m.py": 101}, {"m.py": 100}) == [
        "m.py: 101 ncnc > CEILING 100"
    ]
    assert ceiling_problems({"m.py": 90}, {"m.py": 100}) == []
    assert ceiling_problems({"m.py": 89}, {"m.py": 100}) == [
        "m.py: CEILING 100 stale (89 ncnc)"
    ]
    assert ceiling_problems({"x.py": 1}, {}) == ["x.py: 1 ncnc > CEILING 0"]


def test_def_counts_are_exact_both_ways() -> None:
    assert def_count_problems({"m.py": 5}, {"m.py": 5}) == []
    assert def_count_problems({"m.py": 6}, {"m.py": 5}) == [
        "m.py: 6 defs != DEF_COUNT 5"
    ]
    assert def_count_problems({"m.py": 4}, {"m.py": 5}) == [
        "m.py: 4 defs != DEF_COUNT 5"
    ]


def test_passing_the_review_band_fails_until_an_owner_review() -> None:
    assert review_band_problems(4872, 4572, 300) == []
    (problem,) = review_band_problems(4873, 4572, 300)
    assert "owner review required" in problem


def test_a_module_outside_the_layers_fails() -> None:
    assert layout_problems(["__init__.py", "bootstrap/x.py", "_version.py"]) == []
    assert layout_problems(["helpers.py", "resources/x.py"]) == [
        "helpers.py: module outside the layer packages",
        "resources/x.py: module outside the layer packages",
    ]
