import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'

import { afterEach, beforeEach, describe, expect, it } from 'vitest'

import { collectNotices } from '../scripts/third-party-notices.mjs'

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

    const ids = [
      modules('zeta', 'index.js'),
      modules('zeta', 'lib', 'deep.js?commonjs-proxy'),
      modules('@scope', 'pkg', 'dist', 'esm', 'index.mjs'),
      modules('zeta', 'node_modules', 'alpha', 'index.js'),
      path.join(root, 'src', 'main.tsx'),
      'src/fonts/inter.woff2',
      path.join(repository, 'src', 'shared.json'),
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
})
