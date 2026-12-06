/**
 * TxWTF WebSocket Client
 * 
 * Real-time event streaming client for browser applications.
 * Provides automatic reconnection, event dispatching, and channel subscriptions.
 * 
 * Usage:
 *   const ws = new TxwtfWebSocket(api);
 *   await ws.connect(['events.user', 'events.market']);
 *   
 *   ws.on('user.login', (event) => {
 *     console.log('User logged in:', event);
 *   });
 *   
 *   ws.onChannel('events.market.prices', (event) => {
 *     updatePriceDisplay(event);
 *   });
 *
 * Authentication: when the API has a session token, every connect (and
 * every reconnect) first gets a single-use ticket from POST /ws/ticket and
 * puts the ticket, not the JWT, in the socket URL. Tickets last 30 seconds
 * and work once, so they are never reused. See docs/MESSAGING.md,
 * "Authenticating a socket".
 */

// Close code the server uses for a refused ticket (used, expired, or its
// session revoked). The fix is a new ticket, not a network-error backoff.
const WS_CLOSE_TICKET_REFUSED = 4001;

/**
 * Replace ticket= and token= values, so a URL never reaches a log or an
 * error message with a credential in it.
 * @param {string} text
 * @returns {string}
 */
function redactWsCredentials(text) {
    return String(text).replace(/\b(ticket|token)=[^&\s'"]*/g, '$1=[redacted]');
}

class TxwtfWebSocket {
    /**
     * Create a new WebSocket client.
     * @param {Object} api - The TxwtfAPI instance (must have baseUrl, token
     *     and request())
     */
    constructor(api) {
        this.api = api;
        this.ws = null;
        this.reconnectAttempts = 0;
        this.maxReconnectAttempts = 5;
        this.reconnectDelay = 1000;
        // Refused tickets retried at once, before falling back to backoff.
        this.maxTicketRetries = 3;
        this._ticketRetries = 0;
        // Bumped by every connect() and disconnect(), so a ticket that
        // arrives after either doesn't open a stale socket.
        this._connectGen = 0;
        this.listeners = new Map();  // event_type -> Set<callback>
        this.channelListeners = new Map();  // channel -> Set<callback>
        this.connected = false;
        this._channels = [];
        this._pingInterval = null;
        this._lastPong = null;
    }

    /**
     * Get WebSocket URL from API base URL.
     * Converts http(s) to ws(s).
     * @returns {string} WebSocket base URL
     */
    getWsUrl() {
        // config.json's ws_base, when set, names the WebSocket origin.
        if (this.api.wsBase) {
            return this.api.wsBase;
        }
        const base = this.api.baseUrl;
        // If baseUrl is empty, derive from current page location
        if (!base) {
            const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
            return `${protocol}//${window.location.host}`;
        }
        if (base.startsWith('https://')) {
            return base.replace('https://', 'wss://');
        }
        return base.replace('http://', 'ws://');
    }

    /**
     * Get a single-use ticket for the next handshake.
     * @returns {Promise<string>} The ticket
     * @private
     */
    async _fetchTicket() {
        const response = await this.api.request('POST', '/ws/ticket', {});
        if (!response || typeof response.ticket !== 'string' || !response.ticket) {
            throw new Error('No ticket in the /ws/ticket response');
        }
        return response.ticket;
    }

    /**
     * Connect to WebSocket server.
     * @param {string[]} channels - Channels to subscribe to
     * @returns {Promise<Object>} Connection confirmation message
     */
    async connect(channels = ['events.public', 'events.market.prices']) {
        this._channels = channels;
        const gen = ++this._connectGen;

        // Anonymous sockets need no ticket.
        let ticket = null;
        if (this.api.token) {
            try {
                ticket = await this._fetchTicket();
            } catch (e) {
                // Like a socket that never opened: retry with backoff. A 401
                // has cleared the API's token, so the retry is anonymous.
                if (gen === this._connectGen) {
                    this.handleReconnect();
                }
                throw new Error(`Failed to get a WebSocket ticket: ${e.message}`);
            }
            if (gen !== this._connectGen) {
                throw new Error('WebSocket connect superseded');
            }
        }

        return new Promise((resolve, reject) => {
            const wsUrl = this.getWsUrl();
            const channelStr = channels.join(',');
            let url = `${wsUrl}/ws/events?channels=${encodeURIComponent(channelStr)}`;
            
            if (ticket) {
                url += `&ticket=${encodeURIComponent(ticket)}`;
            }
            
            try {
                this.ws = new WebSocket(url);
            } catch (e) {
                // Some browsers quote the URL in this message.
                reject(new Error(`Failed to create WebSocket: ${redactWsCredentials(e.message)}`));
                return;
            }
            
            const connectionTimeout = setTimeout(() => {
                if (!this.connected) {
                    this.ws.close();
                    reject(new Error('Connection timeout'));
                }
            }, 10000);
            
            this.ws.onopen = () => {
                console.log('[TxwtfWebSocket] Connected');
            };
            
            this.ws.onmessage = (event) => {
                let data;
                try {
                    data = JSON.parse(event.data);
                } catch (e) {
                    console.error('[TxwtfWebSocket] Failed to parse message:', e);
                    return;
                }
                
                if (data.type === 'connected') {
                    clearTimeout(connectionTimeout);
                    // Reset here, not on open: the server accepts a refused
                    // ticket's socket before closing it.
                    this.reconnectAttempts = 0;
                    this._ticketRetries = 0;
                    this.connected = true;
                    this._startPing();
                    resolve(data);
                    return;
                }
                
                if (data.type === 'pong') {
                    this._lastPong = Date.now();
                    return;
                }
                
                // The server dropped a channel (e.g. traffic.live once the
                // permission is gone): don't ask for it again on reconnect.
                if (data.type === 'unsubscribed' && data.channel) {
                    this._channels = this._channels.filter(c => c !== data.channel);
                }
                
                // Dispatch to listeners
                this.dispatch(data);
            };
            
            this.ws.onclose = (event) => {
                console.log('[TxwtfWebSocket] Closed:', event.code, event.reason);
                clearTimeout(connectionTimeout);
                this._stopPing();
                this.connected = false;
                
                // Dispatch disconnect event
                this.dispatch({
                    event_type: 'websocket.disconnected',
                    category: 'system',
                    channel: 'system',
                    data: { code: event.code, reason: event.reason }
                });
                
                // A refused ticket: get a new one and reconnect at once. The
                // pending connect() settles with the retry's result. The
                // generation check skips this after disconnect().
                if (event.code === WS_CLOSE_TICKET_REFUSED && ticket
                        && gen === this._connectGen
                        && this._ticketRetries < this.maxTicketRetries) {
                    this._ticketRetries++;
                    console.log(`[TxwtfWebSocket] Ticket refused; reconnecting with a new one (${this._ticketRetries}/${this.maxTicketRetries})`);
                    const retry = this.connect(this._channels);
                    retry.catch(e => {
                        console.error('[TxwtfWebSocket] Reconnect failed:', e);
                    });
                    resolve(retry);
                    return;
                }
                
                // No-op if the socket already connected or errored.
                reject(new Error(`WebSocket closed before connecting (code ${event.code})`));
                this.handleReconnect();
            };
            
            this.ws.onerror = (error) => {
                // Not the event itself: its target.url holds the ticket.
                console.error('[TxwtfWebSocket] Error:', error && error.type);
                clearTimeout(connectionTimeout);
                if (!this.connected) {
                    reject(new Error('WebSocket connection failed'));
                }
            };
        });
    }

    /**
     * Disconnect from WebSocket server.
     * Prevents automatic reconnection.
     */
    disconnect() {
        this.maxReconnectAttempts = 0;  // Prevent reconnect
        this._connectGen++;  // Drop a connect() still waiting for its ticket
        this._stopPing();
        if (this.ws) {
            this.ws.close(1000, 'Client disconnect');
            this.ws = null;
        }
        this.connected = false;
    }

    /**
     * Handle automatic reconnection with exponential backoff.
     * @private
     */
    handleReconnect() {
        if (this.reconnectAttempts < this.maxReconnectAttempts) {
            this.reconnectAttempts++;
            const delay = this.reconnectDelay * Math.pow(2, this.reconnectAttempts - 1);
            console.log(`[TxwtfWebSocket] Reconnecting in ${delay}ms (attempt ${this.reconnectAttempts}/${this.maxReconnectAttempts})`);
            
            // Dispatch reconnecting event
            this.dispatch({
                event_type: 'websocket.reconnecting',
                category: 'system',
                channel: 'system',
                data: { attempt: this.reconnectAttempts, delay }
            });
            
            setTimeout(() => {
                this.connect(this._channels).catch(e => {
                    console.error('[TxwtfWebSocket] Reconnect failed:', e);
                });
            }, delay);
        } else if (this.reconnectAttempts >= this.maxReconnectAttempts && this.maxReconnectAttempts > 0) {
            // Dispatch max reconnects reached
            this.dispatch({
                event_type: 'websocket.reconnect_failed',
                category: 'system',
                channel: 'system',
                data: { attempts: this.reconnectAttempts }
            });
        }
    }

    /**
     * Dispatch event to all matching listeners.
     * @param {Object} event - Event object with event_type, category, channel, data
     * @private
     */
    dispatch(event) {
        // Bus events carry event_type; server messages such as traffic.live
        // only a type.
        const eventType = event.event_type || event.type || '';
        const category = event.category || '';
        const channel = event.channel || '';
        
        // Dispatch to event type listeners
        this._dispatchToSet(this.listeners.get(eventType), event);
        
        // Dispatch to category listeners
        if (category && category !== eventType) {
            this._dispatchToSet(this.listeners.get(category), event);
        }
        
        // Dispatch to channel listeners (exact match)
        this._dispatchToSet(this.channelListeners.get(channel), event);
        
        // Dispatch to parent channel listeners (hierarchical)
        const parts = channel.split('.');
        for (let i = parts.length - 1; i > 0; i--) {
            const parentChannel = parts.slice(0, i).join('.');
            this._dispatchToSet(this.channelListeners.get(parentChannel), event);
        }
        
        // Dispatch to wildcard listeners
        this._dispatchToSet(this.listeners.get('*'), event);
    }

    /**
     * Dispatch event to a set of callbacks.
     * @param {Set<Function>} callbacks - Set of callback functions
     * @param {Object} event - Event to dispatch
     * @private
     */
    _dispatchToSet(callbacks, event) {
        if (callbacks) {
            callbacks.forEach(callback => {
                try {
                    callback(event);
                } catch (e) {
                    console.error('[TxwtfWebSocket] Error in event listener:', e);
                }
            });
        }
    }

    /**
     * Add event listener for a specific event type.
     * @param {string} eventType - Event type, category, or '*' for all
     * @param {Function} callback - Callback function
     */
    on(eventType, callback) {
        if (!this.listeners.has(eventType)) {
            this.listeners.set(eventType, new Set());
        }
        this.listeners.get(eventType).add(callback);
    }

    /**
     * Remove event listener.
     * @param {string} eventType - Event type
     * @param {Function} callback - Callback to remove
     */
    off(eventType, callback) {
        const listeners = this.listeners.get(eventType);
        if (listeners) {
            listeners.delete(callback);
        }
    }

    /**
     * Add channel listener.
     * @param {string} channel - Channel to listen on (e.g., 'events.user.123')
     * @param {Function} callback - Callback function
     */
    onChannel(channel, callback) {
        if (!this.channelListeners.has(channel)) {
            this.channelListeners.set(channel, new Set());
        }
        this.channelListeners.get(channel).add(callback);
    }

    /**
     * Remove channel listener.
     * @param {string} channel - Channel
     * @param {Function} callback - Callback to remove
     */
    offChannel(channel, callback) {
        const listeners = this.channelListeners.get(channel);
        if (listeners) {
            listeners.delete(callback);
        }
    }

    /**
     * Subscribe to a channel on the open socket, and on every reconnect.
     * Without an open socket it is only remembered for the next connect.
     * @param {string} channel - Channel, e.g. 'traffic.live'
     */
    subscribe(channel) {
        if (!this._channels.includes(channel)) {
            this._channels = [...this._channels, channel];
        }
        this._sendMessage({ type: 'subscribe', channel });
    }

    /**
     * Unsubscribe from a channel, now and on later reconnects.
     * @param {string} channel - Channel
     */
    unsubscribe(channel) {
        this._channels = this._channels.filter(c => c !== channel);
        this._sendMessage({ type: 'unsubscribe', channel });
    }

    /**
     * Send a message if the socket is open.
     * @param {Object} message - Message object
     * @returns {boolean} Whether it was sent
     * @private
     */
    _sendMessage(message) {
        if (this.ws && this.connected && this.ws.readyState === WebSocket.OPEN) {
            this.ws.send(JSON.stringify(message));
            return true;
        }
        return false;
    }

    /**
     * Send ping to server.
     * Used for keepalive.
     */
    ping() {
        if (this.ws && this.connected && this.ws.readyState === WebSocket.OPEN) {
            this.ws.send(JSON.stringify({ type: 'ping' }));
        }
    }

    /**
     * Start periodic ping.
     * @private
     */
    _startPing() {
        this._stopPing();
        this._pingInterval = setInterval(() => {
            this.ping();
        }, 30000);  // Ping every 30 seconds
    }

    /**
     * Stop periodic ping.
     * @private
     */
    _stopPing() {
        if (this._pingInterval) {
            clearInterval(this._pingInterval);
            this._pingInterval = null;
        }
    }

    /**
     * Check if WebSocket is connected.
     * @returns {boolean} Connection status
     */
    isConnected() {
        return this.connected && this.ws && this.ws.readyState === WebSocket.OPEN;
    }
}

// Export for module environments
if (typeof module !== 'undefined' && module.exports) {
    module.exports = TxwtfWebSocket;
}

// Also attach to window for non-module environments
if (typeof window !== 'undefined') {
    window.TxwtfWebSocket = TxwtfWebSocket;
}
