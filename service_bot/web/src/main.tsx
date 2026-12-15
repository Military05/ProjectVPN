import { useEffect, useState, type FormEvent } from 'react'
import { createRoot } from 'react-dom/client'
import { ArrowRight, Eye, EyeOff, LockKeyhole } from 'lucide-react'
import { ApiError, describe, get, save } from './api.ts'
import type { Session } from './model.ts'
import { Brand, Progress } from './ui.tsx'
import { Dashboard } from './Dashboard.tsx'
import '@fontsource-variable/manrope'
import './styles.css'

function Login({ onLogin, expired }: { onLogin: (s: Session) => void; expired: boolean }) {
  const [message, setMessage] = useState(expired ? 'Сессия завершена. Войдите снова.' : '')
  const [busy, setBusy] = useState(false)
  const [show, setShow] = useState(false)
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy) return
    const form = new FormData(event.currentTarget)
    setBusy(true)
    setMessage('')
    try {
      onLogin(await save<Session>('login', { username: String(form.get('username')).trim(), password: form.get('password') }))
    } catch (e) {
      setMessage(describe(e))
    } finally { setBusy(false) }
  }
  return <main className="login">
    <section>
      <Brand />
      <form onSubmit={submit}>
        <div className="key"><LockKeyhole size={22} /></div>
        <h1>Вход в панель</h1>
        <p>{window.location.hash === '#soter' ? 'Войдите в Family, чтобы открыть Soter' : 'Платежи, клиенты и новости'}</p>
        <label>Логин<input autoFocus autoComplete="username" name="username" required maxLength={100} spellCheck={false}/></label>
        <label>Пароль
          <span className="password">
            <input autoComplete="current-password" name="password" type={show ? 'text' : 'password'} required maxLength={512}/>
            <button type="button" className="icon" aria-label={show ? 'Скрыть пароль' : 'Показать пароль'} onClick={() => setShow(!show)}>
              {show ? <EyeOff size={17}/> : <Eye size={17}/>}
            </button>
          </span>
        </label>
        {message && <div role="alert">{message}</div>}
        <button className="primary" disabled={busy}>{busy ? 'Вход…' : 'Войти'} <ArrowRight size={17}/></button>
      </form>
    </section>
  </main>
}

function App() {
  const [session, setSession] = useState<Session | null>()
  const [error, setError] = useState('')
  const [expired, setExpired] = useState(false)
  useEffect(() => {
    get<Session>('session').then(setSession).catch(e => {
      if (e instanceof ApiError && e.status === 401) setSession(null)
      else setError(describe(e))
    })
    const expire = () => { setSession(null); setExpired(true) }
    const resume = (e: PageTransitionEvent) => { if (e.persisted) window.location.reload() }
    window.addEventListener('session-expired', expire)
    window.addEventListener('pageshow', resume)
    return () => {
      window.removeEventListener('session-expired', expire)
      window.removeEventListener('pageshow', resume)
    }
  }, [])
  useEffect(() => {
    if (!session) return
    if (session.vpn && window.location.hash === '#soter') {
      window.location.replace('/admin-ui/')
      return
    }
    const timeout = 30 * 60 * 1000
    let deadline = Date.now() + timeout
    let timer: number
    function check() {
      const remaining = deadline - Date.now()
      if (remaining > 0) {
        window.clearTimeout(timer)
        timer = window.setTimeout(check, remaining)
        return
      }
      setSession(null)
      setExpired(true)
      save('logout', {}, session!.csrf).catch(() => undefined)
    }
    function activity() {
      if (Date.now() >= deadline) check()
      else deadline = Date.now() + timeout
    }
    check()
    window.addEventListener('keydown', activity)
    window.addEventListener('pointerdown', activity)
    window.addEventListener('wheel', activity, { passive: true })
    document.addEventListener('visibilitychange', check)
    return () => {
      window.clearTimeout(timer)
      window.removeEventListener('keydown', activity)
      window.removeEventListener('pointerdown', activity)
      window.removeEventListener('wheel', activity)
      document.removeEventListener('visibilitychange', check)
    }
  }, [session])
  if (session === undefined) return <Progress error={error} retry={() => window.location.reload()}/>
  if (!session) return <Login onLogin={setSession} expired={expired}/>
  if (session.vpn && window.location.hash === '#soter') return <Progress/>
  return <Dashboard session={session} onLogout={() => {setSession(null); setExpired(false)}}/>
}

createRoot(document.getElementById('root')!).render(<App/>)
