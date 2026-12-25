import { mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { collectNotices, thirdPartyNotices } from '../scripts/third-party-notices.mjs'

let repository: string
let root: string

beforeEach(() => {
  repository = mkdtempSync(path.join(tmpdir(), 'notices-'))
  root = path.join(repository, 'frontend')
  mkdirSync(root)
  writeFileSync(path.join(root, 'package.json'), '{"name":"app","private":true}')
})
afterEach(() => rmSync(repository, { recursive: true, force: true }))

const install = (
  directory: string,
  manifest: Record<string, unknown>,
  files: Record<string, string> = { LICENSE: `${String(manifest.name)} licence` },
) => {
  mkdirSync(directory, { recursive: true })
  writeFileSync(path.join(directory, 'package.json'), JSON.stringify(manifest))
  for (const [name, text] of Object.entries(files)) {
    writeFileSync(path.join(directory, name), text)
  }
}
const modules = (...names: string[]) => path.join(root, 'node_modules', ...names)
const ownFile = (file: string) => {
  mkdirSync(path.dirname(file), { recursive: true })
  writeFileSync(file, '')
  return file
}

describe('browser bundle notices', () => {
  it('lists each bundled package once with its root licence files, sorted', () => {
    install(modules('zeta'), { name: 'zeta', version: '2.0.0', license: 'MIT' })
    install(
      modules('@scope', 'pkg'),
      { name: '@scope/pkg', version: '1.0.0', license: 'Apache-2.0' },
      {
        NOTICE: 'notice',
        'LICENSE-MIT': 'mit',
        'licence.md': 'british',
        COPYING: 'copying',
        'THIRD-PARTY-LICENSE': 'not a root licence',
        'README.md': 'readme',
      },
    )
    mkdirSync(modules('@scope', 'pkg', 'LICENSE-docs'))
    install(modules('zeta', 'node_modules', 'alpha'), {
      name: 'alpha',
      version: '0.1.0',
      license: 'ISC',
    })

    ownFile(path.join(root, 'src', 'fonts', 'inter.woff2'))
    const ids = [
      modules('zeta', 'index.js'),
      modules('zeta', 'lib', 'deep.js?commonjs-proxy'),
      modules('@scope', 'pkg', 'dist', 'esm', 'index.mjs'),
      modules('zeta', 'node_modules', 'alpha', 'index.js'),
      ownFile(path.join(root, 'src', 'main.tsx')),
      `${ownFile(path.join(root, 'src', 'styles.css'))}?inline`,
      'src/fonts/inter.woff2',
      ownFile(path.join(repository, 'src', 'shared.json')),
    ]
    const notices = collectNotices(ids, root)

    expect(notices).toEqual({
      schema: 'browser-bundle-notices-v1',
      packages: [
        {
          name: '@scope/pkg',
          version: '1.0.0',
          license: 'Apache-2.0',
          files: [
            { name: 'COPYING', text: 'copying' },
            { name: 'LICENSE-MIT', text: 'mit' },
            { name: 'NOTICE', text: 'notice' },
            { name: 'licence.md', text: 'british' },
          ],
        },
        {
          name: 'alpha',
          version: '0.1.0',
          license: 'ISC',
          files: [{ name: 'LICENSE', text: 'alpha licence' }],
        },
        {
          name: 'zeta',
          version: '2.0.0',
          license: 'MIT',
          files: [{ name: 'LICENSE', text: 'zeta licence' }],
        },
      ],
    })
    expect(JSON.stringify(collectNotices([...ids].reverse(), root))).toBe(JSON.stringify(notices))
  })

  it('reads project-relative asset names from node_modules as packages', () => {
    install(modules('font'), { name: 'font', version: '5.0.0', license: 'OFL-1.1' })
    const notices = collectNotices(['node_modules/font/files/font.woff2'], root)
    expect(notices.packages.map(({ name }) => name)).toEqual(['font'])
  })

  it('merges one package version reached through two install paths', () => {
    install(modules('dup'), { name: 'dup', version: '1.0.0', license: 'MIT' })
    install(modules('other', 'node_modules', 'dup'), {
      name: 'dup',
      version: '1.0.0',
      license: 'MIT',
    })
    install(modules('other'), { name: 'other', version: '1.0.0', license: 'MIT' })
    const notices = collectNotices(
      [modules('dup', 'a.js'), modules('other', 'node_modules', 'dup', 'a.js')],
      root,
    )
    expect(notices.packages.map(({ name, version }) => `${name}@${version}`)).toEqual(['dup@1.0.0'])
  })

  it('attributes reviewed virtual modules to the packages that inject them', () => {
    install(modules('rolldown'), { name: 'rolldown', version: '1.4.0', license: 'MIT' })
    install(
      modules('vite'),
      { name: 'vite', version: '8.4.2', license: 'MIT' },
      { 'LICENSE.md': 'vite' },
    )
    const notices = collectNotices(
      ['\0rolldown/runtime.js', '\0vite/preload-helper.js', '\0vite/modulepreload-polyfill.js'],
      root,
    )
    expect(
      notices.packages.map(({ name, files }) => [name, files.map((file) => file.name)]),
    ).toEqual([
      ['rolldown', ['LICENSE']],
      ['vite', ['LICENSE.md']],
    ])
  })

  it('fails on a virtual module nobody reviewed', () => {
    expect(() => collectNotices(['\0commonjsHelpers.js'], root)).toThrow(
      'Bundle contains unreviewed virtual module "\\u0000commonjsHelpers.js"',
    )
  })

  it('fails on a bundled package without a licence file', () => {
    install(
      modules('bare'),
      { name: 'bare', version: '3.1.4', license: 'MIT' },
      { 'THIRD-PARTY-LICENSE': 'not its own' },
    )
    expect(() => collectNotices([modules('bare', 'index.js')], root)).toThrow(
      'Bundled package bare 3.1.4 has no licence file',
    )
  })

  it('fails on a package whose licence file is empty', () => {
    install(
      modules('hollow'),
      { name: 'hollow', version: '1.0.0', license: 'MIT' },
      { LICENSE: ' \n' },
    )
    expect(() => collectNotices([modules('hollow', 'index.js')], root)).toThrow(
      'Bundled package hollow 1.0.0 has an empty licence file LICENSE',
    )
  })

  it('fails on a package without a string licence', () => {
    install(modules('old'), { name: 'old', version: '1.0.0', license: { type: 'MIT' } })
    expect(() => collectNotices([modules('old', 'index.js')], root)).toThrow(
      'has no string name, version and license',
    )
  })

  it('fails on a module outside the repository', () => {
    const outside = path.join(path.dirname(repository), 'elsewhere', 'index.js')
    expect(() => collectNotices([outside], root)).toThrow('is outside the repository')
  })

  it('fails on an id that names no file in the repository', () => {
    expect(() => collectNotices(['virtual:helper'], root)).toThrow(
      'Bundle module "virtual:helper" is not a file in the repository',
    )
  })

  it('writes the notices of every chunk and asset when the bundle is generated', () => {
    install(modules('zeta'), { name: 'zeta', version: '2.0.0', license: 'MIT' })
    install(modules('font'), { name: 'font', version: '5.0.0', license: 'OFL-1.1' })
    const output = path.join(repository, 'out', 'notices.json')
    const plugin = thirdPartyNotices({ output })
    const hooks = plugin as unknown as {
      configResolved: (config: { root: string }) => void
      generateBundle: (
        this: { error: (message: string) => never },
        options: unknown,
        bundle: Record<string, unknown>,
      ) => void
    }
    hooks.configResolved({ root })
    const error = vi.fn((message: string): never => {
      throw new Error(message)
    })
    hooks.generateBundle.call(
      { error },
      {},
      {
        'index.js': { type: 'chunk', moduleIds: [modules('zeta', 'index.js')] },
        'font.woff2': { type: 'asset', originalFileNames: ['node_modules/font/a.woff2'] },
      },
    )
    const written = JSON.parse(readFileSync(output, 'utf8')) as { packages: { name: string }[] }
    expect(written.packages.map(({ name }) => name)).toEqual(['font', 'zeta'])
    expect(() =>
      hooks.generateBundle.call(
        { error },
        {},
        {
          'index.js': { type: 'chunk', moduleIds: ['\0unknown'] },
        },
      ),
    ).toThrow('unreviewed virtual module')
    expect(error).toHaveBeenCalledOnce()
  })
})

// Vite inlines a stylesheet's `@import` without a module the plugin can see,
// so a package imported from own CSS would ship unattributed.
describe('own stylesheets', () => {
  it('import no package', () => {
    const source = path.resolve(process.cwd(), 'src')
    const sheets = readdirSync(source, { recursive: true, encoding: 'utf8' }).filter((file) =>
      file.endsWith('.css'),
    )
    expect(sheets.length).toBeGreaterThan(0)
    for (const sheet of sheets) {
      const text = readFileSync(path.join(source, sheet), 'utf8')
      for (const match of text.matchAll(/@import\s+(?:url\()?\s*["']?([^"')\s;]+)/g)) {
        const specifier = match[1] ?? ''
        expect(specifier, `${sheet} imports ${specifier}`).toMatch(/^\.{0,2}\//)
      }
    }
  })
})
