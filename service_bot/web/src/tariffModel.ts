import type { Service, TariffSnapshot } from './model.ts'

export type Tariff = TariffSnapshot & {
  id: number
  version: number
  service: Service
  description: string
  active: boolean
  changed_at: string
}

export type TariffStatus = 'all' | 'active' | 'archived'

export function matchesTariff(item: Tariff, service: Service | '', status: TariffStatus) {
  return (!service || item.service === service) && (status === 'all' || item.active === (status === 'active'))
}

// An empty price is intentional. A malformed price must never become a quote request.
export function parsePrice(input: string): number | null | undefined {
  const text = input.trim()
  if (!text) return null
  const match = /^(\d{1,8})(?:[,.](\d{1,2}))?$/.exec(text)
  if (!match) return undefined
  const minor = Number(match[1] + (match[2] ?? '').padEnd(2, '0'))
  return minor > 0 && minor <= 9_999_999_999 ? minor : undefined
}

export function priceInput(minor: number | null) {
  if (minor === null) return ''
  const whole = Math.floor(minor / 100)
  return minor % 100 ? whole + ',' + String(minor % 100).padStart(2, '0') : String(whole)
}

export function formatPrice({ price_minor, currency }: Pick<TariffSnapshot, 'price_minor' | 'currency'>) {
  if (price_minor === null) return 'Цена по запросу'
  return new Intl.NumberFormat('ru-RU', {
    style: 'currency', currency, minimumFractionDigits: price_minor % 100 ? 2 : 0, maximumFractionDigits: 2,
  }).format(price_minor / 100)
}

export function parseDuration(input: string) {
  const text = input.trim()
  if (!/^\d{1,3}$/.test(text)) return undefined
  const months = Number(text)
  return months >= 1 && months <= 120 ? months : undefined
}

export function textLength(text: string) {
  return Array.from(text.trim()).length
}

export function validTitle(title: string) {
  const count = textLength(title)
  return count >= 1 && count <= 48 && !/[\u0000-\u001f\u007f-\u009f\u2028\u2029]/.test(title)
}

export function validDescription(description: string) {
  return textLength(description) <= 360 && !/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f]/.test(description)
}
