import type { ToolCallView } from '@deepseek-ai/dsh-tools/presentation'

export function presentSearchCall(args: { readonly query: string }): ToolCallView {
  return { card: 'generic', title: 'Search KG knowledge', kind: 'search', rawInput: args.query }
}

export function presentReadCall(args: { readonly evidence_ref: string }): ToolCallView {
  return { card: 'generic', title: 'Read KG evidence', kind: 'read', rawInput: args.evidence_ref }
}
