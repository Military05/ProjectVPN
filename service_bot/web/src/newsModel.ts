export const statusNames = {
  draft: 'Черновик', queued: 'В очереди', sending: 'Отправляется',
  published: 'Опубликовано', failed: 'Ошибка', uncertain: 'Проверить канал',
}

export type Post = {
  id: number
  title: string
  body: string
  version: number
  state: keyof typeof statusNames
  updated_at: string
  author: string
  error: string | null
  published_at: string | null
  link: string | null
}

export type NewsSettings = {
  offline?: boolean
  version: number
  bot_username: string | null
  channel_title: string | null
  discussion_title: string | null
  connecting: boolean
  can_publish: boolean
  comments_enabled: boolean
  reactions_enabled: boolean | null
  issue: string | null
}

export const canEdit = (state: Post['state']) => state === 'draft' || state === 'failed'
export const pending = (state: Post['state']) => state === 'queued' || state === 'sending'
export const charCount = (s: string) => Array.from(s).length
export const validText = (text: string, limit: number) => text.trim().length > 0 && charCount(text.trim()) <= limit
export const usernameOf = (bot: string | null) => bot && /^[a-z0-9_]{5,32}$/i.test(bot) ? bot : null

export function postLink(raw: string | null) {
  return raw && /^https:\/\/t\.me\/(?:[A-Za-z0-9_]+|c\/\d+)\/\d+$/.test(raw) ? raw : null
}

export function botLink(username: string | null) {
  const name = usernameOf(username)
  return name ? 'https://t.me/' + name : null
}

export function reactionStatus(enabled: boolean | null) {
  if (enabled === true) return 'Разрешены'
  if (enabled === false) return 'Выключены'
  return 'Статус неизвестен'
}
