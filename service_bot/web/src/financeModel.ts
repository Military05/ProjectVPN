import type { Currency, Service } from './model.ts'

export const currencies: Currency[] = ['RUB', 'EUR', 'USD']
export type Period = 'day' | 'week' | 'month' | 'custom'
export type Totals = {
  payments: number
  refunds: number
  expenses: number
  profit: number
  sales: number
}

export type FinanceSummary = {
  today: string
  start: string
  end: string
  totals: Totals
  by_service: (Totals & { service: Service | null })[]
  daily: (Totals & { day: string })[]
  debt: { amount: number; count: number; overdue: number; unknown: number; unrecorded: number }
}
export type Entry = {
  id: number
  kind: 'payment' | 'refund' | 'expense'
  day: string
  amount_minor: number
  currency: Currency
  service: Service | null
  note: string
  actor: string
  bill_id: number | null
  client: string | null
  voided: boolean
  voided_by: string | null
  voided_at: string | null
}
export type Debt = {
  bill_id: number
  service: Service
  client: string
  due_on: string | null
  promised_on: string | null
  remaining_minor: number | null
  paid_on: string | null
}

// Format integer minor units directly, including negative totals near MAX_SAFE_INTEGER.
export function money(minor: number, currency: Currency): string {
  const magnitude = Math.abs(minor)
  const integer = Math.floor(magnitude / 100).toLocaleString('ru-RU')
  const fraction = magnitude % 100 ? ',' + String(magnitude % 100).padStart(2, '0') : ''
  const symbol = { RUB: '₽', USD: '$', EUR: '€' }[currency]
  return (minor < 0 ? '−' : '') + integer + fraction + '\u00a0' + symbol
}
