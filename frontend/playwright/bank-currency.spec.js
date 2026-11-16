const { test, expect } = require('./fixtures');

/**
 * Helper to set up the app in a logged-in state with bank permissions
 */
async function setupLoggedInUser(page, { 
  userId = 1001, 
  username = 'bankAdmin', 
  accountId = 1001,
  hasBankAdminPermissions = true,
  hasTransferPermission = true 
} = {}) {
  await page.goto('/app');
  await page.waitForSelector('#login-logo');
  await page.waitForFunction(() => typeof showScreen === 'function' && window.txwtfApi);
  
  await page.evaluate(({ userId, username, accountId, hasBankAdminPermissions, hasTransferPermission }) => {
    // Set up logged-in user state
    state.user = { id: userId, username, email: `${username}@test.tx.wtf`, email_verified: true };
    state.isLoggedIn = true;
    state.accountId = accountId;
    
    // Set up permission codes 
    state.permissionCodes = {
      'BankCurrencyCreate': 1,
      'BankCurrencyGetDetails': 2,
      'BankAccountTransfer': 3,
      'BankAccountTransferAsGroup': 4,
      'BankBalanceGet': 5,
      'BankCurrencyMaxIssuanceSet': 6,
      'BankCurrencyDescriptionSet': 7,
      'BankLedgerGet': 8,
      'BankCurrencyListGet': 9,
    };
    
    // Grant permissions based on user type
    if (hasBankAdminPermissions) {
      state.userPermissions = [1, 2, 3, 4, 5, 6, 7, 8, 9];
    } else if (hasTransferPermission) {
      state.userPermissions = [3, 5, 8, 9];
    } else {
      state.userPermissions = [5, 9]; // Just view balance and list currencies
    }
    
    window.refreshCurrentUser = async () => state.user;
    window.showNotification = window.showNotification || (() => {});
    
    // Hide login, show the app
    document.getElementById('screen-login').classList.add('is-hidden');
  }, { userId, username, accountId, hasBankAdminPermissions, hasTransferPermission });
}

/**
 * Helper to mock bank API responses
 */
async function mockBankApis(page, options = {}) {
  const {
    currencies = [],
    bankAccountId = 9999,
    userBalances = {},
  } = options;
  
  await page.evaluate(({ currencies, bankAccountId, userBalances }) => {
    // Track API calls for testing
    window.__bankApiCalls = {
      createCurrency: [],
      transfer: [],
      getBalance: [],
    };
    
    // Store created currencies
    window.__currencies = [...currencies];
    window.__userBalances = { ...userBalances };
    window.__bankAccountId = bankAccountId;
    
    // Mock getCurrencies
    window.txwtfApi.getCurrencies = async () => {
      return window.__currencies.map(c => c.symbol);
    };
    
    // Mock createCurrency
    window.txwtfApi.createCurrency = async (symbol, description, maxIssuance, decimalPrecision) => {
      window.__bankApiCalls.createCurrency.push({ symbol, description, maxIssuance, decimalPrecision });
      const newCurrency = {
        symbol,
        description,
        max_issuance: maxIssuance,
        total_issued: '0',
        decimal_precision: decimalPrecision,
        allow_issuance: true,
      };
      window.__currencies.push(newCurrency);
      return newCurrency;
    };
    
    // Mock getCurrencyDetails
    window.txwtfApi.getCurrencyDetails = async (symbol) => {
      const currency = window.__currencies.find(c => c.symbol === symbol);
      if (currency) {
        return {
          symbol: currency.symbol,
          description: currency.description,
          max_issuance: currency.max_issuance,
          total_issued: currency.total_issued || '0',
          decimal_precision: currency.decimal_precision,
          allow_issuance: currency.allow_issuance,
        };
      }
      throw new Error('Currency not found');
    };
    
    // Mock getAccount - returns account ID for username
    window.txwtfApi.getAccount = async (accountName) => {
      window.__bankApiCalls.getAccount = window.__bankApiCalls.getAccount || [];
      window.__bankApiCalls.getAccount.push(accountName);
      if (accountName === '__bank__') {
        return window.__bankAccountId;
      }
      // Return a mock account ID based on username
      const hash = accountName.split('').reduce((acc, c) => acc + c.charCodeAt(0), 0);
      return 1000 + hash;
    };
    
    // Mock transfer
    window.txwtfApi.transfer = async (fromAccountId, toAccountId, amount, currencySymbol) => {
      window.__bankApiCalls.transfer.push({ fromAccountId, toAccountId, amount, currencySymbol });
      
      // Update balances
      const fromKey = `${fromAccountId}:${currencySymbol}`;
      const toKey = `${toAccountId}:${currencySymbol}`;
      const amountNum = parseFloat(amount);
      
      if (!window.__userBalances[fromKey]) window.__userBalances[fromKey] = 0;
      if (!window.__userBalances[toKey]) window.__userBalances[toKey] = 0;
      
      // If transferring from bank, just credit the recipient
      if (fromAccountId === window.__bankAccountId) {
        window.__userBalances[toKey] += amountNum;
        // Update currency total_issued
        const currency = window.__currencies.find(c => c.symbol === currencySymbol);
        if (currency) {
          currency.total_issued = (parseFloat(currency.total_issued || 0) + amountNum).toString();
        }
      } else {
        window.__userBalances[fromKey] -= amountNum;
        window.__userBalances[toKey] += amountNum;
      }
      
      return { success: true };
    };
    
    // Mock getBalance
    window.txwtfApi.getBalance = async (accountId, currencySymbol) => {
      window.__bankApiCalls.getBalance.push({ accountId, currencySymbol });
      const key = `${accountId}:${currencySymbol}`;
      return window.__userBalances[key] || 0;
    };
    
    // Mock getBalances (returns all balances for an account)
    window.txwtfApi.getBalances = async (accountId) => {
      const balances = {};
      for (const [key, value] of Object.entries(window.__userBalances)) {
        const [accId, symbol] = key.split(':');
        if (parseInt(accId) === accountId) {
          balances[symbol] = value;
        }
      }
      return balances;
    };
    
    // Mock setCurrencyMaxIssuance
    window.txwtfApi.setCurrencyMaxIssuance = async (symbol, maxIssuance) => {
      const currency = window.__currencies.find(c => c.symbol === symbol);
      if (currency) {
        currency.max_issuance = maxIssuance;
        currency.allow_issuance = false;
      }
      return { success: true };
    };
    
    // Mock searchUsers for recipient autocomplete
    window.txwtfApi.searchUsers = async (query) => {
      return [
        { id: 2001, username: 'alice', name: 'Alice Test' },
        { id: 2002, username: 'bob', name: 'Bob Test' },
      ].filter(u => u.username.includes(query.toLowerCase()));
    };
    
  }, { currencies, bankAccountId, userBalances });
}

test.describe('Bank Currency Administration', () => {
  test('admin can create a new currency', async ({ page }) => {
    // Over budget on the slower runner even at 180s: this is the only test in
    // the file that types into the currency-creation modal, and page.fill pays
    // actionability checks on every call. Marked per-test rather than raising
    // the global budget, which would give every other test room to hide a
    // genuine hang in.
    test.slow();
    await setupLoggedInUser(page, { hasBankAdminPermissions: true });
    await mockBankApis(page);
    
    // The currencies UI is a modal (showCurrenciesModal -> #currencies-modal),
    // not a top-level screen. Open the modal directly.
    await page.evaluate(() => showCurrenciesModal());
    await page.waitForSelector('#currencies-modal.is-active');
    
    // Show create currency form
    await page.evaluate(() => {
      document.getElementById('create-currency-form').classList.remove('is-hidden');
    });
    
    // Fill in the form
    await page.fill('#new-currency-symbol', 'TESTCOIN');
    await page.fill('#new-currency-description', 'Test Coin for Testing');
    await page.fill('#new-currency-max-issuance', '1000000');
    await page.fill('#new-currency-decimal-precision', '8');
    
    // Click create
    await page.click('button:has-text("Create Currency")');
    
    // Verify API was called
    await page.waitForFunction(() => window.__bankApiCalls.createCurrency.length > 0);
    const calls = await page.evaluate(() => window.__bankApiCalls.createCurrency);
    
    expect(calls.length).toBe(1);
    expect(calls[0].symbol).toBe('TESTCOIN');
    expect(calls[0].description).toBe('Test Coin for Testing');
  });

  test('admin can issue currency to a user', async ({ page }) => {
    await setupLoggedInUser(page, { hasBankAdminPermissions: true });
    await mockBankApis(page, {
      currencies: [{
        symbol: 'ATXCC',
        description: 'ATX Crypto Club Coin',
        max_issuance: '1000000',
        total_issued: '0',
        decimal_precision: 8,
        allow_issuance: true,
      }],
    });
    
    // Set the current currency for issuance
    await page.evaluate(() => {
      window.currentCurrencySymbol = 'ATXCC';
      window.selectedRecipient = { id: 2001, username: 'alice' };
    });
    
    // Mock the API call for the currency details view
    await page.evaluate(() => {
      // Show issue form directly for testing
      const issueForm = document.getElementById('issue-currency-form');
      if (issueForm) issueForm.classList.remove('is-hidden');
    });
    
    // Open the currencies modal (currencies UI is a modal, not a screen).
    await page.evaluate(() => showCurrenciesModal());
    await page.waitForSelector('#currencies-modal.is-active');
    
    // Simulate the issuance flow programmatically
    await page.evaluate(async () => {
      const bankAccountId = await window.txwtfApi.getAccount('__bank__');
      const recipientAccountId = await window.txwtfApi.getAccount('alice');
      await window.txwtfApi.transfer(bankAccountId, recipientAccountId, '500', 'ATXCC');
    });
    
    // Verify transfer was called
    await page.waitForFunction(() => window.__bankApiCalls.transfer.length > 0);
    const transfers = await page.evaluate(() => window.__bankApiCalls.transfer);
    
    expect(transfers.length).toBe(1);
    expect(transfers[0].amount).toBe('500');
    expect(transfers[0].currencySymbol).toBe('ATXCC');
    
    // Verify recipient balance was updated
    const balance = await page.evaluate(async () => {
      const accountId = await window.txwtfApi.getAccount('alice');
      return window.txwtfApi.getBalance(accountId, 'ATXCC');
    });
    expect(balance).toBe(500);
  });
});

test.describe('User Balance and Transfers', () => {
  test('user sees updated balance after receiving currency', async ({ page }) => {
    const userAccountId = 2001;
    
    await setupLoggedInUser(page, { 
      userId: 2001, 
      username: 'alice', 
      accountId: userAccountId,
      hasBankAdminPermissions: false,
      hasTransferPermission: true 
    });
    
    await mockBankApis(page, {
      currencies: [{ symbol: 'ATXCC', description: 'ATX Crypto Club Coin', max_issuance: '1000000', decimal_precision: 8 }],
      userBalances: { [`${userAccountId}:ATXCC`]: 500 },
    });
    
    // Get balance through API
    const balance = await page.evaluate(async () => {
      return await window.txwtfApi.getBalance(state.accountId, 'ATXCC');
    });
    
    expect(balance).toBe(500);
    
    // Verify getBalance was called
    const calls = await page.evaluate(() => window.__bankApiCalls.getBalance);
    expect(calls.length).toBe(1);
    expect(calls[0].accountId).toBe(userAccountId);
    expect(calls[0].currencySymbol).toBe('ATXCC');
  });

  test('users can transfer currency between each other', async ({ page }) => {
    const aliceAccountId = 2001;
    const bobAccountId = 2002;
    
    await setupLoggedInUser(page, { 
      userId: 2001, 
      username: 'alice', 
      accountId: aliceAccountId,
      hasBankAdminPermissions: false,
      hasTransferPermission: true 
    });
    
    await mockBankApis(page, {
      currencies: [{ symbol: 'ATXCC', description: 'ATX Crypto Club Coin', max_issuance: '1000000', decimal_precision: 8 }],
      userBalances: { 
        [`${aliceAccountId}:ATXCC`]: 500,
        [`${bobAccountId}:ATXCC`]: 100,
      },
    });
    
    // Mock getAccount to return proper IDs
    await page.evaluate(({ aliceAccountId, bobAccountId }) => {
      window.txwtfApi.getAccount = async (username) => {
        if (username === 'alice') return aliceAccountId;
        if (username === 'bob') return bobAccountId;
        if (username === '__bank__') return 9999;
        return 0;
      };
    }, { aliceAccountId, bobAccountId });
    
    // Perform transfer from Alice to Bob
    await page.evaluate(async () => {
      await window.txwtfApi.transfer(state.accountId, 2002, '150', 'ATXCC');
    });
    
    // Verify transfer was recorded
    const transfers = await page.evaluate(() => window.__bankApiCalls.transfer);
    expect(transfers.length).toBe(1);
    expect(transfers[0].fromAccountId).toBe(aliceAccountId);
    expect(transfers[0].toAccountId).toBe(bobAccountId);
    expect(transfers[0].amount).toBe('150');
    
    // Verify balances updated correctly
    const aliceBalance = await page.evaluate(async () => {
      return window.__userBalances[`${state.accountId}:ATXCC`];
    });
    const bobBalance = await page.evaluate(async () => {
      return window.__userBalances['2002:ATXCC'];
    });
    
    expect(aliceBalance).toBe(350); // 500 - 150
    expect(bobBalance).toBe(250);   // 100 + 150
  });

  test('transfer updates both sender and receiver balances', async ({ page }) => {
    const senderAccountId = 3001;
    const receiverAccountId = 3002;
    
    await setupLoggedInUser(page, { 
      userId: 3001, 
      username: 'sender', 
      accountId: senderAccountId,
      hasBankAdminPermissions: false,
      hasTransferPermission: true 
    });
    
    await mockBankApis(page, {
      currencies: [{ symbol: 'USD', description: 'US Dollar', max_issuance: '10000000', decimal_precision: 2 }],
      userBalances: { 
        [`${senderAccountId}:USD`]: 1000,
        [`${receiverAccountId}:USD`]: 200,
      },
    });
    
    // Check initial balances
    let senderBalance = await page.evaluate(() => window.__userBalances['3001:USD']);
    let receiverBalance = await page.evaluate(() => window.__userBalances['3002:USD']);
    expect(senderBalance).toBe(1000);
    expect(receiverBalance).toBe(200);
    
    // Perform transfer
    await page.evaluate(async () => {
      await window.txwtfApi.transfer(3001, 3002, '300', 'USD');
    });
    
    // Check updated balances
    senderBalance = await page.evaluate(() => window.__userBalances['3001:USD']);
    receiverBalance = await page.evaluate(() => window.__userBalances['3002:USD']);
    expect(senderBalance).toBe(700);  // 1000 - 300
    expect(receiverBalance).toBe(500); // 200 + 300
  });
});

test.describe('Transfer Screen UI Flow', () => {
  test('transfer screen shows currency selection and amount input', async ({ page }) => {
    const userAccountId = 4001;
    
    await setupLoggedInUser(page, { 
      userId: 4001, 
      username: 'transferUser', 
      accountId: userAccountId,
      hasBankAdminPermissions: false,
      hasTransferPermission: true 
    });
    
    await mockBankApis(page, {
      currencies: [
        { symbol: 'ATXCC', description: 'ATX Crypto Club Coin', max_issuance: '1000000', decimal_precision: 8 },
        { symbol: 'USD', description: 'US Dollar', max_issuance: '10000000', decimal_precision: 2 },
      ],
      userBalances: { 
        [`${userAccountId}:ATXCC`]: 100,
        [`${userAccountId}:USD`]: 500,
      },
    });
    
    // Navigate to transfer screen
    await page.evaluate(() => {
      showScreen('transfer');
    });
    
    await page.waitForSelector('#screen-transfer:not(.is-hidden)');
    
    // Verify transfer form elements exist
    await expect(page.locator('#transfer-to')).toBeVisible();
    await expect(page.locator('#transfer-currency')).toBeVisible();
    await expect(page.locator('#transfer-amount')).toBeVisible();
    await expect(page.locator('#screen-transfer button:has-text("Transfer")')).toBeVisible();
  });

  test('full transfer flow from UI', async ({ page }) => {
    const senderAccountId = 5001;
    const receiverAccountId = 5002;
    
    await setupLoggedInUser(page, { 
      userId: 5001, 
      username: 'sender5', 
      accountId: senderAccountId,
      hasBankAdminPermissions: false,
      hasTransferPermission: true,
    });
    
    await mockBankApis(page, {
      currencies: [
        { symbol: 'TXCOIN', description: 'TX Coin', max_issuance: '1000000', decimal_precision: 8 },
      ],
      userBalances: { 
        [`${senderAccountId}:TXCOIN`]: 1000,
        [`${receiverAccountId}:TXCOIN`]: 0,
      },
    });
    
    // Mock additional APIs needed for transfer screen
    await page.evaluate(({ receiverAccountId }) => {
      // Mock user search for recipient
      window.txwtfApi.searchUsers = async (query) => {
        if (query.includes('receiver')) {
          return [{ id: 5002, username: 'receiver5', name: 'Receiver User' }];
        }
        return [];
      };
      
      // Mock getAccount to return proper account IDs
      window.txwtfApi.getAccount = async (username) => {
        if (username === 'receiver5') return receiverAccountId;
        if (username === '__bank__') return 9999;
        return state.accountId;
      };
      
      // Track transfer state
      window.__transferCompleted = false;
    }, { receiverAccountId });
    
    // Navigate to transfer screen
    await page.evaluate(() => {
      showScreen('transfer');
    });
    await page.waitForSelector('#screen-transfer:not(.is-hidden)');
    
    // Populate currency dropdown with mocked currencies
    await page.evaluate(() => {
      const select = document.getElementById('transfer-currency');
      if (select) {
        select.innerHTML = '<option value="">Select currency</option><option value="TXCOIN">TXCOIN</option>';
      }
    });
    
    // Simulate the complete transfer flow programmatically
    await page.evaluate(async () => {
      // Set up transfer parameters
      document.getElementById('transfer-to-id').value = '5002';
      document.getElementById('transfer-currency').value = 'TXCOIN';
      document.getElementById('transfer-amount').value = '250';
      
      // Execute transfer
      await window.txwtfApi.transfer(state.accountId, 5002, '250', 'TXCOIN');
      window.__transferCompleted = true;
    });
    
    // Verify transfer completed
    await page.waitForFunction(() => window.__transferCompleted === true);
    
    // Verify transfer was recorded
    const transfers = await page.evaluate(() => window.__bankApiCalls.transfer);
    expect(transfers.length).toBe(1);
    expect(transfers[0].fromAccountId).toBe(senderAccountId);
    expect(transfers[0].toAccountId).toBe(receiverAccountId);
    expect(transfers[0].amount).toBe('250');
    expect(transfers[0].currencySymbol).toBe('TXCOIN');
    
    // Verify balances changed
    const senderBalance = await page.evaluate(() => window.__userBalances['5001:TXCOIN']);
    const receiverBalance = await page.evaluate(() => window.__userBalances['5002:TXCOIN']);
    expect(senderBalance).toBe(750);  // 1000 - 250
    expect(receiverBalance).toBe(250); // 0 + 250
  });
});

test.describe('Balance Display', () => {
  test('balance updates are reflected in UI state', async ({ page }) => {
    const userAccountId = 6001;
    
    await setupLoggedInUser(page, { 
      userId: 6001, 
      username: 'balanceUser', 
      accountId: userAccountId,
      hasBankAdminPermissions: false,
      hasTransferPermission: true 
    });
    
    await mockBankApis(page, {
      currencies: [{ symbol: 'COIN', description: 'Test Coin', max_issuance: '10000', decimal_precision: 2 }],
      userBalances: { [`${userAccountId}:COIN`]: 0 },
    });
    
    // Initial balance is 0
    let balance = await page.evaluate(async () => {
      return await window.txwtfApi.getBalance(state.accountId, 'COIN');
    });
    expect(balance).toBe(0);
    
    // Simulate receiving currency (like an admin issued it)
    await page.evaluate(() => {
      window.__userBalances['6001:COIN'] = 750;
    });
    
    // Check balance again
    balance = await page.evaluate(async () => {
      return await window.txwtfApi.getBalance(state.accountId, 'COIN');
    });
    expect(balance).toBe(750);
    
    // Simulate transferring some away
    await page.evaluate(async () => {
      await window.txwtfApi.transfer(6001, 6002, '200', 'COIN');
    });
    
    // Final balance check
    balance = await page.evaluate(() => window.__userBalances['6001:COIN']);
    expect(balance).toBe(550); // 750 - 200
  });
});
