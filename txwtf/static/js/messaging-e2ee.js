/**
 * TX.WTF end-to-end-encrypted messaging — high-level browser controller.
 *
 * This is the glue between the low-level crypto library (e2ee.js: TxwtfE2EE,
 * X3DH + Double Ratchet) and the DM UI / API client (api.js). It provides an
 * opt-in, per-conversation encrypted messaging experience: a user turns on the
 * "lock" for a conversation and, from that point forward, messages are sealed
 * client-side and the server only ever stores opaque ciphertext.
 *
 * It also begins the modularization of the (very large) app.js: DM E2EE logic
 * lives here as a self-contained `window.TxwtfMessagingE2EE` controller rather
 * than being piled into app.js.
 *
 * Responsibilities:
 *   - Identity lifecycle: generate an identity + signed prekey + one-time
 *     prekeys on first use, publish the PUBLIC material, and persist the
 *     PRIVATE material locally (IndexedDB in the browser, in-memory in tests).
 *   - Session lifecycle: establish an X3DH session lazily. Whoever sends first
 *     is the initiator (Alice); the peer bootstraps as responder (Bob) from the
 *     X3DH envelope carried on the first inbound message. Ratchet state is
 *     persisted (and advanced) per message.
 *   - Send: seal a message payload and POST it via api.sendEncryptedMessage.
 *   - Receive: open a sealed message, returning the plaintext payload.
 *   - Attachments: helpers to encrypt/upload and fetch/decrypt opaque blobs
 *     (Phase E5 primitives) so media can ride the same channel.
 *
 * The message payload is a small JSON envelope ({v, text, attachments}) so
 * attachments can be added without changing the wire format; the server never
 * sees it — only the sealed ciphertext.
 *
 * NOTE on ordering: the Double Ratchet requires messages to be opened in the
 * order they were sent (it tolerates limited out-of-order delivery, but the
 * responder must bootstrap on the initiator's first message). Callers MUST
 * feed decryptIncoming messages in chronological (ascending id) order per
 * conversation.
 *
 * Store layout. Given `userId`, every entry is namespaced by it
 * (`u:<id>:identity`, `u:<id>:session:<ref>`, `u:<id>:pt:<message id>`), so
 * two accounts signing in on one browser profile never share keys. An
 * unscoped `identity` left by an older client is adopted only by the account
 * whose published keys (GET /e2ee/keys/me) it matches. Without `userId` the
 * unscoped layout is used, as before (tests and libcvc's interop vectors).
 *
 * Tabs. Every seal and open runs under a per-user Web Lock
 * (`txwtf-e2ee:<id>`) and reads its session from the store under that lock,
 * so two tabs never advance the same ratchet from separate copies.
 */

(function (root, factory) {
    const mod = factory(root);
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = mod;
    }
    if (typeof window !== 'undefined') {
        window.TxwtfMessagingE2EE = mod.TxwtfMessagingE2EE;
    }
})(typeof self !== 'undefined' ? self : this, function (root) {
    'use strict';

    const IDENTITY_KEY = 'identity';
    const SESSION_PREFIX = 'session:';
    const PLAINTEXT_PREFIX = 'pt:';
    const DEFAULT_OPK_COUNT = 20;
    const PAYLOAD_VERSION = 1;
    const ALGORITHM = 'dr-v1';
    // Group messaging: one body ciphertext, with the content key wrapped to each
    // recipient through that recipient's pairwise Double Ratchet session.
    const GROUP_ALGORITHM = 'grp-dr-v1';
    const LOCK_PREFIX = 'txwtf-e2ee';

    /**
     * Stand-in for navigator.locks where the Web Locks API is missing (node,
     * jsdom, old browsers): an exclusive lock per name, shared by every
     * controller in this realm. It cannot reach other tabs.
     */
    const localLocks = {
        _tails: new Map(),
        request(name, callback) {
            const prev = this._tails.get(name) || Promise.resolve();
            const run = prev.then(() => callback({ name, mode: 'exclusive' }));
            const tail = run.then(
                () => undefined,
                () => undefined
            );
            this._tails.set(name, tail);
            tail.then(() => {
                if (this._tails.get(name) === tail) this._tails.delete(name);
            });
            return run;
        },
    };

    function defaultLocks() {
        if (
            typeof navigator !== 'undefined' &&
            navigator.locks &&
            typeof navigator.locks.request === 'function'
        ) {
            return navigator.locks;
        }
        return localLocks;
    }

    /**
     * Resolve the crypto library (TxwtfE2EE + stores) from an explicit
     * injection, a CommonJS require (jest/node), or the global scope (browser).
     */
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
            return {
                TxwtfE2EE: root.TxwtfE2EE,
                TxwtfE2EEMemoryStore: root.TxwtfE2EEMemoryStore,
                TxwtfE2EEIndexedDBStore: root.TxwtfE2EEIndexedDBStore,
            };
        }
        throw new Error('TxwtfMessagingE2EE: TxwtfE2EE crypto library not available');
    }

    class MessagingE2EE {
        /**
         * @param {object} opts
         * @param {object} opts.e2ee A ready TxwtfE2EE instance.
         * @param {object} opts.api  A TxwtfApiClient instance.
         * @param {object} opts.store A key store (get/set/delete/keys).
         * @param {number|string} [opts.userId] the signed-in user; scopes the
         *   store entries and the lock to that user.
         * @param {object} [opts.locks] a Web Locks implementation
         *   (navigator.locks by default).
         */
        constructor({ e2ee, api, store, userId, locks }) {
            if (!e2ee) throw new Error('MessagingE2EE requires a TxwtfE2EE instance');
            if (!api) throw new Error('MessagingE2EE requires an API client');
            this.e2ee = e2ee;
            this.api = api;
            this.store = store;
            this.userId = userId != null ? userId : null;
            this._prefix = this.userId != null ? `u:${this.userId}:` : '';
            this._lockName =
                this.userId != null ? `${LOCK_PREFIX}:${this.userId}` : LOCK_PREFIX;
            this._locks = locks || defaultLocks();
            // { identity, spk, opksById }. The keys never change once made;
            // the OPK map is re-read from the store before one is consumed.
            this._identity = null;
            this._identityPromise = null;
        }

        /**
         * Build a controller, awaiting libsodium readiness and picking sensible
         * defaults for the crypto instance and key store.
         *
         * @param {object} opts
         * @param {object} [opts.sodium] libsodium(-sumo) module/instance.
         * @param {object} [opts.e2ee]   ready TxwtfE2EE (skips sodium).
         * @param {object} opts.api      API client.
         * @param {object} [opts.store]  key store (defaults to IndexedDB in the
         *   browser, in-memory otherwise).
         * @param {object} [opts.lib]    { TxwtfE2EE, TxwtfE2EEMemoryStore,
         *   TxwtfE2EEIndexedDBStore } override for tests.
         * @param {number|string} [opts.userId] the signed-in user (see the
         *   constructor).
         * @param {object} [opts.locks]  Web Locks override for tests.
         */
        static async create(opts) {
            const o = opts || {};
            const lib = resolveLib(o.lib);
            const e2ee = o.e2ee || (await lib.TxwtfE2EE.create(o.sodium));
            let store = o.store;
            if (!store) {
                if (typeof indexedDB !== 'undefined' && lib.TxwtfE2EEIndexedDBStore) {
                    store = new lib.TxwtfE2EEIndexedDBStore('txwtf-e2ee', 'messaging');
                } else {
                    store = new lib.TxwtfE2EEMemoryStore();
                }
            }
            return new MessagingE2EE({
                e2ee,
                api: o.api,
                store,
                userId: o.userId,
                locks: o.locks,
            });
        }

        /** Run `fn` holding this user's store lock (exclusive across tabs). */
        _withLock(fn) {
            return this._locks.request(this._lockName, () => fn());
        }

        // ------------------------------------------------------------------ //
        // Identity                                                            //
        // ------------------------------------------------------------------ //

        /**
         * Ensure this device has a published identity + prekeys. Generates and
         * publishes on first use, persisting the private material locally.
         * Idempotent and safe to call concurrently.
         *
         * @param {number} [opkCount] number of one-time prekeys to publish.
         * @returns {Promise<object>} the in-memory identity material.
         */
        async ensureIdentity(opkCount = DEFAULT_OPK_COUNT) {
            if (this._identity) return this._identity;
            if (this._identityPromise) return this._identityPromise;
            this._identityPromise = this._ensureIdentityImpl(opkCount).finally(() => {
                this._identityPromise = null;
            });
            return this._identityPromise;
        }

        async _ensureIdentityImpl(opkCount) {
            // Under the lock, so two tabs never both generate and publish.
            return this._withLock(async () => {
                let stored = await this.store.get(this._identityKey());
                if (!stored && this.userId != null) {
                    stored = await this._adoptUnscopedIdentity();
                }
                if (stored) {
                    this._identity = this._deserializeIdentity(stored);
                    return this._identity;
                }
                const identity = this.e2ee.generateIdentity();
                const spk = this.e2ee.generateSignedPreKey(identity.sign.priv, 1);
                const opks = this.e2ee.generateOneTimePreKeys(1, opkCount);

                // Only PUBLIC key material leaves the device.
                const payload = this.e2ee.buildPublishPayload(identity, spk, opks);
                await this.api.publishE2EEKeys(payload);

                const mem = { identity, spk, opksById: {} };
                for (const k of opks) {
                    mem.opksById[k.keyId] = { pub: k.pub, priv: k.priv };
                }
                await this.store.set(this._identityKey(), this._serializeIdentity(mem));
                this._identity = mem;
                return mem;
            });
        }

        /**
         * Move an unscoped `identity` written by an older client under this
         * user's namespace, with the unscoped sessions and plaintexts, but
         * only if it is the identity the server has published for this user.
         * Anyone else's is left where it is. Called under the lock.
         *
         * @returns {Promise<object|null>} the adopted serialized identity.
         */
        async _adoptUnscopedIdentity() {
            const legacy = await this.store.get(IDENTITY_KEY);
            if (!legacy || typeof this.api.getMyE2EEKeys !== 'function') return null;
            let mine;
            try {
                mine = await this.api.getMyE2EEKeys();
            } catch (e) {
                // 404: this user has published nothing, so it isn't theirs.
                if (e && e.status === 404) return null;
                throw e;
            }
            if (
                !mine ||
                String(mine.user_id) !== String(this.userId) ||
                mine.identity_key_ed25519 !== legacy.sign_pub ||
                mine.identity_key_x25519 !== legacy.dh_pub
            ) {
                return null;
            }
            const keys = (await this.store.keys()).filter(
                (k) =>
                    typeof k === 'string' &&
                    (k.startsWith(SESSION_PREFIX) || k.startsWith(PLAINTEXT_PREFIX))
            );
            for (const k of keys) {
                if ((await this.store.get(this._prefix + k)) == null) {
                    await this.store.set(this._prefix + k, await this.store.get(k));
                }
                await this.store.delete(k);
            }
            // The identity goes last: until it is moved, a retry finds the
            // unscoped one and finishes the move.
            await this.store.set(this._identityKey(), legacy);
            await this.store.delete(IDENTITY_KEY);
            return legacy;
        }

        /** Re-read the identity from the store (call under the lock). */
        async _reloadIdentity() {
            const stored = await this.store.get(this._identityKey());
            if (!stored) throw new Error('E2EE identity missing from the key store');
            this._identity = this._deserializeIdentity(stored);
            return this._identity;
        }

        /** Whether a local identity (private keys) exists on this device. */
        async hasIdentity() {
            if (this._identity) return true;
            return (await this.store.get(this._identityKey())) != null;
        }

        // ------------------------------------------------------------------ //
        // Sessions                                                            //
        // ------------------------------------------------------------------ //

        /** Whether a local ratchet session exists for a conversation. */
        async hasSession(conversationId) {
            return (await this._loadSession(conversationId)) != null;
        }

        /**
         * Turn on encryption for a conversation server-side (marks it encrypted
         * and hides legacy plaintext). The crypto session itself is established
         * lazily on first send/receive.
         *
         * @param {number} conversationId
         */
        async enableConversation(conversationId) {
            await this.ensureIdentity();
            return this.api.encryptConversation(conversationId);
        }

        /**
         * Seal and send a message. Establishes the X3DH session as initiator on
         * first use.
         *
         * @param {number} conversationId
         * @param {object} peer { username, userId } of the other participant.
         * @param {string|object} payload plaintext string, or
         *   { text, attachments } envelope.
         * @param {object} [opts] { price_scrip, expires_in }
         * @returns {Promise<object>} the stored EncryptedMessage (server dict).
         */
        async encryptAndSend(conversationId, peer, payload, opts = {}) {
            await this.ensureIdentity();
            if (!peer || peer.userId == null) {
                throw new Error('encryptAndSend requires peer.userId');
            }

            const plaintext = this._encodePayload(payload);
            const { sess, sealed } = await this._withLock(async () => {
                let sess = await this._loadSession(conversationId);
                if (!sess) {
                    if (!peer.username) {
                        throw new Error(
                            'encryptAndSend requires peer.username to start a session'
                        );
                    }
                    sess = await this._initiateSession(peer.username);
                }
                const sealed = this.e2ee.sealMessage(sess.state, plaintext);
                // sealMessage advanced the sending ratchet; persist it before
                // the lock goes, so no other tab reuses this chain position.
                await this._saveSession(conversationId, sess);
                return { sess, sealed };
            });

            const sendOpts = {
                ciphertext: sealed.ciphertext,
                recipient_keys: [
                    {
                        recipient: peer.userId,
                        wrapped_key: sealed.wrapped_key,
                        header: sealed.header,
                    },
                ],
                algorithm: ALGORITHM,
            };
            // The initiator attaches the X3DH envelope so the peer can bootstrap
            // even if an earlier message was missed; the responder ignores it
            // once its session exists. Harmless once the peer has replied.
            if (sess.role === 'initiator' && !sess.peerReplied) {
                sendOpts.envelope = sess.envelope;
            }
            if (opts.price_scrip != null) sendOpts.price_scrip = opts.price_scrip;
            if (opts.expires_in != null) sendOpts.expires_in = opts.expires_in;

            const res = await this.api.sendEncryptedMessage(conversationId, sendOpts);
            // Cache our own plaintext so we can render it on reload — the server
            // stores no key that lets the sender ratchet-decrypt their own body.
            if (res && res.id != null) {
                await this._cachePlaintext(res.id, this._normalizePayload(payload));
            }
            return res;
        }

        /**
         * Open a sealed inbound message. Bootstraps the responder session from
         * the X3DH envelope on the first message. Returns null for messages that
         * cannot (yet) be decrypted (our own sends, locked/paid, no ciphertext).
         *
         * MUST be called in ascending message order per conversation.
         *
         * @param {number} conversationId
         * @param {object} message server EncryptedMessage dict (ciphertext,
         *   wrapped_key, header, envelope, is_sender, locked).
         * @returns {Promise<object|null>} { text, attachments } or null.
         */
        async decryptIncoming(conversationId, message) {
            await this.ensureIdentity();
            if (!message) return null;
            // Group messages use the per-recipient fan-out format.
            if (message.algorithm === GROUP_ALGORITHM) {
                return this.decryptIncomingGroup(conversationId, message);
            }
            // A previously decrypted message (or our own cached send) — return it
            // without touching the one-shot ratchet again.
            if (message.id != null) {
                const cached = await this._getCachedPlaintext(message.id);
                if (cached) return cached;
            }
            if (message.is_sender) return null;
            if (message.locked || !message.ciphertext || !message.wrapped_key) {
                return null;
            }

            return this._withLock(async () => {
                // Another tab may have opened it while we waited for the lock;
                // its message key is spent, so take its plaintext instead.
                if (message.id != null) {
                    const cached = await this._getCachedPlaintext(message.id);
                    if (cached) return cached;
                }
                let sess = await this._loadSession(conversationId);
                let opkId = null;
                if (!sess) {
                    if (!message.envelope) {
                        throw new Error(
                            'Cannot decrypt: no local session and no X3DH envelope'
                        );
                    }
                    ({ sess, opkId } = await this._respondToEnvelope(
                        message.envelope,
                        message.sender_id
                    ));
                }

                // Throws on a forged or corrupt message; nothing is saved then.
                const plaintext = this.e2ee.openMessage(
                    sess.state,
                    message.ciphertext,
                    message.wrapped_key,
                    message.header
                );
                if (sess.role === 'initiator') sess.peerReplied = true;
                if (opkId != null) await this._consumeOneTimePreKey(opkId);
                // openMessage advanced the receiving ratchet; persist it.
                await this._saveSession(conversationId, sess);
                const payload = this._decodePayload(plaintext);
                if (message.id != null) {
                    await this._cachePlaintext(message.id, payload);
                }
                return payload;
            });
        }

        /**
         * Start a session as the X3DH initiator (Alice) from the peer's
         * published bundle. Not saved: the caller saves it after sealing.
         */
        async _initiateSession(username) {
            const bundle = await this.api.getPreKeyBundle(username);
            const init = this.e2ee.x3dhInitiate(this._identity.identity, bundle);
            const state = this.e2ee.ratchetInitAlice(
                init.sharedKey,
                init.theirRatchetPub
            );
            const envelope = this.e2ee.b64(
                this.e2ee._utf8(JSON.stringify(init.initHeader))
            );
            return { state, role: 'initiator', envelope, peerReplied: false };
        }

        /**
         * Build the responder (Bob) session from an initiator's X3DH envelope.
         * Nothing is saved and no one-time prekey is dropped here: the caller
         * does both only once the first message has opened, so a forged
         * envelope costs nothing. Called under the lock.
         *
         * @param {string} envelopeB64 the X3DH envelope
         * @param {number} senderId the message's sender, whose published
         *   identity the envelope's must be
         * @returns {Promise<{sess:object, opkId:(number|string|null)}>}
         */
        async _respondToEnvelope(envelopeB64, senderId) {
            const initHeader = JSON.parse(
                this.e2ee._fromUtf8(this.e2ee.unb64(envelopeB64))
            );
            await this._checkInitiator(initHeader, senderId);
            // Fresh from the store: another tab may have used an OPK since.
            const mem = await this._reloadIdentity();
            const spk = mem.spk;
            let opkPriv = null;
            let opkId = null;
            if (initHeader.opk_id != null) {
                const opk = mem.opksById[initHeader.opk_id];
                if (opk) {
                    opkPriv = opk.priv;
                    opkId = initHeader.opk_id;
                }
            }
            const resp = this.e2ee.x3dhRespond(mem.identity, spk, opkPriv, initHeader);
            const state = this.e2ee.ratchetInitBob(resp.sharedKey, {
                pub: spk.pub,
                priv: spk.priv,
            });
            return {
                sess: { state, role: 'responder', envelope: null, peerReplied: false },
                opkId,
            };
        }

        /**
         * Refuse an X3DH envelope whose identity keys aren't the sender's
         * published ones (GET /e2ee/keys/identity/{id}, which consumes no
         * prekey). Without it anyone could start a session that the
         * recipient takes to be from the user the message names. Runs when
         * the API client has `getE2EEIdentityKeys` (api.js does; the test
         * stand-ins and libcvc's vector generator don't).
         */
        async _checkInitiator(initHeader, senderId) {
            if (typeof this.api.getE2EEIdentityKeys !== 'function') return;
            if (senderId == null) {
                throw new Error(
                    'Cannot check the X3DH initiator: the message has no sender'
                );
            }
            // A 404 (the sender has published nothing) throws, as it should.
            const keys = await this.api.getE2EEIdentityKeys(senderId);
            if (
                !keys ||
                String(keys.user_id) !== String(senderId) ||
                keys.identity_key_ed25519 !== initHeader.identity_key_ed25519 ||
                keys.identity_key_x25519 !== initHeader.identity_key_x25519
            ) {
                const err = new Error(
                    "X3DH: the initiator's identity isn't the sender's published one"
                );
                err.code = 'E2EEInitiatorMismatch';
                throw err;
            }
        }

        /** Drop a used one-time prekey; it is single-use. Under the lock. */
        async _consumeOneTimePreKey(opkId) {
            const mem = await this._reloadIdentity();
            delete mem.opksById[opkId];
            await this.store.set(this._identityKey(), this._serializeIdentity(mem));
        }

        // ------------------------------------------------------------------ //
        // Group messaging (per-recipient Double Ratchet fan-out)              //
        // ------------------------------------------------------------------ //

        /**
         * Seal and send a message to a private group. The body is encrypted
         * once; the content key is wrapped to each member through that member's
         * pairwise Double Ratchet session (established lazily via X3DH on first
         * use). This reuses the same forward-secret ratchet as 1:1 and produces
         * the per-recipient {wrapped_key, header} rows the server expects.
         *
         * @param {number} conversationId
         * @param {Array<{userId:number, username?:string}>} members the OTHER
         *   active participants (exclude the sender).
         * @param {string|object} payload plaintext or { text, attachments }.
         * @param {object} [opts] { price_scrip, expires_in }
         * @returns {Promise<object>} the stored EncryptedMessage (server dict).
         */
        async encryptAndSendGroup(conversationId, members, payload, opts = {}) {
            await this.ensureIdentity();
            if (!Array.isArray(members) || members.length === 0) {
                throw new Error('encryptAndSendGroup requires at least one recipient');
            }

            const plaintext = this._encodePayload(payload);
            const { body, ckB64 } = this.e2ee.encryptGroupBody(plaintext);

            const recipientKeys = await this._withLock(async () => {
                const out = [];
                for (const m of members) {
                    if (!m || m.userId == null) {
                        throw new Error('group recipient requires userId');
                    }
                    const ref = `${conversationId}:${m.userId}`;
                    let sess = await this._loadSession(ref);
                    if (!sess) {
                        if (!m.username) {
                            throw new Error(
                                'group recipient requires username to start a session'
                            );
                        }
                        sess = await this._initiateSession(m.username);
                    }
                    const wrap = this.e2ee.wrapGroupKey(sess.state, ckB64, body);
                    await this._saveSession(ref, sess);

                    // The initiator carries the per-recipient X3DH envelope
                    // inside that recipient's opaque header until the peer has
                    // replied, so each member can bootstrap their own pairwise
                    // session.
                    const groupHeader = {
                        h: wrap.header,
                        x3dh:
                            sess.role === 'initiator' && !sess.peerReplied
                                ? sess.envelope
                                : null,
                    };
                    out.push({
                        recipient: m.userId,
                        wrapped_key: wrap.wrapped_key,
                        header: this.e2ee.b64(
                            this.e2ee._utf8(JSON.stringify(groupHeader))
                        ),
                    });
                }
                return out;
            });

            const sendOpts = {
                ciphertext: body,
                recipient_keys: recipientKeys,
                algorithm: GROUP_ALGORITHM,
            };
            if (opts.price_scrip != null) sendOpts.price_scrip = opts.price_scrip;
            if (opts.expires_in != null) sendOpts.expires_in = opts.expires_in;

            const res = await this.api.sendEncryptedMessage(conversationId, sendOpts);
            if (res && res.id != null) {
                await this._cachePlaintext(res.id, this._normalizePayload(payload));
            }
            return res;
        }

        /**
         * Open a sealed inbound GROUP message. Bootstraps the pairwise session
         * with the sender from the X3DH envelope carried in the header on first
         * contact. MUST be called in ascending message order per conversation.
         *
         * @param {number} conversationId
         * @param {object} message server EncryptedMessage dict.
         * @returns {Promise<object|null>} { text, attachments } or null.
         */
        async decryptIncomingGroup(conversationId, message) {
            await this.ensureIdentity();
            if (!message) return null;
            if (message.id != null) {
                const cached = await this._getCachedPlaintext(message.id);
                if (cached) return cached;
            }
            if (message.is_sender) return null;
            if (
                message.locked ||
                !message.ciphertext ||
                !message.wrapped_key ||
                !message.header
            ) {
                return null;
            }

            const senderId = message.sender_id;
            const ref = `${conversationId}:${senderId}`;
            const groupHeader = JSON.parse(
                this.e2ee._fromUtf8(this.e2ee.unb64(message.header))
            );
            const innerHeaderB64 = groupHeader.h;
            const x3dhEnvelope = groupHeader.x3dh || null;

            return this._withLock(async () => {
                if (message.id != null) {
                    const cached = await this._getCachedPlaintext(message.id);
                    if (cached) return cached;
                }
                let sess = await this._loadSession(ref);
                let opkId = null;
                if (!sess) {
                    if (!x3dhEnvelope) {
                        throw new Error(
                            'Cannot decrypt group message: no session and no X3DH envelope'
                        );
                    }
                    ({ sess, opkId } = await this._respondToEnvelope(
                        x3dhEnvelope,
                        senderId
                    ));
                }

                const ckB64 = this.e2ee.unwrapGroupKey(
                    sess.state,
                    message.ciphertext,
                    message.wrapped_key,
                    innerHeaderB64
                );
                const plaintext = this.e2ee.decryptGroupBody(message.ciphertext, ckB64);
                if (sess.role === 'initiator') sess.peerReplied = true;
                if (opkId != null) await this._consumeOneTimePreKey(opkId);
                await this._saveSession(ref, sess);

                const payload = this._decodePayload(plaintext);
                if (message.id != null) {
                    await this._cachePlaintext(message.id, payload);
                }
                return payload;
            });
        }

        /** Forget the local session for a conversation (e.g. on reset). */
        async resetSession(conversationId) {
            await this._withLock(() =>
                this.store.delete(this._sessionKey(conversationId))
            );
        }

        // ------------------------------------------------------------------ //
        // Attachments (Phase E5 primitives)                                   //
        // ------------------------------------------------------------------ //

        /**
         * Encrypt and upload an attachment. Returns the metadata a sender embeds
         * in the (encrypted) message payload so the recipient can fetch and
         * decrypt it. The file key never touches the server.
         *
         * @param {Uint8Array} bytes raw file bytes.
         * @param {object} [opts] { filename }.
         * @returns {Promise<object>} { id, url, keyB64, nonceB64, algorithm,
         *   filename, size }.
         */
        async uploadEncryptedAttachment(bytes, opts = {}) {
            const enc = this.e2ee.encryptAttachment(bytes);
            const res = await this.api.uploadEncryptedFile(enc.ciphertext, {
                algorithm: enc.algorithm,
                nonce: enc.nonceB64,
                filename: opts.filename || 'attachment.enc',
            });
            return {
                id: res.id,
                url: res.url,
                keyB64: enc.keyB64,
                nonceB64: enc.nonceB64,
                algorithm: enc.algorithm,
                filename: opts.filename || null,
                size: bytes.length,
            };
        }

        /**
         * Fetch and decrypt a previously uploaded encrypted attachment.
         *
         * @param {object} att { url, keyB64, nonceB64 } from the message payload.
         * @returns {Promise<Uint8Array>} the decrypted bytes.
         */
        async fetchAndDecryptAttachment(att) {
            const cipher = await this.api.fetchEncryptedFileBytes(att.url);
            return this.e2ee.decryptAttachment(cipher, att.keyB64, att.nonceB64);
        }

        // ------------------------------------------------------------------ //
        // Payload envelope                                                    //
        // ------------------------------------------------------------------ //

        _encodePayload(payload) {
            let env;
            if (typeof payload === 'string') {
                env = { v: PAYLOAD_VERSION, text: payload, attachments: [] };
            } else {
                env = {
                    v: PAYLOAD_VERSION,
                    text: (payload && payload.text) || '',
                    attachments: (payload && payload.attachments) || [],
                };
            }
            return JSON.stringify(env);
        }

        _normalizePayload(payload) {
            if (typeof payload === 'string') {
                return { text: payload, attachments: [] };
            }
            return {
                text: (payload && payload.text) || '',
                attachments: (payload && payload.attachments) || [],
            };
        }

        _decodePayload(plaintext) {
            try {
                const env = JSON.parse(plaintext);
                if (env && typeof env === 'object' && 'text' in env) {
                    return {
                        text: env.text || '',
                        attachments: env.attachments || [],
                    };
                }
            } catch (e) {
                /* legacy / plain string body */
            }
            return { text: plaintext, attachments: [] };
        }

        // ------------------------------------------------------------------ //
        // Persistence helpers                                                 //
        // ------------------------------------------------------------------ //

        _identityKey() {
            return this._prefix + IDENTITY_KEY;
        }

        _sessionKey(conversationId) {
            return this._prefix + SESSION_PREFIX + conversationId;
        }

        _plaintextKey(messageId) {
            return this._prefix + PLAINTEXT_PREFIX + messageId;
        }

        async _cachePlaintext(messageId, payload) {
            try {
                await this.store.set(this._plaintextKey(messageId), payload);
            } catch (e) {
                /* cache is best-effort */
            }
        }

        async _getCachedPlaintext(messageId) {
            try {
                return await this.store.get(this._plaintextKey(messageId));
            } catch (e) {
                return null;
            }
        }

        // Sessions are always read from the store, never from a per-tab cache:
        // under the lock that is the only copy another tab can't have moved on.
        async _loadSession(conversationId) {
            const raw = await this.store.get(this._sessionKey(conversationId));
            if (!raw) return null;
            return this._deserializeSession(raw);
        }

        async _saveSession(conversationId, sess) {
            await this.store.set(
                this._sessionKey(conversationId),
                this._serializeSession(sess)
            );
        }

        _serializeIdentity(mem) {
            const b64 = (b) => this.e2ee.b64(b);
            const opks = {};
            for (const id of Object.keys(mem.opksById)) {
                const k = mem.opksById[id];
                opks[id] = { pub: b64(k.pub), priv: b64(k.priv) };
            }
            return {
                v: 1,
                registration_id: mem.identity.registrationId,
                sign_pub: b64(mem.identity.sign.pub),
                sign_priv: b64(mem.identity.sign.priv),
                dh_pub: b64(mem.identity.dh.pub),
                dh_priv: b64(mem.identity.dh.priv),
                spk: {
                    key_id: mem.spk.keyId,
                    pub: b64(mem.spk.pub),
                    priv: b64(mem.spk.priv),
                    signature: b64(mem.spk.signature),
                },
                opks,
            };
        }

        _deserializeIdentity(raw) {
            const un = (s) => this.e2ee.unb64(s);
            const opksById = {};
            const opks = raw.opks || {};
            for (const id of Object.keys(opks)) {
                opksById[id] = { pub: un(opks[id].pub), priv: un(opks[id].priv) };
            }
            return {
                identity: {
                    registrationId: raw.registration_id,
                    sign: { pub: un(raw.sign_pub), priv: un(raw.sign_priv) },
                    dh: { pub: un(raw.dh_pub), priv: un(raw.dh_priv) },
                },
                spk: {
                    keyId: raw.spk.key_id,
                    pub: un(raw.spk.pub),
                    priv: un(raw.spk.priv),
                    signature: un(raw.spk.signature),
                },
                opksById,
            };
        }

        _serializeSession(sess) {
            return {
                v: 1,
                role: sess.role,
                envelope: sess.envelope || null,
                peerReplied: !!sess.peerReplied,
                state: this._serializeState(sess.state),
            };
        }

        _deserializeSession(raw) {
            return {
                role: raw.role,
                envelope: raw.envelope || null,
                peerReplied: !!raw.peerReplied,
                state: this._deserializeState(raw.state),
            };
        }

        _serializeState(st) {
            const b64 = (b) => this.e2ee.b64(b);
            const skipped = {};
            for (const key of Object.keys(st.skipped || {})) {
                skipped[key] = b64(st.skipped[key]);
            }
            return {
                DHs: { pub: b64(st.DHs.pub), priv: b64(st.DHs.priv) },
                DHr: st.DHr ? b64(st.DHr) : null,
                RK: b64(st.RK),
                CKs: st.CKs ? b64(st.CKs) : null,
                CKr: st.CKr ? b64(st.CKr) : null,
                Ns: st.Ns,
                Nr: st.Nr,
                PN: st.PN,
                skipped,
            };
        }

        _deserializeState(raw) {
            const un = (s) => this.e2ee.unb64(s);
            const skipped = {};
            for (const key of Object.keys(raw.skipped || {})) {
                skipped[key] = un(raw.skipped[key]);
            }
            return {
                DHs: { pub: un(raw.DHs.pub), priv: un(raw.DHs.priv) },
                DHr: raw.DHr ? un(raw.DHr) : null,
                RK: un(raw.RK),
                CKs: raw.CKs ? un(raw.CKs) : null,
                CKr: raw.CKr ? un(raw.CKr) : null,
                Ns: raw.Ns,
                Nr: raw.Nr,
                PN: raw.PN,
                skipped,
            };
        }
    }

    return { TxwtfMessagingE2EE: MessagingE2EE };
});
