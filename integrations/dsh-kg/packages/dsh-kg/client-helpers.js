import { fileAddressFor, fileMediaUrl, parseFileAddress } from '@deepseek-ai/dsh-util-workspace-path'
import { fromMarkdown } from 'mdast-util-from-markdown'
import { gfmFromMarkdown } from 'mdast-util-gfm'
import { mathFromMarkdown } from 'mdast-util-math'
import { gfm } from 'micromark-extension-gfm'
import { math } from 'micromark-extension-math'
export { registerConnectionSettings } from './client-settings.js'

// Bundled into the browser entry. React and DSH components stay owned by the host.
export const AIMPreview = {
  fileAddressFor, fileMediaUrl, parseFileAddress,
  fromMarkdown: text => fromMarkdown(text, {
    extensions: [gfm(), math()],
    mdastExtensions: [gfmFromMarkdown(), mathFromMarkdown()],
  }),
}
