# Open Streaming Platform (OSP) Integration Analysis

> **Document Version:** 1.1  
> **Created:** February 4, 2026  
> **Updated:** February 4, 2026  
> **Status:** Verified (API Investigation Complete)  
> **Related:** CLOUD_INFRASTRUCTURE_PLAN.md

## Overview

This document analyzes the feasibility of integrating [Open Streaming Platform (OSP)](https://open-streaming-platform.readthedocs.io/) with TX.WTF for video hosting, live streaming, and media attachments.

### Goals

1. **Video as post attachments** - Users can attach videos to posts
2. **User synchronization** - TX.WTF/FreeIPA users synced to OSP
3. **Unified upload** - Videos uploaded through TX.WTF stored in OSP
4. **Native playback** - HLS.js player embedded in TX.WTF UI (not iframe)
5. **Stream pages** - Hashtag pages with embedded live streams + post feed
6. **Live notifications** - Stream start/end events via webhooks

---

## OSP Capabilities

### Features Available

| Feature | Supported | Notes |
|---------|-----------|-------|
| RTMP live streaming | ✅ | OBS, ffmpeg, etc. |
| HLS playback | ✅ | Embeddable, ~5s latency |
| WebRTC playback | ✅ | Experimental, requires OvenMediaEngine |
| Video upload | ✅ | H.264 MP4 only |
| REST API | ✅ | Swagger at `/apiv1` |
| OAuth2 SSO | ✅ | Custom OAuth2 providers supported |
| Webhooks | ✅ | Stream start/end, video posted, comments |
| Channels | ✅ | Per-user stream endpoints with stream keys |
| Protected channels | ✅ | Invite-only access |
| Chat | ✅ | XMPP-based (ejabberd) |
| Embed support | ✅ | iframe embeds available |
| Transcoding | ✅ | 1080p, 720p, 480p, 360p (CPU-intensive) |

### Webhook Triggers

- Stream start/end
- New viewer joining
- Stream upvote
- Stream metadata change
- Stream chat message
- Video posted to channel
- Video comment
- Video upvote
- Video metadata change

### Webhook Variables

```
%channelname%, %channelurl%, %channeltopic%, %channelimage%
%streamer%, %channeldescription%
%streamname%, %streamurl%, %streamtopic%, %streamimage%
%user%, %userpicture%
%videoname%, %videodate%, %videodescription%, %videotopic%
%videourl%, %videothumbnail%
%comment%
```

---

## Integration Architecture

### Option A: SSO + Webhooks + Embed (MVP)

```
┌─────────────────────────────────────────────────────────────┐
│                        TX.WTF                               │
│  ┌─────────────┐    ┌─────────────┐    ┌─────────────────┐ │
│  │   Posts     │    │  User Mgmt  │    │  OAuth Provider │ │
│  │ (w/ video   │    │             │    │  (for OSP SSO)  │ │
│  │  embeds)    │    │             │    │                 │ │
│  └──────┬──────┘    └─────────────┘    └────────┬────────┘ │
│         │                                        │          │
└─────────┼────────────────────────────────────────┼──────────┘
          │ HLS.js player                          │ OAuth2
          │                                        │
          ▼                                        ▼
┌─────────────────────────────────────────────────────────────┐
│                          OSP                                │
│  ┌─────────────┐    ┌─────────────┐    ┌─────────────────┐ │
│  │   Videos/   │    │   Channels  │    │    Webhooks     │ │
│  │   Streams   │◄───│   (RTMP)    │───►│ (notify TX.WTF) │ │
│  └─────────────┘    └─────────────┘    └─────────────────┘ │
└─────────────────────────────────────────────────────────────┘
```

**Effort: 15-25 days**

### Option B: Deep API Integration

```
┌──────────────────────────────────────────────────────────────────────┐
│                             TX.WTF                                    │
│  ┌───────────────┐  ┌─────────────┐  ┌───────────────────────────┐  │
│  │ Media Manager │  │   Post w/   │  │  Stream Page (hashtag)    │  │
│  │ (upload to    │  │   HLS.js    │  │  - HLS.js player          │  │
│  │  OSP via API) │  │   Player    │  │  - TX.WTF live chat/posts │  │
│  └───────┬───────┘  └──────┬──────┘  └─────────────┬─────────────┘  │
│          │                 │                       │                 │
│          │ API             │ HLS                   │ HLS             │
│          ▼                 ▼                       ▼                 │
│  ┌───────────────────────────────────────────────────────────────┐  │
│  │                     OSP Client Module                          │  │
│  │  - Create user/channel on registration                         │  │
│  │  - Upload video via API                                        │  │
│  │  - Get HLS stream URLs                                         │  │
│  │  - Sync channel settings                                       │  │
│  └───────────────────────────────────────────────────────────────┘  │
└──────────────────────────────────────────────────────────────────────┘
                                │ REST API
                                ▼
                    ┌───────────────────────┐
                    │         OSP           │
                    │  (runs as backend)    │
                    └───────────────────────┘
```

**Effort: 40-60 days**

---

## HLS.js Integration

### Why HLS.js Instead of iframe?

| Aspect | iframe | HLS.js |
|--------|--------|--------|
| UI consistency | ❌ External styling | ✅ Native to TX.WTF |
| Controls | ❌ OSP controls | ✅ Custom controls |
| Theming | ❌ Limited | ✅ Full control |
| Performance | ❌ Extra page load | ✅ Direct stream |
| Chat integration | ❌ Separate | ✅ Unified |
| Mobile | ⚠️ Varies | ✅ Consistent |

### HLS.js Implementation

```javascript
// TX.WTF video player component
import Hls from 'hls.js';

function createVideoPlayer(containerId, hlsUrl) {
    const video = document.createElement('video');
    video.className = 'txwtf-video-player';
    video.controls = true;
    
    if (Hls.isSupported()) {
        const hls = new Hls({
            lowLatencyMode: true,
            backBufferLength: 90,
        });
        hls.loadSource(hlsUrl);
        hls.attachMedia(video);
        hls.on(Hls.Events.MANIFEST_PARSED, () => {
            video.play();
        });
    } else if (video.canPlayType('application/vnd.apple.mpegurl')) {
        // Safari native HLS
        video.src = hlsUrl;
    }
    
    document.getElementById(containerId).appendChild(video);
    return video;
}
```

### OSP HLS URL Patterns

```
# Live stream HLS
https://osp.example.com/live/{channel_loc}/index.m3u8

# Recorded video HLS  
https://osp.example.com/videos/{video_path}/index.m3u8

# Adaptive streaming (if transcoding enabled)
https://osp.example.com/live-adapt/{channel_loc}.m3u8
```

---

## User Synchronization

### OAuth2 Provider (TX.WTF → OSP)

OSP supports custom OAuth2 providers. TX.WTF would expose:

```
# OAuth2 endpoints TX.WTF needs to implement
GET  /oauth/authorize     - Authorization page
POST /oauth/token         - Token exchange
GET  /oauth/userinfo      - User profile endpoint
```

### OSP OAuth2 Configuration

```
Authentication Type: Custom OAuth2
OAuth Provider ID: txwtf
Client ID: <generated>
Client Secret: <generated>
Access Token URL: https://tx.wtf/oauth/token
Authorize URL: https://tx.wtf/oauth/authorize
API Base URL: https://tx.wtf/oauth/
Profile Endpoint: userinfo
ID Profile Value: id
User Profile Value: username
Email Profile Value: email
```

### Account Linking Flow

1. User clicks "Login with TX.WTF" on OSP
2. Redirected to TX.WTF OAuth consent
3. TX.WTF validates credentials (local or FreeIPA)
4. Returns OAuth token to OSP
5. OSP creates/links local account
6. User can now stream/upload

---

## Video Upload Flow

### Direct Upload (User → OSP)

```
1. User logs into OSP via TX.WTF OAuth
2. User uploads video in OSP UI
3. OSP transcodes video
4. OSP sends webhook to TX.WTF
5. TX.WTF creates media reference
6. User can attach to posts
```

### Proxied Upload (User → TX.WTF → OSP)

```
1. User uploads video in TX.WTF UI
2. TX.WTF validates format (H.264 MP4)
3. TX.WTF uploads to OSP via API
4. OSP transcodes video
5. TX.WTF stores reference (OSP video ID, HLS URL)
6. User can attach to posts
```

---

## Stream Pages (Hashtag Rooms)

### Concept

A hashtag like `#gaming` can have an associated "stream room" where:
- Live stream is embedded at top
- Posts with that hashtag appear below
- TX.WTF chat runs alongside (or OSP XMPP chat embedded)

### Data Model

```python
class StreamRoom(Base):
    id: int
    hashtag_id: int  # FK to Hashtag
    osp_channel_id: str  # OSP channel UUID
    osp_stream_key: str  # For display to owner
    owner_id: int  # FK to User
    is_live: bool  # Updated via webhook
    viewer_count: int
    title: str
    description: str
    created_at: datetime
    
class StreamRoomModerator(Base):
    stream_room_id: int
    user_id: int
```

### UI Layout

```
┌─────────────────────────────────────────────────────────┐
│  #gaming - Live Stream                          [⚙️]   │
├─────────────────────────────────────────────────────────┤
│ ┌─────────────────────────────────┐ ┌─────────────────┐│
│ │                                 │ │  Live Chat      ││
│ │     HLS.js Video Player         │ │  ─────────────  ││
│ │     (stream or offline img)     │ │  user1: hello   ││
│ │                                 │ │  user2: hi!     ││
│ │                                 │ │                 ││
│ └─────────────────────────────────┘ │  [message...]   ││
│                                     └─────────────────┘│
├─────────────────────────────────────────────────────────┤
│  📝 Posts tagged #gaming                                │
│  ┌───────────────────────────────────────────────────┐ │
│  │ @user: Check out this clip! [video thumbnail]    │ │
│  └───────────────────────────────────────────────────┘ │
│  ┌───────────────────────────────────────────────────┐ │
│  │ @other: Great stream today!                       │ │
│  └───────────────────────────────────────────────────┘ │
└─────────────────────────────────────────────────────────┘
```

---

## Challenges & Mitigations

| Challenge | Severity | Mitigation |
|-----------|----------|------------|
| OSP API docs sparse | Medium | Investigate Swagger UI directly |
| H.264 MP4 only | Low | Client-side validation, server transcoding option |
| No FreeIPA in OSP | Medium | TX.WTF as OAuth2 provider |
| OSP chat is XMPP | Low | Use TX.WTF chat OR embed OSP chat |
| Stream key security | Medium | Only show to channel owner, rotate option |
| Protected stream auth | Medium | Sync invite lists or OAuth-gated access |
| CORS for HLS | Low | Configure OSP nginx for CORS headers |

---

## API Investigation Notes

> **Status:** ✅ VERIFIED - API investigation complete via live OSP instance

### OSP Docker Setup

OSP has been successfully deployed using Docker Compose with the following services:
- `osp_core` - Main Flask application (ports 80, 443)
- `osp_rtmp` - RTMP streaming server (port 1935)
- `osp_db` - MariaDB database
- `osp_redis` - Redis cache
- `osp_ejabberd` - XMPP chat server (ports 5222, 5280)
- `osp_celery` - Async task workers
- `osp_celery_beat` - Scheduled task workers

Docker setup location: `/txwtf/osp/docker-compose.yml`

### Verified API Endpoints

The Swagger API at `/apiv1` provides the following endpoints:

#### Server Namespace (`/server`)
| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| GET | `/server/` | No | Get server settings |
| GET | `/server/edges` | No | List edge servers |
| GET | `/server/rtmp` | No | List RTMP servers |
| POST | `/server/rtmp` | Admin | Add RTMP server |
| DELETE | `/server/rtmp` | Admin | Remove RTMP server |
| GET | `/server/ping` | No | Health check (returns pong) |

#### Channel Namespace (`/channel`)
| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| GET | `/channel/` | No | List all public channels |
| POST | `/channel/` | User | Create new channel |
| GET | `/channel/activeChannels` | No | List live channels |
| GET | `/channel/hubChannels` | No | List hub-enabled channels |
| GET | `/channel/authed/` | User | Get owned channels |
| POST | `/channel/search` | No | Search channels by term |
| GET | `/channel/{id}` | Optional | Get channel details |
| PUT | `/channel/{id}` | Owner | Update channel |
| DELETE | `/channel/{id}` | Owner | Delete channel |
| GET | `/channel/{id}/streams` | No | Get active streams on channel |
| GET | `/channel/{id}/invites` | Owner | Get channel invites |
| POST | `/channel/{id}/invites` | Owner | Create user invite |
| DELETE | `/channel/{id}/invites` | Owner | Delete user invite |
| GET | `/channel/{id}/restreams` | Owner | Get restream destinations |

#### Stream Namespace (`/stream`)
| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| GET | `/stream/` | No | List all active streams |
| GET | `/stream/{id}` | No | Get stream info |
| PUT | `/stream/{id}` | Owner | Update stream name/topic |
| POST | `/stream/search` | No | Search live streams |

#### Video Namespace (`/video`)
| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| GET | `/video/` | No | List all recorded videos |
| GET | `/video/{id}` | No | Get video details |
| PUT | `/video/{id}` | Owner | Update video metadata |
| DELETE | `/video/{id}` | Owner | Delete video |
| POST | `/video/search` | No | Search videos |

#### Clip Namespace (`/clip`)
| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| GET | `/clip/` | No | List all clips |
| GET | `/clip/{id}` | No | Get clip details |
| PUT | `/clip/{id}` | Owner | Update clip metadata |
| DELETE | `/clip/{id}` | Owner | Delete clip |
| POST | `/clip/search` | No | Search clips |

#### User Namespace (`/user`)
| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| GET | `/user/` | Admin | List users (admin) or get by username |
| POST | `/user/` | Admin | Create new user |
| DELETE | `/user/` | Admin | Delete user |
| GET | `/user/{username}` | No | Get public user info |
| POST | `/user/role` | Admin | Add role to user |
| DELETE | `/user/role` | Admin | Remove role from user |
| POST | `/user/search` | No | Search users |

#### Topic Namespace (`/topic`)
| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| GET | `/topic/` | No | List all topics |
| GET | `/topic/{id}` | No | Get topic details |
| POST | `/topic/search` | No | Search topics |

#### XMPP Namespace (`/xmpp`)
| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| POST | `/xmpp/auth` | No | Verify chat authentication |
| POST | `/xmpp/isuser` | No | Check if JID is valid user |

#### RTMP Namespace (`/rtmp`) - Internal Use
| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| POST | `/rtmp/stage1` | RTMP | RTMP auth stage 1 |
| POST | `/rtmp/stage2` | RTMP | RTMP auth stage 2 |
| POST | `/rtmp/streamclose` | RTMP | Close stream |
| POST | `/rtmp/reccheck` | RTMP | Recording check |
| POST | `/rtmp/recclose` | RTMP | Finalize recording |
| POST | `/rtmp/playbackauth` | RTMP | Validate playback |

### API Authentication

```
Header: X-API-KEY: <user-api-key>
```

API keys are obtained from user settings in the OSP web UI.
- **User API Key (type=1):** Can manage own channels, videos, streams
- **Admin API Key (type=2):** Can manage all resources

### User Roles

Available roles in OSP:
- `Admin` - Full system access
- `Global Chat Mod` - Moderate any chat
- `User` - Basic user
- `Streamer` - Can create channels and stream
- `Recorder` - Can record streams
- `Uploader` - Can upload videos

### HLS URL Patterns (Verified)

```
# Live stream (single quality)
/live/{channel_loc}/index.m3u8

# Live stream (adaptive, if transcoding enabled)
/live-adapt/{channel_loc}.m3u8

# Stream thumbnail
/stream-thumb/{channel_loc}.png

# Stream GIF preview
/stream-thumb/{channel_loc}.gif
```

### Important Findings

1. **No direct video upload API** - Videos must be uploaded through the OSP web UI
   - Mitigation: Implement server-side upload mimicking form submission
   - Alternative: Use OSP as stream-only, TX.WTF handles video storage

2. **Channel creation requires user API key** - Must be logged in
   - TX.WTF can auto-create channels after OAuth login

3. **Stream info includes HLS URL** - API returns ready-to-use URLs
   - Easy to embed in TX.WTF without additional URL construction

4. **User creation requires Admin API key** - Can't auto-create users via API
   - Must use OAuth2 flow for user provisioning

5. **Topics required for channels** - Channels must have a topic ID
   - TX.WTF should fetch topics or create default ones

---

## Effort Estimates

### MVP (Option A): 15-25 days

| Phase | Days |
|-------|------|
| TX.WTF OAuth2 Provider endpoints | 3-5 |
| OSP OAuth2 configuration | 1-2 |
| Webhook receiver in TX.WTF | 2-3 |
| HLS.js player component | 2-3 |
| Post video attachment UI | 2-3 |
| Stream room basic UI | 3-5 |
| Testing & integration | 2-4 |

### Full Integration (Option B): 40-60 days

| Phase | Days |
|-------|------|
| MVP phases | 15-25 |
| OSP API client module | 5-8 |
| Unified upload flow | 8-12 |
| Auto-channel creation | 3-5 |
| Advanced stream rooms | 5-7 |
| Video library management | 5-8 |
| Testing & documentation | 4-6 |

---

## Next Steps

1. ✅ Create this documentation
2. ✅ Set up OSP in Docker (`/txwtf/osp/docker-compose.yml`)
3. ✅ Investigate Swagger API at `/apiv1`
4. ✅ Update plan with actual API capabilities
5. ⏳ Add to CLOUD_INFRASTRUCTURE_PLAN.md as Part X
6. ⏳ Implement TX.WTF OAuth2 provider endpoints
7. ⏳ Build HLS.js player component for TX.WTF frontend
8. ⏳ Create OSP client module for TX.WTF backend

---

## References

- [OSP Documentation](https://open-streaming-platform.readthedocs.io/)
- [OSP GitLab Repository](https://gitlab.com/osp-group/open-streaming-platform)
- [HLS.js Documentation](https://github.com/video-dev/hls.js/)
- [nginx-rtmp-module](https://github.com/arut/nginx-rtmp-module)
