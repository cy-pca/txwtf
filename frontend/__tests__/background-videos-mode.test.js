/**
 * Tests for the `videos` SPA background mode.
 *
 * In `videos` mode the background manager picks ONE random video from a list of
 * social-file attachment IDs on each page load and plays it looping/muted. The
 * video URL is built as `/api/v1/social/files/<id>/content`.
 *
 * background-manager.js is pure ESM with no Babel transform in this test lane,
 * so (as in animated-profile-media.test.js) we do NOT require() it. Instead we
 * mirror the small pick-random + <video> injection + cleanup logic from
 * BackgroundManager.applyVideosBackground()/applyVideoBackground()/cleanup().
 */

// Mirror of BackgroundManager.applyVideoBackground (background-manager.js)
function applyVideoBackground(container, url, fit) {
    const video = document.createElement('video');
    video.autoplay = true;
    video.loop = true;
    video.muted = true;
    video.playsInline = true;
    video.classList.add('background-video');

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

    video.src = url;
    container.appendChild(video);
    return video;
}

// Mirror of BackgroundManager.applyVideosBackground (background-manager.js):
// pick one random video per page load (no ended-rotation) and inject it.
function applyVideosBackground(container, videos) {
    const { ids, fit } = videos || {};

    if (!ids || !ids.length) {
        // theme fallback: no video, container marked theme-active
        container.classList.remove('webgl-active', 'attachment-active');
        container.classList.add('theme-active');
        return null;
    }

    const id = ids[Math.floor(Math.random() * ids.length)];
    const url = `/api/v1/social/files/${id}/content`;
    const video = applyVideoBackground(container, url, fit || 'cover');

    container.classList.remove('webgl-active', 'theme-active');
    container.classList.add('attachment-active');
    return video;
}

// Mirror of the relevant part of BackgroundManager.cleanup()
function cleanupVideo(container, video) {
    if (video && video.parentNode) {
        video.parentNode.removeChild(video);
    }
    if (container) {
        container.classList.remove('webgl-active', 'attachment-active', 'theme-active');
    }
}

describe('videos background mode: random pick', () => {
    afterEach(() => {
        if (Math.random.mockRestore) Math.random.mockRestore();
    });

    test('Math.random=0 selects the first id', () => {
        jest.spyOn(Math, 'random').mockReturnValue(0);
        const container = document.createElement('div');
        const video = applyVideosBackground(container, { ids: [2, 3, 4], fit: 'cover' });
        expect(video).toBeTruthy();
        expect(video.src).toContain('/api/v1/social/files/2/content');
    });

    test('Math.random=0.999 selects the last id', () => {
        jest.spyOn(Math, 'random').mockReturnValue(0.999);
        const container = document.createElement('div');
        const video = applyVideosBackground(container, { ids: [2, 3, 4], fit: 'cover' });
        expect(video.src).toContain('/api/v1/social/files/4/content');
    });

    test('builds the /api/v1/social/files/<id>/content URL', () => {
        jest.spyOn(Math, 'random').mockReturnValue(0.5); // -> index 1 of [2,3,4] = 3
        const container = document.createElement('div');
        const video = applyVideosBackground(container, { ids: [2, 3, 4] });
        expect(video.src).toBe(`http://localhost/api/v1/social/files/3/content`);
    });
});

describe('videos background mode: injected <video> attributes', () => {
    test('video is looping, muted, autoplay, inline and has no controls', () => {
        jest.spyOn(Math, 'random').mockReturnValue(0);
        const container = document.createElement('div');
        const video = applyVideosBackground(container, { ids: [7], fit: 'cover' });
        expect(video.loop).toBe(true);
        expect(video.muted).toBe(true);
        expect(video.autoplay).toBe(true);
        expect(video.playsInline).toBe(true);
        expect(video.hasAttribute('controls')).toBe(false);
        expect(container.querySelector('video.background-video')).toBe(video);
        expect(container.classList.contains('attachment-active')).toBe(true);
        Math.random.mockRestore();
    });

    test('fit maps to video.style.objectFit', () => {
        jest.spyOn(Math, 'random').mockReturnValue(0);
        const cover = document.createElement('div');
        expect(applyVideosBackground(cover, { ids: [1], fit: 'cover' }).style.objectFit).toBe('cover');
        const contain = document.createElement('div');
        expect(applyVideosBackground(contain, { ids: [1], fit: 'contain' }).style.objectFit).toBe('contain');
        const fill = document.createElement('div');
        expect(applyVideosBackground(fill, { ids: [1], fit: 'fill' }).style.objectFit).toBe('fill');
        // unknown/missing fit falls back to cover
        const dflt = document.createElement('div');
        expect(applyVideosBackground(dflt, { ids: [1] }).style.objectFit).toBe('cover');
        Math.random.mockRestore();
    });
});

describe('videos background mode: empty list + cleanup', () => {
    test('empty ids injects no video and falls back to theme', () => {
        const container = document.createElement('div');
        const video = applyVideosBackground(container, { ids: [], fit: 'cover' });
        expect(video).toBeNull();
        expect(container.querySelector('video')).toBeNull();
        expect(container.classList.contains('theme-active')).toBe(true);
        expect(container.classList.contains('attachment-active')).toBe(false);
    });

    test('cleanup removes the injected video element', () => {
        jest.spyOn(Math, 'random').mockReturnValue(0);
        const container = document.createElement('div');
        const video = applyVideosBackground(container, { ids: [2, 3], fit: 'cover' });
        expect(container.querySelector('video')).toBeTruthy();
        cleanupVideo(container, video);
        expect(container.querySelector('video')).toBeNull();
        expect(container.classList.contains('attachment-active')).toBe(false);
        Math.random.mockRestore();
    });
});
