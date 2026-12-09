export async function request(path, token, data) {
  const headers = {}
  if (token) headers.Authorization = 'Bearer ' + token
  if (data !== undefined) headers['Content-Type'] = 'application/json'
  const response = await fetch(path, { method: data === undefined ? 'GET' : 'POST', headers, body: JSON.stringify(data) })
  if (!response.ok) {
    const error = await response.json().catch(() => ({}))
    throw new Error(error.error?.message || error.message || (typeof error.detail === 'string' && error.detail) || '请求失败（' + response.status + '）')
  }
  return response.json()
}

export const uid = () => crypto.randomUUID()
export const labels = { pending: '等待主管审批', accepted: '已入账', denied: '已拒绝', rejected: '已拒绝', stale: '票据已过期', completed: '已完成' }
