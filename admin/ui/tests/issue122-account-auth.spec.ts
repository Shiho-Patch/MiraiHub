import { afterEach, describe, expect, it, vi } from 'vitest'
import { addMethodsFor, authStateOf, beginBrowserAuth, compileFlow, flowOf, pollBrowserAuth, submitAuthFallback } from '@/api/account-add'
import { AUTH_FIXTURES } from './fixtures/auth-flows'

afterEach(() => vi.unstubAllGlobals())

/** 平台 spec + 后端声明（生产里 `auth` 来自 /api/platforms）。 */
function specOf(id: string, storage = id) {
  const auth = AUTH_FIXTURES[storage]
  const methods = auth
    ? [
        ...(auth.send && auth.verify ? ['phone'] : []),
        ...(auth.begin && auth.poll ? ['authorize'] : []),
        'manual',
        'import',
      ]
    : []
  return { id, storage_platform: storage, auth, auth_methods: methods }
}

describe('issue #122 account auth flows', () => {
  it('registers WorkBuddy phone login and all browser authorization platforms', () => {
    expect(addMethodsFor(specOf('workbuddy')).map((item) => item.key)).toContain('phone')
    for (const id of ['trae', 'minimax', 'astudio', 'codar']) {
      expect(addMethodsFor(specOf(id)).map((item) => item.key)).toContain('authorize')
    }
  })

  it('passes the begin session identifier into the platform poll request', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ pending: true }), { status: 200 }))
    vi.stubGlobal('fetch', fetchMock)
    await pollBrowserAuth(specOf('trae'), { nonce: 'nonce-123' })
    expect(fetchMock).toHaveBeenCalledWith(
      expect.stringContaining('/api/trae/device/poll?nonce=nonce-123'),
      expect.objectContaining({ method: 'GET' }),
    )
  })

  it('keeps each flow mapped to the backend endpoint and query key', () => {
    expect(flowOf(specOf('minimax'))?.poll?.path).toBe('/api/minimax/device/poll')
    expect(flowOf(specOf('minimax'))?.poll?.query?.({ auth_id: 'a-1' })).toEqual({ auth_id: 'a-1' })
    expect(flowOf(specOf('astudio'))?.poll?.query?.({ auth_id: 'a-2' })).toEqual({ auth_id: 'a-2' })
    expect(flowOf(specOf('codar'))?.poll?.query?.({ auth_id: 'a-3' })).toEqual({ auth_id: 'a-3' })
  })

  it.each(['marvis', 'raccoon', 'wps-lingxi', 'minimax', 'astudio', 'codar'])('sends the auth_id returned by %s', async (id) => {
    const fetchMock = vi.fn().mockResolvedValue(new Response('{}', { status: 200 }))
    vi.stubGlobal('fetch', fetchMock)
    await pollBrowserAuth(specOf(id), { auth_id: 'session +/123' })
    expect(fetchMock.mock.calls[0]?.[0]).toContain('auth_id=session+%2B%2F123')
  })

  it('uses the selected international region when starting device authorization', async () => {
    const fetchMock = vi.fn().mockImplementation(() => Promise.resolve(new Response('{}', { status: 200 })))
    vi.stubGlobal('fetch', fetchMock)
    for (const id of ['trae-intl', 'minimax-intl']) {
      await beginBrowserAuth(specOf(id, id.replace(/-intl$/, '')))
      expect(fetchMock.mock.lastCall?.[0]).toContain('realm=intl')
    }
  })

  it('normalizes device links, codes, hints and terminal states', () => {
    expect(authStateOf({ verification_uri_complete: 'https://example.test/verify?code=ABC', user_code: 'ABC', hint: 'Confirm device' }))
      .toMatchObject({ state: 'opened', url: 'https://example.test/verify?code=ABC', userCode: 'ABC', message: 'Confirm device' })
    for (const status of ['expired', 'denied', 'canceled']) expect(authStateOf({ status }).state).toBe('failed')
    expect(authStateOf({ status: 'done', account: { account_id: 7 } }).state).toBe('authorized')
  })

  it.each([
    ['trae', '/api/trae/device/callback', { nonce: 'n-1', callback_url: 'callback' }],
    // AStudio 的兜底从「粘贴 Cookie」换成「手机号 + 验证码」：
    // 服务器拿验证码换会话，完全不开浏览器（2026-12-19 起）。
    ['astudio', '/api/astudio/auth/sms/login',
      { mobile: 'account', code: 'secret', auth_id: '' }],
    ['codar', '/api/codar/auth/password', { username: 'account', password: 'secret' }],
  ] as const)('submits %s fallback using the backend contract', async (id, path, body) => {
    const fetchMock = vi.fn().mockResolvedValue(new Response('{}', { status: 200 }))
    vi.stubGlobal('fetch', fetchMock)
    await submitAuthFallback(specOf(id), { value: ' callback ', username: ' account ', password: 'secret' }, { nonce: 'n-1' })
    expect(fetchMock.mock.calls[0]?.[0]).toBe(path)
    expect(JSON.parse(fetchMock.mock.calls[0]?.[1].body)).toEqual(body)
  })

  it('compiler is the only place platform wiring lives', () => {
    // 没有后端声明就没有任何授权入口（前端不再自带一份表）
    expect(compileFlow(undefined, 'codar')).toBeNull()
    expect(flowOf({ id: 'codar', storage_platform: 'codar' })).toBeNull()
  })
})
