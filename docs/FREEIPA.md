# FreeIPA

TX.WTF can push the people and machine access it manages into a FreeIPA
domain, so FreeIPA enforces who may log in to which machine and who gets sudo
there. The design, and the decisions behind it, are in
[roadmap/FREEIPA_INTEGRATION.md](roadmap/FREEIPA_INTEGRATION.md). This page is
the as-built reference: turning it on, what it does, and the API.

**Off by default.** While `freeipa.enabled` is off:
- the sync does nothing and makes no FreeIPA call;
- the admin settings and status routes still work, so it can be configured and
  turned on;
- the machine routes answer 503;
- the SSH key routes still work, so keys are in place when it comes on.

## What it does

txwtf is the source of truth and pushes one way. It touches only what it
created:
- users carrying the user class `<prefix>managed`;
- the marker group `<prefix>users`;
- groups named `<prefix><group>`;
- the host group `<prefix>machines`;
- each machine's HBAC rule and sudo rule, `<prefix>m<machine id>`.

The default prefix is `txwtf-`.

- **Who is pushed:**
  - members of groups an admin maps, the owners of machines, and the users and
    group members granted a machine;
  - never guests, internal accounts, or federated (shadow) users, unless
    `freeipa.sync_federated` is on;
  - pushed users get no password. They log in with an SSH key from their txwtf
    profile.
- **uids:**
  - a uid is the lowercased username. A federated user's uid is
    `<name>.<home domain>`, or a hashed `<name>.<8 hex>` when that is too long;
  - a uid already held by a FreeIPA account txwtf did not create, a reserved
    name (`root`, `admin`, `systemd-*`, ...) or a second `Joe` beside `joe` is a
    `conflict`. An admin resolves it by linking the existing account or
    choosing another uid.
- **Disable, never delete:** a user disabled in txwtf, or no longer eligible, is
  disabled in FreeIPA (`nsaccountlock`). The uid, `uidNumber` and their files
  on machines stay.
- **Fields:**
  - `givenname`/`sn`/`cn` come from the display name;
  - `mail` is set only from a verified email, and otherwise left to FreeIPA's
    default;
  - `ipasshpubkey` is the profile's keys, replaced as a set.
- **Machines:**
  - a machine is a FreeIPA host `<name>.<freeipa.host_domain>`, enrolled with a
    one-time password returned once at registration;
  - its HBAC rule allows `sshd`, `login`, `sudo` and `sudo-i` to the owner and
    the grantees. Its sudo rule gives all commands as any user to the owner and
    the grants marked `sudo`, with `!authenticate`, since pushed users have no
    password.
- **FreeIPA's `allow_all` HBAC rule** lets every user log in everywhere until an
  IPA admin disables it. The status route, every machine registration and every
  full sync warn while it is enabled.

## Turning it on

### In FreeIPA, as an IPA admin

```
ipa user-add txwtf-sync --first=txwtf --last=sync
ipa role-add "txwtf sync" --desc="txwtf pushes users, groups, hosts, HBAC and sudo rules"
ipa role-add-privilege "txwtf sync" --privileges="User Administrators" \
  --privileges="Group Administrators" --privileges="Host Administrators" \
  --privileges="Host Group Administrators" --privileges="HBAC Administrator" \
  --privileges="Sudo Administrator"
ipa role-add-member "txwtf sync" --users=txwtf-sync

ipa passwd txwtf-sync                          # a temporary password
kinit txwtf-sync                               # replace it; keep the new one for txwtf

ipa group-add txwtf-service-accounts --nonposix --desc="Service accounts"
ipa group-add-member txwtf-service-accounts --users=txwtf-sync
ipa pwpolicy-add txwtf-service-accounts --maxlife=0 --priority=10
ipa user-mod txwtf-sync --password-expiration=20991231000000Z

ipa hbacrule-disable allow_all                 # once admins have a rule of their own
```

Why each step:
- An admin-set password is expired at first use, so the account sets its own.
- The default password policy expires passwords after 90 days and refuses a
  later expiry date, hence the `--maxlife=0` policy.
- FreeIPA's ACIs keep this role away from administrators: it cannot edit
  `admin`, disable the last admin, or add anyone to `admins`.

Copy `/etc/ipa/ca.crt` from an enrolled host or the server to the txwtf host.

### In txwtf, as an admin

`PUT /admin/freeipa/settings` with any subset; every value is validated before
any is stored:

```json
{
  "server": "ipa1.ipa.example.org",
  "password": "<the txwtf-sync password>",
  "ca_file": "/etc/txwtf/ipa-ca.crt",
  "host_domain": "hosts.example.org",
  "enabled": true
}
```

| Setting | Default | |
|---|---|---|
| `freeipa.enabled` | off | The switch |
| `freeipa.server` | | The FreeIPA server's name; TLS and the `Referer` use it |
| `freeipa.address` | | A `host[:port]` to dial instead, for a server reached by IP or a tunnel |
| `freeipa.username` | `txwtf-sync` | The service account |
| `freeipa.password` | | A secret: never shown (`password_configured`), never logged. An empty value keeps the stored one |
| `freeipa.ca_file` | system trust | The IPA CA. TLS is always verified |
| `freeipa.timeout_seconds` | 30 | Per request |
| `freeipa.max_concurrency` | 4 | Requests in flight |
| `freeipa.max_retries` | 3 | Retries of a connection error, a timeout, 429 or 502-504 |
| `freeipa.host_domain` | | Machines are `<name>.<host_domain>`; required to register any |
| `freeipa.name_prefix` | `txwtf-` | Every object txwtf creates starts with it; give each instance sharing a domain its own |
| `freeipa.sync_federated` | off | Push federated (shadow) users too |
| `freeipa.max_uid_length` | 32 | FreeIPA's `ipamaxusernamelength` |

Then:
1. `GET /admin/freeipa/status` shows:
   - the server's answer, or why it refused the account;
   - whether `allow_all` is enabled;
   - the accounts and machines by state;
   - the job.
2. Grant `MachineOwn` to the groups whose members may have machines.
3. Map any groups whose membership FreeIPA should see.

## The sync

- **Commits:** the lifespan hooks SQLAlchemy's session events. A commit that
  changes a group membership, a user's name, email or `enabled`, or an SSH key
  is reconciled for just those users and groups two seconds later. A commit
  that touches nothing FreeIPA holds makes no call.
- **The job:** `FreeIPASyncJobManager` runs a full reconcile a minute after
  start and every 15 minutes (`TXWTF_FREEIPA_SYNC_JOB_INTERVAL`), on the
  cluster leader. It puts back edits made by hand in FreeIPA to what txwtf owns,
  and deletes the rules of machines txwtf no longer has.
- **The routes** that change grants, mappings and machines reconcile at once
  and return the run's report under `sync`.
- **Failures:**
  - each user's and machine's state and reason are on its row
    (`GET /admin/freeipa/users`), and a failure on one does not stop the rest;
  - FreeIPA being unreachable, or refusing the account, ends a run with
    `ran: false` and the reason. The change is saved, and the next run pushes it.

## API

| Route | Code | |
|---|---|---|
| `GET/PUT /admin/freeipa/settings` | `FreeIPAAdmin` | The settings above |
| `GET /admin/freeipa/status` | `FreeIPAAdmin` | Server, `allow_all`, counts, the job, warnings |
| `POST /admin/freeipa/sync` | `FreeIPAAdmin` | A full reconcile now; returns its report |
| `GET /admin/freeipa/users` | `FreeIPAAdmin` | Pushed accounts, `?state=conflict` |
| `POST /admin/freeipa/users/{id}/link` | `FreeIPAAdmin` | `{"uid"}`: adopt an existing FreeIPA account |
| `PUT /admin/freeipa/users/{id}/uid` | `FreeIPAAdmin` | `{"uid"}`: push under another uid (before it exists in FreeIPA) |
| `GET /admin/freeipa/groups` | `FreeIPAAdmin` | Mapped groups |
| `PUT/DELETE /admin/freeipa/groups/{id}` | `FreeIPAAdmin` | Map (optionally `{"ipa_name"}`, which must carry the prefix) or unmap |
| `POST /machines` | `MachineOwn` | `{"name", "description"}`; returns the machine, `otp`, `install_command`, `warnings` |
| `GET /machines` | `MachineOwn` / `MachineAdmin` | Yours; `?all=true` for every one |
| `GET/DELETE /machines/{id}` | owner, or `MachineAdmin` | Others get 404 |
| `POST /machines/{id}/otp` | owner, or `MachineAdmin` | A new enrollment password. Owners only before enrollment; an admin's reset removes the keytab, so it must enroll again |
| `GET/POST /machines/{id}/grants` | owner, or `MachineAdmin` | `{"username"\|"user_id"\|"group"\|"group_id", "sudo"}` |
| `DELETE /machines/{id}/grants/{grant}` | owner, or `MachineAdmin` | |
| `GET/POST /user/ssh-keys`, `DELETE /user/ssh-keys/{id}` | `SSHKeyManageSelf` | `{"key"}`: Ed25519, ECDSA, their `sk-` forms, RSA of 3072 bits or more; at most 10 |
| `GET /admin/users/{id}/ssh-keys`, `DELETE .../{key}` | `SSHKeyAdmin` | |

Errors:
- 400: a bad name or value;
- 401: no permission;
- 404: no such machine, grant or key, or not yours;
- 409: the name is taken, or the machine is enrolled;
- 502: a call that has to reach FreeIPA couldn't;
- 503: off or not configured.

## Enrolling a machine

`POST /machines` returns the line to run on it, as root, once:

```
ipa-client-install --unattended --mkhomedir --hostname=build1.hosts.example.org \
  --server=ipa1.ipa.example.org --domain=ipa.example.org --password='<otp>'
```

Notes:
- The password is in that response only. txwtf does not store it, and FreeIPA
  keeps only a hash. Lost before enrolling: `POST /machines/{id}/otp`.
- Once enrolled, SSSD serves the owner's and grantees' SSH keys and applies the
  HBAC and sudo rules.
- A revoked grant takes effect at the next login. Sessions already open stay.

## Not yet

- txwtf as FreeIPA's external identity provider, so users can `kinit` or log in
  with a txwtf sign-in (F4 in the design).
- Provisioning VMs through txwtf (F5): it will register them the same way.
- Account deletion: txwtf has none. If it gains one, the plan is
  `user_del --preserve`, which this role cannot do yet.

Tests: [INTEGRATION_TESTING.md](INTEGRATION_TESTING.md#freeipa-testing).
