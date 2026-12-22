"""Read-only checks shared by migration gates and historical repair manifests."""
from sqlalchemy import inspect, text


def integrity_findings(connection) -> dict[str, list[dict]]:
    tables = set(inspect(connection).get_table_names())
    result = {}
    queries = {
        "invalid_incident_values": "SELECT id FROM emergencies WHERE latitude NOT BETWEEN -90 AND 90 OR longitude NOT BETWEEN -180 AND 180 OR victims < 0",
        "duplicate_execution": "SELECT inbound_execution_id, COUNT(*) AS matches FROM emergencies WHERE inbound_execution_id IS NOT NULL AND inbound_execution_id <> '' GROUP BY inbound_execution_id HAVING COUNT(*) > 1",
        "dangling_current_attempt": "SELECT e.id,e.dispatch_record_id FROM emergencies e LEFT JOIN dispatch_records d ON d.id=e.dispatch_record_id WHERE e.dispatch_record_id IS NOT NULL AND (d.id IS NULL OR d.emergency_id<>e.id)",
        "orphan_attempt": "SELECT d.id FROM dispatch_records d LEFT JOIN emergencies e ON e.id=d.emergency_id LEFT JOIN stations s ON s.id=d.station_id WHERE e.id IS NULL OR s.id IS NULL",
        "duplicate_pending_attempt": "SELECT emergency_id,COUNT(*) AS matches FROM dispatch_records WHERE status='pending_call' GROUP BY emergency_id HAVING COUNT(*)>1",
        "cross_field_identity": "SELECT identity,COUNT(*) AS owners FROM (SELECT id,bolna_call_id AS identity FROM emergencies WHERE bolna_call_id IS NOT NULL AND bolna_call_id<>'' UNION SELECT id,inbound_execution_id AS identity FROM emergencies WHERE inbound_execution_id IS NOT NULL AND inbound_execution_id<>'') aliases GROUP BY identity HAVING COUNT(*)>1",
    }
    if "emergencies" not in tables:
        return result
    columns = {c["name"] for c in inspect(connection).get_columns("emergencies")}
    for name, query in queries.items():
        if name == "duplicate_execution" and "inbound_execution_id" not in columns:
            continue
        if name == "cross_field_identity" and not {"bolna_call_id", "inbound_execution_id"}.issubset(columns):
            continue
        if name in {"dangling_current_attempt", "orphan_attempt", "duplicate_pending_attempt"} and not {"stations", "dispatch_records"}.issubset(tables):
            continue
        rows = [dict(row) for row in connection.execute(text(query)).mappings()]
        if rows:
            result[name] = rows
    return result
