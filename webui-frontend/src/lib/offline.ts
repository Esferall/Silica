// Keep direct URLs, the sidebar and dashboard shortcuts on the same allowlist.
const localPages = new Set(['/', '/config/bot', '/config/model', '/adapter-management'])

export function availableOffline(pathname: string): boolean {
  return localPages.has(pathname.replace(/\/+$/, '') || '/')
}

export const onlineOnly = '离线模式下不可用。需要联机时，请用 silica --online 重新启动。'
