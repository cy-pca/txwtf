/**
 * Background Manager
 * 
 * Manages dynamic backgrounds for the TX.WTF application.
 * Supports three modes:
 * - webgl: Animated 3D backgrounds (earth, etc.)
 * - attachment: Image or video from social media attachments
 * - theme: Simple CSS background using theme colors
 */

// Background types registry - add new WebGL backgrounds here
const WEBGL_BACKGROUNDS = {
    earth: () => import('./backgrounds/earth.js')
};

// Attachment fit modes
const FIT_MODES = {
    fill: 'background-size: 100% 100%;',
    cover: 'background-size: cover; background-position: center;',
    contain: 'background-size: contain; background-position: center; background-repeat: no-repeat;',
    tile: 'background-size: auto; background-repeat: repeat;'
};

/**
 * BackgroundManager class
 */
class BackgroundManager {
    constructor() {
        this.container = null;
        this.currentMode = 'theme';
        this.currentWebGLType = null;
        this.webglInstance = null;
        this.attachmentElement = null;
        this.settings = {
            mode: 'theme',
            webgl: { type: 'earth' },
            attachment: { id: null, fit: 'cover', url: null },
            videos: { ids: [], fit: 'cover', shuffle: true, cycle: false }
        };
        this.initialized = false;
    }

    /**
     * Initialize the background manager
     * @param {HTMLElement} container - The background container element
     * @param {Object} settings - Initial settings
     */
    async init(container, settings = null) {
        this.container = container;
        
        if (settings) {
            this.settings = { ...this.settings, ...settings };
        }

        // Apply initial background
        await this.applyBackground();
        this.initialized = true;
        
        console.log('BackgroundManager initialized with mode:', this.settings.mode);
    }

    /**
     * Update settings and apply background
     * @param {Object} settings - New settings
     */
    async updateSettings(settings) {
        const oldMode = this.settings.mode;
        const oldWebGLType = this.settings.webgl?.type;
        
        this.settings = { ...this.settings, ...settings };

        // Only re-apply if something changed
        if (this.initialized) {
            const modeChanged = oldMode !== this.settings.mode;
            const webglTypeChanged = this.settings.mode === 'webgl' && 
                oldWebGLType !== this.settings.webgl?.type;
            
            if (modeChanged || webglTypeChanged) {
                await this.applyBackground();
            } else if (this.settings.mode === 'attachment') {
                // Just update attachment styling
                this.applyAttachmentBackground();
            } else if (this.settings.mode === 'videos') {
                // Re-pick a random video and re-apply
                this.applyBackground();
            }
        }
    }

    /**
     * Apply the current background based on settings
     */
    async applyBackground() {
        // Clean up current background first
        this.cleanup();

        switch (this.settings.mode) {
            case 'webgl':
                await this.applyWebGLBackground();
                break;
            case 'attachment':
                this.applyAttachmentBackground();
                break;
            case 'videos':
                this.applyVideosBackground();
                break;
            case 'theme':
            default:
                this.applyThemeBackground();
                break;
        }

        this.currentMode = this.settings.mode;
    }

    /**
     * Apply WebGL background
     */
    async applyWebGLBackground() {
        const type = this.settings.webgl?.type || 'earth';
        
        if (!WEBGL_BACKGROUNDS[type]) {
            console.error(`Unknown WebGL background type: ${type}`);
            this.applyThemeBackground();
            return;
        }

        try {
            // Clear container styling
            this.container.style.background = 'transparent';
            this.container.classList.add('webgl-active');

            // Dynamically import the background module
            const module = await WEBGL_BACKGROUNDS[type]();
            
            // Create background instance
            this.webglInstance = new module.EarthBackground(this.container);
            this.webglInstance.init();
            this.currentWebGLType = type;

            console.log(`WebGL background '${type}' applied`);
        } catch (error) {
            console.error(`Failed to load WebGL background '${type}':`, error);
            this.applyThemeBackground();
        }
    }

    /**
     * Apply attachment (image/video) background
     */
    applyAttachmentBackground() {
        const { id, fit, url } = this.settings.attachment || {};

        if (!url && !id) {
            console.warn('No attachment URL or ID provided, falling back to theme');
            this.applyThemeBackground();
            return;
        }

        // Use provided URL or construct from attachment ID
        const attachmentUrl = url || `/social/files/${id}/content`;
        const fitStyle = FIT_MODES[fit] || FIT_MODES.cover;

        // Check if it's a video
        const isVideo = this.isVideoUrl(attachmentUrl);

        if (isVideo) {
            this.applyVideoBackground(attachmentUrl, fit);
        } else {
            // Apply image background
            this.container.style.cssText = `
                background-image: url('${attachmentUrl}');
                ${fitStyle}
            `;
        }

        this.container.classList.remove('webgl-active');
        this.container.classList.add('attachment-active');

        console.log(`Attachment background applied: ${attachmentUrl}`);
    }

    /**
     * Apply videos background from a list of attachment IDs.
     *
     * Two modes, controlled by the admin `cycle` setting:
     *  - cycle off (default): pick ONE random video for this page load and loop
     *    it (original behavior).
     *  - cycle on: play through the pool, advancing to the next video when the
     *    current one ends, reshuffling for a fresh random order each full pass.
     *    A single-video pool just loops.
     */
    applyVideosBackground() {
        const { ids, fit, cycle } = this.settings.videos || {};
        const fitMode = fit || 'cover';

        if (!ids || !ids.length) {
            console.warn('No video IDs provided, falling back to theme');
            this.applyThemeBackground();
            return;
        }

        this.container.classList.remove('webgl-active');
        this.container.classList.add('attachment-active');

        // Cycling needs >1 video and the admin toggle; otherwise fall back to the
        // classic "one random, looped" behavior.
        if (cycle && ids.length > 1) {
            this._videoCycle = {
                order: this._shuffled(ids),
                index: 0,
            };
            const first = this._videoCycle.order[0];
            this.applyVideoBackground(`/social/files/${first}/content`, fitMode, {
                loop: false,
                onEnded: () => this._advanceVideoCycle(),
            });
            console.log(
                `Videos background applied (cycling ${ids.length}): starting ${first}`
            );
        } else {
            this._videoCycle = null;
            const id = ids[Math.floor(Math.random() * ids.length)];
            this.applyVideoBackground(`/social/files/${id}/content`, fitMode, {
                loop: true,
            });
            console.log(`Videos background applied: /social/files/${id}/content`);
        }
    }

    /**
     * Return a shuffled copy of an array (Fisher-Yates).
     */
    _shuffled(arr) {
        const a = arr.slice();
        for (let i = a.length - 1; i > 0; i--) {
            const j = Math.floor(Math.random() * (i + 1));
            [a[i], a[j]] = [a[j], a[i]];
        }
        return a;
    }

    /**
     * Advance the video-cycle to the next clip. Reshuffles at the end of a pass
     * so each pass is a fresh random order. No-ops if the background changed.
     */
    _advanceVideoCycle() {
        const state = this._videoCycle;
        const video = this.attachmentElement;
        // Bail if the background was torn down or swapped since this fired.
        if (!state || !video || this.currentMode !== 'videos') return;

        state.index += 1;
        if (state.index >= state.order.length) {
            // Fresh random order for the next pass; avoid an immediate repeat of
            // the just-played clip when possible.
            const last = state.order[state.order.length - 1];
            let next = this._shuffled(state.order);
            if (next.length > 1 && next[0] === last) {
                [next[0], next[1]] = [next[1], next[0]];
            }
            state.order = next;
            state.index = 0;
        }
        const id = state.order[state.index];
        video.src = `/social/files/${id}/content`;
        video.play().catch(err => {
            console.warn('Video cycle play failed:', err);
        });
    }

    /**
     * Apply a single video background.
     * @param {string} url
     * @param {string} fit - 'fill' | 'contain' | 'cover'
     * @param {Object} [opts]
     * @param {boolean} [opts.loop=true] - loop the single clip
     * @param {Function} [opts.onEnded] - handler for the 'ended' event (cycling)
     */
    applyVideoBackground(url, fit, opts = {}) {
        const { loop = true, onEnded = null } = opts;
        // Create video element
        const video = document.createElement('video');
        video.autoplay = true;
        video.loop = loop;
        video.muted = true;
        video.playsInline = true;
        video.classList.add('background-video');

        // Apply fit mode
        switch (fit) {
            case 'fill':
                video.style.objectFit = 'fill';
                break;
            case 'contain':
                video.style.objectFit = 'contain';
                break;
            case 'cover':
            default:
                video.style.objectFit = 'cover';
                break;
        }

        if (onEnded) {
            video.addEventListener('ended', onEnded);
        }

        video.src = url;
        this.container.appendChild(video);
        this.attachmentElement = video;

        // Start playing
        video.play().catch(err => {
            console.warn('Video autoplay failed:', err);
        });
    }

    /**
     * Apply theme-based CSS background
     */
    applyThemeBackground() {
        this.container.style.cssText = '';
        this.container.classList.remove('webgl-active', 'attachment-active');
        this.container.classList.add('theme-active');
        
        console.log('Theme background applied');
    }

    /**
     * Set background mode
     * @param {string} mode - 'webgl', 'attachment', or 'theme'
     */
    async setMode(mode) {
        if (!['webgl', 'attachment', 'videos', 'theme'].includes(mode)) {
            console.error(`Invalid background mode: ${mode}`);
            return;
        }
        await this.updateSettings({ mode });
    }

    /**
     * Set WebGL background type
     * @param {string} type - WebGL background type (e.g., 'earth')
     */
    async setWebGLType(type) {
        await this.updateSettings({
            mode: 'webgl',
            webgl: { ...this.settings.webgl, type }
        });
    }

    /**
     * Set attachment background
     * @param {number} attachmentId - UserFile ID
     * @param {string} fit - Fit mode: 'fill', 'cover', 'contain', 'tile'
     * @param {string} url - Optional direct URL
     */
    async setAttachment(attachmentId, fit = 'cover', url = null) {
        await this.updateSettings({
            mode: 'attachment',
            attachment: { id: attachmentId, fit, url }
        });
    }

    /**
     * Set attachment fit mode
     * @param {string} fit - Fit mode
     */
    async setAttachmentFit(fit) {
        await this.updateSettings({
            attachment: { ...this.settings.attachment, fit }
        });
    }

    /**
     * Set videos background.
     * @param {number[]} ids - List of UserFile IDs
     * @param {string} fit - Fit mode: 'fill', 'cover', 'contain', 'tile'
     * @param {boolean} [cycle] - if provided, override the cycle setting (cycle
     *   through the pool in-session vs. one random per page load)
     */
    async setVideos(ids, fit = 'cover', cycle = undefined) {
        const videos = { ...this.settings.videos, ids: ids || [], fit };
        if (cycle !== undefined) videos.cycle = !!cycle;
        await this.updateSettings({ mode: 'videos', videos });
    }

    /**
     * Get current settings
     */
    getSettings() {
        return { ...this.settings };
    }

    /**
     * Get available WebGL background types
     */
    getWebGLTypes() {
        return Object.keys(WEBGL_BACKGROUNDS);
    }

    /**
     * Get available fit modes
     */
    getFitModes() {
        return Object.keys(FIT_MODES);
    }

    /**
     * Check if URL is a video
     */
    isVideoUrl(url) {
        const videoExtensions = ['.mp4', '.webm', '.ogg', '.mov'];
        const lowerUrl = url.toLowerCase();
        return videoExtensions.some(ext => lowerUrl.includes(ext));
    }

    /**
     * Cleanup current background
     */
    cleanup() {
        // Stop any in-session video cycling
        this._videoCycle = null;

        // Destroy WebGL instance
        if (this.webglInstance) {
            this.webglInstance.destroy();
            this.webglInstance = null;
            this.currentWebGLType = null;
        }

        // Remove video element
        if (this.attachmentElement) {
            if (this.attachmentElement.parentNode) {
                this.attachmentElement.parentNode.removeChild(this.attachmentElement);
            }
            this.attachmentElement = null;
        }

        // Reset container classes
        if (this.container) {
            this.container.classList.remove('webgl-active', 'attachment-active', 'theme-active');
        }
    }

    /**
     * Destroy the background manager
     */
    destroy() {
        this.cleanup();
        this.container = null;
        this.initialized = false;
        console.log('BackgroundManager destroyed');
    }

    /**
     * Check if WebGL is supported
     */
    static isWebGLSupported() {
        try {
            const canvas = document.createElement('canvas');
            return !!(
                window.WebGLRenderingContext &&
                (canvas.getContext('webgl') || canvas.getContext('experimental-webgl'))
            );
        } catch (e) {
            return false;
        }
    }

    /**
     * Check if device is low power (for performance optimization)
     */
    static isLowPowerDevice() {
        // Check for mobile/tablet
        const isMobile = /Android|webOS|iPhone|iPad|iPod|BlackBerry|IEMobile|Opera Mini/i.test(navigator.userAgent);
        
        // Check for low core count
        const lowCores = navigator.hardwareConcurrency && navigator.hardwareConcurrency <= 2;
        
        // Check for memory constraints (if available)
        const lowMemory = navigator.deviceMemory && navigator.deviceMemory < 4;
        
        return isMobile || lowCores || lowMemory;
    }
}

// Create singleton instance
const backgroundManager = new BackgroundManager();

// Export both the class and singleton
export { BackgroundManager, backgroundManager };
export default backgroundManager;
