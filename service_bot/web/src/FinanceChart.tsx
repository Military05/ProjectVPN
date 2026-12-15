import { useState } from 'react'
import { ChartNoAxesColumn } from 'lucide-react'
import { money, type FinanceSummary } from './financeModel.ts'
import { formatDate, type Currency } from './model.ts'

const series = [
  ['payments','Поступления'], ['refunds','Возвраты'], ['expenses','Расходы'],
] as const
const axis = new Intl.NumberFormat('ru-RU', { notation:'compact', maximumFractionDigits:2 })
const month = new Intl.DateTimeFormat('ru-RU', { month:'short', year:'numeric', timeZone:'UTC' })
type Day = FinanceSummary['daily'][number]
type Point = Pick<Day, 'day' | 'payments' | 'refunds' | 'expenses'>

function groupMonths(days: Day[]) {
  const groups: Point[] = []
  for (const item of days) {
    const last = groups.at(-1)
    if (!last || item.day.slice(0,7) !== last.day.slice(0,7)) groups.push({ ...item })
    else for (const [key] of series) last[key] += item[key]
  }
  return groups
}

export function FinanceChart({ daily, currency }: { daily: Day[]; currency: Currency }) {
  const monthly = daily.length > 31
  const points = monthly ? groupMonths(daily) : daily
  const [selected, setSelected] = useState<string>()
  const max = Math.max(0, ...points.flatMap(p => series.map(([key]) => p[key])))
  const active = points.find(p => p.day === selected) ||
    [...points].reverse().find(p => p.payments || p.refunds || p.expenses)
  if (!active || !max) return <section className="register empty finance-chart">
    <ChartNoAxesColumn/>
    <h3>За этот период операций нет</h3>
    <p>График появится после записи платежа, возврата или расхода.</p>
  </section>
  const label = (day: string) => monthly ? month.format(new Date(day)) : formatDate(day)
  const ticks = Math.ceil(points.length / 5)
  return <section className="register finance-chart" aria-label="График движения денег">
    <div className="finance-chart-title">
      <h2>{monthly ? 'По месяцам' : 'По дням'}</h2>
      <b>{label(active.day)}</b>
    </div>
    <div className="finance-legend">
      {series.map(([key,title]) => <span key={key} className={key}>{title}<strong>{money(active[key], currency)}</strong></span>)}
    </div>
    <div className="finance-plot">
      <div className="finance-axis">{[max, Math.round(max/2), 0].map((n,i) =>
        <span key={i}>{i === 1 && n === max ? '' : axis.format(n / 100)}</span>)}</div>
      <div className="finance-bars" role="group" aria-label="Выберите дату">
        {points.map((point,index) => {
          const caption = label(point.day) + ' · ' + series.map(([key,title]) => title + ' ' + money(point[key],currency)).join(' · ')
          return <button key={point.day} type="button" aria-label={caption} title={caption}
            aria-pressed={point === active} onClick={() => setSelected(point.day)}
            onFocus={() => setSelected(point.day)} onPointerEnter={e => { if (e.pointerType === 'mouse') setSelected(point.day) }}>
            <svg width="100%" height="100%" viewBox="0 0 30 120" preserveAspectRatio="none" aria-hidden="true">
              {series.map(([key],i) => {
                const h = point[key] / max * 120
                return <rect key={key} x={i*9 + 2.5} width="7" y={120-h} height={h} rx="1.7" className={key}/>
              })}
            </svg>
            {index % ticks === 0 && <span>{monthly ? label(point.day).slice(0,3) : formatDate(point.day).slice(0,5)}</span>}
          </button>
        })}
      </div>
    </div>
  </section>
}
