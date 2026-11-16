# TX.WTF

<p align="center">
  <em>"One must still have chaos in oneself to be able to give birth to a dancing star." — Nietzsche</em>
</p>

**TX.WTF** is a federated social platform for communities that want to own their
entire stack. It has two halves:

- A real-time social network: posts and feeds, group and direct messaging with
  opt-in end-to-end encryption, per-user email, files and global search.
- A financial engine: double-entry banking, a limit-order exchange,
  cryptocurrency wallets and peer-to-peer loans.

Any instance can federate with any other over a signed, trust-gated protocol.

TX.WTF is a FastAPI application that runs on PostgreSQL (or SQLite) and Valkey.
Releases are built and shipped as [cvcpkg](https://github.com/cy-pca/cvcpkg)
packages. The current version is 0.5.0.

## Features

| Area | Highlights |
|---|---|
| [Social](docs/SOCIAL_MEDIA_DESIGN.md) | Posts, replies, reactions, hashtags, mentions, attachments, invite codes, [monetization](docs/POSTS_AND_FEED.md) |
| [Messaging](docs/MESSAGING.md) | WebSocket pub/sub, group and direct messages, [E2EE DMs](docs/ENCRYPTED_MESSAGING.md), [encrypted media](docs/ENCRYPTED_MEDIA.md) |
| [Federation](docs/FEDERATION.md) | Signed server-to-server protocol, web of trust, federated search, [federated login](docs/FEDERATED_AUTH.md) |
| [Search](docs/roadmap/GLOBAL_SEARCH.md) | One access-aware `GET /search` across posts, users, groups, files and DMs |
| [Email](docs/EMAIL.md) | Mail-in-a-Box mailboxes and a webmail web app |
| [Banking](docs/BANKING.md), [markets](docs/MARKETS.md) | Double-entry, multi-currency accounts; a limit order book with escrow |
| [Wallets](docs/WALLET_INTEGRATION.md), [loans](docs/LOANS.md) | BTC, LTC and DOGE over RPC; collateralized peer-to-peer lending |
| Platform | [Registry](docs/REGISTRY.md), [bot memory](docs/BOT_MEMORY.md), [blob store](docs/BLOB_STORE.md), [background jobs](docs/JOBS.md), [OIDC provider](docs/OIDC.md) |

[docs/FEATURES.md](docs/FEATURES.md) has the full tour and the philosophy behind
the project.

## Quick start

You need Python 3.11 to 3.13 and Poetry 2.

```bash
git clone https://github.com/atx-crypto-club/txwtf.git
cd txwtf
poetry install --with dev --all-extras
poetry run txwtf backend --init-db --db-file dev.db --root-password 'Devpass1$'
```

Open http://localhost:8086/app and log in as `root`. The API docs are at
http://localhost:8086/docs.

This setup uses a SQLite file and needs no other services. Leave out `--init-db`
after the first run. [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) covers tests,
formatting and CI.

## cvcpkg

cvcpkg changes three things about working on txwtf:

- **Dependencies follow cvcpkg.** `poetry.lock` is pinned to the versions cvcpkg
  ships. A new or upgraded runtime dependency must exist in cvcpkg first, or the
  `cvcpkg-validate` check fails the PR.
- **Releases are tags.** Pushing a `v<version>` tag builds `txwtf-cp312` and
  `txwtf-client-cp311`, `-cp312` and `-cp313` from [`recipes/`](recipes). It
  then publishes them to the private `atxcf` organization on cvcpkg.org.
- **Deployment is moving to cvcpkg.** Production runs on Docker Compose today.
  Its replacement runs txwtf, PostgreSQL and Valkey from cvcpkg packages under
  systemd ([deploy/systemd](deploy/systemd/README.md)). The Docker deploy path
  is removed at the cutover, which leaves cvcpkg as the only way txwtf is built
  and deployed.

To install a release, you need linux-x86_64 and an `atxcf` reader token:

```bash
export CVCPKG_TOKEN=cvctok_...
cvcpkg install atxcf/txwtf-cp312==0.5.0 --org atxcf --prefix ./txwtf-0.5.0
./txwtf-0.5.0/bin/python3.12 -I -m txwtf version
```

[docs/CVCPKG.md](docs/CVCPKG.md) explains how to add a dependency, cut a release
and move the cvcpkg pin.

## Deployment

| Setup | Docs |
|---|---|
| systemd from cvcpkg packages (planned production) | [deploy/systemd/README.md](deploy/systemd/README.md) |
| Docker Compose (current production, until the cutover) | [docs/PRODUCTION_DEPLOYMENT.md](docs/PRODUCTION_DEPLOYMENT.md), [docs/DOCKER.md](docs/DOCKER.md) |
| Several app nodes behind a load balancer | [Clustering](docs/PRODUCTION_DEPLOYMENT.md#horizontal-scaling--high-availability-clustering) |

## Repository layout

| Path | Contents |
|---|---|
| `txwtf/` | The server: `core/` (domain logic and models), `api/` (the FastAPI app), `static/` (the web app) and the `txwtf` CLI |
| `clients/python/` | `txwtf-client`, the async API client, released alongside txwtf |
| `migrations/` | Alembic migrations |
| `recipes/` | cvcpkg recipes for `txwtf-cp312` and `txwtf-client-cp3*` |
| `deploy/systemd/` | systemd unit templates and deploy scripts, shipped in the package |
| `tests/`, `frontend/` | pytest suites; Jest and Playwright frontend tests |
| `scripts/` | Test, deploy and maintenance scripts, including `cvcpkg_pins.py` |
| `docs/` | Documentation, indexed in [docs/README.md](docs/README.md) |

## Documentation

[docs/README.md](docs/README.md) indexes all the documentation. Good places to
start are [Architecture](docs/ARCHITECTURE.md), the [CLI reference](docs/CLI.md),
the [API reference](docs/API_REFERENCE.md) and the
[Python client](clients/python/README.md).

## License

MIT. See [LICENSE](LICENSE).

---

<p align="center">
  <strong>Build the system that works for you. Control your own destiny. Forge the new empire.</strong>
</p>
