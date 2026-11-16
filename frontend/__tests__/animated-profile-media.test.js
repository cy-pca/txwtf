/**
 * Tests for #373: animated profile media support.
 *
 * Profile avatars and the header/card/profile backgrounds may be animated
 * GIFs or videos (mp4/webm). GIFs animate natively as <img>/CSS background,
 * but videos must render via a muted, looping, controls-free <video>.
 *
 * These tests mirror the helper functions in txwtf/static/js/app.js
 * (isVideoMediaUrl, applyBackgroundMedia, applyAvatarMedia) and assert the
 * video vs image rendering decisions and attributes.
 */

function isVideoMediaUrl(url) {
    if (!url || typeof url !== 'string') return false;
    return /\.(mp4|webm|mov|m4v)(\?|#|$)/i.test(url);
}

function createBackgroundVideo(url) {
    const video = document.createElement('video');
    video.className = 'bg-media-video';
    video.src = url;
    video.autoplay = true;
    video.loop = true;
    video.muted = true;
    video.defaultMuted = true;
    video.playsInline = true;
    video.setAttribute('muted', '');
    video.setAttribute('playsinline', '');
    video.setAttribute('disablepictureinpicture', '');
    return video;
}

function applyBackgroundMedia(containerEl, url, opts = {}) {
    if (!containerEl) return;
    const { gradient = '', emptyColor = '' } = opts;
    const prevVideo = containerEl.querySelector(':scope > video.bg-media-video');
    const prevOverlay = containerEl.querySelector(':scope > .bg-media-overlay');
    if (prevVideo) prevVideo.remove();
    if (prevOverlay) prevOverlay.remove();

    if (url && isVideoMediaUrl(url)) {
        containerEl.classList.add('has-bg-media');
        containerEl.style.backgroundImage = '';
        containerEl.style.backgroundColor = '';
        const video = createBackgroundVideo(url);
        containerEl.insertBefore(video, containerEl.firstChild);
        if (gradient) {
            const overlay = document.createElement('div');
            overlay.className = 'bg-media-overlay';
            overlay.style.background = gradient;
            containerEl.insertBefore(overlay, video.nextSibling);
        }
    } else if (url) {
        containerEl.classList.remove('has-bg-media');
        containerEl.style.backgroundImage = gradient ? `${gradient}, url('${url}')` : `url('${url}')`;
        containerEl.style.backgroundColor = '';
    } else {
        containerEl.classList.remove('has-bg-media');
        containerEl.style.backgroundImage = '';
        containerEl.style.backgroundColor = emptyColor || '';
    }
}

function applyAvatarMedia(imgEl, url, opts = {}) {
    if (!imgEl) return;
    const { onClick = null, title = '', placeholder = '' } = opts;
    const figure = imgEl.parentElement;
    const prevVideo = figure ? figure.querySelector('video.avatar-media-video') : null;
    if (prevVideo) prevVideo.remove();

    if (url && isVideoMediaUrl(url)) {
        imgEl.style.display = 'none';
        const video = document.createElement('video');
        video.className = ('avatar-media-video ' + (imgEl.className || '')).trim();
        video.src = url;
        video.autoplay = true;
        video.loop = true;
        video.muted = true;
        video.defaultMuted = true;
        video.playsInline = true;
        video.setAttribute('muted', '');
        video.setAttribute('playsinline', '');
        video.setAttribute('disablepictureinpicture', '');
        if (onClick) {
            video.onclick = onClick;
            video.title = title;
            video.classList.add('is-clickable');
        }
        if (figure) figure.appendChild(video);
    } else {
        imgEl.style.display = '';
        imgEl.src = url || placeholder;
        if (onClick && url) {
            imgEl.classList.add('is-clickable');
            imgEl.onclick = onClick;
            imgEl.title = title;
        } else {
            imgEl.classList.remove('is-clickable');
            imgEl.onclick = null;
            imgEl.title = '';
        }
    }
}

describe('isVideoMediaUrl', () => {
    test('detects video extensions', () => {
        expect(isVideoMediaUrl('https://x/y/clip.mp4')).toBe(true);
        expect(isVideoMediaUrl('/files/a.webm')).toBe(true);
        expect(isVideoMediaUrl('/files/a.MOV')).toBe(true);
        expect(isVideoMediaUrl('/files/a.m4v?token=1')).toBe(true);
        expect(isVideoMediaUrl('/files/a.mp4#t=1')).toBe(true);
    });

    test('rejects images and empty values', () => {
        expect(isVideoMediaUrl('/files/a.gif')).toBe(false);
        expect(isVideoMediaUrl('/files/a.png')).toBe(false);
        expect(isVideoMediaUrl('/files/a.jpg')).toBe(false);
        expect(isVideoMediaUrl('')).toBe(false);
        expect(isVideoMediaUrl(null)).toBe(false);
        expect(isVideoMediaUrl(undefined)).toBe(false);
    });
});

describe('applyBackgroundMedia', () => {
    test('injects a muted looping video for mp4 backgrounds', () => {
        const el = document.createElement('div');
        applyBackgroundMedia(el, '/files/bg.mp4');
        const video = el.querySelector('video.bg-media-video');
        expect(video).toBeTruthy();
        expect(el.classList.contains('has-bg-media')).toBe(true);
        expect(video.loop).toBe(true);
        expect(video.muted).toBe(true);
        expect(video.autoplay).toBe(true);
        expect(video.hasAttribute('controls')).toBe(false);
        expect(el.style.backgroundImage).toBe('');
    });

    test('adds a gradient overlay above the video when requested', () => {
        const el = document.createElement('div');
        applyBackgroundMedia(el, '/files/bg.mp4', {
            gradient: 'linear-gradient(rgba(0,0,0,0.7), rgba(0,0,0,0.7))',
        });
        const video = el.querySelector('video.bg-media-video');
        const overlay = el.querySelector('.bg-media-overlay');
        expect(overlay).toBeTruthy();
        // overlay must paint after (above) the video in DOM order
        expect(video.nextSibling).toBe(overlay);
    });

    test('uses CSS background-image for image urls (gif animates natively)', () => {
        const el = document.createElement('div');
        applyBackgroundMedia(el, '/files/bg.gif');
        expect(el.querySelector('video')).toBeNull();
        expect(el.classList.contains('has-bg-media')).toBe(false);
        expect(el.style.backgroundImage).toContain('/files/bg.gif');
    });

    test('switching from video to image removes the injected video/overlay', () => {
        const el = document.createElement('div');
        applyBackgroundMedia(el, '/files/bg.mp4', { gradient: 'linear-gradient(#000,#000)' });
        expect(el.querySelector('video')).toBeTruthy();
        applyBackgroundMedia(el, '/files/bg.png');
        expect(el.querySelector('video')).toBeNull();
        expect(el.querySelector('.bg-media-overlay')).toBeNull();
        expect(el.style.backgroundImage).toContain('/files/bg.png');
    });

    test('empty url clears media and applies fallback color', () => {
        const el = document.createElement('div');
        applyBackgroundMedia(el, '', { emptyColor: 'rgb(0, 0, 0)' });
        expect(el.querySelector('video')).toBeNull();
        expect(el.style.backgroundImage).toBe('');
        expect(el.style.backgroundColor).toBe('rgb(0, 0, 0)');
    });
});

describe('applyAvatarMedia', () => {
    function makeFigure() {
        const figure = document.createElement('figure');
        const img = document.createElement('img');
        img.className = 'is-rounded';
        figure.appendChild(img);
        return { figure, img };
    }

    test('hides img and injects video for mp4 avatars', () => {
        const { figure, img } = makeFigure();
        applyAvatarMedia(img, '/files/face.mp4');
        const video = figure.querySelector('video.avatar-media-video');
        expect(video).toBeTruthy();
        expect(img.style.display).toBe('none');
        expect(video.loop).toBe(true);
        expect(video.muted).toBe(true);
        expect(video.className).toContain('is-rounded');
        expect(video.hasAttribute('controls')).toBe(false);
    });

    test('uses img for gif/png avatars and sets click handler', () => {
        const { figure, img } = makeFigure();
        const onClick = jest.fn();
        applyAvatarMedia(img, '/files/face.gif', { onClick, title: 'View' });
        expect(figure.querySelector('video')).toBeNull();
        expect(img.style.display).toBe('');
        expect(img.src).toContain('/files/face.gif');
        expect(img.classList.contains('is-clickable')).toBe(true);
    });

    test('falls back to placeholder when no url', () => {
        const { img } = makeFigure();
        applyAvatarMedia(img, '', { placeholder: '/img/placeholder.png' });
        expect(img.src).toContain('/img/placeholder.png');
        expect(img.classList.contains('is-clickable')).toBe(false);
    });

    test('switching video->image restores the img and removes video', () => {
        const { figure, img } = makeFigure();
        applyAvatarMedia(img, '/files/face.mp4');
        expect(figure.querySelector('video')).toBeTruthy();
        applyAvatarMedia(img, '/files/face.png');
        expect(figure.querySelector('video')).toBeNull();
        expect(img.style.display).toBe('');
        expect(img.src).toContain('/files/face.png');
    });
});

// Mirror of swapVideoAvatars from app.js: post cards render the author avatar
// as a static <img class="post-avatar">. When the avatar URL is a video file
// (animated .mp4 profile avatar) the <img> is replaced in-place with a looping,
// muted <video> so it animates like it does on the profile screen.
function swapVideoAvatars(root) {
    if (!root) return;
    const imgs = root.querySelectorAll('img.post-avatar, img.embedded-post-avatar');
    imgs.forEach((img) => {
        const url = img.getAttribute('src');
        if (!url || !isVideoMediaUrl(url)) return;
        const video = document.createElement('video');
        video.className = img.className;
        video.src = url;
        video.autoplay = true;
        video.loop = true;
        video.muted = true;
        video.defaultMuted = true;
        video.playsInline = true;
        video.setAttribute('muted', '');
        video.setAttribute('playsinline', '');
        video.setAttribute('disablepictureinpicture', '');
        const alt = img.getAttribute('alt');
        if (alt) video.setAttribute('aria-label', alt);
        const onclick = img.getAttribute('onclick');
        if (onclick) video.setAttribute('onclick', onclick);
        img.replaceWith(video);
    });
}

describe('swapVideoAvatars (post card avatars)', () => {
    function makeCard(avatarUrl) {
        const card = document.createElement('div');
        card.className = 'post-card';
        card.innerHTML = `
            <div class="post-header">
                <img class="post-avatar is-clickable" src="${avatarUrl}" alt="Nicotina" onclick="showUserProfile(8)">
                <div class="post-author-info"></div>
            </div>`;
        return card;
    }

    test('replaces mp4 avatar img with a looping muted video in place', () => {
        const card = makeCard('/files/avatar.mp4');
        swapVideoAvatars(card);
        expect(card.querySelector('img.post-avatar')).toBeNull();
        const video = card.querySelector('video.post-avatar');
        expect(video).toBeTruthy();
        expect(video.loop).toBe(true);
        expect(video.muted).toBe(true);
        expect(video.autoplay).toBe(true);
        expect(video.hasAttribute('controls')).toBe(false);
        // video sits where the img was: first child of the header
        const header = card.querySelector('.post-header');
        expect(header.firstElementChild).toBe(video);
    });

    test('preserves the profile-navigation onclick and class on the video', () => {
        const card = makeCard('/files/avatar.mp4');
        swapVideoAvatars(card);
        const video = card.querySelector('video.post-avatar');
        expect(video.className).toContain('post-avatar');
        expect(video.className).toContain('is-clickable');
        expect(video.getAttribute('onclick')).toBe('showUserProfile(8)');
        expect(video.getAttribute('aria-label')).toBe('Nicotina');
    });

    test('leaves image avatars untouched', () => {
        const card = makeCard('/files/avatar.png');
        swapVideoAvatars(card);
        expect(card.querySelector('img.post-avatar')).toBeTruthy();
        expect(card.querySelector('video')).toBeNull();
    });

    test('also swaps embedded (quoted) post avatars', () => {
        const card = document.createElement('div');
        card.innerHTML = `
            <div class="embedded-post">
                <img class="embedded-post-avatar" src="/files/q.webm" alt="Q">
            </div>`;
        swapVideoAvatars(card);
        expect(card.querySelector('img.embedded-post-avatar')).toBeNull();
        expect(card.querySelector('video.embedded-post-avatar')).toBeTruthy();
    });
});
