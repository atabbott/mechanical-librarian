from __future__ import annotations

from collections.abc import Callable

import pytest

from mechanical_librarian.application.batch import BatchSelection, CatalogueSnapshot
from mechanical_librarian.application.batch_run import ForegroundBatchRun
from mechanical_librarian.application.catalogue import (
    CatalogueEntry,
    CatalogueStaleError,
)
from mechanical_librarian.application.metadata_report import (
    AudioItemInspectionError,
    CredentialError,
    CurrentnessError,
    ItemInspectionError,
    MetadataReportError,
    UnsupportedMediaError,
)
from mechanical_librarian.domain.audio_inspection import AudioInspectionOutcome
from mechanical_librarian.domain.metadata_report import ProviderStatus, ReportSizeError


def entry(item: str = "item") -> CatalogueEntry:
    return CatalogueEntry(
        "primary",
        "books",
        "library",
        item,
        1,
        "title",
        (),
        True,
        False,
        "singular-supported",
        "a" * 64,
        "book.epub",
        "epub",
        "books",
    )


def _exercise(report, current=lambda *_: entry()):
    lines: list[dict[str, object]] = []
    selected = BatchSelection(
        "primary", "books", "library", "item", "a" * 64, "singular-supported", True
    )
    result = ForegroundBatchRun(
        snapshot=CatalogueSnapshot(1, "b" * 64, (entry(),)),
        selections=(selected,),
        projection=lambda: "p",
        expected_projection="p",
        current_entry=current,
        report=report,
        emit=lines.append,
    ).run()
    return lines, result


def test_source_stale_continues() -> None:
    lines, result = _exercise(
        lambda _: (_ for _ in ()).throw(CurrentnessError("changed"))
    )
    assert (lines[0]["outcome"], lines[-1]["summary"]["skipped"], result) == (
        "stale",
        1,
        True,
    )


def test_credential_and_catalogue_drift_stop() -> None:
    lines, result = _exercise(
        lambda _: (_ for _ in ()).throw(CredentialError("unavailable"))
    )
    assert (lines[0]["outcome"], result) == ("stopped", False)
    lines, result = _exercise(
        lambda _: ("report", ()),
        current=lambda *_: (_ for _ in ()).throw(CatalogueStaleError("refresh")),
    )
    assert (lines[0]["outcome"], result) == ("stopped", False)


def test_item_local_failure_and_unclassified_stop() -> None:
    lines, result = _exercise(
        lambda _: (_ for _ in ()).throw(UnsupportedMediaError("format"))
    )
    assert (lines[0]["outcome"], lines[-1]["summary"]["failed"], result) == (
        "item_failed",
        1,
        True,
    )
    lines, result = _exercise(lambda _: (_ for _ in ()).throw(RuntimeError("broken")))
    assert (lines[0]["outcome"], result) == ("stopped", False)


@pytest.mark.parametrize(
    "status",
    (
        ProviderStatus.AUTHENTICATION,
        ProviderStatus.AUTHORIZATION,
        ProviderStatus.RATE_LIMITED,
        ProviderStatus.INCOMPLETE,
        ProviderStatus.UNAVAILABLE,
        ProviderStatus.MALFORMED,
        ProviderStatus.OVERSIZED,
    ),
    ids=(
        "authentication",
        "authorization",
        "rate_limited",
        "incomplete",
        "unavailable",
        "malformed",
        "oversized",
    ),
)
def test_provider_stops_after_durable_item(status: ProviderStatus) -> None:
    first, second = entry(), entry("item-2")
    selections = (
        BatchSelection(
            "primary", "books", "library", "item", "a" * 64, "singular-supported", True
        ),
        BatchSelection(
            "primary",
            "books",
            "library",
            "item-2",
            "a" * 64,
            "singular-supported",
            True,
        ),
    )
    lines: list[dict[str, object]] = []
    calls = []
    result = ForegroundBatchRun(
        snapshot=CatalogueSnapshot(1, "b" * 64, (first, second)),
        selections=selections,
        projection=lambda: "p",
        expected_projection="p",
        current_entry=lambda *_: second if _[-1][-1] == "item-2" else first,
        report=lambda value: calls.append(value.item_id) or ("report", (status,)),  # type: ignore[func-returns-value]  # reason: the `append(...) or value` recorder idiom is deliberate
        emit=lines.append,
    ).run()
    assert (
        calls,
        [line.get("outcome") for line in lines[:-1]],
        lines[-1]["summary"]["stopped"],
        result,
    ) == (["item"], ["completed", "stopped"], True, False)


def test_inspection_continues_and_generic_metadata_stops() -> None:
    selected = BatchSelection(
        "primary", "books", "library", "item", "a" * 64, "singular-supported", True
    )
    second = BatchSelection(
        "primary", "books", "library", "item-2", "a" * 64, "singular-supported", True
    )
    lines: list[dict[str, object]] = []
    calls = []
    result = ForegroundBatchRun(
        snapshot=CatalogueSnapshot(1, "b" * 64, (entry(), entry("item-2"))),
        selections=(selected, second),
        projection=lambda: "p",
        expected_projection="p",
        current_entry=lambda *_: entry("item-2") if _[-1][-1] == "item-2" else entry(),
        report=lambda value: (
            calls.append(value.item_id)  # type: ignore[func-returns-value]  # reason: the `append(...) or value` recorder idiom is deliberate
            or (
                (_ for _ in ()).throw(ItemInspectionError("bad"))
                if value.item_id == "item"
                else ("report", ())
            )
        ),
        emit=lines.append,
    ).run()
    assert (calls, lines[0]["outcome"], lines[1]["outcome"], result) == (
        ["item", "item-2"],
        "item_failed",
        "completed",
        True,
    )
    lines = []
    calls = []
    result = ForegroundBatchRun(
        snapshot=CatalogueSnapshot(1, "b" * 64, (entry(), entry("item-2"))),
        selections=(selected, second),
        projection=lambda: "p",
        expected_projection="p",
        current_entry=lambda *_: entry("item-2") if _[-1][-1] == "item-2" else entry(),
        report=lambda value: (
            calls.append(value.item_id)  # type: ignore[func-returns-value]  # reason: the `append(...) or value` recorder idiom is deliberate
            or (_ for _ in ()).throw(MetadataReportError("publication"))
        ),
        emit=lines.append,
    ).run()
    assert (
        calls,
        [line.get("outcome") for line in lines[:-1]],
        lines[-1]["summary"]["stopped"],
        result,
    ) == (["item"], ["stopped"], True, False)


def test_a_report_too_large_to_hold_fails_its_item_and_the_run_continues() -> None:
    first = BatchSelection(
        "primary", "books", "library", "item", "a" * 64, "singular-supported", True
    )
    second = BatchSelection(
        "primary", "books", "library", "item-2", "a" * 64, "singular-supported", True
    )
    lines: list[dict[str, object]] = []
    result = ForegroundBatchRun(
        snapshot=CatalogueSnapshot(1, "b" * 64, (entry(), entry("item-2"))),
        selections=(first, second),
        projection=lambda: "p",
        expected_projection="p",
        current_entry=lambda *_: entry("item-2") if _[-1][-1] == "item-2" else entry(),
        report=lambda value: (
            (_ for _ in ()).throw(ReportSizeError("report exceeds its byte limit", 1))
            if value.item_id == "item"
            else ("report", ())
        ),
        emit=lines.append,
    ).run()
    assert (
        [line.get("outcome") for line in lines[:-1]],
        lines[-1]["summary"],
        result,
    ) == (
        ["item_failed", "completed"],
        {"completed": 1, "skipped": 0, "failed": 1, "entries": 2, "stopped": False},
        True,
    )


def test_a_report_too_large_to_hold_still_stops_on_a_provider_refusal() -> None:
    first = BatchSelection(
        "primary", "books", "library", "item", "a" * 64, "singular-supported", True
    )
    second = BatchSelection(
        "primary", "books", "library", "item-2", "a" * 64, "singular-supported", True
    )
    asked: list[str] = []
    lines: list[dict[str, object]] = []

    def report(value: CatalogueEntry) -> tuple[str, tuple[ProviderStatus, ...]]:
        asked.append(value.item_id)
        raise ReportSizeError(
            "report exceeds its byte limit",
            1,
            (ProviderStatus.CANDIDATES, ProviderStatus.RATE_LIMITED),
        )

    result = ForegroundBatchRun(
        snapshot=CatalogueSnapshot(1, "b" * 64, (entry(), entry("item-2"))),
        selections=(first, second),
        projection=lambda: "p",
        expected_projection="p",
        current_entry=lambda *_: entry("item-2") if _[-1][-1] == "item-2" else entry(),
        report=report,
        emit=lines.append,
    ).run()
    assert (
        asked,
        [line.get("outcome") for line in lines[:-1]],
        lines[-1]["summary"],
        result,
    ) == (
        ["item"],
        ["item_failed", "stopped"],
        {"completed": 0, "skipped": 0, "failed": 1, "entries": 2, "stopped": True},
        False,
    )


def test_an_audiobook_too_large_to_report_still_stops_on_a_provider_refusal() -> None:
    first = BatchSelection(
        "primary", "books", "library", "item", "a" * 64, "singular-supported", True
    )
    second = BatchSelection(
        "primary", "books", "library", "item-2", "a" * 64, "singular-supported", True
    )
    asked: list[str] = []
    lines: list[dict[str, object]] = []

    def report(value: CatalogueEntry) -> tuple[str, tuple[ProviderStatus, ...]]:
        asked.append(value.item_id)
        refusal = ReportSizeError(
            "report exceeds its byte limit", 1, (ProviderStatus.AUTHENTICATION,)
        )
        raise AudioItemInspectionError(
            AudioInspectionOutcome.MULTI_FILE_BUDGET_EXCEEDED
        ) from refusal

    result = ForegroundBatchRun(
        snapshot=CatalogueSnapshot(1, "b" * 64, (entry(), entry("item-2"))),
        selections=(first, second),
        projection=lambda: "p",
        expected_projection="p",
        current_entry=lambda *_: entry("item-2") if _[-1][-1] == "item-2" else entry(),
        report=report,
        emit=lines.append,
    ).run()
    assert (
        asked,
        [line.get("outcome") for line in lines[:-1]],
        lines[-1]["summary"],
        result,
    ) == (
        ["item"],
        ["item_failed", "stopped"],
        {"completed": 0, "skipped": 0, "failed": 1, "entries": 2, "stopped": True},
        False,
    )


def _exercise_three(
    report: Callable[[CatalogueEntry], tuple[str, tuple[ProviderStatus, ...]]],
    current: Callable[[str], CatalogueEntry] = entry,
) -> tuple[ForegroundBatchRun, list[dict[str, object]]]:
    items = ("one", "two", "three")
    lines: list[dict[str, object]] = []
    run = ForegroundBatchRun(
        snapshot=CatalogueSnapshot(1, "b" * 64, tuple(entry(item) for item in items)),
        selections=tuple(
            BatchSelection(
                "primary",
                "books",
                "library",
                item,
                "a" * 64,
                "singular-supported",
                True,
            )
            for item in items
        ),
        projection=lambda: "p",
        expected_projection="p",
        current_entry=lambda _generation, _fingerprint, key: current(key[3]),
        report=report,
        emit=lines.append,
    )
    return run, lines


_STOPPED_AT_THE_SECOND = [
    {"item": "one", "outcome": "completed", "report": "report_one"},
    {"item": "two", "outcome": "stopped"},
    {
        "summary": {
            "completed": 1,
            "skipped": 0,
            "failed": 0,
            "entries": 3,
            "stopped": True,
        }
    },
]


def test_an_interruption_ends_with_one_summary_and_reaches_the_caller() -> None:
    def report(value: CatalogueEntry) -> tuple[str, tuple[ProviderStatus, ...]]:
        if value.item_id == "two":
            raise KeyboardInterrupt
        return f"report_{value.item_id}", ()

    run, lines = _exercise_three(report)
    with pytest.raises(KeyboardInterrupt):
        run.run()
    assert lines == _STOPPED_AT_THE_SECOND


def test_an_unreadable_catalogue_stops_with_one_summary() -> None:
    def current(item: str) -> CatalogueEntry:
        if item == "two":
            raise OSError("unreadable")
        return entry(item)

    run, lines = _exercise_three(lambda value: (f"report_{value.item_id}", ()), current)
    assert run.run() is False
    assert lines == _STOPPED_AT_THE_SECOND
