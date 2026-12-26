import asyncio
import logging
import subprocess
import sys

import click

import txwtf.core

logger = logging.getLogger(__name__)


def _redact_db_url(db_url):
    """Render a database URL without its password.

    The URL is echoed back in error messages, and for a networked database it
    carries credentials.
    """
    try:
        from sqlalchemy.engine import make_url

        return make_url(db_url).render_as_string(hide_password=True)
    except Exception:  # pragma: no cover - only reached on an unparseable URL
        return db_url


def run_db_command(async_body, db_url):
    """Run an async CLI body, translating an uninitialised database.

    Pointing a command at the wrong file -- or at a deployment whose
    migrations have not been run -- otherwise surfaces as a multi-screen
    SQLAlchemy traceback that buries the single fact the operator needs.
    """
    from txwtf.core.db import is_missing_schema

    try:
        asyncio.run(async_body())
    except Exception as exc:
        if not is_missing_schema(exc):
            raise
        raise click.ClickException(
            f"No txwtf schema in the database at {_redact_db_url(db_url)}.\n"
            "Create one with 'txwtf init-db', or point --db-url/--db-file at "
            "the right database. On an existing deployment run the migrations "
            "instead: 'alembic upgrade head'."
        ) from None


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.option(
    "--log-file", envvar="LOG_FILE", default="-", help="Log file. Use '-' for stdout."
)
@click.option(
    "--log-level", envvar="LOG_LEVEL", default="INFO", help="Log output level."
)
@click.option(
    "--profiling/--no-profiling",
    default=False,
    help="Print performance profiling info on exit.",
)
@click.pass_context
def root(context, log_file, log_level, profiling):
    """
    tx.wtf crypto financial operating system entry points
    """

    class Obj:
        pass

    context.obj = obj = Obj()
    obj.log = log_file
    obj.log_level = log_level

    obj.profiling = profiling

    level = getattr(logging, obj.log_level.upper())
    txwtf.core.setup_logging(obj.log, level)


@root.command()
@click.pass_obj
def flake8(obj):
    """
    Run flake8.
    """
    import importlib.util

    # flake8 is a development tool (dev dependency group), not a runtime one.
    if importlib.util.find_spec("flake8") is None:
        raise click.ClickException(
            "flake8 is not installed; it is a development dependency. "
            "Install it with: poetry install --with dev (or pip install flake8)."
        )
    try:
        subprocess.check_call([sys.executable, "-m", "flake8"])
        print("flake8 OK")
    except subprocess.CalledProcessError as e:
        if e.returncode == 1:
            print("\nThere were flake8 errors!")


@root.command()
@click.pass_obj
def version(obj):
    """
    Print version.
    """
    import txwtf

    print(txwtf.__version__)


@root.command()
@click.pass_obj
def gen_secret(obj):
    """
    Convenience for generating a random SECRET_KEY.
    """
    from txwtf.core import gen_secret

    print(gen_secret())


@root.command("init-db")
@click.option(
    "--db-url",
    type=click.STRING,
    envvar="TXWTF_DB_URL",
    help="Database URL (e.g., sqlite+aiosqlite:///mydb.db or postgresql+asyncpg://user:pass@host/db)",
)
@click.option(
    "--db-file",
    type=click.Path(),
    default="txwtf.db",
    help="SQLite database file path (used if --db-url not specified)",
)
@click.option(
    "--root-username",
    type=click.STRING,
    default="root",
    help="Username for the root admin user",
)
@click.option(
    "--root-password",
    type=click.STRING,
    envvar="TXWTF_ROOT_PASSWORD",
    default=None,
    help=(
        "Password for the root admin user. Required (via this flag or the "
        "TXWTF_ROOT_PASSWORD env var) unless --skip-root-user is set. There is "
        "no default password."
    ),
)
@click.option(
    "--root-email",
    type=click.STRING,
    default="root@example.com",
    help="Email for the root admin user",
)
@click.option(
    "--root-name",
    type=click.STRING,
    default="Root Administrator",
    help="Display name for the root admin user",
)
@click.option(
    "--skip-root-user",
    is_flag=True,
    default=False,
    help="Skip creating the root admin user",
)
@click.option(
    "--force",
    "-f",
    is_flag=True,
    default=False,
    help="Force re-initialization (drop and recreate tables)",
)
@click.pass_obj
def init_db(
    obj,
    db_url,
    db_file,
    root_username,
    root_password,
    root_email,
    root_name,
    skip_root_user,
    force,
):
    """
    Initialize the database with default configuration.

    Creates the database schema, system user, default groups (user and admin),
    and optionally a root admin user. This command should be run before starting
    the backend for the first time.

    \b
    DATABASE OPTIONS:
    - Use --db-url for any supported database (PostgreSQL, SQLite, etc.)
    - Use --db-file for a simple SQLite file (default: txwtf.db)

    \b
    ROOT USER:
    - By default, creates a root admin user with full permissions
    - Set password via --root-password or TXWTF_ROOT_PASSWORD env var
    - Use --skip-root-user to skip root user creation

    \b
    EXAMPLES:
    txwtf init-db --root-password MySecurePass123$
    txwtf init-db --db-url postgresql+asyncpg://user:pass@localhost/txwtf --root-password Pass123$
    txwtf init-db --db-file /var/lib/txwtf/data.db --root-password Pass123$
    txwtf init-db --skip-root-user  # Just create schema and groups
    """
    import os
    from txwtf.core.db import get_engine, reset_db
    from txwtf.core import initialize_system

    # Never create the root admin with a hardcoded/default password. Require it
    # to be supplied explicitly (via --root-password or the TXWTF_ROOT_PASSWORD
    # env var) whenever a root user will actually be created.
    if not skip_root_user and not root_password:
        raise click.ClickException(
            "--root-password (or the TXWTF_ROOT_PASSWORD env var) is required "
            "to create the root admin user. Provide one explicitly, or pass "
            "--skip-root-user to initialize without a root account."
        )

    # Determine database URL
    if db_url is None:
        db_path = os.path.abspath(db_file)
        db_url = f"sqlite+aiosqlite:///{db_path}"
        logger.info(f"Using SQLite database: {db_path}")
    else:
        logger.info(f"Using database URL: {db_url[:50]}...")

    async def do_init():
        engine = get_engine(db_url)

        try:
            if force:
                logger.info("Force flag set - dropping all tables...")
                await reset_db(engine)

            results = await initialize_system(
                engine,
                root_username=root_username,
                root_password=root_password,
                root_email=root_email,
                root_name=root_name,
                skip_root_user=skip_root_user,
            )

            # Print results
            click.echo("\n=== Database Initialization Results ===")
            click.echo(f"  Tables created: {'✓' if results['tables_created'] else '✗'}")
            click.echo(
                f"  System user: {'✓' if results['system_user_created'] else '✗'}"
            )
            click.echo(
                f"  Default group: {'✓' if results['default_group_created'] else '✗'}"
            )
            click.echo(
                f"  Admin group: {'✓' if results['admin_group_created'] else '✗'}"
            )

            # Default global avatar
            if results.get("default_avatar_created"):
                click.echo(
                    f"  Default avatar: ✓ (file_id={results.get('default_avatar_file_id')})"
                )
            elif results.get("default_avatar_file_id"):
                click.echo(
                    f"  Default avatar: already exists (file_id={results.get('default_avatar_file_id')})"
                )
            else:
                click.echo(f"  Default avatar: skipped or failed")

            if not skip_root_user:
                if results["root_user_created"]:
                    click.echo(
                        f"  Root user '{root_username}': ✓ (id={results['root_user_id']})"
                    )
                else:
                    click.echo(
                        f"  Root user '{root_username}': already exists or skipped"
                    )
            else:
                click.echo("  Root user: skipped")

            if results["errors"]:
                click.echo("\nErrors:")
                for error in results["errors"]:
                    click.echo(f"  - {error}")
                sys.exit(1)
            else:
                click.echo("\nDatabase initialized successfully!")
                click.echo(f"\nYou can now start the backend with:")
                click.echo(f'  txwtf backend --db-url "{db_url}"')

        finally:
            await engine.dispose()

    with txwtf.core.cli_context(obj):
        asyncio.run(do_init())


@root.command("register-oidc-client")
@click.option(
    "--db-url",
    type=click.STRING,
    envvar="TXWTF_DB_URL",
    help="Database URL (e.g., sqlite+aiosqlite:///mydb.db or postgresql+asyncpg://user:pass@host/db)",
)
@click.option(
    "--db-file",
    type=click.Path(),
    default="txwtf.db",
    help="SQLite database file path (used if --db-url not specified)",
)
@click.option(
    "--name",
    "client_name",
    type=click.STRING,
    required=True,
    help="Human-readable relying-party name shown on the consent screen",
)
@click.option(
    "--redirect-uri",
    "redirect_uris",
    type=click.STRING,
    multiple=True,
    required=True,
    help="Exact redirect URI to allow (repeat for multiple; no wildcards)",
)
@click.option(
    "--scopes",
    type=click.STRING,
    default="openid profile email groups",
    show_default=True,
    help="Space-delimited scopes the client may request; add offline_access to allow refresh tokens",
)
@click.option(
    "--public",
    is_flag=True,
    default=False,
    help="Register a public (PKCE-only) client - no client secret is issued",
)
@click.option(
    "--first-party",
    "first_party",
    is_flag=True,
    default=False,
    help=(
        "Mark the client first-party (one of tx.wtf's own apps). Required "
        "before --scopes may include txwtf.api, which lets its access tokens "
        "be exchanged for a full API session at POST /user/login/oidc"
    ),
)
@click.option(
    "--device-grant",
    "device_grant",
    is_flag=True,
    default=False,
    help=(
        "Allow the Device Authorization Grant (RFC 8628) for clients with no "
        "browser, such as a terminal app over SSH"
    ),
)
@click.option(
    "--logo-uri",
    "logo_uri",
    type=click.STRING,
    default=None,
    help=(
        "https URL of the relying party's logo, shown on the sign-in and "
        "consent pages next to 'to continue to <name>'"
    ),
)
@click.option(
    "--background-uri",
    "background_uri",
    type=click.STRING,
    default=None,
    help="https URL of a background IMAGE for this client's sign-in pages",
)
@click.option(
    "--background-video-uri",
    "background_video_uri",
    type=click.STRING,
    default=None,
    help="https URL of a looping background VIDEO for this client's sign-in pages",
)
@click.option(
    "--bg-color",
    "bg_color",
    type=click.STRING,
    default=None,
    help="page background colour (hex #rrggbb or rgb()/rgba())",
)
@click.option(
    "--accent-color",
    "accent_color",
    type=click.STRING,
    default=None,
    help="accent colour for buttons/inputs (hex #rrggbb or rgb()/rgba())",
)
@click.pass_obj
def register_oidc_client(
    obj,
    db_url,
    db_file,
    client_name,
    redirect_uris,
    scopes,
    public,
    first_party,
    device_grant,
    logo_uri,
    background_uri,
    background_video_uri,
    bg_color,
    accent_color,
):
    """
    Register an OIDC relying party (client) with this deployment's IdP.

    Prints the new client_id, and for confidential clients the client_secret.
    The secret is shown ONCE - only a hash is stored, so record it now.

    \b
    EXAMPLES:
    txwtf register-oidc-client --name "pkg.tx.wtf" --redirect-uri https://pkg.tx.wtf/oauth/callback
    txwtf register-oidc-client --name "Mobile app" --redirect-uri app.txwtf:/callback --public
    txwtf register-oidc-client --name "Dashboard" --redirect-uri https://dash.tx.wtf/cb \\
        --scopes "openid profile email groups offline_access"
    txwtf register-oidc-client --name nicotina --public --first-party --device-grant \\
        --redirect-uri http://127.0.0.1/callback \\
        --redirect-uri https://tx.wtf/apps/nicotina/ \\
        --scopes "openid profile offline_access txwtf.api"
    """
    import os
    from txwtf.core import oidc_flow
    from txwtf.core.db import get_engine, get_session, SYSTEM_USER_ID

    if db_url is None:
        db_path = os.path.abspath(db_file)
        db_url = f"sqlite+aiosqlite:///{db_path}"
        logger.info(f"Using SQLite database: {db_path}")

    async def do_register():
        engine = get_engine(db_url)
        try:
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                try:
                    client_id, client_secret = await oidc_flow.register_oidc_client(
                        session,
                        client_name,
                        list(redirect_uris),
                        scopes=scopes,
                        is_confidential=not public,
                        is_first_party=first_party,
                        allow_device_grant=device_grant,
                        logo_uri=logo_uri,
                        background_uri=background_uri,
                        background_video_uri=background_video_uri,
                        bg_color=bg_color,
                        accent_color=accent_color,
                    )
                except ValueError as exc:
                    raise click.UsageError(str(exc))
            click.echo(f"client_id:     {client_id}")
            if client_secret is not None:
                click.echo(f"client_secret: {client_secret}")
                click.echo(
                    "\nStore the client_secret now - it is shown once and only a hash is kept."
                )
            else:
                click.echo("client_secret: (none - public client, PKCE required)")
            if first_party:
                click.echo("first_party:   yes (may hold txwtf.api)")
            if device_grant:
                click.echo("device_grant:  enabled")
        finally:
            await engine.dispose()

    with txwtf.core.cli_context(obj):
        run_db_command(do_register, db_url)


@root.command("update-oidc-client")
@click.option(
    "--db-url",
    type=click.STRING,
    envvar="TXWTF_DB_URL",
    help="Database URL (e.g., sqlite+aiosqlite:///mydb.db or postgresql+asyncpg://...)",
)
@click.option(
    "--db-file",
    type=click.Path(),
    default="txwtf.db",
    help="SQLite database file path (used if --db-url not specified)",
)
@click.option("--client-id", "client_id", required=True, help="The client_id to edit")
@click.option("--name", "client_name", default=None, help="New human-readable name")
@click.option("--logo-uri", "logo_uri", default=None, help="Logo image URL ('' clears)")
@click.option(
    "--background-uri",
    "background_uri",
    default=None,
    help="Background IMAGE URL ('' clears)",
)
@click.option(
    "--background-video-uri",
    "background_video_uri",
    default=None,
    help="Background VIDEO URL ('' clears)",
)
@click.option("--bg-color", "bg_color", default=None, help="Page bg colour ('' clears)")
@click.option(
    "--accent-color", "accent_color", default=None, help="Accent colour ('' clears)"
)
@click.option(
    "--first-party/--no-first-party",
    "first_party",
    default=None,
    help=(
        "Grant or withdraw first-party status (needed for txwtf.api). "
        "Withdrawing it signs out every API session the client minted"
    ),
)
@click.option(
    "--device-grant/--no-device-grant",
    "device_grant",
    default=None,
    help="Allow or stop the Device Authorization Grant (RFC 8628)",
)
@click.option(
    "--scopes",
    "scopes",
    default=None,
    help="Replace the space-delimited scopes the client may request",
)
@click.option(
    "--post-logout-redirect-uri",
    "post_logout_redirect_uris",
    multiple=True,
    help=(
        "Exact URI the client may be returned to after RP-initiated logout "
        "(repeat for several; pass once as '' to clear; omit to leave alone). "
        "Register the URL the site's logout actually sends so tx.wtf redirects "
        "straight back instead of showing its 'Signed out' page."
    ),
)
@click.pass_obj
def update_oidc_client(
    obj,
    db_url,
    db_file,
    client_id,
    client_name,
    logo_uri,
    background_uri,
    background_video_uri,
    bg_color,
    accent_color,
    first_party,
    device_grant,
    scopes,
    post_logout_redirect_uris,
):
    """
    Edit an existing OIDC client's metadata and per-client sign-in branding.

    Only the flags you pass are changed; omit a flag to leave it alone. Pass a
    flag as an EMPTY STRING ("") to CLEAR that field. This is the reproducible
    way to brand each relying-party site: point every site at tx.wtf as its own
    client, then run this once per site with that site's logo/background/colours.

    \b
    EXAMPLES:
    txwtf update-oidc-client --client-id ABC --logo-uri https://site.example/logo.png
    txwtf update-oidc-client --client-id ABC \\
        --background-video-uri https://site.example/bg.mp4 \\
        --bg-color '#0a0a24' --accent-color '#ff00ff'
    txwtf update-oidc-client --client-id ABC --background-uri ''   # clear the image
    txwtf update-oidc-client --client-id ABC --first-party --device-grant \\
        --scopes "openid profile offline_access txwtf.api"
    """
    import os
    from txwtf.core import oidc_flow
    from txwtf.core.db import get_engine, get_session, SYSTEM_USER_ID

    if db_url is None:
        db_path = os.path.abspath(db_file)
        db_url = f"sqlite+aiosqlite:///{db_path}"
        logger.info(f"Using SQLite database: {db_path}")

    # multiple-option semantics: omitted -> () -> leave alone (None); a single
    # '' -> clear ([]); one or more URIs -> set that list.
    if post_logout_redirect_uris == ():
        plu = None
    else:
        plu = [u for u in post_logout_redirect_uris if u.strip()]

    async def do_update():
        engine = get_engine(db_url)
        try:
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                try:
                    client = await oidc_flow.update_oidc_client(
                        session,
                        client_id,
                        client_name=client_name,
                        logo_uri=logo_uri,
                        background_uri=background_uri,
                        background_video_uri=background_video_uri,
                        bg_color=bg_color,
                        accent_color=accent_color,
                        post_logout_redirect_uris=plu,
                        scopes=scopes,
                        is_first_party=first_party,
                        allow_device_grant=device_grant,
                    )
                except ValueError as exc:
                    raise click.UsageError(str(exc))
            if client is None:
                click.echo(f"No client with client_id {client_id!r}", err=True)
                raise SystemExit(1)
            click.echo(f"updated client {client_id}")
            click.echo(f"  name:           {client.client_name}")
            click.echo(f"  logo_uri:       {client.logo_uri or '(none)'}")
            click.echo(f"  background_uri:  {client.background_uri or '(none)'}")
            click.echo(
                f"  background_video_uri: {client.background_video_uri or '(none)'}"
            )
            click.echo(f"  bg_color:       {client.bg_color or '(none)'}")
            click.echo(f"  accent_color:   {client.accent_color or '(none)'}")
            click.echo(
                "  post_logout_redirect_uris: "
                f"{client.post_logout_redirect_uris or '(none)'}"
            )
            click.echo(f"  scopes:         {client.allowed_scopes}")
            click.echo(f"  first_party:    {'yes' if client.is_first_party else 'no'}")
            click.echo(
                f"  device_grant:   {'yes' if client.allow_device_grant else 'no'}"
            )
        finally:
            await engine.dispose()

    with txwtf.core.cli_context(obj):
        run_db_command(do_update, db_url)


# ── Group management ────────────────────────────────────────────
#
# Groups are the authorization signal every OIDC relying party consumes: the
# `groups` scope emits the member's group NAMES, and each RP maps those onto
# its own roles (cvcpkg-admin -> cvcpkg's admin role, wp-admin -> WordPress
# administrator, and so on).  Until now they could only be managed over the
# HTTP API with a JWT, while the client that consumes them is registered with
# a CLI that needs none -- so standing up a new relying party meant switching
# credentials halfway through.  These commands close that gap: like
# `register-oidc-client`, they run against the database directly and act as the
# reserved system principal, so they work on a deployment where nobody has a
# usable login yet.


def _group_db_opts(f):
    """The --db-url/--db-file pair every database command shares."""
    opts = [
        click.option(
            "--db-url",
            type=click.STRING,
            envvar="TXWTF_DB_URL",
            help="Database URL (e.g., sqlite+aiosqlite:///mydb.db or postgresql+asyncpg://user:pass@host/db)",
        ),
        click.option(
            "--db-file",
            type=click.Path(),
            default="txwtf.db",
            help="SQLite database file path (used if --db-url not specified)",
        ),
    ]
    for opt in reversed(opts):
        f = opt(f)
    return f


def _resolve_db_url(db_url, db_file):
    import os

    if db_url is None:
        db_path = os.path.abspath(db_file)
        db_url = f"sqlite+aiosqlite:///{db_path}"
        logger.info(f"Using SQLite database: {db_path}")
    return db_url


async def _lookup_user(session, username):
    """Resolve a username to a User, raising a clean CLI error if absent.

    ``get_user`` raises ``UserError`` rather than returning None for an unknown
    username, which reaches the operator as a multi-frame traceback ending in
    an enum repr.  A missing user is an ordinary typo, not a crash.
    """
    import txwtf.core
    from txwtf.core.errors import UserError

    try:
        user = await txwtf.core.get_user(session, username=username)
    except UserError:
        user = None
    if user is None:
        raise click.ClickException(f"no such user: {username!r}")
    return user


async def _lookup_group(session, name):
    """Resolve a group name to a Group, raising a clean CLI error if absent."""
    import txwtf.core

    if not await txwtf.core._has_group(session, group_name=name):
        raise click.ClickException(
            f"no such group: {name!r} (list them with 'txwtf group list')"
        )
    return await txwtf.core.get_group(session, group_name=name)


@root.group("group")
def group_cli():
    """Manage groups and their membership.

    Group names are the authorization signal relying parties consume through
    the OIDC ``groups`` claim, so creating one here is what makes a role
    grantable in cvcpkg.org, a WordPress site, or any other RP.
    """


@group_cli.command("list")
@_group_db_opts
@click.pass_obj
def group_list(obj, db_url, db_file):
    """List every group, with its member count.

    \b
    EXAMPLES:
    txwtf group list
    """
    import txwtf.core
    from txwtf.core.db import get_engine, get_session, SYSTEM_USER_ID

    db_url = _resolve_db_url(db_url, db_file)

    async def body():
        engine = get_engine(db_url)
        try:
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                groups = await txwtf.core.get_groups(session)
                if not groups:
                    click.echo("no groups")
                    return
                for g in sorted(groups, key=lambda x: x.name):
                    members = await txwtf.core.get_groups_users(session, g.id)
                    desc = f"  {g.desc}" if g.desc else ""
                    click.echo(
                        f"{g.id:>4}  {g.name:<24} {len(members):>4} member(s){desc}"
                    )
        finally:
            await engine.dispose()

    with txwtf.core.cli_context(obj):
        run_db_command(body, db_url)


@group_cli.command("create")
@click.argument("name")
@click.option(
    "--desc", type=click.STRING, default=None, help="Human-readable description"
)
@_group_db_opts
@click.pass_obj
def group_create(obj, name, desc, db_url, db_file):
    """Create a group.

    Re-creating an existing group is refused rather than silently reused, so a
    typo cannot quietly attach members to the wrong name.

    \b
    EXAMPLES:
    txwtf group create cvcpkg-admin --desc 'cvcpkg.org administrators'
    """
    import txwtf.core
    from txwtf.core.db import get_engine, get_session, SYSTEM_USER_ID

    db_url = _resolve_db_url(db_url, db_file)

    async def body():
        engine = get_engine(db_url)
        try:
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                if await txwtf.core._has_group(session, group_name=name):
                    existing = await txwtf.core.get_group(session, group_name=name)
                    raise click.ClickException(
                        f"group {name!r} already exists (id={existing.id})"
                    )
                g = await txwtf.core.create_group(session, name, desc)
                click.echo(f"created group {g.name!r} (id={g.id})")
        finally:
            await engine.dispose()

    with txwtf.core.cli_context(obj):
        run_db_command(body, db_url)


@group_cli.command("delete")
@click.argument("name")
@click.option(
    "--yes",
    is_flag=True,
    default=False,
    help="Skip the confirmation prompt (for scripts)",
)
@_group_db_opts
@click.pass_obj
def group_delete(obj, name, yes, db_url, db_file):
    """Delete a group.

    Every relying party that maps this group name to a role silently stops
    granting that role, so the member count is shown and confirmation is
    required unless --yes is passed.

    \b
    EXAMPLES:
    txwtf group delete stale-group
    txwtf group delete stale-group --yes
    """
    import txwtf.core
    from txwtf.core.db import get_engine, get_session, SYSTEM_USER_ID

    db_url = _resolve_db_url(db_url, db_file)

    async def body():
        engine = get_engine(db_url)
        try:
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                g = await _lookup_group(session, name)
                members = await txwtf.core.get_groups_users(session, g.id)
                if not yes:
                    click.confirm(
                        f"Delete group {name!r} (id={g.id}, {len(members)} member(s))? "
                        "Relying parties mapping this name will stop granting its role",
                        abort=True,
                    )
                await txwtf.core.remove_group(session, name)
                click.echo(f"deleted group {name!r}")
        finally:
            await engine.dispose()

    with txwtf.core.cli_context(obj):
        run_db_command(body, db_url)


@group_cli.command("members")
@click.argument("name")
@_group_db_opts
@click.pass_obj
def group_members(obj, name, db_url, db_file):
    """List the members of a group.

    \b
    EXAMPLES:
    txwtf group members cvcpkg-admin
    """
    import txwtf.core
    from txwtf.core.db import get_engine, get_session, SYSTEM_USER_ID

    db_url = _resolve_db_url(db_url, db_file)

    async def body():
        engine = get_engine(db_url)
        try:
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                g = await _lookup_group(session, name)
                user_ids = await txwtf.core.get_groups_users(session, g.id)
                if not user_ids:
                    click.echo(f"group {name!r} (id={g.id}) has no members")
                    return
                click.echo(f"group {name!r} (id={g.id}):")
                for uid in sorted(user_ids):
                    user = await txwtf.core.get_user(session, user_id=uid)
                    uname = getattr(user, "username", f"<id {uid}>")
                    click.echo(f"  {uid:>4}  {uname}")
        finally:
            await engine.dispose()

    with txwtf.core.cli_context(obj):
        run_db_command(body, db_url)


@group_cli.command("add-user")
@click.argument("name")
@click.argument("username")
@click.option(
    "--group-admin",
    is_flag=True,
    default=False,
    help="Also make the user an administrator of this group",
)
@_group_db_opts
@click.pass_obj
def group_add_user(obj, name, username, group_admin, db_url, db_file):
    """Add USERNAME to group NAME.

    Idempotent: adding a user who is already a member reports that and
    changes nothing, so this is safe to run from a provisioning script.

    \b
    EXAMPLES:
    txwtf group add-user cvcpkg-admin tfx
    txwtf group add-user cvcpkg-admin root --group-admin
    """
    import txwtf.core
    from txwtf.core.db import get_engine, get_session, SYSTEM_USER_ID

    db_url = _resolve_db_url(db_url, db_file)

    async def body():
        engine = get_engine(db_url)
        try:
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                g = await _lookup_group(session, name)
                user = await _lookup_user(session, username)
                if await txwtf.core.is_user_in_group(session, g.id, user.id):
                    click.echo(f"{username!r} is already a member of {name!r}")
                    if group_admin:
                        await txwtf.core.set_user_group_admin(
                            session, g.id, user.id, True
                        )
                        click.echo(f"  promoted {username!r} to group admin")
                    return
                await txwtf.core.add_user_to_group(
                    session, g.id, user.id, is_group_admin=group_admin
                )
                suffix = " as group admin" if group_admin else ""
                click.echo(f"added {username!r} (id={user.id}) to {name!r}{suffix}")
        finally:
            await engine.dispose()

    with txwtf.core.cli_context(obj):
        run_db_command(body, db_url)


@group_cli.command("remove-user")
@click.argument("name")
@click.argument("username")
@_group_db_opts
@click.pass_obj
def group_remove_user(obj, name, username, db_url, db_file):
    """Remove USERNAME from group NAME.

    Idempotent, and the inverse of add-user: this is how a relying-party role
    is revoked, since the role is granted by group membership alone.

    \b
    EXAMPLES:
    txwtf group remove-user cvcpkg-admin tfx
    """
    import txwtf.core
    from txwtf.core.db import get_engine, get_session, SYSTEM_USER_ID

    db_url = _resolve_db_url(db_url, db_file)

    async def body():
        engine = get_engine(db_url)
        try:
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                g = await _lookup_group(session, name)
                user = await _lookup_user(session, username)
                if not await txwtf.core.is_user_in_group(session, g.id, user.id):
                    click.echo(f"{username!r} is not a member of {name!r}")
                    return
                await txwtf.core.remove_user_from_group(session, g.id, user.id)
                click.echo(f"removed {username!r} (id={user.id}) from {name!r}")
        finally:
            await engine.dispose()

    with txwtf.core.cli_context(obj):
        run_db_command(body, db_url)


@group_cli.command("user-groups")
@click.argument("username")
@_group_db_opts
@click.pass_obj
def group_user_groups(obj, username, db_url, db_file):
    """Show the groups USERNAME belongs to.

    This is what the OIDC ``groups`` claim will carry for that user, so it is
    the fastest way to answer "why does this person not have the role I
    expected on some relying party".

    \b
    EXAMPLES:
    txwtf group user-groups tfx
    """
    import txwtf.core
    from txwtf.core.db import get_engine, get_session, SYSTEM_USER_ID

    db_url = _resolve_db_url(db_url, db_file)

    async def body():
        engine = get_engine(db_url)
        try:
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                user = await _lookup_user(session, username)
                groups = await txwtf.core.get_users_groups(session, user.id)
                if not groups:
                    click.echo(f"{username!r} (id={user.id}) belongs to no groups")
                    return
                click.echo(f"{username!r} (id={user.id}):")
                for g in sorted(groups, key=lambda x: x.name):
                    click.echo(f"  {g.id:>4}  {g.name}")
        finally:
            await engine.dispose()

    with txwtf.core.cli_context(obj):
        run_db_command(body, db_url)


@root.command("rotate-oidc-key")
@click.option(
    "--db-url",
    type=click.STRING,
    envvar="TXWTF_DB_URL",
    help="Database URL (e.g., sqlite+aiosqlite:///mydb.db or postgresql+asyncpg://user:pass@host/db)",
)
@click.option(
    "--db-file",
    type=click.Path(),
    default="txwtf.db",
    help="SQLite database file path (used if --db-url not specified)",
)
@click.option(
    "--grace-hours",
    type=click.INT,
    default=24,
    show_default=True,
    help="How long the outgoing key keeps being published in the JWKS",
)
@click.option(
    "--prune",
    is_flag=True,
    default=False,
    help="Also delete retired keys whose grace window has already elapsed",
)
@click.pass_obj
def rotate_oidc_key(obj, db_url, db_file, grace_hours, prune):
    """
    Rotate the OIDC ID-token signing key.

    Mints a new key and starts signing with it immediately. The outgoing key is
    NOT deleted: it stays published in the JWKS for the grace window so ID
    tokens it already signed still verify, and so relying parties holding a
    cached copy of the JWKS can still find it.

    \b
    Pick a grace window longer than your ID token lifetime plus the discovery
    cache time. The default (24h) is comfortably above both.

    \b
    EXAMPLES:
    txwtf rotate-oidc-key
    txwtf rotate-oidc-key --grace-hours 72
    txwtf rotate-oidc-key --prune          # tidy up keys past their window
    """
    import os
    from txwtf.core import oidc
    from txwtf.core.db import get_engine, get_session, SYSTEM_USER_ID

    if db_url is None:
        db_path = os.path.abspath(db_file)
        db_url = f"sqlite+aiosqlite:///{db_path}"
        logger.info(f"Using SQLite database: {db_path}")

    async def do_rotate():
        engine = get_engine(db_url)
        try:
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                previous = await oidc.get_active_signing_key(session)
                replacement = await oidc.rotate_signing_key(
                    session, grace_seconds=grace_hours * 3600
                )
                click.echo(f"retired kid: {previous.kid}")
                click.echo(f"active  kid: {replacement.kid}")
                click.echo(
                    f"\nThe retired key stays in the JWKS for {grace_hours}h so "
                    "tokens it signed keep verifying."
                )
                if prune:
                    removed = await oidc.prune_expired_signing_keys(
                        session, oidc.PURPOSE_OIDC
                    )
                    click.echo(f"pruned {removed} expired key(s)")

                published = await oidc.get_publishable_keys(session)
                click.echo(f"published in JWKS: {len(published)} key(s)")
        finally:
            await engine.dispose()

    with txwtf.core.cli_context(obj):
        run_db_command(do_rotate, db_url)


@root.command("rotate-call-key")
@click.option(
    "--db-url",
    type=click.STRING,
    envvar="TXWTF_DB_URL",
    help="Database URL (e.g., sqlite+aiosqlite:///mydb.db or postgresql+asyncpg://user:pass@host/db)",
)
@click.option(
    "--db-file",
    type=click.Path(),
    default="txwtf.db",
    help="SQLite database file path (used if --db-url not specified)",
)
@click.option(
    "--grace-hours",
    type=click.INT,
    default=24,
    show_default=True,
    help="How long the outgoing key stays published after it stops signing",
)
@click.option(
    "--prune",
    is_flag=True,
    default=False,
    help="Also delete retired calls keys whose grace window has elapsed",
)
@click.pass_obj
def rotate_call_key(obj, db_url, db_file, grace_hours, prune):
    """
    Rotate the call-token signing key (Ed25519).

    Makes a new key that is published at once (GET /calls/keys, txwtf
    call-keys) but signs call tokens only from an hour later (its not_before),
    so each relay's key file has it before any token it signed arrives. The
    current key signs until then, and stays published for the grace window
    after that.

    \b
    EXAMPLES:
    txwtf rotate-call-key
    txwtf rotate-call-key --grace-hours 48 --prune
    """
    import os
    from txwtf.core import call_tokens, oidc
    from txwtf.core.db import get_engine, get_session, SYSTEM_USER_ID

    if db_url is None:
        db_path = os.path.abspath(db_file)
        db_url = f"sqlite+aiosqlite:///{db_path}"
        logger.info(f"Using SQLite database: {db_path}")

    async def do_rotate():
        engine = get_engine(db_url)
        try:
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                replacement = await oidc.rotate_signing_key(
                    session,
                    grace_seconds=grace_hours * 3600,
                    purpose=oidc.PURPOSE_CALLS,
                    lead_seconds=call_tokens.ROTATION_LEAD_SECONDS,
                )
                click.echo(f"new kid:     {replacement.kid}")
                click.echo(f"signs from:  {replacement.not_before}")
                if prune:
                    removed = await oidc.prune_expired_signing_keys(
                        session, oidc.PURPOSE_CALLS
                    )
                    click.echo(f"pruned {removed} expired key(s)")
                published = await oidc.get_publishable_keys(session, oidc.PURPOSE_CALLS)
                click.echo(f"published in /calls/keys: {len(published)} key(s)")
        finally:
            await engine.dispose()

    with txwtf.core.cli_context(obj):
        run_db_command(do_rotate, db_url)


@root.command("call-keys")
@click.option(
    "--db-url",
    type=click.STRING,
    envvar="TXWTF_DB_URL",
    help="Database URL (e.g., sqlite+aiosqlite:///mydb.db or postgresql+asyncpg://user:pass@host/db)",
)
@click.option(
    "--db-file",
    type=click.Path(),
    default="txwtf.db",
    help="SQLite database file path (used if --db-url not specified)",
)
@click.option(
    "--output",
    "-o",
    type=click.Path(dir_okay=False),
    default=None,
    help="Write the key set to this file (replaced in one step) instead of stdout",
)
@click.pass_obj
def call_keys(obj, db_url, db_file, output):
    """
    Print the call-signing public keys as a JWK Set.

    The same set as GET /calls/keys: what an arisrv relay's --call-keys file
    holds. A timer beside the relay runs this every 10 minutes.

    \b
    EXAMPLES:
    txwtf call-keys
    txwtf call-keys --output /var/lib/arisrv/call-keys.json
    """
    import json
    import os
    from txwtf.core import call_tokens
    from txwtf.core.db import get_engine, get_session, SYSTEM_USER_ID

    if db_url is None:
        # No log line here: stdout is the key set.
        db_url = f"sqlite+aiosqlite:///{os.path.abspath(db_file)}"

    async def do_keys():
        engine = get_engine(db_url)
        try:
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                jwks = await call_tokens.call_keys_jwks(session)
        finally:
            await engine.dispose()
        if output:
            call_tokens.write_jwks_file(jwks, output)
            click.echo(f"wrote {len(jwks['keys'])} key(s) to {output}", err=True)
        else:
            click.echo(json.dumps(jwks, indent=2, sort_keys=True))

    with txwtf.core.cli_context(obj):
        run_db_command(do_keys, db_url)


# ── FreeIPA ─────────────────────────────────────────────────────
#
# docs/FREEIPA.md: turning the integration on is two halves, an IPA admin's
# runbook in FreeIPA and txwtf's settings. `bootstrap` does both from one IPA
# admin password, which it uses and forgets; `status` and `sync` are the
# admin routes' checks, for an operator on the host.


@root.group("freeipa")
def freeipa_cli():
    """Set up, check and run the FreeIPA integration."""


@freeipa_cli.command("bootstrap")
@click.option(
    "--connection",
    "connection_dir",
    type=click.Path(exists=True, file_okay=False),
    default=None,
    help="A `freeipa-vm connection` directory (freeipa.env, ca.crt)",
)
@click.option("--server", default=None, help="The FreeIPA server's name")
@click.option("--address", default=None, help="host[:port] to dial instead of the name")
@click.option(
    "--ca-file",
    type=click.Path(exists=True, dir_okay=False),
    default=None,
    help="The IPA CA certificate (PEM)",
)
@click.option("--admin-user", default="admin", show_default=True)
@click.option(
    "--admin-password-file",
    type=click.Path(exists=True, dir_okay=False),
    default=None,
    help="A file holding the IPA admin's password (prompted for when absent)",
)
@click.option(
    "--username",
    default="txwtf-sync",
    show_default=True,
    help="The service account to make",
)
@click.option(
    "--host-domain",
    default=None,
    help="Machines' DNS domain [the IPA domain, from --connection]",
)
@click.option(
    "--name-prefix", default=None, help="Prefix of everything txwtf creates [txwtf-]"
)
@click.option(
    "--enable/--no-enable",
    default=False,
    show_default=True,
    help="Turn the integration on once the account works",
)
@_group_db_opts
@click.pass_obj
def freeipa_bootstrap(
    obj,
    connection_dir,
    server,
    address,
    ca_file,
    admin_user,
    admin_password_file,
    username,
    host_domain,
    name_prefix,
    enable,
    db_url,
    db_file,
):
    """Make txwtf's service account in FreeIPA and store its settings.

    Applies docs/FREEIPA.md's runbook with an IPA admin's password: the
    service account, its role and privileges, a non-expiring password policy,
    and a password the account sets itself. Then it writes freeipa.* into
    this txwtf's database. The admin password is used for this only; the
    service account's goes into txwtf's settings and is never printed. Safe to
    run again: it converges, and gives the account a new password.

    \b
    EXAMPLES:
    freeipa-vm connection lab --out ~/handoff/lab
    txwtf freeipa bootstrap --connection ~/handoff/lab --enable
    txwtf freeipa bootstrap --server ipa1.ipa.example.org \
        --ca-file /etc/ipa/ca.crt --admin-password-file ~/.ipa-admin
    """
    import os

    import txwtf.core
    from txwtf.core import freeipa_bootstrap as boot
    from txwtf.core import freeipa_sync
    from txwtf.core.db import SYSTEM_USER_ID, get_engine, get_session
    from txwtf.core.freeipa import FreeIPAConfig, FreeIPAError

    settings = {}
    if connection_dir:
        settings.update(boot.connection_settings(boot.read_connection(connection_dir)))
    for key, value in (
        ("server", server),
        ("address", address),
        ("ca_file", os.path.abspath(ca_file) if ca_file else None),
        ("host_domain", host_domain),
        ("name_prefix", name_prefix),
    ):
        if value is not None:
            settings[key] = value
    if not settings.get("server"):
        raise click.UsageError("give --connection or --server")
    if admin_password_file:
        with open(admin_password_file, encoding="utf-8") as fh:
            admin_password = fh.read().strip()
    else:
        admin_password = click.prompt(f"IPA password for {admin_user}", hide_input=True)
    admin = FreeIPAConfig(
        enabled=True,
        server=settings["server"],
        address=settings.get("address", ""),
        username=admin_user,
        password=admin_password,
        ca_file=settings.get("ca_file", ""),
    )
    db_url = _resolve_db_url(db_url, db_file)

    async def body():
        try:
            result = await boot.bootstrap_service_account(admin, username=username)
        except FreeIPAError as exc:
            raise click.ClickException(f"FreeIPA: {exc}") from None
        for step in result.steps:
            click.echo(f"  {step}")
        engine = get_engine(db_url)
        try:
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                try:
                    stored = await freeipa_sync.set_sync_settings(
                        session,
                        {
                            **settings,
                            "username": username,
                            "password": result.password,
                            **({"enabled": True} if enable else {}),
                        },
                    )
                except ValueError as exc:
                    raise click.ClickException(str(exc)) from None
        finally:
            await engine.dispose()
        public = stored.public()
        click.echo(
            "freeipa settings: "
            + ", ".join(
                f"{k}={public[k]}"
                for k in (
                    "enabled",
                    "server",
                    "address",
                    "username",
                    "password_configured",
                    "ca_file",
                    "host_domain",
                    "name_prefix",
                )
            )
        )
        if not public["enabled"]:
            click.echo(
                "not enabled yet: run again with --enable, or set freeipa.enabled"
            )

    with txwtf.core.cli_context(obj):
        run_db_command(body, db_url)


@freeipa_cli.command("status")
@_group_db_opts
@click.pass_obj
def freeipa_status(obj, db_url, db_file):
    """The integration's settings, the server's answer, allow_all, and counts."""
    import json

    import txwtf.core
    from txwtf.core import freeipa_sync
    from txwtf.core.db import get_engine

    db_url = _resolve_db_url(db_url, db_file)

    async def body():
        engine = get_engine(db_url)
        try:
            click.echo(
                json.dumps(await freeipa_sync.status(engine), indent=2, default=str)
            )
        finally:
            await engine.dispose()

    with txwtf.core.cli_context(obj):
        run_db_command(body, db_url)


@freeipa_cli.command("sync")
@_group_db_opts
@click.pass_obj
def freeipa_sync_cmd(obj, db_url, db_file):
    """Run a full reconcile now and print its report."""
    import json

    import txwtf.core
    from txwtf.core import freeipa_sync
    from txwtf.core.db import get_engine

    db_url = _resolve_db_url(db_url, db_file)

    async def body():
        engine = get_engine(db_url)
        try:
            report = await freeipa_sync.reconcile(engine)
            click.echo(json.dumps(report.as_dict(), indent=2))
            if not report.ran and report.reason not in (
                "freeipa_disabled",
                "freeipa_not_configured",
            ):
                raise click.ClickException(f"the sync did not run: {report.reason}")
        finally:
            await engine.dispose()

    with txwtf.core.cli_context(obj):
        run_db_command(body, db_url)


@root.command("copy-emoji-images")
@_group_db_opts
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Download and check each image, but store and change nothing",
)
@click.option(
    "--emoji-id",
    "emoji_ids",
    type=click.INT,
    multiple=True,
    help="Only this emoji (repeat for more)",
)
@click.option(
    "--limit",
    type=click.IntRange(min=1),
    default=None,
    help="Handle at most this many emojis",
)
@click.pass_obj
def copy_emoji_images(obj, db_url, db_file, dry_run, emoji_ids, limit):
    """
    Copy off-site custom emoji images into this instance's storage.

    Every enabled emoji whose image is still only a remote URL -- all of a
    Slack import from before tx.wtf kept copies, and any a user made from a
    link -- is downloaded once and stored where uploads go, and from then on
    GET /social/emojis/{id}/image serves that copy. Each emoji copied, and each
    one that failed and why, is printed. Re-running is safe: emojis already
    copied are not touched again, so a second run only retries the failures.

    \b
    Run it where the backend runs, with the same environment, so the copies
    land in the storage the backend serves (TXWTF_STORAGE_BACKEND,
    TXWTF_STORAGE_PATH, TXWTF_STORAGE_S3_*, ...). Exits 1 if any emoji failed.

    \b
    EXAMPLES:
    txwtf copy-emoji-images --dry-run
    txwtf copy-emoji-images
    txwtf copy-emoji-images --emoji-id 2288
    """
    from txwtf.core import emoji_images
    from txwtf.core.db import get_engine, get_session, SYSTEM_USER_ID
    from txwtf.core.storage import (
        backend_storage_config,
        init_storage_backend,
        shutdown_storage_backend,
    )

    db_url = _resolve_db_url(db_url, db_file)
    failures = []

    async def body():
        engine = get_engine(db_url)
        await init_storage_backend(backend_storage_config())
        try:
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                report = await emoji_images.copy_remote_emoji_images(
                    session,
                    dry_run=dry_run,
                    emoji_ids=list(emoji_ids) or None,
                    limit=limit,
                )
        finally:
            await shutdown_storage_backend()
            await engine.dispose()

        verb = "would copy" if dry_run else "copied"
        for entry in report["copied"]:
            click.echo(
                f"{verb}  :{entry['name']}: (id {entry['id']}) "
                f"{entry['content_type']}, {entry['bytes']} bytes "
                f"<- {entry['source_url']}"
            )
        for entry in report["skipped"]:
            click.echo(
                f"skipped :{entry['name']}: (id {entry['id']}) {entry['reason']}"
            )
        for entry in report["failed"]:
            click.echo(
                f"FAILED  :{entry['name']}: (id {entry['id']}) {entry['error']} "
                f"<- {entry['source_url']}"
            )
        click.echo(
            f"\n{len(report['copied'])} {verb}, {len(report['failed'])} failed, "
            f"{len(report['skipped'])} skipped"
            + (" (dry run: nothing stored or changed)" if dry_run else "")
        )
        failures.extend(report["failed"])

    with txwtf.core.cli_context(obj):
        run_db_command(body, db_url)
    if failures:
        sys.exit(1)


@root.command()
@click.option(
    "--host",
    "-h",
    type=click.STRING,
    envvar="TXWTF_BACKEND_HOSTNAME",
    default="localhost",
    help="host interface to bind to",
)
@click.option(
    "--port",
    "-p",
    type=click.INT,
    envvar="TXWTF_BACKEND_PORT",
    default=8086,
    help="service port",
)
@click.option(
    "--jwt-secret",
    type=click.STRING,
    envvar="TXWTF_JWT_SECRET",
    help="JWT secret key",
)
@click.option(
    "--jwt-algorithm",
    type=click.STRING,
    envvar="TXWTF_JWT_ALGORITHM",
    default="HS256",
    help="JWT algorithm",
)
@click.option(
    "--db-url",
    type=click.STRING,
    envvar="TXWTF_DB_URL",
    help="Database URL (overrides --db-file)",
)
@click.option(
    "--db-file",
    type=click.STRING,
    default=None,
    help="SQLite database file path (creates file if it doesn't exist)",
)
@click.option(
    "--origins",
    type=click.STRING,
    multiple=True,
    envvar="TXWTF_CORS_ORIGINS",
    help="List of allowed CORS origins (can be specified multiple times)",
)
@click.option(
    "--redis-url",
    type=click.STRING,
    envvar="TXWTF_REDIS_URL",
    help="Redis URL for registry and event broadcasting (e.g., redis://localhost:6379/0)",
)
@click.option(
    "--init-db",
    is_flag=True,
    default=False,
    help="Initialize database schema and system user before starting (for fresh databases)",
)
@click.option(
    "--root-password",
    type=click.STRING,
    envvar="TXWTF_ROOT_PASSWORD",
    default=None,
    help="Password for root user when using --init-db (required if --init-db is set)",
)
@click.option(
    "--smtp-host",
    type=click.STRING,
    envvar="SMTP_HOST",
    default=None,
    help="SMTP server host",
)
@click.option(
    "--smtp-port",
    type=click.INT,
    envvar="SMTP_PORT",
    default=None,
    help="SMTP server port (default: 587)",
)
@click.option(
    "--smtp-user",
    type=click.STRING,
    envvar="SMTP_USER",
    default=None,
    help="SMTP username",
)
@click.option(
    "--smtp-password",
    type=click.STRING,
    envvar="SMTP_PASSWORD",
    default=None,
    help="SMTP password",
)
@click.option(
    "--smtp-from-address",
    type=click.STRING,
    envvar="SMTP_FROM_ADDRESS",
    default=None,
    help="Email address to send site emails from",
)
@click.option(
    "--smtp-from-name",
    type=click.STRING,
    envvar="SMTP_FROM_NAME",
    default=None,
    help="Display name for outgoing emails",
)
@click.option(
    "--miab-api-url",
    type=click.STRING,
    envvar="MIAB_API_URL",
    default=None,
    help="Mail-in-a-Box admin API base URL (e.g. https://mx.example.com)",
)
@click.option(
    "--miab-admin-email",
    type=click.STRING,
    envvar="MIAB_ADMIN_EMAIL",
    default=None,
    help="Mail-in-a-Box admin user email (HTTP Basic auth)",
)
@click.option(
    "--miab-admin-password",
    type=click.STRING,
    envvar="MIAB_ADMIN_PASSWORD",
    default=None,
    help="Mail-in-a-Box admin user password",
)
@click.option(
    "--miab-default-domain",
    type=click.STRING,
    envvar="MIAB_DEFAULT_DOMAIN",
    default=None,
    help="Default domain for newly provisioned mailboxes",
)
@click.option(
    "--square-application-id",
    type=click.STRING,
    envvar="SQUARE_APPLICATION_ID",
    default=None,
    help="Square application ID (Web Payments SDK init)",
)
@click.option(
    "--square-access-token",
    type=click.STRING,
    envvar="SQUARE_ACCESS_TOKEN",
    default=None,
    help="Square API access token (server-side)",
)
@click.option(
    "--square-location-id",
    type=click.STRING,
    envvar="SQUARE_LOCATION_ID",
    default=None,
    help="Square location ID to take payments against",
)
@click.option(
    "--square-webhook-key",
    type=click.STRING,
    envvar="SQUARE_WEBHOOK_KEY",
    default=None,
    help="Square webhook signature key (HMAC-SHA256)",
)
@click.option(
    "--square-environment",
    type=click.STRING,
    envvar="SQUARE_ENVIRONMENT",
    default=None,
    help="Square API environment: 'sandbox' or 'production'",
)
@click.option(
    "--square-enabled",
    type=click.STRING,
    envvar="SQUARE_ENABLED",
    default=None,
    help="Master kill-switch for Square payments: 'true' or 'false' (default true)",
)
@click.option(
    "--scrip-cents-per-scrip",
    type=click.INT,
    envvar="SCRIP_CENTS_PER_SCRIP",
    default=None,
    help="USD cents per 1 SCRIP unit (default: 100)",
)
@click.option(
    "--scrip-grace-days",
    type=click.INT,
    envvar="SCRIP_GRACE_DAYS",
    default=None,
    help="Days a quota contract may be lapsed before suspension",
)
@click.pass_obj
def backend(
    obj,
    host,
    port,
    jwt_secret,
    jwt_algorithm,
    db_url,
    db_file,
    origins,
    redis_url,
    init_db,
    root_password,
    smtp_host,
    smtp_port,
    smtp_user,
    smtp_password,
    smtp_from_address,
    smtp_from_name,
    miab_api_url,
    miab_admin_email,
    miab_admin_password,
    miab_default_domain,
    square_application_id,
    square_access_token,
    square_location_id,
    square_webhook_key,
    square_environment,
    square_enabled,
    scrip_cents_per_scrip,
    scrip_grace_days,
):
    """
    Launch the fastapi backend.
    """
    import os
    import uvicorn
    from txwtf.api import create_app
    from txwtf.core import initialize_system

    # Convert origins from tuple to list since multiple=True returns a tuple.
    # Deny-by-default for CORS: when no allowlist is supplied (via --origins or
    # TXWTF_CORS_ORIGINS) use an empty list rather than a wildcard "*". An
    # explicit allowlist must be configured to permit cross-origin browsers.
    origins = list(origins) if origins else []

    # Handle database URL
    # Priority: --db-url > --db-file > in-memory (if --init-db)
    if db_url is None and db_file is not None:
        db_path = os.path.abspath(db_file)
        db_url = f"sqlite+aiosqlite:///{db_path}"
        logger.info(f"Using SQLite database: {db_path}")
    elif db_url is None and init_db:
        # Use in-memory database when --init-db is specified without db-url/db-file
        db_url = "sqlite+aiosqlite:///file::memory:?cache=shared&uri=true"
        logger.info("Using shared in-memory database")

    # Validate root password when --init-db is used
    if init_db and not root_password:
        raise click.ClickException(
            "--root-password (or TXWTF_ROOT_PASSWORD env var) is required when using --init-db"
        )

    async def on_startup_init_db(engine):
        """Initialize database on startup if --init-db flag is set."""
        logger.info(f"Initializing database: {db_url}")
        results = await initialize_system(
            engine,
            root_password=root_password,
            skip_root_user=False,
        )
        if results["errors"]:
            for error in results["errors"]:
                logger.error(f"Init error: {error}")
        else:
            logger.info(
                f"Database initialized successfully with root user (id={results.get('root_user_id')})"
            )

    with txwtf.core.cli_context(obj):
        # Use on_startup callback to initialize within uvicorn's event loop
        # This ensures in-memory SQLite data persists (same engine/connection)
        app = create_app(
            jwt_secret=jwt_secret,
            jwt_algorithm=jwt_algorithm,
            db_url=db_url,
            origins=origins,
            on_startup=on_startup_init_db if init_db else None,
            redis_url=redis_url,
            smtp_host=smtp_host,
            smtp_port=smtp_port,
            smtp_user=smtp_user,
            smtp_password=smtp_password,
            smtp_from_address=smtp_from_address,
            smtp_from_name=smtp_from_name,
            miab_api_url=miab_api_url,
            miab_admin_email=miab_admin_email,
            miab_admin_password=miab_admin_password,
            miab_default_domain=miab_default_domain,
            square_application_id=square_application_id,
            square_access_token=square_access_token,
            square_location_id=square_location_id,
            square_webhook_key=square_webhook_key,
            square_environment=square_environment,
            square_enabled=square_enabled,
            scrip_cents_per_scrip=scrip_cents_per_scrip,
            scrip_grace_days=scrip_grace_days,
        )

        from txwtf import cvc

        cvc.require()  # pycvc is how TX.WTF reaches libcvc: no start without it
        if cvc.mode() == cvc.HOSTED:
            # In arisrvx (txwtf.arisrvx): on the relay's loop, until SIGTERM.
            from txwtf.arisrvx import serve

            return serve(app, host, port)
        uvicorn.run(app, host=host, port=port)


@root.command()
@click.option(
    "--host",
    "-h",
    type=click.STRING,
    envvar="TXWTF_BACKEND_HOSTNAME",
    default="localhost",
    help="host interface to bind to",
)
@click.option(
    "--port",
    "-p",
    type=click.INT,
    envvar="TXWTF_BACKEND_PORT",
    default=8086,
    help="service port",
)
@click.option(
    "--jwt-secret",
    type=click.STRING,
    envvar="TXWTF_JWT_SECRET",
    help="JWT secret key",
)
@click.option(
    "--jwt-algorithm",
    type=click.STRING,
    envvar="TXWTF_JWT_ALGORITHM",
    default="HS256",
    help="JWT algorithm",
)
@click.option(
    "--db-url",
    type=click.STRING,
    envvar="TXWTF_DB_URL",
    help="Database URL (overrides --persistent)",
)
@click.option(
    "--persistent/--no-persistent",
    default=False,
    help="Use persistent SQLite database instead of in-memory",
)
@click.option(
    "--db-file",
    type=click.STRING,
    default="txwtf-data.db",
    help="SQLite database filename when using --persistent",
)
@click.option(
    "--skip-generate/--no-skip-generate",
    default=False,
    help="Skip data generation (use existing data in persistent database)",
)
@click.option(
    "--origins",
    type=click.STRING,
    multiple=True,
    envvar="TXWTF_CORS_ORIGINS",
    help="List of allowed CORS origins (can be specified multiple times)",
)
@click.option(
    "--num-users",
    "-n",
    type=click.INT,
    default=128,
    help="Number of random users to create",
)
@click.option(
    "--num-orderbook-orders",
    type=click.INT,
    default=1000,
    help="Approximate number of resting orders in order books",
)
@click.option(
    "--num-trades",
    type=click.INT,
    default=200,
    help="Approximate number of trades to execute per trading pair",
)
@click.option(
    "--spawn-agents/--no-spawn-agents",
    default=False,
    help="Spawn trading agent processes after server starts",
)
@click.option(
    "--agent-count",
    type=click.INT,
    default=4,
    help="Number of trading agents to spawn (when --spawn-agents is set)",
)
@click.option(
    "--agent-processes",
    type=click.INT,
    default=1,
    help="Number of processes to spread agents across (agents are distributed evenly)",
)
@click.option(
    "--agent-interval",
    type=click.FLOAT,
    default=2.0,
    help="Base trade interval for agents in seconds",
)
@click.option(
    "--agent-startup-delay",
    type=click.FLOAT,
    default=5.0,
    help="Seconds to wait after server starts before spawning agents",
)
@click.option(
    "--backfill/--no-backfill",
    default=False,
    help="Generate historical trade data for candlestick charts",
)
@click.option(
    "--backfill-hours",
    type=click.FLOAT,
    default=24.0,
    help="Hours of historical data to generate when --backfill is enabled",
)
@click.option(
    "--ccxt/--no-ccxt",
    default=False,
    help="Use CCXT to fetch real market prices from exchanges",
)
@click.option(
    "--ccxt-exchange",
    type=click.STRING,
    multiple=True,
    help="Exchange(s) to fetch prices from (can specify multiple, tried in order)",
)
@click.option(
    "--ccxt-api-key",
    type=click.STRING,
    envvar="CCXT_API_KEY",
    help="API key for single exchange (or use CCXT_API_KEY_{EXCHANGE} for multiple)",
)
@click.option(
    "--ccxt-api-secret",
    type=click.STRING,
    envvar="CCXT_API_SECRET",
    help="API secret for single exchange (or use CCXT_API_SECRET_{EXCHANGE} for multiple)",
)
@click.option(
    "--redis-url",
    type=click.STRING,
    envvar="TXWTF_REDIS_URL",
    help="Redis URL for registry and event broadcasting (e.g., redis://localhost:6379/0)",
)
@click.option(
    "--init-db",
    is_flag=True,
    default=False,
    help="Run full database initialization (schema, system user, groups) before test data setup",
)
@click.pass_obj
def test_backend(
    obj,
    host,
    port,
    jwt_secret,
    jwt_algorithm,
    db_url,
    persistent,
    db_file,
    skip_generate,
    origins,
    num_users,
    num_orderbook_orders,
    num_trades,
    spawn_agents,
    agent_count,
    agent_processes,
    agent_interval,
    agent_startup_delay,
    backfill,
    backfill_hours,
    ccxt,
    ccxt_exchange,
    ccxt_api_key,
    ccxt_api_secret,
    redis_url,
    init_db,
):
    """
    Launch backend with test data: root user, random users, and USD currency.

    Creates a superuser 'root' and random test users (default 128), all with
    password '***REMOVED***'. Creates currencies and distributes them
    randomly to all users. Populates order books and executes simulated trades.

    \b
    DATABASE OPTIONS:
    - By default, uses an in-memory SQLite database (data lost on exit)
    - Use --persistent to save to a file (default: txwtf-data.db)
    - Use --skip-generate with --persistent to reuse existing data

    \b
    MARKET DATA:
    - Use --backfill to generate historical trade data for candlestick charts
    - Use --ccxt to fetch real market prices from cryptocurrency exchanges
    - Specify multiple --ccxt-exchange options to try exchanges in order

    \b
    CCXT CREDENTIALS:
    For a single exchange, use --ccxt-api-key/--ccxt-api-secret or:
    - CCXT_API_KEY, CCXT_API_SECRET

    For multiple exchanges, use per-exchange environment variables:
    - CCXT_API_KEY_BINANCE, CCXT_API_SECRET_BINANCE
    - CCXT_API_KEY_COINBASE, CCXT_API_SECRET_COINBASE
    - CCXT_API_KEY_KRAKEN, CCXT_API_SECRET_KRAKEN

    \b
    EXAMPLES:
    txwtf test-backend                           # In-memory, fresh data
    txwtf test-backend --persistent              # Persistent, fresh data
    txwtf test-backend --persistent --skip-generate  # Reuse existing data
    txwtf test-backend --ccxt --backfill         # Real prices from binance
    txwtf test-backend --ccxt --ccxt-exchange coinbase --ccxt-api-key KEY
    txwtf test-backend --ccxt --ccxt-exchange coinbase --ccxt-exchange binance
    """
    from decimal import Decimal
    from decouple import config
    from txwtf.simulation import Simulator, SimulationConfig

    # Convert origins from tuple to list since multiple=True returns a tuple.
    # This is the dev/test backend, so default to a localhost dev allowlist
    # rather than a wildcard "*" when none is supplied.
    origins = (
        list(origins) if origins else ["http://localhost", "http://localhost:8086"]
    )

    # Convert ccxt_exchange tuple to list
    ccxt_exchanges = list(ccxt_exchange) if ccxt_exchange else []

    TEST_PASSWORD = "***REMOVED***"

    # Create simulation configuration
    sim_config = SimulationConfig(
        test_password=TEST_PASSWORD,
        market_fee=Decimal("0.001"),
        num_users=num_users,
        num_orderbook_orders=num_orderbook_orders,
        num_trades=num_trades,
        backfill_enabled=backfill,
        backfill_duration=backfill_hours * 3600.0,  # Convert hours to seconds
        ccxt_enabled=ccxt,
        ccxt_exchange=ccxt_exchanges[0] if ccxt_exchanges else "binance",
        ccxt_exchanges=ccxt_exchanges,
        ccxt_api_key=ccxt_api_key,
        ccxt_api_secret=ccxt_api_secret,
    )

    async def setup_test_data(engine):
        """Set up test users and currency before starting the server."""
        # Run full initialization if requested
        if init_db:
            from txwtf.core import initialize_system

            logger.info("Running full database initialization (--init-db)...")
            # Create root user if we're skipping data generation (simulator won't create it)
            results = await initialize_system(
                engine,
                skip_root_user=not skip_generate,  # Create root if skipping simulator
                root_password=TEST_PASSWORD,
            )
            if results["errors"]:
                for error in results["errors"]:
                    logger.error(f"Init error: {error}")
            else:
                logger.info("Database initialization complete")

        if skip_generate:
            logger.info("Skipping data generation (--skip-generate)")
            return
        simulator = Simulator(sim_config)
        await simulator.run(engine)

    with txwtf.core.cli_context(obj):
        import uvicorn
        import threading
        import signal
        import atexit
        from txwtf.api import create_app

        # Set up defaults
        DEFAULT_JWT_ALGORITHM = "HS256"
        if jwt_algorithm is None:
            jwt_algorithm = config("TXWTF_API_JWT_ALGO", default=DEFAULT_JWT_ALGORITHM)
        if jwt_secret is None:
            jwt_secret = config("TXWTF_API_JWT_SECRET", default=None)
            if jwt_secret is None:
                # Dev/test backend only. Fall back to an ephemeral secret, but
                # never silently: every restart otherwise invalidates all
                # sessions. Set TXWTF_API_JWT_SECRET to persist sessions.
                logger.warning(
                    "TXWTF_API_JWT_SECRET is not set; test-backend is "
                    "generating an ephemeral JWT secret. All sessions will be "
                    "invalidated on restart. Set TXWTF_API_JWT_SECRET to "
                    "persist sessions."
                )
                jwt_secret = txwtf.core.gen_secret()

        # Handle database URL
        # Priority: --db-url > --persistent > environment variable > in-memory
        if db_url is None:
            db_url = config("TXWTF_API_DB_URL", default=None)
        if db_url is None:
            if persistent:
                import os

                db_path = os.path.abspath(db_file)
                db_url = f"sqlite+aiosqlite:///{db_path}"
                logger.info(f"Using persistent database: {db_path}")
            else:
                db_url = "sqlite+aiosqlite:///file::memory:?cache=shared&uri=true"
                logger.info("Using shared in-memory database")

        # Agent process manager
        spawned_agent_procs = []
        agent_manager_stop_event = threading.Event()
        test_data_ready_event = (
            threading.Event()
        )  # Signals when test data setup is complete

        def cleanup_agents():
            """Terminate all agent processes."""
            logger.info("Cleaning up agent processes...")
            agent_manager_stop_event.set()
            for proc in spawned_agent_procs:
                if proc.poll() is None:  # Process is still running
                    logger.info(f"Terminating agent process {proc.pid}")
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        logger.warning(f"Force killing agent process {proc.pid}")
                        proc.kill()
            spawned_agent_procs.clear()

        def agent_manager_thread():
            """Thread that spawns and monitors agent processes."""
            import time as time_module
            import os

            # Wait for test data setup to complete
            logger.info("Agent manager waiting for test data setup to complete...")
            while not test_data_ready_event.is_set():
                if agent_manager_stop_event.is_set():
                    return
                test_data_ready_event.wait(timeout=1.0)

            # Additional small delay to ensure server is fully ready
            logger.info(
                f"Test data ready, waiting {agent_startup_delay}s before spawning agents..."
            )
            time_module.sleep(agent_startup_delay)

            if agent_manager_stop_event.is_set():
                return

            # Calculate how many agents per process
            num_procs = max(1, agent_processes)
            base_agents = agent_count // num_procs
            remainder = agent_count % num_procs

            # Build list of agent counts per process (distribute remainder across first processes)
            agents_per_proc = []
            for i in range(num_procs):
                count = base_agents + (1 if i < remainder else 0)
                if count > 0:  # Only spawn processes that have agents
                    agents_per_proc.append(count)

            if len(agents_per_proc) == 1:
                logger.info(f"Spawning {agent_count} trading agents in 1 process")
            else:
                logger.info(
                    f"Spawning {agent_count} trading agents across {len(agents_per_proc)} processes: {agents_per_proc}"
                )

            # Set PYTHONUNBUFFERED to ensure output isn't buffered
            env = os.environ.copy()
            env["PYTHONUNBUFFERED"] = "1"

            try:
                # Spawn each process
                for proc_idx, proc_agent_count in enumerate(agents_per_proc):
                    if agent_manager_stop_event.is_set():
                        return

                    # Build the test-agent command for this process
                    agent_cmd = [
                        sys.executable,
                        "-u",  # -u for unbuffered output
                        "-m",
                        "txwtf",
                        "--log-level",
                        obj.log_level,
                        "test-agent",
                        "--host",
                        host,
                        "--port",
                        str(port),
                        "--num-agents",
                        str(proc_agent_count),
                        "--password",
                        TEST_PASSWORD,
                        "--trade-interval",
                        str(agent_interval),
                        "--max-retries",
                        "0",  # Infinite retries
                    ]

                    proc_label = (
                        f"P{proc_idx+1}" if len(agents_per_proc) > 1 else "agents"
                    )
                    logger.info(
                        f"Spawning process {proc_idx+1}/{len(agents_per_proc)} with {proc_agent_count} agents"
                    )

                    proc = subprocess.Popen(
                        agent_cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        bufsize=1,
                        env=env,
                    )
                    spawned_agent_procs.append(proc)
                    logger.info(
                        f"Started agent process {proc_idx+1} with PID {proc.pid}"
                    )

                # Now monitor all processes and forward their output
                import select

                proc_labels = {
                    proc.pid: f"P{i+1}" if len(agents_per_proc) > 1 else "agents"
                    for i, proc in enumerate(spawned_agent_procs)
                }

                while not agent_manager_stop_event.is_set():
                    # Check for output from any process
                    active_procs = [p for p in spawned_agent_procs if p.poll() is None]
                    if not active_procs:
                        logger.warning("All agent processes have exited")
                        break

                    for proc in active_procs:
                        line = proc.stdout.readline()
                        if line:
                            label = proc_labels.get(proc.pid, "agents")
                            print(f"[{label}] {line.rstrip()}", flush=True)

                    # Check for exited processes
                    for proc in list(spawned_agent_procs):
                        if proc.poll() is not None:
                            remaining = proc.stdout.read()
                            if remaining:
                                label = proc_labels.get(proc.pid, "agents")
                                for line in remaining.splitlines():
                                    print(f"[{label}] {line}")
                            logger.warning(
                                f"Agent process {proc.pid} exited with code {proc.returncode}"
                            )

            except Exception as e:
                logger.error(f"Failed to spawn agent process: {e}")
                import traceback

                traceback.print_exc()

        # Register cleanup handler
        atexit.register(cleanup_agents)

        # Start agent manager thread if requested
        if spawn_agents:
            if agent_processes > 1:
                logger.info(
                    f"Will spawn {agent_count} trading agents across {agent_processes} processes after server starts"
                )
            else:
                logger.info(
                    f"Will spawn {agent_count} trading agents after server starts"
                )
            agent_thread = threading.Thread(target=agent_manager_thread, daemon=True)
            agent_thread.start()

        # Wrap setup_test_data to signal when complete
        async def setup_test_data_and_signal(engine):
            try:
                await setup_test_data(engine)
            finally:
                test_data_ready_event.set()
                logger.info("Test data setup complete, signaling agents to start")

        # Create app with on_startup callback for test data setup
        # This runs the setup within uvicorn's event loop to avoid threading issues
        app = create_app(
            jwt_secret=jwt_secret,
            jwt_algorithm=jwt_algorithm,
            db_url=db_url,
            origins=origins,
            on_startup=setup_test_data_and_signal,
            redis_url=redis_url,
        )

        try:
            uvicorn.run(app, host=host, port=port)
        finally:
            cleanup_agents()


@root.command()
@click.option(
    "--db-url",
    type=click.STRING,
    envvar="DATABASE_URL",
    default=None,
    help="Database URL (e.g., postgresql+asyncpg://user:pass@host/db). If provided, --db-file is ignored.",
)
@click.option(
    "--db-file",
    type=click.STRING,
    default="txwtf-data.db",
    help="SQLite database filename to generate data into (ignored if --db-url is provided)",
)
@click.option(
    "--num-users",
    "-n",
    type=click.INT,
    default=128,
    help="Number of random users to create",
)
@click.option(
    "--num-orderbook-orders",
    type=click.INT,
    default=1000,
    help="Approximate number of resting orders in order books",
)
@click.option(
    "--num-trades",
    type=click.INT,
    default=200,
    help="Approximate number of trades to execute per trading pair",
)
@click.option(
    "--backfill/--no-backfill",
    default=True,
    help="Generate historical trade data for candlestick charts",
)
@click.option(
    "--backfill-hours",
    type=click.FLOAT,
    default=24.0,
    help="Hours of historical data to generate",
)
@click.option(
    "--ccxt/--no-ccxt",
    default=False,
    help="Use CCXT to fetch real market prices from exchanges",
)
@click.option(
    "--ccxt-exchange",
    type=click.STRING,
    multiple=True,
    help="Exchange(s) to fetch prices from (can specify multiple, tried in order)",
)
@click.option(
    "--ccxt-api-key",
    type=click.STRING,
    envvar="CCXT_API_KEY",
    help="API key for single exchange (or use CCXT_API_KEY_{EXCHANGE} for multiple)",
)
@click.option(
    "--ccxt-api-secret",
    type=click.STRING,
    envvar="CCXT_API_SECRET",
    help="API secret for single exchange (or use CCXT_API_SECRET_{EXCHANGE} for multiple)",
)
@click.option(
    "--force/--no-force",
    default=False,
    help="Overwrite existing database file",
)
@click.option(
    "--num-posts",
    type=click.INT,
    default=50,
    help="Number of social posts to generate",
)
@click.option(
    "--social/--no-social",
    default=True,
    help="Generate social posts",
)
@click.pass_obj
def generate_data(
    obj,
    db_url,
    db_file,
    num_users,
    num_orderbook_orders,
    num_trades,
    backfill,
    backfill_hours,
    ccxt,
    ccxt_exchange,
    ccxt_api_key,
    ccxt_api_secret,
    force,
    num_posts,
    social,
):
    """
    Generate simulation data and save to a database.

    Creates a database with all test data pre-generated, which can
    then be used with 'test-backend --persistent --skip-generate' to
    quickly start a backend without waiting for data generation.

    Supports both SQLite (default) and other databases via --db-url:
    - SQLite: txwtf generate-data --db-file=my-data.db
    - PostgreSQL: txwtf generate-data --db-url=postgresql+asyncpg://user:pass@host/db
    - MySQL: txwtf generate-data --db-url=mysql+aiomysql://user:pass@host/db

    \b
    CCXT CREDENTIALS:
    For a single exchange, use --ccxt-api-key/--ccxt-api-secret or:
    - CCXT_API_KEY, CCXT_API_SECRET

    For multiple exchanges, use per-exchange environment variables:
    - CCXT_API_KEY_BINANCE, CCXT_API_SECRET_BINANCE
    - CCXT_API_KEY_COINBASE, CCXT_API_SECRET_COINBASE
    - CCXT_API_KEY_KRAKEN, CCXT_API_SECRET_KRAKEN

    \b
    EXAMPLES:
    txwtf generate-data                              # Generate to txwtf-data.db
    txwtf generate-data --db-file=my-data.db         # Custom SQLite filename
    txwtf generate-data --db-url=postgresql+asyncpg://user:pass@localhost/txwtf
    txwtf generate-data --ccxt --backfill-hours=168  # Real prices, 7 days
    txwtf generate-data --ccxt --ccxt-exchange coinbase --ccxt-api-key KEY
    txwtf generate-data --ccxt --ccxt-exchange coinbase --ccxt-exchange kraken
    txwtf generate-data --num-users=500 --num-trades=1000  # More data

    \b
    Then use the generated data:
    txwtf test-backend --persistent --skip-generate
    """
    import os
    from decimal import Decimal
    from txwtf.simulation import Simulator, SimulationConfig
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlmodel import SQLModel

    # Convert ccxt_exchange tuple to list
    ccxt_exchanges = list(ccxt_exchange) if ccxt_exchange else []

    TEST_PASSWORD = "***REMOVED***"

    # Determine the database URL
    if db_url:
        # Using explicit database URL (PostgreSQL, MySQL, etc.)
        final_db_url = db_url
        is_sqlite = False
        logger.info(
            f"Using database URL: {db_url.split('@')[-1] if '@' in db_url else db_url}"
        )
    else:
        # Using SQLite file
        db_path = os.path.abspath(db_file)
        is_sqlite = True

        # Check if file exists (only for SQLite)
        if os.path.exists(db_path):
            if not force:
                logger.error(f"Database file already exists: {db_path}")
                logger.error(
                    "Use --force to overwrite or specify a different --db-file"
                )
                return
            else:
                logger.warning(f"Removing existing database: {db_path}")
                os.remove(db_path)

        final_db_url = f"sqlite+aiosqlite:///{db_path}"
        logger.info(f"Creating database: {db_path}")

    sim_config = SimulationConfig(
        test_password=TEST_PASSWORD,
        market_fee=Decimal("0.001"),
        num_users=num_users,
        num_orderbook_orders=num_orderbook_orders,
        num_trades=num_trades,
        backfill_enabled=backfill,
        backfill_duration=backfill_hours * 3600.0,
        ccxt_enabled=ccxt,
        ccxt_exchange=ccxt_exchanges[0] if ccxt_exchanges else "binance",
        ccxt_exchanges=ccxt_exchanges,
        ccxt_api_key=ccxt_api_key,
        ccxt_api_secret=ccxt_api_secret,
        social_enabled=social,
        num_posts=num_posts,
    )

    async def run_generation():
        # Import models to ensure they're registered with SQLModel
        import txwtf.core.model  # noqa: F401

        engine = create_async_engine(final_db_url, echo=False)

        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)

        logger.info("Running simulation...")
        simulator = Simulator(sim_config)
        await simulator.run(engine)

        await engine.dispose()

        if is_sqlite:
            # Show file size for SQLite
            size_mb = os.path.getsize(db_path) / (1024 * 1024)
            logger.info(f"Database saved: {db_path} ({size_mb:.2f} MB)")
            logger.info("")
            logger.info("To use this data:")
            logger.info(
                f"  txwtf test-backend --persistent --db-file={db_file} --skip-generate"
            )
        else:
            logger.info("Data generation complete!")
            logger.info("")
            logger.info("To use this data:")
            logger.info(f'  txwtf test-backend --db-url="{db_url}" --skip-generate')

    with txwtf.core.cli_context(obj):
        asyncio.run(run_generation())


@root.command()
@click.option(
    "--host",
    "-h",
    type=click.STRING,
    envvar="TXWTF_BACKEND_HOSTNAME",
    default="localhost",
    help="Backend host to connect to",
)
@click.option(
    "--port",
    "-p",
    type=click.INT,
    envvar="TXWTF_BACKEND_PORT",
    default=8086,
    help="Backend port",
)
@click.option(
    "--num-agents",
    "-n",
    type=click.INT,
    default=4,
    help="Number of trading agents to run",
)
@click.option(
    "--password",
    type=click.STRING,
    default="***REMOVED***",
    help="Password for test users",
)
@click.option(
    "--trade-interval",
    type=click.FLOAT,
    default=2.0,
    help="Base interval between trades in seconds",
)
@click.option(
    "--duration",
    type=click.INT,
    default=0,
    help="Duration to run in seconds (0 = run forever)",
)
@click.option(
    "--max-retries",
    type=click.INT,
    default=5,
    help="Max retries on API error before giving up (0 = infinite)",
)
@click.option(
    "--retry-delay",
    type=click.FLOAT,
    default=2.0,
    help="Delay between retries in seconds",
)
@click.option(
    "--exit-on-error/--no-exit-on-error",
    default=False,
    help="Exit on API error instead of retrying",
)
@click.option(
    "--websocket/--no-websocket",
    default=True,
    help="Use WebSocket for real-time market events (default: enabled)",
)
@click.pass_obj
def test_agent(
    obj,
    host,
    port,
    num_agents,
    password,
    trade_interval,
    duration,
    max_retries,
    retry_delay,
    exit_on_error,
    websocket,
):
    """
    Run trading agents that connect to a running backend.

    Launches multiple independent trading agents with different strategies
    that attempt to maximize portfolio value through various approaches:

    \b
    MOMENTUM: Trend-following, buys rising assets, sells falling ones
    MEAN_REVERSION: Buys dips below moving average, sells rallies above
    MARKET_MAKER: Provides liquidity by placing orders on both sides
    VALUE: Waits for significant discounts, sells at profit targets
    ACCUMULATOR: Dollar-cost averages into positions over time

    By default, agents use WebSocket connections for real-time market events,
    enabling faster reaction to trades and price changes. Use --no-websocket
    to fall back to polling mode.

    Requires a backend running with test-backend command.
    """
    from txwtf.agents import run_agents

    with txwtf.core.cli_context(obj):
        try:
            asyncio.run(
                run_agents(
                    host=host,
                    port=port,
                    num_agents=num_agents,
                    password=password,
                    trade_interval=trade_interval,
                    duration=duration,
                    max_retries=max_retries,
                    retry_delay=retry_delay,
                    exit_on_error=exit_on_error,
                    use_websocket=websocket,
                )
            )
        except KeyboardInterrupt:
            logger.info("Interrupted by user")


@root.command("matterbridge-digest")
@click.option(
    "--api-url",
    "-a",
    type=click.STRING,
    envvar="MATTERBRIDGE_API_URL",
    required=True,
    help="Matterbridge API URL (e.g., http://localhost:4242)",
)
@click.option(
    "--backend-url",
    "-b",
    type=click.STRING,
    envvar="TXWTF_BACKEND_URL",
    required=True,
    help="txwtf backend URL (e.g., http://localhost:8086)",
)
@click.option(
    "--username",
    "-u",
    type=click.STRING,
    envvar="TXWTF_DIGEST_USERNAME",
    required=True,
    help="txwtf username for posting digests",
)
@click.option(
    "--password",
    "-p",
    type=click.STRING,
    envvar="TXWTF_DIGEST_PASSWORD",
    required=True,
    help="txwtf password for the digest user",
)
@click.option(
    "--digest-interval",
    "-t",
    type=click.INT,
    default=15 * 60,
    help="Seconds of inactivity before posting digest (default: 900 = 15 minutes)",
)
@click.option(
    "--attachment-dir",
    "-q",
    type=click.Path(),
    default=None,
    help="Directory to store downloaded attachments (temp dir if not specified)",
)
@click.option(
    "--max-attachment-size",
    "-s",
    type=click.INT,
    default=16 * 1024 * 1024,
    help="Maximum attachment size in bytes (default: 16MB)",
)
@click.option(
    "--ignore-gateway",
    "-i",
    type=click.STRING,
    multiple=True,
    default=[],
    help="Gateways to ignore (can specify multiple)",
)
@click.option(
    "--allow-gateway",
    "-g",
    type=click.STRING,
    multiple=True,
    default=[],
    help="Only allow these gateways (ignored if --allow-all-gateways is set)",
)
@click.option(
    "--allow-all-gateways",
    "-A",
    is_flag=True,
    default=False,
    help="Allow all gateways (use with --ignore-gateway to exclude specific ones)",
)
@click.option(
    "--auto-relogin/--no-auto-relogin",
    default=True,
    help="Automatically re-login if token expires (default: enabled)",
)
@click.pass_obj
def matterbridge_digest(
    obj,
    api_url,
    backend_url,
    username,
    password,
    digest_interval,
    attachment_dir,
    max_attachment_size,
    ignore_gateway,
    allow_gateway,
    allow_all_gateways,
    auto_relogin,
):
    """
    Listen to matterbridge and post chat digests to txwtf news feed.
    
    Collects messages from matterbridge API in time-based blocks. Timer resets
    on each new message. After --digest-interval seconds of inactivity, the
    digest is compiled and posted to the txwtf site news feed.
    
    \b
    MESSAGE HANDLING:
    - Usernames are hashed for privacy
    - Posts are private (unlisted) by default
    - Include "+public!" in any message to make the digest public
    - Inline images and media are uploaded as post attachments
    
    \b
    POST FORMAT:
    - Content includes gateway/channel info and all messages
    - Media attachments are uploaded and linked to the post
    
    \b
    EXAMPLES:
    txwtf matterbridge-digest -a http://localhost:4242 \\
        -b http://localhost:8086 -u digest_bot -p BotPassword123$
    
    \b
    ENVIRONMENT VARIABLES:
    MATTERBRIDGE_API_URL, TXWTF_BACKEND_URL, TXWTF_DIGEST_USERNAME,
    TXWTF_DIGEST_PASSWORD
    """
    import httpx
    from txwtf.core.matterbridge import MatterbridgeDigestCollector
    from txwtf.client import TxwtfClient

    # Gateway filtering
    # --allow-all-gateways takes precedence: allow all except ignored
    # --allow-gateway (without --allow-all-gateways): only allow listed gateways
    # Neither: allow all except ignored (same as --allow-all-gateways)
    if allow_all_gateways:
        allow_set = None  # Allow all
    else:
        allow_set = set(allow_gateway) if allow_gateway else None
    ignore_set = set(ignore_gateway) if ignore_gateway else set()

    def should_process_gateway(gateway: str) -> bool:
        """Check if a gateway should be processed."""
        if allow_set:
            return gateway in allow_set
        return gateway not in ignore_set

    # Shared client reference (set in run_collector)
    txwtf_client: TxwtfClient = None  # type: ignore

    async def ensure_authenticated() -> bool:
        """Ensure the client is authenticated, re-login if needed."""
        nonlocal txwtf_client
        if not auto_relogin:
            return txwtf_client.token is not None

        try:
            # Try a simple authenticated request to check token validity
            await txwtf_client.user.get_self()
            return True
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 401:
                logger.info("Token expired, re-authenticating...")
                try:
                    login_response = await txwtf_client.login(username, password)
                    logger.info(
                        f"Re-authenticated successfully (user_id={login_response.get('user', {}).get('id')})"
                    )
                    return True
                except Exception as login_err:
                    logger.error(f"Re-authentication failed: {login_err}")
                    return False
            raise
        except (httpx.ConnectError, httpx.TimeoutException) as e:
            # Backend is down, wait and retry
            logger.warning(
                f"Backend unavailable during auth check, retrying in 60 seconds... ({e})"
            )
            await asyncio.sleep(60)
            return await ensure_authenticated()
        except Exception:
            # For other errors, assume token is still valid and let the actual request fail
            return True

    async def wait_for_backend_reconnect() -> bool:
        """Wait for backend to become available again after a connection failure."""
        nonlocal txwtf_client

        while True:
            try:
                # Try to re-authenticate
                logger.info(f"Attempting to reconnect to txwtf as {username}...")
                login_response = await txwtf_client.login(username, password)
                logger.info(
                    f"Reconnected successfully (user_id={login_response.get('user', {}).get('id')})"
                )
                return True
            except (httpx.ConnectError, httpx.TimeoutException) as e:
                logger.warning(
                    f"Backend still unavailable at {backend_url}, retrying in 60 seconds... ({e})"
                )
                await asyncio.sleep(60)
            except Exception as e:
                logger.error(f"Failed to reconnect to txwtf: {e}")
                return False

    async def post_digest(
        channel_key: str, digest_text: str, attachments: list, is_public: bool
    ):
        """Post a digest to the txwtf news feed."""
        # Parse channel_key (format: "gateway:channel")
        parts = channel_key.split(":", 1)
        gateway = parts[0] if parts else "unknown"
        channel = parts[1] if len(parts) > 1 else channel_key

        # Check gateway filter
        if not should_process_gateway(gateway):
            logger.info(f"Skipping digest for filtered gateway: {gateway}")
            return

        # Ensure we're authenticated before posting
        if not await ensure_authenticated():
            logger.error("Not authenticated, cannot post digest")
            return

        # Upload attachments and collect file IDs
        attachment_ids = []
        for att in attachments:
            try:
                logger.debug(f"Uploading attachment: {att.filename}")
                file_info = await txwtf_client.social.upload_file(
                    att.local_path,
                    description=f"Attachment from {gateway}:{channel}",
                )
                if "id" in file_info:
                    attachment_ids.append(file_info["id"])
                    logger.debug(
                        f"Uploaded attachment {att.filename} -> file_id={file_info['id']}"
                    )
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 401 and auto_relogin:
                    logger.info("Token expired during upload, re-authenticating...")
                    if await ensure_authenticated():
                        # Retry the upload
                        try:
                            file_info = await txwtf_client.social.upload_file(
                                att.local_path,
                                description=f"Attachment from {gateway}:{channel}",
                            )
                            if "id" in file_info:
                                attachment_ids.append(file_info["id"])
                                logger.debug(
                                    f"Uploaded attachment {att.filename} -> file_id={file_info['id']}"
                                )
                        except Exception as retry_err:
                            logger.error(
                                f"Failed to upload attachment {att.filename} after re-auth: {retry_err}"
                            )
                else:
                    logger.error(f"Failed to upload attachment {att.filename}: {e}")
            except (httpx.ConnectError, httpx.TimeoutException) as e:
                logger.warning(f"Backend unavailable during attachment upload: {e}")
                if await wait_for_backend_reconnect():
                    # Retry the upload after reconnect
                    try:
                        file_info = await txwtf_client.social.upload_file(
                            att.local_path,
                            description=f"Attachment from {gateway}:{channel}",
                        )
                        if "id" in file_info:
                            attachment_ids.append(file_info["id"])
                            logger.debug(
                                f"Uploaded attachment {att.filename} -> file_id={file_info['id']}"
                            )
                    except Exception as retry_err:
                        logger.error(
                            f"Failed to upload attachment {att.filename} after reconnect: {retry_err}"
                        )
            except Exception as e:
                logger.error(f"Failed to upload attachment {att.filename}: {e}")

        # Build post content with channel/gateway info
        header = f"**#{gateway}:{channel}**\n\n"
        content = header + digest_text

        # Determine visibility
        visibility = "public" if is_public else "unlisted"

        logger.info(
            f"Posting digest: #{gateway}:{channel} ({len(digest_text)} chars, "
            f"{len(attachment_ids)} attachments, {visibility})"
        )

        try:
            post = await txwtf_client.social.create_post(
                content=content,
                visibility=visibility,
                attachment_ids=attachment_ids if attachment_ids else None,
            )
            logger.info(f"Digest posted successfully: post_id={post.get('id')}")
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 401 and auto_relogin:
                logger.info("Token expired during post, re-authenticating...")
                if await ensure_authenticated():
                    # Retry the post
                    try:
                        post = await txwtf_client.social.create_post(
                            content=content,
                            visibility=visibility,
                            attachment_ids=attachment_ids if attachment_ids else None,
                        )
                        logger.info(
                            f"Digest posted successfully after re-auth: post_id={post.get('id')}"
                        )
                    except Exception as retry_err:
                        logger.error(
                            f"Failed to post digest after re-auth: {retry_err}"
                        )
            else:
                logger.error(f"Failed to post digest: {e}")
        except (httpx.ConnectError, httpx.TimeoutException) as e:
            logger.warning(f"Backend unavailable during post creation: {e}")
            if await wait_for_backend_reconnect():
                # Retry the post after reconnect
                try:
                    post = await txwtf_client.social.create_post(
                        content=content,
                        visibility=visibility,
                        attachment_ids=attachment_ids if attachment_ids else None,
                    )
                    logger.info(
                        f"Digest posted successfully after reconnect: post_id={post.get('id')}"
                    )
                except Exception as retry_err:
                    logger.error(f"Failed to post digest after reconnect: {retry_err}")
        except Exception as e:
            logger.error(f"Failed to post digest: {e}")

    def on_digest_ready(
        channel_key: str, digest_text: str, attachments: list, is_public: bool
    ):
        """Callback when a digest is ready to post (sync wrapper)."""
        try:
            loop = asyncio.get_event_loop()
            loop.run_until_complete(
                post_digest(channel_key, digest_text, attachments, is_public)
            )
        except Exception as e:
            logger.error(f"Error posting digest: {e}")

    async def wait_for_backend() -> bool:
        """Wait for backend to become available, polling every 60 seconds."""
        nonlocal txwtf_client

        while True:
            try:
                txwtf_client = TxwtfClient(backend_url)
                logger.info(f"Logging in to txwtf as {username}...")
                login_response = await txwtf_client.login(username, password)
                logger.info(
                    f"Logged in successfully (user_id={login_response.get('user', {}).get('id')})"
                )
                return True
            except httpx.ConnectError as e:
                logger.warning(
                    f"Backend unavailable at {backend_url}, retrying in 60 seconds... ({e})"
                )
                if txwtf_client:
                    await txwtf_client.close()
                    txwtf_client = None  # type: ignore
                await asyncio.sleep(60)
            except httpx.TimeoutException as e:
                logger.warning(
                    f"Backend connection timeout at {backend_url}, retrying in 60 seconds... ({e})"
                )
                if txwtf_client:
                    await txwtf_client.close()
                    txwtf_client = None  # type: ignore
                await asyncio.sleep(60)
            except Exception as e:
                logger.error(f"Failed to login to txwtf: {e}")
                if txwtf_client:
                    await txwtf_client.close()
                return False

    async def run_collector():
        """Run the matterbridge digest collector."""
        nonlocal txwtf_client

        # Wait for backend to become available and authenticate
        if not await wait_for_backend():
            return

        collector = MatterbridgeDigestCollector(
            api_url=api_url,
            digest_interval=digest_interval,
            attachment_dir=attachment_dir,
            max_attachment_size=max_attachment_size,
        )
        collector.set_digest_callback(on_digest_ready)

        logger.info(f"Starting matterbridge digest collector")
        logger.info(f"  Matterbridge API: {api_url}")
        logger.info(f"  txwtf backend: {backend_url}")
        logger.info(f"  Digest interval: {digest_interval}s")
        logger.info(f"  Posting as user: {username}")
        logger.info(f"  Auto re-login: {auto_relogin}")
        if allow_all_gateways:
            logger.info(f"  Allow all gateways: yes")
        elif allow_gateway:
            logger.info(f"  Allow gateways: {', '.join(allow_gateway)}")
        if ignore_gateway:
            logger.info(f"  Ignore gateways: {', '.join(ignore_gateway)}")

        try:
            await collector.run_forever()
        except KeyboardInterrupt:
            logger.info("Interrupted by user")
            await collector.stop()
        finally:
            await txwtf_client.close()

    with txwtf.core.cli_context(obj):
        asyncio.run(run_collector())


if __name__ == "__main__":
    root(prog_name="txwtf")
