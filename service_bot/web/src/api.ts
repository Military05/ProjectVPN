import { useEffect, useState } from 'react'

export class ApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch('/api/' + path, {
    ...init,
    mode: 'same-origin',
    referrerPolicy: 'same-origin',
    credentials: 'same-origin',
    cache: 'no-store',
    redirect: 'error',
  })
  if (!response.ok) {
    if (response.status === 401 && path !== 'login' && path !== 'session') {
      window.dispatchEvent(new Event('session-expired'))
    }
    const error = await response.json().catch(() => null)
    const detail = typeof error?.detail === 'string'
      ? error.detail : 'Ошибка запроса. Проверьте данные и повторите попытку.'
    throw new ApiError(response.status, detail)
  }
  if (response.status === 204) return undefined as T
  return response.json()
}

export const get = <T>(path: string, signal?: AbortSignal) => request<T>(path, { signal })

export function save<T>(path: string, data: object, csrf?: string, method: 'PUT' | 'POST' = 'POST') {
  return request<T>(path, {
    method,
    headers: {
      'Content-Type': 'application/json',
      ...(csrf ? { 'X-CSRF-Token': csrf } : {}),
    },
    body: JSON.stringify(data),
  })
}

export const describe = (error: unknown) =>
  error instanceof ApiError ? error.message : 'Нет связи с сервером. Проверьте подключение и повторите попытку.'

// Never show stale results for another customer, filter or page.
export function useQuery<T>(path: string | null, revision = 0) {
  const [result, set] = useState<{ path: string; revision: number; data?: T; error?: string }>()
  useEffect(() => {
    if (!path) return
    const controller = new AbortController()
    get<T>(path, controller.signal).then(data => {
      if (!controller.signal.aborted) set({ path, revision, data })
    }).catch(error => {
      if (!controller.signal.aborted) set({ path, revision, error: describe(error) })
    })
    return () => controller.abort()
  }, [path, revision])
  if (result?.path === path && result?.revision === revision) return result
  return { data: undefined, error: undefined }
}

export function useSearch(text: string) {
  const [query, set] = useState('')
  useEffect(() => {
    const timeout = setTimeout(() => set(text.trim()), 280)
    return () => clearTimeout(timeout)
  }, [text])
  return query
}
