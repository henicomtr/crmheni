// Müşteri Bulma — firma kartı yardımcıları (derleme adımı yok, düz JS)
(function () {
    'use strict';

    // data-once: form bir kez gönderilir (çift tıklama aynı isteği iki kez yollamasın)
    document.querySelectorAll('form[data-once]').forEach(function (form) {
        form.addEventListener('submit', function (event) {
            if (form.dataset.sent) {
                event.preventDefault();
                return;
            }
            form.dataset.sent = '1';
            form.querySelectorAll('button[type="submit"]').forEach(function (button) {
                button.disabled = true;
            });
        });
    });

    // data-confirm: onay sorusu
    document.querySelectorAll('form[data-confirm]').forEach(function (form) {
        form.addEventListener('submit', function (event) {
            if (!window.confirm(form.dataset.confirm)) {
                event.preventDefault();
            }
        });
    });

    // Arka plan işi ilerlemesi: bitince sayfayı yenile
    document.querySelectorAll('.pb-job[data-job-id]').forEach(function (box) {
        var bar = box.querySelector('.pb-progress-bar');
        var message = box.querySelector('.pb-job-message');
        var url = '/esk/musteri-bulma/is/' + box.dataset.jobId;
        var failures = 0;

        function poll() {
            fetch(url, { credentials: 'same-origin', headers: { 'Accept': 'application/json' } })
                .then(function (response) {
                    if (!response.ok) { throw new Error('HTTP ' + response.status); }
                    return response.json();
                })
                .then(function (job) {
                    failures = 0;
                    bar.style.width = job.progress + '%';
                    message.textContent = job.message;
                    if (job.done) {
                        // Başlangıç mesajı tekrar görünmesin diye sorgusuz adrese dön
                        window.location.replace(window.location.pathname + '?t=' + Date.now() + '#' + (box.dataset.anchor || ''));
                    } else {
                        window.setTimeout(poll, 1500);
                    }
                })
                .catch(function () {
                    failures += 1;
                    if (failures < 5) {
                        window.setTimeout(poll, 3000);
                    } else {
                        message.textContent = 'İlerleme alınamadı; sayfayı yenileyin.';
                    }
                });
        }
        window.setTimeout(poll, 1000);
    });
})();
