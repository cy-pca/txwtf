from typing import Optional


class TXWTFError(Exception):
    """
    Base class for all exceptions.
    """

    def __init__(self, code: int, msg: str, *args):
        super(Exception, self).__init__(*([code, msg] + list(args)))
        self._code = code
        self._msg = msg


class PasswordError(TXWTFError):
    pass


class RegistrationError(TXWTFError):
    pass


class LoginError(TXWTFError):
    pass


class LogoutError(TXWTFError):
    pass


class SettingsError(TXWTFError):
    pass


class AuthorizedSessionError(TXWTFError):
    pass


class UserError(TXWTFError):
    pass


class GroupError(TXWTFError):
    pass


class PermissionError(TXWTFError):
    pass


class BankError(TXWTFError):
    pass


class MarketError(TXWTFError):
    pass


class LoanError(TXWTFError):
    pass


class DatabaseError(TXWTFError):
    pass


class SocialError(TXWTFError):
    pass


class InviteError(TXWTFError):
    pass


class EmailError(TXWTFError):
    """Raised for email-specific failures."""


class WalletError(TXWTFError):
    """Raised for external wallet integration failures.

    When the failure comes from a node reply, ``rpc_code`` is the node's
    JSON-RPC error code (e.g. -32601 "Method not found") and ``http_status``
    the HTTP status of the reply; both are None otherwise.
    """

    def __init__(
        self,
        code: int,
        msg: str,
        *args,
        rpc_code: Optional[int] = None,
        http_status: Optional[int] = None,
    ):
        super().__init__(code, msg, *args)
        self.rpc_code = rpc_code
        self.http_status = http_status


class WalletRPCUnavailable(WalletError):
    """Raised when the wallet RPC is unreachable / times out.

    Distinct from a node-returned RPC error: the request may or may not have
    reached the node, so for a broadcast (``sendtoaddress``) the transaction's
    broadcast status is UNKNOWN. Callers MUST NOT auto-refund on this error —
    doing so risks a double-spend if the tx actually went out.
    """


class FederationError(TXWTFError):
    """Raised for instance-federation failures (peering, signing, trust)."""


class E2EEError(TXWTFError):
    """Raised for end-to-end-encryption key-directory failures."""


class E2EEDeviceMismatchError(E2EEError):
    """A ``dr-v2`` send whose keys don't match the recipients' devices.

    ``missing`` lists the ``{user_id, device_id, algorithm}`` that need a key,
    ``extra`` the ``{user_id, device_id}`` that must not get one.
    """

    def __init__(self, code, msg, *, missing, extra):
        super().__init__(code, msg)
        self.missing = missing
        self.extra = extra


class GuestError(TXWTFError):
    """Raised for guest-account failures (sign-in, merge, removal)."""


class MediaStoreError(TXWTFError):
    """Raised for encrypted media store failures (grants, rotation, access)."""


class CountryRefusedError(TXWTFError):
    """A request or login refused by the country policy.

    ``country`` is the ISO code the client's address resolved to, or ``ZZ``
    when GeoLite2 could not place it.
    """

    def __init__(self, country: str, msg: Optional[str] = None):
        from txwtf.core.codes import ErrorCode

        self.country = country
        super().__init__(ErrorCode.CountryRefused, msg or refusal_message(country))


def refusal_message(country: str) -> str:
    """The one line a refused client is shown."""
    if not country or country == "ZZ":
        return "This server does not accept connections from your location."
    return "This server does not accept connections from your country ({}).".format(
        country
    )
