/**
 * The browser key store and the cross-tab lock in TxwtfMessagingE2EE
 * (txwtf/static/js/messaging-e2ee.js), phase W0 of
 * docs/roadmap/MULTI_DEVICE_E2EE.md:
 *
 *   - two accounts on one browser store each get their own identity, and an
 *     unscoped identity from an older client goes only to the account whose
 *     published keys it matches;
 *   - two controllers on one store (two tabs) never fork a ratchet;
 *   - a forged message leaves the session (and the one-time prekeys) usable;
 *   - a new session is answered only if the envelope's identity is the
 *     sender's published one (GET /e2ee/keys/identity/{id}).
 *
 * Runs against the real libsodium sumo build and an in-memory stand-in for
 * the E2EE endpoints.
 */

const sodium = require('libsodium-wrappers-sumo');
const { TxwtfE2EE, TxwtfE2EEMemoryStore } = require('../../txwtf/static/js/e2ee');
const { TxwtfMessagingE2EE } = require('../../txwtf/static/js/messaging-e2ee');

jest.setTimeout(30000);

const lib = { TxwtfE2EE, TxwtfE2EEMemoryStore };
const USERS = { alice: 1, bob: 2, carol: 3, mallory: 4 };

/** The E2EE endpoints, in memory (shapes as in messaging-e2ee.test.js). */
class FakeServer {
    constructor() {
        this.keys = {}; // userId -> published bundle + OPK pool
        this.messages = [];
        this.publishes = 0;
        this.identityLookups = 0;
    }

    publish(userId, username, p) {
        this.publishes += 1;
        this.keys[userId] = {
            user_id: userId,
            username,
            registration_id: p.registration_id,
            identity_key_ed25519: p.identity_key_ed25519,
            identity_key_x25519: p.identity_key_x25519,
            signed_prekey: p.signed_prekey,
            opks: (p.one_time_prekeys || []).map((k) => ({ ...k, consumed: false })),
        };
    }

    me(userId) {
        const k = this.keys[userId];
        if (!k) {
            const err = new Error('User has not published encryption keys.');
            err.status = 404;
            throw err;
        }
        const { opks, ...pub } = k;
        return { ...pub, one_time_prekey: null };
    }

    /** GET /e2ee/keys/identity/{id}: identity keys only, nothing consumed. */
    identity(userId) {
        this.identityLookups += 1;
        const k = this.keys[userId];
        if (!k) {
            const err = new Error('User has not published encryption keys.');
            err.status = 404;
            throw err;
        }
        return {
            user_id: k.user_id,
            username: k.username,
            registration_id: k.registration_id,
            identity_key_ed25519: k.identity_key_ed25519,
            identity_key_x25519: k.identity_key_x25519,
        };
    }

    bundle(username) {
        const k = this.keys[USERS[username]];
        if (!k) throw new Error('no keys for ' + username);
        const a = k.opks.find((o) => !o.consumed);
        if (a) a.consumed = true;
        const { opks, ...pub } = k;
        return {
            ...pub,
            one_time_prekey: a ? { key_id: a.key_id, public_key: a.public_key } : null,
        };
    }

    send(convId, senderId, opts) {
        const id = this.messages.length + 1;
        this.messages.push({ id, convId, senderId, opts });
        return { id, conversation_id: convId, sender_id: senderId };
    }

    /** Inbound messages of a conversation for `viewerId`, oldest first. */
    inbox(convId, viewerId) {
        return this.messages
            .filter((m) => m.convId === convId && m.senderId !== viewerId)
            .map((m) => {
                const kr = m.opts.recipient_keys.find((r) => r.recipient === viewerId);
                return {
                    id: m.id,
                    conversation_id: convId,
                    sender_id: m.senderId,
                    algorithm: m.opts.algorithm,
                    envelope: m.opts.envelope || null,
                    is_sender: false,
                    locked: false,
                    ciphertext: kr ? m.opts.ciphertext : null,
                    wrapped_key: kr ? kr.wrapped_key : null,
                    header: kr ? kr.header : null,
                };
            });
    }
}

function makeApi(server, username) {
    const userId = USERS[username];
    return {
        async publishE2EEKeys(p) {
            server.publish(userId, username, p);
            return { published: true };
        },
        async getMyE2EEKeys() {
            return server.me(userId);
        },
        async getPreKeyBundle(name) {
            return server.bundle(name);
        },
        async getE2EEIdentityKeys(id) {
            return server.identity(id);
        },
        async sendEncryptedMessage(convId, opts) {
            return server.send(convId, userId, opts);
        },
    };
}

/** A controller for `username` on `store`; `scoped: false` is an old client. */
function controller(server, username, store, { scoped = true, locks } = {}) {
    return TxwtfMessagingE2EE.create({
        sodium,
        lib,
        api: makeApi(server, username),
        store,
        userId: scoped ? USERS[username] : undefined,
        locks,
    });
}

const peer = (name) => ({ username: name, userId: USERS[name] });

async function drain(ctrl, server, convId, viewer) {
    const out = [];
    for (const m of server.inbox(convId, USERS[viewer])) {
        const p = await ctrl.decryptIncoming(convId, m);
        if (p) out.push(p.text);
    }
    return out;
}

describe('one browser store, several accounts', () => {
    let server;

    beforeAll(async () => {
        await sodium.ready;
    });

    beforeEach(() => {
        server = new FakeServer();
    });

    test('two users on one store do not share an identity', async () => {
        const shared = new TxwtfE2EEMemoryStore();
        const alice = await controller(server, 'alice', shared);
        const bob = await controller(server, 'bob', shared);
        const a = await alice.ensureIdentity(4);
        const b = await bob.ensureIdentity(4);

        expect(e2eeB64(alice, a.identity.sign.pub)).not.toEqual(
            e2eeB64(bob, b.identity.sign.pub)
        );
        // Each published its own keys, and each is what the server lists.
        expect(server.publishes).toBe(2);
        expect(server.keys[1].identity_key_ed25519).toEqual(e2eeB64(alice, a.identity.sign.pub));
        expect(server.keys[2].identity_key_ed25519).toEqual(e2eeB64(bob, b.identity.sign.pub));
        const keys = (await shared.keys()).sort();
        expect(keys).toEqual(['u:1:identity', 'u:2:identity']);

        // And they can talk to each other from the same store.
        await alice.encryptAndSend(10, peer('bob'), 'same browser');
        expect(await drain(bob, server, 10, 'bob')).toEqual(['same browser']);
        await bob.encryptAndSend(10, peer('alice'), 'still works');
        expect(await drain(alice, server, 10, 'alice')).toEqual(['still works']);
        expect(await shared.get('u:1:session:10')).not.toBeNull();
        expect(await shared.get('u:2:session:10')).not.toBeNull();
    });

    test('an unscoped identity goes only to the account it belongs to', async () => {
        const shared = new TxwtfE2EEMemoryStore();
        const bob = await controller(server, 'bob', new TxwtfE2EEMemoryStore());
        await bob.ensureIdentity(4);

        // An older client (no user scoping) set alice up on this store.
        const old = await controller(server, 'alice', shared, { scoped: false });
        const legacy = await old.ensureIdentity(4);
        await old.encryptAndSend(10, peer('bob'), 'from the old client');
        expect(await drain(bob, server, 10, 'bob')).toEqual(['from the old client']);
        await bob.encryptAndSend(10, peer('alice'), 'reply to old');
        expect(await drain(old, server, 10, 'alice')).toEqual(['reply to old']);
        const legacyKeys = (await shared.keys()).sort();
        expect(legacyKeys).toContain('identity');
        expect(legacyKeys).toContain('session:10');

        // Carol signs in on the same browser: she has published nothing
        // (404), so the identity isn't hers. She gets her own and leaves it.
        const carol = await controller(server, 'carol', shared);
        const c = await carol.ensureIdentity(4);
        expect(e2eeB64(carol, c.identity.sign.pub)).not.toEqual(
            e2eeB64(carol, legacy.identity.sign.pub)
        );
        expect(await shared.get('identity')).not.toBeNull();
        expect(await shared.get('session:10')).not.toBeNull();
        expect(server.keys[1].identity_key_ed25519).toEqual(
            e2eeB64(carol, legacy.identity.sign.pub)
        );

        // Alice signs in with the new client: the published keys match, so
        // she adopts the identity and her sessions without publishing again.
        const publishes = server.publishes;
        const alice = await controller(server, 'alice', shared);
        const a = await alice.ensureIdentity(4);
        expect(server.publishes).toBe(publishes);
        expect(e2eeB64(alice, a.identity.sign.pub)).toEqual(
            e2eeB64(alice, legacy.identity.sign.pub)
        );
        const keys = await shared.keys();
        expect(keys.filter((k) => !k.startsWith('u:'))).toEqual([]);
        expect(keys).toContain('u:1:identity');
        expect(keys).toContain('u:1:session:10');
        expect(keys).toContain('u:3:identity');

        // The adopted session carries on where the old client left it.
        await alice.encryptAndSend(10, peer('bob'), 'after the upgrade');
        expect(await drain(bob, server, 10, 'bob')).toEqual([
            'from the old client',
            'after the upgrade',
        ]);
        // Messages the old client opened still render from the moved cache.
        const firstReply = server.inbox(10, USERS.alice)[0];
        expect((await alice.decryptIncoming(10, firstReply)).text).toEqual('reply to old');
    });

    test('an unscoped identity that does not match the published keys is left alone', async () => {
        const shared = new TxwtfE2EEMemoryStore();
        const old = await controller(server, 'alice', shared, { scoped: false });
        await old.ensureIdentity(4);
        const stale = await shared.get('identity');
        // Alice has since published other keys (from somewhere else).
        const elsewhere = await controller(server, 'alice', new TxwtfE2EEMemoryStore());
        await elsewhere.ensureIdentity(4);
        expect(server.keys[1].identity_key_ed25519).not.toEqual(stale.sign_pub);

        const alice = await controller(server, 'alice', shared);
        await alice.ensureIdentity(4);
        expect(await shared.get('identity')).toEqual(stale);
        expect((await shared.get('u:1:identity')).sign_pub).not.toEqual(stale.sign_pub);
    });
});

describe('two tabs on one store', () => {
    let server;

    beforeAll(async () => {
        await sodium.ready;
    });

    beforeEach(() => {
        server = new FakeServer();
    });

    test('the lock is per user', async () => {
        const names = [];
        const locks = {
            request(name, cb) {
                names.push(name);
                return Promise.resolve().then(() => cb({ name }));
            },
        };
        const bob = await controller(server, 'bob', new TxwtfE2EEMemoryStore());
        await bob.ensureIdentity(2);
        const alice = await controller(server, 'alice', new TxwtfE2EEMemoryStore(), {
            locks,
        });
        await alice.encryptAndSend(10, peer('bob'), 'hi');
        expect(names.length).toBeGreaterThan(0);
        expect(new Set(names)).toEqual(new Set(['txwtf-e2ee:1']));
    });

    test('two controllers sending at once do not fork the ratchet', async () => {
        const bob = await controller(server, 'bob', new TxwtfE2EEMemoryStore());
        await bob.ensureIdentity(4);
        const shared = new TxwtfE2EEMemoryStore();
        const tab1 = await controller(server, 'alice', shared);
        const tab2 = await controller(server, 'alice', shared);

        // Both tabs have used the session before.
        await tab1.encryptAndSend(10, peer('bob'), 't1-0');
        await tab2.encryptAndSend(10, peer('bob'), 't2-0');

        const sends = [];
        for (let i = 1; i <= 5; i++) {
            sends.push(tab1.encryptAndSend(10, peer('bob'), `t1-${i}`));
            sends.push(tab2.encryptAndSend(10, peer('bob'), `t2-${i}`));
        }
        await Promise.all(sends);

        const got = await drain(bob, server, 10, 'bob');
        expect(got).toHaveLength(12);
        expect(new Set(got).size).toBe(12);
        // Every message used its own chain position.
        const headers = server.messages.map(
            (m) => m.opts.recipient_keys[0].header
        );
        expect(new Set(headers).size).toBe(12);

        // Bob replies; whichever tab opens it, the other one sees it too.
        await bob.encryptAndSend(10, peer('alice'), 'got them all');
        const [r1, r2] = await Promise.all([
            drain(tab1, server, 10, 'alice'),
            drain(tab2, server, 10, 'alice'),
        ]);
        expect(r1).toEqual(['got them all']);
        expect(r2).toEqual(['got them all']);
        await tab2.encryptAndSend(10, peer('bob'), 'after the turn');
        expect((await drain(bob, server, 10, 'bob')).slice(-1)).toEqual(['after the turn']);
    });

    test('two controllers starting a session at once start one', async () => {
        const bob = await controller(server, 'bob', new TxwtfE2EEMemoryStore());
        await bob.ensureIdentity(4);
        const shared = new TxwtfE2EEMemoryStore();
        const tab1 = await controller(server, 'alice', shared);
        const tab2 = await controller(server, 'alice', shared);
        await Promise.all([
            tab1.encryptAndSend(10, peer('bob'), 'one'),
            tab2.encryptAndSend(10, peer('bob'), 'two'),
        ]);
        expect(server.publishes).toBe(2); // bob, and alice once
        const envelopes = new Set(server.messages.map((m) => m.opts.envelope));
        expect(envelopes.size).toBe(1);
        expect(await drain(bob, server, 10, 'bob')).toEqual(['one', 'two']);
    });

    test('group sends from two controllers do not fork either', async () => {
        const bob = await controller(server, 'bob', new TxwtfE2EEMemoryStore());
        const carol = await controller(server, 'carol', new TxwtfE2EEMemoryStore());
        await bob.ensureIdentity(4);
        await carol.ensureIdentity(4);
        const shared = new TxwtfE2EEMemoryStore();
        const tab1 = await controller(server, 'alice', shared);
        const tab2 = await controller(server, 'alice', shared);
        const members = [peer('bob'), peer('carol')];
        await tab1.encryptAndSendGroup(20, members, 'g0');
        const sends = [];
        for (let i = 1; i <= 3; i++) {
            sends.push(tab1.encryptAndSendGroup(20, members, `a${i}`));
            sends.push(tab2.encryptAndSendGroup(20, members, `b${i}`));
        }
        await Promise.all(sends);
        const inbox = (who) =>
            server.messages
                .filter((m) => m.convId === 20)
                .map((m) => {
                    const kr = m.opts.recipient_keys.find((r) => r.recipient === USERS[who]);
                    return {
                        id: m.id,
                        sender_id: m.senderId,
                        algorithm: m.opts.algorithm,
                        is_sender: false,
                        locked: false,
                        ciphertext: m.opts.ciphertext,
                        wrapped_key: kr.wrapped_key,
                        header: kr.header,
                    };
                });
        for (const [who, ctrl] of [['bob', bob], ['carol', carol]]) {
            const texts = [];
            for (const m of inbox(who)) texts.push((await ctrl.decryptIncoming(20, m)).text);
            expect(texts).toHaveLength(7);
            expect(new Set(texts).size).toBe(7);
        }
    });
});

describe('forged messages', () => {
    let server;

    beforeAll(async () => {
        await sodium.ready;
    });

    beforeEach(() => {
        server = new FakeServer();
    });

    test('a forged first message starts no session and spends no prekey', async () => {
        const bobStore = new TxwtfE2EEMemoryStore();
        const bob = await controller(server, 'bob', bobStore);
        await bob.ensureIdentity(4);
        const alice = await controller(server, 'alice', new TxwtfE2EEMemoryStore());
        await alice.encryptAndSend(10, peer('bob'), 'genuine');
        const [genuine] = server.inbox(10, USERS.bob);
        const opksBefore = Object.keys((await bobStore.get('u:2:identity')).opks);

        const raw = sodium.from_base64(genuine.wrapped_key, sodium.base64_variants.ORIGINAL);
        raw[30] ^= 0x01;
        const forged = {
            ...genuine,
            id: 999,
            wrapped_key: sodium.to_base64(raw, sodium.base64_variants.ORIGINAL),
        };
        await expect(bob.decryptIncoming(10, forged)).rejects.toBeTruthy();
        expect(await bob.hasSession(10)).toBe(false);
        expect(Object.keys((await bobStore.get('u:2:identity')).opks)).toEqual(opksBefore);

        expect((await bob.decryptIncoming(10, genuine)).text).toEqual('genuine');
        expect(Object.keys((await bobStore.get('u:2:identity')).opks)).toHaveLength(
            opksBefore.length - 1
        );
    });

    test('a forged header on an open session leaves it usable', async () => {
        const bob = await controller(server, 'bob', new TxwtfE2EEMemoryStore());
        await bob.ensureIdentity(4);
        const alice = await controller(server, 'alice', new TxwtfE2EEMemoryStore());
        await alice.encryptAndSend(10, peer('bob'), 'one');
        expect(await drain(bob, server, 10, 'bob')).toEqual(['one']);
        await alice.encryptAndSend(10, peer('bob'), 'two');
        const two = server.inbox(10, USERS.bob)[1];

        const h = JSON.parse(
            Buffer.from(two.header, 'base64').toString('utf8')
        );
        const forgedDh = sodium.to_base64(
            sodium.crypto_box_keypair().publicKey,
            sodium.base64_variants.ORIGINAL
        );
        for (const changes of [{ dh: forgedDh, pn: 0, n: 0 }, { n: 50 }]) {
            const header = Buffer.from(JSON.stringify({ ...h, ...changes })).toString('base64');
            await expect(
                bob.decryptIncoming(10, { ...two, id: 900 + changes.n, header })
            ).rejects.toBeTruthy();
        }
        expect((await bob.decryptIncoming(10, two)).text).toEqual('two');
        await bob.encryptAndSend(10, peer('alice'), 'three');
        expect(await drain(alice, server, 10, 'alice')).toEqual(['three']);
    });
});

describe('the X3DH initiator is checked', () => {
    let server;

    beforeAll(async () => {
        await sodium.ready;
    });

    beforeEach(() => {
        server = new FakeServer();
    });

    const opksLeft = (userId) => server.keys[userId].opks.filter((o) => !o.consumed).length;

    /** Mallory starts a session with bob, but the message names alice. */
    async function impersonation(convId, group) {
        const mallory = await controller(server, 'mallory', new TxwtfE2EEMemoryStore());
        if (group) {
            await mallory.encryptAndSendGroup(convId, [peer('bob')], 'it is me, alice');
        } else {
            await mallory.encryptAndSend(convId, peer('bob'), 'it is me, alice');
        }
        const m = server.messages[server.messages.length - 1];
        m.senderId = USERS.alice;
        return server.inbox(convId, USERS.bob).find((x) => x.id === m.id);
    }

    test('a genuine first message opens, and the check spends no prekey', async () => {
        const bob = await controller(server, 'bob', new TxwtfE2EEMemoryStore());
        await bob.ensureIdentity(4);
        const alice = await controller(server, 'alice', new TxwtfE2EEMemoryStore());
        await alice.ensureIdentity(4);
        await alice.encryptAndSend(10, peer('bob'), 'hello');
        const aliceOpks = opksLeft(USERS.alice);
        const lookups = server.identityLookups;
        expect(await drain(bob, server, 10, 'bob')).toEqual(['hello']);
        expect(server.identityLookups).toBe(lookups + 1);
        expect(opksLeft(USERS.alice)).toBe(aliceOpks);
        // Only a new session is checked.
        await alice.encryptAndSend(10, peer('bob'), 'again');
        await drain(bob, server, 10, 'bob');
        expect(server.identityLookups).toBe(lookups + 1);
    });

    test('a 1:1 session from someone else posing as the sender is refused', async () => {
        const bobStore = new TxwtfE2EEMemoryStore();
        const bob = await controller(server, 'bob', bobStore);
        await bob.ensureIdentity(4);
        const alice = await controller(server, 'alice', new TxwtfE2EEMemoryStore());
        await alice.ensureIdentity(4);

        const forged = await impersonation(10, false);
        const opksBefore = Object.keys((await bobStore.get('u:2:identity')).opks);
        await expect(bob.decryptIncoming(10, forged)).rejects.toMatchObject({
            code: 'E2EEInitiatorMismatch',
        });
        expect(await bob.hasSession(10)).toBe(false);
        expect(Object.keys((await bobStore.get('u:2:identity')).opks)).toEqual(opksBefore);

        // Alice's own session in the same conversation still starts.
        await alice.encryptAndSend(10, peer('bob'), 'the real alice');
        const real = server.inbox(10, USERS.bob).slice(-1)[0];
        expect((await bob.decryptIncoming(10, real)).text).toEqual('the real alice');
    });

    test('a group session from someone else posing as the sender is refused', async () => {
        const bob = await controller(server, 'bob', new TxwtfE2EEMemoryStore());
        await bob.ensureIdentity(4);
        const alice = await controller(server, 'alice', new TxwtfE2EEMemoryStore());
        await alice.ensureIdentity(4);
        const forged = await impersonation(20, true);
        await expect(bob.decryptIncoming(20, forged)).rejects.toMatchObject({
            code: 'E2EEInitiatorMismatch',
        });
        expect(await bob.hasSession('20:1')).toBe(false);
        await alice.encryptAndSendGroup(20, [peer('bob')], 'group, really alice');
        const real = server.inbox(20, USERS.bob).slice(-1)[0];
        expect((await bob.decryptIncoming(20, real)).text).toEqual('group, really alice');
    });

    test('a sender with no published keys is refused', async () => {
        const bob = await controller(server, 'bob', new TxwtfE2EEMemoryStore());
        await bob.ensureIdentity(4);
        const forged = await impersonation(10, false);
        forged.sender_id = 99;
        await expect(bob.decryptIncoming(10, forged)).rejects.toMatchObject({ status: 404 });
        expect(await bob.hasSession(10)).toBe(false);
    });
});

function e2eeB64(ctrl, bytes) {
    return ctrl.e2ee.b64(bytes);
}
