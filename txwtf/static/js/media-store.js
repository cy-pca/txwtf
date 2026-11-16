/**
 * TX.WTF encrypted media store — high-level browser controller.
 *
 * Glue between the low-level crypto library (e2ee.js: TxwtfE2EE — envelope
 * encryption + crypto_box_seal CEK wrapping) and the API client (api.js media
 * helpers). It lets a user upload a file that is encrypted entirely
 * client-side and shared with a chosen set of viewers; the server only ever
 * stores opaque ciphertext plus per-recipient sealed content-encryption keys
 * (CEKs) and can never recover the CEK or the plaintext.
 *
 * Envelope model (docs/roadmap/ENCRYPTED_MEDIA_STORE.md):
 *   - A fresh random CEK encrypts the file body (XChaCha20-Poly1305).
 *   - The CEK is sealed to each viewer's PUBLISHED X25519 identity key with
 *     crypto_box_seal (anonymous sender) → an opaque wrapped_cek per grant.
 *   - The uploader seals a copy to their own identity key (self-grant) so they
 *     can re-download and decrypt later.
 *
 * The uploader reuses the messaging E2EE identity so that the same published
 * identity_key_x25519 other users seal to is the private key this device holds.
 *
 * SIZE LIMIT: large ciphertext overwhelms clients that must load and decrypt
 * the whole blob in memory, so uploads are capped (mirroring the server's
 * media_store/max_encrypted_bytes setting, 25 MiB by default). The controller
 * rejects oversize input up front with a clear error; the server independently
 * enforces the authoritative limit and returns 413.
 */

(function (root, factory) {
    const mod = factory(root);
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = mod;
    }
    if (typeof window !== 'undefined') {
        window.TxwtfMediaStore = mod.TxwtfMediaStore;
    }
})(typeof self !== 'undefined' ? self : this, function (root) {
    'use strict';

    // Client-side pre-check mirroring the server default
    // (defaults.py MEDIA_STORE_MAX_ENCRYPTED_BYTES = 25 MiB). The server is
    // authoritative; this just gives immediate, friendly feedback.
    const MAX_ENCRYPTED_BYTES = 25 * 1024 * 1024;

    /** Resolve the crypto library from an explicit injection, require, or globals. */
    function resolveLib(explicit) {
        if (explicit && explicit.TxwtfE2EE) return explicit;
        if (typeof require !== 'undefined') {
            try {
                // eslint-disable-next-line global-require
                return require('./e2ee.js');
            } catch (e) {
                /* fall through to global lookup */
            }
        }
        if (root && root.TxwtfE2EE) {
            return { TxwtfE2EE: root.TxwtfE2EE };
        }
        throw new Error('TxwtfMediaStore: TxwtfE2EE crypto library not available');
    }

    /**
     * Parse a viewer identifier into a grant target.
     *   - "alice"                → local user (resolved via prekey bundle)
     *   - "@bob@peer.example" or
     *     "bob@peer.example"     → remote federated user
     * @returns {{remote:boolean, address:string, username:string, domain:(string|null)}}
     */
    function parseViewer(raw) {
        const v = String(raw || '').trim().replace(/^@/, '');
        if (!v) throw new Error('Empty viewer');
        const at = v.indexOf('@');
        if (at === -1) {
            return { remote: false, address: v, username: v, domain: null };
        }
        const username = v.slice(0, at);
        const domain = v.slice(at + 1);
        if (!username || !domain) throw new Error(`Invalid viewer: ${raw}`);
        return { remote: true, address: `${username}@${domain}`, username, domain };
    }

    class MediaStore {
        /**
         * @param {object} opts
         * @param {object} opts.e2ee A ready TxwtfE2EE instance.
         * @param {object} opts.api  A TxwtfAPI client instance.
         * @param {object} opts.messaging A TxwtfMessagingE2EE controller (for the
         *   shared published identity). Must expose ensureIdentity().
         */
        constructor({ e2ee, api, messaging }) {
            if (!e2ee) throw new Error('MediaStore requires a TxwtfE2EE instance');
            if (!api) throw new Error('MediaStore requires an API client');
            if (!messaging || typeof messaging.ensureIdentity !== 'function') {
                throw new Error('MediaStore requires a messaging controller with ensureIdentity()');
            }
            this.e2ee = e2ee;
            this.api = api;
            this.messaging = messaging;
        }

        /**
         * Build a controller, reusing the messaging controller's crypto instance
         * so the same libsodium/identity is shared.
         * @param {object} opts { api, messaging, e2ee?, sodium?, lib? }
         */
        static async create(opts) {
            const o = opts || {};
            if (!o.messaging) {
                throw new Error('TxwtfMediaStore.create requires a messaging controller');
            }
            const lib = resolveLib(o.lib);
            const e2ee =
                o.e2ee || o.messaging.e2ee || (await lib.TxwtfE2EE.create(o.sodium));
            return new MediaStore({ e2ee, api: o.api, messaging: o.messaging });
        }

        /** The uploader's own X25519 identity keypair + its published base64 pub. */
        async _identity() {
            const id = await this.messaging.ensureIdentity();
            const dh = id && id.identity && id.identity.dh;
            if (!dh || !dh.pub || !dh.priv) {
                throw new Error('No local E2EE identity available');
            }
            return { dh, pubB64: this.e2ee.b64(dh.pub) };
        }

        /** Hex SHA-256 of ciphertext bytes (server checksum field). */
        _sha256Hex(bytes) {
            const s = this.e2ee.sodium;
            return s.to_hex(s.crypto_hash_sha256(bytes));
        }

        /** Fetch a viewer's published X25519 identity key + grant target. */
        async _resolveViewer(raw) {
            const v = parseViewer(raw);
            const bundle = v.remote
                ? await this.api.getRemotePreKeyBundle(v.address)
                : await this.api.getPreKeyBundle(v.username);
            const pub = bundle && bundle.identity_key_x25519;
            if (!pub) {
                throw new Error(`${v.address} has not published encryption keys`);
            }
            const grantee = v.remote
                ? `@${v.username}@${v.domain}`
                : `user:${bundle.user_id}`;
            return {
                grantee,
                grantee_domain: v.remote ? v.domain : null,
                grantee_identity_key_id: bundle.identity_key_id || null,
                identity_key_x25519: pub,
                label: v.remote ? `@${v.address}` : v.username,
            };
        }

        /**
         * Encrypt a file client-side, upload the ciphertext, and grant a set of
         * viewers by sealing the CEK to each of their published identity keys.
         *
         * @param {File|Blob|Uint8Array} file the plaintext media.
         * @param {Array<string>} viewers viewer identifiers (usernames or
         *   @user@domain). The uploader is always self-granted.
         * @param {object} [opts] { originalName }
         * @returns {Promise<{object:object, granted:Array, failed:Array}>}
         */
        async uploadMedia(file, viewers = [], opts = {}) {
            const originalName =
                opts.originalName || (file && file.name) || 'encrypted.bin';

            // Read plaintext bytes.
            let bytes;
            if (file instanceof Uint8Array) {
                bytes = file;
            } else if (typeof file.arrayBuffer === 'function') {
                bytes = new Uint8Array(await file.arrayBuffer());
            } else {
                throw new Error('uploadMedia requires a File, Blob, or Uint8Array');
            }

            // Pre-check the plaintext size (ciphertext is ~equal + a small tag).
            if (bytes.length > MAX_ENCRYPTED_BYTES) {
                const err = new Error(
                    `File is too large to encrypt (max ${Math.floor(
                        MAX_ENCRYPTED_BYTES / (1024 * 1024)
                    )} MiB).`
                );
                err.code = 'MediaSizeLimitExceeded';
                throw err;
            }

            const { dh, pubB64 } = await this._identity();

            // Envelope-encrypt the body under a fresh CEK.
            const enc = this.e2ee.encryptAttachment(bytes);
            if (enc.ciphertext.length > MAX_ENCRYPTED_BYTES) {
                const err = new Error('Encrypted media exceeds the size limit.');
                err.code = 'MediaSizeLimitExceeded';
                throw err;
            }
            const checksum = this._sha256Hex(enc.ciphertext);

            // Resolve viewers up front so a bad handle fails before upload.
            const resolved = [];
            const failed = [];
            for (const raw of viewers || []) {
                try {
                    resolved.push(await this._resolveViewer(raw));
                } catch (e) {
                    failed.push({ viewer: String(raw), error: e.message || String(e) });
                }
            }

            // Upload ciphertext + the owner self-grant (CEK sealed to our key).
            const selfWrappedCek = this.e2ee.sealCek(enc.keyB64, pubB64);
            const object = await this.api.uploadEncryptedMedia(enc.ciphertext, {
                originalName,
                checksumSha256: checksum,
                algorithm: enc.algorithm,
                nonce: enc.nonceB64,
                selfWrappedCek,
            });

            // Seal the CEK to each viewer and register the grants.
            const granted = [];
            if (resolved.length) {
                const grants = resolved.map((r) => ({
                    grantee: r.grantee,
                    grantee_domain: r.grantee_domain,
                    grantee_identity_key_id: r.grantee_identity_key_id,
                    wrapped_cek: this.e2ee.sealCek(enc.keyB64, r.identity_key_x25519),
                }));
                try {
                    await this.api.grantEncryptedMedia(object.id, grants);
                    resolved.forEach((r) => granted.push(r.label));
                } catch (e) {
                    resolved.forEach((r) =>
                        failed.push({ viewer: r.label, error: e.message || String(e) })
                    );
                }
            }

            return { object, granted, failed };
        }

        /**
         * Download an encrypted media object and decrypt it locally using the
         * caller's own sealed CEK.
         *
         * @param {number} objectId
         * @returns {Promise<{bytes:Uint8Array, meta:object}>}
         */
        async downloadMedia(objectId) {
            const { dh } = await this._identity();
            const grant = await this.api.getEncryptedMediaGrant(objectId);
            if (!grant || !grant.wrapped_cek) {
                throw new Error('No accessible key grant for this media object.');
            }
            const keyB64 = this.e2ee.unsealCek(grant.wrapped_cek, dh);
            const ciphertext = await this.api.downloadEncryptedMedia(objectId);
            const bytes = this.e2ee.decryptAttachment(
                ciphertext,
                keyB64,
                grant.encryption_nonce
            );
            let meta = null;
            try {
                meta = await this.api.getEncryptedMediaMeta(objectId);
            } catch (e) {
                /* metadata is best-effort */
            }
            return { bytes, meta };
        }
    }

    return {
        TxwtfMediaStore: MediaStore,
        parseViewer,
        MAX_ENCRYPTED_BYTES,
    };
});
