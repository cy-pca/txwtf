# Background Jobs

TX.WTF uses a production-grade background job system designed for financial applications where reliability and auditability are critical.

## Overview

Background jobs handle periodic tasks like:
- **Statistics computation** - Aggregating exchange, transfer, API, and user metrics
- **Data retention** - Cleaning up old logs and expired data
- **Future extensibility** - The base class makes it easy to add new jobs

## Architecture

### BaseJobManager

All background jobs extend the `BaseJobManager` abstract base class, which provides:

```python
from txwtf.core.job_manager import BaseJobManager

class MyJobManager(BaseJobManager):
    def __init__(self, engine, interval_seconds=60):
        super().__init__(
            engine=engine,
            job_name="my_job",
            interval_seconds=interval_seconds,
        )
    
    async def _execute_job(self) -> Dict[str, Any]:
        # Your job logic here
        async with get_session(self._engine) as session:
            # ... do work ...
            return {"items_processed": 100}
```

### Job State Machine

Jobs progress through well-defined states:

```
STOPPED → STARTING → RUNNING ⟷ EXECUTING → STOPPING → STOPPED
                         ↓
                      ERROR
```

| State | Description |
|-------|-------------|
| `STOPPED` | Job is not running |
| `STARTING` | Job is initializing |
| `RUNNING` | Job is waiting for next execution interval |
| `EXECUTING` | Job is actively running its work |
| `STOPPING` | Job is shutting down gracefully |
| `ERROR` | Job encountered an unrecoverable error |

### Thread Safety

The job manager uses asyncio primitives to ensure thread-safe operation:

- **`_state_lock`** - Asyncio lock protecting state transitions
- **`_stop_event`** - Signals the job to stop
- **`_execution_complete_event`** - Signals current execution is done

### Graceful Shutdown

Jobs implement a robust shutdown sequence:

1. Stop event is set
2. Wait for current execution to complete (up to 30 second timeout)
3. Cancel the job task
4. Log final status with execution count

This ensures that:
- No job is killed mid-execution
- Database transactions complete properly
- Audit logs capture the final state

## Built-in Jobs

### StatsJobManager

Computes and caches system statistics every 60 seconds (default).

**Location:** `txwtf/core/jobs.py`

**Metrics computed:**
- Exchange statistics (trades, volume, pairs)
- Transfer statistics (amounts, currencies)
- API statistics (requests, response times, endpoints)
- User statistics (registrations, logins, sessions)

**Configuration:**
```python
from txwtf.core.jobs import StatsJobManager

stats_manager = StatsJobManager(
    engine=async_engine,
    interval_seconds=60,  # Run every minute
)
await stats_manager.start()
```

### RetentionJobManager

Cleans up old data based on configured retention policies.

**Location:** `txwtf/core/retention.py`

**Default retention periods:**
- Request logs: 7 days
- Request audit logs: 30 days  
- System logs: 90 days (user-triggered events: 365 days)
- Expired sessions: 30 days after expiration
- Cached statistics: 7 days

**Configuration:**
```python
from txwtf.core.retention import RetentionJobManager

retention_manager = RetentionJobManager(
    engine=async_engine,
    interval_seconds=3600,  # Run every hour
)
await retention_manager.start()
```

### UserStatusJobManager

Monitors user activity and transitions inactive users to AWAY status.

**Location:** `txwtf/core/jobs.py`

**What it does:**
- Finds all users with `ONLINE` status
- Checks if `last_activity` exceeds the configurable away timeout
- Transitions inactive users to `AWAY` status
- Emits `user_status_changed` events for real-time UI updates

**Configuration:**
```python
from txwtf.core.jobs import UserStatusJobManager

status_manager = UserStatusJobManager(
    engine=async_engine,
    interval_seconds=30,  # Check every 30 seconds
)
await status_manager.start()
```

**Settings:**
- `user-away-timeout`: Minutes of inactivity before AWAY (default: 60)
- `activity-excluded-endpoints`: API paths excluded from activity tracking

### EmojiImageCopyJobManager

Copies custom emoji images that are still only on another server into this
instance's storage, so `GET /social/emojis/{id}/image` serves them itself (see
[Custom Emoji Shortcodes](POSTS_AND_FEED.md#custom-emoji-shortcodes)).

**Location:** `txwtf/core/jobs.py`

**What it does:**
- Runs 30 seconds after every start, so each deploy copies whatever an older
  release left off-site (such as a Slack import from before tx.wtf kept copies)
  on every instance, with nobody running `txwtf copy-emoji-images` by hand
- Then runs hourly, for emojis made from a link since
- Copied emojis are never selected again, so a run with nothing to do is one
  query. An emoji that failed is retried on the next run, and each failure is
  logged with its reason and source URL
- Runs only on the cluster leader. It starts after the storage backend, and
  skips a run if storage isn't initialized

**Configuration:** the app's lifespan creates it (as `app._emoji_copy_job`, not a
module global) when background jobs are enabled.
`TXWTF_EMOJI_COPY_JOB_INTERVAL` sets the interval in seconds (default 3600).

### FreeIPASyncJobManager

Makes FreeIPA match txwtf: the users, mapped groups, SSH keys, hosts and
per-machine HBAC and sudo rules txwtf owns there ([FREEIPA.md](FREEIPA.md)).

**Location:** `txwtf/core/jobs.py`; the reconcile is `txwtf/core/freeipa_sync.py`

**What it does:**
- Runs a full reconcile a minute after start, then every 15 minutes. A run that
  finds nothing to change makes a few reads and no writes
- Does nothing while `freeipa.enabled` is off or the connection is not
  configured (`{"ran": false, "reason": "freeipa_disabled"}`)
- FreeIPA being unreachable, or refusing the service account, ends the run and
  is reported in its data (`ran: false`, `reason`), not raised, so the job keeps
  its schedule
- Commits are reconciled a moment after they land, outside the job: the
  lifespan installs SQLAlchemy session hooks that collect the users and groups
  a commit touched (memberships, a user's name, email or `enabled`, SSH keys)
  and reconcile just those two seconds later. The job is the backstop for
  anything they miss
- Runs only on the cluster leader

**Configuration:** the app's lifespan creates it (as `app._freeipa_sync_job`)
when background jobs are enabled. `TXWTF_FREEIPA_SYNC_JOB_INTERVAL` sets the
interval in seconds (default 900). `POST /admin/freeipa/sync` runs one now.

## Event Logging

Jobs emit events for observability:

| Event Code | When Emitted |
|------------|--------------|
| `JobStarted` | Job begins execution |
| `JobCompleted` | Job finishes successfully |
| `JobFailed` | Job encounters an error |

These events are:
1. Logged to the `SystemLog` table for audit
2. Emitted via the event bus for real-time subscribers
3. Available via WebSocket for live dashboards

## API Integration

Jobs start automatically with the FastAPI application via the lifespan handler:

```python
# In txwtf/api/__init__.py
@asynccontextmanager
async def lifespan(app: FastAPI):
    # Start background jobs
    stats_job = StatsJobManager(engine=engine)
    retention_job = RetentionJobManager(engine=engine)
    
    await stats_job.start()
    await retention_job.start()
    
    yield
    
    # Graceful shutdown
    await stats_job.stop()
    await retention_job.stop()
```

## Error Handling

### Automatic Recovery

Jobs continue running after individual execution failures:
- Errors are logged with full tracebacks
- Next execution proceeds on schedule
- Consecutive failure count is tracked

### Manual Intervention

For persistent errors, jobs can be stopped and restarted:

```python
# Stop a problematic job
await stats_job.stop()

# Investigate and fix the issue
# ...

# Restart
await stats_job.start()
```

### Getting Status

```python
status = stats_job.get_status()
# Returns:
# {
#     "job_name": "stats",
#     "state": "running",
#     "running": True,
#     "execution_count": 42,
#     "success_count": 41,
#     "failure_count": 1,
#     "last_execution": {...},
#     "interval_seconds": 60,
#     "uptime_seconds": 2520.5
# }
```

## Creating Custom Jobs

1. Extend `BaseJobManager`:

```python
from txwtf.core.job_manager import BaseJobManager
from txwtf.core.db import get_session

class AlertJobManager(BaseJobManager):
    """Check for conditions that require alerts."""
    
    def __init__(self, engine, interval_seconds=300):
        super().__init__(
            engine=engine,
            job_name="alerts",
            interval_seconds=interval_seconds,
        )
    
    async def _execute_job(self) -> Dict[str, Any]:
        """Check alert conditions and send notifications."""
        alerts_sent = 0
        
        async with get_session(self._engine) as session:
            # Check for low balance accounts
            # Check for suspicious activity
            # Send notifications
            pass
        
        return {"alerts_sent": alerts_sent}
```

2. Register in the API lifespan:

```python
alert_job = AlertJobManager(engine=engine)
await alert_job.start()
```

3. Add to the shutdown sequence:

```python
await alert_job.stop()
```

## Testing

Jobs are designed to be testable:

```python
import pytest
from txwtf.core.jobs import StatsJobManager

@pytest.fixture
async def stats_job(async_engine):
    job = StatsJobManager(engine=async_engine, interval_seconds=1)
    yield job
    if job.is_running:
        await job.stop()

async def test_stats_job_executes(stats_job):
    await stats_job.start()
    
    # Wait for at least one execution
    await asyncio.sleep(2)
    
    status = stats_job.get_status()
    assert status["execution_count"] >= 1
    assert status["state"] == "running"
```

## Best Practices

1. **Keep executions fast** - Jobs should complete in seconds, not minutes
2. **Use transactions** - Wrap database operations in sessions
3. **Log liberally** - Include context for debugging
4. **Handle failures gracefully** - Individual failures shouldn't crash the job
5. **Test with realistic data** - Use integration tests with PostgreSQL/Redis

## Monitoring

Monitor job health via:

1. **System logs** - Query `SystemLog` for job events
2. **WebSocket events** - Subscribe to job status updates
3. **Status endpoint** - GET `/api/admin/jobs` for current state
4. **Metrics** - Execution counts, durations, failure rates

## Troubleshooting

### Job not starting

Check:
- Engine is valid and connected
- No other instance holding the lock
- Sufficient permissions for database operations

### Job stuck in EXECUTING

The 30-second shutdown timeout prevents indefinite hangs:
- Check logs for the executing query
- Look for database deadlocks
- Consider adding query timeouts

### High failure rate

Investigate:
- Database connection issues
- Schema changes without migration
- Resource exhaustion (memory, connections)
