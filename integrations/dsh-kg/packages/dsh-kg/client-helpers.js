import { fileAddressFor, fileMediaUrl, parseFileAddress } from '@deepseek-ai/dsh-util-workspace-path'
import { fromMarkdown } from 'mdast-util-from-markdown'
import { gfmFromMarkdown } from 'mdast-util-gfm'
import { mathFromMarkdown } from 'mdast-util-math'
import { gfm } from 'micromark-extension-gfm'
import { math } from 'micromark-extension-math'
export { registerConnectionSettings } from './client-settings.js'

function parseMarkdown(text) {
  return fromMarkdown(text, {
    extensions: [gfm(), math()],
    mdastExtensions: [gfmFromMarkdown(), mathFromMarkdown()],
  })
}

// KaTeX accepts only one tag per display. Keep both labels when they differ.
const pairedTags = /(?<!\\)\\tag[ \t]*\{([\p{L}\p{N}.:-]+)\}[ \t]*\\tag[ \t]*\{([\p{L}\p{N}.:-]+)\}(?=[ \t]*$)/mu
const doubleFence = /^ {0,3}\$\$[ \t]*\r?$/u
const joinedFence = /^ {0,3}\$\$\$\$[ \t]*\r?$/u

// Only complete groups of nonempty equations qualify. A text page can
// end mid-formula, and a long closing fence can precede ordinary prose.
function equationEnds(lines, first, last) {
  if (!doubleFence.test(lines[first]) || !doubleFence.test(lines[last])) return []
  const ends = []
  for (let i = first + 1; i <= last; i++) {
    if (i === last || joinedFence.test(lines[i])) {
      if (i === (ends.at(-1) ?? first) + 1) return []
      ends.push(i)
    } else if (!lines[i].trim() || /^ {0,3}(?:`{3,}|~{3,}|#{1,6}\s|\$\$)/u.test(lines[i])) return []
  }
  return ends
}

function previewMath(text) {
  const joins = []
  if (!text.includes('$$$$') && !pairedTags.test(text)) return { text, joins }

  // Mask possible joins without moving offsets. Otherwise micromark treats
  // $$$$ as a closing fence and can consume the next paragraph as math.
  const probe = text.replace(/^( {0,3})\$\$\$\$(?=[ \t]*$)/gmu, '$1....')
  const lines = text.split('\n')
  for (const node of parseMarkdown(probe).children) {
    if (node.type !== 'math') continue
    const first = node.position.start.line - 1
    const last = node.position.end.line - 1
    for (const i of equationEnds(lines, first, last)) {
      lines[i - 1] = lines[i - 1].replace(pairedTags, (_, a, b) =>
        a === b ? `\\tag{${a}}` : `\\tag*{(${a})\\quad(${b})}`)
      if (i === last) continue
      const cr = lines[i].endsWith('\r') ? '\r' : ''
      const marker = lines[i].slice(0, lines[i].indexOf('$')) + '$$' + cr
      lines[i] = marker + '\n' + cr + '\n' + marker
      joins.push(i + 1)
    }
  }
  return { text: lines.join('\n'), joins }
}

// Bundled into the browser entry. React and DSH components stay owned by the host.
export const AIMPreview = {
  fileAddressFor, fileMediaUrl, parseFileAddress, fromMarkdown: parseMarkdown, previewMath,
}
