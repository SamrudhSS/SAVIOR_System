import { useCallback, useEffect, useRef, useState } from "react"
import type { Emergency, WsMessage, ActiveSession } from "@/lib/types"
import { apiFetch, getOperatorToken } from "@/lib/api"

export interface TranscriptLine {
  speaker: "AI" | "Caller"
  text: string
  timestamp: string
}
interface UseEmergencyFeedOptions {
  onNewEmergency?: (emergency: Emergency) => void
  onStatusUpdate?: (id: number, status: string) => void
  onDispatchEvent?: (msg: WsMessage) => void
}
export function useEmergencyFeed(options?: UseEmergencyFeedOptions) {
  const [emergencies, setEmergencies] = useState<Emergency[]>([])
  const [connected, setConnected] = useState(false)
  const [loading, setLoading] = useState(true)
  const [reconnecting, setReconnecting] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [transcripts, setTranscripts] = useState<Record<number, TranscriptLine[]>>({})
  const [activeSessions, setActiveSessions] = useState<Record<string, ActiveSession>>({})
  const callbacks = useRef(options)
  callbacks.current = options
  const mounted = useRef(false)
  const generation = useRef(0)
  const fetchSequence = useRef(0)
  const wsRef = useRef<WebSocket | null>(null)
  const reconnectRef = useRef<(() => void) | null>(null)

  // Events invalidate persisted state; receipt of a call event never implies ACK.
  const prefetch = useCallback(async () => {
    const sequence = ++fetchSequence.current
    const startedGeneration = generation.current
    try {
      const data: Emergency[] = []
      const pageSize = 500
      const displayLimit = 5000
      let truncated = false
      for (let offset = 0; offset <= displayLimit; offset += pageSize) {
        const res = await apiFetch(`/api/emergencies?limit=${pageSize}&offset=${offset}`)
        if (!res.ok) throw new Error(`Failed to load emergencies (${res.status})`)
        const page: Emergency[] = await res.json()
        if (!Array.isArray(page)) throw new Error("The incident snapshot was invalid")
        if (offset === displayLimit) { truncated = page.length > 0; break }
        data.push(...page)
        if (page.length < pageSize) break
        if (!mounted.current || sequence !== fetchSequence.current || startedGeneration !== generation.current) return
      }
      if (!mounted.current || sequence !== fetchSequence.current || startedGeneration !== generation.current) return
      setEmergencies([...new Map(data.map((item) => [item.id, item])).values()])
      setError(truncated ? "Showing the newest 5,000 incidents. Older incidents remain available by direct incident link; this view is truncated." : null)
    } catch (err) {
      if (mounted.current && sequence === fetchSequence.current) setError(err instanceof Error ? err.message : "Failed to load emergencies")
    } finally {
      if (mounted.current && sequence === fetchSequence.current) setLoading(false)
    }
  }, [])

  useEffect(() => {
    mounted.current = true
    let disposed = false
    let retries = 0
    let timer: ReturnType<typeof setTimeout> | undefined
    let ping: ReturnType<typeof setInterval> | undefined
    let sessionsSequence = 0
    let currentSocket: WebSocket | null = null
    async function refreshSessions() {
      const sequence = ++sessionsSequence
      try {
        const res = await apiFetch("/api/transcript/live-sessions")
        if (!res.ok) return
        const data: { sessions: ActiveSession[] } = await res.json()
        if (!disposed && sequence === sessionsSequence) setActiveSessions(Object.fromEntries(data.sessions.map((s) => [s.session_id, { ...s, updated_at: s.updated_at * 1000 }])))
      } catch { /* The next connection/event retries the authoritative snapshot. */ }
    }
    function connect() {
      if (disposed) return
      if (timer) clearTimeout(timer)
      if (ping) clearInterval(ping)
      const previous = wsRef.current
      if (previous) { previous.onclose = null; previous.close() }
      const protocol = location.protocol === "https:" ? "wss:" : "ws:"
      const ws = new WebSocket(`${protocol}//${location.host}/ws`, ["savior", `bearer.${getOperatorToken() || ""}`])
      wsRef.current = ws
      currentSocket = ws
      ws.onopen = () => {
        if (disposed || wsRef.current !== ws) return
        setConnected(true)
        setReconnecting(false)
        retries = 0
        void prefetch()
        void refreshSessions()
        ping = setInterval(() => {
          if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: "ping" }))
        }, 30000)
      }
      ws.onclose = () => {
        if (disposed || wsRef.current !== ws) return
        if (ping) clearInterval(ping)
        setConnected(false)
        setReconnecting(true)
        timer = setTimeout(connect, Math.min(500 * 2 ** retries++, 10000))
      }
      ws.onerror = () => { if (!disposed) setError("Live connection unavailable; reconnecting") }
      ws.onmessage = (event) => {
        if (disposed || wsRef.current !== ws) return
        try {
          const msg: WsMessage = JSON.parse(event.data)
          if (msg.type === "pong") return
          generation.current++
          if (msg.type === "dispatch_update") callbacks.current?.onDispatchEvent?.(msg)
          if (msg.type === "new_emergency" && msg.data) callbacks.current?.onNewEmergency?.(msg.data)
          if (msg.type === "status_update" && msg.emergency_id && msg.status) callbacks.current?.onStatusUpdate?.(msg.emergency_id, msg.status)
          if (msg.type === "live_transcript" && msg.session_id && msg.transcript_text) {
            sessionsSequence++
            const session: ActiveSession = { session_id: msg.session_id, call_id: msg.call_id, transcript_text: msg.transcript_text, speaker: msg.speaker || "caller", emergency_type: msg.emergency_type_detected || "", updated_at: Date.now() }
            setActiveSessions((prev) => ({ ...prev, [session.session_id]: session }))
          } else if (msg.type === "transcript_resolved" || msg.type === "transcript_complete") {
            // Identical transcript prefixes and greetings are never identity.
            sessionsSequence++
            setActiveSessions((prev) => Object.fromEntries(Object.entries(prev).filter(([sid, session]) => sid !== msg.session_id && !(msg.call_id && session.call_id === msg.call_id))))
            void refreshSessions()
            if (msg.emergency_id && msg.full_transcript) {
              setTranscripts((prev) => ({ ...prev, [msg.emergency_id!]: msg.full_transcript!.split("\n").filter(Boolean).map((line) => ({ speaker: /^(assistant|AI|Agent):/i.test(line) ? "AI" : "Caller", text: line.replace(/^(assistant|AI|Agent|user|Caller):\s*/i, ""), timestamp: new Date().toISOString() })) }))
            }
          } else if (msg.type === "transcript_chunk" && msg.emergency_id && msg.chunk_text) {
            const line: TranscriptLine = { speaker: /^(caller|user|victim)$/i.test(msg.speaker || "") ? "Caller" : "AI", text: msg.chunk_text, timestamp: new Date().toISOString() }
            setTranscripts((prev) => ({ ...prev, [msg.emergency_id!]: [...(prev[msg.emergency_id!] || []).slice(-999), line] }))
          }
          void prefetch()
        } catch {
          // Raw events can contain victim PII, so do not log their bodies.
          setError("An invalid live update was received; refreshing")
          void prefetch()
        }
      }
    }
    reconnectRef.current = connect
    connect()
    const snapshotPoll = setInterval(() => {
      if (document.visibilityState === "visible") {
        void prefetch()
        void refreshSessions()
      }
    }, 15000)
    const visibility = () => {
      if (document.visibilityState === "visible") {
        void prefetch()
        if (wsRef.current?.readyState !== WebSocket.OPEN) connect()
      }
    }
    document.addEventListener("visibilitychange", visibility)
    return () => {
      disposed = true
      mounted.current = false
      reconnectRef.current = null
      document.removeEventListener("visibilitychange", visibility)
      clearInterval(snapshotPoll)
      if (timer) clearTimeout(timer)
      if (ping) clearInterval(ping)
      if (currentSocket) { currentSocket.onclose = null; currentSocket.close() }
      wsRef.current = null
    }
  }, [prefetch])
  const retry = useCallback(() => { reconnectRef.current?.() }, [])
  return { emergencies, connected, loading, reconnecting, error, retry, prefetch, transcripts, setTranscripts, activeSessions }
}
