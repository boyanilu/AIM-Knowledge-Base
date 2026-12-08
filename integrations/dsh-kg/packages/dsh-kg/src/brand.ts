/** A string whose meaning is a configured KG namespace. */
export type KgNamespaceId = string & { readonly __brand: 'KgNamespaceId' }

/** An opaque reference returned by `kg_search` and consumed by `kg_read`. */
export type KgEvidenceRef = string & { readonly __brand: 'KgEvidenceRef' }

/** Validate and brand a namespace at a wire or configuration boundary. */
export function kgNamespaceId(value: string): KgNamespaceId {
  if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,35}$/.test(value)) {
    throw new TypeError(`invalid KG namespace id: ${JSON.stringify(value)}`)
  }
  return value as KgNamespaceId
}

/** Validate and brand an opaque evidence reference at a wire boundary. */
export function kgEvidenceRef(value: string): KgEvidenceRef {
  if (!/^[A-Za-z0-9_-]+$/.test(value) || value.length > 4096) {
    throw new TypeError('invalid KG evidence reference')
  }
  return value as KgEvidenceRef
}
