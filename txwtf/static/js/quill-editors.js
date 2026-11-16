/**
 * Quill Rich Text Editor Integration for TX.WTF
 * 
 * Manages Quill editor instances for the SPA, providing rich text editing
 * for posts, replies, profile descriptions, hashtag descriptions, and stream descriptions.
 */

// Global registry of Quill editor instances keyed by hidden input ID
const quillEditors = {};

// Toolbar configuration for full editors (posts, descriptions)
const fullToolbar = [
    [{ 'header': [1, 2, 3, false] }],
    ['bold', 'italic', 'underline', 'strike'],
    [{ 'color': [] }, { 'background': [] }],
    ['blockquote', 'code-block'],
    [{ 'list': 'ordered' }, { 'list': 'bullet' }],
    ['link', 'image'],
    ['clean']
];

// Toolbar configuration for compact editors (replies, short descriptions)
const compactToolbar = [
    ['bold', 'italic', 'underline', 'strike'],
    ['blockquote', 'code-block'],
    [{ 'list': 'ordered' }, { 'list': 'bullet' }],
    ['link'],
    ['clean']
];

function createFallbackEditor(container, hiddenInputId, options = {}) {
    const {
        maxLength = 0,
        charCountId = null,
        onChange = null
    } = options;

    container.innerHTML = '';

    const textarea = document.createElement('textarea');
    textarea.className = 'textarea quill-fallback-textarea';
    textarea.placeholder = container.getAttribute('data-placeholder') || '';
    textarea.rows = container.classList.contains('quill-editor-compact') ? 3 : 6;
    container.appendChild(textarea);

    const sync = () => {
        const hiddenInput = document.getElementById(hiddenInputId);
        if (hiddenInput) {
            hiddenInput.value = textarea.value;
        }

        if (charCountId) {
            const count = textarea.value.trim().length;
            const charCountEl = document.getElementById(charCountId);
            if (charCountEl) {
                if (maxLength > 0) {
                    charCountEl.textContent = `${count} / ${maxLength}`;
                    charCountEl.classList.toggle('has-text-danger', count > maxLength);
                } else {
                    charCountEl.textContent = `${count}`;
                }
            }
        }

        if (typeof onChange === 'function') {
            onChange(fallbackEditor);
        }
    };

    const fallbackEditor = {
        __txwtfFallback: true,
        __textarea: textarea,
        root: textarea,
        getText: function () { return textarea.value; },
        setContents: function () { textarea.value = ''; sync(); },
        focus: function () { textarea.focus(); },
        on: function (event, cb) {
            if (event === 'text-change' && typeof cb === 'function') {
                textarea.addEventListener('input', () => cb());
            }
        }
    };

    textarea.addEventListener('input', sync);
    sync();

    return fallbackEditor;
}

/**
 * Initialize a Quill editor instance on a container element.
 * The container should have a corresponding hidden input element for form submission.
 * 
 * @param {string} containerId - The ID of the div container (e.g., 'post-content-quill')
 * @param {object} options - Additional options
 * @param {string} options.hiddenInputId - The ID of hidden input to sync content to
 * @param {boolean} options.compact - Use compact toolbar (default: false)
 * @param {number} options.maxLength - Maximum character count (0 = unlimited)
 * @param {string} options.charCountId - ID of element to display character count
 * @param {function} options.onChange - Callback when content changes
 * @returns {Quill|null} The Quill instance or null if container not found
 */
function initQuillEditor(containerId, options = {}) {
    const container = document.getElementById(containerId);
    if (!container) return null;

    const {
        hiddenInputId = containerId.replace('-quill', ''),
        compact = container.classList.contains('quill-editor-compact'),
        maxLength = 0,
        charCountId = null,
        onChange = null
    } = options;

    // Don't double-initialize
    if (quillEditors[hiddenInputId]) {
        return quillEditors[hiddenInputId];
    }

    if (typeof Quill === 'undefined') {
        console.warn('Quill library unavailable, using textarea fallback for', containerId);
        const fallbackEditor = createFallbackEditor(container, hiddenInputId, options);
        quillEditors[hiddenInputId] = fallbackEditor;
        return fallbackEditor;
    }

    const placeholder = container.getAttribute('data-placeholder') || '';

    const quill = new Quill(`#${containerId}`, {
        theme: 'snow',
        placeholder: placeholder,
        modules: {
            toolbar: compact ? compactToolbar : fullToolbar
        }
    });

    // Sync content to hidden input on every change
    quill.on('text-change', function () {
        const hiddenInput = document.getElementById(hiddenInputId);
        if (hiddenInput) {
            const html = quill.root.innerHTML;
            // If the editor only has an empty paragraph, treat as empty
            hiddenInput.value = (html === '<p><br></p>' || html === '<p></p>') ? '' : html;
        }

        // Update character count if configured
        if (charCountId) {
            const text = quill.getText().trim();
            const count = text.length;
            const charCountEl = document.getElementById(charCountId);
            if (charCountEl) {
                if (maxLength > 0) {
                    charCountEl.textContent = `${count} / ${maxLength}`;
                    if (count > maxLength) {
                        charCountEl.classList.add('has-text-danger');
                    } else {
                        charCountEl.classList.remove('has-text-danger');
                    }
                } else {
                    charCountEl.textContent = `${count}`;
                }
            }
        }

        // Custom onChange callback
        if (typeof onChange === 'function') {
            onChange(quill);
        }
    });

    quillEditors[hiddenInputId] = quill;
    return quill;
}

/**
 * Get a Quill editor instance by its hidden input ID.
 * @param {string} hiddenInputId
 * @returns {Quill|null}
 */
function getQuillEditor(hiddenInputId) {
    return quillEditors[hiddenInputId] || null;
}

/**
 * Get the HTML content from a Quill editor.
 * Returns empty string if editor is empty or not found.
 * @param {string} hiddenInputId
 * @returns {string}
 */
function getQuillContent(hiddenInputId) {
    const quill = quillEditors[hiddenInputId];
    if (!quill) {
        // Fallback to hidden input value
        const el = document.getElementById(hiddenInputId);
        return el ? el.value : '';
    }
    if (quill.__txwtfFallback) {
        return quill.__textarea.value;
    }
    const html = quill.root.innerHTML;
    return (html === '<p><br></p>' || html === '<p></p>') ? '' : html;
}

/**
 * Get plain text content from a Quill editor.
 * @param {string} hiddenInputId
 * @returns {string}
 */
function getQuillText(hiddenInputId) {
    const quill = quillEditors[hiddenInputId];
    if (!quill) return '';
    if (quill.__txwtfFallback) return quill.__textarea.value.trim();
    return quill.getText().trim();
}

/**
 * Set the HTML content of a Quill editor.
 * Used when loading existing content for editing.
 * @param {string} hiddenInputId
 * @param {string} html - HTML content to set
 */
function setQuillContent(hiddenInputId, html) {
    const quill = quillEditors[hiddenInputId];
    if (!quill) return;
    if (quill.__txwtfFallback) {
        quill.__textarea.value = html || '';
        const hiddenInputFallback = document.getElementById(hiddenInputId);
        if (hiddenInputFallback) {
            hiddenInputFallback.value = html || '';
        }
        return;
    }
    if (!html || html === '') {
        quill.setContents([]);
    } else {
        // Use clipboard.dangerouslyPasteHTML for setting HTML content
        quill.root.innerHTML = html;
    }
    // Sync to hidden input
    const hiddenInput = document.getElementById(hiddenInputId);
    if (hiddenInput) {
        hiddenInput.value = html || '';
    }
}

/**
 * Clear a Quill editor's content.
 * @param {string} hiddenInputId
 */
function clearQuillEditor(hiddenInputId) {
    const quill = quillEditors[hiddenInputId];
    if (!quill) return;
    if (quill.__txwtfFallback) {
        quill.__textarea.value = '';
        const hiddenInputFallback = document.getElementById(hiddenInputId);
        if (hiddenInputFallback) {
            hiddenInputFallback.value = '';
        }
        return;
    }
    quill.setContents([]);
    const hiddenInput = document.getElementById(hiddenInputId);
    if (hiddenInput) {
        hiddenInput.value = '';
    }
}

/**
 * Focus a Quill editor.
 * @param {string} hiddenInputId
 */
function focusQuillEditor(hiddenInputId) {
    const quill = quillEditors[hiddenInputId];
    if (quill) {
        quill.focus();
    }
}

/**
 * Check if a Quill editor has content (non-empty text).
 * @param {string} hiddenInputId
 * @returns {boolean}
 */
function isQuillEmpty(hiddenInputId) {
    const quill = quillEditors[hiddenInputId];
    if (!quill) return true;
    if (quill.__txwtfFallback) return quill.__textarea.value.trim().length === 0;
    const text = quill.getText().trim();
    return text.length === 0;
}

/**
 * Destroy a Quill editor instance and clean up.
 * @param {string} hiddenInputId
 */
function destroyQuillEditor(hiddenInputId) {
    const quill = quillEditors[hiddenInputId];
    if (quill) {
        delete quillEditors[hiddenInputId];
    }
}

/**
 * Initialize all Quill editors that should be available on page load.
 * Called during app initialization.
 */
function initAllQuillEditors() {
    // Post composer (full toolbar, char counting)
    initQuillEditor('post-content-quill', {
        hiddenInputId: 'post-content',
        compact: false,
        maxLength: 4096,
        charCountId: 'post-char-count',
        onChange: function (quill) {
            updatePostSubmitButton();
        }
    });

    // Reply in post detail modal (compact)
    initQuillEditor('reply-content-quill', {
        hiddenInputId: 'reply-content',
        compact: true,
        maxLength: 4096,
        charCountId: 'reply-char-count',
        onChange: function (quill) {
            const text = quill.getText().trim();
            const btn = document.getElementById('reply-submit-btn');
            if (btn) btn.disabled = text.length === 0;
        }
    });

    // Reply on post screen (compact)
    initQuillEditor('post-screen-reply-content-quill', {
        hiddenInputId: 'post-screen-reply-content',
        compact: true,
        maxLength: 4096,
        charCountId: 'post-screen-reply-char-count',
        onChange: function (quill) {
            const text = quill.getText().trim();
            const btn = document.getElementById('post-screen-reply-btn');
            if (btn) btn.disabled = text.length === 0;
        }
    });

    // User profile description (full toolbar)
    initQuillEditor('user-profile-edit-description-quill', {
        hiddenInputId: 'user-profile-edit-description',
        compact: false
    });

    // Hashtag description (compact)
    initQuillEditor('hashtag-description-quill', {
        hiddenInputId: 'hashtag-description-input',
        compact: true
    });

    // Create stream description (full toolbar)
    initQuillEditor('create-stream-description-quill', {
        hiddenInputId: 'create-stream-description',
        compact: false
    });

    // Stream settings description (full toolbar)
    initQuillEditor('stream-settings-description-quill', {
        hiddenInputId: 'stream-settings-description',
        compact: false
    });

    // Direct message composer (compact toolbar, char counting)
    initQuillEditor('dm-content-quill', {
        hiddenInputId: 'dm-content',
        compact: true,
        maxLength: 4096
    });
}
