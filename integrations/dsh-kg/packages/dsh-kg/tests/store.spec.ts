import { describe, expect, it, vi } from 'vitest'
import { credentialKey, type CredentialKey, type CredentialRecord } from '@deepseek-ai/dsh-credentials'
import type { KgConnectionDescriptor } from '../src/connection/types.js'
import type { KgLocalSettings } from '../src/connection/types.js'
import {
  KG_SETTINGS_NAMESPACE, KgConnectionStore, type KgConnectionStoreDeps, type KgConnectionSettings,
} from '../src/connection/store.js'

const descriptor: KgConnectionDescriptor = {
  schemaVersion: 1,
  name: '我的 KG',
  apiUrl: 'https://kg.example.test/api',
  mcpUrl: 'https://kg.example.test/mcp',
  accessToken: 'secret-token',
  defaultSourceId: 'source-1',
}

const DEFAULT_SETTINGS: KgLocalSettings = {
  schemaVersion: 1,
  mode: 'local',
  name: '',
  apiUrl: '',
  mcpUrl: '',
  defaultSourceId: null,
  credentialId: 'local',
}

function memoryStore() {
  let settings: Record<string, unknown> = {}
  const records = new Map<CredentialKey, unknown>()
  const credentials = {
    async readRecord(key: CredentialKey): Promise<CredentialRecord | undefined> {
      return records.get(key) as CredentialRecord | undefined
    },
    async modifyRecord(
      key: CredentialKey,
      mutate: (current: CredentialRecord | undefined) => Promise<CredentialRecord | undefined>,
    ): Promise<CredentialRecord | undefined> {
      const next = await mutate(records.get(key) as CredentialRecord | undefined)
      if (next !== undefined) records.set(key, next)
      return next
    },
    async deleteRecord(key: CredentialKey): Promise<void> {
      records.delete(key)
    },
    replace(key: CredentialKey, record: unknown): void {
      records.set(key, record)
    },
  }
  const scope = {
    get(): KgLocalSettings {
      return { ...DEFAULT_SETTINGS, ...settings } as KgLocalSettings
    },
    async update(patch: object): Promise<void> {
      settings = { ...settings, ...patch }
    },
    async replace(next: object): Promise<void> {
      settings = { ...next }
    },
  } satisfies KgConnectionSettings
  const deps = { credentials, settings: scope, profile: 'web' } satisfies KgConnectionStoreDeps
  return { store: new KgConnectionStore(deps), settings: scope, credentials }
}

describe('KgConnectionStore', () => {
  it('stores endpoints in settings and the token in one owned grant record', async () => {
    const { store, settings, credentials } = memoryStore()

    await store.save(descriptor)

    expect(settings.get()).toMatchObject({
      mode: 'local',
      name: '我的 KG',
      apiUrl: descriptor.apiUrl,
      mcpUrl: descriptor.mcpUrl,
      credentialId: 'local',
    })
    expect(settings.get()).not.toHaveProperty('accessToken')
    await expect(credentials.readRecord(credentialKey('dsh-kg', 'local'))).resolves.toEqual({
      kind: 'grant',
      payload: { schemaVersion: 1, accessToken: descriptor.accessToken },
    })
    await expect(store.load()).resolves.toEqual(descriptor)
  })

  it('reads the current stored grant on every load', async () => {
    const { store, credentials } = memoryStore()
    await store.save(descriptor)
    credentials.replace(credentialKey('dsh-kg', 'local'), {
      kind: 'grant', payload: { schemaVersion: 1, accessToken: 'rotated-token' },
    })

    await expect(store.load()).resolves.toEqual({ ...descriptor, accessToken: 'rotated-token' })
  })

  it('keeps editor credentials scoped to the profile and the verified endpoint pair', async () => {
    const { store, credentials, settings } = memoryStore()
    await store.save(descriptor)
    await store.save({ ...descriptor, accessToken: 'web-token' }, 'profile')
    await expect(store.load()).resolves.toMatchObject({ accessToken: 'web-token' })
    const other = new KgConnectionStore({ profile: 'desktop', credentials, settings })
    await expect(other.load()).rejects.toThrow(/is missing/)
    await expect(credentials.readRecord(credentialKey('dsh-kg', 'local'))).resolves.toMatchObject({
      payload: { accessToken: descriptor.accessToken },
    })
    await settings.replace({ ...settings.get(), mcpUrl: 'https://other.test/mcp/' })
    await expect(store.load()).rejects.toThrow(/does not match/)
  })

  it('restores a working connection if the credential provider rejects the new credential', async () => {
    const { store, credentials, settings } = memoryStore()
    await store.save(descriptor)
    const before = settings.get()
    vi.spyOn(credentials, 'modifyRecord').mockRejectedValueOnce(new Error('credential write denied'))
    await expect(store.save({ ...descriptor, apiUrl: 'https://new.test/api' }, 'profile')).rejects.toThrow(/denied/)
    expect(settings.get()).toEqual(before)
    await expect(store.load()).resolves.toEqual(descriptor)
  })

  it('rejects a malformed stored grant with a structured configuration error', async () => {
    const { store, credentials } = memoryStore()
    await store.save(descriptor)
    credentials.replace(credentialKey('dsh-kg', 'local'), {
      kind: 'grant', payload: { schemaVersion: 1, accessToken: '' },
    })

    await expect(store.load()).rejects.toMatchObject({
      code: 'KG_CONNECTION_CONFIG_INVALID',
      field: 'credential.payload.accessToken',
    })
  })

  it.each([
    ['name', '', 'settings.name'],
    ['apiUrl', 'not a URL', 'settings.apiUrl'],
    ['mcpUrl', 'ftp://kg.example.test/mcp', 'settings.mcpUrl'],
    ['defaultSourceId', '', 'settings.defaultSourceId'],
  ] as const)('reports the malformed stored %s field', async (setting, value, field) => {
    const { store, settings } = memoryStore()
    await store.save(descriptor)
    await settings.replace({ ...settings.get(), [setting]: value })

    await expect(store.load()).rejects.toMatchObject({
      code: 'KG_CONNECTION_CONFIG_INVALID',
      field,
    })
  })

  it.each(['apiUrl', 'mcpUrl'] as const)('never accepts userinfo from stored %s settings', async field => {
    const { store, settings } = memoryStore()
    await store.save(descriptor)
    await settings.replace({ ...settings.get(), [field]: 'https://user:secret@kg.example/path' })
    await expect(store.load()).rejects.toMatchObject({ field: `settings.${field}` })
  })

  it('clears only the owned grant and resets settings to their registered defaults', async () => {
    const { store, settings, credentials } = memoryStore()
    const otherKey = credentialKey('another-plugin', 'other')
    const otherRecord: CredentialRecord = { kind: 'grant', payload: { accessToken: 'other-token' } }
    credentials.replace(otherKey, otherRecord)
    await store.save(descriptor)

    await store.clear()

    expect(settings.get()).toEqual(DEFAULT_SETTINGS)
    await expect(credentials.readRecord(credentialKey('dsh-kg', 'local'))).resolves.toBeUndefined()
    await expect(credentials.readRecord(otherKey)).resolves.toEqual(otherRecord)
    await expect(store.load()).resolves.toBeUndefined()
  })
})

describe('registerKgSettings', () => {
  it('uses a host-compatible literal settings namespace', () => {
    expect(KG_SETTINGS_NAMESPACE).toBe('dsh-kg')
  })

})
