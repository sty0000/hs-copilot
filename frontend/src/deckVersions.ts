export type SavedDeck = { id: number; name: string; code: string }
type Library = { nextId: number; versions: SavedDeck[] }

export const LIBRARY_KEY = 'hs-copilot.deck-versions.v1'
const capacity = 60
const localEdits = new EventTarget()
class LibraryError extends Error {}

export function isDeckCode(value: unknown): value is string {
  return typeof value === 'string' && value.length <= 1024 && /^AA[A-Za-z0-9+/]+={0,2}$/.test(value)
}

function validName(name: string) {
  return typeof name === 'string' && !/[\p{Cc}\p{Bidi_Control}\u2028\u2029]/u.test(name) &&
    name.trim().length > 0 && name.trim().length <= 24
}

function validLibrary(data: Library) {
  if (!data || Object.keys(data).length !== 2 || !Number.isSafeInteger(data.nextId) || data.nextId < 1 ||
    !Array.isArray(data.versions) || data.versions.length > capacity) return false
  let lastId = data.nextId
  const seen = new Set<string>()
  for (const item of data.versions) {
    if (!item || Object.keys(item).length !== 3 || !Number.isSafeInteger(item.id) || item.id < 1 ||
      item.id >= lastId || !validName(item.name) || item.name !== item.name.trim() ||
      !isDeckCode(item.code) || seen.has(item.code)) return false
    lastId = item.id
    seen.add(item.code)
  }
  return true
}

function load(): Library {
  let raw
  try {
    raw = localStorage.getItem(LIBRARY_KEY)
  } catch {
    throw new LibraryError('无法读取本地套牌，请检查存储权限。')
  }
  if (raw === null) return { nextId: 1, versions: [] }
  if (raw.length <= 100000) {
    try {
      const data = JSON.parse(raw)
      if (validLibrary(data)) return data
    } catch { /* Leave unreadable records intact. */ }
  }
  throw new LibraryError('本地套牌记录异常，已停止写入。')
}

export function readVersions(): SavedDeck[] {
  return load().versions
}

export function watchVersions(receive: (versions: SavedDeck[] | null) => void) {
  function refresh() {
    let versions
    try { versions = readVersions() } catch { versions = null }
    receive(versions)
  }
  function changed(event: StorageEvent) {
    if (event.key === null || event.key === LIBRARY_KEY) refresh()
  }
  // The writing window does not receive its own storage event.
  localEdits.addEventListener('change', refresh)
  window.addEventListener('storage', changed)
  refresh()
  return () => {
    localEdits.removeEventListener('change', refresh)
    window.removeEventListener('storage', changed)
  }
}

async function update(change: (library: Library) => void): Promise<SavedDeck[]> {
  try {
    return await navigator.locks.request(LIBRARY_KEY, { signal: AbortSignal.timeout(3000) }, () => {
      const library = load()
      change(library)
      try {
        localStorage.setItem(LIBRARY_KEY, JSON.stringify(library))
      } catch {
        throw new LibraryError('写入失败，请检查本地存储权限和剩余空间。')
      }
      localEdits.dispatchEvent(new Event('change'))
      return library.versions
    })
  } catch (error) {
    if (error instanceof LibraryError) throw error
    throw new LibraryError('当前环境无法锁定本地套牌，已停止写入。')
  }
}

export function saveVersion(name: string, code: string) {
  return update(library => {
    if (!validName(name)) throw new LibraryError('请输入 1 至 24 个字符的套牌名称，不能包含控制字符。')
    if (!isDeckCode(code)) throw new LibraryError('请先校验一个套牌码。')
    if (library.versions.some(item => item.code === code)) throw new LibraryError('该套牌码已保存。')
    if (library.versions.length >= capacity) throw new LibraryError('已保存 60 个版本，请先移除不再使用的版本。')
    if (library.nextId === Number.MAX_SAFE_INTEGER) throw new LibraryError('套牌版本编号已用尽。')
    library.versions.unshift({ id: library.nextId++, name: name.trim(), code })
  })
}

export function removeVersion({ id, name, code }: SavedDeck) {
  return update(({ versions }) => {
    const index = versions.findIndex(item => item.id === id && item.name === name && item.code === code)
    if (index === -1) throw new LibraryError('版本已变更，请刷新后重试。')
    versions.splice(index, 1)
  })
}
