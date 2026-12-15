import { useEffect, useRef, useState, type FormEvent } from 'react'
import { Check, X } from 'lucide-react'
import { ApiError, describe, save } from './api.ts'
import { serviceKeys, services, type Currency, type Service } from './model.ts'
import { formatPrice, parseDuration, parsePrice, priceInput, textLength, validDescription, validTitle, type Tariff } from './tariffModel.ts'

type Props = {
  current?: Tariff
  initialService: Service | ''
  csrf: string
  saved: (item: Tariff) => void
  close: () => void
}

export function TariffEditor({ current, initialService, csrf, saved, close }: Props) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [service, setService] = useState<Service | ''>(current?.service ?? initialService)
  const [title, setTitle] = useState(current?.title ?? '')
  const [description, setDescription] = useState(current?.description ?? '')
  const [duration, setDuration] = useState(String(current?.duration_months ?? 1))
  const [price, setPrice] = useState(priceInput(current?.price_minor ?? null))
  const [currency, setCurrency] = useState<Currency>(current?.currency ?? 'RUB')
  const [active, setActive] = useState(current?.active ?? true)
  const [requestId] = useState(() => crypto.randomUUID())
  const [busy, setBusy] = useState(false)
  const [conflict, setConflict] = useState(false)
  const [error, setError] = useState('')

  const months = parseDuration(duration)
  const minor = parsePrice(price)
  const titleValid = validTitle(title)
  const descriptionValid = validDescription(description)
  const dirty = service !== (current?.service ?? initialService) || title.trim() !== (current?.title ?? '') ||
    description.trim() !== (current?.description ?? '') || months !== (current?.duration_months ?? 1) ||
    minor !== (current?.price_minor ?? null) || currency !== (current?.currency ?? 'RUB') || active !== (current?.active ?? true)
  const valid = titleValid && descriptionValid && months !== undefined && minor !== undefined && !!service

  useEffect(() => {
    const modal = dialog.current!
    modal.showModal()
    return () => modal.close()
  }, [])
  useEffect(() => {
    if (!dirty) return
    const warn = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = true }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [dirty])

  function dismiss() {
    if (busy || (dirty && !window.confirm('Закрыть без сохранения изменений?'))) return
    close()
  }
  async function submit(event: FormEvent) {
    event.preventDefault()
    if (!dirty || !valid || busy || conflict) return
    const data = {
      title:title.trim(), description:description.trim(), duration_months:months,
      price_minor:minor, currency, active,
    }
    setBusy(true)
    setError('')
    try {
      const result = current
        ? await save<Tariff>('tariffs/' + current.id, {...data, version:current.version}, csrf, 'PUT')
        : await save<Tariff>('tariffs', {...data, service, request_id:requestId}, csrf)
      saved(result)
    } catch (e) {
      setError(describe(e))
      setConflict(e instanceof ApiError && e.status === 409)
    } finally { setBusy(false) }
  }
  return <dialog className="tariff-editor" ref={dialog} aria-labelledby="tariff-heading"
    onCancel={event => {event.preventDefault(); dismiss()}}>
    <form className="drawer" onSubmit={submit}>
      <header>
        <h2 id="tariff-heading">{current ? 'Тариф №' + current.id : 'Новый тариф'}</h2>
        <button type="button" className="icon" aria-label="Закрыть" disabled={busy} onClick={dismiss}><X size={20}/></button>
      </header>
      <div className="drawer-scroll">
        <fieldset disabled={busy || conflict}>
          <div className="tariff-fields">
            <label>Сервис
              <select name="service" value={service} required disabled={!!current}
                onChange={event => setService(event.target.value as Service)}>
                <option value="" disabled>Выберите сервис</option>
                {serviceKeys.map(key => <option value={key} key={key}>{services[key]}</option>)}
              </select>
            </label>
            <label>Срок, мес.
              <input name="duration_months" inputMode="numeric" required value={duration} aria-invalid={!months}
                onChange={event => setDuration(event.target.value)}/>
            </label>
          </div>
          {!months && <p className="field-error" role="alert">Укажите целое число месяцев от 1 до 120.</p>}
          <label>
            <span>Название<small>{textLength(title)} / 48</small></span>
            <input name="title" aria-label="Название" value={title} required aria-invalid={!!title && !titleValid}
              onChange={event => setTitle(event.target.value)}/>
          </label>
          {!!title && !titleValid && <p className="field-error" role="alert">Введите название в одну строку, от 1 до 48 символов.</p>}
          <label>
            <span>Описание<small>{textLength(description)} / 360</small></span>
            <textarea name="description" aria-label="Описание" value={description} aria-invalid={!descriptionValid}
              placeholder="Что входит в тариф" rows={4} onChange={event => setDescription(event.target.value)}/>
          </label>
          {!descriptionValid && <p className="field-error" role="alert">{textLength(description) > 360
            ? 'Сократите описание до 360 символов.' : 'Уберите управляющие символы из описания.'}</p>}
          <div className="tariff-fields">
            <label>Цена за весь срок
              <input name="price" aria-label="Цена" inputMode="decimal" value={price} placeholder="Цена по запросу"
                aria-invalid={minor === undefined} onChange={event => setPrice(event.target.value)}/>
            </label>
            <label>Валюта
              <select name="currency" value={currency} onChange={event => setCurrency(event.target.value as Currency)}>
                <option value="RUB">RUB · ₽</option>
                <option value="EUR">EUR · €</option>
                <option value="USD">USD · $</option>
              </select>
            </label>
          </div>
          {minor === undefined
            ? <p className="field-error" role="alert">Введите сумму от 0,01 до 99 999 999,99 без пробелов или оставьте поле пустым.</p>
            : <p className="price-hint">{minor === null ? 'Пустое поле означает «Цена по запросу».' : 'В каталоге ' + formatPrice({price_minor:minor, currency})}</p>}
          <label className="tariff-visibility">
            <input name="active" type="checkbox" checked={active} aria-label="Показывать в боте"
              onChange={event => setActive(event.target.checked)}/>
            <span>Показывать в боте<small>{active
              ? 'Снимите отметку, чтобы убрать тариф в архив.'
              : 'После сохранения тариф будет в архиве. Поставьте отметку, чтобы вернуть его в каталог.'}</small></span>
          </label>
        </fieldset>
        <p>Клиент оставляет заявку в боте. Сотрудник обрабатывает её вручную. Бот не списывает деньги.</p>
        {current && <p className="tariff-history">В оформленных заказах сохранятся исходные условия.</p>}
      </div>
      <footer>
        {error && <div role="alert">{error}{conflict && ' Перед обновлением скопируйте нужные изменения.'}</div>}
        <div>
          <button type="button" className="secondary" disabled={busy} onClick={dismiss}>Отмена</button>
          {conflict ? <button type="button" className="primary" onClick={dismiss}>Обновить список</button> :
            <button type="submit" className="primary" disabled={!valid || !dirty || busy}>
              <Check size={17}/>{busy ? 'Сохранение…' : current ? 'Сохранить' : 'Создать'}
            </button>}
        </div>
      </footer>
    </form>
  </dialog>
}
