import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { afterAll, beforeAll, beforeEach, describe, expect, it } from 'vitest'

import { ApiClientError, api } from '../api/client'

const server = setupServer()

beforeAll(() => {
  server.listen({ onUnhandledRequest: 'error' })
})

beforeEach(() => server.resetHandlers())
afterAll(() => {
  server.close()
})

describe('API client contract', () => {
  it('parses a successful response through the generated client', async () => {
    server.use(http.get('http://127.0.0.1/api/v1/health', () => HttpResponse.json({ status: 'ok' })))

    await expect(api.health()).resolves.toEqual({ status: 'ok' })
  })

  it('turns the shared error envelope into an actionable error', async () => {
    server.use(
      http.get('http://127.0.0.1/api/v1/health', () =>
        HttpResponse.json({ error: { code: 'backend_down', message: '服务暂不可用', details: { retry: true } } }, { status: 503 }),
      ),
    )

    const request = api.health()
    await expect(request).rejects.toMatchObject({ status: 503, code: 'backend_down', message: '服务暂不可用' })
    await expect(request).rejects.toBeInstanceOf(ApiClientError)
  })
})
