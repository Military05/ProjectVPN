import { useState } from 'react'
import { X } from 'lucide-react'
import { describe, save } from './api.ts'
import { money } from './financeModel.ts'
import { formatDate, type Bill } from './model.ts'
import { parsePrice, priceInput } from './tariffModel.ts'

type Props = {
  bill:Bill; today:string; csrf:string; saved:()=>void; disabled:boolean; setBusy:(v:boolean)=>void
}

export function Installments({bill,today,csrf,saved,disabled,setBusy}:Props) {
  const [lines,setLines] = useState([{day:bill.due_on && bill.due_on>today ? bill.due_on : today,sum:''},{day:'',sum:''}])
  const [error,setError] = useState('')
  const status = bill.installment!
  const format = (n:number) => money(n,bill.balance.currency!)
  if (status.decision === 'denied') return <p>Запрос на рассрочку отклонён.</p>
  if (status.decision === 'approved') return <section className="split-box">
    <h3>График рассрочки</h3>
    {status.parts?.map(p=><div key={p.part} className="cycle-line">
      <span>{formatDate(p.due_on)} · {format(p.amount_minor)}</span>
      <b>{p.remaining_minor ? 'Осталось '+format(p.remaining_minor) : 'Оплачено'}</b>
    </div>)}
  </section>
  if (bill.paid_on || !bill.balance.remaining_minor) return null
  const n = lines.filter(l=>!l.sum).length
  const rest = bill.balance.remaining_minor - lines.reduce((acc,l)=>acc+(parsePrice(l.sum)||0),0)
  let index = 0
  const parts = lines.map(l=>({day:l.day,amount:l.sum ? parsePrice(l.sum) || 0 :
    Math.floor(rest/n) + Number(index++ < rest%n)}))
  const valid = parts.every((p,i)=>p.amount>0 && p.day>=today && (!i || p.day>parts[i-1]!.day)) &&
    parts.reduce((s,p)=>s+p.amount,0)===bill.balance.remaining_minor
  async function send(deny:boolean) {
    if (disabled || (!deny && !valid)) return
    const question = deny ? 'Отказать в рассрочке и уведомить клиента?' :
      'Утвердить график и отправить клиенту?\n'+parts.map(p=>formatDate(p.day)+' · '+format(p.amount)).join('\n')
    if (!window.confirm(question)) return
    setBusy(true)
    try {
      await save('cycles/installments/'+bill.id,{version:bill.version,deny,parts:deny ? [] : parts},csrf)
      saved()
    } catch(e) {setError(describe(e))}
    finally {setBusy(false)}
  }
  return <section className="split-box">
    <h3>Запрос рассрочки · {format(bill.balance.remaining_minor)}</h3>
    <p>Укажите даты по возрастанию. Пустые суммы заполним поровну из остатка. Подсказка в поле показывает сумму к оплате.</p>
    {lines.map((l,i)=><div className="cycle-fields" key={i}>
      <input type="date" disabled={disabled} aria-label={'Дата части '+(i+1)} min={today} value={l.day}
        onChange={e=>setLines(lines.map((r,j)=>i===j?{...r,day:e.target.value}:r))}/>
      <input inputMode="decimal" aria-label={'Сумма части '+(i+1)} value={l.sum} disabled={disabled}
        placeholder={parts[i]!.amount>0 ? priceInput(parts[i]!.amount) : 'Сумма'}
        onChange={e=>setLines(lines.map((r,j)=>i===j?{...r,sum:e.target.value}:r))}/>
      <button className="icon" aria-label="Убрать часть" type="button" disabled={disabled || lines.length===2}
        onClick={()=>setLines(lines.filter((_,j)=>i!==j))}><X size={15}/></button>
    </div>)}
    <button className="link" type="button" disabled={disabled || lines.length>=12} onClick={()=>setLines([...lines,{day:'',sum:''}])}>+ Добавить часть</button>
    {(!n && !!rest || rest<0) && <p>{rest>0 ? 'Распределите ещё ' : 'Превышение на '}{format(Math.abs(rest))}</p>}
    {error && <div role="alert">{error}</div>}
    <div className="cycle-line">
      <button type="button" className="secondary" disabled={disabled} onClick={()=>send(true)}>Отказать</button>
      <button type="button" className="primary" disabled={disabled || !valid} onClick={()=>send(false)}>Утвердить и отправить</button>
    </div>
  </section>
}
