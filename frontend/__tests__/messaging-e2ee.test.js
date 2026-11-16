/**
 * High-level opt-in E2EE messaging controller tests
 * (txwtf/static/js/messaging-e2ee.js).
 *
 * Exercises the full browser-side flow the DM UI relies on, against an
 * in-memory fake of the E2EE server endpoints: identity publish, lazy X3DH
 * session setup (initiator/responder), sealed send, and open on the peer —
 * including multi-message back-and-forth (ratchet advance) and tamper
 * rejection. Complements the low-level crypto proof in e2ee-media.test.js /
 * tests/test_e2ee_dm.py (see docs/roadmap/E2EE.md).
 */

const sodium = require('libsodium-wrappers-sumo');
const { TxwtfE2EE, TxwtfE2EEMemoryStore } = require('../../txwtf/static/js/e2ee');
const { TxwtfMessagingE2EE } = require('../../txwtf/static/js/messaging-e2ee');

jest.setTimeout(30000);

/** Minimal in-memory stand-in for the E2EE server endpoints. */
class FakeServer {
    constructor() {
        this.keys = {}; // username -> { userId, ...publish, opks:[{...,consumed}] }
        this.convs = {}; // id -> { encrypted, messages:[] }
        this._msgId = 0;
    }

    publish(username, userId, payload) {
        this.keys[username] = {
            userId,
            registration_id: payload.registration_id,
            identity_key_ed25519: payload.identity_key_ed25519,
            identity_key_x25519: payload.identity_key_x25519,
            signed_prekey: payload.signed_prekey,
            opks: (payload.one_time_prekeys || []).map((k) => ({
                ...k,
                consumed: false,
            })),
        };
    }

    getBundle(username) {
        const k = this.keys[username];
        if (!k) throw new Error('no keys for ' + username);
        let opk = null;
        const avail = k.opks.find((o) => !o.consumed);
        if (avail) {
            avail.consumed = true;
            opk = { key_id: avail.key_id, public_key: avail.public_key };
        }
        return {
            user_id: k.userId,
            username,
            registration_id: k.registration_id,
            identity_key_ed25519: k.identity_key_ed25519,
            identity_key_x25519: k.identity_key_x25519,
            signed_prekey: k.signed_prekey,
            one_time_prekey: opk,
        };
    }

    send(convId, senderId, opts) {
        const conv =
            this.convs[convId] ||
            (this.convs[convId] = { encrypted: true, messages: [] });
        const id = ++this._msgId;
        conv.messages.push({
            id,
            conversation_id: convId,
            sender_id: senderId,
            ciphertext: opts.ciphertext,
            algorithm: opts.algorithm,
            envelope: opts.envelope || null,
            recipient_keys: opts.recipient_keys,
            is_paid_content: opts.price_scrip != null,
        });
        return {
            id,
            conversation_id: convId,
            sender_id: senderId,
            created_at: new Date().toISOString(),
        };
    }

    list(convId, viewerId) {
        const conv = this.convs[convId];
        if (!conv) return [];
        // newest-first, mirroring the real endpoint
        return conv.messages
            .slice()
            .reverse()
            .map((m) => {
                const isSender = m.sender_id === viewerId;
                const kr = m.recipient_keys.find((r) => r.recipient === viewerId);
                const locked = m.is_paid_content && !isSender;
                const out = {
                    id: m.id,
                    conversation_id: convId,
                    sender_id: m.sender_id,
                    algorithm: m.algorithm,
                    envelope: m.envelope,
                    is_sender: isSender,
                    locked,
                    ciphertext: null,
                    wrapped_key: null,
                    header: null,
                };
                if (isSender) {
                    out.ciphertext = m.ciphertext;
                } else if (kr && !locked) {
                    out.ciphertext = m.ciphertext;
                    out.wrapped_key = kr.wrapped_key;
                    out.header = kr.header;
                }
                return out;
            });
    }
}

function makeApi(server, username, userId) {
    return {
        async publishE2EEKeys(payload) {
            server.publish(username, userId, payload);
            return { published: true };
        },
        async getPreKeyBundle(name) {
            return server.getBundle(name);
        },
        async encryptConversation(id) {
            const conv =
                server.convs[id] ||
                (server.convs[id] = { encrypted: true, messages: [] });
            conv.encrypted = true;
            return { is_encrypted: true };
        },
        async sendEncryptedMessage(id, opts) {
            return server.send(id, userId, opts);
        },
        async listEncryptedMessages(id) {
            return server.list(id, userId);
        },
    };
}

describe('TxwtfMessagingE2EE opt-in messaging controller', () => {
    const lib = { TxwtfE2EE, TxwtfE2EEMemoryStore };
    let server;
    let alice;
    let bob;
    const CONV = 10;
    const ALICE_ID = 1;
    const BOB_ID = 2;

    /** Decrypt every not-yet-seen inbound message in chronological order. */
    async function drain(receiver, api, seen) {
        const msgs = await api.listEncryptedMessages(CONV);
        const chrono = msgs.slice().sort((a, b) => a.id - b.id);
        const texts = [];
        for (const m of chrono) {
            if (m.is_sender) continue; // own sends are rendered from local echo
            if (seen.has(m.id)) continue;
            seen.add(m.id);
            const payload = await receiver.decryptIncoming(CONV, m);
            if (payload) texts.push(payload.text);
        }
        return texts;
    }

    beforeAll(async () => {
        await sodium.ready;
    });

    beforeEach(async () => {
        server = new FakeServer();
        alice = await TxwtfMessagingE2EE.create({
            sodium,
            api: makeApi(server, 'alice', ALICE_ID),
            store: new TxwtfE2EEMemoryStore(),
            lib,
        });
        bob = await TxwtfMessagingE2EE.create({
            sodium,
            api: makeApi(server, 'bob', BOB_ID),
            store: new TxwtfE2EEMemoryStore(),
            lib,
        });
        await alice.ensureIdentity(8);
        await bob.ensureIdentity(8);
    });

    test('ensureIdentity is idempotent and publishes once', async () => {
        const publishSpy = jest.spyOn(alice.api, 'publishE2EEKeys');
        await alice.ensureIdentity();
        await alice.ensureIdentity();
        expect(publishSpy).not.toHaveBeenCalled(); // already published in beforeEach
        expect(await alice.hasIdentity()).toBe(true);
    });

    test('initiator → responder single message round-trips', async () => {
        await alice.enableConversation(CONV);
        await alice.encryptAndSend(
            CONV,
            { username: 'bob', userId: BOB_ID },
            'hello bob'
        );

        const seen = new Set();
        const got = await drain(bob, bob.api, seen);
        expect(got).toEqual(['hello bob']);
        expect(await bob.hasSession(CONV)).toBe(true);
    });

    test('bi-directional multi-message conversation stays in sync', async () => {
        await alice.enableConversation(CONV);
        const aliceSeen = new Set();
        const bobSeen = new Set();

        await alice.encryptAndSend(CONV, { username: 'bob', userId: BOB_ID }, 'a1');
        await alice.encryptAndSend(CONV, { username: 'bob', userId: BOB_ID }, 'a2');
        expect(await drain(bob, bob.api, bobSeen)).toEqual(['a1', 'a2']);

        await bob.encryptAndSend(CONV, { username: 'alice', userId: ALICE_ID }, 'b1');
        expect(await drain(alice, alice.api, aliceSeen)).toEqual(['b1']);

        await alice.encryptAndSend(CONV, { username: 'bob', userId: BOB_ID }, 'a3');
        await bob.encryptAndSend(CONV, { username: 'alice', userId: ALICE_ID }, 'b2');
        expect(await drain(bob, bob.api, bobSeen)).toEqual(['a3']);
        expect(await drain(alice, alice.api, aliceSeen)).toEqual(['b2']);
    });

    test('structured payload with attachment metadata survives the trip', async () => {
        await alice.enableConversation(CONV);
        await alice.encryptAndSend(
            CONV,
            { username: 'bob', userId: BOB_ID },
            {
                text: 'see file',
                attachments: [{ id: 7, url: '/x', keyB64: 'k', nonceB64: 'n' }],
            }
        );
        const msgs = (await bob.api.listEncryptedMessages(CONV)).sort(
            (a, b) => a.id - b.id
        );
        const payload = await bob.decryptIncoming(CONV, msgs[0]);
        expect(payload.text).toEqual('see file');
        expect(payload.attachments[0].id).toEqual(7);
    });

    test('the server never sees plaintext', async () => {
        await alice.enableConversation(CONV);
        await alice.encryptAndSend(
            CONV,
            { username: 'bob', userId: BOB_ID },
            'top secret'
        );
        const stored = server.convs[CONV].messages[0];
        expect(stored.ciphertext).not.toContain('top secret');
        expect(JSON.stringify(stored)).not.toContain('top secret');
    });

    test('tampered ciphertext is rejected', async () => {
        await alice.enableConversation(CONV);
        await alice.encryptAndSend(
            CONV,
            { username: 'bob', userId: BOB_ID },
            'authentic'
        );
        const msgs = (await bob.api.listEncryptedMessages(CONV)).sort(
            (a, b) => a.id - b.id
        );
        const tampered = { ...msgs[0] };
        // Flip a byte in the base64 body.
        const c = tampered.ciphertext;
        tampered.ciphertext =
            c.slice(0, 10) + (c[10] === 'A' ? 'B' : 'A') + c.slice(11);
        await expect(bob.decryptIncoming(CONV, tampered)).rejects.toBeTruthy();
    });

    test('sender renders own message from local plaintext cache', async () => {
        await alice.enableConversation(CONV);
        await alice.encryptAndSend(CONV, { username: 'bob', userId: BOB_ID }, 'hi');
        const msgs = await alice.api.listEncryptedMessages(CONV);
        const self = msgs.find((m) => m.is_sender);
        // The sender cannot ratchet-decrypt their own body, but the controller
        // caches the plaintext at send time so the UI can still render it.
        const payload = await alice.decryptIncoming(CONV, self);
        expect(payload).not.toBeNull();
        expect(payload.text).toEqual('hi');
    });
});

describe('TxwtfMessagingE2EE group messaging (sender fan-out)', () => {
    const lib = { TxwtfE2EE, TxwtfE2EEMemoryStore };
    let server;
    let alice;
    let bob;
    let carol;
    let dave;
    const GCONV = 20;
    const ALICE_ID = 1;
    const BOB_ID = 2;
    const CAROL_ID = 3;
    const DAVE_ID = 4;

    /** Decrypt every not-yet-seen inbound message in chronological order. */
    async function drain(receiver, seen) {
        const msgs = await receiver.api.listEncryptedMessages(GCONV);
        const chrono = msgs.slice().sort((a, b) => a.id - b.id);
        const texts = [];
        for (const m of chrono) {
            if (m.is_sender) continue;
            if (seen.has(m.id)) continue;
            seen.add(m.id);
            const payload = await receiver.decryptIncoming(GCONV, m);
            if (payload) texts.push(payload.text);
        }
        return texts;
    }

    beforeAll(async () => {
        await sodium.ready;
    });

    beforeEach(async () => {
        server = new FakeServer();
        const mk = async (name, id) => {
            const c = await TxwtfMessagingE2EE.create({
                sodium,
                api: makeApi(server, name, id),
                store: new TxwtfE2EEMemoryStore(),
                lib,
            });
            await c.ensureIdentity(8);
            return c;
        };
        alice = await mk('alice', ALICE_ID);
        bob = await mk('bob', BOB_ID);
        carol = await mk('carol', CAROL_ID);
        dave = await mk('dave', DAVE_ID);
    });

    test('one send fans out to every member and decrypts', async () => {
        const members = [
            { username: 'bob', userId: BOB_ID },
            { username: 'carol', userId: CAROL_ID },
        ];
        await alice.encryptAndSendGroup(GCONV, members, 'hello group');

        const bobSeen = new Set();
        const carolSeen = new Set();
        expect(await drain(bob, bobSeen)).toEqual(['hello group']);
        expect(await drain(carol, carolSeen)).toEqual(['hello group']);
    });

    test('single body ciphertext, one wrapped key per member', async () => {
        const members = [
            { username: 'bob', userId: BOB_ID },
            { username: 'carol', userId: CAROL_ID },
        ];
        await alice.encryptAndSendGroup(GCONV, members, 'once encrypted');
        const stored = server.convs[GCONV].messages[0];
        expect(stored.recipient_keys).toHaveLength(2);
        const recips = stored.recipient_keys.map((r) => r.recipient).sort();
        expect(recips).toEqual([BOB_ID, CAROL_ID]);
        // Body encrypted exactly once; wrapped keys differ per recipient.
        expect(stored.recipient_keys[0].wrapped_key).not.toEqual(
            stored.recipient_keys[1].wrapped_key
        );
    });

    test('the server never sees group plaintext', async () => {
        await alice.encryptAndSendGroup(
            GCONV,
            [
                { username: 'bob', userId: BOB_ID },
                { username: 'carol', userId: CAROL_ID },
            ],
            'classified'
        );
        const stored = server.convs[GCONV].messages[0];
        expect(JSON.stringify(stored)).not.toContain('classified');
    });

    test('a non-member is never wrapped-to and cannot read', async () => {
        // Dave is excluded from the recipient set.
        await alice.encryptAndSendGroup(
            GCONV,
            [
                { username: 'bob', userId: BOB_ID },
                { username: 'carol', userId: CAROL_ID },
            ],
            'members only'
        );
        const stored = server.convs[GCONV].messages[0];
        expect(stored.recipient_keys.some((r) => r.recipient === DAVE_ID)).toBe(
            false
        );
        // Even the delivered view carries no key for Dave.
        const daveView = (await dave.api.listEncryptedMessages(GCONV)).sort(
            (a, b) => a.id - b.id
        );
        expect(daveView[0].wrapped_key).toBeNull();
        expect(await dave.decryptIncoming(GCONV, daveView[0])).toBeNull();
    });

    test('multi-message group conversation with multiple senders stays in sync', async () => {
        const others = (excludeId) =>
            [
                { username: 'alice', userId: ALICE_ID },
                { username: 'bob', userId: BOB_ID },
                { username: 'carol', userId: CAROL_ID },
            ].filter((m) => m.userId !== excludeId);

        const bobSeen = new Set();
        const carolSeen = new Set();
        const aliceSeen = new Set();

        await alice.encryptAndSendGroup(GCONV, others(ALICE_ID), 'a1');
        await alice.encryptAndSendGroup(GCONV, others(ALICE_ID), 'a2');
        expect(await drain(bob, bobSeen)).toEqual(['a1', 'a2']);
        expect(await drain(carol, carolSeen)).toEqual(['a1', 'a2']);

        await bob.encryptAndSendGroup(GCONV, others(BOB_ID), 'b1');
        expect(await drain(alice, aliceSeen)).toEqual(['b1']);
        expect(await drain(carol, carolSeen)).toEqual(['b1']);

        await carol.encryptAndSendGroup(GCONV, others(CAROL_ID), 'c1');
        expect(await drain(alice, aliceSeen)).toEqual(['c1']);
        expect(await drain(bob, bobSeen)).toEqual(['c1']);
    });

    test('group message carries structured payload (attachments)', async () => {
        await alice.encryptAndSendGroup(
            GCONV,
            [{ username: 'bob', userId: BOB_ID }],
            {
                text: 'shared media',
                attachments: [{ objectId: 42, kind: 'encrypted-media' }],
            }
        );
        const msgs = (await bob.api.listEncryptedMessages(GCONV)).sort(
            (a, b) => a.id - b.id
        );
        const payload = await bob.decryptIncoming(GCONV, msgs[0]);
        expect(payload.text).toEqual('shared media');
        expect(payload.attachments[0].objectId).toEqual(42);
    });

    test('sender renders own group message from local cache', async () => {
        await alice.encryptAndSendGroup(
            GCONV,
            [{ username: 'bob', userId: BOB_ID }],
            'my own line'
        );
        const self = (await alice.api.listEncryptedMessages(GCONV)).find(
            (m) => m.is_sender
        );
        const payload = await alice.decryptIncoming(GCONV, self);
        expect(payload).not.toBeNull();
        expect(payload.text).toEqual('my own line');
    });
});
