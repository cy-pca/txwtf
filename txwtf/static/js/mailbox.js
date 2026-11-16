/**
 * mailbox.js — Webmail SPA screens
 *
 * Two screens: 'mailbox' (per-user IMAP/SMTP) and 'mail-admin' (provisioning).
 * Wired into app.js via showScreen() switch + screenToUrl/urlToScreen.
 *
 * Server endpoints:
 *   GET    /mail/accounts
 *   POST   /mail/accounts
 *   DELETE /mail/accounts/{id}
 *   POST   /mail/accounts/{id}/rotate-password
 *   GET    /mail/{id}/folders
 *   GET    /mail/{id}/folders/{folder}/messages
 *   GET    /mail/{id}/folders/{folder}/messages/{uid}
 *   POST   /mail/{id}/folders/{folder}/messages/{uid}/flags
 *   POST   /mail/{id}/folders/{folder}/messages/{uid}/move
 *   DELETE /mail/{id}/folders/{folder}/messages/{uid}
 *   POST   /mail/{id}/send
 *   GET    /admin/mail/status
 *   GET    /admin/mail/accounts
 *   POST   /admin/mail/accounts
 *   DELETE /admin/mail/accounts/{id}
 *   POST   /admin/mail/sync
 */

// ---------- Module state ----------
const mailboxState = {
    accounts: [],            // current user's mail accounts
    currentAccountId: null,  // selected account id
    folders: [],             // string[] of folder names for current account
    currentFolder: null,     // string folder name
    messages: [],            // accumulated messages in current folder
    messageOffset: 0,
    messageLimit: 50,
    hasMore: false,
    selectedUid: null,
    composeReplyTo: null,    // { messageId, subject, to } or null
};

const mailAdminState = {
    accounts: [],
    offset: 0,
    limit: 100,
    hasMore: false,
    filterStatus: '',
    filterDomain: '',
    filterSearch: '',
};

// ---------- Helpers ----------
function _mbEscape(s) {
    if (s == null) return '';
    return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

function _mbFmtDate(s) {
    if (!s) return '';
    try {
        const d = new Date(s);
        if (isNaN(d.getTime())) return s;
        const today = new Date();
        if (d.toDateString() === today.toDateString()) {
            return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
        }
        return d.toLocaleDateString();
    } catch (_) { return s; }
}

function _mbFmtBytes(n) {
    if (n == null) return '';
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

function _mbFolderIcon(name) {
    const lower = (name || '').toLowerCase();
    if (lower === 'inbox') return 'fa-inbox';
    if (lower === 'sent') return 'fa-paper-plane';
    if (lower === 'drafts') return 'fa-edit';
    if (lower === 'trash') return 'fa-trash';
    if (lower === 'spam' || lower === 'junk') return 'fa-ban';
    if (lower === 'archive') return 'fa-archive';
    return 'fa-folder';
}

function _mbToast(kind, msg) {
    if (typeof showNotification === 'function') {
        showNotification(msg, kind);
    } else {
        console.log(`[${kind}] ${msg}`);
    }
}

function _mbErr(prefix, err) {
    const detail = (err && err.message) || String(err);
    console.error(prefix, err);
    _mbToast('danger', `${prefix}: ${detail}`);
}

// ============================================================
// Mailbox screen
// ============================================================

async function loadMailboxScreen() {
    const empty = document.getElementById('mailbox-empty-state');
    const layout = document.getElementById('mailbox-layout');
    const picker = document.getElementById('mailbox-account-picker');

    try {
        const resp = await api.listMyMailAccounts();
        const accounts = (resp && resp.accounts) || [];
        // Only show active mailboxes (not soft-deleted), and exclude pure aliases
        // since aliases don't have an IMAP mailbox.
        mailboxState.accounts = accounts.filter(a => a.status === 'active' && a.address_type !== 'alias');

        if (mailboxState.accounts.length === 0) {
            if (empty) empty.classList.remove('is-hidden');
            if (layout) layout.classList.add('is-hidden');
            if (picker) picker.innerHTML = '<option value="">(no accounts)</option>';
            return;
        }
        if (empty) empty.classList.add('is-hidden');
        if (layout) layout.classList.remove('is-hidden');

        // Populate picker
        if (picker) {
            const stored = localStorage.getItem('mailbox_selected_account_id');
            picker.innerHTML = mailboxState.accounts.map(a =>
                `<option value="${a.id}">${_mbEscape(a.email)}</option>`
            ).join('');
            const storedId = stored ? parseInt(stored, 10) : null;
            const has = storedId && mailboxState.accounts.some(a => a.id === storedId);
            mailboxState.currentAccountId = has ? storedId : mailboxState.accounts[0].id;
            picker.value = String(mailboxState.currentAccountId);
        }

        await loadMailboxFolders();
        // Default to INBOX (or first folder) when present
        const inbox = mailboxState.folders.find(f => f.toLowerCase() === 'inbox') || mailboxState.folders[0];
        if (inbox) {
            await selectMailFolder(inbox);
        }
    } catch (err) {
        _mbErr('Failed to load mailbox', err);
    }
}

async function onMailboxAccountChange(value) {
    const id = parseInt(value, 10);
    if (!id || isNaN(id)) return;
    mailboxState.currentAccountId = id;
    localStorage.setItem('mailbox_selected_account_id', String(id));
    mailboxState.currentFolder = null;
    mailboxState.selectedUid = null;
    document.getElementById('mailbox-reading-pane').innerHTML = '<p class="has-text-grey">Select a message to read.</p>';
    await loadMailboxFolders();
    const inbox = mailboxState.folders.find(f => f.toLowerCase() === 'inbox') || mailboxState.folders[0];
    if (inbox) await selectMailFolder(inbox);
}

async function loadMailboxFolders() {
    const list = document.getElementById('mailbox-folder-list');
    if (!mailboxState.currentAccountId) return;
    if (list) list.innerHTML = '<li><a class="is-loading">Loading...</a></li>';
    try {
        const resp = await api.listMailFolders(mailboxState.currentAccountId);
        const folders = (resp && resp.folders) || [];
        // Server returns FolderOut objects {name, flags, delimiter}; flatten to names.
        mailboxState.folders = folders.map(f => (typeof f === 'string' ? f : f.name)).filter(Boolean);
        renderMailFolders();
    } catch (err) {
        if (list) list.innerHTML = `<li><a class="has-text-danger">Error loading folders</a></li>`;
        _mbErr('Failed to load folders', err);
    }
}

function renderMailFolders() {
    const list = document.getElementById('mailbox-folder-list');
    if (!list) return;
    if (mailboxState.folders.length === 0) {
        list.innerHTML = '<li><a class="has-text-grey">No folders</a></li>';
        return;
    }
    list.innerHTML = mailboxState.folders.map(folder => {
        const active = folder === mailboxState.currentFolder ? 'is-active' : '';
        const icon = _mbFolderIcon(folder);
        const safe = _mbEscape(folder);
        return `<li><a class="${active}" onclick="selectMailFolder('${safe.replace(/'/g, '&#39;')}')">
            <span class="icon"><i class="fas ${icon}"></i></span>
            <span>${safe}</span>
        </a></li>`;
    }).join('');
}

async function selectMailFolder(folder) {
    mailboxState.currentFolder = folder;
    mailboxState.messages = [];
    mailboxState.messageOffset = 0;
    mailboxState.selectedUid = null;
    renderMailFolders();
    document.getElementById('mailbox-reading-pane').innerHTML = '<p class="has-text-grey">Select a message to read.</p>';
    await loadMailMessages(true);
}

async function reloadCurrentMailFolder() {
    if (!mailboxState.currentFolder) return;
    mailboxState.messages = [];
    mailboxState.messageOffset = 0;
    await loadMailMessages(true);
}

async function loadMailMessages(replace = false) {
    const list = document.getElementById('mailbox-message-list');
    const loadMoreBtn = document.getElementById('mailbox-load-more-btn');
    if (!mailboxState.currentAccountId || !mailboxState.currentFolder) return;

    if (replace && list) list.innerHTML = '<p class="has-text-grey is-size-7">Loading...</p>';
    try {
        const search = (document.getElementById('mailbox-search') || {}).value || null;
        const resp = await api.listMailMessages(
            mailboxState.currentAccountId,
            mailboxState.currentFolder,
            { limit: mailboxState.messageLimit, offset: mailboxState.messageOffset, search }
        );
        const items = (resp && resp.messages) || [];
        if (replace) mailboxState.messages = items;
        else mailboxState.messages = mailboxState.messages.concat(items);
        const total = resp && (resp.total != null ? resp.total : null);
        mailboxState.hasMore = total != null
            ? mailboxState.messages.length < total
            : items.length === mailboxState.messageLimit;
        mailboxState.messageOffset = mailboxState.messages.length;
        if (loadMoreBtn) loadMoreBtn.classList.toggle('is-hidden', !mailboxState.hasMore);
        renderMailMessageList();
    } catch (err) {
        if (list) list.innerHTML = `<p class="has-text-danger is-size-7">${_mbEscape(err.message || err)}</p>`;
        _mbErr('Failed to load messages', err);
    }
}

async function loadMoreMailMessages() {
    await loadMailMessages(false);
}

function renderMailMessageList() {
    const list = document.getElementById('mailbox-message-list');
    if (!list) return;
    if (mailboxState.messages.length === 0) {
        list.innerHTML = '<p class="has-text-grey is-size-7">No messages.</p>';
        return;
    }
    list.innerHTML = mailboxState.messages.map(m => {
        const flags = Array.isArray(m.flags) ? m.flags : [];
        const isSeen = flags.includes('\\Seen') || flags.includes('Seen');
        const seenCls = isSeen ? '' : 'has-text-weight-bold';
        const active = m.uid === mailboxState.selectedUid ? 'mailbox-message-active' : '';
        const fromText = m.from || m.from_ || '(unknown)';
        return `<div class="mailbox-message-row ${seenCls} ${active}" data-uid="${m.uid}" onclick="openMailMessage(${m.uid})">
            <div class="is-flex is-justify-content-space-between">
                <span class="is-size-7">${_mbEscape(fromText)}</span>
                <span class="is-size-7 has-text-grey">${_mbEscape(_mbFmtDate(m.date))}</span>
            </div>
            <div class="is-size-7">${_mbEscape(m.subject || '(no subject)')}</div>
            <div class="is-size-7 has-text-grey">${_mbEscape(_mbFmtBytes(m.size))}</div>
        </div>`;
    }).join('');
}

async function openMailMessage(uid) {
    if (!mailboxState.currentAccountId || !mailboxState.currentFolder) return;
    mailboxState.selectedUid = uid;
    renderMailMessageList();
    const pane = document.getElementById('mailbox-reading-pane');
    if (pane) pane.innerHTML = '<p class="has-text-grey">Loading...</p>';
    try {
        const msg = await api.getMailMessage(mailboxState.currentAccountId, mailboxState.currentFolder, uid);
        try {
            const h = msg && msg.headers ? msg.headers : {};
            _mbRecordSender(h.from || h.From);
        } catch (_) {}
        renderMailReadingPane(msg);
        // Mark seen optimistically
        try { await api.setMailMessageFlags(mailboxState.currentAccountId, mailboxState.currentFolder, uid, { seen: true }); } catch (_) {}
        const local = mailboxState.messages.find(m => m.uid === uid);
        if (local) {
            const flags = Array.isArray(local.flags) ? local.flags.slice() : [];
            if (!flags.includes('\\Seen')) flags.push('\\Seen');
            local.flags = flags;
            renderMailMessageList();
        }
    } catch (err) {
        if (pane) pane.innerHTML = `<p class="has-text-danger">${_mbEscape(err.message || err)}</p>`;
    }
}

// Open a specific message by (account_id, folder, uid). Used to deep-link
// into the mailbox screen from a notification. Switches account/folder
// first if needed, then opens the message.
async function openMailMessageByIds(account_id, folder, uid) {
    try {
        if (typeof showScreen === 'function') {
            showScreen('mailbox');
        }
        if (!mailboxState.currentAccountId || mailboxState.currentAccountId !== account_id) {
            try { localStorage.setItem('mailbox_selected_account_id', String(account_id)); } catch (_) {}
            await onMailboxAccountChange(String(account_id));
        }
        if (mailboxState.currentFolder !== folder) {
            await selectMailFolder(folder);
        }
        await openMailMessage(uid);
    } catch (err) {
        console.error('openMailMessageByIds failed', err);
    }
}

function renderMailReadingPane(msg) {
    const pane = document.getElementById('mailbox-reading-pane');
    if (!pane) return;
    // Server returns MessageOut: { uid, flags, headers, text_body, html_body, parts, raw_size }
    const headers = msg.headers || {};
    const subject = headers.subject || headers.Subject || '(no subject)';
    const fromAddr = headers.from || headers.From || '';
    const toList = headers.to || headers.To || '';
    const ccList = headers.cc || headers.Cc || '';
    const dateStr = headers.date || headers.Date || '';
    const messageId = headers['message-id'] || headers['Message-ID'] || '';
    const folder = mailboxState.currentFolder || '';

    let bodyHtml;
    if (msg.html_body) {
        const safe = _mbEscape(msg.html_body);
        bodyHtml = `<iframe sandbox="allow-popups" srcdoc="${safe}" style="width:100%; min-height: 50vh; border: 1px solid var(--theme-border);"></iframe>`;
    } else if (msg.text_body) {
        bodyHtml = `<pre style="white-space: pre-wrap; word-break: break-word; background: transparent; padding: 0;">${_mbEscape(msg.text_body)}</pre>`;
    } else {
        bodyHtml = '<p class="has-text-grey is-size-7">(empty body)</p>';
    }

    const attachments = (msg.parts || []).filter(p => p && p.is_attachment);
    const uidForActions = msg.uid;
    const attachHtml = attachments.length
        ? `<div class="mt-3 mail-reading-attachments">
            <strong class="is-size-7">Attachments:</strong>
            <ul class="mail-reading-attachment-list">${
            attachments.map((a, i) => `<li class="is-size-7 mail-reading-attachment" data-attach-part="${i}">
                <span class="icon is-small"><i class="fas fa-paperclip"></i></span>
                <span class="mail-reading-attachment-name">${_mbEscape(a.filename || '(unnamed)')}</span>
                <span class="has-text-grey">(${_mbEscape(a.content_type || '')}, ${_mbEscape(_mbFmtBytes(a.size))})</span>
                <button class="button is-small is-light is-link ml-2 mail-reading-attachment-save"
                    onclick="saveMailAttachmentToMyFiles(${uidForActions}, ${i}, this)"
                    title="Save to my files">
                    <span class="icon is-small"><i class="fas fa-cloud-download-alt"></i></span>
                    <span>Save to my files</span>
                </button>
            </li>`).join('')
        }</ul></div>`
        : '';

    // Save replyTo / message-id for later
    mailboxState._lastMessage = {
        uid: msg.uid,
        subject,
        from: fromAddr,
        to: toList,
        cc: ccList,
        date: dateStr,
        message_id: messageId,
        text_body: msg.text_body || '',
    };

    pane.innerHTML = `
        <div class="level mb-3">
            <div class="level-left">
                <h3 class="title is-5 mb-0">${_mbEscape(subject)}</h3>
            </div>
            <div class="level-right">
                <button class="button is-small is-light mr-1" onclick="popoutMailMessage(${msg.uid})" title="Open in full screen">
                    <span class="icon"><i class="fas fa-expand"></i></span>
                </button>
                <button class="button is-small is-light mr-1" onclick="replyToMailMessage(${msg.uid}, false)" title="Reply">
                    <span class="icon"><i class="fas fa-reply"></i></span>
                </button>
                <button class="button is-small is-light mr-1" onclick="replyToMailMessage(${msg.uid}, true)" title="Reply All">
                    <span class="icon"><i class="fas fa-reply-all"></i></span>
                </button>
                <button class="button is-small is-light mr-1" onclick="forwardMailMessage(${msg.uid})" title="Forward">
                    <span class="icon"><i class="fas fa-share"></i></span>
                </button>
                <button class="button is-small is-danger is-light" onclick="deleteMailMessageUid(${msg.uid})" title="Delete">
                    <span class="icon"><i class="fas fa-trash"></i></span>
                </button>
            </div>
        </div>
        <div class="is-size-7 has-text-grey mb-3">
            <div><strong>From:</strong> ${_mbEscape(fromAddr)}</div>
            <div><strong>To:</strong> ${_mbEscape(toList)}</div>
            ${ccList ? `<div><strong>Cc:</strong> ${_mbEscape(ccList)}</div>` : ''}
            <div><strong>Date:</strong> ${_mbEscape(dateStr)}</div>
            <div><strong>Folder:</strong> ${_mbEscape(folder)}</div>
        </div>
        ${bodyHtml}
        ${attachHtml}
    `;
}

async function deleteMailMessageUid(uid) {
    if (!confirm('Move this message to Trash?')) return;
    try {
        await api.deleteMailMessage(mailboxState.currentAccountId, mailboxState.currentFolder, uid);
        mailboxState.messages = mailboxState.messages.filter(m => m.uid !== uid);
        if (mailboxState.selectedUid === uid) {
            mailboxState.selectedUid = null;
            document.getElementById('mailbox-reading-pane').innerHTML = '<p class="has-text-grey">Select a message to read.</p>';
        }
        renderMailMessageList();
        _mbToast('success', 'Message deleted.');
    } catch (err) {
        _mbErr('Delete failed', err);
    }
}

// ---------- Fullscreen popout ----------

async function popoutMailMessage(uid) {
    if (!mailboxState.currentAccountId || !mailboxState.currentFolder) return;
    const modal = document.getElementById('mailbox-popout-modal');
    const body = document.getElementById('mailbox-popout-body');
    const titleEl = document.getElementById('mailbox-popout-title');
    if (!modal || !body) return;
    body.innerHTML = '<p class="has-text-grey">Loading...</p>';
    if (titleEl) titleEl.textContent = 'Message';
    modal.classList.add('is-active');
    try {
        const msg = await api.getMailMessage(mailboxState.currentAccountId, mailboxState.currentFolder, uid);
        const headers = msg.headers || {};
        const subject = headers.subject || headers.Subject || '(no subject)';
        const fromAddr = headers.from || headers.From || '';
        const toList = headers.to || headers.To || '';
        const ccList = headers.cc || headers.Cc || '';
        const dateStr = headers.date || headers.Date || '';
        if (titleEl) titleEl.textContent = subject;

        let bodyHtml;
        if (msg.html_body) {
            const safe = _mbEscape(msg.html_body);
            bodyHtml = `<iframe sandbox="allow-popups" srcdoc="${safe}" style="width:100%; min-height: 70vh; border: 1px solid var(--theme-border, #3d3d5c); background: #fff;"></iframe>`;
        } else if (msg.text_body) {
            bodyHtml = `<pre style="white-space: pre-wrap; word-break: break-word; background: transparent; padding: 0;">${_mbEscape(msg.text_body)}</pre>`;
        } else {
            bodyHtml = '<p class="has-text-grey">(empty body)</p>';
        }
        body.innerHTML = `
            <div class="is-size-7 has-text-grey mb-3">
                <div><strong>From:</strong> ${_mbEscape(fromAddr)}</div>
                <div><strong>To:</strong> ${_mbEscape(toList)}</div>
                ${ccList ? `<div><strong>Cc:</strong> ${_mbEscape(ccList)}</div>` : ''}
                <div><strong>Date:</strong> ${_mbEscape(dateStr)}</div>
            </div>
            ${bodyHtml}
        `;
    } catch (err) {
        body.innerHTML = `<p class="has-text-danger">${_mbEscape(err.message || err)}</p>`;
    }
}

function closeMailMessagePopout() {
    const modal = document.getElementById('mailbox-popout-modal');
    if (modal) modal.classList.remove('is-active');
    const body = document.getElementById('mailbox-popout-body');
    if (body) body.innerHTML = '';
}

// ---------- Compose / reply / forward ----------

// Per-modal compose state: which body mode is active and the staged
// attachments (decoded client-side, sent base64-encoded).
const _mbCompose = {
    mode: 'rich',          // 'rich' | 'html' | 'plain'
    attachments: [],       // { filename, content_type, data_base64, size }
};

const _MAX_ATTACH_TOTAL = 25 * 1024 * 1024; // mirrors backend cap

function _mbStripHtmlToText(html) {
    const tmp = document.createElement('div');
    tmp.innerHTML = html || '';
    return (tmp.textContent || tmp.innerText || '').trim();
}

function _mbTextToHtml(text) {
    // Escape and wrap in paragraphs/newlines so Rich/HTML renders sanely.
    const esc = (text || '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;');
    return esc
        ? '<p>' + esc.replace(/\n\n+/g, '</p><p>').replace(/\n/g, '<br>') + '</p>'
        : '';
}

function _mbActiveCompose() {
    // Returns { mode, body_text, body_html } based on the currently
    // selected mode and the value of that mode's editor.
    const mode = _mbCompose.mode;
    if (mode === 'rich') {
        const html = (typeof getQuillContent === 'function')
            ? getQuillContent('mail-compose-body-quill-html')
            : (document.getElementById('mail-compose-body-quill-html').value || '');
        const text = (typeof getQuillText === 'function')
            ? getQuillText('mail-compose-body-quill-html')
            : _mbStripHtmlToText(html);
        return { mode, body_text: text || null, body_html: html || null };
    }
    if (mode === 'html') {
        const html = document.getElementById('mail-compose-body-html').value || '';
        return { mode, body_text: _mbStripHtmlToText(html) || null, body_html: html || null };
    }
    // plain
    const text = document.getElementById('mail-compose-body-plain').value || '';
    return { mode, body_text: text || null, body_html: null };
}

function setMailComposeMode(mode) {
    if (!['rich', 'html', 'plain'].includes(mode)) return;
    const prev = _mbCompose.mode;
    if (prev === mode) return;

    // Pull current content from the previous editor before swapping
    // so the user's draft survives the mode change.
    let html = '';
    let text = '';
    if (prev === 'rich') {
        html = (typeof getQuillContent === 'function')
            ? getQuillContent('mail-compose-body-quill-html')
            : '';
        text = (typeof getQuillText === 'function')
            ? getQuillText('mail-compose-body-quill-html')
            : _mbStripHtmlToText(html);
    } else if (prev === 'html') {
        html = document.getElementById('mail-compose-body-html').value || '';
        text = _mbStripHtmlToText(html);
    } else {
        text = document.getElementById('mail-compose-body-plain').value || '';
        html = _mbTextToHtml(text);
    }

    _mbCompose.mode = mode;

    // Show/hide wrappers
    for (const m of ['rich', 'html', 'plain']) {
        const wrap = document.getElementById(`mail-compose-body-${m}-wrap`);
        if (wrap) wrap.classList.toggle('is-hidden', m !== mode);
    }
    // Tab active state
    const tabs = document.getElementById('mail-compose-mode-tabs');
    if (tabs) {
        tabs.querySelectorAll('li').forEach(li => {
            li.classList.toggle('is-active', li.getAttribute('data-mode') === mode);
        });
    }

    // Populate the new editor.
    if (mode === 'rich') {
        if (typeof setQuillContent === 'function') {
            setQuillContent('mail-compose-body-quill-html', html);
        }
    } else if (mode === 'html') {
        document.getElementById('mail-compose-body-html').value = html;
    } else {
        // From rich/html we strip tags to plain. From plain we keep text.
        document.getElementById('mail-compose-body-plain').value = text;
    }
}

function _mbResetComposeBodies() {
    document.getElementById('mail-compose-body-html').value = '';
    document.getElementById('mail-compose-body-plain').value = '';
    const hidden = document.getElementById('mail-compose-body-quill-html');
    if (hidden) hidden.value = '';
    if (typeof clearQuillEditor === 'function') {
        clearQuillEditor('mail-compose-body-quill-html');
    }
}

function _mbInitComposeEditors() {
    if (typeof initQuillEditor === 'function') {
        initQuillEditor('mail-compose-body-quill', {
            hiddenInputId: 'mail-compose-body-quill-html',
        });
    }
    // Wire attachment drop-zone (idempotent).
    const drop = document.getElementById('mail-compose-attach-drop');
    const input = document.getElementById('mail-compose-attach-input');
    if (drop && !drop.__mbWired) {
        drop.__mbWired = true;
        drop.addEventListener('click', () => input && input.click());
        drop.addEventListener('dragover', (e) => {
            e.preventDefault(); drop.classList.add('is-dragover');
        });
        drop.addEventListener('dragleave', () => { drop.classList.remove('is-dragover'); });
        drop.addEventListener('drop', (e) => {
            e.preventDefault();
            drop.classList.remove('is-dragover');
            _mbAddAttachmentFiles(e.dataTransfer && e.dataTransfer.files);
        });
    }
    if (input && !input.__mbWired) {
        input.__mbWired = true;
        input.addEventListener('change', () => {
            _mbAddAttachmentFiles(input.files);
            input.value = '';
        });
    }
}

async function _mbAddAttachmentFiles(fileList) {
    if (!fileList || fileList.length === 0) return;
    let total = _mbCompose.attachments.reduce((n, a) => n + a.size, 0);
    for (const file of fileList) {
        if (total + file.size > _MAX_ATTACH_TOTAL) {
            _mbToast('warning', `Skipped ${file.name}: 25 MB total cap exceeded.`);
            continue;
        }
        try {
            const b64 = await _mbReadFileAsBase64(file);
            _mbCompose.attachments.push({
                filename: file.name,
                content_type: file.type || 'application/octet-stream',
                data_base64: b64,
                size: file.size,
            });
            total += file.size;
        } catch (err) {
            _mbToast('warning', `Failed to read ${file.name}: ${err && err.message || err}`);
        }
    }
    _mbRenderAttachmentList();
}

function _mbReadFileAsBase64(file) {
    return new Promise((resolve, reject) => {
        const r = new FileReader();
        r.onload = () => {
            const result = r.result || '';
            const idx = String(result).indexOf(',');
            resolve(idx >= 0 ? String(result).slice(idx + 1) : String(result));
        };
        r.onerror = () => reject(r.error || new Error('read failed'));
        r.readAsDataURL(file);
    });
}

function _mbRenderAttachmentList() {
    const wrap = document.getElementById('mail-compose-attach-list');
    if (!wrap) return;
    if (_mbCompose.attachments.length === 0) {
        wrap.innerHTML = '';
        return;
    }
    wrap.innerHTML = _mbCompose.attachments.map((a, i) => {
        const isExisting = a.source === 'existing';
        const icon = isExisting ? 'fa-link' : 'fa-paperclip';
        const tagClass = isExisting ? 'tag is-link is-light' : 'tag is-info is-light';
        const label = isExisting ? 'from files' : '';
        return `
        <span class="${tagClass}" data-attach-idx="${i}" title="${isExisting ? 'Existing user file id=' + a.file_id : 'Uploaded inline'}">
            <span class="icon is-small"><i class="fas ${icon}"></i></span>
            <span>${_mbEscape(a.filename)} (${_mbEscape(_mbFmtBytes(a.size))})${label ? ` <span class="has-text-grey-light is-size-7">${label}</span>` : ''}</span>
            <button class="delete is-small" onclick="_mbRemoveAttachment(${i})" aria-label="remove"></button>
        </span>
    `;
    }).join('');
}

function _mbRemoveAttachment(idx) {
    _mbCompose.attachments.splice(idx, 1);
    _mbRenderAttachmentList();
}

function openMailComposeModal() {
    const modal = document.getElementById('mail-compose-modal');
    if (!modal) return;
    const acct = mailboxState.accounts.find(a => a.id === mailboxState.currentAccountId);
    document.getElementById('mail-compose-from').value = acct ? acct.email : '';
    document.getElementById('mail-compose-to').value = '';
    document.getElementById('mail-compose-cc').value = '';
    document.getElementById('mail-compose-bcc').value = '';
    document.getElementById('mail-compose-subject').value = '';
    document.getElementById('mail-compose-in-reply-to').value = '';
    _mbCompose.attachments = [];
    _mbCompose.mode = 'rich';
    mailboxState.composeReplyTo = null;
    _mbInitComposeEditors();
    _mbResetComposeBodies();
    _mbRenderAttachmentList();
    // Force the wrappers/tabs into Rich state.
    for (const m of ['rich', 'html', 'plain']) {
        const wrap = document.getElementById(`mail-compose-body-${m}-wrap`);
        if (wrap) wrap.classList.toggle('is-hidden', m !== 'rich');
    }
    const tabs = document.getElementById('mail-compose-mode-tabs');
    if (tabs) {
        tabs.querySelectorAll('li').forEach(li => {
            li.classList.toggle('is-active', li.getAttribute('data-mode') === 'rich');
        });
    }
    _mbBindRecipientAutocomplete();
    modal.classList.add('is-active');
}

function closeMailComposeModal() {
    const modal = document.getElementById('mail-compose-modal');
    if (modal) modal.classList.remove('is-active');
}

async function submitMailCompose() {
    const btn = document.getElementById('mail-compose-send-btn');
    const to = (document.getElementById('mail-compose-to').value || '').split(',').map(s => s.trim()).filter(Boolean);
    const cc = (document.getElementById('mail-compose-cc').value || '').split(',').map(s => s.trim()).filter(Boolean);
    const bcc = (document.getElementById('mail-compose-bcc').value || '').split(',').map(s => s.trim()).filter(Boolean);
    const subject = document.getElementById('mail-compose-subject').value || '';
    const { body_text, body_html } = _mbActiveCompose();

    if (to.length === 0) { _mbToast('warning', 'At least one recipient is required.'); return; }
    if (!body_text && !body_html) { _mbToast('warning', 'Message body is empty.'); return; }

    const inlineAttachments = _mbCompose.attachments
        .filter(a => a.source !== 'existing')
        .map(a => ({
            filename: a.filename,
            content_type: a.content_type,
            data_base64: a.data_base64,
        }));
    const existingFileIds = _mbCompose.attachments
        .filter(a => a.source === 'existing' && a.file_id != null)
        .map(a => a.file_id);

    if (btn) { btn.classList.add('is-loading'); btn.disabled = true; }
    try {
        await api.sendMail(mailboxState.currentAccountId, {
            to,
            cc: cc.length ? cc : null,
            bcc: bcc.length ? bcc : null,
            subject,
            body_text,
            body_html,
            attachments: inlineAttachments.length ? inlineAttachments : null,
            existing_file_ids: existingFileIds.length ? existingFileIds : null,
        });
        _mbToast('success', 'Message sent.');
        for (const addr of to) _mbRecordRecipient(addr);
        for (const addr of cc) _mbRecordRecipient(addr);
        for (const addr of bcc) _mbRecordRecipient(addr);
        closeMailComposeModal();
    } catch (err) {
        _mbErr('Send failed', err);
    } finally {
        if (btn) { btn.classList.remove('is-loading'); btn.disabled = false; }
    }
}

async function replyToMailMessage(uid, replyAll) {
    try {
        const msg = await api.getMailMessage(mailboxState.currentAccountId, mailboxState.currentFolder, uid);
        const headers = msg.headers || {};
        const fromAddr = headers.from || headers.From || '';
        const toRaw = headers.to || headers.To || '';
        const ccRaw = headers.cc || headers.Cc || '';
        const subj = headers.subject || headers.Subject || '';
        const dateStr = headers.date || headers.Date || '';
        const messageId = headers['message-id'] || headers['Message-ID'] || '';
        openMailComposeModal();
        const toList = [fromAddr];
        if (replyAll) {
            const acct = mailboxState.accounts.find(a => a.id === mailboxState.currentAccountId);
            const myEmail = acct ? acct.email.toLowerCase() : '';
            const others = toRaw.split(',').map(s => s.trim()).filter(e => e && e.toLowerCase() !== myEmail);
            for (const e of others) if (!toList.includes(e)) toList.push(e);
            document.getElementById('mail-compose-cc').value = ccRaw;
        }
        document.getElementById('mail-compose-to').value = toList.filter(Boolean).join(', ');
        document.getElementById('mail-compose-subject').value = /^re:/i.test(subj) ? subj : `Re: ${subj}`;
        const bodyText = msg.text_body || '';
        const quoted = bodyText.split('\n').map(l => `> ${l}`).join('\n');
        setMailComposeMode('plain');
        document.getElementById('mail-compose-body-plain').value = `\n\nOn ${dateStr}, ${fromAddr} wrote:\n${quoted}`;
        document.getElementById('mail-compose-in-reply-to').value = messageId;
    } catch (err) {
        _mbErr('Reply failed', err);
    }
}

async function forwardMailMessage(uid) {
    try {
        const msg = await api.getMailMessage(mailboxState.currentAccountId, mailboxState.currentFolder, uid);
        const headers = msg.headers || {};
        const subj = headers.subject || headers.Subject || '';
        const fromAddr = headers.from || headers.From || '';
        const dateStr = headers.date || headers.Date || '';
        openMailComposeModal();
        document.getElementById('mail-compose-subject').value = /^fwd?:/i.test(subj) ? subj : `Fwd: ${subj}`;
        const header = `\n\n---------- Forwarded message ----------\nFrom: ${fromAddr}\nDate: ${dateStr}\nSubject: ${subj}\n\n`;
        setMailComposeMode('plain');
        document.getElementById('mail-compose-body-plain').value = header + (msg.text_body || '');
    } catch (err) {
        _mbErr('Forward failed', err);
    }
}

// ---------- Add my mail address ----------

async function _populateMyMailDomainSelect() {
    const sel = document.getElementById('my-mail-new-domain');
    const helpEl = document.getElementById('my-mail-new-domain-help');
    if (!sel) return;
    sel.innerHTML = '<option value="">(loading domains...)</option>';
    try {
        const resp = await api.listMyMailDomains();
        const domains = (resp && resp.domains) || [];
        const defaultDomain = resp && resp.default_domain;
        if (domains.length === 0) {
            sel.innerHTML = '<option value="">(no domains configured)</option>';
            if (helpEl) helpEl.textContent = 'No mail domains are configured yet — ask an admin.';
            return;
        }
        sel.innerHTML = '';
        for (const d of domains) {
            const opt = document.createElement('option');
            opt.value = d;
            opt.textContent = d;
            if (d === defaultDomain) opt.selected = true;
            sel.appendChild(opt);
        }
        if (helpEl) helpEl.textContent = 'Pick one of the supported domains.';
        await _refreshCreateMailPricingHint();
    } catch (err) {
        sel.innerHTML = `<option value="">(failed to load domains)</option>`;
        console.error('Failed to load mail domains', err);
    }
    sel.onchange = _refreshCreateMailPricingHint;
}

async function _refreshCreateMailPricingHint() {
    const domain = (document.getElementById('my-mail-new-domain') || {}).value;
    const hintEl = document.getElementById('my-mail-new-pricing-hint');
    if (!hintEl) return;
    if (!domain) { hintEl.textContent = ''; return; }
    try {
        const pricing = await api.getMailPricing(domain);
        const daily = pricing && pricing.mailbox_daily_scrip;
        if (daily && Number(daily) > 0) {
            hintEl.textContent = `Daily mailbox cost on ${domain}: ${daily} SCRIP.`;
        } else {
            hintEl.textContent = `No daily SCRIP charge configured for ${domain}.`;
        }
    } catch (err) {
        hintEl.textContent = '';
    }
}

function _showMyMailError(msg) {
    const box = document.getElementById('my-mail-new-error');
    const txt = document.getElementById('my-mail-new-error-text');
    if (txt) txt.textContent = msg;
    if (box) box.classList.remove('is-hidden');
}

function _clearMyMailError() {
    const box = document.getElementById('my-mail-new-error');
    if (box) box.classList.add('is-hidden');
}

function openCreateMyMailAccountModal() {
    const modal = document.getElementById('create-my-mail-account-modal');
    if (!modal) return;
    const local = document.getElementById('my-mail-new-local');
    if (local) local.value = '';
    document.getElementById('my-mail-new-type').value = 'additional';
    const result = document.getElementById('my-mail-new-result');
    if (result) result.classList.add('is-hidden');
    const hintEl = document.getElementById('my-mail-new-pricing-hint');
    if (hintEl) hintEl.textContent = '';
    _clearMyMailError();
    modal.classList.add('is-active');
    _populateMyMailDomainSelect().catch(() => {});
}

function closeCreateMyMailAccountModal() {
    const modal = document.getElementById('create-my-mail-account-modal');
    if (modal) modal.classList.remove('is-active');
    // refresh list when closing in case we added something
    loadMailboxScreen().catch(() => {});
}

async function submitCreateMyMailAccount() {
    _clearMyMailError();
    const local = (document.getElementById('my-mail-new-local').value || '').trim().toLowerCase();
    const domain = (document.getElementById('my-mail-new-domain').value || '').trim().toLowerCase();
    const addressType = document.getElementById('my-mail-new-type').value || 'additional';
    if (!local) { _showMyMailError('Please enter a mailbox name (the part before @).'); return; }
    if (!domain) { _showMyMailError('Please select a domain.'); return; }
    if (local.includes('@')) {
        _showMyMailError('Mailbox name must not contain "@".');
        return;
    }
    if (!/^[a-z0-9._-]+$/i.test(local)) {
        _showMyMailError('Mailbox name may only contain letters, digits, dots, dashes, and underscores.');
        return;
    }
    const email = `${local}@${domain}`;
    const btn = document.getElementById('my-mail-new-submit-btn');
    if (btn) { btn.classList.add('is-loading'); btn.disabled = true; }
    try {
        const resp = await api.createMyMailAccount(email, addressType, null);
        const result = document.getElementById('my-mail-new-result');
        const pwd = document.getElementById('my-mail-new-password');
        if (pwd) pwd.textContent = resp.generated_password || '(no password generated)';
        if (result) result.classList.remove('is-hidden');
        _mbToast('success', `Mailbox ${email} created.`);
    } catch (err) {
        const msg = (err && err.message) || String(err);
        const status = err && err.status;
        // Surface the duplicate / "already provisioned" error inline rather
        // than as a transient toast so the user can immediately try a
        // different name.
        const lower = msg.toLowerCase();
        if (status === 409 || lower.includes('already provisioned') || lower.includes('already exists')) {
            _showMyMailError(`The address ${email} is already taken. Try a different mailbox name.`);
        } else {
            _showMyMailError(`Provisioning failed: ${msg}`);
        }
    } finally {
        if (btn) { btn.classList.remove('is-loading'); btn.disabled = false; }
    }
}

// ============================================================
// My Aliases (self-service, SCRIP-priced)
// ============================================================

const _myAliasesState = {
    pricing: null,
    aliases: [],
};

async function openMyAliasesModal() {
    const accountId = mailboxState.currentAccountId;
    if (!accountId) { _mbToast('warning', 'Select a mailbox first.'); return; }
    const acct = mailboxState.accounts.find(a => a.id === accountId);
    const emailEl = document.getElementById('my-aliases-mailbox-email');
    if (emailEl) emailEl.textContent = (acct && acct.email) || '';
    const listEl = document.getElementById('my-aliases-list');
    if (listEl) listEl.innerHTML = '<p class="has-text-grey">Loading&hellip;</p>';
    const priceEl = document.getElementById('my-aliases-price');
    if (priceEl) priceEl.textContent = '…';
    const addrIn = document.getElementById('my-aliases-new-address');
    if (addrIn) addrIn.value = '';
    const fwdIn = document.getElementById('my-aliases-new-forwards');
    if (fwdIn) fwdIn.value = '';
    const modal = document.getElementById('my-aliases-modal');
    if (modal) modal.classList.add('is-active');

    try {
        const pricing = await api.getMailPricing();
        _myAliasesState.pricing = pricing;
        if (priceEl) priceEl.textContent = String(pricing.alias_create_scrip || 0);
    } catch (err) {
        if (priceEl) priceEl.textContent = '?';
        _mbErr('Failed to load pricing', err);
    }
    await reloadMyAliases();
}

function closeMyAliasesModal() {
    const modal = document.getElementById('my-aliases-modal');
    if (modal) modal.classList.remove('is-active');
}

async function reloadMyAliases() {
    const accountId = mailboxState.currentAccountId;
    const listEl = document.getElementById('my-aliases-list');
    if (!accountId || !listEl) return;
    try {
        const resp = await api.listMyMailboxAliases(accountId);
        const aliases = (resp && resp.aliases) || [];
        _myAliasesState.aliases = aliases;
        if (!aliases.length) {
            listEl.innerHTML = '<p class="has-text-grey is-size-7">No aliases yet.</p>';
            return;
        }
        const rows = aliases.map(a => {
            const addr = _mbEscape(a.address || '');
            const fwd = _mbEscape((a.forwards_to || a.forward_targets || []).join(', '));
            return `<tr>
                <td>${addr}</td>
                <td class="is-size-7 has-text-grey">${fwd}</td>
                <td class="has-text-right">
                    <button class="button is-small is-danger is-light" onclick="deleteMyAlias(${accountId}, ${a.id}, '${addr.replace(/'/g, "\\'")}')">
                        <span class="icon is-small"><i class="fas fa-trash"></i></span>
                    </button>
                </td>
            </tr>`;
        }).join('');
        listEl.innerHTML = `<table class="table is-fullwidth is-narrow is-size-7"><thead><tr><th>Address</th><th>Forwards to</th><th></th></tr></thead><tbody>${rows}</tbody></table>`;
    } catch (err) {
        listEl.innerHTML = `<p class="has-text-danger is-size-7">${_mbEscape(err.message || err)}</p>`;
    }
}

async function submitCreateMyAlias() {
    const accountId = mailboxState.currentAccountId;
    if (!accountId) { _mbToast('warning', 'Select a mailbox first.'); return; }
    const address = (document.getElementById('my-aliases-new-address').value || '').trim();
    const forwardsRaw = (document.getElementById('my-aliases-new-forwards').value || '').trim();
    if (!address) { _mbToast('warning', 'Alias address is required.'); return; }
    const forwards_to = _mbParseAddressList(forwardsRaw);
    const btn = document.getElementById('my-aliases-create-btn');
    if (btn) { btn.classList.add('is-loading'); btn.disabled = true; }
    try {
        await api.createMyMailboxAlias(accountId, { address, forwards_to, permitted_senders: null });
        _mbToast('success', `Alias ${address} created.`);
        document.getElementById('my-aliases-new-address').value = '';
        document.getElementById('my-aliases-new-forwards').value = '';
        await reloadMyAliases();
    } catch (err) {
        _mbErr('Alias creation failed', err);
    } finally {
        if (btn) { btn.classList.remove('is-loading'); btn.disabled = false; }
    }
}

async function deleteMyAlias(accountId, aliasId, aliasEmail) {
    if (!confirm(`Delete alias "${aliasEmail}"? This cannot be undone.`)) return;
    try {
        await api.deleteMyMailboxAlias(accountId, aliasId);
        _mbToast('success', `Alias ${aliasEmail} deleted.`);
        await reloadMyAliases();
    } catch (err) {
        _mbErr('Delete failed', err);
    }
}

// ============================================================
// Upgrade Quota (self-service, SCRIP-priced per GB)
// ============================================================

const _upgradeQuotaState = {
    pricePerGb: 0,
};

function _mbFormatQuota(mb) {
    if (mb == null) return '—';
    if (mb >= 1024) return `${(mb / 1024).toFixed(1)} GB`;
    return `${mb} MB`;
}

async function openUpgradeQuotaModal() {
    const accountId = mailboxState.currentAccountId;
    if (!accountId) { _mbToast('warning', 'Select a mailbox first.'); return; }
    const acct = mailboxState.accounts.find(a => a.id === accountId);
    const emailEl = document.getElementById('upgrade-quota-email');
    if (emailEl) emailEl.textContent = (acct && acct.email) || '';
    const curEl = document.getElementById('upgrade-quota-current');
    if (curEl) curEl.textContent = _mbFormatQuota(acct && acct.quota_mb);
    const gbIn = document.getElementById('upgrade-quota-gb');
    if (gbIn) gbIn.value = '1';
    const priceEl = document.getElementById('upgrade-quota-price-per-gb');
    if (priceEl) priceEl.textContent = '…';
    const totalEl = document.getElementById('upgrade-quota-total-cost');
    if (totalEl) totalEl.textContent = '…';
    const modal = document.getElementById('upgrade-quota-modal');
    if (modal) modal.classList.add('is-active');

    try {
        const pricing = await api.getMailPricing();
        _upgradeQuotaState.pricePerGb = Number(pricing.quota_upgrade_per_gb_scrip || 0);
        if (priceEl) priceEl.textContent = String(_upgradeQuotaState.pricePerGb);
        updateUpgradeQuotaCost();
    } catch (err) {
        if (priceEl) priceEl.textContent = '?';
        _mbErr('Failed to load pricing', err);
    }
}

function closeUpgradeQuotaModal() {
    const modal = document.getElementById('upgrade-quota-modal');
    if (modal) modal.classList.remove('is-active');
}

function updateUpgradeQuotaCost() {
    const gb = Math.max(1, parseInt(document.getElementById('upgrade-quota-gb').value, 10) || 1);
    const total = gb * (_upgradeQuotaState.pricePerGb || 0);
    const totalEl = document.getElementById('upgrade-quota-total-cost');
    if (totalEl) totalEl.textContent = String(total);
}

async function submitUpgradeQuota() {
    const accountId = mailboxState.currentAccountId;
    if (!accountId) { _mbToast('warning', 'Select a mailbox first.'); return; }
    const gb = Math.max(1, parseInt(document.getElementById('upgrade-quota-gb').value, 10) || 1);
    const btn = document.getElementById('upgrade-quota-submit-btn');
    if (btn) { btn.classList.add('is-loading'); btn.disabled = true; }
    try {
        const resp = await api.upgradeMyMailboxQuota(accountId, gb);
        _mbToast('success', `Storage upgraded by ${gb} GB.`);
        // Update local state if server returned new quota
        const acct = mailboxState.accounts.find(a => a.id === accountId);
        if (acct && resp && resp.account && resp.account.quota_mb != null) {
            acct.quota_mb = resp.account.quota_mb;
        }
        closeUpgradeQuotaModal();
        // Refresh mailbox list to reflect new quota
        loadMailboxScreen().catch(() => {});
    } catch (err) {
        _mbErr('Upgrade failed', err);
    } finally {
        if (btn) { btn.classList.remove('is-loading'); btn.disabled = false; }
    }
}

// ============================================================
// Mail Admin screen
// ============================================================

async function loadMailAdminScreen() {
    await Promise.all([
        loadMailAdminStatus(),
        loadMailAdminManagedDomains(),
        loadMailAdminDomainStats(),
        reloadMailAdminAccounts(),
        reloadMailDomainPricing(),
    ]);
}

// ---------- Managed domains (MailMiabAdmin) ----------

function _renderManagedDomainChips(domains) {
    const box = document.getElementById('mail-admin-managed-domains-chips');
    if (!box) return;
    if (!domains || !domains.length) {
        box.innerHTML = '<span class="has-text-grey is-size-7">No domains configured. New mailboxes will auto-import from MiaB on first user request, or use "Import from MiaB" above.</span>';
        return;
    }
    box.innerHTML = domains.map(d => {
        const safe = _mbEscape(d);
        const enc = encodeURIComponent(d);
        return `<span class="tag is-medium is-info is-light">
            ${safe}
            <button class="delete is-small" title="Remove ${safe}" onclick="removeMailAdminManagedDomain('${enc}')"></button>
        </span>`;
    }).join(' ');
}

async function loadMailAdminManagedDomains() {
    const box = document.getElementById('mail-admin-managed-domains-box');
    if (!box) return;
    if (typeof hasPermission === 'function' && !hasPermission('MailMiabAdmin')) {
        box.classList.add('is-hidden');
        return;
    }
    box.classList.remove('is-hidden');
    try {
        const resp = await api.getMailAdminManagedDomains();
        _renderManagedDomainChips(resp.domains || []);
    } catch (err) {
        const chips = document.getElementById('mail-admin-managed-domains-chips');
        if (chips) chips.innerHTML = `<span class="has-text-danger is-size-7">Failed to load: ${_mbEscape(err.message || err)}</span>`;
    }
}

async function _putManagedDomains(domains) {
    const resp = await api.setMailAdminManagedDomains(domains);
    _renderManagedDomainChips(resp.domains || []);
    return resp;
}

async function _currentManagedDomains() {
    const resp = await api.getMailAdminManagedDomains();
    return (resp.domains || []).slice();
}

async function addMailAdminManagedDomain() {
    const input = document.getElementById('mail-admin-add-domain-input');
    if (!input) return;
    const v = (input.value || '').trim().toLowerCase();
    if (!v) return;
    try {
        const current = await _currentManagedDomains();
        if (current.includes(v)) {
            _mbToast('warning', `${v} is already in the list.`);
            input.value = '';
            return;
        }
        await _putManagedDomains([...current, v]);
        input.value = '';
        _mbToast('success', `Added ${v}.`);
    } catch (err) {
        _mbErr('Add failed', err);
    }
}

async function removeMailAdminManagedDomain(domainEnc) {
    const domain = decodeURIComponent(domainEnc);
    if (!confirm(`Remove ${domain} from the managed-domains list? Users will no longer see it in the new-mailbox dropdown.`)) {
        return;
    }
    try {
        const current = await _currentManagedDomains();
        await _putManagedDomains(current.filter(d => d !== domain));
        _mbToast('success', `Removed ${domain}.`);
    } catch (err) {
        _mbErr('Remove failed', err);
    }
}

async function importMailAdminManagedDomains() {
    const btn = document.getElementById('mail-admin-import-domains-btn');
    if (btn) { btn.classList.add('is-loading'); btn.disabled = true; }
    try {
        const resp = await api.importMailAdminDomains();
        _mbToast('success', `Imported ${resp.count} domain(s) from MiaB.`);
        await loadMailAdminManagedDomains();
    } catch (err) {
        _mbErr('Import failed', err);
    } finally {
        if (btn) { btn.classList.remove('is-loading'); btn.disabled = false; }
    }
}

// ---------- Per-domain pricing (BillingAdmin) ----------

async function reloadMailDomainPricing() {
    const box = document.getElementById('mail-admin-pricing-box');
    const tbody = document.getElementById('mail-admin-pricing-tbody');
    if (!box || !tbody) return;
    // Only show the panel to BillingAdmins.
    if (typeof hasPermission === 'function' && !hasPermission('BillingAdmin')) {
        box.classList.add('is-hidden');
        return;
    }
    box.classList.remove('is-hidden');
    tbody.innerHTML = '<tr><td colspan="6" class="has-text-centered has-text-grey">Loading&hellip;</td></tr>';
    try {
        const resp = await api.listMailDomainPricing();
        const rows = [];
        rows.push(_renderPricingRow(resp.default, true));
        for (const p of (resp.pricing || [])) {
            rows.push(_renderPricingRow(p, false));
        }
        tbody.innerHTML = rows.join('') ||
            '<tr><td colspan="6" class="has-text-centered has-text-grey">No domains configured.</td></tr>';
    } catch (err) {
        tbody.innerHTML = `<tr><td colspan="6" class="has-text-danger">Failed to load pricing: ${err.message || err}</td></tr>`;
    }
}

function _pricingCell(value) {
    if (value === null || value === undefined || value === '') {
        return '<span class="has-text-grey">(default)</span>';
    }
    return String(value);
}

function _renderPricingRow(p, isDefault) {
    const dom = (p && p.domain) || '';
    const label = isDefault
        ? '<strong>default</strong> <span class="tag is-info is-light is-size-7">platform-wide</span>'
        : `<code>${dom}</code>`;
    const enabledLabel = p.mailbox_enabled === false
        ? '<span class="tag is-warning is-light">disabled</span>'
        : '<span class="tag is-success is-light">enabled</span>';
    const safe = JSON.stringify({
        domain: dom,
        mailbox_daily_scrip: p.mailbox_daily_scrip || '',
        mailbox_enabled: p.mailbox_enabled !== false,
        alias_create_scrip: p.alias_create_scrip || '',
        storage_scrip_per_gb: p.storage_scrip_per_gb || '',
    }).replace(/"/g, '&quot;');
    return `<tr>
        <td>${label}</td>
        <td>${_pricingCell(p.mailbox_daily_scrip)}</td>
        <td>${enabledLabel}</td>
        <td>${_pricingCell(p.alias_create_scrip)}</td>
        <td>${_pricingCell(p.storage_scrip_per_gb)}</td>
        <td><button class="button is-small is-info is-light" onclick='openMailPricingEditModal(${safe})'>Edit</button></td>
    </tr>`;
}

function openMailPricingEditModal(row) {
    const modal = document.getElementById('mail-pricing-edit-modal');
    if (!modal) return;
    document.getElementById('mail-pricing-edit-domain').textContent = row.domain || 'default';
    document.getElementById('mail-pricing-edit-mailbox').value = row.mailbox_daily_scrip || '';
    document.getElementById('mail-pricing-edit-mailbox-enabled').checked = row.mailbox_enabled !== false;
    document.getElementById('mail-pricing-edit-alias').value = row.alias_create_scrip || '';
    document.getElementById('mail-pricing-edit-storage').value = row.storage_scrip_per_gb || '';
    modal.dataset.domain = row.domain;
    modal.classList.add('is-active');
}

function closeMailPricingEditModal() {
    const modal = document.getElementById('mail-pricing-edit-modal');
    if (modal) modal.classList.remove('is-active');
}

async function submitMailDomainPricing() {
    const modal = document.getElementById('mail-pricing-edit-modal');
    const domain = modal && modal.dataset.domain;
    if (!domain) return;
    const body = {
        mailbox_daily_scrip: document.getElementById('mail-pricing-edit-mailbox').value.trim(),
        mailbox_enabled: document.getElementById('mail-pricing-edit-mailbox-enabled').checked,
        alias_create_scrip: document.getElementById('mail-pricing-edit-alias').value.trim(),
        storage_scrip_per_gb: document.getElementById('mail-pricing-edit-storage').value.trim(),
    };
    const btn = document.getElementById('mail-pricing-edit-save-btn');
    if (btn) { btn.classList.add('is-loading'); btn.disabled = true; }
    try {
        await api.upsertMailDomainPricing(domain, body);
        _mbToast('success', `Pricing for ${domain} saved.`);
        closeMailPricingEditModal();
        await reloadMailDomainPricing();
    } catch (err) {
        _mbErr('Save failed', err);
    } finally {
        if (btn) { btn.classList.remove('is-loading'); btn.disabled = false; }
    }
}

async function loadMailAdminDomainStats() {
    const el = document.getElementById('mail-admin-domain-stats');
    if (!el) return;
    el.innerHTML = '';
    try {
        const resp = await api.getMailAdminDomainStats();
        const stats = (resp && resp.stats) || [];
        if (!stats.length) {
            el.innerHTML = '<div class="column"><p class="has-text-grey is-size-7">No mail addresses tracked yet.</p></div>';
            return;
        }
        el.innerHTML = stats.map(s => {
            const dom = _mbEscape(s.domain || '');
            const acc = Number(s.account_count || 0);
            const ali = Number(s.alias_count || 0);
            return `
                <div class="column is-one-quarter-desktop is-half-tablet">
                    <div class="box p-3" style="cursor: pointer;" onclick="_mbFilterByDomain('${dom.replace(/'/g, "\\'")}')">
                        <p class="heading mb-1">${dom || '(no domain)'}</p>
                        <div class="level is-mobile mb-0">
                            <div class="level-item has-text-centered">
                                <div>
                                    <p class="heading is-size-7">Mailboxes</p>
                                    <p class="title is-5 mb-0">${acc}</p>
                                </div>
                            </div>
                            <div class="level-item has-text-centered">
                                <div>
                                    <p class="heading is-size-7">Aliases</p>
                                    <p class="title is-5 mb-0">${ali}</p>
                                </div>
                            </div>
                        </div>
                    </div>
                </div>`;
        }).join('');
    } catch (err) {
        el.innerHTML = `<div class="column"><p class="has-text-danger is-size-7">${_mbEscape(err.message || err)}</p></div>`;
    }
}

function _mbFilterByDomain(domain) {
    const input = document.getElementById('mail-admin-filter-domain');
    if (input) input.value = domain || '';
    if (typeof reloadMailAdminAccounts === 'function') reloadMailAdminAccounts();
}

async function loadMailAdminStatus() {
    const el = document.getElementById('mail-admin-status');
    if (!el) return;
    el.innerHTML = '<p class="has-text-grey">Loading status&hellip;</p>';
    try {
        const status = await api.getMailAdminStatus();
        const ok = !!status.configured;
        const cls = ok ? 'is-success' : 'is-warning';
        const lines = [];
        lines.push(`<strong>MiaB:</strong> ${ok ? 'Configured' : 'Not configured'}`);
        if (status.base_url) lines.push(`<span class="is-size-7">${_mbEscape(status.base_url)}</span>`);
        if (status.domains_count != null) lines.push(`<span class="is-size-7">Domains: ${status.domains_count}</span>`);
        if (status.users_count != null) lines.push(`<span class="is-size-7">Users: ${status.users_count}</span>`);
        if (status.aliases_count != null) lines.push(`<span class="is-size-7">Aliases: ${status.aliases_count}</span>`);
        if (status.last_sync_at) lines.push(`<span class="is-size-7">Last sync: ${_mbEscape(_mbFmtDate(status.last_sync_at))}</span>`);
        el.className = `notification ${cls} is-light mb-4`;
        el.innerHTML = lines.join(' &middot; ');
    } catch (err) {
        el.className = 'notification is-danger is-light mb-4';
        el.innerHTML = `<strong>Status error:</strong> ${_mbEscape(err.message || err)}`;
    }
}

async function reloadMailAdminAccounts() {
    mailAdminState.accounts = [];
    mailAdminState.offset = 0;
    mailAdminState.filterStatus = (document.getElementById('mail-admin-filter-status') || {}).value || '';
    mailAdminState.filterDomain = (document.getElementById('mail-admin-filter-domain') || {}).value || '';
    mailAdminState.filterSearch = (document.getElementById('mail-admin-filter-search') || {}).value || '';
    await loadMailAdminAccountsPage(true);
}

async function loadMailAdminAccountsPage(replace = false) {
    const tbody = document.getElementById('mail-admin-accounts-tbody');
    if (replace && tbody) tbody.innerHTML = '<tr><td colspan="8" class="has-text-centered has-text-grey">Loading&hellip;</td></tr>';
    try {
        const resp = await api.listMailAdminAccounts({
            status: mailAdminState.filterStatus || null,
            domain: mailAdminState.filterDomain || null,
            search: mailAdminState.filterSearch || null,
            limit: mailAdminState.limit,
            offset: mailAdminState.offset,
        });
        const items = (resp && resp.accounts) || [];
        if (replace) mailAdminState.accounts = items;
        else mailAdminState.accounts = mailAdminState.accounts.concat(items);
        const total = resp && (resp.total != null ? resp.total : null);
        mailAdminState.hasMore = total != null
            ? mailAdminState.accounts.length < total
            : items.length === mailAdminState.limit;
        mailAdminState.offset = mailAdminState.accounts.length;
        const more = document.getElementById('mail-admin-accounts-load-more');
        if (more) more.classList.toggle('is-hidden', !mailAdminState.hasMore);
        renderMailAdminAccounts();
    } catch (err) {
        if (tbody) tbody.innerHTML = `<tr><td colspan="8" class="has-text-danger">${_mbEscape(err.message || err)}</td></tr>`;
        _mbErr('Failed to load accounts', err);
    }
}

async function loadMoreMailAdminAccounts() {
    await loadMailAdminAccountsPage(false);
}

function renderMailAdminAccounts() {
    const tbody = document.getElementById('mail-admin-accounts-tbody');
    if (!tbody) return;
    if (mailAdminState.accounts.length === 0) {
        tbody.innerHTML = '<tr><td colspan="8" class="has-text-centered has-text-grey">No accounts.</td></tr>';
        return;
    }
    tbody.innerHTML = mailAdminState.accounts.map(a => {
        const statusTag = a.status === 'active' ? 'is-success'
            : a.status === 'suspended' ? 'is-warning'
            : a.status === 'deleted' ? 'is-light'
            : '';
        return `<tr>
            <td class="is-size-7">${a.id}</td>
            <td class="is-size-7">${_mbEscape(a.email)}</td>
            <td class="is-size-7">${a.owner_user_id != null ? a.owner_user_id : ''}</td>
            <td class="is-size-7">${_mbEscape(a.address_type || '')}</td>
            <td><span class="tag ${statusTag} is-small">${_mbEscape(a.status || '')}</span></td>
            <td class="is-size-7">${a.quota_mb != null ? `${a.quota_mb} MB` : ''}</td>
            <td class="is-size-7">${_mbEscape(_mbFmtDate(a.created_at))}</td>
            <td>
                <button class="button is-small is-danger is-light" onclick="deleteMailAdminAccountById(${a.id})" ${a.status === 'deleted' ? 'disabled' : ''}>
                    <span class="icon"><i class="fas fa-trash"></i></span>
                </button>
            </td>
        </tr>`;
    }).join('');
}

async function deleteMailAdminAccountById(id) {
    if (!confirm('Delete this mail account? This will also remove the user from MiaB.')) return;
    try {
        await api.deleteMailAdminAccount(id);
        _mbToast('success', 'Account deleted.');
        await reloadMailAdminAccounts();
    } catch (err) {
        _mbErr('Delete failed', err);
    }
}

function openProvisionMailAdminModal() {
    const modal = document.getElementById('provision-mail-admin-modal');
    if (!modal) return;
    const local = document.getElementById('provision-mail-local');
    if (local) local.value = '';
    document.getElementById('provision-mail-owner').value = state.user ? String(state.user.id) : '';
    document.getElementById('provision-mail-type').value = 'additional';
    document.getElementById('provision-mail-quota').value = '';
    document.getElementById('provision-mail-privileges').value = '';
    const r = document.getElementById('provision-mail-result');
    if (r) r.classList.add('is-hidden');
    const errBox = document.getElementById('provision-mail-error');
    if (errBox) errBox.classList.add('is-hidden');
    modal.classList.add('is-active');
    _populateAdminMailDomainSelect().catch(() => {});
}

async function _populateAdminMailDomainSelect() {
    const sel = document.getElementById('provision-mail-domain');
    if (!sel) return;
    sel.innerHTML = '<option value="">(loading domains...)</option>';
    try {
        const resp = await api.listMailAdminDomains();
        const domains = (resp && resp.domains) || [];
        if (domains.length === 0) {
            sel.innerHTML = '<option value="">(no domains configured)</option>';
            return;
        }
        sel.innerHTML = domains.map(d =>
            `<option value="${_mbEscape(d)}">${_mbEscape(d)}</option>`
        ).join('');
    } catch (err) {
        sel.innerHTML = '<option value="">(failed to load domains)</option>';
        console.error('Failed to load admin mail domains', err);
    }
}

function _showProvisionMailError(msg) {
    const box = document.getElementById('provision-mail-error');
    const txt = document.getElementById('provision-mail-error-text');
    if (txt) txt.textContent = msg;
    if (box) box.classList.remove('is-hidden');
}

function closeProvisionMailAdminModal() {
    const modal = document.getElementById('provision-mail-admin-modal');
    if (modal) modal.classList.remove('is-active');
    reloadMailAdminAccounts().catch(() => {});
}

async function submitProvisionMailAdmin() {
    const errBox = document.getElementById('provision-mail-error');
    if (errBox) errBox.classList.add('is-hidden');
    const local = (document.getElementById('provision-mail-local').value || '').trim().toLowerCase();
    const domain = (document.getElementById('provision-mail-domain').value || '').trim().toLowerCase();
    const owner = parseInt(document.getElementById('provision-mail-owner').value || '0', 10);
    const addressType = document.getElementById('provision-mail-type').value || 'additional';
    const quotaRaw = document.getElementById('provision-mail-quota').value;
    const quotaMb = quotaRaw ? parseInt(quotaRaw, 10) : null;
    const priv = document.getElementById('provision-mail-privileges').value || null;

    if (!local) { _showProvisionMailError('Mailbox name is required.'); return; }
    if (!domain) { _showProvisionMailError('Please select a domain.'); return; }
    if (!/^[a-z0-9._-]+$/i.test(local)) {
        _showProvisionMailError('Mailbox name may only contain letters, digits, dots, dashes, and underscores.');
        return;
    }
    if (!owner) { _showProvisionMailError('Owner user id is required.'); return; }
    const email = `${local}@${domain}`;
    const btn = document.getElementById('provision-mail-submit-btn');
    if (btn) { btn.classList.add('is-loading'); btn.disabled = true; }
    try {
        const resp = await api.provisionMailAdminAccount({
            email,
            owner_user_id: owner,
            address_type: addressType,
            quota_mb: quotaMb,
            privileges: priv ? [priv] : null,
        });
        const r = document.getElementById('provision-mail-result');
        const pwd = document.getElementById('provision-mail-result-password');
        if (pwd) pwd.textContent = (resp && resp.generated_password) || '(no password)';
        if (r) r.classList.remove('is-hidden');
        _mbToast('success', `Provisioned ${email}.`);
    } catch (err) {
        const msg = (err && err.message) || String(err);
        const status = err && err.status;
        const lower = msg.toLowerCase();
        if (status === 409 || lower.includes('already provisioned') || lower.includes('already exists')) {
            _showProvisionMailError(`The address ${email} is already taken. Try a different mailbox name.`);
        } else {
            _showProvisionMailError(`Provision failed: ${msg}`);
        }
    } finally {
        if (btn) { btn.classList.remove('is-loading'); btn.disabled = false; }
    }
}

async function runMailAdminSync(apply) {
    const out = document.getElementById('mail-admin-sync-result');
    const pre = document.getElementById('mail-admin-sync-result-pre');
    if (out) out.classList.remove('is-hidden');
    if (pre) pre.textContent = 'Running sync...';
    try {
        const resp = await api.syncMailAdmin({ apply: !!apply, prune_local: false });
        if (pre) pre.textContent = JSON.stringify(resp, null, 2);
    } catch (err) {
        if (pre) pre.textContent = `Error: ${err.message || err}`;
    }
}

async function confirmAndApplyMailAdminSync() {
    if (!confirm(
        'Apply MiaB sync? This will create/update/delete real mailboxes on the '
        + 'configured Mail-in-a-Box host to match local txwtf state. '
        + 'Run a dry-run first if you are not sure.'
    )) {
        return;
    }
    await runMailAdminSync(true);
    if (typeof reloadMailAdminAccounts === 'function') {
        reloadMailAdminAccounts().catch(() => {});
    }
}

function openCreateAliasModal() {
    const modal = document.getElementById('create-mail-alias-modal');
    if (!modal) return;
    const addr = document.getElementById('create-alias-address');
    const fwd = document.getElementById('create-alias-forwards');
    const perm = document.getElementById('create-alias-permitted');
    if (addr) addr.value = '';
    if (fwd) fwd.value = '';
    if (perm) perm.value = '';
    const r = document.getElementById('create-alias-result');
    if (r) r.classList.add('is-hidden');
    modal.classList.add('is-active');
}

function closeCreateAliasModal() {
    const modal = document.getElementById('create-mail-alias-modal');
    if (modal) modal.classList.remove('is-active');
    if (typeof reloadMailAdminAccounts === 'function') {
        reloadMailAdminAccounts().catch(() => {});
    }
}

function _mbParseAddressList(raw) {
    if (!raw) return [];
    return raw
        .split(/[\n,]+/)
        .map(s => s.trim())
        .filter(Boolean);
}

async function submitCreateAlias() {
    const address = (document.getElementById('create-alias-address').value || '').trim();
    const forwardsRaw = document.getElementById('create-alias-forwards').value || '';
    const permittedRaw = document.getElementById('create-alias-permitted').value || '';
    const forwards_to = _mbParseAddressList(forwardsRaw);
    const permitted_senders = _mbParseAddressList(permittedRaw);

    if (!address) { _mbToast('warning', 'Alias address is required.'); return; }
    if (forwards_to.length === 0) {
        _mbToast('warning', 'At least one forwarding address is required.');
        return;
    }

    const btn = document.getElementById('create-alias-submit-btn');
    if (btn) { btn.classList.add('is-loading'); btn.disabled = true; }
    try {
        const resp = await api.createMailAlias({
            address,
            forwards_to,
            permitted_senders: permitted_senders.length ? permitted_senders : null,
        });
        const r = document.getElementById('create-alias-result');
        const detail = document.getElementById('create-alias-result-detail');
        if (detail) {
            detail.textContent = `${resp && resp.address ? resp.address : address} → ${forwards_to.join(', ')}`;
        }
        if (r) r.classList.remove('is-hidden');
        _mbToast('success', `Alias ${address} created.`);
    } catch (err) {
        _mbErr('Create alias failed', err);
    } finally {
        if (btn) { btn.classList.remove('is-loading'); btn.disabled = false; }
    }
}

// ============================================================
// Recipient autocomplete (compose To/Cc/Bcc)
//
// Sources:
//   1. Recent senders/recipients cached in localStorage under
//      `mail_recipient_recents_v1`. Pushed by `_mbRecordRecipient()` on
//      every successful send (To/Cc/Bcc) and `_mbRecordSender()` on
//      every reading-pane open. LRU capped at MAIL_RECIPIENT_RECENTS_MAX.
//   2. Live `api.getMailSocialContacts` search across the caller's
//      followers + following (mutuals ranked first).
//   3. Live `api.getUsersPaginated` search by username/email when the
//      current token is >= 2 chars.
//
// All three sources are merged, de-duplicated by lowercased email, and shown
// as a popover anchored to the focused field. The active field uses
// comma-separated tokens; only the trailing (incomplete) token is used
// as the autocomplete query, and selection replaces that token in place.
// ============================================================

const MAIL_RECIPIENT_RECENTS_KEY = 'mail_recipient_recents_v1';
const MAIL_RECIPIENT_RECENTS_MAX = 50;
const _mbRecip = {
    activeFieldId: null,
    activeSugId: null,
    activeIndex: -1,
    suggestions: [],
    searchTimer: null,
    bound: false,
};

function _mbExtractEmail(raw) {
    if (!raw) return '';
    const s = String(raw).trim();
    const m = s.match(/<([^>]+)>/);
    const addr = (m ? m[1] : s).trim();
    return addr;
}

function _mbExtractName(raw) {
    if (!raw) return '';
    const s = String(raw).trim();
    const m = s.match(/^([^<]+)<[^>]+>\s*$/);
    return m ? m[1].trim().replace(/^"|"$/g, '') : '';
}

function _mbValidEmail(s) {
    return /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(String(s || ''));
}

function _mbLoadRecipientRecents() {
    try {
        const raw = localStorage.getItem(MAIL_RECIPIENT_RECENTS_KEY);
        const arr = raw ? JSON.parse(raw) : [];
        return Array.isArray(arr) ? arr : [];
    } catch (_) { return []; }
}

function _mbSaveRecipientRecents(arr) {
    try {
        localStorage.setItem(
            MAIL_RECIPIENT_RECENTS_KEY,
            JSON.stringify(arr.slice(0, MAIL_RECIPIENT_RECENTS_MAX))
        );
    } catch (_) { /* quota or disabled */ }
}

function _mbRecordRecipient(emailOrHeader, displayName) {
    const email = _mbExtractEmail(emailOrHeader);
    if (!_mbValidEmail(email)) return;
    const name = displayName || _mbExtractName(emailOrHeader) || '';
    const lc = email.toLowerCase();
    const recents = _mbLoadRecipientRecents().filter(r => (r && r.email || '').toLowerCase() !== lc);
    recents.unshift({ email, name, ts: Date.now() });
    _mbSaveRecipientRecents(recents);
}

function _mbRecordSender(headerVal) {
    if (!headerVal) return;
    _mbRecordRecipient(headerVal, _mbExtractName(headerVal));
}

function _mbCurrentRecipientToken(input) {
    const v = input.value || '';
    const caret = input.selectionStart != null ? input.selectionStart : v.length;
    const left = v.slice(0, caret);
    const idx = left.lastIndexOf(',');
    const start = idx < 0 ? 0 : idx + 1;
    const token = v.slice(start, caret);
    return { start, end: caret, token: token.trim(), leadingWs: token.length - token.replace(/^\s+/, '').length };
}

function _mbReplaceRecipientToken(input, replacement) {
    const v = input.value || '';
    const caret = input.selectionStart != null ? input.selectionStart : v.length;
    const left = v.slice(0, caret);
    const right = v.slice(caret);
    const idx = left.lastIndexOf(',');
    const start = idx < 0 ? 0 : idx + 1;
    const prefix = v.slice(0, start);
    const leading = prefix && !/[\s]$/.test(prefix) ? ' ' : '';
    // Insert "Name <email>" or just email if no name, then comma+space.
    const newLeft = prefix + leading + replacement + ', ';
    input.value = newLeft + right.replace(/^\s*,\s*/, '');
    const pos = newLeft.length;
    try { input.setSelectionRange(pos, pos); } catch (_) {}
    input.dispatchEvent(new Event('input', { bubbles: true }));
}

function _mbFormatRecipient(entry) {
    if (!entry || !entry.email) return '';
    return entry.name ? `${entry.name} <${entry.email}>` : entry.email;
}

function _mbBuildRecipientSuggestions(query, alreadyInField) {
    const q = (query || '').toLowerCase();
    const seen = new Set(alreadyInField.map(e => e.toLowerCase()));
    const recents = _mbLoadRecipientRecents();
    const out = [];
    for (const r of recents) {
        if (!r || !r.email) continue;
        const lc = r.email.toLowerCase();
        if (seen.has(lc)) continue;
        if (!q || lc.includes(q) || (r.name || '').toLowerCase().includes(q)) {
            out.push({ source: 'recent', email: r.email, name: r.name || '' });
            seen.add(lc);
        }
        if (out.length >= 10) break;
    }
    return out;
}

function _mbAlreadyInField(input) {
    return (input.value || '')
        .split(',')
        .map(s => _mbExtractEmail(s))
        .filter(Boolean);
}

async function _mbFetchUserSuggestions(query) {
    if (!query || query.length < 2) return [];
    try {
        const result = await api.getUsersPaginated({
            username: query,
            limit: 8,
            orderBy: 'username',
        });
        const users = (result && result.users) || [];
        return users
            .filter(u => u && u.email)
            .map(u => ({ source: 'directory', email: u.email, name: u.name || u.username || '' }));
    } catch (_) { return []; }
}

async function _mbFetchSocialContactSuggestions(query) {
    // Pull from the caller's social graph (followers + following). Allowed
    // for any non-empty query, and also for the empty query so that
    // focusing an empty To: field surfaces frequent collaborators.
    try {
        const result = await api.getMailSocialContacts(query || '', 8);
        const contacts = (result && result.contacts) || [];
        return contacts
            .filter(c => c && c.email)
            .map(c => ({ source: c.source || 'following', email: c.email, name: c.name || c.username || '' }));
    } catch (_) { return []; }
}

function _mbRenderRecipientSuggestions(items) {
    const box = document.getElementById(_mbRecip.activeSugId);
    if (!box) return;
    _mbRecip.suggestions = items;
    if (!items.length) {
        box.hidden = true;
        box.innerHTML = '';
        _mbRecip.activeIndex = -1;
        return;
    }
    box.innerHTML = items.map((it, i) => {
        const meta = it.name ? `<span class="mail-recip-meta">${_mbEscape(it.name)}</span>` : '';
        const src = it.source || 'directory';
        return `<div class="mail-recip-item${i === _mbRecip.activeIndex ? ' is-active' : ''}" data-recip-idx="${i}">
            <span class="mail-recip-email">${_mbEscape(it.email)}</span>
            ${meta}
            <span class="mail-recip-source mail-recip-source-${_mbEscape(src)}">${_mbEscape(src)}</span>
        </div>`;
    }).join('');
    box.hidden = false;
    // Wire mousedown (not click) so the input doesn't lose focus first.
    box.querySelectorAll('.mail-recip-item').forEach(el => {
        el.addEventListener('mousedown', (ev) => {
            ev.preventDefault();
            const idx = parseInt(el.getAttribute('data-recip-idx'), 10);
            _mbApplyRecipientSuggestion(idx);
        });
    });
}

function _mbApplyRecipientSuggestion(idx) {
    const fieldId = _mbRecip.activeFieldId;
    const input = fieldId ? document.getElementById(fieldId) : null;
    const item = _mbRecip.suggestions[idx];
    if (!input || !item) return;
    _mbReplaceRecipientToken(input, _mbFormatRecipient(item));
    _mbHideRecipientSuggestions();
}

function _mbHideRecipientSuggestions() {
    const box = _mbRecip.activeSugId && document.getElementById(_mbRecip.activeSugId);
    if (box) { box.hidden = true; box.innerHTML = ''; }
    _mbRecip.suggestions = [];
    _mbRecip.activeIndex = -1;
}

async function _mbHandleRecipientInput(input) {
    _mbRecip.activeFieldId = input.id;
    _mbRecip.activeSugId = input.id + '-suggestions';
    const { token } = _mbCurrentRecipientToken(input);
    if (_mbRecip.searchTimer) { clearTimeout(_mbRecip.searchTimer); _mbRecip.searchTimer = null; }
    const already = _mbAlreadyInField(input);
    // Always render recents synchronously for snappy feel; merge social-graph
    // and directory hits when they arrive.
    const recents = _mbBuildRecipientSuggestions(token, already);
    _mbRenderRecipientSuggestions(recents);
    // Debounce both remote calls; fire them in parallel so the slowest
    // doesn't gate the other. Social graph hits are valid even with an
    // empty token (surfaces frequent collaborators on focus); directory
    // search still requires >=2 chars to avoid scanning all users.
    _mbRecip.searchTimer = setTimeout(async () => {
        const [social, dir] = await Promise.all([
            _mbFetchSocialContactSuggestions(token),
            _mbFetchUserSuggestions(token),
        ]);
        const seen = new Set(recents.map(r => r.email.toLowerCase()));
        for (const a of already) seen.add(a.toLowerCase());
        const merged = recents.slice();
        // Social first (mutual/following/followers), then directory, capped at 12.
        for (const list of [social, dir]) {
            for (const item of list) {
                const lc = (item.email || '').toLowerCase();
                if (!lc || seen.has(lc)) continue;
                merged.push(item);
                seen.add(lc);
                if (merged.length >= 12) break;
            }
            if (merged.length >= 12) break;
        }
        _mbRenderRecipientSuggestions(merged);
    }, 200);
}

function _mbHandleRecipientKeyDown(input, ev) {
    const items = _mbRecip.suggestions;
    if (!items.length) return;
    if (ev.key === 'ArrowDown') {
        ev.preventDefault();
        _mbRecip.activeIndex = (_mbRecip.activeIndex + 1) % items.length;
        _mbRenderRecipientSuggestions(items);
    } else if (ev.key === 'ArrowUp') {
        ev.preventDefault();
        _mbRecip.activeIndex = (_mbRecip.activeIndex - 1 + items.length) % items.length;
        _mbRenderRecipientSuggestions(items);
    } else if (ev.key === 'Enter' || ev.key === 'Tab') {
        if (_mbRecip.activeIndex >= 0) {
            ev.preventDefault();
            _mbApplyRecipientSuggestion(_mbRecip.activeIndex);
        }
    } else if (ev.key === 'Escape') {
        _mbHideRecipientSuggestions();
    }
}

function _mbBindRecipientAutocomplete() {
    if (_mbRecip.bound) return;
    const ids = ['mail-compose-to', 'mail-compose-cc', 'mail-compose-bcc'];
    for (const id of ids) {
        const el = document.getElementById(id);
        if (!el) continue;
        el.addEventListener('input', () => _mbHandleRecipientInput(el));
        el.addEventListener('focus', () => _mbHandleRecipientInput(el));
        el.addEventListener('keydown', (ev) => _mbHandleRecipientKeyDown(el, ev));
        el.addEventListener('blur', () => {
            // Defer hide so mousedown on a suggestion still wins.
            setTimeout(() => {
                if (_mbRecip.activeFieldId === el.id) _mbHideRecipientSuggestions();
            }, 120);
        });
    }
    _mbRecip.bound = true;
}

// ============================================================
// Compose: "Attach from my files" picker
//
// Lets a user attach files already in their `UserFile` set (the same
// pool that posts and DMs draw from, exposed at `GET /social/files`)
// to an outbound mail message without having to re-upload them. The
// staged attachment carries `source: 'existing'` and a `file_id`,
// which `submitMailCompose` splits out into the request body's
// `existing_file_ids` list so the server can hydrate bytes from
// storage instead of an inline base64 payload.
// ============================================================

const _mbFilePicker = {
    files: [],
    selected: new Set(),
    loading: false,
    search: '',
};

async function openMailComposeFilesPickerModal() {
    const modal = document.getElementById('mail-attach-files-modal');
    if (!modal) {
        _mbToast('warning', 'File picker modal not present on this page.');
        return;
    }
    _mbFilePicker.selected = new Set();
    const searchInput = document.getElementById('mail-attach-files-search');
    if (searchInput) searchInput.value = '';
    _mbFilePicker.search = '';
    modal.classList.add('is-active');
    await _mbLoadFilePicker();
}

function closeMailComposeFilesPickerModal() {
    const modal = document.getElementById('mail-attach-files-modal');
    if (modal) modal.classList.remove('is-active');
    _mbFilePicker.selected = new Set();
}

async function _mbLoadFilePicker() {
    const wrap = document.getElementById('mail-attach-files-list');
    if (!wrap) return;
    if (_mbFilePicker.loading) return;
    _mbFilePicker.loading = true;
    wrap.innerHTML = '<p class="has-text-grey is-size-7">Loading…</p>';
    try {
        const resp = await api.listMyUserFiles({
            search: _mbFilePicker.search || null,
            limit: 100,
        });
        _mbFilePicker.files = (resp && resp.files) || [];
        _mbRenderFilePicker();
    } catch (err) {
        wrap.innerHTML = `<p class="has-text-danger is-size-7">${_mbEscape(err && err.message || String(err))}</p>`;
    } finally {
        _mbFilePicker.loading = false;
    }
}

function _mbHandleFilePickerSearch(value) {
    _mbFilePicker.search = String(value || '').trim();
    // Debounce to avoid request-per-keystroke.
    if (_mbFilePicker._timer) clearTimeout(_mbFilePicker._timer);
    _mbFilePicker._timer = setTimeout(() => _mbLoadFilePicker(), 250);
}

function _mbRenderFilePicker() {
    const wrap = document.getElementById('mail-attach-files-list');
    if (!wrap) return;
    if (!_mbFilePicker.files.length) {
        wrap.innerHTML = '<p class="has-text-grey is-size-7">No files found. Upload files via the media picker first.</p>';
    } else {
        wrap.innerHTML = _mbFilePicker.files.map(f => {
            const checked = _mbFilePicker.selected.has(f.id) ? 'checked' : '';
            return `<label class="mail-attach-files-row" data-file-id="${f.id}">
                <input type="checkbox" class="mr-2" ${checked} onchange="_mbToggleFilePickerSelection(${f.id}, this.checked)">
                <span class="mail-attach-files-name">${_mbEscape(f.original_name || '')}</span>
                <span class="has-text-grey is-size-7 ml-2">(${_mbEscape(f.mime_type || '')}, ${_mbEscape(_mbFmtBytes(f.file_size || 0))})</span>
            </label>`;
        }).join('');
    }
    const countEl = document.getElementById('mail-attach-files-count');
    if (countEl) countEl.textContent = String(_mbFilePicker.selected.size);
    const btn = document.getElementById('mail-attach-files-add-btn');
    if (btn) btn.disabled = _mbFilePicker.selected.size === 0;
}

function _mbToggleFilePickerSelection(fileId, on) {
    if (on) _mbFilePicker.selected.add(fileId);
    else _mbFilePicker.selected.delete(fileId);
    _mbRenderFilePicker();
}

function confirmMailComposeFilesPicker() {
    const chosen = _mbFilePicker.files.filter(f => _mbFilePicker.selected.has(f.id));
    if (!chosen.length) {
        _mbToast('warning', 'Select at least one file.');
        return;
    }
    let total = _mbCompose.attachments.reduce((n, a) => n + a.size, 0);
    let added = 0;
    let skipped = 0;
    const existingIds = new Set(
        _mbCompose.attachments.filter(a => a.source === 'existing').map(a => a.file_id)
    );
    for (const f of chosen) {
        if (existingIds.has(f.id)) { skipped++; continue; }
        if (total + (f.file_size || 0) > _MAX_ATTACH_TOTAL) {
            _mbToast('warning', `Skipped ${f.original_name}: 25 MB total cap exceeded.`);
            continue;
        }
        _mbCompose.attachments.push({
            source: 'existing',
            file_id: f.id,
            filename: f.original_name,
            content_type: f.mime_type,
            size: f.file_size || 0,
        });
        total += f.file_size || 0;
        added++;
    }
    if (added) _mbRenderAttachmentList();
    if (skipped) _mbToast('info', `${skipped} already attached, skipped.`);
    closeMailComposeFilesPickerModal();
}

// ============================================================
// Reading pane: save a mail attachment to my UserFile set
// ============================================================

async function saveMailAttachmentToMyFiles(uid, attachmentIndex, btn) {
    const accountId = mailboxState.currentAccountId;
    const folder = mailboxState.currentFolder;
    if (accountId == null || !folder) {
        _mbToast('warning', 'No active mailbox folder.');
        return;
    }
    if (btn) { btn.classList.add('is-loading'); btn.disabled = true; }
    try {
        const resp = await api.saveMailAttachmentToFiles(
            accountId, folder, uid, attachmentIndex,
            { description: `Saved from mail (uid=${uid}, folder=${folder})` }
        );
        _mbToast('success', `Saved "${resp && resp.original_name || 'attachment'}" to your files.`);
        if (btn) {
            btn.classList.remove('is-link');
            btn.classList.add('is-success');
            // Replace label so the user sees the action completed.
            btn.innerHTML = '<span class="icon is-small"><i class="fas fa-check"></i></span><span>Saved</span>';
            btn.disabled = true;
        }
    } catch (err) {
        _mbErr('Save to files failed', err);
    } finally {
        if (btn && !btn.classList.contains('is-success')) {
            btn.classList.remove('is-loading');
            btn.disabled = false;
        }
    }
}

// ---------- Minimal styles for the mailbox screen ----------
(function injectMailboxStyles() {
    if (document.getElementById('mailbox-styles')) return;
    const style = document.createElement('style');
    style.id = 'mailbox-styles';
    style.textContent = `
        .mailbox-pane {
            background-color: var(--theme-surface, #2d2d44);
            border: 1px solid var(--theme-border, #3d3d5c);
            border-radius: 8px;
            box-shadow: 0 2px 6px rgba(0, 0, 0, 0.25);
            height: 100%;
            color: var(--theme-text-primary, #ffffff);
        }
        .mailbox-message-list { max-height: 65vh; overflow-y: auto; }
        .mailbox-message-row {
            padding: 0.5rem 0.6rem;
            border-bottom: 1px solid var(--theme-border, #3d3d5c);
            cursor: pointer;
            color: var(--theme-text-primary, #ffffff);
        }
        .mailbox-message-row:hover {
            background: var(--theme-surface-light, #3d3d5c);
        }
        .mailbox-message-active {
            background: color-mix(in srgb, var(--theme-primary, #667eea) 30%, var(--theme-surface, #2d2d44)) !important;
        }
        .mailbox-message-active .has-text-grey,
        .mailbox-message-active .has-text-grey-light {
            color: var(--theme-text-primary, #ffffff) !important;
            opacity: 0.85;
        }
        .mail-compose-drop.is-dragover {
            background: var(--theme-surface-light, #3d3d5c);
            border-color: var(--theme-primary, #667eea);
        }
        /* Fullscreen popout for a single message */
        .mailbox-popout-modal .modal-card {
            width: 95vw;
            max-width: 1400px;
            height: 92vh;
            max-height: 92vh;
        }
        .mailbox-popout-modal .modal-card-body {
            overflow: auto;
        }
        .mailbox-popout-modal iframe {
            min-height: 70vh !important;
        }
    `;
    document.head.appendChild(style);
})();
