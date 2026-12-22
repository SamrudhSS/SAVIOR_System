# Data, identity and recovery

## Records

| Record | Role |
| --- | --- |
| Emergency | Current operational incident and location provenance |
| CallIdentity | Exact alias for a verified provider execution or telephony identity |
| LocationObservation | Location evidence and source |
| TranscriptChunk | Stored utterances and final transcript material |
| Station | Responder roster, coverage type and contact |
| DispatchRecord | One outbound attempt, provider result and acknowledgment |
| WorkflowJob | Deduplicated durable work with leases and retry state |
| WorkflowAudit and AccessAudit | Attributable workflow and operator activity |
| ProviderEvent and QuarantinedWebhook | Provider evidence and callbacks requiring review |

## Trust boundaries

Operator roles govern dashboard and incident actions. Providers authenticate separately. Browser GPS links are scoped to one incident and expire. ACKs are bound to the exact dispatch attempt through its provider identity or attempt capability. Model and caller text cannot establish transport identity.

## Recovery and concurrency

Work becomes eligible through persisted scheduling, including the GPS grace deadline. Dispatch claims prevent duplicate provider submissions. Uncertain submissions are reconciled against provider evidence instead of retried blindly. MySQL transactions protect claims and identity binding. The current deployment requires one application worker because WebSocket clients and some runtime coordination are process-local.

Use migrations for schema changes. Preserve audit and incident history. Treat transcripts, raw provider events, GPS coordinates and phone numbers as sensitive operational data. Keep backups and data exports outside source control.
