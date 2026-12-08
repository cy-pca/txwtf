/**
 * TX.WTF API Client
 * Handles all communication with the txwtf backend API
 */

class TxwtfAPI {
    constructor(baseUrl = '') {
        this.baseUrl = baseUrl;
        // From config.json (loadRuntimeConfig); empty means this page's origin.
        this.wsBase = '';
        this.publicBase = '';
        this.configReady = null;
        this.token = null;
    }

    /**
     * Load the SPA's runtime config, config.json beside index.html
     * (docs/FRONTEND.md#runtime-config). Its keys are optional: `api_base`
     * names the backend, `ws_base` its WebSocket origin, and `public_base`
     * the origin for share, embed, /l/ and /social/p/ links. An absent or
     * empty file keeps this page's origin, as when the backend serves the
     * SPA. Requests wait for it once it has started.
     */
    loadRuntimeConfig(url = '/static/config.json') {
        if (!this.configReady) {
            this.configReady = fetch(url, { cache: 'no-cache' })
                .then(response => (response.ok ? response.json() : {}))
                .catch(() => ({}))
                .then(config => {
                    this.applyRuntimeConfig(config);
                    return config;
                });
        }
        return this.configReady;
    }

    applyRuntimeConfig(config) {
        if (!config || typeof config !== 'object') return;
        const base = value =>
            typeof value === 'string' ? value.trim().replace(/\/+$/, '') : '';
        if (base(config.api_base)) this.baseUrl = base(config.api_base);
        this.wsBase = base(config.ws_base);
        this.publicBase = base(config.public_base);
    }

    /**
     * URL of a backend path, e.g. api.url('/stats/public'), for the few calls
     * that don't go through request().
     */
    url(path) {
        return `${this.baseUrl}${path}`;
    }

    /**
     * Public URL of a path, for links people share or embed: public_base,
     * else this page's origin.
     */
    publicUrl(path) {
        const origin = this.publicBase
            || (typeof window !== 'undefined' ? window.location.origin : '');
        return `${origin}${path}`;
    }

    /**
     * Set the JWT token for authenticated requests
     */
    setToken(token) {
        this.token = token;
        if (token) {
            localStorage.setItem('txwtf_token', token);
        } else {
            localStorage.removeItem('txwtf_token');
        }
    }

    /**
     * Get token from storage
     */
    loadToken() {
        this.token = localStorage.getItem('txwtf_token');
        return this.token;
    }

    /**
     * Clear the stored token
     */
    clearToken() {
        this.token = null;
        localStorage.removeItem('txwtf_token');
    }

    /**
     * Set a callback for handling session expiry (401 errors)
     */
    setSessionExpiredCallback(callback) {
        this.onSessionExpired = callback;
    }

    /**
     * Set a callback for a refusal by the server's country policy (a 403
     * with error "CountryRefused"); it gets the response body.
     */
    setCountryRefusedCallback(callback) {
        this.onCountryRefused = callback;
    }

    /**
     * Make an API request
     */
    async request(method, endpoint, data = null, authenticated = true) {
        if (this.configReady) await this.configReady;
        let endpointWithQuery = endpoint;

        // GET (and other bodyless methods) carry `data` as a URL query string
        // rather than a request body (#295). Skip null/undefined values so they
        // do not serialize as the literal strings "null"/"undefined".
        const isBodyMethod =
            method === 'POST' || method === 'PUT' || method === 'DELETE';
        if (data && !isBodyMethod) {
            const params = new URLSearchParams();
            for (const [key, value] of Object.entries(data)) {
                if (value === null || value === undefined) continue;
                params.append(key, value);
            }
            const query = params.toString();
            if (query) {
                endpointWithQuery +=
                    (endpoint.includes('?') ? '&' : '?') + query;
            }
        }

        const url = `${this.baseUrl}${endpointWithQuery}`;
        const headers = {
            'Content-Type': 'application/json',
        };

        if (authenticated && this.token) {
            headers['Authorization'] = `Bearer ${this.token}`;
        }

        const options = {
            method,
            headers,
            mode: 'cors',
        };

        if (data && isBodyMethod) {
            options.body = JSON.stringify(data);
        }

        const response = await fetch(url, options);

        if (!response.ok) {
            const errorData = await response.json().catch(() => ({}));
            let detail = errorData.detail;
            if (Array.isArray(detail)) {
                // FastAPI validation errors return detail as array of objects
                detail = detail.map(e => {
                    const loc = (e.loc || []).slice(1).join(' → ') || '';
                    return loc ? `${loc}: ${e.msg}` : (e.msg || JSON.stringify(e));
                }).join('; ');
            } else if (typeof detail === 'object' && detail !== null) {
                detail = JSON.stringify(detail);
            }
            const error = new Error(detail || `HTTP ${response.status}`);
            error.status = response.status;
            error.data = errorData;
            
            // The server's country policy refused this request. Say why once,
            // in one line, wherever it happened.
            if (response.status === 403 && errorData.error === 'CountryRefused' && this.onCountryRefused) {
                this.onCountryRefused(errorData);
            }

            // Handle session expiry centrally.
            // A 401 with detail "(AccessDenied)" is a permission failure for an
            // authorized session, not an invalid/expired session. Do NOT clear
            // the token in that case — otherwise the user is logged out merely
            // for hitting an endpoint they lack permission for.
            const detailStr = typeof errorData.detail === 'string' ? errorData.detail : '';
            const isAccessDenied = /\(AccessDenied\)/.test(detailStr);
            if (response.status === 401 && authenticated && this.token && !isAccessDenied) {
                console.log('Session expired or invalid, clearing token');
                this.clearToken();
                if (this.onSessionExpired) {
                    this.onSessionExpired();
                }
            }
            
            throw error;
        }

        // Handle empty responses
        const text = await response.text();
        if (!text) {
            return null;
        }

        const trimmed = text.trim();
        const contentType = response.headers.get('content-type') || '';
        const looksJson = contentType.includes('application/json') || trimmed.startsWith('{') || trimmed.startsWith('[');

        if (!looksJson) {
            const error = new Error(`Expected JSON response but received ${contentType || 'non-JSON data'}`);
            error.status = response.status;
            error.data = trimmed.slice(0, 200);
            throw error;
        }

        try {
            return JSON.parse(trimmed);
        } catch (parseError) {
            parseError.status = response.status;
            parseError.data = trimmed.slice(0, 200);
            parseError.message = `Unable to parse JSON response: ${parseError.message}`;
            throw parseError;
        }
    }

    // ==================== Root ====================

    async getInfo() {
        return this.request('GET', '/', null, false);
    }

    // ==================== User ====================

    async register(username, password, verifyPassword, name, email, inviteCode = null, autoCreateMailbox = false) {
        const data = {
            username,
            password,
            verify_password: verifyPassword,
            name,
            email,
            add_user_to_default_group: true,
            auto_create_mailbox: !!autoCreateMailbox
        };
        if (inviteCode) {
            data.invite_code = inviteCode;
        }
        return this.request('POST', '/user/register', data, false);
    }

    async login(username, password, expireDelta = null) {
        const data = { username, password };
        if (expireDelta !== null) {
            data.expire_delta = expireDelta;
        }
        return this.request('POST', '/user/login', data, false);
    }

    /**
     * Second step of a login that answered { two_factor_required: true }:
     * the challenge handle from that response plus the emailed 6-digit code.
     * Resolves to the normal login response (token, user, ...).
     */
    async verifyLoginTwoFactor(challenge, code) {
        return this.request('POST', '/user/login/2fa', { challenge, code }, false);
    }

    async logout(all = false) {
        const endpoint = all ? '/user/logout?all=true' : '/user/logout';
        return this.request('POST', endpoint, {});
    }

    async getSelf() {
        return this.request('GET', '/user/');
    }

    async getUser(userId = null, username = null) {
        const params = new URLSearchParams();
        if (userId) params.append('user_id', userId);
        if (username) params.append('username', username);
        const query = params.toString() ? `?${params.toString()}` : '';
        return this.request('GET', `/user/all${query}`);
    }

    async getUserSessions(verifiedOnly = true) {
        return this.request('GET', `/user/sessions?verified_only=${verifiedOnly}`);
    }

    async getUsersGroups(userId) {
        return this.request('GET', `/user/groups?user_id=${userId}`);
    }

    async getUsersGroupMemberships(userId) {
        return this.request('GET', `/user/memberships?user_id=${userId}`);
    }

    /**
     * Get a paginated list of users with optional filtering.
     * @param {Object} options - Query options
     * @param {number} [options.limit=50] - Maximum users to return
     * @param {number} [options.offset=0] - Number of users to skip
     * @param {string} [options.username] - Filter by username (partial match)
     * @param {string} [options.name] - Filter by name (partial match)
     * @param {string} [options.email] - Filter by email (partial match)
     * @param {string} [options.emailDomain] - Filter by email domain
     * @param {number} [options.groupId] - Filter by group membership
     * @param {string} [options.orderBy='id'] - Field to order by
     * @param {boolean} [options.orderDesc=false] - Order descending
     * @returns {Promise<{users: Array, total_count: number, limit: number, offset: number}>}
     */
    async getUsersPaginated({
        limit = 50,
        offset = 0,
        username = null,
        name = null,
        email = null,
        emailDomain = null,
        groupId = null,
        minEngagementScore = null,
        maxEngagementScore = null,
        isMonetized = null,
        orderBy = 'id',
        orderDesc = false
    } = {}) {
        const params = new URLSearchParams({
            limit: limit.toString(),
            offset: offset.toString(),
            order_by: orderBy,
            order_desc: orderDesc.toString(),
        });
        if (username !== null) params.set('username', username);
        if (name !== null) params.set('name', name);
        if (email !== null) params.set('email', email);
        if (emailDomain !== null) params.set('email_domain', emailDomain);
        if (groupId !== null) params.set('group_id', groupId.toString());
        if (minEngagementScore !== null) params.set('min_engagement_score', String(minEngagementScore));
        if (maxEngagementScore !== null) params.set('max_engagement_score', String(maxEngagementScore));
        if (isMonetized !== null) params.set('is_monetized', String(isMonetized));
        return this.request('GET', '/user/list?' + params.toString());
    }

    /**
     * Get a user's full profile including their group memberships.
     * @param {number} userId - The user ID
     * @returns {Promise<Object>} User profile with groups
     */
    async getUserProfile(userId) {
        return this.request('GET', `/user/profile/${userId}`);
    }

    /**
     * Update a user's profile.
     * @param {number} userId - The user ID to update
     * @param {Object} updates - Object with fields to update
     * @returns {Promise<Object>} Updated user profile
     */
    async updateUser(userId, updates) {
        return this.request('PUT', '/user/update', {
            user_id: userId,
            ...updates
        });
    }

    /**
     * Set a user's system admin status (super admin only)
     * @param {number} userId - The user ID to modify
     * @param {boolean} isAdmin - Whether the user should be an admin
     * @returns {Promise<Object>} Updated user profile
     */
    async setUserAdmin(userId, isAdmin) {
        return this.request('PUT', '/group/user/sysadmin', {
            user_id: userId,
            is_admin: isAdmin
        });
    }

    /**
     * Set a user's password (super admin only)
     * @param {number} userId - The user ID to modify
     * @param {string} newPassword - The new password
     * @param {boolean} forceChangeOnLogin - Whether to require password change on next login
     * @returns {Promise<Object>} Response
     */
    async setUserPassword(userId, newPassword, forceChangeOnLogin = false) {
        return this.request('PUT', '/group/user/password', {
            user_id: userId,
            new_password: newPassword,
            force_change_on_login: forceChangeOnLogin
        });
    }

    /**
     * Change the current user's own password
     * @param {string} currentPassword - The current password for verification
     * @param {string} newPassword - The new password to set
     * @returns {Promise<Object>} Response
     */
    async changeOwnPassword(currentPassword, newPassword) {
        return this.request('PUT', '/group/user/password/self', {
            current_password: currentPassword,
            new_password: newPassword
        });
    }

    // ==================== User Status ====================

    /**
     * Get current user's status
     * @returns {Promise<Object>} Status response with user_id, username, status
     */
    async getMyStatus() {
        return this.request('GET', '/user/status');
    }

    /**
     * Set current user's status
     * @param {string} status - Status to set: 'online', 'busy', 'dnd', 'invisible'
     * @returns {Promise<Object>} Updated status response
     */
    async setMyStatus(status) {
        return this.request('PUT', '/user/status', { status });
    }

    /**
     * Get another user's public status
     * @param {string} username - The username to get status for
     * @returns {Promise<Object>} Status response with user_id, username, status
     */
    async getUserStatus(username) {
        return this.request('GET', `/user/${username}/status`);
    }

    // ==================== Groups ====================

    async getGroups() {
        return this.request('GET', '/group/all');
    }

    async getGroup(groupId = null, groupName = null) {
        const params = new URLSearchParams();
        if (groupId) params.append('group_id', groupId);
        if (groupName) params.append('group_name', groupName);
        const query = params.toString() ? `?${params.toString()}` : '';
        return this.request('GET', `/group/${query}`);
    }

    async hasGroup(groupId = null, groupName = null) {
        const params = new URLSearchParams();
        if (groupId) params.append('group_id', groupId);
        if (groupName) params.append('group_name', groupName);
        const query = params.toString() ? `?${params.toString()}` : '';
        return this.request('GET', `/group/has${query}`);
    }

    async createGroup(groupName, description = null, permissions = [], addCreatorToGroup = false) {
        return this.request('POST', '/group/', {
            group_name: groupName,
            description,
            permissions,
            add_creator_to_group: addCreatorToGroup
        });
    }

    async removeGroup(groupName) {
        return this.request('DELETE', `/group/?group_name=${encodeURIComponent(groupName)}`);
    }

    async isUserInGroup(groupId, userId) {
        return this.request('GET', `/group/contains?group_id=${groupId}&user_id=${userId}`);
    }

    async getGroupUsers(groupId) {
        return this.request('GET', `/group/user?group_id=${groupId}`);
    }

    async getGroupMembers(groupId) {
        return this.request('GET', `/group/members?group_id=${groupId}`);
    }

    async addUserToGroup(groupId, userId, isGroupAdmin = false) {
        return this.request('POST', '/group/user', {
            group_id: groupId,
            user_id: userId,
            is_group_admin: isGroupAdmin
        });
    }

    async removeUserFromGroup(groupId, userId) {
        return this.request('DELETE', '/group/user', {
            group_id: groupId,
            user_id: userId
        });
    }

    async setUserGroupAdmin(groupId, userId, isGroupAdmin) {
        return this.request('PUT', '/group/user/admin', {
            group_id: groupId,
            user_id: userId,
            is_group_admin: isGroupAdmin
        });
    }

    async getGroupDescription(groupName) {
        return this.request('GET', `/group/desc?group_name=${encodeURIComponent(groupName)}`);
    }

    async setGroupDescription(groupName, description) {
        return this.request('PUT', '/group/desc', {
            group_name: groupName,
            description
        });
    }

    // ==================== Permissions ====================

    async getUserPermissions(userId) {
        return this.request('GET', `/perms/user?user_id=${userId}`);
    }

    async addGroupPermission(groupId, permissionCodes) {
        return this.request('POST', '/perms/', {
            group_id: groupId,
            permission_codes: permissionCodes
        });
    }

    async removeGroupPermission(groupId, permissionCodes) {
        return this.request('DELETE', `/perms/?group_id=${groupId}`, permissionCodes);
    }

    async getPermissionCodes() {
        return this.request('GET', '/perms/codes', null, false);
    }

    // ==================== Bank ====================

    async getBalance(accountId, currencySymbol) {
        return this.request('GET', `/bank/balance?account_id=${accountId}&currency_symbol=${encodeURIComponent(currencySymbol)}`);
    }

    async getAccounts(pattern = null, currentUserOnly = false) {
        const params = new URLSearchParams();
        if (pattern) params.append('pattern', pattern);
        if (currentUserOnly) params.append('current_user_only', 'true');
        const query = params.toString() ? `?${params.toString()}` : '';
        return this.request('GET', `/bank/accounts${query}`);
    }

    async getCurrencies() {
        return this.request('GET', '/bank/currencies');
    }

    async getNumAccounts() {
        return this.request('GET', '/bank/accounts/count');
    }

    async transfer(fromAccountId, toAccountId, amount, currencySymbol) {
        return this.request('POST', '/bank/transfer', {
            from_account_id: fromAccountId,
            to_account_id: toAccountId,
            amount: amount.toString(),
            currency_symbol: currencySymbol
        });
    }

    async getAccountName(accountId) {
        return this.request('GET', `/bank/accounts/name?account_id=${accountId}`);
    }

    async setAccountName(accountId, accountName) {
        return this.request('PUT', `/bank/accounts/name?account_id=${accountId}&account_name=${encodeURIComponent(accountName)}`);
    }

    async getAccount(accountName) {
        return this.request('GET', `/bank/account?account_name=${encodeURIComponent(accountName)}`);
    }

    async getLedger(accountId, currencySymbol = null) {
        const params = new URLSearchParams();
        params.append('account_id', accountId);
        if (currencySymbol) params.append('currency_symbol', currencySymbol);
        return this.request('GET', `/bank/ledger?${params.toString()}`);
    }

    async getLedgerPaginated(accountId, currencySymbol = null, limit = 100, offset = 0, orderDesc = true) {
        const params = new URLSearchParams();
        params.append('account_id', accountId);
        if (currencySymbol) params.append('currency_symbol', currencySymbol);
        params.append('limit', limit);
        params.append('offset', offset);
        params.append('order_desc', orderDesc);
        return this.request('GET', `/bank/ledger/paginated?${params.toString()}`);
    }

    async getCurrencyDescription(currencySymbol) {
        return this.request('GET', `/bank/currencies/description?currency_symbol=${encodeURIComponent(currencySymbol)}`);
    }

    async setCurrencyDescription(currencySymbol, currencyDesc) {
        return this.request('PUT', '/bank/currencies/description', {
            currency_symbol: currencySymbol,
            currency_desc: currencyDesc
        });
    }

    async getCurrencySymbol(currencyId) {
        return this.request('GET', `/bank/currencies/symbol?currency_id=${currencyId}`);
    }

    async getCurrencyId(currencySymbol) {
        return this.request('GET', `/bank/currencies/id?currency_symbol=${encodeURIComponent(currencySymbol)}`);
    }

    async getCurrenciesDetails() {
        return this.request('GET', '/bank/currencies/details');
    }

    async getCurrencyDetails(currencySymbol) {
        return this.request('GET', `/bank/currency/details?currency_symbol=${encodeURIComponent(currencySymbol)}`);
    }

    async setCurrencyMaxIssuance(currencySymbol, maxIssuance) {
        return this.request('PUT', '/bank/currency/max_issuance', {
            currency_symbol: currencySymbol,
            max_issuance: maxIssuance.toString()
        });
    }

    async createCurrency(symbol, description = '', maxIssuance = '0', decimalPrecision = 8) {
        return this.request('POST', '/bank/currency', {
            symbol: symbol,
            description: description,
            max_issuance: maxIssuance.toString(),
            decimal_precision: decimalPrecision
        });
    }

    // ==================== Wallet ====================

    async sendFederatedTransfer({ toActor, amount, currency, memo = null }) {
        if (!toActor) {
            throw new Error('toActor is required');
        }
        if (!currency) {
            throw new Error('currency is required');
        }
        const payload = { to_actor: toActor, amount: String(amount), currency };
        if (memo) {
            payload.memo = memo;
        }
        return this.request('POST', '/wallet/federation/transfer', payload);
    }

    async getFederatedTransfers(limit = 50) {
        const params = new URLSearchParams({ limit: String(limit) });
        return this.request('GET', `/wallet/federation/transfers?${params.toString()}`);
    }

    async getWalletDepositAddress(currencySymbol) {
        if (!currencySymbol) {
            throw new Error('currencySymbol is required');
        }
        return this.request('GET', `/wallet/deposit/address/${encodeURIComponent(currencySymbol.toUpperCase())}`);
    }

    async getWalletDepositHistory({ currencySymbol = null, limit = 25, offset = 0 } = {}) {
        const params = new URLSearchParams();
        params.append('limit', limit);
        params.append('offset', offset);
        if (currencySymbol) {
            params.append('currency_symbol', currencySymbol.toUpperCase());
        }
        return this.request('GET', `/wallet/deposit/history?${params.toString()}`);
    }

    async getWalletWithdrawalHistory({ currencySymbol = null, limit = 25, offset = 0 } = {}) {
        const params = new URLSearchParams();
        params.append('limit', limit);
        params.append('offset', offset);
        if (currencySymbol) {
            params.append('currency_symbol', currencySymbol.toUpperCase());
        }
        return this.request('GET', `/wallet/withdrawal/history?${params.toString()}`);
    }

    async createWalletWithdrawal({ accountId, currencySymbol, toAddress, amount, userFeeRate = null }) {
        if (!accountId || !currencySymbol || !toAddress || amount === undefined || amount === null) {
            throw new Error('accountId, currencySymbol, toAddress, and amount are required');
        }
        const payload = {
            account_id: accountId,
            currency_symbol: currencySymbol.toUpperCase(),
            to_address: toAddress,
            amount: amount.toString(),
        };
        if (userFeeRate !== null && userFeeRate !== undefined && userFeeRate !== '') {
            payload.user_fee_rate = userFeeRate.toString();
        }
        return this.request('POST', '/wallet/withdrawal', payload);
    }

    async estimateWalletFee(currencySymbol, userFeeRate = null) {
        if (!currencySymbol) {
            throw new Error('currencySymbol is required');
        }
        const params = new URLSearchParams();
        params.append('currency_symbol', currencySymbol.toUpperCase());
        if (userFeeRate !== null && userFeeRate !== undefined && userFeeRate !== '') {
            params.append('user_fee_rate', userFeeRate.toString());
        }
        return this.request('GET', `/wallet/withdrawal/fee-estimate?${params.toString()}`);
    }

    async getWalletSettings(currencySymbol) {
        if (!currencySymbol) {
            throw new Error('currencySymbol is required');
        }
        return this.request('GET', `/wallet/settings/${encodeURIComponent(currencySymbol.toUpperCase())}`);
    }

    async updateWalletSettings(currencySymbol, payload) {
        if (!currencySymbol) {
            throw new Error('currencySymbol is required');
        }
        if (!payload || typeof payload !== 'object') {
            throw new Error('payload is required');
        }
        return this.request('PUT', `/wallet/settings/${encodeURIComponent(currencySymbol.toUpperCase())}`, payload);
    }

    async getWalletAdminStatus(currencySymbol) {
        if (!currencySymbol) {
            throw new Error('currencySymbol is required');
        }
        return this.request('GET', `/wallet/admin/status/${encodeURIComponent(currencySymbol.toUpperCase())}`);
    }

    async getWalletReserveSnapshot(currencySymbol) {
        if (!currencySymbol) {
            throw new Error('currencySymbol is required');
        }
        return this.request('GET', `/wallet/admin/reserve/${encodeURIComponent(currencySymbol.toUpperCase())}`);
    }

    async loadWalletDaemon(currencySymbol, walletName) {
        if (!currencySymbol || !walletName) {
            throw new Error('currencySymbol and walletName are required');
        }
        return this.request('POST', `/wallet/admin/load/${encodeURIComponent(currencySymbol.toUpperCase())}`, {
            wallet_name: walletName,
        });
    }

    async unloadWalletDaemon(currencySymbol) {
        if (!currencySymbol) {
            throw new Error('currencySymbol is required');
        }
        return this.request('POST', `/wallet/admin/unload/${encodeURIComponent(currencySymbol.toUpperCase())}`);
    }

    async backupWalletDaemon(currencySymbol, destination) {
        if (!currencySymbol || !destination) {
            throw new Error('currencySymbol and destination are required');
        }
        return this.request('POST', `/wallet/admin/backup/${encodeURIComponent(currencySymbol.toUpperCase())}`, {
            destination,
        });
    }

    async exportWalletKeys(currencySymbol, exportPath) {
        if (!currencySymbol || !exportPath) {
            throw new Error('currencySymbol and exportPath are required');
        }
        return this.request('POST', `/wallet/admin/export/${encodeURIComponent(currencySymbol.toUpperCase())}`, {
            export_path: exportPath,
        });
    }

    async importWalletKeys(currencySymbol, importPath) {
        if (!currencySymbol || !importPath) {
            throw new Error('currencySymbol and importPath are required');
        }
        return this.request('POST', `/wallet/admin/import/${encodeURIComponent(currencySymbol.toUpperCase())}`, {
            import_path: importPath,
        });
    }

    async getWalletPendingWithdrawals({ limit = 25, offset = 0 } = {}) {
        const params = new URLSearchParams();
        params.append('limit', limit);
        params.append('offset', offset);
        return this.request('GET', `/wallet/admin/pending-withdrawals?${params.toString()}`);
    }

    async approveWalletWithdrawalAdmin(withdrawalId) {
        if (!withdrawalId && withdrawalId !== 0) {
            throw new Error('withdrawalId is required');
        }
        return this.request('POST', `/wallet/admin/approve/${encodeURIComponent(withdrawalId)}`);
    }

    async rejectWalletWithdrawalAdmin(withdrawalId) {
        if (!withdrawalId && withdrawalId !== 0) {
            throw new Error('withdrawalId is required');
        }
        return this.request('POST', `/wallet/admin/reject/${encodeURIComponent(withdrawalId)}`);
    }

    // ==================== Market ====================

    async addLimitOrder(accountId, currencySymbol, exchangeCurrencySymbol, amount, exchangeAmount) {
        return this.request('POST', '/market/limit_order', {
            account_id: accountId,
            currency_symbol: currencySymbol,
            exchange_currency_symbol: exchangeCurrencySymbol,
            amount: amount.toString(),
            exchange_amount: exchangeAmount.toString()
        });
    }

    async cancelLimitOrder(orderId) {
        return this.request('POST', '/market/limit_order/cancel', {
            order_id: orderId
        });
    }

    async getLastPrice(symbol1, symbol2) {
        return this.request('GET', `/market/last_price?symbol1=${encodeURIComponent(symbol1)}&symbol2=${encodeURIComponent(symbol2)}`);
    }

    async getOrders(accountId, currencySymbol = null) {
        const params = new URLSearchParams();
        params.append('account_id', accountId);
        if (currencySymbol) params.append('currency_symbol', currencySymbol);
        return this.request('GET', `/market/orders?${params.toString()}`);
    }

    async getOrderBook(baseSymbol, quoteSymbol, limit = 50) {
        const params = new URLSearchParams();
        params.append('base_symbol', baseSymbol);
        params.append('quote_symbol', quoteSymbol);
        params.append('limit', limit);
        return this.request('GET', `/market/order_book?${params.toString()}`);
    }

    async getOrderBookBinned(baseSymbol, quoteSymbol, numBins = 20) {
        const params = new URLSearchParams();
        params.append('base_symbol', baseSymbol);
        params.append('quote_symbol', quoteSymbol);
        params.append('num_bins', numBins);
        return this.request('GET', `/market/order_book/binned?${params.toString()}`);
    }

    async getTrades(baseSymbol, quoteSymbol, limit = 100, offset = 0) {
        const params = new URLSearchParams();
        params.append('base_symbol', baseSymbol);
        params.append('quote_symbol', quoteSymbol);
        params.append('limit', limit);
        params.append('offset', offset);
        return this.request('GET', `/market/trades?${params.toString()}`);
    }

    async get24hVolume(baseSymbol, quoteSymbol) {
        const params = new URLSearchParams();
        params.append('base_symbol', baseSymbol);
        params.append('quote_symbol', quoteSymbol);
        return this.request('GET', `/market/volume_24h?${params.toString()}`);
    }

    async getAllTrades(limit = 100, offset = 0) {
        const params = new URLSearchParams();
        params.append('limit', limit);
        params.append('offset', offset);
        return this.request('GET', `/market/trades/all?${params.toString()}`);
    }

    async getPriceChange(baseSymbol, quoteSymbol, hours = 24) {
        const params = new URLSearchParams();
        params.append('base_symbol', baseSymbol);
        params.append('quote_symbol', quoteSymbol);
        params.append('hours', hours);
        return this.request('GET', `/market/price_change?${params.toString()}`);
    }

    async getCandlesticks(baseSymbol, quoteSymbol, interval = '1h', limit = 100) {
        const params = new URLSearchParams();
        params.append('base_symbol', baseSymbol);
        params.append('quote_symbol', quoteSymbol);
        params.append('interval', interval);
        params.append('limit', limit);
        return this.request('GET', `/market/candlesticks?${params.toString()}`);
    }

    async getMarketFee() {
        return this.request('GET', '/market/fee');
    }

    async getTradingPairs(quoteSymbol = null) {
        if (quoteSymbol) {
            return this.request('GET', `/market/pairs?quote_symbol=${encodeURIComponent(quoteSymbol)}`);
        }
        return this.request('GET', '/market/pairs');
    }

    async marketOrder(accountId, side, baseSymbol, quoteSymbol, amount, slippagePercent = 1.0) {
        return this.request('POST', '/market/market_order', {
            account_id: accountId,
            side: side,
            base_symbol: baseSymbol,
            quote_symbol: quoteSymbol,
            amount: amount.toString(),
            slippage_percent: slippagePercent.toString()
        });
    }

    async setCurrencyDecimalPrecision(currencySymbol, decimalPrecision) {
        return this.request('PUT', '/bank/currency/decimal_precision', {
            currency_symbol: currencySymbol,
            decimal_precision: decimalPrecision
        });
    }

    // ==================== Auth ====================

    async getAuthSessions(verifiedOnly = true) {
        return this.request('GET', `/auth/sessions?verified_only=${verifiedOnly}`);
    }

    async deactivateSession(sessionUuid) {
        return this.request('POST', '/auth/deactivate', {
            session_uuid: sessionUuid
        });
    }

    // ==================== Site ====================

    async getSiteInfo() {
        return this.request('GET', '/social/site-info', null, false);
    }

    async getSiteTitle() {
        return this.request('GET', '/site/title', null, false);
    }

    async setSiteTitle(title) {
        return this.request('PUT', '/site/title', { title });
    }

    async getSiteDescription() {
        return this.request('GET', '/site/description', null, false);
    }

    async setSiteDescription(description) {
        return this.request('PUT', '/site/description', { description });
    }

    async getSiteLogo() {
        return this.request('GET', '/site/logo', null, false);
    }

    async setSiteLogo(url) {
        return this.request('PUT', '/site/logo', { url });
    }

    async getSiteLogoSmall() {
        return this.request('GET', '/site/logo/small', null, false);
    }

    async setSiteLogoSmall(url) {
        return this.request('PUT', '/site/logo/small', { url });
    }

    // Site logo as file attachment
    async getSiteLogoFileId() {
        return this.request('GET', '/site/logo/file');
    }

    async setSiteLogoFileId(fileId) {
        return this.request('PUT', '/site/logo/file', { file_id: fileId });
    }

    async getSiteLogoSmallFileId() {
        return this.request('GET', '/site/logo/small/file');
    }

    async setSiteLogoSmallFileId(fileId) {
        return this.request('PUT', '/site/logo/small/file', { file_id: fileId });
    }

    // Login hero (per-instance background image) as file attachment
    async getSiteLoginHeroFileId() {
        return this.request('GET', '/site/login-hero/file');
    }

    async setSiteLoginHeroFileId(fileId) {
        return this.request('PUT', '/site/login-hero/file', { file_id: fileId });
    }

    // Login hero as a direct URL string (takes precedence over the file id;
    // reliable where object storage exposes no public file URL).
    async getSiteLoginHeroUrl() {
        return this.request('GET', '/site/login-hero/url');
    }

    async setSiteLoginHeroUrl(url) {
        return this.request('PUT', '/site/login-hero/url', { url });
    }

    // ==================== Files ====================

    /**
     * Get file info by ID
     * @param {number} fileId - The file ID
     * @returns {Promise<Object>} File info with id, original_name, mime_type, file_size, url
     */
    async getFile(fileId) {
        return this.request('GET', `/social/files/${fileId}`);
    }

    /**
     * List user files with optional filters
     * @param {Object} options - Filter options
     * @param {number} options.user_id - User ID (optional, defaults to current user)
     * @param {string} options.mime_type_prefix - Filter by MIME type prefix (e.g., 'image/')
     * @param {boolean} options.is_global - If true, filter to only global files
     * @param {boolean} options.include_global - Include globally shared files (default true)
     * @param {boolean} options.include_group_shared - Include group-shared files (default true)
     * @param {boolean} options.only_shared - Only return shared files
     * @param {number} options.limit - Max files to return
     * @param {number} options.offset - Offset for pagination
     * @returns {Promise<Array>} Array of file objects
     */
    async getFiles(options = {}) {
        const params = new URLSearchParams();
        if (options.user_id) params.append('user_id', options.user_id);
        if (options.mime_type_prefix) params.append('mime_type_prefix', options.mime_type_prefix);
        if (options.include_global !== undefined) params.append('include_global', options.include_global);
        if (options.include_group_shared !== undefined) params.append('include_group_shared', options.include_group_shared);
        if (options.only_shared !== undefined) params.append('only_shared', options.only_shared);
        if (options.limit) params.append('limit', options.limit);
        if (options.offset) params.append('offset', options.offset);
        
        const queryString = params.toString();
        const url = queryString ? `/social/files?${queryString}` : '/social/files';
        const response = await this.request('GET', url);
        
        // Handle is_global filter client-side if specified
        if (options.is_global && response && response.files) {
            return response.files.filter(f => f.is_global);
        }
        
        return response?.files || response || [];
    }

    async getAdminGroup() {
        return this.request('GET', '/site/admin_group', null, false);
    }

    async setAdminGroup(groupName) {
        return this.request('PUT', '/site/admin_group', { group_name: groupName });
    }

    async getAdminGroupDescription() {
        return this.request('GET', '/site/admin_group/description', null, false);
    }

    async setAdminGroupDescription(description) {
        return this.request('PUT', '/site/admin_group/description', { description });
    }

    // Default Avatar
    async getDefaultAvatar() {
        return this.request('GET', '/site/default_avatar', null, false);
    }

    async setDefaultAvatar(url) {
        return this.request('PUT', '/site/default_avatar', { url });
    }

    // Default Card Image
    async getDefaultCardImage() {
        return this.request('GET', '/site/default_card_image', null, false);
    }

    async setDefaultCardImage(url) {
        return this.request('PUT', '/site/default_card_image', { url });
    }

    // Default Header Image
    async getDefaultHeaderImage() {
        return this.request('GET', '/site/default_header_image', null, false);
    }

    async setDefaultHeaderImage(url) {
        return this.request('PUT', '/site/default_header_image', { url });
    }

    // Timezone
    async getTimezone() {
        return this.request('GET', '/site/timezone', null, false);
    }

    async setTimezone(timezone) {
        return this.request('PUT', '/site/timezone', { timezone });
    }

    // Password Special Symbols
    async getPasswordSpecialSymbols() {
        return this.request('GET', '/site/password/special_symbols', null, false);
    }

    async setPasswordSpecialSymbols(symbols) {
        return this.request('PUT', '/site/password/special_symbols', { symbols });
    }

    // Password Min Length
    async getPasswordMinLength() {
        return this.request('GET', '/site/password/min_length', null, false);
    }

    async setPasswordMinLength(length) {
        return this.request('PUT', '/site/password/min_length', { length });
    }

    // Password Max Length
    async getPasswordMaxLength() {
        return this.request('GET', '/site/password/max_length', null, false);
    }

    async setPasswordMaxLength(length) {
        return this.request('PUT', '/site/password/max_length', { length });
    }

    // Password Special Symbols Enabled
    async getPasswordSpecialSymbolsEnabled() {
        return this.request('GET', '/site/password/special_symbols_enabled', null, false);
    }

    async setPasswordSpecialSymbolsEnabled(enabled) {
        return this.request('PUT', '/site/password/special_symbols_enabled', { enabled });
    }

    // Password Min Length Enabled
    async getPasswordMinLengthEnabled() {
        return this.request('GET', '/site/password/min_length_enabled', null, false);
    }

    async setPasswordMinLengthEnabled(enabled) {
        return this.request('PUT', '/site/password/min_length_enabled', { enabled });
    }

    // Password Max Length Enabled
    async getPasswordMaxLengthEnabled() {
        return this.request('GET', '/site/password/max_length_enabled', null, false);
    }

    async setPasswordMaxLengthEnabled(enabled) {
        return this.request('PUT', '/site/password/max_length_enabled', { enabled });
    }

    // Password Digit Enabled
    async getPasswordDigitEnabled() {
        return this.request('GET', '/site/password/digit_enabled', null, false);
    }

    async setPasswordDigitEnabled(enabled) {
        return this.request('PUT', '/site/password/digit_enabled', { enabled });
    }

    // Password Upper Enabled
    async getPasswordUpperEnabled() {
        return this.request('GET', '/site/password/upper_enabled', null, false);
    }

    async setPasswordUpperEnabled(enabled) {
        return this.request('PUT', '/site/password/upper_enabled', { enabled });
    }

    // Password Lower Enabled
    async getPasswordLowerEnabled() {
        return this.request('GET', '/site/password/lower_enabled', null, false);
    }

    async setPasswordLowerEnabled(enabled) {
        return this.request('PUT', '/site/password/lower_enabled', { enabled });
    }

    // Default User Group
    async getDefaultUserGroup() {
        return this.request('GET', '/site/default_user_group', null, false);
    }

    async setDefaultUserGroup(groupName) {
        return this.request('PUT', '/site/default_user_group', { group_name: groupName });
    }

    // Default User Group Description
    async getDefaultUserGroupDescription() {
        return this.request('GET', '/site/default_user_group/description', null, false);
    }

    async setDefaultUserGroupDescription(description) {
        return this.request('PUT', '/site/default_user_group/description', { description });
    }

    // Email Validate Deliverability
    async getEmailValidateDeliverability() {
        return this.request('GET', '/site/email_validate_deliverability', null, false);
    }

    async setEmailValidateDeliverability(enabled) {
        return this.request('PUT', '/site/email_validate_deliverability', { enabled });
    }

    // Generic Settings
    async getSiteSetting(key, defaultValue = null) {
        const params = { key };
        if (defaultValue !== null) {
            params.default = defaultValue;
        }
        return this.request('GET', '/site/setting?' + new URLSearchParams(params).toString());
    }

    async setSiteSetting(key, value) {
        return this.request('PUT', '/site/setting', { key, value });
    }

    /**
     * Get storage configuration (max file size, allowed types)
     * @returns {Promise<{max_file_size: number, allowed_mime_types: string[]}>}
     */
    async getStorageConfig() {
        return this.request('GET', '/site/storage/config');
    }

    // ==================== Background Settings ====================

    /**
     * Get all background settings
     * @returns {Promise<{mode: string, webgl_type: string, attachment_id: number, attachment_fit: string, attachment_url: string}>}
     */
    async getBackgroundSettings() {
        return this.request('GET', '/site/background');
    }

    /**
     * Get background mode
     * @returns {Promise<string>} 'webgl', 'attachment', or 'theme'
     */
    async getBackgroundMode() {
        return this.request('GET', '/site/background/mode');
    }

    /**
     * Set background mode
     * @param {string} mode - 'webgl', 'attachment', or 'theme'
     */
    async setBackgroundMode(mode) {
        return this.request('PUT', '/site/background/mode', { mode });
    }

    /**
     * Get WebGL background type
     * @returns {Promise<string>} e.g., 'earth'
     */
    async getBackgroundWebGLType() {
        return this.request('GET', '/site/background/webgl/type');
    }

    /**
     * Set WebGL background type
     * @param {string} type - e.g., 'earth'
     */
    async setBackgroundWebGLType(type) {
        return this.request('PUT', '/site/background/webgl/type', { type });
    }

    /**
     * Get background attachment ID
     * @returns {Promise<number|null>} UserFile ID
     */
    async getBackgroundAttachmentId() {
        return this.request('GET', '/site/background/attachment/id');
    }

    /**
     * Set background attachment ID
     * @param {number} attachmentId - UserFile ID
     */
    async setBackgroundAttachmentId(attachmentId) {
        return this.request('PUT', '/site/background/attachment/id', { attachment_id: attachmentId });
    }

    /**
     * Get background attachment fit mode
     * @returns {Promise<string>} 'fill', 'cover', 'contain', or 'tile'
     */
    async getBackgroundAttachmentFit() {
        return this.request('GET', '/site/background/attachment/fit');
    }

    /**
     * Set background attachment fit mode
     * @param {string} fit - 'fill', 'cover', 'contain', or 'tile'
     */
    async setBackgroundAttachmentFit(fit) {
        return this.request('PUT', '/site/background/attachment/fit', { fit });
    }

    /**
     * Get background videos IDs (a random one is chosen per page load)
     * @returns {Promise<number[]>} List of UserFile IDs
     */
    async getBackgroundVideosIds() {
        return this.request('GET', '/site/background/videos/ids');
    }

    /**
     * Set background videos IDs
     * @param {number[]} ids - List of UserFile IDs
     */
    async setBackgroundVideosIds(ids) {
        return this.request('PUT', '/site/background/videos/ids', { ids });
    }

    /**
     * Get background videos fit mode
     * @returns {Promise<string>} 'fill', 'cover', 'contain', or 'tile'
     */
    async getBackgroundVideosFit() {
        return this.request('GET', '/site/background/videos/fit');
    }

    /**
     * Set background videos fit mode
     * @param {string} fit - 'fill', 'cover', 'contain', or 'tile'
     */
    async setBackgroundVideosFit(fit) {
        return this.request('PUT', '/site/background/videos/fit', { fit });
    }

    /**
     * Get whether the videos background cycles through the pool in-session
     * @returns {Promise<boolean>}
     */
    async getBackgroundVideosCycle() {
        return this.request('GET', '/site/background/videos/cycle');
    }

    /**
     * Set whether the videos background cycles through the pool in-session
     * @param {boolean} cycle - true to cycle (advance on end), false to pick one
     *                          random video per page load (default)
     */
    async setBackgroundVideosCycle(cycle) {
        return this.request('PUT', '/site/background/videos/cycle', { cycle });
    }

    // ==================== User Preferences ====================

    /**
     * Get all preferences for the current user
     * @returns {Promise<Object>} Dictionary of preference key -> value
     */
    async getPreferences() {
        return this.request('GET', '/site/preferences');
    }

    /**
     * Get a specific preference for the current user
     * @param {string} key - Preference key
     * @param {string} [defaultValue] - Default value if not set
     * @returns {Promise<string|null>}
     */
    async getPreference(key, defaultValue = null) {
        const params = new URLSearchParams();
        if (defaultValue !== null) {
            params.set('default', defaultValue);
        }
        const queryString = params.toString() ? '?' + params.toString() : '';
        return this.request('GET', `/site/preferences/${encodeURIComponent(key)}${queryString}`);
    }

    /**
     * Set a preference for the current user
     * @param {string} key - Preference key
     * @param {string} value - Preference value
     * @returns {Promise<Object>}
     */
    async setPreference(key, value) {
        return this.request('PUT', `/site/preferences/${encodeURIComponent(key)}`, { value: String(value) });
    }

    /**
     * Delete a preference for the current user (revert to site default)
     * @param {string} key - Preference key
     * @returns {Promise<Object>}
     */
    async deletePreference(key) {
        return this.request('DELETE', `/site/preferences/${encodeURIComponent(key)}`);
    }

    /**
     * Get the effective value of a setting (user preference or site default)
     * @param {string} key - Setting key
     * @param {string} [defaultValue] - Default value if neither user nor site setting exists
     * @returns {Promise<string|null>}
     */
    async getEffectivePreference(key, defaultValue = null) {
        const params = new URLSearchParams();
        if (defaultValue !== null) {
            params.set('default', defaultValue);
        }
        const queryString = params.toString() ? '?' + params.toString() : '';
        return this.request('GET', `/site/preferences/${encodeURIComponent(key)}/effective${queryString}`);
    }

    // ==================== Logs ====================

    /**
     * Get system log entries with pagination
     * @param {Object} options - Query options
     * @param {number} [options.userId] - Filter by user ID (null for all)
     * @param {number} [options.eventCode] - Filter by event code (null for all)
     * @param {number} [options.limit=50] - Maximum entries to return
     * @param {number} [options.offset=0] - Number of entries to skip
     * @param {boolean} [options.orderDesc=true] - Order by newest first
     * @returns {Promise<{entries: Array, total_count: number, limit: number, offset: number}>}
     */
    async getSystemLogs({ userId = null, eventCode = null, limit = 50, offset = 0, orderDesc = true } = {}) {
        const params = new URLSearchParams({
            limit: limit.toString(),
            offset: offset.toString(),
            order_desc: orderDesc.toString(),
        });
        if (userId !== null) {
            params.set('user_id', userId.toString());
        }
        if (eventCode !== null) {
            params.set('event_code', eventCode.toString());
        }
        return this.request('GET', '/logs/?' + params.toString());
    }

    // ==================== Loans ====================

    /**
     * Create a loan offer
     */
    async createLoanOffer(currencySymbol, principalAmount, interestRate, termDays, interestType = 1, description = null, minCollateralAmount = null, collateralCurrencySymbol = null) {
        const data = {
            currency_symbol: currencySymbol,
            principal_amount: principalAmount.toString(),
            interest_rate: interestRate.toString(),
            term_days: termDays,
            interest_type: interestType
        };
        if (description) data.description = description;
        if (minCollateralAmount !== null) data.min_collateral_amount = minCollateralAmount.toString();
        if (collateralCurrencySymbol) data.collateral_currency_symbol = collateralCurrencySymbol;
        return this.request('POST', '/loan/offer', data);
    }

    /**
     * List loan offers
     */
    async listLoanOffers(status = null, limit = 50, offset = 0, orderDesc = true) {
        const params = new URLSearchParams({
            limit: limit.toString(),
            offset: offset.toString(),
            order_desc: orderDesc.toString()
        });
        if (status !== null) params.set('status', status.toString());
        return this.request('GET', '/loan/offers?' + params.toString());
    }

    /**
     * Cancel a loan offer
     */
    async cancelLoanOffer(offerId) {
        return this.request('DELETE', '/loan/offer', { offer_id: offerId });
    }

    /**
     * Accept a loan offer
     */
    async acceptLoanOffer(offerId, collateralAmount = null) {
        const data = { offer_id: offerId };
        if (collateralAmount !== null) data.collateral_amount = collateralAmount.toString();
        return this.request('POST', '/loan/accept', data);
    }

    /**
     * Get a loan by ID
     */
    async getLoan(loanId) {
        return this.request('GET', `/loan/?loan_id=${loanId}`);
    }

    /**
     * List loans
     */
    async listLoans(currentUserOnly = true, status = null, limit = 50, offset = 0) {
        const params = new URLSearchParams({
            current_user_only: currentUserOnly.toString(),
            limit: limit.toString(),
            offset: offset.toString()
        });
        if (status !== null) params.set('status', status.toString());
        return this.request('GET', '/loan/list?' + params.toString());
    }

    /**
     * Make a loan payment
     */
    async makeLoanPayment(loanId, amount) {
        return this.request('POST', '/loan/payment', {
            loan_id: loanId,
            amount: amount.toString()
        });
    }

    /**
     * Get loan summary
     */
    async getLoanSummary(loanId) {
        return this.request('GET', `/loan/summary?loan_id=${loanId}`);
    }

    /**
     * Forgive a loan (lender only)
     */
    async forgiveLoan(loanId) {
        return this.request('POST', '/loan/forgive', { loan_id: loanId });
    }

    // ==================== Statistics ====================

    /**
     * Get exchange statistics
     */
    async getExchangeStats(hours = 24) {
        return this.request('GET', `/stats/exchange?hours=${hours}`);
    }

    /**
     * Get transfer statistics
     */
    async getTransferStats(hours = 24) {
        return this.request('GET', `/stats/transfer?hours=${hours}`);
    }

    /**
     * Get API statistics
     */
    async getApiStats(hours = 24) {
        return this.request('GET', `/stats/api?hours=${hours}`);
    }

    /**
     * Get user statistics
     */
    async getUserStats(hours = 24) {
        return this.request('GET', `/stats/user?hours=${hours}`);
    }

    /**
     * Get detailed user statistics
     */
    async getUserDetailStats(userId, hours = 24) {
        return this.request('GET', `/stats/user/${userId}?hours=${hours}`);
    }

    // ==================== Data Retention ====================

    /**
     * Get all retention settings
     */
    async getRetentionSettings() {
        return this.request('GET', '/retention/settings');
    }

    /**
     * Get retention setting for a specific data type
     */
    async getRetentionSetting(dataType) {
        return this.request('GET', `/retention/settings/${dataType}`);
    }

    /**
     * Set retention setting for a specific data type
     */
    async setRetentionSetting(dataType, days, enabled) {
        return this.request('PUT', `/retention/settings/${dataType}`, {
            data_type: dataType,
            days: days,
            enabled: enabled
        });
    }

    /**
     * Get retention statistics
     */
    async getRetentionStats() {
        return this.request('GET', '/retention/stats');
    }

    /**
     * Purge old data for a specific data type
     */
    async purgeRetention(dataType, dryRun = false) {
        return this.request('POST', `/retention/purge/${dataType}?dry_run=${dryRun}`);
    }

    /**
     * Purge old data for all data types
     */
    async purgeAllRetention(dryRun = false) {
        return this.request('POST', `/retention/purge?dry_run=${dryRun}`);
    }

    /**
     * Get list of data types
     */
    async getRetentionTypes() {
        return this.request('GET', '/retention/types');
    }

    /**
     * Export data for archival
     */
    async exportRetention(dataType, format = 'json', startDate = null, endDate = null, limit = null) {
        const params = new URLSearchParams();
        params.append('format', format);
        if (startDate) params.append('start_date', startDate);
        if (endDate) params.append('end_date', endDate);
        if (limit) params.append('limit', limit);
        return this.request('GET', `/retention/export/${dataType}?${params.toString()}`);
    }

    // ==================== Streams ====================

    /**
     * Create a new stream
     */
    async createStream(name, slug, options = {}) {
        const data = {
            name,
            slug,
            visibility: options.visibility || 'private',
            allow_anonymous_read: options.allow_anonymous_read || false,
        };
        if (options.description) data.description = options.description;
        if (options.owner_group_id) data.owner_group_id = options.owner_group_id;
        if (options.max_subscribers) data.max_subscribers = options.max_subscribers;
        if (options.message_retention_hours) data.message_retention_hours = options.message_retention_hours;
        return this.request('POST', '/streams/', data);
    }

    /**
     * Get stream details
     */
    async getStream(streamId) {
        return this.request('GET', `/streams/${streamId}`);
    }

    /**
     * Update stream settings
     */
    async updateStream(streamId, updates) {
        return this.request('PUT', `/streams/${streamId}`, updates);
    }

    /**
     * Delete a stream
     */
    async deleteStream(streamId) {
        return this.request('DELETE', `/streams/${streamId}`);
    }

    /**
     * List streams accessible to the current user
     */
    async listStreams(options = {}) {
        const params = new URLSearchParams();
        if (options.visibility) params.append('visibility', options.visibility);
        if (options.owned_only) params.append('owned_only', 'true');
        if (options.subscribed_only) params.append('subscribed_only', 'true');
        const queryString = params.toString();
        return this.request('GET', `/streams/${queryString ? '?' + queryString : ''}`);
    }

    /**
     * Search for public streams
     */
    async searchStreams(query = null, visibility = null) {
        const params = new URLSearchParams();
        if (query) params.append('query', query);
        if (visibility) params.append('visibility', visibility);
        const queryString = params.toString();
        return this.request('GET', `/streams/search${queryString ? '?' + queryString : ''}`);
    }

    /**
     * Subscribe to a stream
     */
    async subscribeToStream(streamId) {
        return this.request('POST', `/streams/${streamId}/subscribe`);
    }

    /**
     * Unsubscribe from a stream
     */
    async unsubscribeFromStream(streamId) {
        return this.request('DELETE', `/streams/${streamId}/subscribe`);
    }

    /**
     * List stream subscribers
     */
    async listStreamSubscribers(streamId) {
        return this.request('GET', `/streams/${streamId}/subscribers`);
    }

    /**
     * Invite user to stream
     */
    async inviteToStream(streamId, userId, options = {}) {
        const data = {
            user_id: userId,
            grant_read: options.grant_read !== false,
            grant_write: options.grant_write || false,
            grant_invite: options.grant_invite || false,
        };
        if (options.message) data.message = options.message;
        if (options.expires_in_hours) data.expires_in_hours = options.expires_in_hours;
        return this.request('POST', `/streams/${streamId}/invite`, data);
    }

    /**
     * List pending stream invitations
     */
    async listStreamInvitations() {
        return this.request('GET', '/streams/invitations');
    }

    /**
     * Accept a stream invitation
     */
    async acceptStreamInvitation(invitationId) {
        return this.request('POST', `/streams/invitations/${invitationId}/accept`);
    }

    /**
     * Decline a stream invitation
     */
    async declineStreamInvitation(invitationId) {
        return this.request('POST', `/streams/invitations/${invitationId}/decline`);
    }

    /**
     * Publish a message to a stream
     */
    async publishToStream(streamId, message, messageType = 'text', extra = null) {
        const data = { message, message_type: messageType };
        if (extra) data.extra = extra;
        return this.request('POST', `/streams/${streamId}/publish`, data);
    }

    // ==================== Notifications ====================

    /**
     * List notifications
     * @param {Object} options - Filter options
     * @param {boolean} options.viewed - Filter by viewed status
     * @param {string} options.notification_type - Filter by type
     * @param {number} options.limit - Max results (default 50)
     * @param {number} options.offset - Offset for pagination
     */
    async listNotifications(options = {}) {
        const params = new URLSearchParams();
        if (options.viewed !== undefined) params.append('viewed', options.viewed);
        if (options.notification_type) params.append('notification_type', options.notification_type);
        if (options.limit) params.append('limit', options.limit);
        if (options.offset) params.append('offset', options.offset);
        const query = params.toString();
        return this.request('GET', `/notifications/${query ? '?' + query : ''}`);
    }

    /**
     * Get count of unviewed notifications
     */
    async getNotificationCount() {
        return this.request('GET', '/notifications/count');
    }

    /**
     * Mark notifications as viewed
     * @param {number[]} notificationIds - IDs to mark, or null for all
     */
    async markNotificationsViewed(notificationIds = null) {
        return this.request('POST', '/notifications/viewed', {
            notification_ids: notificationIds
        });
    }

    /**
     * Mark a single notification as viewed
     */
    async markNotificationViewed(notificationId) {
        return this.request('POST', `/notifications/${notificationId}/viewed`);
    }

    /**
     * Delete a notification
     */
    async deleteNotification(notificationId) {
        return this.request('DELETE', `/notifications/${notificationId}`);
    }

    // ==================== Registry ====================

    /**
     * Get a registry value
     * @param {string} path - Registry path (e.g., 'app/config/theme')
     */
    async getRegistryValue(path) {
        const cleanPath = path.startsWith('/') ? path : `/${path}`;
        return this.request('GET', `/registry${cleanPath}`);
    }

    /**
     * Set a registry value
     * @param {string} path - Registry path
     * @param {any} value - Value to set
     * @param {number} expire - TTL in seconds (0 = no expiry)
     */
    async setRegistryValue(path, value, expire = 0) {
        const cleanPath = path.startsWith('/') ? path : `/${path}`;
        return this.request('PUT', `/registry${cleanPath}`, { value, expire });
    }

    /**
     * Delete a registry key
     * @param {string} path - Registry path
     */
    async deleteRegistryKey(path) {
        const cleanPath = path.startsWith('/') ? path : `/${path}`;
        return this.request('DELETE', `/registry${cleanPath}`);
    }

    /**
     * List children at a registry path
     * @param {string} path - Registry path (empty or '/' for root)
     */
    async listRegistryChildren(path = '') {
        if (!path || path === '/') {
            return this.request('GET', '/registry/_children');
        }
        const cleanPath = path.startsWith('/') ? path : `/${path}`;
        return this.request('GET', `/registry${cleanPath}/_children`);
    }

    /**
     * Find registry keys matching a pattern
     * @param {string} path - Starting path for search
     * @param {string} pattern - Regex pattern to match
     * @param {number} depth - Maximum search depth
     */
    async findRegistryKeys(path = '', pattern = '.*', depth = 256) {
        if (!path || path === '/') {
            return this.request('POST', '/registry/_find', { pattern, depth });
        }
        const cleanPath = path.startsWith('/') ? path : `/${path}`;
        return this.request('POST', `/registry${cleanPath}/_find`, { pattern, depth });
    }

    /**
     * Increment a registry value
     * @param {string} path - Registry path
     * @param {number} amount - Amount to increment
     */
    async incrementRegistryValue(path, amount = 1) {
        const cleanPath = path.startsWith('/') ? path : `/${path}`;
        return this.request('POST', `/registry${cleanPath}/_inc`, { amount });
    }

    // ==================== Direct Messages ====================

    /**
     * Get user's DM conversations
     * @param {number} limit - Max conversations to return
     * @param {number} offset - Offset for pagination
     */
    async getConversations(limit = 50, offset = 0) {
        return this.request('GET', `/social/dm/conversations?limit=${limit}&offset=${offset}`);
    }

    /**
     * Start or get a 1:1 conversation with another user
     * @param {number} otherUserId - The other user's ID
     */
    async startConversation(otherUserId) {
        return this.request('POST', `/social/dm/conversations?other_user_id=${otherUserId}`);
    }

    /**
     * Create a group conversation
     * @param {number[]} participantIds - List of participant user IDs
     * @param {string} name - Optional group name
     */
    async createGroupConversation(participantIds, name = null) {
        return this.request('POST', '/social/dm/conversations/group', {
            participant_ids: participantIds,
            name: name
        });
    }

    /**
     * Get messages in a conversation
     * @param {number} conversationId - The conversation ID
     * @param {number} limit - Max messages to return
     * @param {number} beforeId - Get messages before this ID (for pagination)
     */
    async getConversationMessages(conversationId, limit = 50, beforeId = null) {
        let url = `/social/dm/conversations/${conversationId}/messages?limit=${limit}`;
        if (beforeId) {
            url += `&before_id=${beforeId}`;
        }
        return this.request('GET', url);
    }

    /**
     * Send a direct message in a conversation
     * @param {number} conversationId - The conversation ID
     * @param {string} content - Message content
     * @param {number[]} attachmentIds - Optional attachment IDs
     */
    async sendDirectMessage(conversationId, content, attachmentIds = null, priceScrip = null, expiresIn = null) {
        const data = { content };
        if (attachmentIds && attachmentIds.length > 0) {
            data.attachment_ids = attachmentIds;
        }
        if (priceScrip !== null && priceScrip !== undefined && priceScrip !== '') {
            data.price_scrip = String(priceScrip);
        }
        if (expiresIn !== null && expiresIn !== undefined && expiresIn !== '') {
            data.expires_in = Number(expiresIn);
        }
        return this.request('POST', `/social/dm/conversations/${conversationId}/messages`, data);
    }

    /**
     * Pay to unlock a paid/locked direct message
     * @param {number} messageId - The message ID
     */
    async unlockDirectMessage(messageId) {
        return this.request('POST', `/social/dm/messages/${messageId}/unlock`);
    }

    /**
     * Update conversation settings (disappearing-message default TTL).
     * @param {number} conversationId - The conversation ID
     * @param {number|null} defaultMessageTtl - Default TTL in seconds (null disables)
     */
    async updateConversationSettings(conversationId, defaultMessageTtl) {
        return this.request('PUT', `/social/dm/conversations/${conversationId}/settings`, {
            default_message_ttl: defaultMessageTtl,
        });
    }

    /**
     * Add a reaction to a direct message.
     * @param {number} messageId - The message ID
     * @param {string} emoji - Emoji shortcode/name (defaults to "heart")
     */
    async addDMReaction(messageId, emoji = 'heart') {
        return this.request('POST', `/social/dm/messages/${messageId}/reactions`, {
            emoji,
        });
    }

    /**
     * Remove the current user's reaction from a direct message.
     * @param {number} messageId - The message ID
     * @param {string} emoji - Emoji shortcode/name to remove
     */
    async removeDMReaction(messageId, emoji = 'heart') {
        return this.request('DELETE', `/social/dm/messages/${messageId}/reactions/${encodeURIComponent(emoji)}`);
    }

    /**
     * List reactions on a direct message, grouped by emoji.
     * @param {number} messageId - The message ID
     */
    async getDMReactions(messageId) {
        return this.request('GET', `/social/dm/messages/${messageId}/reactions`);
    }

    /**
     * List enabled custom emojis available for use (optionally filtered).
     * @param {string} search - Optional name substring filter
     * @param {number} limit - Max emojis to return
     */
    async listEmojis(search = null, limit = 24) {
        const params = new URLSearchParams({ limit: String(limit), offset: '0' });
        if (search) params.set('search', search);
        return this.request('GET', '/social/emojis?' + params.toString());
    }

    /**
     * Mark a conversation as read
     * @param {number} conversationId - The conversation ID
     */
    async markConversationRead(conversationId) {
        return this.request('POST', `/social/dm/conversations/${conversationId}/read`);
    }

    /**
     * List participants of a conversation with their roles.
     * @param {number} conversationId - The conversation ID
     */
    async getConversationParticipants(conversationId) {
        return this.request('GET', `/social/dm/conversations/${conversationId}/participants`);
    }

    /**
     * Add participants to a group conversation (owner/admin only).
     * @param {number} conversationId - The conversation ID
     * @param {number[]} userIds - User IDs to add
     */
    async addGroupParticipants(conversationId, userIds) {
        return this.request('POST', `/social/dm/conversations/${conversationId}/participants`, {
            user_ids: userIds,
        });
    }

    /**
     * Remove a participant from a group conversation (owner/admin only).
     * @param {number} conversationId - The conversation ID
     * @param {number} userId - User ID to remove
     */
    async removeGroupParticipant(conversationId, userId) {
        return this.request('DELETE', `/social/dm/conversations/${conversationId}/participants/${userId}`);
    }

    /**
     * Change a participant's role (owner only).
     * @param {number} conversationId - The conversation ID
     * @param {number} userId - Target user ID
     * @param {string} role - 'admin' or 'member'
     */
    async changeParticipantRole(conversationId, userId, role) {
        return this.request('PUT', `/social/dm/conversations/${conversationId}/participants/${userId}/role`, {
            role,
        });
    }

    /**
     * Transfer group ownership to another active participant (owner only).
     * The target becomes owner and the former owner is demoted to admin.
     * @param {number} conversationId - The conversation ID
     * @param {number} userId - Target user ID to make owner
     */
    async transferGroupOwnership(conversationId, userId) {
        return this.request('POST', `/social/dm/conversations/${conversationId}/participants/${userId}/transfer-ownership`);
    }

    /**
     * Leave a group conversation.
     * @param {number} conversationId - The conversation ID
     */
    async leaveGroup(conversationId) {
        return this.request('POST', `/social/dm/conversations/${conversationId}/leave`);
    }

    /**
     * Rename a group conversation (owner/admin only).
     * @param {number} conversationId - The conversation ID
     * @param {string} name - New group name
     */
    async renameGroup(conversationId, name) {
        return this.request('PUT', `/social/dm/conversations/${conversationId}`, {
            name,
        });
    }

    /**
     * Delete a group conversation (owner only).
     * @param {number} conversationId - The conversation ID
     */
    async deleteGroup(conversationId) {
        return this.request('DELETE', `/social/dm/conversations/${conversationId}`);
    }

    // ----- E2EE (end-to-end encrypted DMs) -----

    /**
     * Publish the current user's identity keys, signed pre-key, and optional
     * one-time pre-keys. All values are public key material (base64). Use
     * `TxwtfE2EE.buildPublishPayload(...)` to construct the payload.
     * @param {object} payload - { identity_key_ed25519, identity_key_x25519,
     *   registration_id, signed_prekey: { key_id, public_key, signature },
     *   one_time_prekeys }
     */
    async publishE2EEKeys(payload) {
        return this.request('POST', '/e2ee/keys', payload);
    }

    /**
     * Upload additional one-time pre-keys to replenish the server pool.
     * @param {Array<{key_id:number, public_key:string}>} oneTimePreKeys
     */
    async addOneTimePreKeys(oneTimePreKeys) {
        return this.request('POST', '/e2ee/keys/one-time', {
            one_time_prekeys: oneTimePreKeys,
        });
    }

    /**
     * Get the current user's own published key bundle metadata.
     */
    async getMyE2EEKeys() {
        return this.request('GET', '/e2ee/keys/me');
    }

    /**
     * Fetch a pre-key bundle for another user (consumes a one-time pre-key).
     * @param {string} username - Target username
     */
    async getPreKeyBundle(username) {
        return this.request('GET', `/e2ee/keys/${encodeURIComponent(username)}`);
    }

    /**
     * Get a user's published identity keys by user id. Returns no prekeys and
     * consumes none; used to check an X3DH initiator's identity.
     * @param {number} userId - Target user id
     */
    async getE2EEIdentityKeys(userId) {
        return this.request(
            'GET',
            `/e2ee/keys/identity/${encodeURIComponent(String(userId))}`
        );
    }

    /**
     * Store the passphrase-encrypted private key backup blob server-side.
     * @param {object} backup - { ciphertext, salt, nonce, kdf, ... }
     */
    async putKeyBackup(backup) {
        return this.request('PUT', '/e2ee/backup', backup);
    }

    /**
     * Retrieve the encrypted private key backup blob.
     */
    async getKeyBackup() {
        return this.request('GET', '/e2ee/backup');
    }

    /**
     * Delete the stored encrypted private key backup blob.
     */
    async deleteKeyBackup() {
        return this.request('DELETE', '/e2ee/backup');
    }

    /**
     * Mark a conversation as end-to-end encrypted (soft-deletes legacy
     * plaintext messages on cutover).
     * @param {number} conversationId - The conversation ID
     */
    async encryptConversation(conversationId) {
        return this.request('POST', `/e2ee/dm/conversations/${conversationId}/encrypt`);
    }

    /**
     * Send an encrypted message. `recipientKeys` must cover exactly the other
     * active participants.
     * @param {number} conversationId - The conversation ID
     * @param {object} opts - { ciphertext, recipient_keys, algorithm, envelope,
     *   price_scrip, expires_in }
     */
    async sendEncryptedMessage(conversationId, opts) {
        return this.request('POST', `/e2ee/dm/conversations/${conversationId}/messages`, opts);
    }

    /**
     * List encrypted messages in a conversation (newest first).
     * @param {number} conversationId - The conversation ID
     * @param {number} limit - Max messages to return
     * @param {number} beforeId - Get messages before this ID (pagination)
     */
    async listEncryptedMessages(conversationId, limit = 50, beforeId = null) {
        let url = `/e2ee/dm/conversations/${conversationId}/messages?limit=${limit}`;
        if (beforeId) {
            url += `&before_id=${beforeId}`;
        }
        return this.request('GET', url);
    }

    /**
     * Get the wrapped key + header for an encrypted message (402 if locked).
     * @param {number} messageId - The encrypted message ID
     */
    async getEncryptedMessageKey(messageId) {
        return this.request('GET', `/e2ee/dm/messages/${messageId}/key`);
    }

    /**
     * Pay scrip to unlock a locked (paid) encrypted message.
     * @param {number} messageId - The encrypted message ID
     */
    async unlockEncryptedMessage(messageId) {
        return this.request('POST', `/e2ee/dm/messages/${messageId}/unlock`);
    }

    // ----- E2EE cross-domain (federated encrypted DMs, Phase E4) -----

    /**
     * Fetch a remote user's X3DH prekey bundle from their home domain.
     * @param {string} address - Full "user@domain" address (domain is a peer)
     */
    async getRemotePreKeyBundle(address) {
        return this.request('GET', `/e2ee/keys/remote/${encodeURIComponent(address)}`);
    }

    /**
     * Relay an opaque encrypted DM to a remote recipient's home domain.
     * @param {string} toAddress - Full "user@domain" recipient address
     * @param {object} opts - { ciphertext, wrapped_key, header, algorithm,
     *   conversation_ref }
     */
    async sendFederatedEncryptedMessage(toAddress, opts) {
        return this.request('POST', '/e2ee/dm/federated', {
            to: toAddress,
            ...opts,
        });
    }

    /**
     * List the caller's federated encrypted DMs (newest first).
     * @param {string} direction - 'in', 'out', or null for both
     * @param {number} limit - Max messages to return
     * @param {number} beforeId - Get messages before this ID (pagination)
     */
    async listFederatedEncryptedMessages(direction = null, limit = 50, beforeId = null) {
        const params = new URLSearchParams({ limit: String(limit) });
        if (direction) params.set('direction', direction);
        if (beforeId) params.set('before_id', String(beforeId));
        return this.request('GET', '/e2ee/dm/federated?' + params.toString());
    }

    // ----- E2EE media in transit (encrypted attachments, Phase E5) -----

    /**
     * Upload an opaque, client-encrypted attachment blob. The server stores
     * only the ciphertext and never holds the key; algorithm/nonce are
     * non-secret metadata. Encrypt bytes first with TxwtfE2EE.encryptAttachment
     * and deliver the returned file key (keyB64) to recipients inside the
     * E2EE message body — never to the server.
     *
     * @param {Uint8Array|Blob} ciphertext - the encrypted bytes
     * @param {object} opts - { algorithm, nonce, filename }
     * @returns {Promise<object>} FileUploadResponse (id, url, is_encrypted, ...)
     */
    async uploadEncryptedFile(ciphertext, opts = {}) {
        const form = new FormData();
        const blob =
            ciphertext instanceof Blob
                ? ciphertext
                : new Blob([ciphertext], { type: 'application/octet-stream' });
        form.append('file', blob, opts.filename || 'attachment.enc');
        form.append('is_encrypted', 'true');
        if (opts.algorithm) form.append('encryption_algorithm', opts.algorithm);
        if (opts.nonce) form.append('encryption_nonce', opts.nonce);

        if (this.configReady) await this.configReady;
        const headers = {};
        if (this.token) headers['Authorization'] = `Bearer ${this.token}`;
        const response = await fetch(`${this.baseUrl}/social/files`, {
            method: 'POST',
            headers,
            mode: 'cors',
            body: form,
        });
        if (!response.ok) {
            const errorData = await response.json().catch(() => ({}));
            const error = new Error(errorData.detail || `HTTP ${response.status}`);
            error.status = response.status;
            error.data = errorData;
            throw error;
        }
        return response.json();
    }

    /**
     * Fetch raw (ciphertext) attachment bytes from a file URL. Decrypt locally
     * with TxwtfE2EE.decryptAttachment using the file key from the message.
     *
     * @param {string} url - The file URL (e.g. FileUploadResponse.url)
     * @returns {Promise<Uint8Array>} the raw bytes
     */
    async fetchEncryptedFileBytes(url) {
        if (this.configReady) await this.configReady;
        const abs = /^https?:\/\//.test(url) ? url : `${this.baseUrl}${url}`;
        const headers = {};
        if (this.token) headers['Authorization'] = `Bearer ${this.token}`;
        const response = await fetch(abs, { method: 'GET', mode: 'cors', headers });
        if (!response.ok) {
            const error = new Error(`HTTP ${response.status}`);
            error.status = response.status;
            throw error;
        }
        return new Uint8Array(await response.arrayBuffer());
    }

    // ----- Encrypted media store (envelope encryption + key grants) -----

    /**
     * Upload an encrypted media object and register the owner self-grant.
     * The server stores only ciphertext + sealed CEK; it never sees the CEK
     * or plaintext. Produce `ciphertext` with TxwtfE2EE.encryptAttachment and
     * `selfWrappedCek` with TxwtfE2EE.sealCek(keyB64, myIdentity.dh.pub).
     *
     * @param {Uint8Array|Blob} ciphertext - encrypted bytes
     * @param {object} opts - { originalName, checksumSha256, algorithm, nonce,
     *   selfWrappedCek, granteeIdentityKeyId, description }
     * @returns {Promise<object>} media object metadata (id, cek_version, ...)
     */
    async uploadEncryptedMedia(ciphertext, opts = {}) {
        const form = new FormData();
        const blob =
            ciphertext instanceof Blob
                ? ciphertext
                : new Blob([ciphertext], { type: 'application/octet-stream' });
        form.append('file', blob, opts.originalName || 'encrypted.bin');
        form.append('original_name', opts.originalName || 'encrypted.bin');
        form.append('checksum_sha256', opts.checksumSha256 || '');
        form.append('encryption_algorithm', opts.algorithm || 'xchacha20poly1305');
        form.append('encryption_nonce', opts.nonce || '');
        form.append('self_wrapped_cek', opts.selfWrappedCek || '');
        if (opts.granteeIdentityKeyId)
            form.append('grantee_identity_key_id', opts.granteeIdentityKeyId);
        if (opts.description) form.append('description', opts.description);
        return this._mediaFormRequest('POST', '/media/encrypted', form);
    }

    /**
     * Fetch non-secret metadata for an encrypted media object (owner or a
     * current-version grantee).
     * @param {number} objectId
     */
    async getEncryptedMediaMeta(objectId) {
        return this.request('GET', `/media/encrypted/${objectId}/meta`);
    }

    /**
     * Fetch the caller's own sealed CEK for the object's current version.
     * Open it with TxwtfE2EE.unsealCek(wrapped_cek, myIdentity.dh).
     * @param {number} objectId
     */
    async getEncryptedMediaGrant(objectId) {
        return this.request('GET', `/media/encrypted/${objectId}/grant`);
    }

    /**
     * Download the raw ciphertext for an encrypted media object (owner or a
     * current-version grantee). Decrypt locally with TxwtfE2EE.decryptAttachment
     * using the CEK recovered from getEncryptedMediaGrant + unsealCek.
     * @param {number} objectId
     * @returns {Promise<Uint8Array>} raw ciphertext bytes
     */
    async downloadEncryptedMedia(objectId) {
        if (this.configReady) await this.configReady;
        const headers = {};
        if (this.token) headers['Authorization'] = `Bearer ${this.token}`;
        const response = await fetch(
            `${this.baseUrl}/media/encrypted/${objectId}`,
            { method: 'GET', mode: 'cors', headers }
        );
        if (!response.ok) {
            const error = new Error(`HTTP ${response.status}`);
            error.status = response.status;
            throw error;
        }
        return new Uint8Array(await response.arrayBuffer());
    }

    /**
     * Grant one or more viewers access by attaching their sealed CEKs.
     * @param {number} objectId
     * @param {Array<{grantee:string, wrapped_cek:string,
     *   grantee_identity_key_id?:string, grantee_domain?:string}>} grants
     */
    async grantEncryptedMedia(objectId, grants) {
        return this.request('POST', `/media/encrypted/${objectId}/grants`, {
            grants,
        });
    }

    /**
     * List current-version grants for an object (owner only).
     * @param {number} objectId
     */
    async listEncryptedMediaGrants(objectId) {
        return this.request('GET', `/media/encrypted/${objectId}/grants`);
    }

    /**
     * Revoke a viewer's grants (owner only). Follow with a rotate so the
     * revoked viewer's stale wrap cannot open freshly rotated ciphertext.
     * @param {number} objectId
     * @param {string} grantee - e.g. "user:8" or "@user@domain"
     */
    async revokeEncryptedMediaGrant(objectId, grantee) {
        return this.request(
            'DELETE',
            `/media/encrypted/${objectId}/grants/${grantee}`
        );
    }

    /**
     * Rotate the CEK: re-upload ciphertext encrypted under a fresh key and
     * re-issue grants (which MUST include the owner's own self-grant).
     * @param {number} objectId
     * @param {Uint8Array|Blob} ciphertext - freshly re-encrypted bytes
     * @param {object} opts - { checksumSha256, algorithm, nonce, grants }
     */
    async rotateEncryptedMedia(objectId, ciphertext, opts = {}) {
        const form = new FormData();
        const blob =
            ciphertext instanceof Blob
                ? ciphertext
                : new Blob([ciphertext], { type: 'application/octet-stream' });
        form.append('file', blob, 'encrypted.bin');
        form.append('checksum_sha256', opts.checksumSha256 || '');
        form.append('encryption_algorithm', opts.algorithm || 'xchacha20poly1305');
        form.append('encryption_nonce', opts.nonce || '');
        form.append('grants', JSON.stringify(opts.grants || []));
        return this._mediaFormRequest(
            'POST',
            `/media/encrypted/${objectId}/rotate`,
            form
        );
    }

    /**
     * Delete an encrypted media object and all its grants (owner only).
     * @param {number} objectId
     */
    async deleteEncryptedMedia(objectId) {
        return this.request('DELETE', `/media/encrypted/${objectId}`);
    }

    /**
     * Internal: POST a multipart form to a media-store endpoint and parse JSON.
     */
    async _mediaFormRequest(method, endpoint, form) {
        if (this.configReady) await this.configReady;
        const headers = {};
        if (this.token) headers['Authorization'] = `Bearer ${this.token}`;
        const response = await fetch(`${this.baseUrl}${endpoint}`, {
            method,
            headers,
            mode: 'cors',
            body: form,
        });
        if (!response.ok) {
            const errorData = await response.json().catch(() => ({}));
            const error = new Error(errorData.detail || `HTTP ${response.status}`);
            error.status = response.status;
            error.data = errorData;
            throw error;
        }
        return response.json();
    }

    /**
     * Get a user's posts
     * @param {number} userId - The user ID
     * @param {number} limit - Max posts to return
     * @param {number} beforeId - Get posts before this ID
     */
    async getUserPosts(userId, limit = 20, beforeId = null) {
        let url = `/social/feed?user_id=${userId}&limit=${limit}`;
        if (beforeId) {
            url += `&before_id=${beforeId}`;
        }
        return this.request('GET', url);
    }

    /**
     * Get a user's replies
     * @param {number} userId - The user ID
     * @param {number} limit - Max replies to return
     * @param {number} beforeId - Get replies before this ID
     */
    async getUserReplies(userId, limit = 20, beforeId = null) {
        let url = `/social/feed?user_id=${userId}&replies_only=true&limit=${limit}`;
        if (beforeId) {
            url += `&before_id=${beforeId}`;
        }
        return this.request('GET', url);
    }

    // ==================== Invite Codes ====================

    /**
     * Get the current invite-only mode status
     * @returns {Promise<{invite_only: boolean}>}
     */
    async getInviteMode() {
        return this.request('GET', '/invite/mode', null, false);
    }

    /**
     * Set the invite-only mode status (admin only)
     * @param {boolean} inviteOnly - Whether invite-only mode should be enabled
     * @returns {Promise<{invite_only: boolean}>}
     */
    async setInviteMode(inviteOnly) {
        return this.request('PUT', '/invite/mode', { invite_only: inviteOnly });
    }

    /**
     * Validate an invite code (public endpoint)
     * @param {string} code - The invite code to validate
     * @returns {Promise<{valid: boolean, error: string|null}>}
     */
    async validateInviteCode(code) {
        return this.request('GET', `/invite/validate/${encodeURIComponent(code)}`, null, false);
    }

    /**
     * List all invite codes created by the current user
     * @param {boolean} includeInactive - Include deactivated codes
     * @param {number} limit - Max codes to return
     * @param {number} offset - Pagination offset
     * @returns {Promise<{codes: Array, total_count: number, limit: number, offset: number}>}
     */
    async getInviteCodes(includeInactive = false, limit = 50, offset = 0) {
        const params = new URLSearchParams({
            include_inactive: includeInactive.toString(),
            limit: limit.toString(),
            offset: offset.toString(),
        });
        return this.request('GET', '/invite/codes?' + params.toString());
    }

    /**
     * Create a new invite code
     * @param {number|null} maxUses - Maximum uses (null for unlimited)
     * @param {string|null} expiresAt - Expiration datetime (ISO format)
     * @param {string|null} note - Optional note
     * @returns {Promise<Object>} The created invite code
     */
    async createInviteCode(maxUses = null, expiresAt = null, note = null) {
        const data = {};
        if (maxUses !== null) data.max_uses = maxUses;
        if (expiresAt !== null) data.expires_at = expiresAt;
        if (note !== null && note !== '') data.note = note;
        return this.request('POST', '/invite/codes', data);
    }

    /**
     * Get details of a specific invite code
     * @param {number} codeId - The invite code ID
     * @returns {Promise<Object>} The invite code details
     */
    async getInviteCode(codeId) {
        return this.request('GET', `/invite/codes/${codeId}`);
    }

    /**
     * Invalidate (deactivate) an invite code
     * @param {number} codeId - The invite code ID
     * @returns {Promise<Object>} The updated invite code
     */
    async invalidateInviteCode(codeId) {
        return this.request('DELETE', `/invite/codes/${codeId}`);
    }

    /**
     * Reactivate an invite code
     * @param {number} codeId - The invite code ID
     * @returns {Promise<Object>} The updated invite code
     */
    async reactivateInviteCode(codeId) {
        return this.request('POST', `/invite/codes/${codeId}/reactivate`);
    }

    /**
     * Get the uses of a specific invite code
     * @param {number} codeId - The invite code ID
     * @param {number} limit - Max uses to return
     * @param {number} offset - Pagination offset
     * @returns {Promise<{uses: Array, total_count: number, limit: number, offset: number}>}
     */
    async getInviteCodeUses(codeId, limit = 50, offset = 0) {
        const params = new URLSearchParams({
            limit: limit.toString(),
            offset: offset.toString(),
        });
        return this.request('GET', `/invite/codes/${codeId}/uses?${params.toString()}`);
    }

    /**
     * Get invite statistics for the current user
     * @returns {Promise<{total_codes: number, active_codes: number, inactive_codes: number, total_registrations: number}>}
     */
    async getInviteStats() {
        return this.request('GET', '/invite/stats');
    }

    /**
     * Get the invite chain for a user (admin only)
     * @param {number} userId - The user ID
     * @returns {Promise<number[]>} Array of user IDs in the chain
     */
    async getInviteChain(userId) {
        return this.request('GET', `/invite/chain/${userId}`);
    }

    /**
     * Get the users invited by a specific user
     * @param {number} userId - The user ID
     * @returns {Promise<number[]>} Array of user IDs
     */
    async getInvitedUsers(userId) {
        return this.request('GET', `/invite/invited/${userId}`);
    }

    // ==================== Webmail (per-user IMAP/SMTP) ====================

    /**
     * List the current user's provisioned mail accounts.
     * @returns {Promise<{accounts: object[]}>}
     */
    async listMyMailAccounts() {
        return this.request('GET', '/mail/accounts');
    }

    /**
     * List domains configured on the connected Mail-in-a-Box server.
     * Available to any user with MailAccountCreateOwn permission.
     * @returns {Promise<{domains: string[]}>}
     */
    async listMyMailDomains() {
        return this.request('GET', '/mail/domains');
    }

    // ===== Billing / SCRIP top-ups =====

    /**
     * Public Square config for the Web Payments SDK (application id,
     * location id, environment, enabled/configured flags).
     * @returns {Promise<{enabled:boolean,configured:boolean,application_id:string,location_id:string,environment:string,currency:string}>}
     */
    async getSquarePublicConfig() {
        return this.request('GET', '/billing/square/public-config');
    }

    /**
     * Create a DRAFT order for a SCRIP_PACK SKU.
     * @param {string} skuCode
     */
    async createBillingOrder(skuCode) {
        return this.request('POST', '/billing/orders', { sku_code: skuCode });
    }

    /**
     * Pay a draft / pending order with a Square Web Payments SDK nonce.
     * @param {number} orderId
     * @param {string} sourceId - the token returned from `card.tokenize()`
     * @param {string|null} note
     */
    async payBillingOrder(orderId, sourceId, note = null) {
        const body = { source_id: sourceId };
        if (note) body.note = note;
        return this.request('POST', `/billing/orders/${orderId}/pay`, body);
    }

    /**
     * Provision a new mail account owned by the current user.
     * @param {string} email - "local@domain"
     * @param {string|null} addressType - "primary"|"additional"|"alias" (default additional)
     * @param {number|null} quotaMb
     * @returns {Promise<{account:object, generated_password:string}>}
     */
    async createMyMailAccount(email, addressType = null, quotaMb = null) {
        const body = { email };
        if (addressType) body.address_type = addressType;
        if (quotaMb != null) body.quota_mb = quotaMb;
        return this.request('POST', '/mail/accounts', body);
    }

    /**
     * Delete (soft-delete) one of the current user's mail accounts.
     * Server also removes the user from MiaB.
     */
    async deleteMyMailAccount(accountId) {
        return this.request('DELETE', `/mail/accounts/${accountId}`);
    }

    /**
     * Rotate the IMAP/SMTP password for one of the current user's mail accounts.
     * Returns the new plaintext password once.
     * @returns {Promise<{password:string}>}
     */
    async rotateMyMailPassword(accountId) {
        return this.request('POST', `/mail/accounts/${accountId}/rotate-password`);
    }

    async listMailFolders(accountId) {
        return this.request('GET', `/mail/${accountId}/folders`);
    }

    async listMailMessages(accountId, folder, { limit = 50, offset = 0, search = null } = {}) {
        const params = new URLSearchParams();
        params.set('limit', String(limit));
        params.set('offset', String(offset));
        if (search) params.set('search', search);
        return this.request('GET', `/mail/${accountId}/folders/${encodeURIComponent(folder)}/messages?${params.toString()}`);
    }

    async getMailMessage(accountId, folder, uid) {
        return this.request('GET', `/mail/${accountId}/folders/${encodeURIComponent(folder)}/messages/${uid}`);
    }

    async setMailMessageFlags(accountId, folder, uid, { seen = null } = {}) {
        const body = {};
        if (seen != null) body.seen = !!seen;
        return this.request('POST', `/mail/${accountId}/folders/${encodeURIComponent(folder)}/messages/${uid}/flags`, body);
    }

    async moveMailMessage(accountId, folder, uid, destination) {
        return this.request('POST', `/mail/${accountId}/folders/${encodeURIComponent(folder)}/messages/${uid}/move`, { destination });
    }

    async deleteMailMessage(accountId, folder, uid) {
        return this.request('DELETE', `/mail/${accountId}/folders/${encodeURIComponent(folder)}/messages/${uid}`);
    }

    async sendMail(accountId, { to, cc = null, bcc = null, subject, body_text = null, body_html = null, attachments = null, existing_file_ids = null }) {
        const body = { to, subject };
        if (cc) body.cc = cc;
        if (bcc) body.bcc = bcc;
        if (body_text != null) body.body_text = body_text;
        if (body_html != null) body.body_html = body_html;
        if (attachments) body.attachments = attachments;
        if (existing_file_ids && existing_file_ids.length) body.existing_file_ids = existing_file_ids;
        return this.request('POST', `/mail/${accountId}/send`, body);
    }

    /**
     * Persist the Nth attachment of an inbound mail message into the
     * caller's UserFile set (the same set posts/DMs can attach from).
     * Returns ``{id, original_name, mime_type, file_size, url}``.
     */
    async saveMailAttachmentToFiles(accountId, folder, uid, attachmentIndex, { description = null, alt_text = null } = {}) {
        const body = {};
        if (description != null) body.description = description;
        if (alt_text != null) body.alt_text = alt_text;
        return this.request(
            'POST',
            `/mail/${accountId}/folders/${encodeURIComponent(folder)}/messages/${uid}/attachments/${attachmentIndex}/save-to-files`,
            body,
        );
    }

    /**
     * Thin wrapper over ``GET /social/files`` so the mailbox compose
     * file-picker can pull from the caller's UserFile set without
     * pulling in the full media-picker module.
     */
    async listMyUserFiles({ search = null, mimeTypePrefix = null, includeGlobal = false, includeGroupShared = false, limit = 50, offset = 0 } = {}) {
        const params = new URLSearchParams();
        params.set('limit', String(limit));
        params.set('offset', String(offset));
        if (search) params.set('search', search);
        if (mimeTypePrefix) params.set('mime_type_prefix', mimeTypePrefix);
        if (includeGlobal) params.set('include_global', 'true');
        if (includeGroupShared) params.set('include_group_shared', 'true');
        return this.request('GET', `/social/files?${params.toString()}`);
    }

    // -------- Self-service alias / quota / pricing (SCRIP-charged) --------

    async getMailPricing(domain = null) {
        const q = domain ? `?domain=${encodeURIComponent(domain)}` : '';
        return this.request('GET', `/mail/pricing${q}`);
    }

    async getMailDomains() {
        return this.request('GET', '/mail/domains');
    }

    async listMyMailboxAliases(accountId) {
        return this.request('GET', `/mail/accounts/${accountId}/aliases`);
    }

    async createMyMailboxAlias(accountId, { address, forwards_to = [], permitted_senders = null }) {
        const body = { address, forwards_to };
        if (permitted_senders) body.permitted_senders = permitted_senders;
        return this.request('POST', `/mail/accounts/${accountId}/aliases`, body);
    }

    async deleteMyMailboxAlias(accountId, aliasId) {
        return this.request('DELETE', `/mail/accounts/${accountId}/aliases/${aliasId}`);
    }

    async upgradeMyMailboxQuota(accountId, additionalGb) {
        return this.request('POST', `/mail/accounts/${accountId}/quota`, { additional_gb: additionalGb });
    }

    /**
     * Recipient-autocomplete source pulled from the caller's social graph
     * (followers + following). Each contact is tagged with a ``source`` of
     * ``mutual``/``following``/``followers`` so the UI can prioritise.
     */
    async getMailSocialContacts(query = '', limit = 8) {
        const params = new URLSearchParams();
        if (query) params.set('q', query);
        params.set('limit', String(limit));
        return this.request('GET', `/mail/contacts/social?${params.toString()}`);
    }

    // ==================== Mail Admin ====================

    async getMailAdminStatus() {
        return this.request('GET', '/admin/mail/status');
    }

    async getMailAdminDomainStats() {
        return this.request('GET', '/admin/mail/domain-stats');
    }

    /**
     * List domains configured on the connected Mail-in-a-Box server (admin).
     * @returns {Promise<{domains: string[]}>}
     */
    async listMailAdminDomains() {
        return this.request('GET', '/admin/mail/domains');
    }

    // ---- OIDC relying-party client administration -------------------------
    // Registration used to be CLI-only, which meant onboarding a relying party
    // required shell access to the database host.

    /**
     * List every registered OIDC relying party.
     * Never carries a secret: only a hash is stored server-side.
     * @returns {Promise<Array<Object>>}
     */
    async listOidcClients() {
        return this.request('GET', '/admin/oidc/clients');
    }

    /**
     * Register a relying party.
     * The returned client_secret is shown ONCE and is unrecoverable after.
     * Public clients (isConfidential=false) get no secret and rely on PKCE.
     * @returns {Promise<{client_id: string, client_secret: ?string}>}
     */
    async registerOidcClient(clientName, redirectUris, scopes = null, isConfidential = true,
                             backchannelLogoutUri = null, logoUri = null, theming = null) {
        const body = {
            backchannel_logout_uri: backchannelLogoutUri || null,
            client_name: clientName,
            redirect_uris: redirectUris,
            is_confidential: isConfidential,
            logo_uri: logoUri || null,
        };
        if (theming) {
            // Per-client sign-in theming: background image/video URLs and
            // colour tokens. Validated server-side (https URLs, strict colours).
            for (const k of ['background_uri', 'background_video_uri', 'bg_color', 'accent_color']) {
                if (theming[k]) body[k] = theming[k];
            }
        }
        if (scopes) body.scopes = scopes;
        return this.request('POST', '/admin/oidc/clients', body);
    }

    /**
     * Issue a fresh secret for a confidential client, returned once.
     * The previous secret stops working immediately.
     * @returns {Promise<{client_id: string, client_secret: string}>}
     */
    async rotateOidcClientSecret(clientId) {
        return this.request('POST', `/admin/oidc/clients/${encodeURIComponent(clientId)}/rotate-secret`);
    }

    /**
     * Delete a relying party and revoke every token it holds.
     * @returns {Promise<{client_id: string, deleted: boolean}>}
     */
    async deleteOidcClient(clientId) {
        return this.request('DELETE', `/admin/oidc/clients/${encodeURIComponent(clientId)}`);
    }

    /**
     * Applications the current user has granted access to via OIDC.
     * Scoped to the caller by the token, not by any parameter.
     * @returns {Promise<Array<{client_id, client_name, scopes, granted_time}>>}
     */
    async listAuthorizedApps() {
        return this.request('GET', '/user/oidc/consents');
    }

    /**
     * Withdraw the current user's grant to an application. Also revokes the
     * application's live tokens for this user, so access stops immediately.
     * @returns {Promise<{client_id: string, revoked_tokens: number}>}
     */
    async revokeAuthorizedApp(clientId) {
        return this.request('DELETE', `/user/oidc/consents/${encodeURIComponent(clientId)}`);
    }

    /**
     * Get the admin-curated managed-domains list shown to users in the
     * new-mailbox / new-alias dropdowns.
     * @returns {Promise<{domains: string[], default_domain: ?string}>}
     */
    async getMailAdminManagedDomains() {
        return this.request('GET', '/admin/mail/managed-domains');
    }

    /**
     * Replace the admin-curated managed-domains list. Pass an empty array to
     * clear it, which re-enables the lazy import from Mail-in-a-Box.
     * @param {string[]} domains
     * @returns {Promise<{domains: string[], default_domain: ?string}>}
     */
    async setMailAdminManagedDomains(domains) {
        return this.request('PUT', '/admin/mail/managed-domains', { domains });
    }

    /**
     * Import the domain list from the connected Mail-in-a-Box server.
     * @returns {Promise<Object>}
     */
    async importMailAdminDomains() {
        return this.request('POST', '/admin/mail/domains/import');
    }

    async listMailAdminAccounts({ status = null, owner_user_id = null, domain = null, search = null, limit = 100, offset = 0 } = {}) {
        const params = new URLSearchParams();
        if (status) params.set('status', status);
        if (owner_user_id != null) params.set('owner_user_id', String(owner_user_id));
        if (domain) params.set('domain', domain);
        if (search) params.set('search', search);
        params.set('limit', String(limit));
        params.set('offset', String(offset));
        return this.request('GET', `/admin/mail/accounts?${params.toString()}`);
    }

    async provisionMailAdminAccount({ email, owner_user_id, address_type = null, quota_mb = null, password = null, privileges = null }) {
        const body = { email, owner_user_id };
        if (address_type) body.address_type = address_type;
        if (quota_mb != null) body.quota_mb = quota_mb;
        if (password) body.password = password;
        if (privileges) body.privileges = privileges;
        return this.request('POST', '/admin/mail/accounts', body);
    }

    async deleteMailAdminAccount(accountId) {
        return this.request('DELETE', `/admin/mail/accounts/${accountId}`);
    }

    async syncMailAdmin({ apply = false, prune_local = false } = {}) {
        return this.request('POST', '/admin/mail/sync', { apply, prune_local });
    }

    async listMailAliases() {
        return this.request('GET', '/admin/mail/aliases');
    }

    async createMailAlias({ address, forwards_to, permitted_senders = null }) {
        const body = { address, forwards_to };
        if (permitted_senders) body.permitted_senders = permitted_senders;
        return this.request('POST', '/admin/mail/aliases', body);
    }

    async deleteMailAlias(aliasId) {
        return this.request('DELETE', `/admin/mail/aliases/${aliasId}`);
    }

    /**
     * List per-domain mailbox/alias/storage SCRIP pricing.
     * @returns {Promise<{pricing: Array<DomainPricing>, default: DomainPricing}>}
     */
    async listMailDomainPricing() {
        return this.request('GET', '/admin/mail/pricing');
    }

    /**
     * Set/clear pricing fields for a domain (use ``"default"`` for the
     * platform fallback tier). Pass ``""`` to clear a field.
     */
    async upsertMailDomainPricing(domain, body) {
        return this.request('PUT', `/admin/mail/pricing/${encodeURIComponent(domain)}`, body);
    }

    // ==================== Billing — User ====================

    /**
     * Get the caller's SCRIP balance and projected runway.
     * @returns {Promise<{symbol:string, balance:string, runway_days:?number, cents_equivalent:number}>}
     */
    async getScripBalance() {
        return this.request('GET', '/billing/scrip/balance');
    }

    /**
     * List SKUs purchasable by the caller.
     * @param {object} opts
     * @param {string} [opts.kind] - Filter by SKUKind value (e.g. 'scrip_pack', 'quota_user_attachment').
     * @param {boolean} [opts.enabled_only=true]
     */
    async listBillingSKUs({ kind = null, enabled_only = true } = {}) {
        const params = new URLSearchParams();
        if (kind) params.set('kind', kind);
        params.set('enabled_only', String(enabled_only));
        return this.request('GET', `/billing/skus?${params.toString()}`);
    }

    /**
     * List the caller's quota contracts.
     */
    async listMyContracts() {
        return this.request('GET', '/billing/contracts');
    }

    /**
     * Create a quota contract for the caller (e.g. mailbox, attachment tier).
     */
    async createContract({ sku_code, params = null }) {
        const body = { sku_code };
        if (params) body.params = params;
        return this.request('POST', '/billing/contracts', body);
    }

    /**
     * Cancel one of the caller's quota contracts.
     */
    async cancelContract(contractId) {
        return this.request('POST', `/billing/contracts/${contractId}/cancel`);
    }

    /**
     * Switch a contract to a different SKU (tier change).
     */
    async changeContractSKU(contractId, skuCode) {
        return this.request(
            'POST',
            `/billing/contracts/${contractId}/change-sku`,
            { sku_code: skuCode }
        );
    }

    /**
     * Get the caller's attachment-storage usage and projected daily SCRIP charge.
     * @returns {Promise<{used_bytes:number, used_gb:string, included_gb:string,
     *   overage_per_gb_scrip:string, base_daily_scrip:string,
     *   projected_daily_scrip:string, contract_id:?number,
     *   contract_status:?string, sku_code:?string}>}
     */
    async getAttachmentUsage() {
        return this.request('GET', '/billing/attachments/usage');
    }

    /**
     * Buy more attachment storage by switching to a higher-tier
     * QUOTA_USER_ATTACHMENT SKU. Auto-creates a contract if the user
     * doesn't have one yet.
     */
    async upgradeAttachmentTier(skuCode) {
        return this.request(
            'POST',
            '/billing/attachments/upgrade',
            { sku_code: skuCode }
        );
    }

    // ==================== Billing — Admin ====================

    async adminListSKUs({ kind = null, enabled_only = false } = {}) {
        const params = new URLSearchParams();
        if (kind) params.set('kind', kind);
        params.set('enabled_only', String(enabled_only));
        return this.request('GET', `/admin/billing/skus?${params.toString()}`);
    }

    /**
     * Create or update a SKU. ``payload.code`` must be set; the server
     * rejects a body whose code differs from the path.
     */
    async adminUpsertSKU(payload) {
        return this.request(
            'PUT',
            `/admin/billing/skus/${encodeURIComponent(payload.code)}`,
            payload
        );
    }

    /**
     * Disable a SKU (the server sets ``enabled=false``; the row is kept).
     */
    async adminDeleteSKU(code) {
        return this.request('DELETE', `/admin/billing/skus/${encodeURIComponent(code)}`);
    }

    /**
     * Push a SKU to Square's catalog (creates or updates the linked item).
     */
    async adminSyncSKUToSquare(code) {
        return this.request(
            'POST',
            `/admin/billing/skus/${encodeURIComponent(code)}/square/sync`
        );
    }

    /**
     * Pull SKUs from Square. ``create_missing`` will create local SKU
     * rows (disabled, kind=SCRIP_PACK) for unrecognised Square items.
     */
    async adminImportSKUsFromSquare({ create_missing = false } = {}) {
        return this.request(
            'POST',
            '/admin/billing/square/import',
            { create_missing }
        );
    }

    /**
     * Per-user attachment storage report.
     * @param {object} opts
     * @param {number} [opts.user_id] - If set, return just that user.
     * @param {number} [opts.limit=50]
     */
    async adminGetAttachmentUsage({ user_id = null, limit = 50 } = {}) {
        const params = new URLSearchParams();
        if (user_id != null) params.set('user_id', String(user_id));
        params.set('limit', String(limit));
        return this.request('GET', `/admin/billing/attachments/usage?${params.toString()}`);
    }

    async adminListContracts({ user_id = null, status = null, limit = 100, offset = 0 } = {}) {
        const params = new URLSearchParams();
        if (user_id != null) params.set('user_id', String(user_id));
        if (status) params.set('status', status);
        params.set('limit', String(limit));
        params.set('offset', String(offset));
        return this.request('GET', `/admin/billing/contracts?${params.toString()}`);
    }

    async adminCancelContract(contractId) {
        return this.request('POST', `/admin/billing/contracts/${contractId}/cancel`);
    }

    // ==================== Treasury & Monetization — Admin ====================

    /** Current platform treasury (__treasury__) scrip balance. */
    async adminGetTreasuryBalance() {
        return this.request('GET', '/admin/billing/treasury/balance');
    }

    /**
     * Platform revenue breakdown over a trailing window.
     * @param {number} [hours=720] - Window size (1..8760).
     */
    async adminGetTreasuryRevenue(hours = 720) {
        const params = new URLSearchParams();
        params.set('hours', String(hours));
        return this.request('GET', `/admin/billing/treasury/revenue?${params.toString()}`);
    }

    /** Read the monetization/platform-fee settings. */
    async adminGetMonetizationSettings() {
        return this.request('GET', '/admin/billing/treasury/settings');
    }

    /**
     * Update monetization/platform-fee settings. Only provided keys change.
     * @param {object} updates - Any of platform_tip_fee_percent,
     *   platform_unlock_fee_percent, platform_dm_unlock_fee_percent,
     *   revenue_share_percent, revenue_share_interval_hours, default_monetized.
     */
    async adminUpdateMonetizationSettings(updates) {
        return this.request('PUT', '/admin/billing/treasury/settings', updates);
    }

    // ==================== Account Monetization & Revenue Sharing (feature 16) ====================

    /**
     * ADMIN: Set a user's monetization status.
     * @param {number} userId
     * @param {boolean} isMonetized
     * @param {string} [reason]
     */
    async adminSetUserMonetization(userId, isMonetized, reason = null) {
        const body = { is_monetized: !!isMonetized };
        if (reason) body.reason = reason;
        return this.request('PUT', `/admin/users/${userId}/monetization`, body);
    }

    /**
     * ADMIN: List accounts by monetization status.
     * @param {string} [status='monetized'] - 'monetized' | 'unmonetized' | 'all'
     */
    async adminListMonetizationAccounts(status = 'monetized') {
        const params = new URLSearchParams();
        params.set('status', status);
        return this.request('GET', `/admin/monetization/accounts?${params.toString()}`);
    }

    /**
     * ADMIN: Payout history over a trailing window.
     * @param {number} [hours=720]
     */
    async adminGetPayoutHistory(hours = 720) {
        const params = new URLSearchParams();
        params.set('hours', String(hours));
        return this.request('GET', `/admin/monetization/payouts?${params.toString()}`);
    }

    /** ADMIN: Aggregate monetization analytics snapshot. */
    async adminGetMonetizationAnalytics() {
        return this.request('GET', '/admin/monetization/analytics');
    }

    /**
     * ADMIN: Monetization status-change audit log.
     * @param {number} [limit=100]
     */
    async adminGetMonetizationEvents(limit = 100) {
        const params = new URLSearchParams();
        params.set('limit', String(limit));
        return this.request('GET', `/admin/monetization/events?${params.toString()}`);
    }

    /**
     * ADMIN: Set whether new accounts start monetized.
     * @param {boolean} defaultMonetized
     */
    async adminSetDefaultMonetized(defaultMonetized) {
        return this.request('PUT', '/admin/settings/monetization/default', {
            default_monetized: !!defaultMonetized,
        });
    }

    /**
     * ADMIN: Trigger a revenue-share payout cycle on demand.
     * @param {number} [cycleHours] - Optional override for the cycle window.
     */
    async adminTriggerPayout(cycleHours = null) {
        const body = {};
        if (cycleHours) body.cycle_hours = cycleHours;
        return this.request('POST', '/admin/monetization/payout/trigger', body);
    }

    /** Current user's monetization status, engagement score & recent payouts. */
    async getMyMonetizationStatus() {
        return this.request('GET', '/social/monetization/me');
    }

    /** Current user's full engagement-score breakdown. */
    async getMyEngagementBreakdown() {
        return this.request('GET', '/social/monetization/me/score');
    }

    // ==================== Federation Admin ====================

    /** ADMIN: trust-dashboard summary (peer counts, avg trust, edge count). */
    async getFederationDashboard() {
        return this.request('GET', '/admin/federation/dashboard');
    }

    /** ADMIN: federation settings (enabled, local_domain, peering_policy, key). */
    async getFederationSettings() {
        return this.request('GET', '/admin/federation/settings');
    }

    /** ADMIN: list known peers, optionally filtered by status. */
    async getFederationPeers(status = null) {
        const params = new URLSearchParams();
        if (status) params.set('status', status);
        const qs = params.toString();
        return this.request('GET', `/admin/federation/peers${qs ? '?' + qs : ''}`);
    }

    /** ADMIN: peer detail + trust breakdown for a single domain. */
    async getFederationPeer(domain) {
        return this.request('GET', `/admin/federation/peers/${encodeURIComponent(domain)}`);
    }

    /** ADMIN: manually asserted trust edges. */
    async getFederationTrustEdges() {
        return this.request('GET', '/admin/federation/trust/edges');
    }

    /** ADMIN: full path-vector network graph (nodes + edges) for visualization. */
    async getFederationGraph() {
        return this.request('GET', '/admin/federation/graph');
    }

    /** ADMIN: routing information base (RIB) — every candidate path-vector route. */
    async getFederationRoutes(dest = null, includeWithdrawn = false) {
        const params = new URLSearchParams();
        if (dest) params.set('dest', dest);
        if (includeWithdrawn) params.set('include_withdrawn', 'true');
        const qs = params.toString();
        return this.request('GET', `/admin/federation/routes${qs ? '?' + qs : ''}`);
    }

    /** ADMIN: trigger an immediate route-advertisement exchange with all peers. */
    async exchangeFederationRoutes() {
        return this.request('POST', '/admin/federation/routes/exchange');
    }

    /** ADMIN: cluster node membership + live heartbeats. */
    async getClusterNodes() {
        return this.request('GET', '/admin/cluster/nodes');
    }

    /** ADMIN: aggregate routing/reachability + resilience statistics. */
    async getFederationNetworkHealth() {
        return this.request('GET', '/admin/federation/network-health');
    }

    /** ADMIN: cross-domain value-transfer settings (Phase 9). */
    async getFederationValueSettings() {
        return this.request('GET', '/admin/federation/value/settings');
    }

    /** ADMIN: update cross-domain value-transfer settings (Phase 9). */
    async updateFederationValueSettings(settings) {
        return this.request('PUT', '/admin/federation/value/settings', settings);
    }

    /** ADMIN: per-peer/currency reserve balances (Phase 9). */
    async getFederationReserves() {
        return this.request('GET', '/admin/federation/value/reserves');
    }

    /** ADMIN: published currency-swap rates (Phase 9). */
    async getFederationSwapRates() {
        return this.request('GET', '/admin/federation/value/swap-rates');
    }

    /** ADMIN: create/update a currency-swap rate (Phase 9). */
    async upsertFederationSwapRate(rate) {
        return this.request('PUT', '/admin/federation/value/swap-rates', rate);
    }

    /** ADMIN: reconcile reserve ledgers vs escrowed/credited amounts (Phase 9). */
    async getFederationReconcile() {
        return this.request('GET', '/admin/federation/value/reconcile');
    }

    /** ADMIN: network-messaging resource-limit settings (Phase 10). */
    async getFederationMessagingSettings() {
        return this.request('GET', '/admin/federation/messaging/settings');
    }

    /** ADMIN: update network-messaging resource-limit settings (Phase 10). */
    async updateFederationMessagingSettings(settings) {
        return this.request('PUT', '/admin/federation/messaging/settings', settings);
    }

    /** ADMIN: federated-search resource-limit settings (Phase 11). */
    async getFederationSearchSettings() {
        return this.request('GET', '/admin/federation/search/settings');
    }

    /** ADMIN: update federated-search resource-limit settings (Phase 11). */
    async updateFederationSearchSettings(settings) {
        return this.request('PUT', '/admin/federation/search/settings', settings);
    }

    // ==================== Traffic ====================

    /** ADMIN: the country deny/allow policy. */
    async getCountryPolicy() {
        return this.request('GET', '/admin/traffic/country-policy');
    }

    /** ADMIN: replace the country deny/allow policy. */
    async updateCountryPolicy(policy) {
        return this.request('PUT', '/admin/traffic/country-policy', policy);
    }

    /** ADMIN: the last complete minute of traffic (StatsTrafficView). */
    async getTrafficLive() {
        return this.request('GET', '/admin/traffic/live');
    }

    /**
     * ADMIN: one traffic series. `params` takes from, to (ISO 8601), step
     * (10s, 1m, 1h or auto), labels ("key=value,...") and group_by.
     */
    async getTrafficSeries(name, params = {}) {
        return this.request('GET', '/admin/traffic/series', { name, ...params });
    }

    /**
     * ADMIN: the group, country, region, client, status_class,
     * refusal_reason or login_method values with the most events over the
     * last `hours`.
     */
    async getTrafficTop(by, hours = 24, limit = 10) {
        return this.request('GET', '/admin/traffic/top', { by, hours, limit });
    }

    /**
     * ADMIN: what /stats/public shows (TrafficPublicStatsGet): enabled,
     * hidden_sections, min_clients, max_countries, plus the sections there
     * are and where distinct clients are counted (valkey or local).
     */
    async getPublicStatsConfig() {
        return this.request('GET', '/admin/traffic/public');
    }

    /** ADMIN: replace what /stats/public shows (TrafficPublicStatsSet). */
    async updatePublicStatsConfig(config) {
        return this.request('PUT', '/admin/traffic/public', config);
    }

    // ==================== WebSocket ====================

    /**
     * Initialize the WebSocket client
     * @returns {TxwtfWebSocket} The WebSocket client instance
     */
    initWebSocket() {
        if (typeof TxwtfWebSocket === 'undefined') {
            console.error('TxwtfWebSocket class not found. Include txwtf-websocket.js first.');
            return null;
        }
        this.ws = new TxwtfWebSocket(this);
        return this.ws;
    }
}

// Export a singleton instance
const api = new TxwtfAPI();

// Make the client available to both browser scripts and Node-based tests
if (typeof window !== 'undefined') {
    window.TxwtfAPI = TxwtfAPI;
    window.txwtfApi = api;
}

if (typeof module !== 'undefined' && module.exports) {
    module.exports = { TxwtfAPI };
}
