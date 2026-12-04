const SKILL_ID = Number(document.currentScript.dataset.skillId);
const layout = document.getElementById('learn-layout');
const LESSON_PRICE = Number(layout.dataset.lessonPrice || 0);

// ============ حفظ نقطة أساسية (checkbox) ============
document.querySelectorAll('.kp-check').forEach(cb => {
    cb.addEventListener('change', async () => {
        const lessonKey = cb.dataset.lesson;
        const index = Number(cb.dataset.index);
        const item = cb.closest('.kp-item');
        cb.disabled = true;
        try {
            const r = await fetch('/skills/' + SKILL_ID + '/keypoint', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({
                    lesson_key: lessonKey,
                    point_index: index,
                    checked: cb.checked,
                    note: ''
                })
            });
            const d = await r.json();
            if (!d.ok) {
                alert(d.error || 'Could not save');
                cb.checked = !cb.checked;
            } else {
                item.classList.toggle('is-checked', cb.checked);
                updateCompleteButton();
            }
        } catch (e) {
            alert('Network error');
            cb.checked = !cb.checked;
        } finally {
            cb.disabled = false;
        }
    });
});

// ============ فتح/إغلاق حقل الملاحظة ============
document.querySelectorAll('.kp-note-toggle').forEach(btn => {
    btn.addEventListener('click', () => {
        const ki = btn.dataset.kpToggle;
        const noteBox = document.querySelector('[data-kp-note="' + ki + '"]');
        if (!noteBox) return;
        const isHidden = noteBox.style.display === 'none';
        noteBox.style.display = isHidden ? 'block' : 'none';
        if (isHidden) noteBox.querySelector('textarea').focus();
    });
});

// ============ حفظ الملاحظة ============
document.querySelectorAll('.save-note').forEach(btn => {
    btn.addEventListener('click', async () => {
        const ki = btn.dataset.kpSave;
        const textarea = document.querySelector('[data-kp-note-input="' + ki + '"]');
        const cb = document.querySelector('.kp-check[data-index="' + ki + '"]');
        if (!textarea || !cb) return;
        const note = textarea.value;
        btn.disabled = true;
        btn.textContent = 'Saving...';
        try {
            const r = await fetch('/skills/' + SKILL_ID + '/keypoint', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({
                    lesson_key: cb.dataset.lesson,
                    point_index: Number(ki),
                    checked: cb.checked,
                    note: note
                })
            });
            const d = await r.json();
            if (!d.ok) {
                alert(d.error || 'Could not save note');
            } else {
                btn.textContent = 'Saved ✓';
                setTimeout(() => { btn.textContent = 'Save note'; btn.disabled = false; }, 1200);
            }
        } catch (e) {
            alert('Network error');
            btn.disabled = false;
            btn.textContent = 'Save note';
        }
    });
});

// ============ تفعيل زر إكمال الدرس عند اكتمال كل النقاط ============
function updateCompleteButton() {
    const btn = document.querySelector('.complete-btn');
    if (!btn) return;
    const total = Number(btn.dataset.totalKps || 0);
    const hint = document.getElementById('complete-hint');
    if (total === 0) {
        // درس بدون نقاط أساسية → الزر متاح دائماً
        btn.disabled = false;
        if (hint) hint.textContent = '';
        return;
    }
    const checked = document.querySelectorAll(
        '.kp-check[data-lesson="' + btn.dataset.lesson + '"]:checked'
    ).length;
    btn.disabled = checked < total;
    if (hint) {
        hint.textContent = checked < total
            ? `Checked ${checked} of ${total} key points. Check all to unlock.`
            : 'All key points checked. You can now complete the lesson.';
    }
}
updateCompleteButton();

// ============ إكمال الدرس (خصم النقاط) ============
document.querySelectorAll('.complete-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
        if (!confirm('Complete this lesson? ' + LESSON_PRICE + ' points will be deducted.')) return;
        btn.disabled = true;
        btn.textContent = 'Completing...';
        try {
            const r = await fetch('/skills/' + SKILL_ID + '/complete-lesson', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({lesson_key: btn.dataset.lesson})
            });
            const d = await r.json();
            if (d.ok) {
                document.getElementById('balance').textContent = d.balance;
            if (d.ok) {
                document.getElementById('balance').textContent = d.balance;
                
                // 1. إطلاق تأثير القصاصات
                confetti({
                    particleCount: 150,
                    spread: 80,
                    origin: { y: 0.6 },
                    colors: ['#6558d3', '#ff6b5b', '#25845c', '#f4c95d']
                });

                // 2. تأخير إعادة تحميل الصفحة 1.5 ثانية لكي يرى المستخدم الاحتفال
                setTimeout(() => {
                    location.reload();
                }, 1500); 
            }
            } else {
                alert(d.error || 'Could not complete the lesson');
                btn.disabled = false;
                btn.textContent = '✔ Complete Lesson (' + LESSON_PRICE + ' points)';
            }
        } catch (e) {
            alert('Network error');
            btn.disabled = false;
            btn.textContent = '✔ Complete Lesson (' + LESSON_PRICE + ' points)';
        }
    });
});

// ============ تسليم الامتحان القصير ============

// ============ تسليم الامتحان القصير ============
document.querySelectorAll('.exam-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
        const key = btn.dataset.exam;
        const answers = {};
        document.querySelectorAll('input[name^="' + key + '_q"]:checked').forEach(i => {
            answers[i.name.replace(key + '_q', '')] = Number(i.value);
        });
        
        btn.disabled = true;
        btn.textContent = 'Submitting...';
        
        try {
            const r = await fetch('/skills/' + SKILL_ID + '/short-exam/' + key, {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({answers: answers})
            });
            const d = await r.json();
            const out = document.getElementById('result-' + key);
            
            if (d.ok) {
                if (d.passed) {
                    out.textContent = 'Your score: ' + d.score + '% — Passed! ✅';
                    out.style.color = '#25845c';
                    
                    // إطلاق القصاصات عند النجاح
                    confetti({
                        particleCount: 200,
                        spread: 100,
                        origin: { y: 0.6 },
                        colors: ['#6558d3', '#ff6b5b', '#25845c', '#f4c95d']
                    });
                    
                    // تحديث الصفحة بعد النجاح للانتقال للدرس التالي
                    setTimeout(() => location.reload(), 2000);
                    
                } else {
                    // عند الفشل: العودة لواجهة البداية مع رسالة فشل
                    out.textContent = 'Your score: ' + d.score + '% — Failed. Please review and try again.';
                    out.style.color = '#d93025';
                    out.classList.add('failed');
                    
                    // تأثير الاهتزاز
                    document.getElementById('exam-box-' + key).style.animation = 'shake 0.5s ease-in-out';
                    
                    setTimeout(() => {
                        // إخفاء صندوق الأسئلة
                        document.getElementById('exam-box-' + key).style.display = 'none';
                        
                        // إظهار واجهة البداية
                        const introCard = document.getElementById('exam-intro-' + key);
                        introCard.style.display = 'block';
                        introCard.style.animation = 'fadeInUp 0.4s ease-out forwards';
                        
                        // تحديث نص زر البدء
                        const startBtn = introCard.querySelector('.start-exam-btn');
                        if(startBtn) startBtn.innerHTML = '🔄 Retake Assignment';
                        
                        // إعادة تفعيل زر التسليم (في حال أراد المحاولة مرة أخرى)
                        btn.disabled = false;
                        btn.textContent = 'Submit Assignment';
                        out.textContent = '';
                        out.classList.remove('failed');
                        
                        // مسح الإجابات المحددة سابقاً
                        document.querySelectorAll('input[name^="' + key + '_q"]:checked').forEach(i => {
                            i.checked = false;
                        });
                        
                        // التمرير لأعلى الصفحة
                        window.scrollTo({ top: 0, behavior: 'smooth' });
                        
                        // تحديث السجل المرئي (بدون إعادة تحميل)
                        const historyDiv = introCard.querySelector('div[style*="background: #fff"]');
                        if (!historyDiv) {
                            // إذا لم يكن هناك سجل سابق، نضيفه
                            const newHistory = document.createElement('div');
                            newHistory.style = 'background: #fff; border: 1px solid #eae8f3; border-radius: 12px; padding: 15px; margin-bottom: 20px;';
                            newHistory.innerHTML = `
                                <h4 style="margin: 0 0 10px; color: var(--color-primary); font-size: 0.95rem;">Your Previous Attempts</h4>
                                <div style="display: flex; justify-content: space-between; align-items: center; font-size: 0.85rem; color: var(--color-muted);">
                                    <span>Last attempt: <strong>Just now</strong></span>
                                    <span style="color: #d93025; font-weight: bold;">Score: ${d.score}% (Failed)</span>
                                    <span>Total attempts: 1</span>
                                </div>
                            `;
                            const startBtn = introCard.querySelector('.start-exam-btn');
                            introCard.insertBefore(newHistory, startBtn);
                        } else {
                            // تحديث السجل الموجود
                            historyDiv.innerHTML = `
                                <h4 style="margin: 0 0 10px; color: var(--color-primary); font-size: 0.95rem;">Your Previous Attempts</h4>
                                <div style="display: flex; justify-content: space-between; align-items: center; font-size: 0.85rem; color: var(--color-muted);">
                                    <span>Last attempt: <strong>Just now</strong></span>
                                    <span style="color: #d93025; font-weight: bold;">Score: ${d.score}% (Failed)</span>
                                    <span>Total attempts: ...</span>
                                </div>
                            `;
                        }
                    }, 2000);
                }
            } else {
                out.textContent = d.error || 'Could not submit';
                btn.disabled = false;
                btn.textContent = 'Submit Assignment';
            }
        } catch (e) {
            alert('Network error');
            btn.disabled = false;
            btn.textContent = 'Submit Assignment';
        }
    });
});

// ============ التنقل بين الدروس من خريطة الدروس ============
document.querySelectorAll('.map-item').forEach(item => {
    item.addEventListener('click', () => {
        if (item.dataset.locked === '1') {
            alert('🔒 Complete the previous content first.');
            return;
        }
        const key = item.dataset.key;
        // إعادة تحميل الصفحة مع تمرير الدرس المطلوب كـ query param
        const url = new URL(window.location.href);
        url.searchParams.set('lesson', key);
        window.location.href = url.toString();
    });
});
// ============ بدء الامتحان (إخفاء الواجهة وإظهار الأسئلة) ============
document.querySelectorAll('.start-exam-btn').forEach(btn => {
    btn.addEventListener('click', function() {
        const targetId = this.dataset.target;
        const examBox = document.getElementById(targetId);
        const introCard = document.getElementById('exam-intro-' + targetId.replace('exam-box-', ''));
        
        if (examBox && introCard) {
            // إخفاء الواجهة
            introCard.style.display = 'none';
            // إظهار الأسئلة مع تأثير بسيط
            examBox.style.display = 'block';
            examBox.style.animation = 'fadeInUp 0.4s ease-out forwards';
            
            // التمرير لأعلى الأسئلة بسلاسة
            window.scrollTo({ top: examBox.offsetTop - 100, behavior: 'smooth' });
        }
    });
});
