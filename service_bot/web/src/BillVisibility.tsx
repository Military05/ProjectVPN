import { useLayoutEffect, useRef, useState } from 'react'
import { RotateCcw, Trash2 } from 'lucide-react'
import { ApiError, describe, save } from './api.ts'
import type { Bill } from './model.ts'
import { Profile, ServiceName } from './ui.tsx'
import './billVisibility.css'

type ButtonProps = {
  bill: Bill
  request: (bill: Bill) => void
  disabled?: boolean
  compact?: boolean
}

export function BillVisibilityButton({ bill, request, disabled, compact }: ButtonProps) {
  const Icon = bill.deleted ? RotateCcw : Trash2
  const verb = bill.deleted ? 'Восстановить' : 'Удалить'
  const label = verb + ' начисление №' + bill.id
  return <button type="button" className={(compact ? 'icon' : 'link') + (bill.deleted ? ' bill-restore' : ' bill-delete')}
    aria-label={label} aria-haspopup="dialog" title={label} disabled={disabled}
    onClick={event => { event.stopPropagation(); request(bill) }}>
    <Icon size={17}/>{!compact && verb}
  </button>
}

type Props = {
  bill: Bill
  csrf: string
  close: () => void
  reload: () => void
  saved: (bill: Bill) => void
}

export function BillVisibility({ bill, csrf, close, reload, saved }: Props) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [conflict, setConflict] = useState(false)
  const [confirmed, setConfirmed] = useState(false)
  const restore = bill.deleted
  const linked = bill.order_id !== null
  const confirmIssued = !restore && bill.order_state === 'fulfilled'
  const canSubmit = !busy && !conflict && (!confirmIssued || confirmed)
  const verb = restore ? 'Восстановить' : 'Удалить'
  const Icon = restore ? RotateCcw : Trash2

  useLayoutEffect(() => {
    const modal = dialog.current!
    modal.showModal()
    return () => modal.close()
  }, [])

  async function submit() {
    if (!canSubmit) return
    setBusy(true)
    setError('')
    try {
      const updated = await save<Bill>('bills/' + bill.id + (restore ? '/restore' : '/delete'), {
        version: bill.version,
        order_state: bill.order_state,
        ...(confirmIssued && confirmed ? { confirm_fulfilled: true } : {}),
      }, csrf)
      saved(updated)
    } catch (e) {
      setError(describe(e))
      setConflict(e instanceof ApiError && e.status === 409)
    } finally { setBusy(false) }
  }

  return <dialog ref={dialog} className="bill-confirm" aria-labelledby="bill-confirm-title" aria-describedby="bill-confirm-note"
    onCancel={event => { event.preventDefault(); if (!busy) close() }}>
    <h2 id="bill-confirm-title">{verb} начисление №{bill.id}{linked && ' и заказ №' + bill.order_id}?</h2>
    <div className="bill-confirm-client">
      <Profile user={bill.user}/>
      <ServiceName service={bill.service}/>
    </div>
    <div id="bill-confirm-note">
      <p>{restore
        ? 'Начисление вернётся в список платежей с прежними датами и статусом.'
        : 'Начисление исчезнет из списка платежей, сводки и долгов. Его можно восстановить через фильтр «Удалённые».'}</p>
      {linked && <p>{restore
        ? 'Заказ вернётся в бот с прежним статусом. Если у клиента окажутся два активных заказа одного сервиса, восстановление будет недоступно.'
        : 'Бот скроет заказ у клиента и уберёт его карточки из группы сотрудников. История поддержки сохранится. Если других активных заказов на этот сервис нет, его можно заказать снова.'}</p>}
      <p>Платежи и возвраты сохранятся.</p>
    </div>
    {confirmIssued && <label className="bill-confirm-issued">
      <input type="checkbox" checked={confirmed} disabled={busy || conflict}
        onChange={event => setConfirmed(event.target.checked)}/>
      Разрешаю клиенту заказать сервис повторно. Выданный доступ у поставщика автоматически не отключится.
    </label>}
    {error && <div role="alert">{error}</div>}
    <footer>
      <button type="button" className="secondary" disabled={busy} onClick={close}>Отмена</button>
      {conflict ? <button type="button" className="primary" onClick={reload}>Обновить список</button> :
        <button type="button" className={restore ? 'primary' : 'primary danger'} disabled={!canSubmit} onClick={submit}>
          <Icon size={16}/>{busy ? 'Сохранение…' : verb}
        </button>}
    </footer>
  </dialog>
}
