import { useEffect, useState } from 'react'
import { ArrowLeft, CalendarClock, Send } from 'lucide-react'
import { ApiError, describe, save } from './api.ts'
import { formatDate, type Bill, type Currency } from './model.ts'
import { money } from './financeModel.ts'
import { Profile, ServiceName } from './ui.tsx'
import './shift.css'

type Quote = {
  stamp: string
  old_due: string
  new_due: string
  days: number
  base_minor: number
  before_minor: number
  extra_minor: number
  total_minor: number
  currency: Currency
  period_days: number | null
  previous_days: number
  previous_minor: number
  expires_on: string | null
}

type Props = {
  bill: Bill
  csrf: string
  busy: boolean
  today: string
  setBusy: (busy: boolean) => void
  saved: () => void
  back: () => void
  reload: () => void
}

export function ShiftEditor({ bill, csrf, busy, today, setBusy, saved, back, reload }: Props) {
  const next = new Date(bill.due_on! + 'T00:00:00Z')
  next.setUTCDate(next.getUTCDate() + 1)
  const min = [today, next.toISOString().slice(0, 10), bill.promised_on || ''].sort().pop()!
  const [chosen, setChosen] = useState(min)
  const [extend, setExtend] = useState(false)
  const [quote, setQuote] = useState<Quote>()
  const [error, setError] = useState('')
  const [conflict, setConflict] = useState(false)
  const path = 'shifts/' + bill.id
  const allowed = chosen >= min && chosen.length === 10
  const canExtend = bill.order_state === 'fulfilled' && !!bill.tariff
  useEffect(() => {
    if (!allowed) return
    let current = true
    const timer = setTimeout(() => {
      save<Quote>(path + '/preview', {version: bill.version, chosen, extend}, csrf)
        .then(q => { if (current) setQuote(q) })
        .catch(e => {
          if (!current) return
          setError(describe(e))
          setConflict(e instanceof ApiError && e.status === 409)
        })
    }, 180)
    return () => { current = false; clearTimeout(timer) }
  }, [path, csrf, bill.version, chosen, extend, allowed])
  function reset() {
    setError('')
    setQuote(undefined)
  }
  async function confirm() {
    if (!quote || busy || conflict || !allowed) return
    setBusy(true)
    try {
      await save(path + '/confirm', {version:bill.version, chosen, extend, stamp:quote.stamp}, csrf)
      saved()
    } catch (e) {
      setError(describe(e))
      setConflict(true)
    } finally { setBusy(false) }
  }
  return <section className="drawer shift">
    <header>
      <button type="button" className="icon" aria-label="Назад" disabled={busy} onClick={back}><ArrowLeft size={19}/></button>
      <h2 id="edit-title">Перенос оплаты</h2>
    </header>
    <div className="drawer-scroll">
      <div className="customer"><Profile user={bill.user}/><ServiceName service={bill.service}/></div>
      <div className="shift-dates">
        <div><span>Текущий срок</span><strong>{formatDate(bill.due_on)}</strong></div>
        <label>Новый срок<input type="date" min={min} max="9999-12-31" value={chosen} disabled={busy || conflict}
          onChange={e => {reset(); setChosen(e.target.value)}}/></label>
      </div>
      {bill.promised_on && <p>Клиент обещал оплатить до {formatDate(bill.promised_on)}. После переноса обещание останется в истории.</p>}
      <div className="shift-modes" role="group" aria-label="Условия">
        <button type="button" aria-pressed={!extend} disabled={busy || conflict}
          onClick={() => {if (extend) {reset(); setExtend(false)}}}>Без доплаты</button>
        <button type="button" aria-pressed={extend} disabled={!canExtend || busy || conflict}
          onClick={() => {if (!extend) {reset(); setExtend(true)}}}>Продлить доступ</button>
      </div>
      <p>{!canExtend ? 'Продлить можно только выданную подписку с известным периодом.' :
        extend ? 'Доступ продлится на число дней переноса. Цена рассчитывается по исходному периоду подписки.' : 'Меняется только срок оплаты. Стоимость и дата окончания доступа сохраняются.'}</p>
      <div aria-live="polite">
        {!allowed && <p>Выберите дату не раньше {formatDate(min)}.</p>}
        {allowed && !quote && !error && <p>Считаем…</p>}
        {quote && <section className="bill-ledger">
          <div><span>Остаток сейчас</span><b>{money(quote.before_minor,quote.currency)}</b></div>
          <div><span>Перенос</span><b>+{quote.days} дн.</b></div>
          {extend && <div><span>Базовый тариф</span><b>{money(quote.base_minor,quote.currency)} за {quote.period_days} дн.</b></div>}
          {extend && quote.previous_days > 0 && <p>Ранее учтено {quote.previous_days} дн. на {money(quote.previous_minor,quote.currency)}. Округление учитывает прошлые продления.</p>}
          <div><span>Доплата</span><b>{money(quote.extra_minor,quote.currency)}</b></div>
          {quote.expires_on && <div><span>Доступ до</span><b>{formatDate(quote.expires_on)}</b></div>}
          <div className="shift-total"><span>К оплате до {formatDate(quote.new_due)}</span>
            <strong>{money(quote.total_minor,quote.currency)}</strong></div>
        </section>}
      </div>
      <p>Клиент получит в Telegram новый срок и сумму. Поступление денег отмечается отдельно.</p>
    </div>
    <footer>
      {error && <div role="alert">{error}</div>}
      {conflict ? <button className="primary" type="button" onClick={reload}>Обновить список</button> :
        <button className="primary" type="button" disabled={!quote || busy || !allowed} onClick={confirm}>
          <Send size={16}/>{busy ? 'Сохранение…' : 'Подтвердить и отправить'}</button>}
    </footer>
  </section>
}

export function ShiftButton({bill,disabled,start}:{bill:Bill; disabled:boolean; start:()=>void}) {
  if (bill.deleted || bill.paid_on || bill.order_state === 'cancelled') return null
  const ready = !!bill.due_on && bill.due_on < '9999-12-31' && !!bill.balance.remaining_minor
  return <div className="shift-entry">
    <button className="secondary" type="button" disabled={!ready || disabled} onClick={start}>
      <CalendarClock size={17}/>Перенести и рассчитать</button>
    {!ready && <p>Для расчёта укажите срок и стоимость начисления.</p>}
  </div>
}
