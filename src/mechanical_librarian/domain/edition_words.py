"""Words other languages use to say how a recording or edition was cut (#2784).

"Der Turm (Gekürzte Lesung)" is an abridged recording, as "The Tower
(Abridged)" is. The words only ever refuse a match or state what a file says of
itself: no title is changed because of them. English words stay in the closed
grammars that read them.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from mechanical_librarian.domain.evidence_bounds import without_spelling_marks

ABRIDGED: Final = "abridged"
UNABRIDGED: Final = "unabridged"
DRAMATIZED: Final = "dramatized"

# German, French, Spanish, Italian, Portuguese, Dutch, Swedish, Danish and
# Norwegian, Finnish, Polish, Czech, Russian, Chinese and Japanese, one line
# each. A phrase counts only as the whole of a tag, a source's edition
# statement or a title's closing label, never inside other words.
_PHRASES: Final = {
    ABRIDGED: """
        gekürzt; gekürzte lesung; gekürzte ausgabe; gekürzte fassung; gekürztes hörbuch; autorisierte lesefassung
        abrégé; version abrégée; édition abrégée; texte abrégé
        abreviado; versión abreviada; edición abreviada
        ridotto; versione ridotta; edizione ridotta; versione abbreviata; edizione abbreviata
        abreviada; versão abreviada; edição abreviada; versão resumida
        ingekort; verkort; ingekorte versie; verkorte versie; verkorte uitgave
        förkortad; förkortad version; förkortad utgåva
        forkortet; forkortet udgave; forkortet utgave; forkortet versjon
        lyhennetty; lyhennetty versio
        wersja skrócona; wydanie skrócone
        zkráceno; zkrácená verze
        сокращенная версия; сокращённая версия; в сокращении
        删节版; 刪節版; 节选版; 節選版
        抄訳; 抄訳版; 縮約版
    """,
    UNABRIDGED: """
        ungekürzt; ungekürzte lesung; ungekürzte ausgabe; ungekürzte fassung; ungekürztes hörbuch
        intégral; version intégrale; texte intégral; édition intégrale
        íntegro; versión íntegra; edición íntegra; versión completa
        versione integrale; edizione integrale
        versão integral; edição integral; versão completa
        onverkort; onverkorte versie; onverkorte uitgave
        oavkortad; oförkortad; oavkortad version
        uforkortet; uforkortet udgave; uforkortet utgave
        lyhentämätön
        wersja pełna; wersja nieskrócona
        nezkráceno; nezkrácená verze
        полная версия; без сокращений
        未删节版; 未刪節版; 完整版
        完訳; 完訳版; 完全版
    """,
    DRAMATIZED: """
        hörspiel; hörspielfassung; das hörspiel; radio hörspiel
        dramatique radiophonique; fiction radiophonique; fiction audio
        audiodrama; radioteatro; versión dramatizada; dramatizado
        radiodramma; audiodramma; versione drammatizzata
        audiodrama; versão dramatizada; dramatizada
        hoorspel
        hörspel; radioteater
        hørespil; hørespill; radiodrama
        kuunnelma
        słuchowisko; słuchowisko radiowe
        rozhlasová hra; dramatizace
        аудиоспектакль; радиоспектакль; радиопостановка
        广播剧; 廣播劇; 有声剧; 有聲劇
        オーディオドラマ; ラジオドラマ; ドラマcd
    """,
}
_KINDS: Final[Mapping[str, str]] = MappingProxyType(
    {
        phrase.strip(): kind
        for kind, text in _PHRASES.items()
        for line in text.strip().splitlines()
        for phrase in line.split(";")
    }
)
# The last label of a title: "(…)", "[…]", "【…】", or the text after a last
# spaced dash, colon or comma.
_CLOSING_BRACKET: Final = re.compile(r"[(\[【〔]([^()\[\]【】〔〕]*)[)\]】〕]\s*\Z")
_CLOSING_PHRASE: Final = re.compile(r"(?:\s[-–—]\s|[:,])\s*([^-–—:,]+)\Z")


def edition_kind(text: str) -> str | None:
    """What a phrase says of a recording or edition, or None."""
    folded = unicodedata.normalize("NFKC", without_spelling_marks(text)).casefold()
    return _KINDS.get(" ".join(folded.split()))


def _closing_kind(title: str) -> str | None:
    folded = unicodedata.normalize("NFKC", without_spelling_marks(title))
    for label in (_CLOSING_BRACKET, _CLOSING_PHRASE):
        found = label.search(folded)
        if found is not None and (kind := edition_kind(found.group(1))) is not None:
            return kind
    return None


def closing_dramatisation(title: str) -> bool:
    """Whether a title's closing label says, by the same words, a dramatisation."""
    return _closing_kind(title) == DRAMATIZED


def edition_cut(text: str) -> str | None:
    """Whether a phrase in another language says abridged or unabridged.

    A radio play is neither: Audible's German catalogue lists a "Hörspiel" as
    unabridged, so a file or title that says so contradicts no such product.
    """
    kind = edition_kind(text)
    return None if kind == DRAMATIZED else kind


def closing_edition_cut(title: str) -> str | None:
    """What a title's closing label says about the cut, by the same words."""
    kind = _closing_kind(title)
    return None if kind == DRAMATIZED else kind


def has_closing_edition_label(title: str) -> bool:
    """Whether a title ends in any of these phrases, a radio play's included."""
    return _closing_kind(title) is not None


__all__ = [
    "ABRIDGED",
    "DRAMATIZED",
    "UNABRIDGED",
    "closing_dramatisation",
    "closing_edition_cut",
    "edition_cut",
    "edition_kind",
    "has_closing_edition_label",
]
