const { test, expect } = require('./fixtures');

async function mountSettingsShell(page) {
  await page.goto('/app');
  await page.waitForSelector('#login-logo');
  await page.waitForFunction(() => typeof showSettingsTab === 'function');
  await page.evaluate(() => {
    state.user = {
      id: 90210,
      username: 'wallet-user',
      email: 'qa@tx.wtf',
      email_verified: true,
      notification_email_enabled: true,
    };
    window.refreshCurrentUser = async () => state.user;
    window.showNotification = () => {};
    document.getElementById('screen-login').classList.add('is-hidden');
    const settingsScreen = document.getElementById('screen-settings');
    settingsScreen.classList.remove('is-hidden');
    document.getElementById('settings-tab-email').classList.remove('is-hidden');
    document.getElementById('settings-content-email').classList.remove('is-hidden');
    document.getElementById('settings-tab-wallet').classList.remove('is-hidden');
  });
}

async function seedPermissions(page, { codes = [], granted = [] }) {
  await page.evaluate(({ codesList, grantedList }) => {
    state.permissionCodes = {};
    state.userPermissions = [];
    codesList.forEach((perm, idx) => {
      const code = idx + 1;
      state.permissionCodes[perm] = code;
      if (grantedList.includes(perm)) {
        state.userPermissions.push(code);
      }
    });
  }, { codesList: codes, grantedList: granted });
}

async function openSettingsTab(page, tabName) {
  await page.evaluate((tab) => {
    showSettingsTab(tab);
  }, tabName);
}

const WALLET_PERMISSION_CODES = [
  'WalletDepositAddressGet',
  'WalletDepositHistoryGet',
  'WalletWithdrawalCreate',
  'WalletWithdrawalHistoryGet',
  'WalletSettingsGet',
  'WalletSettingsSet'
];

async function mountWalletShell(page) {
  await page.goto('/app');
  await page.waitForSelector('#login-logo');
  await page.waitForFunction(() => typeof showScreen === 'function' && typeof loadWalletScreen === 'function' && window.txwtfApi);
  await page.evaluate(() => {
    state.user = { id: 733, username: 'wallet-smoke', email_verified: true };
    state.accountId = 7331;
    state.currencies = ['BTC'];
    state.wallet.selectedCurrency = null;
    state.wallet.availableCurrencies = [];
    state.wallet.accountLabel = null;
    state.wallet.depositHistory = [];
    state.wallet.withdrawHistory = [];
    state.wallet.settingsCache = {};
    document.getElementById('screen-login').classList.add('is-hidden');
    document.getElementById('screen-wallet').classList.remove('is-hidden');
  });
}

test.describe('Wallet email alerts', () => {
  test('locks wallet toggles when the user lacks permissions', async ({ page }) => {
    await mountSettingsShell(page);
    await seedPermissions(page, { codes: ['WalletSettingsGet', 'WalletSettingsSet'], granted: [] });

    await openSettingsTab(page, 'email');

    const currencySelect = page.locator('#email-wallet-currency');
    await expect(currencySelect).toBeDisabled();
    await expect(page.locator('#email-wallet-status')).toContainText('Wallet alerts are unavailable');
    await expect(page.locator('#email-wallet-deposit-detected')).toBeDisabled();
    await expect(page.locator('#email-wallet-withdrawal-confirmed')).toBeDisabled();
  });

  test('loads and persists wallet notification toggles for a regtest currency', async ({ page }) => {
    await mountSettingsShell(page);
    await seedPermissions(page, {
      codes: ['WalletSettingsGet', 'WalletSettingsSet'],
      granted: ['WalletSettingsGet', 'WalletSettingsSet'],
    });

    await page.evaluate(() => {
      state.currencies = [];
      api.token = 'regtest-token';
      api.getCurrencies = async () => [{ symbol: 'btc' }];
      api.updateUser = async () => ({ success: true });
    });

    const btcSettings = {
      email_on_deposit_detected: true,
      email_on_deposit_confirmed: false,
      email_on_withdrawal_approved: true,
      email_on_withdrawal_confirmed: false,
    };
    let lastWalletUpdate = null;

    await page.route('**/wallet/settings/BTC', async (route) => {
      if (route.request().method() === 'GET') {
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(btcSettings),
        });
        return;
      }
      lastWalletUpdate = JSON.parse(route.request().postData() || '{}');
      Object.assign(btcSettings, lastWalletUpdate);
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(btcSettings),
      });
    });

    await openSettingsTab(page, 'email');

    await expect(page.locator('#email-wallet-currency')).toHaveValue('BTC');
    await expect(page.locator('#email-wallet-deposit-detected')).toBeChecked();
    await expect(page.locator('#email-wallet-deposit-confirmed')).not.toBeChecked();

    await page.locator('#email-wallet-deposit-confirmed').check();
    await page.locator('#email-wallet-withdrawal-approved').uncheck();
    await page.click('#email-self-save-btn');

    await expect.poll(() => lastWalletUpdate, { timeout: 5000 }).toEqual({
      email_on_deposit_detected: true,
      email_on_deposit_confirmed: true,
      email_on_withdrawal_approved: false,
      email_on_withdrawal_confirmed: false,
    });

    await expect(page.locator('#email-wallet-deposit-confirmed')).toBeChecked();
  });
});

test.describe('Wallet admin dashboard', () => {
  test('keeps wallet admin panels scoped to the wallet tab', async ({ page }) => {
    await mountSettingsShell(page);
    await seedPermissions(page, {
      codes: ['WalletAdminStatus'],
      granted: ['WalletAdminStatus'],
    });

    await page.evaluate(() => {
      api.token = 'admin-token';
      state.currencies = [];
      state.walletAdmin = {
        selectedCurrency: null,
        pendingLimit: 25,
        pendingWithdrawals: [],
        pendingTotal: 0,
      };
      api.getCurrencies = async () => ['BTC'];
      api.getWalletAdminStatus = async () => ({ enabled: true, hot_wallet_loaded: true, wallet_name: 'scoped-wallet' });
      api.getWalletReserveSnapshot = async () => ({ currency_symbol: 'BTC' });
      api.getWalletPendingWithdrawals = async () => ({ withdrawals: [], total: 0 });
    });

    await page.route('**/wallet/admin/jobs/status', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          enabled: true,
          state: 'idle',
          instance_id: 'scoped-wallet-0',
          current_execution_id: null,
          interval_seconds: 60,
          next_run: null,
          last_run: null,
          last_duration_seconds: null,
          total_executions: 0,
          total_failures: 0,
          consecutive_failures: 0,
          last_error: null,
          last_result: null,
          queue: { running: false, workers_per_shard: 0, shards: 0, metrics: { enqueued: 0, completed: 0, failed: 0 }, pending: {} },
        }),
      });
    });

    const walletPanel = page.locator('[data-requires-perm="WalletAdminStatus"]').first();
    await expect(walletPanel).toBeHidden();

    await openSettingsTab(page, 'wallet');
    await expect(walletPanel).toBeVisible();

    await openSettingsTab(page, 'theme');
    await expect(walletPanel).toBeHidden();
  });

  test('renders regtest job metrics when admin permissions are present', async ({ page }) => {
    await mountSettingsShell(page);
    await seedPermissions(page, {
      codes: ['WalletAdminStatus'],
      granted: ['WalletAdminStatus'],
    });
    await page.evaluate(() => {
      api.token = 'regtest-token';
    });

    const jobStatus = {
      enabled: true,
      state: 'running',
      instance_id: 'regtest-wallet-1',
      current_execution_id: 'exec-regtest-42',
      interval_seconds: 30,
      next_run: '2026-02-14T12:00:00Z',
      last_run: '2026-02-14T11:59:00Z',
      last_duration_seconds: 1.2,
      total_executions: 128,
      total_failures: 3,
      consecutive_failures: 0,
      last_error: 'RPC timeout on btc-regtest shard',
      last_result: { btc: { scanned: 5 } },
      queue: {
        running: true,
        workers_per_shard: 2,
        shards: 3,
        metrics: {
          enqueued: 50,
          completed: 47,
          failed: 1,
        },
        pending: {
          btc: 2,
          ltc: 1,
        },
      },
    };

    await page.route('**/wallet/admin/jobs/status', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(jobStatus),
      });
    });

    await openSettingsTab(page, 'wallet');

    await expect(page.locator('#wallet-job-status-body')).toBeVisible();
    await expect(page.locator('#wallet-job-state')).toHaveText('Running');
    await expect(page.locator('#wallet-job-instance')).toHaveText('regtest-wallet-1');
    await expect(page.locator('#wallet-queue-pending-total')).toHaveText('3');
    await expect(page.locator('#wallet-job-last-error-box')).toBeVisible();
    await expect(page.locator('#wallet-job-last-error')).toContainText('RPC timeout');
    const shardRows = page.locator('#wallet-queue-pending-body tr');
    await expect(shardRows).toHaveCount(2);
    await expect(shardRows.nth(0)).toContainText('BTC');
  });

  test('surfaces telemetry and reserve data for the selected currency', async ({ page }) => {
    await mountSettingsShell(page);
    await seedPermissions(page, {
      codes: ['WalletAdminStatus'],
      granted: ['WalletAdminStatus'],
    });

    await page.evaluate(() => {
      api.token = 'admin-token';
      state.currencies = [];
      state.walletAdmin = {
        selectedCurrency: null,
        pendingLimit: 25,
        pendingWithdrawals: [],
        pendingTotal: 0,
      };
      window.__statusCalls = [];
      window.__reserveCalls = [];
      api.getCurrencies = async () => ['BTC', 'ETH'];
      api.getWalletAdminStatus = async (currency) => {
        window.__statusCalls.push(currency);
        return {
          enabled: true,
          hot_wallet_loaded: true,
          wallet_name: `hot-${currency.toLowerCase()}`,
          balance: currency === 'BTC' ? 1.5 : 2.25,
          txcount: currency === 'BTC' ? 42 : 84,
          currency_symbol: currency,
          warnings: currency === 'BTC' ? 'Manual intervention required' : null,
        };
      };
      api.getWalletReserveSnapshot = async (currency) => {
        window.__reserveCalls.push(currency);
        return {
          currency_symbol: currency,
          hot_wallet_balance: currency === 'BTC' ? 1.5 : 2.25,
          liabilities: currency === 'BTC' ? 1.1 : 1.75,
          reserve_ratio: currency === 'BTC' ? 1.3 : 1.25,
          reserve_percent: currency === 'BTC' ? 130 : 125,
          deficit: currency === 'BTC' ? 0.4 : 0,
          notes: [`${currency} note`],
        };
      };
      api.getWalletPendingWithdrawals = async () => ({ withdrawals: [], total: 0 });
    });

    await openSettingsTab(page, 'wallet');

    await expect(page.locator('#wallet-admin-currency')).toHaveValue('BTC');
    await expect(page.locator('#wallet-admin-status-body')).toBeVisible();
    await expect(page.locator('#wallet-admin-status-warning')).toBeVisible();
    await expect(page.locator('#wallet-admin-status-warning-text')).toContainText('Manual intervention');
    await expect(page.locator('#wallet-admin-wallet-name')).toHaveText('hot-btc');
    await expect(page.locator('#wallet-admin-hot-balance')).toContainText('1.5');
    await expect(page.locator('#wallet-admin-reserve-notes')).toContainText('BTC note');

    await page.selectOption('#wallet-admin-currency', 'ETH');
    await page.waitForFunction(() => {
      return (window.__statusCalls || []).includes('ETH') && (window.__reserveCalls || []).includes('ETH');
    });

    await expect(page.locator('#wallet-admin-status-warning')).toBeHidden();
    await expect(page.locator('#wallet-admin-wallet-name')).toHaveText('hot-eth');
    await expect(page.locator('#wallet-admin-reserve-notes li').first()).toContainText('ETH note');
  });

  test('executes wallet admin operations when privileged controls are used', async ({ page }) => {
    await mountSettingsShell(page);
    await seedPermissions(page, {
      codes: ['WalletAdminStatus', 'WalletAdminLoadUnload', 'WalletAdminExportImport'],
      granted: ['WalletAdminStatus', 'WalletAdminLoadUnload', 'WalletAdminExportImport'],
    });

    await page.evaluate(() => {
      api.token = 'admin-token';
      state.currencies = [];
      state.walletAdmin = {
        selectedCurrency: null,
        pendingLimit: 25,
        pendingWithdrawals: [],
        pendingTotal: 0,
      };
      api.getCurrencies = async () => ['BTC'];
      api.getWalletAdminStatus = async () => ({ enabled: true, hot_wallet_loaded: false, wallet_name: 'ops-wallet' });
      api.getWalletReserveSnapshot = async () => ({ currency_symbol: 'BTC' });
      api.getWalletPendingWithdrawals = async () => ({ withdrawals: [], total: 0 });
      window.__loadCalls = [];
      window.__unloadCalls = [];
      window.__backupCalls = [];
      window.__exportCalls = [];
      window.__importCalls = [];
      api.loadWalletDaemon = async (currency, walletName) => {
        window.__loadCalls.push({ currency, walletName });
      };
      api.unloadWalletDaemon = async (currency) => {
        window.__unloadCalls.push(currency);
      };
      api.backupWalletDaemon = async (currency, destination) => {
        window.__backupCalls.push({ currency, destination });
      };
      api.exportWalletKeys = async (currency, exportPath) => {
        window.__exportCalls.push({ currency, exportPath });
      };
      api.importWalletKeys = async (currency, importPath) => {
        window.__importCalls.push({ currency, importPath });
      };
    });

    await openSettingsTab(page, 'wallet');

    await page.fill('#wallet-admin-wallet-name-input', 'qa-hot-wallet.dat');
    await page.click('#wallet-admin-load-btn');
    await page.waitForFunction(() => (window.__loadCalls || []).length === 1);
    await expect(page.locator('#wallet-admin-actions-status')).toContainText('qa-hot-wallet.dat');

    await page.click('#wallet-admin-unload-btn');
    await page.waitForFunction(() => (window.__unloadCalls || []).length === 1);

    await page.fill('#wallet-admin-backup-path', '/var/backups/qa');
    await page.click('#wallet-admin-backup-btn');
    await page.waitForFunction(() => (window.__backupCalls || []).length === 1);

    await page.fill('#wallet-admin-export-path', '/secure/export.json');
    await page.click('#wallet-admin-export-btn');
    await page.waitForFunction(() => (window.__exportCalls || []).length === 1);

    await page.fill('#wallet-admin-import-path', '/secure/import.json');
    await page.click('#wallet-admin-import-btn');
    await page.waitForFunction(() => (window.__importCalls || []).length === 1);

    const callSummary = await page.evaluate(() => ({
      loads: window.__loadCalls,
      unloads: window.__unloadCalls,
      backups: window.__backupCalls,
      exports: window.__exportCalls,
      imports: window.__importCalls,
    }));
    expect(callSummary.loads[0]).toEqual({ currency: 'BTC', walletName: 'qa-hot-wallet.dat' });
    expect(callSummary.backups[0]).toEqual({ currency: 'BTC', destination: '/var/backups/qa' });
    expect(callSummary.exports[0]).toEqual({ currency: 'BTC', exportPath: '/secure/export.json' });
    expect(callSummary.imports[0]).toEqual({ currency: 'BTC', importPath: '/secure/import.json' });
  });

  test('approves pending withdrawals from the admin queue', async ({ page }) => {
    await mountSettingsShell(page);
    await seedPermissions(page, {
      codes: ['WalletAdminStatus', 'WalletWithdrawalApprove'],
      granted: ['WalletAdminStatus', 'WalletWithdrawalApprove'],
    });

    await page.evaluate(() => {
      api.token = 'admin-token';
      state.currencies = [];
      state.walletAdmin = {
        selectedCurrency: null,
        pendingLimit: 25,
        pendingWithdrawals: [],
        pendingTotal: 0,
      };
      api.getCurrencies = async () => ['BTC'];
      api.getWalletAdminStatus = async () => ({ enabled: true, hot_wallet_loaded: true, wallet_name: 'queue-wallet' });
      api.getWalletReserveSnapshot = async () => ({ currency_symbol: 'BTC' });
      const queue = [
        {
          id: 555,
          to_address: 'bcrt1qaapprove',
          amount: '0.2',
          currency_symbol: 'BTC',
          created_at: '2026-02-14T01:02:03Z',
        },
      ];
      api.getWalletPendingWithdrawals = async () => ({ withdrawals: queue, total: queue.length });
      window.__approveCalls = [];
      api.approveWalletWithdrawalAdmin = async (withdrawalId) => {
        window.__approveCalls.push(withdrawalId);
      };
      api.rejectWalletWithdrawalAdmin = async () => {};
    });

    await openSettingsTab(page, 'wallet');

    await expect(page.locator('#wallet-admin-pending-panel')).toBeVisible();
    const pendingRow = page.locator('#wallet-admin-pending-body tr');
    await expect(pendingRow).toHaveCount(1);
    await expect(pendingRow.first()).toContainText('bcrt1qaapprove');

    await page.click('#wallet-pending-approve-555');
    await page.waitForFunction(() => (window.__approveCalls || []).length === 1);
    const approvals = await page.evaluate(() => window.__approveCalls);
    expect(approvals).toEqual([555]);
  });
});

test.describe('Wallet screen smoke', () => {
  test('requires wallet permissions before showing UI', async ({ page }) => {
    await mountWalletShell(page);
    await seedPermissions(page, { codes: WALLET_PERMISSION_CODES, granted: [] });

    await page.evaluate(() => showScreen('wallet', false));

    await expect(page.locator('#wallet-permission-guard')).toBeVisible();
    await expect(page.locator('#wallet-screen-content')).toBeHidden();
    await expect(page.locator('#wallet-deposit-panel')).toBeHidden();
  });

  test('renders deposit and withdrawal data for wallet-enabled accounts', async ({ page }) => {
    await mountWalletShell(page);
    await seedPermissions(page, {
      codes: WALLET_PERMISSION_CODES,
      granted: [
        'WalletDepositAddressGet',
        'WalletDepositHistoryGet',
        'WalletWithdrawalCreate',
        'WalletWithdrawalHistoryGet'
      ],
    });

    const depositHistory = [
      {
        tx_hash: 'regtest-hash-1',
        amount: '0.5',
        status: 'credited',
        currency_symbol: 'BTC',
        credited_at: '2024-02-10T12:00:00Z'
      }
    ];
    const withdrawHistory = [
      {
        to_address: 'bcrt1qa-dest',
        amount: '0.25',
        status: 'pending_confirmation',
        currency_symbol: 'BTC',
        created_at: '2024-02-10T12:05:00Z'
      }
    ];

    await page.evaluate(({ depositHistory, withdrawHistory }) => {
      api.getAccountName = async () => 'QA Funding Account';
      api.getCurrencies = async () => ['BTC'];
      api.getBalance = async () => 1.23456789;
      api.getWalletDepositAddress = async () => ({ address: 'bcrt1qaaddress' });
      api.getWalletDepositHistory = async () => ({ deposits: depositHistory, total: depositHistory.length });
      api.getWalletWithdrawalHistory = async () => ({ withdrawals: withdrawHistory, total: withdrawHistory.length });
    }, { depositHistory, withdrawHistory });

    await page.evaluate(() => showScreen('wallet', false));

    await expect(page.locator('#wallet-permission-guard')).toBeHidden();
    await expect(page.locator('#wallet-deposit-panel')).toBeVisible();
    await expect(page.locator('#wallet-withdraw-panel')).toBeVisible();
    await expect(page.locator('#wallet-stat-balance')).toContainText('BTC');
    await expect(page.locator('#wallet-deposit-address')).toHaveText('bcrt1qaaddress');
    await expect(page.locator('#wallet-settings-panel')).toBeHidden();

    const depositRows = page.locator('#wallet-deposit-history-body tr');
    await expect(depositRows).toHaveCount(1);
    await expect(depositRows.first()).toContainText('0.5');
    const withdrawRows = page.locator('#wallet-withdraw-history-body tr');
    await expect(withdrawRows).toHaveCount(1);
    await expect(withdrawRows.first()).toContainText('0.25');
  });

  test('persists wallet settings when privileged users save changes', async ({ page }) => {
    await mountWalletShell(page);
    await seedPermissions(page, { codes: WALLET_PERMISSION_CODES, granted: WALLET_PERMISSION_CODES });

    const initialSettings = {
      auto_approve_threshold: 0.5,
      system_auto_approve_threshold: 1.2,
      require_2fa_for_withdrawals: false,
      default_withdrawal_address: 'bcrt1initial'
    };

    await page.evaluate(({ initialSettings }) => {
      api.getAccountName = async () => 'QA Funding Account';
      api.getCurrencies = async () => ['BTC'];
      api.getBalance = async () => 2.5;
      api.getWalletDepositAddress = async () => ({ address: 'bcrt1qaaddress' });
      api.getWalletDepositHistory = async () => ({ deposits: [], total: 0 });
      api.getWalletWithdrawalHistory = async () => ({ withdrawals: [], total: 0 });
      api.getWalletSettings = async () => initialSettings;
      window.__walletSettingsUpdates = [];
      api.updateWalletSettings = async (currency, payload) => {
        window.__walletSettingsUpdates.push({ currency, payload });
        return {
          ...initialSettings,
          ...payload,
          system_auto_approve_threshold: 1.5
        };
      };
    }, { initialSettings });

    await page.evaluate(() => showScreen('wallet', false));

    await expect(page.locator('#wallet-settings-panel')).toBeVisible();
    await expect(page.locator('#wallet-settings-auto-threshold')).toHaveValue('0.5');

    await page.fill('#wallet-settings-auto-threshold', '0.75');
    await page.fill('#wallet-settings-default-address', 'bcrt1updateddest');
    await page.check('#wallet-settings-require-2fa');
    await page.click('#wallet-settings-save-btn');

    await page.waitForFunction(() => (window.__walletSettingsUpdates || []).length === 1);
    const lastUpdate = await page.evaluate(() => window.__walletSettingsUpdates[0]);
    expect(lastUpdate.currency).toBe('BTC');
    expect(lastUpdate.payload.require_2fa_for_withdrawals).toBe(true);

    await expect(page.locator('#wallet-settings-status')).toContainText('updated');
    await expect(page.locator('#wallet-stat-twofa')).toHaveText('Always required');
  });

  test('surfaces the 2FA requirement hint when the policy enforces it', async ({ page }) => {
    await mountWalletShell(page);
    await seedPermissions(page, { codes: WALLET_PERMISSION_CODES, granted: WALLET_PERMISSION_CODES });

    await page.evaluate(() => {
      api.getAccountName = async () => 'QA Funding Account';
      api.getCurrencies = async () => ['BTC'];
      api.getBalance = async () => 3.25;
      api.getWalletDepositAddress = async () => ({ address: 'bcrt1qaaddress' });
      api.getWalletDepositHistory = async () => ({ deposits: [], total: 0 });
      api.getWalletWithdrawalHistory = async () => ({ withdrawals: [], total: 0 });
      api.getWalletSettings = async () => ({
        auto_approve_threshold: 0.4,
        system_auto_approve_threshold: 1.0,
        require_2fa_for_withdrawals: true,
        default_withdrawal_address: 'bcrt1default'
      });
    });

    await page.evaluate(() => showScreen('wallet', false));

    const hint = page.locator('#wallet-withdraw-hint');
    await expect(hint).toBeVisible();
    await expect(hint).toContainText('2FA Required');
    await expect(page.locator('#wallet-withdraw-status')).toBeHidden();
  });

  test('enables the copy button once a deposit address is available', async ({ page }) => {
    await mountWalletShell(page);
    await seedPermissions(page, {
      codes: WALLET_PERMISSION_CODES,
      granted: ['WalletDepositAddressGet'],
    });

    await page.evaluate(() => {
      api.getAccountName = async () => 'QA Funding Account';
      api.getCurrencies = async () => ['BTC'];
      api.getWalletDepositAddress = async () => ({ address: 'bcrt1copyaddress123' });
    });

    await page.evaluate(() => showScreen('wallet', false));

    await expect(page.locator('#wallet-deposit-address')).toHaveText('bcrt1copyaddress123');
    await expect(page.locator('#wallet-copy-deposit-btn')).toBeEnabled();
  });

  test('submits withdrawal requests through the API helper', async ({ page }) => {
    await mountWalletShell(page);
    await seedPermissions(page, { codes: WALLET_PERMISSION_CODES, granted: WALLET_PERMISSION_CODES });

    await page.evaluate(() => {
      api.getAccountName = async () => 'QA Funding Account';
      api.getCurrencies = async () => ['BTC'];
      api.getBalance = async () => 5.0;
      api.getWalletDepositAddress = async () => ({ address: 'bcrt1qaaddress' });
      api.getWalletDepositHistory = async () => ({ deposits: [], total: 0 });
      api.getWalletWithdrawalHistory = async () => ({ withdrawals: [], total: 0 });
      api.getWalletSettings = async () => ({
        auto_approve_threshold: 0.25,
        system_auto_approve_threshold: 1,
        require_2fa_for_withdrawals: false,
        default_withdrawal_address: 'bcrt1default'
      });
      window.__submittedWithdrawals = [];
      api.createWalletWithdrawal = async (payload) => {
        window.__submittedWithdrawals.push(payload);
        return {
          id: 'wd-42',
          status: 'pending_confirmation',
          amount: payload.amount
        };
      };
    });

    await page.evaluate(() => showScreen('wallet', false));

    await page.fill('#wallet-withdraw-amount', '0.25');
    await page.fill('#wallet-withdraw-address', 'bcrt1destaddr');
    await page.fill('#wallet-withdraw-fee-rate', '0.0001');
    await page.click('#wallet-withdraw-submit');

    await page.waitForFunction(() => (window.__submittedWithdrawals || []).length === 1);
    const payload = await page.evaluate(() => window.__submittedWithdrawals[0]);
    expect(payload.accountId).toBe(7331);
    expect(payload.currencySymbol).toBe('BTC');
    expect(payload.amount).toBe('0.25');
    expect(payload.toAddress).toBe('bcrt1destaddr');
    expect(payload.userFeeRate).toBe('0.0001');

    await expect(page.locator('#wallet-withdraw-status')).toContainText('Withdrawal wd-42 submitted');
    await expect(page.locator('#wallet-withdraw-amount')).toHaveValue('');
  });
});
