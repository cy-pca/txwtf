# TX.WTF Cloud Infrastructure Platform Plan

> **Document Version:** 2.6  
> **Created:** February 4, 2026  
> **Status:** Planning. **The FreeIPA track (Part I, the identity half of Phase 12, and Phase 18's
> enrollment service) is replaced by [FREEIPA_INTEGRATION.md](FREEIPA_INTEGRATION.md)** (December
> 2026). The text of those phases below is kept for history; where they disagree, that document wins.  
> **Estimated Effort:** 165-230 days (Part VII Email Services shipped)

## Executive Summary

This plan outlines the development of a comprehensive cloud infrastructure platform for TX.WTF, integrating identity management (FreeIPA), virtualization (LXD/Incus), DNS, colocation services, and billing into a unified self-service hosting solution. Users and groups can provision virtual machines, manage physical colocation hardware, configure DNS, and pay for all resources using the integrated banking ledger.

### Identity & Access Management (FreeIPA)

> **Replaced by [FREEIPA_INTEGRATION.md](FREEIPA_INTEGRATION.md).** txwtf is the identity provider and
> pushes users, mapped groups and SSH keys into FreeIPA one way; FreeIPA enforces access to machines.
> Items 1-6 below (LDAP/Kerberos/SPNEGO login into txwtf, two-way group sync, registration into
> FreeIPA, the custom schema, the 30-day auth cache) are dropped or deferred there.

1. **Authentication** - FreeIPA users can log in using their LDAP/Kerberos credentials, including SSO via SPNEGO
2. **Authorization** - FreeIPA groups bidirectionally sync with TX.WTF permission groups
3. **User Registration** - New users can be created in FreeIPA or locally based on a registration flag
4. **Attribute Sync** - TX.WTF-specific attributes stored in FreeIPA custom schema where possible
5. **Hybrid Mode** - Support both local users and FreeIPA users
6. **Caching** - Configurable auth caching (default 30 days) with offline grace period

### Infrastructure Management

7. **Host & Network Resource Management** - TX.WTF admins can view/modify user access to machines, HBAC rules, sudo rules, and services
8. **DNS & Domain Management** - User/group-owned DNS zones with subdomain delegation, PTR records for VPS IPs, and NS delegation to external nameservers

### VPS & Virtualization (LXD/Incus)

9. **Virtual Machine Management** - Users/groups can create, modify, start, stop, and destroy VMs and containers
10. **Profiles & Images** - System and custom profiles defining CPU, RAM, storage; multiple OS image selections
11. **Networking** - User-created private networks, allocated public IPs, bandwidth controls
12. **FreeIPA Integration for VMs** - Linux VMs auto-enroll in FreeIPA domain for SSO login
13. **Storage Pools** - Multiple storage backends with different performance tiers and pricing

### Billing & Resource Management

14. **Banking Ledger Integration** - Pay for VPS resources using TX.WTF's built-in banking system
15. **Pricing Configuration** - Admin-configurable pricing for CPU, RAM, disk, bandwidth, IPs, storage pools
16. **Resource Limits** - Per-user and per-group quotas for CPU cores, RAM, storage, VMs, IPs, networks
17. **Usage Tracking** - Real-time resource monitoring with billing cycle calculations

### Data Center & Colocation

18. **Rack Space Management** - Users/groups can rent rack U-space on month-to-month or contract basis
19. **Physical Hardware Tracking** - Register and manage physical servers with machine names, specs, and location
20. **Power & Bandwidth Packages** - Base allocations with upgrade options for higher power circuits and bandwidth
21. **Colocation IP Management** - Assign individual IPs or ranges to physical machines
22. **Rack Visualization** - View rack layout with U positions and available space

### External Payment Integration

23. **Square Invoice Integration** - Issue invoices via Square API for traditional payment methods
24. **Payment Sync** - Bidirectional sync between internal ledger and Square invoice status
25. **Customer Management** - Link TX.WTF users to Square customers for invoice delivery

### Email Services (Mail-in-a-Box)

**Shipped (May 2026).** Per-user MiaB mailboxes, webmail SPA, alias
manager, paid quota tiers, mailbox marketplace, and metered attachment
storage billing are all in production. See
[docs/EMAIL.md](../EMAIL.md) for the as-built architecture and API.

### Client SDK & Web Frontend

26. **Python Client SDK** - Extended TxwtfClient with FreeIPAAPI, DNSAPI, VPSAPI, ColocationAPI, InvoiceAPI classes
27. **JavaScript API Client** - Extended TxwtfAPI with methods for all new backend endpoints
28. **Web Dashboards** - VPS, DNS, Colocation, and Invoice management dashboards in the SPA
29. **Admin Settings** - Web-based configuration for VPS pricing, DNS settings, Colocation packages
30. **User Settings** - SSH key management, VPS defaults in user settings

### Testing

31. **Comprehensive Testing** - Unit tests with mocks + integration tests with real FreeIPA/LXD containers

### Event System Integration

32. **Real-time Events** - All state changes emit events via TX.WTF event bus
33. **Event Categories** - Infrastructure and Invoice events with granular types (Email events shipped, see [EMAIL.md](../EMAIL.md))
34. **WebSocket Subscriptions** - Users can subscribe to events for their resources
35. **Audit Trail** - Events enable comprehensive audit logging of all changes

---

## Table of Contents

### Part I: Identity & Access Management
1. [Phase 1: Core FreeIPA Client Module](#phase-1-core-freeipa-client-module)
2. [Phase 2: Authentication Flow Integration](#phase-2-authentication-flow-integration)
3. [Phase 3: User Registration with FreeIPA Support](#phase-3-user-registration-with-freeipa-support)
4. [Phase 4: Bidirectional Group Sync](#phase-4-bidirectional-group-sync)
5. [Phase 5: Permission & Group Mapping](#phase-5-permission--group-mapping)
6. [Phase 6: Caching Configuration](#phase-6-caching-configuration)
7. [Phase 7: API Endpoints](#phase-7-api-endpoints)
8. [Phase 8: Configuration & Settings](#phase-8-configuration--settings)
9. [Phase 9: Unit Testing (Mocked FreeIPA)](#phase-9-unit-testing-mocked-freeipa)
10. [Phase 10: Integration Testing with Real FreeIPA](#phase-10-integration-testing-with-real-freeipa)
11. [Phase 11: Documentation](#phase-11-documentation)

### Part II: Infrastructure Management
12. [Phase 12: Host & Network Resource Management](#phase-12-host--network-resource-management)
13. [Phase 13: DNS & Domain Management](#phase-13-dns--domain-management)

### Part III: VPS & Virtualization
14. [Phase 14: LXD/Incus Core Integration](#phase-14-lxdincus-core-integration)
15. [Phase 15: VM & Container Management](#phase-15-vm--container-management)
16. [Phase 16: Profiles & Images](#phase-16-profiles--images)
17. [Phase 17: VPS Networking](#phase-17-vps-networking)
18. [Phase 18: FreeIPA VM Enrollment](#phase-18-freeipa-vm-enrollment)

### Part IV: Billing & Resource Management
19. [Phase 19: Pricing Configuration](#phase-19-pricing-configuration)
20. [Phase 20: Resource Limits & Quotas](#phase-20-resource-limits--quotas)
21. [Phase 21: Usage Tracking & Billing](#phase-21-usage-tracking--billing)
22. [Phase 22: Banking Ledger Integration](#phase-22-banking-ledger-integration)

### Part V: Data Center & Colocation
23. [Phase 23: Rack & Space Management](#phase-23-rack--space-management)
24. [Phase 24: Physical Hardware Management](#phase-24-physical-hardware-management)
25. [Phase 25: Colocation Networking & IPs](#phase-25-colocation-networking--ips)
26. [Phase 26: Power & Bandwidth Packages](#phase-26-power--bandwidth-packages)
27. [Phase 27: Colocation Billing](#phase-27-colocation-billing)

### Part VI: External Payment Integration
28. [Phase 28: Square Invoice Integration](#phase-28-square-invoice-integration)
29. [Phase 29: Payment Synchronization](#phase-29-payment-synchronization)

### Part VII: Email Services
*Shipped May 2026 — see [docs/EMAIL.md](../EMAIL.md) for the as-built system.*

### Part VIII: Event System Integration
33. [Phase 33: Event System Integration](#phase-33-event-system-integration)

### Part IX: Client SDK & Web Frontend
34. [Phase 34: Python Client SDK Extensions](#phase-34-python-client-sdk-extensions)
35. [Phase 35: JavaScript API Client Extensions](#phase-35-javascript-api-client-extensions)
36. [Phase 36: Web Frontend UI Components](#phase-36-web-frontend-ui-components)

### Appendices
37. [File Structure Summary](#file-structure-summary)
38. [Implementation Order](#implementation-order)
39. [Key Design Decisions](#key-design-decisions-summary)

---

## Phase 1: Core FreeIPA Client Module

> **Phases 1-11 are replaced by [FREEIPA_INTEGRATION.md](FREEIPA_INTEGRATION.md)**: an httpx JSON-RPC
> client (not python-freeipa), one-way sync from txwtf, no LDAP/Kerberos/SPNEGO login into txwtf, no
> auth cache, no custom schema. Kept below for history.

### 1.1 Create `txwtf/core/freeipa.py`

A new module providing:

| Component | Description |
|-----------|-------------|
| `FreeIPAClient` | Async client wrapping `python-freeipa` library for LDAP/Kerberos operations |
| `FreeIPAConfig` | Configuration dataclass for FreeIPA server connection (host, CA cert, etc.) |
| `FreeIPAUser` | Pydantic model representing a FreeIPA user |
| `FreeIPAGroup` | Pydantic model representing a FreeIPA group |
| `FreeIPAAuthBackend` | Abstract interface for authentication backends (allows mocking) |
| `FreeIPAKerberosValidator` | SPNEGO/Kerberos ticket validation for SSO |

**Key Methods:**

```python
# Authentication
authenticate(username, password) -> FreeIPAUser
verify_kerberos_ticket(ticket) -> FreeIPAUser
validate_spnego_token(token) -> FreeIPAUser

# User Management
get_user(username) -> FreeIPAUser
create_user(username, password, email, name, **attrs) -> FreeIPAUser
update_user(username, **attrs) -> FreeIPAUser
delete_user(username) -> bool
search_users(query) -> List[FreeIPAUser]

# Group Management
get_user_groups(username) -> List[FreeIPAGroup]
create_group(group_name, description) -> FreeIPAGroup
add_user_to_group(username, group_name) -> bool
remove_user_from_group(username, group_name) -> bool
sync_group_to_freeipa(txwtf_group) -> FreeIPAGroup
sync_group_from_freeipa(freeipa_group) -> Group

# Custom Attributes
set_user_custom_attr(username, attr_name, value) -> bool
get_user_custom_attr(username, attr_name) -> Any
```

### 1.2 Add Dependencies

Add to `pyproject.toml`:

```toml
python-freeipa = ">=1.0.0"  # FreeIPA JSON-RPC client
gssapi = ">=1.8.0"          # For Kerberos ticket validation and SPNEGO SSO
python-ldap = ">=3.4.0"     # For direct LDAP operations and custom schema
```

### 1.3 Kerberos SSO Support

Implement SPNEGO (Simple and Protected GSSAPI Negotiation Mechanism) for browser-based SSO:

| Component | Description |
|-----------|-------------|
| `KerberosMiddleware` | FastAPI middleware for SPNEGO negotiation |
| `spnego_authenticate()` | Validate `Negotiate` header tokens |
| `get_principal_from_ticket()` | Extract username from Kerberos principal |

**SSO Flow:**

```
1. Browser sends request without auth
2. Server responds with `WWW-Authenticate: Negotiate`
3. Browser obtains Kerberos ticket and sends `Authorization: Negotiate <token>`
4. Server validates ticket via GSSAPI, extracts principal
5. Server creates/syncs local user and issues JWT
```

---

## Phase 2: Authentication Flow Integration

### 2.1 Modify `txwtf/core/__init__.py`

Extend `execute_login()` to support multiple authentication backends:

```
Login Flow:
1. Check if FREEIPA_ENABLED setting is true
2. Check auth cache first (if within cache TTL, use cached result)
3. If enabled, attempt FreeIPA authentication
4. On FreeIPA success:
   a. Create/update shadow User record in local DB
   b. Bidirectional sync FreeIPA groups ↔ TX.WTF groups
   c. Update auth cache
   d. Generate JWT token as normal
5. On FreeIPA unreachable:
   a. If cached auth exists and within TTL, allow login
   b. If no cache or expired, fail (unless fallback enabled)
6. On FreeIPA auth failure, optionally fall back to local auth
```

### 2.2 New Functions in `txwtf/core/__init__.py`

| Function | Description |
|----------|-------------|
| `freeipa_authenticate()` | Authenticate via FreeIPA, returns user info |
| `freeipa_register_user()` | Create new user in FreeIPA |
| `sync_freeipa_user()` | Create/update local shadow user from FreeIPA |
| `sync_freeipa_groups_bidirectional()` | Two-way sync groups between FreeIPA ↔ TX.WTF |
| `push_group_to_freeipa()` | Create/update FreeIPA group from TX.WTF group |
| `pull_group_from_freeipa()` | Create/update TX.WTF group from FreeIPA group |
| `get_auth_backend()` | Factory returning configured auth backend |
| `get_cached_auth()` | Retrieve cached authentication result |
| `set_cached_auth()` | Store authentication result in cache |
| `invalidate_auth_cache()` | Clear cache for user or all users |

### 2.3 Modify User Model (`txwtf/core/model.py`)

Add new fields to `User` table:

| Field | Type | Description |
|-------|------|-------------|
| `auth_provider` | `Enum('local', 'freeipa')` | Authentication source |
| `external_id` | `Optional[str]` | FreeIPA UID/DN |
| `last_freeipa_sync` | `Optional[datetime]` | Last sync from FreeIPA |
| `freeipa_cached_auth_hash` | `Optional[str]` | Hashed password for offline validation |
| `freeipa_cache_expires` | `Optional[datetime]` | When cached auth expires |

### 2.4 Auth Cache Model

New table `FreeIPAAuthCache`:

| Field | Type | Description |
|-------|------|-------------|
| `id` | `int` | Primary key |
| `user_id` | `int` | FK to User |
| `auth_hash` | `str` | Bcrypt hash of validated credentials |
| `validated_at` | `datetime` | When FreeIPA last validated |
| `expires_at` | `datetime` | Cache expiration (default: validated_at + 30 days) |
| `freeipa_groups_snapshot` | `JSON` | Cached group memberships |

---

## Phase 3: User Registration with FreeIPA Support

### 3.1 Modify Registration Flow

Update `register_user()` in `txwtf/core/__init__.py`:

```
Registration Flow:
1. Receive registration request with new `auth_provider` field
2. If auth_provider == 'freeipa' and FREEIPA_ENABLED:
   a. Validate password meets FreeIPA policy
   b. Create user in FreeIPA via API
   c. Add user to default FreeIPA groups (configurable)
   d. Create shadow user in local DB with auth_provider='freeipa'
   e. Sync any TX.WTF-specific attributes to FreeIPA custom attrs
3. If auth_provider == 'local' or FREEIPA_DISABLED:
   a. Create user in local DB only (existing flow)
4. Return user record
```

### 3.2 New/Modified API Models (`txwtf/api/model.py`)

```python
class AuthProvider(str, Enum):
    LOCAL = "local"
    FREEIPA = "freeipa"

class Registration(SQLModel):
    username: str
    password: str
    verify_password: str
    name: str
    email: EmailStr
    auth_provider: AuthProvider = AuthProvider.LOCAL  # NEW: default to local
    add_user_to_default_group: bool = False
```

### 3.3 FreeIPA Custom Schema for TX.WTF Attributes

Define custom LDAP attributes in FreeIPA for TX.WTF-specific data:

| Attribute | LDAP Name | Description |
|-----------|-----------|-------------|
| Avatar URL | `txwtfAvatarUrl` | User's avatar image URL |
| Header Image | `txwtfHeaderImage` | Profile header image |
| Card Image | `txwtfCardImage` | Card/thumbnail image |
| Description | `txwtfDescription` | User bio/description |
| View Count | `txwtfViewCount` | Profile view count |
| Last Login | `txwtfLastLogin` | Last login timestamp |

**Schema Installation Script:** `scripts/freeipa-schema-install.sh`

- Creates custom objectClass `txwtfUser`
- Adds custom attributes to FreeIPA schema
- Configurable via environment or admin API

---

## Phase 4: Bidirectional Group Sync

### 4.1 Sync Strategy

| Direction | Trigger | Behavior |
|-----------|---------|----------|
| FreeIPA → TX.WTF | User login | Sync user's FreeIPA groups to TX.WTF |
| FreeIPA → TX.WTF | Admin trigger | Full sync of all mapped groups |
| FreeIPA → TX.WTF | Periodic job | Background sync (configurable interval) |
| TX.WTF → FreeIPA | Group create | Create corresponding FreeIPA group |
| TX.WTF → FreeIPA | Group add user | Add user to FreeIPA group |
| TX.WTF → FreeIPA | Group remove user | Remove user from FreeIPA group |
| TX.WTF → FreeIPA | Group delete | Delete FreeIPA group (configurable) |
| TX.WTF → FreeIPA | Permission change | Store in FreeIPA group description or custom attr |

### 4.2 Group Mapping Configuration

```python
# Settings stored in registry
freeipa.group_sync_mode: "bidirectional"  # or "freeipa_primary", "txwtf_primary"
freeipa.group_prefix: "txwtf_"  # Prefix for groups created by TX.WTF in FreeIPA
freeipa.auto_create_groups: true  # Auto-create missing groups during sync
freeipa.delete_orphan_groups: false  # Delete groups that no longer exist on source
freeipa.group_mapping: {
    # Explicit mappings override prefix-based naming
    "ipa-admins": "txwtf_admins",
    "ipa-users": "txwtf_users"
}
```

### 4.3 Conflict Resolution

| Conflict | Resolution |
|----------|------------|
| Both sides modified | Configurable: `freeipa_wins`, `txwtf_wins`, `merge`, `manual` |
| Group exists on one side only | Create on other side if `auto_create_groups` enabled |
| User in group on one side only | Add to other side (merge behavior) |
| Permission mismatch | TX.WTF permissions are authoritative (stored in DB) |

### 4.4 Permission Storage in FreeIPA

Store TX.WTF permission codes in FreeIPA group metadata:

- Use group `description` field for JSON-encoded permissions
- Or use custom attribute `txwtfPermissions` (preferred)

---

## Phase 5: Permission & Group Mapping

### 5.1 New Permission Codes (`txwtf/core/codes.py`)

Add new permission codes:

| Permission | Description |
|------------|-------------|
| `FreeIPASyncUser` | Force sync a specific user from FreeIPA |
| `FreeIPASyncUserSelf` | Sync own user data from FreeIPA |
| `FreeIPASyncGroups` | ADMIN: Force sync all FreeIPA groups |
| `FreeIPAConfigRead` | Read FreeIPA configuration |
| `FreeIPAConfigWrite` | ADMIN: Modify FreeIPA configuration |
| `FreeIPACreateUser` | ADMIN: Create users in FreeIPA |
| `FreeIPADeleteUser` | ADMIN: Delete users from FreeIPA |
| `FreeIPAModifyUser` | ADMIN: Modify FreeIPA user attributes |
| `FreeIPACreateGroup` | ADMIN: Create groups in FreeIPA |
| `FreeIPADeleteGroup` | ADMIN: Delete groups from FreeIPA |
| `FreeIPACacheInvalidate` | ADMIN: Invalidate auth cache |

---

## Phase 6: Caching Configuration

### 6.1 Cache TTL Settings

**Industry Standard Reference:** LDAP/AD environments typically use 8-24 hours for credential caching. However, for offline scenarios (like laptops), Windows uses 30 days by default. We'll use **30 days** as the default with configurability.

| Setting | Default | Description |
|---------|---------|-------------|
| `freeipa.cache_ttl_seconds` | `2592000` (30 days) | How long cached auth is valid |
| `freeipa.cache_enabled` | `true` | Enable/disable caching |
| `freeipa.cache_offline_grace_period` | `2592000` (30 days) | Extra time if FreeIPA unreachable |
| `freeipa.cache_refresh_threshold` | `86400` (1 day) | Re-validate if cache older than this |

### 6.2 Caching in Core, API, and Client

**`txwtf/core/freeipa.py`:**

```python
async def get_freeipa_cache_ttl(session: AsyncSession) -> int:
    """Get configured cache TTL in seconds."""
    return await get_setting(session, "freeipa.cache_ttl_seconds", default=2592000)

async def is_auth_cache_valid(session: AsyncSession, user_id: int) -> bool:
    """Check if cached auth is still valid."""
    ...
```

**`txwtf/api/freeipa.py`:**

```python
@router.get("/cache/ttl")
async def get_cache_ttl() -> int:
    """Get current cache TTL setting."""
    ...

@router.put("/cache/ttl")
async def set_cache_ttl(ttl_seconds: int) -> ResponseSchema:
    """Set cache TTL (admin only)."""
    ...
```

**`txwtf/client/txwtf_client.py`:**

```python
class FreeIPAAPI:
    async def get_cache_ttl(self) -> int:
        """Get FreeIPA auth cache TTL."""
        return await self.client.request('GET', '/freeipa/cache/ttl')
    
    async def set_cache_ttl(self, ttl_seconds: int) -> ResponseSchema:
        """Set FreeIPA auth cache TTL."""
        return await self.client.request('PUT', '/freeipa/cache/ttl', 
                                         json={'ttl_seconds': ttl_seconds})
```

### 6.3 Offline Authentication Flow

```
1. User attempts login
2. Check if FreeIPA is reachable (quick ping)
3. If reachable:
   a. Authenticate against FreeIPA
   b. Update cache with new hash and timestamp
4. If unreachable:
   a. Check for valid cache entry
   b. If cache exists and not expired:
      - Validate password against cached hash
      - Log warning about offline auth
      - Allow login with cached permissions
   c. If no cache or expired:
      - Deny login with appropriate error
```

---

## Phase 7: API Endpoints

### 7.1 New Router: `txwtf/api/freeipa.py`

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/freeipa/status` | GET | FreeIPA connection status |
| `/freeipa/sync/user/{username}` | POST | Force sync specific user |
| `/freeipa/sync/groups` | POST | Force sync all group mappings |
| `/freeipa/sync/groups/{group_name}` | POST | Sync specific group bidirectionally |
| `/freeipa/config` | GET | Get FreeIPA configuration (sanitized) |
| `/freeipa/config` | PUT | Update FreeIPA configuration (admin) |
| `/freeipa/test` | POST | Test FreeIPA connection |
| `/freeipa/cache/ttl` | GET | Get cache TTL setting |
| `/freeipa/cache/ttl` | PUT | Set cache TTL (admin) |
| `/freeipa/cache/invalidate` | POST | Invalidate cache for user(s) |
| `/freeipa/cache/status` | GET | Get cache statistics |
| `/freeipa/user` | POST | Create user in FreeIPA (admin) |
| `/freeipa/user/{username}` | PUT | Update FreeIPA user (admin) |
| `/freeipa/user/{username}` | DELETE | Delete FreeIPA user (admin) |
| `/freeipa/negotiate` | GET | SPNEGO SSO endpoint |

### 7.2 Modify Existing Endpoints

**`/user/register`:**

- Add `auth_provider` field to request (defaults to `local`)
- When `auth_provider=freeipa`, create user in FreeIPA first
- Validate FreeIPA is enabled before allowing FreeIPA registration

**`/user/login`:**

- Add optional `auth_provider` hint (auto-detect if not provided)
- Support `Authorization: Negotiate` header for SSO
- Check cache before hitting FreeIPA

### 7.3 New Client Methods (`txwtf/client/txwtf_client.py`)

```python
class FreeIPAAPI:
    def __init__(self, client: TxwtfClient):
        self.client = client
    
    async def status(self) -> Dict[str, Any]:
        """Get FreeIPA connection status."""
        
    async def sync_user(self, username: str) -> User:
        """Force sync user from FreeIPA."""
        
    async def sync_groups(self) -> List[Group]:
        """Sync all groups bidirectionally."""
        
    async def get_config(self) -> Dict[str, Any]:
        """Get FreeIPA configuration."""
        
    async def set_config(self, **config) -> ResponseSchema:
        """Update FreeIPA configuration."""
        
    async def get_cache_ttl(self) -> int:
        """Get cache TTL in seconds."""
        
    async def set_cache_ttl(self, ttl_seconds: int) -> ResponseSchema:
        """Set cache TTL."""
        
    async def invalidate_cache(self, username: Optional[str] = None) -> ResponseSchema:
        """Invalidate auth cache."""
        
    async def create_user(self, username: str, password: str, 
                          email: str, name: str) -> User:
        """Create user in FreeIPA."""
        
    async def update_user(self, username: str, **attrs) -> User:
        """Update FreeIPA user attributes."""
        
    async def delete_user(self, username: str) -> ResponseSchema:
        """Delete user from FreeIPA."""
```

---

## Phase 8: Configuration & Settings

### 8.1 Environment Variables

| Variable | Description | Default |
|----------|-------------|---------|
| `TXWTF_FREEIPA_ENABLED` | Enable FreeIPA integration | `false` |
| `TXWTF_FREEIPA_HOST` | FreeIPA server hostname | - |
| `TXWTF_FREEIPA_VERIFY_SSL` | Verify SSL certificate | `true` |
| `TXWTF_FREEIPA_CA_CERT` | Path to CA certificate | - |
| `TXWTF_FREEIPA_BIND_USER` | Service account for lookups | - |
| `TXWTF_FREEIPA_BIND_PASSWORD` | Service account password | - |
| `TXWTF_FREEIPA_USER_BASE_DN` | LDAP user search base | - |
| `TXWTF_FREEIPA_GROUP_BASE_DN` | LDAP group search base | - |
| `TXWTF_FREEIPA_FALLBACK_LOCAL` | Allow local auth fallback | `true` |
| `TXWTF_FREEIPA_AUTO_CREATE_USER` | Auto-create local shadow users | `true` |
| `TXWTF_FREEIPA_GROUP_SYNC_MODE` | `bidirectional`, `freeipa_primary`, `txwtf_primary` | `bidirectional` |
| `TXWTF_FREEIPA_CACHE_TTL` | Auth cache TTL in seconds | `2592000` (30 days) |
| `TXWTF_FREEIPA_SSO_ENABLED` | Enable Kerberos SPNEGO SSO | `true` |
| `TXWTF_FREEIPA_KEYTAB_PATH` | Path to service keytab for SSO | `/etc/krb5.keytab` |
| `TXWTF_FREEIPA_SERVICE_PRINCIPAL` | Service principal name | `HTTP/hostname@REALM` |

### 8.2 Settings in Registry/DB

These are runtime-configurable via API:

| Setting Path | Type | Default | Description |
|--------------|------|---------|-------------|
| `freeipa.enabled` | bool | false | Master enable switch |
| `freeipa.cache_ttl_seconds` | int | 2592000 | Auth cache TTL |
| `freeipa.cache_enabled` | bool | true | Enable/disable caching |
| `freeipa.cache_offline_grace` | int | 2592000 | Offline grace period |
| `freeipa.group_sync_mode` | str | "bidirectional" | Sync direction |
| `freeipa.group_prefix` | str | "txwtf_" | Prefix for created groups |
| `freeipa.auto_create_groups` | bool | true | Auto-create missing groups |
| `freeipa.sso_enabled` | bool | true | Enable SPNEGO SSO |
| `freeipa.default_groups` | list | ["users"] | Default groups for new users |
| `freeipa.sync_custom_attrs` | bool | true | Sync TX.WTF attrs to FreeIPA |

---

## Phase 9: Unit Testing (Mocked FreeIPA)

### 9.1 Create `tests/test_freeipa.py`

**Mock Strategy:**

- Create `MockFreeIPAClient` implementing `FreeIPAAuthBackend` interface
- Use `pytest` fixtures to inject mock client
- Test all authentication flows without real FreeIPA

**Test Cases:**

| Test | Description |
|------|-------------|
| `test_freeipa_auth_success` | Valid credentials authenticate |
| `test_freeipa_auth_failure` | Invalid credentials rejected |
| `test_freeipa_user_sync` | User data correctly synced to local DB |
| `test_freeipa_group_mapping` | Groups correctly mapped |
| `test_freeipa_fallback_local` | Local auth works when FreeIPA down |
| `test_freeipa_disabled` | System works normally when disabled |
| `test_freeipa_permission_inheritance` | FreeIPA groups grant correct permissions |
| `test_freeipa_user_not_in_ipa` | Local-only user still works |
| `test_freeipa_registration_creates_ipa_user` | Registration with auth_provider=freeipa creates IPA user |
| `test_freeipa_registration_local_only` | Registration with auth_provider=local skips IPA |
| `test_freeipa_bidirectional_group_sync` | Groups sync both directions |
| `test_freeipa_push_group_to_ipa` | TX.WTF group creation pushes to FreeIPA |
| `test_freeipa_pull_group_from_ipa` | FreeIPA group syncs to TX.WTF |
| `test_freeipa_cache_valid` | Cached auth allows login |
| `test_freeipa_cache_expired` | Expired cache denies login |
| `test_freeipa_cache_offline` | Offline mode uses cache |
| `test_freeipa_cache_refresh` | Cache refreshes when threshold passed |
| `test_freeipa_sso_spnego` | SPNEGO token validates correctly |
| `test_freeipa_custom_attrs_sync` | Custom attributes sync to FreeIPA |

### 9.2 Create `tests/mocks/freeipa_mock.py`

```python
class MockFreeIPAClient:
    def __init__(
        self,
        users: Dict[str, MockIPAUser],
        groups: Dict[str, MockIPAGroup],
        is_reachable: bool = True
    ):
        self._users = users
        self._groups = groups
        self._is_reachable = is_reachable
        self._created_users = []
        self._created_groups = []
    
    async def authenticate(self, username: str, password: str) -> FreeIPAUser:
        if not self._is_reachable:
            raise FreeIPAConnectionError("FreeIPA server unreachable")
        ...
    
    async def create_user(
        self,
        username: str,
        password: str,
        email: str,
        name: str,
        **attrs
    ) -> FreeIPAUser:
        """Mock user creation - stores in memory."""
        ...
    
    async def get_user_groups(self, username: str) -> List[FreeIPAGroup]:
        ...
    
    async def create_group(self, group_name: str, description: str) -> FreeIPAGroup:
        """Mock group creation."""
        ...
    
    async def add_user_to_group(self, username: str, group_name: str) -> bool:
        ...
    
    async def validate_spnego_token(self, token: bytes) -> FreeIPAUser:
        """Mock SPNEGO validation."""
        ...
    
    def set_reachable(self, reachable: bool):
        """Toggle FreeIPA availability for testing offline mode."""
        self._is_reachable = reachable
```

### 9.3 Pytest Fixtures in `tests/conftest.py`

```python
@pytest.fixture
def mock_freeipa_users():
    """Default test users for FreeIPA mock."""
    return {
        "ipaadmin": MockIPAUser(
            username="ipaadmin",
            password="Admin123456",
            email="admin@test.local",
            name="IPA Admin",
            groups=["admins", "txwtf_admins"]
        ),
        "ipatrader": MockIPAUser(
            username="ipatrader", 
            password="Trader123456",
            email="trader@test.local",
            name="IPA Trader",
            groups=["users", "txwtf_traders"]
        ),
    }

@pytest.fixture
def mock_freeipa_groups():
    """Default test groups for FreeIPA mock."""
    return {
        "admins": MockIPAGroup(name="admins", gid=1000),
        "users": MockIPAGroup(name="users", gid=1001),
        "txwtf_admins": MockIPAGroup(name="txwtf_admins", gid=2000),
        "txwtf_traders": MockIPAGroup(name="txwtf_traders", gid=2001),
    }

@pytest.fixture
def mock_freeipa_client(mock_freeipa_users, mock_freeipa_groups):
    """Provide a mock FreeIPA client with test data."""
    return MockFreeIPAClient(
        users=mock_freeipa_users,
        groups=mock_freeipa_groups
    )

@pytest.fixture
def mock_freeipa_offline(mock_freeipa_users, mock_freeipa_groups):
    """Mock FreeIPA client that simulates offline/unreachable state."""
    client = MockFreeIPAClient(
        users=mock_freeipa_users,
        groups=mock_freeipa_groups,
        is_reachable=False
    )
    return client

@pytest.fixture
def freeipa_enabled_app(mock_freeipa_client):
    """Create app with FreeIPA enabled using mock client."""
    ...
```

---

## Phase 10: Integration Testing with Real FreeIPA

### 10.1 New Docker Compose File: `docker-compose.freeipa-test.yml`

```yaml
services:
  freeipa:
    image: freeipa/freeipa-server:fedora-42
    container_name: txwtf-test-freeipa
    hostname: ipa.test.local
    environment:
      IPA_SERVER_INSTALL_OPTS: >-
        --realm=TEST.LOCAL
        --domain=test.local
        --ds-password=DirectoryManager123
        --admin-password=Admin123456
        --no-ntp
        --unattended
    volumes:
      - freeipa-data:/data
      - ./scripts/freeipa-schema-install.sh:/scripts/schema-install.sh:ro
    sysctls:
      - net.ipv6.conf.all.disable_ipv6=0
    ports:
      - "8443:443"
      - "8389:389"
      - "8636:636"
      - "8088:88/tcp"
      - "8088:88/udp"
      - "8464:464/tcp"
      - "8464:464/udp"
    healthcheck:
      test: ["CMD", "ipa", "ping"]
      interval: 30s
      timeout: 10s
      retries: 20
      start_period: 300s
    networks:
      txwtf-freeipa:
        aliases:
          - ipa.test.local

  postgres:
    image: postgres:16-alpine
    container_name: txwtf-freeipa-postgres
    environment:
      POSTGRES_USER: txwtf
      POSTGRES_PASSWORD: txwtf_test_password
      POSTGRES_DB: txwtf
    ports:
      - "5434:5432"
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U txwtf -d txwtf"]
      interval: 5s
      timeout: 3s
      retries: 10
    networks:
      - txwtf-freeipa

  redis:
    image: valkey/valkey:9.1.2-alpine
    container_name: txwtf-freeipa-redis
    ports:
      - "6381:6379"
    command: valkey-server --appendonly yes
    healthcheck:
      test: ["CMD", "valkey-cli", "ping"]
      interval: 5s
      timeout: 3s
      retries: 5
    networks:
      - txwtf-freeipa

  backend:
    build:
      context: .
      dockerfile: Dockerfile.freeipa-test
    container_name: txwtf-freeipa-backend
    hostname: txwtf.test.local
    depends_on:
      freeipa:
        condition: service_healthy
      postgres:
        condition: service_healthy
      redis:
        condition: service_healthy
    environment:
      # Database
      TXWTF_DB_URL: postgresql+asyncpg://txwtf:txwtf_test_password@postgres:5432/txwtf
      TXWTF_REDIS_URL: redis://redis:6379/0
      TXWTF_BACKEND_HOSTNAME: 0.0.0.0
      TXWTF_BACKEND_PORT: 8086
      TXWTF_JWT_SECRET: freeipa-test-secret-key
      # FreeIPA
      TXWTF_FREEIPA_ENABLED: "true"
      TXWTF_FREEIPA_HOST: ipa.test.local
      TXWTF_FREEIPA_VERIFY_SSL: "false"
      TXWTF_FREEIPA_BIND_USER: admin
      TXWTF_FREEIPA_BIND_PASSWORD: Admin123456
      TXWTF_FREEIPA_FALLBACK_LOCAL: "true"
      TXWTF_FREEIPA_GROUP_SYNC_MODE: bidirectional
      TXWTF_FREEIPA_CACHE_TTL: "2592000"
      TXWTF_FREEIPA_SSO_ENABLED: "true"
      TXWTF_FREEIPA_KEYTAB_PATH: /etc/krb5.keytab
      KRB5_CONFIG: /etc/krb5.conf
    volumes:
      - .:/app
      - ./tests/fixtures/krb5.conf:/etc/krb5.conf:ro
    ports:
      - "8087:8086"
    networks:
      txwtf-freeipa:
        aliases:
          - txwtf.test.local
    command: ["python", "-m", "txwtf", "test-backend", "--host=0.0.0.0"]

networks:
  txwtf-freeipa:
    driver: bridge

volumes:
  freeipa-data:
```

### 10.2 New Dockerfile: `Dockerfile.freeipa-test`

```dockerfile
FROM python:3.12-slim

WORKDIR /app

# Install system dependencies including Kerberos
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libpq-dev \
    curl \
    git \
    # Kerberos client
    krb5-user \
    libkrb5-dev \
    # LDAP client
    libldap2-dev \
    libsasl2-dev \
    # FreeIPA client dependencies
    libssl-dev \
    && rm -rf /var/lib/apt/lists/*

# Install poetry using official installer
ENV POETRY_HOME=/opt/poetry
ENV POETRY_VERSION=1.8.2
RUN curl -sSL https://install.python-poetry.org | python3 - && \
    ln -s /opt/poetry/bin/poetry /usr/local/bin/poetry

# Configure poetry to not create virtual environment (we're in a container)
ENV POETRY_VIRTUALENVS_CREATE=false

# Copy dependency files
COPY pyproject.toml poetry.lock* ./

# Install dependencies
RUN poetry lock && poetry install --no-interaction --no-ansi --with dev

# Install additional drivers
RUN pip install --no-cache-dir \
    asyncpg \
    psycopg2-binary \
    redis \
    aioredis \
    python-freeipa \
    gssapi \
    python-ldap

# Copy application code
COPY . .

# Install package
RUN pip install -e .

ENV PYTHONPATH=/app

EXPOSE 8086
```

### 10.3 FreeIPA Test Setup Script: `scripts/freeipa-test-setup.sh`

```bash
#!/bin/bash
# Run inside FreeIPA container after startup to create test data

set -e

echo "Waiting for FreeIPA to be fully ready..."
until ipa ping &>/dev/null; do
    sleep 5
done

echo "Authenticating as admin..."
echo "Admin123456" | kinit admin

echo "Installing TX.WTF custom schema..."
/scripts/schema-install.sh || true

echo "Creating test users..."
# Admin user
ipa user-add ipaadmin --first=IPA --last=Admin \
    --email=ipaadmin@test.local \
    --password <<< $'Admin123456\nAdmin123456' || true

# Trader user  
ipa user-add ipatrader --first=IPA --last=Trader \
    --email=ipatrader@test.local \
    --password <<< $'Trader123456\nTrader123456' || true

# Viewer user
ipa user-add ipaviewer --first=IPA --last=Viewer \
    --email=ipaviewer@test.local \
    --password <<< $'Viewer123456\nViewer123456' || true

echo "Creating test groups..."
ipa group-add txwtf_admins --desc="TX.WTF Administrators" || true
ipa group-add txwtf_traders --desc="TX.WTF Traders" || true
ipa group-add txwtf_viewers --desc="TX.WTF Viewers" || true
ipa group-add txwtf_users --desc="TX.WTF Default Users" || true

echo "Adding users to groups..."
ipa group-add-member txwtf_admins --users=ipaadmin || true
ipa group-add-member txwtf_traders --users=ipatrader || true
ipa group-add-member txwtf_viewers --users=ipaviewer || true
ipa group-add-member txwtf_users --users=ipaadmin,ipatrader,ipaviewer || true

echo "Creating service principal for SSO..."
ipa service-add HTTP/txwtf.test.local@TEST.LOCAL || true
ipa-getkeytab -s ipa.test.local -p HTTP/txwtf.test.local@TEST.LOCAL \
    -k /tmp/txwtf.keytab || true

echo "FreeIPA test setup complete!"
```

### 10.4 Custom Schema Script: `scripts/freeipa-schema-install.sh`

```bash
#!/bin/bash
# Install TX.WTF custom LDAP schema in FreeIPA

set -e

SCHEMA_FILE="/tmp/txwtf-schema.ldif"

cat > "$SCHEMA_FILE" << 'EOF'
dn: cn=schema
changetype: modify
add: attributeTypes
attributeTypes: ( 1.3.6.1.4.1.99999.1.1.1
  NAME 'txwtfAvatarUrl'
  DESC 'TX.WTF user avatar URL'
  EQUALITY caseIgnoreMatch
  SUBSTR caseIgnoreSubstringsMatch
  SYNTAX 1.3.6.1.4.1.1466.115.121.1.15
  SINGLE-VALUE )
-
add: attributeTypes
attributeTypes: ( 1.3.6.1.4.1.99999.1.1.2
  NAME 'txwtfDescription'
  DESC 'TX.WTF user description'
  EQUALITY caseIgnoreMatch
  SUBSTR caseIgnoreSubstringsMatch
  SYNTAX 1.3.6.1.4.1.1466.115.121.1.15
  SINGLE-VALUE )
-
add: attributeTypes
attributeTypes: ( 1.3.6.1.4.1.99999.1.1.3
  NAME 'txwtfHeaderImage'
  DESC 'TX.WTF profile header image URL'
  EQUALITY caseIgnoreMatch
  SYNTAX 1.3.6.1.4.1.1466.115.121.1.15
  SINGLE-VALUE )
-
add: attributeTypes
attributeTypes: ( 1.3.6.1.4.1.99999.1.1.4
  NAME 'txwtfCardImage'
  DESC 'TX.WTF card/thumbnail image URL'
  EQUALITY caseIgnoreMatch
  SYNTAX 1.3.6.1.4.1.1466.115.121.1.15
  SINGLE-VALUE )
-
add: attributeTypes
attributeTypes: ( 1.3.6.1.4.1.99999.1.1.5
  NAME 'txwtfViewCount'
  DESC 'TX.WTF profile view count'
  EQUALITY integerMatch
  SYNTAX 1.3.6.1.4.1.1466.115.121.1.27
  SINGLE-VALUE )
-
add: attributeTypes
attributeTypes: ( 1.3.6.1.4.1.99999.1.1.6
  NAME 'txwtfLastLogin'
  DESC 'TX.WTF last login timestamp'
  EQUALITY generalizedTimeMatch
  SYNTAX 1.3.6.1.4.1.1466.115.121.1.24
  SINGLE-VALUE )
-
add: attributeTypes  
attributeTypes: ( 1.3.6.1.4.1.99999.1.1.7
  NAME 'txwtfPermissions'
  DESC 'TX.WTF group permissions JSON'
  EQUALITY caseIgnoreMatch
  SYNTAX 1.3.6.1.4.1.1466.115.121.1.15
  SINGLE-VALUE )
-
add: objectClasses
objectClasses: ( 1.3.6.1.4.1.99999.1.2.1
  NAME 'txwtfUser'
  DESC 'TX.WTF user auxiliary class'
  SUP top
  AUXILIARY
  MAY ( txwtfAvatarUrl $ txwtfDescription $ txwtfHeaderImage $ 
        txwtfCardImage $ txwtfViewCount $ txwtfLastLogin ) )
-
add: objectClasses
objectClasses: ( 1.3.6.1.4.1.99999.1.2.2
  NAME 'txwtfGroup'
  DESC 'TX.WTF group auxiliary class'
  SUP top
  AUXILIARY
  MAY ( txwtfPermissions ) )
EOF

echo "Applying TX.WTF schema to FreeIPA..."
ldapmodify -x -D "cn=Directory Manager" -w DirectoryManager123 \
    -H ldap://localhost -f "$SCHEMA_FILE"

echo "Schema installed successfully!"
```

### 10.5 Integration Test File: `tests/integration/test_freeipa_integration.py`

**Test Cases:**

| Test | Description |
|------|-------------|
| `test_freeipa_login_admin` | Admin user can login and has admin permissions |
| `test_freeipa_login_trader` | Trader user has trading permissions |
| `test_freeipa_login_viewer` | Viewer has read-only permissions |
| `test_freeipa_group_sync_bidirectional` | Groups sync correctly both ways |
| `test_freeipa_permission_check` | FreeIPA user permissions work with API |
| `test_freeipa_bank_transfer` | Trader can execute bank transfers |
| `test_freeipa_market_order` | Trader can place market orders |
| `test_freeipa_viewer_denied` | Viewer cannot modify resources |
| `test_freeipa_user_update_sync` | User update in FreeIPA reflects in TX.WTF |
| `test_freeipa_and_local_users` | Mixed FreeIPA + local users work together |
| `test_freeipa_register_new_user` | New user registration creates FreeIPA user |
| `test_freeipa_register_local_fallback` | Can still register local-only user |
| `test_freeipa_create_group_pushes_to_ipa` | TX.WTF group creation syncs to FreeIPA |
| `test_freeipa_group_membership_sync` | User added to TX.WTF group appears in FreeIPA |
| `test_freeipa_cache_works` | Cached auth allows login when IPA down |
| `test_freeipa_cache_expires` | Expired cache forces re-auth |
| `test_freeipa_sso_negotiate` | SPNEGO SSO login works |
| `test_freeipa_custom_attrs` | TX.WTF attributes stored in FreeIPA |
| `test_freeipa_custom_attrs_sync_back` | FreeIPA attr changes sync to TX.WTF |

### 10.6 Test Script: `scripts/freeipa-integration-test.sh`

```bash
#!/bin/bash
# Launch FreeIPA integration test environment

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
COMPOSE_FILE="$PROJECT_DIR/docker-compose.freeipa-test.yml"

# Usage:
#   ./scripts/freeipa-integration-test.sh              # Run full test suite
#   ./scripts/freeipa-integration-test.sh --shell      # Interactive shell
#   ./scripts/freeipa-integration-test.sh --down       # Cleanup
#   ./scripts/freeipa-integration-test.sh --setup-only # Just start containers
#   ./scripts/freeipa-integration-test.sh --logs       # View logs
```

---

## Phase 11: Documentation

### 11.1 New Doc: `docs/FREEIPA_INTEGRATION.md`

Contents:

1. Overview & Architecture
2. Prerequisites & Requirements
3. Configuration Guide
4. User Registration (Local vs FreeIPA)
5. Kerberos SSO Setup
6. Group Mapping & Bidirectional Sync
7. Custom Attribute Schema
8. Caching & Offline Authentication
9. Permission Mapping Reference
10. Troubleshooting Guide
11. Security Considerations

### 11.2 Update Existing Docs

- `docs/PERMISSIONS.md` - Add FreeIPA-related permissions
- `docs/DOCKER.md` - Add FreeIPA test container info
- `docs/INTEGRATION_TESTING.md` - Add FreeIPA test suite

---

## Phase 12: Host & Network Resource Management

> **The identity half of this phase is replaced by [FREEIPA_INTEGRATION.md](FREEIPA_INTEGRATION.md)**
> (D5, D7): txwtf manages only the hosts, HBAC rules and sudo rules of machines registered through it,
> with five permission codes instead of the list in 12.4; FreeIPA's own UI and CLI administer the rest.
> DNS (Phase 13) is not part of that track.

This phase extends TX.WTF to serve as a web-based administration interface for FreeIPA's identity management features, allowing admins to manage host access, HBAC rules, sudo rules, SSH keys, and services.

### 12.1 New FreeIPA Resource Models (`txwtf/core/freeipa.py`)

#### Host Management Models

```python
class FreeIPAHost(SQLModel):
    """Represents a host/machine in FreeIPA."""
    fqdn: str                           # e.g., "server1.test.local"
    description: Optional[str]
    ip_addresses: List[str]             # IPv4/IPv6 addresses
    mac_addresses: List[str]
    ssh_public_keys: List[str]          # Host SSH keys
    os: Optional[str]                   # Operating system
    host_groups: List[str]              # Groups this host belongs to
    enrolled: bool                      # Whether host is enrolled
    managed_by: Optional[str]           # Managing host
    
class FreeIPAHostGroup(SQLModel):
    """Group of hosts for rule application."""
    name: str
    description: Optional[str]
    hosts: List[str]                    # Member host FQDNs
    host_groups: List[str]              # Nested host groups
```

#### HBAC (Host-Based Access Control) Models

```python
class FreeIPAHBACRule(SQLModel):
    """Host-Based Access Control rule."""
    name: str
    description: Optional[str]
    enabled: bool
    access_type: Literal["allow", "deny"]
    # Who
    users: List[str]                    # User logins
    user_groups: List[str]              # User group names
    # Where  
    hosts: List[str]                    # Host FQDNs
    host_groups: List[str]              # Host group names
    # What service
    services: List[str]                 # PAM services (sshd, login, sudo, etc.)
    service_groups: List[str]           # Service group names
    # Category flags (when set, applies to ALL of that type)
    user_category: Optional[Literal["all"]]
    host_category: Optional[Literal["all"]]
    service_category: Optional[Literal["all"]]

class FreeIPAHBACService(SQLModel):
    """PAM service for HBAC rules."""
    name: str                           # e.g., "sshd", "login", "sudo"
    description: Optional[str]

class FreeIPAHBACServiceGroup(SQLModel):
    """Group of PAM services."""
    name: str
    description: Optional[str]
    services: List[str]
```

#### Sudo Rule Models

```python
class FreeIPASudoRule(SQLModel):
    """Sudo access rule."""
    name: str
    description: Optional[str]
    enabled: bool
    # Who
    users: List[str]
    user_groups: List[str]
    # Where
    hosts: List[str]
    host_groups: List[str]
    # What commands
    allow_commands: List[str]           # Allowed sudo commands
    allow_command_groups: List[str]
    deny_commands: List[str]            # Denied sudo commands
    deny_command_groups: List[str]
    # Run as
    run_as_users: List[str]             # Run as these users
    run_as_groups: List[str]            # Run as these groups
    # Options
    options: List[str]                  # sudoers options (!authenticate, etc.)
    # Category flags
    user_category: Optional[Literal["all"]]
    host_category: Optional[Literal["all"]]
    command_category: Optional[Literal["all"]]
    run_as_user_category: Optional[Literal["all"]]
    run_as_group_category: Optional[Literal["all"]]

class FreeIPASudoCommand(SQLModel):
    """Sudo command definition."""
    command: str                        # e.g., "/usr/bin/systemctl"
    description: Optional[str]

class FreeIPASudoCommandGroup(SQLModel):
    """Group of sudo commands."""
    name: str
    description: Optional[str]
    commands: List[str]
```

#### SSH Key & Service Models

```python
class FreeIPASSHKey(SQLModel):
    """SSH public key."""
    key: str                            # The public key content
    fingerprint: str                    # Key fingerprint
    key_type: str                       # rsa, ed25519, ecdsa, etc.
    comment: Optional[str]              # Key comment
    
class FreeIPAService(SQLModel):
    """Kerberos service principal."""
    principal: str                      # e.g., "HTTP/web.test.local@TEST.LOCAL"
    host: str                           # Host FQDN
    service_type: str                   # HTTP, ldap, nfs, etc.
    managed_by: Optional[str]
```

#### DNS Models (Optional)

```python
class FreeIPADNSRecord(SQLModel):
    """DNS record in FreeIPA-managed zone."""
    name: str                           # Record name
    zone: str                           # DNS zone
    record_type: str                    # A, AAAA, CNAME, PTR, MX, TXT, SRV
    record_data: str                    # Record value
    ttl: Optional[int]
```

### 12.2 Extended FreeIPAClient Methods

```python
class FreeIPAClient:
    # ... existing methods from Phase 1 ...
    
    # ==================== Host Management ====================
    
    async def get_hosts(self, search: str = None) -> List[FreeIPAHost]:
        """List all hosts or search by pattern."""
    
    async def get_host(self, fqdn: str) -> FreeIPAHost:
        """Get details of a specific host."""
    
    async def add_host(
        self, 
        fqdn: str,
        description: str = None,
        ip_address: str = None,
        force: bool = False
    ) -> FreeIPAHost:
        """Register a new host in FreeIPA."""
    
    async def delete_host(self, fqdn: str, update_dns: bool = True) -> bool:
        """Remove a host from FreeIPA."""
    
    async def disable_host(self, fqdn: str) -> bool:
        """Disable a host (revoke keytab)."""
    
    async def get_host_groups(self) -> List[FreeIPAHostGroup]:
        """List all host groups."""
    
    async def add_host_to_group(self, fqdn: str, group: str) -> bool:
        """Add host to a host group."""
    
    async def remove_host_from_group(self, fqdn: str, group: str) -> bool:
        """Remove host from a host group."""
    
    # ==================== HBAC Rules ====================
    
    async def get_hbac_rules(self) -> List[FreeIPAHBACRule]:
        """List all HBAC rules."""
    
    async def get_hbac_rule(self, name: str) -> FreeIPAHBACRule:
        """Get details of a specific HBAC rule."""
    
    async def create_hbac_rule(
        self,
        name: str,
        description: str = None,
        users: List[str] = None,
        user_groups: List[str] = None,
        hosts: List[str] = None,
        host_groups: List[str] = None,
        services: List[str] = None,
        service_groups: List[str] = None,
        user_category: str = None,
        host_category: str = None,
        service_category: str = None
    ) -> FreeIPAHBACRule:
        """Create a new HBAC rule."""
    
    async def modify_hbac_rule(self, name: str, **attrs) -> FreeIPAHBACRule:
        """Modify an existing HBAC rule."""
    
    async def delete_hbac_rule(self, name: str) -> bool:
        """Delete an HBAC rule."""
    
    async def enable_hbac_rule(self, name: str) -> bool:
        """Enable an HBAC rule."""
    
    async def disable_hbac_rule(self, name: str) -> bool:
        """Disable an HBAC rule."""
    
    async def add_user_to_hbac_rule(
        self, 
        rule: str, 
        users: List[str] = None,
        user_groups: List[str] = None
    ) -> bool:
        """Add users/groups to an HBAC rule."""
    
    async def add_host_to_hbac_rule(
        self,
        rule: str,
        hosts: List[str] = None,
        host_groups: List[str] = None
    ) -> bool:
        """Add hosts/host groups to an HBAC rule."""
    
    async def add_service_to_hbac_rule(
        self,
        rule: str,
        services: List[str] = None,
        service_groups: List[str] = None
    ) -> bool:
        """Add services to an HBAC rule."""
    
    async def test_hbac_rule(
        self,
        user: str,
        host: str,
        service: str
    ) -> Dict[str, Any]:
        """Test if a user would be granted access via HBAC."""
    
    async def get_hbac_services(self) -> List[FreeIPAHBACService]:
        """List all HBAC services."""
    
    async def get_hbac_service_groups(self) -> List[FreeIPAHBACServiceGroup]:
        """List all HBAC service groups."""
    
    # ==================== Sudo Rules ====================
    
    async def get_sudo_rules(self) -> List[FreeIPASudoRule]:
        """List all sudo rules."""
    
    async def get_sudo_rule(self, name: str) -> FreeIPASudoRule:
        """Get details of a specific sudo rule."""
    
    async def create_sudo_rule(
        self,
        name: str,
        description: str = None,
        users: List[str] = None,
        user_groups: List[str] = None,
        hosts: List[str] = None,
        host_groups: List[str] = None,
        allow_commands: List[str] = None,
        deny_commands: List[str] = None,
        run_as_users: List[str] = None,
        run_as_groups: List[str] = None,
        options: List[str] = None
    ) -> FreeIPASudoRule:
        """Create a new sudo rule."""
    
    async def modify_sudo_rule(self, name: str, **attrs) -> FreeIPASudoRule:
        """Modify an existing sudo rule."""
    
    async def delete_sudo_rule(self, name: str) -> bool:
        """Delete a sudo rule."""
    
    async def enable_sudo_rule(self, name: str) -> bool:
        """Enable a sudo rule."""
    
    async def disable_sudo_rule(self, name: str) -> bool:
        """Disable a sudo rule."""
    
    async def get_sudo_commands(self) -> List[FreeIPASudoCommand]:
        """List all sudo commands."""
    
    async def add_sudo_command(
        self, 
        command: str, 
        description: str = None
    ) -> FreeIPASudoCommand:
        """Add a sudo command definition."""
    
    async def get_sudo_command_groups(self) -> List[FreeIPASudoCommandGroup]:
        """List all sudo command groups."""
    
    # ==================== SSH Key Management ====================
    
    async def get_user_ssh_keys(self, username: str) -> List[FreeIPASSHKey]:
        """Get SSH public keys for a user."""
    
    async def add_user_ssh_key(self, username: str, ssh_key: str) -> FreeIPASSHKey:
        """Add an SSH public key to a user."""
    
    async def remove_user_ssh_key(self, username: str, ssh_key: str) -> bool:
        """Remove an SSH public key from a user."""
    
    async def get_host_ssh_keys(self, fqdn: str) -> List[FreeIPASSHKey]:
        """Get SSH host keys for a host."""
    
    # ==================== Service Management ====================
    
    async def get_services(self, host: str = None) -> List[FreeIPAService]:
        """List Kerberos service principals."""
    
    async def add_service(
        self,
        service_type: str,
        host: str,
        force: bool = False
    ) -> FreeIPAService:
        """Add a new Kerberos service principal."""
    
    async def delete_service(self, principal: str) -> bool:
        """Delete a service principal."""
    
    async def get_service_keytab(self, principal: str) -> bytes:
        """Retrieve keytab for a service (admin only)."""
    
    # ==================== DNS Management (if enabled) ====================
    
    async def get_dns_zones(self) -> List[str]:
        """List DNS zones managed by FreeIPA."""
    
    async def get_dns_records(
        self, 
        zone: str, 
        name: str = None
    ) -> List[FreeIPADNSRecord]:
        """List DNS records in a zone."""
    
    async def add_dns_record(
        self,
        zone: str,
        name: str,
        record_type: str,
        record_data: str,
        ttl: int = None
    ) -> FreeIPADNSRecord:
        """Add a DNS record."""
    
    async def delete_dns_record(
        self,
        zone: str,
        name: str,
        record_type: str,
        record_data: str
    ) -> bool:
        """Delete a DNS record."""
    
    # ==================== Access Simulation ====================
    
    async def simulate_user_access(
        self,
        username: str,
        target_host: str = None
    ) -> Dict[str, Any]:
        """
        Simulate what access a user has across the domain.
        
        Returns:
            - hosts they can access (via HBAC)
            - sudo privileges per host
            - services they can use
        """
```

### 12.3 New API Endpoints for Resource Management

Add to `txwtf/api/freeipa.py`:

```python
# ==================== Host Management ====================

@router.get("/hosts", response_model=List[FreeIPAHost])
async def list_hosts(search: str = None):
    """List all hosts in FreeIPA domain."""

@router.get("/hosts/{fqdn}", response_model=FreeIPAHost)
async def get_host(fqdn: str):
    """Get details of a specific host."""

@router.post("/hosts", response_model=FreeIPAHost)
async def create_host(host: HostCreateRequest):
    """Register a new host in FreeIPA."""

@router.delete("/hosts/{fqdn}")
async def delete_host(fqdn: str, update_dns: bool = True):
    """Remove a host from FreeIPA."""

@router.post("/hosts/{fqdn}/disable")
async def disable_host(fqdn: str):
    """Disable a host (revoke keytab)."""

@router.get("/hostgroups", response_model=List[FreeIPAHostGroup])
async def list_host_groups():
    """List all host groups."""

@router.post("/hostgroups/{group}/members")
async def add_host_to_group(group: str, hosts: List[str]):
    """Add hosts to a host group."""

# ==================== HBAC Rules ====================

@router.get("/hbac/rules", response_model=List[FreeIPAHBACRule])
async def list_hbac_rules():
    """List all HBAC rules."""

@router.get("/hbac/rules/{name}", response_model=FreeIPAHBACRule)
async def get_hbac_rule(name: str):
    """Get details of an HBAC rule."""

@router.post("/hbac/rules", response_model=FreeIPAHBACRule)
async def create_hbac_rule(rule: HBACRuleCreateRequest):
    """Create a new HBAC rule."""

@router.put("/hbac/rules/{name}", response_model=FreeIPAHBACRule)
async def update_hbac_rule(name: str, rule: HBACRuleUpdateRequest):
    """Update an HBAC rule."""

@router.delete("/hbac/rules/{name}")
async def delete_hbac_rule(name: str):
    """Delete an HBAC rule."""

@router.post("/hbac/rules/{name}/enable")
async def enable_hbac_rule(name: str):
    """Enable an HBAC rule."""

@router.post("/hbac/rules/{name}/disable")
async def disable_hbac_rule(name: str):
    """Disable an HBAC rule."""

@router.post("/hbac/test")
async def test_hbac_access(user: str, host: str, service: str):
    """Test if a user would be granted access via HBAC."""

@router.get("/hbac/services", response_model=List[FreeIPAHBACService])
async def list_hbac_services():
    """List HBAC services (PAM services)."""

# ==================== Sudo Rules ====================

@router.get("/sudo/rules", response_model=List[FreeIPASudoRule])
async def list_sudo_rules():
    """List all sudo rules."""

@router.get("/sudo/rules/{name}", response_model=FreeIPASudoRule)
async def get_sudo_rule(name: str):
    """Get details of a sudo rule."""

@router.post("/sudo/rules", response_model=FreeIPASudoRule)
async def create_sudo_rule(rule: SudoRuleCreateRequest):
    """Create a new sudo rule."""

@router.put("/sudo/rules/{name}", response_model=FreeIPASudoRule)
async def update_sudo_rule(name: str, rule: SudoRuleUpdateRequest):
    """Update a sudo rule."""

@router.delete("/sudo/rules/{name}")
async def delete_sudo_rule(name: str):
    """Delete a sudo rule."""

@router.get("/sudo/commands", response_model=List[FreeIPASudoCommand])
async def list_sudo_commands():
    """List all defined sudo commands."""

@router.post("/sudo/commands", response_model=FreeIPASudoCommand)
async def add_sudo_command(command: SudoCommandCreateRequest):
    """Define a new sudo command."""

# ==================== SSH Keys ====================

@router.get("/users/{username}/ssh-keys", response_model=List[FreeIPASSHKey])
async def get_user_ssh_keys(username: str):
    """Get SSH public keys for a user."""

@router.post("/users/{username}/ssh-keys", response_model=FreeIPASSHKey)
async def add_user_ssh_key(username: str, key: SSHKeyAddRequest):
    """Add an SSH public key to a user."""

@router.delete("/users/{username}/ssh-keys")
async def remove_user_ssh_key(username: str, fingerprint: str):
    """Remove an SSH public key from a user."""

# ==================== Services ====================

@router.get("/services", response_model=List[FreeIPAService])
async def list_services(host: str = None):
    """List Kerberos service principals."""

@router.post("/services", response_model=FreeIPAService)
async def create_service(service: ServiceCreateRequest):
    """Create a new service principal."""

@router.delete("/services/{principal}")
async def delete_service(principal: str):
    """Delete a service principal."""

# ==================== DNS (if enabled) ====================

@router.get("/dns/zones", response_model=List[str])
async def list_dns_zones():
    """List DNS zones managed by FreeIPA."""

@router.get("/dns/zones/{zone}/records", response_model=List[FreeIPADNSRecord])
async def list_dns_records(zone: str, name: str = None):
    """List DNS records in a zone."""

@router.post("/dns/zones/{zone}/records", response_model=FreeIPADNSRecord)
async def add_dns_record(zone: str, record: DNSRecordCreateRequest):
    """Add a DNS record."""

@router.delete("/dns/zones/{zone}/records")
async def delete_dns_record(zone: str, record: DNSRecordDeleteRequest):
    """Delete a DNS record."""

# ==================== Access Overview ====================

@router.get("/access/user/{username}")
async def get_user_access_overview(username: str):
    """
    Get comprehensive access overview for a user:
    - Hosts they can access (HBAC)
    - Sudo privileges per host
    - Group memberships
    - Services they can use
    """

@router.get("/access/host/{fqdn}")
async def get_host_access_overview(fqdn: str):
    """
    Get access overview for a host:
    - Users who can access it
    - HBAC rules affecting it
    - Sudo rules affecting it
    - Services running on it
    """

@router.post("/access/simulate")
async def simulate_access(request: AccessSimulationRequest):
    """
    Simulate access: "Can user X run command Y on host Z?"
    """
```

### 12.4 New Permission Codes for Resource Management

Add to `txwtf/core/codes.py`:

```python
# Host Management
"FreeIPAHostRead": "Read host information from FreeIPA"
"FreeIPAHostCreate": "ADMIN: Register new hosts in FreeIPA"
"FreeIPAHostDelete": "ADMIN: Remove hosts from FreeIPA"
"FreeIPAHostModify": "ADMIN: Modify host attributes"
"FreeIPAHostGroupRead": "Read host group information"
"FreeIPAHostGroupModify": "ADMIN: Modify host groups"

# HBAC Rules
"FreeIPAHBACRead": "Read HBAC rules"
"FreeIPAHBACCreate": "ADMIN: Create HBAC rules"
"FreeIPAHBACModify": "ADMIN: Modify HBAC rules"
"FreeIPAHBACDelete": "ADMIN: Delete HBAC rules"
"FreeIPAHBACTest": "Test HBAC access simulation"

# Sudo Rules  
"FreeIPASudoRead": "Read sudo rules"
"FreeIPASudoCreate": "ADMIN: Create sudo rules"
"FreeIPASudoModify": "ADMIN: Modify sudo rules"
"FreeIPASudoDelete": "ADMIN: Delete sudo rules"

# SSH Keys
"FreeIPASSHKeyRead": "Read user SSH keys"
"FreeIPASSHKeyReadSelf": "Read own SSH keys"
"FreeIPASSHKeyModify": "ADMIN: Modify any user's SSH keys"
"FreeIPASSHKeyModifySelf": "Manage own SSH keys"

# Services
"FreeIPAServiceRead": "Read service principals"
"FreeIPAServiceCreate": "ADMIN: Create service principals"
"FreeIPAServiceDelete": "ADMIN: Delete service principals"
"FreeIPAServiceKeytab": "ADMIN: Retrieve service keytabs"

# DNS
"FreeIPADNSRead": "Read DNS records"
"FreeIPADNSModify": "ADMIN: Modify DNS records"

# Access Overview
"FreeIPAAccessOverview": "View access overview for any user/host"
"FreeIPAAccessOverviewSelf": "View own access overview"
"FreeIPAAccessSimulate": "Run access simulations"
```

### 12.5 Extended Client API (`txwtf/client/txwtf_client.py`)

```python
class FreeIPAAPI:
    # ... existing methods ...
    
    # Host Management
    async def list_hosts(self, search: str = None) -> List[FreeIPAHost]:
        """List hosts in the FreeIPA domain."""
    
    async def get_host(self, fqdn: str) -> FreeIPAHost:
        """Get details of a specific host."""
    
    async def create_host(self, fqdn: str, **attrs) -> FreeIPAHost:
        """Register a new host."""
    
    async def delete_host(self, fqdn: str) -> ResponseSchema:
        """Remove a host."""
    
    # HBAC
    async def list_hbac_rules(self) -> List[FreeIPAHBACRule]:
        """List all HBAC rules."""
    
    async def get_hbac_rule(self, name: str) -> FreeIPAHBACRule:
        """Get an HBAC rule."""
    
    async def create_hbac_rule(self, name: str, **attrs) -> FreeIPAHBACRule:
        """Create an HBAC rule."""
    
    async def test_hbac(self, user: str, host: str, service: str) -> Dict:
        """Test HBAC access."""
    
    # Sudo
    async def list_sudo_rules(self) -> List[FreeIPASudoRule]:
        """List all sudo rules."""
    
    async def create_sudo_rule(self, name: str, **attrs) -> FreeIPASudoRule:
        """Create a sudo rule."""
    
    # SSH Keys
    async def get_ssh_keys(self, username: str) -> List[FreeIPASSHKey]:
        """Get user's SSH keys."""
    
    async def add_ssh_key(self, username: str, key: str) -> FreeIPASSHKey:
        """Add an SSH key to a user."""
    
    async def remove_ssh_key(self, username: str, fingerprint: str) -> ResponseSchema:
        """Remove an SSH key."""
    
    # Access Overview
    async def get_user_access(self, username: str) -> Dict:
        """Get comprehensive access overview for a user."""
    
    async def get_host_access(self, fqdn: str) -> Dict:
        """Get access overview for a host."""
    
    async def simulate_access(
        self, 
        user: str, 
        host: str, 
        service: str = None,
        command: str = None
    ) -> Dict:
        """Simulate access: Can user X do Y on host Z?"""
```

### 12.6 Additional Integration Test Cases

Add to `tests/integration/test_freeipa_integration.py`:

| Test | Description |
|------|-------------|
| `test_freeipa_list_hosts` | List all hosts in domain |
| `test_freeipa_create_host` | Register a new host |
| `test_freeipa_delete_host` | Remove a host |
| `test_freeipa_host_group_membership` | Add/remove hosts from groups |
| `test_freeipa_list_hbac_rules` | List all HBAC rules |
| `test_freeipa_create_hbac_rule` | Create a new HBAC rule |
| `test_freeipa_hbac_grant_ssh_access` | HBAC rule grants SSH access |
| `test_freeipa_hbac_deny_access` | HBAC rule denies access |
| `test_freeipa_hbac_test_simulation` | Test HBAC simulation API |
| `test_freeipa_hbac_user_category_all` | HBAC rule with usercat=all |
| `test_freeipa_hbac_host_category_all` | HBAC rule with hostcat=all |
| `test_freeipa_list_sudo_rules` | List all sudo rules |
| `test_freeipa_create_sudo_rule` | Create a new sudo rule |
| `test_freeipa_sudo_allow_specific_command` | Sudo rule allows specific command |
| `test_freeipa_sudo_deny_command` | Sudo rule denies command |
| `test_freeipa_sudo_run_as_user` | Sudo rule with runas user |
| `test_freeipa_get_user_ssh_keys` | Get user's SSH keys |
| `test_freeipa_add_ssh_key` | Add SSH key to user |
| `test_freeipa_remove_ssh_key` | Remove SSH key from user |
| `test_freeipa_ssh_key_login_works` | SSH key added via API works for login |
| `test_freeipa_user_access_overview` | Get comprehensive user access |
| `test_freeipa_host_access_overview` | Get comprehensive host access |
| `test_freeipa_access_simulation` | Simulate "can user X do Y on Z" |

### 12.7 Security Considerations for Resource Management

1. **Privilege Escalation Risk**: These operations grant significant control over network access. Ensure:
   - Audit logging for all HBAC/sudo changes
   - Require re-authentication for sensitive operations
   - Consider approval workflows for production

2. **Separation of Duties**: Consider separating permissions:
   - User management permissions
   - Host management permissions  
   - Access rule (HBAC/sudo) permissions

3. **Test Environment Isolation**: The FreeIPA integration test environment should be completely isolated from production.

4. **Keytab Security**: Service keytabs are extremely sensitive - treat like passwords.

5. **Audit Trail**: All resource management operations should be logged with:
   - Who made the change
   - What was changed (before/after)
   - When the change was made
   - From where (IP address)

---

## Phase 13: DNS & Domain Management

This phase extends TX.WTF to provide comprehensive DNS management via FreeIPA's integrated DNS server. Users and groups can own DNS zones, delegate subdomains to other users/groups, manage PTR records for VPS-style IP assignments, and configure NS delegation to external nameservers.

### 13.0 FreeIPA DNS Setup & Domain Configuration

Before TX.WTF can manage DNS zones, FreeIPA must have its integrated DNS server enabled and configured. This section covers:
1. Enabling FreeIPA DNS during or after installation
2. Delegating a subdomain from your organization's main nameservers to FreeIPA DNS
3. Attaching a top-level domain to FreeIPA DNS for full management

#### 13.0.1 Enabling FreeIPA DNS

FreeIPA includes an integrated BIND DNS server that can be enabled during initial installation or added later.

**Option A: Enable DNS During FreeIPA Installation**

```bash
# During initial ipa-server-install, include DNS options:
ipa-server-install \
  --setup-dns \
  --forwarder=8.8.8.8 \
  --forwarder=1.1.1.1 \
  --no-reverse \
  --realm=EXAMPLE.COM \
  --domain=example.com \
  --ds-password=<directory-manager-password> \
  --admin-password=<admin-password>

# Options explained:
# --setup-dns          : Install and configure integrated BIND DNS
# --forwarder          : DNS forwarders for external resolution (can specify multiple)
# --no-reverse         : Skip automatic reverse zone creation (manage manually later)
# --allow-zone-overlap : Allow FreeIPA to host zones that may exist elsewhere (use carefully)
```

**Option B: Enable DNS on Existing FreeIPA Server**

```bash
# If FreeIPA was installed without DNS, add it later:
ipa-dns-install \
  --forwarder=8.8.8.8 \
  --forwarder=1.1.1.1 \
  --no-reverse

# Verify DNS is running
ipactl status | grep named
# Should show: named Service: RUNNING

# Check DNS configuration
ipa dnsconfig-show
```

**DNS Server Configuration Best Practices**

```bash
# Configure global DNS settings in FreeIPA
ipa dnsconfig-mod \
  --forwarder=8.8.8.8 \
  --forwarder=1.1.1.1 \
  --forward-policy=first \
  --allow-sync-ptr=TRUE

# Forward policy options:
# --forward-policy=first : Try forwarders first, then authoritative (default)
# --forward-policy=only  : Only use forwarders (pure caching mode)
# --forward-policy=none  : No forwarding, authoritative only

# Enable automatic PTR record creation when A/AAAA records are added
# (Requires matching reverse zones to exist)
```

#### 13.0.2 Delegating a Subdomain from External Nameservers to FreeIPA

If your organization's main domain (e.g., `example.com`) is hosted on external nameservers (e.g., Cloudflare, Route53, or your own BIND servers), you can delegate a subdomain to FreeIPA DNS for management.

**Scenario**: Delegate `cloud.example.com` to FreeIPA while keeping `example.com` on external nameservers.

**Step 1: Identify FreeIPA DNS Server IPs**

```bash
# Get the IP addresses of your FreeIPA server(s)
# These will be the authoritative nameservers for the delegated subdomain

# Primary FreeIPA server
host ipa.example.com
# ipa.example.com has address 10.0.1.10

# If you have FreeIPA replicas with DNS
host ipa-replica.example.com
# ipa-replica.example.com has address 10.0.1.11
```

**Step 2: Create the Zone in FreeIPA**

```bash
# Create the subdomain zone in FreeIPA BEFORE adding delegation at parent
ipa dnszone-add cloud.example.com. \
  --name-server=ipa.example.com. \
  --admin-email=hostmaster.example.com. \
  --minimum=3600 \
  --default-ttl=3600

# If you have replicas, add them as additional nameservers
ipa dnsrecord-add cloud.example.com. @ --ns-rec=ipa-replica.example.com.

# Verify the zone was created
ipa dnszone-show cloud.example.com.
```

**Step 3: Add Delegation Records on Parent Zone (External Nameservers)**

On your external DNS provider (Cloudflare, Route53, etc.) or your organization's main nameservers, add NS records to delegate the subdomain:

```
; Add these records to example.com zone on your external nameservers

; NS records delegating cloud.example.com to FreeIPA
cloud.example.com.    IN    NS    ipa.example.com.
cloud.example.com.    IN    NS    ipa-replica.example.com.

; Glue records (required if ipa.example.com is under example.com)
; These provide the IP addresses for the nameservers
ipa.example.com.          IN    A     10.0.1.10
ipa-replica.example.com.  IN    A     10.0.1.11
```

**Cloudflare Example** (via web UI or API):
```
Type: NS    Name: cloud    Content: ipa.example.com
Type: NS    Name: cloud    Content: ipa-replica.example.com
Type: A     Name: ipa      Content: 10.0.1.10
Type: A     Name: ipa-replica  Content: 10.0.1.11
```

**AWS Route53 Example** (via CLI):
```bash
aws route53 change-resource-record-sets \
  --hosted-zone-id Z1234567890 \
  --change-batch '{
    "Changes": [
      {
        "Action": "CREATE",
        "ResourceRecordSet": {
          "Name": "cloud.example.com",
          "Type": "NS",
          "TTL": 86400,
          "ResourceRecords": [
            {"Value": "ipa.example.com"},
            {"Value": "ipa-replica.example.com"}
          ]
        }
      }
    ]
  }'
```

**Step 4: Verify Delegation**

```bash
# Test that delegation is working
# Query the parent nameservers for NS records
dig NS cloud.example.com @ns1.cloudflare.com

# Query FreeIPA directly for a record in the delegated zone
dig A test.cloud.example.com @ipa.example.com

# Test full resolution through the DNS hierarchy
dig A test.cloud.example.com

# Check propagation with external tool
# (wait for TTL expiration on cached records)
dig +trace cloud.example.com
```

**Architecture Diagram: Subdomain Delegation**

```
┌─────────────────────────────────────────────────────────────────────┐
│                        DNS Resolution Flow                           │
├─────────────────────────────────────────────────────────────────────┤
│                                                                      │
│   Client queries: app.cloud.example.com                              │
│                          │                                           │
│                          ▼                                           │
│   ┌──────────────────────────────────────┐                          │
│   │    Root DNS (.)                      │                          │
│   │    → Refers to .com TLD servers      │                          │
│   └──────────────────────────────────────┘                          │
│                          │                                           │
│                          ▼                                           │
│   ┌──────────────────────────────────────┐                          │
│   │    .com TLD Servers                  │                          │
│   │    → Refers to example.com NS        │                          │
│   └──────────────────────────────────────┘                          │
│                          │                                           │
│                          ▼                                           │
│   ┌──────────────────────────────────────┐                          │
│   │    External Nameservers              │                          │
│   │    (Cloudflare, Route53, etc.)       │                          │
│   │    example.com zone                  │                          │
│   │                                      │                          │
│   │    NS cloud.example.com →            │                          │
│   │        ipa.example.com               │                          │
│   └──────────────────────────────────────┘                          │
│                          │                                           │
│           Delegation     │                                           │
│                          ▼                                           │
│   ┌──────────────────────────────────────┐                          │
│   │    FreeIPA DNS Server                │                          │
│   │    (ipa.example.com)                 │                          │
│   │                                      │                          │
│   │    cloud.example.com zone            │                          │
│   │    ├── A app → 10.0.2.50             │◄── TX.WTF manages        │
│   │    ├── A db → 10.0.2.51              │    records here via      │
│   │    └── CNAME www → app               │    FreeIPA API           │
│   └──────────────────────────────────────┘                          │
│                                                                      │
└─────────────────────────────────────────────────────────────────────┘
```

#### 13.0.3 Attaching a Top-Level Domain to FreeIPA DNS

To have FreeIPA manage an entire domain (e.g., `txwtf.net`), you need to:
1. Register the domain with a registrar
2. Point the domain's NS records to your FreeIPA servers
3. Create the zone in FreeIPA

**Step 1: Register Domain (if not already owned)**

Register your domain with any registrar (Namecheap, GoDaddy, Cloudflare, etc.).

**Step 2: Create the Zone in FreeIPA**

```bash
# Create the primary zone for your domain
ipa dnszone-add txwtf.net. \
  --name-server=ns1.txwtf.net. \
  --admin-email=hostmaster.txwtf.net. \
  --minimum=3600 \
  --default-ttl=3600 \
  --refresh=3600 \
  --retry=600 \
  --expire=1209600

# Add essential records for the zone apex
# SOA is created automatically, add A record for apex
ipa dnsrecord-add txwtf.net. @ --a-rec=10.0.1.100

# Add MX record if hosting email
ipa dnsrecord-add txwtf.net. @ --mx-rec="10 mail.txwtf.net."

# Add A record for mail server
ipa dnsrecord-add txwtf.net. mail --a-rec=10.0.1.101

# Add nameserver A records (glue records - FreeIPA is the nameserver)
ipa dnsrecord-add txwtf.net. ns1 --a-rec=10.0.1.10
ipa dnsrecord-add txwtf.net. ns2 --a-rec=10.0.1.11

# Add NS records pointing to your FreeIPA servers
ipa dnsrecord-add txwtf.net. @ --ns-rec=ns1.txwtf.net.
ipa dnsrecord-add txwtf.net. @ --ns-rec=ns2.txwtf.net.

# Verify zone configuration
ipa dnszone-show txwtf.net.
ipa dnsrecord-find txwtf.net.
```

**Step 3: Configure Registrar to Use FreeIPA as Nameservers**

At your domain registrar, set the authoritative nameservers for your domain to point to your FreeIPA servers. You'll also need to register "glue records" (the IP addresses of your nameservers).

**Registrar Configuration Example**:
```
Domain: txwtf.net

Nameservers:
  ns1.txwtf.net → 10.0.1.10  (or public IP)
  ns2.txwtf.net → 10.0.1.11  (or public IP)

Note: Most registrars have a "Custom/Glue Records" or 
"Register Nameserver" section for adding the IPs 
when your NS records are within the same domain.
```

**Step 4: Ensure FreeIPA Servers Are Publicly Accessible**

For FreeIPA to serve authoritative DNS for a public domain, the DNS service must be accessible from the internet:

```bash
# Firewall configuration (firewalld example)
firewall-cmd --permanent --add-service=dns
firewall-cmd --reload

# Or iptables
iptables -A INPUT -p udp --dport 53 -j ACCEPT
iptables -A INPUT -p tcp --dport 53 -j ACCEPT

# Verify BIND is listening on public interface
ss -ulnp | grep :53
ss -tlnp | grep :53

# Test external resolution (from outside your network)
dig @<public-ip-of-freeipa> txwtf.net SOA
dig @<public-ip-of-freeipa> txwtf.net NS
```

**Step 5: Verify Domain Resolution**

```bash
# Wait for DNS propagation (can take up to 48 hours for new domains)

# Check that registrar has correct NS records
whois txwtf.net | grep -i "name server"

# Verify resolution through public DNS
dig NS txwtf.net
dig A txwtf.net
dig MX txwtf.net

# Trace the full resolution path
dig +trace txwtf.net

# Test with external DNS checkers
# - https://dnschecker.org
# - https://www.whatsmydns.net
```

**Architecture Diagram: Full Domain on FreeIPA**

```
┌─────────────────────────────────────────────────────────────────────┐
│               Full Domain Managed by FreeIPA DNS                     │
├─────────────────────────────────────────────────────────────────────┤
│                                                                      │
│   ┌─────────────────────┐      ┌──────────────────────────────────┐ │
│   │  Domain Registrar   │      │  TLD Registry (.net)             │ │
│   │  (Namecheap, etc.)  │ ───► │                                  │ │
│   │                     │      │  txwtf.net NS:                   │ │
│   │  NS: ns1.txwtf.net  │      │    ns1.txwtf.net (10.0.1.10)    │ │
│   │  NS: ns2.txwtf.net  │      │    ns2.txwtf.net (10.0.1.11)    │ │
│   └─────────────────────┘      └──────────────────────────────────┘ │
│                                              │                       │
│                                              ▼                       │
│   ┌──────────────────────────────────────────────────────────────┐  │
│   │                    FreeIPA DNS Cluster                        │  │
│   │                                                               │  │
│   │   ┌────────────────────┐    ┌────────────────────┐           │  │
│   │   │ ipa1.txwtf.net     │    │ ipa2.txwtf.net     │           │  │
│   │   │ (ns1.txwtf.net)    │◄──►│ (ns2.txwtf.net)    │           │  │
│   │   │ 10.0.1.10          │    │ 10.0.1.11          │           │  │
│   │   │ Primary            │    │ Replica            │           │  │
│   │   └────────────────────┘    └────────────────────┘           │  │
│   │                                                               │  │
│   │   Authoritative for:                                          │  │
│   │   ├── txwtf.net. (full domain)                               │  │
│   │   ├── cloud.example.com. (delegated subdomain)               │  │
│   │   └── 1.0.10.in-addr.arpa. (reverse DNS)                     │  │
│   │                                                               │  │
│   └──────────────────────────────────────────────────────────────┘  │
│                              │                                       │
│                              ▼                                       │
│   ┌──────────────────────────────────────────────────────────────┐  │
│   │                      TX.WTF Platform                          │  │
│   │                                                               │  │
│   │   Manages DNS via FreeIPA Python API:                         │  │
│   │   ├── Zone ownership (user/group)                            │  │
│   │   ├── Record CRUD operations                                 │  │
│   │   ├── Subdomain delegation                                   │  │
│   │   ├── PTR record management                                  │  │
│   │   └── IP address assignments                                 │  │
│   │                                                               │  │
│   └──────────────────────────────────────────────────────────────┘  │
│                                                                      │
└─────────────────────────────────────────────────────────────────────┘
```

#### 13.0.4 FreeIPA DNS Replication

For high availability, ensure DNS is replicated across FreeIPA replicas:

```bash
# When creating a replica, include DNS
ipa-replica-install \
  --setup-dns \
  --forwarder=8.8.8.8 \
  --principal=admin \
  --admin-password=<password>

# Or add DNS to an existing replica
ipa-dns-install --forwarder=8.8.8.8

# Verify DNS replication
ipa dnszone-find  # Should show same zones on both servers

# Both servers should be listed as NS for managed zones
dig NS txwtf.net @ipa1.txwtf.net
dig NS txwtf.net @ipa2.txwtf.net
```

#### 13.0.5 Security Considerations for Public DNS

```bash
# Limit zone transfers to replicas only
ipa dnszone-mod txwtf.net. \
  --allow-transfer="10.0.1.10;10.0.1.11"

# Enable DNSSEC (optional but recommended for public zones)
ipa dnszone-mod txwtf.net. --dnssec=true

# Rate limiting in BIND (edit /etc/named.conf or use ipa dnsconfig-mod)
# FreeIPA manages named.conf, but you can add custom options

# Monitor for abuse
# Watch for unusual query patterns in BIND logs
tail -f /var/log/named/queries.log
```

### 13.1 DNS Management Models

```python
from enum import Enum
from pydantic import BaseModel, Field
from typing import Optional, List
from datetime import datetime


class DNSRecordType(str, Enum):
    """Supported DNS record types."""
    A = "A"
    AAAA = "AAAA"
    CNAME = "CNAME"
    MX = "MX"
    TXT = "TXT"
    SRV = "SRV"
    NS = "NS"
    PTR = "PTR"
    CAA = "CAA"


class DNSOwnerType(str, Enum):
    """Type of entity that owns a DNS zone or delegation."""
    USER = "user"
    GROUP = "group"


class FreeIPADNSZone(BaseModel):
    """Represents a FreeIPA DNS zone."""
    zone_name: str  # e.g., "example.com."
    is_active: bool = True
    is_reverse: bool = False  # True for in-addr.arpa zones
    forwarders: Optional[List[str]] = None
    allow_transfer: Optional[List[str]] = None
    allow_query: Optional[List[str]] = None
    default_ttl: int = 3600
    soa_serial: Optional[int] = None
    soa_refresh: int = 3600
    soa_retry: int = 900
    soa_expire: int = 1209600
    soa_minimum: int = 3600


class FreeIPADNSRecord(BaseModel):
    """Represents a DNS record in FreeIPA."""
    zone_name: str
    record_name: str  # e.g., "www" or "@" for apex
    record_type: DNSRecordType
    record_data: str  # The actual record value
    ttl: Optional[int] = None  # Uses zone default if not specified
    

class FreeIPAReverseZone(BaseModel):
    """Represents a reverse DNS zone (for PTR records)."""
    zone_name: str  # e.g., "168.192.in-addr.arpa." or "8.b.d.0.1.0.0.2.ip6.arpa."
    network_prefix: str  # e.g., "192.168.0.0/16"
    is_active: bool = True


class FreeIPAPTRRecord(BaseModel):
    """Represents a PTR record for reverse DNS."""
    ip_address: str  # The IP address
    hostname: str  # The FQDN it resolves to
    ttl: Optional[int] = None


# TX.WTF-specific models for ownership and delegation

class DNSZoneOwnership(BaseModel):
    """
    TX.WTF model tracking which user or group owns a DNS zone.
    This is stored in TX.WTF database (not FreeIPA).
    """
    id: Optional[int] = None
    zone_name: str
    owner_type: DNSOwnerType
    owner_id: int  # user_id or group_id depending on owner_type
    created_at: datetime
    created_by_user_id: int
    is_primary: bool = True  # Primary owner vs. additional editors


class DNSZoneDelegation(BaseModel):
    """
    Delegation of a subdomain from one user/group to another.
    The parent zone owner grants control of a subdomain.
    """
    id: Optional[int] = None
    parent_zone_name: str  # e.g., "example.com."
    subdomain: str  # e.g., "dev" (resulting in dev.example.com.)
    delegated_zone_name: str  # Full zone name: "dev.example.com."
    
    # Who owns the parent zone (grantor)
    grantor_type: DNSOwnerType
    grantor_id: int
    
    # Who receives the delegation (grantee)
    grantee_type: DNSOwnerType
    grantee_id: int
    
    # Delegation type
    delegation_type: str = "full"  # "full" = full control, "ns" = NS records only
    
    # For NS delegation to external nameservers
    external_nameservers: Optional[List[str]] = None  # e.g., ["ns1.cloudflare.com."]
    
    created_at: datetime
    created_by_user_id: int
    expires_at: Optional[datetime] = None  # Optional expiration


class DNSGroupOwnership(BaseModel):
    """
    Model for shared group ownership of a DNS zone.
    Multiple users in a group can manage the zone based on permissions.
    """
    id: Optional[int] = None
    zone_name: str
    group_id: int
    permission_level: str = "full"  # "full", "read", "records_only"
    created_at: datetime


class IPAddressAssignment(BaseModel):
    """
    Assignment of an IP address to a user for VPS/hosting scenarios.
    Enables automatic PTR record management.
    """
    id: Optional[int] = None
    ip_address: str  # IPv4 or IPv6 address
    ip_version: int = 4  # 4 or 6
    assigned_to_user_id: int
    assigned_to_group_id: Optional[int] = None  # Optional group assignment
    reverse_zone_name: str  # The in-addr.arpa zone
    default_ptr_hostname: Optional[str] = None  # Default reverse DNS
    created_at: datetime
    expires_at: Optional[datetime] = None
    notes: Optional[str] = None


class UserDNSSummary(BaseModel):
    """Summary of a user's DNS resources."""
    owned_zones: List[str]
    delegated_zones: List[str]  # Zones delegated TO this user
    delegations_granted: List[str]  # Zones delegated FROM this user
    assigned_ips: List[str]
    group_zones: List[str]  # Zones owned by groups user belongs to
```

### 13.2 DNS Database Models (SQLModel)

```python
from sqlmodel import SQLModel, Field, Relationship
from typing import Optional, List
from datetime import datetime
from enum import Enum


class DNSOwnerTypeDB(str, Enum):
    USER = "user"
    GROUP = "group"


class DNSZoneOwnershipDB(SQLModel, table=True):
    """Database table for DNS zone ownership."""
    __tablename__ = "dns_zone_ownership"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    zone_name: str = Field(index=True)
    owner_type: DNSOwnerTypeDB
    owner_id: int = Field(index=True)
    created_at: datetime = Field(default_factory=datetime.utcnow)
    created_by_user_id: int
    is_primary: bool = True
    
    # Composite index for owner lookups
    __table_args__ = (
        Index("ix_dns_zone_owner", "owner_type", "owner_id"),
    )


class DNSZoneDelegationDB(SQLModel, table=True):
    """Database table for subdomain delegations."""
    __tablename__ = "dns_zone_delegation"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    parent_zone_name: str = Field(index=True)
    subdomain: str
    delegated_zone_name: str = Field(index=True)
    
    grantor_type: DNSOwnerTypeDB
    grantor_id: int
    grantee_type: DNSOwnerTypeDB
    grantee_id: int = Field(index=True)
    
    delegation_type: str = "full"
    external_nameservers: Optional[str] = None  # JSON array as string
    
    created_at: datetime = Field(default_factory=datetime.utcnow)
    created_by_user_id: int
    expires_at: Optional[datetime] = None
    is_active: bool = True


class IPAddressAssignmentDB(SQLModel, table=True):
    """Database table for IP address assignments."""
    __tablename__ = "ip_address_assignment"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    ip_address: str = Field(index=True, unique=True)
    ip_version: int = 4
    assigned_to_user_id: int = Field(index=True)
    assigned_to_group_id: Optional[int] = None
    reverse_zone_name: str
    default_ptr_hostname: Optional[str] = None
    created_at: datetime = Field(default_factory=datetime.utcnow)
    expires_at: Optional[datetime] = None
    notes: Optional[str] = None
```

### 13.3 Extended FreeIPAClient DNS Methods

```python
class FreeIPAClient:
    # ... existing methods ...
    
    # ==================== DNS Zone Management ====================
    
    async def get_dns_zones(self) -> List[FreeIPADNSZone]:
        """Get all DNS zones managed by FreeIPA."""
        
    async def get_dns_zone(self, zone_name: str) -> FreeIPADNSZone:
        """Get details of a specific DNS zone."""
        
    async def create_dns_zone(
        self,
        zone_name: str,
        skip_nameserver_check: bool = False,
        skip_overlap_check: bool = False,
        default_ttl: int = 3600,
        **kwargs
    ) -> FreeIPADNSZone:
        """Create a new DNS zone in FreeIPA."""
        
    async def delete_dns_zone(self, zone_name: str) -> bool:
        """Delete a DNS zone from FreeIPA."""
        
    async def modify_dns_zone(
        self,
        zone_name: str,
        **kwargs
    ) -> FreeIPADNSZone:
        """Modify DNS zone settings."""
    
    # ==================== DNS Record Management ====================
    
    async def get_dns_records(
        self,
        zone_name: str,
        record_name: Optional[str] = None
    ) -> List[FreeIPADNSRecord]:
        """Get DNS records for a zone, optionally filtered by record name."""
        
    async def add_dns_record(
        self,
        zone_name: str,
        record_name: str,
        record_type: DNSRecordType,
        record_data: str,
        ttl: Optional[int] = None
    ) -> FreeIPADNSRecord:
        """Add a DNS record to a zone."""
        
    async def modify_dns_record(
        self,
        zone_name: str,
        record_name: str,
        record_type: DNSRecordType,
        old_data: str,
        new_data: str
    ) -> FreeIPADNSRecord:
        """Modify an existing DNS record."""
        
    async def delete_dns_record(
        self,
        zone_name: str,
        record_name: str,
        record_type: DNSRecordType,
        record_data: str
    ) -> bool:
        """Delete a specific DNS record."""
    
    # ==================== Reverse DNS / PTR Records ====================
    
    async def get_reverse_zones(self) -> List[FreeIPAReverseZone]:
        """Get all reverse DNS zones (in-addr.arpa and ip6.arpa)."""
        
    async def create_reverse_zone(
        self,
        network_prefix: str,  # e.g., "192.168.1.0/24"
    ) -> FreeIPAReverseZone:
        """Create a reverse DNS zone for a network."""
        
    async def get_ptr_record(
        self,
        ip_address: str
    ) -> Optional[FreeIPAPTRRecord]:
        """Get the PTR record for an IP address."""
        
    async def set_ptr_record(
        self,
        ip_address: str,
        hostname: str,
        ttl: Optional[int] = None
    ) -> FreeIPAPTRRecord:
        """Set or update the PTR record for an IP address."""
        
    async def delete_ptr_record(
        self,
        ip_address: str
    ) -> bool:
        """Delete the PTR record for an IP address."""
    
    # ==================== NS Delegation ====================
    
    async def add_ns_delegation(
        self,
        parent_zone: str,
        subdomain: str,
        nameservers: List[str]
    ) -> bool:
        """
        Add NS records to delegate a subdomain to external nameservers.
        E.g., delegate "api.example.com" to cloudflare.
        """
        
    async def get_ns_delegations(
        self,
        zone_name: str
    ) -> List[dict]:
        """Get all NS delegations for a zone."""
        
    async def remove_ns_delegation(
        self,
        parent_zone: str,
        subdomain: str
    ) -> bool:
        """Remove NS delegation for a subdomain."""
```

### 13.4 DNS Management API Endpoints

```python
from fastapi import APIRouter, Depends, HTTPException, Query
from typing import List, Optional

dns_router = APIRouter(prefix="/dns", tags=["DNS"])


# ==================== Zone Management ====================

@dns_router.get("/zones")
async def list_dns_zones(
    owned_only: bool = Query(False, description="Only show zones owned by current user/groups"),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[DNSZoneWithOwnership]:
    """List DNS zones visible to the current user."""
    ensure_permission(user, "FREEIPA_DNS_VIEW")
    # ...


@dns_router.get("/zones/{zone_name}")
async def get_dns_zone(
    zone_name: str,
    user: User = Depends(get_current_user),
) -> DNSZoneDetail:
    """Get details of a DNS zone including records and ownership."""
    ensure_permission(user, "FREEIPA_DNS_VIEW")
    # Verify user has access to this zone
    # ...


@dns_router.post("/zones")
async def create_dns_zone(
    request: CreateDNSZoneRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> DNSZoneWithOwnership:
    """Create a new DNS zone with the current user as owner."""
    ensure_permission(user, "FREEIPA_DNS_CREATE")
    # ...


@dns_router.delete("/zones/{zone_name}")
async def delete_dns_zone(
    zone_name: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> OperationResult:
    """Delete a DNS zone. Must be primary owner or admin."""
    ensure_permission(user, "FREEIPA_DNS_DELETE")
    # Verify ownership
    # ...


# ==================== Zone Ownership ====================

@dns_router.get("/zones/{zone_name}/owners")
async def get_zone_owners(
    zone_name: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[DNSZoneOwnership]:
    """Get all owners (users and groups) for a DNS zone."""
    ensure_permission(user, "FREEIPA_DNS_VIEW")
    # ...


@dns_router.post("/zones/{zone_name}/owners")
async def add_zone_owner(
    zone_name: str,
    request: AddOwnerRequest,  # owner_type, owner_id
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> DNSZoneOwnership:
    """Add a user or group as an owner of the zone."""
    ensure_permission(user, "FREEIPA_DNS_OWNERSHIP_MANAGE")
    # Verify current user is primary owner
    # ...


@dns_router.delete("/zones/{zone_name}/owners/{owner_type}/{owner_id}")
async def remove_zone_owner(
    zone_name: str,
    owner_type: DNSOwnerType,
    owner_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> OperationResult:
    """Remove an owner from a zone. Cannot remove primary owner."""
    ensure_permission(user, "FREEIPA_DNS_OWNERSHIP_MANAGE")
    # ...


@dns_router.post("/zones/{zone_name}/transfer-ownership")
async def transfer_zone_ownership(
    zone_name: str,
    request: TransferOwnershipRequest,  # new_owner_type, new_owner_id
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> OperationResult:
    """Transfer primary ownership of a zone to another user/group."""
    ensure_permission(user, "FREEIPA_DNS_OWNERSHIP_MANAGE")
    # Must be current primary owner
    # ...


# ==================== DNS Records ====================

@dns_router.get("/zones/{zone_name}/records")
async def list_dns_records(
    zone_name: str,
    record_type: Optional[DNSRecordType] = None,
    user: User = Depends(get_current_user),
) -> List[FreeIPADNSRecord]:
    """List all DNS records in a zone."""
    ensure_permission(user, "FREEIPA_DNS_VIEW")
    # Verify zone access
    # ...


@dns_router.post("/zones/{zone_name}/records")
async def add_dns_record(
    zone_name: str,
    request: AddDNSRecordRequest,
    user: User = Depends(get_current_user),
) -> FreeIPADNSRecord:
    """Add a DNS record to a zone."""
    ensure_permission(user, "FREEIPA_DNS_RECORDS_MANAGE")
    # Verify zone ownership/access
    # ...


@dns_router.put("/zones/{zone_name}/records/{record_name}/{record_type}")
async def update_dns_record(
    zone_name: str,
    record_name: str,
    record_type: DNSRecordType,
    request: UpdateDNSRecordRequest,
    user: User = Depends(get_current_user),
) -> FreeIPADNSRecord:
    """Update a DNS record."""
    ensure_permission(user, "FREEIPA_DNS_RECORDS_MANAGE")
    # ...


@dns_router.delete("/zones/{zone_name}/records/{record_name}/{record_type}")
async def delete_dns_record(
    zone_name: str,
    record_name: str,
    record_type: DNSRecordType,
    record_data: str = Query(...),
    user: User = Depends(get_current_user),
) -> OperationResult:
    """Delete a DNS record."""
    ensure_permission(user, "FREEIPA_DNS_RECORDS_MANAGE")
    # ...


# ==================== Subdomain Delegation ====================

@dns_router.get("/zones/{zone_name}/delegations")
async def list_zone_delegations(
    zone_name: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[DNSZoneDelegation]:
    """List all subdomain delegations from this zone."""
    ensure_permission(user, "FREEIPA_DNS_VIEW")
    # ...


@dns_router.post("/zones/{zone_name}/delegations")
async def create_subdomain_delegation(
    zone_name: str,
    request: CreateDelegationRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> DNSZoneDelegation:
    """
    Delegate a subdomain to another user or group.
    
    Request body:
    - subdomain: str (e.g., "dev" for dev.example.com)
    - grantee_type: "user" | "group"
    - grantee_id: int
    - delegation_type: "full" | "ns"
    - external_nameservers: Optional[List[str]] (for NS delegation)
    - expires_at: Optional[datetime]
    """
    ensure_permission(user, "FREEIPA_DNS_DELEGATE")
    # Verify user owns the parent zone
    # Create the subdomain zone in FreeIPA
    # Record delegation in TX.WTF database
    # ...


@dns_router.delete("/zones/{zone_name}/delegations/{subdomain}")
async def revoke_subdomain_delegation(
    zone_name: str,
    subdomain: str,
    delete_zone: bool = Query(False, description="Also delete the delegated zone"),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> OperationResult:
    """Revoke a subdomain delegation."""
    ensure_permission(user, "FREEIPA_DNS_DELEGATE")
    # ...


@dns_router.get("/delegations/received")
async def list_received_delegations(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[DNSZoneDelegation]:
    """List all subdomain delegations received by current user or their groups."""
    # ...


# ==================== External NS Delegation ====================

@dns_router.post("/zones/{zone_name}/ns-delegation")
async def add_external_ns_delegation(
    zone_name: str,
    request: NSdelegationRequest,
    user: User = Depends(get_current_user),
) -> OperationResult:
    """
    Add NS records to delegate a subdomain to external nameservers.
    
    Request body:
    - subdomain: str (e.g., "api")
    - nameservers: List[str] (e.g., ["ns1.cloudflare.com.", "ns2.cloudflare.com."])
    """
    ensure_permission(user, "FREEIPA_DNS_DELEGATE")
    # Verify zone ownership
    # Add NS records to FreeIPA
    # ...


@dns_router.delete("/zones/{zone_name}/ns-delegation/{subdomain}")
async def remove_external_ns_delegation(
    zone_name: str,
    subdomain: str,
    user: User = Depends(get_current_user),
) -> OperationResult:
    """Remove NS delegation for a subdomain."""
    ensure_permission(user, "FREEIPA_DNS_DELEGATE")
    # ...


# ==================== Reverse DNS / PTR Records ====================

@dns_router.get("/reverse-zones")
async def list_reverse_zones(
    user: User = Depends(get_current_user),
) -> List[FreeIPAReverseZone]:
    """List all reverse DNS zones."""
    ensure_permission(user, "FREEIPA_DNS_VIEW")
    # ...


@dns_router.get("/ptr/{ip_address}")
async def get_ptr_record(
    ip_address: str,
    user: User = Depends(get_current_user),
) -> Optional[FreeIPAPTRRecord]:
    """Get the PTR record for an IP address."""
    ensure_permission(user, "FREEIPA_DNS_VIEW")
    # ...


@dns_router.put("/ptr/{ip_address}")
async def set_ptr_record(
    ip_address: str,
    request: SetPTRRequest,  # hostname, ttl
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> FreeIPAPTRRecord:
    """Set the PTR record for an IP address assigned to the user."""
    ensure_permission(user, "FREEIPA_DNS_PTR_MANAGE")
    # Verify user owns this IP assignment
    # ...


@dns_router.delete("/ptr/{ip_address}")
async def delete_ptr_record(
    ip_address: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> OperationResult:
    """Delete the PTR record for an IP address."""
    ensure_permission(user, "FREEIPA_DNS_PTR_MANAGE")
    # ...


# ==================== IP Address Assignments (VPS) ====================

@dns_router.get("/ip-assignments")
async def list_ip_assignments(
    user_id: Optional[int] = None,
    group_id: Optional[int] = None,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[IPAddressAssignment]:
    """List IP address assignments. Admins can filter by user/group."""
    ensure_permission(user, "FREEIPA_IP_VIEW")
    # ...


@dns_router.get("/ip-assignments/my")
async def list_my_ip_assignments(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[IPAddressAssignment]:
    """List IP addresses assigned to the current user."""
    # ...


@dns_router.post("/ip-assignments")
async def create_ip_assignment(
    request: CreateIPAssignmentRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> IPAddressAssignment:
    """Assign an IP address to a user (admin only)."""
    ensure_permission(user, "FREEIPA_IP_ASSIGN")
    # ...


@dns_router.delete("/ip-assignments/{ip_address}")
async def delete_ip_assignment(
    ip_address: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> OperationResult:
    """Remove an IP address assignment (admin only)."""
    ensure_permission(user, "FREEIPA_IP_ASSIGN")
    # ...


# ==================== User DNS Summary ====================

@dns_router.get("/summary")
async def get_my_dns_summary(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> UserDNSSummary:
    """Get a summary of all DNS resources for the current user."""
    # ...


@dns_router.get("/summary/{user_id}")
async def get_user_dns_summary(
    user_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> UserDNSSummary:
    """Get DNS summary for a specific user (admin only)."""
    ensure_permission(user, "FREEIPA_DNS_ADMIN")
    # ...
```

### 13.5 DNS Permission Codes

Add to `txwtf/core/codes.py`:

```python
# DNS Management Permission Codes (range: 950-999)

FREEIPA_DNS_VIEW = 950           # View DNS zones and records
FREEIPA_DNS_CREATE = 951         # Create new DNS zones
FREEIPA_DNS_DELETE = 952         # Delete DNS zones
FREEIPA_DNS_RECORDS_MANAGE = 953 # Add/modify/delete DNS records
FREEIPA_DNS_DELEGATE = 954       # Delegate subdomains to other users/groups
FREEIPA_DNS_OWNERSHIP_MANAGE = 955  # Manage zone ownership (add/remove owners)
FREEIPA_DNS_PTR_MANAGE = 956     # Manage PTR records for assigned IPs
FREEIPA_DNS_ADMIN = 957          # Full DNS admin (view any zone, override ownership)
FREEIPA_IP_VIEW = 958            # View IP assignments
FREEIPA_IP_ASSIGN = 959          # Assign/unassign IP addresses to users
FREEIPA_DNS_TRANSFER = 960       # Transfer zone ownership

# Permission descriptions
PERMISSION_INFO.update({
    950: ("FREEIPA_DNS_VIEW", "Can view DNS zones and records"),
    951: ("FREEIPA_DNS_CREATE", "Can create new DNS zones"),
    952: ("FREEIPA_DNS_DELETE", "Can delete DNS zones"),
    953: ("FREEIPA_DNS_RECORDS_MANAGE", "Can add, modify, and delete DNS records"),
    954: ("FREEIPA_DNS_DELEGATE", "Can delegate subdomains to other users/groups"),
    955: ("FREEIPA_DNS_OWNERSHIP_MANAGE", "Can manage zone ownership"),
    956: ("FREEIPA_DNS_PTR_MANAGE", "Can manage PTR records for assigned IP addresses"),
    957: ("FREEIPA_DNS_ADMIN", "Full DNS administrator access"),
    958: ("FREEIPA_IP_VIEW", "Can view IP address assignments"),
    959: ("FREEIPA_IP_ASSIGN", "Can assign IP addresses to users"),
    960: ("FREEIPA_DNS_TRANSFER", "Can transfer zone ownership"),
})
```

### 13.6 Group-Based DNS Ownership

#### Shared Ownership Model

```python
class GroupDNSPermissionLevel(str, Enum):
    """Permission levels for group members on group-owned zones."""
    FULL = "full"           # Can do everything including delete zone
    MANAGE = "manage"       # Can manage records and delegations
    RECORDS_ONLY = "records_only"  # Can only add/modify/delete records
    READ = "read"           # Read-only access


class GroupDNSSettings(BaseModel):
    """Settings for how a group manages DNS zones."""
    group_id: int
    default_member_permission: GroupDNSPermissionLevel = GroupDNSPermissionLevel.RECORDS_ONLY
    allow_member_subdomain_creation: bool = False
    require_approval_for_delegation: bool = True
    max_zones_per_member: Optional[int] = None


async def check_group_dns_access(
    user: User,
    zone_name: str,
    required_level: GroupDNSPermissionLevel,
    session: AsyncSession
) -> bool:
    """
    Check if a user has the required access level to a group-owned zone.
    
    1. Find the zone ownership record
    2. If owned by a group, check if user is a member
    3. Check user's effective permission level in that group
    4. Compare against required level
    """
    # ...
```

#### Group DNS API Endpoints

```python
@dns_router.get("/groups/{group_id}/zones")
async def list_group_zones(
    group_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[DNSZoneWithOwnership]:
    """List all DNS zones owned by a group."""
    # Verify user is member of group
    # ...


@dns_router.post("/groups/{group_id}/zones")
async def create_group_zone(
    group_id: int,
    request: CreateDNSZoneRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> DNSZoneWithOwnership:
    """Create a DNS zone owned by a group."""
    # Verify user has permission in group
    # ...


@dns_router.get("/groups/{group_id}/dns-settings")
async def get_group_dns_settings(
    group_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> GroupDNSSettings:
    """Get DNS settings for a group."""
    # ...


@dns_router.put("/groups/{group_id}/dns-settings")
async def update_group_dns_settings(
    group_id: int,
    request: GroupDNSSettings,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> GroupDNSSettings:
    """Update DNS settings for a group (group admin only)."""
    # ...
```

### 13.7 Delegation Chain Validation

```python
async def validate_delegation_chain(
    zone_name: str,
    session: AsyncSession
) -> DelegationChainInfo:
    """
    Trace the delegation chain for a zone back to the root owner.
    Useful for understanding the ownership hierarchy.
    
    Returns:
    - chain: List of delegations from root to this zone
    - root_owner: The ultimate owner of the root zone
    - depth: Number of delegation levels
    - is_valid: Whether all delegations in chain are active
    """
    # ...


async def can_delegate_subdomain(
    user: User,
    parent_zone: str,
    subdomain: str,
    session: AsyncSession
) -> tuple[bool, Optional[str]]:
    """
    Check if a user can delegate a subdomain.
    
    Returns (can_delegate, reason_if_not)
    
    Rules:
    1. User must own the parent zone (directly or via group)
    2. Subdomain must not already exist as a zone
    3. If group-owned, check group settings for delegation approval
    4. Check maximum delegation depth (configurable, default 5)
    """
    # ...


async def get_effective_zone_owner(
    zone_name: str,
    session: AsyncSession
) -> tuple[DNSOwnerType, int, Optional[int]]:
    """
    Get the effective owner of a zone.
    
    Returns (owner_type, owner_id, via_group_id)
    - If user owns directly: ("user", user_id, None)
    - If user owns via group: ("user", user_id, group_id)
    - If group owns: ("group", group_id, None)
    """
    # ...
```

### 13.8 VPS Integration Example

For hosting/VPS scenarios where users need control over their IP's reverse DNS:

```python
# Example workflow for VPS provider:

# 1. Admin creates reverse zone for their IP block
await freeipa_client.create_reverse_zone("192.168.0.0/16")

# 2. Admin assigns IP to user's VPS
await create_ip_assignment(
    ip_address="192.168.1.100",
    assigned_to_user_id=user.id,
    reverse_zone_name="168.192.in-addr.arpa.",
    default_ptr_hostname="vps-100.users.example.com."
)

# 3. User can now set their own PTR record via API
await set_ptr_record(
    ip_address="192.168.1.100",
    hostname="mail.mycustomdomain.com.",
    user=current_user  # Verified against IP assignment
)

# 4. User gets a delegated subdomain for their services
await create_subdomain_delegation(
    zone_name="users.example.com.",
    subdomain="johndoe",  # Creates johndoe.users.example.com.
    grantee_type="user",
    grantee_id=user.id,
    delegation_type="full"
)

# 5. User can now create records under their subdomain
await add_dns_record(
    zone_name="johndoe.users.example.com.",
    record_name="www",
    record_type="A",
    record_data="192.168.1.100"
)
```

### 13.9 DNS Unit Tests

```python
# tests/test_freeipa_dns.py

import pytest
from unittest.mock import AsyncMock, MagicMock
from txwtf.core.freeipa import (
    FreeIPAClient, DNSRecordType, FreeIPADNSZone, FreeIPADNSRecord
)


class TestDNSZoneManagement:
    """Tests for DNS zone operations."""
    
    @pytest.fixture
    def mock_freeipa_dns(self):
        client = MagicMock(spec=FreeIPAClient)
        client.get_dns_zones = AsyncMock(return_value=[
            FreeIPADNSZone(zone_name="example.com.", is_active=True),
            FreeIPADNSZone(zone_name="test.com.", is_active=True),
        ])
        return client
    
    async def test_list_dns_zones(self, mock_freeipa_dns):
        zones = await mock_freeipa_dns.get_dns_zones()
        assert len(zones) == 2
        assert zones[0].zone_name == "example.com."
    
    async def test_create_dns_zone(self, mock_freeipa_dns):
        mock_freeipa_dns.create_dns_zone = AsyncMock(
            return_value=FreeIPADNSZone(zone_name="new.com.", is_active=True)
        )
        zone = await mock_freeipa_dns.create_dns_zone("new.com.")
        assert zone.zone_name == "new.com."
        mock_freeipa_dns.create_dns_zone.assert_called_once_with("new.com.")


class TestDNSRecordManagement:
    """Tests for DNS record operations."""
    
    async def test_add_a_record(self, mock_freeipa_dns):
        mock_freeipa_dns.add_dns_record = AsyncMock(
            return_value=FreeIPADNSRecord(
                zone_name="example.com.",
                record_name="www",
                record_type=DNSRecordType.A,
                record_data="192.168.1.1"
            )
        )
        record = await mock_freeipa_dns.add_dns_record(
            zone_name="example.com.",
            record_name="www",
            record_type=DNSRecordType.A,
            record_data="192.168.1.1"
        )
        assert record.record_type == DNSRecordType.A
    
    async def test_add_mx_record(self, mock_freeipa_dns):
        mock_freeipa_dns.add_dns_record = AsyncMock(
            return_value=FreeIPADNSRecord(
                zone_name="example.com.",
                record_name="@",
                record_type=DNSRecordType.MX,
                record_data="10 mail.example.com."
            )
        )
        record = await mock_freeipa_dns.add_dns_record(
            zone_name="example.com.",
            record_name="@",
            record_type=DNSRecordType.MX,
            record_data="10 mail.example.com."
        )
        assert record.record_type == DNSRecordType.MX


class TestSubdomainDelegation:
    """Tests for subdomain delegation."""
    
    async def test_delegate_subdomain_to_user(self, test_session):
        # Setup: Create parent zone owned by admin
        # Delegate subdomain to user
        # Verify delegation record created
        # Verify user can now create records in subdomain
        pass
    
    async def test_delegate_subdomain_to_group(self, test_session):
        # Setup: Create parent zone owned by user
        # Delegate subdomain to group
        # Verify all group members can access
        pass
    
    async def test_delegation_chain_depth_limit(self, test_session):
        # Verify cannot exceed max delegation depth
        pass
    
    async def test_revoke_delegation(self, test_session):
        # Revoke delegation
        # Verify grantee loses access
        pass


class TestPTRRecords:
    """Tests for reverse DNS / PTR records."""
    
    async def test_set_ptr_for_assigned_ip(self, test_session):
        # User can set PTR for their assigned IP
        pass
    
    async def test_cannot_set_ptr_for_unassigned_ip(self, test_session):
        # User cannot set PTR for IP not assigned to them
        pass


class TestGroupDNSOwnership:
    """Tests for group-based DNS ownership."""
    
    async def test_group_member_can_manage_records(self, test_session):
        # Group member with RECORDS_ONLY can add records
        pass
    
    async def test_group_member_cannot_delete_zone(self, test_session):
        # Group member without FULL access cannot delete zone
        pass
    
    async def test_group_admin_can_change_settings(self, test_session):
        # Group admin can modify group DNS settings
        pass
```

### 13.10 DNS Integration Tests

```python
# tests/integration/test_freeipa_dns_integration.py

import pytest


@pytest.mark.integration
class TestDNSIntegration:
    """Integration tests for DNS management with real FreeIPA."""
    
    async def test_full_dns_lifecycle(self, freeipa_client, test_user):
        """
        Full lifecycle: create zone -> add records -> delegate subdomain -> cleanup
        """
        zone_name = f"test-{test_user.username}.example.com."
        
        # Create zone
        zone = await freeipa_client.create_dns_zone(zone_name)
        assert zone.zone_name == zone_name
        
        # Add records
        await freeipa_client.add_dns_record(
            zone_name, "www", DNSRecordType.A, "10.0.0.1"
        )
        await freeipa_client.add_dns_record(
            zone_name, "@", DNSRecordType.MX, "10 mail.example.com."
        )
        
        # Verify records
        records = await freeipa_client.get_dns_records(zone_name)
        assert any(r.record_type == DNSRecordType.A for r in records)
        
        # Cleanup
        await freeipa_client.delete_dns_zone(zone_name)
    
    async def test_ns_delegation_to_external(self, freeipa_client):
        """Test delegating subdomain to external nameservers."""
        await freeipa_client.add_ns_delegation(
            parent_zone="example.com.",
            subdomain="external",
            nameservers=["ns1.cloudflare.com.", "ns2.cloudflare.com."]
        )
        
        # Verify NS records exist
        records = await freeipa_client.get_dns_records(
            "example.com.", "external"
        )
        ns_records = [r for r in records if r.record_type == DNSRecordType.NS]
        assert len(ns_records) == 2
    
    async def test_ptr_record_management(self, freeipa_client):
        """Test PTR record create/update/delete."""
        ip = "192.168.1.100"
        hostname = "test-server.example.com."
        
        # Set PTR
        ptr = await freeipa_client.set_ptr_record(ip, hostname)
        assert ptr.hostname == hostname
        
        # Verify
        ptr = await freeipa_client.get_ptr_record(ip)
        assert ptr.hostname == hostname
        
        # Update
        new_hostname = "new-server.example.com."
        ptr = await freeipa_client.set_ptr_record(ip, new_hostname)
        assert ptr.hostname == new_hostname
        
        # Delete
        await freeipa_client.delete_ptr_record(ip)
        ptr = await freeipa_client.get_ptr_record(ip)
        assert ptr is None
```

### 13.11 Security Considerations for DNS

1. **Zone Ownership Verification**: Always verify ownership before allowing modifications:
   ```python
   async def verify_zone_access(user: User, zone_name: str, action: str) -> bool:
       # Check direct ownership
       # Check group membership if group-owned
       # Check delegation chain for delegated zones
       # Log access attempt
   ```

2. **Delegation Abuse Prevention**:
   - Maximum delegation depth (default: 5 levels)
   - Rate limiting on zone creation
   - Approval workflow for delegations (optional per group)
   - Cannot delegate to non-existent users/groups

3. **PTR Record Restrictions**:
   - Users can only set PTR for IPs assigned to them
   - Hostname validation (must be valid FQDN)
   - Rate limiting on PTR changes

4. **Dangerous Record Protection**:
   - CAA records require elevated permissions
   - NS records at zone apex require admin
   - Wildcard records may require approval

5. **Audit Logging**:
   ```python
   # All DNS operations logged with:
   - User ID
   - Action (create/modify/delete)
   - Zone name
   - Record details
   - Timestamp
   - Source IP
   ```

---

# Part III: VPS & Virtualization

## Phase 14: LXD/Incus Core Integration

This phase establishes the core integration with LXD/Incus for container and virtual machine management. LXD/Incus provides a unified API for managing both containers and VMs with features like live migration, snapshots, and clustering.

### 14.1 LXD/Incus Client Module

```python
# txwtf/core/lxd.py

from enum import Enum
from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any
from datetime import datetime


class InstanceType(str, Enum):
    """Type of LXD/Incus instance."""
    CONTAINER = "container"
    VIRTUAL_MACHINE = "virtual-machine"


class InstanceStatus(str, Enum):
    """Status of an instance."""
    RUNNING = "Running"
    STOPPED = "Stopped"
    FROZEN = "Frozen"
    ERROR = "Error"
    STARTING = "Starting"
    STOPPING = "Stopping"


class LXDConfig(BaseModel):
    """Configuration for LXD/Incus connection."""
    endpoint: str = "https://localhost:8443"  # LXD API endpoint
    cert_path: str = "/etc/txwtf/lxd-client.crt"
    key_path: str = "/etc/txwtf/lxd-client.key"
    ca_cert_path: Optional[str] = None
    verify_ssl: bool = True
    project: str = "default"  # LXD project to use
    cluster_enabled: bool = False
    timeout: int = 30


class LXDInstance(BaseModel):
    """Represents an LXD/Incus instance (container or VM)."""
    name: str
    instance_type: InstanceType
    status: InstanceStatus
    status_code: int
    architecture: str
    created_at: datetime
    last_used_at: Optional[datetime] = None
    location: Optional[str] = None  # Cluster node
    profiles: List[str] = []
    config: Dict[str, str] = {}
    devices: Dict[str, Dict[str, str]] = {}
    ephemeral: bool = False
    stateful: bool = False
    description: str = ""
    
    # TX.WTF extensions
    owner_user_id: Optional[int] = None
    owner_group_id: Optional[int] = None
    billing_profile_id: Optional[int] = None


class LXDInstanceState(BaseModel):
    """Runtime state of an instance."""
    status: InstanceStatus
    pid: Optional[int] = None
    cpu_usage: int = 0  # Nanoseconds
    memory_usage: int = 0  # Bytes
    memory_peak: int = 0
    disk_usage: Dict[str, int] = {}  # Device -> bytes
    network: Dict[str, Dict[str, Any]] = {}  # Interface -> stats
    processes: int = 0


class LXDProfile(BaseModel):
    """LXD/Incus profile definition."""
    name: str
    description: str = ""
    config: Dict[str, str] = {}
    devices: Dict[str, Dict[str, str]] = {}
    
    # Resource specifications (extracted from config)
    cpu_cores: Optional[int] = None  # limits.cpu
    memory_mb: Optional[int] = None  # limits.memory
    disk_gb: Optional[int] = None  # root disk size


class LXDImage(BaseModel):
    """LXD/Incus image."""
    fingerprint: str
    aliases: List[str] = []
    architecture: str
    description: str = ""
    size: int = 0  # Bytes
    created_at: datetime
    uploaded_at: datetime
    public: bool = False
    auto_update: bool = False
    os: Optional[str] = None
    release: Optional[str] = None
    variant: Optional[str] = None
    image_type: str = "container"  # container or virtual-machine


class LXDStoragePool(BaseModel):
    """LXD/Incus storage pool."""
    name: str
    driver: str  # btrfs, zfs, lvm, dir, ceph, etc.
    description: str = ""
    status: str = "Created"
    used_by: List[str] = []
    config: Dict[str, str] = {}
    
    # Capacity info
    space_used: int = 0
    space_total: int = 0


class LXDNetwork(BaseModel):
    """LXD/Incus network."""
    name: str
    network_type: str  # bridge, ovn, macvlan, etc.
    description: str = ""
    managed: bool = True
    status: str = "Created"
    config: Dict[str, str] = {}
    used_by: List[str] = []
    
    # Extracted config
    ipv4_address: Optional[str] = None
    ipv4_nat: bool = False
    ipv6_address: Optional[str] = None
    ipv6_nat: bool = False


class LXDClient:
    """
    Async client for LXD/Incus API operations.
    Wraps pylxd or direct REST API calls.
    """
    
    def __init__(self, config: LXDConfig):
        self.config = config
        self._client = None
    
    async def connect(self) -> bool:
        """Establish connection to LXD/Incus server."""
        # ...
    
    async def disconnect(self):
        """Close connection."""
        # ...
    
    # ==================== Instance Management ====================
    
    async def list_instances(
        self,
        instance_type: Optional[InstanceType] = None,
        status: Optional[InstanceStatus] = None
    ) -> List[LXDInstance]:
        """List all instances, optionally filtered."""
        # ...
    
    async def get_instance(self, name: str) -> LXDInstance:
        """Get instance details."""
        # ...
    
    async def create_instance(
        self,
        name: str,
        image: str,  # Image alias or fingerprint
        instance_type: InstanceType = InstanceType.CONTAINER,
        profiles: List[str] = ["default"],
        config: Dict[str, str] = {},
        devices: Dict[str, Dict[str, str]] = {},
        ephemeral: bool = False,
        wait: bool = True
    ) -> LXDInstance:
        """Create a new instance."""
        # ...
    
    async def delete_instance(
        self,
        name: str,
        force: bool = False
    ) -> bool:
        """Delete an instance."""
        # ...
    
    async def start_instance(self, name: str, wait: bool = True) -> bool:
        """Start an instance."""
        # ...
    
    async def stop_instance(
        self,
        name: str,
        force: bool = False,
        wait: bool = True
    ) -> bool:
        """Stop an instance."""
        # ...
    
    async def restart_instance(
        self,
        name: str,
        force: bool = False,
        wait: bool = True
    ) -> bool:
        """Restart an instance."""
        # ...
    
    async def freeze_instance(self, name: str) -> bool:
        """Freeze (pause) an instance."""
        # ...
    
    async def unfreeze_instance(self, name: str) -> bool:
        """Unfreeze (resume) an instance."""
        # ...
    
    async def get_instance_state(self, name: str) -> LXDInstanceState:
        """Get instance runtime state (CPU, memory, network stats)."""
        # ...
    
    async def update_instance(
        self,
        name: str,
        config: Optional[Dict[str, str]] = None,
        devices: Optional[Dict[str, Dict[str, str]]] = None,
        profiles: Optional[List[str]] = None,
        description: Optional[str] = None
    ) -> LXDInstance:
        """Update instance configuration."""
        # ...
    
    async def rename_instance(self, name: str, new_name: str) -> LXDInstance:
        """Rename an instance."""
        # ...
    
    # ==================== Console & Exec ====================
    
    async def exec_command(
        self,
        instance_name: str,
        command: List[str],
        environment: Dict[str, str] = {},
        wait: bool = True
    ) -> tuple[int, str, str]:
        """Execute command in instance, return (exit_code, stdout, stderr)."""
        # ...
    
    async def get_console_websocket(
        self,
        instance_name: str
    ) -> str:
        """Get WebSocket URL for console access."""
        # ...
    
    # ==================== Snapshots ====================
    
    async def list_snapshots(self, instance_name: str) -> List[Dict]:
        """List instance snapshots."""
        # ...
    
    async def create_snapshot(
        self,
        instance_name: str,
        snapshot_name: str,
        stateful: bool = False
    ) -> bool:
        """Create instance snapshot."""
        # ...
    
    async def restore_snapshot(
        self,
        instance_name: str,
        snapshot_name: str
    ) -> bool:
        """Restore instance from snapshot."""
        # ...
    
    async def delete_snapshot(
        self,
        instance_name: str,
        snapshot_name: str
    ) -> bool:
        """Delete snapshot."""
        # ...
    
    # ==================== Profiles ====================
    
    async def list_profiles(self) -> List[LXDProfile]:
        """List all profiles."""
        # ...
    
    async def get_profile(self, name: str) -> LXDProfile:
        """Get profile details."""
        # ...
    
    async def create_profile(
        self,
        name: str,
        config: Dict[str, str] = {},
        devices: Dict[str, Dict[str, str]] = {},
        description: str = ""
    ) -> LXDProfile:
        """Create a new profile."""
        # ...
    
    async def update_profile(
        self,
        name: str,
        config: Optional[Dict[str, str]] = None,
        devices: Optional[Dict[str, Dict[str, str]]] = None,
        description: Optional[str] = None
    ) -> LXDProfile:
        """Update profile configuration."""
        # ...
    
    async def delete_profile(self, name: str) -> bool:
        """Delete a profile."""
        # ...
    
    # ==================== Images ====================
    
    async def list_images(
        self,
        image_type: Optional[str] = None
    ) -> List[LXDImage]:
        """List available images."""
        # ...
    
    async def get_image(self, fingerprint: str) -> LXDImage:
        """Get image details."""
        # ...
    
    async def copy_image_from_remote(
        self,
        remote: str,  # e.g., "images:", "ubuntu:"
        alias: str,
        auto_update: bool = True
    ) -> LXDImage:
        """Copy image from remote server."""
        # ...
    
    async def delete_image(self, fingerprint: str) -> bool:
        """Delete an image."""
        # ...
    
    # ==================== Storage Pools ====================
    
    async def list_storage_pools(self) -> List[LXDStoragePool]:
        """List storage pools."""
        # ...
    
    async def get_storage_pool(self, name: str) -> LXDStoragePool:
        """Get storage pool details."""
        # ...
    
    async def get_storage_pool_usage(self, name: str) -> Dict[str, int]:
        """Get storage pool space usage."""
        # ...
    
    # ==================== Networks ====================
    
    async def list_networks(self) -> List[LXDNetwork]:
        """List networks."""
        # ...
    
    async def get_network(self, name: str) -> LXDNetwork:
        """Get network details."""
        # ...
    
    async def create_network(
        self,
        name: str,
        network_type: str = "bridge",
        config: Dict[str, str] = {},
        description: str = ""
    ) -> LXDNetwork:
        """Create a new network."""
        # ...
    
    async def delete_network(self, name: str) -> bool:
        """Delete a network."""
        # ...
    
    # ==================== Cluster ====================
    
    async def get_cluster_members(self) -> List[Dict]:
        """Get cluster member nodes."""
        # ...
    
    async def get_cluster_member(self, name: str) -> Dict:
        """Get specific cluster member info."""
        # ...
```

### 14.2 Dependencies

Add to `pyproject.toml`:

```toml
pylxd = ">=2.3.0"         # LXD Python client (works with Incus too)
aiohttp = ">=3.8.0"       # For async HTTP to LXD API
websockets = ">=10.0"     # For console/exec WebSocket connections
```

### 14.3 LXD Configuration Settings

```python
# Settings for LXD/Incus integration

class LXDSettings(BaseModel):
    """Global LXD/Incus configuration."""
    
    # Connection
    endpoint: str = "https://localhost:8443"
    cert_path: str = "/etc/txwtf/lxd-client.crt"
    key_path: str = "/etc/txwtf/lxd-client.key"
    project: str = "default"
    
    # Instance defaults
    default_instance_type: InstanceType = InstanceType.CONTAINER
    default_profiles: List[str] = ["default"]
    default_storage_pool: str = "default"
    
    # Naming conventions
    instance_name_prefix: str = "txwtf-"
    user_project_prefix: str = "user-"
    group_project_prefix: str = "group-"
    
    # Limits
    max_instances_per_user: int = 10
    max_instances_per_group: int = 50
    max_snapshots_per_instance: int = 5
    
    # Features
    allow_vm_creation: bool = True
    allow_custom_profiles: bool = True
    allow_private_networks: bool = True
    auto_freeipa_enrollment: bool = True
    
    # Image sources
    allowed_image_remotes: List[str] = ["images:", "ubuntu:"]
    image_auto_update: bool = True
```

---

## Phase 15: VM & Container Management

This phase provides the TX.WTF API layer for users and groups to manage their instances.

### 15.1 Instance Ownership Models

```python
# txwtf/core/model.py additions

from sqlmodel import SQLModel, Field, Relationship
from typing import Optional, List
from datetime import datetime
from enum import Enum


class InstanceOwnerType(str, Enum):
    USER = "user"
    GROUP = "group"


class VPSInstanceDB(SQLModel, table=True):
    """
    TX.WTF tracking table for LXD instances.
    Maps LXD instances to TX.WTF users/groups with billing info.
    """
    __tablename__ = "vps_instance"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    lxd_name: str = Field(index=True, unique=True)  # Name in LXD
    display_name: str  # User-friendly name
    
    # Ownership
    owner_type: InstanceOwnerType
    owner_user_id: Optional[int] = Field(default=None, index=True)
    owner_group_id: Optional[int] = Field(default=None, index=True)
    created_by_user_id: int
    
    # Instance info
    instance_type: str  # "container" or "virtual-machine"
    image_alias: str
    image_fingerprint: str
    
    # Billing
    billing_profile_id: int = Field(index=True)
    hourly_rate: int  # In smallest currency unit (cents, satoshis, etc.)
    
    # Resource allocation
    cpu_cores: int
    memory_mb: int
    disk_gb: int
    storage_pool: str
    
    # Network
    public_ipv4: Optional[str] = None
    public_ipv6: Optional[str] = None
    private_network_id: Optional[int] = None
    
    # State
    is_active: bool = True
    is_suspended: bool = False  # Suspended for non-payment
    suspension_reason: Optional[str] = None
    
    # Timestamps
    created_at: datetime = Field(default_factory=datetime.utcnow)
    started_at: Optional[datetime] = None
    stopped_at: Optional[datetime] = None
    last_billed_at: Optional[datetime] = None
    
    # FreeIPA
    freeipa_enrolled: bool = False
    freeipa_hostname: Optional[str] = None


class VPSSnapshotDB(SQLModel, table=True):
    """Tracks snapshots for billing and quota purposes."""
    __tablename__ = "vps_snapshot"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    instance_id: int = Field(index=True, foreign_key="vps_instance.id")
    lxd_snapshot_name: str
    display_name: str
    size_bytes: int = 0
    is_stateful: bool = False
    created_at: datetime = Field(default_factory=datetime.utcnow)
    created_by_user_id: int


class VPSPrivateNetworkDB(SQLModel, table=True):
    """User/group-created private networks."""
    __tablename__ = "vps_private_network"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    lxd_network_name: str = Field(unique=True)
    display_name: str
    
    # Ownership
    owner_type: InstanceOwnerType
    owner_user_id: Optional[int] = Field(default=None, index=True)
    owner_group_id: Optional[int] = Field(default=None, index=True)
    
    # Network config
    ipv4_subnet: str  # e.g., "10.100.0.0/24"
    ipv4_gateway: str
    ipv6_subnet: Optional[str] = None
    
    created_at: datetime = Field(default_factory=datetime.utcnow)
    created_by_user_id: int
```

### 15.2 Instance Management API

```python
# txwtf/api/vps.py

from fastapi import APIRouter, Depends, HTTPException, Query, BackgroundTasks
from typing import List, Optional

vps_router = APIRouter(prefix="/vps", tags=["VPS"])


# ==================== Instance CRUD ====================

@vps_router.get("/instances")
async def list_instances(
    owner_type: Optional[InstanceOwnerType] = None,
    owner_id: Optional[int] = None,
    status: Optional[InstanceStatus] = None,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[VPSInstanceInfo]:
    """
    List instances visible to the current user.
    Users see their own instances + instances of groups they belong to.
    Admins can filter by any owner.
    """
    ensure_permission(user, "VPS_VIEW")
    # ...


@vps_router.get("/instances/{instance_id}")
async def get_instance(
    instance_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> VPSInstanceDetail:
    """Get detailed instance information including runtime state."""
    ensure_permission(user, "VPS_VIEW")
    # Verify ownership
    # Fetch from LXD for live state
    # ...


@vps_router.post("/instances")
async def create_instance(
    request: CreateInstanceRequest,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> VPSInstanceInfo:
    """
    Create a new instance.
    
    Request body:
    - display_name: str
    - owner_type: "user" | "group"
    - owner_group_id: Optional[int] (required if owner_type is "group")
    - instance_type: "container" | "virtual-machine"
    - image: str (image alias like "ubuntu:22.04")
    - profile_id: int (TX.WTF billing profile ID)
    - enable_freeipa: bool (default True for Linux images)
    - private_network_id: Optional[int]
    - allocate_public_ip: bool
    """
    ensure_permission(user, "VPS_CREATE")
    
    # 1. Verify user/group ownership
    # 2. Check resource quotas
    # 3. Check account balance for billing
    # 4. Reserve resources
    # 5. Create instance in LXD
    # 6. Schedule FreeIPA enrollment if enabled
    # 7. Start billing
    # ...


@vps_router.delete("/instances/{instance_id}")
async def delete_instance(
    instance_id: int,
    force: bool = Query(False),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> OperationResult:
    """Delete an instance. Must be stopped unless force=True."""
    ensure_permission(user, "VPS_DELETE")
    # Verify ownership
    # Stop billing
    # Delete from LXD
    # Cleanup (FreeIPA unenrollment, IP release, etc.)
    # ...


@vps_router.put("/instances/{instance_id}")
async def update_instance(
    instance_id: int,
    request: UpdateInstanceRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> VPSInstanceInfo:
    """
    Update instance configuration.
    Some changes require instance to be stopped.
    
    Request body:
    - display_name: Optional[str]
    - profile_id: Optional[int] (resize - may incur costs)
    - description: Optional[str]
    """
    ensure_permission(user, "VPS_MODIFY")
    # ...


# ==================== Instance Actions ====================

@vps_router.post("/instances/{instance_id}/start")
async def start_instance(
    instance_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> OperationResult:
    """Start a stopped instance. Billing resumes."""
    ensure_permission(user, "VPS_CONTROL")
    # Verify balance for billing
    # Start in LXD
    # Resume billing
    # ...


@vps_router.post("/instances/{instance_id}/stop")
async def stop_instance(
    instance_id: int,
    force: bool = Query(False),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> OperationResult:
    """Stop a running instance. Billing pauses (storage still billed)."""
    ensure_permission(user, "VPS_CONTROL")
    # ...


@vps_router.post("/instances/{instance_id}/restart")
async def restart_instance(
    instance_id: int,
    force: bool = Query(False),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> OperationResult:
    """Restart an instance."""
    ensure_permission(user, "VPS_CONTROL")
    # ...


@vps_router.post("/instances/{instance_id}/freeze")
async def freeze_instance(
    instance_id: int,
    user: User = Depends(get_current_user),
) -> OperationResult:
    """Freeze (pause) an instance. Reduced billing rate."""
    ensure_permission(user, "VPS_CONTROL")
    # ...


@vps_router.post("/instances/{instance_id}/unfreeze")
async def unfreeze_instance(
    instance_id: int,
    user: User = Depends(get_current_user),
) -> OperationResult:
    """Unfreeze (resume) a frozen instance."""
    ensure_permission(user, "VPS_CONTROL")
    # ...


# ==================== Console & Exec ====================

@vps_router.get("/instances/{instance_id}/console")
async def get_console_url(
    instance_id: int,
    user: User = Depends(get_current_user),
) -> ConsoleAccess:
    """Get WebSocket URL for console access."""
    ensure_permission(user, "VPS_CONSOLE")
    # Generate time-limited console access token
    # Return WebSocket URL
    # ...


@vps_router.post("/instances/{instance_id}/exec")
async def exec_command(
    instance_id: int,
    request: ExecRequest,
    user: User = Depends(get_current_user),
) -> ExecResult:
    """
    Execute a command in the instance.
    
    Request body:
    - command: List[str]
    - environment: Dict[str, str]
    - timeout: int (seconds)
    """
    ensure_permission(user, "VPS_EXEC")
    # ...


# ==================== Snapshots ====================

@vps_router.get("/instances/{instance_id}/snapshots")
async def list_snapshots(
    instance_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[VPSSnapshot]:
    """List instance snapshots."""
    ensure_permission(user, "VPS_VIEW")
    # ...


@vps_router.post("/instances/{instance_id}/snapshots")
async def create_snapshot(
    instance_id: int,
    request: CreateSnapshotRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> VPSSnapshot:
    """Create a snapshot. Counts against snapshot quota."""
    ensure_permission(user, "VPS_SNAPSHOT")
    # Check snapshot quota
    # Create in LXD
    # Track in DB
    # ...


@vps_router.post("/instances/{instance_id}/snapshots/{snapshot_name}/restore")
async def restore_snapshot(
    instance_id: int,
    snapshot_name: str,
    user: User = Depends(get_current_user),
) -> OperationResult:
    """Restore instance from snapshot. Instance must be stopped."""
    ensure_permission(user, "VPS_SNAPSHOT")
    # ...


@vps_router.delete("/instances/{instance_id}/snapshots/{snapshot_name}")
async def delete_snapshot(
    instance_id: int,
    snapshot_name: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> OperationResult:
    """Delete a snapshot."""
    ensure_permission(user, "VPS_SNAPSHOT")
    # ...


# ==================== Instance Stats ====================

@vps_router.get("/instances/{instance_id}/stats")
async def get_instance_stats(
    instance_id: int,
    user: User = Depends(get_current_user),
) -> VPSInstanceStats:
    """Get real-time CPU, memory, disk, network stats."""
    ensure_permission(user, "VPS_VIEW")
    # ...


@vps_router.get("/instances/{instance_id}/stats/history")
async def get_instance_stats_history(
    instance_id: int,
    period: str = Query("1h", regex="^(1h|6h|24h|7d|30d)$"),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[VPSStatsPoint]:
    """Get historical stats for graphing."""
    ensure_permission(user, "VPS_VIEW")
    # ...
```

### 15.3 VPS Permission Codes

```python
# Add to txwtf/core/codes.py

# VPS Permission Codes (range: 1000-1099)

VPS_VIEW = 1000              # View own/group instances
VPS_VIEW_ALL = 1001          # View all instances (admin)
VPS_CREATE = 1002            # Create new instances
VPS_DELETE = 1003            # Delete instances
VPS_MODIFY = 1004            # Modify instance configuration
VPS_CONTROL = 1005           # Start/stop/restart instances
VPS_CONSOLE = 1006           # Access instance console
VPS_EXEC = 1007              # Execute commands in instances
VPS_SNAPSHOT = 1008          # Create/restore/delete snapshots
VPS_MIGRATE = 1009           # Migrate instances between nodes
VPS_ADMIN = 1010             # Full VPS admin access

# Permission descriptions
PERMISSION_INFO.update({
    1000: ("VPS_VIEW", "Can view own and group instances"),
    1001: ("VPS_VIEW_ALL", "Can view all instances (admin)"),
    1002: ("VPS_CREATE", "Can create new VPS instances"),
    1003: ("VPS_DELETE", "Can delete VPS instances"),
    1004: ("VPS_MODIFY", "Can modify VPS instance configuration"),
    1005: ("VPS_CONTROL", "Can start, stop, and restart instances"),
    1006: ("VPS_CONSOLE", "Can access instance console"),
    1007: ("VPS_EXEC", "Can execute commands in instances"),
    1008: ("VPS_SNAPSHOT", "Can manage instance snapshots"),
    1009: ("VPS_MIGRATE", "Can migrate instances between nodes"),
    1010: ("VPS_ADMIN", "Full VPS administrator access"),
})
```

---

## Phase 16: Profiles & Images

This phase implements the profile and image management system, allowing admins to define resource tiers and users to create custom profiles.

### 16.1 Billing Profile Models

```python
# Billing profiles define resource allocations and pricing

class VPSBillingProfileDB(SQLModel, table=True):
    """
    A billing profile defines resources and pricing.
    System profiles are created by admins, users can create custom ones.
    """
    __tablename__ = "vps_billing_profile"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(index=True)
    description: str = ""
    
    # Profile type
    is_system_profile: bool = True  # False for user-created
    is_active: bool = True
    is_public: bool = True  # Visible to all users
    
    # Owner (for custom profiles)
    owner_type: Optional[InstanceOwnerType] = None
    owner_user_id: Optional[int] = None
    owner_group_id: Optional[int] = None
    
    # Resource specifications
    instance_type: str = "container"  # "container" or "virtual-machine"
    cpu_cores: int = 1
    memory_mb: int = 512
    disk_gb: int = 10
    storage_pool: str = "default"
    
    # Optional overcommit limits (for containers)
    cpu_limit_percent: Optional[int] = None  # e.g., 200 for 2x overcommit
    memory_limit_mb: Optional[int] = None
    
    # Network
    bandwidth_mbps: Optional[int] = None  # None = unlimited
    include_public_ipv4: bool = False
    include_public_ipv6: bool = True
    
    # Pricing (per hour, in smallest currency unit)
    hourly_rate: int = 0
    
    # Calculated from components (for transparency)
    cpu_hourly_rate: int = 0
    memory_hourly_rate: int = 0
    disk_hourly_rate: int = 0
    ip_hourly_rate: int = 0
    
    created_at: datetime = Field(default_factory=datetime.utcnow)
    created_by_user_id: Optional[int] = None


# System profile examples
SYSTEM_PROFILES = [
    {
        "name": "nano",
        "description": "Nano: 1 vCPU, 512MB RAM, 10GB disk",
        "cpu_cores": 1,
        "memory_mb": 512,
        "disk_gb": 10,
        "instance_type": "container",
    },
    {
        "name": "micro",
        "description": "Micro: 1 vCPU, 1GB RAM, 20GB disk",
        "cpu_cores": 1,
        "memory_mb": 1024,
        "disk_gb": 20,
        "instance_type": "container",
    },
    {
        "name": "small",
        "description": "Small: 2 vCPU, 2GB RAM, 40GB disk",
        "cpu_cores": 2,
        "memory_mb": 2048,
        "disk_gb": 40,
        "instance_type": "container",
    },
    {
        "name": "medium",
        "description": "Medium: 4 vCPU, 4GB RAM, 80GB disk",
        "cpu_cores": 4,
        "memory_mb": 4096,
        "disk_gb": 80,
        "instance_type": "virtual-machine",
    },
    {
        "name": "large",
        "description": "Large: 8 vCPU, 8GB RAM, 160GB disk",
        "cpu_cores": 8,
        "memory_mb": 8192,
        "disk_gb": 160,
        "instance_type": "virtual-machine",
    },
    {
        "name": "xlarge",
        "description": "XLarge: 16 vCPU, 16GB RAM, 320GB disk",
        "cpu_cores": 16,
        "memory_mb": 16384,
        "disk_gb": 320,
        "instance_type": "virtual-machine",
    },
]
```

### 16.2 Image Registry

```python
class VPSImageDB(SQLModel, table=True):
    """
    Registry of approved images for user selection.
    Maps to LXD remote images with TX.WTF metadata.
    """
    __tablename__ = "vps_image"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    
    # Image identification
    alias: str = Field(index=True)  # e.g., "ubuntu-22.04"
    lxd_remote: str = "images:"  # LXD remote (images:, ubuntu:, etc.)
    lxd_image: str  # e.g., "ubuntu/22.04/cloud"
    
    # Metadata
    display_name: str  # "Ubuntu 22.04 LTS"
    description: str = ""
    os_name: str  # "Ubuntu"
    os_version: str  # "22.04"
    architecture: str = "amd64"
    
    # Type
    image_type: str = "container"  # "container" or "virtual-machine"
    
    # Features
    supports_freeipa: bool = True  # Can auto-enroll in FreeIPA
    supports_cloud_init: bool = True
    min_disk_gb: int = 5
    min_memory_mb: int = 256
    
    # Status
    is_active: bool = True
    is_featured: bool = False  # Show prominently in UI
    
    # Caching
    cached_fingerprint: Optional[str] = None
    last_updated: Optional[datetime] = None
    
    created_at: datetime = Field(default_factory=datetime.utcnow)


# Default image catalog
DEFAULT_IMAGES = [
    {
        "alias": "ubuntu-24.04",
        "lxd_remote": "ubuntu:",
        "lxd_image": "24.04",
        "display_name": "Ubuntu 24.04 LTS (Noble)",
        "os_name": "Ubuntu",
        "os_version": "24.04",
        "is_featured": True,
    },
    {
        "alias": "ubuntu-22.04",
        "lxd_remote": "ubuntu:",
        "lxd_image": "22.04",
        "display_name": "Ubuntu 22.04 LTS (Jammy)",
        "os_name": "Ubuntu",
        "os_version": "22.04",
        "is_featured": True,
    },
    {
        "alias": "debian-12",
        "lxd_remote": "images:",
        "lxd_image": "debian/12/cloud",
        "display_name": "Debian 12 (Bookworm)",
        "os_name": "Debian",
        "os_version": "12",
    },
    {
        "alias": "fedora-40",
        "lxd_remote": "images:",
        "lxd_image": "fedora/40/cloud",
        "display_name": "Fedora 40",
        "os_name": "Fedora",
        "os_version": "40",
    },
    {
        "alias": "rocky-9",
        "lxd_remote": "images:",
        "lxd_image": "rockylinux/9/cloud",
        "display_name": "Rocky Linux 9",
        "os_name": "Rocky Linux",
        "os_version": "9",
    },
    {
        "alias": "alpine-3.19",
        "lxd_remote": "images:",
        "lxd_image": "alpine/3.19/cloud",
        "display_name": "Alpine Linux 3.19",
        "os_name": "Alpine",
        "os_version": "3.19",
        "supports_freeipa": False,  # Alpine doesn't support FreeIPA client easily
    },
]
```

### 16.3 Profile & Image API

```python
# txwtf/api/vps.py additions

# ==================== Profiles ====================

@vps_router.get("/profiles")
async def list_profiles(
    include_custom: bool = Query(True),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[VPSBillingProfile]:
    """List available billing profiles (system + user's custom)."""
    # ...


@vps_router.get("/profiles/{profile_id}")
async def get_profile(
    profile_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> VPSBillingProfileDetail:
    """Get profile details with price breakdown."""
    # ...


@vps_router.post("/profiles")
async def create_custom_profile(
    request: CreateProfileRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> VPSBillingProfile:
    """
    Create a custom billing profile.
    
    Request body:
    - name: str
    - description: str
    - owner_type: "user" | "group"
    - owner_group_id: Optional[int]
    - cpu_cores: int
    - memory_mb: int
    - disk_gb: int
    - storage_pool: str
    - bandwidth_mbps: Optional[int]
    - include_public_ipv4: bool
    """
    ensure_permission(user, "VPS_PROFILE_CREATE")
    # Validate resources within admin limits
    # Calculate pricing based on admin pricing config
    # ...


@vps_router.put("/profiles/{profile_id}")
async def update_custom_profile(
    profile_id: int,
    request: UpdateProfileRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> VPSBillingProfile:
    """Update a custom profile (cannot modify system profiles)."""
    ensure_permission(user, "VPS_PROFILE_CREATE")
    # ...


@vps_router.delete("/profiles/{profile_id}")
async def delete_custom_profile(
    profile_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> OperationResult:
    """Delete a custom profile (cannot delete if instances use it)."""
    ensure_permission(user, "VPS_PROFILE_CREATE")
    # ...


# ==================== Images ====================

@vps_router.get("/images")
async def list_images(
    os_name: Optional[str] = None,
    image_type: Optional[str] = None,
    featured_only: bool = False,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[VPSImage]:
    """List available images."""
    # ...


@vps_router.get("/images/{image_id}")
async def get_image(
    image_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> VPSImageDetail:
    """Get image details."""
    # ...


# Admin-only image management
@vps_router.post("/images", dependencies=[Depends(require_admin)])
async def add_image(
    request: AddImageRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> VPSImage:
    """Add a new image to the registry (admin only)."""
    ensure_permission(user, "VPS_ADMIN")
    # ...


@vps_router.delete("/images/{image_id}", dependencies=[Depends(require_admin)])
async def remove_image(
    image_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> OperationResult:
    """Remove image from registry (admin only)."""
    ensure_permission(user, "VPS_ADMIN")
    # ...
```

---

## Phase 17: VPS Networking

This phase implements user-managed private networks and public IP allocation.

### 17.1 Network Models

```python
class VPSIPAllocationDB(SQLModel, table=True):
    """
    Pool of public IP addresses managed by admins.
    Can be allocated to users/groups.
    """
    __tablename__ = "vps_ip_allocation"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    ip_address: str = Field(unique=True, index=True)
    ip_version: int = 4  # 4 or 6
    
    # Pool info
    pool_name: str = "default"
    is_available: bool = True
    
    # Allocation
    allocated_to_user_id: Optional[int] = None
    allocated_to_group_id: Optional[int] = None
    allocated_to_instance_id: Optional[int] = None
    allocated_at: Optional[datetime] = None
    
    # Billing
    is_billable: bool = True
    hourly_rate: int = 0
    
    # Metadata
    ptr_record: Optional[str] = None
    notes: Optional[str] = None
    created_at: datetime = Field(default_factory=datetime.utcnow)


class VPSNetworkQuotaDB(SQLModel, table=True):
    """Network resource quotas per user/group."""
    __tablename__ = "vps_network_quota"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    
    owner_type: InstanceOwnerType
    owner_user_id: Optional[int] = Field(default=None, index=True)
    owner_group_id: Optional[int] = Field(default=None, index=True)
    
    # IP quotas
    max_ipv4_addresses: int = 1
    max_ipv6_addresses: int = 4
    
    # Network quotas
    max_private_networks: int = 3
    max_network_size: int = 24  # /24 minimum prefix
    
    # Bandwidth
    max_bandwidth_mbps: Optional[int] = None  # None = use profile default
```

### 17.2 Network API

```python
# ==================== Private Networks ====================

@vps_router.get("/networks")
async def list_networks(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[VPSPrivateNetwork]:
    """List user's/group's private networks."""
    ensure_permission(user, "VPS_NETWORK_VIEW")
    # ...


@vps_router.post("/networks")
async def create_network(
    request: CreateNetworkRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> VPSPrivateNetwork:
    """
    Create a private network.
    
    Request body:
    - name: str
    - owner_type: "user" | "group"
    - owner_group_id: Optional[int]
    - ipv4_subnet: str (e.g., "10.100.0.0/24")
    - enable_nat: bool (default True)
    """
    ensure_permission(user, "VPS_NETWORK_CREATE")
    # Check network quota
    # Validate subnet doesn't conflict
    # Create in LXD
    # ...


@vps_router.delete("/networks/{network_id}")
async def delete_network(
    network_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> OperationResult:
    """Delete a private network (must have no instances attached)."""
    ensure_permission(user, "VPS_NETWORK_CREATE")
    # ...


# ==================== IP Addresses ====================

@vps_router.get("/ips")
async def list_allocated_ips(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[VPSIPAllocation]:
    """List IP addresses allocated to user/groups."""
    ensure_permission(user, "VPS_NETWORK_VIEW")
    # ...


@vps_router.post("/ips/request")
async def request_ip(
    request: RequestIPRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> VPSIPAllocation:
    """
    Request allocation of a public IP address.
    
    Request body:
    - ip_version: 4 | 6
    - owner_type: "user" | "group"
    - owner_group_id: Optional[int]
    """
    ensure_permission(user, "VPS_NETWORK_IP_REQUEST")
    # Check IP quota
    # Allocate from pool
    # Start billing
    # ...


@vps_router.post("/ips/{ip_id}/release")
async def release_ip(
    ip_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> OperationResult:
    """Release an allocated IP back to the pool."""
    ensure_permission(user, "VPS_NETWORK_IP_REQUEST")
    # Verify not attached to instance
    # Stop billing
    # ...


@vps_router.post("/ips/{ip_id}/attach")
async def attach_ip_to_instance(
    ip_id: int,
    request: AttachIPRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> OperationResult:
    """Attach an allocated IP to an instance."""
    ensure_permission(user, "VPS_NETWORK_IP_REQUEST")
    # ...


@vps_router.post("/ips/{ip_id}/detach")
async def detach_ip_from_instance(
    ip_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> OperationResult:
    """Detach IP from instance (keeps allocation)."""
    ensure_permission(user, "VPS_NETWORK_IP_REQUEST")
    # ...


@vps_router.put("/ips/{ip_id}/ptr")
async def set_ip_ptr(
    ip_id: int,
    request: SetPTRRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> OperationResult:
    """Set PTR record for allocated IP (integrates with DNS phase)."""
    ensure_permission(user, "VPS_NETWORK_IP_REQUEST")
    # Verify ownership
    # Update FreeIPA DNS
    # ...


# ==================== Network Permission Codes ====================

VPS_NETWORK_VIEW = 1020          # View networks and IPs
VPS_NETWORK_CREATE = 1021        # Create/delete private networks
VPS_NETWORK_IP_REQUEST = 1022    # Request/release public IPs
VPS_PROFILE_CREATE = 1023        # Create custom billing profiles
```

---

## Phase 18: FreeIPA VM Enrollment

> **The enrollment service is replaced by machine registration in
> [FREEIPA_INTEGRATION.md](FREEIPA_INTEGRATION.md) (D7).** A VPS is registered like any machine:
> `POST /machines` adds the IPA host and returns a one-time password, which cloud-init passes to
> `ipa-client-install`; access is the per-machine HBAC and sudo rules, granted to the owner and the
> users and groups they choose.

This phase automatically enrolls Linux VMs in FreeIPA for centralized authentication.

### 18.1 FreeIPA Enrollment Service

```python
class FreeIPAEnrollmentService:
    """
    Service to automatically enroll VMs/containers in FreeIPA.
    Uses cloud-init or direct enrollment scripts.
    """
    
    def __init__(
        self,
        freeipa_client: FreeIPAClient,
        lxd_client: LXDClient,
    ):
        self.freeipa = freeipa_client
        self.lxd = lxd_client
    
    async def generate_cloud_init_config(
        self,
        hostname: str,
        domain: str,
        freeipa_server: str,
        enrollment_password: str,  # One-time password
    ) -> Dict[str, Any]:
        """
        Generate cloud-init config for FreeIPA enrollment.
        """
        return {
            "packages": [
                "freeipa-client",
            ],
            "runcmd": [
                f"hostnamectl set-hostname {hostname}.{domain}",
                (
                    f"ipa-client-install "
                    f"--hostname={hostname}.{domain} "
                    f"--server={freeipa_server} "
                    f"--domain={domain} "
                    f"--password={enrollment_password} "
                    f"--mkhomedir "
                    f"--ssh-trust-dns "
                    f"--unattended"
                ),
            ],
        }
    
    async def prepare_enrollment(
        self,
        instance_name: str,
        owner_user_id: int,
        session: AsyncSession,
    ) -> EnrollmentCredentials:
        """
        Prepare FreeIPA for new host enrollment.
        
        1. Generate unique hostname
        2. Pre-create host entry in FreeIPA
        3. Generate one-time enrollment password
        4. Add host to appropriate HBAC rules
        """
        # Generate hostname
        hostname = f"{instance_name}"
        fqdn = f"{hostname}.{self.config.ipa_domain}"
        
        # Create host in FreeIPA with OTP
        otp = secrets.token_urlsafe(32)
        await self.freeipa.add_host(
            fqdn=fqdn,
            description=f"TX.WTF VPS instance owned by user {owner_user_id}",
            random_password=False,
            user_password=otp,
        )
        
        # Add to default HBAC rules (allow owner to login)
        await self._add_owner_hbac(fqdn, owner_user_id, session)
        
        return EnrollmentCredentials(
            hostname=hostname,
            fqdn=fqdn,
            domain=self.config.ipa_domain,
            server=self.config.ipa_server,
            otp=otp,
        )
    
    async def verify_enrollment(
        self,
        instance_name: str,
        timeout_seconds: int = 300,
    ) -> bool:
        """
        Verify that instance has successfully enrolled.
        Polls FreeIPA for host keytab status.
        """
        # ...
    
    async def unenroll_instance(
        self,
        fqdn: str,
    ) -> bool:
        """
        Remove instance from FreeIPA.
        Called when instance is deleted.
        """
        # Remove from HBAC rules
        # Delete host entry
        # Revoke certificates
        # ...
    
    async def _add_owner_hbac(
        self,
        fqdn: str,
        owner_user_id: int,
        session: AsyncSession,
    ):
        """Add HBAC rules allowing the owner to access their VPS."""
        # Get owner's FreeIPA username
        user = await get_user_by_id(session, owner_user_id)
        if not user.freeipa_username:
            return
        
        # Create or update HBAC rule
        rule_name = f"txwtf-vps-{owner_user_id}"
        try:
            await self.freeipa.get_hbac_rule(rule_name)
        except NotFoundError:
            await self.freeipa.create_hbac_rule(
                name=rule_name,
                description=f"TX.WTF VPS access for user {user.username}",
            )
            await self.freeipa.add_user_to_hbac_rule(rule_name, user.freeipa_username)
            await self.freeipa.add_service_to_hbac_rule(rule_name, "sshd")
        
        # Add this host to the rule
        await self.freeipa.add_host_to_hbac_rule(rule_name, fqdn)
```

### 18.2 Enrollment Integration with Instance Creation

```python
async def create_instance_with_freeipa(
    request: CreateInstanceRequest,
    user: User,
    session: AsyncSession,
    lxd: LXDClient,
    freeipa: FreeIPAClient,
) -> VPSInstanceDB:
    """
    Full instance creation flow with FreeIPA enrollment.
    """
    # 1. Validate request and check quotas
    profile = await get_billing_profile(session, request.profile_id)
    await check_resource_quota(user, profile, session)
    await check_balance(user, profile.hourly_rate, session)
    
    # 2. Generate instance name
    instance_name = f"txwtf-{user.id}-{secrets.token_hex(4)}"
    
    # 3. Prepare FreeIPA enrollment (if enabled)
    enrollment = None
    if request.enable_freeipa and image_supports_freeipa(request.image):
        enrollment = await enrollment_service.prepare_enrollment(
            instance_name=instance_name,
            owner_user_id=user.id,
            session=session,
        )
    
    # 4. Build cloud-init config
    cloud_init = build_cloud_init(
        hostname=enrollment.hostname if enrollment else instance_name,
        freeipa=enrollment,
        ssh_keys=await get_user_ssh_keys(user, session),
    )
    
    # 5. Create instance in LXD
    lxd_instance = await lxd.create_instance(
        name=instance_name,
        image=request.image,
        instance_type=profile.instance_type,
        profiles=[convert_to_lxd_profile(profile)],
        config={
            "user.cloud-init": yaml.dump(cloud_init),
            "limits.cpu": str(profile.cpu_cores),
            "limits.memory": f"{profile.memory_mb}MB",
        },
        devices={
            "root": {
                "type": "disk",
                "pool": profile.storage_pool,
                "path": "/",
                "size": f"{profile.disk_gb}GB",
            },
        },
    )
    
    # 6. Allocate public IP if requested
    public_ip = None
    if request.allocate_public_ip or profile.include_public_ipv4:
        public_ip = await allocate_ip_to_instance(
            instance_name, user.id, session
        )
    
    # 7. Record in database
    db_instance = VPSInstanceDB(
        lxd_name=instance_name,
        display_name=request.display_name,
        owner_type=request.owner_type,
        owner_user_id=user.id if request.owner_type == "user" else None,
        owner_group_id=request.owner_group_id,
        created_by_user_id=user.id,
        instance_type=profile.instance_type,
        image_alias=request.image,
        billing_profile_id=profile.id,
        hourly_rate=profile.hourly_rate,
        cpu_cores=profile.cpu_cores,
        memory_mb=profile.memory_mb,
        disk_gb=profile.disk_gb,
        storage_pool=profile.storage_pool,
        public_ipv4=public_ip,
        freeipa_hostname=enrollment.fqdn if enrollment else None,
    )
    session.add(db_instance)
    await session.commit()
    
    # 8. Start instance
    await lxd.start_instance(instance_name)
    
    # 9. Start billing
    await start_instance_billing(db_instance, session)
    
    # 10. Background: verify FreeIPA enrollment
    if enrollment:
        background_tasks.add_task(
            verify_and_update_enrollment,
            db_instance.id,
            enrollment.fqdn,
        )
    
    return db_instance
```

---

# Part IV: Billing & Resource Management

## Phase 19: Pricing Configuration

This phase allows admins to configure pricing for all VPS resources.

### 19.1 Pricing Models

```python
class VPSPricingConfigDB(SQLModel, table=True):
    """
    Admin-configurable pricing for VPS resources.
    Prices are per hour in the smallest currency unit.
    """
    __tablename__ = "vps_pricing_config"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(default="default", unique=True)
    description: str = ""
    is_active: bool = True
    
    # Currency
    currency_code: str = "USD"  # Or internal currency
    currency_decimals: int = 2
    
    # CPU pricing (per core per hour)
    cpu_hourly_rate: int = 10  # e.g., $0.10/core/hour = 10 cents
    cpu_overcommit_discount: float = 0.5  # 50% discount for overcommit
    
    # Memory pricing (per GB per hour)
    memory_hourly_rate: int = 5  # e.g., $0.05/GB/hour
    
    # Storage pricing (per GB per hour)
    storage_default_hourly_rate: int = 1  # Default pool
    storage_ssd_hourly_rate: int = 2  # SSD pool
    storage_nvme_hourly_rate: int = 3  # NVMe pool
    storage_hdd_hourly_rate: int = 0  # HDD pool (cheap/free)
    
    # Snapshot storage (per GB per hour)
    snapshot_hourly_rate: int = 1
    
    # Network pricing
    ipv4_hourly_rate: int = 5  # Per IPv4 address
    ipv6_hourly_rate: int = 0  # Usually free
    bandwidth_per_tb: int = 0  # Per TB transfer (0 = unlimited)
    private_network_hourly_rate: int = 0  # Per network
    
    # Instance type multipliers
    vm_multiplier: float = 1.5  # VMs cost 1.5x containers
    
    # Billing settings
    minimum_billing_increment_minutes: int = 60  # Minimum 1 hour
    grace_period_minutes: int = 5  # Don't bill for first 5 min
    stopped_instance_discount: float = 0.8  # 80% discount when stopped
    
    # Dates
    effective_from: datetime = Field(default_factory=datetime.utcnow)
    created_at: datetime = Field(default_factory=datetime.utcnow)
    created_by_user_id: int


class StoragePoolPricingDB(SQLModel, table=True):
    """Per-storage-pool pricing overrides."""
    __tablename__ = "vps_storage_pool_pricing"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    pool_name: str = Field(unique=True)
    hourly_rate_per_gb: int
    description: str = ""
```

### 19.2 Pricing API

```python
# Admin pricing endpoints

@vps_router.get("/admin/pricing")
async def get_pricing_config(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> VPSPricingConfig:
    """Get current pricing configuration."""
    ensure_permission(user, "VPS_ADMIN")
    # ...


@vps_router.put("/admin/pricing")
async def update_pricing_config(
    request: UpdatePricingRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> VPSPricingConfig:
    """Update pricing configuration (takes effect for new instances)."""
    ensure_permission(user, "VPS_ADMIN")
    # Validate pricing
    # Create new pricing config (keep history)
    # ...


@vps_router.get("/admin/pricing/storage-pools")
async def get_storage_pool_pricing(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[StoragePoolPricing]:
    """Get per-storage-pool pricing."""
    ensure_permission(user, "VPS_ADMIN")
    # ...


@vps_router.put("/admin/pricing/storage-pools/{pool_name}")
async def set_storage_pool_pricing(
    pool_name: str,
    request: SetPoolPricingRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> StoragePoolPricing:
    """Set pricing for a storage pool."""
    ensure_permission(user, "VPS_ADMIN")
    # ...


# Price calculator

@vps_router.post("/pricing/calculate")
async def calculate_price(
    request: PriceCalculationRequest,
    session: AsyncSession = Depends(get_session),
) -> PriceBreakdown:
    """
    Calculate pricing for a given configuration.
    
    Request body:
    - cpu_cores: int
    - memory_mb: int
    - disk_gb: int
    - storage_pool: str
    - instance_type: "container" | "virtual-machine"
    - include_ipv4: bool
    - bandwidth_mbps: Optional[int]
    
    Returns detailed price breakdown (hourly, daily, monthly estimates).
    """
    # ...


def calculate_profile_pricing(
    profile: VPSBillingProfileDB,
    pricing: VPSPricingConfigDB,
) -> int:
    """Calculate hourly rate for a profile."""
    rate = 0
    
    # CPU
    rate += profile.cpu_cores * pricing.cpu_hourly_rate
    
    # Memory
    memory_gb = profile.memory_mb / 1024
    rate += int(memory_gb * pricing.memory_hourly_rate)
    
    # Storage
    pool_pricing = get_pool_pricing(profile.storage_pool, pricing)
    rate += profile.disk_gb * pool_pricing
    
    # IP
    if profile.include_public_ipv4:
        rate += pricing.ipv4_hourly_rate
    
    # VM multiplier
    if profile.instance_type == "virtual-machine":
        rate = int(rate * pricing.vm_multiplier)
    
    return rate
```

---

## Phase 20: Resource Limits & Quotas

This phase implements per-user and per-group resource quotas.

### 20.1 Quota Models

```python
class VPSResourceQuotaDB(SQLModel, table=True):
    """
    Resource quotas per user or group.
    Admins set these limits.
    """
    __tablename__ = "vps_resource_quota"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    
    # Owner
    owner_type: InstanceOwnerType
    owner_user_id: Optional[int] = Field(default=None, index=True)
    owner_group_id: Optional[int] = Field(default=None, index=True)
    
    # Instance limits
    max_instances: int = 10
    max_containers: int = 10
    max_vms: int = 5
    max_running_instances: int = 5
    
    # Resource limits
    max_cpu_cores: int = 16
    max_memory_mb: int = 32768  # 32 GB
    max_disk_gb: int = 500
    
    # Snapshot limits
    max_snapshots_total: int = 20
    max_snapshots_per_instance: int = 5
    max_snapshot_storage_gb: int = 100
    
    # Network limits
    max_ipv4_addresses: int = 2
    max_ipv6_addresses: int = 8
    max_private_networks: int = 3
    max_bandwidth_mbps: Optional[int] = None  # None = unlimited
    
    # Billing limits
    max_hourly_spend: Optional[int] = None  # None = unlimited
    require_prepaid_balance: bool = True
    min_balance_for_new_instance: int = 0  # Minimum balance required
    
    # Custom profiles
    allow_custom_profiles: bool = True
    max_custom_profiles: int = 5
    
    # Dates
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)
    updated_by_user_id: int


class VPSResourceUsageDB(SQLModel, table=True):
    """
    Current resource usage per user/group.
    Updated in real-time as resources are allocated.
    """
    __tablename__ = "vps_resource_usage"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    
    owner_type: InstanceOwnerType
    owner_user_id: Optional[int] = Field(default=None, index=True)
    owner_group_id: Optional[int] = Field(default=None, index=True)
    
    # Current usage
    instance_count: int = 0
    container_count: int = 0
    vm_count: int = 0
    running_instance_count: int = 0
    
    cpu_cores_allocated: int = 0
    memory_mb_allocated: int = 0
    disk_gb_allocated: int = 0
    
    snapshot_count: int = 0
    snapshot_storage_gb: int = 0
    
    ipv4_count: int = 0
    ipv6_count: int = 0
    private_network_count: int = 0
    
    custom_profile_count: int = 0
    
    # Billing
    current_hourly_rate: int = 0
    
    last_updated: datetime = Field(default_factory=datetime.utcnow)
```

### 20.2 Quota Enforcement

```python
class QuotaService:
    """Service for checking and enforcing resource quotas."""
    
    async def check_quota(
        self,
        owner_type: InstanceOwnerType,
        owner_id: int,
        request: ResourceRequest,
        session: AsyncSession,
    ) -> QuotaCheckResult:
        """
        Check if a resource request would exceed quotas.
        
        Returns QuotaCheckResult with:
        - allowed: bool
        - violations: List[QuotaViolation]
        - current_usage: ResourceUsage
        - limits: ResourceLimits
        """
        quota = await self._get_quota(owner_type, owner_id, session)
        usage = await self._get_usage(owner_type, owner_id, session)
        
        violations = []
        
        # Instance count
        if request.instance_count:
            new_count = usage.instance_count + request.instance_count
            if new_count > quota.max_instances:
                violations.append(QuotaViolation(
                    resource="instances",
                    current=usage.instance_count,
                    requested=request.instance_count,
                    limit=quota.max_instances,
                ))
        
        # CPU cores
        if request.cpu_cores:
            new_cores = usage.cpu_cores_allocated + request.cpu_cores
            if new_cores > quota.max_cpu_cores:
                violations.append(QuotaViolation(
                    resource="cpu_cores",
                    current=usage.cpu_cores_allocated,
                    requested=request.cpu_cores,
                    limit=quota.max_cpu_cores,
                ))
        
        # Memory
        if request.memory_mb:
            new_memory = usage.memory_mb_allocated + request.memory_mb
            if new_memory > quota.max_memory_mb:
                violations.append(QuotaViolation(
                    resource="memory_mb",
                    current=usage.memory_mb_allocated,
                    requested=request.memory_mb,
                    limit=quota.max_memory_mb,
                ))
        
        # ... similar checks for disk, IPs, etc.
        
        return QuotaCheckResult(
            allowed=len(violations) == 0,
            violations=violations,
            current_usage=usage,
            limits=quota,
        )
    
    async def reserve_resources(
        self,
        owner_type: InstanceOwnerType,
        owner_id: int,
        resources: ResourceRequest,
        session: AsyncSession,
    ) -> bool:
        """Atomically reserve resources (increment usage)."""
        # Use database locking for atomicity
        # ...
    
    async def release_resources(
        self,
        owner_type: InstanceOwnerType,
        owner_id: int,
        resources: ResourceRequest,
        session: AsyncSession,
    ) -> bool:
        """Release previously reserved resources (decrement usage)."""
        # ...


# Quota API endpoints

@vps_router.get("/quota")
async def get_my_quota(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> QuotaStatus:
    """Get current user's quota and usage."""
    # ...


@vps_router.get("/quota/group/{group_id}")
async def get_group_quota(
    group_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> QuotaStatus:
    """Get group's quota and usage."""
    # Verify user is member of group
    # ...


# Admin quota management

@vps_router.get("/admin/quotas")
async def list_quotas(
    owner_type: Optional[InstanceOwnerType] = None,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[QuotaInfo]:
    """List all quotas (admin)."""
    ensure_permission(user, "VPS_ADMIN")
    # ...


@vps_router.put("/admin/quotas/user/{user_id}")
async def set_user_quota(
    user_id: int,
    request: SetQuotaRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> VPSResourceQuota:
    """Set quota for a user."""
    ensure_permission(user, "VPS_ADMIN")
    # ...


@vps_router.put("/admin/quotas/group/{group_id}")
async def set_group_quota(
    group_id: int,
    request: SetQuotaRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> VPSResourceQuota:
    """Set quota for a group."""
    ensure_permission(user, "VPS_ADMIN")
    # ...


@vps_router.get("/admin/quotas/defaults")
async def get_default_quotas(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> DefaultQuotas:
    """Get default quota settings for new users/groups."""
    ensure_permission(user, "VPS_ADMIN")
    # ...


@vps_router.put("/admin/quotas/defaults")
async def set_default_quotas(
    request: SetDefaultQuotasRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> DefaultQuotas:
    """Set default quota settings."""
    ensure_permission(user, "VPS_ADMIN")
    # ...
```

---

## Phase 21: Usage Tracking & Billing

This phase implements real-time usage tracking and billing calculations.

### 21.1 Usage Tracking Models

```python
class VPSBillingEventDB(SQLModel, table=True):
    """
    Tracks billing events (start, stop, resize, etc.).
    Used to calculate charges at billing time.
    """
    __tablename__ = "vps_billing_event"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    instance_id: int = Field(index=True, foreign_key="vps_instance.id")
    
    event_type: str  # "start", "stop", "resize", "create", "delete"
    timestamp: datetime = Field(default_factory=datetime.utcnow)
    
    # State at event time
    hourly_rate: int
    cpu_cores: int
    memory_mb: int
    disk_gb: int
    
    # For resize events
    previous_rate: Optional[int] = None
    previous_cpu: Optional[int] = None
    previous_memory: Optional[int] = None
    previous_disk: Optional[int] = None


class VPSBillingPeriodDB(SQLModel, table=True):
    """
    Aggregated billing for a period (hour/day).
    Calculated from billing events.
    """
    __tablename__ = "vps_billing_period"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    instance_id: int = Field(index=True, foreign_key="vps_instance.id")
    
    # Owner for quick lookups
    owner_type: InstanceOwnerType
    owner_user_id: Optional[int] = Field(index=True)
    owner_group_id: Optional[int] = Field(index=True)
    
    period_start: datetime = Field(index=True)
    period_end: datetime
    
    # Time calculations
    running_seconds: int = 0
    stopped_seconds: int = 0
    frozen_seconds: int = 0
    
    # Charges
    compute_charge: int = 0  # CPU + Memory
    storage_charge: int = 0
    network_charge: int = 0
    ip_charge: int = 0
    total_charge: int = 0
    
    # Status
    is_finalized: bool = False
    charged_at: Optional[datetime] = None
    ledger_transaction_id: Optional[int] = None


class VPSUsageStatsDB(SQLModel, table=True):
    """
    Point-in-time usage statistics for monitoring/graphing.
    Collected periodically (e.g., every 5 minutes).
    """
    __tablename__ = "vps_usage_stats"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    instance_id: int = Field(index=True)
    timestamp: datetime = Field(index=True)
    
    # CPU
    cpu_usage_percent: float = 0
    
    # Memory
    memory_usage_bytes: int = 0
    memory_limit_bytes: int = 0
    
    # Disk
    disk_read_bytes: int = 0
    disk_write_bytes: int = 0
    disk_usage_bytes: int = 0
    
    # Network
    network_rx_bytes: int = 0
    network_tx_bytes: int = 0
    
    # Processes
    process_count: int = 0
```

### 21.2 Billing Service

```python
class VPSBillingService:
    """
    Service for tracking usage and calculating charges.
    Integrates with the banking ledger.
    """
    
    def __init__(self, session_factory, bank_client):
        self.session_factory = session_factory
        self.bank = bank_client
    
    async def record_event(
        self,
        instance_id: int,
        event_type: str,
        session: AsyncSession,
    ):
        """Record a billing event (start, stop, resize, etc.)."""
        instance = await self._get_instance(instance_id, session)
        
        event = VPSBillingEventDB(
            instance_id=instance_id,
            event_type=event_type,
            hourly_rate=instance.hourly_rate,
            cpu_cores=instance.cpu_cores,
            memory_mb=instance.memory_mb,
            disk_gb=instance.disk_gb,
        )
        session.add(event)
    
    async def calculate_period_charges(
        self,
        instance_id: int,
        period_start: datetime,
        period_end: datetime,
        session: AsyncSession,
    ) -> VPSBillingPeriodDB:
        """Calculate charges for a billing period."""
        events = await self._get_events_in_period(
            instance_id, period_start, period_end, session
        )
        instance = await self._get_instance(instance_id, session)
        pricing = await self._get_pricing(session)
        
        # Calculate running/stopped time from events
        running_seconds, stopped_seconds = self._calculate_uptime(
            events, period_start, period_end
        )
        
        # Calculate charges
        running_hours = running_seconds / 3600
        stopped_hours = stopped_seconds / 3600
        
        # Compute (running only)
        compute_charge = int(running_hours * instance.hourly_rate)
        
        # Storage (always billed)
        total_hours = (period_end - period_start).total_seconds() / 3600
        storage_rate = self._get_storage_rate(instance.storage_pool, pricing)
        storage_charge = int(total_hours * instance.disk_gb * storage_rate)
        
        # Stopped discount
        if stopped_hours > 0:
            stopped_compute = int(
                stopped_hours * instance.hourly_rate * pricing.stopped_instance_discount
            )
            compute_charge += stopped_compute
        
        # IP charges
        ip_charge = 0
        if instance.public_ipv4:
            ip_charge = int(total_hours * pricing.ipv4_hourly_rate)
        
        total_charge = compute_charge + storage_charge + ip_charge
        
        return VPSBillingPeriodDB(
            instance_id=instance_id,
            owner_type=instance.owner_type,
            owner_user_id=instance.owner_user_id,
            owner_group_id=instance.owner_group_id,
            period_start=period_start,
            period_end=period_end,
            running_seconds=running_seconds,
            stopped_seconds=stopped_seconds,
            compute_charge=compute_charge,
            storage_charge=storage_charge,
            ip_charge=ip_charge,
            total_charge=total_charge,
        )
    
    async def process_billing_cycle(
        self,
        billing_time: datetime,
        session: AsyncSession,
    ):
        """
        Process billing for all active instances.
        Called hourly by scheduler.
        """
        # Get all active instances
        instances = await self._get_active_instances(session)
        
        for instance in instances:
            try:
                # Calculate charges for last hour
                period_end = billing_time
                period_start = billing_time - timedelta(hours=1)
                
                billing = await self.calculate_period_charges(
                    instance.id, period_start, period_end, session
                )
                
                if billing.total_charge > 0:
                    # Charge to ledger
                    tx = await self.bank.charge_vps_usage(
                        owner_type=billing.owner_type,
                        owner_id=billing.owner_user_id or billing.owner_group_id,
                        amount=billing.total_charge,
                        description=f"VPS: {instance.display_name} ({period_start} to {period_end})",
                        instance_id=instance.id,
                    )
                    
                    billing.ledger_transaction_id = tx.id
                    billing.charged_at = datetime.utcnow()
                
                billing.is_finalized = True
                session.add(billing)
                
                # Update instance last_billed_at
                instance.last_billed_at = billing_time
                
            except InsufficientFundsError:
                # Suspend instance for non-payment
                await self._suspend_instance(instance, "Insufficient funds", session)
            
            except Exception as e:
                logger.error(f"Billing failed for instance {instance.id}: {e}")
        
        await session.commit()
    
    async def _suspend_instance(
        self,
        instance: VPSInstanceDB,
        reason: str,
        session: AsyncSession,
    ):
        """Suspend instance for non-payment."""
        instance.is_suspended = True
        instance.suspension_reason = reason
        
        # Stop the instance in LXD
        await self.lxd.stop_instance(instance.lxd_name, force=True)
        
        # Notify owner
        await self.notifications.send_suspension_notice(
            instance, reason
        )
```

### 21.3 Usage API

```python
@vps_router.get("/billing/summary")
async def get_billing_summary(
    period: str = Query("current_month"),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> BillingSummary:
    """Get billing summary for user/groups."""
    # ...


@vps_router.get("/billing/instances/{instance_id}")
async def get_instance_billing(
    instance_id: int,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> InstanceBillingDetail:
    """Get detailed billing for an instance."""
    ensure_permission(user, "VPS_VIEW")
    # ...


@vps_router.get("/billing/history")
async def get_billing_history(
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[BillingPeriodSummary]:
    """Get billing history."""
    # ...


@vps_router.get("/billing/estimate")
async def estimate_monthly_cost(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> CostEstimate:
    """Estimate monthly cost based on current resources."""
    # ...
```

---

## Phase 22: Banking Ledger Integration

This phase integrates VPS billing with the existing TX.WTF banking ledger system.

### 22.1 Bank Integration

```python
# Integration with existing txwtf/core/bank.py

class VPSBankingIntegration:
    """
    Integrates VPS billing with TX.WTF banking ledger.
    """
    
    def __init__(self, bank_service):
        self.bank = bank_service
    
    async def check_balance(
        self,
        owner_type: InstanceOwnerType,
        owner_id: int,
        required_amount: int,
        session: AsyncSession,
    ) -> bool:
        """Check if owner has sufficient balance."""
        if owner_type == InstanceOwnerType.USER:
            balance = await self.bank.get_user_balance(owner_id, session)
        else:
            balance = await self.bank.get_group_balance(owner_id, session)
        
        return balance >= required_amount
    
    async def charge_vps_usage(
        self,
        owner_type: InstanceOwnerType,
        owner_id: int,
        amount: int,
        description: str,
        instance_id: int,
        session: AsyncSession,
    ) -> Transaction:
        """
        Charge VPS usage to owner's account.
        Creates a ledger transaction.
        """
        if owner_type == InstanceOwnerType.USER:
            account = await self.bank.get_user_account(owner_id, session)
        else:
            account = await self.bank.get_group_account(owner_id, session)
        
        # Check balance
        if account.balance < amount:
            raise InsufficientFundsError(
                f"Insufficient balance: {account.balance} < {amount}"
            )
        
        # Create transaction
        tx = await self.bank.create_transaction(
            from_account_id=account.id,
            to_account_id=self.bank.system_vps_account_id,
            amount=amount,
            transaction_type="vps_charge",
            description=description,
            metadata={
                "instance_id": instance_id,
                "owner_type": owner_type,
                "owner_id": owner_id,
            },
            session=session,
        )
        
        return tx
    
    async def refund_vps_charge(
        self,
        original_transaction_id: int,
        refund_amount: int,
        reason: str,
        session: AsyncSession,
    ) -> Transaction:
        """Issue refund for VPS charges."""
        original = await self.bank.get_transaction(original_transaction_id, session)
        
        tx = await self.bank.create_transaction(
            from_account_id=self.bank.system_vps_account_id,
            to_account_id=original.from_account_id,
            amount=refund_amount,
            transaction_type="vps_refund",
            description=f"Refund: {reason}",
            metadata={
                "original_transaction_id": original_transaction_id,
                "reason": reason,
            },
            session=session,
        )
        
        return tx
    
    async def get_vps_spending(
        self,
        owner_type: InstanceOwnerType,
        owner_id: int,
        start_date: datetime,
        end_date: datetime,
        session: AsyncSession,
    ) -> SpendingSummary:
        """Get VPS spending for a period."""
        if owner_type == InstanceOwnerType.USER:
            account = await self.bank.get_user_account(owner_id, session)
        else:
            account = await self.bank.get_group_account(owner_id, session)
        
        transactions = await self.bank.get_transactions(
            account_id=account.id,
            transaction_type="vps_charge",
            start_date=start_date,
            end_date=end_date,
            session=session,
        )
        
        return SpendingSummary(
            total=sum(tx.amount for tx in transactions),
            transaction_count=len(transactions),
            by_instance=self._group_by_instance(transactions),
            by_day=self._group_by_day(transactions),
        )


# VPS Billing Permission Codes
VPS_BILLING_VIEW = 1030          # View own billing
VPS_BILLING_ADMIN = 1031         # View all billing (admin)
VPS_PRICING_MANAGE = 1032        # Manage pricing config
VPS_QUOTA_MANAGE = 1033          # Manage quotas
```

### 22.2 Low Balance Handling

```python
class LowBalanceHandler:
    """
    Handles low balance situations for VPS billing.
    """
    
    async def check_and_warn(
        self,
        owner_type: InstanceOwnerType,
        owner_id: int,
        session: AsyncSession,
    ):
        """Check balance and send warnings if needed."""
        balance = await self.bank.get_balance(owner_type, owner_id, session)
        hourly_rate = await self._get_total_hourly_rate(owner_type, owner_id, session)
        
        hours_remaining = balance / hourly_rate if hourly_rate > 0 else float('inf')
        
        if hours_remaining < 24:
            await self.notifications.send_low_balance_warning(
                owner_type, owner_id,
                balance=balance,
                hourly_rate=hourly_rate,
                hours_remaining=hours_remaining,
            )
        
        if hours_remaining < 1:
            await self.notifications.send_imminent_suspension_warning(
                owner_type, owner_id,
                balance=balance,
            )
    
    async def handle_insufficient_funds(
        self,
        instance: VPSInstanceDB,
        session: AsyncSession,
    ):
        """Handle case where instance cannot be billed."""
        # Grace period check
        if instance.last_billed_at:
            hours_since_billing = (
                datetime.utcnow() - instance.last_billed_at
            ).total_seconds() / 3600
            
            if hours_since_billing < self.config.grace_period_hours:
                # Still in grace period
                return
        
        # Suspend instance
        await self.suspend_instance(instance, "Insufficient funds", session)
    
    async def reactivate_after_payment(
        self,
        owner_type: InstanceOwnerType,
        owner_id: int,
        session: AsyncSession,
    ):
        """Reactivate suspended instances after payment."""
        suspended = await self._get_suspended_instances(
            owner_type, owner_id, session
        )
        
        balance = await self.bank.get_balance(owner_type, owner_id, session)
        total_hourly = sum(i.hourly_rate for i in suspended)
        
        if balance < total_hourly:
            # Not enough to reactivate all
            return
        
        for instance in suspended:
            instance.is_suspended = False
            instance.suspension_reason = None
            await self.lxd.start_instance(instance.lxd_name)
            
            await self.notifications.send_reactivation_notice(instance)
```

---

# Part V: Data Center & Colocation

## Phase 23: Rack & Space Management

This phase implements the core data center infrastructure for managing rack space, allowing users and groups to rent U-space on a month-to-month or contract basis.

### 23.1 Data Center Models

```python
# txwtf/core/colocation.py

from enum import Enum
from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any
from datetime import datetime, date
from decimal import Decimal


class RackType(str, Enum):
    """Type of rack."""
    STANDARD_42U = "42u"
    STANDARD_48U = "48u"
    HALF_RACK = "half"
    QUARTER_RACK = "quarter"
    CUSTOM = "custom"


class LeaseType(str, Enum):
    """Type of colocation lease."""
    MONTH_TO_MONTH = "month_to_month"
    ANNUAL = "annual"
    MULTI_YEAR = "multi_year"
    CUSTOM = "custom"


class UnitStatus(str, Enum):
    """Status of a rack unit."""
    AVAILABLE = "available"
    RESERVED = "reserved"
    OCCUPIED = "occupied"
    MAINTENANCE = "maintenance"
    BLOCKED = "blocked"  # Blocked for airflow, PDU, etc.


class DataCenterDB(SQLModel, table=True):
    """
    Represents a data center facility.
    A data center contains multiple rooms/halls with racks.
    """
    __tablename__ = "datacenter"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    code: str = Field(unique=True, index=True)  # e.g., "DC1", "NYC1"
    name: str  # "TX.WTF Primary Data Center"
    
    # Location
    address: str
    city: str
    state: str
    country: str = "US"
    postal_code: str
    
    # Facility info
    tier_level: int = 3  # Tier 1-4
    total_power_kw: int = 0
    total_bandwidth_gbps: int = 0
    
    # Status
    is_active: bool = True
    accepts_new_customers: bool = True
    
    # Contact
    noc_email: str
    noc_phone: str
    
    created_at: datetime = Field(default_factory=datetime.utcnow)


class RackRowDB(SQLModel, table=True):
    """
    A row of racks within a data center.
    """
    __tablename__ = "rack_row"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    datacenter_id: int = Field(foreign_key="datacenter.id", index=True)
    
    name: str  # "Row A", "Row 1"
    description: str = ""
    
    # Power info for the row
    power_circuit: str = ""  # "A-side", "B-side"
    max_power_kw: int = 0
    
    created_at: datetime = Field(default_factory=datetime.utcnow)


class RackDB(SQLModel, table=True):
    """
    Represents a physical rack in the data center.
    """
    __tablename__ = "rack"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    datacenter_id: int = Field(foreign_key="datacenter.id", index=True)
    row_id: Optional[int] = Field(foreign_key="rack_row.id", index=True)
    
    # Identification
    name: str = Field(index=True)  # "A01", "R1-05"
    rack_type: RackType = RackType.STANDARD_42U
    total_units: int = 42
    
    # Physical location
    row_position: int = 0  # Position in the row
    floor: str = ""
    zone: str = ""  # "Hot aisle", "Cold aisle"
    
    # Power
    power_circuits: int = 2  # Number of power circuits (A+B)
    power_amps_per_circuit: int = 30  # 30A typical
    power_voltage: int = 208  # 208V or 120V
    max_power_kw: float = 0  # Calculated or set
    
    # Network
    network_ports_available: int = 2
    uplink_speed_gbps: int = 10
    
    # Status
    is_active: bool = True
    accepts_new_equipment: bool = True
    
    # Notes
    notes: str = ""
    
    created_at: datetime = Field(default_factory=datetime.utcnow)


class RackUnitDB(SQLModel, table=True):
    """
    Individual rack unit (1U slot) within a rack.
    Tracks availability and assignments.
    """
    __tablename__ = "rack_unit"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    rack_id: int = Field(foreign_key="rack.id", index=True)
    unit_number: int  # 1-42, bottom to top
    
    status: UnitStatus = UnitStatus.AVAILABLE
    
    # Assignment (if occupied/reserved)
    lease_id: Optional[int] = Field(default=None, foreign_key="colo_lease.id")
    equipment_id: Optional[int] = Field(default=None, foreign_key="colo_equipment.id")
    
    # Blocked units (for PDUs, cable management, etc.)
    blocked_reason: Optional[str] = None
    
    # Composite unique constraint
    __table_args__ = (
        UniqueConstraint("rack_id", "unit_number", name="uq_rack_unit"),
    )


class ColoLeaseDB(SQLModel, table=True):
    """
    Colocation lease agreement for rack space.
    """
    __tablename__ = "colo_lease"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    lease_number: str = Field(unique=True, index=True)  # "COLO-2026-001"
    
    # Customer
    owner_type: str  # "user" or "group"
    owner_user_id: Optional[int] = Field(default=None, index=True)
    owner_group_id: Optional[int] = Field(default=None, index=True)
    
    # Location
    datacenter_id: int = Field(foreign_key="datacenter.id")
    
    # Lease terms
    lease_type: LeaseType = LeaseType.MONTH_TO_MONTH
    start_date: date
    end_date: Optional[date] = None  # None for month-to-month
    auto_renew: bool = True
    
    # Space allocation
    units_leased: int = 1  # Total U count
    
    # Base pricing (monthly)
    price_per_unit: int = 0  # Per U per month
    base_monthly_price: int = 0  # Calculated: units * price_per_unit
    
    # Included resources
    included_power_kw: float = 0.5  # Base power included
    included_bandwidth_mbps: int = 100  # Base bandwidth included
    included_ipv4_count: int = 1
    included_ipv6_count: int = 4
    
    # Status
    status: str = "active"  # active, suspended, terminated, pending
    suspension_reason: Optional[str] = None
    
    # Billing
    billing_day: int = 1  # Day of month to bill
    last_billed_date: Optional[date] = None
    next_billing_date: Optional[date] = None
    
    # Contract
    contract_document_url: Optional[str] = None
    signed_at: Optional[datetime] = None
    
    # Timestamps
    created_at: datetime = Field(default_factory=datetime.utcnow)
    created_by_user_id: int
    terminated_at: Optional[datetime] = None
    terminated_by_user_id: Optional[int] = None
    termination_reason: Optional[str] = None


class ColoLeaseUnitDB(SQLModel, table=True):
    """
    Maps specific rack units to a lease.
    Allows non-contiguous U assignments.
    """
    __tablename__ = "colo_lease_unit"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    lease_id: int = Field(foreign_key="colo_lease.id", index=True)
    rack_id: int = Field(foreign_key="rack.id")
    unit_number: int
    
    assigned_at: datetime = Field(default_factory=datetime.utcnow)
```

### 23.2 Rack Management API

```python
# txwtf/api/colocation.py

from fastapi import APIRouter, Depends, HTTPException, Query
from typing import List, Optional

colo_router = APIRouter(prefix="/colocation", tags=["Colocation"])


# ==================== Data Center & Rack Viewing ====================

@colo_router.get("/datacenters")
async def list_datacenters(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[DataCenterInfo]:
    """List available data centers."""
    # Public info for all, detailed for customers
    # ...


@colo_router.get("/datacenters/{dc_code}")
async def get_datacenter(
    dc_code: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> DataCenterDetail:
    """Get data center details."""
    # ...


@colo_router.get("/datacenters/{dc_code}/racks")
async def list_racks(
    dc_code: str,
    available_only: bool = Query(False),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[RackSummary]:
    """List racks in a data center."""
    ensure_permission(user, "COLO_VIEW")
    # ...


@colo_router.get("/racks/{rack_id}")
async def get_rack(
    rack_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> RackDetail:
    """Get rack details including unit availability."""
    ensure_permission(user, "COLO_VIEW")
    # ...


@colo_router.get("/racks/{rack_id}/visualization")
async def get_rack_visualization(
    rack_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> RackVisualization:
    """
    Get rack visualization data for UI rendering.
    Shows all units with status, equipment, and ownership.
    User sees their own equipment details, others as "occupied".
    """
    ensure_permission(user, "COLO_VIEW")
    # ...


# ==================== Lease Management ====================

@colo_router.get("/leases")
async def list_my_leases(
    include_terminated: bool = Query(False),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[ColoLeaseSummary]:
    """List user's/group's colocation leases."""
    # ...


@colo_router.get("/leases/{lease_id}")
async def get_lease(
    lease_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> ColoLeaseDetail:
    """Get lease details including assigned units and equipment."""
    ensure_permission(user, "COLO_VIEW")
    # Verify ownership
    # ...


@colo_router.post("/leases/request")
async def request_space(
    request: SpaceRequestForm,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> SpaceRequestResult:
    """
    Request new rack space.
    
    Request body:
    - datacenter_code: str
    - units_requested: int
    - preferred_rack_id: Optional[int]
    - preferred_unit_start: Optional[int] (for contiguous)
    - lease_type: LeaseType
    - power_package_id: Optional[int]
    - bandwidth_package_id: Optional[int]
    - owner_type: "user" | "group"
    - owner_group_id: Optional[int]
    - notes: str
    
    Returns quote and pending request, or immediate approval for auto-approve cases.
    """
    ensure_permission(user, "COLO_REQUEST")
    # Check availability
    # Calculate pricing
    # Create pending request or auto-approve
    # ...


@colo_router.post("/leases/{lease_id}/add-units")
async def request_additional_units(
    lease_id: int,
    request: AddUnitsRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> AddUnitsResult:
    """
    Request additional rack units for existing lease.
    
    Request body:
    - units_count: int
    - preferred_rack_id: Optional[int] (same rack preferred)
    - contiguous: bool (require contiguous space)
    """
    ensure_permission(user, "COLO_MODIFY")
    # Verify lease ownership
    # Check availability
    # Update pricing
    # ...


@colo_router.post("/leases/{lease_id}/release-units")
async def release_units(
    lease_id: int,
    request: ReleaseUnitsRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> ReleaseUnitsResult:
    """
    Release rack units from lease.
    Equipment must be removed first.
    
    Request body:
    - unit_ids: List[int] (specific units to release)
    """
    ensure_permission(user, "COLO_MODIFY")
    # Verify no equipment in units
    # Update pricing
    # ...


@colo_router.post("/leases/{lease_id}/terminate")
async def terminate_lease(
    lease_id: int,
    request: TerminateLeaseRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> TerminationResult:
    """
    Request lease termination.
    
    Request body:
    - termination_date: date (must meet notice requirements)
    - reason: str
    - remove_equipment_by: date
    """
    ensure_permission(user, "COLO_MODIFY")
    # Check contract terms
    # Schedule termination
    # ...


# ==================== Admin Endpoints ====================

@colo_router.get("/admin/leases")
async def list_all_leases(
    datacenter_code: Optional[str] = None,
    status: Optional[str] = None,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[ColoLeaseSummary]:
    """List all leases (admin)."""
    ensure_permission(user, "COLO_ADMIN")
    # ...


@colo_router.post("/admin/leases/{lease_id}/approve")
async def approve_lease_request(
    lease_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> ColoLeaseDetail:
    """Approve pending lease request."""
    ensure_permission(user, "COLO_ADMIN")
    # ...


@colo_router.post("/admin/racks")
async def create_rack(
    request: CreateRackRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> RackDetail:
    """Create a new rack (admin)."""
    ensure_permission(user, "COLO_ADMIN")
    # Create rack
    # Initialize all units as available
    # ...


@colo_router.put("/admin/racks/{rack_id}")
async def update_rack(
    rack_id: int,
    request: UpdateRackRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> RackDetail:
    """Update rack configuration."""
    ensure_permission(user, "COLO_ADMIN")
    # ...
```

---

## Phase 24: Physical Hardware Management

This phase allows users to register and manage their physical hardware within leased rack space.

### 24.1 Equipment Models

```python
class EquipmentType(str, Enum):
    """Type of colocation equipment."""
    SERVER = "server"
    STORAGE = "storage"
    NETWORK_SWITCH = "network_switch"
    ROUTER = "router"
    FIREWALL = "firewall"
    PDU = "pdu"
    UPS = "ups"
    KVM = "kvm"
    OTHER = "other"


class EquipmentStatus(str, Enum):
    """Status of equipment."""
    PENDING_INSTALL = "pending_install"
    INSTALLED = "installed"
    POWERED_ON = "powered_on"
    POWERED_OFF = "powered_off"
    MAINTENANCE = "maintenance"
    DECOMMISSIONED = "decommissioned"
    PENDING_REMOVAL = "pending_removal"


class ColoEquipmentDB(SQLModel, table=True):
    """
    Physical equipment installed in rack space.
    """
    __tablename__ = "colo_equipment"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    lease_id: int = Field(foreign_key="colo_lease.id", index=True)
    
    # Identification
    name: str = Field(index=True)  # User-defined name
    hostname: Optional[str] = None  # FQDN if network-connected
    asset_tag: Optional[str] = None  # Physical asset tag
    serial_number: Optional[str] = None
    
    # Type and specs
    equipment_type: EquipmentType = EquipmentType.SERVER
    manufacturer: Optional[str] = None
    model: Optional[str] = None
    
    # Physical
    height_units: int = 1  # Height in U
    depth_inches: Optional[int] = None
    weight_lbs: Optional[float] = None
    
    # Power
    power_supplies: int = 1
    power_watts_per_psu: int = 0
    power_redundancy: str = "single"  # single, 1+1, 2+1
    estimated_power_draw: int = 0  # Actual estimated draw in watts
    
    # Network
    network_ports: int = 0
    management_ip: Optional[str] = None
    
    # Location (filled when installed)
    rack_id: Optional[int] = Field(default=None, foreign_key="rack.id")
    unit_start: Optional[int] = None  # Bottom U of equipment
    unit_end: Optional[int] = None  # Top U of equipment
    
    # Status
    status: EquipmentStatus = EquipmentStatus.PENDING_INSTALL
    
    # Install tracking
    install_requested_at: Optional[datetime] = None
    install_scheduled_at: Optional[datetime] = None
    installed_at: Optional[datetime] = None
    installed_by: Optional[str] = None  # Tech name
    
    # Remote access
    ipmi_ip: Optional[str] = None
    ipmi_username: Optional[str] = None
    ipmi_password_encrypted: Optional[str] = None  # Encrypted
    
    # Notes
    notes: str = ""
    
    # FreeIPA integration
    freeipa_enrolled: bool = False
    freeipa_hostname: Optional[str] = None
    
    # Timestamps
    created_at: datetime = Field(default_factory=datetime.utcnow)
    created_by_user_id: int
    updated_at: datetime = Field(default_factory=datetime.utcnow)


class EquipmentNetworkPortDB(SQLModel, table=True):
    """
    Network port configuration for equipment.
    """
    __tablename__ = "colo_equipment_port"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    equipment_id: int = Field(foreign_key="colo_equipment.id", index=True)
    
    port_name: str  # "eth0", "NIC1", "MGMT"
    port_type: str = "ethernet"  # ethernet, fiber, management
    speed_gbps: int = 1
    
    # Connection
    switch_port: Optional[str] = None  # e.g., "SW01:Gi1/0/24"
    vlan_id: Optional[int] = None
    
    # IP assignment
    ip_assignment_id: Optional[int] = Field(
        default=None, foreign_key="colo_ip_assignment.id"
    )
    
    mac_address: Optional[str] = None
    
    is_active: bool = True
    notes: str = ""


class RemoteHandsRequestDB(SQLModel, table=True):
    """
    Remote hands service requests.
    """
    __tablename__ = "colo_remote_hands"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    lease_id: int = Field(foreign_key="colo_lease.id", index=True)
    equipment_id: Optional[int] = Field(default=None, foreign_key="colo_equipment.id")
    
    # Request details
    request_type: str  # "install", "reboot", "cable", "visual_check", "other"
    description: str
    priority: str = "normal"  # low, normal, high, emergency
    
    # Scheduling
    requested_at: datetime = Field(default_factory=datetime.utcnow)
    requested_by_user_id: int
    scheduled_at: Optional[datetime] = None
    
    # Execution
    status: str = "pending"  # pending, scheduled, in_progress, completed, cancelled
    assigned_to: Optional[str] = None  # Tech name
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    completion_notes: Optional[str] = None
    
    # Billing
    estimated_minutes: int = 15
    actual_minutes: Optional[int] = None
    is_billable: bool = True
    billed_amount: Optional[int] = None
```

### 24.2 Equipment Management API

```python
# ==================== Equipment CRUD ====================

@colo_router.get("/equipment")
async def list_my_equipment(
    lease_id: Optional[int] = None,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[EquipmentSummary]:
    """List user's equipment across all leases or specific lease."""
    # ...


@colo_router.get("/equipment/{equipment_id}")
async def get_equipment(
    equipment_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> EquipmentDetail:
    """Get equipment details including location and network config."""
    ensure_permission(user, "COLO_VIEW")
    # Verify ownership via lease
    # ...


@colo_router.post("/equipment")
async def register_equipment(
    request: RegisterEquipmentRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> EquipmentDetail:
    """
    Register new equipment for installation.
    
    Request body:
    - lease_id: int
    - name: str
    - equipment_type: EquipmentType
    - height_units: int
    - manufacturer: Optional[str]
    - model: Optional[str]
    - serial_number: Optional[str]
    - power_supplies: int
    - power_watts_per_psu: int
    - network_ports: int
    - preferred_unit_start: Optional[int] (preferred location)
    - notes: str
    """
    ensure_permission(user, "COLO_EQUIPMENT_MANAGE")
    # Verify lease ownership
    # Check available space
    # Create equipment record
    # ...


@colo_router.put("/equipment/{equipment_id}")
async def update_equipment(
    equipment_id: int,
    request: UpdateEquipmentRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> EquipmentDetail:
    """Update equipment information."""
    ensure_permission(user, "COLO_EQUIPMENT_MANAGE")
    # ...


@colo_router.delete("/equipment/{equipment_id}")
async def remove_equipment(
    equipment_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> OperationResult:
    """
    Mark equipment for removal.
    Creates remote hands request for physical removal.
    """
    ensure_permission(user, "COLO_EQUIPMENT_MANAGE")
    # ...


# ==================== Equipment Location ====================

@colo_router.get("/equipment/{equipment_id}/location")
async def get_equipment_location(
    equipment_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> EquipmentLocation:
    """
    Get equipment location information.
    
    Returns:
    - datacenter_code: str
    - datacenter_name: str
    - rack_name: str
    - rack_row: str
    - unit_start: int
    - unit_end: int
    - unit_range: str (e.g., "U15-U17")
    """
    ensure_permission(user, "COLO_VIEW")
    # ...


@colo_router.post("/equipment/{equipment_id}/move")
async def request_equipment_move(
    equipment_id: int,
    request: MoveEquipmentRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> RemoteHandsRequestInfo:
    """
    Request equipment be moved to different location.
    Creates remote hands request.
    
    Request body:
    - target_rack_id: Optional[int]
    - target_unit_start: Optional[int]
    - preferred_date: Optional[date]
    - notes: str
    """
    ensure_permission(user, "COLO_EQUIPMENT_MANAGE")
    # ...


# ==================== Equipment Power Control ====================

@colo_router.post("/equipment/{equipment_id}/power")
async def control_equipment_power(
    equipment_id: int,
    action: str = Query(..., regex="^(on|off|cycle)$"),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> PowerControlResult:
    """
    Control equipment power via IPMI if configured.
    Falls back to remote hands request if no IPMI.
    """
    ensure_permission(user, "COLO_EQUIPMENT_CONTROL")
    # Try IPMI first
    # Otherwise create remote hands request
    # ...


# ==================== Remote Hands ====================

@colo_router.get("/remote-hands")
async def list_remote_hands_requests(
    lease_id: Optional[int] = None,
    status: Optional[str] = None,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[RemoteHandsRequestInfo]:
    """List remote hands requests."""
    # ...


@colo_router.post("/remote-hands")
async def create_remote_hands_request(
    request: CreateRemoteHandsRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> RemoteHandsRequestInfo:
    """
    Create a remote hands service request.
    
    Request body:
    - lease_id: int
    - equipment_id: Optional[int]
    - request_type: str
    - description: str
    - priority: str
    - preferred_time: Optional[datetime]
    """
    ensure_permission(user, "COLO_REMOTE_HANDS")
    # Create request
    # Notify NOC
    # ...


@colo_router.post("/remote-hands/{request_id}/cancel")
async def cancel_remote_hands_request(
    request_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> OperationResult:
    """Cancel a pending remote hands request."""
    ensure_permission(user, "COLO_REMOTE_HANDS")
    # ...
```

---

## Phase 25: Colocation Networking & IPs

This phase handles IP address assignment and network configuration for colocation equipment.

### 25.1 Colocation IP Models

```python
class ColoIPBlockDB(SQLModel, table=True):
    """
    IP address blocks available for colocation.
    Managed by admins, allocated to leases.
    """
    __tablename__ = "colo_ip_block"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    datacenter_id: int = Field(foreign_key="datacenter.id", index=True)
    
    # Block definition
    network: str  # "203.0.113.0/24"
    prefix_length: int  # 24
    gateway: str
    ip_version: int = 4
    
    # Allocation
    total_ips: int
    available_ips: int
    
    # Type
    block_type: str = "public"  # public, private, management
    
    # Pricing
    is_billable: bool = True
    price_per_ip_monthly: int = 0
    
    is_active: bool = True
    notes: str = ""
    
    created_at: datetime = Field(default_factory=datetime.utcnow)


class ColoIPAssignmentDB(SQLModel, table=True):
    """
    Individual IP address or range assignment to a lease.
    """
    __tablename__ = "colo_ip_assignment"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    block_id: int = Field(foreign_key="colo_ip_block.id", index=True)
    lease_id: int = Field(foreign_key="colo_lease.id", index=True)
    
    # Assignment type
    assignment_type: str = "single"  # single, range, subnet
    
    # For single IP
    ip_address: Optional[str] = None
    
    # For range
    ip_start: Optional[str] = None
    ip_end: Optional[str] = None
    ip_count: int = 1
    
    # For subnet delegation
    delegated_prefix: Optional[str] = None  # e.g., "203.0.113.128/26"
    delegated_prefix_length: Optional[int] = None
    
    # Usage
    purpose: str = ""  # User description
    assigned_to_equipment_id: Optional[int] = Field(
        default=None, foreign_key="colo_equipment.id"
    )
    
    # DNS
    ptr_record: Optional[str] = None
    auto_ptr: bool = True  # Auto-create PTR based on hostname
    
    # Billing
    is_billable: bool = True
    monthly_rate: int = 0
    is_included_in_lease: bool = False  # True if part of base package
    
    # Status
    is_active: bool = True
    
    created_at: datetime = Field(default_factory=datetime.utcnow)
    created_by_user_id: int


class ColoVLANDB(SQLModel, table=True):
    """
    VLAN assignments for colocation customers.
    """
    __tablename__ = "colo_vlan"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    datacenter_id: int = Field(foreign_key="datacenter.id", index=True)
    
    vlan_id: int  # 802.1Q VLAN ID (1-4094)
    name: str
    description: str = ""
    
    # Assignment
    lease_id: Optional[int] = Field(default=None, foreign_key="colo_lease.id")
    
    # Network
    ipv4_subnet: Optional[str] = None
    ipv4_gateway: Optional[str] = None
    ipv6_subnet: Optional[str] = None
    
    vlan_type: str = "customer"  # customer, management, interconnect
    
    is_active: bool = True
    created_at: datetime = Field(default_factory=datetime.utcnow)
```

### 25.2 Colocation IP API

```python
# ==================== IP Management ====================

@colo_router.get("/leases/{lease_id}/ips")
async def list_lease_ips(
    lease_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[ColoIPAssignment]:
    """List all IP assignments for a lease."""
    ensure_permission(user, "COLO_VIEW")
    # Verify lease ownership
    # ...


@colo_router.post("/leases/{lease_id}/ips/request")
async def request_ip_addresses(
    lease_id: int,
    request: RequestIPsForm,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> IPRequestResult:
    """
    Request additional IP addresses.
    
    Request body:
    - ip_version: 4 | 6
    - count: int (for individual IPs)
    - request_type: "single" | "range" | "subnet"
    - prefix_length: Optional[int] (for subnet request, e.g., 29)
    - justification: str (required for large requests)
    """
    ensure_permission(user, "COLO_IP_REQUEST")
    # Check available IPs
    # Check limits
    # Auto-approve small requests, queue large ones
    # ...


@colo_router.post("/leases/{lease_id}/ips/{assignment_id}/release")
async def release_ip(
    lease_id: int,
    assignment_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> OperationResult:
    """Release an IP assignment back to the pool."""
    ensure_permission(user, "COLO_IP_REQUEST")
    # Verify not in use by equipment
    # ...


@colo_router.put("/leases/{lease_id}/ips/{assignment_id}")
async def update_ip_assignment(
    lease_id: int,
    assignment_id: int,
    request: UpdateIPRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> ColoIPAssignment:
    """
    Update IP assignment (purpose, PTR, equipment assignment).
    
    Request body:
    - purpose: Optional[str]
    - ptr_record: Optional[str]
    - equipment_id: Optional[int]
    """
    ensure_permission(user, "COLO_IP_REQUEST")
    # Update PTR in FreeIPA DNS
    # ...


@colo_router.post("/leases/{lease_id}/ips/{assignment_id}/attach")
async def attach_ip_to_equipment(
    lease_id: int,
    assignment_id: int,
    equipment_id: int,
    port_name: Optional[str] = None,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> OperationResult:
    """Attach an IP to specific equipment and optionally a port."""
    ensure_permission(user, "COLO_IP_REQUEST")
    # ...


@colo_router.post("/leases/{lease_id}/ips/{assignment_id}/detach")
async def detach_ip_from_equipment(
    lease_id: int,
    assignment_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> OperationResult:
    """Detach IP from equipment (keeps assignment)."""
    ensure_permission(user, "COLO_IP_REQUEST")
    # ...


# ==================== VLAN Management ====================

@colo_router.get("/leases/{lease_id}/vlans")
async def list_lease_vlans(
    lease_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[ColoVLAN]:
    """List VLANs assigned to a lease."""
    ensure_permission(user, "COLO_VIEW")
    # ...


@colo_router.post("/leases/{lease_id}/vlans/request")
async def request_vlan(
    lease_id: int,
    request: RequestVLANForm,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> VLANRequestResult:
    """
    Request a private VLAN.
    
    Request body:
    - name: str
    - description: str
    - ipv4_subnet: Optional[str] (private range)
    """
    ensure_permission(user, "COLO_NETWORK_MANAGE")
    # ...
```

---

## Phase 26: Power & Bandwidth Packages

This phase implements configurable power and bandwidth upgrades for colocation leases.

### 26.1 Package Models

```python
class PowerPackageDB(SQLModel, table=True):
    """
    Power upgrade packages.
    """
    __tablename__ = "colo_power_package"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    datacenter_id: int = Field(foreign_key="datacenter.id", index=True)
    
    name: str  # "Standard", "High Density", "High Power"
    description: str = ""
    
    # Power specs
    power_kw: float  # Total power allocation
    circuit_amps: int  # Per circuit
    circuit_voltage: int = 208
    circuits_included: int = 2  # A+B typically
    redundancy: str = "2N"  # N, N+1, 2N
    
    # Pricing
    monthly_rate: int = 0
    overage_rate_per_kwh: int = 0  # If metered
    
    is_active: bool = True
    is_default: bool = False
    sort_order: int = 0


class BandwidthPackageDB(SQLModel, table=True):
    """
    Bandwidth/connectivity packages.
    """
    __tablename__ = "colo_bandwidth_package"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    datacenter_id: int = Field(foreign_key="datacenter.id", index=True)
    
    name: str  # "100 Mbps Shared", "1 Gbps Dedicated", "10 Gbps"
    description: str = ""
    
    # Bandwidth specs
    bandwidth_type: str = "shared"  # shared, dedicated, burstable
    committed_rate_mbps: int  # Committed/guaranteed rate
    burst_rate_mbps: Optional[int] = None  # Burst capability
    
    # Ports
    ports_included: int = 1
    port_speed_gbps: int = 1
    
    # Transfer limits
    transfer_included_tb: Optional[float] = None  # None = unlimited
    overage_rate_per_tb: int = 0
    
    # Pricing
    monthly_rate: int = 0
    
    is_active: bool = True
    is_default: bool = False
    sort_order: int = 0


class LeasePackageDB(SQLModel, table=True):
    """
    Tracks which packages are assigned to a lease.
    """
    __tablename__ = "colo_lease_package"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    lease_id: int = Field(foreign_key="colo_lease.id", index=True)
    
    # Package references
    power_package_id: Optional[int] = Field(
        default=None, foreign_key="colo_power_package.id"
    )
    bandwidth_package_id: Optional[int] = Field(
        default=None, foreign_key="colo_bandwidth_package.id"
    )
    
    # Additional ports
    additional_network_ports: int = 0
    additional_port_monthly_rate: int = 0
    
    # Effective dates
    effective_from: date
    effective_until: Optional[date] = None
    
    created_at: datetime = Field(default_factory=datetime.utcnow)


class PowerUsageDB(SQLModel, table=True):
    """
    Power usage tracking (if metered).
    """
    __tablename__ = "colo_power_usage"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    lease_id: int = Field(foreign_key="colo_lease.id", index=True)
    
    period_start: datetime
    period_end: datetime
    
    kwh_used: float
    peak_kw: float
    average_kw: float
    
    recorded_at: datetime = Field(default_factory=datetime.utcnow)


class BandwidthUsageDB(SQLModel, table=True):
    """
    Bandwidth usage tracking.
    """
    __tablename__ = "colo_bandwidth_usage"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    lease_id: int = Field(foreign_key="colo_lease.id", index=True)
    
    period_start: datetime
    period_end: datetime
    
    inbound_bytes: int
    outbound_bytes: int
    total_bytes: int
    
    peak_inbound_mbps: float
    peak_outbound_mbps: float
    percentile_95_mbps: float  # 95th percentile billing
    
    recorded_at: datetime = Field(default_factory=datetime.utcnow)
```

### 26.2 Package API

```python
# ==================== Package Viewing ====================

@colo_router.get("/packages/power")
async def list_power_packages(
    datacenter_code: Optional[str] = None,
    session: AsyncSession = Depends(get_session),
) -> List[PowerPackage]:
    """List available power packages."""
    # ...


@colo_router.get("/packages/bandwidth")
async def list_bandwidth_packages(
    datacenter_code: Optional[str] = None,
    session: AsyncSession = Depends(get_session),
) -> List[BandwidthPackage]:
    """List available bandwidth packages."""
    # ...


# ==================== Lease Package Management ====================

@colo_router.get("/leases/{lease_id}/packages")
async def get_lease_packages(
    lease_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> LeasePackageInfo:
    """Get current power and bandwidth packages for lease."""
    ensure_permission(user, "COLO_VIEW")
    # ...


@colo_router.post("/leases/{lease_id}/packages/upgrade")
async def upgrade_package(
    lease_id: int,
    request: UpgradePackageRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> PackageChangeResult:
    """
    Upgrade power or bandwidth package.
    
    Request body:
    - power_package_id: Optional[int]
    - bandwidth_package_id: Optional[int]
    - additional_ports: Optional[int]
    - effective_date: Optional[date] (default: next billing cycle)
    """
    ensure_permission(user, "COLO_MODIFY")
    # Calculate prorated charges
    # Schedule change
    # ...


@colo_router.post("/leases/{lease_id}/packages/downgrade")
async def downgrade_package(
    lease_id: int,
    request: DowngradePackageRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> PackageChangeResult:
    """
    Downgrade power or bandwidth package.
    May require notice period per contract terms.
    """
    ensure_permission(user, "COLO_MODIFY")
    # ...


# ==================== Usage Viewing ====================

@colo_router.get("/leases/{lease_id}/usage/power")
async def get_power_usage(
    lease_id: int,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> PowerUsageReport:
    """Get power usage history and current readings."""
    ensure_permission(user, "COLO_VIEW")
    # ...


@colo_router.get("/leases/{lease_id}/usage/bandwidth")
async def get_bandwidth_usage(
    lease_id: int,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> BandwidthUsageReport:
    """Get bandwidth usage history and current 95th percentile."""
    ensure_permission(user, "COLO_VIEW")
    # ...


# ==================== Admin Package Management ====================

@colo_router.post("/admin/packages/power")
async def create_power_package(
    request: CreatePowerPackageRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> PowerPackage:
    """Create a new power package (admin)."""
    ensure_permission(user, "COLO_ADMIN")
    # ...


@colo_router.post("/admin/packages/bandwidth")
async def create_bandwidth_package(
    request: CreateBandwidthPackageRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> BandwidthPackage:
    """Create a new bandwidth package (admin)."""
    ensure_permission(user, "COLO_ADMIN")
    # ...
```

---

## Phase 27: Colocation Billing

This phase integrates colocation billing with the banking ledger.

### 27.1 Colocation Billing Models

```python
class ColoBillingPeriodDB(SQLModel, table=True):
    """
    Monthly billing period for a colocation lease.
    """
    __tablename__ = "colo_billing_period"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    lease_id: int = Field(foreign_key="colo_lease.id", index=True)
    
    period_start: date
    period_end: date
    
    # Base charges
    space_charge: int = 0  # U-space rental
    power_charge: int = 0  # Power package
    bandwidth_charge: int = 0  # Bandwidth package
    
    # Usage charges
    power_overage_charge: int = 0
    bandwidth_overage_charge: int = 0
    
    # IP charges
    ip_charge: int = 0  # Additional IPs beyond included
    
    # Service charges
    remote_hands_charge: int = 0
    other_charges: int = 0
    
    # Totals
    subtotal: int = 0
    tax: int = 0
    total: int = 0
    
    # Credits/adjustments
    credits_applied: int = 0
    adjustment_notes: str = ""
    
    # Payment
    status: str = "pending"  # pending, invoiced, paid, overdue, void
    invoiced_at: Optional[datetime] = None
    invoice_number: Optional[str] = None
    paid_at: Optional[datetime] = None
    ledger_transaction_id: Optional[int] = None
    
    created_at: datetime = Field(default_factory=datetime.utcnow)


class ColoPricingConfigDB(SQLModel, table=True):
    """
    Base pricing configuration for colocation.
    """
    __tablename__ = "colo_pricing_config"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    datacenter_id: int = Field(foreign_key="datacenter.id", index=True)
    
    name: str = "default"
    
    # Space pricing (per U per month)
    price_per_u_monthly: int = 5000  # $50/U/month in cents
    
    # Volume discounts
    discount_10u_percent: float = 5.0
    discount_20u_percent: float = 10.0
    discount_full_rack_percent: float = 20.0
    
    # Contract discounts
    discount_annual_percent: float = 10.0
    discount_multi_year_percent: float = 15.0
    
    # IP pricing (per IP per month)
    ipv4_price_monthly: int = 300  # $3/IP/month
    ipv6_block_price_monthly: int = 0  # Often free
    
    # Remote hands
    remote_hands_rate_per_15min: int = 2500  # $25/15min
    remote_hands_emergency_multiplier: float = 2.0
    
    # Setup fees
    setup_fee_per_u: int = 5000
    setup_fee_waived_annual: bool = True
    
    effective_from: date
    is_active: bool = True
    
    created_at: datetime = Field(default_factory=datetime.utcnow)
```

### 27.2 Colocation Billing Service

```python
class ColoBillingService:
    """
    Handles colocation billing and ledger integration.
    """
    
    async def generate_monthly_invoice(
        self,
        lease: ColoLeaseDB,
        period_start: date,
        period_end: date,
        session: AsyncSession,
    ) -> ColoBillingPeriodDB:
        """Generate monthly invoice for a lease."""
        pricing = await self._get_pricing(lease.datacenter_id, session)
        packages = await self._get_lease_packages(lease.id, session)
        
        # Calculate space charge
        space_charge = lease.units_leased * pricing.price_per_u_monthly
        space_charge = self._apply_volume_discount(
            space_charge, lease.units_leased, pricing
        )
        space_charge = self._apply_contract_discount(
            space_charge, lease.lease_type, pricing
        )
        
        # Calculate power charge
        power_package = await self._get_power_package(packages.power_package_id, session)
        power_charge = power_package.monthly_rate if power_package else 0
        
        # Calculate power overage
        power_usage = await self._get_power_usage(lease.id, period_start, period_end, session)
        power_overage = self._calculate_power_overage(power_usage, power_package, pricing)
        
        # Calculate bandwidth charge
        bw_package = await self._get_bandwidth_package(packages.bandwidth_package_id, session)
        bandwidth_charge = bw_package.monthly_rate if bw_package else 0
        
        # Calculate bandwidth overage (95th percentile)
        bw_usage = await self._get_bandwidth_usage(lease.id, period_start, period_end, session)
        bandwidth_overage = self._calculate_bandwidth_overage(bw_usage, bw_package)
        
        # Calculate IP charges
        ip_assignments = await self._get_billable_ips(lease.id, session)
        ip_charge = sum(ip.monthly_rate for ip in ip_assignments if ip.is_billable)
        
        # Calculate remote hands charges
        remote_hands = await self._get_remote_hands_charges(
            lease.id, period_start, period_end, session
        )
        remote_hands_charge = sum(rh.billed_amount or 0 for rh in remote_hands)
        
        # Create billing record
        billing = ColoBillingPeriodDB(
            lease_id=lease.id,
            period_start=period_start,
            period_end=period_end,
            space_charge=space_charge,
            power_charge=power_charge,
            power_overage_charge=power_overage,
            bandwidth_charge=bandwidth_charge,
            bandwidth_overage_charge=bandwidth_overage,
            ip_charge=ip_charge,
            remote_hands_charge=remote_hands_charge,
        )
        
        billing.subtotal = (
            billing.space_charge +
            billing.power_charge +
            billing.power_overage_charge +
            billing.bandwidth_charge +
            billing.bandwidth_overage_charge +
            billing.ip_charge +
            billing.remote_hands_charge
        )
        
        billing.total = billing.subtotal + billing.tax - billing.credits_applied
        
        session.add(billing)
        return billing
    
    async def charge_to_ledger(
        self,
        billing: ColoBillingPeriodDB,
        session: AsyncSession,
    ) -> bool:
        """Charge colocation invoice to banking ledger."""
        lease = await self._get_lease(billing.lease_id, session)
        
        # Get owner account
        if lease.owner_type == "user":
            account = await self.bank.get_user_account(lease.owner_user_id, session)
        else:
            account = await self.bank.get_group_account(lease.owner_group_id, session)
        
        # Check balance
        if account.balance < billing.total:
            raise InsufficientFundsError(
                f"Insufficient balance for colocation invoice: "
                f"{account.balance} < {billing.total}"
            )
        
        # Create transaction
        tx = await self.bank.create_transaction(
            from_account_id=account.id,
            to_account_id=self.bank.system_colo_account_id,
            amount=billing.total,
            transaction_type="colo_invoice",
            description=f"Colocation: {lease.lease_number} ({billing.period_start} - {billing.period_end})",
            metadata={
                "lease_id": lease.id,
                "billing_period_id": billing.id,
                "invoice_number": billing.invoice_number,
            },
            session=session,
        )
        
        billing.status = "paid"
        billing.paid_at = datetime.utcnow()
        billing.ledger_transaction_id = tx.id
        
        return True
```

### 27.3 Colocation Billing API

```python
# ==================== Billing Endpoints ====================

@colo_router.get("/leases/{lease_id}/billing")
async def get_billing_history(
    lease_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[ColoBillingPeriod]:
    """Get billing history for a lease."""
    ensure_permission(user, "COLO_BILLING_VIEW")
    # ...


@colo_router.get("/leases/{lease_id}/billing/current")
async def get_current_billing(
    lease_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> CurrentBillingEstimate:
    """Get estimate for current billing period."""
    ensure_permission(user, "COLO_BILLING_VIEW")
    # ...


@colo_router.get("/leases/{lease_id}/billing/{period_id}")
async def get_billing_detail(
    lease_id: int,
    period_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> ColoBillingDetail:
    """Get detailed billing breakdown for a period."""
    ensure_permission(user, "COLO_BILLING_VIEW")
    # ...


@colo_router.get("/billing/summary")
async def get_colo_billing_summary(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> ColoBillingSummary:
    """Get total colocation billing summary for user/groups."""
    # ...


# ==================== Admin Billing ====================

@colo_router.post("/admin/billing/generate")
async def generate_monthly_invoices(
    month: int = Query(..., ge=1, le=12),
    year: int = Query(..., ge=2020),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> InvoiceGenerationResult:
    """Generate invoices for all active leases for a month."""
    ensure_permission(user, "COLO_ADMIN")
    # ...


@colo_router.post("/admin/leases/{lease_id}/billing/adjust")
async def adjust_billing(
    lease_id: int,
    request: BillingAdjustmentRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> ColoBillingPeriod:
    """Apply credit or adjustment to billing."""
    ensure_permission(user, "COLO_ADMIN")
    # ...


# ==================== Pricing Admin ====================

@colo_router.get("/admin/pricing")
async def get_colo_pricing(
    datacenter_code: Optional[str] = None,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[ColoPricingConfig]:
    """Get colocation pricing configuration."""
    ensure_permission(user, "COLO_ADMIN")
    # ...


@colo_router.put("/admin/pricing/{datacenter_id}")
async def update_colo_pricing(
    datacenter_id: int,
    request: UpdateColoPricingRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> ColoPricingConfig:
    """Update colocation pricing (effective for new leases)."""
    ensure_permission(user, "COLO_ADMIN")
    # ...
```

### 27.4 Colocation Permission Codes

```python
# Colocation Permission Codes (range: 1100-1199)

COLO_VIEW = 1100                 # View own leases and equipment
COLO_VIEW_ALL = 1101             # View all leases (admin)
COLO_REQUEST = 1102              # Request new rack space
COLO_MODIFY = 1103               # Modify lease (add/remove units)
COLO_EQUIPMENT_MANAGE = 1104     # Register/update equipment
COLO_EQUIPMENT_CONTROL = 1105    # Power control, remote access
COLO_IP_REQUEST = 1106           # Request/release IP addresses
COLO_NETWORK_MANAGE = 1107       # Manage VLANs and network config
COLO_REMOTE_HANDS = 1108         # Submit remote hands requests
COLO_BILLING_VIEW = 1109         # View billing and invoices
COLO_ADMIN = 1110                # Full colocation admin access

# Permission descriptions
PERMISSION_INFO.update({
    1100: ("COLO_VIEW", "Can view own colocation leases and equipment"),
    1101: ("COLO_VIEW_ALL", "Can view all colocation leases (admin)"),
    1102: ("COLO_REQUEST", "Can request new colocation space"),
    1103: ("COLO_MODIFY", "Can modify colocation leases"),
    1104: ("COLO_EQUIPMENT_MANAGE", "Can register and manage equipment"),
    1105: ("COLO_EQUIPMENT_CONTROL", "Can control equipment power and access"),
    1106: ("COLO_IP_REQUEST", "Can request and manage IP addresses"),
    1107: ("COLO_NETWORK_MANAGE", "Can manage VLANs and network configuration"),
    1108: ("COLO_REMOTE_HANDS", "Can submit remote hands requests"),
    1109: ("COLO_BILLING_VIEW", "Can view colocation billing and invoices"),
    1110: ("COLO_ADMIN", "Full colocation administrator access"),
})
```

---

# Part VI: External Payment Integration

## Phase 28: Square Invoice Integration

This phase integrates Square's Invoices API to allow customers to pay their balances via traditional banking methods (credit card, ACH, etc.) while maintaining sync with the internal banking ledger.

### 28.1 Square Integration Architecture

```
┌─────────────────────────────────────────────────────────────────────┐
│                         TX.WTF Platform                              │
├─────────────────────────────────────────────────────────────────────┤
│                                                                      │
│  ┌──────────────┐    ┌──────────────┐    ┌──────────────────────┐   │
│  │   VPS        │    │  Colocation  │    │   Other Services     │   │
│  │   Billing    │    │   Billing    │    │   (DNS, etc.)        │   │
│  └──────┬───────┘    └──────┬───────┘    └──────────┬───────────┘   │
│         │                   │                       │               │
│         └───────────────────┼───────────────────────┘               │
│                             ▼                                        │
│                   ┌─────────────────┐                               │
│                   │  Unified        │                               │
│                   │  Invoice        │                               │
│                   │  Service        │                               │
│                   └────────┬────────┘                               │
│                            │                                         │
│         ┌──────────────────┼──────────────────┐                     │
│         ▼                  ▼                  ▼                     │
│  ┌────────────┐    ┌────────────────┐  ┌────────────────┐          │
│  │  Internal  │    │    Square      │  │    Invoice     │          │
│  │  Ledger    │◄───│    Sync        │  │    Storage     │          │
│  │  Payment   │    │    Service     │  │    (DB)        │          │
│  └────────────┘    └───────┬────────┘  └────────────────┘          │
│                            │                                         │
└────────────────────────────┼─────────────────────────────────────────┘
                             │
                             ▼
                    ┌────────────────┐
                    │   Square API   │
                    │   - Invoices   │
                    │   - Customers  │
                    │   - Payments   │
                    │   - Webhooks   │
                    └────────────────┘
```

### 28.2 Square Client Module

```python
# txwtf/core/square.py

from enum import Enum
from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any
from datetime import datetime, date
from decimal import Decimal
import httpx
from square.client import Client as SquareClient


class SquareConfig(BaseModel):
    """Square API configuration."""
    access_token: str
    environment: str = "production"  # "sandbox" or "production"
    location_id: str  # Square location for invoices
    webhook_signature_key: Optional[str] = None
    
    # Invoice defaults
    default_payment_deadline_days: int = 30
    default_reminder_days: List[int] = [7, 3, 1]  # Days before due
    accept_card: bool = True
    accept_bank_transfer: bool = True
    
    # Retry settings
    max_retries: int = 3
    retry_delay_seconds: int = 5


class SquareInvoiceStatus(str, Enum):
    """Square invoice status."""
    DRAFT = "DRAFT"
    UNPAID = "UNPAID"
    SCHEDULED = "SCHEDULED"
    PARTIALLY_PAID = "PARTIALLY_PAID"
    PAID = "PAID"
    PARTIALLY_REFUNDED = "PARTIALLY_REFUNDED"
    REFUNDED = "REFUNDED"
    CANCELED = "CANCELED"
    FAILED = "FAILED"
    PAYMENT_PENDING = "PAYMENT_PENDING"


class TXWTFSquareClient:
    """
    TX.WTF Square API client wrapper.
    Handles invoice creation, customer management, and payment sync.
    """
    
    def __init__(self, config: SquareConfig):
        self.config = config
        self.client = SquareClient(
            access_token=config.access_token,
            environment=config.environment,
        )
        self.invoices_api = self.client.invoices
        self.customers_api = self.client.customers
        self.payments_api = self.client.payments
    
    # ==================== Customer Management ====================
    
    async def create_or_get_customer(
        self,
        user: "User",
        session: AsyncSession,
    ) -> str:
        """
        Get existing Square customer ID or create new customer.
        Returns Square customer ID.
        """
        # Check if user already has Square customer ID
        if user.square_customer_id:
            return user.square_customer_id
        
        # Search by email first
        search_result = self.customers_api.search_customers(
            body={
                "query": {
                    "filter": {
                        "email_address": {
                            "exact": user.email
                        }
                    }
                }
            }
        )
        
        if search_result.is_success() and search_result.body.get("customers"):
            customer_id = search_result.body["customers"][0]["id"]
        else:
            # Create new customer
            create_result = self.customers_api.create_customer(
                body={
                    "idempotency_key": f"txwtf-user-{user.id}",
                    "given_name": user.first_name or user.name,
                    "family_name": user.last_name or "",
                    "email_address": user.email,
                    "reference_id": f"txwtf:{user.id}",
                    "note": f"TX.WTF User: {user.name}",
                }
            )
            
            if not create_result.is_success():
                raise SquareAPIError(
                    f"Failed to create Square customer: {create_result.errors}"
                )
            
            customer_id = create_result.body["customer"]["id"]
        
        # Store Square customer ID on user
        user.square_customer_id = customer_id
        session.add(user)
        
        return customer_id
    
    async def create_or_get_group_customer(
        self,
        group: "Group",
        billing_contact_user: "User",
        session: AsyncSession,
    ) -> str:
        """
        Get or create Square customer for a group.
        Uses group's billing contact for notifications.
        """
        if group.square_customer_id:
            return group.square_customer_id
        
        # Create as business customer
        create_result = self.customers_api.create_customer(
            body={
                "idempotency_key": f"txwtf-group-{group.id}",
                "company_name": group.name,
                "email_address": billing_contact_user.email,
                "reference_id": f"txwtf-group:{group.id}",
                "note": f"TX.WTF Group: {group.name}",
            }
        )
        
        if not create_result.is_success():
            raise SquareAPIError(
                f"Failed to create Square customer for group: {create_result.errors}"
            )
        
        customer_id = create_result.body["customer"]["id"]
        group.square_customer_id = customer_id
        session.add(group)
        
        return customer_id
    
    # ==================== Invoice Creation ====================
    
    async def create_invoice(
        self,
        invoice_request: "SquareInvoiceRequest",
        session: AsyncSession,
    ) -> "SquareInvoiceDB":
        """
        Create a Square invoice from internal invoice data.
        """
        # Build line items
        line_items = []
        for item in invoice_request.line_items:
            line_items.append({
                "name": item.description,
                "quantity": str(item.quantity),
                "base_price_money": {
                    "amount": item.unit_amount,  # In cents
                    "currency": "USD",
                },
                "note": item.note or "",
            })
        
        # Calculate due date
        due_date = (
            invoice_request.due_date or
            date.today() + timedelta(days=self.config.default_payment_deadline_days)
        )
        
        # Build payment requests
        payment_requests = [{
            "request_type": "BALANCE",
            "due_date": due_date.isoformat(),
            "tipping_enabled": False,
            "automatic_payment_source": "NONE",
            "reminders": [
                {
                    "relative_scheduled_days": -days,
                    "message": f"Reminder: Your TX.WTF invoice is due in {days} days.",
                }
                for days in self.config.default_reminder_days
                if days < (due_date - date.today()).days
            ],
        }]
        
        # Set accepted payment methods
        accepted_methods = {}
        if self.config.accept_card:
            accepted_methods["card"] = True
        if self.config.accept_bank_transfer:
            accepted_methods["bank_account"] = True
        
        # Create invoice in Square
        result = self.invoices_api.create_invoice(
            body={
                "invoice": {
                    "location_id": self.config.location_id,
                    "order_id": None,  # We're not using Square orders
                    "primary_recipient": {
                        "customer_id": invoice_request.square_customer_id,
                    },
                    "payment_requests": payment_requests,
                    "delivery_method": "EMAIL",
                    "invoice_number": invoice_request.invoice_number,
                    "title": invoice_request.title,
                    "description": invoice_request.description,
                    "scheduled_at": None,  # Send immediately when published
                    "accepted_payment_methods": accepted_methods,
                    "custom_fields": [
                        {
                            "label": "TX.WTF Reference",
                            "value": invoice_request.internal_reference,
                            "placement": "ABOVE_LINE_ITEMS",
                        }
                    ],
                },
                "idempotency_key": f"txwtf-inv-{invoice_request.internal_id}",
            }
        )
        
        if not result.is_success():
            raise SquareAPIError(f"Failed to create invoice: {result.errors}")
        
        square_invoice = result.body["invoice"]
        
        # Store in database
        db_invoice = SquareInvoiceDB(
            internal_invoice_type=invoice_request.invoice_type,
            internal_invoice_id=invoice_request.internal_id,
            square_invoice_id=square_invoice["id"],
            square_invoice_number=square_invoice.get("invoice_number"),
            square_customer_id=invoice_request.square_customer_id,
            owner_type=invoice_request.owner_type,
            owner_user_id=invoice_request.owner_user_id,
            owner_group_id=invoice_request.owner_group_id,
            amount_cents=invoice_request.total_amount,
            status=SquareInvoiceStatus.DRAFT,
            due_date=due_date,
            created_at=datetime.utcnow(),
        )
        session.add(db_invoice)
        
        return db_invoice
    
    async def publish_invoice(
        self,
        square_invoice_id: str,
        session: AsyncSession,
    ) -> bool:
        """
        Publish a draft invoice (sends to customer).
        """
        # Get current version
        get_result = self.invoices_api.get_invoice(invoice_id=square_invoice_id)
        if not get_result.is_success():
            raise SquareAPIError(f"Failed to get invoice: {get_result.errors}")
        
        version = get_result.body["invoice"]["version"]
        
        # Publish
        result = self.invoices_api.publish_invoice(
            invoice_id=square_invoice_id,
            body={
                "version": version,
                "idempotency_key": f"pub-{square_invoice_id}-{version}",
            }
        )
        
        if not result.is_success():
            raise SquareAPIError(f"Failed to publish invoice: {result.errors}")
        
        # Update local status
        await self._update_local_invoice_status(
            square_invoice_id,
            SquareInvoiceStatus.UNPAID,
            session,
        )
        
        return True
    
    async def cancel_invoice(
        self,
        square_invoice_id: str,
        reason: str,
        session: AsyncSession,
    ) -> bool:
        """
        Cancel an unpaid invoice.
        """
        # Get current version
        get_result = self.invoices_api.get_invoice(invoice_id=square_invoice_id)
        if not get_result.is_success():
            raise SquareAPIError(f"Failed to get invoice: {get_result.errors}")
        
        version = get_result.body["invoice"]["version"]
        
        result = self.invoices_api.cancel_invoice(
            invoice_id=square_invoice_id,
            body={
                "version": version,
            }
        )
        
        if not result.is_success():
            raise SquareAPIError(f"Failed to cancel invoice: {result.errors}")
        
        await self._update_local_invoice_status(
            square_invoice_id,
            SquareInvoiceStatus.CANCELED,
            session,
            notes=f"Canceled: {reason}",
        )
        
        return True
```

### 28.3 Square Invoice Models

```python
# Additional models for txwtf/core/model.py

class SquareInvoiceDB(SQLModel, table=True):
    """
    Tracks Square invoices and their sync status with internal billing.
    """
    __tablename__ = "square_invoice"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    
    # Internal reference
    internal_invoice_type: str  # "vps", "colocation", "dns", etc.
    internal_invoice_id: int  # ID in respective billing table
    
    # Square identifiers
    square_invoice_id: str = Field(unique=True, index=True)
    square_invoice_number: Optional[str] = None
    square_customer_id: str
    
    # Owner
    owner_type: str  # "user" or "group"
    owner_user_id: Optional[int] = Field(default=None, index=True)
    owner_group_id: Optional[int] = Field(default=None, index=True)
    
    # Amounts (in cents)
    amount_cents: int
    paid_amount_cents: int = 0
    refunded_amount_cents: int = 0
    
    # Status
    status: SquareInvoiceStatus = SquareInvoiceStatus.DRAFT
    due_date: date
    
    # Payment tracking
    paid_at: Optional[datetime] = None
    paid_via: Optional[str] = None  # "square", "internal_ledger"
    square_payment_id: Optional[str] = None
    ledger_transaction_id: Optional[int] = None
    
    # Sync tracking
    last_synced_at: Optional[datetime] = None
    sync_error: Optional[str] = None
    
    # Timestamps
    created_at: datetime = Field(default_factory=datetime.utcnow)
    published_at: Optional[datetime] = None
    canceled_at: Optional[datetime] = None
    
    notes: str = ""


class SquareWebhookEventDB(SQLModel, table=True):
    """
    Log of received Square webhook events for debugging and idempotency.
    """
    __tablename__ = "square_webhook_event"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    event_id: str = Field(unique=True, index=True)
    event_type: str  # "invoice.payment_made", etc.
    
    square_invoice_id: Optional[str] = None
    square_payment_id: Optional[str] = None
    
    payload: str  # JSON payload
    
    processed: bool = False
    processed_at: Optional[datetime] = None
    process_error: Optional[str] = None
    
    received_at: datetime = Field(default_factory=datetime.utcnow)


# Add to User model
class User(SQLModel, table=True):
    # ... existing fields ...
    square_customer_id: Optional[str] = Field(default=None, index=True)


# Add to Group model (if exists)
class Group(SQLModel, table=True):
    # ... existing fields ...
    square_customer_id: Optional[str] = Field(default=None, index=True)
    billing_contact_user_id: Optional[int] = Field(default=None)
```

### 28.4 Unified Invoice Service

```python
# txwtf/core/invoice_service.py

class InvoiceService:
    """
    Unified invoice service that handles both internal billing
    and Square invoice generation.
    """
    
    def __init__(
        self,
        square_client: TXWTFSquareClient,
        bank_service: BankService,
    ):
        self.square = square_client
        self.bank = bank_service
    
    async def create_and_send_invoice(
        self,
        invoice_type: str,
        internal_invoice_id: int,
        owner_type: str,
        owner_id: int,
        line_items: List[InvoiceLineItem],
        title: str,
        description: str,
        due_date: Optional[date] = None,
        auto_publish: bool = True,
        session: AsyncSession = None,
    ) -> SquareInvoiceDB:
        """
        Create a Square invoice for any internal billing item.
        Optionally auto-publish to send immediately.
        """
        # Get or create Square customer
        if owner_type == "user":
            user = await self._get_user(owner_id, session)
            customer_id = await self.square.create_or_get_customer(user, session)
            owner_user_id = owner_id
            owner_group_id = None
        else:
            group = await self._get_group(owner_id, session)
            billing_contact = await self._get_user(group.billing_contact_user_id, session)
            customer_id = await self.square.create_or_get_group_customer(
                group, billing_contact, session
            )
            owner_user_id = None
            owner_group_id = owner_id
        
        # Calculate total
        total = sum(item.unit_amount * item.quantity for item in line_items)
        
        # Generate invoice number
        invoice_number = await self._generate_invoice_number(invoice_type, session)
        
        # Create invoice request
        request = SquareInvoiceRequest(
            invoice_type=invoice_type,
            internal_id=internal_invoice_id,
            square_customer_id=customer_id,
            owner_type=owner_type,
            owner_user_id=owner_user_id,
            owner_group_id=owner_group_id,
            invoice_number=invoice_number,
            title=title,
            description=description,
            internal_reference=f"{invoice_type.upper()}-{internal_invoice_id}",
            line_items=line_items,
            total_amount=total,
            due_date=due_date,
        )
        
        # Create in Square
        invoice = await self.square.create_invoice(request, session)
        
        # Auto-publish if requested
        if auto_publish:
            await self.square.publish_invoice(invoice.square_invoice_id, session)
            invoice.status = SquareInvoiceStatus.UNPAID
            invoice.published_at = datetime.utcnow()
        
        await session.commit()
        return invoice
    
    async def create_vps_invoice(
        self,
        billing_period: VPSBillingPeriodDB,
        session: AsyncSession,
    ) -> SquareInvoiceDB:
        """Create Square invoice for VPS billing period."""
        instance = await self._get_vps_instance(billing_period.instance_id, session)
        
        line_items = [
            InvoiceLineItem(
                description=f"VPS: {instance.name} - CPU ({billing_period.cpu_hours} core-hours)",
                quantity=1,
                unit_amount=billing_period.cpu_charge,
            ),
            InvoiceLineItem(
                description=f"VPS: {instance.name} - RAM ({billing_period.ram_gb_hours} GB-hours)",
                quantity=1,
                unit_amount=billing_period.ram_charge,
            ),
            InvoiceLineItem(
                description=f"VPS: {instance.name} - Storage",
                quantity=1,
                unit_amount=billing_period.storage_charge,
            ),
        ]
        
        if billing_period.ip_charge > 0:
            line_items.append(InvoiceLineItem(
                description=f"VPS: {instance.name} - IP Addresses",
                quantity=1,
                unit_amount=billing_period.ip_charge,
            ))
        
        return await self.create_and_send_invoice(
            invoice_type="vps",
            internal_invoice_id=billing_period.id,
            owner_type=instance.owner_type,
            owner_id=instance.owner_user_id or instance.owner_group_id,
            line_items=line_items,
            title=f"VPS Services - {instance.name}",
            description=f"Billing period: {billing_period.period_start} to {billing_period.period_end}",
            session=session,
        )
    
    async def create_colocation_invoice(
        self,
        billing_period: ColoBillingPeriodDB,
        session: AsyncSession,
    ) -> SquareInvoiceDB:
        """Create Square invoice for colocation billing period."""
        lease = await self._get_colo_lease(billing_period.lease_id, session)
        
        line_items = []
        
        if billing_period.space_charge > 0:
            line_items.append(InvoiceLineItem(
                description=f"Colocation: Rack Space ({lease.units_leased}U)",
                quantity=1,
                unit_amount=billing_period.space_charge,
            ))
        
        if billing_period.power_charge > 0:
            line_items.append(InvoiceLineItem(
                description="Colocation: Power Package",
                quantity=1,
                unit_amount=billing_period.power_charge,
            ))
        
        if billing_period.power_overage_charge > 0:
            line_items.append(InvoiceLineItem(
                description="Colocation: Power Overage",
                quantity=1,
                unit_amount=billing_period.power_overage_charge,
            ))
        
        if billing_period.bandwidth_charge > 0:
            line_items.append(InvoiceLineItem(
                description="Colocation: Bandwidth Package",
                quantity=1,
                unit_amount=billing_period.bandwidth_charge,
            ))
        
        if billing_period.bandwidth_overage_charge > 0:
            line_items.append(InvoiceLineItem(
                description="Colocation: Bandwidth Overage (95th percentile)",
                quantity=1,
                unit_amount=billing_period.bandwidth_overage_charge,
            ))
        
        if billing_period.ip_charge > 0:
            line_items.append(InvoiceLineItem(
                description="Colocation: Additional IP Addresses",
                quantity=1,
                unit_amount=billing_period.ip_charge,
            ))
        
        if billing_period.remote_hands_charge > 0:
            line_items.append(InvoiceLineItem(
                description="Colocation: Remote Hands Services",
                quantity=1,
                unit_amount=billing_period.remote_hands_charge,
            ))
        
        return await self.create_and_send_invoice(
            invoice_type="colocation",
            internal_invoice_id=billing_period.id,
            owner_type=lease.owner_type,
            owner_id=lease.owner_user_id or lease.owner_group_id,
            line_items=line_items,
            title=f"Colocation Services - {lease.lease_number}",
            description=f"Billing period: {billing_period.period_start} to {billing_period.period_end}",
            session=session,
        )
```

---

## Phase 29: Payment Synchronization

This phase handles bidirectional sync between internal ledger payments and Square invoice status.

### 29.1 Internal Payment → Square Sync

```python
# txwtf/core/square.py (continued)

class SquarePaymentSync:
    """
    Handles synchronization between internal ledger and Square invoices.
    """
    
    def __init__(self, square_client: TXWTFSquareClient, bank: BankService):
        self.square = square_client
        self.bank = bank
    
    async def mark_invoice_paid_from_ledger(
        self,
        square_invoice_id: str,
        ledger_transaction_id: int,
        session: AsyncSession,
    ) -> bool:
        """
        When a user pays via internal ledger, mark the Square invoice as paid.
        Uses Square's "external payment" feature to record payment without
        actually processing it through Square.
        """
        # Get invoice from Square
        get_result = self.square.invoices_api.get_invoice(
            invoice_id=square_invoice_id
        )
        if not get_result.is_success():
            raise SquareAPIError(f"Failed to get invoice: {get_result.errors}")
        
        invoice = get_result.body["invoice"]
        version = invoice["version"]
        
        # Check if already paid
        if invoice["status"] == "PAID":
            return True
        
        # Get amount due
        amount_due = 0
        for pr in invoice.get("payment_requests", []):
            if pr.get("computed_amount_money"):
                amount_due = pr["computed_amount_money"]["amount"]
                break
        
        # Record as external payment
        # Note: Square allows recording payments made outside Square
        # This is typically done through the deprecated 'CreateInvoicePayment'
        # but we'll use a workaround by updating the invoice
        
        result = self.square.payments_api.create_payment(
            body={
                "source_id": "EXTERNAL",  # Indicates external payment
                "idempotency_key": f"ledger-{ledger_transaction_id}",
                "amount_money": {
                    "amount": amount_due,
                    "currency": "USD",
                },
                "customer_id": invoice["primary_recipient"]["customer_id"],
                "reference_id": f"txwtf-ledger:{ledger_transaction_id}",
                "note": "Paid via TX.WTF internal ledger",
                "external_details": {
                    "type": "OTHER",
                    "source": "TX.WTF Banking Ledger",
                    "source_id": str(ledger_transaction_id),
                },
            }
        )
        
        # Alternative approach: Cancel and note as paid internally
        # (if external payment not available)
        if not result.is_success():
            # Fallback: Cancel with note
            await self.square.cancel_invoice(
                square_invoice_id,
                reason=f"Paid internally via ledger transaction #{ledger_transaction_id}",
                session=session,
            )
            
            # Update local record
            local_invoice = await session.exec(
                select(SquareInvoiceDB).where(
                    SquareInvoiceDB.square_invoice_id == square_invoice_id
                )
            ).first()
            
            if local_invoice:
                local_invoice.status = SquareInvoiceStatus.PAID
                local_invoice.paid_at = datetime.utcnow()
                local_invoice.paid_via = "internal_ledger"
                local_invoice.ledger_transaction_id = ledger_transaction_id
                local_invoice.paid_amount_cents = amount_due
            
            return True
        
        # Update local record
        local_invoice = await session.exec(
            select(SquareInvoiceDB).where(
                SquareInvoiceDB.square_invoice_id == square_invoice_id
            )
        ).first()
        
        if local_invoice:
            local_invoice.status = SquareInvoiceStatus.PAID
            local_invoice.paid_at = datetime.utcnow()
            local_invoice.paid_via = "internal_ledger"
            local_invoice.ledger_transaction_id = ledger_transaction_id
            local_invoice.paid_amount_cents = amount_due
            local_invoice.square_payment_id = result.body["payment"]["id"]
        
        return True
```

### 29.2 Square Payment → Internal Ledger Sync

```python
# txwtf/api/square_webhooks.py

from fastapi import APIRouter, Request, HTTPException, Header
import hmac
import hashlib

square_webhook_router = APIRouter(prefix="/webhooks/square", tags=["Webhooks"])


@square_webhook_router.post("/invoice")
async def handle_square_webhook(
    request: Request,
    x_square_signature: str = Header(...),
    session: AsyncSession = Depends(get_session),
):
    """
    Handle Square webhook events for invoice payments.
    
    Events handled:
    - invoice.payment_made: Customer paid via Square
    - invoice.refunded: Payment was refunded
    - invoice.canceled: Invoice was canceled in Square
    """
    body = await request.body()
    
    # Verify webhook signature
    config = get_square_config()
    if config.webhook_signature_key:
        expected_sig = hmac.new(
            config.webhook_signature_key.encode(),
            body,
            hashlib.sha256,
        ).hexdigest()
        
        if not hmac.compare_digest(x_square_signature, expected_sig):
            raise HTTPException(status_code=401, detail="Invalid signature")
    
    payload = await request.json()
    event_type = payload.get("type")
    event_id = payload.get("event_id")
    
    # Idempotency check
    existing = await session.exec(
        select(SquareWebhookEventDB).where(
            SquareWebhookEventDB.event_id == event_id
        )
    ).first()
    
    if existing and existing.processed:
        return {"status": "already_processed"}
    
    # Log event
    if not existing:
        existing = SquareWebhookEventDB(
            event_id=event_id,
            event_type=event_type,
            payload=json.dumps(payload),
        )
        session.add(existing)
    
    try:
        if event_type == "invoice.payment_made":
            await handle_invoice_payment(payload, session)
        elif event_type == "invoice.refunded":
            await handle_invoice_refund(payload, session)
        elif event_type == "invoice.canceled":
            await handle_invoice_canceled(payload, session)
        
        existing.processed = True
        existing.processed_at = datetime.utcnow()
        
    except Exception as e:
        existing.process_error = str(e)
        raise
    
    finally:
        await session.commit()
    
    return {"status": "processed"}


async def handle_invoice_payment(
    payload: dict,
    session: AsyncSession,
):
    """
    Handle invoice.payment_made webhook.
    Credits user's internal ledger when they pay via Square.
    """
    invoice_data = payload["data"]["object"]["invoice"]
    square_invoice_id = invoice_data["id"]
    
    # Get local invoice record
    local_invoice = await session.exec(
        select(SquareInvoiceDB).where(
            SquareInvoiceDB.square_invoice_id == square_invoice_id
        )
    ).first()
    
    if not local_invoice:
        raise ValueError(f"Unknown Square invoice: {square_invoice_id}")
    
    # Already processed?
    if local_invoice.status == SquareInvoiceStatus.PAID:
        return
    
    # Get payment details
    payment_amount = 0
    for payment in invoice_data.get("payments", []):
        payment_amount += payment["amount_money"]["amount"]
    
    # Credit user's internal ledger
    bank = get_bank_service()
    
    if local_invoice.owner_type == "user":
        account = await bank.get_user_account(local_invoice.owner_user_id, session)
    else:
        account = await bank.get_group_account(local_invoice.owner_group_id, session)
    
    # Create credit transaction
    tx = await bank.create_transaction(
        from_account_id=bank.system_square_account_id,  # Square system account
        to_account_id=account.id,
        amount=payment_amount,
        transaction_type="square_payment",
        description=f"Payment received via Square Invoice #{local_invoice.square_invoice_number}",
        metadata={
            "square_invoice_id": square_invoice_id,
            "square_payment_ids": [p["id"] for p in invoice_data.get("payments", [])],
            "internal_invoice_type": local_invoice.internal_invoice_type,
            "internal_invoice_id": local_invoice.internal_invoice_id,
        },
        session=session,
    )
    
    # Update local invoice status
    local_invoice.status = SquareInvoiceStatus.PAID
    local_invoice.paid_at = datetime.utcnow()
    local_invoice.paid_via = "square"
    local_invoice.paid_amount_cents = payment_amount
    local_invoice.ledger_transaction_id = tx.id
    local_invoice.last_synced_at = datetime.utcnow()
    
    # Mark the underlying billing record as paid
    await mark_internal_invoice_paid(
        local_invoice.internal_invoice_type,
        local_invoice.internal_invoice_id,
        tx.id,
        session,
    )


async def mark_internal_invoice_paid(
    invoice_type: str,
    internal_id: int,
    ledger_tx_id: int,
    session: AsyncSession,
):
    """Mark the appropriate internal billing record as paid."""
    if invoice_type == "vps":
        billing = await session.get(VPSBillingPeriodDB, internal_id)
        if billing:
            billing.status = "paid"
            billing.paid_at = datetime.utcnow()
            billing.ledger_transaction_id = ledger_tx_id
    
    elif invoice_type == "colocation":
        billing = await session.get(ColoBillingPeriodDB, internal_id)
        if billing:
            billing.status = "paid"
            billing.paid_at = datetime.utcnow()
            billing.ledger_transaction_id = ledger_tx_id
```

### 29.3 Invoice API Endpoints

```python
# txwtf/api/invoices.py

from fastapi import APIRouter, Depends, HTTPException, Query
from typing import List, Optional

invoice_router = APIRouter(prefix="/invoices", tags=["Invoices"])


@invoice_router.get("")
async def list_my_invoices(
    status: Optional[str] = None,
    invoice_type: Optional[str] = None,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> List[InvoiceSummary]:
    """
    List user's Square invoices.
    Shows invoices for user and their groups.
    """
    # ...


@invoice_router.get("/{invoice_id}")
async def get_invoice(
    invoice_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> InvoiceDetail:
    """Get invoice details including Square payment link."""
    ensure_permission(user, "INVOICE_VIEW")
    
    invoice = await session.get(SquareInvoiceDB, invoice_id)
    if not invoice:
        raise HTTPException(404, "Invoice not found")
    
    # Verify ownership
    if not await user_owns_invoice(user, invoice, session):
        raise HTTPException(403, "Access denied")
    
    # Get Square invoice for payment link
    square_invoice = await square_client.get_invoice(invoice.square_invoice_id)
    
    return InvoiceDetail(
        id=invoice.id,
        invoice_number=invoice.square_invoice_number,
        invoice_type=invoice.internal_invoice_type,
        amount=invoice.amount_cents,
        paid_amount=invoice.paid_amount_cents,
        status=invoice.status,
        due_date=invoice.due_date,
        payment_url=square_invoice.get("public_url"),  # Square-hosted payment page
        created_at=invoice.created_at,
        paid_at=invoice.paid_at,
        paid_via=invoice.paid_via,
    )


@invoice_router.post("/{invoice_id}/pay-with-balance")
async def pay_invoice_with_balance(
    invoice_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> PaymentResult:
    """
    Pay an invoice using internal ledger balance.
    Marks the Square invoice as paid externally.
    """
    ensure_permission(user, "INVOICE_PAY")
    
    invoice = await session.get(SquareInvoiceDB, invoice_id)
    if not invoice:
        raise HTTPException(404, "Invoice not found")
    
    if invoice.status == SquareInvoiceStatus.PAID:
        raise HTTPException(400, "Invoice already paid")
    
    if invoice.status == SquareInvoiceStatus.CANCELED:
        raise HTTPException(400, "Invoice has been canceled")
    
    # Verify ownership
    if not await user_owns_invoice(user, invoice, session):
        raise HTTPException(403, "Access denied")
    
    # Get account
    bank = get_bank_service()
    if invoice.owner_type == "user":
        account = await bank.get_user_account(invoice.owner_user_id, session)
    else:
        account = await bank.get_group_account(invoice.owner_group_id, session)
    
    # Check balance
    amount_due = invoice.amount_cents - invoice.paid_amount_cents
    if account.balance < amount_due:
        raise HTTPException(400, f"Insufficient balance: {account.balance} < {amount_due}")
    
    # Create internal payment
    tx = await bank.create_transaction(
        from_account_id=account.id,
        to_account_id=bank.system_services_account_id,
        amount=amount_due,
        transaction_type="invoice_payment",
        description=f"Payment for invoice #{invoice.square_invoice_number}",
        metadata={
            "square_invoice_id": invoice.square_invoice_id,
            "internal_invoice_type": invoice.internal_invoice_type,
            "internal_invoice_id": invoice.internal_invoice_id,
        },
        session=session,
    )
    
    # Mark Square invoice as paid
    sync = SquarePaymentSync(square_client, bank)
    await sync.mark_invoice_paid_from_ledger(
        invoice.square_invoice_id,
        tx.id,
        session,
    )
    
    # Mark internal billing record as paid
    await mark_internal_invoice_paid(
        invoice.internal_invoice_type,
        invoice.internal_invoice_id,
        tx.id,
        session,
    )
    
    await session.commit()
    
    return PaymentResult(
        success=True,
        transaction_id=tx.id,
        invoice_status="paid",
        amount_paid=amount_due,
    )


@invoice_router.get("/{invoice_id}/payment-link")
async def get_payment_link(
    invoice_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> PaymentLinkResponse:
    """
    Get the Square-hosted payment page URL for an invoice.
    Customer can pay via credit card or bank transfer on this page.
    """
    invoice = await session.get(SquareInvoiceDB, invoice_id)
    if not invoice:
        raise HTTPException(404, "Invoice not found")
    
    if not await user_owns_invoice(user, invoice, session):
        raise HTTPException(403, "Access denied")
    
    # Get from Square
    result = square_client.invoices_api.get_invoice(
        invoice_id=invoice.square_invoice_id
    )
    
    if not result.is_success():
        raise HTTPException(500, "Failed to get invoice from Square")
    
    square_invoice = result.body["invoice"]
    
    return PaymentLinkResponse(
        payment_url=square_invoice.get("public_url"),
        expires_at=None,  # Square links don't expire
    )
```

### 29.4 Square Permission Codes

```python
# Square/Invoice Permission Codes (range: 1200-1249)

INVOICE_VIEW = 1200              # View own invoices
INVOICE_VIEW_ALL = 1201          # View all invoices (admin)
INVOICE_PAY = 1202               # Pay invoices with balance
INVOICE_CREATE = 1203            # Create invoices (admin)
INVOICE_CANCEL = 1204            # Cancel invoices
SQUARE_ADMIN = 1210              # Full Square integration admin

# Permission descriptions
PERMISSION_INFO.update({
    1200: ("INVOICE_VIEW", "Can view own invoices"),
    1201: ("INVOICE_VIEW_ALL", "Can view all invoices (admin)"),
    1202: ("INVOICE_PAY", "Can pay invoices with internal balance"),
    1203: ("INVOICE_CREATE", "Can create invoices (admin)"),
    1204: ("INVOICE_CANCEL", "Can cancel invoices"),
    1210: ("SQUARE_ADMIN", "Full Square integration administrator access"),
})
```

---

# Part VII: Email Services

**Shipped May 2026.** Per-user Mail-in-a-Box mailboxes, webmail SPA,
alias manager, paid quota tiers, mailbox marketplace, and metered
attachment storage billing are all in production. The original
Phase 30 / 31 / 32 designs in this part have been removed because the
as-built system has diverged enough that keeping the planning text
would be misleading. For the architecture, data model, HTTP API,
frontend, billing, and ops of the shipped stack, see
[docs/EMAIL.md](../EMAIL.md).

---

## Phase 33: Event System Integration

All state-changing operations in the cloud infrastructure must emit events through the TX.WTF event bus. This enables real-time notifications, audit logging, webhooks, and integration with external systems.

### 33.1 New Event Categories and Types

Add these to `txwtf/core/events.py`:

```python
# Add to EventCategory enum
class EventCategory(str, Enum):
    # ... existing categories ...
    INFRASTRUCTURE = "infrastructure"  # DNS, VPS, Colocation, FreeIPA
    INVOICE = "invoice"                # Invoice and payment events


# Add to EventType enum - Infrastructure Events
class EventType(str, Enum):
    # ... existing event types ...
    
    # =================================================================
    # FreeIPA / Identity Events
    # =================================================================
    
    # User sync events
    FREEIPA_USER_SYNCED = "infrastructure.freeipa.user_synced"
    FREEIPA_USER_CREATED = "infrastructure.freeipa.user_created"
    FREEIPA_USER_DELETED = "infrastructure.freeipa.user_deleted"
    FREEIPA_PASSWORD_SYNCED = "infrastructure.freeipa.password_synced"
    
    # Group sync events
    FREEIPA_GROUP_SYNCED = "infrastructure.freeipa.group_synced"
    FREEIPA_GROUP_CREATED = "infrastructure.freeipa.group_created"
    FREEIPA_GROUP_DELETED = "infrastructure.freeipa.group_deleted"
    FREEIPA_GROUP_MEMBER_ADDED = "infrastructure.freeipa.group_member_added"
    FREEIPA_GROUP_MEMBER_REMOVED = "infrastructure.freeipa.group_member_removed"
    
    # Host management events
    FREEIPA_HOST_REGISTERED = "infrastructure.freeipa.host_registered"
    FREEIPA_HOST_DELETED = "infrastructure.freeipa.host_deleted"
    FREEIPA_HOST_UPDATED = "infrastructure.freeipa.host_updated"
    
    # HBAC rule events
    HBAC_RULE_CREATED = "infrastructure.hbac.rule_created"
    HBAC_RULE_DELETED = "infrastructure.hbac.rule_deleted"
    HBAC_RULE_MODIFIED = "infrastructure.hbac.rule_modified"
    HBAC_RULE_ENABLED = "infrastructure.hbac.rule_enabled"
    HBAC_RULE_DISABLED = "infrastructure.hbac.rule_disabled"
    
    # Sudo rule events
    SUDO_RULE_CREATED = "infrastructure.sudo.rule_created"
    SUDO_RULE_DELETED = "infrastructure.sudo.rule_deleted"
    SUDO_RULE_MODIFIED = "infrastructure.sudo.rule_modified"
    
    # SSH key events
    SSH_KEY_ADDED = "infrastructure.ssh.key_added"
    SSH_KEY_REMOVED = "infrastructure.ssh.key_removed"
    
    # Service principal events
    SERVICE_PRINCIPAL_CREATED = "infrastructure.service.created"
    SERVICE_PRINCIPAL_DELETED = "infrastructure.service.deleted"
    
    # =================================================================
    # DNS Events
    # =================================================================
    
    # Zone events
    DNS_ZONE_CREATED = "infrastructure.dns.zone_created"
    DNS_ZONE_DELETED = "infrastructure.dns.zone_deleted"
    DNS_ZONE_MODIFIED = "infrastructure.dns.zone_modified"
    
    # Record events
    DNS_RECORD_CREATED = "infrastructure.dns.record_created"
    DNS_RECORD_DELETED = "infrastructure.dns.record_deleted"
    DNS_RECORD_MODIFIED = "infrastructure.dns.record_modified"
    
    # Ownership events
    DNS_ZONE_OWNER_ADDED = "infrastructure.dns.owner_added"
    DNS_ZONE_OWNER_REMOVED = "infrastructure.dns.owner_removed"
    DNS_ZONE_TRANSFERRED = "infrastructure.dns.zone_transferred"
    
    # Delegation events
    DNS_SUBDOMAIN_DELEGATED = "infrastructure.dns.subdomain_delegated"
    DNS_SUBDOMAIN_DELEGATION_REVOKED = "infrastructure.dns.delegation_revoked"
    DNS_NS_DELEGATION_CREATED = "infrastructure.dns.ns_delegation_created"
    DNS_NS_DELEGATION_REMOVED = "infrastructure.dns.ns_delegation_removed"
    
    # PTR / IP events
    DNS_PTR_RECORD_SET = "infrastructure.dns.ptr_set"
    DNS_PTR_RECORD_CLEARED = "infrastructure.dns.ptr_cleared"
    IP_ADDRESS_ASSIGNED = "infrastructure.ip.assigned"
    IP_ADDRESS_UNASSIGNED = "infrastructure.ip.unassigned"
    
    # =================================================================
    # VPS Events
    # =================================================================
    
    # Instance lifecycle events
    VPS_INSTANCE_CREATED = "infrastructure.vps.instance_created"
    VPS_INSTANCE_DELETED = "infrastructure.vps.instance_deleted"
    VPS_INSTANCE_STARTED = "infrastructure.vps.instance_started"
    VPS_INSTANCE_STOPPED = "infrastructure.vps.instance_stopped"
    VPS_INSTANCE_RESTARTED = "infrastructure.vps.instance_restarted"
    VPS_INSTANCE_PAUSED = "infrastructure.vps.instance_paused"
    VPS_INSTANCE_RESUMED = "infrastructure.vps.instance_resumed"
    VPS_INSTANCE_MIGRATED = "infrastructure.vps.instance_migrated"
    
    # Instance configuration events
    VPS_INSTANCE_RESIZED = "infrastructure.vps.instance_resized"
    VPS_INSTANCE_RENAMED = "infrastructure.vps.instance_renamed"
    VPS_PROFILE_ATTACHED = "infrastructure.vps.profile_attached"
    VPS_PROFILE_DETACHED = "infrastructure.vps.profile_detached"
    VPS_DISK_ADDED = "infrastructure.vps.disk_added"
    VPS_DISK_REMOVED = "infrastructure.vps.disk_removed"
    VPS_DISK_RESIZED = "infrastructure.vps.disk_resized"
    VPS_NETWORK_ATTACHED = "infrastructure.vps.network_attached"
    VPS_NETWORK_DETACHED = "infrastructure.vps.network_detached"
    
    # Snapshot events
    VPS_SNAPSHOT_CREATED = "infrastructure.vps.snapshot_created"
    VPS_SNAPSHOT_DELETED = "infrastructure.vps.snapshot_deleted"
    VPS_SNAPSHOT_RESTORED = "infrastructure.vps.snapshot_restored"
    
    # Image events
    VPS_IMAGE_CREATED = "infrastructure.vps.image_created"
    VPS_IMAGE_DELETED = "infrastructure.vps.image_deleted"
    VPS_IMAGE_PUBLISHED = "infrastructure.vps.image_published"
    
    # FreeIPA enrollment events
    VPS_FREEIPA_ENROLLED = "infrastructure.vps.freeipa_enrolled"
    VPS_FREEIPA_UNENROLLED = "infrastructure.vps.freeipa_unenrolled"
    
    # Console/exec events (audit)
    VPS_CONSOLE_ACCESSED = "infrastructure.vps.console_accessed"
    VPS_EXEC_COMMAND = "infrastructure.vps.exec_command"
    
    # Billing events
    VPS_BILLING_STARTED = "infrastructure.vps.billing_started"
    VPS_BILLING_STOPPED = "infrastructure.vps.billing_stopped"
    VPS_USAGE_RECORDED = "infrastructure.vps.usage_recorded"
    
    # Quota events
    VPS_QUOTA_UPDATED = "infrastructure.vps.quota_updated"
    VPS_QUOTA_EXCEEDED = "infrastructure.vps.quota_exceeded"
    VPS_QUOTA_WARNING = "infrastructure.vps.quota_warning"
    
    # Network events
    VPS_NETWORK_CREATED = "infrastructure.vps.network_created"
    VPS_NETWORK_DELETED = "infrastructure.vps.network_deleted"
    VPS_IP_ALLOCATED = "infrastructure.vps.ip_allocated"
    VPS_IP_RELEASED = "infrastructure.vps.ip_released"
    
    # =================================================================
    # Colocation Events
    # =================================================================
    
    # Data center events
    COLO_DATACENTER_CREATED = "infrastructure.colo.datacenter_created"
    COLO_DATACENTER_UPDATED = "infrastructure.colo.datacenter_updated"
    
    # Rack events
    COLO_RACK_CREATED = "infrastructure.colo.rack_created"
    COLO_RACK_UPDATED = "infrastructure.colo.rack_updated"
    
    # Lease events
    COLO_LEASE_CREATED = "infrastructure.colo.lease_created"
    COLO_LEASE_ACTIVATED = "infrastructure.colo.lease_activated"
    COLO_LEASE_SUSPENDED = "infrastructure.colo.lease_suspended"
    COLO_LEASE_TERMINATED = "infrastructure.colo.lease_terminated"
    COLO_LEASE_RENEWED = "infrastructure.colo.lease_renewed"
    COLO_LEASE_EXPANDED = "infrastructure.colo.lease_expanded"  # More U space
    COLO_LEASE_REDUCED = "infrastructure.colo.lease_reduced"
    
    # Equipment events
    COLO_EQUIPMENT_REGISTERED = "infrastructure.colo.equipment_registered"
    COLO_EQUIPMENT_UPDATED = "infrastructure.colo.equipment_updated"
    COLO_EQUIPMENT_REMOVED = "infrastructure.colo.equipment_removed"
    COLO_EQUIPMENT_MOVED = "infrastructure.colo.equipment_moved"  # Rack U change
    COLO_EQUIPMENT_POWER_ON = "infrastructure.colo.equipment_power_on"
    COLO_EQUIPMENT_POWER_OFF = "infrastructure.colo.equipment_power_off"
    COLO_EQUIPMENT_REBOOT = "infrastructure.colo.equipment_reboot"
    
    # IP allocation events
    COLO_IP_BLOCK_ASSIGNED = "infrastructure.colo.ip_block_assigned"
    COLO_IP_BLOCK_RELEASED = "infrastructure.colo.ip_block_released"
    COLO_IP_ASSIGNED = "infrastructure.colo.ip_assigned"
    COLO_IP_RELEASED = "infrastructure.colo.ip_released"
    
    # Power/bandwidth events
    COLO_POWER_PACKAGE_ASSIGNED = "infrastructure.colo.power_assigned"
    COLO_POWER_PACKAGE_CHANGED = "infrastructure.colo.power_changed"
    COLO_BANDWIDTH_PACKAGE_ASSIGNED = "infrastructure.colo.bandwidth_assigned"
    COLO_BANDWIDTH_PACKAGE_CHANGED = "infrastructure.colo.bandwidth_changed"
    COLO_BANDWIDTH_OVERAGE = "infrastructure.colo.bandwidth_overage"
    
    # Remote hands events
    COLO_REMOTE_HANDS_REQUESTED = "infrastructure.colo.remote_hands_requested"
    COLO_REMOTE_HANDS_ACCEPTED = "infrastructure.colo.remote_hands_accepted"
    COLO_REMOTE_HANDS_COMPLETED = "infrastructure.colo.remote_hands_completed"
    COLO_REMOTE_HANDS_CANCELLED = "infrastructure.colo.remote_hands_cancelled"
    
    # Billing events
    COLO_BILLING_GENERATED = "infrastructure.colo.billing_generated"
    COLO_PAYMENT_DUE = "infrastructure.colo.payment_due"
    COLO_PAYMENT_OVERDUE = "infrastructure.colo.payment_overdue"
    
    # =================================================================
    # Invoice / Payment Events
    # =================================================================
    
    INVOICE_CREATED = "invoice.created"
    INVOICE_SENT = "invoice.sent"
    INVOICE_VIEWED = "invoice.viewed"
    INVOICE_PAID = "invoice.paid"
    INVOICE_PARTIALLY_PAID = "invoice.partially_paid"
    INVOICE_PAYMENT_FAILED = "invoice.payment_failed"
    INVOICE_CANCELLED = "invoice.cancelled"
    INVOICE_REFUNDED = "invoice.refunded"
    INVOICE_OVERDUE = "invoice.overdue"
    
    # Square-specific events
    SQUARE_CUSTOMER_CREATED = "invoice.square.customer_created"
    SQUARE_CUSTOMER_LINKED = "invoice.square.customer_linked"
    SQUARE_PAYMENT_RECEIVED = "invoice.square.payment_received"
    SQUARE_WEBHOOK_RECEIVED = "invoice.square.webhook_received"
```

### 33.2 Event Emission Helpers

```python
# txwtf/core/infrastructure_events.py

from txwtf.core.events import (
    TxEvent, EventType, EventCategory,
    get_event_bus
)
from typing import Optional, Dict, Any, List
from datetime import datetime, timezone


async def emit_infrastructure_event(
    event_type: EventType,
    data: Dict[str, Any],
    user_id: Optional[int] = None,
    target_user_ids: Optional[List[int]] = None,
    channel: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> TxEvent:
    """
    Emit an infrastructure-related event.
    
    Args:
        event_type: The specific event type
        data: Event payload data
        user_id: User who triggered the event
        target_user_ids: Users who should receive this event
        channel: Override channel (default: events.infrastructure)
        metadata: Additional metadata (IP, request ID, etc.)
    
    Returns:
        The emitted TxEvent
    """
    # Determine category based on event type prefix
    if event_type.value.startswith("invoice."):
        category = EventCategory.INVOICE
    else:
        category = EventCategory.INFRASTRUCTURE
    
    # Build channel from event type if not specified
    if channel is None:
        # events.infrastructure.dns.zone_created -> events.infrastructure.dns
        parts = event_type.value.split(".")
        if len(parts) >= 2:
            channel = f"events.{'.'.join(parts[:-1])}"
        else:
            channel = f"events.{event_type.value}"
    
    event = TxEvent(
        event_type=event_type,
        category=category,
        data=data,
        user_id=user_id,
        target_user_ids=target_user_ids or [],
        channel=channel,
        metadata=metadata or {},
    )
    
    event_bus = get_event_bus()
    await event_bus.publish(event)
    
    return event


# Convenience functions for common event patterns

async def emit_dns_event(
    event_type: EventType,
    zone_name: str,
    user_id: int,
    record_name: Optional[str] = None,
    record_type: Optional[str] = None,
    record_data: Optional[str] = None,
    **extra_data
) -> TxEvent:
    """Emit a DNS-related event."""
    data = {
        "zone_name": zone_name,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        **extra_data,
    }
    if record_name:
        data["record_name"] = record_name
    if record_type:
        data["record_type"] = record_type
    if record_data:
        data["record_data"] = record_data
    
    return await emit_infrastructure_event(
        event_type=event_type,
        data=data,
        user_id=user_id,
        channel=f"events.infrastructure.dns.{zone_name}",
    )


async def emit_vps_event(
    event_type: EventType,
    instance_name: str,
    instance_id: int,
    user_id: int,
    **extra_data
) -> TxEvent:
    """Emit a VPS-related event."""
    data = {
        "instance_name": instance_name,
        "instance_id": instance_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        **extra_data,
    }
    
    return await emit_infrastructure_event(
        event_type=event_type,
        data=data,
        user_id=user_id,
        target_user_ids=[user_id],
        channel=f"events.infrastructure.vps.{instance_id}",
    )


async def emit_colo_event(
    event_type: EventType,
    lease_id: Optional[int] = None,
    equipment_id: Optional[int] = None,
    user_id: Optional[int] = None,
    **extra_data
) -> TxEvent:
    """Emit a colocation-related event."""
    data = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        **extra_data,
    }
    if lease_id:
        data["lease_id"] = lease_id
    if equipment_id:
        data["equipment_id"] = equipment_id
    
    # Determine channel
    if lease_id:
        channel = f"events.infrastructure.colo.lease.{lease_id}"
    elif equipment_id:
        channel = f"events.infrastructure.colo.equipment.{equipment_id}"
    else:
        channel = "events.infrastructure.colo"
    
    return await emit_infrastructure_event(
        event_type=event_type,
        data=data,
        user_id=user_id,
        channel=channel,
    )


async def emit_invoice_event(
    event_type: EventType,
    invoice_id: int,
    user_id: int,
    amount: Optional[int] = None,
    **extra_data
) -> TxEvent:
    """Emit an invoice-related event."""
    data = {
        "invoice_id": invoice_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        **extra_data,
    }
    if amount is not None:
        data["amount"] = amount
    
    return await emit_infrastructure_event(
        event_type=event_type,
        data=data,
        user_id=user_id,
        target_user_ids=[user_id],
        channel=f"events.invoice.{user_id}",
    )
```

### 33.3 Example: VPS Events Integration

```python
# Example integration in txwtf/core/lxd.py

from txwtf.core.infrastructure_events import emit_vps_event

class LXDInstanceService:
    async def create_instance(
        self,
        name: str,
        profile_id: int,
        user_id: int,
        session: AsyncSession,
    ) -> VPSInstance:
        # ... existing creation logic ...
        
        instance = VPSInstance(...)
        session.add(instance)
        await session.commit()
        
        # Emit creation event
        await emit_vps_event(
            event_type=EventType.VPS_INSTANCE_CREATED,
            instance_name=name,
            instance_id=instance.id,
            user_id=user_id,
            profile_id=profile_id,
            instance_type=instance.instance_type,
            status=instance.status,
        )
        
        return instance
    
    async def start_instance(
        self,
        instance_id: int,
        user_id: int,
        session: AsyncSession,
    ) -> VPSInstance:
        instance = await session.get(VPSInstance, instance_id)
        
        # ... start logic ...
        
        instance.status = "running"
        await session.commit()
        
        # Emit start event
        await emit_vps_event(
            event_type=EventType.VPS_INSTANCE_STARTED,
            instance_name=instance.name,
            instance_id=instance.id,
            user_id=user_id,
            previous_status="stopped",
        )
        
        # Also emit billing started event
        await emit_vps_event(
            event_type=EventType.VPS_BILLING_STARTED,
            instance_name=instance.name,
            instance_id=instance.id,
            user_id=user_id,
        )
        
        return instance
    
    async def stop_instance(
        self,
        instance_id: int,
        user_id: int,
        force: bool = False,
        session: AsyncSession,
    ) -> VPSInstance:
        instance = await session.get(VPSInstance, instance_id)
        
        # ... stop logic ...
        
        instance.status = "stopped"
        await session.commit()
        
        # Emit stop event
        await emit_vps_event(
            event_type=EventType.VPS_INSTANCE_STOPPED,
            instance_name=instance.name,
            instance_id=instance.id,
            user_id=user_id,
            force=force,
        )
        
        # Emit billing stopped event
        await emit_vps_event(
            event_type=EventType.VPS_BILLING_STOPPED,
            instance_name=instance.name,
            instance_id=instance.id,
            user_id=user_id,
        )
        
        return instance
    
    async def delete_instance(
        self,
        instance_id: int,
        user_id: int,
        session: AsyncSession,
    ) -> bool:
        instance = await session.get(VPSInstance, instance_id)
        instance_name = instance.name
        
        # ... deletion logic ...
        
        # Emit deletion event BEFORE actual deletion
        await emit_vps_event(
            event_type=EventType.VPS_INSTANCE_DELETED,
            instance_name=instance_name,
            instance_id=instance_id,
            user_id=user_id,
        )
        
        await session.delete(instance)
        await session.commit()
        
        return True
```

### 33.4 Example: DNS Events Integration

```python
# Example integration in txwtf/core/freeipa.py DNS methods

from txwtf.core.infrastructure_events import emit_dns_event

class FreeIPAClient:
    async def create_dns_zone(
        self,
        zone_name: str,
        user_id: int,
        session: AsyncSession,
        **options
    ) -> FreeIPADNSZone:
        # ... zone creation logic ...
        
        zone = await self._api_create_zone(zone_name, **options)
        
        # Emit zone created event
        await emit_dns_event(
            event_type=EventType.DNS_ZONE_CREATED,
            zone_name=zone_name,
            user_id=user_id,
            name_server=options.get("name_server"),
        )
        
        return zone
    
    async def add_dns_record(
        self,
        zone_name: str,
        record_name: str,
        record_type: str,
        record_data: str,
        user_id: int,
        ttl: Optional[int] = None,
    ) -> FreeIPADNSRecord:
        # ... record creation logic ...
        
        record = await self._api_add_record(
            zone_name, record_name, record_type, record_data, ttl
        )
        
        # Emit record created event
        await emit_dns_event(
            event_type=EventType.DNS_RECORD_CREATED,
            zone_name=zone_name,
            record_name=record_name,
            record_type=record_type,
            record_data=record_data,
            user_id=user_id,
            ttl=ttl,
        )
        
        return record
    
    async def delete_dns_record(
        self,
        zone_name: str,
        record_name: str,
        record_type: str,
        record_data: str,
        user_id: int,
    ) -> bool:
        # ... record deletion logic ...
        
        await self._api_delete_record(zone_name, record_name, record_type, record_data)
        
        # Emit record deleted event
        await emit_dns_event(
            event_type=EventType.DNS_RECORD_DELETED,
            zone_name=zone_name,
            record_name=record_name,
            record_type=record_type,
            record_data=record_data,
            user_id=user_id,
        )
        
        return True
    
    async def delegate_subdomain(
        self,
        parent_zone: str,
        subdomain: str,
        grantee_id: int,
        grantor_id: int,
        session: AsyncSession,
    ) -> DNSZoneDelegation:
        # ... delegation logic ...
        
        delegation = DNSZoneDelegation(...)
        session.add(delegation)
        await session.commit()
        
        # Emit delegation event
        await emit_dns_event(
            event_type=EventType.DNS_SUBDOMAIN_DELEGATED,
            zone_name=parent_zone,
            user_id=grantor_id,
            subdomain=subdomain,
            delegated_zone=f"{subdomain}.{parent_zone}",
            grantee_id=grantee_id,
        )
        
        return delegation
```

### 33.5 Example: Invoice Events Integration

```python
# Example integration in txwtf/core/invoice_service.py

from txwtf.core.infrastructure_events import emit_invoice_event

class UnifiedInvoiceService:
    async def create_invoice(
        self,
        user_id: int,
        line_items: List[InvoiceLineItem],
        session: AsyncSession,
    ) -> SquareInvoiceDB:
        # ... existing creation logic ...
        
        invoice = SquareInvoiceDB(...)
        session.add(invoice)
        await session.commit()
        
        # Emit invoice created event
        await emit_invoice_event(
            event_type=EventType.INVOICE_CREATED,
            invoice_id=invoice.id,
            user_id=user_id,
            amount=invoice.total_cents,
            line_item_count=len(line_items),
            invoice_type=invoice.invoice_type,
        )
        
        return invoice
    
    async def record_payment(
        self,
        invoice_id: int,
        amount_cents: int,
        payment_method: str,
        user_id: int,
        session: AsyncSession,
    ) -> SquareInvoiceDB:
        invoice = await session.get(SquareInvoiceDB, invoice_id)
        
        # ... payment logic ...
        
        if invoice.paid_cents >= invoice.total_cents:
            invoice.status = "paid"
            event_type = EventType.INVOICE_PAID
        else:
            event_type = EventType.INVOICE_PARTIALLY_PAID
        
        await session.commit()
        
        # Emit payment event
        await emit_invoice_event(
            event_type=event_type,
            invoice_id=invoice_id,
            user_id=user_id,
            amount=amount_cents,
            payment_method=payment_method,
            total_paid=invoice.paid_cents,
            remaining=invoice.total_cents - invoice.paid_cents,
        )
        
        return invoice
```

### 33.6 Example: Colocation Events Integration

```python
# Example integration in txwtf/core/colocation.py

from txwtf.core.infrastructure_events import emit_colo_event

class ColocationService:
    async def create_lease(
        self,
        user_id: int,
        rack_id: int,
        start_u: int,
        end_u: int,
        session: AsyncSession,
    ) -> ColoLeaseDB:
        # ... existing creation logic ...
        
        lease = ColoLeaseDB(...)
        session.add(lease)
        await session.commit()
        
        # Emit lease created event
        await emit_colo_event(
            event_type=EventType.COLO_LEASE_CREATED,
            lease_id=lease.id,
            user_id=user_id,
            rack_id=rack_id,
            start_u=start_u,
            end_u=end_u,
            u_count=end_u - start_u + 1,
        )
        
        return lease
    
    async def register_equipment(
        self,
        lease_id: int,
        equipment: ColoEquipmentCreate,
        user_id: int,
        session: AsyncSession,
    ) -> ColoEquipmentDB:
        # ... existing creation logic ...
        
        equip = ColoEquipmentDB(...)
        session.add(equip)
        await session.commit()
        
        # Emit equipment registered event
        await emit_colo_event(
            event_type=EventType.COLO_EQUIPMENT_REGISTERED,
            lease_id=lease_id,
            equipment_id=equip.id,
            user_id=user_id,
            equipment_name=equip.name,
            rack_u_start=equip.rack_u_start,
            rack_u_end=equip.rack_u_end,
        )
        
        return equip
    
    async def power_control(
        self,
        equipment_id: int,
        action: str,  # "on", "off", "reboot"
        user_id: int,
        session: AsyncSession,
    ) -> bool:
        equip = await session.get(ColoEquipmentDB, equipment_id)
        
        # ... IPMI power control logic ...
        
        # Map action to event type
        event_map = {
            "on": EventType.COLO_EQUIPMENT_POWER_ON,
            "off": EventType.COLO_EQUIPMENT_POWER_OFF,
            "reboot": EventType.COLO_EQUIPMENT_REBOOT,
        }
        
        await emit_colo_event(
            event_type=event_map[action],
            equipment_id=equipment_id,
            lease_id=equip.lease_id,
            user_id=user_id,
            equipment_name=equip.name,
        )
        
        return True
```

### 33.7 Event Channels Summary

| Channel Pattern | Description | Example Subscribers |
|-----------------|-------------|---------------------|
| `events.infrastructure.freeipa` | FreeIPA sync events | Audit log, admin dashboard |
| `events.infrastructure.dns` | All DNS events | DNS admin, audit log |
| `events.infrastructure.dns.<zone>` | Zone-specific events | Zone owners |
| `events.infrastructure.vps` | All VPS events | VPS dashboard, billing |
| `events.infrastructure.vps.<instance_id>` | Instance-specific events | Instance owner |
| `events.infrastructure.colo` | All colocation events | Colo admin, NOC |
| `events.infrastructure.colo.lease.<id>` | Lease-specific events | Lease owner |
| `events.invoice.<user_id>` | User's invoice events | Billing dashboard |
| `events.invoice.square` | Square webhook events | Payment processor |

### 33.8 WebSocket Event Subscriptions

Users can subscribe to events via WebSocket for real-time updates:

```python
# txwtf/api/websocket.py additions

@router.websocket("/ws/infrastructure")
async def infrastructure_websocket(
    websocket: WebSocket,
    user: User = Depends(get_ws_user),
):
    await websocket.accept()
    
    event_bus = get_event_bus()
    
    # Subscribe to user's relevant channels
    channels = [
        f"events.infrastructure.vps.{instance.id}"
        for instance in await get_user_instances(user.id)
    ]
    channels.append(f"events.invoice.{user.id}")
    
    # Add DNS zone channels for zones user owns
    for zone in await get_user_dns_zones(user.id):
        channels.append(f"events.infrastructure.dns.{zone.zone_name}")
    
    async def forward_event(event: TxEvent):
        await websocket.send_json(event.to_dict())
    
    for channel in channels:
        await event_bus.subscribe(channel, forward_event)
    
    try:
        while True:
            # Keep connection alive, handle client messages
            data = await websocket.receive_json()
            # Handle subscribe/unsubscribe requests
    finally:
        for channel in channels:
            await event_bus.unsubscribe(channel, forward_event)
```

---

# Part IX: Client SDK & Web Frontend

## Phase 34: Python Client SDK Extensions

This phase extends `txwtf/client/txwtf_client.py` with new API classes for all cloud infrastructure features.

### 34.1 FreeIPA API Client

```python
# txwtf/client/txwtf_client.py additions

class FreeIPAAPI:
    """FreeIPA resource management API client."""
    
    def __init__(self, client: "TxwtfClient"):
        self.client = client
    
    # ==================== Hosts ====================
    
    async def list_hosts(
        self,
        limit: int = 100,
        offset: int = 0,
    ) -> List[Dict]:
        """List FreeIPA hosts visible to user."""
        return await self.client._request(
            "GET", f"/freeipa/hosts?limit={limit}&offset={offset}"
        )
    
    async def get_host(self, fqdn: str) -> Dict:
        """Get host details."""
        return await self.client._request("GET", f"/freeipa/hosts/{fqdn}")
    
    async def register_host(
        self,
        fqdn: str,
        ip_address: Optional[str] = None,
        description: Optional[str] = None,
    ) -> Dict:
        """Register a new host in FreeIPA."""
        return await self.client._request(
            "POST", "/freeipa/hosts",
            data={"fqdn": fqdn, "ip_address": ip_address, "description": description}
        )
    
    async def delete_host(self, fqdn: str) -> Dict:
        """Delete a host from FreeIPA."""
        return await self.client._request("DELETE", f"/freeipa/hosts/{fqdn}")
    
    # ==================== HBAC Rules ====================
    
    async def list_hbac_rules(self) -> List[Dict]:
        """List HBAC rules."""
        return await self.client._request("GET", "/freeipa/hbac")
    
    async def get_hbac_rule(self, name: str) -> Dict:
        """Get HBAC rule details."""
        return await self.client._request("GET", f"/freeipa/hbac/{name}")
    
    async def create_hbac_rule(
        self,
        name: str,
        description: Optional[str] = None,
        user_category: Optional[str] = None,
        host_category: Optional[str] = None,
        service_category: Optional[str] = None,
    ) -> Dict:
        """Create an HBAC rule."""
        return await self.client._request(
            "POST", "/freeipa/hbac",
            data={
                "name": name,
                "description": description,
                "user_category": user_category,
                "host_category": host_category,
                "service_category": service_category,
            }
        )
    
    async def modify_hbac_rule(self, name: str, **kwargs) -> Dict:
        """Modify an HBAC rule."""
        return await self.client._request("PUT", f"/freeipa/hbac/{name}", data=kwargs)
    
    async def delete_hbac_rule(self, name: str) -> Dict:
        """Delete an HBAC rule."""
        return await self.client._request("DELETE", f"/freeipa/hbac/{name}")
    
    async def add_hbac_members(
        self,
        name: str,
        users: Optional[List[str]] = None,
        groups: Optional[List[str]] = None,
        hosts: Optional[List[str]] = None,
        hostgroups: Optional[List[str]] = None,
        services: Optional[List[str]] = None,
    ) -> Dict:
        """Add members to an HBAC rule."""
        return await self.client._request(
            "POST", f"/freeipa/hbac/{name}/members",
            data={
                "users": users, "groups": groups,
                "hosts": hosts, "hostgroups": hostgroups,
                "services": services,
            }
        )
    
    async def simulate_access(
        self,
        user: str,
        host: str,
        service: str = "sshd",
    ) -> Dict:
        """Simulate HBAC access check."""
        return await self.client._request(
            "POST", "/freeipa/hbac/simulate",
            data={"user": user, "host": host, "service": service}
        )
    
    # ==================== Sudo Rules ====================
    
    async def list_sudo_rules(self) -> List[Dict]:
        """List sudo rules."""
        return await self.client._request("GET", "/freeipa/sudo")
    
    async def get_sudo_rule(self, name: str) -> Dict:
        """Get sudo rule details."""
        return await self.client._request("GET", f"/freeipa/sudo/{name}")
    
    async def create_sudo_rule(
        self,
        name: str,
        description: Optional[str] = None,
        commands: Optional[List[str]] = None,
        runas_users: Optional[List[str]] = None,
    ) -> Dict:
        """Create a sudo rule."""
        return await self.client._request(
            "POST", "/freeipa/sudo",
            data={
                "name": name,
                "description": description,
                "commands": commands,
                "runas_users": runas_users,
            }
        )
    
    async def delete_sudo_rule(self, name: str) -> Dict:
        """Delete a sudo rule."""
        return await self.client._request("DELETE", f"/freeipa/sudo/{name}")
    
    # ==================== SSH Keys ====================
    
    async def list_ssh_keys(self, username: Optional[str] = None) -> List[Dict]:
        """List SSH public keys."""
        url = "/freeipa/ssh-keys"
        if username:
            url += f"?username={username}"
        return await self.client._request("GET", url)
    
    async def add_ssh_key(self, public_key: str, username: Optional[str] = None) -> Dict:
        """Add an SSH public key."""
        return await self.client._request(
            "POST", "/freeipa/ssh-keys",
            data={"public_key": public_key, "username": username}
        )
    
    async def remove_ssh_key(self, key_fingerprint: str) -> Dict:
        """Remove an SSH public key."""
        return await self.client._request(
            "DELETE", f"/freeipa/ssh-keys/{key_fingerprint}"
        )
```

### 34.2 DNS API Client

```python
class DNSAPI:
    """DNS management API client."""
    
    def __init__(self, client: "TxwtfClient"):
        self.client = client
    
    # ==================== Zones ====================
    
    async def list_zones(self, owned_only: bool = True) -> List[Dict]:
        """List DNS zones."""
        return await self.client._request(
            "GET", f"/dns/zones?owned_only={str(owned_only).lower()}"
        )
    
    async def get_zone(self, zone_name: str) -> Dict:
        """Get zone details."""
        return await self.client._request("GET", f"/dns/zones/{zone_name}")
    
    async def create_zone(
        self,
        zone_name: str,
        name_server: Optional[str] = None,
        admin_email: Optional[str] = None,
    ) -> Dict:
        """Create a DNS zone."""
        return await self.client._request(
            "POST", "/dns/zones",
            data={
                "zone_name": zone_name,
                "name_server": name_server,
                "admin_email": admin_email,
            }
        )
    
    async def delete_zone(self, zone_name: str) -> Dict:
        """Delete a DNS zone."""
        return await self.client._request("DELETE", f"/dns/zones/{zone_name}")
    
    # ==================== Records ====================
    
    async def list_records(
        self,
        zone_name: str,
        record_type: Optional[str] = None,
    ) -> List[Dict]:
        """List DNS records in a zone."""
        url = f"/dns/zones/{zone_name}/records"
        if record_type:
            url += f"?record_type={record_type}"
        return await self.client._request("GET", url)
    
    async def add_record(
        self,
        zone_name: str,
        record_name: str,
        record_type: str,
        record_data: str,
        ttl: Optional[int] = None,
    ) -> Dict:
        """Add a DNS record."""
        return await self.client._request(
            "POST", f"/dns/zones/{zone_name}/records",
            data={
                "record_name": record_name,
                "record_type": record_type,
                "record_data": record_data,
                "ttl": ttl,
            }
        )
    
    async def modify_record(
        self,
        zone_name: str,
        record_name: str,
        record_type: str,
        old_data: str,
        new_data: str,
        ttl: Optional[int] = None,
    ) -> Dict:
        """Modify a DNS record."""
        return await self.client._request(
            "PUT", f"/dns/zones/{zone_name}/records/{record_name}/{record_type}",
            data={"old_data": old_data, "new_data": new_data, "ttl": ttl}
        )
    
    async def delete_record(
        self,
        zone_name: str,
        record_name: str,
        record_type: str,
        record_data: str,
    ) -> Dict:
        """Delete a DNS record."""
        return await self.client._request(
            "DELETE",
            f"/dns/zones/{zone_name}/records/{record_name}/{record_type}",
            data={"record_data": record_data}
        )
    
    # ==================== Ownership & Delegation ====================
    
    async def get_zone_owners(self, zone_name: str) -> List[Dict]:
        """Get zone owners."""
        return await self.client._request("GET", f"/dns/zones/{zone_name}/owners")
    
    async def add_zone_owner(
        self,
        zone_name: str,
        owner_type: str,
        owner_id: int,
    ) -> Dict:
        """Add a zone owner."""
        return await self.client._request(
            "POST", f"/dns/zones/{zone_name}/owners",
            data={"owner_type": owner_type, "owner_id": owner_id}
        )
    
    async def delegate_subdomain(
        self,
        parent_zone: str,
        subdomain: str,
        grantee_type: str,
        grantee_id: int,
    ) -> Dict:
        """Delegate a subdomain to another user/group."""
        return await self.client._request(
            "POST", f"/dns/zones/{parent_zone}/delegate",
            data={
                "subdomain": subdomain,
                "grantee_type": grantee_type,
                "grantee_id": grantee_id,
            }
        )
    
    async def revoke_delegation(self, delegation_id: int) -> Dict:
        """Revoke a subdomain delegation."""
        return await self.client._request(
            "DELETE", f"/dns/delegations/{delegation_id}"
        )
    
    async def list_delegations(self, zone_name: Optional[str] = None) -> List[Dict]:
        """List subdomain delegations."""
        url = "/dns/delegations"
        if zone_name:
            url += f"?zone_name={zone_name}"
        return await self.client._request("GET", url)
    
    # ==================== PTR Records ====================
    
    async def list_ip_assignments(self) -> List[Dict]:
        """List IP address assignments for current user."""
        return await self.client._request("GET", "/dns/ip-assignments")
    
    async def set_ptr_record(self, ip_address: str, hostname: str) -> Dict:
        """Set PTR record for an assigned IP."""
        return await self.client._request(
            "POST", "/dns/ptr",
            data={"ip_address": ip_address, "hostname": hostname}
        )
    
    async def clear_ptr_record(self, ip_address: str) -> Dict:
        """Clear PTR record for an IP."""
        return await self.client._request("DELETE", f"/dns/ptr/{ip_address}")
```

### 34.3 VPS API Client

```python
class VPSAPI:
    """VPS instance management API client."""
    
    def __init__(self, client: "TxwtfClient"):
        self.client = client
    
    # ==================== Instances ====================
    
    async def list_instances(
        self,
        status: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> List[Dict]:
        """List VPS instances."""
        url = f"/vps/instances?limit={limit}&offset={offset}"
        if status:
            url += f"&status={status}"
        return await self.client._request("GET", url)
    
    async def get_instance(self, instance_id: int) -> Dict:
        """Get instance details."""
        return await self.client._request("GET", f"/vps/instances/{instance_id}")
    
    async def create_instance(
        self,
        name: str,
        profile_id: int,
        image_id: Optional[int] = None,
        instance_type: str = "container",
        ssh_keys: Optional[List[str]] = None,
        user_data: Optional[str] = None,
        enroll_freeipa: bool = True,
    ) -> Dict:
        """Create a new VPS instance."""
        return await self.client._request(
            "POST", "/vps/instances",
            data={
                "name": name,
                "profile_id": profile_id,
                "image_id": image_id,
                "instance_type": instance_type,
                "ssh_keys": ssh_keys,
                "user_data": user_data,
                "enroll_freeipa": enroll_freeipa,
            }
        )
    
    async def delete_instance(self, instance_id: int, force: bool = False) -> Dict:
        """Delete an instance."""
        return await self.client._request(
            "DELETE", f"/vps/instances/{instance_id}?force={str(force).lower()}"
        )
    
    async def rename_instance(self, instance_id: int, new_name: str) -> Dict:
        """Rename an instance."""
        return await self.client._request(
            "PUT", f"/vps/instances/{instance_id}/name",
            data={"name": new_name}
        )
    
    # ==================== Instance Actions ====================
    
    async def start_instance(self, instance_id: int) -> Dict:
        """Start an instance."""
        return await self.client._request(
            "POST", f"/vps/instances/{instance_id}/start"
        )
    
    async def stop_instance(self, instance_id: int, force: bool = False) -> Dict:
        """Stop an instance."""
        return await self.client._request(
            "POST", f"/vps/instances/{instance_id}/stop",
            data={"force": force}
        )
    
    async def restart_instance(self, instance_id: int, force: bool = False) -> Dict:
        """Restart an instance."""
        return await self.client._request(
            "POST", f"/vps/instances/{instance_id}/restart",
            data={"force": force}
        )
    
    async def pause_instance(self, instance_id: int) -> Dict:
        """Pause an instance."""
        return await self.client._request(
            "POST", f"/vps/instances/{instance_id}/pause"
        )
    
    async def resume_instance(self, instance_id: int) -> Dict:
        """Resume a paused instance."""
        return await self.client._request(
            "POST", f"/vps/instances/{instance_id}/resume"
        )
    
    # ==================== Console & Exec ====================
    
    async def get_console_url(self, instance_id: int) -> Dict:
        """Get WebSocket URL for console access."""
        return await self.client._request(
            "GET", f"/vps/instances/{instance_id}/console"
        )
    
    async def exec_command(
        self,
        instance_id: int,
        command: List[str],
        environment: Optional[Dict[str, str]] = None,
    ) -> Dict:
        """Execute a command in an instance."""
        return await self.client._request(
            "POST", f"/vps/instances/{instance_id}/exec",
            data={"command": command, "environment": environment}
        )
    
    # ==================== Snapshots ====================
    
    async def list_snapshots(self, instance_id: int) -> List[Dict]:
        """List snapshots for an instance."""
        return await self.client._request(
            "GET", f"/vps/instances/{instance_id}/snapshots"
        )
    
    async def create_snapshot(
        self,
        instance_id: int,
        name: str,
        description: Optional[str] = None,
    ) -> Dict:
        """Create a snapshot."""
        return await self.client._request(
            "POST", f"/vps/instances/{instance_id}/snapshots",
            data={"name": name, "description": description}
        )
    
    async def restore_snapshot(self, instance_id: int, snapshot_name: str) -> Dict:
        """Restore from a snapshot."""
        return await self.client._request(
            "POST", f"/vps/instances/{instance_id}/snapshots/{snapshot_name}/restore"
        )
    
    async def delete_snapshot(self, instance_id: int, snapshot_name: str) -> Dict:
        """Delete a snapshot."""
        return await self.client._request(
            "DELETE", f"/vps/instances/{instance_id}/snapshots/{snapshot_name}"
        )
    
    # ==================== Stats & Monitoring ====================
    
    async def get_instance_stats(self, instance_id: int) -> Dict:
        """Get instance resource usage stats."""
        return await self.client._request(
            "GET", f"/vps/instances/{instance_id}/stats"
        )
    
    async def get_billing_summary(self, instance_id: int) -> Dict:
        """Get billing summary for an instance."""
        return await self.client._request(
            "GET", f"/vps/instances/{instance_id}/billing"
        )
    
    # ==================== Profiles & Images ====================
    
    async def list_profiles(self) -> List[Dict]:
        """List available VPS profiles."""
        return await self.client._request("GET", "/vps/profiles")
    
    async def list_images(self) -> List[Dict]:
        """List available images."""
        return await self.client._request("GET", "/vps/images")
    
    async def get_pricing(self) -> Dict:
        """Get VPS pricing information."""
        return await self.client._request("GET", "/vps/pricing")
    
    async def calculate_cost(
        self,
        profile_id: int,
        hours: int = 720,
    ) -> Dict:
        """Calculate estimated cost for a configuration."""
        return await self.client._request(
            "POST", "/vps/pricing/calculate",
            data={"profile_id": profile_id, "hours": hours}
        )
    
    # ==================== Quotas ====================
    
    async def get_quotas(self) -> Dict:
        """Get current user's quota limits and usage."""
        return await self.client._request("GET", "/vps/quotas")
```

### 34.4 Colocation API Client

```python
class ColocationAPI:
    """Colocation management API client."""
    
    def __init__(self, client: "TxwtfClient"):
        self.client = client
    
    # ==================== Data Centers & Racks ====================
    
    async def list_datacenters(self) -> List[Dict]:
        """List available data centers."""
        return await self.client._request("GET", "/colo/datacenters")
    
    async def get_datacenter(self, datacenter_id: int) -> Dict:
        """Get data center details."""
        return await self.client._request("GET", f"/colo/datacenters/{datacenter_id}")
    
    async def list_racks(self, datacenter_id: int) -> List[Dict]:
        """List racks in a data center."""
        return await self.client._request(
            "GET", f"/colo/datacenters/{datacenter_id}/racks"
        )
    
    async def get_rack_availability(self, rack_id: int) -> Dict:
        """Get rack availability (available U positions)."""
        return await self.client._request("GET", f"/colo/racks/{rack_id}/availability")
    
    async def get_rack_visualization(self, rack_id: int) -> Dict:
        """Get rack visualization data."""
        return await self.client._request("GET", f"/colo/racks/{rack_id}/visualization")
    
    # ==================== Leases ====================
    
    async def list_leases(self) -> List[Dict]:
        """List user's colocation leases."""
        return await self.client._request("GET", "/colo/leases")
    
    async def get_lease(self, lease_id: int) -> Dict:
        """Get lease details."""
        return await self.client._request("GET", f"/colo/leases/{lease_id}")
    
    async def create_lease(
        self,
        rack_id: int,
        start_u: int,
        u_count: int,
        lease_type: str = "month_to_month",
        contract_months: Optional[int] = None,
        power_package_id: Optional[int] = None,
        bandwidth_package_id: Optional[int] = None,
    ) -> Dict:
        """Request a new colocation lease."""
        return await self.client._request(
            "POST", "/colo/leases",
            data={
                "rack_id": rack_id,
                "start_u": start_u,
                "u_count": u_count,
                "lease_type": lease_type,
                "contract_months": contract_months,
                "power_package_id": power_package_id,
                "bandwidth_package_id": bandwidth_package_id,
            }
        )
    
    async def terminate_lease(self, lease_id: int) -> Dict:
        """Request lease termination."""
        return await self.client._request(
            "POST", f"/colo/leases/{lease_id}/terminate"
        )
    
    async def get_lease_billing(self, lease_id: int) -> Dict:
        """Get billing history for a lease."""
        return await self.client._request("GET", f"/colo/leases/{lease_id}/billing")
    
    # ==================== Equipment ====================
    
    async def list_equipment(self, lease_id: Optional[int] = None) -> List[Dict]:
        """List registered equipment."""
        url = "/colo/equipment"
        if lease_id:
            url += f"?lease_id={lease_id}"
        return await self.client._request("GET", url)
    
    async def get_equipment(self, equipment_id: int) -> Dict:
        """Get equipment details."""
        return await self.client._request("GET", f"/colo/equipment/{equipment_id}")
    
    async def register_equipment(
        self,
        lease_id: int,
        name: str,
        u_height: int,
        rack_u_start: int,
        make: Optional[str] = None,
        model: Optional[str] = None,
        serial_number: Optional[str] = None,
        asset_tag: Optional[str] = None,
        ipmi_ip: Optional[str] = None,
        ipmi_username: Optional[str] = None,
        ipmi_password: Optional[str] = None,
    ) -> Dict:
        """Register equipment in a lease."""
        return await self.client._request(
            "POST", "/colo/equipment",
            data={
                "lease_id": lease_id,
                "name": name,
                "u_height": u_height,
                "rack_u_start": rack_u_start,
                "make": make,
                "model": model,
                "serial_number": serial_number,
                "asset_tag": asset_tag,
                "ipmi_ip": ipmi_ip,
                "ipmi_username": ipmi_username,
                "ipmi_password": ipmi_password,
            }
        )
    
    async def update_equipment(self, equipment_id: int, **kwargs) -> Dict:
        """Update equipment details."""
        return await self.client._request(
            "PUT", f"/colo/equipment/{equipment_id}", data=kwargs
        )
    
    async def remove_equipment(self, equipment_id: int) -> Dict:
        """Remove equipment from lease."""
        return await self.client._request(
            "DELETE", f"/colo/equipment/{equipment_id}"
        )
    
    # ==================== Power Control ====================
    
    async def power_on(self, equipment_id: int) -> Dict:
        """Power on equipment via IPMI."""
        return await self.client._request(
            "POST", f"/colo/equipment/{equipment_id}/power/on"
        )
    
    async def power_off(self, equipment_id: int, force: bool = False) -> Dict:
        """Power off equipment via IPMI."""
        return await self.client._request(
            "POST", f"/colo/equipment/{equipment_id}/power/off",
            data={"force": force}
        )
    
    async def power_cycle(self, equipment_id: int) -> Dict:
        """Power cycle equipment via IPMI."""
        return await self.client._request(
            "POST", f"/colo/equipment/{equipment_id}/power/cycle"
        )
    
    async def get_power_status(self, equipment_id: int) -> Dict:
        """Get power status via IPMI."""
        return await self.client._request(
            "GET", f"/colo/equipment/{equipment_id}/power/status"
        )
    
    # ==================== IP Addresses ====================
    
    async def list_ip_blocks(self, lease_id: Optional[int] = None) -> List[Dict]:
        """List IP blocks assigned to user."""
        url = "/colo/ip-blocks"
        if lease_id:
            url += f"?lease_id={lease_id}"
        return await self.client._request("GET", url)
    
    async def list_ip_addresses(self, equipment_id: Optional[int] = None) -> List[Dict]:
        """List IP addresses."""
        url = "/colo/ips"
        if equipment_id:
            url += f"?equipment_id={equipment_id}"
        return await self.client._request("GET", url)
    
    async def assign_ip(self, equipment_id: int, ip_address: str) -> Dict:
        """Assign an IP address to equipment."""
        return await self.client._request(
            "POST", "/colo/ips/assign",
            data={"equipment_id": equipment_id, "ip_address": ip_address}
        )
    
    async def release_ip(self, ip_address: str) -> Dict:
        """Release an IP address."""
        return await self.client._request(
            "POST", "/colo/ips/release", data={"ip_address": ip_address}
        )
    
    # ==================== Remote Hands ====================
    
    async def list_remote_hands_requests(self) -> List[Dict]:
        """List remote hands requests."""
        return await self.client._request("GET", "/colo/remote-hands")
    
    async def create_remote_hands_request(
        self,
        lease_id: int,
        description: str,
        priority: str = "normal",
        equipment_ids: Optional[List[int]] = None,
    ) -> Dict:
        """Create a remote hands request."""
        return await self.client._request(
            "POST", "/colo/remote-hands",
            data={
                "lease_id": lease_id,
                "description": description,
                "priority": priority,
                "equipment_ids": equipment_ids,
            }
        )
    
    async def cancel_remote_hands_request(self, request_id: int) -> Dict:
        """Cancel a remote hands request."""
        return await self.client._request(
            "DELETE", f"/colo/remote-hands/{request_id}"
        )
    
    # ==================== Packages & Pricing ====================
    
    async def list_power_packages(self) -> List[Dict]:
        """List available power packages."""
        return await self.client._request("GET", "/colo/packages/power")
    
    async def list_bandwidth_packages(self) -> List[Dict]:
        """List available bandwidth packages."""
        return await self.client._request("GET", "/colo/packages/bandwidth")
    
    async def get_pricing(self) -> Dict:
        """Get colocation pricing."""
        return await self.client._request("GET", "/colo/pricing")
```

### 34.5 Invoice API Client

```python
class InvoiceAPI:
    """Invoice and payment management API client."""
    
    def __init__(self, client: "TxwtfClient"):
        self.client = client
    
    async def list_invoices(
        self,
        status: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> List[Dict]:
        """List user's invoices."""
        url = f"/invoices?limit={limit}&offset={offset}"
        if status:
            url += f"&status={status}"
        return await self.client._request("GET", url)
    
    async def get_invoice(self, invoice_id: int) -> Dict:
        """Get invoice details."""
        return await self.client._request("GET", f"/invoices/{invoice_id}")
    
    async def get_payment_link(self, invoice_id: int) -> Dict:
        """Get Square payment link for an invoice."""
        return await self.client._request("GET", f"/invoices/{invoice_id}/payment-link")
    
    async def pay_with_balance(self, invoice_id: int) -> Dict:
        """Pay an invoice using internal ledger balance."""
        return await self.client._request(
            "POST", f"/invoices/{invoice_id}/pay-with-balance"
        )
    
    async def get_billing_summary(self) -> Dict:
        """Get billing summary for current user."""
        return await self.client._request("GET", "/invoices/summary")
```

### 34.6 Client Initialization Updates

```python
# Update TxwtfClient.__init__

class TxwtfClient:
    def __init__(self, base_url: str = "http://localhost:8086", token: Optional[str] = None):
        self.base_url = base_url
        self.token = token
        
        # Existing APIs
        self.user = UserAPI(self)
        self.group = GroupAPI(self)
        self.perms = PermsAPI(self)
        self.bank = BankAPI(self)
        self.market = MarketAPI(self)
        self.auth = AuthAPI(self)
        self.site = SiteAPI(self)
        self.logs = LogsAPI(self)
        self.loan = LoanAPI(self)
        self.stats = StatsAPI(self)
        self.retention = RetentionAPI(self)
        self.social = SocialAPI(self)
        self.registry = RegistryAPI(self)
        self.stream = StreamAPI(self)
        self.notification = NotificationAPI(self)
        
        # NEW: Cloud Infrastructure APIs
        self.freeipa = FreeIPAAPI(self)
        self.dns = DNSAPI(self)
        self.vps = VPSAPI(self)
        self.colocation = ColocationAPI(self)
        self.invoices = InvoiceAPI(self)
```

---

## Phase 35: JavaScript API Client Extensions

This phase extends `txwtf/static/js/api.js` with new API methods for the web frontend.

### 35.1 FreeIPA API Methods

```javascript
// txwtf/static/js/api.js additions

class TxwtfAPI {
    // ... existing code ...
    
    // ==================== FreeIPA ====================
    
    // Hosts
    async listHosts(limit = 100, offset = 0) {
        return this.request('GET', `/freeipa/hosts?limit=${limit}&offset=${offset}`);
    }
    
    async getHost(fqdn) {
        return this.request('GET', `/freeipa/hosts/${encodeURIComponent(fqdn)}`);
    }
    
    async registerHost(fqdn, ipAddress = null, description = null) {
        return this.request('POST', '/freeipa/hosts', {
            fqdn, ip_address: ipAddress, description
        });
    }
    
    async deleteHost(fqdn) {
        return this.request('DELETE', `/freeipa/hosts/${encodeURIComponent(fqdn)}`);
    }
    
    // HBAC Rules
    async listHbacRules() {
        return this.request('GET', '/freeipa/hbac');
    }
    
    async getHbacRule(name) {
        return this.request('GET', `/freeipa/hbac/${encodeURIComponent(name)}`);
    }
    
    async createHbacRule(data) {
        return this.request('POST', '/freeipa/hbac', data);
    }
    
    async deleteHbacRule(name) {
        return this.request('DELETE', `/freeipa/hbac/${encodeURIComponent(name)}`);
    }
    
    async simulateHbacAccess(user, host, service = 'sshd') {
        return this.request('POST', '/freeipa/hbac/simulate', { user, host, service });
    }
    
    // Sudo Rules
    async listSudoRules() {
        return this.request('GET', '/freeipa/sudo');
    }
    
    async getSudoRule(name) {
        return this.request('GET', `/freeipa/sudo/${encodeURIComponent(name)}`);
    }
    
    async createSudoRule(data) {
        return this.request('POST', '/freeipa/sudo', data);
    }
    
    async deleteSudoRule(name) {
        return this.request('DELETE', `/freeipa/sudo/${encodeURIComponent(name)}`);
    }
    
    // SSH Keys
    async listSshKeys(username = null) {
        const url = username ? `/freeipa/ssh-keys?username=${username}` : '/freeipa/ssh-keys';
        return this.request('GET', url);
    }
    
    async addSshKey(publicKey, username = null) {
        return this.request('POST', '/freeipa/ssh-keys', {
            public_key: publicKey, username
        });
    }
    
    async removeSshKey(keyFingerprint) {
        return this.request('DELETE', `/freeipa/ssh-keys/${encodeURIComponent(keyFingerprint)}`);
    }
}
```

### 35.2 DNS API Methods

```javascript
    // ==================== DNS ====================
    
    // Zones
    async listDnsZones(ownedOnly = true) {
        return this.request('GET', `/dns/zones?owned_only=${ownedOnly}`);
    }
    
    async getDnsZone(zoneName) {
        return this.request('GET', `/dns/zones/${encodeURIComponent(zoneName)}`);
    }
    
    async createDnsZone(zoneName, nameServer = null, adminEmail = null) {
        return this.request('POST', '/dns/zones', {
            zone_name: zoneName, name_server: nameServer, admin_email: adminEmail
        });
    }
    
    async deleteDnsZone(zoneName) {
        return this.request('DELETE', `/dns/zones/${encodeURIComponent(zoneName)}`);
    }
    
    // Records
    async listDnsRecords(zoneName, recordType = null) {
        let url = `/dns/zones/${encodeURIComponent(zoneName)}/records`;
        if (recordType) url += `?record_type=${recordType}`;
        return this.request('GET', url);
    }
    
    async addDnsRecord(zoneName, recordName, recordType, recordData, ttl = null) {
        return this.request('POST', `/dns/zones/${encodeURIComponent(zoneName)}/records`, {
            record_name: recordName, record_type: recordType, record_data: recordData, ttl
        });
    }
    
    async modifyDnsRecord(zoneName, recordName, recordType, oldData, newData, ttl = null) {
        return this.request('PUT', 
            `/dns/zones/${encodeURIComponent(zoneName)}/records/${recordName}/${recordType}`,
            { old_data: oldData, new_data: newData, ttl }
        );
    }
    
    async deleteDnsRecord(zoneName, recordName, recordType, recordData) {
        return this.request('DELETE',
            `/dns/zones/${encodeURIComponent(zoneName)}/records/${recordName}/${recordType}`,
            { record_data: recordData }
        );
    }
    
    // Delegations
    async listDnsDelegations(zoneName = null) {
        let url = '/dns/delegations';
        if (zoneName) url += `?zone_name=${encodeURIComponent(zoneName)}`;
        return this.request('GET', url);
    }
    
    async delegateSubdomain(parentZone, subdomain, granteeType, granteeId) {
        return this.request('POST', `/dns/zones/${encodeURIComponent(parentZone)}/delegate`, {
            subdomain, grantee_type: granteeType, grantee_id: granteeId
        });
    }
    
    async revokeDelegation(delegationId) {
        return this.request('DELETE', `/dns/delegations/${delegationId}`);
    }
    
    // PTR Records
    async listIpAssignments() {
        return this.request('GET', '/dns/ip-assignments');
    }
    
    async setPtrRecord(ipAddress, hostname) {
        return this.request('POST', '/dns/ptr', { ip_address: ipAddress, hostname });
    }
    
    async clearPtrRecord(ipAddress) {
        return this.request('DELETE', `/dns/ptr/${encodeURIComponent(ipAddress)}`);
    }
```

### 35.3 VPS API Methods

```javascript
    // ==================== VPS ====================
    
    // Instances
    async listVpsInstances(status = null, limit = 50, offset = 0) {
        let url = `/vps/instances?limit=${limit}&offset=${offset}`;
        if (status) url += `&status=${status}`;
        return this.request('GET', url);
    }
    
    async getVpsInstance(instanceId) {
        return this.request('GET', `/vps/instances/${instanceId}`);
    }
    
    async createVpsInstance(data) {
        return this.request('POST', '/vps/instances', data);
    }
    
    async deleteVpsInstance(instanceId, force = false) {
        return this.request('DELETE', `/vps/instances/${instanceId}?force=${force}`);
    }
    
    async renameVpsInstance(instanceId, newName) {
        return this.request('PUT', `/vps/instances/${instanceId}/name`, { name: newName });
    }
    
    // Instance Actions
    async startVpsInstance(instanceId) {
        return this.request('POST', `/vps/instances/${instanceId}/start`);
    }
    
    async stopVpsInstance(instanceId, force = false) {
        return this.request('POST', `/vps/instances/${instanceId}/stop`, { force });
    }
    
    async restartVpsInstance(instanceId, force = false) {
        return this.request('POST', `/vps/instances/${instanceId}/restart`, { force });
    }
    
    async pauseVpsInstance(instanceId) {
        return this.request('POST', `/vps/instances/${instanceId}/pause`);
    }
    
    async resumeVpsInstance(instanceId) {
        return this.request('POST', `/vps/instances/${instanceId}/resume`);
    }
    
    // Console
    async getVpsConsoleUrl(instanceId) {
        return this.request('GET', `/vps/instances/${instanceId}/console`);
    }
    
    async execVpsCommand(instanceId, command, environment = null) {
        return this.request('POST', `/vps/instances/${instanceId}/exec`, { command, environment });
    }
    
    // Snapshots
    async listVpsSnapshots(instanceId) {
        return this.request('GET', `/vps/instances/${instanceId}/snapshots`);
    }
    
    async createVpsSnapshot(instanceId, name, description = null) {
        return this.request('POST', `/vps/instances/${instanceId}/snapshots`, { name, description });
    }
    
    async restoreVpsSnapshot(instanceId, snapshotName) {
        return this.request('POST', `/vps/instances/${instanceId}/snapshots/${snapshotName}/restore`);
    }
    
    async deleteVpsSnapshot(instanceId, snapshotName) {
        return this.request('DELETE', `/vps/instances/${instanceId}/snapshots/${snapshotName}`);
    }
    
    // Stats & Billing
    async getVpsInstanceStats(instanceId) {
        return this.request('GET', `/vps/instances/${instanceId}/stats`);
    }
    
    async getVpsInstanceBilling(instanceId) {
        return this.request('GET', `/vps/instances/${instanceId}/billing`);
    }
    
    // Profiles & Pricing
    async listVpsProfiles() {
        return this.request('GET', '/vps/profiles');
    }
    
    async listVpsImages() {
        return this.request('GET', '/vps/images');
    }
    
    async getVpsPricing() {
        return this.request('GET', '/vps/pricing');
    }
    
    async calculateVpsCost(profileId, hours = 720) {
        return this.request('POST', '/vps/pricing/calculate', { profile_id: profileId, hours });
    }
    
    async getVpsQuotas() {
        return this.request('GET', '/vps/quotas');
    }
```

### 35.4 Colocation API Methods

```javascript
    // ==================== Colocation ====================
    
    // Data Centers & Racks
    async listDatacenters() {
        return this.request('GET', '/colo/datacenters');
    }
    
    async getDatacenter(datacenterId) {
        return this.request('GET', `/colo/datacenters/${datacenterId}`);
    }
    
    async listRacks(datacenterId) {
        return this.request('GET', `/colo/datacenters/${datacenterId}/racks`);
    }
    
    async getRackAvailability(rackId) {
        return this.request('GET', `/colo/racks/${rackId}/availability`);
    }
    
    async getRackVisualization(rackId) {
        return this.request('GET', `/colo/racks/${rackId}/visualization`);
    }
    
    // Leases
    async listColoLeases() {
        return this.request('GET', '/colo/leases');
    }
    
    async getColoLease(leaseId) {
        return this.request('GET', `/colo/leases/${leaseId}`);
    }
    
    async createColoLease(data) {
        return this.request('POST', '/colo/leases', data);
    }
    
    async terminateColoLease(leaseId) {
        return this.request('POST', `/colo/leases/${leaseId}/terminate`);
    }
    
    async getColoLeaseBilling(leaseId) {
        return this.request('GET', `/colo/leases/${leaseId}/billing`);
    }
    
    // Equipment
    async listColoEquipment(leaseId = null) {
        let url = '/colo/equipment';
        if (leaseId) url += `?lease_id=${leaseId}`;
        return this.request('GET', url);
    }
    
    async getColoEquipment(equipmentId) {
        return this.request('GET', `/colo/equipment/${equipmentId}`);
    }
    
    async registerColoEquipment(data) {
        return this.request('POST', '/colo/equipment', data);
    }
    
    async updateColoEquipment(equipmentId, data) {
        return this.request('PUT', `/colo/equipment/${equipmentId}`, data);
    }
    
    async removeColoEquipment(equipmentId) {
        return this.request('DELETE', `/colo/equipment/${equipmentId}`);
    }
    
    // Power Control
    async coloPowerOn(equipmentId) {
        return this.request('POST', `/colo/equipment/${equipmentId}/power/on`);
    }
    
    async coloPowerOff(equipmentId, force = false) {
        return this.request('POST', `/colo/equipment/${equipmentId}/power/off`, { force });
    }
    
    async coloPowerCycle(equipmentId) {
        return this.request('POST', `/colo/equipment/${equipmentId}/power/cycle`);
    }
    
    async getColoPowerStatus(equipmentId) {
        return this.request('GET', `/colo/equipment/${equipmentId}/power/status`);
    }
    
    // IP Addresses
    async listColoIpBlocks(leaseId = null) {
        let url = '/colo/ip-blocks';
        if (leaseId) url += `?lease_id=${leaseId}`;
        return this.request('GET', url);
    }
    
    async listColoIps(equipmentId = null) {
        let url = '/colo/ips';
        if (equipmentId) url += `?equipment_id=${equipmentId}`;
        return this.request('GET', url);
    }
    
    async assignColoIp(equipmentId, ipAddress) {
        return this.request('POST', '/colo/ips/assign', { equipment_id: equipmentId, ip_address: ipAddress });
    }
    
    async releaseColoIp(ipAddress) {
        return this.request('POST', '/colo/ips/release', { ip_address: ipAddress });
    }
    
    // Remote Hands
    async listRemoteHandsRequests() {
        return this.request('GET', '/colo/remote-hands');
    }
    
    async createRemoteHandsRequest(leaseId, description, priority = 'normal', equipmentIds = null) {
        return this.request('POST', '/colo/remote-hands', {
            lease_id: leaseId, description, priority, equipment_ids: equipmentIds
        });
    }
    
    async cancelRemoteHandsRequest(requestId) {
        return this.request('DELETE', `/colo/remote-hands/${requestId}`);
    }
    
    // Packages & Pricing
    async listColoPowerPackages() {
        return this.request('GET', '/colo/packages/power');
    }
    
    async listColoBandwidthPackages() {
        return this.request('GET', '/colo/packages/bandwidth');
    }
    
    async getColoPricing() {
        return this.request('GET', '/colo/pricing');
    }
```

### 35.5 Invoice API Methods

```javascript
    // ==================== Invoices ====================
    
    async listInvoices(status = null, limit = 50, offset = 0) {
        let url = `/invoices?limit=${limit}&offset=${offset}`;
        if (status) url += `&status=${status}`;
        return this.request('GET', url);
    }
    
    async getInvoice(invoiceId) {
        return this.request('GET', `/invoices/${invoiceId}`);
    }
    
    async getInvoicePaymentLink(invoiceId) {
        return this.request('GET', `/invoices/${invoiceId}/payment-link`);
    }
    
    async payInvoiceWithBalance(invoiceId) {
        return this.request('POST', `/invoices/${invoiceId}/pay-with-balance`);
    }
    
    async getBillingSummary() {
        return this.request('GET', '/invoices/summary');
    }
    
```

---

## Phase 36: Web Frontend UI Components

This phase adds new UI sections to the single-page web application in `txwtf/static/js/app.js`.

### 36.1 Navigation Structure Updates

```javascript
// Add new navigation items to app.js

const INFRASTRUCTURE_NAV_ITEMS = [
    { id: 'vps', label: 'VPS Instances', icon: '🖥️', permission: 'VPS_VIEW' },
    { id: 'dns', label: 'DNS Management', icon: '🌐', permission: 'DNS_VIEW' },
    { id: 'colocation', label: 'Colocation', icon: '🏢', permission: 'COLO_VIEW' },
    { id: 'invoices', label: 'Invoices', icon: '📄', permission: 'INVOICE_VIEW' },
];

const ADMIN_INFRASTRUCTURE_NAV = [
    { id: 'vps-admin', label: 'VPS Admin', icon: '⚙️', permission: 'VPS_ADMIN' },
    { id: 'dns-admin', label: 'DNS Admin', icon: '🔧', permission: 'DNS_ADMIN' },
    { id: 'colo-admin', label: 'Colo Admin', icon: '🏗️', permission: 'COLO_ADMIN' },
    { id: 'freeipa-admin', label: 'FreeIPA', icon: '🔐', permission: 'FREEIPA_ADMIN' },
];

// Add to renderNavigation() function
function renderNavigationInfrastructure() {
    const nav = document.getElementById('infrastructure-nav');
    nav.innerHTML = INFRASTRUCTURE_NAV_ITEMS
        .filter(item => hasPermission(item.permission))
        .map(item => `
            <a href="#" class="nav-item" data-page="${item.id}">
                <span class="nav-icon">${item.icon}</span>
                <span class="nav-label">${item.label}</span>
            </a>
        `).join('');
}
```

### 36.2 VPS Dashboard UI

```javascript
// VPS Instance List View

async function renderVPSDashboard() {
    const container = document.getElementById('main-content');
    
    try {
        const [instances, quotas, profiles] = await Promise.all([
            api.listVpsInstances(),
            api.getVpsQuotas(),
            api.listVpsProfiles(),
        ]);
        
        container.innerHTML = `
            <div class="page-header">
                <h1>VPS Instances</h1>
                <button class="btn btn-primary" onclick="showCreateVpsModal()">
                    + Create Instance
                </button>
            </div>
            
            <!-- Quota Usage -->
            <div class="quota-summary card">
                <h3>Resource Usage</h3>
                <div class="quota-grid">
                    <div class="quota-item">
                        <label>Instances</label>
                        <div class="quota-bar">
                            <div class="quota-fill" style="width: ${(quotas.instances_used / quotas.instances_max) * 100}%"></div>
                        </div>
                        <span>${quotas.instances_used} / ${quotas.instances_max}</span>
                    </div>
                    <div class="quota-item">
                        <label>vCPUs</label>
                        <div class="quota-bar">
                            <div class="quota-fill" style="width: ${(quotas.vcpus_used / quotas.vcpus_max) * 100}%"></div>
                        </div>
                        <span>${quotas.vcpus_used} / ${quotas.vcpus_max}</span>
                    </div>
                    <div class="quota-item">
                        <label>RAM</label>
                        <div class="quota-bar">
                            <div class="quota-fill" style="width: ${(quotas.ram_used_mb / quotas.ram_max_mb) * 100}%"></div>
                        </div>
                        <span>${formatSize(quotas.ram_used_mb)} / ${formatSize(quotas.ram_max_mb)}</span>
                    </div>
                    <div class="quota-item">
                        <label>Storage</label>
                        <div class="quota-bar">
                            <div class="quota-fill" style="width: ${(quotas.storage_used_gb / quotas.storage_max_gb) * 100}%"></div>
                        </div>
                        <span>${quotas.storage_used_gb} GB / ${quotas.storage_max_gb} GB</span>
                    </div>
                </div>
            </div>
            
            <!-- Instance List -->
            <div class="instance-list">
                ${instances.length === 0 ? `
                    <div class="empty-state">
                        <p>No VPS instances yet.</p>
                        <button class="btn btn-primary" onclick="showCreateVpsModal()">
                            Create your first instance
                        </button>
                    </div>
                ` : instances.map(inst => `
                    <div class="instance-card ${inst.status}" data-instance-id="${inst.id}">
                        <div class="instance-header">
                            <span class="instance-name">${escapeHtml(inst.name)}</span>
                            <span class="instance-status status-${inst.status}">${inst.status}</span>
                        </div>
                        <div class="instance-details">
                            <div class="detail">
                                <label>Type</label>
                                <span>${inst.instance_type}</span>
                            </div>
                            <div class="detail">
                                <label>Resources</label>
                                <span>${inst.vcpus} vCPU, ${formatSize(inst.ram_mb)} RAM</span>
                            </div>
                            <div class="detail">
                                <label>IP</label>
                                <span>${inst.ip_address || 'No IP'}</span>
                            </div>
                            <div class="detail">
                                <label>Monthly Est.</label>
                                <span>${formatCurrency(inst.estimated_monthly_cost)}</span>
                            </div>
                        </div>
                        <div class="instance-actions">
                            ${inst.status === 'running' ? `
                                <button class="btn btn-sm" onclick="stopVpsInstance(${inst.id})">Stop</button>
                                <button class="btn btn-sm" onclick="restartVpsInstance(${inst.id})">Restart</button>
                                <button class="btn btn-sm btn-primary" onclick="openVpsConsole(${inst.id})">Console</button>
                            ` : inst.status === 'stopped' ? `
                                <button class="btn btn-sm btn-primary" onclick="startVpsInstance(${inst.id})">Start</button>
                                <button class="btn btn-sm btn-danger" onclick="deleteVpsInstance(${inst.id})">Delete</button>
                            ` : ''}
                            <button class="btn btn-sm" onclick="showVpsDetails(${inst.id})">Details</button>
                        </div>
                    </div>
                `).join('')}
            </div>
        `;
    } catch (error) {
        showError('Failed to load VPS dashboard: ' + error.message);
    }
}

// VPS Create Modal
function showCreateVpsModal() {
    showModal('Create VPS Instance', `
        <form id="create-vps-form" onsubmit="createVpsInstance(event)">
            <div class="form-group">
                <label>Instance Name</label>
                <input type="text" name="name" required pattern="[a-z0-9-]+" 
                       placeholder="my-server" maxlength="64">
                <small>Lowercase letters, numbers, and hyphens only</small>
            </div>
            
            <div class="form-group">
                <label>Instance Type</label>
                <div class="radio-group">
                    <label><input type="radio" name="instance_type" value="container" checked> Container (faster, shared kernel)</label>
                    <label><input type="radio" name="instance_type" value="vm"> Virtual Machine (isolated, slower)</label>
                </div>
            </div>
            
            <div class="form-group">
                <label>Profile</label>
                <select name="profile_id" id="vps-profile-select" onchange="updateVpsCostEstimate()">
                    <!-- Populated dynamically -->
                </select>
            </div>
            
            <div class="form-group">
                <label>Image</label>
                <select name="image_id" id="vps-image-select">
                    <!-- Populated dynamically -->
                </select>
            </div>
            
            <div class="form-group">
                <label>SSH Public Key (optional)</label>
                <textarea name="ssh_key" rows="3" placeholder="ssh-rsa AAAA..."></textarea>
            </div>
            
            <div class="form-group">
                <label><input type="checkbox" name="enroll_freeipa" checked> Enroll in FreeIPA (SSO)</label>
            </div>
            
            <div class="cost-estimate card">
                <h4>Estimated Cost</h4>
                <div id="vps-cost-estimate">Select a profile to see pricing</div>
            </div>
            
            <div class="form-actions">
                <button type="button" class="btn" onclick="closeModal()">Cancel</button>
                <button type="submit" class="btn btn-primary">Create Instance</button>
            </div>
        </form>
    `);
    
    loadVpsProfilesAndImages();
}
```

### 36.3 DNS Management UI

```javascript
// DNS Zone List and Record Editor

async function renderDNSDashboard() {
    const container = document.getElementById('main-content');
    
    try {
        const zones = await api.listDnsZones();
        
        container.innerHTML = `
            <div class="page-header">
                <h1>DNS Management</h1>
                <button class="btn btn-primary" onclick="showCreateZoneModal()">
                    + Create Zone
                </button>
            </div>
            
            <div class="zone-list">
                ${zones.length === 0 ? `
                    <div class="empty-state">
                        <p>No DNS zones yet.</p>
                    </div>
                ` : zones.map(zone => `
                    <div class="zone-card" data-zone="${zone.zone_name}">
                        <div class="zone-header">
                            <span class="zone-name">${escapeHtml(zone.zone_name)}</span>
                            <span class="zone-type">${zone.is_reverse ? 'Reverse' : 'Forward'}</span>
                        </div>
                        <div class="zone-meta">
                            <span>Records: ${zone.record_count}</span>
                            <span>Owner: ${zone.owner_name}</span>
                        </div>
                        <div class="zone-actions">
                            <button class="btn btn-sm btn-primary" onclick="showZoneRecords('${zone.zone_name}')">
                                Manage Records
                            </button>
                            <button class="btn btn-sm" onclick="showZoneDelegations('${zone.zone_name}')">
                                Delegations
                            </button>
                            <button class="btn btn-sm btn-danger" onclick="deleteZone('${zone.zone_name}')">
                                Delete
                            </button>
                        </div>
                    </div>
                `).join('')}
            </div>
        `;
    } catch (error) {
        showError('Failed to load DNS zones: ' + error.message);
    }
}

// DNS Record Editor
async function showZoneRecords(zoneName) {
    try {
        const records = await api.listDnsRecords(zoneName);
        
        showModal(`DNS Records: ${zoneName}`, `
            <div class="record-editor">
                <div class="record-toolbar">
                    <button class="btn btn-primary btn-sm" onclick="showAddRecordForm('${zoneName}')">
                        + Add Record
                    </button>
                    <select id="record-type-filter" onchange="filterRecords()">
                        <option value="">All Types</option>
                        <option value="A">A</option>
                        <option value="AAAA">AAAA</option>
                        <option value="CNAME">CNAME</option>
                        <option value="MX">MX</option>
                        <option value="TXT">TXT</option>
                        <option value="NS">NS</option>
                        <option value="SRV">SRV</option>
                    </select>
                </div>
                
                <table class="records-table">
                    <thead>
                        <tr>
                            <th>Name</th>
                            <th>Type</th>
                            <th>Value</th>
                            <th>TTL</th>
                            <th>Actions</th>
                        </tr>
                    </thead>
                    <tbody>
                        ${records.map(rec => `
                            <tr data-type="${rec.record_type}">
                                <td>${escapeHtml(rec.record_name)}</td>
                                <td><span class="record-type-badge type-${rec.record_type}">${rec.record_type}</span></td>
                                <td class="record-data">${escapeHtml(rec.record_data)}</td>
                                <td>${rec.ttl || 'default'}</td>
                                <td>
                                    <button class="btn btn-xs" onclick="editDnsRecord('${zoneName}', ${JSON.stringify(rec).replace(/"/g, '&quot;')})">Edit</button>
                                    <button class="btn btn-xs btn-danger" onclick="deleteDnsRecord('${zoneName}', '${rec.record_name}', '${rec.record_type}', '${rec.record_data}')">Delete</button>
                                </td>
                            </tr>
                        `).join('')}
                    </tbody>
                </table>
            </div>
        `, 'large');
    } catch (error) {
        showError('Failed to load records: ' + error.message);
    }
}
```

### 36.4 Colocation Dashboard UI

```javascript
// Colocation Dashboard with Rack Visualization

async function renderColocationDashboard() {
    const container = document.getElementById('main-content');
    
    try {
        const [leases, datacenters] = await Promise.all([
            api.listColoLeases(),
            api.listDatacenters(),
        ]);
        
        container.innerHTML = `
            <div class="page-header">
                <h1>Colocation</h1>
                <button class="btn btn-primary" onclick="showNewLeaseWizard()">
                    + Request Lease
                </button>
            </div>
            
            <!-- Active Leases -->
            <div class="section">
                <h2>Your Leases</h2>
                ${leases.length === 0 ? `
                    <div class="empty-state">
                        <p>No active colocation leases.</p>
                    </div>
                ` : `
                    <div class="lease-grid">
                        ${leases.map(lease => `
                            <div class="lease-card status-${lease.status}">
                                <div class="lease-header">
                                    <span class="lease-location">${lease.datacenter_name} / ${lease.rack_name}</span>
                                    <span class="lease-status">${lease.status}</span>
                                </div>
                                <div class="lease-details">
                                    <div class="detail">
                                        <label>Space</label>
                                        <span>U${lease.start_u}-U${lease.end_u} (${lease.u_count}U)</span>
                                    </div>
                                    <div class="detail">
                                        <label>Equipment</label>
                                        <span>${lease.equipment_count} devices</span>
                                    </div>
                                    <div class="detail">
                                        <label>Power</label>
                                        <span>${lease.power_package_name}</span>
                                    </div>
                                    <div class="detail">
                                        <label>Monthly</label>
                                        <span>${formatCurrency(lease.monthly_total)}</span>
                                    </div>
                                </div>
                                <div class="lease-actions">
                                    <button class="btn btn-sm btn-primary" onclick="showLeaseDetails(${lease.id})">
                                        Manage
                                    </button>
                                    <button class="btn btn-sm" onclick="showRackVisualization(${lease.rack_id})">
                                        View Rack
                                    </button>
                                </div>
                            </div>
                        `).join('')}
                    </div>
                `}
            </div>
            
            <!-- Remote Hands -->
            <div class="section">
                <h2>Remote Hands Requests</h2>
                <button class="btn btn-sm" onclick="showRemoteHandsForm()">+ New Request</button>
                <div id="remote-hands-list"></div>
            </div>
        `;
        
        loadRemoteHandsRequests();
    } catch (error) {
        showError('Failed to load colocation data: ' + error.message);
    }
}

// Rack Visualization
async function showRackVisualization(rackId) {
    try {
        const visualization = await api.getRackVisualization(rackId);
        
        showModal(`Rack: ${visualization.rack_name}`, `
            <div class="rack-visualization">
                <div class="rack-diagram">
                    ${renderRackDiagram(visualization)}
                </div>
                <div class="rack-legend">
                    <div class="legend-item"><span class="legend-color available"></span> Available</div>
                    <div class="legend-item"><span class="legend-color occupied"></span> Occupied</div>
                    <div class="legend-item"><span class="legend-color yours"></span> Your Equipment</div>
                </div>
            </div>
        `, 'medium');
    } catch (error) {
        showError('Failed to load rack visualization: ' + error.message);
    }
}

function renderRackDiagram(viz) {
    // Render 42U rack from top to bottom
    let html = '<div class="rack-units">';
    for (let u = viz.total_u; u >= 1; u--) {
        const unit = viz.units[u] || { status: 'available' };
        const classes = ['rack-unit', unit.status];
        if (unit.is_yours) classes.push('yours');
        
        html += `
            <div class="${classes.join(' ')}" data-u="${u}">
                <span class="u-label">U${u}</span>
                ${unit.equipment_name ? `<span class="equipment-name">${escapeHtml(unit.equipment_name)}</span>` : ''}
            </div>
        `;
    }
    html += '</div>';
    return html;
}
```

### 36.5 Invoice Management UI

```javascript
// Invoice List and Payment

async function renderInvoicesDashboard() {
    const container = document.getElementById('main-content');
    
    try {
        const [invoices, summary] = await Promise.all([
            api.listInvoices(),
            api.getBillingSummary(),
        ]);
        
        container.innerHTML = `
            <div class="page-header">
                <h1>Invoices & Billing</h1>
            </div>
            
            <!-- Billing Summary -->
            <div class="billing-summary card">
                <div class="summary-grid">
                    <div class="summary-item">
                        <label>Current Balance</label>
                        <span class="amount">${formatCurrency(summary.ledger_balance)}</span>
                    </div>
                    <div class="summary-item">
                        <label>Outstanding Invoices</label>
                        <span class="amount">${formatCurrency(summary.outstanding_amount)}</span>
                    </div>
                    <div class="summary-item">
                        <label>Est. Monthly</label>
                        <span class="amount">${formatCurrency(summary.estimated_monthly)}</span>
                    </div>
                </div>
            </div>
            
            <!-- Invoice Filters -->
            <div class="invoice-filters">
                <select onchange="filterInvoices(this.value)">
                    <option value="">All Invoices</option>
                    <option value="pending">Pending</option>
                    <option value="paid">Paid</option>
                    <option value="overdue">Overdue</option>
                </select>
            </div>
            
            <!-- Invoice List -->
            <div class="invoice-list">
                ${invoices.length === 0 ? `
                    <div class="empty-state">
                        <p>No invoices yet.</p>
                    </div>
                ` : invoices.map(inv => `
                    <div class="invoice-card status-${inv.status}">
                        <div class="invoice-header">
                            <span class="invoice-number">#${inv.invoice_number}</span>
                            <span class="invoice-status">${inv.status}</span>
                        </div>
                        <div class="invoice-details">
                            <div class="detail">
                                <label>Date</label>
                                <span>${formatDate(inv.created_at)}</span>
                            </div>
                            <div class="detail">
                                <label>Due</label>
                                <span>${formatDate(inv.due_date)}</span>
                            </div>
                            <div class="detail">
                                <label>Amount</label>
                                <span class="amount">${formatCurrency(inv.total_cents / 100)}</span>
                            </div>
                            <div class="detail">
                                <label>Paid</label>
                                <span>${formatCurrency(inv.paid_cents / 100)}</span>
                            </div>
                        </div>
                        <div class="invoice-actions">
                            <button class="btn btn-sm" onclick="showInvoiceDetails(${inv.id})">View</button>
                            ${inv.status === 'pending' || inv.status === 'overdue' ? `
                                <button class="btn btn-sm btn-primary" onclick="payInvoiceWithBalance(${inv.id})">
                                    Pay with Balance
                                </button>
                                <button class="btn btn-sm" onclick="openPaymentLink(${inv.id})">
                                    Pay with Card
                                </button>
                            ` : ''}
                        </div>
                    </div>
                `).join('')}
            </div>
        `;
    } catch (error) {
        showError('Failed to load invoices: ' + error.message);
    }
}
```

### 36.6 User Settings - Infrastructure Section

```javascript
// Add to user settings page

async function renderUserInfrastructureSettings() {
    const container = document.getElementById('infrastructure-settings');
    
    try {
        const [sshKeys] = await Promise.all([
            api.listSshKeys(),
        ]);
        
        container.innerHTML = `
            <!-- SSH Keys -->
            <div class="settings-section">
                <h3>SSH Keys</h3>
                <p class="help-text">SSH keys are synced to FreeIPA and available on all enrolled VPS instances.</p>
                
                <div class="ssh-key-list">
                    ${sshKeys.map(key => `
                        <div class="ssh-key-item">
                            <div class="key-info">
                                <span class="key-fingerprint">${key.fingerprint}</span>
                                <span class="key-type">${key.key_type}</span>
                            </div>
                            <button class="btn btn-xs btn-danger" onclick="removeSshKey('${key.fingerprint}')">
                                Remove
                            </button>
                        </div>
                    `).join('')}
                </div>
                
                <form onsubmit="addSshKey(event)">
                    <div class="form-group">
                        <label>Add SSH Public Key</label>
                        <textarea name="public_key" rows="3" required
                                  placeholder="ssh-rsa AAAA... user@host"></textarea>
                    </div>
                    <button type="submit" class="btn btn-primary">Add Key</button>
                </form>
            </div>
            
            <!-- Default Instance Settings -->
            <div class="settings-section">
                <h3>VPS Defaults</h3>
                <form onsubmit="saveVpsDefaults(event)">
                    <div class="form-group">
                        <label>
                            <input type="checkbox" name="auto_enroll_freeipa" checked>
                            Auto-enroll new instances in FreeIPA
                        </label>
                    </div>
                    <div class="form-group">
                        <label>Default SSH Key</label>
                        <select name="default_ssh_key">
                            <option value="">None</option>
                            ${sshKeys.map(key => `
                                <option value="${key.fingerprint}">${key.fingerprint}</option>
                            `).join('')}
                        </select>
                    </div>
                    <button type="submit" class="btn btn-primary">Save Defaults</button>
                </form>
            </div>
        `;
    } catch (error) {
        showError('Failed to load infrastructure settings: ' + error.message);
    }
}
```

### 36.8 Admin Settings - Infrastructure Section

```javascript
// Admin infrastructure settings

async function renderAdminInfrastructureSettings() {
    // Only render if user has admin permissions
    if (!hasPermission('VPS_ADMIN') && !hasPermission('DNS_ADMIN') && !hasPermission('COLO_ADMIN')) {
        return;
    }
    
    const container = document.getElementById('admin-infrastructure-settings');
    
    container.innerHTML = `
        <div class="admin-tabs">
            <button class="tab active" data-tab="vps-admin">VPS</button>
            <button class="tab" data-tab="dns-admin">DNS</button>
            <button class="tab" data-tab="colo-admin">Colocation</button>
            <button class="tab" data-tab="email-admin">Email</button>
        </div>
        
        <div id="admin-tab-content"></div>
    `;
    
    // Load VPS admin by default
    renderAdminVpsSettings();
}

async function renderAdminVpsSettings() {
    const container = document.getElementById('admin-tab-content');
    
    try {
        const [pricing, quotaDefaults] = await Promise.all([
            api.getVpsPricing(),
            api.request('GET', '/vps/admin/quota-defaults'),
        ]);
        
        container.innerHTML = `
            <!-- Pricing Configuration -->
            <div class="admin-section">
                <h3>VPS Pricing</h3>
                <form onsubmit="saveVpsPricing(event)">
                    <div class="form-row">
                        <div class="form-group">
                            <label>CPU (per vCPU/hour)</label>
                            <input type="number" name="cpu_rate" step="0.0001" 
                                   value="${pricing.cpu_rate_per_hour}">
                        </div>
                        <div class="form-group">
                            <label>RAM (per GB/hour)</label>
                            <input type="number" name="ram_rate" step="0.0001"
                                   value="${pricing.ram_rate_per_gb_hour}">
                        </div>
                        <div class="form-group">
                            <label>Storage (per GB/hour)</label>
                            <input type="number" name="storage_rate" step="0.0001"
                                   value="${pricing.storage_rate_per_gb_hour}">
                        </div>
                    </div>
                    <div class="form-group">
                        <label>VM Multiplier</label>
                        <input type="number" name="vm_multiplier" step="0.1"
                               value="${pricing.vm_multiplier}">
                        <small>Multiplier applied to VM pricing vs containers</small>
                    </div>
                    <button type="submit" class="btn btn-primary">Save Pricing</button>
                </form>
            </div>
            
            <!-- Default Quotas -->
            <div class="admin-section">
                <h3>Default Quotas</h3>
                <form onsubmit="saveVpsQuotaDefaults(event)">
                    <div class="form-row">
                        <div class="form-group">
                            <label>Max Instances</label>
                            <input type="number" name="max_instances" value="${quotaDefaults.max_instances}">
                        </div>
                        <div class="form-group">
                            <label>Max vCPUs</label>
                            <input type="number" name="max_vcpus" value="${quotaDefaults.max_vcpus}">
                        </div>
                        <div class="form-group">
                            <label>Max RAM (MB)</label>
                            <input type="number" name="max_ram_mb" value="${quotaDefaults.max_ram_mb}">
                        </div>
                        <div class="form-group">
                            <label>Max Storage (GB)</label>
                            <input type="number" name="max_storage_gb" value="${quotaDefaults.max_storage_gb}">
                        </div>
                    </div>
                    <button type="submit" class="btn btn-primary">Save Defaults</button>
                </form>
            </div>
            
            <!-- Profile Management -->
            <div class="admin-section">
                <h3>VPS Profiles</h3>
                <button class="btn btn-primary btn-sm" onclick="showCreateProfileModal()">+ Create Profile</button>
                <div id="vps-profiles-list"></div>
            </div>
            
            <!-- Image Management -->
            <div class="admin-section">
                <h3>Images</h3>
                <button class="btn btn-sm" onclick="refreshImages()">Refresh from LXD</button>
                <div id="vps-images-list"></div>
            </div>
        `;
        
        loadVpsProfiles();
        loadVpsImages();
    } catch (error) {
        showError('Failed to load VPS admin settings: ' + error.message);
    }
}

async function renderAdminEmailSettings() {
    const container = document.getElementById('admin-tab-content');
    
    try {
        const [domains, tiers] = await Promise.all([
            api.listEmailDomains(),
            api.listEmailTiers(),
        ]);
        
        container.innerHTML = `
            <!-- Domains -->
            <div class="admin-section">
                <h3>Email Domains</h3>
                <button class="btn btn-primary btn-sm" onclick="showAddDomainModal()">+ Add Domain</button>
                
                <table class="admin-table">
                    <thead>
                        <tr>
                            <th>Domain</th>
                            <th>Primary</th>
                            <th>Active</th>
                            <th>Allows Registration</th>
                            <th>Price/mo</th>
                            <th>Actions</th>
                        </tr>
                    </thead>
                    <tbody>
                        ${domains.map(d => `
                            <tr>
                                <td>${escapeHtml(d.domain)}</td>
                                <td>${d.is_primary ? '✓' : ''}</td>
                                <td>${d.is_active ? '✓' : ''}</td>
                                <td>${d.allows_registration ? '✓' : ''}</td>
                                <td>${formatCurrency(d.base_price_cents / 100)}</td>
                                <td>
                                    <button class="btn btn-xs" onclick="editDomain(${d.id})">Edit</button>
                                </td>
                            </tr>
                        `).join('')}
                    </tbody>
                </table>
            </div>
            
            <!-- Quota Tiers -->
            <div class="admin-section">
                <h3>Email Quota Tiers</h3>
                <button class="btn btn-primary btn-sm" onclick="showCreateTierModal()">+ Create Tier</button>
                
                <table class="admin-table">
                    <thead>
                        <tr>
                            <th>Name</th>
                            <th>Quota</th>
                            <th>Max Addresses</th>
                            <th>Max Aliases</th>
                            <th>Price/mo</th>
                            <th>Default</th>
                            <th>Actions</th>
                        </tr>
                    </thead>
                    <tbody>
                        ${tiers.map(t => `
                            <tr>
                                <td>${escapeHtml(t.name)}</td>
                                <td>${formatSize(t.quota_mb)}</td>
                                <td>${t.max_addresses}</td>
                                <td>${t.max_aliases}</td>
                                <td>${formatCurrency(t.monthly_price_cents / 100)}</td>
                                <td>${t.is_default ? '✓' : ''}</td>
                                <td>
                                    <button class="btn btn-xs" onclick="editTier(${t.id})">Edit</button>
                                </td>
                            </tr>
                        `).join('')}
                    </tbody>
                </table>
            </div>
        `;
    } catch (error) {
        showError('Failed to load email admin settings: ' + error.message);
    }
}
```

---

## File Structure Summary

```
txwtf/
├── core/
│   ├── __init__.py          # Modified: auth backend factory, login flow, caching
│   ├── freeipa.py           # NEW: FreeIPA client, auth backend, SSO, sync,
│   │                        #      host/HBAC/sudo/SSH/service/DNS models & methods
│   ├── lxd.py               # NEW: LXD/Incus client, instance/profile/image models
│   ├── vps_billing.py       # NEW: VPS billing service, usage tracking, ledger integration
│   ├── colocation.py        # NEW: Colocation models, lease/equipment/IP management
│   ├── colo_billing.py      # NEW: Colocation billing service, monthly invoicing
│   ├── square.py            # NEW: Square API client, invoice creation, payment sync
│   ├── invoice_service.py   # NEW: Unified invoice service for all billing types
│   ├── mailinabox.py        # NEW: Mail-in-a-Box API client, user/alias management
│   ├── email_service.py     # NEW: Email provisioning, default address creation
│   ├── email_sync.py        # NEW: Password sync between TX.WTF and Mail-in-a-Box
│   ├── email_billing.py     # NEW: Email billing service, tier management
│   ├── infrastructure_events.py # NEW: Event emission helpers for infrastructure
│   ├── codes.py             # Modified: new permission codes (auth + resource + DNS + VPS + colo + invoice + email)
│   ├── events.py            # Modified: new EventType and EventCategory values for infrastructure
│   └── model.py             # Modified: User model fields, FreeIPAAuthCache,
│                            #           DNSZoneOwnership, DNSZoneDelegation,
│                            #           IPAddressAssignment, VPSInstance, VPSBillingProfile,
│                            #           VPSResourceQuota, VPSBillingEvent,
│                            #           DataCenterDB, RackDB, ColoLeaseDB, ColoEquipmentDB,
│                            #           SquareInvoiceDB, SquareWebhookEventDB,
│                            #           EmailDomainDB, EmailAddressDB, EmailAliasDB,
│                            #           EmailQuotaTierDB, UserEmailSettingsDB, EmailBillingRecordDB tables
├── api/
│   ├── __init__.py          # Modified: include all routers, SPNEGO middleware
│   ├── freeipa.py           # NEW: FreeIPA API endpoints (auth + resource mgmt)
│   ├── dns.py               # NEW: DNS management API endpoints
│   ├── vps.py               # NEW: VPS instance management API endpoints
│   ├── vps_admin.py         # NEW: VPS admin endpoints (pricing, quotas)
│   ├── colocation.py        # NEW: Colocation API (leases, equipment, IPs, billing)
│   ├── invoices.py          # NEW: Invoice viewing and payment API
│   ├── square_webhooks.py   # NEW: Square webhook handlers
│   └── email.py             # NEW: Email address/alias/quota management API
├── client/
│   └── txwtf_client.py      # Modified: add FreeIPAAPI, DNSAPI, VPSAPI, ColocationAPI, InvoiceAPI classes
├── static/
│   └── js/
│       ├── api.js           # Modified: add FreeIPA, DNS, VPS, Colocation, Invoice, Email API methods
│       ├── app.js           # Modified: add infrastructure navigation, VPS/DNS/Colo/Email/Invoice dashboards,
│       │                    #           admin settings pages, user settings sections
│       ├── vps-console.js   # NEW: WebSocket-based VPS console terminal emulator
│       ├── rack-visualization.js # NEW: Interactive rack diagram component
│       └── dns-editor.js    # NEW: DNS record table editor component
├── services/
│   ├── freeipa_enrollment.py # NEW: FreeIPA VM enrollment service
│   ├── vps_scheduler.py     # NEW: VPS billing scheduler (hourly billing job)
│   ├── quota_service.py     # NEW: Resource quota enforcement
│   ├── colo_billing_scheduler.py # NEW: Colocation monthly billing job
│   ├── square_sync.py       # NEW: Square invoice sync service
│   └── email_billing_scheduler.py # NEW: Monthly email billing job
tests/
├── conftest.py              # Modified: FreeIPA + LXD + Square + Email fixtures
├── test_freeipa.py          # NEW: FreeIPA unit tests with mocks
├── test_freeipa_dns.py      # NEW: DNS management unit tests
├── test_vps.py              # NEW: VPS instance management unit tests
├── test_vps_billing.py      # NEW: VPS billing unit tests
├── test_vps_quotas.py       # NEW: Resource quota unit tests
├── test_colocation.py       # NEW: Colocation lease/equipment unit tests
├── test_colo_billing.py     # NEW: Colocation billing unit tests
├── test_square.py           # NEW: Square integration unit tests
├── test_invoices.py         # NEW: Invoice API unit tests
├── test_email.py            # NEW: Email address management unit tests
├── test_email_billing.py    # NEW: Email billing unit tests
├── test_client_infrastructure.py # NEW: Client SDK infrastructure API tests
├── mocks/
│   ├── freeipa_mock.py      # NEW: Mock FreeIPA client
│   ├── lxd_mock.py          # NEW: Mock LXD client
│   ├── square_mock.py       # NEW: Mock Square API client
│   └── mailinabox_mock.py   # NEW: Mock Mail-in-a-Box API client
├── integration/
│   ├── test_freeipa_integration.py      # NEW: FreeIPA integration tests
│   ├── test_freeipa_dns_integration.py  # NEW: DNS integration tests
│   ├── test_vps_integration.py          # NEW: VPS integration tests
│   ├── test_vps_billing_integration.py  # NEW: VPS billing integration tests
│   ├── test_colocation_integration.py   # NEW: Colocation integration tests
│   ├── test_square_integration.py       # NEW: Square API integration tests
│   └── test_email_integration.py        # NEW: Mail-in-a-Box integration tests
└── fixtures/
    ├── krb5.conf            # NEW: Test Kerberos config
    └── lxd-preseed.yaml     # NEW: LXD test configuration
scripts/
├── freeipa-integration-test.sh      # NEW: FreeIPA test runner
├── freeipa-test-setup.sh            # NEW: FreeIPA test data setup
├── freeipa-schema-install.sh        # NEW: Custom LDAP schema
├── lxd-test-setup.sh                # NEW: LXD test environment setup
├── vps-billing-cron.py              # NEW: Hourly billing job script
├── colo-billing-cron.py             # NEW: Monthly colocation billing job
└── email-billing-cron.py            # NEW: Monthly email billing job
docker-compose.freeipa-test.yml      # NEW: FreeIPA test stack
docker-compose.lxd-test.yml          # NEW: LXD test stack (nested LXD)
docker-compose.mailinabox-test.yml   # NEW: Mail-in-a-Box test stack
Dockerfile.freeipa-test              # NEW: FreeIPA-enabled image
Dockerfile.lxd-test                  # NEW: LXD-enabled test image
docs/
├── FREEIPA_INTEGRATION.md           # NEW: FreeIPA user documentation
├── FREEIPA_DNS.md                   # NEW: DNS management documentation
├── VPS_USER_GUIDE.md                # NEW: VPS user documentation
├── VPS_ADMIN_GUIDE.md               # NEW: VPS admin documentation (pricing, quotas)
├── VPS_BILLING.md                   # NEW: Billing documentation
├── COLOCATION_USER_GUIDE.md         # NEW: Colocation user documentation
├── COLOCATION_ADMIN_GUIDE.md        # NEW: Colocation admin documentation
├── SQUARE_INTEGRATION.md            # NEW: Square invoice integration guide
├── EMAIL_USER_GUIDE.md              # NEW: Email service user documentation
├── EMAIL_ADMIN_GUIDE.md             # NEW: Email domain/tier admin documentation
└── CLOUD_INFRASTRUCTURE_PLAN.md     # THIS FILE: Implementation plan
```

---

## Implementation Order

| Phase | Effort | Dependencies |
|-------|--------|--------------|
| **Part I: Identity & Access Management** | | |
| 1. Core FreeIPA Client | 3-4 days | None |
| 2. Auth Flow Integration | 2-3 days | Phase 1 |
| 3. User Registration | 2-3 days | Phase 1-2 |
| 4. Bidirectional Group Sync | 2-3 days | Phase 2 |
| 5. Permission Codes | 1 day | Phase 4 |
| 6. Caching Implementation | 2 days | Phase 2 |
| 7. API Endpoints | 2 days | Phase 1-6 |
| 8. Configuration | 1 day | Phase 1-7 |
| 9. Unit Tests (Mocked) | 3-4 days | Phase 1-8 |
| 10. Integration Tests | 4-5 days | Phase 1-9 |
| 11. Documentation | 1-2 days | Phase 1-10 |
| **Part II: Infrastructure Management** | | |
| 12a. Host Management | 2-3 days | Phase 1, 7 |
| 12b. HBAC Rules | 3-4 days | Phase 12a |
| 12c. Sudo Rules | 3-4 days | Phase 12a |
| 12d. SSH Key Management | 1-2 days | Phase 1, 7 |
| 12e. Service Principals | 1-2 days | Phase 1, 7 |
| 12f. Access Overview & Simulation | 2-3 days | Phase 12a-12c |
| 12g. Resource Mgmt Tests | 3-4 days | Phase 12a-12f |
| 13a. DNS Zone Management | 2-3 days | Phase 1, 7 |
| 13b. DNS Record Management | 2-3 days | Phase 13a |
| 13c. Zone Ownership (User/Group) | 2-3 days | Phase 13a |
| 13d. Subdomain Delegation | 3-4 days | Phase 13c |
| 13e. External NS Delegation | 1-2 days | Phase 13a |
| 13f. Reverse DNS / PTR Records | 2-3 days | Phase 13a |
| 13g. IP Address Assignments | 2-3 days | Phase 13f |
| 13h. Group DNS Settings | 1-2 days | Phase 13c |
| 13i. DNS Tests | 3-4 days | Phase 13a-13h |
| **Part III: VPS & Virtualization** | | |
| 14a. LXD Client Module | 3-4 days | None |
| 14b. LXD Configuration | 1-2 days | Phase 14a |
| 15a. Instance CRUD Operations | 3-4 days | Phase 14a |
| 15b. Instance Actions (start/stop) | 2-3 days | Phase 15a |
| 15c. Console & Exec | 2-3 days | Phase 15a |
| 15d. Snapshots | 2-3 days | Phase 15a |
| 15e. Instance Stats | 1-2 days | Phase 15a |
| 16a. Billing Profiles | 2-3 days | Phase 15a |
| 16b. Image Registry | 2-3 days | Phase 14a |
| 16c. Custom Profiles | 2-3 days | Phase 16a |
| 17a. Private Networks | 3-4 days | Phase 14a |
| 17b. IP Allocation | 2-3 days | Phase 17a, 13g |
| 17c. Network Quotas | 1-2 days | Phase 17a |
| 18a. FreeIPA Enrollment Service | 3-4 days | Phase 1, 15a |
| 18b. Cloud-init Integration | 2-3 days | Phase 18a |
| 18c. Auto-HBAC Rules | 2-3 days | Phase 18a, 12b |
| **Part IV: Billing & Resource Management** | | |
| 19a. Pricing Models | 2-3 days | Phase 16a |
| 19b. Pricing API | 1-2 days | Phase 19a |
| 19c. Price Calculator | 1-2 days | Phase 19a |
| 20a. Quota Models | 2-3 days | None |
| 20b. Quota Enforcement | 3-4 days | Phase 20a, 15a |
| 20c. Quota Admin API | 2-3 days | Phase 20a |
| 21a. Usage Tracking Models | 2-3 days | Phase 15a |
| 21b. Billing Events | 2-3 days | Phase 21a |
| 21c. Billing Service | 3-4 days | Phase 21a, 21b |
| 21d. Billing API | 2-3 days | Phase 21c |
| 22a. Bank Integration | 3-4 days | Phase 21c |
| 22b. Low Balance Handling | 2-3 days | Phase 22a |
| 22c. Billing Scheduler | 2-3 days | Phase 22a |
| **Part V: Data Center & Colocation** | | |
| 23a. Data Center Models | 2-3 days | None |
| 23b. Rack Models | 2-3 days | Phase 23a |
| 23c. Rack Unit Management | 2-3 days | Phase 23b |
| 23d. Lease Models | 3-4 days | Phase 23c |
| 23e. Rack Visualization API | 2-3 days | Phase 23b |
| 24a. Equipment Models | 2-3 days | Phase 23d |
| 24b. Equipment Registration | 2-3 days | Phase 24a |
| 24c. Location Tracking | 1-2 days | Phase 24a |
| 24d. Power Control / IPMI | 2-3 days | Phase 24a |
| 24e. Remote Hands System | 3-4 days | Phase 23d |
| 25a. Colo IP Block Models | 2-3 days | Phase 23a |
| 25b. IP Assignment API | 2-3 days | Phase 25a |
| 25c. FreeIPA PTR Integration | 1-2 days | Phase 25b, 13f |
| 25d. VLAN Management | 2-3 days | Phase 25a |
| 26a. Power Package Models | 1-2 days | Phase 23a |
| 26b. Bandwidth Package Models | 1-2 days | Phase 23a |
| 26c. Package Assignment API | 2-3 days | Phase 26a, 26b |
| 26d. Usage Tracking | 2-3 days | Phase 26c |
| 27a. Colo Pricing Config | 2-3 days | Phase 23d |
| 27b. Colo Billing Service | 3-4 days | Phase 27a, 22a |
| 27c. Monthly Invoice Generation | 2-3 days | Phase 27b |
| 27d. Billing Scheduler | 1-2 days | Phase 27c |
| **Part VI: External Payment Integration** | | |
| 28a. Square Client Module | 2-3 days | None |
| 28b. Customer Management | 1-2 days | Phase 28a |
| 28c. Invoice Creation | 2-3 days | Phase 28a, 28b |
| 28d. Invoice Models | 1-2 days | Phase 28c |
| 28e. Unified Invoice Service | 2-3 days | Phase 28c, 21c, 27b |
| 29a. Internal→Square Sync | 2-3 days | Phase 28c |
| 29b. Square Webhooks | 2-3 days | Phase 28a |
| 29c. Square→Ledger Sync | 2-3 days | Phase 29b, 22a |
| 29d. Invoice API | 1-2 days | Phase 28d |
| **Testing & Documentation** | | |
| VPS Unit Tests | 4-5 days | Phase 14-18 |
| VPS Integration Tests | 5-6 days | Phase 14-22 |
| VPS Documentation | 3-4 days | Phase 14-22 |
| Colocation Unit Tests | 3-4 days | Phase 23-27 |
| Colocation Integration Tests | 3-4 days | Phase 23-27 |
| Colocation Documentation | 2-3 days | Phase 23-27 |
| Square Unit Tests | 2-3 days | Phase 28-29 |
| Square Integration Tests | 2-3 days | Phase 28-29 |
| Square Documentation | 1-2 days | Phase 28-29 |
| **Part VIII: Event System Integration** | | |
| 33a. Event Types Definition | 1-2 days | None |
| 33b. Event Emission Helpers | 1-2 days | Phase 33a |
| 33c. FreeIPA Event Integration | 1-2 days | Phase 1-13, 33b |
| 33d. DNS Event Integration | 1-2 days | Phase 13, 33b |
| 33e. VPS Event Integration | 1-2 days | Phase 14-18, 33b |
| 33f. Colocation Event Integration | 1-2 days | Phase 23-27, 33b |
| 33h. Invoice Event Integration | 1 day | Phase 28-29, 33b |
| 33i. WebSocket Subscriptions | 1-2 days | Phase 33b |
| Event System Unit Tests | 2-3 days | Phase 33 |
| **Part IX: Client SDK & Web Frontend** | | |
| 34a. FreeIPA Client API Class | 1-2 days | Phase 7 |
| 34b. DNS Client API Class | 1 day | Phase 13 |
| 34c. VPS Client API Class | 1-2 days | Phase 15-18 |
| 34d. Colocation Client API Class | 1-2 days | Phase 23-27 |
| 34e. Invoice Client API Class | 1 day | Phase 28-29 |
| 34f. Client SDK Unit Tests | 2-3 days | Phase 34a-34e |
| 35a. JS API FreeIPA Methods | 1 day | Phase 34a |
| 35b. JS API DNS Methods | 1 day | Phase 34b |
| 35c. JS API VPS Methods | 1-2 days | Phase 34c |
| 35d. JS API Colocation Methods | 1-2 days | Phase 34d |
| 35e. JS API Invoice Methods | 1 day | Phase 34e |
| 36a. Navigation Updates | 1 day | Phase 35a-35e |
| 36b. VPS Dashboard UI | 2-3 days | Phase 35c |
| 36c. VPS Console Component | 2-3 days | Phase 36b |
| 36d. DNS Management UI | 2-3 days | Phase 35b |
| 36e. Colocation Dashboard UI | 2-3 days | Phase 35d |
| 36f. Rack Visualization Component | 2-3 days | Phase 36e |
| 36h. Invoice Dashboard UI | 1-2 days | Phase 35e |
| 36i. User Infrastructure Settings | 1-2 days | Phase 36b-36h |
| 36j. Admin VPS Settings | 1-2 days | Phase 36b |
| 36k. Admin DNS Settings | 1 day | Phase 36d |
| 36l. Admin Colocation Settings | 1-2 days | Phase 36e |
| Frontend Unit Tests | 3-4 days | Phase 36 |
| Frontend E2E Tests | 3-4 days | Phase 36 |

**Part I: Identity & Access (Phases 1-11): 23-30 days**  
**Part II: Infrastructure (Phases 12-13): 33-45 days**  
**Part III: VPS & Virtualization (Phases 14-18): 25-35 days**  
**Part IV: Billing & Resources (Phases 19-22): 20-28 days**  
**Part V: Data Center & Colocation (Phases 23-27): 20-25 days**  
**Part VI: External Payment Integration (Phases 28-29): 10-15 days**  
**Part VIII: Event System Integration (Phase 33): 8-12 days**  
**Part IX: Client SDK & Web Frontend (Phases 34-36): 30-45 days**  
**Testing & Documentation: 32-44 days**  
**Total Estimated Effort: 165-230 days** *(Part VII Email Services, 15-20 days, has shipped)*

---

## Key Design Decisions Summary

| Decision | Choice | Rationale |
|----------|--------|-----------|
| **Identity & Access** | | *Replaced by [FREEIPA_INTEGRATION.md](FREEIPA_INTEGRATION.md) (D1-D10); the rows below are the February plan* |
| Cache TTL | 30 days (configurable) | Matches Windows AD offline cache, good for intermittent connectivity |
| Registration | Flag-based (`auth_provider`) | Explicit choice, no magic detection |
| Group Sync | Bidirectional | Keep both systems in sync per user request |
| Custom Attrs | LDAP schema extension | Allows FreeIPA to be authoritative for user data |
| SSO | SPNEGO/Kerberos | Industry standard, works with browsers |
| Offline Auth | Cache with grace period | Maintains usability when FreeIPA unavailable |
| **Infrastructure** | | |
| Resource Management | Full HBAC/Sudo/SSH/Service support | Makes TX.WTF a comprehensive FreeIPA web admin |
| Separation of Duties | Granular permission codes | Host, HBAC, Sudo, SSH, DNS, VPS permissions are separate |
| DNS Ownership | User and Group ownership | Flexible ownership model for shared domains |
| Subdomain Delegation | User-to-user and group-to-group | Enables VPS-style subdomain provisioning |
| PTR Records | Tied to IP assignments | Users can only set PTR for assigned IPs |
| Delegation Depth | Configurable (default 5) | Prevents abuse while allowing flexible hierarchies |
| External NS | NS record delegation | Users can delegate to external providers like Cloudflare |
| **VPS & Virtualization** | | |
| Virtualization | LXD/Incus | Unified API for containers and VMs, clustering, live migration |
| Instance Types | Containers + VMs | Containers for efficiency, VMs for isolation |
| Profiles | System + Custom | Admin-defined tiers, users can create custom within limits |
| VM Authentication | FreeIPA auto-enrollment | SSO for VMs using existing credentials |
| Enrollment | cloud-init + OTP | Automated, secure enrollment for Linux VMs |
| Image Registry | Curated catalog | Admin-approved images with metadata |
| **Billing & Resources** | | |
| Billing Integration | TX.WTF Banking Ledger | Leverage existing financial infrastructure |
| Pricing Model | Per-hour, per-resource | Granular: CPU, RAM, disk, IPs all priced separately |
| Billing Granularity | Hourly | Balance between accuracy and overhead |
| Quotas | Per-user and per-group | Flexible limits for individuals and teams |
| Low Balance | Suspend with grace period | Allow time to add funds before data loss |
| Storage Tiers | Per-pool pricing | Different prices for SSD, NVMe, HDD |
| VM Multiplier | 1.5x container price | VMs require more host resources |
| **Data Center & Colocation** | | |
| Rack Space Pricing | Per U per month | Industry standard pricing model |
| Lease Types | Month-to-month + contracts | Flexibility for short/long-term customers |
| Equipment Tracking | Full machine specs + location | Machine name, serial, specs, rack U position |
| Power Packages | Base included + upgrades | Base power in lease, upgrade circuits available |
| Bandwidth Packages | Shared + dedicated options | 95th percentile billing for overages |
| IP Management | Block allocation + per-IP | Ranges assigned to leases, individual to equipment |
| Remote Hands | Integrated ticketing | Full lifecycle from request to billing |
| Colo Billing | Monthly invoicing to ledger | Integrates with existing banking infrastructure |
| **External Payment Integration** | | |
| Payment Provider | Square | Already in use, robust Invoices API |
| Invoice Creation | Unified service | Single service creates invoices for VPS, colo, DNS |
| Payment Methods | Card + ACH | Square supports credit/debit cards and bank transfers |
| Bidirectional Sync | Webhooks + API | Internal payment marks Square paid, Square payment credits ledger |
| Customer Linking | Square Customer API | TX.WTF users/groups linked to Square customers |
| Idempotency | Event ID tracking | Webhook events logged to prevent double-processing |
| Internal Payment Option | Pay with balance | Users can pay invoices with internal ledger balance |
| **Event System Integration** | | |
| Event Bus | TX.WTF existing event system | Leverage existing EventBus, TxEvent, EventType infrastructure |
| Event Granularity | Per-action events | Every state change emits a specific event |
| Event Categories | Infrastructure, Invoice | New categories for cloud platform events (Email events shipped, see EMAIL.md) |
| Channel Hierarchy | `events.infrastructure.<subsystem>.<id>` | Hierarchical channels for subscription filtering |
| WebSocket Support | Real-time subscriptions | Users subscribe to events for their resources |
| Audit Integration | Events enable audit logging | All events can be logged for compliance |
| **Client SDK & Web Frontend** | | |
| Python Client Pattern | Class per subsystem | FreeIPAAPI, DNSAPI, VPSAPI, etc. follow existing pattern |
| Client Initialization | Aggregated in TxwtfClient | All API classes instantiated via main client object |
| JS API Pattern | Methods on TxwtfAPI class | Follows existing api.js structure |
| SPA Navigation | Hierarchical infrastructure nav | Separate nav section for infrastructure features |
| VPS Console | xterm.js + WebSocket | Industry-standard terminal emulator in browser |
| Rack Visualization | Custom canvas/SVG component | 42U rack with color-coded availability |
| DNS Editor | Table-based record editor | Inline add/edit/delete with type filtering |
| Admin Settings | Tabbed settings pages | Separate tabs for VPS, DNS, Colo admin |
| User Settings | Section-based | SSH keys, VPS defaults in user settings |
| State Management | Existing app.js state pattern | Use existing global state object pattern |
| Real-time Updates | WebSocket event subscriptions | UI updates when infrastructure events received |

---

## Checklist

### Phase 1: Core FreeIPA Client Module
- [ ] Create `txwtf/core/freeipa.py`
- [ ] Add `FreeIPAClient` class
- [ ] Add `FreeIPAConfig` dataclass
- [ ] Add `FreeIPAUser` and `FreeIPAGroup` models
- [ ] Add `FreeIPAAuthBackend` interface
- [ ] Add `FreeIPAKerberosValidator` for SSO
- [ ] Add dependencies to `pyproject.toml`

### Phase 2: Authentication Flow Integration
- [ ] Modify `execute_login()` for multi-backend support
- [ ] Add `freeipa_authenticate()` function
- [ ] Add `sync_freeipa_user()` function
- [ ] Add `get_auth_backend()` factory
- [ ] Add cache management functions
- [ ] Modify User model with new fields

### Phase 3: User Registration with FreeIPA Support
- [ ] Modify `register_user()` for auth_provider flag
- [ ] Add `freeipa_register_user()` function
- [ ] Add `AuthProvider` enum to API models
- [ ] Create FreeIPA custom schema script
- [ ] Implement custom attribute sync

### Phase 4: Bidirectional Group Sync
- [ ] Add `sync_freeipa_groups_bidirectional()`
- [ ] Add `push_group_to_freeipa()`
- [ ] Add `pull_group_from_freeipa()`
- [ ] Implement conflict resolution
- [ ] Add group mapping configuration

### Phase 5: Permission & Group Mapping
- [ ] Add new permission codes to `codes.py`
- [ ] Add permission info descriptions
- [ ] Update permission documentation

### Phase 6: Caching Implementation
- [ ] Add `FreeIPAAuthCache` model
- [ ] Implement cache TTL settings
- [ ] Add offline authentication flow
- [ ] Add cache invalidation API

### Phase 7: API Endpoints
- [ ] Create `txwtf/api/freeipa.py` router
- [ ] Add status endpoint
- [ ] Add sync endpoints
- [ ] Add config endpoints
- [ ] Add cache endpoints
- [ ] Add user management endpoints
- [ ] Add SPNEGO/negotiate endpoint
- [ ] Modify `/user/register` endpoint
- [ ] Modify `/user/login` endpoint

### Phase 8: Configuration & Settings
- [ ] Add environment variable support
- [ ] Add registry/DB settings
- [ ] Document all configuration options

### Phase 9: Unit Testing (Mocked FreeIPA)
- [ ] Create `tests/mocks/freeipa_mock.py`
- [ ] Create `tests/test_freeipa.py`
- [ ] Add FreeIPA fixtures to `conftest.py`
- [ ] Implement all unit test cases

### Phase 10: Integration Testing
- [ ] Create `docker-compose.freeipa-test.yml`
- [ ] Create `Dockerfile.freeipa-test`
- [ ] Create `scripts/freeipa-test-setup.sh`
- [ ] Create `scripts/freeipa-schema-install.sh`
- [ ] Create `scripts/freeipa-integration-test.sh`
- [ ] Create `tests/integration/test_freeipa_integration.py`
- [ ] Create `tests/fixtures/krb5.conf`

### Phase 11: Documentation
- [ ] Create `docs/FREEIPA_INTEGRATION.md`
- [ ] Update `docs/PERMISSIONS.md`
- [ ] Update `docs/DOCKER.md`
- [ ] Update `docs/INTEGRATION_TESTING.md`

### Phase 12: Host & Network Resource Management

#### 12a. Host Management
- [ ] Add `FreeIPAHost` model
- [ ] Add `FreeIPAHostGroup` model
- [ ] Implement `get_hosts()` method
- [ ] Implement `get_host()` method
- [ ] Implement `add_host()` method
- [ ] Implement `delete_host()` method
- [ ] Implement `disable_host()` method
- [ ] Implement `get_host_groups()` method
- [ ] Implement `add_host_to_group()` method
- [ ] Implement `remove_host_from_group()` method
- [ ] Add host management API endpoints
- [ ] Add host permission codes

#### 12b. HBAC Rules
- [ ] Add `FreeIPAHBACRule` model
- [ ] Add `FreeIPAHBACService` model
- [ ] Add `FreeIPAHBACServiceGroup` model
- [ ] Implement `get_hbac_rules()` method
- [ ] Implement `get_hbac_rule()` method
- [ ] Implement `create_hbac_rule()` method
- [ ] Implement `modify_hbac_rule()` method
- [ ] Implement `delete_hbac_rule()` method
- [ ] Implement `enable_hbac_rule()` method
- [ ] Implement `disable_hbac_rule()` method
- [ ] Implement `add_user_to_hbac_rule()` method
- [ ] Implement `add_host_to_hbac_rule()` method
- [ ] Implement `add_service_to_hbac_rule()` method
- [ ] Implement `test_hbac_rule()` method
- [ ] Add HBAC API endpoints
- [ ] Add HBAC permission codes

#### 12c. Sudo Rules
- [ ] Add `FreeIPASudoRule` model
- [ ] Add `FreeIPASudoCommand` model
- [ ] Add `FreeIPASudoCommandGroup` model
- [ ] Implement `get_sudo_rules()` method
- [ ] Implement `get_sudo_rule()` method
- [ ] Implement `create_sudo_rule()` method
- [ ] Implement `modify_sudo_rule()` method
- [ ] Implement `delete_sudo_rule()` method
- [ ] Implement `enable_sudo_rule()` method
- [ ] Implement `disable_sudo_rule()` method
- [ ] Implement `get_sudo_commands()` method
- [ ] Implement `add_sudo_command()` method
- [ ] Add Sudo API endpoints
- [ ] Add Sudo permission codes

#### 12d. SSH Key Management
- [ ] Add `FreeIPASSHKey` model
- [ ] Implement `get_user_ssh_keys()` method
- [ ] Implement `add_user_ssh_key()` method
- [ ] Implement `remove_user_ssh_key()` method
- [ ] Implement `get_host_ssh_keys()` method
- [ ] Add SSH key API endpoints
- [ ] Add SSH key permission codes

#### 12e. Service Principals
- [ ] Add `FreeIPAService` model
- [ ] Implement `get_services()` method
- [ ] Implement `add_service()` method
- [ ] Implement `delete_service()` method
- [ ] Implement `get_service_keytab()` method
- [ ] Add service API endpoints
- [ ] Add service permission codes

#### 12f. Access Overview & Simulation
- [ ] Implement `simulate_user_access()` method
- [ ] Add `/access/user/{username}` endpoint
- [ ] Add `/access/host/{fqdn}` endpoint
- [ ] Add `/access/simulate` endpoint
- [ ] Add access overview permission codes

#### 12g. Resource Management Testing
- [ ] Add host management unit tests
- [ ] Add HBAC rule unit tests
- [ ] Add sudo rule unit tests
- [ ] Add SSH key unit tests
- [ ] Add service principal unit tests
- [ ] Add access simulation unit tests
- [ ] Extend mock FreeIPA client for hosts/rules
- [ ] Add host management integration tests
- [ ] Add HBAC integration tests
- [ ] Add sudo integration tests
- [ ] Add SSH key integration tests
- [ ] Add access simulation integration tests
- [ ] Update `freeipa-test-setup.sh` with test hosts/rules

### Phase 13: DNS & Domain Management

#### 13.0 FreeIPA DNS Setup
- [ ] Document FreeIPA DNS installation options (with or without initial install)
- [ ] Document `ipa-dns-install` for adding DNS to existing FreeIPA
- [ ] Document forwarder configuration
- [ ] Document subdomain delegation from external nameservers
- [ ] Document glue record requirements
- [ ] Document attaching top-level domains to FreeIPA
- [ ] Document registrar nameserver configuration
- [ ] Document FreeIPA DNS replication setup
- [ ] Document firewall rules for public DNS
- [ ] Document security considerations (zone transfers, rate limiting)
- [ ] Create `docs/FREEIPA_DNS_SETUP.md` with detailed procedures

#### 13a. DNS Zone Management
- [ ] Add `FreeIPADNSZone` model
- [ ] Add `FreeIPAReverseZone` model
- [ ] Implement `get_dns_zones()` method
- [ ] Implement `get_dns_zone()` method
- [ ] Implement `create_dns_zone()` method
- [ ] Implement `delete_dns_zone()` method
- [ ] Implement `modify_dns_zone()` method
- [ ] Implement `get_reverse_zones()` method
- [ ] Implement `create_reverse_zone()` method
- [ ] Add zone management API endpoints

#### 13b. DNS Record Management
- [ ] Add `FreeIPADNSRecord` model
- [ ] Add `DNSRecordType` enum (A, AAAA, CNAME, MX, TXT, SRV, NS, PTR, CAA)
- [ ] Implement `get_dns_records()` method
- [ ] Implement `add_dns_record()` method
- [ ] Implement `modify_dns_record()` method
- [ ] Implement `delete_dns_record()` method
- [ ] Add record management API endpoints

#### 13c. Zone Ownership (User/Group)
- [ ] Add `DNSZoneOwnershipDB` SQLModel table
- [ ] Add `DNSOwnerType` enum (user, group)
- [ ] Add `DNSZoneOwnership` Pydantic model
- [ ] Implement `get_zone_owners()` method
- [ ] Implement `add_zone_owner()` method
- [ ] Implement `remove_zone_owner()` method
- [ ] Implement `transfer_zone_ownership()` method
- [ ] Implement `check_zone_access()` helper
- [ ] Add zone ownership API endpoints

#### 13d. Subdomain Delegation
- [ ] Add `DNSZoneDelegationDB` SQLModel table
- [ ] Add `DNSZoneDelegation` Pydantic model
- [ ] Implement `create_subdomain_delegation()` method
- [ ] Implement `revoke_subdomain_delegation()` method
- [ ] Implement `list_received_delegations()` method
- [ ] Implement `validate_delegation_chain()` method
- [ ] Implement `can_delegate_subdomain()` helper
- [ ] Implement `get_effective_zone_owner()` helper
- [ ] Add delegation API endpoints
- [ ] Add max delegation depth configuration

#### 13e. External NS Delegation
- [ ] Implement `add_ns_delegation()` method
- [ ] Implement `get_ns_delegations()` method
- [ ] Implement `remove_ns_delegation()` method
- [ ] Add external NS delegation API endpoints

#### 13f. Reverse DNS / PTR Records
- [ ] Add `FreeIPAPTRRecord` model
- [ ] Implement `get_ptr_record()` method
- [ ] Implement `set_ptr_record()` method
- [ ] Implement `delete_ptr_record()` method
- [ ] Add PTR record API endpoints

#### 13g. IP Address Assignments
- [ ] Add `IPAddressAssignmentDB` SQLModel table
- [ ] Add `IPAddressAssignment` Pydantic model
- [ ] Implement `list_ip_assignments()` method
- [ ] Implement `create_ip_assignment()` method
- [ ] Implement `delete_ip_assignment()` method
- [ ] Implement IP-to-PTR permission verification
- [ ] Add IP assignment API endpoints

#### 13h. Group DNS Settings
- [ ] Add `GroupDNSSettings` model
- [ ] Add `GroupDNSPermissionLevel` enum
- [ ] Implement `get_group_dns_settings()` method
- [ ] Implement `update_group_dns_settings()` method
- [ ] Implement `check_group_dns_access()` helper
- [ ] Add group DNS settings API endpoints

#### 13i. DNS Permission Codes
- [ ] Add `FREEIPA_DNS_VIEW` (950)
- [ ] Add `FREEIPA_DNS_CREATE` (951)
- [ ] Add `FREEIPA_DNS_DELETE` (952)
- [ ] Add `FREEIPA_DNS_RECORDS_MANAGE` (953)
- [ ] Add `FREEIPA_DNS_DELEGATE` (954)
- [ ] Add `FREEIPA_DNS_OWNERSHIP_MANAGE` (955)
- [ ] Add `FREEIPA_DNS_PTR_MANAGE` (956)
- [ ] Add `FREEIPA_DNS_ADMIN` (957)
- [ ] Add `FREEIPA_IP_VIEW` (958)
- [ ] Add `FREEIPA_IP_ASSIGN` (959)
- [ ] Add `FREEIPA_DNS_TRANSFER` (960)
- [ ] Add permission info descriptions

#### 13j. User DNS Summary
- [ ] Add `UserDNSSummary` model
- [ ] Implement `get_my_dns_summary()` endpoint
- [ ] Implement `get_user_dns_summary()` endpoint

#### 13k. DNS Testing
- [ ] Add DNS zone management unit tests
- [ ] Add DNS record management unit tests
- [ ] Add zone ownership unit tests
- [ ] Add subdomain delegation unit tests
- [ ] Add external NS delegation unit tests
- [ ] Add PTR record unit tests
- [ ] Add IP assignment unit tests
- [ ] Add group DNS ownership unit tests
- [ ] Add delegation chain validation tests
- [ ] Extend mock FreeIPA client for DNS
- [ ] Add DNS zone integration tests
- [ ] Add DNS record integration tests
- [ ] Add subdomain delegation integration tests
- [ ] Add PTR record integration tests
- [ ] Update `freeipa-test-setup.sh` with test DNS zones

### Phase 14: LXD/Incus Core Integration

#### 14a. LXD Client Module
- [ ] Create `txwtf/core/lxd.py`
- [ ] Add `LXDConfig` dataclass
- [ ] Add `LXDClient` class with async methods
- [ ] Add `LXDInstance` model
- [ ] Add `LXDInstanceState` model
- [ ] Add `LXDProfile` model
- [ ] Add `LXDImage` model
- [ ] Add `LXDStoragePool` model
- [ ] Add `LXDNetwork` model
- [ ] Add `InstanceType` and `InstanceStatus` enums
- [ ] Implement connection/disconnect methods
- [ ] Add dependencies to `pyproject.toml` (pylxd, aiohttp, websockets)

#### 14b. LXD Configuration
- [ ] Add `LXDSettings` model
- [ ] Add LXD configuration to application settings
- [ ] Implement LXD connection factory
- [ ] Add health check endpoint for LXD connectivity

### Phase 15: VM & Container Management

#### 15a. Instance CRUD Operations
- [ ] Add `VPSInstanceDB` SQLModel table
- [ ] Add `InstanceOwnerType` enum
- [ ] Create `txwtf/api/vps.py` router
- [ ] Implement `list_instances()` endpoint
- [ ] Implement `get_instance()` endpoint
- [ ] Implement `create_instance()` endpoint
- [ ] Implement `delete_instance()` endpoint
- [ ] Implement `update_instance()` endpoint
- [ ] Add VPS permission codes (1000-1010)

#### 15b. Instance Actions
- [ ] Implement `start_instance()` endpoint
- [ ] Implement `stop_instance()` endpoint
- [ ] Implement `restart_instance()` endpoint
- [ ] Implement `freeze_instance()` endpoint
- [ ] Implement `unfreeze_instance()` endpoint
- [ ] Add billing integration for start/stop events

#### 15c. Console & Exec
- [ ] Implement `get_console_url()` endpoint
- [ ] Implement WebSocket proxy for console
- [ ] Implement `exec_command()` endpoint
- [ ] Add console access token generation
- [ ] Add timeout and security controls

#### 15d. Snapshots
- [ ] Add `VPSSnapshotDB` SQLModel table
- [ ] Implement `list_snapshots()` endpoint
- [ ] Implement `create_snapshot()` endpoint
- [ ] Implement `restore_snapshot()` endpoint
- [ ] Implement `delete_snapshot()` endpoint
- [ ] Add snapshot quota enforcement

#### 15e. Instance Stats
- [ ] Implement `get_instance_stats()` endpoint
- [ ] Implement `get_instance_stats_history()` endpoint
- [ ] Add `VPSUsageStatsDB` table for historical data
- [ ] Create stats collection background job

### Phase 16: Profiles & Images

#### 16a. Billing Profiles
- [ ] Add `VPSBillingProfileDB` SQLModel table
- [ ] Create default system profiles (nano, micro, small, medium, large, xlarge)
- [ ] Implement `list_profiles()` endpoint
- [ ] Implement `get_profile()` endpoint
- [ ] Add profile validation

#### 16b. Image Registry
- [ ] Add `VPSImageDB` SQLModel table
- [ ] Populate default image catalog (Ubuntu, Debian, Fedora, Rocky, Alpine)
- [ ] Implement `list_images()` endpoint
- [ ] Implement `get_image()` endpoint
- [ ] Add image sync from LXD remotes
- [ ] Implement `add_image()` admin endpoint
- [ ] Implement `remove_image()` admin endpoint

#### 16c. Custom Profiles
- [ ] Implement `create_custom_profile()` endpoint
- [ ] Implement `update_custom_profile()` endpoint
- [ ] Implement `delete_custom_profile()` endpoint
- [ ] Add custom profile quota enforcement
- [ ] Add profile pricing calculation
- [ ] Add `VPS_PROFILE_CREATE` permission code

### Phase 17: VPS Networking

#### 17a. Private Networks
- [ ] Add `VPSPrivateNetworkDB` SQLModel table
- [ ] Implement `list_networks()` endpoint
- [ ] Implement `create_network()` endpoint
- [ ] Implement `delete_network()` endpoint
- [ ] Add subnet validation and conflict checking
- [ ] Add LXD network creation integration

#### 17b. IP Allocation
- [ ] Add `VPSIPAllocationDB` SQLModel table
- [ ] Implement `list_allocated_ips()` endpoint
- [ ] Implement `request_ip()` endpoint
- [ ] Implement `release_ip()` endpoint
- [ ] Implement `attach_ip_to_instance()` endpoint
- [ ] Implement `detach_ip_from_instance()` endpoint
- [ ] Implement `set_ip_ptr()` endpoint (integrate with DNS phase)
- [ ] Add IP pool management admin endpoints

#### 17c. Network Quotas
- [ ] Add `VPSNetworkQuotaDB` SQLModel table
- [ ] Implement network quota enforcement
- [ ] Add `VPS_NETWORK_VIEW`, `VPS_NETWORK_CREATE`, `VPS_NETWORK_IP_REQUEST` permission codes

### Phase 18: FreeIPA VM Enrollment

#### 18a. FreeIPA Enrollment Service
- [ ] Create `txwtf/services/freeipa_enrollment.py`
- [ ] Implement `FreeIPAEnrollmentService` class
- [ ] Implement `prepare_enrollment()` method (pre-create host, generate OTP)
- [ ] Implement `verify_enrollment()` method
- [ ] Implement `unenroll_instance()` method

#### 18b. Cloud-init Integration
- [ ] Implement `generate_cloud_init_config()` method
- [ ] Add FreeIPA client package installation
- [ ] Add ipa-client-install command generation
- [ ] Add SSH key injection
- [ ] Add hostname configuration

#### 18c. Auto-HBAC Rules
- [ ] Implement `_add_owner_hbac()` method
- [ ] Create per-user HBAC rules for VPS access
- [ ] Add SSH service to HBAC rules
- [ ] Implement HBAC cleanup on instance deletion

### Phase 19: Pricing Configuration

#### 19a. Pricing Models
- [ ] Add `VPSPricingConfigDB` SQLModel table
- [ ] Add `StoragePoolPricingDB` SQLModel table
- [ ] Create default pricing configuration
- [ ] Implement pricing history tracking

#### 19b. Pricing API
- [ ] Create `txwtf/api/vps_admin.py` router
- [ ] Implement `get_pricing_config()` endpoint
- [ ] Implement `update_pricing_config()` endpoint
- [ ] Implement `get_storage_pool_pricing()` endpoint
- [ ] Implement `set_storage_pool_pricing()` endpoint
- [ ] Add `VPS_PRICING_MANAGE` permission code

#### 19c. Price Calculator
- [ ] Implement `calculate_price()` endpoint
- [ ] Implement `calculate_profile_pricing()` helper
- [ ] Add hourly/daily/monthly price breakdown
- [ ] Add storage pool pricing lookup

### Phase 20: Resource Limits & Quotas

#### 20a. Quota Models
- [ ] Add `VPSResourceQuotaDB` SQLModel table
- [ ] Add `VPSResourceUsageDB` SQLModel table
- [ ] Define default quota values
- [ ] Add quota inheritance (group -> user)

#### 20b. Quota Enforcement
- [ ] Create `txwtf/services/quota_service.py`
- [ ] Implement `QuotaService` class
- [ ] Implement `check_quota()` method
- [ ] Implement `reserve_resources()` method
- [ ] Implement `release_resources()` method
- [ ] Add quota check to instance creation
- [ ] Add quota check to profile changes

#### 20c. Quota Admin API
- [ ] Implement `get_my_quota()` endpoint
- [ ] Implement `get_group_quota()` endpoint
- [ ] Implement `list_quotas()` admin endpoint
- [ ] Implement `set_user_quota()` admin endpoint
- [ ] Implement `set_group_quota()` admin endpoint
- [ ] Implement `get_default_quotas()` admin endpoint
- [ ] Implement `set_default_quotas()` admin endpoint
- [ ] Add `VPS_QUOTA_MANAGE` permission code

### Phase 21: Usage Tracking & Billing

#### 21a. Usage Tracking Models
- [ ] Add `VPSBillingEventDB` SQLModel table
- [ ] Add `VPSBillingPeriodDB` SQLModel table
- [ ] Add `VPSUsageStatsDB` SQLModel table
- [ ] Add billing event types enum

#### 21b. Billing Events
- [ ] Implement `record_event()` method
- [ ] Track start/stop/resize events
- [ ] Calculate running/stopped time from events
- [ ] Add event triggers to instance actions

#### 21c. Billing Service
- [ ] Create `txwtf/core/vps_billing.py`
- [ ] Implement `VPSBillingService` class
- [ ] Implement `calculate_period_charges()` method
- [ ] Implement `process_billing_cycle()` method
- [ ] Add stopped instance discount calculation
- [ ] Add storage-only billing for stopped instances

#### 21d. Billing API
- [ ] Implement `get_billing_summary()` endpoint
- [ ] Implement `get_instance_billing()` endpoint
- [ ] Implement `get_billing_history()` endpoint
- [ ] Implement `estimate_monthly_cost()` endpoint
- [ ] Add `VPS_BILLING_VIEW` permission code

### Phase 22: Banking Ledger Integration

#### 22a. Bank Integration
- [ ] Create `VPSBankingIntegration` class
- [ ] Implement `check_balance()` method
- [ ] Implement `charge_vps_usage()` method
- [ ] Implement `refund_vps_charge()` method
- [ ] Implement `get_vps_spending()` method
- [ ] Add VPS system account to banking ledger
- [ ] Add transaction types for VPS charges/refunds

#### 22b. Low Balance Handling
- [ ] Create `LowBalanceHandler` class
- [ ] Implement `check_and_warn()` method
- [ ] Implement `handle_insufficient_funds()` method
- [ ] Implement `reactivate_after_payment()` method
- [ ] Add low balance notification triggers
- [ ] Add suspension notification triggers
- [ ] Implement grace period configuration

#### 22c. Billing Scheduler
- [ ] Create `scripts/vps-billing-cron.py`
- [ ] Create `txwtf/services/vps_scheduler.py`
- [ ] Implement hourly billing job
- [ ] Implement low balance check job
- [ ] Add CFOS scheduler integration
- [ ] Add billing job monitoring/alerting

### VPS Testing

#### Unit Tests
- [ ] Create `tests/test_vps.py`
- [ ] Create `tests/test_vps_billing.py`
- [ ] Create `tests/test_vps_quotas.py`
- [ ] Create `tests/mocks/lxd_mock.py`
- [ ] Add instance CRUD tests
- [ ] Add instance action tests
- [ ] Add profile tests
- [ ] Add image tests
- [ ] Add network tests
- [ ] Add quota enforcement tests
- [ ] Add billing calculation tests
- [ ] Add bank integration tests

#### Integration Tests
- [ ] Create `tests/integration/test_vps_integration.py`
- [ ] Create `tests/integration/test_vps_billing_integration.py`
- [ ] Create `docker-compose.lxd-test.yml`
- [ ] Create `Dockerfile.lxd-test`
- [ ] Create `scripts/lxd-test-setup.sh`
- [ ] Add full instance lifecycle test
- [ ] Add FreeIPA enrollment integration test
- [ ] Add billing cycle integration test
- [ ] Add quota enforcement integration test

### VPS Documentation
- [ ] Create `docs/VPS_USER_GUIDE.md`
- [ ] Create `docs/VPS_ADMIN_GUIDE.md`
- [ ] Create `docs/VPS_BILLING.md`
- [ ] Document instance creation workflow
- [ ] Document profile configuration
- [ ] Document networking options
- [ ] Document billing model
- [ ] Document quota system
- [ ] Add API reference for VPS endpoints

### Phase 23: Rack & Space Management

#### 23a. Data Center Models
- [ ] Create `txwtf/core/colocation.py`
- [ ] Add `DataCenterDB` model
- [ ] Add `RackRowDB` model
- [ ] Add data center status tracking

#### 23b. Rack Models
- [ ] Add `RackDB` model
- [ ] Add `RackType` enum
- [ ] Add rack power/network capacity fields
- [ ] Add rack location fields (row, floor, zone)

#### 23c. Rack Unit Management
- [ ] Add `RackUnitDB` model
- [ ] Add `UnitStatus` enum
- [ ] Add unit initialization for new racks
- [ ] Add unit status transitions

#### 23d. Lease Models
- [ ] Add `ColoLeaseDB` model
- [ ] Add `LeaseType` enum
- [ ] Add `ColoLeaseUnitDB` for unit mapping
- [ ] Add lease billing fields

#### 23e. Rack Visualization API
- [ ] Add `/colocation/racks/{rack_id}/visualization` endpoint
- [ ] Add `RackVisualization` response model
- [ ] Add unit ownership filtering (own vs occupied)
- [ ] Add equipment display in visualization

### Phase 24: Physical Hardware Management

#### 24a. Equipment Models
- [ ] Add `ColoEquipmentDB` model
- [ ] Add `EquipmentType` enum
- [ ] Add `EquipmentStatus` enum
- [ ] Add equipment specs fields (height, weight, power)

#### 24b. Equipment Registration
- [ ] Add `POST /colocation/equipment` endpoint
- [ ] Add `PUT /colocation/equipment/{id}` endpoint
- [ ] Add `DELETE /colocation/equipment/{id}` endpoint
- [ ] Add equipment validation (fits in leased space)

#### 24c. Location Tracking
- [ ] Add `GET /colocation/equipment/{id}/location` endpoint
- [ ] Add rack/unit location display
- [ ] Add move request endpoint
- [ ] Add FreeIPA host integration for equipment

#### 24d. Power Control / IPMI
- [ ] Add `POST /colocation/equipment/{id}/power` endpoint
- [ ] Add IPMI integration for remote power control
- [ ] Add encrypted credential storage for IPMI
- [ ] Add fallback to remote hands for non-IPMI

#### 24e. Remote Hands System
- [ ] Add `RemoteHandsRequestDB` model
- [ ] Add `POST /colocation/remote-hands` endpoint
- [ ] Add `GET /colocation/remote-hands` endpoint
- [ ] Add NOC notification integration
- [ ] Add remote hands billing tracking

### Phase 25: Colocation Networking & IPs

#### 25a. Colo IP Block Models
- [ ] Add `ColoIPBlockDB` model
- [ ] Add `ColoVLANDB` model
- [ ] Add IP block availability tracking

#### 25b. IP Assignment API
- [ ] Add `ColoIPAssignmentDB` model
- [ ] Add `POST /colocation/leases/{id}/ips/request` endpoint
- [ ] Add `POST /colocation/leases/{id}/ips/{id}/release` endpoint
- [ ] Add `POST /colocation/leases/{id}/ips/{id}/attach` endpoint
- [ ] Add individual and range IP support

#### 25c. FreeIPA PTR Integration
- [ ] Add PTR record creation for assigned IPs
- [ ] Add auto-PTR from equipment hostname
- [ ] Add PTR update on IP reassignment
- [ ] Integrate with Phase 13f reverse DNS

#### 25d. VLAN Management
- [ ] Add `POST /colocation/leases/{id}/vlans/request` endpoint
- [ ] Add `GET /colocation/leases/{id}/vlans` endpoint
- [ ] Add customer VLAN provisioning
- [ ] Add private network range assignment

### Phase 26: Power & Bandwidth Packages

#### 26a. Power Package Models
- [ ] Add `PowerPackageDB` model
- [ ] Add power specs (kW, amps, voltage, circuits)
- [ ] Add redundancy options (N, N+1, 2N)
- [ ] Add overage rate configuration

#### 26b. Bandwidth Package Models
- [ ] Add `BandwidthPackageDB` model
- [ ] Add bandwidth types (shared, dedicated, burstable)
- [ ] Add port configuration
- [ ] Add transfer limits and overage rates

#### 26c. Package Assignment API
- [ ] Add `LeasePackageDB` model
- [ ] Add `GET /colocation/packages/power` endpoint
- [ ] Add `GET /colocation/packages/bandwidth` endpoint
- [ ] Add `POST /colocation/leases/{id}/packages/upgrade` endpoint
- [ ] Add prorated pricing for mid-cycle changes

#### 26d. Usage Tracking
- [ ] Add `PowerUsageDB` model
- [ ] Add `BandwidthUsageDB` model
- [ ] Add `GET /colocation/leases/{id}/usage/power` endpoint
- [ ] Add `GET /colocation/leases/{id}/usage/bandwidth` endpoint
- [ ] Add 95th percentile calculation for bandwidth

### Phase 27: Colocation Billing

#### 27a. Colo Pricing Config
- [ ] Add `ColoPricingConfigDB` model
- [ ] Add per-U pricing configuration
- [ ] Add volume discount configuration
- [ ] Add contract discount configuration

#### 27b. Colo Billing Service
- [ ] Create `txwtf/core/colo_billing.py`
- [ ] Add `ColoBillingService` class
- [ ] Implement `generate_monthly_invoice()` method
- [ ] Implement `charge_to_ledger()` method

#### 27c. Monthly Invoice Generation
- [ ] Add `ColoBillingPeriodDB` model
- [ ] Implement space charge calculation
- [ ] Implement power/bandwidth charge calculation
- [ ] Implement IP charge calculation
- [ ] Implement remote hands charge aggregation
- [ ] Implement volume/contract discount application

#### 27d. Billing Scheduler
- [ ] Create `scripts/colo-billing-cron.py`
- [ ] Create `txwtf/services/colo_billing_scheduler.py`
- [ ] Implement monthly billing job
- [ ] Implement overdue invoice handling
- [ ] Add CFOS scheduler integration

### Colocation Testing

#### Unit Tests
- [ ] Create `tests/test_colocation.py`
- [ ] Create `tests/test_colo_billing.py`
- [ ] Add lease CRUD tests
- [ ] Add equipment registration tests
- [ ] Add IP assignment tests
- [ ] Add package upgrade tests
- [ ] Add billing calculation tests
- [ ] Add discount application tests

#### Integration Tests
- [ ] Create `tests/integration/test_colocation_integration.py`
- [ ] Add full lease lifecycle test
- [ ] Add equipment installation workflow test
- [ ] Add billing cycle integration test
- [ ] Add PTR record integration test

### Colocation Documentation
- [ ] Create `docs/COLOCATION_USER_GUIDE.md`
- [ ] Create `docs/COLOCATION_ADMIN_GUIDE.md`
- [ ] Document space request workflow
- [ ] Document equipment management
- [ ] Document IP management
- [ ] Document power/bandwidth packages
- [ ] Document billing model
- [ ] Add API reference for colocation endpoints

### Phase 28: Square Invoice Integration

#### 28a. Square Client Module
- [ ] Create `txwtf/core/square.py`
- [ ] Add `SquareConfig` configuration class
- [ ] Add `TXWTFSquareClient` wrapper class
- [ ] Add Square SDK dependency to `pyproject.toml`
- [ ] Add environment variable configuration

#### 28b. Customer Management
- [ ] Implement `create_or_get_customer()` for users
- [ ] Implement `create_or_get_group_customer()` for groups
- [ ] Add `square_customer_id` field to User model
- [ ] Add `square_customer_id` field to Group model
- [ ] Add `billing_contact_user_id` field to Group model

#### 28c. Invoice Creation
- [ ] Implement `create_invoice()` method
- [ ] Implement `publish_invoice()` method
- [ ] Implement `cancel_invoice()` method
- [ ] Add line item building from billing records
- [ ] Add payment reminder configuration

#### 28d. Invoice Models
- [ ] Add `SquareInvoiceDB` model
- [ ] Add `SquareWebhookEventDB` model
- [ ] Add `SquareInvoiceStatus` enum
- [ ] Create database migration (when migrations restart)

#### 28e. Unified Invoice Service
- [ ] Create `txwtf/core/invoice_service.py`
- [ ] Implement `create_and_send_invoice()` method
- [ ] Implement `create_vps_invoice()` method
- [ ] Implement `create_colocation_invoice()` method
- [ ] Add invoice number generation

### Phase 29: Payment Synchronization

#### 29a. Internal→Square Sync
- [ ] Create `SquarePaymentSync` class
- [ ] Implement `mark_invoice_paid_from_ledger()` method
- [ ] Handle external payment recording in Square
- [ ] Handle fallback cancellation with notes

#### 29b. Square Webhooks
- [ ] Create `txwtf/api/square_webhooks.py`
- [ ] Implement webhook signature verification
- [ ] Implement idempotency with event logging
- [ ] Handle `invoice.payment_made` event
- [ ] Handle `invoice.refunded` event
- [ ] Handle `invoice.canceled` event

#### 29c. Square→Ledger Sync
- [ ] Implement `handle_invoice_payment()` function
- [ ] Credit user ledger when Square payment received
- [ ] Create `square_payment` transaction type
- [ ] Implement `mark_internal_invoice_paid()` function
- [ ] Add Square system account to banking ledger

#### 29d. Invoice API
- [ ] Create `txwtf/api/invoices.py`
- [ ] Add `GET /invoices` endpoint (list user invoices)
- [ ] Add `GET /invoices/{id}` endpoint (invoice details)
- [ ] Add `POST /invoices/{id}/pay-with-balance` endpoint
- [ ] Add `GET /invoices/{id}/payment-link` endpoint
- [ ] Add invoice permission codes (1200-1210)

### Square Testing

#### Unit Tests
- [ ] Create `tests/test_square.py`
- [ ] Create `tests/test_invoices.py`
- [ ] Create `tests/mocks/square_mock.py`
- [ ] Add customer creation tests
- [ ] Add invoice creation tests
- [ ] Add payment sync tests
- [ ] Add webhook handling tests

#### Integration Tests
- [ ] Create `tests/integration/test_square_integration.py`
- [ ] Add Square sandbox API tests
- [ ] Add full invoice lifecycle test
- [ ] Add bidirectional payment sync test

### Square Documentation
- [ ] Create `docs/SQUARE_INTEGRATION.md`
- [ ] Document Square API configuration
- [ ] Document webhook setup
- [ ] Document invoice creation flow
- [ ] Document payment options (Square vs internal)
- [ ] Document customer linking

### Phase 33: Event System Integration

#### 33a. Event Types Definition
- [ ] Add `INFRASTRUCTURE` EventCategory to `txwtf/core/events.py`
- [ ] Add `EMAIL` EventCategory
- [ ] Add `INVOICE` EventCategory
- [ ] Add FreeIPA event types (user/group sync, host, HBAC, sudo, SSH)
- [ ] Add DNS event types (zone, record, ownership, delegation, PTR)
- [ ] Add VPS event types (instance lifecycle, config, snapshot, billing, quota)
- [ ] Add Colocation event types (lease, equipment, IP, power, bandwidth, remote hands)
- [ ] Add Invoice event types (create, pay, cancel, Square sync)
- [ ] Add Email event types (address, alias, password sync, quota, tier, billing)

#### 33b. Event Emission Helpers
- [ ] Create `txwtf/core/infrastructure_events.py`
- [ ] Implement `emit_infrastructure_event()` function
- [ ] Implement `emit_dns_event()` helper
- [ ] Implement `emit_vps_event()` helper
- [ ] Implement `emit_colo_event()` helper
- [ ] Implement `emit_email_event()` helper
- [ ] Implement `emit_invoice_event()` helper

#### 33c. FreeIPA Event Integration
- [ ] Add events to user sync operations
- [ ] Add events to group sync operations
- [ ] Add events to host management operations
- [ ] Add events to HBAC rule operations
- [ ] Add events to sudo rule operations
- [ ] Add events to SSH key operations
- [ ] Add events to service principal operations

#### 33d. DNS Event Integration
- [ ] Add events to zone creation/deletion/modification
- [ ] Add events to record creation/deletion/modification
- [ ] Add events to zone ownership changes
- [ ] Add events to subdomain delegation
- [ ] Add events to NS delegation
- [ ] Add events to PTR record changes
- [ ] Add events to IP address assignments

#### 33e. VPS Event Integration
- [ ] Add events to instance creation/deletion
- [ ] Add events to instance start/stop/restart
- [ ] Add events to instance resize/config changes
- [ ] Add events to snapshot operations
- [ ] Add events to image operations
- [ ] Add events to FreeIPA enrollment
- [ ] Add events to console/exec access (audit)
- [ ] Add events to billing start/stop
- [ ] Add events to quota updates/warnings

#### 33f. Colocation Event Integration
- [ ] Add events to lease creation/activation/termination
- [ ] Add events to equipment registration/updates
- [ ] Add events to power control operations
- [ ] Add events to IP allocation/release
- [ ] Add events to power/bandwidth package changes
- [ ] Add events to remote hands requests

#### 33g. Invoice Event Integration
- [ ] Add events to invoice creation/sending
- [ ] Add events to payment (full/partial)
- [ ] Add events to cancellation/refund
- [ ] Add events to Square webhook processing
- [ ] Add events to Square customer linking

#### 33h. WebSocket Subscriptions
- [ ] Add infrastructure WebSocket endpoint
- [ ] Implement user-based channel subscription
- [ ] Implement resource-based channel subscription
- [ ] Add subscribe/unsubscribe message handling
- [ ] Add permission checking for subscriptions

#### Event System Testing
- [ ] Create `tests/test_infrastructure_events.py`
- [ ] Add unit tests for event emission helpers
- [ ] Add unit tests for each event type emission
- [ ] Add integration tests for WebSocket subscriptions
- [ ] Add tests for event channel filtering

---

### Phase 34: Python Client SDK Extensions

#### 34a. FreeIPA Client API Class
- [ ] Create `FreeIPAAPI` class in `txwtf_client.py`
- [ ] Implement host management methods (list, get, register, delete)
- [ ] Implement HBAC rule methods (list, get, create, modify, delete, add members)
- [ ] Implement sudo rule methods (list, get, create, delete)
- [ ] Implement SSH key methods (list, add, remove)
- [ ] Implement HBAC simulation method

#### 34b. DNS Client API Class
- [ ] Create `DNSAPI` class in `txwtf_client.py`
- [ ] Implement zone methods (list, get, create, delete)
- [ ] Implement record methods (list, add, modify, delete)
- [ ] Implement ownership methods (get, add owners)
- [ ] Implement delegation methods (delegate, revoke, list)
- [ ] Implement PTR methods (list IPs, set PTR, clear PTR)

#### 34c. VPS Client API Class
- [ ] Create `VPSAPI` class in `txwtf_client.py`
- [ ] Implement instance CRUD methods
- [ ] Implement instance action methods (start, stop, restart, pause, resume)
- [ ] Implement console and exec methods
- [ ] Implement snapshot methods
- [ ] Implement stats and billing methods
- [ ] Implement profile/image/pricing methods
- [ ] Implement quota method

#### 34d. Colocation Client API Class
- [ ] Create `ColocationAPI` class in `txwtf_client.py`
- [ ] Implement datacenter and rack methods
- [ ] Implement lease methods (list, get, create, terminate, billing)
- [ ] Implement equipment methods (list, get, register, update, remove)
- [ ] Implement power control methods (on, off, cycle, status)
- [ ] Implement IP block and IP address methods
- [ ] Implement remote hands methods
- [ ] Implement package and pricing methods

#### 34e. Invoice Client API Class
- [ ] Create `InvoiceAPI` class in `txwtf_client.py`
- [ ] Implement list and get methods
- [ ] Implement payment link method
- [ ] Implement pay with balance method
- [ ] Implement billing summary method

#### 34f. Client Initialization & Tests
- [ ] Update `TxwtfClient.__init__` to instantiate all new API classes
- [ ] Create `tests/test_client_infrastructure.py`
- [ ] Add unit tests for FreeIPAAPI methods
- [ ] Add unit tests for DNSAPI methods
- [ ] Add unit tests for VPSAPI methods
- [ ] Add unit tests for ColocationAPI methods
- [ ] Add unit tests for InvoiceAPI methods

---

### Phase 35: JavaScript API Client Extensions

#### 35a. JS API FreeIPA Methods
- [ ] Add host methods to `TxwtfAPI` (listHosts, getHost, registerHost, deleteHost)
- [ ] Add HBAC methods (listHbacRules, getHbacRule, createHbacRule, deleteHbacRule, simulateHbacAccess)
- [ ] Add sudo methods (listSudoRules, getSudoRule, createSudoRule, deleteSudoRule)
- [ ] Add SSH key methods (listSshKeys, addSshKey, removeSshKey)

#### 35b. JS API DNS Methods
- [ ] Add zone methods (listDnsZones, getDnsZone, createDnsZone, deleteDnsZone)
- [ ] Add record methods (listDnsRecords, addDnsRecord, modifyDnsRecord, deleteDnsRecord)
- [ ] Add delegation methods (listDnsDelegations, delegateSubdomain, revokeDelegation)
- [ ] Add PTR methods (listIpAssignments, setPtrRecord, clearPtrRecord)

#### 35c. JS API VPS Methods
- [ ] Add instance CRUD methods
- [ ] Add instance action methods (start, stop, restart, pause, resume)
- [ ] Add console and exec methods
- [ ] Add snapshot methods
- [ ] Add stats and billing methods
- [ ] Add profile, image, pricing, and quota methods

#### 35d. JS API Colocation Methods
- [ ] Add datacenter and rack methods
- [ ] Add lease methods (list, get, create, terminate, billing)
- [ ] Add equipment methods (list, get, register, update, remove)
- [ ] Add power control methods
- [ ] Add IP block and IP address methods
- [ ] Add remote hands methods
- [ ] Add package and pricing methods

#### 35e. JS API Invoice & Email Methods
- [ ] Add invoice methods (list, get, payment link, pay with balance, summary)
- [ ] Add email address methods (list, get, request, delete, set primary, check availability)
- [ ] Add email alias methods (list, create, delete)
- [ ] Add email domain, tier, settings, and upgrade methods

---

### Phase 36: Web Frontend UI Components

#### 36a. Navigation Updates
- [ ] Add INFRASTRUCTURE_NAV_ITEMS constant
- [ ] Add ADMIN_INFRASTRUCTURE_NAV constant
- [ ] Update renderNavigation() to include infrastructure section
- [ ] Add permission checking for nav items
- [ ] Update router/page handling for new pages

#### 36b. VPS Dashboard UI
- [ ] Create renderVPSDashboard() function
- [ ] Implement quota usage summary display
- [ ] Implement instance list with status indicators
- [ ] Implement instance action buttons (start, stop, restart, delete)
- [ ] Create showCreateVpsModal() function
- [ ] Implement profile and image selection in create form
- [ ] Implement cost estimate display
- [ ] Add createVpsInstance() form handler

#### 36c. VPS Console Component
- [ ] Create `txwtf/static/js/vps-console.js`
- [ ] Implement xterm.js integration
- [ ] Implement WebSocket console connection
- [ ] Add openVpsConsole() function in app.js
- [ ] Add console window/modal UI

#### 36d. DNS Management UI
- [ ] Create renderDNSDashboard() function
- [ ] Implement zone list display
- [ ] Implement zone creation modal
- [ ] Create showZoneRecords() modal function
- [ ] Implement record table with type filtering
- [ ] Implement inline add/edit/delete for records
- [ ] Create showZoneDelegations() function
- [ ] Create `txwtf/static/js/dns-editor.js` for record table component

#### 36e. Colocation Dashboard UI
- [ ] Create renderColocationDashboard() function
- [ ] Implement lease list with status indicators
- [ ] Implement lease details view
- [ ] Create showNewLeaseWizard() function
- [ ] Implement remote hands request list
- [ ] Create showRemoteHandsForm() function

#### 36f. Rack Visualization Component
- [ ] Create `txwtf/static/js/rack-visualization.js`
- [ ] Implement 42U rack diagram rendering
- [ ] Add color-coded availability (available, occupied, yours)
- [ ] Add equipment labels on occupied units
- [ ] Create showRackVisualization() function in app.js

#### 36g. Invoice Dashboard UI
- [ ] Create renderInvoicesDashboard() function
- [ ] Implement billing summary display
- [ ] Implement invoice list with status filtering
- [ ] Implement invoice details view
- [ ] Implement pay with balance functionality
- [ ] Implement external payment link opening

#### 36h. User Infrastructure Settings
- [ ] Create renderUserInfrastructureSettings() function
- [ ] Implement SSH key list display
- [ ] Implement SSH key add/remove functionality
- [ ] Implement VPS defaults form (auto-enroll, default SSH key)
- [ ] Add infrastructure section to main user settings page

#### 36i. Admin VPS Settings
- [ ] Create renderAdminVpsSettings() function
- [ ] Implement pricing configuration form
- [ ] Implement default quotas configuration form
- [ ] Implement profile management (list, create, edit)
- [ ] Implement image management (list, refresh from LXD)

#### 36j. Admin DNS Settings
- [ ] Create renderAdminDnsSettings() function
- [ ] Implement global DNS settings form
- [ ] Implement delegation depth configuration
- [ ] Implement zone overview for all users

#### 36k. Admin Colocation Settings
- [ ] Create renderAdminColocationSettings() function
- [ ] Implement datacenter management (list, create, edit)
- [ ] Implement rack management (list, create, edit)
- [ ] Implement power/bandwidth package management
- [ ] Implement lease overview and management

#### Frontend Testing
- [ ] Create frontend unit tests for API wrapper methods
- [ ] Create unit tests for UI rendering functions
- [ ] Create E2E tests for VPS dashboard workflow
- [ ] Create E2E tests for DNS management workflow
- [ ] Create E2E tests for Colocation workflow
- [ ] Create E2E tests for Email management workflow
- [ ] Create E2E tests for Invoice payment workflow
- [ ] Create E2E tests for admin settings pages

---

## Notes

- **No migrations included**: Database schema changes will be handled when migrations are restarted
- **Fedora 42 base**: FreeIPA integration tests use `freeipa/freeipa-server:fedora-42` image
- **LXD/Incus**: VPS integration tests require nested LXD or dedicated test cluster
- **Custom OID**: Using placeholder OID `1.3.6.1.4.1.99999.*` - should be replaced with actual registered OID for production
- **Banking Integration**: Requires existing TX.WTF banking ledger functionality to be operational
- **Billing Scheduler**: Should run as a separate process or via CFOS job scheduler
- **Colocation Billing**: Monthly billing cycle, prorated for mid-month changes
- **Square Integration**: Requires Square Developer account with Invoices API access
- **Square Webhooks**: Webhook endpoint must be publicly accessible; use ngrok for local testing
- **Event System**: All state-changing operations emit events via existing TX.WTF event bus
- **Event Channels**: Hierarchical channels (e.g., `events.infrastructure.vps.123`) for granular subscriptions
- **Audit Logging**: Events should be logged to enable audit trail and compliance reporting
- **VPS Console**: Uses xterm.js for terminal emulation; requires WebSocket support in browser
- **Rack Visualization**: 42U standard rack; custom unit heights supported for larger equipment
- **Frontend Testing**: E2E tests require running backend; consider Playwright or Cypress
- **Client SDK**: Python client is async-first; matches existing TxwtfClient pattern
- **OSP Integration**: Requires Open Streaming Platform instance; Docker setup in `/txwtf/osp/`
- **HLS.js Player**: Native video player; no iframes; full styling control

---

# Part X: Open Streaming Platform (OSP) Integration

> **Related Documentation:** [OSP_INTEGRATION_ANALYSIS.md](OSP_INTEGRATION_ANALYSIS.md)

## Overview

This section covers integration of Open Streaming Platform (OSP) with TX.WTF for:
- Video hosting and playback (recorded videos)
- Live RTMP streaming with HLS playback
- Video attachments to posts
- Stream rooms (hashtag-based live pages)
- User synchronization via OAuth2

## Prerequisites

- OSP instance deployed (see `/txwtf/osp/docker-compose.yml`)
- TX.WTF OAuth2 provider implementation
- HLS.js for native video playback

---

## Phase 37: OAuth2 Provider for OSP (Days 181-185)

### Objective

Enable OSP to authenticate users via TX.WTF OAuth2, allowing single sign-on and automatic user provisioning.

### Task List

#### 37a. OAuth2 Authorization Endpoint

```
File: txwtf/api/oauth.py
```

- [ ] Create `/oauth/authorize` endpoint
  - Display consent page with requested scopes
  - Validate client_id against registered OSP client
  - Generate authorization code on consent
  - Redirect to callback URL with code
- [ ] Create consent page template
- [ ] Implement authorization code storage (with expiry)

#### 37b. OAuth2 Token Endpoint

```
File: txwtf/api/oauth.py
```

- [ ] Create `/oauth/token` endpoint
  - Accept `grant_type=authorization_code`
  - Validate authorization code
  - Exchange code for access token + refresh token
  - Return token response with expiry
- [ ] Implement access token generation (JWT or opaque)
- [ ] Implement refresh token rotation
- [ ] Add token storage model

#### 37c. OAuth2 UserInfo Endpoint

```
File: txwtf/api/oauth.py
```

- [ ] Create `/oauth/userinfo` endpoint
  - Validate access token in Authorization header
  - Return user profile (id, username, email, picture)
  - Support standard OIDC claims
- [ ] Implement token validation middleware

#### 37d. OAuth2 Client Registration

```
File: txwtf/core/oauth.py
```

- [ ] Create OAuthClient model
\`\`\`python
class OAuthClient(Base):
    id: int
    client_id: str  # UUID
    client_secret: str  # Hashed
    name: str  # "Open Streaming Platform"
    redirect_uris: List[str]
    allowed_scopes: List[str]
    created_at: datetime
    created_by: int  # FK to User (admin)
\`\`\`
- [ ] Create admin endpoint to register OAuth clients
- [ ] Pre-register OSP client in seed data

#### 37e. OSP OAuth Configuration

- [ ] Document OSP OAuth2 configuration settings
\`\`\`
Authentication Type: Custom OAuth2
OAuth Provider ID: txwtf
Client ID: <from TX.WTF registration>
Client Secret: <from TX.WTF registration>
Access Token URL: https://tx.wtf/oauth/token
Authorize URL: https://tx.wtf/oauth/authorize
API Base URL: https://tx.wtf/oauth/
Profile Endpoint: userinfo
ID Profile Value: sub
User Profile Value: username
Email Profile Value: email
\`\`\`
- [ ] Create OSP configuration guide for admins

---

## Phase 38: OSP Webhook Integration (Days 186-190)

### Objective

Receive and process OSP webhooks for stream events, video uploads, and user actions.

### Task List

#### 38a. Webhook Receiver Endpoint

```
File: txwtf/api/osp_webhooks.py
```

- [ ] Create `/webhooks/osp` endpoint
- [ ] Implement webhook signature validation
- [ ] Route to handlers based on event type
- [ ] Log all webhook events for debugging

#### 38b. Stream Event Handlers

```
File: txwtf/core/osp/events.py
```

- [ ] Handle `stream_start` event
  - Update associated StreamRoom to `is_live=True`
  - Emit TX.WTF event `osp.stream.started`
  - Create notification for subscribers
- [ ] Handle `stream_end` event
  - Update StreamRoom to `is_live=False`
  - Emit TX.WTF event `osp.stream.ended`
  - Update statistics (duration, peak viewers)
- [ ] Handle `stream_viewer_join` event
  - Increment viewer count
  - Track unique viewers

#### 38c. Video Event Handlers

```
File: txwtf/core/osp/events.py
```

- [ ] Handle `video_posted` event
  - Create MediaReference record in TX.WTF
  - Link to channel owner's TX.WTF user
  - Extract video metadata (duration, thumbnail URL, HLS URL)
  - Emit TX.WTF event `osp.video.posted`
- [ ] Handle `video_deleted` event
  - Mark MediaReference as deleted
  - Remove from user's media library

#### 38d. Webhook Configuration

- [ ] Document OSP webhook configuration
- [ ] Create webhook secret generation and storage
- [ ] Add webhook URL to OSP admin settings

---

## Phase 39: Media Reference System (Days 191-197)

### Objective

Create a media reference system that links TX.WTF posts to OSP-hosted videos and streams.

### Task List

#### 39a. Media Reference Model

```
File: txwtf/core/media.py
```

- [ ] Create MediaReference model
\`\`\`python
class MediaReference(Base):
    id: int
    uuid: str
    user_id: int  # FK to User
    media_type: MediaType  # VIDEO, STREAM, CLIP
    osp_id: str  # OSP video/channel ID
    osp_url: str  # OSP page URL
    hls_url: str  # Direct HLS stream URL
    thumbnail_url: str
    title: str
    description: str
    duration_seconds: int  # For videos
    is_live: bool  # For streams
    created_at: datetime
    deleted_at: Optional[datetime]
\`\`\`
- [ ] Create MediaType enum (VIDEO, STREAM, CLIP)
- [ ] Add indexes for user_id, osp_id, media_type

#### 39b. Post Media Attachments

```
File: txwtf/core/media.py
```

- [ ] Create PostMediaAttachment model
\`\`\`python
class PostMediaAttachment(Base):
    id: int
    post_id: int  # FK to Post
    media_reference_id: int  # FK to MediaReference
    position: int  # Order in post
    created_at: datetime
\`\`\`
- [ ] Add relationship to Post model
- [ ] Limit attachments per post (configurable, default 4)

#### 39c. Media API Endpoints

```
File: txwtf/api/media.py
```

- [ ] GET `/api/media` - List user's media library
- [ ] GET `/api/media/{id}` - Get media details
- [ ] DELETE `/api/media/{id}` - Remove media reference
- [ ] POST `/api/posts/{id}/media` - Attach media to post
- [ ] DELETE `/api/posts/{id}/media/{media_id}` - Remove attachment

#### 39d. OSP Client Integration

```
File: txwtf/core/osp/client.py
```

- [ ] Create OSPClient class
\`\`\`python
class OSPClient:
    async def get_channel(self, channel_id: str) -> dict
    async def get_video(self, video_id: str) -> dict
    async def get_stream(self, stream_id: str) -> dict
    async def list_user_videos(self, osp_user_id: str) -> List[dict]
    async def get_hls_url(self, channel_loc: str, is_live: bool) -> str
\`\`\`
- [ ] Implement API key authentication
- [ ] Add retry logic and error handling
- [ ] Cache channel/video metadata

---

## Phase 40: Stream Room System (Days 198-205)

### Objective

Create stream rooms - hashtag-based pages with embedded live streams and related posts.

### Task List

#### 40a. Stream Room Model

```
File: txwtf/core/streams.py
```

- [ ] Create StreamRoom model
\`\`\`python
class StreamRoom(Base):
    id: int
    uuid: str
    hashtag_id: int  # FK to Hashtag
    owner_id: int  # FK to User
    osp_channel_id: str  # OSP channel UUID
    osp_channel_loc: str  # OSP channel location (for URLs)
    osp_stream_key: str  # Encrypted
    title: str
    description: str
    is_live: bool
    viewer_count: int
    last_live_at: Optional[datetime]
    created_at: datetime
\`\`\`
- [ ] Create StreamRoomModerator model
- [ ] Add unique constraint on hashtag_id

#### 40b. Stream Room API

```
File: txwtf/api/streams.py
```

- [ ] POST `/api/stream-rooms` - Create stream room
  - Link to hashtag
  - Create OSP channel via API
  - Store stream key (encrypted)
- [ ] GET `/api/stream-rooms/{hashtag}` - Get stream room by hashtag
- [ ] PUT `/api/stream-rooms/{id}` - Update stream room
- [ ] DELETE `/api/stream-rooms/{id}` - Delete stream room
- [ ] GET `/api/stream-rooms/{id}/stream-key` - Get stream key (owner only)
- [ ] POST `/api/stream-rooms/{id}/regenerate-key` - Regenerate stream key

#### 40c. Stream Room Moderators

```
File: txwtf/api/streams.py
```

- [ ] POST `/api/stream-rooms/{id}/moderators` - Add moderator
- [ ] DELETE `/api/stream-rooms/{id}/moderators/{user_id}` - Remove moderator
- [ ] GET `/api/stream-rooms/{id}/moderators` - List moderators

#### 40d. Stream Key Security

- [ ] Implement stream key encryption at rest
- [ ] Create key rotation endpoint
- [ ] Log stream key access

---

## Phase 41: HLS.js Video Player (Days 206-212)

### Objective

Create a native HLS.js video player component for TX.WTF frontend.

### Task List

#### 41a. HLS.js Integration

```
File: txwtf/static/js/video-player.js
```

- [ ] Create TxwtfVideoPlayer class
\`\`\`javascript
class TxwtfVideoPlayer {
    constructor(containerId, options)
    loadStream(hlsUrl)
    loadVideo(hlsUrl)
    play()
    pause()
    setVolume(level)
    setQuality(level)
    destroy()
}
\`\`\`
- [ ] Implement HLS.js initialization with low-latency mode
- [ ] Implement Safari native HLS fallback
- [ ] Add quality selector for adaptive streams
- [ ] Add fullscreen support

#### 41b. Player UI Components

```
File: txwtf/static/js/video-player.js
```

- [ ] Create custom controls overlay
  - Play/pause button
  - Volume slider
  - Progress bar (for VOD)
  - Live indicator
  - Quality selector
  - Fullscreen toggle
- [ ] Add loading spinner
- [ ] Add error state display
- [ ] Add offline/ended state

#### 41c. Player CSS Styling

```
File: txwtf/static/css/video-player.css
```

- [ ] Create player container styles
- [ ] Style custom controls to match TX.WTF theme
- [ ] Add responsive sizing (16:9 aspect ratio)
- [ ] Add mobile-friendly controls

#### 41d. Player API Integration

```
File: txwtf/static/js/video-player.js
```

- [ ] Add viewer count display (from TX.WTF API)
- [ ] Add upvote button integration
- [ ] Add share functionality
- [ ] Report playback analytics to TX.WTF

---

## Phase 42: Stream Room Frontend (Days 213-220)

### Objective

Create the stream room UI with video player, chat, and post feed.

### Task List

#### 42a. Stream Room Page

```
File: txwtf/static/js/stream-room.js
```

- [ ] Create renderStreamRoom() function
- [ ] Implement video player section (top)
- [ ] Implement chat sidebar (right)
- [ ] Implement post feed section (bottom)
- [ ] Add stream info header (title, viewer count, hashtag)

#### 42b. Stream Room Layout

\`\`\`
Desktop Layout:
┌─────────────────────────────────────────────────────────┐
│  #hashtag - Stream Title                    [⚙️] [Share]│
├──────────────────────────────────┬──────────────────────┤
│                                  │      Live Chat       │
│     HLS.js Video Player          │      ────────────    │
│     (16:9 aspect ratio)          │      user1: msg      │
│                                  │      user2: msg      │
│                                  │                      │
│                                  │      [Send...]       │
├──────────────────────────────────┴──────────────────────┤
│  📝 Posts tagged #hashtag                                │
│  ┌────────────────────────────────────────────────────┐ │
│  │ Post content with optional video thumbnail         │ │
│  └────────────────────────────────────────────────────┘ │
└─────────────────────────────────────────────────────────┘
\`\`\`

#### 42c. Real-time Updates

```
File: txwtf/static/js/stream-room.js
```

- [ ] Subscribe to stream room events via WebSocket
- [ ] Update viewer count in real-time
- [ ] Update live status when stream starts/ends
- [ ] Receive new posts with hashtag
- [ ] Display stream start/end notifications

#### 42d. Stream Room Chat Integration

- [ ] Option A: Use TX.WTF native chat
  - Integrate with existing messaging system
  - Room-based chat using stream room ID
- [ ] Option B: Embed OSP XMPP chat
  - Use BOSH connection to ejabberd
  - Style to match TX.WTF theme

---

## Phase 43: Media in Posts (Days 221-228)

### Objective

Enable video media attachments in posts with preview and playback.

### Task List

#### 43a. Post Composer Media Selector

```
File: txwtf/static/js/post-composer.js
```

- [ ] Add media attachment button to post composer
- [ ] Create media library modal
  - List user's available media (from OSP)
  - Show thumbnails and titles
  - Allow selection of 1-4 items
- [ ] Show selected media previews in composer
- [ ] Submit media references with post

#### 43b. Post Media Display

```
File: txwtf/static/js/post-display.js
```

- [ ] Detect media attachments in posts
- [ ] For single video: Show inline player (collapsed by default)
- [ ] For multiple videos: Show grid of thumbnails
- [ ] Click thumbnail to expand player
- [ ] Support video, live stream, and clip types

#### 43c. Media Thumbnail Component

```
File: txwtf/static/js/media-thumbnail.js
```

- [ ] Create MediaThumbnail class
- [ ] Display thumbnail image
- [ ] Overlay play button
- [ ] Show duration (for videos)
- [ ] Show LIVE badge (for active streams)
- [ ] Click to play inline or open stream room

#### 43d. Media Player Modal

```
File: txwtf/static/js/media-modal.js
```

- [ ] Create fullscreen media player modal
- [ ] Include video player component
- [ ] Show video title and description
- [ ] Add share and link buttons
- [ ] Support keyboard shortcuts (space=pause, f=fullscreen)

---

## Phase 44: OSP Python Client SDK Extension (Days 229-234)

### Objective

Extend the TX.WTF Python client SDK with OSP media operations.

### Task List

#### 44a. Media Client Methods

```
File: txwtf/client/media.py
```

- [ ] Implement media methods in TxwtfClient
\`\`\`python
async def list_media(self, media_type: Optional[str] = None) -> List[MediaReference]
async def get_media(self, media_id: str) -> MediaReference
async def delete_media(self, media_id: str) -> bool
async def attach_media_to_post(self, post_id: int, media_ids: List[str]) -> Post
async def detach_media_from_post(self, post_id: int, media_id: str) -> bool
\`\`\`

#### 44b. Stream Room Client Methods

```
File: txwtf/client/streams.py
```

- [ ] Implement stream room methods
\`\`\`python
async def create_stream_room(self, hashtag: str, title: str, description: str) -> StreamRoom
async def get_stream_room(self, hashtag: str) -> StreamRoom
async def update_stream_room(self, room_id: int, **kwargs) -> StreamRoom
async def delete_stream_room(self, room_id: int) -> bool
async def get_stream_key(self, room_id: int) -> str
async def regenerate_stream_key(self, room_id: int) -> str
async def add_stream_moderator(self, room_id: int, user_id: int) -> bool
async def remove_stream_moderator(self, room_id: int, user_id: int) -> bool
\`\`\`

#### 44c. OSP Direct Client

```
File: txwtf/client/osp.py
```

- [ ] Create OSPDirectClient for direct OSP access
\`\`\`python
class OSPDirectClient:
    def __init__(self, osp_url: str, api_key: str)
    async def list_channels(self) -> List[dict]
    async def get_channel(self, channel_loc: str) -> dict
    async def list_videos(self) -> List[dict]
    async def get_video(self, video_id: int) -> dict
    async def search_videos(self, term: str) -> List[dict]
    async def list_streams(self) -> List[dict]
    async def get_stream(self, stream_id: int) -> dict
\`\`\`

---

## Phase 45: Testing & Documentation (Days 235-240)

### Objective

Comprehensive testing and documentation for OSP integration.

### Task List

#### 45a. Unit Tests

```
File: tests/test_osp_integration.py
```

- [ ] Test OAuth2 authorization flow
- [ ] Test OAuth2 token exchange
- [ ] Test webhook signature validation
- [ ] Test webhook event handlers
- [ ] Test MediaReference CRUD
- [ ] Test StreamRoom CRUD
- [ ] Test OSPClient API calls

#### 45b. Integration Tests

```
File: tests/test_osp_e2e.py
```

- [ ] Test full OAuth2 login flow with live OSP
- [ ] Test webhook delivery and processing
- [ ] Test HLS playback URL generation
- [ ] Test stream room creation with OSP channel
- [ ] Test media attachment to posts

#### 45c. Documentation

```
File: docs/OSP_INTEGRATION_GUIDE.md
```

- [ ] Write OSP deployment guide
- [ ] Document OAuth2 configuration
- [ ] Document webhook setup
- [ ] Document streaming with OBS
- [ ] Create troubleshooting guide
- [ ] Document API endpoints for media and streams

---

## OSP Integration Summary

### Effort Estimate

| Phase | Description | Days |
|-------|-------------|------|
| 37 | OAuth2 Provider | 5 |
| 38 | Webhook Integration | 5 |
| 39 | Media Reference System | 7 |
| 40 | Stream Room System | 8 |
| 41 | HLS.js Video Player | 7 |
| 42 | Stream Room Frontend | 8 |
| 43 | Media in Posts | 8 |
| 44 | Python Client SDK Extension | 6 |
| 45 | Testing & Documentation | 6 |
| **Total** | **OSP Integration** | **60 days** |

### Updated Total Effort

| Part | Description | Days |
|------|-------------|------|
| I-VIII | Core Infrastructure | 140 |
| IX | Client SDK & Web Frontend | 40-50 |
| X | OSP Media Integration | 60 |
| **Grand Total** | | **240-250 days** |

### Notes

- OSP Docker setup available at `/txwtf/osp/docker-compose.yml`
- Full API investigation documented in [OSP_INTEGRATION_ANALYSIS.md](OSP_INTEGRATION_ANALYSIS.md)
- HLS.js chosen for native player control (no iframes)
- Stream rooms tie hashtags to live streams with unified chat
- OAuth2 eliminates need for separate OSP accounts
