from enum import IntEnum

SystemLogEventCode = IntEnum(
    "SystemLogEventCode",
    [
        "UserLogin",
        "UserCreate",
        "UserUpdate",
        "UserLogout",
        "SettingChange",
        "DeactivateSession",
        "LaunchSession",
        "GroupCreate",
        "GroupDelete",
        "GroupAddUser",
        "GroupRemoveUser",
        "GroupAddPermission",
        "GroupRemovePermission",
        "GroupUpdateDescription",
        # Background job events
        "StatsJobStarted",
        "StatsJobCompleted",
        "StatsJobFailed",
        "RetentionJobStarted",
        "RetentionJobCompleted",
        "RetentionJobFailed",
        # Generic job events (used by BaseJobManager)
        "JobStarted",
        "JobCompleted",
        "JobFailed",
        # Notification email job events
        "NotificationEmailJobStarted",
        "NotificationEmailJobCompleted",
        "NotificationEmailJobFailed",
        # Quota contract daily-charge job events
        "QuotaContractJobStarted",
        "QuotaContractJobCompleted",
        "QuotaContractJobFailed",
        # Mailbox new-mail poll job events
        "MailboxPollJobStarted",
        "MailboxPollJobCompleted",
        "MailboxPollJobFailed",
        # Email verification events
        "EmailVerificationSent",
        "EmailVerified",
        # Password reset events
        "PasswordResetRequested",
        "PasswordResetCompleted",
        # Welcome email event
        "WelcomeEmailSent",
        # Social post lifecycle events (POST_TYPES feature) — recorded so a
        # gone post can report WHY it is no longer available.
        "SocialPostDeleted",
        "SocialPostExpired",
        # Direct-message lifecycle tombstones (POST_TYPES feature) — recorded
        # before disappearing/deleted DMs are hard-deleted so analytics retain
        # anonymized metadata about message volume and paid-DM revenue.
        "SocialDMExpired",
        "SocialDMDeleted",
        # OIDC provider events. Appended at the end because this enum's numeric
        # values are positional — inserting anywhere else renumbers every code
        # after it and silently reinterprets existing rows.
        #
        # These exist so an incident can be answered from the system log:
        # which application holds a grant for a user, when consent was given or
        # withdrawn, and — critically — when stolen-credential detection fired.
        "OIDCClientRegistered",
        "OIDCConsentGranted",
        "OIDCConsentRevoked",
        # Reserved, deliberately not emitted. Every authorization and every
        # token exchange would write a row, which would swamp the log without
        # answering a question the consent/revocation/theft events do not
        # already answer. They keep their slots rather than being deleted
        # because these values are positional: removing a member renumbers
        # every code after it and silently reinterprets historical rows.
        "OIDCAuthorizationCodeIssued",
        "OIDCTokenIssued",
        "OIDCTokenRefreshed",
        "OIDCTokenRevoked",
        "OIDCCodeReplayDetected",
        "OIDCRefreshReuseDetected",
        "OIDCSessionEnded",
        "OIDCSigningKeyRotated",
        # Client lifecycle beyond registration. Deleting a client or
        # rotating its secret invalidates every credential an RP holds,
        # so both need to be answerable from the log.
        "OIDCClientDeleted",
        "OIDCClientSecretRotated",
        # Metadata edits (redirect URIs, name, scopes). Separate from the two
        # above because this one does NOT invalidate anything -- but changing
        # a redirect URI changes where authorization codes get delivered, so
        # it still has to be answerable from the log.
        "OIDCClientUpdated",
        # Email verification delivery failure (appended to preserve values).
        # Logged INSTEAD of EmailVerificationSent when a verification code was
        # generated and stored but could not be emailed -- SMTP not
        # configured, email disabled, or the send itself failed -- so the log
        # answers "did this user ever actually receive a code?" truthfully.
        "EmailVerificationSendFailed",
        # Opt-in email second factor at login (#16). A challenge is issued
        # only after the password was verified, so "challenged" is the
        # password-correct half of a login and "failed" is a wrong/expired/
        # burned emailed code. A successful second step logs UserLogin.
        "LoginTwoFactorChallenged",
        "LoginTwoFactorFailed",
        # Device Authorization Grant (RFC 8628). A device sign-in is the flow a
        # phishing attempt rides on (the attacker starts it and sends the
        # victim the code), so who approved which client's request, and who
        # refused one, has to be answerable from the log.
        "OIDCDeviceAuthorizationApproved",
        "OIDCDeviceAuthorizationDenied",
        # Call tokens (docs/roadmap/CALLS_AND_GUESTS.md, C1e): a new calls
        # signing key was made, to start signing at its not_before.
        "CallSigningKeyRotated",
        # Guest accounts (docs/roadmap/CALLS_AND_GUESTS.md, C1a): a guest row
        # made for a device key or a hub client, removed by the idle job, or
        # merged into an account on sign-in.
        "GuestCreated",
        "GuestRemoved",
        "GuestMerged",
    ],
)


ErrorCode = IntEnum(
    "ErrorCode",
    [
        "NoError",
        "GenericError",
        "DatabaseIntegrityError",
        "InvalidIdentifier",
        "EmailExists",
        "UsernameExists",
        "InvalidEmail",
        "PasswordMismatch",
        "PasswordTooShort",
        "PasswordTooLong",
        "PasswordMissingDigit",
        "PasswordMissingUpper",
        "PasswordMissingLower",
        "PasswordMissingSymbol",
        "UserDoesNotExist",
        "UserPasswordIncorrect",
        "SettingDoesntExist",
        "UknownSession",
        "UserNull",
        "ExpiredSession",
        "InvalidUser",
        "DisabledUser",
        "DeactivatedSession",
        "InvalidSession",
        "InvalidTokenSignature",
        "InvalidSecret",
        "GroupExists",
        "GroupHasUser",
        "InvalidGroup",
        "GroupMissingUser",
        "AccessDenied",
        "PermissionAlreadySet",
        "PermissionNotSet",
        "BankAccountInvalidAmount",
        "BankAccountDisabled",
        "BankAccountNegativeBalanceDenied",
        "BankAccountNegativeBalanceLimitExceeded",
        "BankAccountNegativeInvalidLimit",
        "BankAccountInvalidName",
        "BankAccountInvalidCurrency",
        "MarketInvalidCurrency",
        "MarketIllegalValue",
        "MarketInvalidOrder",
        "MarketOrderCancelled",
        "MarketNoLiquidity",
        # Loan error codes
        "LoanNotFound",
        "LoanOfferNotFound",
        "LoanOfferExpired",
        "LoanOfferInvalidStatus",
        "LoanInvalidAmount",
        "LoanInvalidRate",
        "LoanInvalidTerm",
        "LoanInvalidCollateral",
        "LoanInsufficientCollateral",
        "LoanInsufficientFunds",
        "LoanInvalidUser",
        "LoanInvalidStatus",
        "LoanAccessDenied",
        "LoanSelfLoan",
        # Social error codes
        "PostNotFound",
        "PostAccessDenied",
        "ConversationNotFound",
        "ConversationAccessDenied",
        "InvalidInput",
        # Social monetization error codes (POST_TYPES feature)
        "PostTipInvalidAmount",
        "PostTipSelfTip",
        "PostTipInsufficientBalance",
        "PostTipAlreadyTipped",
        "PostUnlockInvalidPrice",
        "PostUnlockNotPaid",
        "PostUnlockSelfUnlock",
        "PostUnlockInsufficientBalance",
        "PostUnlockAlreadyUnlocked",
        "PostPromotionInvalidTier",
        "PostPromotionInsufficientBalance",
        "PostPromotionNotAuthor",
        "PostPromotionNotFound",
        "DMUnlockInvalidPrice",
        "DMUnlockNotPaid",
        "DMUnlockSelfUnlock",
        "DMUnlockInsufficientBalance",
        "DMUnlockAlreadyUnlocked",
        "DMMessageNotFound",
        # Invite code error codes
        "InvalidInviteCode",
        "InviteCodeNotFound",
        "InviteCodeExpired",
        "InviteCodeMaxUsesReached",
        "InviteCodeInactive",
        "InviteRequired",
        # Email error codes
        "EmailNotEnabled",
        "EmailVerificationRequired",
        "EmailVerificationInvalid",
        "EmailVerificationExpired",
        "EmailVerificationAttemptsExceeded",
        # Wallet error codes
        "WalletConfigMissing",
        "WalletDisabled",
        "WalletAddressInvalid",
        "WalletMinAmount",
        "WalletMaxAmount",
        "WalletInsufficientBalance",
        "WalletApprovalRequired",
        "Wallet2FARequired",
        "WalletRPCError",
        "WalletFeeOutOfRange",
        # Federation error codes (see docs/roadmap/FEDERATION.md)
        "FederationDisabled",
        "FederationLocalDomainUnset",
        "FederationPeerNotFound",
        "FederationPeerExists",
        "FederationPeerBlocked",
        "FederationPeerSuspended",
        "FederationUntrustedPeer",
        "FederationInvalidSignature",
        "FederationKeyNotFound",
        "FederationInvalidEnvelope",
        "FederationLoopDetected",
        "FederationResourceLimitExceeded",
        # Phase 7 lazy-cache codes (appended to preserve existing values).
        "FederationAuthorityViolation",
        "FederationObjectUnavailable",
        # Phase 9 cross-domain value & swap codes (appended to preserve values).
        "FederationCurrencyUnsupported",
        "FederationTransferLimitExceeded",
        "FederationReserveLimitExceeded",
        "FederationSwapRateUnavailable",
        "FederationTransferNotFound",
        # Phase 11 federated-search code (appended to preserve values).
        "FederationRateLimited",
        # End-to-end encryption (E2EE) key-directory codes (appended to
        # preserve values). See docs/roadmap/E2EE.md.
        "E2EEKeysNotFound",
        "E2EEBundleUnavailable",
        "E2EEInvalidKeyMaterial",
        "E2EEBackupNotFound",
        "E2EEIdentityMismatch",
        # Phase E2 encrypted-DM codes (appended to preserve values).
        "E2EEMessageNotFound",
        "E2EEKeyNotReleased",
        "E2EEConversationNotEncrypted",
        "E2EERecipientKeyMissing",
        # Phase E4 cross-domain (federated) encrypted-DM codes.
        "E2EEFederationDisabled",
        "E2EERemoteRecipientRequired",
        "E2EELocalRecipientRequired",
        "E2EERemoteBundleUnavailable",
        # Encrypted media store codes (appended to preserve values).
        # See docs/roadmap/ENCRYPTED_MEDIA_STORE.md.
        "MediaObjectNotFound",
        "MediaNotEncrypted",
        "MediaAccessDenied",
        "MediaGrantNotFound",
        "MediaGrantExists",
        "MediaSizeLimitExceeded",
        "MediaInvalidInput",
        "MediaVersionConflict",
        # Encrypted media store federation codes (M4; appended to preserve values).
        "MediaFederationDisabled",
        "MediaRemoteGranteeRequired",
        # Outbound email delivery failure (appended to preserve values): an
        # SMTP send was attempted and did not succeed. Distinct from
        # EmailNotEnabled, which means delivery was never attempted because
        # email is not configured / not enabled on this server.
        "EmailSendFailed",
        # Federated authentication / identity brokering (appended to preserve
        # values). See docs/roadmap/FEDERATED_AUTH.md.
        "FederationAuthDisabled",
        "FederationAuthProviderNotFound",
        "FederationAuthProviderExists",
        "FederationAuthStateInvalid",
        "FederationAuthTokenInvalid",
        "FederationAuthIssuerMismatch",
        "FederationAuthProvisioningDenied",
        "FederationAuthUpstreamError",
        "FederationAuthIdentityDisabled",
        # The coin node (or its wallet type) does not offer a wallet operation,
        # e.g. load/unload on Dogecoin Core 1.14 or dumpwallet on a Bitcoin
        # Core descriptor wallet (appended to preserve values).
        "WalletUnsupportedOperation",
        # A login with an unknown username, a wrong password or a shadow
        # account. One code for all three, so the response does not say
        # whether the account exists (appended to preserve values).
        "InvalidCredentials",
        # Multi-device E2EE (appended to preserve values). See
        # docs/roadmap/MULTI_DEVICE_E2EE.md.
        "E2EEDeviceNotFound",
        "E2EEDeviceConflict",
        "E2EEDeviceLimitExceeded",
        # Multi-device E2EE phase S2: account keys, signed device lists and
        # device messages (appended to preserve values).
        "E2EEAccountNotFound",
        "E2EEDeviceListInvalid",
        "E2EEDeviceListStale",
        "E2EEDeviceMessageLimitExceeded",
        # Multi-device E2EE phase S3: a dr-v2 send whose keys don't cover the
        # recipients' devices (appended to preserve values).
        "E2EEDeviceMismatch",
        # Traffic analytics TA6: a request from a country the country policy
        # refuses (appended to preserve values). See
        # docs/roadmap/TRAFFIC_ANALYTICS.md, section 7.
        "CountryRefused",
        # Call tokens, C1e of docs/roadmap/CALLS_AND_GUESTS.md (appended to
        # preserve values): no calls key may sign yet (every one is still
        # before its not_before).
        "CallKeyUnavailable",
        # Guest accounts, C1a of docs/roadmap/CALLS_AND_GUESTS.md (appended to
        # preserve values). GuestNotAllowed: a guest session on a route only an
        # account may use. GuestLoginRefused: a bad, reused or expired
        # challenge or signature. GuestsDisabled: guest sign-in is off here.
        "GuestNotAllowed",
        "GuestLoginRefused",
        "GuestsDisabled",
        # Calls, C1c of docs/roadmap/CALLS_AND_GUESTS.md (appended to preserve
        # values). CallUnavailable: a call refused as a whole, for whatever
        # reason (the caller is never told which). CallFull: past
        # calls.max_members. CallEnded: answering a call that has ended or no
        # longer rings this member. CallBusy: accepting while in another call.
        "CallUnavailable",
        "CallNotFound",
        "CallFull",
        "CallEnded",
        "CallBusy",
        # Bridged conversations (docs/ENCRYPTED_MESSAGING.md, appended to
        # preserve values). E2EEConversationBridged: encrypting a conversation
        # that reaches a Direct Connect hub. E2EEConversationEncrypted: a
        # plaintext message into an end-to-end encrypted conversation.
        # E2EEConversationHasGuest: encrypting a conversation with a guest, or
        # adding a guest to an encrypted group (guests have no /e2ee routes).
        "E2EEConversationBridged",
        "E2EEConversationEncrypted",
        "E2EEConversationHasGuest",
        # FreeIPA and machines (docs/roadmap/FREEIPA_INTEGRATION.md, appended
        # to preserve values). FreeIPADisabled: the integration is off or not
        # configured (503). FreeIPARequestInvalid: a bad machine name, uid,
        # group name or grant. FreeIPAConflict: the name is taken, here or in
        # FreeIPA. FreeIPAObjectNotFound: no such machine, grant, user or
        # mapped group. MachineEnrolled: resetting the enrollment password of
        # an enrolled machine without MachineAdmin.
        "FreeIPADisabled",
        "FreeIPARequestInvalid",
        "FreeIPAConflict",
        "FreeIPAObjectNotFound",
        "MachineEnrolled",
    ],
)


PermissionCodeInfo = {
    "SettingRead": "Read arbitrary settings",
    "SettingReadAsOwner": "Read settings the current user owns",
    "SettingReadAsGroup": "Read settings owned by a user in groups where current user is admin",
    "SettingHas": "Test whether a setting exists",
    "SettingHasAsOwner": "Test whether a setting exists that the current user owns",
    "SettingHasAsGroup": "Test whether a setting exists owned by a user in groups where current user is admin",
    "SettingList": "Read the list of child settings of an arbitrary settings node.",
    "SettingListAsOwner": "Read a list of child settings that the current user owns",
    "SettingListAsGroup": "Read a list of child settings owned by a user in groups where current user is admin",
    "SettingSet": "Set arbitrary settings",
    "SettingsSetAsOwner": "Set a setting if it doesn't exist or if it is owned by the current user",
    "SettingsSetAsGroup": "Set a setting if it doesn't exist or if owned by a user in groups where current user is admin",
    "UserRead": "Read an arbitrary user record",
    "UserReadLimited": "Read an arbitrary user record with limited fields (username, name, avatar)",
    "UserReadSelf": "Read self record as the current user",
    "UserReadAsGroup": "Read a user record for users in groups where current user is admin",
    "UserReadPermissions": "Read an arbitrary user's permission list",
    "UserReadPermissionsSelf": "Read the current user's permission list",
    "UserReadPermissionsAsGroup": "Read a user's permission list for users in groups where current user is admin",
    "UserReadGroups": "Read an arbitrary users list of groups they belong to",
    "UserReadGroupsAsGroup": "Read a user's list of groups for users in groups where current user is admin",
    "UserReadGroupsSelf": "Read current_user's list of groups they belong to",
    "UserWrite": "Write an arbitrary user record",
    "UserWriteSelf": "Write current_user's record",
    "UserWriteAsGroup": "Write a user record for users in groups where current user is admin",
    "GroupsRead": "Read the list of all groups",
    "GroupRead": "Read a particular group if you know the id or name",
    "GroupHas": "Read whether an arbitrary group exists",
    "GroupCreate": "Create new groups",
    "GroupRemove": "Remove arbitrary groups",
    "GroupHasUser": "Test if user is in group",
    "GroupAddUser": "Add user to arbitrary group",
    "GroupAddUserAsGroup": "Add a user to groups where current user is admin",
    "GroupRemoveUser": "Remove user from arbitrary group",
    "GroupRemoveUserAsGroup": "Remove user from groups where current user is admin",
    "GroupAddPermission": "Add permissions to an arbitrary group",
    "GroupRemovePermission": "Remove permissions to an arbitrary group",
    "GroupReadPermissions": "Read permissions of an arbitrary group",
    "GroupReadPermissionsAsGroup": "Read permissions of groups the current user belongs to",
    "GroupReadUsers": "Get users of an arbitrary group",
    "GroupReadUsersAsGroup": "Get users in groups where current user is admin",
    "GroupReadDescription": "Get an abitrary group's description",
    "GroupWriteDescription": "Write an arbitrary group's description",
    "GroupWriteDescriptionAsGroup": "Write group description for groups where current user is admin",
    "AuthorizedSessionDeactivateAny": "ADMIN: deactivate an arbitrary user's session",
    "AuthorizedSessionDeactivateGroup": "Deactivate a session of a user in a group where current user is admin",
    "BankAccountTransfer": "Transfer between arbitrary accounts",
    "BankAccountTransferAsGroup": "Transfer from accounts owned by users in groups where current user is admin",
    "BankAccountTransferAsUser": "Transfer from the current user's account to another account",
    "BankAccountBalance": "Get an arbitrary user's balance",
    "BankAccountBalanceAsGroup": "Get balances from users in groups where current user is admin",
    "BankAccountBalanceAsUser": "Get the current user's balance",
    "BankAccountsCreate": "Create arbitrary bank accounts",
    "BankAccountsCreateAsUser": "Create bank accounts owned by the current user",
    "BankAccountsCreateForAnotherUser": "Create bank accounts and assign to arbitrary users",
    "BankAccountsCreateForAnotherUserInGroup": "Create bank accounts for users in groups where current user is admin",
    "BankAccountsGet": "Get arbitrary bank accounts",
    "BankAccountsAsGroup": "Get accounts for users in groups where current user is admin",
    "BankAccountsAsUser": "Get current user's bank accounts",
    "BankCurrencies": "Get a list of all currencies registered in the system",
    "BankAccountsNumber": "Get the number of accounts in the system",
    "BankAccountsNumberAsGroup": "Get number of accounts for users in groups where current user is admin",
    "BankAccountsNumberAsUser": "Get the number of accounts in the system associated with the current user",
    "BankAccountAllowNegative": "ADMIN: allow a negative balance for an account",
    "BankAccountEnableFlag": "ADMIN: enable or disable an arbitrary account",
    "BankAccountEnableFlagAsGroup": "Enable or disable an account belonging to a user in groups where current user is admin",
    "BankAccountModifyName": "ADMIN: modify an arbitrary account's name",
    "BankAccountModifyNameAsGroup": "Modify an account's name for a user in groups where current user is admin",
    "BankAccountModifyNameAsUser": "Modify the current user's account name",
    "BankAccountGetName": "ADMIN: Get an arbitrary bank account's name",
    "BankAccountGetNameAsGroup": "Get a bank account's name for a user in groups where current user is admin",
    "BankAccountGetNameAsUser": "Get the current user's bank account name",
    "BankCurrencyCreate": "Current user can create a currency",
    "BankCurrencyModifyDescription": "ADMIN: modify an arbitrary currency description",
    "BankCurrencyModifyDescriptionAsGroup": "Modify a currency description owned by a user in groups where current user is admin",
    "BankCurrencyModifyDescriptionAsUser": "Modify a currency description owned by the current user",
    "BankCurrencyGetDescription": "read a currency description",
    "BankCurrencyGetSymbol": "given an arbitrary currency id, return its symbol",
    "BankCurrencyGetDetails": "ADMIN: get detailed currency info including bank liabilities",
    "BankCurrencySetMaxIssuance": "ADMIN: set the maximum amount of currency that can be issued",
    "BankAccountLedgerGet": "ADMIN: get an arbitrary user's ledger",
    "BankAccountLedgerGetAsGroup": "Get ledger for a user in groups where current user is admin",
    "BankAccountLedgerGetAsUser": "Get the current user's ledger",
    "SiteLogoGet": "Get the site logo URL",
    "SiteLogoSet": "ADMIN: Set the site logo URL",
    "SiteLogoSmallGet": "Get the small site logo URL",
    "SiteLogoSmallSet": "ADMIN: Set the small site logo URL",
    "SiteTitleGet": "Get the site title",
    "SiteTitleSet": "ADMIN: Set the site title",
    "SiteDescriptionGet": "Get the site description",
    "SiteDescriptionSet": "ADMIN: Set the site description",
    "SiteAdminGroupGet": "Get the default admin group name",
    "SiteAdminGroupSet": "ADMIN: Set the default admin group name",
    "SiteAdminGroupDescGet": "Get the default admin group description",
    "SiteAdminGroupDescSet": "ADMIN: Set the default admin group description",
    "SiteDefaultAvatarGet": "Get the default avatar URL",
    "SiteDefaultAvatarSet": "ADMIN: Set the default avatar URL",
    "SiteDefaultCardImageGet": "Get the default card image URL",
    "SiteDefaultCardImageSet": "ADMIN: Set the default card image URL",
    "SiteDefaultHeaderImageGet": "Get the default header image URL",
    "SiteDefaultHeaderImageSet": "ADMIN: Set the default header image URL",
    "SitePasswordSpecialSymbolsGet": "Get the password special symbols",
    "SitePasswordSpecialSymbolsSet": "ADMIN: Set the password special symbols",
    "SitePasswordMinLengthGet": "Get the minimum password length",
    "SitePasswordMinLengthSet": "ADMIN: Set the minimum password length",
    "SitePasswordMaxLengthGet": "Get the maximum password length",
    "SitePasswordMaxLengthSet": "ADMIN: Set the maximum password length",
    "SitePasswordSpecialSymbolsEnabledGet": "Get whether password special symbols are required",
    "SitePasswordSpecialSymbolsEnabledSet": "ADMIN: Set whether password special symbols are required",
    "SitePasswordMinLengthEnabledGet": "Get whether minimum password length is enforced",
    "SitePasswordMinLengthEnabledSet": "ADMIN: Set whether minimum password length is enforced",
    "SitePasswordMaxLengthEnabledGet": "Get whether maximum password length is enforced",
    "SitePasswordMaxLengthEnabledSet": "ADMIN: Set whether maximum password length is enforced",
    "SitePasswordDigitEnabledGet": "Get whether password digit is required",
    "SitePasswordDigitEnabledSet": "ADMIN: Set whether password digit is required",
    "SitePasswordUpperEnabledGet": "Get whether password uppercase is required",
    "SitePasswordUpperEnabledSet": "ADMIN: Set whether password uppercase is required",
    "SitePasswordLowerEnabledGet": "Get whether password lowercase is required",
    "SitePasswordLowerEnabledSet": "ADMIN: Set whether password lowercase is required",
    "SiteDefaultUserGroupGet": "Get the default user group name",
    "SiteDefaultUserGroupSet": "ADMIN: Set the default user group name",
    "SiteDefaultUserGroupDescGet": "Get the default user group description",
    "SiteDefaultUserGroupDescSet": "ADMIN: Set the default user group description",
    "SiteEmailValidateDeliverabilityGet": "Get whether email deliverability validation is enabled",
    "SiteEmailValidateDeliverabilitySet": "ADMIN: Set whether email deliverability validation is enabled",
    "SiteTimezoneGet": "Get the system timezone setting",
    "SiteTimezoneSet": "ADMIN: Set the system timezone setting",
    "SiteSettingGet": "Get an arbitrary site setting",
    "SiteSettingSet": "ADMIN: Set an arbitrary site setting",
    "SystemLogRead": "ADMIN: Read all system log events",
    "SystemLogReadSelf": "Read own user's system log events",
    "UserListRead": "ADMIN: Read paginated list of all users with filters",
    "UserListReadAsGroup": "Read paginated list of users in shared groups",
    # Market/Order permissions
    "MarketOrderGet": "ADMIN: Get arbitrary user's orders",
    "MarketOrderGetAsGroup": "Get orders for users in groups where current user is admin",
    "MarketOrderGetAsUser": "Get current user's orders",
    "MarketOrderCreate": "ADMIN: Create orders for arbitrary accounts",
    "MarketOrderCreateAsGroup": "Create orders for users in groups where current user is admin",
    "MarketOrderCreateAsUser": "Create orders for current user's accounts",
    "MarketOrderCancel": "ADMIN: Cancel arbitrary orders",
    "MarketOrderCancelAsGroup": "Cancel orders for users in groups where current user is admin",
    "MarketOrderCancelAsUser": "Cancel current user's orders",
    "MarketOrderBookGet": "View order book for any trading pair",
    "MarketExchangeLogGet": "ADMIN: View all exchange logs/trade history",
    "MarketExchangeLogGetAsGroup": "View exchange logs for users in groups where current user is admin",
    "MarketExchangeLogGetAsUser": "View exchange logs involving current user's accounts",
    "MarketTradingPairsGet": "View list of trading pairs",
    "MarketLastPriceGet": "Get last price for a trading pair",
    # Loan offer permissions
    "LoanOfferCreate": "ADMIN: Create loan offers for arbitrary users",
    "LoanOfferCreateAsUser": "Create loan offers as the current user (lender)",
    "LoanOfferCancel": "ADMIN: Cancel any loan offer",
    "LoanOfferCancelAsUser": "Cancel own loan offers",
    "LoanOfferList": "ADMIN: List all loan offers",
    "LoanOfferListAsUser": "List available loan offers (open offers)",
    "LoanAcceptOffer": "ADMIN: Accept loan offers for arbitrary users",
    "LoanAcceptOfferAsUser": "Accept a loan offer as the current user (borrower)",
    # Loan permissions
    "LoanGet": "ADMIN: Get any loan details",
    "LoanGetAsGroup": "Get loan details for users in groups where current user is admin",
    "LoanGetAsUser": "Get own loan details (as borrower or lender)",
    "LoanList": "ADMIN: List all loans",
    "LoanListAsGroup": "List loans for users in groups where current user is admin",
    "LoanListAsUser": "List own loans (as borrower or lender)",
    "LoanMakePayment": "ADMIN: Make payment on any loan",
    "LoanMakePaymentAsUser": "Make payment on own loan (borrower)",
    "LoanForgive": "ADMIN: Forgive any loan",
    "LoanForgiveAsUser": "Forgive own loan (as lender)",
    "LoanProcessDefaults": "ADMIN: Process loan defaults",
    "LoanSummaryGet": "ADMIN: Get summary for any loan",
    "LoanSummaryGetAsUser": "Get summary for own loans",
    # Statistics permissions
    "StatsExchangeView": "View exchange statistics (trade volume, counts, etc.)",
    "StatsTransferView": "View transfer statistics (transfer volume over time)",
    "StatsApiView": "View API statistics (request counts, hosts, performance)",
    "StatsUserView": "View user statistics (login activity, user activity)",
    "StatsJobView": "ADMIN: View statistics background job status",
    "StatsJobManage": "ADMIN: Manage statistics background job (enable/disable, config)",
    # Data retention permissions
    "DataRetentionGet": "ADMIN: View data retention policy settings",
    "DataRetentionSet": "ADMIN: Modify data retention policy settings",
    "DataRetentionExport": "ADMIN: Export data for archival before retention cleanup",
    "DataRetentionPurge": "ADMIN: Manually trigger data retention purge",
    "RetentionJobView": "ADMIN: View data retention background job status",
    "RetentionJobManage": "ADMIN: Manage data retention background job (enable/disable, config)",
    # Content retention (local public posts/media + per-peer federated flows).
    # See docs/DATA_RETENTION.md.
    "ContentRetentionGet": "ADMIN: View local + per-peer content retention policy",
    "ContentRetentionSet": "ADMIN: Modify local + per-peer content retention policy",
    "ContentRetentionGetSelf": "View the current user's private content retention policy",
    "ContentRetentionSetSelf": "Modify the current user's private content retention policy",
    # Event reading permissions
    "EventsReadAll": "ADMIN: Subscribe to all event channels",
    "EventsReadSystem": "Subscribe to system event channels",
    "EventsReadUser": "ADMIN: Subscribe to any user's event channels",
    "EventsReadGroup": "Subscribe to group event channels for groups user is admin of",
    "EventsReadBank": "ADMIN: Subscribe to any user's bank event channels",
    "EventsReadMarket": "Subscribe to market event channels",
    "EventsReadLoan": "ADMIN: Subscribe to any user's loan event channels",
    "EventsReadAdmin": "ADMIN: Subscribe to admin-only event channels",
    # Event publishing permissions
    "EventsPublishSystem": "ADMIN: Publish to system event channels",
    "EventsPublishPublic": "Publish to public event channels",
    "EventsPublishAdmin": "ADMIN: Publish to admin event channels",
    # User stream permissions
    "StreamCreate": "Create user-owned streams",
    "StreamCreatePublic": "Create public streams anyone can subscribe to",
    "StreamDelete": "Delete own streams",
    "StreamDeleteAny": "ADMIN: Delete any stream",
    "StreamInvite": "Invite users to own streams",
    "StreamInviteAsGroup": "Invite users to streams owned by group members",
    "StreamKick": "Remove users from own streams",
    "StreamKickAsGroup": "Remove users from streams owned by group members",
    "StreamPublish": "Publish to own streams",
    "StreamPublishAsGroup": "Publish to streams owned by group members",
    "StreamPublishAny": "ADMIN: Publish to any stream",
    "StreamSubscribe": "Subscribe to streams user has been invited to",
    "StreamSubscribePublic": "Subscribe to public streams",
    "StreamRead": "Read from own streams",
    "StreamReadAsGroup": "Read from streams owned by group members",
    "StreamReadAny": "ADMIN: Read from any stream",
    "StreamManage": "Manage own stream settings (name, description)",
    "StreamManageAsGroup": "Manage streams owned by group members",
    "StreamManageAny": "ADMIN: Manage any stream settings",
    "StreamTransferOwnership": "Transfer ownership of own streams",
    "StreamTransferOwnershipAny": "ADMIN: Transfer ownership of any stream",
    # Notification permissions
    "NotificationRead": "ADMIN: Read any user's notifications",
    "NotificationReadAsUser": "Read own notifications",
    "NotificationMarkViewed": "ADMIN: Mark any user's notifications as viewed",
    "NotificationMarkViewedAsUser": "Mark own notifications as viewed",
    "NotificationDelete": "ADMIN: Delete any user's notifications",
    "NotificationDeleteAsUser": "Delete own notifications",
    # Email settings permissions
    "EmailSettingsGet": "ADMIN: View email server settings (SMTP/IMAP)",
    "EmailSettingsSet": "ADMIN: Configure email server settings (SMTP/IMAP)",
    "EmailTestConnection": "ADMIN: Test email server connections",
    # Email verification permissions
    "EmailVerificationSend": "ADMIN: Send email verification for any user",
    "EmailVerificationSendSelf": "Send email verification for own account",
    "EmailVerificationVerify": "ADMIN: Verify email for any user",
    "EmailVerificationVerifySelf": "Verify own email address",
    # Notification email job permissions
    "NotificationEmailJobView": "ADMIN: View notification email job status",
    "NotificationEmailJobManage": "ADMIN: Manage notification email job (enable/disable, config)",
    # Wallet permissions
    "WalletDepositAddressGet": "Get deposit addresses for own account",
    "WalletDepositAddressGetAny": "ADMIN: Get deposit addresses for any user",
    "WalletDepositHistoryGet": "View own deposit history",
    "WalletDepositHistoryGetAny": "ADMIN: View any user's deposit history",
    "WalletWithdrawalCreate": "Create withdrawal requests from own accounts",
    "WalletWithdrawalCancel": "Cancel own pending withdrawals",
    "WalletWithdrawalHistoryGet": "View own withdrawal history",
    "WalletWithdrawalHistoryGetAny": "ADMIN: View any user's withdrawal history",
    "WalletWithdrawalApprove": "ADMIN: Approve pending withdrawals",
    "WalletWithdrawalReject": "ADMIN: Reject pending withdrawals",
    "WalletSettingsGet": "View own wallet settings",
    "WalletSettingsSet": "Modify own wallet settings",
    "WalletSettingsGetAny": "ADMIN: View any user's wallet settings",
    "WalletSettingsSetAny": "ADMIN: Modify any user's wallet settings",
    "WalletAdminStatus": "ADMIN: View wallet daemon status",
    "WalletAdminLoadUnload": "ADMIN: Load/unload wallet files",
    "WalletAdminExportImport": "ADMIN: Export/import wallet keys",
    "WalletAdminConfig": "ADMIN: Modify wallet configuration",
    # Email configuration for wallet features
    "EmailConfigGet": "ADMIN: View wallet email configuration",
    "EmailConfigSet": "ADMIN: Modify wallet email configuration",
    "EmailTestSend": "ADMIN: Send wallet-related test emails",
    # Social media permissions - Posts
    "SocialPostCreate": "ADMIN: Create posts for any user",
    "SocialPostCreateAsUser": "Create posts as the current user",
    "SocialPostRead": "ADMIN: Read any post regardless of visibility",
    "SocialPostReadAsUser": "Read posts visible to the current user",
    "SocialPostUpdate": "ADMIN: Update any post",
    "SocialPostUpdateAsUser": "Update own posts",
    "SocialPostDelete": "ADMIN: Delete any post",
    "SocialPostDeleteAsUser": "Delete own posts",
    # Social media permissions - Reactions
    "SocialReactionCreate": "ADMIN: Add reactions for any user",
    "SocialReactionCreateAsUser": "Add reactions as the current user",
    "SocialReactionDelete": "ADMIN: Remove any reaction",
    "SocialReactionDeleteAsUser": "Remove own reactions",
    "SocialReactionRead": "ADMIN: View all reactions",
    "SocialReactionReadAsUser": "View reactions on posts visible to current user",
    # Social media permissions - Follows
    "SocialFollowCreate": "ADMIN: Create follow relationships for any user",
    "SocialFollowCreateAsUser": "Follow users as the current user",
    "SocialFollowDelete": "ADMIN: Remove any follow relationship",
    "SocialFollowDeleteAsUser": "Unfollow users as the current user",
    "SocialFollowRead": "ADMIN: View all follow relationships",
    "SocialFollowReadAsUser": "View own followers and following lists",
    # Social media permissions - Timelines
    "SocialTimelineRead": "ADMIN: Read any user's timeline",
    "SocialTimelineReadAsUser": "Read own home timeline and public timelines",
    "SocialTimelineUserRead": "ADMIN: Read any user's profile timeline",
    "SocialTimelineUserReadAsUser": "Read profile timelines (respecting visibility)",
    # Social media permissions - Direct Messages
    "SocialDMSend": "ADMIN: Send direct messages for any user",
    "SocialDMSendAsUser": "Send direct messages as the current user",
    "SocialDMRead": "ADMIN: Read any direct message conversations",
    "SocialDMReadAsUser": "Read own direct message conversations",
    "SocialDMDelete": "ADMIN: Delete any direct messages",
    "SocialDMDeleteAsUser": "Delete own direct messages",
    "SocialConversationCreate": "ADMIN: Create conversations for any user",
    "SocialConversationCreateAsUser": "Create conversations as the current user",
    # Social media permissions - File attachments
    "SocialFileUpload": "ADMIN: Upload files for any user",
    "SocialFileUploadAsUser": "Upload files as the current user",
    "SocialFileRead": "ADMIN: Read any uploaded file",
    "SocialFileReadAsUser": "Read own uploaded files and files attached to visible posts",
    "SocialFileDelete": "ADMIN: Delete any uploaded file",
    "SocialFileDeleteAsUser": "Delete own uploaded files",
    # Social media permissions - Global/Group attachments
    "SocialFileSetGlobal": "ADMIN: Mark files as globally available to all users",
    "SocialFileSetGroupSharing": "Share files with groups the current user is admin of",
    "SocialFileReadGlobal": "Access globally shared files",
    "SocialFileReadGroupShared": "Access files shared with user's groups",
    # Social media permissions - Hashtags
    "SocialHashtagRead": "View trending hashtags and hashtag timelines",
    # Invite code permissions
    "InviteCodeCreate": "Create invite codes for own use",
    "InviteCodeRead": "Read own invite codes and their usage",
    "InviteCodeInvalidate": "Invalidate/deactivate own invite codes",
    "InviteCodeAdmin": "ADMIN: Manage all invite codes",
    "InviteOnlyModeSet": "ADMIN: Enable/disable invite-only registration mode",
    # Mail (Mail-in-a-Box backed mailboxes/aliases) permissions
    "MailAccountListOwn": "List the current user's email addresses (mailboxes/aliases)",
    "MailAccountListAll": "ADMIN: List all email addresses across the system",
    "MailAccountCreateOwn": "Provision additional email addresses for the current user",
    "MailAccountCreateAny": "ADMIN: Provision an email address for any user",
    "MailAccountUpdateOwn": "Update the current user's email addresses (rotate password, set quota request)",
    "MailAccountUpdateAny": "ADMIN: Update any email address (suspend/resume, change quota)",
    "MailAccountDeleteOwn": "Delete the current user's email addresses",
    "MailAccountDeleteAny": "ADMIN: Delete any email address",
    "MailMessageRead": "Read messages from a mailbox the current user owns",
    "MailMessageSend": "Send messages from a mailbox the current user owns",
    "MailAliasManage": "ADMIN: Manage email aliases (create/delete/forward targets)",
    "MailMiabAdmin": "ADMIN: Manage Mail-in-a-Box configuration and run sync/reconcile",
    # Billing (scrip / quota contracts / Square payments) permissions
    "BillingScripBalanceGet": "Get the current user's scrip balance and runway",
    "BillingSkuList": "List enabled SKUs (scrip packs and quota plans)",
    "BillingOrderCreate": "Create a scrip-pack purchase order for the current user",
    "BillingOrderPay": "Submit a Square payment source for the current user's order",
    "BillingContractList": "List the current user's quota contracts",
    "BillingContractCreate": "Create a quota contract for the current user",
    "BillingContractCancel": "Cancel one of the current user's quota contracts",
    "BillingContractResume": "Resume one of the current user's lapsed quota contracts",
    "BillingAdmin": "ADMIN: Manage SKUs, scrip pricing, refunds, force-cancel/charge contracts",
    # Mailbox marketplace (limit-order-style scrip-priced listings/bids)
    "MailboxListingCreate": "Create a scrip-priced listing to sell one of the current user's mailboxes",
    "MailboxListingCancel": "Cancel one of the current user's open mailbox listings",
    "MailboxListingBuy": "Buy a mailbox listing for scrip (immediate fill)",
    "MailboxListingList": "Browse open mailbox listings",
    "MailboxBidCreate": "Place a scrip-priced bid for a mailbox (escrows scrip)",
    "MailboxBidCancel": "Cancel one of the current user's open mailbox bids and reclaim escrowed scrip",
    "MailboxBidList": "Browse open mailbox bids",
    "MailboxMarketAdmin": "ADMIN: Force-cancel any listing or bid; manage marketplace settings",
    "MailAccountResetOwn": "Reset (purge all messages of) one of the current user's mailboxes without cancelling its quota contract",
    "MailAccountResetAny": "ADMIN: Reset (purge all messages of) any mailbox without cancelling its quota contract",
    "MailAccountExportOwn": "Export (download a tar archive of) the messages in one of the current user's mailboxes",
    "MailAccountRestoreOwn": "Restore (upload a tar archive into) one of the current user's mailboxes via IMAP APPEND",
    "MailAliasManageOwn": "Create/delete forwarding aliases on the current user's own mailboxes (SCRIP-charged)",
    "MailQuotaUpgradeOwn": "Purchase additional storage quota for the current user's own mailboxes (SCRIP-charged)",
    # Social media permissions - Tipping (POST_TYPES feature)
    "SocialTipCreate": "ADMIN: Send tips on behalf of any user",
    "SocialTipCreateAsUser": "Send scrip tips as the current user",
    "SocialTipReadAsUser": "View tips on posts visible to the current user",
    # Social media permissions - Paid/locked posts (POST_TYPES feature)
    "SocialUnlockCreate": "ADMIN: Unlock paid posts on behalf of any user",
    "SocialUnlockCreateAsUser": "Pay to unlock paid posts as the current user",
    "SocialUnlockReadAsUser": "View unlock status of posts visible to the current user",
    # Social media permissions - Paid promotions (POST_TYPES feature)
    "SocialPromoteCreate": "ADMIN: Promote posts on behalf of any user",
    "SocialPromoteCreateAsUser": "Pay to promote the current user's own posts",
    "SocialPromoteReadAsUser": "View promotion stats of the current user's own posts",
    # Social media permissions - Post analytics (POST_TYPES feature)
    "SocialAnalyticsReadAsUser": "View analytics/revenue for the current user's own posts and author dashboard",
    # Social media permissions - Paid/locked DMs (POST_TYPES feature)
    "SocialDMUnlockCreate": "ADMIN: Unlock paid direct messages on behalf of any user",
    "SocialDMUnlockCreateAsUser": "Pay to unlock paid direct messages as the current user",
    "SocialDMUnlockReadAsUser": "View unlock status of direct messages visible to the current user",
    # Social media permissions - DM reactions (POST_TYPES feature)
    "SocialDMReactionCreate": "ADMIN: Add direct message reactions on behalf of any user",
    "SocialDMReactionCreateAsUser": "Add reactions to direct messages as the current user",
    "SocialDMReactionDelete": "ADMIN: Remove direct message reactions on behalf of any user",
    "SocialDMReactionDeleteAsUser": "Remove the current user's own direct message reactions",
    "SocialDMReactionReadAsUser": "View reactions on direct messages visible to the current user",
    # Social media permissions - DM group chat management (POST_TYPES feature)
    "SocialConversationManage": "ADMIN: Manage group conversation membership/roles on behalf of any user",
    "SocialConversationManageAsUser": "Manage group conversations the current user owns or administers",
    # Account monetization & revenue sharing (POST_TYPES feature 16)
    "MonetizationAdmin": "ADMIN: Manage account monetization status, defaults, and trigger payout cycles",
    "SocialMonetizationReadAsUser": "View the current user's own monetization status, engagement score, and payouts",
    # Federation web-of-trust & peer management (FEDERATION.md, Phase 8)
    "FederationAdmin": "ADMIN: Manage federation settings, peers, trust, and probes",
    # Encrypted media store (ENCRYPTED_MEDIA_STORE.md).
    "MediaStoreUploadAsUser": "Upload encrypted media objects as the current user",
    "MediaStoreGrantAsUser": "Grant/revoke access to the current user's encrypted media",
    "MediaStoreReadAsUser": "Fetch encrypted media ciphertext and own wrapped key for objects granted to the current user",
    "OIDCClientAdmin": "ADMIN: Register, inspect, rotate and delete OIDC relying-party clients",
    # Country policy (docs/roadmap/TRAFFIC_ANALYTICS.md, section 7). Holding
    # TrafficCountryPolicyExempt exempts an account from the policy; the admin
    # group holds it like every other code.
    "TrafficCountryPolicyGet": "ADMIN: View the country deny/allow policy",
    "TrafficCountryPolicySet": "ADMIN: Change the country deny/allow policy",
    "TrafficCountryPolicyExempt": "ADMIN: Exempt from the country deny/allow policy",
    # Traffic analytics admin API (TRAFFIC_ANALYTICS.md, section 4): live
    # figures, series and top-N tables under /admin/traffic/.
    "StatsTrafficView": "View traffic analytics (live rates, series, top countries and groups)",
    # Public traffic figures (TRAFFIC_ANALYTICS.md, section 8): what
    # /stats/public shows, under /admin/traffic/public.
    "TrafficPublicStatsGet": "ADMIN: View what the public traffic figures show",
    "TrafficPublicStatsSet": "ADMIN: Turn the public traffic figures off or on, or hide sections",
    # Guest accounts (CALLS_AND_GUESTS.md, C1a): sign a sublevels hub's NMDC
    # client in as a guest by its relay client id (POST /guest/login/hub).
    # Meant for the hub's own service account on its embedded TX.WTF.
    "GuestLoginAsHub": "ADMIN: Sign a hub's client in as a guest (POST /guest/login/hub)",
    # Calls and guests settings (CALLS_AND_GUESTS.md, C1d): calls.* and
    # guests.* under /admin/calls/settings.
    "CallSettingsGet": "ADMIN: View the calls and guest settings",
    "CallSettingsSet": "ADMIN: Change the calls and guest settings",
    # FreeIPA (FREEIPA_INTEGRATION.md, D5): the integration's settings, sync
    # state, group mapping and account links under /admin/freeipa.
    "FreeIPAAdmin": "ADMIN: Configure the FreeIPA integration, view and run its sync, map groups and link accounts",
    # Machines (D7): register a machine as a FreeIPA host, get its enrollment
    # password, and grant or revoke access to machines you own. No group holds
    # it by default; an admin grants it to the groups that may have machines.
    "MachineOwn": "Register machines and manage access to the machines you own",
    "MachineAdmin": "ADMIN: List and manage every machine and its access grants",
    # SSH public keys on a user's profile (D7), pushed to FreeIPA.
    "SSHKeyManageSelf": "Add, list and remove your own SSH public keys",
    "SSHKeyAdmin": "ADMIN: List and remove any user's SSH public keys",
    "NUM_CODES": "INTERNAL: Sentinel value representing the count of valid codes. DO NOT USE as a permission.",
}


PermissionCodeNames = [key for key, _ in PermissionCodeInfo.items()]


PermissionCode = IntEnum(
    "PermissionCode",
    PermissionCodeNames,
)


from enum import IntEnum


class PermissionGroups:
    admin = tuple(range(1, PermissionCode.NUM_CODES))
    bank_admin = (
        PermissionCode.BankAccountsCreate,
        PermissionCode.BankCurrencyCreate,
        PermissionCode.BankAccountTransfer,
        PermissionCode.BankAccountAllowNegative,
        PermissionCode.BankAccountBalance,
        PermissionCode.BankAccountEnableFlag,
        PermissionCode.BankAccountModifyName,
        PermissionCode.BankAccountGetName,
        PermissionCode.BankCurrencyModifyDescription,
        PermissionCode.BankCurrencyGetDescription,
        PermissionCode.BankAccountsGet,
        PermissionCode.BankCurrencies,
        PermissionCode.BankAccountTransferAsUser,
        PermissionCode.BankAccountBalanceAsUser,
        PermissionCode.BankAccountModifyNameAsUser,
        PermissionCode.BankAccountGetNameAsUser,
        PermissionCode.BankAccountsAsUser,
        PermissionCode.BankAccountLedgerGetAsUser,
        PermissionCode.BankAccountLedgerGet,
        PermissionCode.BankCurrencyModifyDescriptionAsUser,
        # Market/Order permissions (full access)
        PermissionCode.MarketOrderGet,
        PermissionCode.MarketOrderGetAsGroup,
        PermissionCode.MarketOrderGetAsUser,
        PermissionCode.MarketOrderCreate,
        PermissionCode.MarketOrderCreateAsUser,
        PermissionCode.MarketOrderCancel,
        PermissionCode.MarketOrderCancelAsGroup,
        PermissionCode.MarketOrderCancelAsUser,
        PermissionCode.MarketOrderBookGet,
        PermissionCode.MarketExchangeLogGet,
        PermissionCode.MarketExchangeLogGetAsUser,
        PermissionCode.MarketTradingPairsGet,
        PermissionCode.MarketLastPriceGet,
        # Loan permissions (full access)
        PermissionCode.LoanOfferCreate,
        PermissionCode.LoanOfferCreateAsUser,
        PermissionCode.LoanOfferCancel,
        PermissionCode.LoanOfferCancelAsUser,
        PermissionCode.LoanOfferList,
        PermissionCode.LoanOfferListAsUser,
        PermissionCode.LoanAcceptOffer,
        PermissionCode.LoanAcceptOfferAsUser,
        PermissionCode.LoanGet,
        PermissionCode.LoanGetAsGroup,
        PermissionCode.LoanGetAsUser,
        PermissionCode.LoanList,
        PermissionCode.LoanListAsGroup,
        PermissionCode.LoanListAsUser,
        PermissionCode.LoanMakePayment,
        PermissionCode.LoanMakePaymentAsUser,
        PermissionCode.LoanForgive,
        PermissionCode.LoanForgiveAsUser,
        PermissionCode.LoanProcessDefaults,
        PermissionCode.LoanSummaryGet,
        PermissionCode.LoanSummaryGetAsUser,
        # User read limited (for viewing lender/borrower usernames in offers)
        PermissionCode.UserReadLimited,
    )
    group_admin = (
        # Group management permissions focused on shared group contexts (AsGroup variants)
        PermissionCode.GroupAddUserAsGroup,
        PermissionCode.GroupRemoveUserAsGroup,
        PermissionCode.GroupReadUsersAsGroup,
        PermissionCode.GroupWriteDescriptionAsGroup,
        PermissionCode.AuthorizedSessionDeactivateGroup,
        # User management within group
        PermissionCode.UserReadAsGroup,
        PermissionCode.UserReadPermissionsAsGroup,
        PermissionCode.UserReadGroupsAsGroup,
        PermissionCode.UserWriteAsGroup,
        # Settings within group
        PermissionCode.SettingReadAsGroup,
        PermissionCode.SettingHasAsGroup,
        PermissionCode.SettingListAsGroup,
        PermissionCode.SettingsSetAsGroup,
        # Bank-related within group
        PermissionCode.BankAccountTransferAsGroup,
        PermissionCode.BankAccountBalanceAsGroup,
        PermissionCode.BankAccountsAsGroup,
        PermissionCode.BankAccountsNumberAsGroup,
        PermissionCode.BankAccountEnableFlagAsGroup,
        PermissionCode.BankAccountModifyNameAsGroup,
        PermissionCode.BankAccountGetNameAsGroup,
        PermissionCode.BankCurrencyModifyDescriptionAsGroup,
        PermissionCode.BankAccountLedgerGetAsGroup,
        PermissionCode.BankAccountsCreateForAnotherUserInGroup,
        # Market/Order permissions for group admins
        PermissionCode.MarketOrderGetAsGroup,
        PermissionCode.MarketOrderGetAsUser,
        PermissionCode.MarketOrderCreateAsUser,
        PermissionCode.MarketOrderCancelAsGroup,
        PermissionCode.MarketOrderCancelAsUser,
        PermissionCode.MarketOrderBookGet,
        PermissionCode.MarketExchangeLogGetAsGroup,
        PermissionCode.MarketExchangeLogGetAsUser,
        PermissionCode.MarketTradingPairsGet,
        PermissionCode.MarketLastPriceGet,
        # Loan permissions for group admins
        PermissionCode.LoanOfferCreateAsUser,
        PermissionCode.LoanOfferCancelAsUser,
        PermissionCode.LoanOfferListAsUser,
        PermissionCode.LoanAcceptOfferAsUser,
        PermissionCode.LoanGetAsGroup,
        PermissionCode.LoanGetAsUser,
        PermissionCode.LoanListAsGroup,
        PermissionCode.LoanListAsUser,
        PermissionCode.LoanMakePaymentAsUser,
        PermissionCode.LoanForgiveAsUser,
        PermissionCode.LoanSummaryGetAsUser,
        # Include basic group read permissions that align with group admin needs
        PermissionCode.GroupsRead,
        PermissionCode.GroupRead,
        PermissionCode.GroupHas,
        PermissionCode.GroupReadDescription,
        PermissionCode.GroupHasUser,
        # File sharing permissions for group admins
        PermissionCode.SocialFileSetGroupSharing,
    )
    user = (
        # Self/owner-focused permissions for settings
        PermissionCode.SettingReadAsOwner,
        PermissionCode.SettingHasAsOwner,
        PermissionCode.SettingListAsOwner,
        PermissionCode.SettingsSetAsOwner,
        # Self-focused user permissions
        PermissionCode.UserReadSelf,
        PermissionCode.UserReadPermissionsSelf,
        PermissionCode.UserReadGroupsSelf,
        PermissionCode.UserWriteSelf,
        # Basic group read permissions (e.g., to view own groups or known groups)
        PermissionCode.GroupRead,
        PermissionCode.GroupReadDescription,
        PermissionCode.GroupReadUsersAsGroup,  # Can see members of groups you belong to
        PermissionCode.GroupReadPermissionsAsGroup,  # Can see permissions of groups you belong to
        # Self-focused bank permissions
        PermissionCode.BankAccountsCreateAsUser,
        PermissionCode.BankAccountTransferAsUser,
        PermissionCode.BankAccountBalanceAsUser,
        PermissionCode.BankAccountsAsUser,
        PermissionCode.BankAccountsNumberAsUser,
        PermissionCode.BankAccountModifyNameAsUser,
        PermissionCode.BankAccountGetNameAsUser,
        PermissionCode.BankAccountLedgerGetAsUser,
        PermissionCode.BankCurrencyModifyDescriptionAsUser,
        # General bank read permissions (system-wide, non-sensitive)
        PermissionCode.BankCurrencies,
        PermissionCode.BankCurrencyGetDescription,
        PermissionCode.BankCurrencyGetSymbol,
        # Site logo read permissions (public read)
        PermissionCode.SiteLogoGet,
        PermissionCode.SiteLogoSmallGet,
        # Site title/description read permissions (public read)
        PermissionCode.SiteTitleGet,
        PermissionCode.SiteDescriptionGet,
        # Timezone read permission (public read)
        PermissionCode.SiteTimezoneGet,
        # System log (own events only)
        PermissionCode.SystemLogReadSelf,
        # User list (only users in shared groups)
        PermissionCode.UserListReadAsGroup,
        # Market/Order permissions (own user only)
        PermissionCode.MarketOrderGetAsUser,
        PermissionCode.MarketOrderCreateAsUser,
        PermissionCode.MarketOrderCancelAsUser,
        PermissionCode.MarketOrderBookGet,
        PermissionCode.MarketExchangeLogGetAsUser,
        PermissionCode.MarketTradingPairsGet,
        PermissionCode.MarketLastPriceGet,
        # Loan permissions (own user only)
        PermissionCode.LoanOfferCreateAsUser,
        PermissionCode.LoanOfferCancelAsUser,
        PermissionCode.LoanOfferListAsUser,
        PermissionCode.LoanAcceptOfferAsUser,
        PermissionCode.LoanGetAsUser,
        PermissionCode.LoanListAsUser,
        PermissionCode.LoanMakePaymentAsUser,
        PermissionCode.LoanForgiveAsUser,
        PermissionCode.LoanSummaryGetAsUser,
        # Stream permissions (own streams)
        PermissionCode.StreamCreate,
        PermissionCode.StreamDelete,
        PermissionCode.StreamInvite,
        PermissionCode.StreamKick,
        PermissionCode.StreamPublish,
        PermissionCode.StreamSubscribe,
        PermissionCode.StreamSubscribePublic,
        PermissionCode.StreamRead,
        PermissionCode.StreamManage,
        PermissionCode.StreamTransferOwnership,
        # Market events (public)
        PermissionCode.EventsReadMarket,
        # Notification permissions (own notifications)
        PermissionCode.NotificationReadAsUser,
        PermissionCode.NotificationMarkViewedAsUser,
        PermissionCode.NotificationDeleteAsUser,
        # Email verification (own account)
        PermissionCode.EmailVerificationSendSelf,
        PermissionCode.EmailVerificationVerifySelf,
        # Social media permissions (own user)
        PermissionCode.SocialPostCreateAsUser,
        PermissionCode.SocialPostReadAsUser,
        PermissionCode.SocialPostUpdateAsUser,
        PermissionCode.SocialPostDeleteAsUser,
        PermissionCode.SocialReactionCreateAsUser,
        PermissionCode.SocialReactionDeleteAsUser,
        PermissionCode.SocialReactionReadAsUser,
        PermissionCode.SocialTipCreateAsUser,
        PermissionCode.SocialTipReadAsUser,
        PermissionCode.SocialUnlockCreateAsUser,
        PermissionCode.SocialUnlockReadAsUser,
        PermissionCode.SocialPromoteCreateAsUser,
        PermissionCode.SocialPromoteReadAsUser,
        PermissionCode.SocialAnalyticsReadAsUser,
        PermissionCode.SocialFollowCreateAsUser,
        PermissionCode.SocialFollowDeleteAsUser,
        PermissionCode.SocialFollowReadAsUser,
        PermissionCode.SocialTimelineReadAsUser,
        PermissionCode.SocialTimelineUserReadAsUser,
        PermissionCode.SocialDMSendAsUser,
        PermissionCode.SocialDMReadAsUser,
        PermissionCode.SocialDMDeleteAsUser,
        PermissionCode.SocialDMUnlockCreateAsUser,
        PermissionCode.SocialDMUnlockReadAsUser,
        PermissionCode.SocialDMReactionCreateAsUser,
        PermissionCode.SocialDMReactionDeleteAsUser,
        PermissionCode.SocialDMReactionReadAsUser,
        PermissionCode.SocialConversationManageAsUser,
        PermissionCode.SocialConversationCreateAsUser,
        PermissionCode.SocialMonetizationReadAsUser,
        PermissionCode.SocialFileUploadAsUser,
        PermissionCode.SocialFileReadAsUser,
        PermissionCode.SocialFileDeleteAsUser,
        PermissionCode.SocialFileReadGlobal,
        PermissionCode.SocialFileReadGroupShared,
        PermissionCode.SocialHashtagRead,
        # Encrypted media store (own encrypted media + grants)
        PermissionCode.MediaStoreUploadAsUser,
        PermissionCode.MediaStoreGrantAsUser,
        PermissionCode.MediaStoreReadAsUser,
        # Private content retention policy (own posts/media)
        PermissionCode.ContentRetentionGetSelf,
        PermissionCode.ContentRetentionSetSelf,
        # Invite code permissions (own codes)
        PermissionCode.InviteCodeCreate,
        PermissionCode.InviteCodeRead,
        PermissionCode.InviteCodeInvalidate,
        # Wallet permissions for regular users
        PermissionCode.WalletDepositAddressGet,
        PermissionCode.WalletDepositHistoryGet,
        PermissionCode.WalletWithdrawalCreate,
        PermissionCode.WalletWithdrawalCancel,
        PermissionCode.WalletWithdrawalHistoryGet,
        PermissionCode.WalletSettingsGet,
        PermissionCode.WalletSettingsSet,
        # Mail permissions for regular users (own mailboxes only)
        PermissionCode.MailAccountListOwn,
        PermissionCode.MailAccountCreateOwn,
        PermissionCode.MailAccountUpdateOwn,
        PermissionCode.MailAccountDeleteOwn,
        PermissionCode.MailAccountResetOwn,
        PermissionCode.MailAccountExportOwn,
        PermissionCode.MailAccountRestoreOwn,
        PermissionCode.MailAliasManageOwn,
        PermissionCode.MailQuotaUpgradeOwn,
        PermissionCode.MailMessageRead,
        PermissionCode.MailMessageSend,
        # Billing (scrip / quota contracts) permissions for regular users
        PermissionCode.BillingScripBalanceGet,
        PermissionCode.BillingSkuList,
        PermissionCode.BillingOrderCreate,
        PermissionCode.BillingOrderPay,
        PermissionCode.BillingContractList,
        PermissionCode.BillingContractCreate,
        PermissionCode.BillingContractCancel,
        PermissionCode.BillingContractResume,
        # Mailbox marketplace permissions for regular users
        PermissionCode.MailboxListingCreate,
        PermissionCode.MailboxListingCancel,
        PermissionCode.MailboxListingBuy,
        PermissionCode.MailboxListingList,
        PermissionCode.MailboxBidCreate,
        PermissionCode.MailboxBidCancel,
        PermissionCode.MailboxBidList,
        # SSH public keys (FREEIPA_INTEGRATION.md, D7)
        PermissionCode.SSHKeyManageSelf,
    )
    # A guest account (docs/roadmap/CALLS_AND_GUESTS.md, C1a): a device key
    # signed in, with no password. It reads and writes the DMs it is in,
    # starts a 1:1 DM, blocks, and reads its own record. It has no group
    # memberships to share with accounts, so it lists no users, and no
    # storage, wallet, posting or settings codes. Routes refuse a guest
    # session outside txwtf.api.guests.GUEST_ROUTES whatever it holds; these
    # codes are what those routes check.
    guest = (
        # Reading site settings (the default avatar, for one) as its own
        # record is shown; no settings route is open to a guest.
        PermissionCode.SettingReadAsOwner,
        PermissionCode.SettingHasAsOwner,
        PermissionCode.UserReadSelf,
        PermissionCode.SocialDMSendAsUser,
        PermissionCode.SocialDMReadAsUser,
        PermissionCode.SocialDMReactionCreateAsUser,
        PermissionCode.SocialDMReactionDeleteAsUser,
        PermissionCode.SocialDMReactionReadAsUser,
        PermissionCode.SocialConversationCreateAsUser,
        # Blocks are checked with the follow codes (txwtf.core.social).
        PermissionCode.SocialFollowCreateAsUser,
        PermissionCode.SocialFollowDeleteAsUser,
        PermissionCode.SocialFollowReadAsUser,
    )
    site_admin = (
        # Site logo management (admin only for write)
        PermissionCode.SiteLogoGet,
        PermissionCode.SiteLogoSet,
        PermissionCode.SiteLogoSmallGet,
        PermissionCode.SiteLogoSmallSet,
        # Site title/description management
        PermissionCode.SiteTitleGet,
        PermissionCode.SiteTitleSet,
        PermissionCode.SiteDescriptionGet,
        PermissionCode.SiteDescriptionSet,
        # Admin group management
        PermissionCode.SiteAdminGroupGet,
        PermissionCode.SiteAdminGroupSet,
        PermissionCode.SiteAdminGroupDescGet,
        PermissionCode.SiteAdminGroupDescSet,
        # Default avatar/card/header images
        PermissionCode.SiteDefaultAvatarGet,
        PermissionCode.SiteDefaultAvatarSet,
        PermissionCode.SiteDefaultCardImageGet,
        PermissionCode.SiteDefaultCardImageSet,
        PermissionCode.SiteDefaultHeaderImageGet,
        PermissionCode.SiteDefaultHeaderImageSet,
        # Password settings
        PermissionCode.SitePasswordSpecialSymbolsGet,
        PermissionCode.SitePasswordSpecialSymbolsSet,
        PermissionCode.SitePasswordMinLengthGet,
        PermissionCode.SitePasswordMinLengthSet,
        PermissionCode.SitePasswordMaxLengthGet,
        PermissionCode.SitePasswordMaxLengthSet,
        PermissionCode.SitePasswordSpecialSymbolsEnabledGet,
        PermissionCode.SitePasswordSpecialSymbolsEnabledSet,
        PermissionCode.SitePasswordMinLengthEnabledGet,
        PermissionCode.SitePasswordMinLengthEnabledSet,
        PermissionCode.SitePasswordMaxLengthEnabledGet,
        PermissionCode.SitePasswordMaxLengthEnabledSet,
        PermissionCode.SitePasswordDigitEnabledGet,
        PermissionCode.SitePasswordDigitEnabledSet,
        PermissionCode.SitePasswordUpperEnabledGet,
        PermissionCode.SitePasswordUpperEnabledSet,
        PermissionCode.SitePasswordLowerEnabledGet,
        PermissionCode.SitePasswordLowerEnabledSet,
        # Default user group
        PermissionCode.SiteDefaultUserGroupGet,
        PermissionCode.SiteDefaultUserGroupSet,
        PermissionCode.SiteDefaultUserGroupDescGet,
        PermissionCode.SiteDefaultUserGroupDescSet,
        # Email validation
        PermissionCode.SiteEmailValidateDeliverabilityGet,
        PermissionCode.SiteEmailValidateDeliverabilitySet,
        # Timezone management
        PermissionCode.SiteTimezoneGet,
        PermissionCode.SiteTimezoneSet,
        # Generic settings
        PermissionCode.SiteSettingGet,
        PermissionCode.SiteSettingSet,
        # System log
        PermissionCode.SystemLogRead,
        PermissionCode.SystemLogReadSelf,
        # User list
        PermissionCode.UserListRead,
        # Statistics
        PermissionCode.StatsExchangeView,
        PermissionCode.StatsTransferView,
        PermissionCode.StatsApiView,
        PermissionCode.StatsUserView,
        PermissionCode.StatsTrafficView,
        PermissionCode.StatsJobView,
        PermissionCode.StatsJobManage,
        # Data retention
        PermissionCode.DataRetentionGet,
        PermissionCode.DataRetentionSet,
        # Content retention (local public + per-peer federated flows)
        PermissionCode.ContentRetentionGet,
        PermissionCode.ContentRetentionSet,
        # Billing admin
        PermissionCode.BillingAdmin,
        PermissionCode.DataRetentionExport,
        PermissionCode.DataRetentionPurge,
        PermissionCode.RetentionJobView,
        PermissionCode.RetentionJobManage,
        # Global file sharing (admin only)
        PermissionCode.SocialFileSetGlobal,
        # Invite code admin
        PermissionCode.InviteCodeAdmin,
        PermissionCode.InviteOnlyModeSet,
    )
    # Full event system access for admins
    events_admin = (
        PermissionCode.EventsReadAll,
        PermissionCode.EventsReadSystem,
        PermissionCode.EventsReadUser,
        PermissionCode.EventsReadGroup,
        PermissionCode.EventsReadBank,
        PermissionCode.EventsReadMarket,
        PermissionCode.EventsReadLoan,
        PermissionCode.EventsReadAdmin,
        PermissionCode.EventsPublishSystem,
        PermissionCode.EventsPublishPublic,
        PermissionCode.EventsPublishAdmin,
        PermissionCode.StreamDeleteAny,
        PermissionCode.StreamPublishAny,
        PermissionCode.StreamReadAny,
        PermissionCode.StreamManageAny,
        PermissionCode.StreamTransferOwnershipAny,
    )
    # Basic stream permissions for regular users
    stream_user = (
        PermissionCode.StreamCreate,
        PermissionCode.StreamDelete,
        PermissionCode.StreamInvite,
        PermissionCode.StreamKick,
        PermissionCode.StreamPublish,
        PermissionCode.StreamSubscribe,
        PermissionCode.StreamSubscribePublic,
        PermissionCode.StreamRead,
        PermissionCode.StreamManage,
        PermissionCode.StreamTransferOwnership,
    )
    # Wallet administration permissions
    wallet_admin = (
        PermissionCode.WalletDepositAddressGetAny,
        PermissionCode.WalletDepositHistoryGetAny,
        PermissionCode.WalletWithdrawalHistoryGetAny,
        PermissionCode.WalletWithdrawalApprove,
        PermissionCode.WalletWithdrawalReject,
        PermissionCode.WalletSettingsGetAny,
        PermissionCode.WalletSettingsSetAny,
        PermissionCode.WalletAdminStatus,
        PermissionCode.WalletAdminLoadUnload,
        PermissionCode.WalletAdminExportImport,
        PermissionCode.WalletAdminConfig,
        PermissionCode.EmailConfigGet,
        PermissionCode.EmailConfigSet,
        PermissionCode.EmailTestSend,
    )
    # Wallet-capable end user permissions
    user_wallet = (
        PermissionCode.WalletDepositAddressGet,
        PermissionCode.WalletDepositHistoryGet,
        PermissionCode.WalletWithdrawalCreate,
        PermissionCode.WalletWithdrawalCancel,
        PermissionCode.WalletWithdrawalHistoryGet,
        PermissionCode.WalletSettingsGet,
        PermissionCode.WalletSettingsSet,
        PermissionCode.EmailVerificationSendSelf,
        PermissionCode.EmailVerificationVerifySelf,
    )
