"""Compatibility alias: the client now ships as the ``txwtf-client``
distribution (module ``txwtf_client``, in ``clients/python/``).

New code should import from ``txwtf_client`` directly.
"""

from txwtf_client import *  # noqa: F401,F403
from txwtf_client import (  # noqa: F401
    HAS_WEBSOCKETS,
    StreamAPI,
    TwoFactorRequired,
    TxwtfClient,
    WebSocketClient,
    __all__,
)
