// Pure contract validation: rejected inputs never start a Python process.
import assert from 'node:assert/strict'
import { apply, default as plugin } from '../index.js'
const registered = new Map()
await apply({tools: {register: d => registered.set(d.name, d)}, systemPrompt: {section() {}}}, {})
const ask = registered.get('kb_ask')
assert.match(plugin.CONTRACT, /hybrid/)
assert.match(plugin.CONTRACT, /直接.*workspace/)
assert.match(plugin.CONTRACT, /主旨.*论证步骤.*关键例证/)
assert.match(plugin.CONTRACT, /600–1000/)
assert.match(ask.parameters.properties.workspace.description, /已知书名.*直接填入/)
for (const args of [{semantic: false}, {deep: false}, {mode: 'lexical'}, {scope: 'pages'}]) {
  await assert.rejects(ask.execute({query: 'test', ...args}, {}), /requires hybrid|must be one of/)
}
console.log('hybrid policy: 4 forbidden requests rejected without subprocess/network')

