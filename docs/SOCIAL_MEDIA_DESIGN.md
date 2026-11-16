# TX.WTF Social Media Feature Documentation

## Executive Summary

This document describes the Twitter-style social media functionality in TX.WTF. The system provides hierarchical message posting, reactions (likes), hashtags with ownership, mentions, direct messages, file attachments, and a real-time feed UI.

> **Monetization & ranked feed:** Tipping, paid/locked posts, disappearing posts, the dislike/scoring system, the ranked feed algorithm, paid promotions, per-post analytics, deleted/expired post tombstones, and the DM monetization features (paid/disappearing messages, reactions, group management) build on the foundation described here and are documented separately in [Posts, Feed & Monetization](POSTS_AND_FEED.md).

## Implementation Status

| Phase | Component | Status | Target Files |
|-------|-----------|--------|--------------|
| 1 | Core Data Models | ✅ Complete | `txwtf/core/model.py`, `txwtf/core/social.py` |
| 2 | Core Business Logic | ✅ Complete | `txwtf/core/social.py` |
| 3 | API Endpoints | ✅ Complete | `txwtf/api/social.py` |
| 4 | API Request/Response Models | ✅ Complete | `txwtf/api/social.py` |
| 5 | Client SDK | ✅ Complete | `txwtf/client/txwtf_client.py` |
| 6 | Database Schema | ✅ Complete | Auto-generated via SQLModel |
| 7 | Event Integration | ✅ Complete | `txwtf/core/events.py` |
| 8 | Frontend UI | ✅ Complete | `txwtf/static/` |
| 9 | Tests | ✅ Complete | `tests/test_social.py` |
| 10 | Test Data Generation | ✅ Complete | `txwtf/simulation/__init__.py` |
| 11 | User Status System | ✅ Complete | `txwtf/core/__init__.py`, `txwtf/core/jobs.py`, `txwtf/api/__init__.py` |

---

## 1. Overview

### 1.1 Features

| Feature | Description |
|---------|-------------|
| **Posts** | Hierarchical posts with replies and reposts, 4096 character limit |
| **Reactions/Likes** | Emoji-based reactions on posts (default: heart) |
| **Hashtags** | Content tagging with ownership and pinned posts |
| **Mentions** | @username mentions with notifications |
| **Attachments** | File attachments (images, video, audio, documents) |
| **Direct Messages** | Private messages to users or groups |
| **Post Visibility** | Public, followers-only, group, or private posts |
| **Follower System** | Follow/unfollow users |
| **Timeline Feeds** | Home timeline, public timeline, user timeline, hashtag feed |
| **Real-time Updates** | WebSocket-based live post updates |
| **User Status** | Online/Offline/Away/Busy/DND/Invisible presence indicators |

### 1.2 Architecture

```
┌─────────────────────────────────────────────────────────────────────┐
│                    Frontend (txwtf/static/)                          │
│  ┌─────────────────┐  ┌─────────────────┐  ┌─────────────────────┐ │
│  │   Feed View     │  │   Post Compose  │  │   Hashtag Feed      │ │
│  │   (Timeline)    │  │   (With attach) │  │   (With pinned)     │ │
│  └─────────────────┘  └─────────────────┘  └─────────────────────┘ │
│                              │ WebSocket + REST                      │
└──────────────────────────────┼───────────────────────────────────────┘
                               ▼
┌─────────────────────────────────────────────────────────────────────┐
│                    API Layer (txwtf/api/)                            │
│  ┌─────────────────────────────────────────────────────────────┐   │
│  │                    FastAPI Routers                           │   │
│  │  /social/posts, /social/timeline/*, /social/tags/*          │   │
│  │  /social/follow, /social/files, /social/conversations       │   │
│  └─────────────────────────────────────────────────────────────┘   │
└──────────────────────────────┼──────────────────────────────────────┘
                               ▼
┌─────────────────────────────────────────────────────────────────────┐
│                    Core Layer (txwtf/core/)                          │
│  ┌─────────────────────────────────────────────────────────────┐   │
│  │  social.py - Business logic for posts, reactions, follows   │   │
│  │  model.py - Post, Reaction, Tag, Follow, Conversation, etc. │   │
│  │  events.py - Event emission for real-time updates           │   │
│  └─────────────────────────────────────────────────────────────┘   │
└─────────────────────────────────────────────────────────────────────┘
```

---

## 2. Key Features

### 2.1 Post Display and Threading

Posts are displayed in a single-column feed format. The display logic works as follows:

- **Public Feed**: Shows all public posts with no parent (top-level posts), sorted by newest first
- **Home Feed**: Shows posts from users you follow, including top-level posts only
- **User Feed**: Shows all posts by a specific user
- **Hashtag Feed**: Shows all posts containing a specific hashtag

**Thread Display**:
- Clicking on any post opens the Post Detail view
- The Post Detail shows the selected post followed by its immediate replies (newest first)
- Clicking on any reply in the list opens that reply's detail view with its own replies
- This creates a browsable tree structure without deeply nested UI

### 2.2 Hashtag Ownership

Hashtags have an ownership model for community management:

- **Creation**: The first user to create a post with a new hashtag becomes its owner
- **Owner Privileges**:
  - Set/update the hashtag description (shown at top of hashtag feed)
  - Pin a post to the top of the hashtag feed
- **Transfer**: Owners can transfer ownership to another user or to a group
- **Group Ownership**: When owned by a group, any group member can edit description/pin

### 2.3 File Attachments

Posts support file attachments with smart media handling:

- **Images**: Displayed inline, click to open full-size lightbox
- **Video**: Embedded player with controls
- **Audio**: Embedded audio player with controls
- **Documents**: Download link with file type icon
- **Size Limit**: 10MB per file
- **Supported Types**: image/*, video/*, audio/*, PDF, DOC, TXT

### 2.4 Post Visibility

Posts can have different visibility levels:

| Visibility | Icon | Description |
|------------|------|-------------|
| `public` | 🌐 | Visible to everyone, appears in public feeds |
| `followers` | 👥 | Only visible to your followers |
| `group` | 🔒 | Only visible to members of a specific group |
| `private` | 🔐 | Only visible to you (draft/personal notes) |
| `unlisted` | 👁️ | Not in public feeds but accessible via direct link |

---

## 3. API Endpoints

### 3.1 Timeline Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/social/timeline/public` | GET | Get public timeline (top-level posts) |
| `/social/timeline/home` | GET | Get home ("Following") timeline: posts from followed users + own posts only |
| `/social/timeline/user/{user_id}` | GET | Get posts by a specific user |
| `/social/timeline/tag/{tag_name}` | GET | Get posts with a specific hashtag |

### 3.2 Post Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/social/posts` | POST | Create a new post |
| `/social/posts/{post_id}` | GET | Get a specific post |
| `/social/posts/{post_id}` | DELETE | Delete a post |
| `/social/posts/{post_id}/replies` | GET | Get replies to a post |
| `/social/posts/{post_id}/reactions` | POST | Add reaction to a post |
| `/social/posts/{post_id}/reactions/{emoji}` | DELETE | Remove reaction |

### 3.3 Tag Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/social/tags/{tag_id}` | PUT | Update tag description/pinned post (omit `pinned_post_id` to keep the pin, send `null` to unpin) |
| `/social/tags/{tag_id}/transfer` | POST | Transfer tag ownership |

### 3.4 Follow Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/social/follow` | POST | Follow a user |
| `/social/follow/{user_id}` | DELETE | Unfollow a user |
| `/social/followers/{user_id}` | GET | Get user's followers |
| `/social/following/{user_id}` | GET | Get users followed by user |

### 3.5 File Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/social/files` | POST | Upload a file (multipart) |
| `/social/files/{file_id}` | GET | Get file metadata |

---

## 4. Frontend UI

### 4.1 Feed Screen

The main feed screen (`#screen-feed`) contains:

- **Post Composer**: Avatar, textarea, attachment button, visibility selector, submit button
- **Feed Tabs**: Toggle between "Public" and "Following"
- **Post Cards**: List of posts with actions (like, reply, repost)
- **Load More**: Button to fetch older posts

### 4.2 Hashtag Screen

The hashtag screen (`#screen-hashtag`) contains:

- **Header**: Hashtag name, description, post count
- **Owner Controls**: Edit description (visible to owner only)
- **Pinned Post**: Shown at top if set by owner
- **Post List**: All posts with this hashtag

### 4.3 Post Detail Modal

The post detail modal shows:

- **Main Post**: Full post card
- **Reply Composer**: Quick reply input
- **Replies List**: All direct replies, newest first

### 4.4 Theme Compliance

All social UI elements use CSS custom properties for theming:
- `--theme-primary`, `--theme-surface`, `--theme-text-primary`, etc.
- Posts, cards, and buttons adapt to light/dark themes

---

## 5. Test Data Generation

The simulation module can generate test social data:

```bash
# Generate with default 50 posts
txwtf generate-data

# Generate with more posts
txwtf generate-data --num-posts=200

# Disable social posts
txwtf generate-data --no-social
```

Generated posts include:
- Random selection of users as authors
- Various content templates with hashtags
- @mentions to other users (20% of posts)
- File attachments (20% of posts by default)
- Replies to posts (30% of posts get replies)

---

## 6. Data Models

### 2.1 Core Models (txwtf/core/model.py)

The following SQLModel classes will be added to `txwtf/core/model.py`:

#### 2.1.1 Post Visibility Enum

```python
class PostVisibility(str, PyEnum):
    """Post visibility options."""
    PUBLIC = "public"           # Visible to everyone
    FOLLOWERS = "followers"     # Visible to followers only
    GROUP = "group"             # Visible to specific group(s)
    PRIVATE = "private"         # Direct message / private post
    UNLISTED = "unlisted"       # Not shown in public feeds but accessible via link
```

#### 2.1.2 Post Model

```python
class Post(SystemObject, table=True):
    """
    A social media post (tweet-equivalent).
    
    Supports hierarchical threading via reply_to_id and repost_id.
    """
    # Author
    user_id: int = Field(foreign_key="user.id", index=True)
    
    # Content
    content: str = Field(sa_type=String(4096), max_length=4096)  # Raw markdown
    content_html: Optional[str] = Field(default=None, sa_type=String(8192), max_length=8192)  # Rendered HTML
    
    # Visibility
    visibility: PostVisibility = Field(default=PostVisibility.PUBLIC)
    
    # Threading
    reply_to_id: Optional[int] = Field(default=None, foreign_key="post.id", index=True)
    repost_id: Optional[int] = Field(default=None, foreign_key="post.id", index=True)
    thread_root_id: Optional[int] = Field(default=None, foreign_key="post.id", index=True)  # Root of thread
    
    # Group visibility (when visibility=GROUP)
    visible_to_group_id: Optional[int] = Field(default=None, foreign_key="group.id")
    
    # Soft delete
    deleted: bool = Field(default=False, index=True)
    deleted_at: Optional[datetime] = Field(default=None)
    
    # Denormalized counts for performance
    reply_count: int = Field(default=0)
    repost_count: int = Field(default=0)
    reaction_count: int = Field(default=0)
    view_count: int = Field(default=0)
    
    # Timestamps
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now(), index=True))
    updated_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now()))
```

#### 2.1.3 Emoji Model

```python
class Emoji(SystemObject, table=True):
    """
    Custom emoji for reactions.
    """
    name: str = Field(sa_type=String(64), max_length=64, unique=True, index=True)  # :emoji_name:
    shortcode: str = Field(sa_type=String(64), max_length=64, unique=True)  # Short identifier
    url: Optional[str] = Field(default=None, sa_type=String(1024), max_length=1024)  # Custom image URL
    unicode: Optional[str] = Field(default=None, sa_type=String(16), max_length=16)  # Unicode emoji
    description: Optional[str] = Field(default=None, sa_type=String(256), max_length=256)
    added_by_user_id: int = Field(foreign_key="user.id")
    enabled: bool = Field(default=True)
    
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now()))
    updated_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now()))
```

#### 2.1.4 Reaction Model

```python
class Reaction(SystemObject, table=True):
    """
    A reaction (like) on a post.
    
    Users can react with different emojis. The standard "like" is the heart emoji.
    """
    __table_args__ = (
        UniqueConstraint('user_id', 'post_id', 'emoji_id', name='uix_user_post_emoji'),
    )
    
    user_id: int = Field(foreign_key="user.id", index=True)
    post_id: int = Field(foreign_key="post.id", index=True)
    emoji_id: int = Field(foreign_key="emoji.id", index=True)
    
    deleted: bool = Field(default=False)
    
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now()))
```

#### 2.1.5 Tag Model (Hashtag Definition)

```python
class Tag(SystemObject, table=True):
    """
    A hashtag definition.
    
    Tags are created when first used in a post.
    """
    name: str = Field(sa_type=String(128), max_length=128, unique=True, index=True)  # Without # prefix
    slug: str = Field(sa_type=String(128), max_length=128, unique=True, index=True)  # URL-safe version
    description: Optional[str] = Field(default=None, sa_type=String(512), max_length=512)
    created_by_user_id: int = Field(foreign_key="user.id")
    
    # Denormalized counts
    post_count: int = Field(default=0)
    
    # Timestamps
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now()))
    last_used_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now()))
```

#### 2.1.6 PostTag Model (Hashtag Association)

```python
class PostTag(SystemObject, table=True):
    """
    Association between posts and hashtags.
    """
    __table_args__ = (
        UniqueConstraint('post_id', 'tag_id', name='uix_post_tag'),
    )
    
    post_id: int = Field(foreign_key="post.id", index=True)
    tag_id: int = Field(foreign_key="tag.id", index=True)
    
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now()))
```

#### 2.1.7 Mention Model

```python
class Mention(SystemObject, table=True):
    """
    A @mention of a user in a post.
    """
    __table_args__ = (
        UniqueConstraint('post_id', 'user_id', name='uix_post_mention'),
    )
    
    post_id: int = Field(foreign_key="post.id", index=True)
    user_id: int = Field(foreign_key="user.id", index=True)  # Mentioned user
    
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now()))
```

#### 2.1.8 Follow Model

```python
class Follow(SystemObject, table=True):
    """
    User follow relationship.
    """
    __table_args__ = (
        UniqueConstraint('follower_id', 'following_id', name='uix_follow'),
    )
    
    follower_id: int = Field(foreign_key="user.id", index=True)   # User doing the following
    following_id: int = Field(foreign_key="user.id", index=True)  # User being followed
    
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now()))
```

#### 2.1.9 PostView Model (Analytics)

```python
class PostView(SystemObject, table=True):
    """
    Tracks individual post views for analytics.
    """
    post_id: int = Field(foreign_key="post.id", index=True)
    viewer_user_id: Optional[int] = Field(default=None, foreign_key="user.id")  # None for anonymous
    
    # Client tracking (inherited from ClientTracking mixin would be ideal)
    referrer: Optional[str] = Field(default=None, sa_type=String(512), max_length=512)
    user_agent: Optional[str] = Field(default=None, sa_type=String(512), max_length=512)
    remote_addr: Optional[str] = Field(default=None, sa_type=String(256), max_length=256)
    
    viewed_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now(), index=True))
```

#### 2.1.10 Conversation Model (Direct Messages)

```python
class Conversation(SystemObject, table=True):
    """
    A direct message conversation between users.
    
    Can be 1:1 or group conversations.
    """
    name: Optional[str] = Field(default=None, sa_type=String(256), max_length=256)  # For group DMs
    is_group: bool = Field(default=False)
    
    # For 1:1 conversations, store both participants for easy querying
    participant_1_id: Optional[int] = Field(default=None, foreign_key="user.id", index=True)
    participant_2_id: Optional[int] = Field(default=None, foreign_key="user.id", index=True)
    
    # Creator (for group conversations)
    creator_id: int = Field(foreign_key="user.id")
    
    # Last activity for sorting
    last_message_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime(timezone=True)))
    
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now()))
```

#### 2.1.11 ConversationParticipant Model

```python
class ConversationParticipant(SystemObject, table=True):
    """
    Participant in a conversation.
    """
    __table_args__ = (
        UniqueConstraint('conversation_id', 'user_id', name='uix_conversation_participant'),
    )
    
    conversation_id: int = Field(foreign_key="conversation.id", index=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    
    # Read status
    last_read_at: Optional[datetime] = Field(default=None)
    unread_count: int = Field(default=0)
    
    # Settings
    muted: bool = Field(default=False)
    left_at: Optional[datetime] = Field(default=None)  # For group DMs - user left
    
    joined_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now()))
```

#### 2.1.12 DirectMessage Model

```python
class DirectMessage(SystemObject, table=True):
    """
    A direct message in a conversation.
    """
    conversation_id: int = Field(foreign_key="conversation.id", index=True)
    sender_id: int = Field(foreign_key="user.id", index=True)
    
    content: str = Field(sa_type=String(4096), max_length=4096)
    content_html: Optional[str] = Field(default=None, sa_type=String(8192), max_length=8192)
    
    # Soft delete
    deleted: bool = Field(default=False)
    deleted_at: Optional[datetime] = Field(default=None)
    
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now(), index=True))
    updated_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now()))
```

#### 2.1.13 UserFile Model (Attachments)

```python
class UserFile(SystemObject, table=True):
    """
    User-uploaded file.
    """
    user_id: int = Field(foreign_key="user.id", index=True)
    
    name: str = Field(sa_type=String(256), max_length=256)
    file_path: str = Field(sa_type=String(512), max_length=512)  # Relative to upload dir
    preview_path: Optional[str] = Field(default=None, sa_type=String(512), max_length=512)
    mime_type: Optional[str] = Field(default=None, sa_type=String(128), max_length=128)
    file_size: int = Field(default=0)
    
    description: Optional[str] = Field(default=None, sa_type=String(1024), max_length=1024)
    
    # Soft delete
    deleted: bool = Field(default=False)
    
    # Stats
    view_count: int = Field(default=0)
    
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now()))
```

#### 2.1.14 PostAttachment Model

```python
class PostAttachment(SystemObject, table=True):
    """
    Association between posts and file attachments.
    """
    __table_args__ = (
        UniqueConstraint('post_id', 'user_file_id', name='uix_post_attachment'),
    )
    
    post_id: int = Field(foreign_key="post.id", index=True)
    user_file_id: int = Field(foreign_key="userfile.id", index=True)
    display_order: int = Field(default=0)
    
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now()))
```

---

## 3. Core Business Logic

### 3.1 New Module: txwtf/core/social.py

A new module `txwtf/core/social.py` will contain all social media business logic:

```python
"""
Social media functionality for TX.WTF.

This module provides functions for creating posts, reactions,
hashtags, mentions, follows, and direct messages.
"""

from datetime import datetime
from typing import List, Optional, Tuple
import re

from sqlmodel import select, Session, func
from sqlalchemy.exc import IntegrityError

from txwtf.core.model import (
    Post, PostVisibility, Reaction, Emoji,
    Tag, PostTag, Mention, Follow, PostView,
    Conversation, ConversationParticipant, DirectMessage,
    UserFile, PostAttachment, User
)
from txwtf.core.events import EventBus, TxEvent, EventType, EventCategory
```

### 3.2 Key Functions

#### 3.2.1 Post Management

```python
def create_post(
    session: Session,
    user_id: int,
    content: str,
    visibility: PostVisibility = PostVisibility.PUBLIC,
    reply_to_id: Optional[int] = None,
    repost_id: Optional[int] = None,
    visible_to_group_id: Optional[int] = None,
    attachment_ids: Optional[List[int]] = None,
    event_bus: Optional[EventBus] = None,
) -> Post:
    """
    Create a new post.
    
    - Parses content for #hashtags and @mentions
    - Renders markdown to HTML
    - Creates hashtag and mention associations
    - Updates parent post counts
    - Emits events for real-time updates
    """
    pass

def get_post(
    session: Session,
    post_id: int,
    viewer_user_id: Optional[int] = None,
) -> Optional[Post]:
    """Get a post by ID, checking visibility permissions."""
    pass

def delete_post(
    session: Session,
    post_id: int,
    user_id: int,
    event_bus: Optional[EventBus] = None,
) -> bool:
    """Soft delete a post (only owner or admin can delete)."""
    pass

def get_thread(
    session: Session,
    post_id: int,
    viewer_user_id: Optional[int] = None,
) -> List[Post]:
    """Get full thread of replies for a post."""
    pass
```

#### 3.2.2 Reaction Management

```python
def add_reaction(
    session: Session,
    user_id: int,
    post_id: int,
    emoji_name: str = "heart",
    event_bus: Optional[EventBus] = None,
) -> Reaction:
    """Add a reaction to a post."""
    pass

def remove_reaction(
    session: Session,
    user_id: int,
    post_id: int,
    emoji_name: str = "heart",
    event_bus: Optional[EventBus] = None,
) -> bool:
    """Remove a reaction from a post."""
    pass

def get_post_reactions(
    session: Session,
    post_id: int,
) -> List[Tuple[Emoji, int]]:
    """Get reaction counts by emoji for a post."""
    pass
```

#### 3.2.3 Hashtag Operations

```python
def scrape_hashtags(content: str) -> List[str]:
    """Extract hashtags from content."""
    pattern = r'#([a-zA-Z][a-zA-Z0-9_]{0,127})'
    return list(set(re.findall(pattern, content)))

def get_tag_feed(
    session: Session,
    tag_name: str,
    viewer_user_id: Optional[int] = None,
    limit: int = 50,
    offset: int = 0,
) -> Tuple[List[Post], int]:
    """Get posts for a hashtag with pagination."""
    pass

def get_trending_tags(
    session: Session,
    limit: int = 10,
    hours: int = 24,
) -> List[Tuple[Tag, int]]:
    """Get trending hashtags based on recent post count."""
    pass
```

#### 3.2.4 Mention Operations

```python
def scrape_mentions(content: str) -> List[str]:
    """Extract @mentions from content."""
    pattern = r'@([a-zA-Z][a-zA-Z0-9_]{0,127})'
    return list(set(re.findall(pattern, content)))

def get_user_mentions(
    session: Session,
    user_id: int,
    limit: int = 50,
    offset: int = 0,
) -> Tuple[List[Post], int]:
    """Get posts where user was mentioned."""
    pass
```

#### 3.2.5 Follow Management

```python
def follow_user(
    session: Session,
    follower_id: int,
    following_id: int,
    event_bus: Optional[EventBus] = None,
) -> Follow:
    """Follow a user."""
    pass

def unfollow_user(
    session: Session,
    follower_id: int,
    following_id: int,
    event_bus: Optional[EventBus] = None,
) -> bool:
    """Unfollow a user."""
    pass

def get_followers(
    session: Session,
    user_id: int,
    limit: int = 50,
    offset: int = 0,
) -> Tuple[List[User], int]:
    """Get users following this user."""
    pass

def get_following(
    session: Session,
    user_id: int,
    limit: int = 50,
    offset: int = 0,
) -> Tuple[List[User], int]:
    """Get users this user follows."""
    pass
```

#### 3.2.6 Timeline/Feed Operations

```python
def get_home_timeline(
    session: Session,
    user_id: int,
    limit: int = 50,
    before_id: Optional[int] = None,
    after_id: Optional[int] = None,
) -> List[Post]:
    """
    Get home ("Following") timeline for a user.
    
    Following-only (issue #10). Includes:
    - Posts from followed users (public + followers-only; private only
      when the follow is mutual; unlisted never)
    - User's own posts (any visibility)
    
    Empty when the user follows nobody. Public posts from everyone else
    live in get_public_timeline().
    """
    pass

def get_user_timeline(
    session: Session,
    user_id: int,
    viewer_user_id: Optional[int] = None,
    include_replies: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> Tuple[List[Post], int]:
    """Get timeline for a specific user's profile."""
    pass

def get_public_timeline(
    session: Session,
    limit: int = 50,
    before_id: Optional[int] = None,
) -> List[Post]:
    """Get public timeline of all public posts."""
    pass
```

#### 3.2.7 Direct Message Operations

```python
def get_or_create_conversation(
    session: Session,
    user_id: int,
    other_user_id: int,
) -> Conversation:
    """Get or create a 1:1 conversation."""
    pass

def create_group_conversation(
    session: Session,
    creator_id: int,
    participant_ids: List[int],
    name: Optional[str] = None,
) -> Conversation:
    """Create a group DM conversation."""
    pass

def send_direct_message(
    session: Session,
    conversation_id: int,
    sender_id: int,
    content: str,
    event_bus: Optional[EventBus] = None,
) -> DirectMessage:
    """Send a direct message."""
    pass

def get_conversations(
    session: Session,
    user_id: int,
    limit: int = 50,
    offset: int = 0,
) -> Tuple[List[Conversation], int]:
    """Get user's conversations sorted by last activity."""
    pass

def get_conversation_messages(
    session: Session,
    conversation_id: int,
    user_id: int,
    limit: int = 50,
    before_id: Optional[int] = None,
) -> List[DirectMessage]:
    """Get messages in a conversation."""
    pass

def mark_conversation_read(
    session: Session,
    conversation_id: int,
    user_id: int,
) -> None:
    """Mark a conversation as read."""
    pass
```

---

## 4. API Endpoints

### 4.1 New Router: txwtf/api/social.py

#### 4.1.1 Post Endpoints

| Method | Endpoint | Description | Permission |
|--------|----------|-------------|------------|
| `POST` | `/social/post` | Create a new post | Authenticated |
| `GET` | `/social/post/{post_id}` | Get a post by ID | Public/Auth based on visibility |
| `DELETE` | `/social/post/{post_id}` | Delete a post | Owner or Admin |
| `GET` | `/social/post/{post_id}/thread` | Get thread for a post | Public/Auth |
| `GET` | `/social/post/{post_id}/replies` | Get replies to a post | Public/Auth |
| `GET` | `/social/post/{post_id}/reposts` | Get reposts of a post | Public/Auth |

#### 4.1.2 Reaction Endpoints

| Method | Endpoint | Description | Permission |
|--------|----------|-------------|------------|
| `POST` | `/social/post/{post_id}/react` | Add reaction | Authenticated |
| `DELETE` | `/social/post/{post_id}/react/{emoji}` | Remove reaction | Authenticated |
| `GET` | `/social/post/{post_id}/reactions` | Get reactions | Public |

#### 4.1.3 Timeline Endpoints

| Method | Endpoint | Description | Permission |
|--------|----------|-------------|------------|
| `GET` | `/social/timeline/home` | Home ("Following") timeline: followed users + self only | Authenticated |
| `GET` | `/social/timeline/public` | Public timeline | Public |
| `GET` | `/social/timeline/user/{user_id}` | User timeline | Public/Auth |
| `GET` | `/social/timeline/mentions` | Mentions timeline | Authenticated |

#### 4.1.4 Hashtag Endpoints

| Method | Endpoint | Description | Permission |
|--------|----------|-------------|------------|
| `GET` | `/social/hashtag/{name}` | Get posts for hashtag | Public |
| `GET` | `/social/hashtag/trending` | Get trending hashtags | Public |
| `GET` | `/social/hashtag/all` | List all hashtags | Public |

#### 4.1.5 Follow Endpoints

| Method | Endpoint | Description | Permission |
|--------|----------|-------------|------------|
| `POST` | `/social/follow/{user_id}` | Follow a user | Authenticated |
| `DELETE` | `/social/follow/{user_id}` | Unfollow a user | Authenticated |
| `GET` | `/social/followers/{user_id}` | Get followers | Public |
| `GET` | `/social/following/{user_id}` | Get following | Public |
| `GET` | `/social/follow/check/{user_id}` | Check if following | Authenticated |

#### 4.1.6 Direct Message Endpoints

| Method | Endpoint | Description | Permission |
|--------|----------|-------------|------------|
| `GET` | `/social/dm/conversations` | List conversations | Authenticated |
| `POST` | `/social/dm/conversation` | Create conversation | Authenticated |
| `GET` | `/social/dm/conversation/{id}` | Get conversation | Authenticated (participant) |
| `POST` | `/social/dm/conversation/{id}/message` | Send message | Authenticated (participant) |
| `GET` | `/social/dm/conversation/{id}/messages` | Get messages | Authenticated (participant) |
| `POST` | `/social/dm/conversation/{id}/read` | Mark as read | Authenticated (participant) |

### 4.2 API Request/Response Models

Add to `txwtf/api/model.py`:

```python
# Post Models
class PostCreateReq(SQLModel):
    content: str = Field(max_length=4096)
    visibility: PostVisibility = PostVisibility.PUBLIC
    reply_to_id: Optional[int] = None
    repost_id: Optional[int] = None
    visible_to_group_id: Optional[int] = None
    attachment_ids: Optional[List[int]] = None

class PostResponse(SQLModel):
    id: int
    user_id: int
    username: str
    user_name: str
    user_avatar_url: Optional[str]
    content: str
    content_html: str
    visibility: PostVisibility
    reply_to_id: Optional[int]
    repost_id: Optional[int]
    reply_count: int
    repost_count: int
    reaction_count: int
    view_count: int
    created_at: datetime
    reactions: Optional[List[ReactionSummary]] = None
    user_reacted: Optional[bool] = None  # For current user
    repost: Optional['PostResponse'] = None  # Embedded repost
    attachments: Optional[List[AttachmentResponse]] = None
    link_previews: Optional[List[LinkPreviewResponse]] = None  # OpenGraph previews

class LinkPreviewResponse(SQLModel):
    """OpenGraph metadata for links in posts."""
    url: str                        # Original URL
    short_url: str                  # Shortened URL (e.g., "https://tx.wtf/l/abc123")
    short_code: str                 # Short code (e.g., "abc123")
    title: Optional[str]            # OpenGraph title
    description: Optional[str]      # OpenGraph description
    image_url: Optional[str]        # OpenGraph image URL
    site_name: Optional[str]        # OpenGraph site name
    domain: str                     # Domain of original URL

class ReactionSummary(SQLModel):
    emoji_name: str
    emoji_unicode: Optional[str]
    count: int

class TimelineResponse(SQLModel):
    posts: List[PostResponse]
    has_more: bool
    next_before_id: Optional[int]

# DM Models
class ConversationResponse(SQLModel):
    id: int
    name: Optional[str]
    is_group: bool
    participants: List[UserSummary]
    last_message: Optional[DirectMessageResponse]
    last_message_at: Optional[datetime]
    unread_count: int

class DirectMessageResponse(SQLModel):
    id: int
    conversation_id: int
    sender_id: int
    sender_username: str
    sender_name: str
    sender_avatar_url: Optional[str]
    content: str
    content_html: str
    created_at: datetime

class SendMessageReq(SQLModel):
    content: str = Field(max_length=4096)

class CreateConversationReq(SQLModel):
    participant_ids: List[int]
    name: Optional[str] = None  # For group DMs
    initial_message: Optional[str] = None

# Hashtag Models
class TagResponse(SQLModel):
    id: int
    name: str
    slug: str
    description: Optional[str]
    post_count: int
    last_used_at: datetime

class TrendingTagsResponse(SQLModel):
    tags: List[TagResponse]
    period_hours: int

# Follow Models
class FollowResponse(SQLModel):
    following: bool
    followers_count: int
    following_count: int
```

---

## 5. Event Integration

### 5.1 New Event Types

Add to `txwtf/core/events.py`:

```python
class EventType(str, Enum):
    # ... existing types ...
    
    # Social events
    POST_CREATED = "social.post_created"
    POST_DELETED = "social.post_deleted"
    POST_REPOSTED = "social.post_reposted"
    POST_REPLIED = "social.post_replied"
    POST_REACTION_ADDED = "social.reaction_added"
    POST_REACTION_REMOVED = "social.reaction_removed"
    
    # Follow events
    USER_FOLLOWED = "social.user_followed"
    USER_UNFOLLOWED = "social.user_unfollowed"
    
    # DM events
    DM_CONVERSATION_CREATED = "social.dm_conversation_created"
    DM_MESSAGE_SENT = "social.dm_message_sent"
    DM_MESSAGE_READ = "social.dm_message_read"
    
    # Mention events
    USER_MENTIONED = "social.user_mentioned"

class EventCategory(str, Enum):
    # ... existing categories ...
    SOCIAL = "social"
```

### 5.2 WebSocket Channels

| Channel Pattern | Description | Permission |
|-----------------|-------------|------------|
| `social.public` | Public timeline updates | Public |
| `social.user.{user_id}` | User-specific events | User only |
| `social.post.{post_id}` | Post updates (reactions, replies) | Based on visibility |
| `social.dm.{conversation_id}` | DM conversation updates | Participants only |
| `social.hashtag.{tag}` | Hashtag feed updates | Public |

### 5.3 Real-time UX Requirements

**CRITICAL:** All social operations MUST emit events that propagate to WebSocket subscribers for maximum interactivity:

| Operation | Event Emitted | WebSocket Channels | Frontend Action |
|-----------|---------------|-------------------|-----------------|
| Create post | `POST_CREATED` | `social.public`, `social.user.*`, followers | Prepend to timeline |
| Delete post | `POST_DELETED` | `social.post.*`, timelines | Remove from view |
| Add reaction | `POST_REACTION_ADDED` | `social.post.*` | Update reaction count, animate |
| Remove reaction | `POST_REACTION_REMOVED` | `social.post.*` | Update reaction count |
| Reply to post | `POST_REPLIED` | `social.post.*`, author | Show reply indicator |
| Repost | `POST_REPOSTED` | `social.post.*`, followers | Show repost indicator |
| Follow user | `USER_FOLLOWED` | `social.user.*` (both users) | Update follower counts |
| Unfollow user | `USER_UNFOLLOWED` | `social.user.*` (both users) | Update follower counts |
| Send DM | `DM_MESSAGE_SENT` | `social.dm.*` | Show message, update unread |
| Read DM | `DM_MESSAGE_READ` | `social.dm.*` | Update read receipts |
| Mention user | `USER_MENTIONED` | `social.user.*` (mentioned) | Show notification |
| Upload file | `FILE_UPLOADED` | `social.user.*` | Update attachment list |

**Event Payload Requirements:**
- All events MUST include enough data for the frontend to update without additional API calls
- Events MUST be emitted AFTER database commit to ensure consistency
- Events MUST include the acting user's basic info (id, username, avatar)
- Post events MUST include the full post object for timeline insertion

---

## 5.4 Configurable Attachment Storage

### 5.4.1 Storage Backend Architecture

Attachment storage is configurable via a pluggable backend system. This allows deployment flexibility from simple filesystem storage to cloud-based solutions.

```python
class StorageBackendType(str, Enum):
    """Supported storage backend types."""
    FILESYSTEM = "filesystem"   # Local filesystem storage
    HTTP = "http"               # External HTTP/HTTPS URLs (read-only reference)
    S3 = "s3"                   # Amazon S3 or S3-compatible (SeaweedFS, etc.)
    SFTP = "sftp"               # SFTP/SSH-based storage
```

### 5.4.2 Storage Backend Interface

```python
from abc import ABC, abstractmethod
from typing import BinaryIO, Optional
from dataclasses import dataclass

@dataclass
class StoredFile:
    """Represents a stored file with metadata."""
    storage_key: str          # Unique key/path in storage
    public_url: Optional[str] # Public URL if available
    size: int                 # File size in bytes
    mime_type: str            # MIME type
    checksum: str             # SHA-256 hash

class StorageBackend(ABC):
    """Abstract base class for storage backends."""
    
    @abstractmethod
    async def store(
        self,
        file_data: BinaryIO,
        filename: str,
        mime_type: str,
        user_id: int,
        metadata: Optional[dict] = None,
    ) -> StoredFile:
        """Store a file and return storage info."""
        pass
    
    @abstractmethod
    async def retrieve(self, storage_key: str) -> BinaryIO:
        """Retrieve file content by storage key."""
        pass
    
    @abstractmethod
    async def delete(self, storage_key: str) -> bool:
        """Delete a file from storage."""
        pass
    
    @abstractmethod
    async def get_url(
        self,
        storage_key: str,
        expires_in: Optional[int] = None,
    ) -> str:
        """Get a URL for accessing the file (may be signed/temporary)."""
        pass
    
    @abstractmethod
    async def exists(self, storage_key: str) -> bool:
        """Check if a file exists in storage."""
        pass
```

### 5.4.3 Backend Implementations

#### Filesystem Backend
```python
class FilesystemStorageBackend(StorageBackend):
    """
    Local filesystem storage.
    
    Config:
        base_path: str        # Base directory for file storage
        url_prefix: str       # URL prefix for serving files (e.g., "/static/uploads")
        create_subdirs: bool  # Create date-based subdirectories
    """
    pass
```

#### HTTP Backend (Read-Only)
```python
class HTTPStorageBackend(StorageBackend):
    """
    External HTTP URL storage (for referencing external content).
    
    Config:
        allowed_domains: List[str]  # Allowed external domains
        proxy_downloads: bool       # Whether to proxy downloads through server
    
    Note: This backend only supports `store()` for URL references,
    not actual file uploads. Used for embedding external content.
    """
    pass
```

#### S3 Backend
```python
class S3StorageBackend(StorageBackend):
    """
    Amazon S3 or S3-compatible storage (SeaweedFS, DigitalOcean Spaces, etc.).
    
    Config:
        bucket: str               # S3 bucket name
        region: str               # AWS region
        access_key: str           # AWS access key
        secret_key: str           # AWS secret key
        endpoint_url: Optional[str]  # Custom endpoint for S3-compatible services
        public_url_prefix: Optional[str]  # CDN or public URL prefix
        presigned_expiry: int     # Presigned URL expiry in seconds
    """
    pass
```

#### SFTP Backend
```python
class SFTPStorageBackend(StorageBackend):
    """
    SFTP/SSH-based storage.
    
    Config:
        host: str                 # SFTP host
        port: int                 # SFTP port (default 22)
        username: str             # SSH username
        password: Optional[str]   # Password (if not using key)
        private_key_path: Optional[str]  # Path to private key
        base_path: str            # Remote base path
        public_url_prefix: Optional[str]  # If files are web-accessible
    """
    pass
```

### 5.4.4 Configuration

Storage backends are configured via environment variables or config file:

```python
# Environment variables
TXWTF_STORAGE_BACKEND=s3
TXWTF_STORAGE_S3_BUCKET=txwtf-uploads
TXWTF_STORAGE_S3_REGION=us-east-1
TXWTF_STORAGE_S3_ACCESS_KEY=...
TXWTF_STORAGE_S3_SECRET_KEY=...

# Or filesystem
TXWTF_STORAGE_BACKEND=filesystem
TXWTF_STORAGE_FS_PATH=/var/lib/txwtf/uploads
TXWTF_STORAGE_FS_URL_PREFIX=/uploads
```

### 5.4.5 UserFile Model Updates

The `UserFile` model stores metadata regardless of backend:

```python
class UserFile(SystemObject, table=True):
    """User-uploaded file with backend-agnostic metadata."""
    user_id: int = Field(foreign_key="user.id", index=True)
    
    # Original file info
    original_name: str = Field(sa_type=String(256), max_length=256)
    mime_type: str = Field(sa_type=String(128), max_length=128)
    file_size: int = Field(default=0)
    
    # Storage backend info
    storage_backend: str = Field(sa_type=String(32), max_length=32)  # "filesystem", "s3", etc.
    storage_key: str = Field(sa_type=String(512), max_length=512)    # Backend-specific key/path
    
    # Optional preview/thumbnail
    preview_storage_key: Optional[str] = Field(default=None, sa_type=String(512))
    
    # Checksums for integrity
    checksum_sha256: str = Field(sa_type=String(64), max_length=64)
    
    # URL caching (for performance)
    cached_url: Optional[str] = Field(default=None, sa_type=String(1024))
    cached_url_expires: Optional[datetime] = Field(default=None)
    
    # Metadata
    description: Optional[str] = Field(default=None, sa_type=String(1024))
    alt_text: Optional[str] = Field(default=None, sa_type=String(512))  # Accessibility
    
    # Soft delete
    deleted: bool = Field(default=False)
    view_count: int = Field(default=0)
    
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now()))
```

---

## 6. Client SDK Updates

### 6.1 New Client Class: SocialAPI

Add to `txwtf/client/txwtf_client.py`:

```python
class SocialAPI:
    def __init__(self, client: TxwtfClient):
        self.client = client
    
    # Posts
    async def create_post(
        self,
        content: str,
        visibility: str = "public",
        reply_to_id: Optional[int] = None,
        repost_id: Optional[int] = None,
        attachment_ids: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        """Create a new post."""
        pass
    
    async def get_post(self, post_id: int) -> Dict[str, Any]:
        """Get a post by ID."""
        pass
    
    async def delete_post(self, post_id: int) -> Dict[str, Any]:
        """Delete a post."""
        pass
    
    async def get_thread(self, post_id: int) -> List[Dict[str, Any]]:
        """Get thread for a post."""
        pass
    
    # Reactions
    async def add_reaction(
        self, post_id: int, emoji: str = "heart"
    ) -> Dict[str, Any]:
        """Add a reaction to a post."""
        pass
    
    async def remove_reaction(
        self, post_id: int, emoji: str = "heart"
    ) -> Dict[str, Any]:
        """Remove a reaction from a post."""
        pass
    
    # Timelines
    async def get_home_timeline(
        self, limit: int = 50, before_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """Get the home ("Following") timeline: followed accounts + self only."""
        pass
    
    async def get_public_timeline(
        self, limit: int = 50, before_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """Get public timeline."""
        pass
    
    async def get_user_timeline(
        self, user_id: int, limit: int = 50, offset: int = 0
    ) -> Dict[str, Any]:
        """Get a user's timeline."""
        pass
    
    async def get_mentions(
        self, limit: int = 50, offset: int = 0
    ) -> Dict[str, Any]:
        """Get posts mentioning current user."""
        pass
    
    # Hashtags
    async def get_hashtag_feed(
        self, tag_name: str, limit: int = 50, offset: int = 0
    ) -> Dict[str, Any]:
        """Get posts for a hashtag."""
        pass
    
    async def get_trending_hashtags(
        self, limit: int = 10, hours: int = 24
    ) -> Dict[str, Any]:
        """Get trending hashtags."""
        pass
    
    # Follows
    async def follow(self, user_id: int) -> Dict[str, Any]:
        """Follow a user."""
        pass
    
    async def unfollow(self, user_id: int) -> Dict[str, Any]:
        """Unfollow a user."""
        pass
    
    async def get_followers(
        self, user_id: int, limit: int = 50, offset: int = 0
    ) -> Dict[str, Any]:
        """Get a user's followers."""
        pass
    
    async def get_following(
        self, user_id: int, limit: int = 50, offset: int = 0
    ) -> Dict[str, Any]:
        """Get users a user follows."""
        pass


class DirectMessageAPI:
    def __init__(self, client: TxwtfClient):
        self.client = client
    
    async def get_conversations(
        self, limit: int = 50, offset: int = 0
    ) -> Dict[str, Any]:
        """Get user's conversations."""
        pass
    
    async def create_conversation(
        self, participant_ids: List[int], name: Optional[str] = None
    ) -> Dict[str, Any]:
        """Create a new conversation."""
        pass
    
    async def send_message(
        self, conversation_id: int, content: str
    ) -> Dict[str, Any]:
        """Send a message to a conversation."""
        pass
    
    async def get_messages(
        self, conversation_id: int, limit: int = 50, before_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """Get messages in a conversation."""
        pass
    
    async def mark_read(self, conversation_id: int) -> Dict[str, Any]:
        """Mark a conversation as read."""
        pass
```

---

## 7. Frontend UI

### 7.1 New Screens for txwtf/static/index.html

Add the following screens to the single-page web frontend:

#### 7.1.1 Feed/Timeline Screen

```html
<!-- Feed Screen -->
<section id="screen-feed" class="section screen is-hidden">
    <div class="container">
        <!-- Compose Box -->
        <div class="box has-background-dark mb-4">
            <div class="media">
                <div class="media-left">
                    <figure class="image is-48x48">
                        <img id="compose-avatar" class="is-rounded" src="">
                    </figure>
                </div>
                <div class="media-content">
                    <div class="field">
                        <textarea id="compose-content" class="textarea" 
                                  placeholder="What's happening?" 
                                  maxlength="4096"></textarea>
                    </div>
                    <div class="level is-mobile">
                        <div class="level-left">
                            <div class="level-item">
                                <span id="compose-char-count" class="has-text-grey">0/4096</span>
                            </div>
                        </div>
                        <div class="level-right">
                            <div class="level-item">
                                <button id="compose-submit" class="button is-primary" onclick="submitPost()">
                                    Post
                                </button>
                            </div>
                        </div>
                    </div>
                </div>
            </div>
        </div>
        
        <!-- Timeline Tabs -->
        <div class="tabs is-boxed">
            <ul>
                <li id="tab-home" class="is-active"><a onclick="loadTimeline('home')">Home</a></li>
                <li id="tab-public"><a onclick="loadTimeline('public')">Public</a></li>
                <li id="tab-mentions"><a onclick="loadTimeline('mentions')">Mentions</a></li>
            </ul>
        </div>
        
        <!-- Posts Container -->
        <div id="feed-posts">
            <!-- Posts will be rendered here -->
        </div>
        
        <!-- Load More -->
        <div class="has-text-centered mt-4">
            <button id="feed-load-more" class="button is-link is-outlined is-hidden" onclick="loadMorePosts()">
                Load More
            </button>
        </div>
    </div>
</section>
```

#### 7.1.2 Post Component Template

```html
<template id="post-template">
    <article class="box has-background-dark mb-3 post-card" data-post-id="">
        <!-- Repost header if applicable -->
        <div class="repost-header is-hidden">
            <span class="icon is-small"><i class="fas fa-retweet"></i></span>
            <span class="repost-user-link"></span> reposted
        </div>
        
        <div class="media">
            <div class="media-left">
                <figure class="image is-48x48">
                    <img class="is-rounded post-avatar" src="">
                </figure>
            </div>
            <div class="media-content">
                <div class="content">
                    <p>
                        <strong class="post-name"></strong>
                        <small class="post-username has-text-grey"></small>
                        <small class="post-time has-text-grey"></small>
                        <br>
                        <span class="post-content"></span>
                    </p>
                </div>
                
                <!-- Action buttons -->
                <nav class="level is-mobile">
                    <div class="level-left">
                        <a class="level-item post-reply-btn" title="Reply">
                            <span class="icon is-small"><i class="fas fa-reply"></i></span>
                            <span class="post-reply-count">0</span>
                        </a>
                        <a class="level-item post-repost-btn" title="Repost">
                            <span class="icon is-small"><i class="fas fa-retweet"></i></span>
                            <span class="post-repost-count">0</span>
                        </a>
                        <a class="level-item post-like-btn" title="Like">
                            <span class="icon is-small"><i class="far fa-heart"></i></span>
                            <span class="post-like-count">0</span>
                        </a>
                        <a class="level-item post-views" title="Views">
                            <span class="icon is-small"><i class="fas fa-chart-bar"></i></span>
                            <span class="post-view-count">0</span>
                        </a>
                    </div>
                </nav>
            </div>
        </div>
        
        <!-- Embedded repost preview -->
        <div class="embedded-repost is-hidden"></div>
    </article>
</template>
```

#### 7.1.3 Direct Messages Screen

```html
<!-- DM Screen -->
<section id="screen-dm" class="section screen is-hidden">
    <div class="container">
        <div class="columns">
            <!-- Conversation List -->
            <div class="column is-4">
                <div class="box has-background-dark" style="height: 70vh; overflow-y: auto;">
                    <h3 class="title is-5 has-text-white">Messages</h3>
                    <button class="button is-primary is-small mb-3" onclick="showNewDMModal()">
                        <span class="icon"><i class="fas fa-plus"></i></span>
                        <span>New Message</span>
                    </button>
                    <div id="conversation-list">
                        <!-- Conversations rendered here -->
                    </div>
                </div>
            </div>
            
            <!-- Message View -->
            <div class="column is-8">
                <div class="box has-background-dark" style="height: 70vh; display: flex; flex-direction: column;">
                    <div id="dm-header" class="mb-3">
                        <h4 id="dm-conversation-name" class="title is-5 has-text-white"></h4>
                    </div>
                    <div id="dm-messages" style="flex: 1; overflow-y: auto; display: flex; flex-direction: column-reverse;">
                        <!-- Messages rendered here -->
                    </div>
                    <div class="field has-addons mt-3">
                        <div class="control is-expanded">
                            <input id="dm-input" class="input" type="text" placeholder="Type a message...">
                        </div>
                        <div class="control">
                            <button class="button is-primary" onclick="sendDM()">Send</button>
                        </div>
                    </div>
                </div>
            </div>
        </div>
    </div>
</section>
```

#### 7.1.4 User Profile with Social Features

```html
<!-- Enhanced Profile Screen -->
<section id="screen-user-profile" class="section screen is-hidden">
    <div class="container">
        <!-- Header -->
        <div class="box has-background-dark">
            <div class="columns">
                <div class="column is-2">
                    <figure class="image is-128x128">
                        <img id="profile-avatar" class="is-rounded" src="">
                    </figure>
                </div>
                <div class="column">
                    <h2 id="profile-name" class="title is-3 has-text-white"></h2>
                    <p id="profile-username" class="subtitle is-5 has-text-grey"></p>
                    <p id="profile-bio" class="has-text-white"></p>
                    <div class="level is-mobile mt-3">
                        <div class="level-item has-text-centered">
                            <div>
                                <p class="heading has-text-grey">Posts</p>
                                <p id="profile-post-count" class="title is-5 has-text-white">0</p>
                            </div>
                        </div>
                        <div class="level-item has-text-centered is-clickable" onclick="showFollowers()">
                            <div>
                                <p class="heading has-text-grey">Followers</p>
                                <p id="profile-followers-count" class="title is-5 has-text-white">0</p>
                            </div>
                        </div>
                        <div class="level-item has-text-centered is-clickable" onclick="showFollowing()">
                            <div>
                                <p class="heading has-text-grey">Following</p>
                                <p id="profile-following-count" class="title is-5 has-text-white">0</p>
                            </div>
                        </div>
                    </div>
                    <button id="profile-follow-btn" class="button is-primary mt-3 is-hidden" onclick="toggleFollow()">
                        Follow
                    </button>
                </div>
            </div>
        </div>
        
        <!-- Profile Tabs -->
        <div class="tabs is-boxed mt-4">
            <ul>
                <li id="profile-tab-posts" class="is-active"><a onclick="loadProfileTab('posts')">Posts</a></li>
                <li id="profile-tab-replies"><a onclick="loadProfileTab('replies')">Replies</a></li>
                <li id="profile-tab-likes"><a onclick="loadProfileTab('likes')">Likes</a></li>
            </ul>
        </div>
        
        <!-- Profile Posts -->
        <div id="profile-posts">
            <!-- User's posts rendered here -->
        </div>
    </div>
</section>
```

### 7.2 JavaScript Functions

Add to `txwtf/static/js/app.js`:

```javascript
// Social API wrapper
const social = {
    async createPost(content, options = {}) {
        return await api.request('POST', '/social/post', {
            content,
            visibility: options.visibility || 'public',
            reply_to_id: options.replyToId,
            repost_id: options.repostId,
        });
    },
    
    async getTimeline(type, options = {}) {
        const endpoint = type === 'home' ? '/social/timeline/home' 
                       : type === 'public' ? '/social/timeline/public'
                       : '/social/timeline/mentions';
        return await api.request('GET', endpoint, {
            limit: options.limit || 50,
            before_id: options.beforeId,
        });
    },
    
    async addReaction(postId, emoji = 'heart') {
        return await api.request('POST', `/social/post/${postId}/react`, { emoji });
    },
    
    async removeReaction(postId, emoji = 'heart') {
        return await api.request('DELETE', `/social/post/${postId}/react/${emoji}`);
    },
    
    async follow(userId) {
        return await api.request('POST', `/social/follow/${userId}`);
    },
    
    async unfollow(userId) {
        return await api.request('DELETE', `/social/follow/${userId}`);
    },
    
    async getHashtagFeed(tagName, options = {}) {
        return await api.request('GET', `/social/hashtag/${tagName}`, {
            limit: options.limit || 50,
            offset: options.offset || 0,
        });
    },
};

// DM API wrapper
const dm = {
    async getConversations() {
        return await api.request('GET', '/social/dm/conversations');
    },
    
    async sendMessage(conversationId, content) {
        return await api.request('POST', `/social/dm/conversation/${conversationId}/message`, { content });
    },
    
    async getMessages(conversationId, options = {}) {
        return await api.request('GET', `/social/dm/conversation/${conversationId}/messages`, options);
    },
};

// Real-time updates via WebSocket
function subscribeToSocialUpdates() {
    if (wsClient && wsClient.isConnected()) {
        wsClient.subscribe('social.public', handlePublicTimelineUpdate);
        wsClient.subscribe(`social.user.${currentUser.id}`, handleUserUpdate);
    }
}

function handlePublicTimelineUpdate(event) {
    if (event.event_type === 'social.post_created') {
        prependPostToTimeline(event.data.post);
    }
}

function handleUserUpdate(event) {
    switch (event.event_type) {
        case 'social.user_mentioned':
            showNotification('You were mentioned in a post');
            break;
        case 'social.dm_message_sent':
            updateConversationPreview(event.data);
            break;
        case 'social.reaction_added':
            updatePostReactionCount(event.data.post_id, event.data.count);
            break;
    }
}
```

---

## 8. Database Schema

### 8.1 Schema Management

Database tables are automatically created via SQLModel's `metadata.create_all()` during application startup. The schema is managed through SQLModel/SQLAlchemy declarative models.

Tables in the social module:
1. `post`
2. `emoji`
3. `reaction`
4. `tag`
5. `posttag`
6. `mention`
7. `follow`
8. `postview`
9. `conversation`
10. `conversationparticipant`
11. `directmessage`
12. `userfile`
13. `postattachment`

### 8.2 Default Data

Seed the database with:
- Default emojis (heart, thumbsup, thumbsdown, fire, 100, etc.)
- System user for automated posts

---

## 9. Permissions

### 9.1 New Permission Codes

Add to `txwtf/core/codes.py`:

```python
class PermissionCode(int, Enum):
    # ... existing codes ...
    
    # Social permissions (600-699)
    SOCIAL_POST_CREATE = 600
    SOCIAL_POST_DELETE_ANY = 601  # Admin: delete any post
    SOCIAL_POST_EDIT_ANY = 602    # Admin: edit any post
    SOCIAL_DM_SEND = 610
    SOCIAL_DM_CREATE_GROUP = 611
    SOCIAL_FOLLOW = 620
    SOCIAL_REACTION_ADD = 630
    SOCIAL_TAG_CREATE = 640
    SOCIAL_TAG_EDIT = 641         # Admin: edit tag descriptions
    SOCIAL_VIEW_PRIVATE = 650     # Admin: view private posts
```

---

## 10. Implementation Phases

### Phase 1: Core Data Models & Schema (Week 1)

**Tasks:**
1. Add all new model classes to `txwtf/core/model.py`
2. Add default emoji data
3. Add new permission codes to `codes.py`
4. Verify schema via `txwtf init-db`

**Deliverables:**
- Updated `txwtf/core/model.py`
- Updated `txwtf/core/codes.py`

**Tests:**
- Model creation tests
- Schema verification tests

---

### Phase 2: Core Business Logic (Week 2)

**Tasks:**
1. Create `txwtf/core/social.py` module
2. Implement post CRUD operations
3. Implement reaction add/remove
4. Implement hashtag and mention parsing
5. Implement follow/unfollow
6. Implement timeline queries
7. Implement DM operations

**Deliverables:**
- New `txwtf/core/social.py`
- Full test coverage

**Tests:**
- `tests/test_social.py` - Post operations
- `tests/test_social_reactions.py` - Reaction operations
- `tests/test_social_timeline.py` - Timeline queries
- `tests/test_social_dm.py` - Direct messages

---

### Phase 3: Event Integration (Week 2-3)

**Tasks:**
1. Add new event types to `txwtf/core/events.py`
2. Emit events from social operations
3. Create WebSocket channels for social updates
4. Add notification integration for mentions/DMs

**Deliverables:**
- Updated `txwtf/core/events.py`
- Event emission in `social.py`

**Tests:**
- `tests/test_social_events.py` - Event emission tests

---

### Phase 4: API Endpoints (Week 3)

**Tasks:**
1. Create `txwtf/api/social.py` router
2. Add request/response models to `txwtf/api/model.py`
3. Implement all social endpoints
4. Implement DM endpoints
5. Add to main API router

**Deliverables:**
- New `txwtf/api/social.py`
- Updated `txwtf/api/model.py`
- Updated `txwtf/api/__init__.py`

**Tests:**
- `tests/test_social_api.py` - API endpoint tests
- `tests/test_dm_api.py` - DM API tests

---

### Phase 5: Client SDK (Week 4)

**Tasks:**
1. Add `SocialAPI` class to client
2. Add `DirectMessageAPI` class to client
3. Add WebSocket subscription helpers
4. Document client usage

**Deliverables:**
- Updated `txwtf/client/txwtf_client.py`

**Tests:**
- `tests/test_client_social.py` - Client SDK tests

---

### Phase 6: Frontend UI (Week 4-5)

**Tasks:**
1. Add Feed screen to `index.html`
2. Add DM screen to `index.html`
3. Enhance Profile screen with social features
4. Add post compose modal
5. Add post detail modal
6. Add hashtag feed screen
7. Implement real-time updates via WebSocket
8. Add social JavaScript functions to `app.js`
9. Add social styles to `app.css`

**Deliverables:**
- Updated `txwtf/static/index.html`
- Updated `txwtf/static/js/app.js`
- Updated `txwtf/static/css/app.css`

**Tests:**
- Manual UI testing
- WebSocket integration tests

---

### Phase 7: Testing & Polish (Week 5-6)

**Tasks:**
1. Full integration testing
2. Performance testing (timeline queries)
3. UI/UX refinement
4. Documentation updates
5. Bug fixes

**Deliverables:**
- Complete test suite
- Updated documentation
- Production-ready feature

---

## 11. Testing Strategy

### 11.1 Unit Tests

| Test File | Coverage |
|-----------|----------|
| `test_social.py` | Post CRUD, hashtag parsing, mention parsing |
| `test_social_reactions.py` | Add/remove reactions, reaction counts |
| `test_social_timeline.py` | Home/public/user timelines, pagination |
| `test_social_follows.py` | Follow/unfollow, follower queries |
| `test_social_dm.py` | Conversations, messages, read status |
| `test_social_api.py` | All API endpoints |
| `test_social_events.py` | Event emission verification |

### 11.2 Integration Tests

- End-to-end post creation with hashtags and mentions
- Real-time timeline updates via WebSocket
- DM conversation flow

### 11.3 Performance Tests

- Timeline query performance with 10k+ posts
- Hashtag feed with high-volume tags
- Concurrent reaction updates

---

## 12. Security Considerations

### 12.1 Content Security

- Sanitize HTML output to prevent XSS: post and DM bodies go through the nh3
  allow-list in `render_content_html()`; profile, hashtag and stream
  descriptions through `sanitize_html()` on write and read. See
  [POSTS_AND_FEED.md, Content Rendering](POSTS_AND_FEED.md#content-rendering).
- Rate limit post creation
- Validate attachment file types and sizes
- Content length limits enforced

### 12.2 Privacy

- Visibility checks on all post access
- DM access restricted to participants
- Block/mute functionality (future)
- Private account support (future)

### 12.3 Permissions

- Post deletion only by owner or admin
- Group post visibility enforcement
- DM creation permission checks

---

## 13. Future Enhancements

| Feature | Description | Priority |
|---------|-------------|----------|
| **Bookmarks** | Save posts for later | Medium |
| **Lists** | User-curated follow lists | Medium |
| **Polls** | Post polls | Low |
| **Scheduled Posts** | Post at a future time | Low |
| **Analytics** | Post performance metrics | Medium |
| **Block/Mute** | User blocking and muting | High |
| **Private Accounts** | Approve followers | Medium |
| **Search** | Full-text post search | High |
| **Media Gallery** | User media collection | Low |
| **Quote Posts** | Quote-repost with commentary | Medium |

---

## 15. User Status System

The user status system provides real-time visibility into user presence across the platform.

### 15.1 Status Types

| Status | Description | How Set |
|--------|-------------|---------|
| `ONLINE` | User has an active session and recent activity | Automatic |
| `OFFLINE` | No active sessions | Automatic |
| `AWAY` | Active session but no activity within timeout | Automatic (configurable timeout) |
| `BUSY` | User is busy but visible | Manual |
| `DND` | Do Not Disturb | Manual |
| `INVISIBLE` | Hidden from others (appears OFFLINE) | Manual |

### 15.2 Status Computation

The system uses a **computed status** model:

1. **Session-based**: ONLINE requires at least one active (non-expired) session
2. **Activity-based**: AWAY is triggered after inactivity timeout (default: 60 minutes)
3. **Manual override**: BUSY, DND, and INVISIBLE take precedence when set

```
┌─────────────────────────────────────────────────────────────────┐
│                     Status Computation Flow                      │
├─────────────────────────────────────────────────────────────────┤
│                                                                  │
│  Has active sessions?                                            │
│       │                                                          │
│       ├── No ──► OFFLINE                                         │
│       │                                                          │
│       └── Yes ──► Manual status set?                             │
│                       │                                          │
│                       ├── BUSY ──► BUSY                          │
│                       ├── DND ──► DND                            │
│                       ├── INVISIBLE ──► INVISIBLE (internal)     │
│                       │                 OFFLINE (public view)    │
│                       │                                          │
│                       └── No/Online ──► Activity within timeout? │
│                                              │                   │
│                                              ├── Yes ──► ONLINE  │
│                                              └── No ──► AWAY     │
│                                                                  │
└─────────────────────────────────────────────────────────────────┘
```

### 15.3 API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/user/status` | Get current user's status |
| `PUT` | `/user/status` | Set current user's status |
| `GET` | `/user/{username}/status` | Get another user's public status |

### 15.4 Database Fields

Added to the `User` model:

| Field | Type | Description |
|-------|------|-------------|
| `manual_status` | `UserStatus` | Manually set status (nullable) |
| `last_activity` | `datetime` | Last API activity timestamp |

### 15.5 Activity Tracking

The `UserActivityMiddleware` tracks user activity on API requests:

- Updates `last_activity` on each authenticated request
- Excludes certain endpoints from activity tracking:
  - `/user/status` - Status checks shouldn't reset away timer
  - `/ws/` - WebSocket connections
  - Endpoints configured in `activity-excluded-endpoints` setting

### 15.6 Background Job

The `UserStatusJobManager` runs every 30 seconds to:

1. Find users with status `ONLINE`
2. Check if `last_activity` exceeds the away timeout
3. Transition inactive users to `AWAY` status
4. Emit status change events

### 15.7 WebSocket Events

Status changes are broadcast via WebSocket:

**Channel Pattern:** `events.user.{user_id}.status`

**Event Type:** `user_status_changed`

```json
{
    "event_id": "uuid",
    "event_type": "user_status_changed",
    "category": "user",
    "channel": "events.user.123.status",
    "timestamp": "2026-02-04T12:00:00Z",
    "data": {
        "user_id": 123,
        "username": "alice",
        "old_status": "online",
        "new_status": "away"
    }
}
```

### 15.8 Client Library

The Python client provides status methods:

```python
from txwtf.client import TxwtfClient

async with TxwtfClient("http://localhost:8086") as client:
    await client.login("alice", "password")
    
    # Get own status
    status = await client.user.get_status()
    print(f"Current status: {status['status']}")
    
    # Set status
    await client.user.set_status("busy")
    
    # Get another user's status
    bob_status = await client.user.get_user_status("bob")
    
    # Subscribe to status changes via WebSocket
    await client.ws.connect(
        channels=["events.user.123"],
        subscribe_user_status_ids=[123, 456]
    )
    client.ws.on_event('user_status_changed', my_callback)
```

### 15.9 Frontend Integration

- **Navbar Dropdown**: Users can set their status from the navbar
- **Status Indicators**: Colored dots appear next to usernames:
  - 🟢 Green: Online
  - 🟡 Yellow: Away
  - 🔴 Red: Busy/DND
  - ⚫ Gray: Offline/Invisible
- **User Lists**: Autocomplete dropdowns, user tables, and posts show status
- **Real-time Updates**: WebSocket events update UI automatically

### 15.10 Configuration

| Setting | Default | Description |
|---------|---------|-------------|
| `user-away-timeout` | 60 | Minutes of inactivity before AWAY status |
| `activity-excluded-endpoints` | (list) | Endpoints excluded from activity tracking |

---

## 16. URL Shortening & Link Previews

The platform provides URL shortening with automatic OpenGraph metadata extraction for rich link previews.

### 16.1 Overview

When users post content containing URLs, the system:

1. Detects URLs in the post content
2. Creates shortened URLs (e.g., `https://tx.wtf/l/abc123`)
3. Fetches OpenGraph metadata (title, description, image, site name)
4. Stores link preview data for display in the frontend
5. Replaces URLs in HTML content with shortened versions

### 16.2 Database Models

```python
class ShortenedUrl(SQLModel, table=True):
    """URL shortening with OpenGraph metadata."""
    id: Optional[int] = Field(default=None, primary_key=True)
    short_code: str = Field(unique=True, index=True)  # e.g., "abc123"
    url: str  # Original URL
    title: Optional[str] = None  # OpenGraph title
    description: Optional[str] = None  # OpenGraph description
    image_url: Optional[str] = None  # OpenGraph image
    site_name: Optional[str] = None  # OpenGraph site name
    domain: str  # Extracted domain (e.g., "example.com")
    click_count: int = Field(default=0)  # Click tracking
    created_at: datetime
    created_by: Optional[int] = Field(default=None, foreign_key="user.id")

class PostShortenedUrl(SQLModel, table=True):
    """Junction table linking posts to shortened URLs."""
    id: Optional[int] = Field(default=None, primary_key=True)
    post_id: int = Field(foreign_key="post.id", index=True)
    url_id: int = Field(foreign_key="shortenedurl.id")
```

### 16.3 API Endpoints

#### URL Shortening

| Method | Endpoint | Description |
|--------|----------|-------------|
| `POST` | `/links` | Create a shortened URL |
| `GET` | `/links/{link_id}` | Get link details by ID |
| `GET` | `/links/code/{short_code}` | Get link details by short code |
| `GET` | `/links/preview` | Preview OpenGraph metadata for a URL |
| `GET` | `/l/{short_code}` | Redirect to original URL |

#### Request/Response Examples

**Create Shortened URL:**
```http
POST /api/v1/links?url=https://example.com/article
Authorization: Bearer <token>
```

```json
{
    "id": 1,
    "short_code": "abc123",
    "short_url": "https://tx.wtf/l/abc123",
    "url": "https://example.com/article",
    "title": "Example Article",
    "description": "An interesting article about...",
    "image_url": "https://example.com/image.jpg",
    "site_name": "Example",
    "domain": "example.com"
}
```

**Get Link Preview:**
```http
GET /api/v1/links/preview?url=https://example.com
```

```json
{
    "url": "https://example.com",
    "title": "Example Domain",
    "description": "This domain is for use in examples.",
    "image_url": null,
    "site_name": "Example"
}
```

### 16.4 Post Integration

Link previews are automatically included in `PostResponse` objects:

```json
{
    "id": 123,
    "content": "Check out this article!",
    "content_html": "<p>Check out this <a href=\"https://tx.wtf/l/abc123\">article</a>!</p>",
    "link_previews": [
        {
            "url": "https://example.com/article",
            "short_url": "https://tx.wtf/l/abc123",
            "short_code": "abc123",
            "title": "Example Article",
            "description": "An interesting article about...",
            "image_url": "https://example.com/image.jpg",
            "site_name": "Example",
            "domain": "example.com"
        }
    ]
}
```

### 16.5 URL Processing Flow

```
┌─────────────────────────────────────────────────────────────────┐
│                    Post Creation Flow                            │
├─────────────────────────────────────────────────────────────────┤
│                                                                  │
│  1. User submits post with content containing URLs               │
│                     │                                            │
│                     ▼                                            │
│  2. extract_urls_from_content() finds all URLs                   │
│                     │                                            │
│                     ▼                                            │
│  3. For each URL:                                                │
│     ├── Check if already shortened (by URL)                      │
│     ├── If new: fetch OpenGraph metadata                         │
│     └── Create/reuse ShortenedUrl record                         │
│                     │                                            │
│                     ▼                                            │
│  4. Create PostShortenedUrl junction records                     │
│                     │                                            │
│                     ▼                                            │
│  5. Replace URLs in content_html with short URLs                 │
│                     │                                            │
│                     ▼                                            │
│  6. Return PostResponse with link_previews array                 │
│                                                                  │
└─────────────────────────────────────────────────────────────────┘
```

### 16.6 OpenGraph Fetching

The system fetches OpenGraph metadata when shortening URLs:

```python
async def fetch_opengraph_metadata(url: str) -> dict:
    """Fetch OpenGraph metadata from a URL."""
    # Uses httpx for async HTTP requests
    # Uses BeautifulSoup for HTML parsing
    # Extracts: og:title, og:description, og:image, og:site_name
    # Falls back to <title> if og:title not present
    # Falls back to meta description if og:description not present
```

### 16.7 Short Code Generation

Short codes are generated using a random alphanumeric string:

- Default length: 6 characters
- Character set: a-z, A-Z, 0-9 (62 possibilities)
- Collision handling: Regenerate if code already exists
- Capacity: 62^6 = ~56 billion unique codes

### 16.8 Redirect Endpoint

The `/l/{short_code}` endpoint handles redirects:

1. Lookup `ShortenedUrl` by `short_code`
2. Increment `click_count`
3. Return HTTP 307 redirect to original URL

### 16.9 Frontend Display

Link previews are displayed as cards below posts:

```
┌─────────────────────────────────────────┐
│ ┌───────┐                                │
│ │ IMAGE │  Example Article               │
│ └───────┘  An interesting article about  │
│            topics that matter...         │
│            example.com                   │
└─────────────────────────────────────────┘
```

Features:
- Thumbnail image (if available)
- Title text
- Description (truncated if needed)
- Domain name
- Clickable card links to original URL
- Multiple previews if post contains multiple URLs

### 16.10 Client Library

```python
from txwtf.client import TxwtfClient

async with TxwtfClient("http://localhost:8086") as client:
    await client.login("alice", "password")
    
    # Create a shortened URL
    link = await client.links.create("https://example.com/article")
    print(f"Short URL: {link['short_url']}")
    
    # Get link preview without shortening
    preview = await client.links.preview("https://example.com")
    print(f"Title: {preview['title']}")
    
    # Get link by short code
    link = await client.links.get_by_code("abc123")
```

### 16.11 Configuration

| Setting | Default | Description |
|---------|---------|-------------|
| `link-short-code-length` | 6 | Length of generated short codes |
| `link-preview-timeout` | 10 | Timeout in seconds for OpenGraph fetching |

---

## 17. References

### Existing Codebase

- [txwtf/core/model.py](txwtf/core/model.py) - SQLModel models
- [txwtf/core/social.py](txwtf/core/social.py) - Social business logic
- [txwtf/core/events.py](txwtf/core/events.py) - Event system
- [txwtf/core/streams.py](txwtf/core/streams.py) - Stream management (reference for patterns)
- [txwtf/api/social.py](txwtf/api/social.py) - Social API endpoints
- [txwtf/api/model.py](txwtf/api/model.py) - API request/response models
- [txwtf/client/txwtf_client.py](txwtf/client/txwtf_client.py) - Python client

### Documentation

- [docs/MESSAGING.md](docs/MESSAGING.md) - Event/WebSocket architecture
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) - System architecture
- [docs/WEB_FRONTEND_PLAN.md](docs/WEB_FRONTEND_PLAN.md) - Frontend planning

---

## 18. Appendix: API Endpoint Details

### A. Full Endpoint Specification

See [docs/API_REFERENCE.md](docs/API_REFERENCE.md) for complete API documentation (to be updated after implementation).

### B. WebSocket Message Formats

#### Post Created Event
```json
{
    "event_id": "uuid",
    "event_type": "social.post_created",
    "category": "social",
    "channel": "social.public",
    "timestamp": "2026-01-28T12:00:00Z",
    "data": {
        "post": {
            "id": 123,
            "user_id": 1,
            "username": "alice",
            "content": "Hello world! #welcome",
            "created_at": "2026-01-28T12:00:00Z"
        }
    }
}
```

#### DM Message Event
```json
{
    "event_id": "uuid",
    "event_type": "social.dm_message_sent",
    "category": "social",
    "channel": "social.dm.456",
    "timestamp": "2026-01-28T12:00:00Z",
    "data": {
        "conversation_id": 456,
        "message": {
            "id": 789,
            "sender_id": 1,
            "sender_username": "alice",
            "content": "Hey!",
            "created_at": "2026-01-28T12:00:00Z"
        }
    },
    "target_user_ids": [2, 3]
}
```
