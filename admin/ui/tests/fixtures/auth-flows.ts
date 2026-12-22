/**
 * 测试用的授权流程样本。
 *
 * 生产的唯一声明在 `admin/platform/auth_flows.py`（后端 `/api/platforms` 的
 * `auth` 字段）。这里只是给前端 `compileFlow()` 的单元测试喂形状，**不是**
 * 第二份真值；真实表由 `tests/test_platform_auth_flows.py` 校验（路径必须
 * 在 FastAPI 路由里存在）。
 */
export const AUTH_FIXTURES: Record<string, Record<string, unknown>> = {
  workbuddy: {
    kind: 'phone',
    prepare: { path: '/api/login/start' },
    send: {
      path: '/api/login/send',
      body: { sid: 'session.sid', mobile: 'form.phone', country_code: 'form.countryDigits' },
    },
    verify: { path: '/api/login/verify', body: { sid: 'session.sid', code: 'form.code' } },
    select: { path: '/api/login/select', body: { sid: 'session.sid', index: 'index' } },
    begin: { path: '/api/login/official/start' },
    poll: { path: '/api/login/official/poll', query: { sid: 'session.sid|auth_id|id' } },
    authorizeLabelKey: 'add.method.official',
  },
  loomy: {
    kind: 'phone',
    send: { path: '/api/loomy/auth/sms', body: { phone: 'form.phone' } },
    verify: {
      path: '/api/loomy/auth/verify',
      body: { phone: 'form.phone', code: 'form.code', msgid: 'session.msgid|id', '?password': 'form.password' },
    },
  },
  krowork: {
    kind: 'phone',
    prepare: { path: '/api/krowork/auth/begin', body: { realm: '=cn' } },
    send: { path: '/api/krowork/auth/send-code', body: { auth_id: 'session.auth_id|id', phone: 'form.phone' } },
    verify: { path: '/api/krowork/auth/submit', body: { auth_id: 'session.auth_id|id', phone: 'form.phone', code: 'form.code' } },
  },
  marvis: {
    kind: 'browser',
    qr: true,
    begin: { path: '/api/marvis/auth/begin', body: { login_type: 'options.loginType|=QC' } },
    poll: { path: '/api/marvis/auth/poll', query: { auth_id: 'session.auth_id|id' } },
    manual: { path: '/api/marvis/auth/start', body: { login_type: 'options.loginType|=QC' } },
    fallback: {
      kind: 'callback',
      path: '/api/marvis/auth/submit',
      body: { auth_id: 'session.auth_id', callback: 'form.value' },
      hintKey: 'page.accounts.authFallback.marvis',
    },
    cancel: { path: '/api/marvis/auth/cancel', query: { auth_id: 'session.auth_id' } },
  },
  raccoon: {
    kind: 'browser',
    qr: true,
    begin: { path: '/api/raccoon/auth/begin' },
    poll: { path: '/api/raccoon/auth/poll', query: { auth_id: 'session.auth_id|id' } },
  },
  'wps-lingxi': {
    kind: 'browser',
    qr: true,
    begin: { path: '/api/wps-lingxi/auth/start' },
    poll: { path: '/api/wps-lingxi/auth/poll', query: { auth_id: 'session.auth_id|id' } },
    cancel: { path: '/api/wps-lingxi/auth/cancel', body: { auth_id: 'session.auth_id' } },
  },
  trae: {
    kind: 'browser',
    begin: { path: '/api/trae/device/start', query: { realm: '$realm' } },
    poll: { path: '/api/trae/device/poll', query: { nonce: 'session.nonce|auth_id|id' } },
    fallback: {
      kind: 'callback',
      path: '/api/trae/device/callback',
      body: { nonce: 'session.nonce', callback_url: 'form.value' },
    },
  },
  minimax: {
    kind: 'browser',
    begin: { path: '/api/minimax/device/start', query: { realm: '$realm' } },
    poll: { path: '/api/minimax/device/poll', query: { auth_id: 'session.auth_id|id' } },
  },
  astudio: {
    kind: 'browser',
    begin: { path: '/api/astudio/auth/begin' },
    poll: { path: '/api/astudio/auth/poll', query: { auth_id: 'session.auth_id|id' } },
    cancel: { path: '/api/astudio/auth/cancel', body: { auth_id: 'session.auth_id' } },
    manual: { path: '/api/astudio/auth/browser/start' },
    steps: ['page.accounts.authStepSmsPhone', 'page.accounts.authStepSmsCode', 'page.accounts.authStepSmsSubmit'],
    fallback: {
      kind: 'sms',
      path: '/api/astudio/auth/sms/login',
      body: { mobile: 'form.username', code: 'form.password', auth_id: 'session.auth_id' },
      hintKey: 'page.accounts.authFallback.sms',
    },
  },
  codar: {
    kind: 'phone',
    captcha: { kind: 'aliyun4', configPath: '/api/codar/auth/captcha-config' },
    send: { path: '/api/codar/auth/sms/start', body: { phone: 'form.phone', '@captcha': '@captcha' } },
    verify: { path: '/api/codar/auth/sms/submit', body: { phone: 'form.phone', code: 'form.code' } },
    begin: { path: '/api/codar/auth/begin' },
    poll: { path: '/api/codar/auth/poll', query: { auth_id: 'session.auth_id|id' } },
    fallback: {
      kind: 'password',
      path: '/api/codar/auth/password',
      body: { username: 'form.username', password: 'form.password' },
    },
  },
}
