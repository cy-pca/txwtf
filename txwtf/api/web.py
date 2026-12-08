"""Where the backend finds the web SPA and its own page assets.

Two directories are served at ``/static``:

* ``txwtf/assets/``, shipped with the backend. It holds the files the
  backend's own pages load (the permalink's earth background and textures,
  ``embed.js`` for third-party embeds, and the default images in
  ``txwtf.core.defaults``). Their URLs are public and must not break, so this
  directory always comes first.
* The SPA's web directory, ``TXWTF_WEB_DIR``. Without it, the backend uses
  txwtf-spa's web directory in its own prefix (``<sys.prefix>/share/txwtf-spa/web``,
  as ``txwtf-full`` installs it) when there is one, else the package's
  ``static/``, which only a source checkout still has (docs/roadmap/SPA_SPLIT.md).
  It may be absent, in which case the API and the backend pages work as usual
  and ``/app`` answers 404.

The SPA's half of the contract (the ``/app`` routes and the branding IDs) is
in docs/FRONTEND.md.
"""

import sys
from pathlib import Path
from typing import Optional, Sequence

from decouple import config
from starlette.staticfiles import StaticFiles

PACKAGE_DIR = Path(__file__).resolve().parent.parent
ASSETS_DIR = PACKAGE_DIR / "assets"
# txwtf-spa's web directory when it is installed into this interpreter's prefix.
INSTALLED_WEB_DIR = Path(sys.prefix) / "share" / "txwtf-spa" / "web"
# The SPA's files in a source checkout (until the cut-over removes them).
SOURCE_WEB_DIR = PACKAGE_DIR / "static"

# Element IDs in the SPA's index.html that ``_rendered_index()`` fills with the
# site's branding before first paint (docs/FRONTEND.md#branding).
BRANDING_IDS = (
    "navbar-site-title",
    "login-site-title",
    "navbar-logo",
    "login-logo",
)

# What /app answers when no SPA is installed.
NO_SPA_NOTE = (
    '<!DOCTYPE html><html><head><meta charset="utf-8"><title>No web app'
    "</title></head><body><h1>No web app installed</h1><p>This TX.WTF server "
    "runs without its web front end. The API, sign-in pages and post "
    "permalinks work as usual. To serve the web app here, install txwtf-full, "
    "or install txwtf-spa and point TXWTF_WEB_DIR at its web directory."
    "</p></body></html>"
)


def default_web_dir() -> Path:
    """txwtf-spa in this prefix, else a source checkout's ``static/``.

    When neither has an index.html, the installed path is returned, so the 404
    note names where the web app would go.
    """
    for candidate in (INSTALLED_WEB_DIR, SOURCE_WEB_DIR):
        if (candidate / "index.html").is_file():
            return candidate
    return INSTALLED_WEB_DIR


def resolve_web_dir(web_dir: Optional[str] = None) -> Path:
    """The SPA's web directory: the argument, else ``TXWTF_WEB_DIR``, else the default."""
    if web_dir is None:
        web_dir = config("TXWTF_WEB_DIR", default="") or None
    return Path(web_dir) if web_dir else default_web_dir()


class LayeredStaticFiles(StaticFiles):
    """``StaticFiles`` over several directories; the first that has the file wins.

    Directories that don't exist are skipped, so a backend without the SPA
    still serves its own assets.
    """

    def __init__(self, directories: Sequence[Path]):
        present = [str(d) for d in directories if Path(d).is_dir()]
        super().__init__(directory=present[0] if present else None, check_dir=False)
        self.all_directories = present
