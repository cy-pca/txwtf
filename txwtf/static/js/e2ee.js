/**
 * TX.WTF end-to-end encryption — client crypto (Phase E3).
 *
 * Implements the client half of the mandatory DM encryption designed in
 * docs/roadmap/E2EE.md: Signal-style X3DH session setup + a faithful Double
 * Ratchet for per-message forward secrecy, plus passphrase-wrapped private-key
 * backup (Argon2id) for multi-device recovery. All crypto runs here, in the
 * browser — the server is a zero-knowledge directory/relay and never sees a
 * private key or a plaintext body.
 *
 * The class takes a libsodium instance so it is testable under Node/jest (pass
 * `libsodium-wrappers-sumo`) and usable in the browser (pass `window.sodium`
 * from the sumo CDN build, which provides Argon2id `crypto_pwhash`).
 *
 * Base64 uses libsodium's ORIGINAL variant (standard alphabet + padding) so it
 * round-trips with the server's Python `base64.b64encode`/`b64decode`.
 *
 * Message model mapping (see EncryptedMessage / EncryptedMessageKey):
 *   - The body is encrypted once under a random content key (CK) →
 *     `EncryptedMessage.ciphertext`.
 *   - CK is wrapped per recipient via the Double Ratchet → each recipient's
 *     `EncryptedMessageKey.wrapped_key` (+ opaque ratchet `header`).
 * `sealMessage`/`openMessage` produce/consume exactly those fields for the 1:1
 * case; group Sender Keys build on the same wrap-CK-per-recipient shape later.
 */

(function (root, factory) {
    const mod = factory();
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = mod;
    }
    if (typeof window !== 'undefined') {
        window.TxwtfE2EE = mod.TxwtfE2EE;
        window.TxwtfE2EEMemoryStore = mod.TxwtfE2EEMemoryStore;
        window.TxwtfE2EEIndexedDBStore = mod.TxwtfE2EEIndexedDBStore;
    }
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    const CONTENT_KEY_BYTES = 32; // per-message body content key (CK)
    const BACKUP_VERSION = 1;

    class TxwtfE2EE {
        /**
         * @param {object} sodium A ready libsodium(-sumo) instance.
         */
        constructor(sodium) {
            if (!sodium) throw new Error('TxwtfE2EE requires a libsodium instance');
            this.sodium = sodium;
        }

        /**
         * Await libsodium readiness and return a ready instance.
         * @param {object} sodium libsodium-wrappers(-sumo) module or window.sodium
         */
        static async create(sodium) {
            if (sodium && sodium.ready && typeof sodium.ready.then === 'function') {
                await sodium.ready;
            }
            return new TxwtfE2EE(sodium);
        }

        // ----------------------------------------------------------------- //
        // Encoding helpers                                                   //
        // ----------------------------------------------------------------- //

        b64(bytes) {
            return this.sodium.to_base64(bytes, this.sodium.base64_variants.ORIGINAL);
        }

        unb64(str) {
            return this.sodium.from_base64(str, this.sodium.base64_variants.ORIGINAL);
        }

        _utf8(str) {
            // Return a same-realm plain Uint8Array. libsodium's own
            // `from_string` can yield a value its type checks reject under some
            // JS environments (e.g. jsdom), so prefer TextEncoder and copy.
            if (typeof TextEncoder !== 'undefined') {
                return new Uint8Array(new TextEncoder().encode(str));
            }
            return new Uint8Array(this.sodium.from_string(str));
        }

        _fromUtf8(bytes) {
            if (typeof TextDecoder !== 'undefined') {
                return new TextDecoder().decode(bytes);
            }
            return this.sodium.to_string(bytes);
        }

        _concat(arrays) {
            let len = 0;
            for (const a of arrays) len += a.length;
            const out = new Uint8Array(len);
            let off = 0;
            for (const a of arrays) {
                out.set(a, off);
                off += a.length;
            }
            return out;
        }

        // ----------------------------------------------------------------- //
        // Identity, signed prekey, one-time prekeys                          //
        // ----------------------------------------------------------------- //

        /**
         * Generate a fresh identity: an Ed25519 signing keypair (long-term
         * identity / SPK signer) and a separate X25519 DH keypair used in X3DH,
         * plus a random registration id (detects identity resets).
         */
        generateIdentity() {
            const s = this.sodium;
            const sign = s.crypto_sign_keypair(); // Ed25519
            const dh = s.crypto_box_keypair(); // X25519
            const registrationId = s.randombytes_uniform(16380) + 1;
            return {
                registrationId,
                sign: { pub: sign.publicKey, priv: sign.privateKey },
                dh: { pub: dh.publicKey, priv: dh.privateKey },
            };
        }

        /**
         * Generate a signed prekey (X25519) signed by the identity signing key.
         * The SPK public key also seeds Bob's initial Double Ratchet keypair.
         */
        generateSignedPreKey(identitySignPriv, keyId = 1) {
            const s = this.sodium;
            const kp = s.crypto_box_keypair();
            const signature = s.crypto_sign_detached(kp.publicKey, identitySignPriv);
            return { keyId, pub: kp.publicKey, priv: kp.privateKey, signature };
        }

        /** Generate `count` one-time prekeys (X25519) starting at `startId`. */
        generateOneTimePreKeys(startId = 1, count = 100) {
            const s = this.sodium;
            const out = [];
            for (let i = 0; i < count; i++) {
                const kp = s.crypto_box_keypair();
                out.push({ keyId: startId + i, pub: kp.publicKey, priv: kp.privateKey });
            }
            return out;
        }

        /** Verify an SPK signature against an identity signing public key. */
        verifySignedPreKey(spkPub, signature, identitySignPub) {
            return this.sodium.crypto_sign_verify_detached(
                signature, spkPub, identitySignPub
            );
        }

        /**
         * Build the JSON body for POST /e2ee/keys from generated key material.
         * Only PUBLIC keys + the SPK signature leave the device.
         */
        buildPublishPayload(identity, spk, opks = []) {
            return {
                identity_key_ed25519: this.b64(identity.sign.pub),
                identity_key_x25519: this.b64(identity.dh.pub),
                registration_id: identity.registrationId,
                signed_prekey: {
                    key_id: spk.keyId,
                    public_key: this.b64(spk.pub),
                    signature: this.b64(spk.signature),
                },
                one_time_prekeys: opks.map((k) => ({
                    key_id: k.keyId,
                    public_key: this.b64(k.pub),
                })),
            };
        }

        // ----------------------------------------------------------------- //
        // Diffie-Hellman + KDFs                                              //
        // ----------------------------------------------------------------- //

        _dh(privBytes, pubBytes) {
            return this.sodium.crypto_scalarmult(privBytes, pubBytes);
        }

        /** Root-key KDF: (rk, dhOut) -> [newRootKey, chainKey]. */
        _kdfRK(rk, dhOut) {
            const s = this.sodium;
            // Domain-separated BLAKE2b keyed hash → 64 bytes, split 32/32.
            const out = s.crypto_generichash(64, dhOut, rk);
            return [out.slice(0, 32), out.slice(32, 64)];
        }

        /** Chain-key KDF: ck -> [nextChainKey, messageKey]. */
        _kdfCK(ck) {
            const s = this.sodium;
            const mk = s.crypto_generichash(32, new Uint8Array([0x01]), ck);
            const nextCk = s.crypto_generichash(32, new Uint8Array([0x02]), ck);
            return [nextCk, mk];
        }

        // ----------------------------------------------------------------- //
        // X3DH                                                               //
        // ----------------------------------------------------------------- //

        /**
         * Initiator side of X3DH. Verifies Bob's SPK signature, then derives the
         * shared secret and returns the header Bob needs to derive the same
         * secret (Alice's identity + ephemeral publics, and which SPK/OPK ids
         * were used).
         *
         * @param {object} myIdentity from generateIdentity()
         * @param {object} bundle {identity_key_ed25519, identity_key_x25519,
         *   signed_prekey:{key_id, public_key, signature}, one_time_prekey?}
         */
        x3dhInitiate(myIdentity, bundle) {
            const s = this.sodium;
            const ikB_sign = this.unb64(bundle.identity_key_ed25519);
            const ikB_dh = this.unb64(bundle.identity_key_x25519);
            const spkB = this.unb64(bundle.signed_prekey.public_key);
            const spkSig = this.unb64(bundle.signed_prekey.signature);

            if (!this.verifySignedPreKey(spkB, spkSig, ikB_sign)) {
                throw new Error('X3DH: signed prekey signature verification failed');
            }

            const opk = bundle.one_time_prekey || null;
            const opkB = opk ? this.unb64(opk.public_key) : null;

            const ek = s.crypto_box_keypair(); // ephemeral X25519

            const dh1 = this._dh(myIdentity.dh.priv, spkB);
            const dh2 = this._dh(ek.privateKey, ikB_dh);
            const dh3 = this._dh(ek.privateKey, spkB);
            const parts = [dh1, dh2, dh3];
            if (opkB) parts.push(this._dh(ek.privateKey, opkB));

            const sharedKey = s.crypto_generichash(
                32, this._concat(parts), this._utf8('txwtf-e2ee-x3dh-v1')
            );

            const header = {
                identity_key_ed25519: this.b64(myIdentity.sign.pub),
                identity_key_x25519: this.b64(myIdentity.dh.pub),
                ephemeral_key: this.b64(ek.publicKey),
                spk_id: bundle.signed_prekey.key_id,
                opk_id: opk ? opk.key_id : null,
            };
            return { sharedKey, initHeader: header, theirRatchetPub: spkB };
        }

        /**
         * Responder side of X3DH. Recomputes the shared secret from the
         * initiator's header using Bob's own private SPK (and the consumed OPK
         * private, if any).
         *
         * @param {object} myIdentity Bob's identity (needs dh.priv)
         * @param {object} mySpk Bob's signed prekey (needs priv)
         * @param {Uint8Array|null} myOpkPriv private of the consumed OPK, or null
         * @param {object} initHeader from x3dhInitiate()
         */
        x3dhRespond(myIdentity, mySpk, myOpkPriv, initHeader) {
            const s = this.sodium;
            const ikA_dh = this.unb64(initHeader.identity_key_x25519);
            const ekA = this.unb64(initHeader.ephemeral_key);

            const dh1 = this._dh(mySpk.priv, ikA_dh);
            const dh2 = this._dh(myIdentity.dh.priv, ekA);
            const dh3 = this._dh(mySpk.priv, ekA);
            const parts = [dh1, dh2, dh3];
            if (initHeader.opk_id !== null && initHeader.opk_id !== undefined) {
                if (!myOpkPriv) {
                    throw new Error('X3DH: initiator used an OPK but no OPK private supplied');
                }
                parts.push(this._dh(myOpkPriv, ekA));
            }

            const sharedKey = s.crypto_generichash(
                32, this._concat(parts), this._utf8('txwtf-e2ee-x3dh-v1')
            );
            return { sharedKey };
        }

        // ----------------------------------------------------------------- //
        // Double Ratchet                                                     //
        // ----------------------------------------------------------------- //

        /**
         * Initialize the ratchet as the X3DH initiator (Alice). She already
         * knows Bob's initial ratchet public (his SPK public).
         */
        ratchetInitAlice(sharedKey, theirRatchetPub) {
            const s = this.sodium;
            const dhs = s.crypto_box_keypair();
            const [rk, cks] = this._kdfRK(sharedKey, this._dh(dhs.privateKey, theirRatchetPub));
            return {
                DHs: { pub: dhs.publicKey, priv: dhs.privateKey },
                DHr: theirRatchetPub,
                RK: rk,
                CKs: cks,
                CKr: null,
                Ns: 0,
                Nr: 0,
                PN: 0,
                skipped: {}, // "b64(dh):n" -> messageKey
            };
        }

        /**
         * Initialize the ratchet as the X3DH responder (Bob). His initial
         * ratchet keypair is his signed prekey keypair.
         */
        ratchetInitBob(sharedKey, myRatchetKeypair) {
            return {
                DHs: { pub: myRatchetKeypair.pub, priv: myRatchetKeypair.priv },
                DHr: null,
                RK: sharedKey,
                CKs: null,
                CKr: null,
                Ns: 0,
                Nr: 0,
                PN: 0,
                skipped: {},
            };
        }

        _headerBytes(header) {
            // Canonical serialization for AEAD associated data.
            return this._utf8(JSON.stringify({
                dh: header.dh, pn: header.pn, n: header.n,
            }));
        }

        /** Encrypt a message under the sending chain; advances the ratchet. */
        ratchetEncrypt(state, plaintextBytes, associatedData) {
            const s = this.sodium;
            const [cks, mk] = this._kdfCK(state.CKs);
            state.CKs = cks;
            const header = { dh: this.b64(state.DHs.pub), pn: state.PN, n: state.Ns };
            state.Ns += 1;

            const ad = this._concat([
                associatedData || new Uint8Array(0),
                this._headerBytes(header),
            ]);
            const nonce = s.randombytes_buf(
                s.crypto_aead_xchacha20poly1305_ietf_NPUBBYTES
            );
            const ct = s.crypto_aead_xchacha20poly1305_ietf_encrypt(
                plaintextBytes, ad, null, nonce, mk
            );
            return { header, ciphertext: this.b64(this._concat([nonce, ct])) };
        }

        _tryDecrypt(mk, header, ciphertextB64, associatedData) {
            const s = this.sodium;
            const raw = this.unb64(ciphertextB64);
            const nlen = s.crypto_aead_xchacha20poly1305_ietf_NPUBBYTES;
            const nonce = raw.slice(0, nlen);
            const ct = raw.slice(nlen);
            const ad = this._concat([
                associatedData || new Uint8Array(0),
                this._headerBytes(header),
            ]);
            return s.crypto_aead_xchacha20poly1305_ietf_decrypt(
                null, ct, ad, nonce, mk
            );
        }

        _skipMessageKeys(state, until) {
            if (state.CKr === null) return;
            const MAX_SKIP = 1000;
            if (until - state.Nr > MAX_SKIP) {
                throw new Error('ratchet: too many skipped messages');
            }
            const dhrB64 = this.b64(state.DHr);
            while (state.Nr < until) {
                const [ckr, mk] = this._kdfCK(state.CKr);
                state.CKr = ckr;
                state.skipped[dhrB64 + ':' + state.Nr] = mk;
                state.Nr += 1;
            }
        }

        _dhRatchet(state, header) {
            state.PN = state.Ns;
            state.Ns = 0;
            state.Nr = 0;
            state.DHr = this.unb64(header.dh);
            let [rk, ckr] = this._kdfRK(state.RK, this._dh(state.DHs.priv, state.DHr));
            state.RK = rk;
            state.CKr = ckr;
            const dhs = this.sodium.crypto_box_keypair();
            state.DHs = { pub: dhs.publicKey, priv: dhs.privateKey };
            [rk, state.CKs] = this._kdfRK(state.RK, this._dh(state.DHs.priv, state.DHr));
            state.RK = rk;
        }

        /**
         * Shallow copy of a ratchet state. Key fields are only ever replaced,
         * never written in place, so sharing the byte arrays is safe; the
         * skipped-key map is copied (in insertion order) because it is.
         */
        _copyState(state) {
            return {
                DHs: state.DHs,
                DHr: state.DHr,
                RK: state.RK,
                CKs: state.CKs,
                CKr: state.CKr,
                Ns: state.Ns,
                Nr: state.Nr,
                PN: state.PN,
                skipped: Object.assign({}, state.skipped),
            };
        }

        /**
         * Decrypt a message, performing a DH-ratchet step when needed.
         *
         * Transactional: the ratchet steps run on a copy of `state`, which is
         * written back only once the AEAD has opened, and a skipped key is
         * spent only when it opened its message. A forged or corrupted header
         * therefore throws and leaves the session exactly as it was.
         */
        ratchetDecrypt(state, header, ciphertextB64, associatedData) {
            // Skipped-key path (out-of-order / previously-skipped message).
            const skipId = header.dh + ':' + header.n;
            if (Object.prototype.hasOwnProperty.call(state.skipped, skipId)) {
                const pt = this._tryDecrypt(
                    state.skipped[skipId], header, ciphertextB64, associatedData
                );
                delete state.skipped[skipId];
                return pt;
            }

            this.unb64(header.dh); // reject a malformed header up front
            const work = this._copyState(state);
            const isNewRatchet =
                work.DHr === null || this.b64(work.DHr) !== header.dh;
            if (isNewRatchet) {
                this._skipMessageKeys(work, header.pn);
                this._dhRatchet(work, header);
            }
            this._skipMessageKeys(work, header.n);
            const [ckr, mk] = this._kdfCK(work.CKr);
            work.CKr = ckr;
            work.Nr += 1;
            const pt = this._tryDecrypt(mk, header, ciphertextB64, associatedData);
            Object.assign(state, work);
            return pt;
        }

        // ----------------------------------------------------------------- //
        // Message sealing (maps ratchet output onto the E2 message model)    //
        // ----------------------------------------------------------------- //

        /**
         * Seal a plaintext string for a 1:1 conversation. Produces the exact
         * fields the server stores: a body ciphertext (under a random content
         * key) and the recipient's wrapped content key + opaque ratchet header.
         *
         * @returns {{ciphertext:string, wrapped_key:string, header:string}}
         */
        sealMessage(state, plaintextStr) {
            const s = this.sodium;
            const ck = s.randombytes_buf(CONTENT_KEY_BYTES);
            const bodyNonce = s.randombytes_buf(
                s.crypto_aead_xchacha20poly1305_ietf_NPUBBYTES
            );
            const bodyCt = s.crypto_aead_xchacha20poly1305_ietf_encrypt(
                this._utf8(plaintextStr), null, null, bodyNonce, ck
            );
            const body = this.b64(this._concat([bodyNonce, bodyCt]));

            const wrap = this.ratchetEncrypt(state, ck, this._utf8(body));
            return {
                ciphertext: body,
                wrapped_key: wrap.ciphertext,
                header: this.b64(this._utf8(JSON.stringify(wrap.header))),
            };
        }

        /**
         * Open a sealed 1:1 message. Unwraps the content key via the ratchet,
         * then decrypts the body.
         *
         * @param {object} state ratchet state
         * @param {string} body EncryptedMessage.ciphertext
         * @param {string} wrappedKey EncryptedMessageKey.wrapped_key
         * @param {string} headerB64 EncryptedMessageKey.header
         * @returns {string} plaintext
         */
        openMessage(state, body, wrappedKey, headerB64) {
            const s = this.sodium;
            const header = JSON.parse(this._fromUtf8(this.unb64(headerB64)));
            const ck = this.ratchetDecrypt(state, header, wrappedKey, this._utf8(body));

            const raw = this.unb64(body);
            const nlen = s.crypto_aead_xchacha20poly1305_ietf_NPUBBYTES;
            const nonce = raw.slice(0, nlen);
            const ct = raw.slice(nlen);
            const pt = s.crypto_aead_xchacha20poly1305_ietf_decrypt(
                null, ct, null, nonce, ck
            );
            return this._fromUtf8(pt);
        }

        // ----------------------------------------------------------------- //
        // Group messaging (per-recipient Double Ratchet fan-out)             //
        // A group message body is encrypted ONCE under a random content key   //
        // (CK); that CK is then wrapped to EACH recipient through that         //
        // recipient's pairwise Double Ratchet session. This gives the same    //
        // per-message forward secrecy as the 1:1 path (every wrap advances a   //
        // ratchet) while producing exactly one body ciphertext plus the        //
        // per-recipient {wrapped_key, header} rows the server already stores.  //
        // Membership changes need no re-key: future messages simply wrap to    //
        // the new recipient set, and a removed member is never wrapped-to      //
        // again (so cannot read subsequent messages).                         //
        // ----------------------------------------------------------------- //

        /**
         * Encrypt a group message body under a fresh random content key (CK).
         * The caller wraps the returned CK to each recipient via
         * {@link wrapGroupKey}.
         *
         * @param {string} plaintextStr
         * @returns {{body:string, ckB64:string}} body is b64(nonce|ciphertext).
         */
        encryptGroupBody(plaintextStr) {
            const s = this.sodium;
            const ck = s.randombytes_buf(CONTENT_KEY_BYTES);
            const nonce = s.randombytes_buf(
                s.crypto_aead_xchacha20poly1305_ietf_NPUBBYTES
            );
            const ct = s.crypto_aead_xchacha20poly1305_ietf_encrypt(
                this._utf8(plaintextStr), null, null, nonce, ck
            );
            return { body: this.b64(this._concat([nonce, ct])), ckB64: this.b64(ck) };
        }

        /** Decrypt a group message body given the recovered content key. */
        decryptGroupBody(body, ckB64) {
            const s = this.sodium;
            const ck = this.unb64(ckB64);
            const raw = this.unb64(body);
            const nlen = s.crypto_aead_xchacha20poly1305_ietf_NPUBBYTES;
            const nonce = raw.slice(0, nlen);
            const ct = raw.slice(nlen);
            const pt = s.crypto_aead_xchacha20poly1305_ietf_decrypt(
                null, ct, null, nonce, ck
            );
            return this._fromUtf8(pt);
        }

        /**
         * Wrap a group content key to one recipient through that recipient's
         * pairwise ratchet session; advances the session's sending chain.
         *
         * @param {object} state the pairwise ratchet state for this recipient
         * @param {string} ckB64 the content key from {@link encryptGroupBody}
         * @param {string} body the group body ciphertext (bound as AAD)
         * @returns {{wrapped_key:string, header:string}}
         */
        wrapGroupKey(state, ckB64, body) {
            const wrap = this.ratchetEncrypt(state, this.unb64(ckB64), this._utf8(body));
            return {
                wrapped_key: wrap.ciphertext,
                header: this.b64(this._utf8(JSON.stringify(wrap.header))),
            };
        }

        /**
         * Unwrap a group content key addressed to this device through the
         * pairwise ratchet session; advances the session's receiving chain.
         *
         * @param {object} state the pairwise ratchet state for the sender
         * @param {string} body the group body ciphertext (AAD)
         * @param {string} wrappedKey the recipient's wrapped_key row
         * @param {string} headerB64 the recipient's opaque ratchet header
         * @returns {string} ckB64 for {@link decryptGroupBody}
         */
        unwrapGroupKey(state, body, wrappedKey, headerB64) {
            const header = JSON.parse(this._fromUtf8(this.unb64(headerB64)));
            const ck = this.ratchetDecrypt(state, header, wrappedKey, this._utf8(body));
            return this.b64(ck);
        }

        // ----------------------------------------------------------------- //
        // Media in transit (Phase E5)                                        //
        // ----------------------------------------------------------------- //

        /**
         * Encrypt attachment bytes for private sharing. Produces an opaque
         * ciphertext blob the server stores as-is, plus the (secret) random
         * file key and (non-secret) nonce. The file key is wrapped and
         * delivered to recipients inside the E2EE message body — the server
         * never sees it.
         *
         * @param {Uint8Array} bytes raw attachment bytes
         * @returns {{ciphertext:Uint8Array, keyB64:string, nonceB64:string,
         *   algorithm:string}}
         */
        encryptAttachment(bytes) {
            const s = this.sodium;
            const key = s.randombytes_buf(CONTENT_KEY_BYTES);
            const nonce = s.randombytes_buf(
                s.crypto_aead_xchacha20poly1305_ietf_NPUBBYTES
            );
            const input = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
            const ct = s.crypto_aead_xchacha20poly1305_ietf_encrypt(
                input, null, null, nonce, key
            );
            return {
                ciphertext: ct,
                keyB64: this.b64(key),
                nonceB64: this.b64(nonce),
                algorithm: 'xchacha20poly1305',
            };
        }

        /**
         * Decrypt attachment ciphertext with the file key + nonce recovered
         * from the E2EE message body. Throws on tamper / wrong key.
         *
         * @param {Uint8Array|ArrayBuffer} ciphertext
         * @param {string} keyB64 base64 file key
         * @param {string} nonceB64 base64 nonce
         * @returns {Uint8Array} plaintext bytes
         */
        decryptAttachment(ciphertext, keyB64, nonceB64) {
            const s = this.sodium;
            const key = this.unb64(keyB64);
            const nonce = this.unb64(nonceB64);
            const ct =
                ciphertext instanceof Uint8Array
                    ? ciphertext
                    : new Uint8Array(ciphertext);
            return s.crypto_aead_xchacha20poly1305_ietf_decrypt(
                null, ct, null, nonce, key
            );
        }

        // ----------------------------------------------------------------- //
        // Encrypted media store — CEK sealing (envelope encryption)          //
        // ENCRYPTED_MEDIA_STORE.md: the file's content-encryption key (CEK)   //
        // is sealed per-recipient to their published X25519 identity key      //
        // using crypto_box_seal (anonymous sender). The server stores only    //
        // the sealed blob and can never recover the CEK or the plaintext.     //
        // ----------------------------------------------------------------- //

        /**
         * Seal a raw content-encryption key (the attachment file key returned
         * by {@link encryptAttachment}, base64) to a grantee's published
         * X25519 identity public key. Produces the opaque wrapped_cek stored in
         * a MediaKeyGrant.
         *
         * @param {string} cekB64 base64 CEK (the attachment key)
         * @param {string} granteeX25519PubB64 grantee identity_key_x25519 (b64)
         * @returns {string} base64 sealed CEK
         */
        sealCek(cekB64, granteeX25519PubB64) {
            const s = this.sodium;
            const cek = this.unb64(cekB64);
            const pub = this.unb64(granteeX25519PubB64);
            const sealed = s.crypto_box_seal(cek, pub);
            return this.b64(sealed);
        }

        /**
         * Open a sealed CEK addressed to this device's X25519 identity keypair.
         * Throws if the wrap was not addressed to this key (e.g. after a
         * recipient key rotation) or was tampered with.
         *
         * @param {string} wrappedCekB64 base64 sealed CEK from the server
         * @param {{pub:Uint8Array, priv:Uint8Array}} myX25519Keypair the
         *   caller's X25519 identity DH keypair (identity.dh)
         * @returns {string} base64 CEK, suitable for decryptAttachment
         */
        unsealCek(wrappedCekB64, myX25519Keypair) {
            const s = this.sodium;
            const sealed = this.unb64(wrappedCekB64);
            const cek = s.crypto_box_seal_open(
                sealed, myX25519Keypair.pub, myX25519Keypair.priv
            );
            return this.b64(cek);
        }

        // ----------------------------------------------------------------- //
        // Passphrase-wrapped private-key backup (Argon2id + secretbox)       //
        // ----------------------------------------------------------------- //

        /**
         * Serialize + encrypt a private key bundle under a passphrase for
         * server backup. The server stores only the opaque ciphertext and the
         * public KDF params; it can never derive the key.
         *
         * @param {string} passphrase
         * @param {object} bundle any JSON-serializable private key material
         * @returns body for PUT /e2ee/backup
         */
        wrapPrivateBundle(passphrase, bundle) {
            const s = this.sodium;
            const salt = s.randombytes_buf(s.crypto_pwhash_SALTBYTES);
            const opslimit = s.crypto_pwhash_OPSLIMIT_MODERATE;
            const memlimit = s.crypto_pwhash_MEMLIMIT_MODERATE;
            const key = s.crypto_pwhash(
                s.crypto_secretbox_KEYBYTES,
                passphrase,
                salt,
                opslimit,
                memlimit,
                s.crypto_pwhash_ALG_ARGON2ID13
            );
            const nonce = s.randombytes_buf(s.crypto_secretbox_NONCEBYTES);
            const plaintext = this._utf8(JSON.stringify(bundle));
            const ct = s.crypto_secretbox_easy(plaintext, nonce, key);
            return {
                ciphertext: this.b64(ct),
                kdf: 'argon2id',
                kdf_salt: this.b64(salt),
                kdf_params: { opslimit, memlimit, alg: 'argon2id13' },
                nonce: this.b64(nonce),
                version: BACKUP_VERSION,
            };
        }

        /**
         * Decrypt a passphrase-wrapped private key bundle fetched from
         * GET /e2ee/backup. Throws if the passphrase is wrong.
         */
        unwrapPrivateBundle(passphrase, blob) {
            const s = this.sodium;
            const salt = this.unb64(blob.kdf_salt);
            const params = blob.kdf_params || {};
            const opslimit = params.opslimit || s.crypto_pwhash_OPSLIMIT_MODERATE;
            const memlimit = params.memlimit || s.crypto_pwhash_MEMLIMIT_MODERATE;
            const key = s.crypto_pwhash(
                s.crypto_secretbox_KEYBYTES,
                passphrase,
                salt,
                opslimit,
                memlimit,
                s.crypto_pwhash_ALG_ARGON2ID13
            );
            const nonce = this.unb64(blob.nonce);
            const ct = this.unb64(blob.ciphertext);
            const pt = s.crypto_secretbox_open_easy(ct, nonce, key);
            if (!pt) throw new Error('backup: incorrect passphrase or corrupt blob');
            return JSON.parse(this._fromUtf8(pt));
        }

        /**
         * Convenience: serialize the secret half of an identity + SPK for
         * backup (base64 raw private keys). OPK privates are intentionally not
         * backed up — they are single-use and replenished.
         */
        exportSecretBundle(identity, spk) {
            return {
                v: 1,
                registration_id: identity.registrationId,
                sign_priv: this.b64(identity.sign.priv),
                sign_pub: this.b64(identity.sign.pub),
                dh_priv: this.b64(identity.dh.priv),
                dh_pub: this.b64(identity.dh.pub),
                spk: spk
                    ? {
                          key_id: spk.keyId,
                          priv: this.b64(spk.priv),
                          pub: this.b64(spk.pub),
                          signature: this.b64(spk.signature),
                      }
                    : null,
            };
        }

        /** Inverse of exportSecretBundle: rebuild in-memory key objects. */
        importSecretBundle(bundle) {
            const identity = {
                registrationId: bundle.registration_id,
                sign: { pub: this.unb64(bundle.sign_pub), priv: this.unb64(bundle.sign_priv) },
                dh: { pub: this.unb64(bundle.dh_pub), priv: this.unb64(bundle.dh_priv) },
            };
            const spk = bundle.spk
                ? {
                      keyId: bundle.spk.key_id,
                      pub: this.unb64(bundle.spk.pub),
                      priv: this.unb64(bundle.spk.priv),
                      signature: this.unb64(bundle.spk.signature),
                  }
                : null;
            return { identity, spk };
        }
    }

    // --------------------------------------------------------------------- //
    // Key stores (same async interface; pick one per environment)           //
    // --------------------------------------------------------------------- //

    /** In-memory key store (tests, ephemeral sessions). */
    class TxwtfE2EEMemoryStore {
        constructor() {
            this._m = new Map();
        }
        async get(key) {
            return this._m.has(key) ? this._m.get(key) : null;
        }
        async set(key, value) {
            this._m.set(key, value);
        }
        async delete(key) {
            this._m.delete(key);
        }
        async keys() {
            return Array.from(this._m.keys());
        }
    }

    /** IndexedDB-backed key store for the browser. */
    class TxwtfE2EEIndexedDBStore {
        constructor(dbName = 'txwtf-e2ee', storeName = 'keys') {
            this.dbName = dbName;
            this.storeName = storeName;
            this._db = null;
        }
        async _open() {
            if (this._db) return this._db;
            this._db = await new Promise((resolve, reject) => {
                const req = indexedDB.open(this.dbName, 1);
                req.onupgradeneeded = () => {
                    const db = req.result;
                    if (!db.objectStoreNames.contains(this.storeName)) {
                        db.createObjectStore(this.storeName);
                    }
                };
                req.onsuccess = () => resolve(req.result);
                req.onerror = () => reject(req.error);
            });
            return this._db;
        }
        async _tx(mode, fn) {
            const db = await this._open();
            return new Promise((resolve, reject) => {
                const tx = db.transaction(this.storeName, mode);
                const store = tx.objectStore(this.storeName);
                const req = fn(store);
                req.onsuccess = () => resolve(req.result);
                req.onerror = () => reject(req.error);
            });
        }
        async get(key) {
            const v = await this._tx('readonly', (s) => s.get(key));
            return v === undefined ? null : v;
        }
        async set(key, value) {
            await this._tx('readwrite', (s) => s.put(value, key));
        }
        async delete(key) {
            await this._tx('readwrite', (s) => s.delete(key));
        }
        async keys() {
            return this._tx('readonly', (s) => s.getAllKeys());
        }
    }

    return { TxwtfE2EE, TxwtfE2EEMemoryStore, TxwtfE2EEIndexedDBStore };
});
