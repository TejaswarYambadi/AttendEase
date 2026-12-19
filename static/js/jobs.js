/* Background job progress (M3-S5): polls a status endpoint for every element with
 * data-job-url and updates its progress bar and message. When the job finishes the page
 * reloads (or goes to data-job-done-url) so the server renders the result; on an error the
 * message stays visible. Text is set with textContent only.
 */
(function () {
    'use strict';

    var POLL_MS = 1000;
    var MAX_NETWORK_ERRORS = 5;

    function update(el, job) {
        var bar = el.querySelector('.progress-bar');
        var progress = el.querySelector('.progress');
        var message = el.querySelector('[data-job-message]');
        var percent = Math.max(0, Math.min(100, parseInt(job.percent, 10) || 0));
        if (bar) { bar.style.width = percent + '%'; }
        if (progress) { progress.setAttribute('aria-valuenow', String(percent)); }
        if (message) { message.textContent = job.state === 'error' ? (job.error || 'Something went wrong.') : (job.message || ''); }
    }

    function finish(el, job) {
        var bar = el.querySelector('.progress-bar');
        if (job.state === 'error') {
            el.classList.add('job-failed');
            if (bar) { bar.classList.remove('progress-bar-animated'); bar.classList.add('bg-danger'); }
            var alertBox = el.querySelector('[data-job-error]');
            if (alertBox) { alertBox.classList.remove('d-none'); }
            return;
        }
        window.location.assign(el.getAttribute('data-job-done-url') || window.location.href);
    }

    function poll(el, failures) {
        var url = el.getAttribute('data-job-url');
        fetch(url, { headers: { 'Accept': 'application/json' }, credentials: 'same-origin', cache: 'no-store' })
            .then(function (response) {
                if (!response.ok) { throw new Error('HTTP ' + response.status); }
                return response.json();
            })
            .then(function (job) {
                update(el, job);
                if (job.state === 'running') {
                    setTimeout(function () { poll(el, 0); }, POLL_MS);
                } else {
                    finish(el, job);
                }
            })
            .catch(function () {
                var message = el.querySelector('[data-job-message]');
                if (failures + 1 >= MAX_NETWORK_ERRORS) {
                    if (message) { message.textContent = 'We lost the connection. Refresh the page to see if it finished.'; }
                    return;
                }
                setTimeout(function () { poll(el, failures + 1); }, POLL_MS * 2);
            });
    }

    document.addEventListener('DOMContentLoaded', function () {
        document.querySelectorAll('[data-job-url]').forEach(function (el) { poll(el, 0); });
    });
})();
