import { useEffect, useRef, useState, type ReactNode } from 'react'
import { ArrowUpRight, Check, ChevronRight, Eye, MessageCircle, Save, Send, SmilePlus, X } from 'lucide-react'
import { ApiError, describe, save } from './api.ts'
import { canEdit, charCount, postLink, statusNames, validText, type NewsSettings, type Post } from './newsModel.ts'

type Props = {
  settings: NewsSettings
  csrf: string
  finish: (message?: string) => void
}

function Editor({ title, children, actions, busy, dirty, finish, error, conflict }: {
  title: string; children: ReactNode; actions: ReactNode; busy: boolean; dirty: boolean
  finish: Props['finish']; error: string; conflict: boolean
}) {
  const ref = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const dialog = ref.current!
    dialog.showModal()
    return () => dialog.close()
  }, [])
  useEffect(() => {
    if (!dirty) return
    const warn = (e: BeforeUnloadEvent) => { e.preventDefault(); e.returnValue = true }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [dirty])
  function close() {
    if (busy || (dirty && !window.confirm('Закрыть без сохранения изменений?'))) return
    finish()
  }
  return <dialog className="news-dialog" ref={ref} aria-labelledby="news-title"
    onCancel={e => {e.preventDefault(); close()}}>
    <div className="drawer">
      <header>
        <h2 id="news-title">{title}</h2>
        <button type="button" className="icon" aria-label="Закрыть" onClick={close} disabled={busy}><X size={20}/></button>
      </header>
      <div className="drawer-scroll">{children}</div>
      <footer>
        {error && <div role="alert">{error}
          {conflict && ' Скопируйте нужный текст перед обновлением списка.'}</div>}
        <div>
          {conflict ? <button className="primary" onClick={close}>Обновить список</button> : actions}
        </div>
      </footer>
    </div>
  </dialog>
}

function TextField({ label, value, set, max, single = false }: {
  label: string; value: string; set: (s: string) => void; max: number; single?: boolean
}) {
  const count = charCount(value.trim())
  const props = { value, 'aria-invalid': count > max, 'aria-label': label }
  return <label>
    <span>{label}<small className={count > max ? 'late' : ''}>{count} / {max}</small></span>
    {single ? <input {...props} onChange={e => set(e.target.value)}/>
      : <textarea {...props} rows={8} onChange={e => set(e.target.value)}/>}
  </label>
}

function PostPreview({ title, body, settings }: { title: string; body: string; settings: NewsSettings }) {
  return <section className="post-preview" aria-label="Предпросмотр публикации">
    <h3><Eye size={16}/>Предпросмотр в Telegram</h3>
    <div className="post-bubble">
      <strong dir="auto">{settings.channel_title || 'Канал'}</strong>
      {!title && !body ? <p>Здесь появится текст новости</p> : <div dir="auto" className="post-content">
        <b>{title}</b>{title && body && '\n\n'}{body}
      </div>}
      {settings.reactions_enabled === true && <span className="preview-reactions" role="img"
        aria-label="Реакции разрешены" title="Реакции разрешены в Telegram"><SmilePlus size={17}/></span>}
      {settings.comments_enabled && <div className="preview-comments">
        <MessageCircle size={17}/>Прокомментировать<ChevronRight size={17}/>
      </div>}
    </div>
  </section>
}

function useOperation() {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [conflict, setConflict] = useState(false)
  async function run(action: () => Promise<void>) {
    if (busy || conflict) return
    setBusy(true)
    setError('')
    try { await action() }
    catch (e) {
      setError(describe(e))
      setConflict(e instanceof ApiError && e.status === 409)
    } finally { setBusy(false) }
  }
  return {busy, error, conflict, run}
}

export function PostEditor({ post, settings, csrf, finish }: Props & { post?: Post }) {
  const [current, setCurrent] = useState(post)
  const [title, setTitle] = useState(post?.title ?? '')
  const [body, setBody] = useState(post?.body ?? '')
  const [requestId] = useState(() => crypto.randomUUID())
  const [confirming, setConfirming] = useState(false)
  const [approved, setApproved] = useState(false)
  const {run, ...op} = useOperation()
  const draft = {title:title.trim(),body:body.trim()}
  const editable = !current || canEdit(current.state)
  const dirty = draft.title !== (current?.title ?? '') || draft.body !== (current?.body ?? '')
  const valid = validText(title, 120) && validText(body, 3600)
  const publishable = current && editable && valid && !dirty && settings.can_publish
  const link = postLink(current?.link ?? null)
  function saveDraft() {
    if (!editable || !dirty || !valid) return
    void run(async () => {
      const updated = current
        ? await save<Post>('news/' + current.id, {...draft,version:current.version}, csrf, 'PUT')
        : await save<Post>('news', {...draft,request_id:requestId}, csrf)
      setCurrent(updated)
      setTitle(updated.title)
      setBody(updated.body)
    })
  }
  function publish() {
    if (!current || !publishable || !approved || !confirming) return
    void run(async () => {
      const result = await save<Post>('news/' + current.id + '/publish',
        {version:current.version,settings_version:settings.version}, csrf)
      finish(statusNames[result.state])
    })
  }
  let actions: ReactNode
  if (!editable) {
    actions = <>
      {link && <a className="link" href={link} target="_blank" rel="noopener noreferrer">Открыть в Telegram <ArrowUpRight size={15}/></a>}
      <button className="secondary" onClick={() => finish()}>К списку</button>
    </>
  } else if (confirming) {
    actions = <>
      <button className="secondary" disabled={op.busy} onClick={() => setConfirming(false)}>Назад</button>
      <button className="primary" disabled={!approved || op.busy} onClick={publish}><Send size={16}/>Подтвердить отправку</button>
    </>
  } else {
    actions = <>
      <button className="secondary" disabled={!dirty || !valid || op.busy} onClick={saveDraft}>
        <Save size={16}/>Сохранить черновик</button>
      <button className="primary" disabled={!publishable || op.busy} onClick={() => {setConfirming(true); setApproved(false)}}>
        <Send size={16}/>Опубликовать</button>
    </>
  }
  return <Editor title={confirming ? 'Подтверждение публикации' : current ? 'Публикация №' + current.id : 'Новая публикация'}
    dirty={dirty} finish={finish} actions={actions} {...op}>
    <div className="post-columns">
      <div className="post-copy">
        {current && <span className={'post-state badge ' + current.state}>{statusNames[current.state]}</span>}
        {current?.error && <p role="alert">{current.error}</p>}
        {current?.state === 'uncertain' && <p className="notice">Ответ Telegram не получен. Проверьте канал вручную, чтобы избежать дубля.</p>}
        {confirming ? <>
          <h3>Отправить новость в канал «{settings.channel_title}»?</h3>
          <p>{settings.offline ? 'Новость увидят только четыре учебных покупателя на этом Mac.' :
            'Проверьте заголовок и текст. После отправки пост станет доступен подписчикам.'}</p>
          <label className="approve"><input type="checkbox" checked={approved} onChange={e => setApproved(e.target.checked)}/>
            Подтверждаю публикацию в канале</label>
        </> : editable ? <>
          <fieldset disabled={op.busy || op.conflict}>
            <TextField single label="Заголовок" value={title} set={setTitle} max={120}/>
            <TextField label="Текст новости" value={body} set={setBody} max={3600}/>
          </fieldset>
          {!dirty && current?.state === 'draft' && <p className="saved-draft" role="status"><Check size={16}/>Черновик сохранён</p>}
          {dirty && settings.can_publish && <p>Перед публикацией сохраните черновик.</p>}
          {!settings.can_publish && <p className="notice">Черновик можно сохранить. Для публикации проверьте подключение канала и права бота.</p>}
        </> : <>
          <h3>{settings.channel_title || 'Канал'}</h3>
          <p>Автор · {current?.author}</p>
          {current && <p>{new Date(current.published_at || current.updated_at).toLocaleString('ru-RU')}</p>}
        </>}
      </div>
      <PostPreview settings={settings} {...draft}/>
    </div>
  </Editor>
}
