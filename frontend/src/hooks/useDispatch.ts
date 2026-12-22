import { useState, useCallback, useRef } from "react"
import type { StationRanking, DispatchResponse, DispatchRecord } from "@/lib/types"
import { apiFetch } from "@/lib/api"

export type DispatchState = "idle" | "loading_rankings" | "ready" | "dispatching" | "dispatched" | "failed"

interface UseDispatchReturn {
  stations: StationRanking[]
  loading: boolean
  error: string | null
  dispatchState: DispatchState
  record: DispatchRecord | null
  refreshStatus: (emergencyId: number) => Promise<DispatchRecord | null>
  fetchRankings: (emergencyId: number) => Promise<void>
  confirmDispatch: (emergencyId: number, stationId: number) => Promise<DispatchResponse | null>
  reconcileDispatch: (emergencyId: number, executionId: string) => Promise<boolean>
}

export function useDispatch(): UseDispatchReturn {
  const [stations, setStations] = useState<StationRanking[]>([])
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [dispatchState, setDispatchState] = useState<DispatchState>("idle")
  const [record, setRecord] = useState<DispatchRecord | null>(null)
  const requestSequence = useRef(0)
  const rankingSequence = useRef(0)

  const refreshStatus = useCallback(async (emergencyId: number) => {
    const sequence = ++requestSequence.current
    const res = await apiFetch(`/api/emergencies/${emergencyId}/dispatch/status`)
    if (sequence !== requestSequence.current) return null
    if (res.status === 404) { setRecord(null); setDispatchState("ready"); return null }
    if (!res.ok) throw new Error(`Unable to verify persisted dispatch (${res.status})`)
    const saved: DispatchRecord = await res.json()
    if (sequence !== requestSequence.current) return null
    setRecord(saved)
    const active = saved.status === "pending_call" || saved.submission_state === "uncertain" || saved.call_status === "submission_uncertain"
    const complete = saved.status === "acknowledged" || !!saved.acknowledged_services?.length
    setDispatchState(active || complete ? "dispatched" : "ready")
    return saved
  }, [])

  const fetchRankings = useCallback(async (emergencyId: number) => {
    const sequence = ++rankingSequence.current
    setLoading(true)
    setError(null)
    setDispatchState("loading_rankings")
    try {
      const res = await apiFetch(`/api/emergencies/${emergencyId}/stations`)
      if (!res.ok) {
        const errData = await res.json().catch(() => null)
        throw new Error(errData?.detail || `Failed to fetch rankings (${res.status})`)
      }
      const data: StationRanking[] = await res.json()
      if (sequence !== rankingSequence.current) return
      setStations(data)
      if (!data.length) setError("No eligible station route is available. Operator review is required.")
      await refreshStatus(emergencyId)
    } catch (err) {
      if (sequence !== rankingSequence.current) return
      const msg = err instanceof Error ? err.message : "Failed to fetch rankings"
      setError(msg)
      setDispatchState("failed")
    } finally {
      if (sequence === rankingSequence.current) setLoading(false)
    }
  }, [refreshStatus])

  const confirmDispatch = useCallback(async (emergencyId: number, stationId: number): Promise<DispatchResponse | null> => {
    setError(null)
    setDispatchState("dispatching")
    try {
      const res = await apiFetch(`/api/emergencies/${emergencyId}/dispatch`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ emergency_id: emergencyId, station_id: stationId, idempotency_key: crypto.randomUUID() }),
      })
      if (!res.ok) {
        const errData = await res.json().catch(() => null)
        throw new Error(errData?.detail || `Dispatch failed (${res.status})`)
      }
      const data: DispatchResponse = await res.json()
      await refreshStatus(emergencyId)
      return data
    } catch (err) {
      const msg = err instanceof Error ? err.message : "Dispatch failed"
      setError(msg)
      // A lost response does not prove a call failed. Disable repeat placement
      // until the persisted attempt can be read or an operator reconciles it.
      setDispatchState("dispatched")
      try { await refreshStatus(emergencyId) } catch { /* retain the lock */ }
      return null
    }
  }, [refreshStatus])

  const reconcileDispatch = useCallback(async (emergencyId: number, executionId: string) => {
    if (!record || record.emergency_id !== emergencyId) return false
    setError(null)
    try {
      const res = await apiFetch(`/api/dispatch/${record.id}/reconcile`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ execution_id: executionId.trim() }),
      })
      if (!res.ok) {
        const body = await res.json().catch(() => null)
        throw new Error(body?.detail || `Reconciliation failed (${res.status})`)
      }
      await refreshStatus(emergencyId)
      return true
    } catch (err) {
      setError(err instanceof Error ? err.message : "Reconciliation failed")
      return false
    }
  }, [record, refreshStatus])

  return { stations, loading, error, dispatchState, record, refreshStatus, fetchRankings, confirmDispatch, reconcileDispatch }
}
