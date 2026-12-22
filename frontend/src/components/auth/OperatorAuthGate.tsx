import { useEffect, useState, type FormEvent, type ReactNode } from "react"
import { clearOperatorToken, getOperatorToken, setOperatorToken, setOperatorRole } from "@/lib/api"

interface OperatorAuthGateProps {
  children: ReactNode
}

export function OperatorAuthGate({ children }: OperatorAuthGateProps) {
  const [token, setToken] = useState<string | null>(null)
  const [candidate, setCandidate] = useState("")
  const [checking, setChecking] = useState(true)
  const [error, setError] = useState("")

  async function validate(value: string): Promise<boolean> {
    const response = await fetch("/api/operator/session", {
      headers: { Authorization: `Bearer ${value}` },
    })
    if (!response.ok) return false
    const session = await response.json()
    setOperatorRole(session.role)
    return true
  }

  useEffect(() => {
    const expired = () => {
      setToken(null)
      setError("Your operator session expired. Sign in again.")
    }
    window.addEventListener("savior:session-expired", expired)
    return () => window.removeEventListener("savior:session-expired", expired)
  }, [])

  useEffect(() => {
    const localDemoToken = import.meta.env.DEV &&
      ['localhost', '127.0.0.1'].includes(window.location.hostname)
      ? import.meta.env.VITE_LOCAL_OPERATOR_TOKEN as string | undefined
      : undefined
    const stored = localDemoToken || getOperatorToken()
    if (!stored) {
      setChecking(false)
      return
    }
    validate(stored)
      .then((valid) => {
        if (valid) {
          setOperatorToken(stored)
          setToken(stored)
        }
        else {
          clearOperatorToken()
          setError("The saved operator token was rejected.")
        }
      })
      .catch(() => setError("Could not reach the dispatch server."))
      .finally(() => setChecking(false))
  }, [])

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setChecking(true)
    setError("")
    try {
      if (!(await validate(candidate.trim()))) {
        setError("Invalid operator token.")
        return
      }
      setOperatorToken(candidate.trim())
      setToken(candidate.trim())
      setCandidate("")
    } catch {
      setError("Could not reach the dispatch server.")
    } finally {
      setChecking(false)
    }
  }

  if (token) return children

  return (
    <main className="flex min-h-screen items-center justify-center bg-slate-950 px-4 text-slate-100">
      <form onSubmit={handleSubmit} className="w-full max-w-md rounded-2xl border border-slate-700 bg-slate-900 p-8 shadow-2xl">
        <p className="text-xs font-bold uppercase tracking-[0.25em] text-red-400">SAVIOR Operations</p>
        <h1 className="mt-3 text-2xl font-semibold">Operator access</h1>
        <p className="mt-2 text-sm text-slate-400">Enter the operator token configured by your SAVIOR administrator.</p>
        <label htmlFor="operator-token" className="mt-6 block text-sm font-medium">Operator token</label>
        <input
          id="operator-token"
          type="password"
          autoComplete="current-password"
          value={candidate}
          onChange={(event) => setCandidate(event.target.value)}
          className="mt-2 w-full rounded-lg border border-slate-600 bg-slate-950 px-3 py-2 outline-none focus:border-blue-400"
          required
        />
        {error && <p role="alert" className="mt-3 text-sm text-red-300">{error}</p>}
        <button
          type="submit"
          disabled={checking}
          className="mt-5 w-full rounded-lg bg-blue-600 px-4 py-2 font-semibold hover:bg-blue-500 disabled:opacity-50"
        >
          {checking ? "Checking…" : "Continue"}
        </button>
      </form>
    </main>
  )
}
