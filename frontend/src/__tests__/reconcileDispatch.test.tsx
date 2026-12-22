import { act, cleanup, renderHook } from "@testing-library/react"
import { afterEach, expect, it, vi } from "vitest"
import { useDispatch } from "@/hooks/useDispatch"

afterEach(() => { cleanup(); vi.unstubAllGlobals() })
it("reconciles the saved attempt without posting a new station call", async () => {
  const saved = { id: 9, emergency_id: 1, station_id: 2, status: "pending_call", call_status: "submission_uncertain", submission_state: "uncertain" }
  const http = vi.fn(async (_url: RequestInfo | URL, _init?: RequestInit) => ({ ok: true, status: 200, json: async () => saved }) as Response)
  vi.stubGlobal("fetch", http)
  const { result } = renderHook(() => useDispatch())
  await act(async () => { await result.current.refreshStatus(1) })
  await act(async () => { expect(await result.current.reconcileDispatch(1, "known-execution-uuid")).toBe(true) })
  const posts = http.mock.calls.filter(([, init]) => init?.method === "POST")
  expect(posts).toHaveLength(1)
  expect(posts[0][0]).toBe("/api/dispatch/9/reconcile")
  expect(JSON.parse(String(posts[0][1]?.body))).toEqual({ execution_id: "known-execution-uuid" })
})
