window.__ModuleLoader__.load({
  id: '@zleap-ai/dsh-kg',
  factory(require) {
    const React = require('react')
    const h = React.createElement

    function ImageAttachment({ attachment, label, loadImage }) {
      const [src, setSrc] = React.useState(() => loadImage.peek?.(attachment) ?? null)
      const [failed, setFailed] = React.useState(false)
      React.useEffect(() => {
        let active = true
        setFailed(false)
        loadImage(attachment).then(url => {
          if (active) setSrc(url)
        }).catch(() => {
          if (active) setFailed(true)
        })
        return () => { active = false }
      }, [attachment, loadImage])
      if (failed) return h('div', { role: 'status' }, 'Image unavailable')
      if (src === null) return h('div', { role: 'status' }, 'Loading image…')
      return h('img', {
        src,
        alt: label,
        onError: () => setFailed(true),
        style: { display: 'block', maxWidth: '100%', maxHeight: '480px', objectFit: 'contain' },
      })
    }

    function ImageToolView(props) {
      if (props.phase !== 'result') return h('div', null, 'Read KG image')
      const content = Array.isArray(props.block.content) ? props.block.content : []
      const text = content.filter(part => part?.type === 'text').map(part => part.text).join('\n')
      if (props.block.isError) return h('div', { role: 'alert' }, text || 'KG image request failed')
      const images = content.filter(part => part?.type === 'image' && part.attachment?.attachmentId)
      if (images.length === 0) return h('div', null, text || 'No image returned')
      return h('figure', { style: { margin: '8px 0' } }, [
        h('div', { key: 'title', style: { marginBottom: '6px', fontWeight: 500 } }, 'Read KG image'),
        ...images.map((part, index) => h(ImageAttachment, {
          key: part.attachment.attachmentId || index,
          attachment: part.attachment,
          label: text || part.attachment.name || 'KG image',
          loadImage: props.loadImage,
        })),
        text ? h('figcaption', { key: 'caption', style: { marginTop: '6px', whiteSpace: 'pre-wrap' } }, text) : null,
      ])
    }

    return {
      inject: ['slots'],
      apply(ctx) {
        ctx.slots.inject('tool.call.toolview', () => ctx.slots.register({
          name: 'tool.call.toolview', key: 'kg_read_image', id: 'dsh-kg-image',
        }, ImageToolView))
      },
    }
  },
})
