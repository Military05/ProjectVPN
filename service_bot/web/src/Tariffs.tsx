import { useState } from 'react'
import { Archive, CalendarDays, Menu, Pencil, Plus, RefreshCw, Tags } from 'lucide-react'
import { useQuery } from './api.ts'
import { serviceKeys, services, type Page, type Service } from './model.ts'
import { formatPrice, matchesTariff, type Tariff, type TariffStatus } from './tariffModel.ts'
import { TariffEditor } from './TariffEditor.tsx'
import { Progress, ServiceName } from './ui.tsx'
import './tariffs.css'

type Props = {
  csrf: string
  revision: number
  openMenu: () => void
  refresh: () => void
  notify: (message: string) => void
}
const dates = new Intl.DateTimeFormat('ru-RU', {day:'numeric', month:'short', year:'numeric'})

function TariffCard({ item, open }: { item: Tariff; open: () => void }) {
  return <button type="button" className="register tariff-card" aria-label={'Открыть тариф ' + item.title + ' · ' + services[item.service]} onClick={open}>
    <span className="tariff-card-top">
      <ServiceName service={item.service}/>
      <span className={'badge ' + (item.active ? 'listed' : 'archived')}>{item.active ? 'В каталоге' : 'В архиве'}</span>
    </span>
    <strong dir="auto">{item.title}</strong>
    {item.description && <span className="tariff-description" dir="auto">{item.description}</span>}
    <span className="tariff-terms">
      <b>{formatPrice(item)}</b>
      <span><CalendarDays size={14}/>{item.duration_months} мес.</span>
    </span>
    <span className="tariff-meta">№{item.id} · Изменён {dates.format(new Date(item.changed_at))}<Pencil size={15}/></span>
  </button>
}

export function Tariffs({ csrf, revision, openMenu, refresh, notify }: Props) {
  const { data, error } = useQuery<Page<Tariff>>('tariffs', revision)
  const [service, setService] = useState<Service | ''>('')
  const [status, setStatus] = useState<TariffStatus>('all')
  const [editor, setEditor] = useState<{current?: Tariff}>()
  const items = data?.items.filter(item => matchesTariff(item, service, status))
  function close() {
    setEditor(undefined)
    refresh()
  }
  function saved(item: Tariff) {
    if (service && item.service !== service) setService(item.service)
    if (status !== 'all') setStatus(item.active ? 'active' : 'archived')
    const previous = editor?.current
    notify(!previous ? 'Тариф создан' : previous.active === item.active ? 'Изменения сохранены'
      : item.active ? 'Тариф возвращён в каталог' : 'Тариф в архиве')
    close()
  }
  return <main className="workspace tariffs">
    <header>
      <button className="mobile-nav icon" aria-label="Меню" onClick={openMenu}><Menu/></button>
      <h1>Тарифы</h1>
      <button className="icon refresh" title="Обновить" aria-label="Обновить" onClick={refresh}><RefreshCw size={17}/></button>
      <button className="primary" aria-label="Новый тариф" disabled={!data} onClick={() => setEditor({})}>
        <Plus size={19}/><span>Новый тариф</span>
      </button>
    </header>
    <p>Клиент выбирает тариф и оставляет заявку. Сотрудник подтверждает её вручную. Бот не списывает деньги.</p>
    <div className="tariff-filters">
      <div role="group" aria-label="Фильтр по сервису">
        <button aria-pressed={!service} onClick={() => setService('')}>Все сервисы</button>
        {serviceKeys.map(key => <button key={key} aria-pressed={service === key} onClick={() => setService(key)}>
          <ServiceName service={key}/>
        </button>)}
      </div>
      <select aria-label="Статус тарифа" value={status} onChange={event => setStatus(event.target.value as TariffStatus)}>
        <option value="all">Все тарифы</option>
        <option value="active">В каталоге</option>
        <option value="archived">В архиве</option>
      </select>
    </div>
    {!data || !items ? <Progress error={error} retry={refresh}/> :
      items.length ? <section className="tariff-grid" aria-label="Список тарифов">
        {items.map(item => <TariffCard key={item.id} item={item} open={() => setEditor({current:item})}/>)}
      </section> :
      <section className="register empty">
        {status === 'archived' ? <Archive/> : <Tags/>}
        <h3>{!data.total ? 'Тарифов пока нет' : status === 'archived' ? 'В архиве нет таких тарифов' : 'Подходящих тарифов нет'}</h3>
        {data.total
          ? <button className="secondary" onClick={() => {setService(''); setStatus('all')}}>Сбросить фильтры</button>
          : <button className="secondary" onClick={() => setEditor({})}><Plus size={16}/>Добавить тариф</button>}
      </section>}
    {editor && <TariffEditor current={editor.current} initialService={service} csrf={csrf} close={close} saved={saved}/>}
  </main>
}
