export type Session = { username: string; csrf: string; vpn?: boolean }
export type User = {
  id: number
  first_name: string
  last_name: string | null
  username: string | null
  language_code: string | null
  is_premium: boolean | null
  created_at: string
}
export const services = { claude: 'Claude', chatgpt: 'ChatGPT', vpn: 'VPN' }
export type Service = keyof typeof services
export const serviceKeys = Object.keys(services) as Service[]
export const filters = {
  '': 'Все статусы',
  paid: 'Оплачено',
  unpaid: 'Не оплачено',
  overdue: 'Просрочено',
  promised: 'С обещанием',
  cancelled: 'Отменено',
  deleted: 'Удалённые',
}
export type Filter = keyof typeof filters
export type BillDates = {
  due_on: string | null
  promised_on: string | null
  paid_on: string | null
}
export type Currency = 'RUB' | 'EUR' | 'USD'
export type TariffSnapshot = {
  title: string
  duration_months: number
  price_minor: number | null
  currency: Currency
}
export type Bill = BillDates & {
  cycle_on?: string | null
  next_due?: string | null
  installment?: {
    decision: 'pending' | 'approved' | 'denied'
    parts: { part: number; due_on: string; amount_minor: number; remaining_minor: number }[] | null
  } | null
  extended: boolean
  id: number
  deleted: boolean
  user: User
  service: Service
  order_id: number | null
  order_state: 'requested' | 'fulfilled' | 'cancelled' | null
  tariff: TariffSnapshot | null
  balance: {
    expected_minor: number | null
    currency: Currency | null
    payments: number
    refunds: number
    entry_count: number
    last_entry_id: number | null
    remaining_minor: number | null
  }
  version: number
  created_at: string
}
export type Change = BillDates & {
  extra_days: number | null
  extra_minor: number | null
  delivery: 'pending' | 'sent' | 'failed' | null
  version: number
  actor: string
  changed_at: string
  visibility_action: 'delete' | 'restore' | null
}
export type Page<T> = { items: T[]; total: number }
export type Bills = Page<Bill> & {
  today: string
  stats: Record<'total' | 'paid' | 'unpaid' | 'overdue' | 'promised', number>
}
export type Editor =
  | { kind: 'new'; user?: User; service?: Service }
  | { kind: 'edit'; bill: Bill }

export function nameOf(user: User) {
  return [user.first_name, user.last_name].filter(Boolean).join(' ') || String(user.id)
}

export function formatDate(day: string | null) {
  if (!day) return '—'
  return day.slice(0, 10).split('-').reverse().join('.')
}

export function stateOf(bill: Bill, today: string) {
  if (bill.deleted) return 'deleted'
  if (bill.order_state === 'cancelled') return 'cancelled'
  if (bill.paid_on) return 'paid'
  const due = bill.next_due || bill.due_on
  if (due && due < today) return 'overdue'
  return 'unpaid'
}

export function expiredPromise(bill: Bill, today: string) {
  return !!bill.promised_on && bill.promised_on < today &&
    !bill.deleted && !bill.paid_on && bill.order_state !== 'cancelled'
}
