import { act, cleanup, renderHook, waitFor } from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"
import { useDispatch } from "@/hooks/useDispatch"

afterEach(() => { cleanup(); vi.unstubAllGlobals() })
const saved = { id: 9, emergency_id: 1, station_id: 2, status: "pending_call", call_status: "submission_uncertain", submission_state: "uncertain", required_services: ["medical", "fire"], acknowledged_services: [], unmet_services: ["medical", "fire"] }
function response(data: unknown, status = 200) { return { ok: status < 400, status, json: async () => data } as Response }

describe("persisted dispatch ownership", () => {
  it("restores an uncertain attempt and does not enable another dispatch after reload", async () => {
    vi.stubGlobal("fetch", vi.fn(async (url) => response(String(url).endsWith("/stations") ? [{ station: { id: 2 } }] : saved)))
    const { result } = renderHook(() => useDispatch())
    await act(async () => { await result.current.fetchRankings(1) })
    expect(result.current.dispatchState).toBe("dispatched")
    expect(result.current.record?.call_status).toBe("submission_uncertain")
  })
  it("uses an idempotency key and preserves a persisted lock after a lost POST response", async () => {
    const http = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === "POST") throw new Error("response lost")
      return response(saved)
    })
    vi.stubGlobal("fetch", http)
    const { result } = renderHook(() => useDispatch())
    await act(async () => { await result.current.confirmDispatch(1, 2) })
    await waitFor(() => expect(result.current.record?.id).toBe(9))
    expect(result.current.dispatchState).toBe("dispatched")
    const body = JSON.parse(String(http.mock.calls[0][1]?.body))
    expect(body.idempotency_key).toMatch(/^[0-9a-f-]{36}$/)
    expect(http.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1)
  })
})
