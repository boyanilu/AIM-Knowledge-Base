import { readFile } from 'node:fs/promises'
import vm from 'node:vm'
import { describe, expect, it, vi } from 'vitest'

describe('KG image tool view', () => {
  it('loads a durable image through the session-authorized loader', async () => {
    const source = await readFile(new URL('../client.js', import.meta.url), 'utf8')
    let captured: any
    const effects: Array<() => void> = []
    const context = {
      window: { __ModuleLoader__: { load(value: unknown) { captured = value } } },
    }
    vm.createContext(context)
    vm.runInContext(source, context)
    const React = {
      createElement(type: unknown, props: Record<string, unknown> | null, ...children: unknown[]) {
        return { type, props: { ...props, children } }
      },
      useState(initial: unknown) {
        return [typeof initial === 'function' ? initial() : initial, vi.fn()]
      },
      useEffect(callback: () => void) { effects.push(callback) },
    }
    const module = captured.factory((name: string) => {
      if (name !== 'react') throw new Error(`unexpected module ${name}`)
      return React
    })
    const registrations: any[] = []
    const slots = {
      inject(_name: string, register: () => void) { register() },
      register(definition: unknown, component: unknown) { registrations.push({ definition, component }) },
    }
    module.apply({ slots })

    expect(registrations).toHaveLength(1)
    expect(registrations[0].definition).toMatchObject({ name: 'tool.call.toolview', key: 'kg_read_image' })
    expect(registrations[0].definition.children).toBeUndefined()
    const attachment = {
      attachmentId: 'attachment-1', mediaType: 'image/png', bytes: 4, width: 1, height: 1, name: 'p1.png',
    }
    const loadImage = Object.assign(vi.fn().mockResolvedValue('blob:loaded'), {
      peek: vi.fn().mockReturnValue('blob:cached'),
    })
    const view = registrations[0].component({
      phase: 'result',
      block: { isError: false, content: [
        { type: 'text', text: '展厅平面图' },
        { type: 'image', attachment },
      ] },
      loadImage,
    })

    function render(node: any): any {
      if (Array.isArray(node)) return node.map(render)
      if (node === null || typeof node !== 'object') return node
      if (typeof node.type === 'function') return render(node.type(node.props))
      return { ...node, props: { ...node.props, children: render(node.props?.children) } }
    }
    function findImage(node: any): any {
      if (Array.isArray(node)) {
        for (const child of node) {
          const found = findImage(child)
          if (found) return found
        }
        return undefined
      }
      if (node === null || typeof node !== 'object') return undefined
      if (node.type === 'img') return node
      return findImage(node.props?.children)
    }

    const rendered = render(view)
    expect(JSON.stringify(rendered)).toContain('Read KG image')
    expect(findImage(rendered)?.props).toMatchObject({ src: 'blob:cached', alt: '展厅平面图' })
    for (const effect of effects) effect()
    expect(loadImage).toHaveBeenCalledWith(attachment)
  })
})
