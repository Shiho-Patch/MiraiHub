import { describe, expect, it } from 'vitest'
import {
  AUTH_STEPS,
  COUNTRY_CODES,
  addMethodsFor,
  addResultText,
  authStateOf,
  authStepIndex,
  compileFlow,
  defaultVerify,
  importLocalText,
  importModeOf,
  importStorageOf,
  manualHint,
  maskPhone,
  methodEnabled,
  parseImportText,
  scanPreviewRows,
  scanSummary,
  storageOf,
  validatePhoneForm,
  type PhoneForm,
  type PlatformAddSpec,
  type ScanLocalPayload,
} from '@/api/account-add'
import { AUTH_FIXTURES } from './fixtures/auth-flows'

function spec(overrides: Partial<PlatformAddSpec> = {}): PlatformAddSpec {
  return {
    id: 'workbuddy',
    label: 'WorkBuddy',
    storage_platform: 'workbuddy',
    auth_mode: 'local-scan',
    supports_local_scan: true,
    actions: ['scan', 'import'],
    ...overrides,
  } as PlatformAddSpec
}

const form: PhoneForm = { country: '+86', phone: '13800138000', code: '123456' }

describe('添加方式的能力声明', () => {
  it('WorkBuddy：手机号登录 + 官方页授权 + 手动 + 导入 + 扫描', () => {
    const methods = addMethodsFor(
      spec({ auth: AUTH_FIXTURES.workbuddy, auth_methods: ['phone', 'authorize', 'manual', 'import'] }),
    ).map((method) => method.key)
    expect(methods).toEqual(['phone', 'authorize', 'manual', 'import', 'scan'])
    expect(methodEnabled(spec(), 'scan')).toBe(true)
    expect(methodEnabled(spec({ auth: AUTH_FIXTURES.workbuddy }), 'phone')).toBe(true)
    expect(methodEnabled(spec({ auth: AUTH_FIXTURES.workbuddy }), 'authorize')).toBe(true)
  })

  it('方式清单听后端：`auth_methods` 没声明手机号就不出现手机号', () => {
    expect(
      addMethodsFor(
        spec({
          id: 'loomy',
          storage_platform: 'loomy',
          supports_local_scan: false,
          auth: AUTH_FIXTURES.loomy,
          auth_methods: ['phone', 'manual', 'import'],
        }),
      ).map((m) => m.key),
    ).toEqual(['phone', 'manual', 'import'])
    // Marvis 只有扫码授权，没有手机号登录
    expect(
      addMethodsFor(
        spec({
          id: 'marvis',
          storage_platform: 'marvis',
          auth_mode: 'qr-auth',
          supports_local_scan: false,
          auth: AUTH_FIXTURES.marvis,
          auth_methods: ['authorize', 'manual', 'import'],
        }),
      ).map((m) => m.key),
    ).toEqual(['authorize', 'manual', 'import'])
  })

  it('import-only 平台不给授权类入口；trae-cn 归一到 trae', () => {
    const methods = addMethodsFor(
      spec({
        id: 'trae-cn',
        storage_platform: 'trae',
        auth_mode: 'import-only',
        supports_local_scan: true,
        auth: AUTH_FIXTURES.trae,
        auth_methods: ['authorize', 'manual', 'import'],
      }),
    ).map((m) => m.key)
    expect(methods).toEqual(['manual', 'import'])
    expect(storageOf({ id: 'trae-cn' })).toBe('trae')
    expect(storageOf({ id: 'qoder-intl' })).toBe('qoder')
    expect(storageOf(null)).toBe('')
  })

  it('编译后端声明：路径 / 查询参数 / 回退链 / 可选字段都对得上', () => {
    const krowork = compileFlow(AUTH_FIXTURES.krowork, 'krowork')!
    expect(krowork.kind).toBe('phone')
    expect(krowork.prepare?.path).toBe('/api/krowork/auth/begin')
    expect(krowork.prepare?.body?.(form)).toEqual({ realm: 'cn' })
    // 会话键回退链：auth_id → id
    expect(krowork.send?.body(form, { id: 's-1' })).toEqual({ auth_id: 's-1', phone: '13800138000' })

    const loomy = compileFlow(AUTH_FIXTURES.loomy, 'loomy')!
    // `?password` 为空要整个键省略，不能塞空串
    expect(loomy.verify?.body(form, { msgid: 'm-1' })).toEqual({
      phone: '13800138000',
      code: '123456',
      msgid: 'm-1',
    })

    const marvis = compileFlow(AUTH_FIXTURES.marvis, 'marvis')!
    expect(marvis.begin?.body?.('marvis')).toEqual({ login_type: 'QC' })
    expect(marvis.begin?.body?.('marvis', { loginType: 'WX' })).toEqual({ login_type: 'WX' })

    const trae = compileFlow(AUTH_FIXTURES.trae, 'trae-intl')!
    expect(trae.begin?.query?.('trae-intl')).toEqual({ realm: 'intl' })
    expect(trae.poll?.query?.({ nonce: 'n-1' })).toEqual({ nonce: 'n-1' })
  })

  it('手机号流程的国码只留数字（WorkBuddy 要 86 而不是 +86）', () => {
    const workbuddy = compileFlow(AUTH_FIXTURES.workbuddy, 'workbuddy')!
    expect(workbuddy.send?.body?.({ ...form, country: '+86' }, {})).toEqual({
      sid: '',
      mobile: '13800138000',
      country_code: '86',
    })
    expect(workbuddy.select?.body?.(form, { sid: 's-9' }, 2)).toEqual({ sid: 's-9', index: 2 })
  })

  it('AStudio：begin/poll/cancel 齐备，免浏览器那条是手机号 + 验证码', () => {
    const flow = compileFlow(AUTH_FIXTURES.astudio, 'astudio')!
    expect(flow.kind).toBe('browser')
    expect(flow.begin?.path).toBe('/api/astudio/auth/begin')
    expect(flow.poll?.query?.({ auth_id: 'a-9' })).toEqual({ auth_id: 'a-9' })
    expect(flow.cancel?.path).toBe('/api/astudio/auth/cancel')
    expect(flow.cancel?.body?.({ auth_id: 'a-9' })).toEqual({ auth_id: 'a-9' })
    expect(flow.fallback?.kind).toBe('sms')
    expect(flow.fallback?.path).toBe('/api/astudio/auth/sms/login')
    expect(
      flow.fallback?.body?.({ value: '', username: ' 13800138000 ', password: ' 674226 ' }, { auth_id: 'sms-1' }),
    ).toEqual({ mobile: '13800138000', code: '674226', auth_id: 'sms-1' })
    expect(flow.manual?.path).toBe('/api/astudio/auth/browser/start')
    expect(flow.qr).toBeUndefined()
    expect(flow.steps?.[0]).toBe('page.accounts.authStepSmsPhone')
  })

  it('科搭：手机号 + 内置人机验证，没有扫码分支', () => {
    const flow = compileFlow(AUTH_FIXTURES.codar, 'codar')!
    expect(flow.kind).toBe('phone')
    expect(flow.captcha).toEqual({ kind: 'aliyun4', configPath: '/api/codar/auth/captcha-config' })
    // 人机验证四元组整体展开进发码请求体
    expect(
      flow.send?.body?.(form, {}, {
        lot_number: 'lot-1', captcha_output: 'out', pass_token: 'tk', gen_time: '1700000000',
      }),
    ).toEqual({
      phone: '13800138000',
      lot_number: 'lot-1',
      captcha_output: 'out',
      pass_token: 'tk',
      gen_time: '1700000000',
    })
    expect(flow.verify?.body?.(form, {})).toEqual({ phone: '13800138000', code: '123456' })
    // 没有扫码入口：codar 的授权是「手机号 / 浏览器 / 密码」，不是二维码
    expect(flow.qr).toBeUndefined()
  })

  it('只有真的扫码流程才声明 qr', () => {
    expect(compileFlow(AUTH_FIXTURES.codar, 'codar')?.qr).toBeUndefined()
    expect(compileFlow(AUTH_FIXTURES.raccoon, 'raccoon')?.qr).toBe(true)
    expect(compileFlow(AUTH_FIXTURES.marvis, 'marvis')?.qr).toBe(true)
    expect(compileFlow(AUTH_FIXTURES['wps-lingxi'], 'wps-lingxi')?.qr).toBe(true)
    expect(compileFlow(AUTH_FIXTURES.minimax, 'minimax')?.qr).toBeUndefined()
    expect(compileFlow(null, 'anything')).toBeNull()
  })
})

describe('导入解析', () => {
  it('JSONL / 数组 / 单个对象都能解析，结构坏的行走 invalid', () => {
    const jsonl = parseImportText('{"uid":"a1","auth":{}}\n{"uid":"a2","auth":{}}\nnot-json')
    expect(jsonl.valid).toBe(2)
    expect(jsonl.invalid).toBe(1)
    expect(jsonl.items).toHaveLength(2)
    expect(jsonl.rows[0].uid).toBe('a1')
    expect(jsonl.rows[2].reason).toContain('JSON 解析失败')

    const array = parseImportText('[{"name":"号 A","auth_json":"{\\"uid\\":\\"b1\\"}"}]')
    expect(array.valid).toBe(1)
    expect(array.rows[0].name).toBe('号 A')
    expect(array.items[0].auth_json).toContain('b1')

    expect(parseImportText('').rows).toEqual([])
  })

  it('导入 storage / 模式 / 默认验证开关', () => {
    expect(importStorageOf(spec())).toBe('workbuddy')
    expect(importStorageOf(spec({ id: 'qoder', storage_platform: 'qoder' }))).toBe('qoder')
    expect(importStorageOf(null)).toBe('workbuddy')
    expect(importModeOf(spec())).toBe('items')
    expect(importModeOf(spec({ storage_platform: 'trae' }))).toBe('text')
    expect(defaultVerify(spec())).toBe(true)
    expect(defaultVerify(spec({ storage_platform: 'trae' }))).toBe(false)
  })
})

describe('扫描本机预览', () => {
  const payload: ScanLocalPayload = {
    dir: 'C:/Users/me/AppData/Roaming/workbuddy/data',
    exists: true,
    active_uid: 'u2',
    items: [
      { file: 'a.info', uid: 'u1', nickname: '工作号 A', expires: '2026-12-01 10:00:00', in_pool: false },
      { file: 'b.info', uid: 'u2', nickname: '工作号 B' },
      { file: 'c.info', uid: 'u3', error: '凭据已损坏' },
    ],
    pool_total: 5,
    pool_only: 2,
  }

  it('行映射：已在池子里 / 当前登录 / 出错的行不默认勾选', () => {
    const rows = scanPreviewRows(payload)
    expect(rows).toHaveLength(3)
    expect(rows[0].selected).toBe(true)
    expect(rows[0].name).toBe('工作号 A')
    expect(rows[1].active).toBe(true)
    expect(rows[2].selected).toBe(false)
    expect(rows[2].error).toBe('凭据已损坏')
    expect(scanPreviewRows(null)).toEqual([])
  })

  it('汇总文案带目录与池子差异；目录不存在时说明原因', () => {
    const rows = scanPreviewRows(payload)
    expect(scanSummary(payload, rows)).toContain('发现 3 个客户端账号')
    expect(scanSummary(payload, rows)).toContain('池子里有 2 个本机没有的账号')
    expect(scanSummary({ ...payload, exists: false, items: [] }, [])).toContain('没有找到客户端登录目录')
    expect(scanSummary(null, [])).toBe('')
  })
})

describe('授权状态归一', () => {
  it('authorized / scanned / failed / pending 映射到步骤条', () => {
    const authorized = authStateOf({ status: 'authorized', account_id: 12 })
    expect(authorized.state).toBe('authorized')
    expect(authorized.accountId).toBe(12)
    expect(authStepIndex(authorized)).toBe(2)

    const scanned = authStateOf({ status: 'scanned' })
    expect(scanned.state).toBe('scanned')
    expect(authStepIndex(scanned)).toBe(1)

    const failed = authStateOf({ ok: false, detail: '用户取消' })
    expect(failed.state).toBe('failed')
    expect(failed.message).toBe('用户取消')

    const opened = authStateOf({ auth_url: 'https://example.com/auth' })
    expect(opened.state).toBe('opened')
    expect(opened.url).toBe('https://example.com/auth')
    expect(authStepIndex(opened)).toBe(1)

    const pending = authStateOf({})
    expect(pending.state).toBe('pending')
    expect(authStepIndex(authStateOf(null))).toBe(1)
    expect(AUTH_STEPS).toHaveLength(3)
  })
})

describe('手机号表单与文案', () => {
  it('手机号/验证码校验、新号密码必填', () => {
    expect(validatePhoneForm({ country: '+86', phone: '', code: '' })).toEqual({
      phone: '请填写手机号',
      code: '请填写验证码',
    })
    expect(validatePhoneForm({ country: '+86', phone: '123', code: '1' }).phone).toBe('手机号长度不正确')
    expect(validatePhoneForm({ country: '+86', phone: '13800138000', code: '1234' })).toEqual({})
    expect(validatePhoneForm({ country: '+86', phone: '13800138000', code: '1234' }, true).password).toBe('新账号需要设置密码')
    expect(COUNTRY_CODES[0].value).toBe('+86')
  })

  it('打码与结果文案', () => {
    expect(maskPhone('13800138000')).toBe('138****8000')
    expect(maskPhone('12345')).toBe('12****')
    expect(maskPhone('')).toBe('')
    expect(addResultText({ id: 7, name: '工作号 A', duplicated: false }, 'WorkBuddy')).toBe('已添加 工作号 A（WorkBuddy）')
    expect(addResultText({ id: 7, name: '工作号 A', duplicated: true }, 'WorkBuddy')).toContain('已用新凭证覆盖更新')
    expect(importLocalText({ added: 2, updated: 1, skipped: 3, errors: ['x'] })).toBe('新增 2 · 更新 1 · 跳过 3 · 失败 1')
    expect(manualHint(spec())).toContain('.info')
    expect(manualHint(spec({ storage_platform: 'trae' }))).toContain('字段以平台为准')
  })
})
