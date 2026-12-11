(function () {
    'use strict';

    document.addEventListener('click', function (event) {
        var btn = event.target.closest('[data-action="history-back"]');
        if (btn) {
            event.preventDefault();
            window.history.back();
        }
    });

    document.addEventListener('submit', function (event) {
        if (event.defaultPrevented) {
            return;
        }
        var form = event.target;
        if (!form || !form.method || form.method.toUpperCase() !== 'POST') {
            return;
        }
        if (form.hasAttribute('data-allow-resubmit')) {
            return;
        }
        if (form.dataset.submitting === '1') {
            event.preventDefault();
            return;
        }
        form.dataset.submitting = '1';
        window.setTimeout(function () {
            if (form.dataset.submitting !== '1') {
                return;
            }
            var buttons = form.querySelectorAll('button:not([type]), button[type="submit"], input[type="submit"]');
            for (var i = 0; i < buttons.length; i++) {
                buttons[i].disabled = true;
                buttons[i].setAttribute('aria-disabled', 'true');
                buttons[i].setAttribute('data-disabled-by-submit', '1');
            }
        }, 0);
    });

    window.addEventListener('pageshow', function () {
        var forms = document.querySelectorAll('form[data-submitting="1"]');
        for (var i = 0; i < forms.length; i++) {
            delete forms[i].dataset.submitting;
            if (forms[i].closest && forms[i].closest('[data-authenticated="false"]')) {
                continue;
            }
            var buttons = forms[i].querySelectorAll('button:not([type]), button[type="submit"], input[type="submit"], button[data-prompt-message]');
            for (var j = 0; j < buttons.length; j++) {
                buttons[j].disabled = false;
                buttons[j].removeAttribute('aria-disabled');
                buttons[j].removeAttribute('data-disabled-by-submit');
            }
        }
        var tagged = document.querySelectorAll('[data-disabled-by-submit="1"]');
        for (var k = 0; k < tagged.length; k++) {
            if (tagged[k].closest && tagged[k].closest('[data-authenticated="false"]')) {
                continue;
            }
            tagged[k].disabled = false;
            tagged[k].removeAttribute('aria-disabled');
            tagged[k].removeAttribute('data-disabled-by-submit');
        }
    });
})();
