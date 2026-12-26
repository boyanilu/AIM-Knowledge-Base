import type { AttachmentStore, ImageAttachmentRef } from '@deepseek-ai/dsh-attachment'
import { defineTool, type ValueSchemaSpec } from '@deepseek-ai/dsh-tools'
import type { KgConnectionManager } from '../connection/manager.js'
import type { ResolvedLocalConfig } from '../config.js'
import { decodeLocalEvidenceRef, KgApiError } from '../local/api-client.js'
import { localInputError, localOperation, requireToolCapability } from './local.js'

interface ImageToolResult {
  readonly title: string
  readonly image: ImageAttachmentRef
}

const IMAGE_OUTPUT_SCHEMA = {
  type: 'object', additionalProperties: false, properties: {
    title: { type: 'string', required: true },
    image: {
      type: 'object', additionalProperties: false, properties: {
        attachmentId: { type: 'string', required: true },
        mediaType: { type: 'string', required: true },
        bytes: { type: 'integer', required: true },
        width: { type: 'integer', required: true },
        height: { type: 'integer', required: true },
        name: { type: 'string' },
        originalDimensions: {
          type: 'object', additionalProperties: false, properties: {
            width: { type: 'integer', required: true }, height: { type: 'integer', required: true },
          },
        },
      },
    },
  },
} as const satisfies ValueSchemaSpec

export function createImageTool(
  manager: Pick<KgConnectionManager, 'ensureConnected'>,
  config: ResolvedLocalConfig,
  attachments: Pick<AttachmentStore, 'imageLimits' | 'saveImage'>,
) {
  return defineTool({
    name: 'kg_read_image',
    description: 'Read one KG image. Use image_url for an illustration OR evidence_ref and formula_index to verify one display formula against its original crop. Only inspect formulas on request or when a suspected OCR error matters.',
    parameters: {
      image_url: { type: 'string', description: 'Copy the exact KG imageUrl or KG asset link, including its query string. Absolute or origin-relative.' },
      evidence_ref: { type: 'string', description: 'For a formula, copy the opaque evidence_ref from kg_search.' },
      formula_index: { type: 'integer', description: 'One-based order of $$...$$ equations within the full chunk. Exclude inline math. This is not the printed equation number.' },
      caption: { type: 'string', description: 'Short source caption. Defaults to the downloaded filename.' },
    },
    output: {
      schema: IMAGE_OUTPUT_SCHEMA,
      render: (_args, value) => {
        const result = value as unknown as ImageToolResult
        return [
          { type: 'text' as const, text: `KG image: ${result.title}\n${result.image.mediaType}, ${result.image.width}x${result.image.height}, ${result.image.bytes} bytes` },
          { type: 'image' as const, attachment: result.image },
        ]
      },
    },
    timeoutMs: config.requestTimeoutMs,
    isConcurrencySafe: () => true,
    execute(args, exec) {
      return localOperation(manager, exec.signal, async connection => {
        requireToolCapability(connection, 'kg_read_image')
        const maxBytes = Math.min(attachments.imageLimits.maxImageBytes, attachments.imageLimits.maxMessageImageBytes)
        let downloaded
        if (args.evidence_ref !== undefined || args.formula_index !== undefined) {
          if (!connection.capabilities.capabilities.includes('knowledge.read.formula')) {
            localInputError('This KG server does not support knowledge.read.formula. Upgrade KG to verify a formula image.')
          }
          const index = args.formula_index
          if (args.image_url !== undefined || !args.evidence_ref || !Number.isSafeInteger(index) || !index || index < 1) {
            localInputError('Use either image_url or evidence_ref with a positive formula_index.')
          }
          let ref
          try {
            ref = decodeLocalEvidenceRef(args.evidence_ref)
          } catch {
            localInputError('Copy the exact evidence_ref from kg_search for the formula.')
          }
          try {
            downloaded = await connection.gateway.readFormula({ ...ref, index, maxBytes }, exec.signal)
          } catch (error) {
            if (error instanceof KgApiError && error.status === 409) {
              localInputError('The cited document changed. Search again before verifying the formula.')
            }
            if (error instanceof KgApiError && error.status === 404) {
              localInputError('No matching formula crop. Check the display equation order with kg_read or consult the original file. The formula remains unverified.')
            }
            throw error
          }
        } else {
          if (!args.image_url) localInputError('Provide image_url or evidence_ref with formula_index.')
          downloaded = await connection.gateway.readImage({ imageUrl: args.image_url, maxBytes }, exec.signal)
        }
        const image = await attachments.saveImage({
          data: downloaded.data, mediaType: downloaded.mediaType, name: downloaded.name,
        })
        return { title: args.caption?.trim() || downloaded.name, image }
      })
    },
    presentCall: args => ({ card: 'generic', title: 'Read KG image', kind: 'read', rawInput: args.caption ?? args.image_url ?? `Formula ${args.formula_index}` }),
  })
}
