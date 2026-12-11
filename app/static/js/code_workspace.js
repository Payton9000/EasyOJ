(function () {
    'use strict';

    function safeStorage(storageName) {
        try {
            var storage = window[storageName];
            var probe = '__easyoj_workspace_probe__';
            storage.setItem(probe, '1');
            storage.removeItem(probe);
            return storage;
        } catch (error) {
            return null;
        }
    }

    function createTextareaAdapter(editor) {
        return {
            isEnhanced: false,
            getValue: function () {
                return editor.value;
            },
            setValue: function (value) {
                editor.value = typeof value === 'string' ? value : '';
            },
            focus: function () {
                editor.focus();
            },
            replaceSelection: function (text) {
                var start = editor.selectionStart;
                var end = editor.selectionEnd;
                if (typeof editor.setRangeText === 'function') {
                    editor.setRangeText(text, start, end, 'end');
                } else {
                    document.execCommand('insertText', false, text);
                }
                editor.dispatchEvent(new Event('input', { bubbles: true }));
            },
            setLanguage: function () {}
        };
    }

    function initWorkspace(workspace) {
        var storage = safeStorage('localStorage');
        var sessionStore = safeStorage('sessionStorage');
        var editor = workspace.querySelector('[data-code-editor]');
        var input = workspace.querySelector('[data-custom-input]');
        var language = workspace.querySelector('[data-language-select]');
        var lineNumbers = workspace.querySelector('[data-line-numbers]');
        var runButton = workspace.querySelector('[data-run-code]');
        var submitButton = workspace.querySelector('[data-submit-code]');
        var form = workspace.querySelector('[data-workspace-form]');
        var result = workspace.querySelector('[data-run-result]');
        var draftStatus = workspace.querySelector('[data-draft-status]');
        var busy = false;
        var runController = null;
        var RUN_TIMEOUT_MS = 35000;
        var MAX_RENDER_CHARS = 65536;
        var draftTimer = null;
        var initialCode = editor ? editor.value : '';
        var currentLanguage = language ? language.value : '';
        var draftScope = workspace.dataset.draftScope || '';
        var workspaceKey = workspace.dataset.workspaceKey || '';
        var editorController;

        if (!editor || !language || !result) {
            return;
        }
        editorController = createTextareaAdapter(editor);

        function getAnonymousScope() {
            var key = 'easyoj:anonymous-draft-scope';
            if (draftScope || !sessionStore) {
                return draftScope || 'anonymous:' + Math.random().toString(36).slice(2);
            }
            try {
                var existing = sessionStore.getItem(key);
                if (existing) {
                    return existing;
                }
                var generated = 'anonymous:' + Math.random().toString(36).slice(2);
                sessionStore.setItem(key, generated);
                return generated;
            } catch (error) {
                return 'anonymous:' + Math.random().toString(36).slice(2);
            }
        }

        function migrateAnonymousDrafts(userScope) {
            // Drafts are namespaced by scope, so signing in changed the key and the
            // editor came up empty on a problem the student had just been writing.
            if (!storage || !sessionStore || !userScope) {
                return;
            }
            try {
                var anonymousScope = sessionStore.getItem('easyoj:anonymous-draft-scope');
                if (!anonymousScope || anonymousScope === userScope) {
                    return;
                }
                var prefix = 'easyoj:draft:' + anonymousScope + ':';
                var staleKeys = [];
                for (var i = 0; i < storage.length; i += 1) {
                    var key = storage.key(i);
                    if (key && key.indexOf(prefix) === 0) {
                        staleKeys.push(key);
                    }
                }
                staleKeys.forEach(function (key) {
                    var target = 'easyoj:draft:' + userScope + ':' + key.slice(prefix.length);
                    if (storage.getItem(target) === null) {
                        storage.setItem(target, storage.getItem(key));
                    }
                    storage.removeItem(key);
                });
                sessionStore.removeItem('easyoj:anonymous-draft-scope');
            } catch (error) {
                // Never let draft migration break the editor.
            }
        }

        if (draftScope) {
            migrateAnonymousDrafts(draftScope);
        }
        draftScope = getAnonymousScope();

        function draftKey() {
            return 'easyoj:draft:' + draftScope + ':' + workspaceKey + ':' + currentLanguage;
        }

        function setDraftStatus(message) {
            if (draftStatus) {
                draftStatus.textContent = message;
            }
        }

        var lastLineCount = 0;
        var scrollRafId = null;
        var escapeTabMode = false;

        function countLines(text) {
            var count = 1;
            var pos = -1;
            while ((pos = text.indexOf('\n', pos + 1)) !== -1) {
                count += 1;
            }
            return count;
        }

        function syncLineNumberScroll() {
            if (!lineNumbers || editorController.isEnhanced || scrollRafId !== null) {
                return;
            }
            scrollRafId = window.requestAnimationFrame(function () {
                scrollRafId = null;
                lineNumbers.scrollTop = editor.scrollTop;
            });
        }

        function updateLineNumbers() {
            if (!lineNumbers || editorController.isEnhanced) {
                return;
            }
            var count = countLines(editorController.getValue());
            if (count !== lastLineCount) {
                lastLineCount = count;
                var lines = new Array(count);
                for (var i = 0; i < count; i += 1) {
                    lines[i] = String(i + 1);
                }
                lineNumbers.textContent = lines.join('\n');
            }
            lineNumbers.scrollTop = editor.scrollTop;
        }

        function evictOtherDrafts(keepKey) {
            if (!storage) {
                return false;
            }
            var removed = false;
            try {
                var keys = [];
                for (var i = 0; i < storage.length; i += 1) {
                    var k = storage.key(i);
                    if (k && k.indexOf('easyoj:draft:') === 0 && k !== keepKey) {
                        keys.push(k);
                    }
                }
                for (var j = 0; j < keys.length; j += 1) {
                    storage.removeItem(keys[j]);
                    removed = true;
                }
            } catch (e) {
                return removed;
            }
            return removed;
        }

        function persistDraft() {
            if (!storage) {
                return;
            }
            var key = draftKey();
            var value = editorController.getValue();
            if (value && value.length > 262144) {
                setDraftStatus(workspace.dataset.draftSaveFailed || workspace.dataset.requestFailed || '');
                return;
            }
            try {
                if (value) {
                    storage.setItem(key, value);
                } else {
                    storage.removeItem(key);
                }
                setDraftStatus(workspace.dataset.draftSaved);
            } catch (error) {
                if (value && evictOtherDrafts(key)) {
                    try {
                        storage.setItem(key, value);
                        setDraftStatus(workspace.dataset.draftSaved);
                        return;
                    } catch (retryErr) {
                        // Fall through to status warning.
                    }
                }
                setDraftStatus(workspace.dataset.draftSaveFailed || workspace.dataset.requestFailed || '');
            }
        }

        function scheduleDraftSave() {
            if (draftTimer !== null) {
                window.clearTimeout(draftTimer);
            }
            draftTimer = window.setTimeout(function () {
                draftTimer = null;
                persistDraft();
            }, 450);
        }

        function flushDraftSave() {
            if (draftTimer !== null) {
                window.clearTimeout(draftTimer);
                draftTimer = null;
            }
            persistDraft();
        }

        function readSessionValue(key) {
            if (!sessionStore) {
                return null;
            }
            try {
                return sessionStore.getItem(key);
            } catch (error) {
                return null;
            }
        }

        function consumeCompletedSubmission() {
            // Clear the submission markers but keep the draft: after a wrong answer
            // the student comes straight back here to fix their code, and deleting
            // it forced them to copy it out of the submission page by hand.
            var completed = readSessionValue('easyoj:submission-complete');
            if (!completed) {
                return;
            }
            try {
                var marker = JSON.parse(completed);
                if (marker.key === draftKey()) {
                    setDraftStatus(workspace.dataset.draftSubmitted || workspace.dataset.draftSaved);
                    sessionStore.removeItem('easyoj:submission-complete');
                    sessionStore.removeItem('easyoj:submission-pending');
                }
            } catch (error) {
                // Ignore malformed session state and keep the user's draft safe.
            }
        }

        function markSubmissionPending() {
            if (!sessionStore) {
                return;
            }
            try {
                sessionStore.setItem('easyoj:submission-pending', JSON.stringify({
                    key: draftKey(),
                    createdAt: Date.now()
                }));
            } catch (error) {
                // Submission must remain usable when sessionStorage is unavailable.
            }
        }

        function expireOldSubmissionMarker() {
            var pending = readSessionValue('easyoj:submission-pending');
            if (!pending || !sessionStore) {
                return;
            }
            try {
                if (Date.now() - JSON.parse(pending).createdAt > 60 * 60 * 1000) {
                    sessionStore.removeItem('easyoj:submission-pending');
                }
            } catch (error) {
                sessionStore.removeItem('easyoj:submission-pending');
            }
        }

        function loadDraft(useInitialCode) {
            var draft = null;
            if (storage) {
                try {
                    draft = storage.getItem(draftKey());
                } catch (error) {
                    draft = null;
                }
            }
            var value = (useInitialCode && initialCode) ? initialCode : (draft !== null ? draft : '');
            editorController.setValue(value);
            updateLineNumbers();
        }

        function insertText(text) {
            editorController.replaceSelection(text);
        }

        function indentSelection() {
            var start = editor.selectionStart;
            var end = editor.selectionEnd;
            var value = editorController.getValue();
            var lineStart = start === 0 ? 0 : value.lastIndexOf('\n', start - 1) + 1;
            var selectedEnd = value.indexOf('\n', end);
            if (selectedEnd === -1) {
                selectedEnd = value.length;
            }
            var selected = value.slice(lineStart, selectedEnd);
            var indented = selected.split('\n').map(function (line) {
                return '    ' + line;
            }).join('\n');
            if (typeof editor.setRangeText === 'function') {
                editor.setRangeText(indented, lineStart, selectedEnd, 'select');
            } else {
                editor.value = value.slice(0, lineStart) + indented + value.slice(selectedEnd);
            }
            editor.selectionStart = lineStart;
            editor.selectionEnd = lineStart + indented.length;
            editor.dispatchEvent(new Event('input', { bubbles: true }));
        }

        function setResultText(selector, text) {
            var el = result ? result.querySelector(selector) : null;
            if (el) {
                el.textContent = text;
            }
        }

        function setBusy(value, stateText) {
            busy = value;
            result.setAttribute('aria-busy', value ? 'true' : 'false');
            if (runButton) {
                var runDisabled = value || workspace.dataset.authenticated !== 'true';
                runButton.disabled = runDisabled;
                runButton.setAttribute('aria-disabled', runDisabled ? 'true' : 'false');
            }
            if (submitButton) {
                var submitDisabled = value || workspace.dataset.authenticated !== 'true';
                submitButton.disabled = submitDisabled;
                submitButton.setAttribute('aria-disabled', submitDisabled ? 'true' : 'false');
            }
            if (stateText) {
                setResultText('[data-result-status]', stateText);
            }
        }

        function truncateText(text) {
            if (typeof text !== 'string') {
                return '';
            }
            if (text.length <= MAX_RENDER_CHARS) {
                return text;
            }
            return text.slice(0, MAX_RENDER_CHARS) + '\n' + (workspace.dataset.outputTruncated || '... [truncated]');
        }

        function showResult(payload, failed) {
            var data = payload && payload.result ? payload.result :
                (payload && payload.data ? payload.data : (payload || {}));
            var output = truncateText(data.output || data.stdout || '');
            var error = truncateText(data.error || data.message || '');
            var status = data.status || '';
            var localizedStatus = statusLabels[status] || status;
            var isError = Boolean(failed || (status && status !== 'OK' && status !== 'AC'));
            var panelText = output && error
                ? (output + '\n\n' + error)
                : (output || error || localizedStatus || workspace.dataset.ready);
            setResultText('[data-result-status]', localizedStatus || (failed ? workspace.dataset.requestFailed : workspace.dataset.ready));
            setResultText('[data-result-panel="output"]', panelText);
            setResultText('[data-summary-status]', localizedStatus || '-');
            setResultText('[data-summary-time]', data.time_used == null ? '-' : data.time_used + ' ms');
            setResultText('[data-summary-memory]', data.memory_used == null ? '-' : data.memory_used + ' KB');
            setResultText('[data-summary-error]', error || '-');
            result.dataset.state = isError ? 'error' : 'success';
        }

        var statusLabels = {
            Pending: workspace.dataset.statusPending,
            Queued: workspace.dataset.statusQueued,
            Judging: workspace.dataset.statusJudging,
            AC: workspace.dataset.statusAc,
            WA: workspace.dataset.statusWa,
            CE: workspace.dataset.statusCe,
            RE: workspace.dataset.statusRe,
            TLE: workspace.dataset.statusTle,
            MLE: workspace.dataset.statusMle,
            OLE: workspace.dataset.statusOle,
            Failed: workspace.dataset.statusFailed,
            SystemError: workspace.dataset.statusSystemError,
            OK: workspace.dataset.statusOk,
            Busy: workspace.dataset.statusBusy,
            Invalid: workspace.dataset.statusInvalid
        };

        function abortActiveRun() {
            if (runController) {
                try {
                    runController.abort();
                } catch (error) {
                    // Ignore abort errors during teardown.
                }
                runController = null;
                setBusy(false);
            }
        }

        function runCode() {
            if (busy || workspace.dataset.authenticated !== 'true') {
                return;
            }
            var runUrl = workspace.dataset.runUrl;
            if (!runUrl) {
                showResult({ status: workspace.dataset.runUnavailable }, true);
                return;
            }
            setBusy(true, workspace.dataset.running);
            var controller = typeof AbortController === 'function' ? new AbortController() : null;
            var timedOut = false;
            runController = controller;
            var timeoutId = controller ? window.setTimeout(function () {
                timedOut = true;
                controller.abort();
            }, RUN_TIMEOUT_MS) : null;
            var fetchOptions = {
                method: 'POST',
                credentials: 'same-origin',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': workspace.dataset.csrfToken
                },
                body: JSON.stringify({ language: language.value, code: editorController.getValue(), input: input ? input.value : '' })
            };
            if (controller) {
                fetchOptions.signal = controller.signal;
            }
            fetch(runUrl, fetchOptions).then(function (response) {
                var contentType = (response.headers && response.headers.get ? (response.headers.get('Content-Type') || '') : '').toLowerCase();
                if (response.redirected || (contentType && contentType.indexOf('application/json') === -1)) {
                    return { ok: false, payload: { status: workspace.dataset.requestFailed } };
                }
                return response.json().then(function (payload) {
                    return { ok: response.ok, payload: payload };
                }).catch(function () {
                    return { ok: false, payload: { status: workspace.dataset.requestFailed } };
                });
            }).then(function (response) {
                if (controller && runController !== controller && !timedOut) {
                    return;
                }
                showResult(response.payload, !response.ok);
            }).catch(function (err) {
                if ((controller && runController !== controller && !timedOut) || (err && err.name === 'AbortError' && !timedOut)) {
                    return;
                }
                showResult({ status: workspace.dataset.requestFailed }, true);
            }).finally(function () {
                if (timeoutId !== null) {
                    window.clearTimeout(timeoutId);
                }
                if (!controller || runController === controller) {
                    runController = null;
                    setBusy(false);
                }
            });
        }

        window.addEventListener('pagehide', function () {
            flushDraftSave();
            abortActiveRun();
        });
        window.addEventListener('pageshow', function (event) {
            if ((event && event.persisted) || (!runController && busy)) {
                abortActiveRun();
                if (result) {
                    delete result.dataset.state;
                }
                setBusy(false, workspace.dataset.ready);
                consumeCompletedSubmission();
            }
        });

        if (window.EasyOJEditor && typeof window.EasyOJEditor.mount === 'function') {
            var nonceMeta = document.querySelector('meta[name="csp-nonce"]');
            var cspNonce = nonceMeta ? (nonceMeta.getAttribute('content') || '') : '';
            try {
                var enhancedEditor = window.EasyOJEditor.mount(editor, {
                    language: currentLanguage,
                    cspNonce: cspNonce,
                    onRun: runCode,
                    onSubmit: function () {
                        if (form && submitButton && !submitButton.disabled) {
                            if (typeof form.requestSubmit === 'function') {
                                form.requestSubmit(submitButton);
                            } else {
                                submitButton.click();
                            }
                        }
                    }
                });
                if (enhancedEditor) {
                    editorController = enhancedEditor;
                }
            } catch (_mountErr) {
                editorController = createTextareaAdapter(editor);
            }
        }

        editor.addEventListener('input', function () {
            updateLineNumbers();
            scheduleDraftSave();
        });
        editor.addEventListener('scroll', syncLineNumberScroll, { passive: true });
        editor.addEventListener('blur', function () {
            escapeTabMode = false;
        });
        editor.addEventListener('mousedown', function () {
            escapeTabMode = false;
        });
        editor.addEventListener('keydown', function (event) {
            if (event.isComposing || event.keyCode === 229) {
                return;
            }
            if (event.key === 'Escape') {
                escapeTabMode = true;
                return;
            }
            if (event.key === 'Shift') {
                return;
            }
            if (event.key === 'Tab') {
                if (escapeTabMode) {
                    escapeTabMode = false;
                    return;
                }
                event.preventDefault();
                if (event.shiftKey) {
                    var start = editor.selectionStart;
                    var end = editor.selectionEnd;
                    var val = editor.value;
                    var lineStart = start === 0 ? 0 : val.lastIndexOf('\n', start - 1) + 1;
                    var lineEnd = val.indexOf('\n', end);
                    var selectedEnd = lineEnd === -1 ? val.length : lineEnd;
                    var block = val.slice(lineStart, selectedEnd);
                    var firstLine = block.split('\n')[0];
                    var firstRemoved = (firstLine.match(/^ {1,4}/) || [''])[0].length;
                    var unindented = block.replace(/^ {1,4}/gm, '');
                    var delta = block.length - unindented.length;
                    if (typeof editor.setRangeText === 'function') {
                        editor.setRangeText(unindented, lineStart, selectedEnd, 'select');
                    } else {
                        editor.value = val.slice(0, lineStart) + unindented + val.slice(selectedEnd);
                    }
                    editor.selectionStart = Math.max(lineStart, start - firstRemoved);
                    editor.selectionEnd = Math.max(editor.selectionStart, end - delta);
                    updateLineNumbers();
                    scheduleDraftSave();
                } else if (editor.selectionStart === editor.selectionEnd) {
                    insertText('    ');
                } else {
                    indentSelection();
                }
            } else {
                escapeTabMode = false;
                if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') {
                    event.preventDefault();
                    if (event.shiftKey && form && submitButton && !submitButton.disabled) {
                        if (typeof form.requestSubmit === 'function') {
                            form.requestSubmit(submitButton);
                        } else {
                            submitButton.click();
                        }
                    } else {
                        runCode();
                    }
                }
            }
        });
        language.addEventListener('change', function () {
            // Drafts are stored per language. Switching used to blank the editor with
            // no warning, which looks exactly like losing your work, so carry the
            // current text over when the target language has nothing saved yet.
            var carried = editorController.getValue();
            flushDraftSave();
            currentLanguage = language.value;
            if (storage) {
                try {
                    storage.setItem('easyoj:lang:' + draftScope + ':' + workspaceKey, currentLanguage);
                } catch (error) {
                    // Ignore storage quota errors.
                }
            }
            editorController.setLanguage(currentLanguage);
            consumeCompletedSubmission();
            var existing = null;
            if (storage) {
                try {
                    existing = storage.getItem(draftKey());
                } catch (error) {
                    existing = null;
                }
            }
            if (existing !== null) {
                editorController.setValue(existing);
                updateLineNumbers();
                setDraftStatus(workspace.dataset.draftRestored || workspace.dataset.ready);
            } else if (carried) {
                editorController.setValue(carried);
                updateLineNumbers();
                persistDraft();
                setDraftStatus(workspace.dataset.draftCarried || workspace.dataset.draftSaved);
            } else {
                loadDraft(false);
                setDraftStatus(workspace.dataset.ready);
            }
        });
        if (runButton) {
            runButton.addEventListener('click', runCode);
        }
        if (form) {
            form.addEventListener('submit', function (event) {
                if (event.defaultPrevented) {
                    return;
                }
                if (busy) {
                    event.preventDefault();
                    return;
                }
                var currentCode = editorController.getValue();
                if (!currentCode || !currentCode.trim()) {
                    event.preventDefault();
                    if (typeof editorController.focus === 'function') {
                        editorController.focus();
                    }
                    setDraftStatus(workspace.dataset.codeRequired || workspace.dataset.ready);
                    return;
                }
                editor.value = currentCode;
                flushDraftSave();
                markSubmissionPending();
                setBusy(true, workspace.dataset.submitting);
            });
        }
        workspace.querySelectorAll('[data-clear-draft]').forEach(function (button) {
            button.addEventListener('click', function () {
                // This deletes the only copy of the student's code and sits next to
                // Submit, so confirm before discarding a non-empty editor.
                var confirmMessage = workspace.dataset.confirmClearDraft;
                if (editorController.getValue() && confirmMessage
                        && !window.confirm(confirmMessage)) {
                    return;
                }
                if (draftTimer !== null) {
                    window.clearTimeout(draftTimer);
                    draftTimer = null;
                }
                if (storage) {
                    try {
                        storage.removeItem(draftKey());
                    } catch (error) {
                        // Keep the clear action useful even when storage is unavailable.
                    }
                }
                editorController.setValue('');
                updateLineNumbers();
                setDraftStatus(workspace.dataset.draftCleared);
                editorController.focus();
            });
        });
        var resultTabs = Array.from(workspace.querySelectorAll('[data-result-tab]'));

        function activateResultTab(tab, moveFocus) {
            var selected = tab.dataset.resultTab;
            resultTabs.forEach(function (item) {
                var active = item === tab;
                item.classList.toggle('is-active', active);
                item.setAttribute('aria-selected', active ? 'true' : 'false');
                item.setAttribute('tabindex', active ? '0' : '-1');
            });
            workspace.querySelectorAll('[data-result-panel]').forEach(function (panel) {
                panel.hidden = panel.dataset.resultPanel !== selected;
            });
            if (moveFocus) {
                tab.focus();
            }
        }

        resultTabs.forEach(function (tab, index) {
            tab.addEventListener('click', function () {
                activateResultTab(tab, false);
            });
            tab.addEventListener('keydown', function (event) {
                var nextIndex = index;
                if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') {
                    nextIndex = (index + resultTabs.length - 1) % resultTabs.length;
                } else if (event.key === 'ArrowRight' || event.key === 'ArrowDown') {
                    nextIndex = (index + 1) % resultTabs.length;
                } else if (event.key === 'Home') {
                    nextIndex = 0;
                } else if (event.key === 'End') {
                    nextIndex = resultTabs.length - 1;
                } else {
                    return;
                }
                event.preventDefault();
                activateResultTab(resultTabs[nextIndex], true);
            });
        });

        if (storage && !initialCode && (!window.location || !/[?&]language=/.test(window.location.search || ''))) {
            try {
                var savedLang = storage.getItem('easyoj:lang:' + draftScope + ':' + workspaceKey);
                if (savedLang && savedLang !== currentLanguage && Array.prototype.some.call(language.options, function (opt) { return opt.value === savedLang; })) {
                    language.value = savedLang;
                    currentLanguage = savedLang;
                    editorController.setLanguage(currentLanguage);
                }
            } catch (error) {
                // Ignore storage errors.
            }
        }
        expireOldSubmissionMarker();
        consumeCompletedSubmission();
        loadDraft(true);
    }

    document.querySelectorAll('[data-coding-workspace]').forEach(initWorkspace);
}());
