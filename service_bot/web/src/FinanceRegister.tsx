import { useEffect, useState } from 'react'
import { Inbox } from 'lucide-react'
import { describe, save, useQuery } from './api.ts'
import { money, type Debt, type Entry } from './financeModel.ts'
import { formatDate, type Currency, type Page, type Service } from './model.ts'
import { Pagination, Progress, ServiceName } from './ui.tsx'

const kinds = { payment:'Поступление', refund:'Возврат', expense:'Расход' }
const statuses = {
  outstanding:'Все долги', overdue:'Просроченные', unknown:'Без цены', unrecorded:'Оплачено без суммы',
}
export type RegisterView = 'entries' | keyof typeof statuses
type Props = {
  view: RegisterView
  switchView: (view: RegisterView) => void
  currency: Currency
  service: Service | ''
  periodQuery: string
  revision: number
  refresh: () => void
  csrf: string
  notify: (message: string) => void
  openBill: (id: number) => void
}
const limit = 12

function BillLink({ id, openBill }: { id: number; openBill: Props['openBill'] }) {
  return <button className="link" onClick={() => openBill(id)}>Начисление №{id}</button>
}

function Operations({ items, csrf, refresh, notify, openBill }: Pick<Props, 'csrf' | 'refresh' | 'notify' | 'openBill'> & { items: Entry[] }) {
  const [busy, setBusy] = useState<number>()
  const [error, setError] = useState('')
  async function voidExpense(item: Entry) {
    if (busy || !window.confirm('Аннулировать расход №' + item.id + ' на ' + money(item.amount_minor, item.currency) +
      '? Запись останется в истории и перестанет влиять на прибыль.')) return
    setBusy(item.id)
    setError('')
    try {
      await save('finance/expenses/' + item.id + '/void', {}, csrf)
      notify('Расход аннулирован')
      refresh()
    } catch (e) { setError(describe(e)) }
    finally { setBusy(undefined) }
  }
  return <>
    {error && <div role="alert">{error}</div>}
    <div className="table-box"><table className="finance-table">
      <thead><tr><th>Операция</th><th>Дата</th><th>Сервис</th><th>Сотрудник</th><th>Сумма</th><th aria-label="Действие"/></tr></thead>
      <tbody>{items.map(item => <tr key={item.kind + item.id}>
        <td>
          <div className="finance-caption">
            <b>{kinds[item.kind]} №{item.id}</b>
            {item.voided && <span className="badge cancelled">Аннулировано</span>}
          </div>
          {item.client && <span dir="auto">{item.client}</span>}
          {item.note && <small dir="auto">{item.note}</small>}
          {item.voided_at && <small>Аннулировал {item.voided_by} · {new Date(item.voided_at).toLocaleString('ru-RU')}</small>}
        </td>
        <td data-label="Дата">{formatDate(item.day)}</td>
        <td data-label="Сервис">{item.service ? <ServiceName service={item.service}/> : 'Общий расход'}</td>
        <td data-label="Сотрудник"><bdi>{item.actor}</bdi></td>
        <td data-label="Сумма"><strong className={item.voided ? 'voided' : item.kind}>
          {item.kind === 'payment' ? '+' : '−'}{money(item.amount_minor, item.currency)}
        </strong></td>
        <td>
          {item.bill_id !== null && <BillLink id={item.bill_id} openBill={openBill}/>}
          {item.kind === 'expense' && !item.voided && <button className="link" disabled={!!busy}
            aria-label={'Аннулировать расход №' + item.id} onClick={() => voidExpense(item)}>
            {busy === item.id ? 'Сохранение…' : 'Аннулировать'}
          </button>}
        </td>
      </tr>)}</tbody>
    </table></div>
  </>
}

function Debts({ items, currency, openBill, view }: Pick<Props, 'currency' | 'openBill' | 'view'> & { items: Debt[] }) {
  const paid = view === 'unrecorded'
  return <div className="table-box"><table className="finance-table">
    <thead><tr><th>Клиент</th><th>Сервис</th><th>Срок оплаты</th><th>Обещал</th><th>{paid ? 'Дата оплаты' : 'Остаток'}</th><th aria-label="Открыть"/></tr></thead>
    <tbody>{items.map(item => <tr key={item.bill_id}>
      <td><b dir="auto">{item.client}</b></td>
      <td data-label="Сервис"><ServiceName service={item.service}/></td>
      <td data-label="Срок оплаты">{formatDate(item.due_on)}</td>
      <td data-label="Обещал">{formatDate(item.promised_on)}</td>
      {paid ? <td data-label="Дата оплаты">{formatDate(item.paid_on)}</td> :
        <td data-label="Остаток"><strong>{item.remaining_minor === null ? 'Без цены' : money(item.remaining_minor, currency)}</strong></td>}
      <td><BillLink id={item.bill_id} openBill={openBill}/></td>
    </tr>)}</tbody>
  </table></div>
}

export function FinanceRegister(props: Props) {
  const { view, switchView, revision, refresh, currency, service, periodQuery } = props
  const [kind, setKind] = useState('')
  const [page, setPage] = useState(1)
  const entries = view === 'entries'
  const paging = '&page=' + page + '&limit=' + limit
  const ops = useQuery<Page<Entry>>(entries ? 'finance/entries?' + periodQuery + '&kind=' + kind + paging : null, revision)
  const debts = useQuery<Page<Debt>>(entries ? null :
    'finance/debts?' + new URLSearchParams({ currency, service, status:view }) + paging, revision)
  const { data, error } = entries ? ops : debts
  useEffect(() => {
    if (page > 1 && data && !data.items.length) setPage(1)
  }, [data, page])
  return <section className="register finance-register" aria-label="Подробности">
    <div className="toolbar">
      <div role="group" className="finance-switch" aria-label="Показать">
        <button aria-pressed={entries} onClick={() => switchView('entries')}>Операции за период</button>
        <button aria-pressed={!entries} onClick={() => switchView('outstanding')}>Долги и сверка</button>
      </div>
      {entries ?
        <select aria-label="Тип операции" value={kind} onChange={e => { setKind(e.target.value); setPage(1) }}>
          <option value="">Все операции</option>
          <option value="payment">Поступления</option>
          <option value="refund">Возвраты</option>
          <option value="expense">Расходы</option>
        </select> :
        <select aria-label="Состояние начисления" value={view} onChange={e => switchView(e.target.value as RegisterView)}>
          {Object.entries(statuses).map(([key,title]) => <option value={key} key={key}>{title}</option>)}
        </select>}
    </div>
    <p>{entries ? 'Чтобы записать платёж или возврат, откройте начисление в разделе «Платежи».' :
      view === 'unrecorded' ? 'Показаны все валюты. Эти оплаты пока не включены в поступления. Откройте начисление и внесите фактическую сумму.' :
      view === 'unknown' ? 'Показаны все валюты. Укажите цену в начислении, чтобы учесть его в долгах.' :
      'Остаток к оплате на сегодня по всем датам. Обещание клиента не меняет срок оплаты.'}</p>
    {!data ? <Progress error={error} retry={refresh}/> :
      !data.items.length ? <div className="empty"><Inbox/><h3>{entries ? 'За период нет таких операций' : 'Нет таких начислений'}</h3></div> :
      <>
        {entries && ops.data && <Operations {...props} items={ops.data.items}/>}
        {!entries && debts.data && <Debts {...props} items={debts.data.items}/>}
        <Pagination page={page} total={data.total} limit={limit} setPage={setPage}/>
      </>}
  </section>
}
