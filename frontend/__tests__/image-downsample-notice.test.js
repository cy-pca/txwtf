/**
 * Tests for #373 follow-up: opt-in image downsampling notice.
 *
 * When a user uploads a static image with the "Downsample large images"
 * option checked, the server may shrink it and report `downsampled: true`
 * along with the original byte count. The frontend then shows a toast built
 * by formatDownsampleMessage(). These tests mirror the helper functions in
 * txwtf/static/js/app.js (formatFileSize, formatDownsampleMessage).
 */

function formatFileSize(bytes) {
    if (!bytes) return '0 B';
    const sizes = ['B', 'KB', 'MB', 'GB'];
    const i = Math.floor(Math.log(bytes) / Math.log(1024));
    return (bytes / Math.pow(1024, i)).toFixed(1) + ' ' + sizes[i];
}

function formatDownsampleMessage(originalBytes, finalBytes) {
    const from = formatFileSize(originalBytes);
    const to = formatFileSize(finalBytes);
    return `Image downsampled from ${from} to ${to} to save space.`;
}

describe('formatDownsampleMessage', () => {
    test('reports both original and final sizes in human units', () => {
        const msg = formatDownsampleMessage(3 * 1024 * 1024, 480 * 1024);
        expect(msg).toBe('Image downsampled from 3.0 MB to 480.0 KB to save space.');
    });

    test('handles kilobyte-scale downsamples', () => {
        const msg = formatDownsampleMessage(900 * 1024, 300 * 1024);
        expect(msg).toBe('Image downsampled from 900.0 KB to 300.0 KB to save space.');
    });

    test('falls back to 0 B when a size is missing', () => {
        const msg = formatDownsampleMessage(0, 0);
        expect(msg).toBe('Image downsampled from 0 B to 0 B to save space.');
    });
});

// Mirror of the decision in showUploadMediaDialog: only show a per-image
// message when exactly one image was downsampled; otherwise a count summary.
function downsampleNotice(downsampledCount, lastMsg) {
    if (downsampledCount === 1) return lastMsg;
    if (downsampledCount > 1) {
        return `${downsampledCount} images downsampled to save space.`;
    }
    return '';
}

describe('downsampleNotice', () => {
    test('no notice when nothing was downsampled', () => {
        expect(downsampleNotice(0, 'x')).toBe('');
    });

    test('single image shows the detailed message', () => {
        const msg = formatDownsampleMessage(1024 * 1024, 256 * 1024);
        expect(downsampleNotice(1, msg)).toBe(msg);
    });

    test('multiple images show a count summary', () => {
        expect(downsampleNotice(3, 'ignored')).toBe('3 images downsampled to save space.');
    });
});
