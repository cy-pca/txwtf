"""Compatibility alias for ``txwtf.client.txwtf_client``; the code moved to
the ``txwtf_client`` package (``clients/python/`` in this repository).
"""

from txwtf_client.client import *  # noqa: F401,F403
from txwtf_client.client import (  # noqa: F401
    HAS_WEBSOCKETS,
    StreamAPI,
    TwoFactorRequired,
    TxwtfClient,
    WebSocketClient,
)
