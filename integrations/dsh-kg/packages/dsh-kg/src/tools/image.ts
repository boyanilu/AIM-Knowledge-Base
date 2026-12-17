import type { AttachmentStore, ImageAttachmentRef } from '@deepseek-ai/dsh-attachment'
import { defineTool, type ValueSchemaSpec } from '@deepseek-ai/dsh-tools'
import type { KgConnectionManager } from '../connection/manager.js'
import type { ResolvedLocalConfig } from '../config.js'
import { localOperation, requireToolCapability } from './local.js'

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
    description: 'Download one image asset returned by kg_search or kg_read through the authenticated KG connection and return a durable DSH image attachment. Only KG source asset addresses are accepted.',
    parameters: {
      image_url: { type: 'string', required: true, description: 'Copy the exact KG imageUrl or KG asset link, including its query string. Absolute or origin-relative.' },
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
        const downloaded = await connection.gateway.readImage({ imageUrl: args.image_url, maxBytes }, exec.signal)
        const image = await attachments.saveImage({
          data: downloaded.data, mediaType: downloaded.mediaType, name: downloaded.name,
        })
        return { title: args.caption?.trim() || downloaded.name, image }
      })
    },
    presentCall: args => ({ card: 'generic', title: 'Read KG image', kind: 'read', rawInput: args.caption ?? args.image_url }),
  })
}
