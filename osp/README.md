# Open Streaming Platform (OSP) Docker Setup

This directory contains the Docker Compose configuration to run Open Streaming Platform
for TX.WTF integration testing and development.

## Components

OSP is a self-hosted streaming platform similar to Twitch. The Docker setup includes:

| Service | Description | Port |
|---------|-------------|------|
| `osp_core` | Main OSP web application (Flask/Nginx) | 80, 443 |
| `osp_rtmp` | RTMP streaming server | 1935 |
| `osp_db` | MariaDB database | 3306 (internal) |
| `osp_redis` | Redis for async tasks | 6379 (internal) |
| `osp_ejabberd` | XMPP chat server | 5222, 5280 |
| `osp_celery` | Async task worker | - |
| `osp_celery_beat` | Scheduled task worker | - |

## Quick Start

```bash
# Start all services
cd osp
docker compose up -d

# Watch logs
docker compose logs -f osp_core

# Check status
docker compose ps
```

## First Run Setup

1. **Start the containers:**
   ```bash
   docker compose up -d
   ```

2. **Wait for initialization** (takes 1-2 minutes for database setup)

3. **Access the web interface:**
   - URL: http://localhost
   - Complete the initial setup wizard

4. **Create an admin account** during initial setup

5. **Get your API key:**
   - Log in as admin
   - Go to Settings → User Settings
   - Copy your API key from the bottom of the page

## Streaming

### Test Stream with OBS

1. Create a channel in OSP web UI
2. Get your stream key from channel settings
3. Configure OBS:
   - Server: `rtmp://localhost/stream`
   - Stream Key: `<your-stream-key>`

### HLS Playback

Live streams are available at:
- **HLS URL:** `http://localhost/live/<channel-loc>/index.m3u8`
- **Adaptive:** `http://localhost/live-adapt/<channel-loc>.m3u8`

## API Access

OSP provides a Swagger API at `/apiv1`:

- **Swagger UI:** http://localhost/apiv1
- **Authentication:** API key in `X-API-KEY` header

### Getting an API Key

1. Log in to OSP
2. Go to your user settings (click avatar → Settings)
3. API key is displayed at the bottom of the settings page

### Example API Call

```bash
curl -H "X-API-KEY: your-api-key" http://localhost/apiv1/server
```

## OAuth2 Configuration

OSP supports custom OAuth2 providers. To configure TX.WTF as an OAuth2 provider:

1. Go to Admin Panel → OAuth
2. Add custom OAuth provider with:
   - Authorization URL: `https://txwtf.example.com/oauth/authorize`
   - Token URL: `https://txwtf.example.com/oauth/token`
   - User Info URL: `https://txwtf.example.com/oauth/userinfo`

## Volumes

Data is persisted in Docker volumes:

| Volume | Contents |
|--------|----------|
| `osp-mariadb` | Database files |
| `osp-data` | Videos, images, stream recordings |
| `osp-ejabberd` | Chat history and user data |

## Troubleshooting

### Container won't start
```bash
docker compose logs osp_core
docker compose logs osp_db
```

### Database connection issues
```bash
# Restart the database
docker compose restart osp_db
# Wait 30 seconds, then restart core
docker compose restart osp_core
```

### Clear all data and start fresh
```bash
docker compose down -v
docker compose up -d
```

## Integration with TX.WTF

This OSP instance is intended for:

1. **Video Uploads** - Users upload videos through TX.WTF, stored in OSP
2. **Live Streaming** - Users stream via RTMP, embedded in TX.WTF
3. **User Sync** - TX.WTF acts as OAuth2 provider for OSP
4. **HLS.js Playback** - Native video player in TX.WTF UI (no iframes)

See [OSP_INTEGRATION_ANALYSIS.md](../docs/OSP_INTEGRATION_ANALYSIS.md) for full integration plan.
