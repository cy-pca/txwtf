/**
 * Client-side E2EE attachment crypto tests (Phase E5) — exercises the
 * per-file XChaCha20-Poly1305 wrap/unwrap used for encrypted media in
 * transit. The server only ever stores/serves the opaque ciphertext; the
 * random file key + nonce produced here are delivered to recipients inside
 * the ratchet-encrypted message body, so the server stays zero-knowledge.
 * Complements the server-side round-trip proof in tests/test_e2ee_media.py
 * (see docs/roadmap/E2EE.md, Phase E5).
 */

const sodium = require('libsodium-wrappers-sumo');
const { TxwtfE2EE } = require('../../txwtf/static/js/e2ee');

jest.setTimeout(30000);

describe('TxwtfE2EE attachment encryption', () => {
    let e2ee;

    beforeAll(async () => {
        e2ee = await TxwtfE2EE.create(sodium);
    });

    test('encrypt → decrypt round-trips arbitrary bytes', () => {
        const plain = sodium.randombytes_buf(4096);
        const wrapped = e2ee.encryptAttachment(plain);

        expect(wrapped.algorithm).toEqual('xchacha20poly1305');
        expect(typeof wrapped.keyB64).toEqual('string');
        expect(typeof wrapped.nonceB64).toEqual('string');
        // Ciphertext must differ from plaintext (and carry the AEAD tag).
        expect(wrapped.ciphertext).toBeInstanceOf(Uint8Array);
        expect(wrapped.ciphertext.length).toBeGreaterThan(plain.length);
        expect(Buffer.from(wrapped.ciphertext)).not.toEqual(Buffer.from(plain));

        const out = e2ee.decryptAttachment(
            wrapped.ciphertext,
            wrapped.keyB64,
            wrapped.nonceB64
        );
        expect(Buffer.from(out)).toEqual(Buffer.from(plain));
    });

    test('handles empty and small payloads', () => {
        for (const n of [0, 1, 15, 16, 17]) {
            const plain = sodium.randombytes_buf(n);
            const wrapped = e2ee.encryptAttachment(plain);
            const out = e2ee.decryptAttachment(
                wrapped.ciphertext,
                wrapped.keyB64,
                wrapped.nonceB64
            );
            expect(Buffer.from(out)).toEqual(Buffer.from(plain));
        }
    });

    test('accepts an ArrayBuffer ciphertext (as returned over the wire)', () => {
        const plain = sodium.randombytes_buf(512);
        const wrapped = e2ee.encryptAttachment(plain);
        // Simulate fetch(...).arrayBuffer(): copy into a fresh ArrayBuffer.
        const ab = wrapped.ciphertext.buffer.slice(
            wrapped.ciphertext.byteOffset,
            wrapped.ciphertext.byteOffset + wrapped.ciphertext.byteLength
        );
        const out = e2ee.decryptAttachment(ab, wrapped.keyB64, wrapped.nonceB64);
        expect(Buffer.from(out)).toEqual(Buffer.from(plain));
    });

    test('tampered ciphertext is rejected', () => {
        const plain = sodium.randombytes_buf(256);
        const wrapped = e2ee.encryptAttachment(plain);
        const tampered = Uint8Array.from(wrapped.ciphertext);
        tampered[0] ^= 0xff; // flip a byte
        expect(() =>
            e2ee.decryptAttachment(tampered, wrapped.keyB64, wrapped.nonceB64)
        ).toThrow();
    });

    test('wrong file key is rejected', () => {
        const plain = sodium.randombytes_buf(256);
        const wrapped = e2ee.encryptAttachment(plain);
        const wrongKey = e2ee.b64(sodium.randombytes_buf(32));
        expect(() =>
            e2ee.decryptAttachment(wrapped.ciphertext, wrongKey, wrapped.nonceB64)
        ).toThrow();
    });

    test('wrong nonce is rejected', () => {
        const plain = sodium.randombytes_buf(256);
        const wrapped = e2ee.encryptAttachment(plain);
        const wrongNonce = e2ee.b64(
            sodium.randombytes_buf(
                sodium.crypto_aead_xchacha20poly1305_ietf_NPUBBYTES
            )
        );
        expect(() =>
            e2ee.decryptAttachment(wrapped.ciphertext, wrapped.keyB64, wrongNonce)
        ).toThrow();
    });

    test('each call uses a fresh key + nonce', () => {
        const plain = sodium.randombytes_buf(64);
        const a = e2ee.encryptAttachment(plain);
        const b = e2ee.encryptAttachment(plain);
        expect(a.keyB64).not.toEqual(b.keyB64);
        expect(a.nonceB64).not.toEqual(b.nonceB64);
        // Identical plaintext under distinct key+nonce yields distinct output.
        expect(Buffer.from(a.ciphertext)).not.toEqual(Buffer.from(b.ciphertext));
    });
});

describe('TxwtfE2EE CEK sealing (encrypted media store envelope)', () => {
    let e2ee;

    beforeAll(async () => {
        e2ee = await TxwtfE2EE.create(sodium);
    });

    test('seal → unseal round-trips the CEK for the grantee', () => {
        const owner = e2ee.generateIdentity();
        const viewer = e2ee.generateIdentity();

        // Owner encrypts media; CEK is the returned file key.
        const plain = sodium.randombytes_buf(2048);
        const wrapped = e2ee.encryptAttachment(plain);

        // Seal the CEK to the viewer's published X25519 identity key.
        const sealed = e2ee.sealCek(
            wrapped.keyB64,
            e2ee.b64(viewer.dh.pub)
        );
        expect(typeof sealed).toEqual('string');
        expect(sealed).not.toEqual(wrapped.keyB64);

        // Viewer opens the sealed CEK with their identity DH keypair.
        const recoveredKeyB64 = e2ee.unsealCek(sealed, viewer.dh);
        expect(recoveredKeyB64).toEqual(wrapped.keyB64);

        // And can therefore decrypt the ciphertext.
        const out = e2ee.decryptAttachment(
            wrapped.ciphertext,
            recoveredKeyB64,
            wrapped.nonceB64
        );
        expect(Buffer.from(out)).toEqual(Buffer.from(plain));
    });

    test('a non-grantee cannot open a sealed CEK', () => {
        const grantee = e2ee.generateIdentity();
        const intruder = e2ee.generateIdentity();
        const wrapped = e2ee.encryptAttachment(sodium.randombytes_buf(64));
        const sealed = e2ee.sealCek(wrapped.keyB64, e2ee.b64(grantee.dh.pub));
        expect(() => e2ee.unsealCek(sealed, intruder.dh)).toThrow();
    });

    test('a tampered sealed CEK is rejected', () => {
        const grantee = e2ee.generateIdentity();
        const wrapped = e2ee.encryptAttachment(sodium.randombytes_buf(64));
        const sealed = e2ee.sealCek(wrapped.keyB64, e2ee.b64(grantee.dh.pub));
        const raw = Uint8Array.from(e2ee.unb64(sealed));
        raw[0] ^= 0xff;
        expect(() => e2ee.unsealCek(e2ee.b64(raw), grantee.dh)).toThrow();
    });

    test('each seal of the same CEK is distinct (ephemeral sender key)', () => {
        const grantee = e2ee.generateIdentity();
        const wrapped = e2ee.encryptAttachment(sodium.randombytes_buf(64));
        const a = e2ee.sealCek(wrapped.keyB64, e2ee.b64(grantee.dh.pub));
        const b = e2ee.sealCek(wrapped.keyB64, e2ee.b64(grantee.dh.pub));
        expect(a).not.toEqual(b);
        // But both open to the same CEK.
        expect(e2ee.unsealCek(a, grantee.dh)).toEqual(
            e2ee.unsealCek(b, grantee.dh)
        );
    });
});

