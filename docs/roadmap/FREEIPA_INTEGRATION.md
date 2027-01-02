# FreeIPA integration

> **Document Version:** 1.0
> **Created:** December 22, 2026
> **Status: PROPOSED.** Decisions D1–D10 below need the owner's OK; each one has a
> recommendation. The FreeIPA behaviour this relies on (commands, errors, privileges, the
> service-account setup, `idp-add`) was checked against FreeIPA 4.13.4 in the official
> `almalinux-9` container on 2026-12-22. The client and sync integration tests also pass against
> the freeipa-vm deployment's AlmaLinux 10.3 server (FreeIPA 4.13.4), where an LDAPS read showed
> the synced entries as above. This document replaces the FreeIPA parts of
> [CLOUD_INFRASTRUCTURE_PLAN.md](CLOUD_INFRASTRUCTURE_PLAN.md) (v2.5): Part I (Phases 1–11), the
> identity half of Phase 12, and the enrollment service of Phase 18.
> **Related:** [OIDC.md](../OIDC.md), [FEDERATED_AUTH.md](FEDERATED_AUTH.md),
> [OIDC_PROVIDER_DESIGN.md](OIDC_PROVIDER_DESIGN.md), [PERMISSIONS.md](../PERMISSIONS.md),
> [JOBS.md](../JOBS.md).

## Why now

The owner, 2026-12-22: FreeIPA is "the way we provide access controls for systems", including
"access controls for users' machines that they provision through txwtf". FreeIPA servers run on
AlmaLinux or Rocky Linux. A separate effort is building that server deployment, packaged with
cvcpkg.

The cloud plan's FreeIPA track was written in February 2026, before most of what txwtf is now:

- **txwtf is the org's identity provider.** Its OIDC provider ([OIDC.md](../OIDC.md)) has:
  - PKCE;
  - confidential and public clients;
  - a `groups` claim;
  - back-channel logout;
  - the RFC 8628 device grant (#315).

  The WordPress sites moved to it.
- **Federated auth** ([FEDERATED_AUTH.md](FEDERATED_AUTH.md)) brokers peer instances' users as
  local *shadow* users, keyed `(origin_domain, remote_subject)`.
- **Guests:** ephemeral accounts keyed by a device ([CALLS_AND_GUESTS.md](CALLS_AND_GUESTS.md)).
- **Groups and permission codes** gate every route.

The plan has txwtf authenticate *against* FreeIPA, with:

- LDAP and Kerberos logins;
- SPNEGO;
- a 30-day cache of password hashes for offline logins;
- two-way group sync with a conflict-resolution table;
- a custom LDAP schema for avatars and view counts.

With txwtf as the identity provider that runs the wrong way. Some of it is a liability (cached password
hashes), and none of it is needed to put access control on machines.

The earlier FreeIPA server (`freeipa-3.star.vpn.tx.wtf`) is gone and that rollout was abandoned
(vm-provisioning `docs/TXWTF-AUTH-FLEET.md`). Nothing in txwtf talks to FreeIPA today:
- no code, no dependency and no tests;
- no SSH key storage;
- no machine or host model.

## The shape

```
               txwtf (source of truth for people)
  users · groups · SSH keys · machines · machine grants
                         │
                         │  reconcile: periodic + on change
                         │  JSON-RPC over HTTPS, one service account
                         ▼
               FreeIPA (enforcement for machines)
  users · groups · hosts · HBAC rules · sudo rules
                         │
                         │  SSSD (ipa-client-install, enrolled with a one-time password)
                         ▼
                   enrolled machines
  SSH login by key (from the txwtf profile), later by txwtf sign-in (D9)
```

- **People flow one way, txwtf → FreeIPA.** txwtf never reads identities back.
- **txwtf creates and owns a small, named set of policy objects for the machines registered
  through it:**
  - one host per machine;
  - one HBAC rule and one sudo rule per machine;
  - a host group and a marker user group.

  It reconciles only those. Everything else in FreeIPA belongs to its operators.
- **FreeIPA stays a standard directory** that other applications can bind to over LDAP directly,
  NetBox first ([Two paths, one directory](#two-paths-one-directory)). txwtf adds nothing a
  generic LDAP client can't read, and never removes a group, user or membership it didn't create.
- **Off by default.** `freeipa.enabled` is `0` on every instance. Then:
  - no job runs;
  - no FreeIPA call is made;
  - the new endpoints answer 503.

## Two paths, one directory

The owner, 2026-12-22: continue txwtf's FreeIPA work, and also let applications use FreeIPA
directly, "a direct freeIPA -> kti-noc/netbox path". NetBox is first, via django-auth-ldap with
group mirroring, with no txwtf in the path. So an application can reach people in two ways:

| | Path A: OIDC via txwtf | Path B: LDAP to FreeIPA |
|---|---|---|
| The app talks to | tx.wtf (`/oauth/*`) | FreeIPA (LDAPS, `cn=accounts`) |
| Signs in | txwtf accounts, and peers' through federated auth | anyone with a FreeIPA password |
| Groups from | the `groups` claim (txwtf names) | `memberOf` (FreeIPA names: `txwtf-<name>` for txwtf's) |
| Good for | apps that speak OIDC (the WordPress sites, NetBox's SSO) | apps that only speak LDAP, or that must work while tx.wtf is down |

**One directory either way.** For the people and groups txwtf manages, path B sees what path A
does, because txwtf pushes them:
- a txwtf group `ops` that an admin maps is `cn=txwtf-ops,cn=groups,cn=accounts,...` in
  FreeIPA;
- its members carry `memberOf` that group;
- people FreeIPA's operators create directly (staff, contractors) exist only on path B, unless D9's
  IdP binding or Entra brings them in.

**What txwtf guarantees an LDAP consumer:**
- **Only standard FreeIPA objects, made through FreeIPA's own API.**
  - Users go under `cn=users,cn=accounts`, groups under `cn=groups,cn=accounts` (POSIX
    `groupOfNames` with `member`), host groups, HBAC and sudo rules.
  - FreeIPA's memberOf plugin keeps `memberOf` on users, nested groups included.
- **No custom schema and no txwtf-only attributes.** The one marker is the value `txwtf-managed`
  of FreeIPA's own `userClass` attribute (the one automember rules use); generic clients ignore
  it.
  - Checked on 4.13.4: a txwtf-made user's entry has only FreeIPA's standard object classes,
    `memberOf`, and `userClass: txwtf-managed`.
- **Predictable names:**
  - every group txwtf creates is `<prefix><name>` (default prefix `txwtf-`), plus the marker
    group `<prefix>users`;
  - the host group is `<prefix>machines`, and the rules are `<prefix>m<id>`;
  - an LDAP consumer can filter `(cn=txwtf-*)` or name exact DNs.
- **txwtf never deletes, renames or edits what it didn't create** (D5, D7):
  - **groups:** in a group txwtf manages, it adds and removes only txwtf-managed users; members
    anyone else added stay. It deletes a group on unmapping only if it created it;
  - **rules:** in a per-machine rule, it removes only txwtf-managed users, txwtf-mapped groups and
    its own hosts; anything an operator added stays. Services are only ever added;
  - **users:** it disables only users it manages, and never deletes any.

**Passwords decide who can use path B.** txwtf-managed users get no FreeIPA password (D2), so
they cannot bind over LDAP. For them, an app has two options:
- use path A;
- or, if the owner wants it, txwtf gives them a FreeIPA password (Q5).

Checked on 4.13.4: `txwtf-sync` can set a user's password, and after a change through
`/ipa/session/change_password` it is the user's own, not expired. A simple bind with it over
LDAPS then works.

For NetBox, as a sketch for that work to settle:
- django-auth-ldap binds with the read-only account the FreeIPA deployment provides;
- it finds users under `cn=users,cn=accounts,<base>` by `uid`;
- it finds groups under `cn=groups,cn=accounts,<base>` (`GroupOfNamesType`), and mirrors only the
  groups it maps to roles, e.g. `txwtf-netbox-admins`.

Whether one NetBox can offer both OIDC and LDAP sign-in at once is for the NetBox work to confirm.

## Decisions for the owner

### D1. Source of truth

**Recommended:**
- txwtf owns txwtf-managed identities and pushes them: users, the membership of mapped groups, and
  SSH keys.
- FreeIPA owns host, HBAC and sudo policy.
- txwtf creates the policy objects for machines registered through it and reconciles only those.

Why:
- **Two masters need a conflict policy, and every policy is wrong for somebody.** The plan's table
  (`freeipa_wins`, `txwtf_wins`, `merge`, `manual`) is that problem written down.
- **txwtf already has everything needed to manage people:** registration, email verification, the
  group UI, permission codes, federated identities and guests. FreeIPA's job is to enforce access
  on machines.
- **One-way sync makes every write idempotent and every reconcile safe to repeat.**

How "owned" is decided:
- txwtf's own tables are the record (see [Data model](#data-model)). An IPA user is txwtf's only if
  txwtf created it, or an admin linked it explicitly.
- An existing IPA account with a colliding name is never adopted silently (D4).
- Every IPA user txwtf creates carries the user class `txwtf-managed` and is a member of a marker
  group, `txwtf-users`. The class lets txwtf recognise its own account after a crash between
  creating it and recording it; the group lets IPA operators see txwtf's users and write their own
  rules against them.
- Edits made in FreeIPA to a txwtf-managed user (name, mail, keys) are overwritten by the next
  reconcile. Edits to anything else in FreeIPA are left alone, and so are additions to what txwtf
  owns: a member an operator puts in a txwtf group or rule stays (see
  [Two paths, one directory](#two-paths-one-directory)).

**One txwtf instance pushes to one FreeIPA domain.** Two instances pushing users into the same
domain would collide on uids (both have a `joe`). An operator who wants dev.tx.wtf and tx.wtf in
one IPA domain sets a distinct `freeipa.name_prefix` per instance and leaves user push on for only
one of them.

Rejected:
- **Two-way sync (the plan):** conflict resolution and loops for no benefit.
- **FreeIPA as master:** it makes FreeIPA a login dependency for the social site, and needs the
  LDAP/Kerberos login path deferred in D8.

### D2. Which users are pushed

**Recommended:** not every account. A user is pushed when:
- they are a member of a mapped group (D5); or
- they own a registered machine, or have been granted access to one (D7).

Accounts never pushed:
- guests;
- the internal accounts (id 0 `__system__`, `__escrow__`);
- federated shadow users, unless D3 is turned on.

Why:
- Most tx.wtf accounts are social and will never log in to a machine.
- Every account in FreeIPA is one more principal in the domain.

Pushed users get no password. txwtf's password hashes are werkzeug scrypt, which FreeIPA cannot
use, and txwtf will not send cleartext. So a pushed user:
- logs in to machines with an SSH key (D7), or later through txwtf (D9);
- cannot `kinit` with a password or sign in to the IPA web UI;
- cannot LDAP-bind.

That limits what a pushed account can do.

When a user stops being eligible, they are **disabled** in FreeIPA, not deleted (D4).

### D3. Federated and shadow users

**Recommended:**
- **Off by default** (`freeipa.sync_federated = 0`).
- When on, shadow users are pushed under the D2 rules, with uids namespaced by home domain.
- Their remote groups never become FreeIPA groups.

A shadow user's local username is `bob@peer.example` (`fed_auth.shadow_username`), and an IPA uid
cannot contain `@`. The uid is:
- **`<remote>.<home_domain>`, lowercased**, e.g. `bob.peer.example`, when the result is a valid IPA
  uid of at most `freeipa.max_uid_length` characters (32, FreeIPA's default
  `ipamaxusernamelength`);
- otherwise **`<remote, first 12 characters>.<8 hex of sha256(origin_domain \0 remote_subject)>`**.
  This form is used when the remote name needs sanitising or the uid would be too long.

Collision-free by construction:
- local usernames never contain `.` (`^[_a-zA-Z][_a-zA-Z0-9-]{0,30}$`);
- full shadow uids contain at least two dots, because a domain has one;
- hashed uids contain exactly one.

The link is the local shadow row's `user_id`, which `FederatedIdentity` keys by
`(origin_domain, remote_subject)`, so a remote rename doesn't move it.

Groups follow the same rule as federated auth's default `ignore` policy: a peer's `root` never
grants anything here. A shadow user reaches FreeIPA groups only through local mapped groups and
local machine grants.

### D4. Naming: uids, collisions, renames, disable vs delete

**uid**
- The txwtf username lowercased. FreeIPA lowercases uids; txwtf usernames are case-sensitive.
- Local usernames are 1–31 characters of `[_a-zA-Z0-9-]` starting with a letter or `_`, so every
  one is a valid IPA uid.
- `uidNumber` and `gidNumber` are allocated by FreeIPA from its ID range. They are never derived
  from txwtf ids.

**Collisions**
- When the uid is taken in FreeIPA by an account txwtf did not create, txwtf does not adopt it, and
  it does not invent a suffix: a surprise `joe2` is worse than a clear error. The user's sync state
  becomes `conflict` with the reason. An admin resolves it by either:
  - linking the existing account (`POST /admin/freeipa/users/{id}/link`), which takes it over; or
  - setting a uid override for that user.
- The same applies to:
  - `Joe` and `joe` on one instance: the lower user id gets the uid, and the other is a conflict;
  - names that clash with an existing group: FreeIPA makes a private group of the same name for
    every user, so `user_add` of a group's name fails with `ManagedGroupExistsError` (4024);
  - a deny list of system accounts: `root`, `bin`, `daemon`, `adm`, `lp`, `sync`, `shutdown`,
    `halt`, `mail`, `operator`, `games`, `ftp`, `nobody`, `sshd`, `admin`, `systemd-*`, and
    others in code.

**Renames**
- txwtf has no username rename today (`update_user` takes no username).
- If one is added, the reconcile follows it with `user_mod --rename`, keyed on the stored link. The
  `uidNumber` stays, so files on machines keep their owner; the home directory path is left as it
  was.

**Disable vs delete**
- `User.enabled = False` in txwtf, or losing eligibility (D2): `user_disable` (`nsaccountlock`).
  SSSD then refuses logins. The uid, `uidNumber` and files remain.
- Re-enabling or regaining eligibility: `user_enable`.
- txwtf has no account deletion. If one is added, it maps to `user_del --preserve` after a grace
  period, never a hard delete, so a `uidNumber` is never reused across the fleet. A reused
  `uidNumber` hands a new person the old one's files.

**Fields pushed**

| IPA attribute | From |
|---|---|
| `uid` | as above |
| `givenname` / `sn` | `User.name` split at the first space; the username when a part is empty |
| `cn` | `User.name`, else the username |
| `mail` | `User.email`, only when `email_verified`; never a shadow user's `.invalid` placeholder |
| `ipasshpubkey` | the user's SSH keys (D7), replaced as a set |
| `nsaccountlock` | `not enabled` |

The plan's custom schema is dropped: avatar, header, description and view counts in LDAP. Nothing
on a machine needs them.

### D5. Groups and permission codes

**Group mapping**
- A txwtf group is pushed only when an admin maps it (`PUT /admin/freeipa/groups/{group_id}`).
- The IPA name is `freeipa.name_prefix` + the group name, sanitised. With the default prefix
  `txwtf-`, `ops` becomes `txwtf-ops`.
  - The prefix keeps txwtf's groups clear of FreeIPA's built-ins.
  - An admin may give an explicit IPA name instead.
- Membership is pushed for txwtf-managed users: those who leave the txwtf group are removed from
  the IPA group. Members txwtf doesn't manage, added by an operator, are never removed.
- Unmapping a group deletes the IPA group only if txwtf created it. A pre-existing group an admin
  mapped (it must carry the prefix) is left in place, minus the txwtf-managed members txwtf put
  there.
- Groups are POSIX, so they appear in `id` on machines and can own files.
- A machine grant to a txwtf group maps it implicitly (D7).
- **txwtf's admin group (`root`) is never mapped to IPA's `admins`, and txwtf creates no IPA admins
  at all.** FreeIPA administration stays with its operators, the same rule federated auth applies
  to a peer's `root`.

**Permission codes**

Appended to `PermissionCodeInfo` just before `NUM_CODES`. Values are stored as integers, so they
are never reordered; 373 onward as of this writing.

| Code | Meaning | Default grant |
|---|---|---|
| `FreeIPAAdmin` | Configure the integration, see sync state, run a sync, map groups, link and override accounts | admin group (automatic: `PermissionGroups.admin` is every code) |
| `MachineOwn` | Register machines, get their enrollment password, grant and revoke access on machines you own | **none**; an admin grants it to the groups allowed to have machines |
| `MachineAdmin` | List and manage every machine and grant | admin group |
| `SSHKeyManageSelf` | Add, list and remove your own SSH keys | the default `user` group |
| `SSHKeyAdmin` | List and remove any user's SSH keys | admin group |

These replace the plan's 40-odd `FreeIPA*` codes, most of which gated features dropped above:
- user creation in IPA from txwtf;
- the auth cache;
- DNS;
- service keytabs;
- a general-purpose web admin for FreeIPA.

FreeIPA's own web UI and CLI remain the admin tools for everything txwtf does not own.

### D6. Service account credentials

**Recommended:**
- a dedicated IPA **user** `txwtf-sync` with a **password**;
- membership in a custom IPA role holding only the privileges the sync needs;
- the password stored in txwtf's settings as a secret.

Why a password rather than a service principal keytab:
- **A keytab needs GSSAPI on the txwtf host:**
  - python-gssapi and MIT krb5 libraries, neither in txwtf's dependency closure or in cvcpkg;
  - a `krb5.conf`;
  - a credential cache.

  It also needs `/ipa/session/login_kerberos`. A password over TLS to
  `/ipa/session/login_password` reaches the same API with no new native dependency.
- **The client takes its authenticator as a pluggable piece,** so a keytab can follow if the owner
  prefers one.

The role, created once by an IPA admin (the runbook below has the commands):

| Privilege | Why |
|---|---|
| `User Administrators` | add, modify, disable and enable pushed users and their SSH keys |
| `Group Administrators` | add groups and manage their membership |
| `Host Administrators` | add hosts with an enrollment password, reset it, remove hosts |
| `Host Group Administrators` | the `txwtf-machines` host group |
| `HBAC Administrator` | per-machine HBAC rules |
| `Sudo Administrator` | per-machine sudo rules |

FreeIPA's ACIs protect administrators from these privileges. Checked as `txwtf-sync` on 4.13.4:
- it cannot change `admin`'s attributes or password (`ACIError`);
- it cannot disable the last admin (`LastMemberError`);
- it cannot add anyone to `admins`.

It *can* enable and disable any HBAC rule, `allow_all` included. txwtf never touches rules it did
not create.

The role does not cover `user_del --preserve` (moving an entry to deleted users needs
`moddn`). txwtf never deletes users (D4), so that is as intended.

Handling:
- **Settings:** `freeipa.password` is a secret by the settings schema's name rule:
  - the tree holds only `freeipa.password.set`;
  - `GET /settings/tree` shows `value: null, set: true`;
  - the admin API reports `password_configured`, never the value.
- **Never logged.** The client never logs the password, request bodies or cookies. Errors carry
  FreeIPA's error name and message, never the request.
- **Password expiry:** FreeIPA expires an admin-set password at first use; the login answers 401
  with `X-IPA-Rejection-Reason: password-expired`. Its global policy also expires passwords after
  90 days, and refuses an expiry date beyond that.
  - The runbook has the account replace the admin-set password itself
    (`/ipa/session/change_password`, or `kinit`).
  - It then puts the account in a group whose password policy has `--maxlife=0` before moving the
    expiry out.
  - The status endpoint reports a refused sign-in with FreeIPA's reason.
- **TLS:** verification is on. `freeipa.ca_file` points to the IPA CA (`/etc/ipa/ca.crt` on an
  enrolled host). There is no "verify off" path outside test mode.

### D7. Machine access

**A machine** is a txwtf record that becomes an IPA host:

1. A user with `MachineOwn` registers it with a name. The FQDN is `<name>.<freeipa.host_domain>`;
   the name is a DNS label and the FQDN is unique.
2. txwtf calls `host_add` with `force` (no DNS check) and a fresh one-time password, and adds the
   host to the `txwtf-machines` host group.
3. The password is **returned once** in the response, with the `ipa-client-install` line to run.
   txwtf does not store it; FreeIPA keeps only a hash.
4. While the host has no keytab, the owner can reset the password (`host_mod --random`). After
   enrollment, a reset needs `MachineAdmin`.
5. The cloud plan's VPS work (Phases 14–18) calls the same service with the password in
   cloud-init, so "a machine a user provisions through txwtf" and "a machine a user registers" are
   one path.

**Access** is per machine, with two IPA objects named by the machine's id, so a rename never
breaks them. txwtf keeps the members it manages exactly as computed; members an operator adds
stay (they hold FreeIPA admin and own that choice):
- an **HBAC rule** `txwtf-m<id>`:
  - members: the owner, granted users and granted groups;
  - host: the machine;
  - services: `sshd`, `login`, `sudo`, `sudo-i`;
- a **sudo rule** `txwtf-m<id>`:
  - members: the owner and the grants marked `sudo`;
  - host: the machine;
  - commands: all; run as any user or group;
  - option `!authenticate`.

HBAC must allow the `sudo` services, or SSSD refuses sudo at the PAM account step. A grant without
`sudo` passes HBAC for sudo but matches no sudo rule, so sudo still refuses it.

**`!authenticate` is a choice to confirm.** Pushed users have no password (D2), so a sudo that
prompts can never succeed. The cost: anyone holding the user's SSH key gets root on machines where
they have sudo. When D9 lands, sudo can authenticate through txwtf instead; the option then
becomes a per-grant flag.

**Grants**

`MachineGrant` rows hold `(machine, user or group, sudo)`. The owner has an implicit login and
sudo grant. Granting and revoking takes effect at the next targeted reconcile, which the request
triggers. On enrolled machines, SSSD applies HBAC at the next login. A revocation does not end
sessions already open.

**SSH keys**

A new per-user key list. SSSD serves keys from FreeIPA via `sss_ssh_authorizedkeys`, which
`ipa-client-install` configures.
- Each key is parsed and checked before it is accepted:
  - Ed25519, ECDSA, the `sk-` FIDO types, and RSA of 3072 bits or more;
  - a comment is optional;
  - at most 10 keys per user.
- Keys are pushed as the full `ipasshpubkey` set, so removing a key in txwtf removes it from every
  machine.

**FreeIPA's `allow_all` HBAC rule must be disabled.** A fresh FreeIPA domain ships with it
enabled, which lets every user log in to every host and makes the rules above meaningless.

While it is enabled, the integration still pushes. The grants are a subset of what `allow_all`
already allows, so pushing them loosens nothing. It warns on the status endpoint, in every machine
registration response, and in each full reconcile's report. Disabling `allow_all` is the IPA
operator's step, after they have a rule of their own for the admins.

### D8. Authentication into txwtf via FreeIPA (LDAP, Kerberos, SPNEGO)

**Recommended: defer it; don't build it now.**
- Under D1, FreeIPA's users are a projection of txwtf's. Authenticating txwtf against FreeIPA would
  be circular.
- The plan's offline cache kept password hashes for 30 days. That is a liability we don't need.
- SPNEGO needs GSSAPI and a keytab on the web host, and browsers configured for Negotiate. That
  only pays off on a Kerberized intranet, which we don't have.

Revisit if FreeIPA ever holds people txwtf doesn't, such as staff created directly in IPA. The
shape would then be an IPA-backed login source behind the OIDC surface ("FreeIPA as a claim
source" in [OIDC_PROVIDER_DESIGN.md](OIDC_PROVIDER_DESIGN.md)), not a second login system.

### D9. txwtf as FreeIPA's external identity provider (`ipa idp-add`)

**Recommended: yes, as phase F4, after the sync.** This is the bridge between the two systems: a
user signs in to txwtf in a browser and gets a Kerberos ticket or an SSH login on an enrolled
machine. FreeIPA never holds a password for them.

How FreeIPA's external IdP works:
- It landed in FreeIPA 4.9 / 4.10, with krb5 fixes backported to RHEL 8.7 and 9.1, and needs
  SSSD 2.7.0+ on clients. The AlmaLinux and Rocky 9 and 10 FreeIPA servers qualify; 4.13.4 has it
  (checked).
- The **IdP must support the RFC 8628 device grant.**
- `oidc_child` on each FreeIPA server:
  1. starts a device authorization;
  2. polls the token endpoint;
  3. reads the **userinfo endpoint**;
  4. compares the claim the idp object names (`--idp-user-id`) with the user's `ipaidpsub`.
- A user is bound with `ipa user-mod <uid> --user-auth-type=idp --idp=<name> --idp-user-id=<value>`.
- Accounts must exist in FreeIPA first (no auto-provisioning), which is exactly what the sync does.
- Logins need a FAST channel (`kinit -n` armor, or the host keytab under SSSD). There is no direct
  web UI login for such users.

What txwtf already provides:

| FreeIPA needs | txwtf has |
|---|---|
| device authorization endpoint | `/oauth/device_authorization`, per-client opt-in (`allow_device_grant`) |
| token endpoint with the device-code grant | `/oauth/token`, `urn:ietf:params:oauth:grant-type:device_code` |
| userinfo | `/oauth/userinfo` |
| JWKS | `/.well-known/jwks.json` |
| confidential client (or public) | both; `client_secret_post` and `client_secret_basic` |

URLs are not discovered; each is given to `ipa idp-add` explicitly:

```
ipa idp-add txwtf \
  --dev-auth-uri https://tx.wtf/oauth/device_authorization \
  --auth-uri     https://tx.wtf/oauth/authorize \
  --token-uri    https://tx.wtf/oauth/token \
  --userinfo-uri https://tx.wtf/oauth/userinfo \
  --keys-uri     https://tx.wtf/.well-known/jwks.json \
  --client-id <id> --secret \
  --scope "openid profile" \
  --idp-user-id sub
```

`--auth-uri` is required (or `--provider`) even though only the device flow uses the IdP. On
4.13.4, this `idp_add` and the user binding (`ipauserauthtype=idp`, `ipaidpconfiglink`,
`ipaidpsub`) were checked against a scratch IdP entry; no sign-in was attempted.

Matching on `sub`:
- The txwtf client for FreeIPA is registered `--device-grant` with `subject_format = uuid`, so
  `sub` is the user's `subject_uuid`. It is opaque, never reassigned and survives a rename.
- When the IdP is configured (`freeipa.idp_name`), the sync sets each pushed user's
  `ipauserauthtype=idp`, `ipaidpconfiglink` and `ipaidpsub`. It computes the value with the same
  function the OIDC provider uses, so the two cannot drift.
- Shadow users always get the domain-qualified form (`<uuid>@<home_domain>`), which still matches.

Matching on `preferred_username` or `email` would be weaker: a username could be renamed later,
and a shadow user's email is a placeholder.

Things to settle when F4 is built:
- **Rate limits.**
  - `/oauth/device_authorization` is on the `auth_strict` tier, 10 a minute per client address, and
    every sign-in comes from a FreeIPA server's address.
  - For more than a handful of concurrent logins, add the FreeIPA servers to
    `TXWTF_RATE_LIMIT_EXEMPT_IPS`, or give the FreeIPA client its own budget.
- **A device-only client still needs one `redirect_uri` at registration.** Register the FreeIPA
  server's URL, or relax the rule for clients that only use the device grant.
- **Phishing** rides on the device grant (OIDC.md). The consent page names the client, and the user
  code expires in 10 minutes.
- **Network.** Every FreeIPA server needs outbound HTTPS to tx.wtf.

**Microsoft Entra.**
- FreeIPA's `--provider microsoft --org <tenant-id>` template binds IPA users to Entra the same way.
- A user has exactly one `ipaidpconfiglink`, so one account can't sign in through both.
- If the owner adopts Entra:
  - txwtf-managed users stay bound to txwtf;
  - Entra binds only accounts made directly in FreeIPA that are not in txwtf (staff, contractors).
- If txwtf users should sign in with a Microsoft account, the place for that is an upstream IdP in
  front of txwtf ("Sign in with Microsoft" at tx.wtf). FreeIPA keeps one IdP for txwtf's people.
- See Q2.

### D10. Off by default; rollout

`freeipa.enabled = 0` by default. While it is off:
- the reconcile job starts but does nothing;
- the change hooks drop their events;
- `/admin/freeipa/*`, `/machines/*` and `/user/ssh-keys` answer 503 `FreeIPADisabled`;
- the new tables stay empty.

The SSH key endpoints are an exception if the owner wants keys collected before FreeIPA is live
(Q1).

| Phase | Scope | PR |
|---|---|---|
| **F0** | This design | docs |
| **F1** | Async FreeIPA JSON-RPC client, settings, mocked-transport tests | code |
| **F2** | Reconcile (users, mapped groups, SSH keys), machine registration and grants, permission codes, migrations, the FreeIPA integration test lane | code, stacked on F1 |
| **F3** | Operator runbook applied to the new FreeIPA servers; turn it on for one instance. `txwtf freeipa bootstrap` is the runbook as code. The whole path was rehearsed on a local freeipa-vm deployment on 2026-12-25 (docs/FREEIPA.md); the first real deployment awaits its host and domain | ops |
| **F4** | txwtf as FreeIPA's external IdP (D9) | code + ops |
| **F5** | VPS provisioning calls machine registration with the password in cloud-init (cloud plan Phases 14–18) | code |

## The client (F1)

`txwtf/core/freeipa.py`: an async client for FreeIPA's JSON-RPC API.

**httpx, not python-freeipa:**
- httpx (0.28.1) is already a pinned direct dependency and is async.
- python-freeipa is synchronous and built on requests, so every call would go through a thread
  pool.
- Its generated `ClientMeta` surface is tied to one server's API version, and it is low-activity:
  1.0.10 in September 2025, before that nothing between 2020 and 2024.
- The surface txwtf uses is about 30 commands over one endpoint. Error handling, retries and rate
  limits are ours to define either way.
- httpx needs no new dependency, so no cvcpkg recipe changes.
- Unit tests use `httpx.MockTransport`, the pattern `tests/test_mailinabox.py` already uses.

**Connection and session**
- `FreeIPAConfig`:
  - `server`: the FQDN, used for URLs, `Referer` and TLS name checks;
  - optional `address`: a host and port to dial instead, for a server reached by IP or through a
    tunnel; the TLS name check still uses `server`;
  - `username`, `password`, `ca_file`, `timeout_seconds`, `max_concurrency`, `max_retries`.
- **Login** is `POST /ipa/session/login_password` with form fields `user` and `password`, a
  `Referer: https://<server>/ipa` header and `Accept: text/plain`. FreeIPA refuses requests without
  the Referer (`RefererError`, 911).
  - The `ipa_session` cookie lives in the client's cookie jar.
  - A 401 on a later call means the session expired: the client logs in again once and repeats the
    call.
  - A 401 at login maps by `X-IPA-Rejection-Reason` to `FreeIPAAuthError`: invalid password,
    password expired, or account locked.
- **Calls** are `POST /ipa/session/json` with `{"method": m, "params": [args, options], "id": n}`.
  - Every call sends `version` (pinned to the API version the client was written against; the server
    accepts older versions).
  - `batch` is used where a reconcile issues many reads.

**Errors**
- `FreeIPAError` carries `code`, `name` and `message` from the response's `error` object.
- Subclasses map the codes callers branch on:

  | Class | FreeIPA error (code) |
  |---|---|
  | `FreeIPANotFound` | NotFound (4001) |
  | `FreeIPADuplicate` | DuplicateEntry (4002), ManagedGroupExistsError (4024) |
  | `FreeIPANoChange` | EmptyModlist (4202) |
  | `FreeIPAAccessDenied` | ACIError (2100) |
  | `FreeIPAValidationError` | ValidationError (3009), RequirementError (3007), ConversionError (3008), OptionError (3005) |
  | `FreeIPAAlreadyInState` | AlreadyActive (4009), AlreadyInactive (4010) |
  | `FreeIPAAuthError` | AuthenticationError (1000), SessionError (1200), PasswordExpired (1202), UserLocked (1204), and others in that range |
  | `FreeIPAUnavailable` | transport errors, timeouts and 5xx after retries |

- Member commands (`group_add_member`, `hbacrule_add_user`, …) report failures inside a successful
  result (`failed.member.user = [[name, reason]]`). The client returns those as a structured
  result:
  - "already a member" and "not a member" count as success for idempotent callers;
  - anything else raises.
- Typed operations swallow `FreeIPANoChange` and `FreeIPADuplicate` where the operation is an
  "ensure".

**Retries and rate limits**
- Retried: connection errors, timeouts, 502/503/504 and 429. Exponential backoff with full jitter
  (base 0.5 s, cap 8 s, `max_retries` 3); a `Retry-After` header is honoured.
- Not retried: other 4xx, FreeIPA application errors, and a second login failure.
- Retrying an add whose response was lost yields `DuplicateEntry`, which the "ensure" operations
  absorb. The JSON-RPC `id` makes no idempotency promise, and none is needed.
- A semaphore caps concurrent requests (`max_concurrency`, default 4). FreeIPA's WSGI process pool
  is small, and a reconcile of a few thousand users should not starve the web UI.
- An optional minimum interval spaces requests out.

**Typed operations**

Dataclass results; FreeIPA returns most attributes as one-element lists, and the client flattens
them.

| Area | Operations |
|---|---|
| server | `ping`, `whoami`, `api_version` |
| users | `user_show`, `user_find`, `user_add`, `user_mod`, `user_disable`, `user_enable`, `user_del(preserve=True)`, `user_set_ssh_keys` |
| groups | `group_show`, `group_add`, `group_del`, `group_add_members`, `group_remove_members`, `group_members` |
| hosts | `host_show`, `host_add(fqdn, otp=… or random)`, `host_reset_otp`, `host_del`, `host_disable`, `hostgroup_add`, `hostgroup_add_hosts`, `hostgroup_remove_hosts` |
| HBAC | `hbacrule_show`, `hbacrule_add`, `hbacrule_del`, `hbacrule_enable` / `disable`, `hbacrule_add_members` / `remove_members` (users, groups, hosts, hostgroups, services) |
| sudo | `sudorule_show`, `sudorule_add` (categories), `sudorule_del`, `sudorule_add_members` / `remove_members`, `sudorule_add_option` |
| raw | `call(method, *args, **options)` for anything else |

**Logging**
- At debug level, one line per call: method name, primary argument, duration and outcome.
- Never options, which can hold passwords and OTPs; never cookies; never response bodies.

## Sync and machine access (F2)

### Data model

New tables, created by `init_db` and by a guarded alembic migration after head `bg1a`:

| Table | Columns (main) |
|---|---|
| `freeipa_account` | `user_id` (unique), `uid` (unique), `uid_override`, `state` (`pending`, `active`, `disabled`, `conflict`, `error`), `reason`, `linked` (adopted, not created), `created_in_ipa`, `synced_at`, `ssh_keys_hash` |
| `freeipa_group_map` | `group_id` (unique), `ipa_name` (unique, starts with the prefix), `implicit` (made by a machine grant, removed with the last one), `created_in_ipa` (txwtf made the IPA group, so it may delete it), `created_by`, `created_at` |
| `user_ssh_key` | `user_id`, `key_type`, `key_data`, `comment`, `fingerprint_sha256` (unique per user), `created_at` |
| `machine` | `name`, `fqdn` (unique), `owner_user_id`, `description`, `state` (`registered`, `enrolled`, `error`), `ipa_created_at`, `enrolled_at`, `created_at` |
| `machine_grant` | `machine_id`, `user_id` or `group_id` (exactly one), `sudo`, `granted_by`, `created_at`; unique per `(machine, principal)` |

### Reconcile

One idempotent function, run for a set of users and groups (targeted) or for everything (full):

1. **Eligible users:** members of mapped groups, machine owners, user grantees and members of
   group grantees, minus guests, internal accounts, and shadow users unless D3 is on.
2. **Each eligible user:**
   - compute the uid;
   - create or update the user (fields in D4);
   - enable it;
   - set the SSH keys;
   - add it to `txwtf-users`;
   - record the state.

   A user who is no longer eligible, or is disabled in txwtf, is disabled in FreeIPA.
3. **Each mapped group, and each group with a machine grant:**
   - ensure the IPA group exists, recording whether txwtf created it;
   - add the txwtf-managed users who should be in it, and remove the txwtf-managed users who
     shouldn't;
   - leave any other member alone.
4. **Each machine:**
   - ensure the host is in `txwtf-machines`;
   - ensure the HBAC rule and the sudo rule exist, adding the computed members and removing only
     txwtf-managed principals that shouldn't be there;
   - record `enrolled` once FreeIPA reports a keytab.
5. **Objects txwtf created that it no longer has records for:**
   - rules named `<prefix>m<id>` for a deleted machine are deleted, if their description still
     marks them as txwtf's;
   - users are only ever disabled.

Each user is handled on its own: one user's error is recorded on that user's row and the rest
continue.

The full reconcile reads FreeIPA's users once (`user_find --all` in the marker group) and compares
in memory. Without `--all`, FreeIPA leaves out `cn`, `userclass` and the keys themselves (only
their fingerprints). Groups and rules are one `*_show` each, and the sweep is one `hbacrule_find`
and one `sudorule_find` by prefix. A no-op reconcile is therefore a few reads per group and machine,
not several per user.

**Triggers**
- **A periodic job**, `FreeIPASyncJobManager` (`BaseJobManager`):
  - interval `TXWTF_FREEIPA_SYNC_JOB_INTERVAL`, default 900 s;
  - leader-gated through the cluster's `singleton-jobs` lease, like the other jobs;
  - it does nothing while `freeipa.enabled` is off.
- **Change hooks**, for a targeted reconcile a couple of seconds after:
  - group membership, a group's deletion, and a user's `enabled` flag, which today only write
    SystemLog rows. F2 emits the already-defined `GROUP_USER_ADDED`, `GROUP_USER_REMOVED`,
    `GROUP_DELETED` and `USER_UPDATED` events there; their types exist, so no events fixture
    changes;
  - SSH key and machine-grant changes, which call the reconcile directly.

  An in-process subscriber collects the affected ids and the leader runs them. With the Redis bus,
  non-leaders drop them, and the periodic job is the backstop.

### API

All of it is behind `freeipa.enabled`.

**Admin (`FreeIPAAdmin`)**

| Endpoint | |
|---|---|
| `GET /admin/freeipa/settings`, `PUT /admin/freeipa/settings` | the `freeipa.*` settings; the password is write-only |
| `GET /admin/freeipa/status` | connection, `whoami`, API version, whether `allow_all` is enabled, the job's status, counts by state |
| `POST /admin/freeipa/sync` | run a full reconcile now (`run_once`) |
| `GET /admin/freeipa/users` | accounts with state and reason, filterable |
| `POST /admin/freeipa/users/{user_id}/link` | link an existing account |
| `PUT /admin/freeipa/users/{user_id}/uid` | override a uid |
| `PUT /admin/freeipa/groups/{group_id}`, `DELETE /admin/freeipa/groups/{group_id}`, `GET /admin/freeipa/groups` | group mapping |

**Machines (`MachineOwn` for your own, `MachineAdmin` for any)**

| Endpoint | |
|---|---|
| `POST /machines` | register; returns the machine, its FQDN, the one-time password and the `ipa-client-install` line |
| `GET /machines`, `GET /machines/{id}` | yours, or all with `MachineAdmin` |
| `POST /machines/{id}/otp` | a new enrollment password while not enrolled |
| `DELETE /machines/{id}` | removes the host and its rules from FreeIPA |
| `GET /machines/{id}/grants`, `POST /machines/{id}/grants`, `DELETE /machines/{id}/grants/{grant_id}` | grant to a user or group, with or without sudo |

**SSH keys (`SSHKeyManageSelf`, `SSHKeyAdmin`)**

| Endpoint | |
|---|---|
| `GET /user/ssh-keys`, `POST /user/ssh-keys`, `DELETE /user/ssh-keys/{id}` | your own keys |
| `GET /admin/users/{user_id}/ssh-keys`, `DELETE /admin/users/{user_id}/ssh-keys/{id}` | any user's keys |

Errors follow the house rules:
- `AccessDenied` is 401;
- validation errors are 400;
- a conflict is 409;
- FreeIPA unavailable is 502;
- disabled or not configured is 503.

## Testing

- **Unit, in the Unit Tests lane:**
  - the client against `httpx.MockTransport`: login, re-login on 401, error mapping, member-failure
    parsing, retries, the concurrency cap, and redaction;
  - the reconcile and the API against an in-memory fake FreeIPA, a MockTransport handler that
    implements the commands txwtf uses;
  - no network and no container.
- **Integration, against a real FreeIPA:**
  - `tests/test_freeipa_integration.py`, marked `integration` and `freeipa`;
  - it runs when `TXWTF_TEST_FREEIPA_SERVER` is set and skips otherwise;
  - `scripts/freeipa-test-server.sh` starts the official
    `quay.io/freeipa/freeipa-server:almalinux-9-4.13.4` image and prints the test variables;
  - CI's *Integration Tests (FreeIPA)* lane uses it. Like the other integration lanes, it runs on
    master pushes and on PRs labelled `run-integration`, or `freeipa` for this lane alone;
  - the image is AlmaLinux 9, which runs on any x86-64-v2 CPU; it ships the same FreeIPA as the
    AlmaLinux 10 image;
  - `docs/INTEGRATION_TESTING.md` gets the local recipe.
  - **The `almalinux-10` container image needs an x86-64-v3 CPU** (`Fatal glibc error: CPU does not
    support x86-64-v3` on an Ivy Bridge Xeon).
  - For EL10 FreeIPA *servers*, Rocky 10 and RHEL 10 need v3 hardware. AlmaLinux ships an
    x86_64_v2 build of 10: its GenericCloud x86_64_v2 image runs FreeIPA 4.13.4 on that Ivy Bridge
    (checked by the freeipa-vm deployment work).
  - The `almalinux/10` VM image on images.linuxcontainers.org does not boot there: its EFI grub is
    a v3 build.

## Operator runbook (completed in F3)

On a FreeIPA server, as an IPA admin. Every step was checked on 4.13.4; `tests/test_freeipa_integration.py` runs the same setup:

```
ipa user-add txwtf-sync --first=txwtf --last=sync
ipa role-add "txwtf sync" --desc="txwtf pushes users, groups, hosts, HBAC and sudo rules"
ipa role-add-privilege "txwtf sync" --privileges="User Administrators" \
  --privileges="Group Administrators" --privileges="Host Administrators" \
  --privileges="Host Group Administrators" --privileges="HBAC Administrator" \
  --privileges="Sudo Administrator"
ipa role-add-member "txwtf sync" --users=txwtf-sync

# A password the account sets itself: an admin-set one is expired at first use.
ipa passwd txwtf-sync                          # a temporary password
kinit txwtf-sync                               # prompts to replace it; keep the new one for txwtf

# The default policy expires passwords after 90 days and refuses a later expiry date.
ipa group-add txwtf-service-accounts --nonposix --desc="Service accounts"
ipa group-add-member txwtf-service-accounts --users=txwtf-sync
ipa pwpolicy-add txwtf-service-accounts --maxlife=0 --priority=10
ipa user-mod txwtf-sync --password-expiration=20991231000000Z

ipa hbacrule-disable allow_all                 # only once admins have their own rule
```

On txwtf, as an admin (`PUT /admin/freeipa/settings`):
- `server`, `ca_file`, `username`, `password`, `host_domain`;
- then `enabled=1`.

## What changes in the cloud plan

- **Part I, Phases 1–11:** replaced by this document. Dropped:
  - LDAP/Kerberos/SPNEGO login, the auth cache and offline grace;
  - registration into FreeIPA;
  - two-way group sync;
  - the custom LDAP schema;
  - python-freeipa, gssapi and python-ldap.
- **Phase 12:** the identity half becomes D5 and D7. txwtf manages only the objects for machines
  registered through it, not FreeIPA in general, and DNS is not part of this track.
- **Phase 18:** the enrollment service becomes machine registration (D7). cloud-init carries the
  one-time password that `POST /machines` returns.
- The plan's *Key Design Decisions* rows for Identity & Access point here.

## Open questions

- **Q1. SSH keys before FreeIPA.** Should `/user/ssh-keys` work while `freeipa.enabled` is off, so
  users can add keys ahead of the switch? Recommended: yes. The keys are inert until pushed.
- **Q2. Entra.** If Entra is coming, is it for accounts outside txwtf (FreeIPA binds them
  directly), or should txwtf users be able to sign in with Microsoft (an upstream IdP for txwtf)?
- **Q3. Who may own machines.** Recommended: `MachineOwn` goes to no group by default, and an admin
  grants it. The alternative is the default `user` group, with registrations capped per user.
- **Q4. Which instance pushes.** tx.wtf alone, with dev.tx.wtf on its own FreeIPA domain for
  testing? Recommended: yes, one FreeIPA domain per instance.
- **Q5. FreeIPA passwords for txwtf users.** Should txwtf let its users set a FreeIPA password, so
  they can sign in to direct-LDAP apps such as NetBox?
  - txwtf would set a random one with the service account, then change it at once, as the user,
    to the one they chose. The password is theirs, not expired, and never stored by txwtf.
  - Recommended: not until an app needs it. Apps that speak OIDC use path A for txwtf users;
    LDAP is for FreeIPA's own accounts.
