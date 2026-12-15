import { useState } from 'react'
import { Menu, Plus, RefreshCw, X } from 'lucide-react'
import { describe, save, useQuery } from './api.ts'
import { UserPicker } from './BillEditor.tsx'
import { Profile, Progress } from './ui.tsx'
import { formatDate, serviceKeys, services, type Currency, type Service, type User } from './model.ts'
import { money } from './financeModel.ts'
import { parsePrice } from './tariffModel.ts'
import './cycles.css'

type Series = { id:string; service:Service; client:string; monthly_minor:number; bill_id:number; cycle_on:string }
type Pending = { id:number; service:Service; client:string; currency:Currency; remaining_minor:number }
type Data = { today:string; first_due:string; items:Series[]; pending:Pending[] }
type Quote = { months:number; days:number; length:number; partial:number; paid:number; before:number; remaining:number; through:string }
type Props = {
  csrf:string; revision:number; openMenu:()=>void; refresh:()=>void
  notify:(text:string)=>void; openBill:(id:number)=>void
}
const rub = (minor:number) => money(minor,'RUB')

function Enrollment({data,csrf,done,cancel}:{data:Data;csrf:string;done:()=>void;cancel:()=>void}) {
  const [user,select] = useState<User>()
  const [service,setService] = useState<Service>('chatgpt')
  const [start,setStart] = useState('')
  const [rate,setRate] = useState('')
  const [payments,setPayments] = useState<{day:string;sum:string}[]>([])
  const [requestId] = useState(()=>crypto.randomUUID())
  const [quote,setQuote] = useState<Quote>()
  const [busy,setBusy] = useState(false)
  const [error,setError] = useState('')
  const monthly = parsePrice(rate)
  const ready = !!user && !!monthly && start && start<=data.first_due &&
    payments.every(p=>p.day && p.day<=data.today && parsePrice(p.sum))
  async function submit() {
    if (!ready || busy) return
    const input = {
      request_id:requestId, customer:user!.id, service, start_on:start, first_due:data.first_due,
      monthly_minor:monthly, payments:payments.map(p=>({day:p.day,amount:parsePrice(p.sum)})),
    }
    setBusy(true)
    setError('')
    try {
      if (!quote) setQuote(await save<Quote>('cycles/preview',input,csrf))
      else {
        await save('cycles/confirm',input,csrf)
        done()
      }
    } catch (e) { setError(describe(e)) }
    finally { setBusy(false) }
  }
  return <section className="cycle-card">
    <div className="cycle-line"><h2>{quote ? 'Проверьте расчёт' : 'Подключить клиента'}</h2>
      <button className="icon" aria-label="Закрыть" disabled={busy} onClick={cancel}><X size={18}/></button>
    </div>
    {!user ? <UserPicker select={select}/> : <>
      <div className="cycle-line"><Profile user={user}/>
        {!quote && <button className="link" disabled={busy} onClick={cancel}>Отмена</button>}
      </div>
      {quote ? <>
        <p>{services[service]} · с {formatDate(start)} до {formatDate(data.first_due)}</p>
        <div className="cycle-line"><span>Полных месяцев · {quote.months}</span><b>{rub(quote.months * monthly!)}</b></div>
        {!!quote.days && <div className="cycle-line"><span>Ещё {quote.days} дн. из {quote.length}</span><b>{rub(quote.partial)}</b></div>}
        {payments.map((p,i)=><div key={i} className="cycle-line"><span>Получено {formatDate(p.day)}</span><b>−{rub(parsePrice(p.sum)!)}</b></div>)}
        <div className="cycle-line"><span>{quote.before < 0 ? 'Аванс' : 'Долг за прошлый период'}</span><b>{rub(Math.abs(quote.before))}</b></div>
        <div className="cycle-line"><span>С {formatDate(data.first_due)} до {formatDate(quote.through)}</span><b>+{rub(monthly!)}</b></div>
        <div className="cycle-line cycle-total">К оплате {formatDate(data.first_due)}<strong>{rub(quote.remaining)}</strong></div>
        <p>Клиент получит расчёт в Telegram. Затем каждый месяц будет выставляться счёт на {rub(monthly!)}. Автоматического списания нет.</p>
        <button className="link" disabled={busy} onClick={()=>{setQuote(undefined);setError('')}}>Исправить данные</button>
      </> : <>
        <div className="cycle-grid">
          <label>Сервис<select disabled={busy} value={service} onChange={e=>setService(e.target.value as Service)}>
            {serviceKeys.map(s=><option key={s} value={s}>{services[s]}</option>)}
          </select></label>
          <label>Начало доступа<input type="date" disabled={busy} value={start} min="1900-01-01" max={data.first_due} onChange={e=>setStart(e.target.value)}/></label>
          <label>Цена за месяц, ₽<input inputMode="decimal" disabled={busy} placeholder="1000" value={rate} onChange={e=>setRate(e.target.value)}/></label>
        </div>
        <h3>Уже оплачено</h3>
        <p>Внесите все платежи за этот период, включая первый. Они попадут в финансовую историю на фактические даты.</p>
        {payments.map((p,i)=><div className="cycle-fields" key={i}>
          <input type="date" disabled={busy} aria-label="Дата поступления" max={data.today} value={p.day}
            onChange={e=>setPayments(payments.map((r,j)=>i===j?{...r,day:e.target.value}:r))}/>
          <input inputMode="decimal" disabled={busy} aria-label="Получено в рублях" placeholder="Сумма, ₽" value={p.sum}
            onChange={e=>setPayments(payments.map((r,j)=>i===j?{...r,sum:e.target.value}:r))}/>
          <button className="icon" aria-label="Убрать платёж" disabled={busy} onClick={()=>setPayments(payments.filter((_,j)=>i!==j))}><X size={16}/></button>
        </div>)}
        <button className="link" disabled={busy || payments.length>=60}
          onClick={()=>setPayments([...payments,{day:payments.length ? '' : start<=data.today ? start : '',sum:''}])}><Plus size={16}/>Добавить платёж</button>
      </>}
      {error && <div role="alert">{error}</div>}
      <button className="primary" disabled={!ready || busy} onClick={submit}>{quote ? 'Подключить и отправить' : 'Рассчитать на '+formatDate(data.first_due)}</button>
    </>}
  </section>
}

export function Cycles({csrf,revision,openMenu,refresh,notify,openBill}:Props) {
  const {data,error} = useQuery<Data>('cycles',revision)
  const [adding,setAdding] = useState(false)
  const [busy,setBusy] = useState(false)
  const [failure,setFailure] = useState('')
  async function stop(s:Series) {
    if (busy || !window.confirm('Остановить следующие начисления для '+s.client+' · '+services[s.service]+'? Выставленные счета останутся.')) return
    setBusy(true)
    setFailure('')
    try {
      await save('cycles/'+s.id+'/stop',{},csrf)
      notify('Новые счета отключены')
      refresh()
    } catch(e) {setFailure(describe(e))}
    finally {setBusy(false)}
  }
  return <main className="workspace">
    <header>
      <button className="mobile-nav icon" aria-label="Меню" onClick={openMenu}><Menu/></button>
      <h1>Оплата 9-го</h1>
      <button className="icon refresh" aria-label="Обновить" disabled={adding || busy} onClick={refresh}><RefreshCw size={17}/></button>
      <button className="primary" disabled={!data || adding || busy} onClick={()=>setAdding(true)} aria-label="Подключить клиента"><Plus size={19}/><span>Подключить клиента</span></button>
    </header>
    {!data ? <Progress error={error}/> : <div className="cycles">
      {adding && <Enrollment data={data} csrf={csrf} cancel={()=>setAdding(false)}
        done={()=>{setAdding(false);refresh();notify('График создан. Расчёт в очереди Telegram')}}/>}
      {!!data.pending.length && <section className="cycle-card">
        <h2>Запросы рассрочки · {data.pending.length}</h2>
        {data.pending.map(p=><div key={p.id} className="cycle-line"><b dir="auto">{p.client}</b>
          <span>{services[p.service]} · {money(p.remaining_minor,p.currency)}</span>
          <button className="secondary" onClick={()=>openBill(p.id)}>Рассмотреть</button></div>)}
      </section>}
      <section className="cycle-card">
        <h2>Ежемесячные начисления · {data.items.length}</h2>
        <p>Ближайшая общая дата — {formatDate(data.first_due)}. Рассрочка действует только на выбранный счёт.</p>
        {failure && <div role="alert">{failure}</div>}
        {!data.items.length && <p>Подключите клиента, укажите цену, начало доступа и уже полученные суммы. Перед отправкой вы увидите расчёт.</p>}
        {data.items.map(s=><div key={s.id} className="cycle-line cycle-row">
          <div><b dir="auto">{s.client}</b><p>{services[s.service]} · {rub(s.monthly_minor)} в месяц</p></div>
          <button className="secondary" onClick={()=>openBill(s.bill_id)}>Счёт на {formatDate(s.cycle_on)}</button>
          <button className="link" disabled={busy} onClick={()=>stop(s)}>Остановить</button>
        </div>)}
      </section>
    </div>}
  </main>
}
