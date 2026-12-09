/**
 * Tianwen cryptanalysis skill provider for DeepSeek Harness.
 *
 * Registers the bundled `tianwen-cryptanalysis` skill through `ctx.skills`, the
 * same mechanism the first-party `dsh-skill-badge` plugin uses. Registering at
 * runtime (rather than relying on `dsh-skill-filesystem` scanning) keeps this
 * package self-contained: installing the plugin is enough for the skill to
 * appear, with no config edits and no extra skill root.
 *
 * The skill body ships as `skills/tianwen-cryptanalysis/SKILL.md`. Its
 * frontmatter is stripped before registration because the registry consumes
 * name/description as structured fields, and the model should not see the YAML
 * fence as part of the instructions.
 *
 * @module tianwen-cryptanalysis
 */

import { readFile } from 'node:fs/promises'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const HERE = dirname(fileURLToPath(import.meta.url))
/** Package root, one level above `lib/`. */
const PLUGIN_ROOT = join(HERE, '..')
const SKILL_DIR = join(PLUGIN_ROOT, 'skills', 'tianwen-cryptanalysis')
const SKILL_FILE = join(SKILL_DIR, 'SKILL.md')

/** Provider name registered on `ctx.skills`. */
const PROVIDER_NAME = 'tianwen-cryptanalysis'

/**
 * Rank for duplicate-name resolution. Matches the value the harness uses for
 * bundled skill roots, so a user's own project skill of the same name still
 * wins by landing in a nearer layer.
 */
const RANK = 600

const DESCRIPTION =
  'Runs oracle-certified cryptanalysis campaigns with Tianwen Agent, including ' +
  'post-quantum targets such as LWE and lattice instances, plus block-cipher, ' +
  'hash and ARX challenges. Use when asked to attack or evaluate reduced-round ' +
  'AES, Keccak, RIPEMD-128 or LWE problems, to design a challenge specification ' +
  'with acceptance criteria, to drive a multi-agent search with a pinned ' +
  'verifier, or to verify cryptanalytic claims before publishing them. Works with ' +
  'any OpenAI-compatible model profile. Covers environment setup, challenge ' +
  'compilation, campaign orchestration, progress monitoring, resumption, and ' +
  'export of verification reports.'

const WHEN_TO_USE =
  'Reach for this when a cryptanalysis task must end in a verifier decision ' +
  'rather than a plausible narrative, or when a Tianwen campaign has to be ' +
  'compiled, launched, monitored or reported on.'

/**
 * Split YAML frontmatter from a Markdown document.
 *
 * Only a leading `---` fence in the first line counts. A document without one
 * is returned unchanged, so a missing fence degrades to "body is the whole
 * file" instead of throwing at registration time.
 *
 * @param {string} text Raw file contents.
 * @returns {{frontmatter: Record<string, string>, body: string}}
 */
function splitFrontmatter(text) {
  const normalized = text.replace(/^\uFEFF/, '')
  if (!normalized.startsWith('---')) return { frontmatter: {}, body: normalized }

  const end = normalized.indexOf('\n---', 3)
  if (end === -1) return { frontmatter: {}, body: normalized }

  const header = normalized.slice(3, end)
  const body = normalized.slice(end + 4).replace(/^\r?\n/, '')

  const frontmatter = {}
  for (const line of header.split(/\r?\n/)) {
    const match = /^([A-Za-z0-9_-]+):\s*(.*)$/.exec(line.trim())
    if (!match) continue
    frontmatter[match[1]] = match[2].trim()
  }
  return { frontmatter, body }
}

/**
 * Absolute-path preamble.
 *
 * Script invocations in the skill body are written relative to the plugin root.
 * That root moves with every install (a checkout, `node_modules`, a marketplace
 * cache), so the body would otherwise be a guessing game for the model. Stating
 * it once at the top keeps every command copy-pasteable.
 *
 * @param {string} body Skill instructions.
 * @returns {string} Instructions with the resolved root prefixed.
 */
function withPluginRoot(body) {
  const preamble = [
    `> **Plugin root:** \`${PLUGIN_ROOT}\``,
    '> Every relative script path below resolves against this directory. Set',
    '> `TIANWEN_HOME` to this root when invoking the scripts from another cwd.',
    '',
  ].join('\n')
  return `${preamble}${body}`
}

const provider = {
  name: PROVIDER_NAME,

  list() {
    return Promise.resolve([
      {
        name: 'tianwen-cryptanalysis',
        description: DESCRIPTION,
        whenToUse: WHEN_TO_USE,
        invocation: { modelInvocable: true, userInvocable: true },
        provider: PROVIDER_NAME,
        source: 'bundled',
        resourceBase: { kind: 'directory', path: SKILL_DIR },
        rank: RANK,
        locator: SKILL_FILE,
      },
    ])
  },

  async get() {
    const raw = await readFile(SKILL_FILE, 'utf8')
    const { body } = splitFrontmatter(raw)
    return {
      name: 'tianwen-cryptanalysis',
      description: DESCRIPTION,
      whenToUse: WHEN_TO_USE,
      invocation: { modelInvocable: true, userInvocable: true },
      provider: PROVIDER_NAME,
      source: 'bundled',
      resourceBase: { kind: 'directory', path: SKILL_DIR },
      content: withPluginRoot(body),
    }
  },
}

/** Cordis plugin name. */
export const name = 'tianwen-cryptanalysis'

/** The skill registry this plugin contributes to. */
export const inject = ['skills']

/**
 * Register the bundled provider on `ctx.skills`.
 *
 * @param {import('@deepseek-ai/cordis').Context} ctx Host context.
 */
export function apply(ctx) {
  ctx.skills.registerProvider(() => provider)
}
