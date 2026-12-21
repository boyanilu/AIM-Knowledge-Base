import type { ToolCallView } from '@deepseek-ai/dsh-tools'

export function presentSearchCall(args: { readonly query?: string; readonly image_index?: number }): ToolCallView {
  const rawInput = args.image_index === undefined ? args.query ?? '' : `Image #${args.image_index}`
  return { card: 'generic', title: 'Search KG knowledge', kind: 'search', rawInput }
}

export function presentReadCall(args: { readonly evidence_ref: string }): ToolCallView {
  return { card: 'generic', title: 'Read KG evidence', kind: 'read', rawInput: args.evidence_ref }
}
