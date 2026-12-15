import { useState, type FormEvent } from 'react'
import { ArrowDownLeft, ArrowLeft, Check, Undo2 } from 'lucide-react'
import { ApiError, describe, save, useQuery } from './api.ts'
import { currencies, money, type Entry } from './financeModel.ts'
import { formatDate, type Bill, type Currency, type Page } from './model.ts'
import { parsePrice, priceInput } from './tariffModel.ts'
import { Pagination, Profile, Progress, ServiceName } from './ui.tsx'
import './billLedger.css'

export type Action = 'payment' | 'quote' | 'refund'
type LedgerProps = {
  bill: Bill
  disabled: boolean
  start: (kind: Action) => void
}

export function BillLedger({ bill, disabled, start }: LedgerProps) {
  const { currency, expected_minor, payments, refunds, remaining_minor } = bill.balance
  const cancelled = bill.order_state === 'cancelled'
  const excluded = cancelled || bill.deleted
  const legacy = !!bill.paid_on && !payments
  const canPay = legacy || (!cancelled && !bill.paid_on)
  const canQuote = !bill.cycle_on && (!bill.installment || bill.installment.decision === 'denied') && !cancelled && !payments && !bill.extended && bill.tariff?.price_minor == null
  return <section className="bill-ledger" aria-label="Расчёты">
    <div><span>Стоимость</span><strong>
      {expected_minor != null && currency ? money(expected_minor,currency) : 'Не указана'}
    </strong></div>
    {!!payments && currency && <>
      <div><span>Поступило</span><b>{money(payments,currency)}</b></div>
      {!!refunds && <div><span>Возвращено</span><b>{money(refunds,currency)}</b></div>}
      <div><span>{excluded ? 'Получено за вычетом возвратов' : 'Остаток к оплате'}</span>
        <strong>{money(excluded ? payments - refunds : remaining_minor!,currency)}</strong>
      </div>
    </>}
    {legacy && !bill.deleted && <p>Есть отметка об оплате от {formatDate(bill.paid_on)}. Подтвердите сумму, чтобы учесть её в выручке.</p>}
    {cancelled && <p>Заказ отменён и исключён из долгов. Возврат денег учитывается отдельно.</p>}
    {!bill.deleted && (canPay || canQuote || payments > refunds) && <div className="ledger-buttons">
      {canPay && <button className="primary" type="button" disabled={disabled} onClick={() => start('payment')}>
        <ArrowDownLeft size={16}/>{legacy ? 'Подтвердить сумму' : 'Записать платёж'}
      </button>}
      {canQuote && <button className="secondary" type="button" disabled={disabled} onClick={() => start('quote')}>
        {expected_minor == null ? 'Указать цену' : 'Изменить цену'}
      </button>}
      {payments > refunds && <button className="secondary" type="button" disabled={disabled} onClick={() => start('refund')}>
        <Undo2 size={16}/>Возврат
      </button>}
    </div>}
  </section>
}

type MovementProps = Pick<OperationProps,'bill' | 'csrf' | 'saved' | 'reload' | 'setBusy'> & {
  disabled: boolean
}
export function BillMovements({ bill, csrf, disabled, setBusy, saved, reload }: MovementProps) {
  const [page, setPage] = useState(1)
  const [message, setMessage] = useState('')
  const limit = 5
  const {data,error} = useQuery<Page<Entry>>('finance/entries?bill_id=' + bill.id + '&limit=' + limit + '&page=' + page)
  async function correct(item: Entry) {
    if (disabled || !window.confirm('Аннулировать ошибочную запись №' + item.id + ' на ' +
      money(item.amount_minor,item.currency) + '? Итоги и статус оплаты пересчитаются. Если вы вернули деньги клиенту, используйте «Возврат».')) return
    setBusy(true)
    setMessage('')
    try {
      await save('finance/bills/' + bill.id + '/entries/' + item.id + '/void', {version:bill.version}, csrf)
      saved()
    } catch (e) { setMessage(describe(e)) }
    finally { setBusy(false) }
  }
  return <section className="timeline">
    <h3>Движение денег</h3>
    {message && <div role="alert">{message} <button type="button" className="link" onClick={reload}>Обновить список</button></div>}
    {!data ? <Progress error={error}/> : data.items.map(item => <article key={item.id}>
      <b>{item.kind === 'refund' ? 'Возврат' : 'Платёж'} · {money(item.amount_minor,item.currency)}</b>
      <div>{formatDate(item.day)} · {item.actor} · №{item.id}</div>
      {item.note && <div dir="auto">{item.note}</div>}
      {item.voided_at && <div>Аннулировал {item.voided_by} · {new Date(item.voided_at).toLocaleString('ru-RU')}</div>}
      {!bill.deleted && !item.voided && item.id === bill.balance.last_entry_id &&
        <button type="button" className="link" disabled={disabled} onClick={() => correct(item)}>Аннулировать ошибочную запись</button>}
    </article>)}
    {data && data.total > limit && <Pagination page={page} total={data.total} limit={limit} setPage={setPage}/>}
  </section>
}

type OperationProps = {
  bill: Bill
  kind: Action
  today: string
  csrf: string
  busy: boolean
  setBusy: (busy: boolean) => void
  back: () => void
  saved: () => void
  reload: () => void
}

export function BillOperation({ bill, kind, today, csrf, busy, setBusy, back, saved, reload }: OperationProps) {
  const balance = bill.balance
  const legacy = !!bill.paid_on && !balance.payments && kind === 'payment'
  const unpriced = balance.expected_minor == null
  const refund = kind === 'refund'
  const quote = kind === 'quote'
  const [requestId] = useState(() => crypto.randomUUID())
  const [currency, setCurrency] = useState<Currency>(balance.currency ?? bill.tariff?.currency ?? 'RUB')
  const [day, setDay] = useState(legacy ? bill.paid_on! : today)
  const [amount, setAmount] = useState(refund ? '' : priceInput(quote ? balance.expected_minor : balance.remaining_minor))
  const [partial, setPartial] = useState(false)
  const [price, setPrice] = useState('')
  const [note, setNote] = useState('')
  const [error, setError] = useState('')
  const [conflict, setConflict] = useState(false)
  const minor = parsePrice(amount)
  const expected = unpriced && kind === 'payment' ? (partial ? parsePrice(price) : minor) : null
  const max = refund ? balance.payments - balance.refunds : balance.remaining_minor ?? expected
  const exceeds = !quote && !!minor && !!max && minor > max
  const valid = !!minor && !exceeds && (!partial || !!expected) && !!day && day <= today &&
    (!quote || minor !== balance.expected_minor || currency !== balance.currency)
  const title = quote ? 'Стоимость начисления' : refund ? 'Возврат' : legacy ? 'Подтверждение оплаты' : 'Платёж'
  async function submit(event: FormEvent) {
    event.preventDefault()
    if (!valid || busy || conflict) return
    if (!quote && !window.confirm((refund ? 'Записать возврат ' : 'Записать поступление ') +
      money(minor, currency) + ' по начислению №' + bill.id + ' от ' + formatDate(day) + '?')) return
    setBusy(true)
    setError('')
    try {
      await save('finance/bills/' + bill.id, {
        request_id:requestId, version:bill.version, kind, currency, amount_minor:minor, day,
        expected_minor:expected, note:note.trim(),
      },csrf)
      saved()
    } catch (e) {
      setError(describe(e))
      setConflict(e instanceof ApiError && e.status === 409)
    } finally { setBusy(false) }
  }
  return <form className="drawer bill-operation" onSubmit={submit}>
    <header>
      <button type="button" aria-label="Назад" className="icon" disabled={busy} onClick={back}><ArrowLeft size={20}/></button>
      <h2 id="edit-title">{title}</h2>
    </header>
    <div className="drawer-scroll">
      <div className="customer"><Profile user={bill.user}/><ServiceName service={bill.service}/>
        <span>Начисление №{bill.id} · ID {bill.user.id}</span></div>
      {!quote && max != null && !unpriced && <p>{refund ? 'Доступно к возврату' : 'К оплате'} · <b>{money(max,currency)}</b></p>}
      <fieldset disabled={busy || conflict}>
        <div>
          <label>{quote ? 'Полная стоимость' : refund ? 'Сумма возврата' : 'Полученная сумма'}
            <input autoFocus required inputMode="decimal" placeholder="0,00" value={amount} readOnly={legacy && !unpriced}
              onChange={e => setAmount(e.target.value)} aria-invalid={minor === undefined || exceeds}/>
          </label>
          <label className="bill-currency">Валюта
            <select disabled={!quote && !unpriced} value={currency} onChange={e => setCurrency(e.target.value as Currency)}>
              {currencies.map(key => <option key={key}>{key}</option>)}
            </select>
          </label>
        </div>
        {unpriced && kind === 'payment' && !legacy && <>
          <label className="partial-bill"><input type="checkbox" checked={partial} onChange={e => setPartial(e.target.checked)}/>Частичная оплата</label>
          {partial && <label>Полная стоимость
            <input inputMode="decimal" required placeholder="0,00" value={price} onChange={e => setPrice(e.target.value)}/>
          </label>}
        </>}
        {(minor === undefined || expected === undefined) && <p role="alert">Введите сумму от 0,01 до 99 999 999,99 без пробелов.</p>}
        {exceeds && <p role="alert">Сумма превышает доступный остаток.</p>}
        {!quote && <label>{refund ? 'Дата возврата' : 'Дата поступления'}
          <input type="date" min="1900-01-01" max={today} required value={day} readOnly={legacy} onChange={e => setDay(e.target.value)}/>
        </label>}
        {!quote && <label>Комментарий для сотрудников
          <input value={note} maxLength={160} onChange={e => setNote(e.target.value)}/>
        </label>}
      </fieldset>
      {quote ? <p>Цена попадёт в расчёт задолженности. Её можно изменить до первого поступления.</p> :
        <p>Записывайте только состоявшуюся операцию. Панель не переводит деньги.
          {unpriced && !partial && ' Полученная сумма станет полной стоимостью начисления.'}
          {(bill.cycle_on || bill.installment?.decision === 'approved' || bill.installment?.decision === 'pending') &&
            bill.order_state !== 'cancelled' && !quote && ' Клиент получит новый остаток в Telegram.'}
          {refund && bill.order_state !== 'cancelled' && ' Возврат снова увеличит остаток к оплате.'}
        </p>}
      {valid && !quote && max != null && bill.order_state !== 'cancelled' && <div className="after-payment">
        Остаток после операции <b>{money(refund ? balance.remaining_minor! + minor : max - minor,currency)}</b>
      </div>}
    </div>
    <footer>
      {error && <div role="alert">{error}</div>}
      <div>
        <button type="button" className="secondary" disabled={busy} onClick={back}>Отмена</button>
        {conflict ? <button type="button" className="primary" onClick={reload}>Обновить список</button> :
          <button className="primary" disabled={!valid || busy}><Check size={17}/>
            {busy ? 'Сохранение…' : quote ? 'Сохранить цену' : refund ? 'Записать возврат' : 'Записать платёж'}
          </button>}
      </div>
    </footer>
  </form>
}
