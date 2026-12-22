import { act, cleanup, renderHook, waitFor } from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { useEmergencyFeed } from "@/hooks/useEmergencyFeed"

class FakeSocket {
  static OPEN = 1
  static instances: FakeSocket[] = []
  readyState = 1
  onopen: (() => void) | null = null
  onclose: (() => void) | null = null
  onerror: (() => void) | null = null
  onmessage: ((event: { data: string }) => void) | null = null
  constructor() { FakeSocket.instances.push(this) }
  send = vi.fn()
  close = vi.fn(() => { this.readyState = 3; this.onclose?.() })
  emit(message: unknown) { this.onmessage?.({ data: JSON.stringify(message) }) }
}
const incident = (status = "pending") => ({ id: 1, status, caller_name: "Test", pipeline_status: "pending_ack" })
function response(data: unknown) { return { ok: true, json: async () => data } }

beforeEach(() => {
  FakeSocket.instances = []
  vi.stubGlobal("WebSocket", FakeSocket)
  vi.stubGlobal("fetch", vi.fn(async (url) => response(String(url).includes("live-sessions") ? { sessions: [] } : [incident()])))
})
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.useRealTimers() })

describe("persisted emergency feed", () => {
  it("resnapshots on reconnect instead of inferring an ACK from an event", async () => {
    const { result } = renderHook(() => useEmergencyFeed())
    await act(async () => { FakeSocket.instances[0].onopen?.() })
    await waitFor(() => expect(result.current.emergencies.length).toBe(1))
    await act(async () => { FakeSocket.instances[0].emit({ type: "dispatch_update", emergency_id: 1, dispatch_status: "acknowledged" }) })
    expect(result.current.emergencies[0].status).toBe("pending")
    vi.mocked(fetch).mockImplementation(async (url) => response(String(url).includes("live-sessions") ? { sessions: [] } : [incident("dispatched")]) as Response)
    await act(async () => { result.current.retry(); FakeSocket.instances.at(-1)?.onopen?.() })
    await waitFor(() => expect(result.current.emergencies[0].status).toBe("dispatched"))
  })

  it("does not reconnect after unmount", () => {
    vi.useFakeTimers()
    const { unmount } = renderHook(() => useEmergencyFeed())
    unmount()
    vi.runAllTimers()
    expect(FakeSocket.instances).toHaveLength(1)
    expect(FakeSocket.instances[0].close).toHaveBeenCalledOnce()
  })

  it("rejects a stale snapshot that resolves after a newer event snapshot", async () => {
    let release: (value: Response | PromiseLike<Response>) => void = () => {}
    let reads = 0
    vi.mocked(fetch).mockImplementation(async (url) => {
      if (String(url).includes("live-sessions")) return response({ sessions: [] }) as Response
      reads++
      if (reads === 1) return await new Promise((resolve) => { release = resolve }) as Response
      return response([incident("dispatched")]) as Response
    })
    const { result } = renderHook(() => useEmergencyFeed())
    await act(async () => { FakeSocket.instances[0].onopen?.() })
    await act(async () => { FakeSocket.instances[0].emit({ type: "status_update", emergency_id: 1, status: "dispatched" }) })
    await waitFor(() => expect(result.current.emergencies[0]?.status).toBe("dispatched"))
    await act(async () => { release(response([incident("pending")]) as Response) })
    expect(result.current.emergencies[0].status).toBe("dispatched")
  })
})


it("fetches subsequent incident pages instead of silently dropping older active incidents", async () => {
  const http = vi.fn(async (url: RequestInfo | URL) => {
    if (String(url).includes("live-sessions")) return response({ sessions: [] }) as Response
    return response(String(url).includes("offset=500") ? [{ ...incident(), id: 501 }] : Array.from({ length: 500 }, (_, i) => ({ ...incident(), id: i + 1 }))) as Response
  })
  vi.stubGlobal("fetch", http)
  const { result } = renderHook(() => useEmergencyFeed())
  await act(async () => { FakeSocket.instances[0].onopen?.() })
  await waitFor(() => expect(result.current.emergencies).toHaveLength(501))
  expect(result.current.emergencies.at(-1)?.id).toBe(501)
  expect(http.mock.calls.some(([url]) => String(url).includes("offset=500"))).toBe(true)
})
