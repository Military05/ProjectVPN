import { useEffect, useRef, useState } from 'react'
import { ArrowUpRight, Bot, ChevronRight, Copy, Megaphone, Menu, MessagesSquare, Newspaper, Plus, RefreshCw, Smile } from 'lucide-react'
import { useQuery } from './api.ts'
import type { Page } from './model.ts'
import { Pagination, Progress } from './ui.tsx'
import { botLink, pending, postLink, reactionStatus, statusNames, usernameOf, type NewsSettings, type Post } from './newsModel.ts'
import { PostEditor } from './NewsEditors.tsx'
import './news.css'

type Props = {
  csrf: string
  openMenu: () => void
  revision: number
  refresh: () => void
  notify: (message: string) => void
}

type Panel = { settings: NewsSettings; post?: Post }
type Response = Page<Post> & { settings: NewsSettings }
const limit = 10
const times = new Intl.DateTimeFormat('ru-RU', { dateStyle: 'short', timeStyle: 'short' })

function BotLink({ username, notify }: { username: string | null; notify: Props['notify'] }) {
  const [manual, setManual] = useState(false)
  const url = botLink(username)
  async function copy() {
    if (!url) return
    try {
      await navigator.clipboard.writeText(url)
      setManual(false)
      notify('Ссылка на бота скопирована')
    } catch {
      setManual(true)
    }
  }
  return <div className="bot-link">
    <Bot size={19}/>
    <div>
      <h3>Покупки и поддержка</h3>
      {url ? <>
        <a href={url} target="_blank" rel="noopener noreferrer">{url}<ArrowUpRight size={14}/></a>
        <p role="status">{manual ? 'Скопируйте ссылку вручную.' : 'Ссылку можно добавить в описание канала.'}</p>
      </> : <p>Ссылка появится после подключения бота.</p>}
    </div>
    {url && <button className="secondary" type="button" aria-label="Скопировать ссылку на бота" onClick={copy}>
      <Copy size={15}/><span>Скопировать</span>
    </button>}
  </div>
}

function Connections({ settings: s, notify }: { settings: NewsSettings; notify: Props['notify'] }) {
  const bot = usernameOf(s.bot_username)
  return <section className="register connections" aria-label="Подключение Telegram">
    <div className="connections-grid">
      <div>
        <Megaphone/>
        <div><p>Канал</p><b>{s.channel_title || 'Не подключён'}</b>
          <small>{s.can_publish ? 'Публикация доступна' : s.connecting ? 'Проверяем подключение' : 'Публикация недоступна'}</small>
        </div>
      </div>
      <div>
        <MessagesSquare/>
        <div><p>Комментарии</p><b>{s.comments_enabled ? 'Включены' : s.can_publish ? 'Не подключены' : 'Статус неизвестен'}</b>
          <small>{s.discussion_title || (s.comments_enabled ? 'Обсуждения в Telegram' : s.can_publish ? 'Группа не привязана' : 'Проверьте доступ к каналу')}</small>
        </div>
      </div>
      <div>
        <Smile/>
        <div><p>Реакции</p><b>{reactionStatus(s.reactions_enabled)}</b>
          <small>Настраиваются в Telegram</small>
        </div>
      </div>
    </div>
    <BotLink username={bot} notify={notify}/>
    {(!s.can_publish || !s.comments_enabled || s.reactions_enabled !== true) && <details className="channel-setup">
      <summary>Как настроить канал в Telegram</summary>
      <ol>
        {!s.can_publish && <li>Назначьте {bot ? '@' + bot : 'бота'} администратором канала с правом публикации.
          {!s.connecting && <> Из папки проекта запустите <code>./local.sh channel</code> и следуйте подсказкам.</>}</li>}
        {!s.comments_enabled && <li>Для комментариев откройте «Управление каналом → Обсуждение → Создать группу».
          Создайте отдельную группу. Не привязывайте закрытую группу сотрудников. Бота в обсуждения добавлять не нужно.</li>}
        {s.reactions_enabled !== true && <li>Проверьте разрешённые реакции в разделе «Управление каналом → Реакции».</li>}
        <li>Бот проверяет настройки раз в минуту. После проверки обновите страницу.</li>
      </ol>
    </details>}
    {s.issue && <p className="setup-note">{s.issue}</p>}
  </section>
}

function PostRow({ post, open }: { post: Post; open: () => void }) {
  const link = postLink(post.link)
  return <article className="news-row">
    <button className="news-detail" onClick={open}>
      <span className="news-text">
        <b dir="auto">{post.title}</b><span dir="auto">{post.body}</span>
        <small>№{post.id} · {post.author} · {times.format(new Date(post.published_at || post.updated_at))}</small>
      </span>
      <span className={'post-state badge ' + post.state}>{statusNames[post.state]}</span>
      <ChevronRight size={17}/>
    </button>
    {link && <a className="icon" href={link} target="_blank" rel="noopener noreferrer"
      aria-label={'Открыть пост №' + post.id + ' в Telegram'}><ArrowUpRight size={17}/></a>}
  </article>
}

export function News({ csrf, openMenu, revision, refresh, notify }: Props) {
  const [page, setPage] = useState(1)
  const [panel, setPanel] = useState<Panel>()
  const { data, error } = useQuery<Response>('news?page=' + page + '&limit=' + limit, revision)
  const attempts = useRef(0)
  const waiting = data?.items.some(post => pending(post.state))
  useEffect(() => {
    if (waiting === false) attempts.current = 0
    if (!waiting || panel || attempts.current >= 6) return
    const id = setTimeout(() => {
      if (!document.hidden) {
        attempts.current++
        refresh()
      }
    }, 5000)
    return () => clearTimeout(id)
  }, [waiting, refresh, panel])

  function finish(message?: string) {
    setPanel(undefined)
    attempts.current = 0
    if (message) {
      notify(message)
      setPage(1)
    }
    refresh()
  }
  return <main className="workspace news">
    <header>
      <button className="mobile-nav icon" aria-label="Меню" onClick={openMenu}><Menu/></button>
      <h1>Новости</h1>
      <button className="icon refresh" title="Обновить" aria-label="Обновить" onClick={() => finish()}><RefreshCw size={17}/></button>
      <button className="primary" aria-label="Новая публикация" disabled={!data}
        onClick={() => data && setPanel({settings:data.settings})}>
        <Plus size={19}/><span>Новая публикация</span>
      </button>
    </header>
    {!data ? <Progress error={error} retry={refresh}/> : <>
      {data.settings.offline ? <section className="register connections">
        <h2>Учебная лента на Mac</h2>
        <p>Откройте «Новости Family» в меню покупателя, чтобы прочитать последнюю публикацию. Рассылка в Telegram отключена.</p>
      </section> : <Connections settings={data.settings} notify={notify}/>}
      <section className="register posts">
        <div className="toolbar">
          <h2>Публикации <small>{data.total}</small></h2>
          {waiting && <p role="status">{attempts.current < 6 ? 'Проверяем отправку…' : 'Обновите список для проверки отправки'}</p>}
        </div>
        {data.items.length ? <>
          {data.items.map(post => <PostRow key={post.id} post={post}
            open={() => setPanel({settings:data.settings,post})}/>)}
          <Pagination total={data.total} page={page} limit={limit} setPage={setPage}/>
        </> : <div className="empty">
          <Newspaper/>
          <h3>Публикаций пока нет</h3>
          <p>Подготовьте первую новость. Черновики видны только в панели.</p>
          <button className="secondary" onClick={() => setPanel({settings:data.settings})}>Создать черновик</button>
        </div>}
      </section>
    </>}
    {panel && <PostEditor settings={panel.settings} post={panel.post} csrf={csrf} finish={finish}/>}
  </main>
}
