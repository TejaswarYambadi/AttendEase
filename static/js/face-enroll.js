/*
 * Student face enrollment stepper (M4-S3, on the M3-S2 endpoints):
 * position -> capture (N samples, each checked by the server) -> review -> save.
 * Step 1 (consent) is a server-rendered form.
 *
 * Frames live only in memory for one request: nothing is written to web storage
 * or any cache, and frames are never logged. The per-frame lighting and
 * sharpness indicator is a rough local check on an 80x60 copy that is cleared right away.
 */
(function () {
    'use strict';

    document.addEventListener('DOMContentLoaded', function () {
        var root = document.getElementById('capture-step');
        if (!root) { return; }

        var REQUIRED = parseInt(root.getAttribute('data-required'), 10) || 3;
        var urls = {
            capture: root.getAttribute('data-capture-url'),
            complete: root.getAttribute('data-complete-url'),
            reset: root.getAttribute('data-reset-url')
        };
        var csrfMeta = document.querySelector('meta[name="csrf-token"]');
        var csrfToken = csrfMeta ? csrfMeta.getAttribute('content') : '';

        var video = document.getElementById('webcam');
        var canvas = document.getElementById('canvas');
        var qCanvas = document.getElementById('quality-canvas');
        var captureBtn = document.getElementById('capture-btn');
        var resetBtn = document.getElementById('reset-btn');
        var readyBtn = document.getElementById('position-ready');
        var submitBtn = document.getElementById('submit-btn');
        var reviewResetBtn = document.getElementById('review-reset-btn');
        var feedback = document.getElementById('feedback');
        var countEl = document.getElementById('sample-count');
        var dots = document.querySelectorAll('#sample-dots .sample-dot');
        var stepBadge = document.getElementById('step-badge');
        var stepTitle = document.getElementById('step-title');
        var lightEl = document.getElementById('quality-light');
        var sharpEl = document.getElementById('quality-sharp');
        var cameraContainer = document.getElementById('camera-container');
        var frameQuality = document.getElementById('frame-quality');

        var samples = parseInt(root.getAttribute('data-samples'), 10) || 0;
        var stream = null;
        var inFlight = false;   // one request at a time (no double submits)
        var finished = false;
        var step = 'position';
        var qualityTimer = null;
        var frameOk = false;

        var STEPS = {
            position: { n: 2, title: 'Get ready' },
            capture: { n: 3, title: 'Take ' + REQUIRED + ' pictures' },
            review: { n: 4, title: 'Check your pictures' },
            save: { n: 5, title: 'Saving' }
        };
        var ORDER = ['consent', 'position', 'capture', 'review', 'save'];

        // ------------------------------------------------------------ helpers
        function setFeedback(text, kind) {
            feedback.textContent = text || '';   // textContent: server messages are never parsed as HTML
            feedback.className = 'small mt-3' + (kind ? ' text-' + kind : '');
        }

        function postJSON(url, body) {
            return fetch(url, {
                method: 'POST',
                credentials: 'same-origin',
                headers: {
                    'Content-Type': 'application/json',
                    'Accept': 'application/json',
                    'X-CSRFToken': csrfToken
                },
                body: JSON.stringify(body || {})
            }).then(function (response) {
                return response.json().catch(function () { return {}; }).then(function (data) {
                    return { status: response.status, data: data || {} };
                });
            });
        }

        // Stepper header + visible pane.
        function goTo(next) {
            step = next;
            var idx = ORDER.indexOf(next);
            document.querySelectorAll('#enroll-stepper .enroll-step').forEach(function (li) {
                var i = ORDER.indexOf(li.getAttribute('data-step'));
                var state = li.querySelector('.enroll-step-state');
                li.classList.toggle('done', i < idx);
                if (i === idx) {
                    li.setAttribute('aria-current', 'step');
                } else {
                    li.removeAttribute('aria-current');
                }
                if (state) { state.textContent = i < idx ? ' (done)' : (i === idx ? ' (current)' : ''); }
            });
            ['position', 'capture', 'review', 'save'].forEach(function (k) {
                var pane = document.getElementById('pane-' + k);
                if (pane) { pane.classList.toggle('d-none', k !== next); }
            });
            var info = STEPS[next];
            if (info) {
                stepBadge.textContent = 'Step ' + info.n + ' of 5';
                stepTitle.textContent = info.title;
            }
            // The preview is only needed while positioning and capturing.
            var live = next === 'position' || next === 'capture';
            cameraContainer.classList.toggle('d-none', !live);
            frameQuality.classList.toggle('d-none', !live);
            if (!live) {
                stopQuality();
            } else if (stream) {
                startQuality();
            }
            render();
        }

        function render() {
            dots.forEach(function (dot, i) { dot.classList.toggle('done', i < samples); });
            countEl.textContent = 'Picture ' + Math.min(samples, REQUIRED) + ' of ' + REQUIRED + ' taken';
            captureBtn.disabled = inFlight || finished || !stream || samples >= REQUIRED;
            resetBtn.disabled = inFlight || finished;
            readyBtn.disabled = !stream || finished;
            submitBtn.disabled = inFlight || finished;
            reviewResetBtn.disabled = inFlight || finished;
        }

        // ------------------------------------------------------------ camera
        function stopCamera() {
            stopQuality();
            if (stream) {
                stream.getTracks().forEach(function (track) { track.stop(); });
                stream = null;
            }
            video.srcObject = null;
        }

        function showCameraError(err) {
            var name = err && err.name;
            var title = 'Camera not working';
            var msg;
            if (name === 'InsecureContext') {
                title = 'Camera blocked on this website';
                msg = 'Your browser blocks the camera on this website because the connection is not secure. Please tell your teacher or school admin.';
            } else if (name === 'NotAllowedError' || name === 'SecurityError' || name === 'PermissionDeniedError') {
                title = 'Camera not allowed';
                msg = 'Allow the camera for this website (usually the camera icon in the address bar), then reload the page.';
            } else if (name === 'NotFoundError' || name === 'DevicesNotFoundError' || name === 'OverconstrainedError') {
                title = 'No camera found';
                msg = 'Connect a camera or turn it on, then reload the page.';
            } else if (name === 'NotReadableError' || name === 'TrackStartError' || name === 'AbortError') {
                title = 'Camera is busy';
                msg = 'Another app or tab may be using the camera. Close it and reload the page.';
            } else {
                msg = 'The camera could not start. Check your browser\'s camera settings and reload the page.';
            }
            document.getElementById('camera-error-title').textContent = title;
            document.getElementById('camera-error-message').textContent = msg +
                ' Your teacher can always mark you by hand.';
            document.getElementById('camera-error').classList.remove('d-none');
        }

        function startCamera() {
            if (!window.isSecureContext || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
                showCameraError({ name: window.isSecureContext ? 'NotFoundError' : 'InsecureContext' });
                render();
                return Promise.resolve();
            }
            return navigator.mediaDevices.getUserMedia({
                video: { width: { ideal: 640 }, height: { ideal: 480 }, facingMode: 'user' }
            }).then(function (s) {
                stream = s;
                video.srcObject = s;
                startQuality();
            }).catch(function (err) {
                showCameraError(err);
            }).then(render);
        }

        // ------------------------------------------------------------ per-frame quality indicator
        function setIndicator(el, icon, label, value, ok) {
            el.className = 'badge ' + (ok === null ? 'text-bg-secondary' : (ok ? 'text-bg-success' : 'text-bg-warning'));
            var i = document.createElement('i');
            i.className = 'bi bi-' + (ok === null ? icon : (ok ? 'check-circle-fill' : 'exclamation-triangle-fill')) + ' me-1';
            i.setAttribute('aria-hidden', 'true');
            el.replaceChildren(i, document.createTextNode(label + ': ' + value));
        }

        // Mean brightness and a simple edge-energy score from an 80x60 copy of the frame.
        function checkFrame() {
            if (!stream || !video.videoWidth) { return; }
            var ctx = qCanvas.getContext('2d', { willReadFrequently: true });
            var w = qCanvas.width, h = qCanvas.height;
            ctx.drawImage(video, 0, 0, w, h);
            var px = ctx.getImageData(0, 0, w, h).data;
            ctx.clearRect(0, 0, w, h);  // keep no frame around
            var lum = new Float32Array(w * h);
            var sum = 0;
            for (var p = 0, i = 0; p < px.length; p += 4, i += 1) {
                lum[i] = 0.299 * px[p] + 0.587 * px[p + 1] + 0.114 * px[p + 2];
                sum += lum[i];
            }
            var mean = sum / (w * h);
            var edge = 0;
            for (var y = 0; y < h - 1; y += 1) {
                for (var x = 0; x < w - 1; x += 1) {
                    var k = y * w + x;
                    edge += Math.abs(lum[k] - lum[k + 1]) + Math.abs(lum[k] - lum[k + w]);
                }
            }
            edge = edge / ((w - 1) * (h - 1) * 2);
            var lightOk = mean >= 60 && mean <= 200;
            var sharpOk = edge >= 4;
            setIndicator(lightEl, 'brightness-high', 'Lighting', mean < 60 ? 'too dark' : (mean > 200 ? 'too bright' : 'Good'), lightOk);
            setIndicator(sharpEl, 'eye', 'Sharpness', sharpOk ? 'Good' : 'blurry, hold still', sharpOk);
            frameOk = lightOk && sharpOk;
        }

        function startQuality() {
            if (!qualityTimer) { qualityTimer = setInterval(checkFrame, 500); }
        }

        function stopQuality() {
            if (qualityTimer) {
                clearInterval(qualityTimer);
                qualityTimer = null;
            }
        }

        function grabFrame() {
            // Downscale to at most 640 px wide; well under the request size limit.
            var w = video.videoWidth || 640, h = video.videoHeight || 480;
            var scale = Math.min(1, 640 / w);
            canvas.width = Math.round(w * scale);
            canvas.height = Math.round(h * scale);
            var ctx = canvas.getContext('2d');
            ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
            var dataUrl = canvas.toDataURL('image/jpeg', 0.9);
            ctx.clearRect(0, 0, canvas.width, canvas.height);
            return dataUrl;
        }

        // ------------------------------------------------------------ actions
        readyBtn.addEventListener('click', function () {
            if (!stream) { return; }
            goTo('capture');
            setFeedback(frameOk ? 'Look at the camera and press "Take picture".'
                                : 'Tip: the checks above don\'t say "Good" yet, so you may need to take the picture again.', '');
            captureBtn.focus();
        });

        captureBtn.addEventListener('click', function () {
            if (inFlight || finished || !stream || samples >= REQUIRED) { return; }
            inFlight = true; render();
            setFeedback('Checking...', '');
            var image = grabFrame();
            var request = postJSON(urls.capture, { image: image });
            image = null;  // drop the frame reference as soon as it is sent
            request.then(function (res) {
                if (res.data.accepted) {
                    samples = res.data.samples;
                    if (samples >= REQUIRED) {
                        setFeedback('All pictures taken. Check them and save.', 'success');
                        goTo('review');
                    } else {
                        setFeedback('Picture ' + samples + ' is good. Turn your head a tiny bit and take the next one.', 'success');
                    }
                } else if (res.data.code === 'enough_samples') {
                    samples = REQUIRED;
                    goTo('review');
                } else if (res.status === 403 || res.status === 503) {
                    // Consent missing or face features unavailable: reload to show the right step.
                    setFeedback(res.data.message || 'Please reload the page.', 'danger');
                    finished = true;
                    stopCamera();
                    setTimeout(function () { window.location.reload(); }, 1500);
                } else {
                    // Quality failure (422) and other errors carry a human hint.
                    setFeedback(res.data.message || 'That picture could not be used. Please try again.', 'danger');
                }
            }).catch(function () {
                setFeedback('Connection problem. Please try again.', 'danger');
            }).then(function () {
                inFlight = false; render();
            });
        });

        function resetSamples() {
            if (inFlight || finished) { return; }
            inFlight = true; render();
            postJSON(urls.reset, {}).then(function (res) {
                if (res.data.success) {
                    samples = 0;
                    setFeedback('Pictures cleared. Start again.', '');
                    if (!stream) { startCamera(); }
                    goTo('position');
                } else {
                    setFeedback(res.data.message || 'Could not clear the pictures. Please try again.', 'danger');
                }
            }).catch(function () {
                setFeedback('Connection problem. Please try again.', 'danger');
            }).then(function () {
                inFlight = false; render();
            });
        }
        resetBtn.addEventListener('click', resetSamples);
        reviewResetBtn.addEventListener('click', resetSamples);

        submitBtn.addEventListener('click', function () {
            if (inFlight || finished) { return; }
            inFlight = true;
            goTo('save');
            setFeedback('', '');
            postJSON(urls.complete, {}).then(function (res) {
                if (res.data.success) {
                    finished = true;
                    stopCamera();
                    setFeedback('All done.', 'success');
                    window.location.assign(res.data.redirect || window.location.href);
                    return;
                }
                // inconsistent / expired / duplicate: the server discarded the samples.
                if (['inconsistent', 'restart', 'not_enough_samples', 'duplicate'].indexOf(res.data.code) !== -1) {
                    samples = 0;
                }
                setFeedback(res.data.message || 'Could not finish. Please try again.', 'danger');
                if (samples >= REQUIRED) {
                    goTo('review');
                } else {
                    if (!stream) { startCamera(); }
                    goTo(samples > 0 ? 'capture' : 'position');
                }
            }).catch(function () {
                setFeedback('Connection problem. Please try again.', 'danger');
                goTo('review');
            }).then(function () {
                inFlight = false; render();
            });
        });

        window.addEventListener('pagehide', stopCamera);

        // A full draft (e.g. after a reload) goes straight to review; a partial one to capture.
        if (samples >= REQUIRED) {
            goTo('review');
        } else {
            goTo(samples > 0 ? 'capture' : 'position');
            startCamera();
        }
    });
})();
