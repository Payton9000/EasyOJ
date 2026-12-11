(function () {
    'use strict';
    var root = document.querySelector('[data-judge-status-poll-url]');
    if (!root) {
        return;
    }
    var pollUrl = root.getAttribute('data-judge-status-poll-url');
    if (!pollUrl) {
        return;
    }
    var baseInterval = parseInt(root.getAttribute('data-poll-interval-ms') || '10000', 10);
    if (!isFinite(baseInterval) || baseInterval < 2000) {
        baseInterval = 10000;
    }
    var MAX_BACKOFF_MS = 30000;
    var FETCH_TIMEOUT_MS = 10000;
    var MAX_CONSECUTIVE_ERRORS = 5;

    var toggleBtn = root.querySelector('[data-judge-status-toggle]');
    var liveLabel = root.querySelector('[data-judge-status-live]');
    var paused = false;
    var stopped = false;
    var inFlight = false;
    var pendingResumePoll = false;
    var pageHidden = false;
    var consecutiveErrors = 0;
    var currentDelay = baseInterval;
    var timerId = null;
    var activeController = null;

    function clearTimer() {
        if (timerId !== null) {
            window.clearTimeout(timerId);
            timerId = null;
        }
    }

    function abortFetch() {
        if (activeController) {
            try {
                activeController.abort();
            } catch (_err) {
                // Ignore abort teardown errors.
            }
            activeController = null;
        }
    }

    function stopPolling() {
        stopped = true;
        clearTimer();
        abortFetch();
        if (toggleBtn) {
            toggleBtn.disabled = true;
            toggleBtn.setAttribute('aria-disabled', 'true');
        }
        if (liveLabel) {
            liveLabel.textContent = root.getAttribute('data-label-poll-stopped') || root.getAttribute('data-label-paused') || 'Auto-refresh paused';
        }
    }

    function updateToggleUi() {
        if (toggleBtn) {
            toggleBtn.setAttribute('aria-pressed', paused ? 'true' : 'false');
            toggleBtn.textContent = paused
                ? (root.getAttribute('data-label-resume') || 'Resume auto-refresh')
                : (root.getAttribute('data-label-pause') || 'Pause auto-refresh');
        }
        if (liveLabel) {
            liveLabel.textContent = paused
                ? (root.getAttribute('data-label-paused') || 'Auto-refresh paused')
                : (root.getAttribute('data-label-live') || 'Auto-refresh active');
        }
    }

    function setText(selector, value) {
        var el = root.querySelector(selector);
        if (el) {
            el.textContent = value == null ? '-' : String(value);
        }
    }

    function renderRows(prefix, rows, cols) {
        var tbody = root.querySelector('[data-js-' + prefix + '-tbody]');
        var wrap = root.querySelector('[data-js-' + prefix + '-wrap]');
        var emptyEl = root.querySelector('[data-js-' + prefix + '-empty]');
        var countEl = root.querySelector('[data-js-' + prefix + '-count]');
        var list = Array.isArray(rows) ? rows : [];
        if (countEl) {
            countEl.textContent = String(list.length);
        }
        if (wrap) {
            wrap.hidden = list.length === 0;
        }
        if (emptyEl) {
            emptyEl.hidden = list.length > 0;
        }
        if (!tbody) {
            return;
        }
        while (tbody.firstChild) {
            tbody.removeChild(tbody.firstChild);
        }
        if (!list.length) {
            return;
        }
        list.forEach(function (row) {
            var tr = document.createElement('tr');
            cols.forEach(function (key) {
                var td = document.createElement('td');
                var val = row[key];
                if (key === 'id' || key === 'submission_id') {
                    td.textContent = '#' + String(val == null ? '?' : val);
                } else {
                    td.textContent = val == null || val === '' ? '-' : String(val);
                }
                tr.appendChild(td);
            });
            tbody.appendChild(tr);
        });
    }

    function applyPayload(data) {
        if (!data || typeof data !== 'object') {
            return;
        }
        var sh = data.service_health || {};
        var obs = data.judge_observability || {};
        var judgingEl = root.querySelector('[data-js-judging-ok]');
        if (judgingEl && typeof sh.judging_ok === 'boolean') {
            judgingEl.textContent = sh.judging_ok
                ? (root.getAttribute('data-label-ok') || 'OK')
                : (root.getAttribute('data-label-attention') || 'Attention');
            judgingEl.classList.toggle('status-AC', sh.judging_ok);
            judgingEl.classList.toggle('status-Failed', !sh.judging_ok);
        }
        var engineEl = root.querySelector('[data-js-engine-status]');
        if (engineEl && typeof obs.engine_available === 'boolean') {
            if (!obs.engine_available) {
                engineEl.textContent = root.getAttribute('data-label-unavailable') || 'Unavailable';
            } else {
                engineEl.textContent = data.running
                    ? (root.getAttribute('data-label-running') || 'Running')
                    : (root.getAttribute('data-label-stopped') || 'Stopped');
            }
        }
        setText('[data-js-uptime]', sh.uptime || '-');
        setText('[data-js-today-count]', sh.today_count);
        setText('[data-js-pending-count]', sh.pending_count);
        setText('[data-js-worker-count]', data.worker_count);
        setText('[data-js-queue-size]', data.queue_size);
        setText('[data-js-active-tasks]', data.active_tasks);
        setText('[data-js-queue-display]', obs.queue_display);
        setText('[data-js-host-cpu]', obs.host_cpu);
        setText('[data-js-available-memory]', obs.available_memory);
        setText('[data-js-pause-reason]', obs.dispatch_pause_reason);
        renderRows('active', data.active_task_list, ['id', 'submission_id', 'username', 'problem_title', 'worker_id', 'started_at']);
        renderRows('queued', data.queued_task_list, ['id', 'submission_id', 'username', 'problem_title', 'created_at']);
        renderRows('recent', data.recent_tasks, ['id', 'submission_id', 'username', 'problem_title', 'status_label', 'completed_at']);
    }

    function scheduleNext(delayMs) {
        if (stopped || paused || document.visibilityState === 'hidden') {
            return;
        }
        clearTimer();
        timerId = window.setTimeout(pollOnce, delayMs);
    }

    function pollOnce() {
        if (stopped || paused || inFlight || document.visibilityState === 'hidden') {
            return;
        }
        inFlight = true;
        var controller = typeof AbortController === 'function' ? new AbortController() : null;
        var timedOut = false;
        activeController = controller;
        var timeoutId = controller ? window.setTimeout(function () {
            timedOut = true;
            controller.abort();
        }, FETCH_TIMEOUT_MS) : null;
        var opts = { credentials: 'same-origin', headers: { Accept: 'application/json' } };
        if (controller) {
            opts.signal = controller.signal;
        }
        fetch(pollUrl, opts).then(function (resp) {
            var contentType = (resp.headers && resp.headers.get ? (resp.headers.get('Content-Type') || '') : '').toLowerCase();
            if (resp.status === 401 || resp.status === 403 || resp.status === 404 || resp.redirected || (resp.ok && contentType.indexOf('application/json') === -1)) {
                stopPolling();
                return null;
            }
            if (!resp.ok) {
                consecutiveErrors += 1;
                if (consecutiveErrors >= MAX_CONSECUTIVE_ERRORS) {
                    stopPolling();
                    return null;
                }
                var retryAfterHeader = resp.headers && resp.headers.get ? (resp.headers.get('Retry-After') || '').trim() : '';
                var retryAfter = /^\d+$/.test(retryAfterHeader) ? parseInt(retryAfterHeader, 10) : NaN;
                currentDelay = isFinite(retryAfter) && retryAfter > 0
                    ? Math.max(baseInterval, Math.min(MAX_BACKOFF_MS, retryAfter * 1000))
                    : Math.min(MAX_BACKOFF_MS, currentDelay * 2);
                if (liveLabel && !stopped && !paused) {
                    liveLabel.textContent = root.getAttribute('data-label-poll-error') || 'Auto-refresh retrying...';
                }
                return null;
            }
            return resp.json();
        }).then(function (payload) {
            if (payload && !stopped && !paused) {
                consecutiveErrors = 0;
                currentDelay = baseInterval;
                if (liveLabel) {
                    updateToggleUi();
                }
                applyPayload(payload);
            }
        }).catch(function (err) {
            if (stopped || (controller && activeController !== controller && !timedOut) || (err && err.name === 'AbortError' && !timedOut)) {
                return;
            }
            consecutiveErrors += 1;
            if (consecutiveErrors >= MAX_CONSECUTIVE_ERRORS) {
                stopPolling();
                return;
            }
            currentDelay = Math.min(MAX_BACKOFF_MS, currentDelay * 2);
            if (liveLabel && !stopped && !paused) {
                liveLabel.textContent = root.getAttribute('data-label-poll-error') || 'Auto-refresh retrying...';
            }
        }).finally(function () {
            if (timeoutId !== null) {
                window.clearTimeout(timeoutId);
            }
            if (activeController === controller) {
                activeController = null;
            }
            inFlight = false;
            if (pendingResumePoll && !stopped && !paused && !pageHidden && document.visibilityState !== 'hidden') {
                pendingResumePoll = false;
                pollOnce();
                return;
            }
            if (!stopped && !paused && !pageHidden) {
                scheduleNext(currentDelay);
            }
        });
    }

    if (toggleBtn) {
        toggleBtn.addEventListener('click', function () {
            if (stopped) {
                return;
            }
            paused = !paused;
            updateToggleUi();
            if (paused) {
                pendingResumePoll = false;
                clearTimer();
                abortFetch();
            } else {
                currentDelay = baseInterval;
                if (inFlight) {
                    pendingResumePoll = true;
                } else {
                    pollOnce();
                }
            }
        });
    }

    document.addEventListener('visibilitychange', function () {
        if (document.visibilityState === 'hidden') {
            clearTimer();
        } else if (!stopped && !paused) {
            currentDelay = baseInterval;
            if (inFlight) {
                pendingResumePoll = true;
            } else {
                pollOnce();
            }
        }
    });

    window.addEventListener('pagehide', function () {
        pageHidden = true;
        pendingResumePoll = false;
        clearTimer();
        abortFetch();
    });
    window.addEventListener('pageshow', function (event) {
        pageHidden = false;
        if (event && event.persisted && !stopped && !paused) {
            currentDelay = baseInterval;
            if (inFlight) {
                pendingResumePoll = true;
            } else {
                pollOnce();
            }
        }
    });
    updateToggleUi();
    scheduleNext(baseInterval);
})();
