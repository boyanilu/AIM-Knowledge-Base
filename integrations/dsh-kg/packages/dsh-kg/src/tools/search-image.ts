import type { AttachmentStore } from '@deepseek-ai/dsh-attachment'
import { SessionLogOffset, type UserMessage } from '@deepseek-ai/dsh-session'
import type { ToolRunContext } from '@deepseek-ai/dsh-tools'
import { MAX_QUERY_CHARS } from '../runtime/protocol.js'
import { localInputError } from './local.js'

export type SearchImageStore = Pick<AttachmentStore, 'imageLimits' | 'readImage'>

/** Use the latest directly admitted user message. Pending inbox entries, injected
 * context, tool results and history from earlier turns cannot supply the image. */
export async function currentImageQuery(index: number, exec: ToolRunContext, store?: SearchImageStore) {
  if (!Number.isSafeInteger(index) || index < 1) localInputError('kg_search image_index must be a positive integer')
  const { agent, signal } = exec
  signal.throwIfAborted()
  const session = agent?.session
  const agents = agent?.ctx?.get('agents')
  const boundary = session && agents?.turnBoundaryOf?.(session)
  const start = boundary?.openTurnStartSeq
  const step = boundary?.lastStepBoundary
  if (!store?.readImage || !session?.readEvents || session.id !== agent?.id || !agents
    || start == null || !session.isOwnSeq(start) || step?.kind !== 'start' || step.seq <= start) {
    localInputError('kg_search requires a current user image in an active DSH turn')
  }

  const events = await session.readEvents(SessionLogOffset(start + 1))
  const callId = exec.rootCallId ?? exec.callId
  let message: UserMessage | undefined
  let executing = false
  for (const event of events) {
    if (event.type === 'user/message' && event.surfaceOp === 'append' && event.data.source.kind === 'user') {
      message = event.data
    }
    if (event.type === 'tool/call' && event.seq > step.seq && event.data.callId === callId) {
      executing = true
      break
    }
  }
  signal.throwIfAborted()
  if (!executing || !message) localInputError('kg_search could not identify the current user message')
  const image = message.content.filter(block => block.type === 'image')[index - 1]
  if (!image) localInputError('kg_search image_index does not identify an image in the current user message')
  const query = message.content.filter(block => block.type === 'text').map(block => block.text).join('').trim()
  if ([...query].length > MAX_QUERY_CHARS) localInputError('kg_search requires a user question of at most 4,000 characters')
  const ref = image.attachment
  if (!store.imageLimits.mediaTypes.includes(ref.mediaType)) localInputError('kg_search requires a supported image format')
  if (ref.width * ref.height > Math.min(8 * 1024 * 1024, store.imageLimits.maxImagePixels)) {
    localInputError('kg_search image exceeds the pixel limit')
  }
  const maxBytes = Math.min(10 * 1024 * 1024, store.imageLimits.maxImageBytes, store.imageLimits.maxMessageImageBytes)
  if (!Number.isSafeInteger(ref.bytes) || ref.bytes <= 0 || ref.bytes > maxBytes) localInputError('kg_search image exceeds the attachment size limit')
  const stored = await store.readImage(ref, signal)
  signal.throwIfAborted()
  const current = agents.turnBoundaryOf(session)
  if (stored.ref.attachmentId !== ref.attachmentId || stored.ref.mediaType !== ref.mediaType || stored.data.byteLength !== ref.bytes
    || current.openTurnStartSeq !== start || current.lastStepBoundary?.seq !== step.seq) {
    localInputError('kg_search could not verify the current user image')
  }
  return { query, image: { data: stored.data, mediaType: ref.mediaType } }
}
