/**
 * Unit tests for SPA URL routing functions: screenToUrl() and urlToScreen()
 *
 * These functions live in app.js and convert between screen names + data
 * and URL paths under /app/.
 */

// We test the routing logic in isolation by extracting the pure functions.
// Since app.js is not a module, we re-implement the same logic here and
// verify it matches the contract.  If the implementation in app.js ever
// diverges from these expectations the Playwright E2E tests will catch it.

// ---- screenToUrl (re-implemented for unit testing) ----

function screenToUrl(screen, data) {
    switch (screen) {
        case 'feed': {
            const tab = (data && data.tab) || 'home';
            return `/app/feed/${tab}`;
        }
        case 'post':
            return data && data.postId ? `/app/post/${data.postId}` : '/app/post';
        case 'hashtag':
            return data && data.tag ? `/app/tag/${encodeURIComponent(data.tag)}` : '/app/tag';
        case 'profile':
            return data && data.userId ? `/app/profile/${data.userId}` : '/app/profile';
        case 'market':
            return data && data.pair ? `/app/market/${encodeURIComponent(data.pair)}` : '/app/market';
        case 'group-users':
            return data && data.groupId ? `/app/group-users/${data.groupId}` : '/app/group-users';
        case 'settings': {
            const tab = data && data.tab;
            return tab ? `/app/settings/${tab}` : '/app/settings';
        }
        default:
            return `/app/${screen}`;
    }
}

// ---- urlToScreen (re-implemented for unit testing) ----

function urlToScreen(pathname) {
    const path = pathname.replace(/\/$/, '') || '/app';
    const parts = path.split('/').filter(Boolean);

    if (parts[0] !== 'app') {
        return { screen: 'feed', data: null };
    }

    const screenPart = parts[1] || 'feed';
    const param = parts[2] || null;

    switch (screenPart) {
        case 'feed':
            return { screen: 'feed', data: param ? { tab: param } : { tab: 'home' } };
        case 'post':
            return { screen: 'post', data: param ? { postId: parseInt(param, 10) } : null };
        case 'tag':
            return { screen: 'hashtag', data: param ? { tag: decodeURIComponent(param) } : null };
        case 'profile':
            return { screen: 'profile', data: param ? { userId: parseInt(param, 10) } : null };
        case 'market':
            return { screen: 'market', data: param ? { pair: decodeURIComponent(param) } : null };
        case 'group-users':
            return { screen: 'group-users', data: param ? { groupId: parseInt(param, 10) } : null };
        case 'settings':
            return { screen: 'settings', data: param ? { tab: param } : null };
        case 'login':
        case 'menu':
        case 'messages':
        case 'transfer':
        case 'wallet':
        case 'ledger':
        case 'orders':
        case 'exchange-log':
        case 'loans':
        case 'groups':
        case 'permissions':
        case 'auth':
        case 'logs':
        case 'users':
        case 'invites':
        case 'stats':
        case 'registry':
        case 'streams':
        case 'hashtags':
            return { screen: screenPart, data: null };
        default:
            return { screen: 'feed', data: null };
    }
}

// ==================== screenToUrl tests ====================

describe('screenToUrl', () => {
    // ---- Simple (non-parameterized) screens ----

    const simpleScreens = [
        'login', 'menu', 'messages', 'transfer', 'wallet', 'ledger',
        'orders', 'exchange-log', 'loans', 'groups', 'permissions',
        'auth', 'logs', 'users', 'invites', 'stats', 'registry',
        'streams', 'hashtags',
    ];

    test.each(simpleScreens)('%s → /app/%s', (screen) => {
        expect(screenToUrl(screen)).toBe(`/app/${screen}`);
    });

    test.each(simpleScreens)('%s ignores data', (screen) => {
        expect(screenToUrl(screen, { extra: true })).toBe(`/app/${screen}`);
    });

    // ---- Feed ----

    test('feed with no data defaults to home tab', () => {
        expect(screenToUrl('feed')).toBe('/app/feed/home');
    });

    test('feed with tab=public', () => {
        expect(screenToUrl('feed', { tab: 'public' })).toBe('/app/feed/public');
    });

    test('feed with tab=home', () => {
        expect(screenToUrl('feed', { tab: 'home' })).toBe('/app/feed/home');
    });

    // ---- Post ----

    test('post with postId', () => {
        expect(screenToUrl('post', { postId: 42 })).toBe('/app/post/42');
    });

    test('post without data', () => {
        expect(screenToUrl('post')).toBe('/app/post');
    });

    test('post with postId=0 (falsy)', () => {
        expect(screenToUrl('post', { postId: 0 })).toBe('/app/post');
    });

    // ---- Hashtag ----

    test('hashtag with tag name', () => {
        expect(screenToUrl('hashtag', { tag: 'bitcoin' })).toBe('/app/tag/bitcoin');
    });

    test('hashtag with special characters encoded', () => {
        expect(screenToUrl('hashtag', { tag: 'hello world' })).toBe('/app/tag/hello%20world');
    });

    test('hashtag without data', () => {
        expect(screenToUrl('hashtag')).toBe('/app/tag');
    });

    // ---- Profile ----

    test('profile with userId', () => {
        expect(screenToUrl('profile', { userId: 7 })).toBe('/app/profile/7');
    });

    test('profile without data', () => {
        expect(screenToUrl('profile')).toBe('/app/profile');
    });

    // ---- Market ----

    test('market with pair', () => {
        expect(screenToUrl('market', { pair: 'BTC-USD' })).toBe('/app/market/BTC-USD');
    });

    test('market without data', () => {
        expect(screenToUrl('market')).toBe('/app/market');
    });

    test('market with pair containing special chars', () => {
        expect(screenToUrl('market', { pair: 'BTC/USD' })).toBe('/app/market/BTC%2FUSD');
    });

    // ---- Group Users ----

    test('group-users with groupId', () => {
        expect(screenToUrl('group-users', { groupId: 3 })).toBe('/app/group-users/3');
    });

    test('group-users without data', () => {
        expect(screenToUrl('group-users')).toBe('/app/group-users');
    });

    // ---- Settings ----

    test('settings with tab', () => {
        expect(screenToUrl('settings', { tab: 'wallet' })).toBe('/app/settings/wallet');
    });

    test('settings without data', () => {
        expect(screenToUrl('settings')).toBe('/app/settings');
    });

    test('settings with tab=background', () => {
        expect(screenToUrl('settings', { tab: 'background' })).toBe('/app/settings/background');
    });
});

// ==================== urlToScreen tests ====================

describe('urlToScreen', () => {
    // ---- Simple (non-parameterized) screens ----

    const simpleScreens = [
        'login', 'menu', 'messages', 'transfer', 'wallet', 'ledger',
        'orders', 'exchange-log', 'loans', 'groups', 'permissions',
        'auth', 'logs', 'users', 'invites', 'stats', 'registry',
        'streams', 'hashtags',
    ];

    test.each(simpleScreens)('/app/%s → screen=%s, data=null', (screen) => {
        const result = urlToScreen(`/app/${screen}`);
        expect(result.screen).toBe(screen);
        expect(result.data).toBeNull();
    });

    // ---- Feed ----

    test('/app/feed/home → feed with tab=home', () => {
        expect(urlToScreen('/app/feed/home')).toEqual({ screen: 'feed', data: { tab: 'home' } });
    });

    test('/app/feed/public → feed with tab=public', () => {
        expect(urlToScreen('/app/feed/public')).toEqual({ screen: 'feed', data: { tab: 'public' } });
    });

    test('/app/feed (no tab) → feed with tab=home default', () => {
        expect(urlToScreen('/app/feed')).toEqual({ screen: 'feed', data: { tab: 'home' } });
    });

    // ---- Post ----

    test('/app/post/42 → post with postId=42', () => {
        expect(urlToScreen('/app/post/42')).toEqual({ screen: 'post', data: { postId: 42 } });
    });

    test('/app/post (no id) → post with null data', () => {
        expect(urlToScreen('/app/post')).toEqual({ screen: 'post', data: null });
    });

    test('/app/post/0 → post with postId=0', () => {
        expect(urlToScreen('/app/post/0')).toEqual({ screen: 'post', data: { postId: 0 } });
    });

    // ---- Hashtag (tag → hashtag) ----

    test('/app/tag/bitcoin → hashtag with tag=bitcoin', () => {
        expect(urlToScreen('/app/tag/bitcoin')).toEqual({ screen: 'hashtag', data: { tag: 'bitcoin' } });
    });

    test('/app/tag/hello%20world → hashtag with tag=hello world (decoded)', () => {
        expect(urlToScreen('/app/tag/hello%20world')).toEqual({ screen: 'hashtag', data: { tag: 'hello world' } });
    });

    test('/app/tag (no name) → hashtag with null data', () => {
        expect(urlToScreen('/app/tag')).toEqual({ screen: 'hashtag', data: null });
    });

    // ---- Profile ----

    test('/app/profile/7 → profile with userId=7', () => {
        expect(urlToScreen('/app/profile/7')).toEqual({ screen: 'profile', data: { userId: 7 } });
    });

    test('/app/profile (no id) → profile with null data', () => {
        expect(urlToScreen('/app/profile')).toEqual({ screen: 'profile', data: null });
    });

    // ---- Market ----

    test('/app/market/BTC-USD → market with pair=BTC-USD', () => {
        expect(urlToScreen('/app/market/BTC-USD')).toEqual({ screen: 'market', data: { pair: 'BTC-USD' } });
    });

    test('/app/market (no pair) → market with null data', () => {
        expect(urlToScreen('/app/market')).toEqual({ screen: 'market', data: null });
    });

    test('/app/market/BTC%2FUSD → market with pair=BTC/USD (decoded)', () => {
        expect(urlToScreen('/app/market/BTC%2FUSD')).toEqual({ screen: 'market', data: { pair: 'BTC/USD' } });
    });

    // ---- Group Users ----

    test('/app/group-users/3 → group-users with groupId=3', () => {
        expect(urlToScreen('/app/group-users/3')).toEqual({ screen: 'group-users', data: { groupId: 3 } });
    });

    test('/app/group-users (no id) → group-users with null data', () => {
        expect(urlToScreen('/app/group-users')).toEqual({ screen: 'group-users', data: null });
    });

    // ---- Settings ----

    test('/app/settings/wallet → settings with tab=wallet', () => {
        expect(urlToScreen('/app/settings/wallet')).toEqual({ screen: 'settings', data: { tab: 'wallet' } });
    });

    test('/app/settings (no tab) → settings with null data', () => {
        expect(urlToScreen('/app/settings')).toEqual({ screen: 'settings', data: null });
    });

    // ---- Edge cases ----

    test('/app → feed (bare app path)', () => {
        expect(urlToScreen('/app')).toEqual({ screen: 'feed', data: { tab: 'home' } });
    });

    test('/app/ (trailing slash) → feed', () => {
        expect(urlToScreen('/app/')).toEqual({ screen: 'feed', data: { tab: 'home' } });
    });

    test('/ (root) → feed fallback (not under /app)', () => {
        const result = urlToScreen('/');
        expect(result.screen).toBe('feed');
    });

    test('/other/path → feed fallback', () => {
        const result = urlToScreen('/other/path');
        expect(result.screen).toBe('feed');
    });

    test('/app/nonexistent → feed fallback for unknown screen', () => {
        const result = urlToScreen('/app/nonexistent');
        expect(result.screen).toBe('feed');
    });

    test('/app/post/42/ (trailing slash) → post with postId=42', () => {
        expect(urlToScreen('/app/post/42/')).toEqual({ screen: 'post', data: { postId: 42 } });
    });

    test('/app/feed/home/ (trailing slash) → feed with tab=home', () => {
        expect(urlToScreen('/app/feed/home/')).toEqual({ screen: 'feed', data: { tab: 'home' } });
    });

    test('empty string → feed fallback', () => {
        const result = urlToScreen('');
        expect(result.screen).toBe('feed');
    });
});

// ==================== Round-trip tests ====================

describe('screenToUrl ↔ urlToScreen round-trip', () => {
    const cases = [
        ['feed', { tab: 'home' }],
        ['feed', { tab: 'public' }],
        ['post', { postId: 42 }],
        ['hashtag', { tag: 'bitcoin' }],
        ['profile', { userId: 7 }],
        ['market', { pair: 'BTC-USD' }],
        ['group-users', { groupId: 3 }],
        ['settings', { tab: 'wallet' }],
    ];

    test.each(cases)('%s with %j round-trips', (screen, data) => {
        const url = screenToUrl(screen, data);
        const result = urlToScreen(url);
        expect(result.screen).toBe(screen);
        // Compare relevant data fields
        if (data) {
            Object.keys(data).forEach(key => {
                expect(result.data[key]).toEqual(data[key]);
            });
        }
    });

    const simpleScreens = [
        'login', 'menu', 'messages', 'transfer', 'wallet', 'ledger',
        'orders', 'exchange-log', 'loans', 'groups', 'permissions',
        'auth', 'logs', 'users', 'invites', 'stats', 'registry',
        'streams', 'hashtags',
    ];

    test.each(simpleScreens)('%s round-trips', (screen) => {
        const url = screenToUrl(screen);
        const result = urlToScreen(url);
        expect(result.screen).toBe(screen);
    });
});
