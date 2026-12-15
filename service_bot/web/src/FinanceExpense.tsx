import { useEffect, useRef, useState, type FormEvent } from 'react'
import { Check, X } from 'lucide-react'
import { describe, save } from './api.ts'
import { currencies, money } from './financeModel.ts'
import { serviceKeys, services, type Currency, type Service } from './model.ts'
import { parsePrice, textLength } from './tariffModel.ts'

export type ExpenseSelection = { day: string; currency: Currency; service: Service | '' }
type Props = {
  csrf: string
  initial: ExpenseSelection
  close: () => void
  saved: (selection: ExpenseSelection) => void
}

export function FinanceExpense({ csrf, initial, close, saved }: Props) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [requestId] = useState(() => crypto.randomUUID())
  const [amount, setAmount] = useState('')
  const [note, setNote] = useState('')
  const [currency, setCurrency] = useState(initial.currency)
  const [service, setService] = useState(initial.service)
  const [day, setDay] = useState(initial.day)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const minor = parsePrice(amount)
  const length = textLength(note)
  const valid = !!minor && length > 0 && length <= 160 && !!day && day <= initial.day

  useEffect(() => {
    const modal = dialog.current!
    modal.showModal()
    return () => modal.close()
  }, [])

  function dismiss() {
    if (busy || ((amount || note) && !window.confirm('Закрыть без сохранения расхода?'))) return
    close()
  }
  async function submit(event: FormEvent) {
    event.preventDefault()
    if (!valid || busy) return
    setBusy(true)
    setError('')
    try {
      await save('finance/expenses', {
        request_id:requestId, amount_minor:minor, currency, service:service || null, day, note:note.trim(),
      }, csrf)
      saved({ day, currency, service })
    } catch (e) { setError(describe(e)) }
    finally { setBusy(false) }
  }
  return <dialog ref={dialog} className="finance-expense" aria-labelledby="expense-heading"
    onCancel={e => { e.preventDefault(); dismiss() }}>
    <form className="drawer" onSubmit={submit}>
      <header>
        <h2 id="expense-heading">Новый расход</h2>
        <button type="button" className="icon" aria-label="Закрыть" disabled={busy} onClick={dismiss}><X size={20}/></button>
      </header>
      <div className="drawer-scroll">
        <fieldset disabled={busy}>
          <div className="finance-value">
            <label>Сумма
              <input autoFocus required inputMode="decimal" placeholder="0,00" value={amount}
                aria-invalid={minor === undefined} onChange={e => setAmount(e.target.value)}/>
            </label>
            <label>Валюта
              <select value={currency} onChange={e => setCurrency(e.target.value as Currency)}>
                {currencies.map(key => <option key={key}>{key}</option>)}
              </select>
            </label>
          </div>
          {minor === undefined && <p role="alert">Введите сумму от 0,01 до 99 999 999,99 без пробелов.</p>}
          <label>Дата расхода
            <input type="date" min="1900-01-01" max={initial.day} required value={day} onChange={e => setDay(e.target.value)}/>
          </label>
          <label>Сервис
            <select value={service} onChange={e => setService(e.target.value as Service | '')}>
              <option value="">Общий расход</option>
              {serviceKeys.map(key => <option key={key} value={key}>{services[key]}</option>)}
            </select>
          </label>
          <label>
            <span>На что потратили <small>{length} / 160</small></span>
            <input aria-label="На что потратили" placeholder="Например, аренда сервера" value={note} required
              aria-invalid={length > 160} onChange={e => setNote(e.target.value)}/>
          </label>
          {length > 160 && <p role="alert">Сократите описание до 160 символов.</p>}
        </fieldset>
        <p>Укажите уже оплаченные расходы. Общие расходы уменьшают прибыль по всем сервисам вместе.</p>
        {valid && <div className="finance-confirm">Расход · {service ? services[service] : 'Общий'}<strong>{money(minor, currency)}</strong></div>}
      </div>
      <footer>
        {error && <div role="alert">{error}</div>}
        <div>
          <button type="button" className="secondary" disabled={busy} onClick={dismiss}>Отмена</button>
          <button className="primary" type="submit" disabled={!valid || busy}>
            <Check size={17}/>{busy ? 'Сохранение…' : 'Записать расход'}
          </button>
        </div>
      </footer>
    </form>
  </dialog>
}
