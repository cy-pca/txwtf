# TX.WTF Data Retention System

## Overview

The TX.WTF data retention system provides automated management of historical data, ensuring that logs, statistics, and other time-sensitive records are kept for an appropriate period and then purged to maintain database performance and comply with data management policies.

## Features

- **Configurable Retention Periods**: Set different retention periods for each data type
- **Automatic Purging**: Background job automatically removes old data
- **Data Export**: Export data before deletion for archival purposes
- **Admin UI**: Manage retention settings through the web interface
- **Permission-Based Access**: Fine-grained control over who can manage retention

## Data Types

The following data types are managed by the retention system:

| Data Type | Model | Timestamp Field | Description |
|-----------|-------|-----------------|-------------|
| `request_logs` | RequestLog | timestamp | HTTP request/response logs |
| `system_logs` | SystemLog | timestamp | Application system logs |
| `exchange_logs` | ExchangeLog | timestamp | Currency exchange records |
| `ledger_entries` | LedgerEntry | timestamp | Bank account transactions |
| `cached_stats` | CachedStatistic | timestamp | Cached statistics values |
| `candlesticks` | Candlestick | period_start | Trading candlestick data |
| `traffic_10s` | TrafficPoint10s | bucket_start | Traffic series, 10-second points (default 2 days) |
| `traffic_1m` | TrafficPoint1m | bucket_start | Traffic series, 1-minute points (default 31 days) |
| `traffic_1h` | TrafficPoint1h | bucket_start | Traffic series, 1-hour points (default 1095 days) |

## Default Configuration

- **Default Retention Period**: 1095 days (3 years), except `request_logs` (30 days) and the
  traffic tiers (above)
- **Default Enabled State**: Enabled for all data types
- **Background Job Interval**: Every 24 hours

The public figures' distinct-client counts (`txwtf:traffic:clients:<country>:<hour>` in Valkey,
or in process without it; see [STATISTICS.md](STATISTICS.md#public-stats)) are not a retention
data type: each expires 8 days after its hour, and holds keyed hashes of addresses (in Valkey,
only HyperLogLog registers), never the addresses.

## Permissions

Access to retention features requires specific admin permissions:

| Permission | Allows |
|------------|--------|
| `DataRetentionGet` | View retention settings and statistics |
| `DataRetentionSet` | Modify retention settings |
| `DataRetentionExport` | Export data for archival |
| `DataRetentionPurge` | Manually trigger purge operations |

All retention permissions are included in the `PermissionGroups.admin` group.

## API Endpoints

### Get All Settings

```
GET /retention/settings
Authorization: Bearer <token>

Response:
{
  "settings": {
    "request_logs": {"days": 30, "enabled": true},
    "system_logs": {"days": 1095, "enabled": true},
    ...
  }
}
```

### Get Single Setting

```
GET /retention/settings/{data_type}
Authorization: Bearer <token>

Response:
{
  "data_type": "request_logs",
  "days": 1095,
  "enabled": true
}
```

### Update Setting

```
PUT /retention/settings/{data_type}
Authorization: Bearer <token>
Content-Type: application/json

{
  "data_type": "request_logs",
  "days": 365,
  "enabled": true
}

Response:
{
  "data_type": "request_logs",
  "days": 365,
  "enabled": true
}
```

### Get Statistics

```
GET /retention/stats
Authorization: Bearer <token>

Response:
{
  "stats": {
    "request_logs": {
      "total_records": 10000,
      "old_records": 500,
      "oldest_record": "2021-01-15T10:30:00Z",
      "retention_days": 1095
    },
    ...
  }
}
```

### Purge Data Type

```
POST /retention/purge/{data_type}?dry_run=true
Authorization: Bearer <token>

Response:
{
  "data_type": "request_logs",
  "purged_count": 500,
  "dry_run": true
}
```

### Purge All Data Types

```
POST /retention/purge?dry_run=true
Authorization: Bearer <token>

Response:
{
  "dry_run": true,
  "results": {
    "request_logs": 500,
    "system_logs": 200,
    ...
  },
  "total_purged": 700
}
```

### Export Data

```
GET /retention/export/{data_type}?format=json&start_date=2023-01-01&end_date=2023-12-31&limit=1000
Authorization: Bearer <token>

Response:
{
  "data_type": "request_logs",
  "format": "application/json",
  "record_count": 1000,
  "data": "[{...}, {...}, ...]"
}
```

Export formats:
- `json` - JSON array of records
- `csv` - CSV file with headers

### Get Data Types

```
GET /retention/types
Authorization: Bearer <token>

Response:
{
  "types": [
    "request_logs",
    "system_logs",
    "exchange_logs",
    "ledger_entries",
    "cached_stats",
    "candlesticks"
  ]
}
```

## Python Client

The Python client provides programmatic access to retention features:

```python
from txwtf.client import TxwtfClient

client = TxwtfClient("https://api.example.com")
await client.user.login(username, password)

# Get all settings
settings = await client.retention.get_settings()

# Get single setting
setting = await client.retention.get_setting("request_logs")

# Update setting
await client.retention.set_setting("request_logs", days=365, enabled=True)

# Get statistics
stats = await client.retention.get_stats()

# Purge with dry run
result = await client.retention.purge("request_logs", dry_run=True)

# Export data
export = await client.retention.export(
    "request_logs",
    format="json",
    start_date="2023-01-01",
    end_date="2023-12-31"
)

await client.close()
```

## JavaScript API

The JavaScript API provides client-side access:

```javascript
// Get all settings
const settings = await api.getRetentionSettings();

// Get single setting
const setting = await api.getRetentionSetting('request_logs');

// Update setting
await api.setRetentionSetting('request_logs', 365, true);

// Get statistics
const stats = await api.getRetentionStats();

// Purge with dry run
const result = await api.purgeRetention('request_logs', true);

// Purge all types
const allResults = await api.purgeAllRetention(true);

// Export data
const exportData = await api.exportRetention(
    'request_logs',
    'json',
    '2023-01-01',
    '2023-12-31',
    1000
);
```

## Admin UI

The admin UI provides a dedicated "Data Retention" tab in the settings screen:

### Overview Section
- Displays current statistics for each data type
- Shows total records and records eligible for purging
- Displays oldest record date for each type

### Settings Table
- Lists all data types with current retention period
- Toggle to enable/disable retention for each type
- Edit button to modify retention period

### Export Section
- Select data type and date range
- Choose export format (JSON/CSV)
- Download exported data

### Purge Section
- Dry run option to preview what would be deleted
- Confirmation required before actual deletion
- Results displayed after purge operation

## Background Job

The retention system includes a background job manager that automatically purges old data:

```python
from txwtf.core.retention import RetentionJobManager

# Create manager with database engine
manager = RetentionJobManager(engine, interval_hours=24)

# Start the background job
await manager.start()

# Check status
status = manager.status()
# {'running': True, 'interval_hours': 24, 'last_run': '2024-01-15T00:00:00Z'}

# Stop the job
await manager.stop()
```

The manager is automatically started when the application starts if retention is configured.

## Core Functions

The retention module provides core functions for programmatic use:

```python
from txwtf.core.retention import (
    get_retention_setting,
    set_retention_setting,
    get_retention_enabled,
    set_retention_enabled,
    get_all_retention_settings,
    get_retention_stats,
    purge_old_data,
    purge_all_old_data,
    export_data,
)

async with get_session(engine) as session:
    # Get setting (returns DEFAULT_RETENTION_DAYS if not set)
    days = await get_retention_setting(session, "request_logs")
    
    # Set setting
    await set_retention_setting(session, "request_logs", 365)
    
    # Check if enabled
    enabled = await get_retention_enabled(session, "request_logs")
    
    # Disable retention for a type
    await set_retention_enabled(session, "request_logs", False)
    
    # Get all settings
    all_settings = await get_all_retention_settings(session)
    
    # Get statistics
    stats = await get_retention_stats(session)
    
    # Purge old data (dry run)
    count = await purge_old_data(session, "request_logs", dry_run=True)
    
    # Purge old data (actual)
    count = await purge_old_data(session, "request_logs", dry_run=False)
    
    # Purge all types
    results = await purge_all_old_data(session, dry_run=False)
    
    # Export data
    data, content_type = await export_data(
        session,
        "request_logs",
        format="json",
        start_date=datetime(2023, 1, 1),
        end_date=datetime(2023, 12, 31),
        limit=1000,
    )
```

## System Settings Storage

Retention settings are stored in the system settings tree:

```
/system/retention/<data_type>/days     # Integer: retention period in days
/system/retention/<data_type>/enabled  # Boolean: whether retention is enabled
```

Settings are stored using the standard TX.WTF settings API and can be queried directly if needed.

## Best Practices

### Setting Appropriate Retention Periods

Consider these factors when setting retention periods:

1. **Regulatory Requirements**: Some industries require specific data retention
2. **Storage Costs**: Longer retention = more storage
3. **Query Performance**: Smaller tables = faster queries
4. **Audit Needs**: Keep data long enough for audits

### Recommended Periods by Data Type

| Data Type | Recommended Period | Rationale |
|-----------|-------------------|-----------|
| `request_logs` | 90-365 days | Debugging and security analysis |
| `system_logs` | 90-180 days | Application troubleshooting |
| `exchange_logs` | 3-7 years | Financial audit requirements |
| `ledger_entries` | 7+ years | Tax and financial records |
| `cached_stats` | 30-90 days | Short-lived cache data |
| `candlesticks` | 1-5 years | Historical market analysis |

### Export Before Purging

Always export data before performing manual purges:

1. Use the export feature to download data
2. Verify the export is complete and valid
3. Store the export in long-term storage
4. Then perform the purge operation

### Monitoring

Monitor retention operations:

- Check `get_retention_stats()` regularly
- Review purge job logs
- Set up alerts for failed purge operations
- Track storage usage trends

## Troubleshooting

### Purge Not Deleting Records

1. Check if retention is enabled for the data type
2. Verify the retention period is shorter than record age
3. Check permissions for the purge operation
4. Review system logs for errors

### Export Failing

1. Check if the data type exists
2. Verify date range is valid
3. Reduce limit if memory issues
4. Check disk space for large exports

### Background Job Not Running

1. Check if manager is started
2. Verify no exceptions in startup
3. Check interval configuration
4. Review application logs

## Content Retention (posts, media & federated flows)

Separate from the operational-log retention described above, TX.WTF runs a
**content-retention** sweep (`txwtf.core.content_retention`) that ages out user
content and cached federated data. Policy horizons are expressed in **days**,
where `0` disables age-based expiry.

### Policy scopes

| Scope | Who sets it | What it expires |
|-------|-------------|-----------------|
| **Local public** | Admins | Public timeline posts and public media grid items older than the horizon. |
| **Private** | Each user (own content) | The user's own non-public posts and private (non-global) media. |
| **Per-peer** | Admins | Content cached from a specific origin domain, bucketed into `message` / `media` / `object` categories (Usenet-style large-flow control). Local/authoritative content is never touched by peer policy. |

Defaults (`txwtf.core.defaults`): local public post/media = `0` (off);
per-peer message = `30`, media = `14`, object = `30` days. The sweep runs on the
`content_retention` background job (`TXWTF_CONTENT_RETENTION_JOB_INTERVAL`,
default 3600s) and also invokes the federation lazy-cache TTL eviction.

### Permissions

| Permission | Allows |
|------------|--------|
| `ContentRetentionGet` | ADMIN: view local + per-peer content policy |
| `ContentRetentionSet` | ADMIN: modify local + per-peer content policy; trigger sweep |
| `ContentRetentionGetSelf` | View the current user's private content policy |
| `ContentRetentionSetSelf` | Modify the current user's private content policy |

`ContentRetentionGet/Set` are in `PermissionGroups.admin`; the `*Self` variants
are in `PermissionGroups.user`.

### API Endpoints

| Method | Path | Permission |
|--------|------|------------|
| GET | `/admin/retention/content` | `ContentRetentionGet` |
| PUT | `/admin/retention/content/local` | `ContentRetentionSet` |
| GET | `/admin/retention/content/peer/{domain}` | `ContentRetentionGet` |
| PUT | `/admin/retention/content/peer/{domain}` | `ContentRetentionSet` |
| POST | `/admin/retention/content/sweep` | `ContentRetentionSet` |
| GET | `/user/retention/private` | `ContentRetentionGetSelf` |
| PUT | `/user/retention/private` | `ContentRetentionSetSelf` |

Local body: `{"public_post_days": int, "public_media_days": int}`.
Peer body: `{"message_days": int, "media_days": int, "object_days": int}`.
Private body: `{"post_days": int, "media_days": int}`. All fields optional;
omitted fields are left unchanged.

## See Also

- [PERMISSIONS.md](PERMISSIONS.md) - Permission system documentation
- [STATISTICS.md](STATISTICS.md) - Statistics system documentation
- [ARCHITECTURE.md](ARCHITECTURE.md) - System architecture overview

