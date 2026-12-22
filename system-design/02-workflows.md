# Intake, location and dispatch

## Intake and location

1. SAVIOR authenticates the Bolna callback. For an outbound intake start, SAVIOR verifies the execution, agent, telephony identity, and destination through Bolna before binding the incident and queueing a GPS text.
2. In-call tool submissions save the reported emergency and spoken location. Forward geocoding begins as soon as the location checkpoint is processed. Structured service selections take priority over transcript keyword extraction.
3. A signed, expiring link lets the caller submit browser coordinates. The backend retains location observations and their provenance. Browser GPS takes precedence over text geocoding. Photon can derive a nearby address while preserving the original GPS coordinates.
4. A terminal intake callback releases the live-call gate and starts a durable 30-second GPS window. If the GPS text wasn't already queued, this event can queue it. At the end of the window, dispatch uses browser GPS if available, otherwise the spoken-location estimate. An incident without usable coordinates waits for location.

## Station calls

1. Validate district coverage and screen for possible duplicate incidents.
2. Rank stations by route ETA and select one eligible contact per required service. A shared phone number cannot produce independent simultaneous calls for two service classes.
3. Persist the planned calls and claim each attempt before submitting to Bolna. Submit independent service attempts concurrently under a bounded worker.
4. Accept an explicit station response only through an authenticated callback bound to the right attempt. The first authenticated acceptance marks the incident dispatched. Other services retain separate outcomes.
5. Keep ambiguous submissions under reconciliation. A finished provider call without a verified ACK is recorded as unacknowledged and may require operator action.

## Status interpretation

| Status or event | Meaning |
| --- | --- |
| Awaiting location | No usable coordinates yet |
| Awaiting GPS confirmation | The post-call location window is open |
| Pending acknowledgment | At least one station call was attempted and a response is pending |
| Dispatched | At least one station acknowledgment was persisted |
| Needs review | Some facts or provider evidence require operator follow-up |

Twilio delivery alone does not prove the caller submitted GPS. Likewise, call completion or spoken acceptance alone does not prove an ACK was persisted.
