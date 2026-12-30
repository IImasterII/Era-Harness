// UI-only live output; durable session events remain the source of truth.
export const name = 'era-stream-relay'
export const inject = ['agents']

export function apply(ctx) {
  const output = process.stdout
  ctx.on('agent/assistant-stream', ({ agent, frame }) => {
    if (frame.type !== 'chunk' || frame.chunk.type !== 'text-delta') return
    if (output.destroyed || output.writableNeedDrain) return
    const notification = {
      jsonrpc: '2.0',
      method: 'era.assistant-stream',
      params: { sessionId: String(agent.session.id), text: frame.chunk.text },
    }
    output.write(JSON.stringify(notification) + '\n')
  })
}
