# ChasquiDNS HTTP Report Contract

This document describes how an external client can publish `A` and `CNAME`
records to a ChasquiDNS server over HTTP.

It covers only the report API used to add, update, and remove records.

## Endpoint

```text
POST {server_url}/api/v1/report
```

Required headers:

| Header          | Value              |
| --------------- | ------------------ |
| `Authorization` | `Bearer <api_key>` |
| `Content-Type`  | `application/json` |

Successful response:

```json
{
  "status": "ok"
}
```

## State Model

Reports are scoped by `host_id`.

For each `host_id`, a report is the complete desired record set for that
producer. Posting a new report for the same `host_id` replaces that producer's
previous records.

To add or keep a record, include it in every report for that `host_id`. To
remove a record, omit it from the next report. To remove all records for a
producer, post an empty `records` array.

Use a stable and unique `host_id` for each independent producer. Two clients
that use the same `host_id` will replace each other's records.

## Request Body

```json
{
  "host_id": "custom-client-1",
  "host_ip": "10.0.50.20",
  "timestamp": "2026-06-16T15:30:00Z",
  "records": [
    {
      "domain": "app.example.com",
      "record_type": "A",
      "target": "10.0.50.50",
      "source": "config",
      "description": "Application endpoint"
    }
  ]
}
```

Top-level fields:

| Field       | Required | Type   | Description                                      |
| ----------- | -------- | ------ | ------------------------------------------------ |
| `host_id`   | Yes      | string | Stable identity for this reporting producer.     |
| `host_ip`   | No       | string | Producer IP address for display/status metadata. |
| `timestamp` | No       | string | RFC 3339 timestamp.                              |
| `records`   | No       | array  | Complete record set for this `host_id`.          |

Record fields:

| Field            | Required | Type   | Description                                                                     |
| ---------------- | -------- | ------ | ------------------------------------------------------------------------------- |
| `domain`         | Yes      | string | DNS name to publish, such as `app.example.com`.                                 |
| `record_type`    | Yes      | string | `A` or `CNAME`.                                                                 |
| `target`         | Yes      | string | IPv4 address for `A`; fully qualified domain name for `CNAME`.                  |
| `source`         | No       | string | `docker` or `config`. Defaults to `docker`; custom clients should use `config`. |
| `container_name` | No       | string | Optional producer-specific object name.                                         |
| `service_name`   | No       | string | Optional service name.                                                          |
| `description`    | No       | string | Optional human-readable description.                                            |
| `labels`         | No       | object | Optional string-to-string metadata map.                                         |

## Adding an A Record

```bash
curl -sS -X POST "$CHASQUI_URL/api/v1/report" \
  -H "Authorization: Bearer $CHASQUI_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "host_id": "manual-records",
    "records": [
      {
        "domain": "printer.example.com",
        "record_type": "A",
        "target": "10.0.50.50",
        "source": "config",
        "description": "Network printer"
      }
    ]
  }'
```

## Adding a CNAME Record

```bash
curl -sS -X POST "$CHASQUI_URL/api/v1/report" \
  -H "Authorization: Bearer $CHASQUI_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "host_id": "manual-records",
    "records": [
      {
        "domain": "grafana.example.com",
        "record_type": "CNAME",
        "target": "docker1.hosts.example.com",
        "source": "config",
        "description": "Grafana"
      }
    ]
  }'
```

CNAME targets must be fully qualified domain names. A single-label target such
as `core` or `core.` is rejected.

For reliable publication, the CNAME target should also be resolvable from the
ChasquiDNS server environment. An unresolvable CNAME target may be accepted at
the HTTP layer but not appear as a published record.

## Publishing Multiple Records

Because each report replaces all records for the same `host_id`, include all
records that should remain active:

```bash
curl -sS -X POST "$CHASQUI_URL/api/v1/report" \
  -H "Authorization: Bearer $CHASQUI_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "host_id": "manual-records",
    "records": [
      {
        "domain": "printer.example.com",
        "record_type": "A",
        "target": "10.0.50.50",
        "source": "config"
      },
      {
        "domain": "grafana.example.com",
        "record_type": "CNAME",
        "target": "docker1.hosts.example.com",
        "source": "config"
      }
    ]
  }'
```

## Removing Records

To remove one record, send the next report without that record. To remove all
records owned by a producer:

```bash
curl -sS -X POST "$CHASQUI_URL/api/v1/report" \
  -H "Authorization: Bearer $CHASQUI_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "host_id": "manual-records",
    "records": []
  }'
```

## Error Responses

| Status | Meaning                                                                                  |
| ------ | ---------------------------------------------------------------------------------------- |
| `200`  | Report accepted.                                                                         |
| `401`  | Missing or incorrect `Authorization: Bearer <api_key>` header.                           |
| `422`  | Invalid JSON body, missing required fields, invalid enum value, or invalid CNAME target. |
