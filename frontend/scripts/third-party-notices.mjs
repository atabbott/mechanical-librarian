import { existsSync, mkdirSync, readdirSync, readFileSync, writeFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import path from 'node:path'

// Modules Rolldown and Vite inject into the bundle, mapped to the package whose
// source and licence they come from.
const virtualModules = new Map([
  ['\0rolldown/runtime.js', 'rolldown'],
  ['\0vite/preload-helper.js', 'vite'],
  ['\0vite/modulepreload-polyfill.js', 'vite'],
])
const licenceFile = /^(licen[cs]e|copying|notice|copyright|unlicense)([-._].*)?$/i
const marker = '/node_modules/'

const byCodePoint = (left, right) => (left < right ? -1 : left > right ? 1 : 0)

function packageRoot(file) {
  const index = file.lastIndexOf(marker)
  const start = index + marker.length
  const segments = file.slice(start).split('/')
  const name = segments[0]?.startsWith('@') ? segments.slice(0, 2).join('/') : segments[0]
  return file.slice(0, start) + name
}

function readPackage(directory) {
  const manifest = JSON.parse(readFileSync(path.join(directory, 'package.json'), 'utf8'))
  const { name, version, license } = manifest
  if (typeof name !== 'string' || typeof version !== 'string' || typeof license !== 'string') {
    throw new Error(`Package at ${directory} has no string name, version and license`)
  }
  const files = readdirSync(directory, { withFileTypes: true })
    .filter((entry) => entry.isFile() && licenceFile.test(entry.name))
    .map((entry) => ({
      name: entry.name,
      text: readFileSync(path.join(directory, entry.name), 'utf8'),
    }))
    .sort((left, right) => byCodePoint(left.name, right.name))
  if (files.length === 0) {
    throw new Error(`Bundled package ${name} ${version} has no licence file`)
  }
  const blank = files.find((file) => file.text.trim() === '')
  if (blank) {
    throw new Error(`Bundled package ${name} ${version} has an empty licence file ${blank.name}`)
  }
  return { name, version, license, files }
}

// Every module id must be a file in an npm package, a reviewed virtual module,
// or an existing own source file in the repository that holds the frontend root
// (the bundle imports src/mechanical_librarian/interfaces/web/settings_vocabulary.json).
// Anything else cannot be accounted for and fails.
export function collectNotices(ids, root) {
  const require = createRequire(path.join(root, 'package.json'))
  const repository = path.dirname(root)
  const roots = new Set()
  for (const id of ids) {
    if (id.startsWith('\0')) {
      const owner = virtualModules.get(id)
      if (owner === undefined) {
        throw new Error(`Bundle contains unreviewed virtual module ${JSON.stringify(id)}`)
      }
      roots.add(path.dirname(require.resolve(`${owner}/package.json`)))
      continue
    }
    const file = path.resolve(root, id.split('?', 1)[0])
    if (file.includes(marker)) {
      roots.add(packageRoot(file))
      continue
    }
    const relative = path.relative(repository, file)
    if (relative === '' || relative.startsWith('..') || path.isAbsolute(relative)) {
      throw new Error(`Bundle module ${JSON.stringify(id)} is outside the repository`)
    }
    if (!existsSync(file)) {
      throw new Error(`Bundle module ${JSON.stringify(id)} is not a file in the repository`)
    }
  }
  const packages = new Map()
  for (const directory of [...roots].sort(byCodePoint)) {
    const notice = readPackage(directory)
    const key = `${notice.name}\0${notice.version}`
    if (!packages.has(key)) packages.set(key, notice)
  }
  return {
    schema: 'browser-bundle-notices-v1',
    packages: [...packages.values()].sort(
      (left, right) =>
        byCodePoint(left.name, right.name) || byCodePoint(left.version, right.version),
    ),
  }
}

export function thirdPartyNotices({ output }) {
  let root = process.cwd()
  return {
    name: 'third-party-notices',
    apply: 'build',
    configResolved(config) {
      root = config.root
    },
    generateBundle(_options, bundle) {
      const ids = []
      for (const item of Object.values(bundle)) {
        ids.push(...(item.type === 'chunk' ? item.moduleIds : item.originalFileNames))
      }
      let notices
      try {
        notices = collectNotices(ids, root)
      } catch (error) {
        this.error(error instanceof Error ? error.message : String(error))
      }
      mkdirSync(path.dirname(output), { recursive: true })
      writeFileSync(output, `${JSON.stringify(notices, null, 2)}\n`, 'utf8')
    },
  }
}
