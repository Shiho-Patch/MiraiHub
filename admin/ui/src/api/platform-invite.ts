/**
 * 平台级邀请码 / 邀请链接。
 *
 * 后端契约（每个平台自己实现，只有声明了 `invite` 动作的平台才会被菜单调用）：
 *   GET  /api/{platform}/invite  -> { invite_code, invite_url, enabled }
 *   PUT  /api/{platform}/invite  <- { invite_code, invite_url }
 *
 * 目前只有 FreeCode 落地（admin/platform/freecode/services/invite.py）。读取时容忍
 * loomy 那种 { default_code } 形状；认不出字段就当「该平台不支持」处理，绝不臆造。
 */
import { http } from './http'

export interface PlatformInviteFields {
  /** 响应里有没有可写的邀请码字段。 */
  supported: boolean
  invite_code: string
  invite_url: string
  enabled: boolean
}

function asRecord(payload: unknown): Record<string, unknown> {
  return payload && typeof payload === 'object' ? (payload as Record<string, unknown>) : {}
}

export function getPlatformInvite(platform: string, signal?: AbortSignal): Promise<unknown> {
  return http('GET', `/api/${platform}/invite`, { signal })
}

export function savePlatformInvite(
  platform: string,
  fields: { invite_code: string; invite_url: string },
): Promise<unknown> {
  return http('PUT', `/api/${platform}/invite`, { body: fields })
}

export function inviteFields(payload: unknown): PlatformInviteFields {
  const data = asRecord(payload)
  const supported = 'invite_code' in data || 'default_code' in data
  const invite_code = String(data.invite_code ?? data.default_code ?? '').trim()
  const invite_url = String(data.invite_url ?? data.invite_link ?? '').trim()
  return {
    supported,
    invite_code,
    invite_url,
    enabled: data.enabled === true || invite_code !== '',
  }
}
