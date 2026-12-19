/*
 * AttendEase UI helpers (M4-S1): theme toggle, flash toasts, loading buttons,
 * accessible form validation, generic confirm modals and attendance status badges.
 * Exposed as window.AttendEase for page scripts. No dependencies beyond Bootstrap's bundle.
 */
(function () {
    'use strict';

    var THEME_KEY = 'ae-theme';

    // ---------- Theme ----------
    function currentTheme() {
        return document.documentElement.getAttribute('data-bs-theme') === 'dark' ? 'dark' : 'light';
    }

    function syncThemeControls() {
        var dark = currentTheme() === 'dark';
        document.querySelectorAll('[data-theme-toggle]').forEach(function (btn) {
            btn.setAttribute('aria-pressed', dark ? 'true' : 'false');
            var label = btn.querySelector('[data-theme-label]');
            if (label) { label.textContent = dark ? 'Dark theme: on' : 'Dark theme: off'; }
            var icon = btn.querySelector('.bi');
            if (icon) {
                icon.classList.toggle('bi-moon-stars', !dark);
                icon.classList.toggle('bi-sun', dark);
            }
        });
    }

    function setTheme(theme) {
        document.documentElement.setAttribute('data-bs-theme', theme);
        try { window.localStorage.setItem(THEME_KEY, theme); } catch (e) { /* storage blocked: session only */ }
        syncThemeControls();
        document.dispatchEvent(new CustomEvent('ae:themechange', { detail: { theme: theme } }));
    }

    // ---------- Charts follow the theme ----------
    function cssVar(name) {
        return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    }

    function applyChartTheme() {
        if (typeof window.Chart === 'undefined') { return; }
        Chart.defaults.color = cssVar('--bs-secondary-color') || '#475569';
        Chart.defaults.borderColor = cssVar('--bs-border-color') || '#e2e8f0';
        Chart.defaults.font.family = cssVar('--ae-font-sans') || 'system-ui, sans-serif';
        Object.values(Chart.instances || {}).forEach(function (chart) {
            if (chart.options && chart.options.scales) {
                Object.values(chart.options.scales).forEach(function (scale) {
                    if (scale.ticks) { scale.ticks.color = Chart.defaults.color; }
                    if (scale.grid) { scale.grid.color = Chart.defaults.borderColor; }
                });
            }
            if (chart.options && chart.options.plugins && chart.options.plugins.legend && chart.options.plugins.legend.labels) {
                chart.options.plugins.legend.labels.color = Chart.defaults.color;
            }
            chart.update('none');
        });
    }
    document.addEventListener('ae:themechange', applyChartTheme);

    // ---------- Loading buttons ----------
    // Disable a button and show a spinner; returns nothing. setLoading(btn, false) restores it.
    function setLoading(btn, loading) {
        if (!btn) { return; }
        if (loading) {
            if (btn.getAttribute('aria-busy') === 'true') { return; }
            btn.dataset.aeOriginalHtml = btn.innerHTML;
            btn.setAttribute('aria-busy', 'true');
            btn.disabled = true;
            var text = btn.getAttribute('data-loading-text') || btn.textContent.trim() || 'Working';
            btn.innerHTML = '<span class="spinner-border btn-spinner me-1" aria-hidden="true"></span>';
            btn.appendChild(document.createTextNode(text));
        } else if (btn.dataset.aeOriginalHtml !== undefined) {
            btn.innerHTML = btn.dataset.aeOriginalHtml;
            delete btn.dataset.aeOriginalHtml;
            btn.removeAttribute('aria-busy');
            btn.disabled = false;
        }
    }

    // ---------- Form validation (UX-6) ----------
    function errorElementFor(field) {
        var id = (field.id || field.name || 'field') + '-error';
        var el = document.getElementById(id);
        if (!el) {
            el = document.createElement('div');
            el.id = id;
            el.className = 'invalid-feedback';
            var group = field.closest('.input-group');
            if (group) { group.classList.add('has-validation'); }
            (group || field.parentElement).appendChild(el);
        }
        return el;
    }

    function addDescribedBy(field, id) {
        var ids = (field.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean);
        if (ids.indexOf(id) === -1) {
            ids.push(id);
            field.setAttribute('aria-describedby', ids.join(' '));
        }
    }

    function markInvalid(field, message) {
        var el = errorElementFor(field);
        el.textContent = message || field.validationMessage || 'Please check this field.';
        field.classList.add('is-invalid');
        field.setAttribute('aria-invalid', 'true');
        addDescribedBy(field, el.id);
    }

    function clearInvalid(field) {
        if (!field.classList.contains('is-invalid')) { return; }
        field.classList.remove('is-invalid');
        field.removeAttribute('aria-invalid');
    }

    // ---------- Status badges (UX-8) ----------
    var STATUS = {
        present: { cls: 'text-bg-success', icon: 'bi-check-circle-fill', label: 'Present' },
        late: { cls: 'text-bg-warning', icon: 'bi-clock-fill', label: 'Late' },
        absent: { cls: 'text-bg-danger', icon: 'bi-x-circle-fill', label: 'Absent' },
        na: { cls: 'text-bg-secondary', icon: 'bi-dash-circle', label: 'Not marked' }
    };

    // Render icon + text label into an existing badge element; keeps any other classes.
    function renderStatusBadge(el, status) {
        if (!el) { return; }
        var s = STATUS[status] || STATUS.na;
        Object.keys(STATUS).forEach(function (k) { el.classList.remove(STATUS[k].cls); });
        el.classList.remove('bg-success', 'bg-warning', 'bg-danger', 'bg-secondary');
        el.classList.add('badge', 'status-badge', s.cls);
        el.setAttribute('data-status', STATUS[status] ? status : 'na');
        var icon = document.createElement('i');
        icon.className = 'bi ' + s.icon;
        icon.setAttribute('aria-hidden', 'true');
        el.replaceChildren(icon, document.createTextNode(s.label));
    }

    document.addEventListener('DOMContentLoaded', function () {
        // Theme toggles
        syncThemeControls();
        applyChartTheme();
        document.querySelectorAll('[data-theme-toggle]').forEach(function (btn) {
            btn.addEventListener('click', function () {
                setTheme(currentTheme() === 'dark' ? 'light' : 'dark');
            });
        });

        // Flash toasts: errors stay until dismissed, everything else hides after 6 s.
        if (window.bootstrap) {
            document.querySelectorAll('#toastStack .toast').forEach(function (el) {
                var sticky = el.getAttribute('data-autohide') === 'false';
                bootstrap.Toast.getOrCreateInstance(el, { autohide: !sticky, delay: 6000 }).show();
            });
        }

        // Loading state on submit for buttons marked data-loading. Disabled on the next tick so
        // the submitter's own name/value is still part of the submitted form data.
        document.addEventListener('submit', function (event) {
            var form = event.target;
            if (event.defaultPrevented || !(form instanceof HTMLFormElement)) { return; }
            var btn = event.submitter && event.submitter.hasAttribute('data-loading')
                ? event.submitter : form.querySelector('button[type="submit"][data-loading]');
            if (btn) { setTimeout(function () { setLoading(btn, true); }, 0); }
        });
        // Back/forward cache: restore buttons left in the loading state.
        window.addEventListener('pageshow', function (event) {
            if (event.persisted) {
                document.querySelectorAll('.btn[aria-busy="true"]').forEach(function (b) { setLoading(b, false); });
            }
        });

        // Native constraint validation: mirror the browser's message into an accessible error.
        // The browser itself focuses the first invalid field on interactive submit.
        document.addEventListener('invalid', function (event) {
            var field = event.target;
            if (field && field.classList && (field.classList.contains('form-control') ||
                    field.classList.contains('form-select') || field.classList.contains('form-check-input'))) {
                markInvalid(field);
            }
        }, true);
        ['input', 'change'].forEach(function (type) {
            document.addEventListener(type, function (event) {
                var field = event.target;
                if (field && field.classList && field.classList.contains('is-invalid') &&
                        typeof field.checkValidity === 'function' && field.checkValidity()) {
                    clearInvalid(field);
                }
            });
        });

        // Server-rendered errors (form_field with error=...): focus the first one.
        var firstInvalid = document.querySelector('#main .is-invalid');
        if (firstInvalid && typeof firstInvalid.focus === 'function') { firstInvalid.focus(); }

        // Generic confirm modals (components/modal.html): copy the trigger's action and label.
        document.querySelectorAll('.modal[data-confirm-modal]').forEach(function (modal) {
            modal.addEventListener('show.bs.modal', function (event) {
                var trigger = event.relatedTarget;
                if (!trigger) { return; }
                var form = modal.querySelector('form');
                var action = trigger.getAttribute('data-confirm-action');
                if (form && action) { form.setAttribute('action', action); }
                var name = trigger.getAttribute('data-confirm-name');
                var slot = modal.querySelector('[data-confirm-slot]');
                if (slot && name !== null) { slot.textContent = name; }
            });
        });

        // Stored UTC times (Jinja `local_time` filter) -> the viewer's own time zone.
        var timeStyles = {
            datetime: { day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' },
            short: { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' },
            date: { day: 'numeric', month: 'short', year: 'numeric' }
        };
        document.querySelectorAll('time.local-time[datetime]').forEach(function (el) {
            var d = new Date(el.getAttribute('datetime'));
            if (isNaN(d)) { return; }
            var opts = timeStyles[el.getAttribute('data-style')] || timeStyles.datetime;
            try {
                el.title = el.textContent;   // keep the UTC text on hover
                el.textContent = d.toLocaleString(undefined, opts);
            } catch (e) { /* very old browser: leave the UTC text */ }
        });

        // Filter forms (GET): picking a value in a dropdown applies the filter straight away,
        // so people do not have to find the Filter button. Text and date fields still need Enter.
        // Opt out with data-no-autosubmit on the form.
        document.querySelectorAll('#main form[method="GET" i]:not([data-no-autosubmit])').forEach(function (form) {
            form.querySelectorAll('select').forEach(function (select) {
                select.addEventListener('change', function () {
                    var page = form.querySelector('input[name="page"]');
                    if (page) { page.value = '1'; }   // new filter -> start from the first page
                    if (typeof form.requestSubmit === 'function') { form.requestSubmit(); } else { form.submit(); }
                });
            });
        });
    });

    window.AttendEase = {
        setTheme: setTheme,
        setLoading: setLoading,
        cssVar: cssVar,
        markInvalid: markInvalid,
        clearInvalid: clearInvalid,
        renderStatusBadge: renderStatusBadge
    };
})();
