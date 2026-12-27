"""Scripts that measure a rendered page: clipped text, broken words, focus and frames."""

from __future__ import annotations

# Clipped overflow escapes a check that only reads `overflow: visible` boxes, so
# this reads every rendered box: one that scrolls its own content, and one that
# ends past its parent's content edge. Visually hidden text is skipped because
# an sr-only node always reports a scroll width larger than its 1 px client box.
_POLICY_CLIPPED = """root => [...root.querySelectorAll('*')].flatMap(node => {
    if (!(node instanceof HTMLElement) || node.closest('.sr-only')
        || !node.getClientRects().length) return [];
    const owner = node.parentElement?.closest('[class]');
    const name = `${node.tagName}.${node.className} in ${owner?.className ?? 'root'}`
        + ` "${node.textContent.trim().slice(0, 32)}"`;
    const found = [];
    if (getComputedStyle(node).display !== 'inline'
        && node.scrollWidth > node.clientWidth + 1)
        found.push(`${name} scrolls ${node.scrollWidth} > ${node.clientWidth}`);
    const parent = node.parentElement;
    const style = parent && getComputedStyle(parent);
    if (parent && node !== root && !['inline', 'contents'].includes(style.display)) {
        const edge = parent.getBoundingClientRect().right
            - parseFloat(style.borderRightWidth) - parseFloat(style.paddingRight);
        const right = node.getBoundingClientRect().right;
        if (right > edge + 1)
            found.push(`${name} ends ${right} past ${parent.className} ${edge}`);
    }
    return found;
})"""


_POLICY_MID_WORD = """selector => [...document.querySelectorAll(selector)].flatMap(node => {
    const words = [];
    const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
    for (let text = walker.nextNode(); text; text = walker.nextNode())
        for (const match of text.data.matchAll(/[^\\s\\u2010-\\u2014-]+/g)) {
            const range = document.createRange();
            range.setStart(text, match.index);
            range.setEnd(text, match.index + match[0].length);
            const tops = new Set([...range.getClientRects()]
                .filter(rect => rect.width > 0).map(rect => Math.round(rect.top)));
            if (tops.size > 1) words.push(match[0]);
        }
    return words;
})"""


_TWO_FRAMES = "() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))"


_FOCUSED = """() => {
  const active = document.activeElement;
  return active === null ? 'null'
    : `${active.tagName}${active.className ? '.' + active.className : ''}`;
}"""
