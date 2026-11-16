/**
 * Client-side E2EE crypto tests (Phase E3) — exercises the real Double
 * Ratchet, X3DH, and passphrase backup against libsodium (sumo build for
 * Argon2id). These prove that two independent client sessions agree on keys
 * and can exchange forward-secret messages, including out-of-order delivery,
 * without any server-side secret. The JS-side complement to the server tests
 * in tests/test_e2ee_keys.py / tests/test_e2ee_dm.py (see docs/roadmap/E2EE.md).
 */

const sodium = require('libsodium-wrappers-sumo');
const { TxwtfE2EE, TxwtfE2EEMemoryStore } = require('../../txwtf/static/js/e2ee');

// Argon2id backup derivation is deliberately slow; give those tests headroom.
jest.setTimeout(30000);

/**
 * Stand up a full Alice→Bob session: Bob publishes keys, Alice fetches a
 * bundle and runs X3DH + ratchet-init, Bob responds. Returns both ratchet
 * states plus the crypto helper and Bob's key material.
 */
async function establishSession(e2ee) {
    const bobId = e2ee.generateIdentity();
    const bobSpk = e2ee.generateSignedPreKey(bobId.sign.priv, 1);
    const bobOpks = e2ee.generateOneTimePreKeys(1, 3);

    // Server would return this bundle from GET /e2ee/keys/{bob}.
    const bundle = {
        identity_key_ed25519: e2ee.b64(bobId.sign.pub),
        identity_key_x25519: e2ee.b64(bobId.dh.pub),
        signed_prekey: {
            key_id: bobSpk.keyId,
            public_key: e2ee.b64(bobSpk.pub),
            signature: e2ee.b64(bobSpk.signature),
        },
        one_time_prekey: { key_id: bobOpks[0].keyId, public_key: e2ee.b64(bobOpks[0].pub) },
    };

    const aliceId = e2ee.generateIdentity();
    const init = e2ee.x3dhInitiate(aliceId, bundle);
    const aliceState = e2ee.ratchetInitAlice(init.sharedKey, init.theirRatchetPub);

    // Bob consumes OPK #1 (the one the server handed Alice).
    const resp = e2ee.x3dhRespond(bobId, bobSpk, bobOpks[0].priv, init.initHeader);
    const bobState = e2ee.ratchetInitBob(resp.sharedKey, bobSpk);

    // The two X3DH-derived shared secrets must match.
    expect(e2ee.b64(init.sharedKey)).toEqual(e2ee.b64(resp.sharedKey));

    return { e2ee, aliceState, bobState, aliceId, bobId, bobSpk };
}

describe('TxwtfE2EE X3DH + Double Ratchet', () => {
    let e2ee;

    beforeAll(async () => {
        e2ee = await TxwtfE2EE.create(sodium);
    });

    test('X3DH bundle signature is verified (tampered SPK rejected)', () => {
        const bobId = e2ee.generateIdentity();
        const bobSpk = e2ee.generateSignedPreKey(bobId.sign.priv, 1);
        const otherSpk = e2ee.generateSignedPreKey(bobId.sign.priv, 2);
        const bundle = {
            identity_key_ed25519: e2ee.b64(bobId.sign.pub),
            identity_key_x25519: e2ee.b64(bobId.dh.pub),
            signed_prekey: {
                key_id: 1,
                // public key does not match the signature → must be rejected
                public_key: e2ee.b64(otherSpk.pub),
                signature: e2ee.b64(bobSpk.signature),
            },
        };
        const alice = e2ee.generateIdentity();
        expect(() => e2ee.x3dhInitiate(alice, bundle)).toThrow(/signature/i);
    });

    test('one round-trip message decrypts', async () => {
        const s = await establishSession(e2ee);
        const sealed = s.e2ee.sealMessage(s.aliceState, 'hello bob 🔐');
        const got = s.e2ee.openMessage(
            s.bobState, sealed.ciphertext, sealed.wrapped_key, sealed.header
        );
        expect(got).toEqual('hello bob 🔐');
    });

    test('multi-message back-and-forth conversation', async () => {
        const s = await establishSession(e2ee);

        const a1 = s.e2ee.sealMessage(s.aliceState, 'msg A1');
        expect(s.e2ee.openMessage(s.bobState, a1.ciphertext, a1.wrapped_key, a1.header))
            .toEqual('msg A1');

        const b1 = s.e2ee.sealMessage(s.bobState, 'reply B1');
        expect(s.e2ee.openMessage(s.aliceState, b1.ciphertext, b1.wrapped_key, b1.header))
            .toEqual('reply B1');

        const a2 = s.e2ee.sealMessage(s.aliceState, 'msg A2');
        const a3 = s.e2ee.sealMessage(s.aliceState, 'msg A3');
        expect(s.e2ee.openMessage(s.bobState, a2.ciphertext, a2.wrapped_key, a2.header))
            .toEqual('msg A2');
        expect(s.e2ee.openMessage(s.bobState, a3.ciphertext, a3.wrapped_key, a3.header))
            .toEqual('msg A3');

        const b2 = s.e2ee.sealMessage(s.bobState, 'reply B2');
        expect(s.e2ee.openMessage(s.aliceState, b2.ciphertext, b2.wrapped_key, b2.header))
            .toEqual('reply B2');
    });

    test('out-of-order delivery via skipped message keys', async () => {
        const s = await establishSession(e2ee);
        const a1 = s.e2ee.sealMessage(s.aliceState, 'first');
        const a2 = s.e2ee.sealMessage(s.aliceState, 'second');
        const a3 = s.e2ee.sealMessage(s.aliceState, 'third');

        // Bob receives 3 before 1 and 2.
        expect(s.e2ee.openMessage(s.bobState, a3.ciphertext, a3.wrapped_key, a3.header))
            .toEqual('third');
        expect(s.e2ee.openMessage(s.bobState, a1.ciphertext, a1.wrapped_key, a1.header))
            .toEqual('first');
        expect(s.e2ee.openMessage(s.bobState, a2.ciphertext, a2.wrapped_key, a2.header))
            .toEqual('second');
    });

    test('tampered ciphertext fails to decrypt', async () => {
        const s = await establishSession(e2ee);
        const sealed = s.e2ee.sealMessage(s.aliceState, 'secret');
        const corrupt = sealed.ciphertext.slice(0, -4) + 'AAAA';
        expect(() =>
            s.e2ee.openMessage(s.bobState, corrupt, sealed.wrapped_key, sealed.header)
        ).toThrow();
    });

    test('publish payload contains only public material', () => {
        const id = e2ee.generateIdentity();
        const spk = e2ee.generateSignedPreKey(id.sign.priv, 1);
        const opks = e2ee.generateOneTimePreKeys(1, 2);
        const payload = e2ee.buildPublishPayload(id, spk, opks);
        expect(payload.identity_key_ed25519).toEqual(e2ee.b64(id.sign.pub));
        expect(payload.signed_prekey.key_id).toEqual(1);
        expect(payload.one_time_prekeys).toHaveLength(2);
        const serialized = JSON.stringify(payload);
        expect(serialized).not.toContain(e2ee.b64(id.sign.priv));
        expect(serialized).not.toContain(e2ee.b64(id.dh.priv));
    });
});

describe('TxwtfE2EE passphrase backup', () => {
    let e2ee;

    beforeAll(async () => {
        e2ee = await TxwtfE2EE.create(sodium);
    });

    test('wrap → unwrap round-trips a secret bundle', () => {
        const id = e2ee.generateIdentity();
        const spk = e2ee.generateSignedPreKey(id.sign.priv, 1);
        const secret = e2ee.exportSecretBundle(id, spk);

        const blob = e2ee.wrapPrivateBundle('correct horse battery staple', secret);
        expect(blob.kdf).toEqual('argon2id');
        expect(blob.ciphertext).toBeTruthy();

        const restored = e2ee.unwrapPrivateBundle('correct horse battery staple', blob);
        expect(restored).toEqual(secret);

        // Rebuild usable key objects and confirm the DH public matches.
        const { identity } = e2ee.importSecretBundle(restored);
        expect(e2ee.b64(identity.dh.pub)).toEqual(e2ee.b64(id.dh.pub));
    });

    test('wrong passphrase throws', () => {
        const id = e2ee.generateIdentity();
        const blob = e2ee.wrapPrivateBundle('right', e2ee.exportSecretBundle(id, null));
        expect(() => e2ee.unwrapPrivateBundle('wrong', blob)).toThrow();
    });

    test('restored identity can continue an established session', async () => {
        // Bob backs up, "loses" his in-memory keys, restores, and still
        // decrypts a message Alice sends after establishing via the backup.
        const bobId = e2ee.generateIdentity();
        const bobSpk = e2ee.generateSignedPreKey(bobId.sign.priv, 1);
        const blob = e2ee.wrapPrivateBundle('pw', e2ee.exportSecretBundle(bobId, bobSpk));

        // New device restores.
        const { identity: bobId2, spk: bobSpk2 } = e2ee.importSecretBundle(
            e2ee.unwrapPrivateBundle('pw', blob)
        );

        const bundle = {
            identity_key_ed25519: e2ee.b64(bobId2.sign.pub),
            identity_key_x25519: e2ee.b64(bobId2.dh.pub),
            signed_prekey: {
                key_id: bobSpk2.keyId,
                public_key: e2ee.b64(bobSpk2.pub),
                signature: e2ee.b64(bobSpk2.signature),
            },
        };
        const alice = e2ee.generateIdentity();
        const init = e2ee.x3dhInitiate(alice, bundle);
        const aliceState = e2ee.ratchetInitAlice(init.sharedKey, init.theirRatchetPub);
        const resp = e2ee.x3dhRespond(bobId2, bobSpk2, null, init.initHeader);
        const bobState = e2ee.ratchetInitBob(resp.sharedKey, bobSpk2);

        const sealed = e2ee.sealMessage(aliceState, 'after restore');
        expect(e2ee.openMessage(bobState, sealed.ciphertext, sealed.wrapped_key, sealed.header))
            .toEqual('after restore');
    });
});

describe('TxwtfE2EEMemoryStore', () => {
    test('get/set/delete/keys', async () => {
        const store = new TxwtfE2EEMemoryStore();
        expect(await store.get('a')).toBeNull();
        await store.set('a', { x: 1 });
        await store.set('b', 2);
        expect(await store.get('a')).toEqual({ x: 1 });
        expect((await store.keys()).sort()).toEqual(['a', 'b']);
        await store.delete('a');
        expect(await store.get('a')).toBeNull();
    });
});
