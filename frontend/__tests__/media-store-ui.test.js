/**
 * Encrypted media store — SPA controller orchestration tests.
 *
 * Exercises txwtf/static/js/media-store.js (TxwtfMediaStore) end-to-end with
 * REAL libsodium crypto (TxwtfE2EE) and a fake in-memory server, proving:
 *   - client-side size-limit enforcement,
 *   - encrypt → self-wrap → upload → per-viewer grant on upload,
 *   - grant → unseal → download → decrypt is byte-exact for a viewer,
 *   - the server only ever sees opaque ciphertext + sealed CEKs (never the
 *     plaintext or the CEK), and a non-grantee cannot decrypt,
 *   - federated (@user@domain) viewers are granted via the remote bundle,
 *   - an unresolvable viewer is reported without aborting the upload.
 *
 * Complements the server-side proofs in tests/test_media_store.py and
 * tests/test_media_federation.py, and the low-level crypto in
 * frontend/__tests__/e2ee-media.test.js.
 */

const sodium = require('libsodium-wrappers-sumo');
const { TxwtfE2EE } = require('../../txwtf/static/js/e2ee');
const {
    TxwtfMediaStore,
    parseViewer,
    MAX_ENCRYPTED_BYTES,
} = require('../../txwtf/static/js/media-store');

jest.setTimeout(30000);

/** Minimal in-memory stand-in for the media-store + e2ee-keys API surface. */
class FakeServer {
    constructor(e2ee) {
        this.e2ee = e2ee;
        this.users = {}; // username -> { user_id, identity_key_x25519, domain }
        this.objects = {}; // id -> { id, ciphertext, meta, grants }
        this._nextId = 1;
        this.caller = null; // grantee string of the authenticated user
        // Spies
        this.uploadCalls = 0;
        this.grantCalls = 0;
    }

    register(username, dh, domain = null) {
        this.users[username] = {
            user_id: Object.keys(this.users).length + 1,
            username,
            identity_key_x25519: this.e2ee.b64(dh.pub),
            domain,
        };
        return this.users[username];
    }

    async getPreKeyBundle(username) {
        const u = this.users[username];
        if (!u) {
            const err = new Error('E2EEKeysNotFound');
            err.status = 404;
            throw err;
        }
        return {
            user_id: u.user_id,
            username: u.username,
            identity_key_x25519: u.identity_key_x25519,
        };
    }

    async getRemotePreKeyBundle(address) {
        const [username] = address.split('@');
        return this.getPreKeyBundle(username);
    }

    async uploadEncryptedMedia(ciphertext, opts) {
        this.uploadCalls += 1;
        const id = this._nextId++;
        const meta = {
            id,
            original_name: opts.originalName,
            file_size: ciphertext.length,
            checksum_sha256: opts.checksumSha256,
            encryption_algorithm: opts.algorithm,
            encryption_nonce: opts.nonce,
            cek_version: 1,
        };
        this.objects[id] = {
            id,
            ciphertext: Uint8Array.from(ciphertext),
            meta,
            grants: {},
        };
        // The server derives the owner grantee from the authenticated user.
        this.objects[id].grants[this.caller] = {
            wrapped_cek: opts.selfWrappedCek,
            grantee_domain: null,
        };
        return { ...meta };
    }

    async grantEncryptedMedia(objectId, grants) {
        this.grantCalls += 1;
        const obj = this.objects[objectId];
        for (const g of grants) {
            obj.grants[g.grantee] = {
                wrapped_cek: g.wrapped_cek,
                grantee_domain: g.grantee_domain || null,
                grantee_identity_key_id: g.grantee_identity_key_id || null,
            };
        }
        return { granted: grants.length };
    }

    async getEncryptedMediaGrant(objectId) {
        const obj = this.objects[objectId];
        const grant = obj && obj.grants[this.caller];
        if (!grant) {
            const err = new Error('MediaAccessDenied');
            err.status = 403;
            throw err;
        }
        return {
            wrapped_cek: grant.wrapped_cek,
            encryption_algorithm: obj.meta.encryption_algorithm,
            encryption_nonce: obj.meta.encryption_nonce,
            cek_version: obj.meta.cek_version,
            grantee_identity_key_id: grant.grantee_identity_key_id || null,
        };
    }

    async downloadEncryptedMedia(objectId) {
        return Uint8Array.from(this.objects[objectId].ciphertext);
    }

    async getEncryptedMediaMeta(objectId) {
        return { ...this.objects[objectId].meta };
    }
}

/** Build a controller bound to `dh` as the local identity. */
async function makeController(e2ee, api, dh) {
    const messaging = {
        e2ee,
        ensureIdentity: async () => ({ identity: { dh } }),
    };
    return TxwtfMediaStore.create({ api, messaging, e2ee });
}

describe('TxwtfMediaStore', () => {
    let e2ee;
    let aliceDh;
    let bobDh;
    let carolDh;

    beforeAll(async () => {
        e2ee = await TxwtfE2EE.create(sodium);
        const kp = () => {
            const k = sodium.crypto_box_keypair();
            return { pub: k.publicKey, priv: k.privateKey };
        };
        aliceDh = kp();
        bobDh = kp();
        carolDh = kp();
    });

    describe('parseViewer', () => {
        test('parses local and federated handles', () => {
            expect(parseViewer('alice')).toMatchObject({
                remote: false,
                username: 'alice',
                domain: null,
            });
            expect(parseViewer('@bob@peer.example')).toMatchObject({
                remote: true,
                username: 'bob',
                domain: 'peer.example',
                address: 'bob@peer.example',
            });
            expect(parseViewer('bob@peer.example')).toMatchObject({
                remote: true,
                username: 'bob',
                domain: 'peer.example',
            });
        });

        test('rejects empty / malformed handles', () => {
            expect(() => parseViewer('')).toThrow();
            expect(() => parseViewer('@')).toThrow();
            expect(() => parseViewer('user@')).toThrow();
        });
    });

    test('rejects oversize input before touching the network', async () => {
        const server = new FakeServer(e2ee);
        server.caller = 'user:1';
        const ctrl = await makeController(e2ee, server, aliceDh);
        const big = new Uint8Array(MAX_ENCRYPTED_BYTES + 1);
        await expect(ctrl.uploadMedia(big, [])).rejects.toMatchObject({
            code: 'MediaSizeLimitExceeded',
        });
        expect(server.uploadCalls).toBe(0);
    });

    test('encrypts, self-wraps, uploads, and grants a local viewer', async () => {
        const server = new FakeServer(e2ee);
        server.register('alice', aliceDh);
        const bob = server.register('bob', bobDh);
        server.caller = 'user:1'; // alice uploads

        const alice = await makeController(e2ee, server, aliceDh);
        const plaintext = sodium.randombytes_buf(2048);

        const res = await alice.uploadMedia(plaintext, ['bob'], {
            originalName: 'secret.png',
        });

        expect(res.granted).toEqual(['bob']);
        expect(res.failed).toEqual([]);
        expect(server.uploadCalls).toBe(1);
        expect(server.grantCalls).toBe(1);

        const stored = server.objects[res.object.id];
        // Server holds ciphertext only — never the plaintext.
        expect(Buffer.from(stored.ciphertext)).not.toEqual(Buffer.from(plaintext));
        expect(stored.ciphertext.length).toBeGreaterThan(plaintext.length);
        // Both the owner self-grant and bob's grant are present as sealed blobs.
        expect(Object.keys(stored.grants).sort()).toEqual(
            ['user:1', `user:${bob.user_id}`].sort()
        );
        for (const g of Object.values(stored.grants)) {
            expect(typeof g.wrapped_cek).toBe('string');
            expect(g.wrapped_cek.length).toBeGreaterThan(0);
        }
        // The server has no CEK material anywhere in the object.
        expect(JSON.stringify(stored.meta)).not.toContain('cek"');
    });

    test('a granted viewer downloads and decrypts byte-exact', async () => {
        const server = new FakeServer(e2ee);
        server.register('alice', aliceDh);
        const bob = server.register('bob', bobDh);
        server.caller = 'user:1';

        const alice = await makeController(e2ee, server, aliceDh);
        const plaintext = sodium.randombytes_buf(4096);
        const { object } = await alice.uploadMedia(plaintext, ['bob']);

        // Bob authenticates and pulls his own sealed CEK + ciphertext.
        server.caller = `user:${bob.user_id}`;
        const bobCtrl = await makeController(e2ee, server, bobDh);
        const out = await bobCtrl.downloadMedia(object.id);

        expect(Buffer.from(out.bytes)).toEqual(Buffer.from(plaintext));
        expect(out.meta.id).toBe(object.id);
    });

    test('the uploader can round-trip via their own self-grant', async () => {
        const server = new FakeServer(e2ee);
        server.register('alice', aliceDh);
        server.caller = 'user:1';

        const alice = await makeController(e2ee, server, aliceDh);
        const plaintext = sodium.randombytes_buf(1024);
        const { object } = await alice.uploadMedia(plaintext, []);

        const out = await alice.downloadMedia(object.id);
        expect(Buffer.from(out.bytes)).toEqual(Buffer.from(plaintext));
    });

    test('a non-grantee cannot recover the CEK', async () => {
        const server = new FakeServer(e2ee);
        server.register('alice', aliceDh);
        const bob = server.register('bob', bobDh);
        server.register('carol', carolDh);
        server.caller = 'user:1';

        const alice = await makeController(e2ee, server, aliceDh);
        const plaintext = sodium.randombytes_buf(512);
        const { object } = await alice.uploadMedia(plaintext, ['bob']);

        // Carol was never granted → no grant row for her identity.
        server.caller = 'user:3';
        const carol = await makeController(e2ee, server, carolDh);
        await expect(carol.downloadMedia(object.id)).rejects.toThrow();

        // Even if carol somehow fetched bob's sealed CEK, her key can't open it.
        server.caller = `user:${bob.user_id}`;
        const grant = await server.getEncryptedMediaGrant(object.id);
        expect(() => e2ee.unsealCek(grant.wrapped_cek, carolDh)).toThrow();
    });

    test('grants a federated viewer via the remote bundle', async () => {
        const server = new FakeServer(e2ee);
        server.register('alice', aliceDh);
        server.register('carol', carolDh, 'peer.example');
        server.caller = 'user:1';

        const alice = await makeController(e2ee, server, aliceDh);
        const plaintext = sodium.randombytes_buf(256);
        const res = await alice.uploadMedia(plaintext, ['@carol@peer.example']);

        expect(res.granted).toEqual(['@carol@peer.example']);
        const stored = server.objects[res.object.id];
        const fed = stored.grants['@carol@peer.example'];
        expect(fed).toBeTruthy();
        expect(fed.grantee_domain).toBe('peer.example');
        expect(typeof fed.wrapped_cek).toBe('string');
    });

    test('reports an unresolvable viewer without aborting the upload', async () => {
        const server = new FakeServer(e2ee);
        server.register('alice', aliceDh);
        const bob = server.register('bob', bobDh);
        server.caller = 'user:1';

        const alice = await makeController(e2ee, server, aliceDh);
        const plaintext = sodium.randombytes_buf(128);
        const res = await alice.uploadMedia(plaintext, ['bob', 'ghost']);

        expect(res.granted).toEqual(['bob']);
        expect(res.failed).toHaveLength(1);
        expect(res.failed[0].viewer).toBe('ghost');
        // Upload still succeeded and stored the owner + bob grants.
        const stored = server.objects[res.object.id];
        expect(stored.grants[`user:${bob.user_id}`]).toBeTruthy();
    });
});
