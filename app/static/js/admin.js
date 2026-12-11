(function () {
    'use strict';

    document.addEventListener('click', function (event) {
        var btn = event.target.closest('button[data-confirm-message], button[data-prompt-message]');
        if (!btn) {
            return;
        }
        var confirmMsg = btn.getAttribute('data-confirm-message');
        if (confirmMsg !== null) {
            if (!window.confirm(confirmMsg)) {
                event.preventDefault();
            }
            return;
        }
        var promptMsg = btn.getAttribute('data-prompt-message');
        if (promptMsg !== null) {
            event.preventDefault();
            var expected = btn.getAttribute('data-prompt-expected') || '';
            var targetId = btn.getAttribute('data-prompt-target') || '';
            var hidden = targetId ? document.getElementById(targetId) : null;
            var typed = window.prompt(promptMsg);
            if (typed === expected) {
                if (hidden) {
                    hidden.value = expected;
                }
                btn.disabled = true;
                btn.setAttribute('aria-disabled', 'true');
                btn.setAttribute('data-disabled-by-submit', '1');
                if (btn.form) {
                    if (typeof btn.form.requestSubmit === 'function') {
                        btn.form.requestSubmit();
                    } else {
                        btn.form.dataset.submitting = '1';
                        btn.form.submit();
                    }
                }
            } else if (hidden) {
                hidden.value = '';
            }
        }
    });
})();
