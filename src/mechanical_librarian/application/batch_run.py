"""Serial foreground batch execution behind application-owned ports."""

from __future__ import annotations

from collections.abc import Callable

from mechanical_librarian.application.batch import BatchSelection, CatalogueSnapshot
from mechanical_librarian.application.catalogue import CatalogueEntry
from mechanical_librarian.application.metadata_report import (
    CurrentnessError,
    ItemInspectionError,
    UnsupportedMediaError,
)
from mechanical_librarian.domain.metadata_report import ProviderStatus, ReportSizeError

_STOPPING_STATUSES = frozenset(
    {
        ProviderStatus.AUTHENTICATION,
        ProviderStatus.AUTHORIZATION,
        ProviderStatus.RATE_LIMITED,
        ProviderStatus.INCOMPLETE,
        ProviderStatus.UNAVAILABLE,
        ProviderStatus.MALFORMED,
        ProviderStatus.OVERSIZED,
    }
)


def _stops_the_run(statuses: tuple[ProviderStatus, ...]) -> bool:
    return any(status in _STOPPING_STATUSES for status in statuses)


class ForegroundBatchRun:
    """Own the closed serial loop; composition supplies the concrete authority."""

    def __init__(
        self,
        *,
        snapshot: CatalogueSnapshot,
        selections: tuple[BatchSelection, ...],
        projection: Callable[[], str],
        expected_projection: str,
        current_entry: Callable[
            [int, str, tuple[str, str, str, str]], CatalogueEntry | None
        ],
        report: Callable[[CatalogueEntry], tuple[str, tuple[ProviderStatus, ...]]],
        emit: Callable[[dict[str, object]], None],
    ) -> None:
        self._snapshot = snapshot
        self._selections = selections
        self._projection = projection
        self._expected_projection = expected_projection
        self._current_entry = current_entry
        self._report = report
        self._emit = emit
        self._completed = self._skipped = self._failed = 0

    def run(self) -> bool:
        for selection in self._selections:
            try:
                stopped = not self._run_item(selection)
            except Exception:
                # Every per-item outcome the batch can continue past is matched
                # by type in `_run_item`, so a failure reaching here is one the
                # batch cannot characterise, whether the report or the catalogue
                # read raised it. Stopping is the conservative reading: the run
                # halts with the completed work recorded and the stop reported,
                # rather than counting an unnamed fault as a skipped or failed
                # item and continuing over the rest of the library.
                stopped = True
            except BaseException:
                # An interruption stops the run like any other stop, with the
                # work already published in its summary, and still reaches the
                # caller (#2541).
                self._stop(selection)
                raise
            if stopped:
                return self._stop(selection)
        return self._finish(stopped=False)

    def _run_item(self, selection: BatchSelection) -> bool:
        """Settle one selection; answer whether the run goes on past it."""
        if self._projection() != self._expected_projection:
            return False
        key = (
            selection.connection,
            selection.library,
            selection.library_id,
            selection.item,
        )
        entry = self._current_entry(
            self._snapshot.generation, self._snapshot.fingerprint, key
        )
        if (
            entry is None
            or entry.file_identity != selection.file_identity
            or entry.classification != selection.classification
            or entry.eligible != selection.eligible
        ):
            return self._skip(selection, "stale")
        if not entry.eligible or entry.file_identity is None:
            return self._skip(selection, "ineligible")
        try:
            report_id, statuses = self._report(entry)
        except CurrentnessError:
            return self._skip(selection, "stale")
        except (UnsupportedMediaError, ItemInspectionError) as error:
            # An audiobook too large to report is named as an inspection
            # outcome with the size refusal as its cause; a provider that
            # refused access while it was prepared still stops the run.
            cause = error.__cause__
            return self._fail(
                selection, cause.statuses if isinstance(cause, ReportSizeError) else ()
            )
        except ReportSizeError as error:
            # An ebook whose report is over its byte bound after every drop
            # is too large to report: like an audiobook's (#1798) it ends
            # this item alone, and nothing was published. Audiobook
            # preparation already names this as an inspection outcome; the
            # ebook path raises it unchanged, and only the batch reads it.
            # A provider that refused access while being asked about it
            # still stops the run, as it would for a reported item.
            return self._fail(selection, error.statuses)
        self._completed += 1
        self._emit(
            {"item": selection.item, "outcome": "completed", "report": report_id}
        )
        return not _stops_the_run(statuses)

    def _skip(self, selection: BatchSelection, outcome: str) -> bool:
        self._skipped += 1
        self._emit({"item": selection.item, "outcome": outcome})
        return True

    def _fail(
        self, selection: BatchSelection, statuses: tuple[ProviderStatus, ...]
    ) -> bool:
        self._failed += 1
        self._emit({"item": selection.item, "outcome": "item_failed"})
        return not _stops_the_run(statuses)

    def _stop(self, selection: BatchSelection) -> bool:
        self._emit({"item": selection.item, "outcome": "stopped"})
        return self._finish(stopped=True)

    def _finish(self, *, stopped: bool) -> bool:
        self._emit(
            {
                "summary": {
                    "completed": self._completed,
                    "skipped": self._skipped,
                    "failed": self._failed,
                    "entries": len(self._selections),
                    "stopped": stopped,
                }
            }
        )
        return not stopped


__all__ = ["ForegroundBatchRun"]
