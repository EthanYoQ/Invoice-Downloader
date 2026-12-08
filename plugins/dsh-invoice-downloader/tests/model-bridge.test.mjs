import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import test from 'node:test'
import { Context } from '@deepseek-ai/cordis'
import { checkSessionLog } from '@deepseek-ai/dsh-session'
import { ArraySessionData, SessionDataService } from '@deepseek-ai/dsh-session-data'
import SessionStore from '@deepseek-ai/dsh-session-store'

const scanner = readFileSync(join(import.meta.dirname, '..', 'src', 'invoice-scanner.ts'), 'utf8')
const storage = readFileSync(join(import.meta.dirname, '..', 'src', 'storage.ts'), 'utf8')

test('model extraction uses a prepared DSH stream and records its exact input', () => {
  assert.match(scanner, /const prepared = await this\.llmContext\.llm\.prepareCall\(/)
  assert.match(scanner, /prepared\.stream\(\{ \.\.\.prepared\.config, messages: \[message\] \}\)/)
  assert.match(scanner, /new TextResponseAssembler\(\)/)
  assert.doesNotMatch(scanner, /\.stream\(\{\}\)/)
  assert.match(storage, /createInvoiceUserMessage\(/)
  assert.match(storage, /session\.append\('user\/message', message, \{ surfaceOp: 'append' \}\)/)
})

class MemorySessionData extends SessionDataService {
  createData(header, options) {
    return Promise.resolve(new ArraySessionData(
      checkSessionLog(header.id, header, options.seed, options.inheritedEventCount, 'snapshot'),
    ))
  }

  open(id) {
    return Promise.reject(new Error(`no stored session ${id}`))
  }
}

test('each scan publishes a live DSH session that records the exact model-visible text', async () => {
  const { ScanSessionManager } = await import('../lib/storage.js')
  const root = new Context()
  await root.plugin(SessionStore)
  await root.plugin(MemorySessionData)
  const host = Promise.withResolvers()
  const fiber = root.plugin({
    inject: ['sessions', 'sessionData'],
    apply(ctx) {
      host.resolve(ctx)
    },
  })
  const ctx = await host.promise
  const announced = []
  ctx.on('session/created', session => announced.push(session.id))

  const manager = new ScanSessionManager()
  manager.setContext(ctx)
  const created = await manager.createSession('fixture-job')
  const message = manager.logModelVisible(created.sessionId, { inputText: 'fixture OCR text' })

  assert.equal(message.role, 'user')
  assert.equal(message.source.kind, 'plugin')
  assert.equal(message.source.plugin, 'invoice-downloader')
  assert.deepEqual(message.content, [{ type: 'text', text: 'fixture OCR text' }])
  assert.deepEqual(announced, [created.sessionId])
  const session = ctx.sessions.get(created.sessionId)
  const events = await session.readonlyView().readEvents()
  assert.deepEqual(events.map(event => event.type), ['user/message'])
  assert.equal(events[0].data.content[0].text, 'fixture OCR text')

  await fiber.dispose()
  assert.equal(root.sessions.get(created.sessionId), undefined)
})

test('model extraction collects streamed text without importing a private DSH runtime package', async () => {
  const { InvoiceScanner } = await import('../lib/invoice-scanner.js')
  const scanner = new InvoiceScanner({ spawn() { throw new Error('not used') } }, {
    pythonPath: 'fixture-python',
    engineRoot: 'fixture-engine',
    adapterRoot: 'fixture-adapter',
    deadlineMs: 1_000,
    graceMs: 1,
    imapFetchTimeoutSeconds: 1,
  })
  scanner.setLlmContext({
    agentDefaultModel: { currentSelection() { return { provider: 'fixture', model: 'fixture-model' } } },
    llm: {
      async prepareCall() {
        return {
          config: {},
          async *stream() {
            yield { type: 'text-delta', index: 0, text: '{"seller":"Fixture"}' }
            yield { type: 'finish', reason: { kind: 'stop' } }
          },
        }
      },
    },
  })
  const response = await scanner.extractWithModel(
    { requestId: 'fixture-request', ocrText: 'fixture OCR' },
    () => ({ id: 'fixture-message', role: 'user', content: [], source: { kind: 'plugin', plugin: 'invoice-downloader' } }),
  )
  assert.deepEqual(response, {
    requestId: 'fixture-request',
    extractedFields: { seller: 'Fixture' },
    rawModelOutput: '{"seller":"Fixture"}',
  })
})

async function sessionHost(SessionData = MemorySessionData) {
  const root = new Context()
  await root.plugin(SessionStore)
  await root.plugin(SessionData)
  const host = Promise.withResolvers()
  const fiber = root.plugin({
    inject: ['sessions', 'sessionData'],
    apply(ctx) {
      host.resolve(ctx)
    },
  })
  return { ctx: await host.promise, fiber }
}

test('text for the model is refused once the scan session is gone', async () => {
  const { ScanSessionManager } = await import('../lib/storage.js')
  const { ctx, fiber } = await sessionHost()
  const manager = new ScanSessionManager()
  manager.setContext(ctx)
  const created = await manager.createSession('fixture-job')

  await fiber.dispose()

  assert.throws(() => manager.logModelVisible(created.sessionId, { inputText: 'fixture OCR text' }))
})

test('a scan session interrupted by plugin unload is not reported as created', async () => {
  const { ScanSessionManager } = await import('../lib/storage.js')
  const gate = Promise.withResolvers()
  const creating = Promise.withResolvers()
  class SlowSessionData extends MemorySessionData {
    async createData(header, options) {
      creating.resolve()
      await gate.promise
      return super.createData(header, options)
    }
  }
  const { ctx, fiber } = await sessionHost(SlowSessionData)
  const manager = new ScanSessionManager()
  manager.setContext(ctx)

  const pending = manager.createSession('fixture-job')
  await creating.promise
  const disposed = fiber.dispose()
  gate.resolve()
  await disposed

  await assert.rejects(pending)
})
