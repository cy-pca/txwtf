/**
 * Unit tests for canAccessScreen() — permission-gated screen access checks.
 *
 * canAccessScreen() lives in app.js and determines whether the current user
 * can view a given screen.  It is invoked by the popstate handler to skip
 * past history entries whose menu button would be hidden.
 *
 * Because app.js is not a module we re-implement the logic here with mock
 * permission helpers, mirroring the real implementation.  If the real code
 * diverges, the Playwright E2E tests will catch it.
 */

// ---- Mock permission state ----

let mockPermissionCodes = {};   // { permName: numericId }
let mockUserPermissions = [];   // [ numericId, ... ]

function hasPermission(permissionCode) {
    if (!mockPermissionCodes) return false;
    const codeId = mockPermissionCodes[permissionCode];
    return codeId !== undefined && mockUserPermissions.includes(codeId);
}

// ---- Wallet helpers (mirrors app.js) ----

function hasWalletDepositPermission() {
    return hasPermission('WalletDepositAddressGet') || hasPermission('WalletDepositAddressGetAny');
}
function hasWalletWithdrawalPermission() {
    return hasPermission('WalletWithdrawalCreate');
}
function hasWalletDepositHistoryPermission() {
    return hasPermission('WalletDepositHistoryGet') || hasPermission('WalletDepositHistoryGetAny');
}
function hasWalletWithdrawalHistoryPermission() {
    return hasPermission('WalletWithdrawalHistoryGet') || hasPermission('WalletWithdrawalHistoryGetAny');
}
function canViewWalletSettings() {
    return hasPermission('WalletSettingsGet') || hasPermission('WalletSettingsGetAny');
}
function hasWalletAccess() {
    return hasWalletDepositPermission() ||
        hasWalletWithdrawalPermission() ||
        hasWalletDepositHistoryPermission() ||
        hasWalletWithdrawalHistoryPermission() ||
        canViewWalletSettings();
}
function hasAnyStatsPermission() {
    return hasPermission('StatsExchangeView') ||
           hasPermission('StatsTransferView') ||
           hasPermission('StatsApiView') ||
           hasPermission('StatsUserView');
}

// ---- canAccessScreen (mirrors app.js) ----

function canAccessScreen(screenName) {
    // If permission codes haven't been loaded from the server yet,
    // allow access to all screens.
    if (!mockPermissionCodes || Object.keys(mockPermissionCodes).length === 0) {
        return true;
    }

    switch (screenName) {
        case 'login':
        case 'menu':
        case 'feed':
        case 'post':
        case 'hashtag':
        case 'hashtags':
        case 'profile':
        case 'groups':
        case 'group-users':
        case 'auth':
        case 'settings':
        case 'invites':
        case 'messages':
        case 'streams':
        case 'permissions':
        case 'users':
            return true;
    }

    switch (screenName) {
        case 'logs':
            return hasPermission('SystemLogRead') || hasPermission('SystemLogReadSelf');
        case 'transfer':
            return hasPermission('BankAccountTransferAsUser') || hasPermission('BankAccountTransfer');
        case 'ledger':
            return hasPermission('BankAccountLedgerGetAsUser') || hasPermission('BankAccountLedgerGet');
        case 'wallet':
            return hasWalletAccess();
        case 'orders':
        case 'market':
            return hasPermission('BankAccountsAsUser') || hasPermission('BankAccountBalanceAsUser') ||
                   hasPermission('BankAccountsGet') || hasPermission('BankAccountBalance');
        case 'exchange-log':
            return hasPermission('MarketExchangeLogGet');
        case 'loans':
            return hasPermission('LoanOfferListAsUser') || hasPermission('LoanOfferList') ||
                   hasPermission('LoanOfferCreateAsUser') || hasPermission('LoanListAsUser') ||
                   hasPermission('BankAccountsAsUser') || hasPermission('BankAccountBalanceAsUser') ||
                   hasPermission('BankAccountsGet') || hasPermission('BankAccountBalance');
        case 'stats':
            return hasAnyStatsPermission();
        case 'registry':
            return hasPermission('admin') || hasPermission('registry.read') || hasPermission('registry.write');
        default:
            return true;
    }
}

// ---- Test helpers ----

/**
 * Assign permission codes and grant all of them to the mock user.
 * @param {string[]} perms - Permission names to grant
 */
function grantPermissions(...perms) {
    mockPermissionCodes = {};
    mockUserPermissions = [];
    perms.forEach((p, i) => {
        const id = i + 1;
        mockPermissionCodes[p] = id;
        mockUserPermissions.push(id);
    });
}

/** Revoke all permissions. */
function revokeAll() {
    mockPermissionCodes = {};
    mockUserPermissions = [];
}

/**
 * Register permission codes but don't grant them.
 * @param {string[]} perms - Permission names to register
 */
function registerButDontGrant(...perms) {
    mockPermissionCodes = {};
    mockUserPermissions = [];
    perms.forEach((p, i) => {
        mockPermissionCodes[p] = i + 1;
        // Don't add to userPermissions
    });
}

// ---- Tests ----

beforeEach(() => {
    revokeAll();
});

describe('canAccessScreen — permissions not yet loaded', () => {
    const gatedScreens = [
        'logs', 'transfer', 'ledger', 'wallet', 'orders',
        'market', 'exchange-log', 'loans', 'stats', 'registry',
    ];

    test.each(gatedScreens)(
        '%s is accessible when permissionCodes is empty (not yet loaded)',
        (screen) => {
            // revokeAll() sets mockPermissionCodes = {} — simulates pre-load state
            expect(canAccessScreen(screen)).toBe(true);
        },
    );

    test('all screens accessible when permissionCodes is null', () => {
        mockPermissionCodes = null;
        expect(canAccessScreen('logs')).toBe(true);
        expect(canAccessScreen('wallet')).toBe(true);
        expect(canAccessScreen('registry')).toBe(true);
    });
});

describe('canAccessScreen — always-accessible screens', () => {
    const publicScreens = [
        'login', 'menu', 'feed', 'post', 'hashtag', 'hashtags',
        'profile', 'groups', 'group-users', 'auth', 'settings',
        'invites', 'messages', 'streams', 'permissions', 'users',
    ];

    test.each(publicScreens)('%s is accessible with no permissions', (screen) => {
        expect(canAccessScreen(screen)).toBe(true);
    });

    test.each(publicScreens)('%s is accessible with permissions', (screen) => {
        grantPermissions('SystemLogRead', 'BankAccountTransfer');
        expect(canAccessScreen(screen)).toBe(true);
    });
});

describe('canAccessScreen — unknown screens', () => {
    test('unknown screen returns true (fallback)', () => {
        expect(canAccessScreen('some-future-screen')).toBe(true);
    });
});

describe('canAccessScreen — logs', () => {
    test('denied without permissions', () => {
        registerButDontGrant('SystemLogRead', 'SystemLogReadSelf');
        expect(canAccessScreen('logs')).toBe(false);
    });
    test('allowed with SystemLogRead', () => {
        grantPermissions('SystemLogRead');
        expect(canAccessScreen('logs')).toBe(true);
    });
    test('allowed with SystemLogReadSelf', () => {
        grantPermissions('SystemLogReadSelf');
        expect(canAccessScreen('logs')).toBe(true);
    });
});

describe('canAccessScreen — transfer', () => {
    test('denied without permissions', () => {
        registerButDontGrant('BankAccountTransferAsUser', 'BankAccountTransfer');
        expect(canAccessScreen('transfer')).toBe(false);
    });
    test('allowed with BankAccountTransferAsUser', () => {
        grantPermissions('BankAccountTransferAsUser');
        expect(canAccessScreen('transfer')).toBe(true);
    });
    test('allowed with BankAccountTransfer', () => {
        grantPermissions('BankAccountTransfer');
        expect(canAccessScreen('transfer')).toBe(true);
    });
});

describe('canAccessScreen — ledger', () => {
    test('denied without permissions', () => {
        registerButDontGrant('BankAccountLedgerGetAsUser', 'BankAccountLedgerGet');
        expect(canAccessScreen('ledger')).toBe(false);
    });
    test('allowed with BankAccountLedgerGetAsUser', () => {
        grantPermissions('BankAccountLedgerGetAsUser');
        expect(canAccessScreen('ledger')).toBe(true);
    });
    test('allowed with BankAccountLedgerGet', () => {
        grantPermissions('BankAccountLedgerGet');
        expect(canAccessScreen('ledger')).toBe(true);
    });
});

describe('canAccessScreen — wallet', () => {
    test('denied without any wallet permissions', () => {
        registerButDontGrant(
            'WalletDepositAddressGet', 'WalletWithdrawalCreate',
            'WalletDepositHistoryGet', 'WalletWithdrawalHistoryGet',
            'WalletSettingsGet'
        );
        expect(canAccessScreen('wallet')).toBe(false);
    });
    test('allowed with WalletDepositAddressGet', () => {
        grantPermissions('WalletDepositAddressGet');
        expect(canAccessScreen('wallet')).toBe(true);
    });
    test('allowed with WalletWithdrawalCreate', () => {
        grantPermissions('WalletWithdrawalCreate');
        expect(canAccessScreen('wallet')).toBe(true);
    });
    test('allowed with WalletSettingsGet', () => {
        grantPermissions('WalletSettingsGet');
        expect(canAccessScreen('wallet')).toBe(true);
    });
    test('allowed with WalletDepositHistoryGetAny', () => {
        grantPermissions('WalletDepositHistoryGetAny');
        expect(canAccessScreen('wallet')).toBe(true);
    });
    test('allowed with WalletWithdrawalHistoryGetAny', () => {
        grantPermissions('WalletWithdrawalHistoryGetAny');
        expect(canAccessScreen('wallet')).toBe(true);
    });
});

describe('canAccessScreen — orders & market (same bank perms)', () => {
    const bankScreens = ['orders', 'market'];

    test.each(bankScreens)('%s denied without bank permissions', (screen) => {
        registerButDontGrant(
            'BankAccountsAsUser', 'BankAccountBalanceAsUser',
            'BankAccountsGet', 'BankAccountBalance'
        );
        expect(canAccessScreen(screen)).toBe(false);
    });

    test.each(bankScreens)('%s allowed with BankAccountsAsUser', (screen) => {
        grantPermissions('BankAccountsAsUser');
        expect(canAccessScreen(screen)).toBe(true);
    });

    test.each(bankScreens)('%s allowed with BankAccountBalance', (screen) => {
        grantPermissions('BankAccountBalance');
        expect(canAccessScreen(screen)).toBe(true);
    });
});

describe('canAccessScreen — exchange-log', () => {
    test('denied without MarketExchangeLogGet', () => {
        registerButDontGrant('MarketExchangeLogGet');
        expect(canAccessScreen('exchange-log')).toBe(false);
    });
    test('allowed with MarketExchangeLogGet', () => {
        grantPermissions('MarketExchangeLogGet');
        expect(canAccessScreen('exchange-log')).toBe(true);
    });
});

describe('canAccessScreen — loans', () => {
    test('denied without any loan or bank permissions', () => {
        registerButDontGrant(
            'LoanOfferListAsUser', 'LoanOfferList',
            'LoanOfferCreateAsUser', 'LoanListAsUser',
            'BankAccountsAsUser', 'BankAccountBalanceAsUser',
            'BankAccountsGet', 'BankAccountBalance'
        );
        expect(canAccessScreen('loans')).toBe(false);
    });
    test('allowed with LoanOfferListAsUser', () => {
        grantPermissions('LoanOfferListAsUser');
        expect(canAccessScreen('loans')).toBe(true);
    });
    test('allowed with BankAccountsGet (bank perm fallback)', () => {
        grantPermissions('BankAccountsGet');
        expect(canAccessScreen('loans')).toBe(true);
    });
});

describe('canAccessScreen — stats', () => {
    test('denied without stats permissions', () => {
        registerButDontGrant(
            'StatsExchangeView', 'StatsTransferView',
            'StatsApiView', 'StatsUserView'
        );
        expect(canAccessScreen('stats')).toBe(false);
    });
    test('allowed with StatsExchangeView', () => {
        grantPermissions('StatsExchangeView');
        expect(canAccessScreen('stats')).toBe(true);
    });
    test('allowed with StatsUserView', () => {
        grantPermissions('StatsUserView');
        expect(canAccessScreen('stats')).toBe(true);
    });
});

describe('canAccessScreen — registry', () => {
    test('denied without registry permissions', () => {
        registerButDontGrant('admin', 'registry.read', 'registry.write');
        expect(canAccessScreen('registry')).toBe(false);
    });
    test('allowed with admin', () => {
        grantPermissions('admin');
        expect(canAccessScreen('registry')).toBe(true);
    });
    test('allowed with registry.read', () => {
        grantPermissions('registry.read');
        expect(canAccessScreen('registry')).toBe(true);
    });
    test('allowed with registry.write', () => {
        grantPermissions('registry.write');
        expect(canAccessScreen('registry')).toBe(true);
    });
});

describe('canAccessScreen — permission revocation mid-session', () => {
    test('screen accessible then revoked becomes inaccessible', () => {
        grantPermissions('SystemLogRead');
        expect(canAccessScreen('logs')).toBe(true);

        // Simulate admin revoking permission
        revokeAll();
        // Re-register without granting
        registerButDontGrant('SystemLogRead');
        expect(canAccessScreen('logs')).toBe(false);
    });

    test('multiple gated screens: only permitted ones are accessible', () => {
        grantPermissions('SystemLogRead', 'BankAccountTransferAsUser');
        expect(canAccessScreen('logs')).toBe(true);
        expect(canAccessScreen('transfer')).toBe(true);
        expect(canAccessScreen('stats')).toBe(false);
        expect(canAccessScreen('registry')).toBe(false);
    });
});
