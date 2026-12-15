import { useEffect, useRef, useState, type FormEvent } from 'react'
import { Check, History, X } from 'lucide-react'
import { ApiError, describe, save, useQuery, useSearch } from './api.ts'
import { formatDate, serviceKeys, services, type Bill, type BillDates, type Change, type Editor, type Page, type Service, type User } from './model.ts'
import { Profile, Progress, SearchBox, ServiceName } from './ui.tsx'
import { formatPrice } from './tariffModel.ts'
import { BillLedger, BillMovements, BillOperation, type Action } from './BillLedger.tsx'
import { BillVisibilityButton } from './BillVisibility.tsx'
import { ShiftEditor, ShiftButton } from './ShiftEditor.tsx'
import { money } from './financeModel.ts'

import { Installments } from './Installments.tsx'

export function UserPicker({ select }: { select: (u: User) => void }) {
  const [text, setText] = useState('')
  const q = useSearch(text)
  const {data, error} = useQuery<Page<User>>('users?' + new URLSearchParams({ q, page: '1', limit: '10' }))
  return <section className="picker">
    <h3>Выберите пользователя</h3>
    <SearchBox value={text} onChange={setText} autoFocus/>
    <div>{!data || text.trim() !== q ? <Progress error={error}/> :
      !data.items.length ? <p>Пользователи не найдены.</p> :
      data.items.map(user => <button type="button" key={user.id} onClick={() => select(user)}>
        <Profile user={user}/><small>{user.id}</small>
      </button>)}</div>
    {data && data.total > data.items.length && <p>Показаны первые 10. Уточните имя или Telegram ID.</p>}
  </section>
}

function Timeline({ bill }: { bill: Bill }) {
  const id = bill.id
  const {data,error} = useQuery<{items:Change[]}>('bills/' + id + '/history')
  return <section className="timeline">
    <h3><History size={17}/>История изменений</h3>
    {!data ? <Progress error={error}/> : !data.items.length ? <p>Изменений пока нет.</p> :
      data.items.map(change => <article key={change.version}>
        <b>{change.actor}</b> · {new Date(change.changed_at).toLocaleString('ru-RU', {dateStyle:'short',timeStyle:'short'})}
        {change.delivery && <div>
          {change.extra_days && bill.balance.currency
            ? 'Продление на ' + change.extra_days + ' дн. · +' + money(change.extra_minor!, bill.balance.currency)
            : 'Отсрочка без доплаты'}
          {' · '}{change.delivery === 'sent' ? 'Отправлено в Telegram' : change.delivery === 'pending' ? 'В очереди' : 'Отправка не подтверждена'}
        </div>}
        {change.visibility_action
          ? <div>{change.visibility_action === 'delete' ? 'Начисление удалено' : 'Начисление восстановлено'}</div>
          : <div>Срок {formatDate(change.due_on)} · Обещал {formatDate(change.promised_on)} · Оплатил {formatDate(change.paid_on)}</div>}
      </article>)}
  </section>
}

type Props = {
  editor: Editor
  csrf: string
  today?: string
  saved: () => void
  close: () => void
  reload: () => void
  requestVisibility: (bill: Bill) => void
}
const labels: Record<keyof BillDates, string> = {
  due_on: 'Срок оплаты', promised_on: 'Обещал оплатить до', paid_on: 'Дата оплаты',
}

export function BillEditor({ editor, csrf, today: initialDay, saved, close, reload, requestVisibility }: Props) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [today] = useState(initialDay)
  const [action, setAction] = useState<Action>()
  const [shifting, setShifting] = useState(false)
  const bill = editor.kind === 'edit' ? editor.bill : undefined
  const readonly = bill?.deleted || bill?.order_state === 'cancelled'
  const split = bill?.installment?.decision === 'pending' || bill?.installment?.decision === 'approved'
  const recorded = !!bill?.balance.payments
  const [user, setUser] = useState(editor.kind === 'new' ? editor.user : bill?.user)
  const [service, setService] = useState<Service | ''>((editor.kind === 'new' ? editor.service : bill?.service) || '')
  const [dates, setDates] = useState<BillDates>({
    due_on: bill?.due_on ?? null, promised_on: bill?.promised_on ?? null, paid_on: bill?.paid_on ?? null,
  })
  const [requestId] = useState(() => crypto.randomUUID())
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [conflict, setConflict] = useState(false)
  const [confirm, setConfirm] = useState(false)
  const changed = !bill || (Object.keys(labels) as Array<keyof BillDates>).some(field => dates[field] !== bill[field])
  useEffect(() => {
    const modal = dialog.current!
    modal.showModal()
    return () => modal.close()
  }, [])
  function update(key: keyof BillDates, value?: string) {
    setDates(previous => ({...previous, [key]: value || null}))
    setConfirm(false)
  }
  async function submit(event: FormEvent) {
    event.preventDefault()
    if (!user || !service || busy || conflict || readonly || !changed) return
    if (bill?.paid_on && !dates.paid_on && !confirm) {
      setConfirm(true)
      return
    }
    setError('')
    setBusy(true)
    try {
      if (bill) await save('bills/' + bill.id, { ...dates, version: bill.version }, csrf, 'PUT')
      else await save('bills', { ...dates, user_id: user.id, service, request_id: requestId }, csrf)
      saved()
    } catch (e) {
      setError(describe(e))
      setConflict(e instanceof ApiError && e.status === 409)
    } finally { setBusy(false) }
  }
  return <dialog ref={dialog} aria-labelledby="edit-title" onCancel={e => {
    e.preventDefault()
    if (!busy) { if (shifting) setShifting(false); else if (action) setAction(undefined); else close() }
  }}>
    {shifting && bill && today ? <ShiftEditor bill={bill} today={today} csrf={csrf} busy={busy}
      setBusy={setBusy} back={() => setShifting(false)} saved={saved} reload={reload}/> :
    action && bill && !bill.deleted && today ? <BillOperation bill={bill} kind={action} today={today} csrf={csrf}
      busy={busy} setBusy={setBusy} back={() => setAction(undefined)} saved={saved} reload={reload}/> :
    <form className="drawer" onSubmit={submit}>
      <header>
        <h2 id="edit-title">{bill ? 'Начисление №' + bill.id : 'Новое начисление'}</h2>
        <button type="button" aria-label="Закрыть" className="icon" disabled={busy} onClick={close}><X size={20}/></button>
      </header>
      <div className="drawer-scroll">
        {!user ? <UserPicker select={setUser}/> : <>
          <div className="customer">
            <Profile user={user}/>
            {!bill && <button className="link" disabled={busy} type="button" onClick={() => setUser(undefined)}>Сменить</button>}
            <span>Telegram ID · {user.id}</span>
          </div>
          {bill ? <div className="source"><ServiceName service={bill.service}/>
            <span>{bill.order_id ? 'Заказ №' + bill.order_id + (bill.deleted ? ' · В архиве' : bill.order_state === 'fulfilled' ? ' · Выдан' : bill.order_state === 'requested' ? ' · Ожидает выдачи' : '') : 'Вручную'}</span>
          </div> :
          <label>Сервис
            <select required disabled={busy} value={service} onChange={e => setService(e.target.value as Service)}>
              <option value="" disabled>Выберите сервис</option>
              {serviceKeys.map(key => <option key={key} value={key}>{services[key]}</option>)}
            </select>
          </label>}
          {bill?.deleted && <p className="notice">{bill.order_id ? 'Начисление и заказ удалены. Их можно восстановить вместе.' : 'Начисление удалено. Для изменения данных восстановите его.'}</p>}
          {bill?.tariff && <section className="bill-tariff" aria-label="Тариф на момент заказа">
            <p>Тариф на момент заказа</p>
            <b dir="auto">{bill.tariff.title}</b>
            <span>{formatPrice(bill.tariff)} · {bill.tariff.duration_months} мес.</span>
          </section>}
          {bill && <BillLedger bill={bill} disabled={bill.deleted || changed || busy || conflict || !today} start={setAction}/>}
          {bill?.installment && !readonly && today && <Installments bill={bill} today={today} csrf={csrf}
            saved={saved} disabled={changed || busy || conflict} setBusy={setBusy}/>}
          {bill && !split && <ShiftButton bill={bill} disabled={changed || busy || conflict || !today} start={() => setShifting(true)}/>}
          {bill && changed && <p className="notice">Сохраните изменения дат перед записью операции.</p>}
          <fieldset disabled={readonly || split || busy || conflict}>
            {(['due_on','promised_on'] as const).map(key => <div key={key}>
              <label>{labels[key]}
                <input type="date" min="1900-01-01" max="9999-12-31"
                  value={dates[key] ?? ''} onChange={e => update(key,e.target.value)}/>
              </label>
              <div>
                {!readonly && dates[key] && <button type="button" aria-label={'Очистить · ' + labels[key]} className="icon" onClick={() => update(key)}><X size={16}/></button>}
              </div>
            </div>)}
          </fieldset>
          {bill?.deleted ? <p>Дата оплаты · {formatDate(bill.paid_on)}</p> :
            recorded && bill ? <p>{bill.paid_on ? 'Оплачено полностью · ' + formatDate(bill.paid_on) :
            'Дата оплаты появится после полной оплаты.'}</p> : !readonly && !split && !bill?.cycle_on &&
            <details className="legacy-mark" open={!!bill?.paid_on}>
              <summary>Отметка об оплате без суммы</summary>
              <p>Эта отметка меняет статус в боте. В выручку попадёт только записанный платёж.</p>
              <fieldset disabled={busy || conflict}><div>
                <label>Дата оплаты
                  <input type="date" min="1900-01-01" max={today} value={dates.paid_on ?? ''}
                    onChange={e => update('paid_on',e.target.value)}/>
                </label>
                <div>
                  {today && <button type="button" className="link" onClick={() => update('paid_on',today)}>Сегодня</button>}
                  {dates.paid_on && <button type="button" className="icon" aria-label="Очистить · Дата оплаты"
                    onClick={() => update('paid_on')}><X size={16}/></button>}
                </div>
              </div></fieldset>
            </details>}
          {!readonly && <p>Обещание не меняет срок оплаты. {!bill && 'Откройте созданное начисление, чтобы указать цену или записать платёж.'}</p>}
          {bill && bill.balance.entry_count > 0 && <BillMovements bill={bill} csrf={csrf}
            disabled={bill.deleted || changed || busy || conflict} setBusy={setBusy} saved={saved} reload={reload}/>}
          {bill && <Timeline bill={bill}/>}
        </>}
      </div>
      <footer>
        {error && <div role="alert">{error}</div>}
        {confirm && <p role="alert">После сохранения начисление снова станет неоплаченным.</p>}
        <div className="bill-editor-actions">
          {bill && !conflict && <BillVisibilityButton bill={bill} request={requestVisibility} disabled={busy || changed}/>}
          <button type="button" className="secondary" disabled={busy} onClick={close}>{readonly ? 'Закрыть' : 'Отмена'}</button>
          {conflict ? <button type="button" className="primary" onClick={reload}>Обновить список</button> :
            !readonly && <button className="primary" disabled={!user || !service || busy || !changed}><Check size={17}/>
              {busy ? 'Сохранение…' : confirm ? 'Снять оплату' : bill ? 'Сохранить' : 'Создать'}
            </button>}
        </div>
      </footer>
    </form>}
  </dialog>
}
