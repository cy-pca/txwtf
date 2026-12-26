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
- **Group membership:** pushed for txwtf-managed users in mapped groups;
  other members stay.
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
- **It removes only what it manages.**
  - In its groups and rules it adds the members it computes, and removes only
    txwtf-managed users, txwtf-mapped groups and its own hosts. A member an IPA
    admin adds (their own user, group or HBAC service) stays.
  - It deletes a group on unmapping only if it created it. A pre-existing group
    keeps everything but the members txwtf put there.
  - It deletes a rule of a removed machine only while the rule's description
    still marks it as txwtf's.
- **FreeIPA's `allow_all` HBAC rule** lets every user log in everywhere until an
  IPA admin disables it. The status route, every machine registration and every
  full sync warn while it is enabled.

## LDAP consumers

Applications can bind to FreeIPA over LDAP directly, beside or instead of
signing in through txwtf with OIDC (NetBox first, via django-auth-ldap). The
directory they see is standard:
- **Users:** under `cn=users,cn=accounts,<base>`, with FreeIPA's standard object
  classes and `memberOf`. txwtf adds no schema. Its one marker is the value
  `txwtf-managed` of FreeIPA's own `userClass` attribute.
- **Groups:** under `cn=groups,cn=accounts,<base>`, as POSIX `groupOfNames`. The
  ones txwtf pushes are `<prefix><name>`: `cn=txwtf-ops,...` for the txwtf group
  `ops`, with `<prefix>users` holding every txwtf-managed user.
- **Passwords:** txwtf-managed users have no FreeIPA password, so they cannot
  bind. They sign in to such apps through txwtf (OIDC) instead; see Q5 in the
  design for giving them one. Accounts made in FreeIPA directly bind as usual.

## Turning it on

### With `txwtf freeipa bootstrap`

On the txwtf host, with an IPA admin's password once:

```bash
# A deployment made with freeipa-vm (cy-pca/cvcpkg recipes/freeipa-server-vm):
freeipa-vm connection lab --out ~/handoff/lab        # freeipa.env + ca.crt, 0600
txwtf freeipa bootstrap --connection ~/handoff/lab --admin-password-file ~/.ipa-admin --enable
# Any other FreeIPA:
txwtf freeipa bootstrap --server ipa1.ipa.example.org --ca-file /etc/txwtf/ipa-ca.crt \
    --host-domain ipa.example.org --enable              # prompts for the admin password
txwtf freeipa status
```

It does the FreeIPA half below, then writes `freeipa.*` into this txwtf's
database (as `--db-url`/`--db-file` name it), and converges when run again.
- **The admin password** is used for this and never stored.
- **The service account's password** is new on every run, goes only into
  txwtf's settings, and is never printed.
- **From a `--connection`:** txwtf dials the first server by its address, since
  its name may not resolve on the txwtf host. It checks TLS against the
  connection's CA and the server's name, and puts machines in the IPA domain
  itself.
- **Not done for you:** disabling `allow_all` stays an IPA admin's step (below),
  once admins have a rule of their own.

**`host_domain` should be the IPA domain** (or a domain added to the realm with
`ipa realmdomains-mod --add-domain`). An enrolled machine's Kerberos realm comes
from its name, so a machine outside the realm's domains needs that mapping.

### In FreeIPA, as an IPA admin (what bootstrap does)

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
  cluster leader. It puts back what txwtf manages if it was changed by hand in
  FreeIPA (a txwtf user's fields, keys and memberships, its own rules' members
  and options), leaves what others added, and deletes the rules of machines
  txwtf no longer has.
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
ipa-client-install --unattended --mkhomedir --hostname=build1.ipa.example.org \
  --server=ipa1.ipa.example.org --domain=ipa.example.org --password='<otp>'
```

On a machine made with freeipa-vm's helpers, its guest script does the same and
takes the OTP from a 0600 file rather than a command line
(`OTP=... FQDN=... DOMAIN=... REALM=... bash client-install.sh`).

Before you run it, the machine needs:
- **an SSH server.** `ipa-client-install` points sshd at FreeIPA's keys
  (`AuthorizedKeysCommand /usr/bin/sss_ssh_authorizedkeys`) only if sshd is
  installed, and some cloud images ship without it;
- **its own name resolving to itself.** txwtf adds the host without a DNS
  record, so give it an `/etc/hosts` line (`<ip> <fqdn> <name>`) or a DNS
  record. `ipa-client-install --uninstall`, and anything else that looks up
  the machine's own name, fails without it.

Notes:
- The password is in that response only. txwtf does not store it, and FreeIPA
  keeps only a hash. Lost before enrolling: `POST /machines/{id}/otp`.
  - Once a machine is enrolled, only `MachineAdmin` can reset it (409 for its
    owner). That removes the keytab, so un-enroll it
    (`ipa-client-install --uninstall`) and enroll it again with the new password.
- Once enrolled, SSSD serves the owner's and grantees' SSH keys and applies the
  HBAC and sudo rules:
  - **logins** follow grants, revocations and a disabled account within
    seconds;
  - **sessions** already open stay;
  - **a sudo grant** reaches a machine at SSSD's next smart refresh (up to 15
    minutes; a sudo rule newly applying to a user is not fetched by a lookup).
    To apply one at once, reset the machine's SSSD cache:
    `systemctl stop sssd; rm -f /var/lib/sss/db/cache_* /var/lib/sss/mc/*; systemctl start sssd`.

### Rehearsal, 2026-12-25

This was the whole path on prettyhatemachine. FreeIPA 4.13.4 ran on freeipa-vm's
AlmaLinux 10.3 x86_64_v2 server (Incus; `up` took about 22 minutes). A txwtf from
master ran on the same host:

1. **Turning it on:**
   - `txwtf freeipa bootstrap --connection <freeipa-vm connection> --enable`
     took 15 s: user, role, policy, password, sign-in.
   - The running instance read the settings from the database.
2. **Before FreeIPA was on:** three users added SSH keys.
3. **Registration:** the owner registered `web1`, and txwtf pushed the owner, the
   host in `txwtf-machines`, and `txwtf-m1` (HBAC and sudo).
4. **Enrollment:** `web1` (Ubuntu 24.04) enrolled with txwtf's OTP, by the guest
   script.
5. **Logins and grants:**
   - The owner logged in with the key from their txwtf profile and had sudo.
   - Users without a grant were refused.
   - A grant let a user log in within seconds, without sudo.
   - A sudo grant applied after an SSSD cache reset.
   - A revocation refused the user at once, and txwtf disabled their FreeIPA
     account, since they were no longer eligible.
6. **Disabling:** disabling the owner in txwtf refused their login within 4 s;
   re-enabling allowed it again within about 20 s.
7. **Re-enrollment:** the owner's reset of the enrolled machine got 409, an
   admin's reset worked, and the machine re-enrolled in 38 s.

## Not yet

- txwtf as FreeIPA's external identity provider, so users can `kinit` or log in
  with a txwtf sign-in (F4 in the design).
- Provisioning VMs through txwtf (F5): it will register them the same way.
- Account deletion: txwtf has none. If it gains one, the plan is
  `user_del --preserve`, which this role cannot do yet.

Tests: [INTEGRATION_TESTING.md](INTEGRATION_TESTING.md#freeipa-testing).
