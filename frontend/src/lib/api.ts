const OPERATOR_TOKEN_KEY = "savior.operatorToken"
const OPERATOR_ROLE_KEY = "savior.operatorRole"

export type OperatorRole = "viewer" | "dispatcher" | "admin"

export function getOperatorRole(): OperatorRole {
  const role = sessionStorage.getItem(OPERATOR_ROLE_KEY)
  return role === "admin" || role === "dispatcher" ? role : "viewer"
}

export function setOperatorRole(role: string): void {
  sessionStorage.setItem(OPERATOR_ROLE_KEY, role)
}

export function getOperatorToken(): string | null {
  return sessionStorage.getItem(OPERATOR_TOKEN_KEY)
}

export function setOperatorToken(token: string): void {
  sessionStorage.setItem(OPERATOR_TOKEN_KEY, token)
}

export function clearOperatorToken(): void {
  sessionStorage.removeItem(OPERATOR_TOKEN_KEY)
  sessionStorage.removeItem(OPERATOR_ROLE_KEY)
}

export async function apiFetch(input: RequestInfo | URL, init: RequestInit = {}): Promise<Response> {
  const headers = new Headers(init.headers)
  const token = getOperatorToken()
  if (token) headers.set("Authorization", `Bearer ${token}`)
  const response = await fetch(input, { ...init, headers })
  if (response.status === 401) {
    clearOperatorToken()
    window.dispatchEvent(new Event("savior:session-expired"))
  }
  return response
}
