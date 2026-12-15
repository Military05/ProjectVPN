import { useEffect, useState } from 'react'
import { BellRing, CalendarClock, CalendarDays, ChartNoAxesCombined, Check, ChevronRight, CircleCheckBig, Clock, CreditCard, Inbox, LogOut, Menu, Newspaper, Plus, RefreshCw, ShieldCheck, Tags, Users, X } from 'lucide-react'
import { describe, save, useQuery, useSearch } from './api.ts'
import { expiredPromise, filters, formatDate, serviceKeys, services, stateOf, type Bill, type Bills, type Editor, type Filter, type Page, type Service, type Session, type User } from './model.ts'
import { Brand, Pagination, Profile, Progress, SearchBox, ServiceName } from './ui.tsx'
import { BillEditor } from './BillEditor.tsx'
import { BillVisibility, BillVisibilityButton } from './BillVisibility.tsx'
import { Cycles } from './Cycles.tsx'
import { Finance } from './Finance.tsx'
import { money } from './financeModel.ts'
import { News } from './News.tsx'
import { Vpn } from './Vpn.tsx'
import { Tariffs } from './Tariffs.tsx'
import { formatPrice } from './tariffModel.ts'

const cards = [
  ['paid', CircleCheckBig], ['unpaid', Clock], ['overdue', BellRing], ['promised', CalendarClock],
] as const
const limit = 20

function Stats({ stats, active, select }: {
  stats?: Bills['stats']; active: Filter; select: (filter: Filter) => void
}) {
  return <section className="stats" aria-label="Сводка по начислениям без отменённых и удалённых">
    {cards.map(([key, Icon]) => {
      const rate = stats?.total ? Math.round(stats[key] / stats.total * 100) : 0
      return <button key={key} type="button" className={'stat ' + key} aria-pressed={key === active}
        onClick={() => select(active === key ? '' : key)}>
        <span><Icon size={17} /> {filters[key]}</span>
        <strong>{stats?.[key].toLocaleString('ru') ?? '—'}</strong>
        <svg width="48" height="48" viewBox="0 0 42 42" aria-hidden="true">
          <circle className="track" cx="21" cy="21" r="18" />
          {rate > 0 && <circle cx="21" cy="21" r="18" pathLength={100} strokeDasharray={rate + ' 100'} transform="rotate(-90 21 21)" />}
        </svg>
        <small>{stats?.total ? rate + '%' : '—'}</small>
      </button>
    })}
  </section>
}

function BillRow({ bill, today, edit, requestVisibility }: {
  bill: Bill; today: string; edit: () => void; requestVisibility: (bill: Bill) => void
}) {
  const state = stateOf(bill, today)
  const { remaining_minor, currency, payments } = bill.balance
  return <tr onClick={edit}>
    <td><Profile user={bill.user}/></td>
    <td data-label="Сервис"><div className="bill-key">
      <ServiceName service={bill.service}/>
      {bill.tariff && <span className="bill-tariff-summary">
        <b dir="auto" title={bill.tariff.title}>{bill.tariff.title}</b>
        <span>{formatPrice(bill.tariff)} · {bill.tariff.duration_months} мес.</span>
      </span>}
      {!bill.paid_on && bill.installment?.decision === 'pending' && <b className="split-tag">Запрос рассрочки</b>}
      {bill.installment?.decision === 'approved' && <small>Рассрочка</small>}
      <small>№{bill.id} · {formatDate(bill.created_at)}</small>
    </div></td>
    <td data-label="Срок оплаты" className={state === 'overdue' ? 'late' : ''}>{formatDate(bill.next_due || bill.due_on)}</td>
    <td data-label="Обещал" className={expiredPromise(bill,today) ? 'late' : ''}>{formatDate(bill.promised_on)}</td>
    <td data-label="Оплатил">{formatDate(bill.paid_on)}</td>
    <td data-label="Статус"><div className="bill-key">
      <span className={'badge ' + state}>{state === 'deleted' ? 'Удалено' : filters[state]}</span>
      {state !== 'cancelled' && state !== 'deleted' && (bill.paid_on
        ? !payments && <small>Без суммы платежа</small>
        : <small>{currency && remaining_minor != null ? 'Остаток ' + money(remaining_minor, currency) : 'Цена не указана'}</small>)}
    </div></td>
    <td><div className="bill-row-actions">
      <BillVisibilityButton bill={bill} request={requestVisibility} compact/>
      <button type="button" className="icon" aria-label={'Открыть начисление №' + bill.id}><ChevronRight size={17}/></button>
    </div></td>
  </tr>
}

export function Dashboard({ session, onLogout }: { session: Session; onLogout: () => void }) {
  const [section, setSection] = useState<'bills' | 'users' | 'news' | 'tariffs' | 'finance' | 'cycles' | 'vpn'>(() => {
    if (session.vpn && window.location.hash === '#vpn') return 'vpn'
    if (window.location.hash === '#cycles') return 'cycles'
    if (window.location.hash === '#finance') return 'finance'
    if (window.location.hash === '#tariffs') return 'tariffs'
    return window.location.hash === '#news' ? 'news' : 'bills'
  })
  const users = section === 'users'
  const news = section === 'news'
  const tariffs = section === 'tariffs'
  const [filter, setFilter] = useState<Filter>('')
  const [service, setService] = useState<Service | ''>('')
  const [page, setPage] = useState(1)
  const [search, setSearch] = useState('')
  const query = useSearch(search)
  const [revision, setRevision] = useState(0)
  const [editor, setEditor] = useState<Editor>()
  const [visibility, setVisibility] = useState<Bill>()
  const [financeId, setFinanceId] = useState<number>()
  const [detailRevision, setDetailRevision] = useState(0)
  const detail = useQuery<Bill & { today: string }>(financeId ? 'bills/' + financeId : null, detailRevision)
  function openBill(id: number) {
    setDetailRevision(r => r + 1)
    setFinanceId(id)
  }
  const [toast, setToast] = useState('')
  const [menu, setMenu] = useState(false)
  const [signingOut, setSigningOut] = useState(false)
  const [logoutError, setLogoutError] = useState('')
  const params = new URLSearchParams({ q: query, page: String(page), limit: String(limit) })
  const bills = useQuery<Bills>(section !== 'bills' ? null : 'bills?' + params + '&service=' + service + '&status=' + filter, revision)
  const clients = useQuery<Page<User> & { today: string }>(users ? 'users?' + params : null, revision)
  const { data, error } = users ? clients : bills
  function navigate(next: typeof section, key: Service | '' = '') {
    window.history.replaceState(null, '', next === 'news' || next === 'tariffs' || next === 'finance' || next === 'cycles' || next === 'vpn' ? '/#' + next : '/')
    setFinanceId(undefined)
    setSection(next)
    setService(key)
    setFilter('')
    setSearch('')
    setPage(1)
    setMenu(false)
  }
  function select(key: Filter) { setFilter(key); setPage(1) }
  function refresh() { setRevision(r => r + 1) }
  function reloadBills() {
    setVisibility(undefined)
    setEditor(undefined)
    setFinanceId(undefined)
    refresh()
  }
  function saved() {
    setToast(editor?.kind === 'new' ? 'Начисление создано' : 'Изменения сохранены')
    reloadBills()
  }
  function visibilitySaved(updated: Bill) {
    setToast('Начисление №' + updated.id + (updated.deleted ? ' удалено' : ' восстановлено'))
    reloadBills()
  }
  useEffect(() => {
    if (!toast) return
    const id = setTimeout(() => setToast(''), 3500)
    return () => clearTimeout(id)
  }, [toast])
  useEffect(() => {
    if (detail.error) {
      setToast(detail.error)
      setFinanceId(undefined)
    }
  }, [detail.error])
  useEffect(() => {
    const visible = () => { if (!document.hidden) refresh() }
    document.addEventListener('visibilitychange', visible)
    const closeMenu = (e: KeyboardEvent) => { if (e.key === 'Escape') setMenu(false) }
    document.addEventListener('keydown', closeMenu)
    return () => {
      document.removeEventListener('visibilitychange', visible)
      document.removeEventListener('keydown', closeMenu)
    }
  }, [])
  useEffect(() => {
    if (data && page > 1 && data.items.length === 0) setPage(Math.max(1, Math.ceil(data.total / limit)))
  }, [data, page])

  async function logout() {
    setSigningOut(true)
    setLogoutError('')
    try {
      await save('logout', {}, session.csrf)
      onLogout()
    } catch (e) { setLogoutError(describe(e)) }
    finally { setSigningOut(false) }
  }
  const today = data?.today
  return <div className="layout">
    {menu && <button className="veil" aria-label="Закрыть меню" onClick={() => setMenu(false)} />}
    <aside className={menu ? 'open' : ''}>
      <Brand/>
      <button className="close-menu icon" aria-label="Скрыть меню" onClick={() => setMenu(false)}><X/></button>
      <nav aria-label="Основное меню">
        <h2>Управление</h2>
        <button aria-pressed={section === 'bills' && !service} onClick={() => navigate('bills')}><CreditCard/>Платежи</button>
        <button aria-pressed={section === 'cycles'} onClick={() => navigate('cycles')}><CalendarClock/>Оплата 9-го</button>
        <button aria-pressed={section === 'finance'} onClick={() => navigate('finance')}><ChartNoAxesCombined/>Финансы</button>
        <button aria-pressed={users} onClick={() => navigate('users')}><Users/>Пользователи</button>
        <button aria-pressed={tariffs} onClick={() => navigate('tariffs')}><Tags/>Тарифы</button>
        <button aria-pressed={news} onClick={() => navigate('news')}><Newspaper/>Новости</button>
        {session.vpn && <button aria-pressed={section === 'vpn'} onClick={() => navigate('vpn')}><ShieldCheck/>VPN</button>}
        <h2>{session.vpn ? 'Начисления по сервисам' : 'Сервисы'}</h2>
        {serviceKeys.map(key => <button key={key} aria-pressed={service === key} onClick={() => navigate('bills',key)}>
          {session.vpn && key === 'vpn' ? <span className="service"><ShieldCheck className="vpn" size={17}/>Начисления VPN</span> : <ServiceName service={key}/>}
        </button>)}
      </nav>
      <div className="account">
        {logoutError && <div role="alert">{logoutError}</div>}
        <div><span className="avatar">{session.username[0]?.toUpperCase()}</span>
          <div><b>{session.username}</b><small>Администратор</small></div>
          <button className="icon" title="Выйти" aria-label="Выйти" disabled={signingOut} onClick={logout}><LogOut size={18}/></button>
        </div>
      </div>
    </aside>
    {section === 'vpn' && session.vpn ? <Vpn openMenu={() => setMenu(true)} revision={revision} refresh={refresh}/> :
    section === 'cycles' ? <Cycles csrf={session.csrf} openMenu={() => setMenu(true)} revision={revision}
      refresh={refresh} notify={setToast} openBill={openBill}/> : section === 'finance' ? <Finance csrf={session.csrf} openMenu={() => setMenu(true)} revision={revision}
      refresh={refresh} notify={setToast} openBill={openBill}/> :
    tariffs ? <Tariffs csrf={session.csrf} openMenu={() => setMenu(true)} revision={revision}
      refresh={refresh} notify={setToast}/> : news ? <News csrf={session.csrf} openMenu={() => setMenu(true)} revision={revision}
      refresh={refresh} notify={setToast}/> : <main className="workspace">
      <header>
        <button className="mobile-nav icon" aria-label="Меню" onClick={() => setMenu(true)}><Menu/></button>
        <h1>{users ? 'Пользователи' : 'Платежи'}</h1>
        {today && <span className="today"><CalendarDays size={16}/> {formatDate(today)}</span>}
        <button className="icon refresh" title="Обновить" aria-label="Обновить" onClick={refresh}><RefreshCw size={17}/></button>
        <button className="primary" aria-label="Новое начисление" onClick={() => setEditor({kind: 'new', service: service || undefined})}><Plus size={19}/><span>Новое начисление</span></button>
      </header>
      {!users && <Stats stats={bills.data?.stats} active={filter} select={select}/>}
      <section className="register">
        <div className="toolbar">
          <h2>{users ? 'Все пользователи' : 'Начисления'}{data && <small>{data.total}</small>}</h2>
          <SearchBox value={search} onChange={value => { setSearch(value); setPage(1) }}/>
          {!users && <>
            <select aria-label="Сервис" value={service} onChange={e => { setService(e.target.value as Service | ''); setPage(1) }}>
              <option value="">Все сервисы</option>
              {serviceKeys.map(key => <option key={key} value={key}>{services[key]}</option>)}
            </select>
            <select aria-label="Статус" value={filter} onChange={e => select(e.target.value as Filter)}>
              {Object.entries(filters).map(([v, text]) => <option key={v} value={v}>{text}</option>)}
            </select>
          </>}
        </div>
        {!data ? <Progress error={error} retry={refresh}/> :
          data.items.length === 0 ? <div className="empty">
            <Inbox size={29}/>
            {query || service || filter ? <>
              <h3>Ничего не найдено</h3>
              <button className="secondary" onClick={() => navigate(section)}>Сбросить фильтры</button></> :
              <><h3>{users ? 'Пользователей пока нет' : 'Начислений пока нет'}</h3>
                <p>{users ? 'Профиль появится после обращения в бот.' : 'Здесь появятся заказы из бота и начисления, созданные вручную.'}</p></>}
          </div> : <>
          <div className="table-box">
            {bills.data && <table className="bill-table">
              <thead><tr><th>Клиент</th><th>Сервис</th><th>Срок оплаты</th><th>Обещал</th><th>Оплатил</th><th>Статус</th><th aria-label="Действия"/></tr></thead>
              <tbody>{bills.data.items.map(bill => <BillRow key={bill.id} bill={bill} today={bills.data!.today}
                edit={() => setEditor({kind:'edit',bill})} requestVisibility={setVisibility}/>)}</tbody>
            </table>}
            {clients.data && <table className="users">
              <thead><tr><th>Пользователь</th><th>Telegram ID</th><th>Язык</th><th>Premium</th><th>В боте с</th><th aria-label="Создать начисление"/></tr></thead>
              <tbody>{clients.data.items.map(user => <tr key={user.id}>
                <td><Profile user={user}/></td><td data-label="Telegram ID">{user.id}</td>
                <td data-label="Язык">{user.language_code ?? '—'}</td>
                <td data-label="Premium">{user.is_premium == null ? '—' : user.is_premium ? 'Да' : 'Нет'}</td>
                <td data-label="В боте с">{formatDate(user.created_at)}</td>
                <td><button className="secondary" onClick={() => setEditor({ kind:'new', user })}><Plus size={15}/>Начисление</button></td>
              </tr>)}</tbody>
            </table>}
          </div>
          <Pagination page={page} limit={limit} total={data.total} setPage={p => {setPage(p); window.scrollTo(0,0)}}/>
          </>}
      </section>
    </main>}
    {editor && <BillEditor editor={editor} today={today} csrf={session.csrf}
      close={() => setEditor(undefined)} saved={saved} reload={reloadBills} requestVisibility={setVisibility}/>}
    {financeId && (detail.data ? <BillEditor editor={{kind:'edit',bill:detail.data}} today={detail.data.today}
      csrf={session.csrf} close={() => setFinanceId(undefined)} saved={saved}
      reload={reloadBills} requestVisibility={setVisibility}/> : <div className="toast" role="status">Загрузка начисления…</div>)}
    {visibility && <BillVisibility bill={visibility} csrf={session.csrf} close={() => setVisibility(undefined)}
      saved={visibilitySaved} reload={reloadBills}/>}
    {toast && <div className="toast" role="status"><Check size={18}/>{toast}</div>}
  </div>
}
