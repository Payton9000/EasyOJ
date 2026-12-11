(function () {
    'use strict';

    try {
        var pending = sessionStorage.getItem('easyoj:submission-pending');
        if (pending) {
            sessionStorage.setItem('easyoj:submission-complete', pending);
        }
    } catch (error) {
        // Draft cleanup is best effort and must never block viewing a submission.
    }

    var root = document.querySelector('[data-submission-poll-url]');
    if (!root || root.getAttribute('data-submission-should-poll') !== 'true') {
        return;
    }

    var TERMINAL_STATUSES = {
        AC: true, WA: true, CE: true, RE: true,
        TLE: true, MLE: true, OLE: true,
        Failed: true, SystemError: true
    };
    var MAX_POLLS = 60;
    var MAX_CONSECUTIVE_ERRORS = 5;
    var POLL_INTERVAL_MS = 2000;
    var MAX_BACKOFF_MS = 30000;
    var FETCH_TIMEOUT_MS = 10000;
    var pollUrl = root.getAttribute('data-submission-poll-url');
    var pollStatusEl = root.querySelector('[data-submission-poll-status]');
    var polls = 0;
    var consecutiveErrors = 0;
    var stopped = false;
    var pageHidden = false;
    var inFlight = false;
    var pendingResumePoll = false;
    var pollTimer = null;
    var activeController = null;

    function isPageHidden() {
        return pageHidden || (typeof document !== 'undefined' && document.visibilityState === 'hidden');
    }

    function stopPolling(notifyUser) {
        stopped = true;
        if (pollTimer !== null) {
            window.clearTimeout(pollTimer);
            pollTimer = null;
        }
        if (activeController) {
            try {
                activeController.abort();
            } catch (error) {
                // Ignore abort errors during teardown.
            }
            activeController = null;
        }
        if (notifyUser && pollStatusEl) {
            pollStatusEl.textContent = root.getAttribute('data-poll-stopped-label') || 'Live status updates paused. Reload to check again.';
            pollStatusEl.hidden = false;
        }
    }

    function computeDelayMs() {
        if (consecutiveErrors <= 0) {
            return POLL_INTERVAL_MS;
        }
        var exp = POLL_INTERVAL_MS * Math.pow(2, Math.min(consecutiveErrors - 1, 5));
        return Math.min(MAX_BACKOFF_MS, exp);
    }

    function scheduleNext(delayOverrideMs) {
        if (pollTimer !== null) {
            window.clearTimeout(pollTimer);
            pollTimer = null;
        }
        if (stopped || polls >= MAX_POLLS || consecutiveErrors >= MAX_CONSECUTIVE_ERRORS) {
            stopPolling(polls >= MAX_POLLS || consecutiveErrors >= MAX_CONSECUTIVE_ERRORS);
            return;
        }
        if (isPageHidden()) {
            return;
        }
        var delay = typeof delayOverrideMs === 'number' && delayOverrideMs > 0 ? delayOverrideMs : computeDelayMs();
        pollTimer = window.setTimeout(pollOnce, delay);
    }

    function pollOnce() {
        if (stopped || inFlight || isPageHidden() || polls >= MAX_POLLS || consecutiveErrors >= MAX_CONSECUTIVE_ERRORS) {
            if (polls >= MAX_POLLS || consecutiveErrors >= MAX_CONSECUTIVE_ERRORS) {
                stopPolling(true);
            }
            return;
        }
        inFlight = true;
        polls += 1;
        var controller = typeof AbortController === 'function' ? new AbortController() : null;
        var timedOut = false;
        activeController = controller;
        var timeoutId = controller ? window.setTimeout(function () {
            timedOut = true;
            controller.abort();
        }, FETCH_TIMEOUT_MS) : null;
        var options = { credentials: 'same-origin', headers: { 'Accept': 'application/json' } };
        if (controller) {
            options.signal = controller.signal;
        }
        fetch(pollUrl, options).then(function (response) {
            var contentType = (response.headers && response.headers.get ? (response.headers.get('Content-Type') || '') : '').toLowerCase();
            if (response.status === 401 || response.status === 403 || response.status === 404 || response.redirected || (response.ok && contentType && contentType.indexOf('application/json') === -1)) {
                stopPolling(true);
                return null;
            }
            if (!response.ok) {
                var err = new Error('HTTP ' + response.status);
                var ra = response.headers && response.headers.get ? response.headers.get('Retry-After') : null;
                if (ra && /^\d+$/.test(ra.trim())) {
                    err.retryAfterMs = Math.min(MAX_BACKOFF_MS, parseInt(ra.trim(), 10) * 1000);
                }
                throw err;
            }
            return response.json();
        }).then(function (payload) {
            if (stopped || pageHidden || !payload) {
                return;
            }
            consecutiveErrors = 0;
            var status = payload && payload.data ? payload.data.status : '';
            if (TERMINAL_STATUSES[status]) {
                stopPolling();
                window.location.reload();
                return;
            }
            scheduleNext();
        }).catch(function (err) {
            if (stopped || pageHidden || (controller && activeController !== controller && !timedOut) || (err && err.name === 'AbortError' && !timedOut)) {
                return;
            }
            consecutiveErrors += 1;
            var delay = err && err.retryAfterMs ? Math.max(computeDelayMs(), err.retryAfterMs) : computeDelayMs();
            scheduleNext(delay);
        }).finally(function () {
            inFlight = false;
            if (timeoutId !== null) {
                window.clearTimeout(timeoutId);
            }
            if (activeController === controller) {
                activeController = null;
            }
            if (pendingResumePoll && !stopped && !pageHidden && !isPageHidden()) {
                pendingResumePoll = false;
                pollOnce();
            }
        });
    }

    document.addEventListener('visibilitychange', function () {
        if (stopped || pageHidden) {
            return;
        }
        if (isPageHidden()) {
            if (pollTimer !== null) {
                window.clearTimeout(pollTimer);
                pollTimer = null;
            }
        } else if (inFlight) {
            pendingResumePoll = true;
        } else {
            pollOnce();
        }
    });

    window.addEventListener('pagehide', function () {
        pageHidden = true;
        pendingResumePoll = false;
        if (pollTimer !== null) {
            window.clearTimeout(pollTimer);
            pollTimer = null;
        }
        if (activeController) {
            try {
                activeController.abort();
            } catch (error) {
                // Ignore abort errors during pagehide.
            }
            activeController = null;
        }
    });
    window.addEventListener('pageshow', function (event) {
        pageHidden = false;
        if (event && event.persisted && !stopped) {
            if (inFlight) {
                pendingResumePoll = true;
            } else {
                pollOnce();
            }
        }
    });
    scheduleNext();
})();
