# SAVIOR Frontend

Dispatcher dashboard built with **React 19 + TypeScript + Vite + Tailwind CSS 4**.

## Pages

| Route | Component | Description |
|-------|-----------|-------------|
| `/` | FeedPage | Real-time emergency feed — cards with severity/status badges, two-row filter bar (status + severity), side-panel detail view with status actions, connection banner |
| `/map` | MapPage | Leaflet map with 36×48 teardrop severity markers, auto-pan on new arrivals, popups, no-coordinates overlay, map legend + status filter sidebar |
| `/stats` | StatsPage | Analytics dashboard — 4 stat cards (total, active, resolved, by severity) + 4 charts (Status Pipeline, Severity Distribution, Hourly Volume, Type Distribution) with Today/Week/Month/Year/5Y time filter |
| `/transcriptions` | TranscriptionsPage | Call transcript viewer — live transcription cards (dark terminal style with REC indicator), incident history list with severity/status filters, fetch-on-select transcript loading, JSON export |
| `/dispatch?emergency_id=` | DispatchPage | Station ranking by ETA, route preview on Leaflet map, dispatch button with manual redispatch on no-answer, auto-dispatch status indicators |

## Tech Stack

| Component | Technology |
|-----------|------------|
| Framework | React 19 |
| Language | TypeScript |
| Build | Vite 8 |
| Styling | Tailwind CSS 4 |
| Charts | Recharts |
| Map | Leaflet + react-leaflet |
| Icons | Lucide React |
| Components | shadcn/ui (Radix UI primitives) |
| Testing | Vitest (run via `npx vitest run`) |
| Routing | react-router-dom v7 |

## Quick Start

```bash
cd frontend
npm install
npm run dev
```

Opens at `http://localhost:5173`. Vite proxies `/api/*` and `/ws` to `http://localhost:8000`.

## Scripts

| Script | Description |
|--------|-------------|
| `npm run dev` | Start dev server with HMR |
| `npm run build` | Type-check (`tsc -b`) + production build |
| `npm run lint` | Run Oxlint |
| `npm run preview` | Preview production build locally |
| `npx vitest run` | Run the Vitest test suite |

## Project Structure

```
frontend/src/
├── components/
│   ├── common/          ← LoadingSkeleton (FeedSkeleton, CardSkeleton, DetailSkeleton), ErrorState, EmptyState, ConnectionBanner
│   ├── feed/            ← EmergencyList, EmergencyCard, FeedFilter
│   ├── detail/          ← EmergencyDetail, MiniMap
  │   ├── dispatch/        ← StationCard, RoutePreview
│   ├── map/             ← EmergencyMap (Leaflet), MapFilter, MapLegend
│   ├── stats/           ← StatsGrid (4 charts + stat cards), ChartCard
│   └── ui/              ← shadcn/ui primitives (button, badge, dialog, etc.)
├── hooks/
│   ├── useEmergencyFeed.ts      ← WebSocket connection + live state + live-sessions catch-up on reconnect
│   ├── EmergencyFeedContext.tsx ← React context provider
│   ├── useDispatch.ts           ← Dispatch state machine (fetch rankings, confirm dispatch)
│   └── useApi.ts                ← REST API helpers (updateStatus, deleteEmergency)
├── lib/
│   ├── types.ts         ← Emergency, EmergencySummary, EmergencyStats, WsMessage, ActiveSession
│   └── utils.ts         ← cn(), formatTimeAgo()
├── pages/
│   ├── FeedPage.tsx             ← Emergency list + detail panel
│   ├── MapPage.tsx              ← Map + legend + filter
│   ├── StatsPage.tsx            ← Stats grid
│   ├── DispatchPage.tsx         ← Station ranking + route preview + dispatch + re-dispatch
│   └── TranscriptionPage.tsx    ← Live transcript + incident history + transcript detail
├── App.tsx              ← Router setup (/, /map, /stats, /transcriptions)
└── main.tsx             ← Entry point
```

## State & Data Flow

```
Bolna → Backend API → MySQL
                  ↓
           WebSocket (/ws)
                  ↓
      useEmergencyFeed hook
        ├─ emergencies[]     ← live updates
        ├─ activeSessions{}  ← live transcript sessions
        ├─ connected         ← WS status
        ├─ reconnecting      ← retry loop indicator
        └─ loading           ← initial prefetch
                  ↓
      EmergencyFeedContext
                  ↓
      FeedPage | MapPage | StatsPage | DispatchPage | TranscriptionPage
```

### WebSocket Events

| Event | Trigger |
|-------|---------|
| `location_received` | Browser Geolocation coordinates submitted |
| `status_update` | Status changed via PATCH |
| `transcript_chunk` | Live transcript line during call |
| `live_transcript` | Real-time session transcript broadcast |
| `dispatch_update` | Dispatch initiated / ranked / ACK received / awaiting redispatch |
| `dispatch_failed` | Dispatch failed — manual dispatch needed |
| `transcript_complete` | Call ended (no transcript body) |
| `transcript_resolved` | Final transcript + summary available |
| `emergency_deleted` | Emergency removed |

### Dispatch Flow (UI)

```
Auto-dispatch path:
  Emergency with coordinates → auto-ranked → auto-called (if coverage OK)
  → Dispatch appears in UI with "pending_call" status
  → Dispatcher can re-dispatch from UI if needed

Manual dispatch path:
1. Emergency arrives → Feed shows pending badge
2. Dispatcher clicks → opens Dispatch panel with ?emergency_id=
3. Station rankings load → cards sorted by ETA
4. Select station → route preview on map
5. Click "Dispatch" → POST to backend → "Awaiting Station ACK"
6a. ACK received → "✓ Dispatch Complete"
6b. No answer → "Station did not respond" → manual redispatch to next station
```

## Reconnection

- **Backoff:** 500ms → 1s → 1s → 2s → 2s → 4s (max)
- **Catch-up:** On reconnect, fetches `GET /api/transcript/live-sessions` to recover missed live sessions
- **Visibility:** `visibilitychange` listener forces immediate reconnect when tab becomes visible
- **Indicator:** "Reconnecting to server..." banner shown on TranscriptionPage during retry
