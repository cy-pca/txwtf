/**
 * The Double Ratchet's decrypt is transactional (txwtf/static/js/e2ee.js):
 * a forged or corrupted message throws and leaves the ratchet state exactly
 * as it was, and a skipped message key is spent only when it opened its
 * message. Before this, a forged header ran the DH ratchet step (or deleted a
 * skipped key) before the AEAD check, which broke the session for good.
 * See docs/roadmap/MULTI_DEVICE_E2EE.md, phase W0.
 */

const sodium = require('libsodium-wrappers-sumo');
const { TxwtfE2EE } = require('../../txwtf/static/js/e2ee');

jest.setTimeout(30000);

/** Alice → Bob session straight from X3DH (no OPK). */
function establish(e2ee) {
    const bobId = e2ee.generateIdentity();
    const bobSpk = e2ee.generateSignedPreKey(bobId.sign.priv, 1);
    const bundle = {
        identity_key_ed25519: e2ee.b64(bobId.sign.pub),
        identity_key_x25519: e2ee.b64(bobId.dh.pub),
        signed_prekey: {
            key_id: bobSpk.keyId,
            public_key: e2ee.b64(bobSpk.pub),
            signature: e2ee.b64(bobSpk.signature),
        },
        one_time_prekey: null,
    };
    const aliceId = e2ee.generateIdentity();
    const init = e2ee.x3dhInitiate(aliceId, bundle);
    const alice = e2ee.ratchetInitAlice(init.sharedKey, init.theirRatchetPub);
    const resp = e2ee.x3dhRespond(bobId, bobSpk, null, init.initHeader);
    const bob = e2ee.ratchetInitBob(resp.sharedKey, bobSpk);
    return { alice, bob };
}

/** A comparable snapshot of a ratchet state. */
function snapshot(e2ee, st) {
    const b = (x) => (x ? e2ee.b64(x) : null);
    const skipped = {};
    for (const k of Object.keys(st.skipped)) skipped[k] = b(st.skipped[k]);
    return JSON.stringify({
        DHs: [b(st.DHs.pub), b(st.DHs.priv)],
        DHr: b(st.DHr),
        RK: b(st.RK),
        CKs: b(st.CKs),
        CKr: b(st.CKr),
        Ns: st.Ns,
        Nr: st.Nr,
        PN: st.PN,
        skipped,
    });
}

/** Re-encode a sealed message's ratchet header with some fields replaced. */
function withHeader(e2ee, sealed, changes) {
    const h = JSON.parse(e2ee._fromUtf8(e2ee.unb64(sealed.header)));
    return {
        ...sealed,
        header: e2ee.b64(e2ee._utf8(JSON.stringify({ ...h, ...changes }))),
    };
}

function open(e2ee, st, m) {
    return e2ee.openMessage(st, m.ciphertext, m.wrapped_key, m.header);
}

describe('ratchetDecrypt is transactional', () => {
    let e2ee;

    beforeAll(async () => {
        e2ee = await TxwtfE2EE.create(sodium);
    });

    test('a header with a forged ratchet key leaves the session usable', () => {
        const s = establish(e2ee);
        expect(open(e2ee, s.bob, e2ee.sealMessage(s.alice, 'a1'))).toEqual('a1');

        const genuine = e2ee.sealMessage(s.alice, 'a2');
        const forgedDh = e2ee.b64(sodium.crypto_box_keypair().publicKey);
        const forged = withHeader(e2ee, genuine, { dh: forgedDh, pn: 0, n: 0 });

        const before = snapshot(e2ee, s.bob);
        expect(() => open(e2ee, s.bob, forged)).toThrow();
        expect(snapshot(e2ee, s.bob)).toEqual(before);

        expect(open(e2ee, s.bob, genuine)).toEqual('a2');
        // And the conversation goes on in both directions.
        expect(open(e2ee, s.alice, e2ee.sealMessage(s.bob, 'b1'))).toEqual('b1');
        expect(open(e2ee, s.bob, e2ee.sealMessage(s.alice, 'a3'))).toEqual('a3');
    });

    test('a header claiming a far-ahead counter skips no keys', () => {
        const s = establish(e2ee);
        expect(open(e2ee, s.bob, e2ee.sealMessage(s.alice, 'a1'))).toEqual('a1');

        const genuine = e2ee.sealMessage(s.alice, 'a2');
        const forged = withHeader(e2ee, genuine, { n: 40 });
        const before = snapshot(e2ee, s.bob);
        expect(() => open(e2ee, s.bob, forged)).toThrow();
        expect(snapshot(e2ee, s.bob)).toEqual(before);
        expect(Object.keys(s.bob.skipped)).toHaveLength(0);

        expect(open(e2ee, s.bob, genuine)).toEqual('a2');
    });

    test('a skipped key is spent only when it opens its message', () => {
        const s = establish(e2ee);
        const a1 = e2ee.sealMessage(s.alice, 'first');
        const a2 = e2ee.sealMessage(s.alice, 'second');
        expect(open(e2ee, s.bob, a2)).toEqual('second'); // skips a1's key
        expect(Object.keys(s.bob.skipped)).toHaveLength(1);

        // Same header as a1 (so the skipped key is tried), corrupted key wrap.
        const raw = e2ee.unb64(a1.wrapped_key);
        raw[raw.length - 1] ^= 0x01;
        const forged = { ...a1, wrapped_key: e2ee.b64(raw) };
        const before = snapshot(e2ee, s.bob);
        expect(() => open(e2ee, s.bob, forged)).toThrow();
        expect(snapshot(e2ee, s.bob)).toEqual(before);

        expect(open(e2ee, s.bob, a1)).toEqual('first');
        expect(Object.keys(s.bob.skipped)).toHaveLength(0);
        // Once spent, it is gone: a replay no longer opens.
        expect(() => open(e2ee, s.bob, a1)).toThrow();
    });

    test('a corrupted wrap on the current chain does not advance it', () => {
        const s = establish(e2ee);
        const a1 = e2ee.sealMessage(s.alice, 'one');
        const raw = e2ee.unb64(a1.wrapped_key);
        raw[30] ^= 0x01;
        const before = snapshot(e2ee, s.bob);
        expect(() => open(e2ee, s.bob, { ...a1, wrapped_key: e2ee.b64(raw) })).toThrow();
        expect(snapshot(e2ee, s.bob)).toEqual(before);
        expect(open(e2ee, s.bob, a1)).toEqual('one');
    });
});
