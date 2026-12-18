/** A versioned local KG connection, as exported by the KG application. */
export interface KgConnectionDescriptor {
  readonly schemaVersion: 1
  readonly name: string
  readonly apiUrl: string
  readonly mcpUrl: string
  readonly accessToken: string
  readonly defaultSourceId?: string | null
}

/** The non-sensitive portion of a saved local KG connection. */
export interface KgLocalSettings {
  readonly schemaVersion: 1
  readonly mode: 'local'
  readonly name: string
  readonly apiUrl: string
  readonly mcpUrl: string
  readonly defaultSourceId?: string | null
  readonly credentialId: 'local' | 'profile'
}

/** The credential payload kept separately from local settings. */
export interface KgCredentialPayload {
  readonly schemaVersion: 1
  readonly accessToken: string
}

/** The versioned dsh integration capabilities advertised by KG. */
export interface KgCapabilityDescriptor {
  readonly schemaVersion: 1
  readonly capabilities: readonly string[]
  readonly upload?: {
    readonly maxMb: number
    readonly extensions: readonly string[]
  }
  readonly defaultSourceId?: string | null
}
