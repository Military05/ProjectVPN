import { useRef, useState, type FormEvent } from 'react'
import { ArrowDownLeft, ArrowUpRight, CalendarDays, ChevronRight, Menu, Plus, RefreshCw, Undo2, Wallet } from 'lucide-react'
import { useQuery } from './api.ts'
import { FinanceChart } from './FinanceChart.tsx'
import { FinanceExpense, type ExpenseSelection } from './FinanceExpense.tsx'
import { FinanceRegister, type RegisterView } from './FinanceRegister.tsx'
import { currencies, money, type FinanceSummary, type Period } from './financeModel.ts'
import { formatDate, serviceKeys, services, type Currency, type Service } from './model.ts'
import { Progress, ServiceName } from './ui.tsx'
import './finance.css'

type Props = {
  csrf: string
  openMenu: () => void
  revision: number
  refresh: () => void
  notify: (message: string) => void
  openBill: (id: number) => void
}
type Dates = { start: string; end: string }
type Range = { period: Exclude<Period,'custom'> } | ({ period:'custom' } & Dates)
const periods = [['day','Сегодня'], ['week','7 дней'], ['month','Этот месяц']] as const
const cards = [
  ['payments','Поступления',ArrowDownLeft], ['refunds','Возвраты',Undo2],
  ['expenses','Расходы',ArrowUpRight], ['profit','Чистая прибыль',Wallet],
] as const

function DateFilter({ initial, today, apply }: { initial: Dates; today: string; apply: (dates: Dates) => void }) {
  const [start, setStart] = useState(initial.start)
  const [end, setEnd] = useState(initial.end)
  const valid = !!start && !!end && start <= end && end <= today && Date.parse(end) - Date.parse(start) < 366 * 86400000
  function submit(e: FormEvent) {
    e.preventDefault()
    if (valid) apply({ start, end })
  }
  return <form className="finance-dates" onSubmit={submit}>
    <label>С<input type="date" min="1900-01-01" max={today} required value={start} onChange={e => setStart(e.target.value)}/></label>
    <label>По<input type="date" min={start || '1900-01-01'} max={today} required value={end} onChange={e => setEnd(e.target.value)}/></label>
    <button className="secondary" disabled={!valid}>Показать</button>
    {!valid && <p role="alert">Выберите до 366 дней включительно, по сегодняшний день.</p>}
  </form>
}

function Summary({ data, currency, select }: {
  data: FinanceSummary; currency: Currency; select: (view: RegisterView) => void
}) {
  const { totals, debt, by_service } = data
  const amount = (minor: number) => money(minor,currency)
  return <>
    <div className="finance-overview">
      <b>{data.start === data.end ? formatDate(data.start) : formatDate(data.start) + ' — ' + formatDate(data.end)}</b>
      <span>Начислений с платежами <b>{totals.sales}</b></span>
      <span>Выручка за вычетом возвратов <b>{amount(totals.payments - totals.refunds)}</b></span>
    </div>
    <section className="finance-cards" aria-label="Итоги за период">
      {cards.map(([key,title,Icon]) => <article key={key} className={'register ' + key}>
        <h3><Icon size={18}/>{title}</h3>
        <strong className={totals[key] < 0 ? 'late' : ''}>{amount(totals[key])}</strong>
      </article>)}
    </section>
    <div className="finance-grid">
      <FinanceChart daily={data.daily} currency={currency}/>
      <section className="register finance-debt">
        <h2>Долги на сегодня</h2>
        <button className="finance-balance" onClick={() => select('outstanding')}>
          <strong>{amount(debt.amount)}</strong><span>Начислений с остатком · {debt.count}</span><ChevronRight size={17}/>
        </button>
        <button onClick={() => select('overdue')}>Из них просрочено <b className={debt.overdue ? 'late' : ''}>{amount(debt.overdue)}</b><ChevronRight size={16}/></button>
        <p>Для сверки по всем валютам</p>
        <button onClick={() => select('unknown')}>Без цены <b>{debt.unknown}</b><ChevronRight size={16}/></button>
        <button onClick={() => select('unrecorded')}>Оплачено без суммы <b>{debt.unrecorded}</b><ChevronRight size={16}/></button>
      </section>
    </div>
    <section className="register finance-breakdown">
      <h2>По сервисам за период</h2>
      <div className="table-box"><table className="finance-table">
        <thead><tr><th>Сервис</th><th>С платежами</th>{cards.map(([key,title]) => <th key={key}>{title}</th>)}</tr></thead>
        <tbody>{by_service.map(row => <tr key={row.service || 'shared'}>
          <td>{row.service ? <ServiceName service={row.service}/> : 'Общие расходы'}</td>
          <td data-label="С платежами">{row.service ? row.sales : '—'}</td>
          {cards.map(([key,title]) => <td data-label={title} key={key} className={row[key] < 0 ? 'late' : ''}>
            {!row.service && (key === 'payments' || key === 'refunds') ? '—' : amount(row[key])}
          </td>)}
        </tr>)}</tbody>
      </table></div>
      <p>Прибыль равна поступлениям за вычетом возвратов и внесённых расходов. Общие расходы входят только в итог по всем сервисам.</p>
    </section>
  </>
}

export function Finance(props: Props) {
  const { csrf, openMenu, revision, refresh, notify } = props
  const [range, setRange] = useState<Range>({ period:'month' })
  const [custom, setCustom] = useState<(Dates & {today:string})>()
  const [currency, setCurrency] = useState<Currency>('RUB')
  const [service, setService] = useState<Service | ''>('')
  const [editor, setEditor] = useState<ExpenseSelection>()
  const [view, setView] = useState<RegisterView>('entries')
  const register = useRef<HTMLDivElement>(null)
  const query = new URLSearchParams({ currency, service, ...range }).toString()
  const { data, error } = useQuery<FinanceSummary>('finance/summary?' + query, revision)
  const [reset, setReset] = useState(0)

  function saved(value: ExpenseSelection) {
    setEditor(undefined)
    setCurrency(value.currency)
    if (service && service !== value.service) setService(value.service)
    if (!data || value.day < data.start || value.day > data.end) {
      const dates = { start:value.day, end:value.day }
      setRange({ period:'custom', ...dates })
      setCustom({ today:editor!.day, ...dates })
    }
    setView('entries')
    setReset(r => r + 1)
    notify('Расход записан')
    refresh()
  }
  function showDebts(next: RegisterView) {
    setView(next)
    register.current?.focus({ preventScroll:true })
    register.current?.scrollIntoView({ block:'start' })
  }

  return <main className="workspace finance">
    <header>
      <button className="mobile-nav icon" aria-label="Меню" onClick={openMenu}><Menu/></button>
      <h1>Финансы</h1>
      {data && <span className="today"><CalendarDays size={16}/>{formatDate(data.today)}</span>}
      <button className="icon refresh" title="Обновить" aria-label="Обновить" onClick={refresh}><RefreshCw size={17}/></button>
      <button className="primary" aria-label="Добавить расход" disabled={!data}
        onClick={() => data && setEditor({ currency, service, day:data.today })}>
        <Plus size={19}/><span>Добавить расход</span>
      </button>
    </header>
    <div className="finance-filters">
      <div role="group" aria-label="Период" className="finance-switch">
        {periods.map(([period,label]) => <button key={period} aria-pressed={!custom && range.period === period}
          onClick={() => { setCustom(undefined); setRange({ period }) }}>{label}</button>)}
        <button aria-pressed={!!custom} disabled={!data && !custom} onClick={() => data && !custom &&
          setCustom({ today:data.today, start:data.start, end:data.end })}>Свой период</button>
      </div>
      <select aria-label="Сервис" value={service} onChange={e => setService(e.target.value as Service | '')}>
        <option value="">Все сервисы</option>
        {serviceKeys.map(key => <option key={key} value={key}>{services[key]}</option>)}
      </select>
      <select aria-label="Валюта" value={currency} onChange={e => setCurrency(e.target.value as Currency)}>
        {currencies.map(key => <option key={key}>{key}</option>)}
      </select>
    </div>
    {custom && <DateFilter key={custom.start + custom.end} initial={custom} today={data?.today || custom.today}
      apply={dates => setRange({ period:'custom', ...dates })}/>}
    {!data ? <Progress error={error} retry={refresh}/> :
      <Summary data={data} currency={currency} select={showDebts}/>}
    <div className="finance-detail" ref={register} tabIndex={-1}>
      <FinanceRegister key={view + query + reset} {...props} periodQuery={query} currency={currency} service={service}
        view={view} switchView={setView}/>
    </div>
    {editor && <FinanceExpense csrf={csrf} initial={editor} close={() => setEditor(undefined)} saved={saved}/>}
  </main>
}
