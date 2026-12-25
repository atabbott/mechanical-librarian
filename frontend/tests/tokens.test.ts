import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

import { describe, expect, it } from 'vitest'

const read = (path: string) => readFileSync(resolve(process.cwd(), path), 'utf8')
const styles = read('src/styles.css')
const sheets = [styles, read('public/preparation-handoff.css')].join('\n')

// A var() with no fallback must name a property some rule declares.
const undefinedTokens = (css: string) => {
  const declared = new Set([...css.matchAll(/(--[\w-]+)\s*:/g)].map((match) => match[1]))
  const used = [...css.matchAll(/var\(\s*(--[\w-]+)\s*\)/g)].map((match) => match[1])
  return [...new Set(used)].filter((token) => !declared.has(token))
}
const block = (selector: string) => {
  const start = styles.indexOf(`${selector} {`)
  return styles.slice(start, styles.indexOf('}', start))
}
const declarations = (css: string) =>
  [...css.matchAll(/(--[\w-]+)\s*:([^;]*)/g)].map(
    ([, token, value = '']) => [token, value] as const,
  )

// Every rule as selector and body, comments removed; a media query's rules
// are read as their own rules.
const rules = (css: string) =>
  [...css.replace(/\/\*[\s\S]*?\*\//g, '').matchAll(/([^{}]+)\{([^{}]*)\}/g)].map(
    ([, selector = '', body = '']) => ({ selector: selector.trim(), body }),
  )
const property = (body: string, name: string) =>
  new RegExp(`(?:^|;)\\s*${name}\\s*:\\s*([^;]+)`).exec(body)?.[1]?.trim()

// sRGB colour with alpha, from the subset the stylesheet uses: hex, white,
// transparent, var() and color-mix(in srgb, …), mixed premultiplied as CSS does.
type Rgba = readonly [number, number, number, number]
const theme = (dark: boolean) =>
  new Map<string | undefined, string>([
    ...declarations(block(':root')),
    ...(dark ? declarations(block(":root[data-theme='dark']")) : []),
  ])
const color = (value: string, tokens: Map<string | undefined, string>): Rgba => {
  const text = value.trim()
  const token = /^var\((--[\w-]+)\)$/.exec(text)?.[1]
  if (token) return color(tokens.get(token) ?? '', tokens)
  if (text === 'white') return [255, 255, 255, 1]
  if (text === 'transparent') return [0, 0, 0, 0]
  const mix = /^color-mix\(in srgb,\s*(.+?)\s+([\d.]+)%\s*,\s*(.+)\)$/.exec(text)
  if (mix) {
    const [a, b, share] = [
      color(mix[1] ?? '', tokens),
      color(mix[3] ?? '', tokens),
      Number(mix[2]) / 100,
    ]
    const alpha = a[3] * share + b[3] * (1 - share)
    const channel = (i: number) =>
      ((a[i] ?? 0) * a[3] * share + (b[i] ?? 0) * b[3] * (1 - share)) / alpha
    return [channel(0), channel(1), channel(2), alpha]
  }
  const hex = /^#([\da-f]{3}|[\da-f]{6})$/i.exec(text)?.[1]
  if (!hex) throw new Error(`unreadable colour ${text}`)
  const full = hex.length === 3 ? hex.replace(/./g, '$&$&') : hex
  return [0, 2, 4].map((i) => parseInt(full.slice(i, i + 2), 16)).concat(1) as unknown as Rgba
}
const over = (top: Rgba, ground: Rgba): Rgba =>
  [0, 1, 2]
    .map((i) => (top[i] ?? 0) * top[3] + (ground[i] ?? 0) * (1 - top[3]))
    .concat(1) as unknown as Rgba
const luminance = (rgba: Rgba) =>
  [0.2126, 0.7152, 0.0722].reduce((sum, weight, i) => {
    const value = (rgba[i] ?? 0) / 255
    return sum + weight * (value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4)
  }, 0)
const contrast = (foreground: Rgba, ground: Rgba) => {
  const [a, b] = [luminance(over(foreground, ground)), luminance(ground)]
  return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05)
}
const grounds = ['--page', '--surface', '--surface-strong', '--accent-soft', '--notice-soft']
// Pairs below their threshold, named for the message, in one theme.
const failing = (
  dark: boolean,
  pairs: readonly (readonly [string, string, number])[],
): string[] => {
  const tokens = theme(dark)
  return pairs
    .map(([foreground, ground, minimum]) => {
      const ratio = contrast(color(foreground, tokens), color(ground, tokens))
      return ratio < minimum ? `${foreground} on ${ground}: ${ratio.toFixed(2)}` : ''
    })
    .filter(Boolean)
}
const textPairs = [
  '--ink',
  '--soft',
  '--accent',
  '--accent-strong',
  '--notice',
  '--danger',
].flatMap((text) =>
  [...grounds, '--danger-soft'].map((ground) => [`var(${text})`, `var(${ground})`, 4.5] as const),
)
const boundaryPairs = (line: string) =>
  grounds.map((ground) => [line, `var(${ground})`, 3] as const)

// The smallest size each font declaration can render, as a violation of the
// .75rem floor: rem below .75, px below 12, and em or % below the parent.
const belowFloor = (css: string) =>
  [...css.replace(/\/\*[\s\S]*?\*\//g, '').matchAll(/font(?:-size)?\s*:\s*([^;}]+)/g)]
    .map(([declaration = '', value = '']) => {
      const size = /(?:clamp\(\s*)?(\d*\.?\d+)(rem|px|em|%)/.exec(value)
      if (!size) return ''
      const amount = Number(size[1])
      const floor = { rem: 0.75, px: 12, em: 1, '%': 100 }[size[2] as 'rem' | 'px' | 'em' | '%']
      return amount < floor ? declaration.trim() : ''
    })
    .filter(Boolean)

const ladder = new Set(['1200', '1199', '1024', '1025', '760', '761', '390', '391'])
const offLadder = (css: string) =>
  [...css.matchAll(/@media[^{]*/g)]
    .flatMap(([query]) => [...query.matchAll(/(?:min|max)-width:\s*(\d+)px/g)])
    .map((match) => match[1] ?? '')
    .filter((width) => !ladder.has(width))

describe('Design tokens', () => {
  it('places every width query on the 1200 / 1024 / 760 / 390 ladder', () => {
    expect(offLadder(styles)).toEqual([])
    expect(offLadder('@media (max-width:900px) and (min-width:761px) {}')).toEqual(['900'])
  })

  it('resolves every token a stylesheet uses without a fallback', () => {
    expect(undefinedTokens(sheets)).toEqual([])
    expect(undefinedTokens('a{color:var(--missing)} b{color:var(--set,red)}')).toEqual([
      '--missing',
    ])
  })

  it('gives the dark palette every light token that is not derived from others', () => {
    const light = declarations(block(':root'))
    const dark = declarations(block(":root[data-theme='dark']")).map(([token]) => token)
    const palette = light.filter(([, value]) => !value.includes('var(')).map(([token]) => token)
    expect(dark.sort()).toEqual(palette.sort())
    expect(light.map(([token]) => token)).toContain('--danger-soft')
  })

  it.each([false, true])('meets AA contrast for every listed pair (dark: %s)', (dark) => {
    // Text 4.5:1 on every surface, the primary label on its fill, and field
    // boundaries and the focus ring 3:1 on every surface they sit on.
    expect(failing(dark, textPairs)).toEqual([])
    expect(failing(dark, [['var(--surface)', 'var(--accent-strong)', 4.5]])).toEqual([])
    expect(failing(dark, boundaryPairs('var(--field-line)'))).toEqual([])
    // The strong catalogue line alone is a divider, not a field boundary.
    expect(failing(dark, boundaryPairs('var(--line-strong)'))).not.toEqual([])
    // A select drawn as a Dropdown trigger is a field like any other.
    const trigger = rules(styles).find(({ selector }) => selector === '.cm-dropdown-trigger')
    const edge = /^1px solid (.+)$/.exec(property(trigger?.body ?? '', 'border') ?? '')?.[1] ?? ''
    expect(failing(dark, boundaryPairs(edge))).toEqual([])
    expect(failing(dark, boundaryPairs('var(--line)'))).not.toEqual([])
    // A hint in a field is text, in the supporting ink and at full strength;
    // the browser's own grey falls short on the night fields.
    const hint = rules(styles).find(({ selector }) => selector === '::placeholder')?.body ?? ''
    expect(property(hint, 'opacity')).toBe('1')
    expect(
      failing(
        dark,
        boundaryPairs(property(hint, 'color') ?? '').map(
          ([text, ground]) => [text, ground, 4.5] as const,
        ),
      ),
    ).toEqual([])
    const ring = rules(styles).find(({ selector }) => selector === ':focus-visible')?.body ?? ''
    const outline = /^3px solid (.+)$/.exec(property(ring, 'outline') ?? '')?.[1] ?? ''
    expect(failing(dark, boundaryPairs(outline))).toEqual([])
    const marks = ['.brand-mark', '.library-book-mark', '.cm-policy-work-mark'].map((mark) => {
      const own = rules(styles).find(({ selector }) => selector === mark)?.body ?? ''
      const night = rules(styles).find(
        ({ selector, body }) =>
          selector.startsWith(":root[data-theme='dark']") &&
          selector.includes(mark) &&
          property(body, 'background'),
      )?.body
      const ground =
        (dark && night ? property(night, 'background') : property(own, 'background')) ?? ''
      return [property(own, 'color') ?? '', ground, 4.5] as const
    })
    expect(failing(dark, marks)).toEqual([])
  })

  it('keeps busy retained content at its text contrast', () => {
    // A busy list is marked busy, not dimmed below 4.5:1 for its soft text.
    // Its retained rows are aria-disabled, so neither a busy rule nor one on
    // every aria-disabled button may dim them.
    const reachesBusy = (selector: string) =>
      selector
        .split(',')
        .map((part) => part.trim())
        .some(
          (part) =>
            part.includes("[aria-busy='true']") ||
            /^(?:button)?\[aria-disabled='true'\]$/.test(part),
        )
    const dimmed = (css: string) =>
      rules(css)
        .filter(({ selector, body }) => reachesBusy(selector) && property(body, 'opacity'))
        .flatMap(({ selector, body }) => {
          const tokens = theme(false)
          const [soft, surface] = [color('var(--soft)', tokens), color('var(--surface)', tokens)]
          const opacity = Number(property(body, 'opacity'))
          const shown: Rgba = [soft[0], soft[1], soft[2], opacity]
          return contrast(shown, surface) < 4.5 ? [selector] : []
        })
    expect(dimmed(styles)).toEqual([])
    expect(dimmed(".list[aria-busy='true'] { opacity:.7; }")).toEqual([".list[aria-busy='true']"])
    expect(
      dimmed(
        "button:disabled, button[aria-disabled='true'] { opacity:.55; } .list[aria-busy='true'] button[aria-disabled='true'] { opacity:.55; } .cm-policy-route button[aria-disabled='true'] { opacity:.55; }",
      ),
    ).toEqual([
      "button:disabled, button[aria-disabled='true']",
      ".list[aria-busy='true'] button[aria-disabled='true']",
    ])
  })

  it("keeps a pending command's focus outline unmixed", () => {
    // A focusable aria-disabled command dims its own colours, never the whole
    // element, so its Focus Blue outline holds 3:1 on every surface (#1698).
    const faded = (css: string) =>
      rules(css)
        .filter(
          ({ selector, body }) =>
            selector.includes("[aria-disabled='true']") && property(body, 'opacity') !== undefined,
        )
        .map(({ selector }) => selector)
    expect(faded(styles)).toEqual([])
    expect(
      faded(
        ".settings-reviewer button[aria-disabled='true'] { opacity:.55; } button:disabled { opacity:.55; } .owner-trigger[aria-disabled='true'] { color:red; }",
      ),
    ).toEqual([".settings-reviewer button[aria-disabled='true']"])
  })

  it("spaces Try again's block from the stopped write's evidence below it", () => {
    // Its refusal line sat 4px above the evidence and read as its heading;
    // the block keeps the note's own .75rem below it (#2245).
    const block = rules(styles).find(
      ({ selector }) => selector === '.cm-activity-evidence > .identifier-withdrawal',
    )
    expect(block && property(block.body, 'margin-bottom')).toBe('.75rem')
    const note = rules(styles).find(({ selector }) => selector === '.cm-activity-note-detail')
    expect(note && property(note.body, 'margin')).toBe('0 0 .75rem')
  })

  it("keeps a chosen card's radio dot solid under the pointer", () => {
    // The hover preview pales the dot; a chosen card is excluded, so a press
    // that sends nothing never makes it look unchosen (#1980).
    const hover = rules(styles).filter(
      ({ selector }) =>
        selector.includes('.metadata-choice') &&
        selector.includes(':hover') &&
        selector.includes('strong::before'),
    )
    expect(hover.map(({ selector }) => selector)).toEqual([
      '.metadata-choice:not(.is-selected):hover .choice-select:not(:disabled) > strong::before',
    ])
  })

  it("draws a chosen card's accent edge above its contents", () => {
    // An open Evidence panel paints its own background; the edge sits over it.
    const body = (selector: string) =>
      rules(styles).find((rule) => rule.selector === selector)?.body ?? ''
    expect(
      property(
        body('.metadata-choice.is-selected, .metadata-choice.is-selected:hover'),
        'box-shadow',
      ),
    ).toBeUndefined()
    const edge = body('.metadata-choice.is-selected::after')
    expect(
      ['position', 'inset', 'border-radius', 'box-shadow', 'pointer-events'].map((name) =>
        property(edge, name),
      ),
    ).toEqual(['absolute', '0', 'inherit', 'inset 0 0 0 2px var(--accent)', 'none'])
    // Focus rings the card where the edge was, as it did before.
    expect(
      property(
        body('.metadata-choice.is-selected:has(> .choice-select:focus-visible)::after'),
        'box-shadow',
      ),
    ).toBe('none')
    expect(property(body('.metadata-choice:has(> .choice-select:focus-visible)'), 'outline')).toBe(
      '3px solid var(--focus)',
    )
    expect(
      rules(styles).filter(({ selector }) => selector.includes('.metadata-choice::after')),
    ).toEqual([])
  })

  it('stretches a single proposed card beside the current value only side by side', () => {
    const selector =
      '.protected-choice .direct-choice-grid:has(> .current-choice-list) > .proposed-choice-list.has-one-choice'
    const start = styles.indexOf(
      '@media (min-width:1025px) {\n  .protected-choice .direct-choice-grid { margin-top:14px; }',
    )
    const wide = styles.slice(start, styles.indexOf('\n}\n', start))
    const rows = (css: string) =>
      rules(css)
        .filter((rule) => rule.selector === selector)
        .map(({ body }) => property(body, 'grid-template-rows'))
        .filter((value) => value !== undefined)
    expect(start).toBeGreaterThan(-1)
    // The current side stretches the same way, so both cards share a foot.
    expect(
      rules(wide)
        .filter(({ selector }) => selector === '.protected-choice .current-choice-list')
        .map(({ body }) => property(body, 'grid-template-rows')),
    ).toEqual(['auto 1fr'])
    expect(rows(wide)).toEqual(['auto 1fr'])
    expect(rows(styles.replace(wide, ''))).toEqual([])
  })

  it('casts only the shadows DESIGN.md names', () => {
    // A lift is one of the two --shadow values. Any other box-shadow is an
    // inset edge or a ring with no blur, which mark a surface without lifting it.
    const lifts = ['0 16px 46px rgb(30 40 37 / .08)', '0 18px 52px rgb(0 0 0 / .28)']
    const compactIndexLift = '0 8px 18px rgb(0 0 0 / .08)'
    const tokens = declarations(sheets).filter(([token]) => token === '--shadow')
    expect(tokens.length).toBeGreaterThan(0)
    expect(tokens.filter(([, value]) => !lifts.includes(value.trim()))).toEqual([])
    const layers = (value: string) => {
      const found: string[] = []
      let depth = 0
      let start = 0
      for (let index = 0; index < value.length; index += 1) {
        if (value[index] === '(') depth += 1
        if (value[index] === ')') depth -= 1
        if (value[index] === ',' && depth === 0) {
          found.push(value.slice(start, index))
          start = index + 1
        }
      }
      return [...found, value.slice(start)].map((layer) => layer.trim())
    }
    const drawn = (value: string) =>
      value === 'none' ||
      value === 'var(--shadow)' ||
      lifts.includes(value) ||
      value === compactIndexLift ||
      layers(value).every((layer) => /^(inset\s|0 0 0\s)/.test(layer))
    const cast = rules(sheets)
      .map(({ selector, body }) => ({ selector, shadow: property(body, 'box-shadow') }))
      .filter(({ shadow }) => shadow !== undefined && !drawn(shadow))
    expect(cast).toEqual([])
  })

  it('stands every text field on Bright Sheet', () => {
    // DESIGN.md, Inputs: a field is Bright Sheet with the Field Line.
    // A rule for an input, select or textarea element that draws the Field Line.
    const fields = rules(styles).filter(
      ({ selector, body }) =>
        /(^|[\s,>])(input|select|textarea)(?![\w-])/.test(selector) &&
        property(body, 'border')?.includes('var(--field-line)'),
    )
    expect(fields.length).toBeGreaterThanOrEqual(8)
    expect(
      fields
        .filter(({ body }) => property(body, 'background') !== 'var(--surface-strong)')
        .map(({ selector }) => selector),
    ).toEqual([])
  })

  it('sets no type below the .75rem floor', () => {
    expect(belowFloor(sheets)).toEqual([])
    expect(
      belowFloor(
        'a{font-size:.7rem} b{font:700 .53rem/1 serif} c{font-size:clamp(.6rem,2vw,1rem)} d{font-size:.8em} e{font-size:11px} f{font-size:.75rem;font:inherit} g{font-size:clamp(12px,.75rem,14px)}',
      ),
    ).toEqual([
      'font-size:.7rem',
      'font:700 .53rem/1 serif',
      'font-size:clamp(.6rem,2vw,1rem)',
      'font-size:.8em',
      'font-size:11px',
    ])
  })
})
