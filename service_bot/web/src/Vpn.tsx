import { useEffect, useState, type FormEvent } from 'react'
import { ArrowDownLeft, ArrowUpRight, Check, ChevronRight, Clock, Headphones, Menu, RefreshCw, Search, ShieldCheck, Users, X } from 'lucide-react'
import { useQuery } from './api.ts'
import { Progress } from './ui.tsx'
import './vpn.css'

type Ticket = {id:number; state:'opened'|'answered'|'closed'; synced:boolean}
type Order = {
  id:number; state:string; issuance:string|null; ticket:Ticket|null
  created:string; amount_minor:number; refunded_minor:number; currency:string; waiting?:boolean
}
type Operation = {source:string; kind:string; amount_minor:number; currency:string; created:string}
type Detail = Order & {buyer:number; operations:Operation[]}
type Total = {currency:string; payments:number; refunds:number; paid_minor:number; refunded_minor:number}
type Network = {
  mode:'private'; paused:true; as_of:string; participants:number; registered:number; profiles:number
  online:boolean|null; sent:number|null; received:number|null; updated:number|null
}
type Summary = {
  mode:'training'
  as_of:string; registered:number; participants:number; orders:number; covered:number; with_profile:number
  upcoming:number; renewals:number; unresolved:number; free:number; held:number; paused:boolean
  cases:number; totals:Total[]; notifications:{pending:number;uncertain:number}
  buyers:{id:number;orders:Order[]}[]
}
type Props = {openMenu:()=>void; revision:number; refresh:()=>void}
const cases = {opened:'Открыто', answered:'Сотрудник ответил', closed:'Закрыто'}
const label = (id:number) => 'Покупатель ' + String(id).padStart(2,'0')
const amount = (n:number, currency:string) =>
  (n / 100).toLocaleString('ru-RU', {style:'currency',currency,minimumFractionDigits:0,maximumFractionDigits:2})
const date = (value:string) => new Date(value).toLocaleString('ru-RU',{day:'numeric', month:'short',hour:'2-digit',minute:'2-digit'})

function OrderDetails({data}:{data:Detail}) {
  const {ticket} = data
  return <div className="vpn-details">
    <div><b>{label(data.buyer)}</b> · {date(data.created)}</div>
    <div>{data.state} · {amount(data.amount_minor,data.currency)}{data.issuance && ' · ' + data.issuance}</div>
    {ticket && <div className="vpn-ticket"><Headphones size={17}/><div>
      <b>Обращение Family №{ticket.id}</b><br/>{cases[ticket.state]}{!ticket.synced && ' · идёт сверка'}
      {ticket.state !== 'closed' && <p>Ответьте в теме поддержки VPN в Family.</p>}
    </div></div>}
    <h3>Подтверждённые операции</h3>
    {!data.operations.length && <p>Подтверждений пока нет.</p>}
    {data.operations.map(op => <div key={op.source} className="vpn-operation">
      <span>{op.kind}<small>{op.source} · {date(op.created)}</small></span>
      <b>{amount(op.amount_minor,op.currency)}</b>
    </div>)}
  </div>
}

const bytes = (value:number|null) => {
  if (value === null) return 'Нет данных'
  const units = ['Б', 'КиБ', 'МиБ', 'ГиБ', 'ТиБ']
  const index = Math.min(units.length-1, Math.floor(Math.log(Math.max(1,value))/Math.log(1024)))
  return (value / 1024**index).toLocaleString('ru-RU',{maximumFractionDigits:1})+' '+units[index]
}

function FamilyAccess({data,openMenu,refresh}:{data:Network}&Omit<Props,'revision'>) {
  const status = data.online===null ? 'Нет свежей сводки' : data.online ? 'Работает' : 'Недоступен'
  const measured = data.updated ? date(new Date(data.updated*1000).toISOString()) : 'Ожидаем данные'
  return <main className="workspace vpn-panel">
    <header>
      <button className="mobile-nav icon" aria-label="Меню" onClick={openMenu}><Menu/></button>
      <h1>VPN</h1>
      <span className="vpn-beta">Закрытый доступ</span>
      <span className="today">{measured}</span>
      <button type="button" className="icon refresh" aria-label="Обновить VPN" onClick={refresh}><RefreshCw size={17}/></button>
    </header>
    <section className="stats" aria-label="Доступ администраторов">
      <article className="stat"><span><Users size={16}/>Администраторы</span><strong>{data.registered} из {data.participants}</strong><small>Доступ через Family</small></article>
      <article className="stat"><span><ShieldCheck size={16}/>Профили</span><strong>{data.profiles}</strong><small>Без оплаты и продления</small></article>
      <article className="stat"><span><ArrowDownLeft size={16}/>Получено</span><strong>{bytes(data.received)}</strong><small>Оба профиля</small></article>
      <article className="stat"><span><ArrowUpRight size={16}/>Отправлено</span><strong>{bytes(data.sent)}</strong><small>Оба профиля</small></article>
    </section>
    <div className="vpn-grid">
      <section className="register">
        <div className="vpn-head">
          <h2>Нидерланды</h2>
          <a className="vpn-soter" href="/admin-ui/">Открыть Soter <ChevronRight size={16}/></a>
        </div>
        <div className={data.online ? 'vpn-state' : 'vpn-state vpn-warning'} role="status">
          {data.online ? <Check size={16}/> : <Clock size={16}/>}{status}
        </div>
        <dl>
          <div><dt>Последняя сводка</dt><dd>{measured}</dd></div>
          <div><dt>Доступ</dt><dd>Только администраторы</dd></div>
          <div><dt>Продажи</dt><dd>Закрыты</dd></div>
        </dl>
        <p>Показан трафик профилей Family с момента подключения счётчиков. Личные подключения владельцев учитываются отдельно.</p>
      </section>
      <section className="register vpn-guide">
        <h2>Как подключиться</h2>
        <ol>
          <li>Откройте личный чат Family и нажмите «VPN».</li>
          <li>Скопируйте ключ на своём устройстве или отсканируйте QR-код с другого экрана.</li>
          <li>Импортируйте профиль в Happ или Hiddify и включите его.</li>
        </ol>
        <p>Каждый администратор получает только свой профиль в Telegram. Не отправляйте ключ или QR-код в поддержку.</p>
      </section>
    </div>
  </main>
}

export function Vpn({openMenu,revision,refresh}:Props) {
  const overview = useQuery<Summary|Network>('vpn',revision)
  const [buyer, setBuyer] = useState(1)
  const [entry, setEntry] = useState('')
  const [selected, setSelected] = useState('')
  const detail = useQuery<Detail>(selected ? `vpn/buyers/${buyer}/orders/${selected}` : null,revision)
  const data = overview.data
  useEffect(() => {
    if (data?.mode !== 'private') return
    const id = window.setTimeout(() => { if (!document.hidden) refresh() }, 60000)
    return () => window.clearTimeout(id)
  }, [data,refresh])
  if (data?.mode==='private') return <FamilyAccess data={data} openMenu={openMenu} refresh={refresh}/>
  function selectOrder(id:string) {
    setEntry(id)
    setSelected(id)
  }
  function search(event:FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (/^[1-9]\d{0,18}$/.test(entry)) {
      if (selected === entry) refresh()
      setSelected(entry)
    }
  }
  return <main className="workspace vpn-panel">
    <header>
      <button className="mobile-nav icon" aria-label="Меню" onClick={openMenu}><Menu/></button>
      <h1>VPN</h1>
      <span className="vpn-beta">{data ? 'Учебная группа' : 'Подключение'}</span>
      <span className="today">{data && 'Данные на ' + date(data.as_of)}</span>
      <button className="icon refresh" aria-label="Обновить VPN" onClick={refresh}><RefreshCw size={17}/></button>
    </header>
    {!data ? <Progress error={overview.error} retry={refresh}/> : <>
      <section className="stats" aria-label="Учебная группа VPN">
        <article className="stat"><span><Users size={16}/>Покупатели</span><strong>{data.registered} из {data.participants}</strong><small>Заказов · {data.orders}</small></article>
        <article className="stat"><span><ShieldCheck size={16}/>Есть доступ</span><strong>{data.with_profile}</strong><small>С оплаченным сроком · {data.covered}</small></article>
        <article className="stat"><span><Clock size={16}/>Ожидают выдачи</span><strong>{data.unresolved}</strong><small>Продлений · {data.renewals}</small></article>
        <article className="stat"><span><Headphones size={16}/>Обращения</span><strong>{data.cases}</strong><small>Открыты по заказам VPN</small></article>
      </section>
      <div className="vpn-grid">
        <section className="register vpn-orders">
          <h2>Заказы покупателей</h2>
          <p>Показаны последние пять заказов каждого покупателя. Для остальных используйте поиск по номеру.</p>
          <div className="vpn-buyers">
            {data.buyers.map(person => <button key={person.id} aria-pressed={buyer===person.id}
              onClick={()=>{setBuyer(person.id);selectOrder('')}}>
              <span>{String(person.id).padStart(2,'0')}</span>
              <b>{person.orders[0]?.issuance || person.orders[0]?.state || 'Нет заказов'}</b>
            </button>)}
          </div>
          <form onSubmit={search} className="vpn-search">
            <label>{label(buyer)}<input inputMode="numeric" placeholder="Номер заказа" pattern="[1-9][0-9]{0,18}" maxLength={19}
              value={entry} onChange={event=>{setEntry(event.target.value); setSelected('')}} /></label>
            <button type="submit" className="primary" disabled={!entry}><Search size={16}/>Найти</button>
          </form>
          {selected && <div className="vpn-detail" aria-live="polite">
            <div className="vpn-head"><h2>Заказ №{selected}</h2><button className="icon" aria-label="Закрыть заказ" onClick={()=>selectOrder('')}><X size={18}/></button></div>
            {detail.data ? <OrderDetails data={detail.data}/> : <Progress error={detail.error} retry={refresh}/>}
          </div>}
          {data.buyers.filter(person => person.id===buyer).map(person =>
            person.orders.length ? person.orders.map(order => <button key={order.id} className="vpn-row"
              onClick={()=>selectOrder(String(order.id))}>
              <span>№{order.id}<small>{date(order.created)}</small></span>
              <span>{order.issuance || order.state}
                {order.ticket ? <small>Заявка №{order.ticket.id} · {cases[order.ticket.state]}</small>
                  : order.waiting ? <small>Есть обращение</small> : null}
              </span>
              <span>{amount(order.amount_minor, order.currency)}</span><ChevronRight size={16}/>
            </button>) : <div key={person.id} className="vpn-empty">Первый заказ появится после подтверждения тарифа в Family.</div>
          )}
        </section>
        <div className="vpn-side">
          <section className="register">
            <h2>Оплаты и возвраты</h2>
            <p>По всей группе, отдельно от начислений Family.</p>
            {!data.totals.length && <div className="vpn-empty">Пока нет подтверждённых операций.</div>}
            {data.totals.map(t => <div className="vpn-balance" key={t.currency}>
              <strong>{amount(t.paid_minor-t.refunded_minor,t.currency)}</strong>
              <div><ArrowDownLeft size={17}/>Оплаты · {t.payments}<b>{amount(t.paid_minor,t.currency)}</b></div>
              <div><ArrowUpRight size={17}/>Возвраты · {t.refunds}<b>{amount(t.refunded_minor,t.currency)}</b></div>
            </div>)}
          </section>
          <section className="register">
            <h2>Состояние стенда</h2>
            <div className="vpn-state">{data.paused ? <Clock size={17}/> : <Check size={17}/>}
              {data.paused ? 'Новые заказы на паузе' : 'Учебные заказы доступны'}</div>
            <dl>{[
              ['Свободные места',data.free],['Брони',data.held],['Будущие периоды',data.upcoming],
              ['В очереди уведомлений',data.notifications.pending],['Без подтверждения доставки',data.notifications.uncertain]
            ].map(([name,value]) => <div key={name}><dt>{name}</dt><dd>{value}</dd></div>)}</dl>
            <p>Доставка только на этом Mac. Реальные списания отключены.</p>
          </section>
        </div>
      </div>
    </>}
  </main>
}
