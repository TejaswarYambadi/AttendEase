/*
 * Teacher take-attendance page (M4-S3): roster marking (segmented control, keyboard,
 * search/filter, live counters, bulk absent), camera recognition (M3-S3 outcomes) and
 * the change-history modal. Every write goes through the server rules: face marks never
 * override teacher marks (D1) and ended sessions answer 409.
 *
 * Without JS the roster forms post directly (no-JS fallback). Camera frames are only
 * held in memory for one request: never stored in the browser and never logged.
 * Depends on Bootstrap's bundle and window.AttendEase (ui.js).
 */
(function () {
    'use strict';

    document.addEventListener('DOMContentLoaded', function () {
        var app = document.getElementById('attendance-app');
        if (!app) { return; }

        var urls = {
            mark: app.getAttribute('data-mark-url'),
            bulk: app.getAttribute('data-bulk-url'),
            recognize: app.getAttribute('data-recognize-url'),
            confirm: app.getAttribute('data-confirm-url'),
            history: app.getAttribute('data-history-url')
        };
        var renderedEnded = app.getAttribute('data-ended') === '1';
        var faceEnabled = app.getAttribute('data-face') === '1';
        var csrfMeta = document.querySelector('meta[name="csrf-token"]');
        var csrfToken = csrfMeta ? csrfMeta.getAttribute('content') : '';
        // True once the session is known to have ended while this page was open.
        var endedLive = false;

        // ------------------------------------------------------------ helpers
        // Parse a fetch response as JSON; a non-JSON answer (e.g. a login redirect) becomes an error.
        function readJson(response) {
            var type = response.headers.get('Content-Type') || '';
            if (type.indexOf('application/json') === -1) {
                throw new Error('Something went wrong (error ' + response.status + '). Please reload the page.');
            }
            return response.json().then(function (data) { return { status: response.status, data: data || {} }; });
        }

        function postJson(url, payload) {
            return fetch(url, {
                method: 'POST',
                credentials: 'same-origin',
                headers: {
                    'Content-Type': 'application/json',
                    'Accept': 'application/json',
                    'X-CSRFToken': csrfToken
                },
                body: JSON.stringify(payload || {})
            }).then(readJson);
        }

        // Toasts in the shared #toastStack, same look as server flash toasts (text is never parsed as HTML).
        var TOAST = {
            success: ['success', 'Success', 'check-circle-fill'],
            danger: ['danger', 'Error', 'x-octagon-fill'],
            warning: ['warning', 'Warning', 'exclamation-triangle-fill'],
            info: ['info', 'Info', 'info-circle-fill']
        };
        function toast(kind, message) {
            var t = TOAST[kind] || TOAST.info;
            var stack = document.getElementById('toastStack');
            if (!stack || !window.bootstrap) { return; }
            var el = document.createElement('div');
            el.className = 'toast toast-' + t[0] + ' fade';
            el.setAttribute('role', t[0] === 'danger' ? 'alert' : 'status');
            el.setAttribute('aria-live', t[0] === 'danger' ? 'assertive' : 'polite');
            el.setAttribute('aria-atomic', 'true');
            var wrap = document.createElement('div');
            wrap.className = 'd-flex align-items-start';
            var body = document.createElement('div');
            body.className = 'toast-body d-flex gap-2';
            var icon = document.createElement('i');
            icon.className = 'bi bi-' + t[2] + ' text-' + t[0] + ' flex-shrink-0 mt-1';
            icon.setAttribute('aria-hidden', 'true');
            var text = document.createElement('div');
            var label = document.createElement('span');
            label.className = 'toast-label';
            label.textContent = t[1] + ':';
            text.appendChild(label);
            text.appendChild(document.createTextNode(' ' + message));
            body.appendChild(icon);
            body.appendChild(text);
            var close = document.createElement('button');
            close.type = 'button';
            close.className = 'btn-close me-2 mt-2 flex-shrink-0';
            close.setAttribute('data-bs-dismiss', 'toast');
            close.setAttribute('aria-label', 'Dismiss');
            wrap.appendChild(body);
            wrap.appendChild(close);
            el.appendChild(wrap);
            stack.appendChild(el);
            el.addEventListener('hidden.bs.toast', function () { el.remove(); });
            // Errors stay until dismissed; the rest hide after 4 s.
            bootstrap.Toast.getOrCreateInstance(el, { autohide: t[0] !== 'danger', delay: 4000 }).show();
        }

        // ------------------------------------------------------------ roster state
        var rows = Array.prototype.slice.call(document.querySelectorAll('#roster-body tr.roster-row'));
        var bulkBtn = document.getElementById('bulk-absent-btn');
        var countsLive = document.getElementById('counts-live');

        function rowFor(studentId) {
            return document.getElementById('student-row-' + studentId);
        }

        function rowName(row) {
            return row.getAttribute('data-name') || '';
        }

        // Paint one row: badge, "not marked yet" note, pressed state of the segmented control.
        function paintRow(row, status, marked) {
            row.setAttribute('data-status', status || 'na');
            row.setAttribute('data-marked', marked ? '1' : '0');
            AttendEase.renderStatusBadge(row.querySelector('.attendance-status'), status || 'na');
            var note = row.querySelector('.unmarked-note');
            if (note) { note.classList.toggle('d-none', !!marked); }
            row.querySelectorAll('.mark-btn').forEach(function (btn) {
                btn.setAttribute('aria-pressed', marked && btn.getAttribute('data-status') === status ? 'true' : 'false');
            });
        }

        function rowState(row) {
            return { status: row.getAttribute('data-status'), marked: row.getAttribute('data-marked') === '1' };
        }

        function enableHistory(row, recordId) {
            var btn = row && row.querySelector('.history-btn');
            if (btn && recordId) {
                btn.setAttribute('data-record-id', recordId);
                btn.disabled = false;
            }
        }

        // Live counters: present / late / absent (marked) / unmarked.
        function recount() {
            var c = { present: 0, late: 0, absent: 0, unmarked: 0 };
            rows.forEach(function (row) {
                var s = rowState(row);
                if (!s.marked) { c.unmarked += 1; }
                else if (c[s.status] !== undefined) { c[s.status] += 1; }
            });
            Object.keys(c).forEach(function (k) {
                var el = document.getElementById('count-' + k);
                if (el) { el.textContent = String(c[k]); }
            });
            var bulkCount = document.getElementById('bulkAbsentCount');
            if (bulkCount) { bulkCount.textContent = String(c.unmarked); }
            if (bulkBtn) { bulkBtn.disabled = endedLive || c.unmarked === 0; }
            if (countsLive) {
                countsLive.textContent = c.present + ' present, ' + c.late + ' late, ' + c.absent + ' absent, ' + c.unmarked + ' unmarked.';
            }
            applyFilter();
        }

        // ------------------------------------------------------------ search and filter
        var search = document.getElementById('roster-search');
        var filter = document.getElementById('roster-filter');
        var noResults = document.getElementById('roster-no-results');

        function applyFilter() {
            if (!rows.length) { return; }
            var q = search ? search.value.trim().toLowerCase() : '';
            var f = filter ? filter.value : 'all';
            var shown = 0;
            rows.forEach(function (row) {
                var s = rowState(row);
                var text = (rowName(row) + ' ' + (row.getAttribute('data-email') || '')).toLowerCase();
                var statusOk = f === 'all' || (f === 'unmarked' ? !s.marked : (s.marked && s.status === f));
                var visible = statusOk && (!q || text.indexOf(q) !== -1);
                row.classList.toggle('d-none', !visible);
                if (visible) { shown += 1; }
            });
            if (noResults) { noResults.classList.toggle('d-none', shown > 0); }
        }
        if (search) { search.addEventListener('input', applyFilter); }
        if (filter) { filter.addEventListener('change', applyFilter); }

        // ------------------------------------------------------------ ended while open (AF-5)
        function enterEndedMode() {
            if (endedLive || renderedEnded) { return; }
            endedLive = true;
            var banner = document.getElementById('session-ended-live');
            if (banner) { banner.classList.remove('d-none'); }
            document.querySelectorAll('.mark-btn').forEach(function (b) { b.disabled = true; });
            if (bulkBtn) { bulkBtn.disabled = true; }
            if (typeof stopCamera === 'function') { stopCamera(true); }
        }

        // ------------------------------------------------------------ manual marks (AF-2)
        // Optimistic: paint first, revert on any failure, toast the outcome.
        function sendMark(studentId, status, reason) {
            var row = rowFor(studentId);
            if (!row || endedLive) { return; }
            var firstBtn = row.querySelector('.mark-btn');
            if (firstBtn && firstBtn.disabled) { return; }  // a mark for this row is still in flight
            var before = rowState(row);
            paintRow(row, status, true);
            recount();
            var payload = { student_id: studentId, status: status };
            if (reason) { payload.reason = reason; }
            row.querySelectorAll('.mark-btn').forEach(function (b) { b.disabled = true; });
            postJson(urls.mark, payload)
                .then(function (res) {
                    if (!res.data.success) {
                        paintRow(row, before.status, before.marked);
                        if (res.data.reason_required && !renderedEnded) {
                            enterEndedMode();
                        }
                        toast('danger', res.data.message || 'The change was not saved.');
                        return;
                    }
                    enableHistory(row, res.data.record_id);
                    toast('success', rowName(row) + ' marked ' + status + '.');
                })
                .catch(function (error) {
                    paintRow(row, before.status, before.marked);
                    toast('danger', error.message || 'No connection. The change was not saved.');
                })
                .finally(function () {
                    recount();
                    if (!endedLive) {
                        row.querySelectorAll('.mark-btn').forEach(function (b) { b.disabled = false; });
                    }
                });
        }

        var requestMark;
        if (renderedEnded && document.getElementById('reasonModal')) {
            // Ended session: every change is a correction and asks for a reason first (M2-S4).
            var reasonModalEl = document.getElementById('reasonModal');
            var reasonModal = bootstrap.Modal.getOrCreateInstance(reasonModalEl);
            var reasonForm = document.getElementById('reasonForm');
            var reasonText = document.getElementById('reasonText');
            var reasonCount = document.getElementById('reasonCount');
            var pendingMark = null;

            reasonText.addEventListener('input', function () { reasonCount.textContent = reasonText.value.length; });
            reasonModalEl.addEventListener('shown.bs.modal', function () { reasonText.focus(); });
            reasonForm.addEventListener('submit', function (event) {
                event.preventDefault();
                var reason = reasonText.value.trim();
                if (!reason) {
                    reasonText.classList.add('is-invalid');
                    return;
                }
                if (pendingMark) {
                    sendMark(pendingMark.studentId, pendingMark.status, reason);
                    pendingMark = null;
                }
                reasonModal.hide();
            });

            requestMark = function (studentId, status) {
                var row = rowFor(studentId);
                if (!row) { return; }
                pendingMark = { studentId: studentId, status: status };
                document.getElementById('reasonStudent').textContent = rowName(row);
                document.getElementById('reasonNewStatus').textContent = status;
                reasonText.value = '';
                reasonText.classList.remove('is-invalid');
                reasonCount.textContent = '0';
                reasonModal.show();
            };
        } else {
            requestMark = function (studentId, status) { sendMark(studentId, status, null); };
        }

        // The row forms post without JS; with JS the submit becomes a fetch.
        document.querySelectorAll('form.mark-form').forEach(function (form) {
            form.addEventListener('submit', function (event) {
                if (!('submitter' in event)) { return; }  // very old browser: let the form post natively
                event.preventDefault();
                var btn = event.submitter;
                if (!btn || !btn.classList.contains('mark-btn')) { return; }
                requestMark(btn.getAttribute('data-student-id'), btn.getAttribute('data-status'));
            });
        });

        // Keyboard: P / L / A on a focused row (or a control inside it); arrows move between visible rows.
        var KEYS = { p: 'present', l: 'late', a: 'absent' };
        rows.forEach(function (row) {
            row.addEventListener('keydown', function (event) {
                if (event.ctrlKey || event.metaKey || event.altKey) { return; }
                var tag = (event.target.tagName || '').toLowerCase();
                if (tag === 'input' || tag === 'textarea' || tag === 'select') { return; }
                var key = (event.key || '').toLowerCase();
                if (KEYS[key]) {
                    event.preventDefault();
                    if (!endedLive) { requestMark(row.getAttribute('data-student-id'), KEYS[key]); }
                } else if (key === 'arrowdown' || key === 'arrowup') {
                    var visible = rows.filter(function (r) { return !r.classList.contains('d-none'); });
                    var i = visible.indexOf(row) + (key === 'arrowdown' ? 1 : -1);
                    if (i >= 0 && i < visible.length) {
                        event.preventDefault();
                        visible[i].focus();
                    }
                }
            });
        });

        // ------------------------------------------------------------ bulk absent (AF-3)
        var bulkForm = document.getElementById('bulk-absent-form');
        var bulkModalEl = document.getElementById('bulkAbsentModal');
        var bulkConfirmForm = document.getElementById('bulkAbsentForm');
        if (bulkForm && bulkModalEl && bulkConfirmForm) {
            var bulkModal = bootstrap.Modal.getOrCreateInstance(bulkModalEl);
            bulkForm.addEventListener('submit', function (event) {
                event.preventDefault();
                if (!endedLive) { bulkModal.show(); }
            });
            bulkConfirmForm.addEventListener('submit', function (event) {
                event.preventDefault();
                var submit = bulkConfirmForm.querySelector('button[type="submit"]');
                AttendEase.setLoading(submit, true);
                postJson(urls.bulk, {})
                    .then(function (res) {
                        if (res.status === 409 && res.data.code === 'session_ended') {
                            enterEndedMode();
                        }
                        if (!res.data.success) {
                            toast('danger', res.data.message || 'Nothing was changed.');
                            return;
                        }
                        (res.data.records || []).forEach(function (item) {
                            var row = rowFor(item.student_id);
                            if (row) {
                                paintRow(row, 'absent', true);
                                enableHistory(row, item.record_id);
                            }
                        });
                        toast(res.data.count ? 'success' : 'info', res.data.message);
                    })
                    .catch(function (error) {
                        toast('danger', error.message || 'No connection. Nothing was changed.');
                    })
                    .finally(function () {
                        AttendEase.setLoading(submit, false);
                        bulkModal.hide();
                        recount();
                    });
            });
        }

        // ------------------------------------------------------------ camera panel toggle label
        var cameraBody = document.getElementById('camera-body');
        var toggleLabel = document.getElementById('camera-toggle-label');
        if (cameraBody && toggleLabel) {
            cameraBody.addEventListener('shown.bs.collapse', function () { toggleLabel.textContent = 'Hide'; });
            cameraBody.addEventListener('hidden.bs.collapse', function () { toggleLabel.textContent = 'Show'; });
        }

        // ------------------------------------------------------------ recognition (M3-S3 outcomes)
        var stopCamera = null;
        if (faceEnabled && document.getElementById('camera-panel')) {
            stopCamera = setupRecognition();
        }

        function setupRecognition() {
            var video = document.getElementById('webcam');
            var canvas = document.getElementById('canvas');
            var startBtn = document.getElementById('start-btn');
            var captureBtn = document.getElementById('capture-btn');
            var stopBtn = document.getElementById('stop-btn');
            var loadingIndicator = document.getElementById('loading-indicator');
            var recognitionResult = document.getElementById('recognition-result');
            var recognitionAlert = document.getElementById('recognition-alert');
            var recognitionTitle = document.getElementById('recognition-title');
            var recognitionMessage = document.getElementById('recognition-message');
            var stateEl = document.getElementById('recognition-state');
            var stateText = document.getElementById('recognition-state-text');
            var cameraError = document.getElementById('camera-error');
            var cameraErrorTitle = document.getElementById('camera-error-title');
            var cameraErrorMessage = document.getElementById('camera-error-message');
            var unavailableBanner = document.getElementById('face-unavailable');
            var cameraPanel = document.getElementById('camera-panel');
            var uncertainCard = document.getElementById('uncertain-card');
            var uncertainCandidates = document.getElementById('uncertain-candidates');
            var uncertainReject = document.getElementById('uncertain-reject');

            var stream = null;
            var captureInterval = null;
            var inFlight = false;          // at most one recognition request at a time
            var pausedUntil = 0;           // hold capture so a result stays readable
            var hideResultTimer = null;
            var pendingEventId = null;     // uncertain recognition awaiting the teacher

            var STATES = {
                off: 'Camera off',
                ready: 'Camera on, not looking for faces',
                scanning: 'Looking for faces\u2026',
                confirm: 'Waiting for you to check',
                error: 'Camera not working'
            };
            function setState(state) {
                stateEl.setAttribute('data-state', state);
                stateText.textContent = STATES[state] || state;
            }

            // Result area. kind: success | info | warning | danger | secondary.
            function showResult(kind, title, message, autoHideMs) {
                recognitionAlert.className = 'alert alert-' + kind;
                recognitionTitle.textContent = title;
                recognitionMessage.textContent = message || '';
                recognitionResult.classList.remove('d-none');
                if (hideResultTimer) {
                    clearTimeout(hideResultTimer);
                    hideResultTimer = null;
                }
                if (autoHideMs) {
                    hideResultTimer = setTimeout(function () { recognitionResult.classList.add('d-none'); }, autoHideMs);
                }
            }

            // AF-1: specific guidance per camera error; the roster keeps working.
            function showCameraError(err) {
                var name = err && err.name;
                var title = 'Camera not working';
                var msg;
                if (name === 'InsecureContext') {
                    title = 'Camera blocked';
                    msg = 'The browser blocked the camera because this site is not secure. Ask your school\'s IT team to set up a secure (https) address.';
                } else if (name === 'NotAllowedError' || name === 'SecurityError' || name === 'PermissionDeniedError') {
                    title = 'Camera not allowed';
                    msg = 'Allow the camera for this site (click the camera icon in the address bar), then press "Start Camera" again.';
                } else if (name === 'NotFoundError' || name === 'DevicesNotFoundError' || name === 'OverconstrainedError') {
                    title = 'No camera found';
                    msg = 'Plug in or turn on a camera, then press "Start Camera" again.';
                } else if (name === 'NotReadableError' || name === 'TrackStartError' || name === 'AbortError') {
                    title = 'Camera is busy';
                    msg = 'Another app or tab may be using the camera. Close it, then press "Start Camera" again.';
                } else {
                    msg = 'The camera did not start. Check your browser\'s camera settings and try again.';
                }
                cameraErrorTitle.textContent = title;
                cameraErrorMessage.textContent = msg;
                cameraError.classList.remove('d-none');
                setState('error');
            }

            function setCaptureLabel(icon, text) {
                var i = document.createElement('i');
                i.className = 'bi bi-' + icon + ' me-1';
                i.setAttribute('aria-hidden', 'true');
                captureBtn.replaceChildren(i, document.createTextNode(' ' + text));
            }

            // Stop the camera and loop. `closed`: recognition is over for good (ended or unavailable).
            function stop(closed) {
                if (captureInterval) {
                    clearInterval(captureInterval);
                    captureInterval = null;
                }
                if (stream) {
                    stream.getTracks().forEach(function (track) { track.stop(); });
                    stream = null;
                }
                video.srcObject = null;
                startBtn.disabled = !!closed;
                captureBtn.disabled = true;
                stopBtn.disabled = true;
                setCaptureLabel('camera', 'Start scanning');
                setState('off');
            }

            startBtn.addEventListener('click', function () {
                cameraError.classList.add('d-none');
                if (!window.isSecureContext || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
                    showCameraError({ name: window.isSecureContext ? 'NotFoundError' : 'InsecureContext' });
                    return;
                }
                startBtn.disabled = true;
                navigator.mediaDevices.getUserMedia({
                    video: { width: { ideal: 640 }, height: { ideal: 480 }, facingMode: 'user' }
                }).then(function (s) {
                    stream = s;
                    video.srcObject = s;
                    captureBtn.disabled = false;
                    stopBtn.disabled = false;
                    setState('ready');
                }).catch(function (err) {
                    startBtn.disabled = false;
                    showCameraError(err);
                });
            });

            // Start/pause scanning: one frame per second while running.
            captureBtn.addEventListener('click', function () {
                if (!stream) { return; }
                if (!captureInterval) {
                    captureInterval = setInterval(captureAndRecognize, 1000);
                    setCaptureLabel('pause-fill', 'Pause');
                    setState(pendingEventId !== null ? 'confirm' : 'scanning');
                } else {
                    clearInterval(captureInterval);
                    captureInterval = null;
                    setCaptureLabel('play-fill', 'Resume');
                    setState('ready');
                }
            });

            stopBtn.addEventListener('click', function () { stop(false); });
            window.addEventListener('pagehide', function () { stop(false); });

            function grabFrame() {
                var w = video.videoWidth || 640;
                var h = video.videoHeight || 480;
                var scale = Math.min(1, 640 / w);
                canvas.width = Math.round(w * scale);
                canvas.height = Math.round(h * scale);
                var ctx = canvas.getContext('2d');
                ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
                var dataUrl = canvas.toDataURL('image/jpeg', 0.9);
                ctx.clearRect(0, 0, canvas.width, canvas.height);  // keep no frame around
                return dataUrl;
            }

            function captureAndRecognize() {
                if (!stream || inFlight || pendingEventId !== null || Date.now() < pausedUntil || endedLive) { return; }
                if (!video.videoWidth) { return; }  // not playing yet
                inFlight = true;
                loadingIndicator.classList.remove('d-none');
                var image = grabFrame();
                var request = postJson(urls.recognize, { image: image });
                image = null;  // drop the frame reference once it is sent
                request
                    .then(function (res) {
                        var data = res.data;
                        if (res.status === 409) {
                            // The session was ended (e.g. in another tab): recognition is closed.
                            stop(true);
                            enterEndedMode();
                            return;
                        }
                        if (res.status === 503) {
                            // No key or models: face recognition is off; the roster still works.
                            stop(true);
                            cameraPanel.classList.add('d-none');
                            unavailableBanner.classList.remove('d-none');
                            return;
                        }
                        handleOutcome(data);
                    })
                    .catch(function (error) {
                        showResult('danger', 'Something went wrong', error.message || 'No connection. Please try again.');
                    })
                    .finally(function () {
                        inFlight = false;
                        loadingIndicator.classList.add('d-none');
                    });
            }

            var QUALITY_TITLES = {
                multiple_faces: 'More than one face',
                no_face: 'No face in view',
                too_small: 'Too far away'
            };

            function handleOutcome(data) {
                var outcome = data.outcome;
                if (outcome === 'matched' && data.student) {
                    if (data.already_marked) {
                        // The server kept the existing mark (teacher marks are never overridden).
                        showResult('info', 'Already marked', data.student.name + ' is already marked ' + data.status + '.', 3000);
                    } else {
                        showResult('success', 'Marked present by camera', data.student.name + ' marked present.', 3000);
                        var row = rowFor(data.student.id);
                        if (row) {
                            paintRow(row, 'present', true);
                            enableHistory(row, data.record_id);
                            recount();
                        }
                    }
                    pausedUntil = Date.now() + 3000;
                } else if (outcome === 'uncertain') {
                    showUncertain(data);
                } else if (outcome === 'quality') {
                    showResult('secondary', QUALITY_TITLES[data.code] || 'Picture not clear', data.message || 'No clear face in view.', 2000);
                } else if (outcome === 'no_match') {
                    showResult('warning', 'No match', data.message || 'The camera isn\'t sure who this is. Please mark by hand.', 3000);
                    pausedUntil = Date.now() + 1500;
                } else if (outcome === 'unavailable') {
                    recognitionResult.classList.add('d-none');
                } else {
                    showResult('warning', 'No match', data.message || 'The camera couldn\'t check this face. Please mark by hand.');
                }
            }

            // AF-4: uncertain -> "Face match suggested. Please confirm." Nothing is written until Confirm.
            function showUncertain(data) {
                recognitionResult.classList.add('d-none');
                if (!data.event_id || !Array.isArray(data.candidates) || !data.candidates.length) {
                    showResult('warning', 'No match', 'Please mark by hand.', 3000);
                    return;
                }
                pendingEventId = data.event_id;
                uncertainCandidates.replaceChildren();
                data.candidates.forEach(function (candidate) {
                    var btn = document.createElement('button');
                    btn.type = 'button';
                    btn.className = 'btn btn-success btn-sm';
                    btn.textContent = 'Confirm ' + candidate.name;  // textContent: names are never parsed as HTML
                    btn.addEventListener('click', function () { resolveUncertain('confirm', candidate.id); });
                    uncertainCandidates.appendChild(btn);
                });
                uncertainCard.classList.remove('d-none');
                setState('confirm');
            }

            function closeUncertain() {
                pendingEventId = null;
                uncertainCard.classList.add('d-none');
                uncertainCandidates.replaceChildren();
                setState(captureInterval ? 'scanning' : (stream ? 'ready' : 'off'));
            }

            function resolveUncertain(decision, studentId) {
                if (pendingEventId === null) { return; }
                var payload = { event_id: pendingEventId, decision: decision };
                if (studentId) { payload.student_id = studentId; }
                uncertainCard.querySelectorAll('button').forEach(function (b) { b.disabled = true; });
                postJson(urls.confirm, payload)
                    .then(function (res) {
                        var data = res.data;
                        if (res.status === 409 && data.code === 'session_ended') {
                            stop(true);
                            enterEndedMode();
                        }
                        if (!data.success) {
                            // e.g. the session ended, it was already resolved, or the window passed.
                            showResult('danger', 'Not saved', data.message || 'Please mark by hand.');
                        } else if (data.decision === 'reject') {
                            showResult('info', 'Not marked', 'Nothing was marked. Mark by hand if needed.', 3000);
                        } else if (data.already_marked) {
                            showResult('info', 'Already marked', data.message, 3000);
                        } else {
                            showResult('success', 'Marked', data.message, 3000);
                            var row = rowFor(data.student.id);
                            if (row) {
                                paintRow(row, 'present', true);
                                enableHistory(row, data.record_id);
                                recount();
                            }
                        }
                    })
                    .catch(function (error) {
                        showResult('danger', 'Not saved', error.message || 'No connection. Please try again.');
                    })
                    .finally(function () {
                        uncertainCard.querySelectorAll('button').forEach(function (b) { b.disabled = false; });
                        closeUncertain();
                        pausedUntil = Date.now() + 2000;
                    });
            }

            uncertainReject.addEventListener('click', function () { resolveUncertain('reject', null); });
            return stop;
        }

        // ------------------------------------------------------------ change history modal
        var historyModalEl = document.getElementById('historyModal');
        if (historyModalEl) {
            var historyModal = bootstrap.Modal.getOrCreateInstance(historyModalEl);
            var historyStatus = document.getElementById('historyStatus');
            var historyTable = document.getElementById('historyTable');
            var historyBody = document.getElementById('historyBody');
            var historyStudent = document.getElementById('historyStudent');
            var SOURCES = { system: 'Camera', 'manual-confirmed': 'Camera (checked by teacher)' };

            var cell = function (text) {
                var td = document.createElement('td');
                td.textContent = text;
                return td;
            };

            document.querySelectorAll('.history-btn').forEach(function (button) {
                button.addEventListener('click', function () {
                    var recordId = button.getAttribute('data-record-id');
                    if (!recordId) { return; }
                    historyBody.replaceChildren();
                    historyTable.classList.add('d-none');
                    historyStudent.textContent = '';
                    historyStatus.textContent = 'Loading...';
                    historyModal.show();
                    fetch(urls.history.replace(/\/0\/history$/, '/' + encodeURIComponent(recordId) + '/history'), {
                        headers: { 'Accept': 'application/json' },
                        credentials: 'same-origin'
                    })
                        .then(readJson)
                        .then(function (res) {
                            var data = res.data;
                            if (!data.success) {
                                historyStatus.textContent = data.message || 'Could not load the history.';
                                return;
                            }
                            historyStudent.textContent = data.student ? '- ' + data.student : '';
                            if (!data.history.length) {
                                historyStatus.textContent = 'No changes yet.';
                                return;
                            }
                            historyStatus.textContent = '';
                            data.history.forEach(function (item) {
                                var tr = document.createElement('tr');
                                var when = item.changed_at ? new Date(item.changed_at) : null;
                                tr.appendChild(cell(when && !isNaN(when) ? when.toLocaleString() : ''));
                                tr.appendChild(cell(item.by || '-'));
                                tr.appendChild(cell((item.old_status || '(new)') + ' \u2192 ' + item.new_status));
                                tr.appendChild(cell(SOURCES[item.source] || 'By hand'));
                                tr.appendChild(cell(item.reason || ''));
                                historyBody.appendChild(tr);
                            });
                            historyTable.classList.remove('d-none');
                        })
                        .catch(function (error) {
                            historyStatus.textContent = error.message || 'No connection. Please try again.';
                        });
                });
            });
        }

        recount();
    });
})();
