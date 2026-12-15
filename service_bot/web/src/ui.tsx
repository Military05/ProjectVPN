import { ChevronLeft, ChevronRight, CircleAlert, LoaderCircle, Search, ShieldCheck, Sparkles, Sun, X } from 'lucide-react'
import { services, nameOf, type Service, type User } from './model.ts'

export function Brand() {
  return <div className="brand">
    <svg aria-hidden="true" width="36" height="36" viewBox="0 0 36 36">
      <path d="M5 11 Q5 3 13 3 H33 L27 11 H5Z" fill="#bcb3ff"/>
      <path d="M5 11 H27 Q32 11 32 18 H10 Q5 18 5 11Z" fill="#8774ff"/>
      <path d="M32 18 Q32 25 27 25 H5 Q5 18 10 18Z" fill="#6554fa"/>
      <path d="M32 25 Q32 33 24 33 H3 L9 25 H32Z" fill="#bab1ff"/>
    </svg>
    Service Bot
  </div>
}

export function Profile({ user }: { user: User }) {
  const name = nameOf(user)
  const initials = [user.first_name, user.last_name].map(s => Array.from(s || '')[0]).join('').toUpperCase()
  return <div className="profile">
    <span aria-hidden="true" className={'avatar a' + user.id % 5}>{initials}</span>
    <div><b dir="auto" title={name}>{name}</b>
      <span>{user.username ? '@' + user.username : 'ID ' + user.id}</span></div>
  </div>
}

export function ServiceName({ service }: { service: Service }) {
  const Icon = { vpn: ShieldCheck, claude: Sun, chatgpt: Sparkles }[service]
  return <span className="service"><Icon className={service} size={17} />{services[service]}</span>
}

export function Progress({ error, retry }: { error?: string; retry?: () => void }) {
  return <div className="progress" role="status">{error ?
    <><CircleAlert size={20} />{error}{retry && <button className="secondary" onClick={retry}>Повторить</button>}</>
    : <><LoaderCircle className="spin" size={20} />Загрузка…</>}</div>
}

export function SearchBox({ value, onChange, autoFocus = false }: {
  value: string; onChange: (q: string) => void; autoFocus?: boolean
}) {
  return <label className="search"><Search size={17} />
    <input type="text" aria-label="Поиск пользователей" placeholder="Имя, @username или ID"
      autoFocus={autoFocus} value={value} onChange={e => onChange(e.target.value)}
      autoComplete="off" spellCheck={false} maxLength={80}/>
    {value && <button type="button" className="icon" aria-label="Очистить поиск" onClick={() => onChange('')}><X size={15}/></button>}
  </label>
}

export function Pagination({ total, page, setPage, limit }: {
  total: number; page: number; setPage: (p: number) => void; limit: number
}) {
  const pages = Math.ceil(total / limit)
  return <footer className="pages">
    <span>{(page - 1) * limit + 1}–{Math.min(page * limit, total)} из {total}</span>
    <div>
      <button type="button" className="icon" aria-label="Предыдущая страница" disabled={page <= 1} onClick={() => setPage(page - 1)}><ChevronLeft size={17}/></button>
      {page} / {pages}
      <button type="button" className="icon" aria-label="Следующая страница" disabled={page >= pages} onClick={() => setPage(page + 1)}><ChevronRight size={17}/></button>
    </div>
  </footer>
}
