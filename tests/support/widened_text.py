"""Widen the text of a page to show what it does to the rows."""

from __future__ import annotations

from playwright.sync_api import Page

# Wider glyphs than any font this suite can rely on being installed, applied by
# rewriting the application's own stylesheet on the way to the browser. It has
# to arrive as a same-origin stylesheet because the application's
# Content-Security-Policy refuses an injected one -- which is correct, and is
# why the stress is served rather than evaluated.
_WIDER_TEXT = (
    "\n* { letter-spacing: 0.08em !important; word-spacing: 0.12em !important; }"
)


def _widen_text(page: Page) -> None:
    """Serve the real stylesheet with every glyph advance widened."""

    def rewrite(route) -> None:
        response = route.fetch()
        route.fulfill(
            response=response,
            body=response.text() + _WIDER_TEXT,
            headers={
                key: value
                for key, value in response.headers.items()
                if key.lower() != "content-length"
            },
        )

    page.route("**/*.css", rewrite)


# An Activity row is built on ellipsis: a long title and a long change are
# meant to be cut at desktop, and `_fits_every_width` would read every one of
# those as an overrun. What must never be cut is different and smaller -- the
# grid must not push past the ledger, the category pill must show its whole
# word rather than wrapping or clipping, and the disclosure must keep its whole
# label on screen. Those are measured against the boxes that constrain them,
# and the two things the compact card promises to show whole are measured only
# where it promises them (#636).
_ROW_PROMISES = """
(compact) => {
  const failures = [];
  const ledger = document.querySelector('.cm-activity-ledger');
  if (ledger === null) return ['the ledger is absent'];
  const ledgerStyle = getComputedStyle(ledger);
  const ledgerRight = ledger.getBoundingClientRect().right -
    parseFloat(ledgerStyle.borderRightWidth) - parseFloat(ledgerStyle.paddingRight);
  const viewport = document.documentElement.clientWidth;
  const clipped = (node) => node.scrollWidth - node.clientWidth;
  const rows = [...document.querySelectorAll('.cm-activity-event-group article')];
  if (rows.length === 0) return ['the ledger has no rows'];
  for (const row of rows) {
    const past = Math.round(row.getBoundingClientRect().right - ledgerRight);
    if (past > 0) failures.push(`a row runs ${past}px past the ledger`);
    const pill = row.querySelector('.cm-activity-category');
    if (pill === null) failures.push('a row has no category');
    else {
      if (clipped(pill) > 0) failures.push(`the ${pill.textContent} pill is clipped`);
      if (pill.getClientRects().length !== 1)
        failures.push(`the ${pill.textContent} pill wrapped internally`);
    }
    const action = row.querySelector('button');
    if (action === null) failures.push('a row has no disclosure');
    else {
      const box = action.getBoundingClientRect();
      if (clipped(action) > 0)
        failures.push(`the ${action.textContent} label is clipped`);
      if (box.right > viewport || box.left < 0)
        failures.push(`the ${action.textContent} action is off screen`);
      if (box.width < 44 || box.height < 40)
        failures.push(`the ${action.textContent} target is ${box.width}x${box.height}`);
    }
    if (compact)
      for (const selector of ['.cm-activity-work > strong', '.cm-activity-change'])
        for (const node of row.querySelectorAll(selector))
          if (clipped(node) > 0)
            failures.push(`${selector} is clipped on a compact card`);
  }
  return failures;
}
"""
