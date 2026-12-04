/* ============================================================
   صفحة إنشاء المهارة - الفكرة العامة:
   1) كل البيانات تُحفظ في كائن واحد اسمه state (مصدر الحقيقة الوحيد).
   2) دوال الـ View تحوّل state إلى HTML.
   3) أي تغيير ← نعدّل state ← نستدعي render() ليُعاد رسم الصفحة.
   4) عند الضغط على "Publish" نرسل state.course إلى Flask كـ JSON.
   ============================================================ */


// ============================================================
// 1) الحالة (State)
// ============================================================
const state = {
    course: {
        name: '',
        description: '',
        size: 'full',
        items: [],
        finalExam: {
            title: 'Final Exam',
            questions: []
        }
    },
    editor: null
};

const $main = document.getElementById('main-card');
const $side = document.getElementById('side-card');


// ============================================================
// 2) دوال مساعدة
// ============================================================

// تحويل النص لـ HTML آمن (يمنع XSS إذا كتب المستخدم سكربت مثلاً)
const esc = s => String(s ?? '').replace(/[&<>"']/g,
    c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

const cap = s => s[0].toUpperCase() + s.slice(1);

// قراءة قيمة من state عبر مسار نصي: getPath('editor.sub') → state.editor.sub
function getPath(path) {
    return path.split('.').reduce((obj, key) => obj[key], state);
}

// كتابة قيمة في state عبر مسار: setPath('course.name', 'Python')
function setPath(path, value) {
    const keys = path.split('.');
    const last = keys.pop();                 // آخر جزء هو اسم الخاصية المراد تغييرها
    getPath(keys.join('.'))[last] = value;   // نصل للكائن الأب ثم نغيّر الخاصية
}

// عدد الدروس الكلي (الدروس المنفردة + دروس داخل الفصول)
function countLessons() {
    return state.course.items.reduce((n, it) =>
        n + (it.type === 'lesson' ? 1 : it.type === 'chapter' ? it.lessons.length : 0), 0);
}

// مصانع العناصر الجديدة
const newLesson  = () => ({ type: 'lesson',  title: '', explanation: '', keyPoints: [''] });
const newChapter = () => ({ type: 'chapter', title: '', lessons: [] });
const newQuestion = kind => kind === 'tf'
    ? { type: 'tf',  text: '', options: ['True', 'False'], correct: 0 }
    : { type: 'mcq', text: '', options: ['', '', '', ''],   correct: 0 };
const newExam = () => ({ type: 'exam', title: '', examType: 'mcq', questions: [newQuestion('mcq')] });


// ============================================================
// 3) دوال العرض (Views) - تُرجع نص HTML
// ============================================================

function render() {
    const e = state.editor;
    // لون حدود البطاقة حسب الوضع (ذهبي للتحرير، أحمر للامتحان)
    $main.className = 'cs-card' + (e ? (e.mode === 'exam' ? ' mode-exam' : ' mode-edit') : '');

    $main.innerHTML =
        !e                  ? listView()    :
        e.mode === 'lesson'  ? lessonView()  :
        e.mode === 'chapter' ? chapterView() : examView();

    renderSide();
}

// ---------- الشاشة الرئيسية (الصورة 1) ----------
function listView() {
    const c = state.course;


    const icons = { lesson: '📄', chapter: '📁', exam: '📝' };
    const rows = c.items.map((it, i) => `
        <div class="cs-item is-${it.type}" draggable="true" data-drag="${i}">
            <span class="grip">⋮⋮</span>
            <span>${i + 1}</span>
            <span class="name">${icons[it.type]} ${esc(it.title || 'Untitled ' + it.type)}</span>
            <button type="button" class="cs-icon" data-action="edit" data-i="${i}" title="Edit">✏️</button>
            <button type="button" class="cs-icon" data-action="delete" data-i="${i}" title="Delete">🗑️</button>
        </div>`).join('') || '<p style="color:var(--muted)">Nothing here yet. Add your first lesson below.</p>';

    return `
        <label class="cs-label">Skill name</label>
        <input class="cs-input" data-path="course.name" value="${esc(c.name)}" placeholder="Skill name">
        <label class="cs-label">Description</label>
        <textarea class="cs-input" data-path="course.description" rows="3" maxlength="2000"
                  placeholder="What will learners be able to do after this skill?">${esc(c.description || '')}</textarea>
        <label class="cs-label">Keywords (comma separated)</label>
        <input class="cs-input" id="skill-keywords-input" value="${esc(c.keywords || '')}" placeholder="e.g. python, programming, backend">
        
        <label class="cs-label">Skill size</label>

        <div class="cs-chips">
            <button type="button"
                class="cs-chip ${c.size === 'full' ? 'active' : ''}"
                data-action="skill-size"
                data-size="full">
                Full Skill (50 points)
            </button>

            <button type="button"
                class="cs-chip ${c.size === 'half' ? 'active' : ''}"
                data-action="skill-size"
                data-size="half">
                Half Skill (25 points)
            </button>

            <button type="button"
                class="cs-chip ${c.size === 'part' ? 'active' : ''}"
                data-action="skill-size"
                data-size="part">
                Part of Skill (10 points)
            </button>
        </div>
                
        <div class="cs-count" id="skill-price-preview"></div>
        
        <label class="cs-label">Number of lessons</label>
        <span class="cs-count">${countLessons()}</span>

        <label class="cs-label">Lessons list</label>
        ${rows}

        <div class="cs-panel exam" style="margin-top:20px">
            <h3>Final Exam</h3>
            <p>Write at least 10 final-exam questions. Learners must score 80% to pass.</p>
            <div class="cs-count">${c.finalExam.questions.length} / 10 questions</div>
            <button type="button" class="cs-btn coral" data-action="edit-final">Edit Final Exam</button>
        </div>
        <div class="cs-actions">
            <button type="button" class="cs-btn primary" data-action="new-lesson">+ Add Lesson</button>
            <button type="button" class="cs-btn" data-action="new-chapter">+ Add Chapter</button>
            <button type="button" class="cs-btn coral" data-action="new-exam">+ Add Exam</button>
        </div>
        <button type="button" class="cs-btn primary block cs-publish" data-action="publish">Publish skill</button>`;
}

// ---------- نموذج الدرس (يُستخدم للدرس المنفرد وللدرس داخل الفصل) ----------
// path = مكان بيانات الدرس في state ('editor.data' أو 'editor.sub')
function lessonForm(path, d) {
    const kps = d.keyPoints.map((k, i) => `
        <div class="cs-row">
            <input class="cs-input" data-path="${path}.keyPoints.${i}" value="${esc(k)}" placeholder="Key point">
            <button type="button" class="cs-icon" data-action="del-kp" data-path="${path}" data-i="${i}">🗑️</button>
        </div>`).join('');

    return `
        <label class="cs-label">Lesson name</label>
        <input class="cs-input" data-path="${path}.title" value="${esc(d.title)}" placeholder="Lesson name">

        <label class="cs-label">Explanation</label>
        <textarea class="cs-input" rows="4" data-path="${path}.explanation"
                  placeholder="Describe the lesson content...">${esc(d.explanation)}</textarea>

        <label class="cs-label">Key points</label>
        ${kps}
        <button type="button" class="cs-link" data-action="add-kp" data-path="${path}">+ Add key point</button>`;
}

// أزرار الأسفل المشتركة (Cancel / Save)
function footer(label, cls) {
    return `<div class="cs-footer">
        <button type="button" class="cancel" data-action="cancel">Cancel</button>
        <button type="button" class="cs-btn ${cls}" data-action="save-editor">+ ${label}</button>
    </div>`;
}

// ---------- محرر الدرس (الصورة 3) ----------
function lessonView() {
    const e = state.editor;
    return `<h2>${e.index === null ? 'Add' : 'Edit'} Lesson</h2>
        <div class="cs-panel">${lessonForm('editor.data', e.data)}</div>
        ${footer('Save Lesson', 'primary')}`;
}

// ---------- محرر الفصل (الصورة 2) ----------
function chapterView() {
    const e = state.editor, d = e.data;

    // الدروس المضافة للفصل حتى الآن
    const lessons = d.lessons.map((l, i) => `
        <div class="cs-mini">
            <button type="button" class="cs-icon" data-action="del-chap-lesson" data-i="${i}">🗑️</button>
            <b>${esc(l.title)}</b>
            <div>${esc(l.explanation.slice(0, 60))}</div>
            <div>${l.keyPoints.filter(Boolean).length} key points</div>
            <button type="button" class="cs-link" data-action="edit-chap-lesson" data-i="${i}">Edit</button>
        </div>`).join('');

    // إما نموذج درس جديد (e.sub موجود) أو زر لفتحه
    const sub = e.sub
        ? `<div class="cs-panel">${lessonForm('editor.sub', e.sub)}
              <div class="cs-footer">
                  <button type="button" class="cancel" data-action="cancel-sub">Cancel</button>
                  <button type="button" class="cs-btn primary" data-action="save-sub">Save lesson</button>
              </div></div>`
        : `<button type="button" class="cs-btn primary block" data-action="new-sub">+ Add lesson to chapter</button>`;

    return `<h2>${e.index === null ? 'Add' : 'Edit'} Chapter</h2>
        <input class="cs-input" data-path="editor.data.title" value="${esc(d.title)}" placeholder="Enter chapter title...">
        <div class="cs-dashed">
            <b>Lessons in this chapter</b>
            ${lessons}
            ${sub}
        </div>
        ${footer('Save Chapter', 'primary')}`;
}

// ---------- محرر الامتحان (الصورة 4) ----------
// ---------- محرر الامتحان (الصورة 4) ----------
function examView() {
    const e = state.editor, d = e.data;

    const questions = d.questions.map((q, qi) => {

        // زرّان صغيران لتبديل نوع هذا السؤال تحديداً
        const typeButtons = `
            <div class="cs-chips" style="margin-bottom:8px">
                <button type="button"
                        class="cs-chip ${q.type === 'mcq' ? 'active' : ''}"
                        data-action="q-type" data-i="${qi}" data-t="mcq"
                        style="padding:4px 10px;font-size:.8rem">
                    MCQ
                </button>
                <button type="button"
                        class="cs-chip ${q.type === 'tf' ? 'active' : ''}"
                        data-action="q-type" data-i="${qi}" data-t="tf"
                        style="padding:4px 10px;font-size:.8rem">
                    True / False
                </button>
            </div>`;

        const opts = q.options.map((o, oi) => `
            <div class="cs-opt">
                <input type="radio" name="q${qi}" value="${oi}"
                       data-path="editor.data.questions.${qi}.correct"
                       ${q.correct === oi ? 'checked' : ''}>
                ${q.type === 'tf'
                    ? `<span>${esc(o)}</span>`
                    : `<input class="cs-input"
                              data-path="editor.data.questions.${qi}.options.${oi}"
                              value="${esc(o)}"
                              placeholder="Option ${oi + 1}">`}
            </div>`).join('');

        return `<div class="cs-q">
            ${typeButtons}
            <div class="cs-row">
                <b>${qi + 1}</b>
                <input class="cs-input"
                       data-path="editor.data.questions.${qi}.text"
                       value="${esc(q.text)}"
                       placeholder="Question text...">
                <button type="button" class="cs-icon"
                        data-action="del-question" data-i="${qi}">🗑️</button>
            </div>
            <div class="cs-opts">${opts}</div>
        </div>`;
    }).join('');

    const titleLabel = e.mode === 'final'
        ? 'Edit Final Exam'
        : (e.index === null ? 'Add' : 'Edit') + ' Exam';

    return `<h2>${titleLabel}</h2>
        <div class="cs-panel exam">
            <label class="cs-label">Exam title</label>
            <input class="cs-input"
                   data-path="editor.data.title"
                   value="${esc(d.title)}"
                   placeholder="Enter exam title...">

            <label class="cs-label">
                Questions
                <small style="color:var(--muted);font-weight:400">
                    (choose MCQ or True/False for each question individually)
                </small>
            </label>
            ${questions}
            <button type="button" class="cs-add-q" data-action="add-question">
                + Add question
            </button>
        </div>
        ${footer('Save Exam', 'coral')}`;
}

// ---------- معاينة الكورس على اليمين (شجرة) ----------
function renderSide() {
    const c = state.course;
    const node = it => {
        if (it.type === 'chapter')
            return `<li>📁 ${esc(it.title || 'Chapter')}<ul>
                ${it.lessons.map(l => `<li>📄 ${esc(l.title)}</li>`).join('')}</ul></li>`;
        if (it.type === 'lesson')
            return `<li>📄 ${esc(it.title || 'Lesson')}</li>`;
        return `<li class="exam">📝 ${esc(it.title || 'Exam')} (${it.questions.length} Q.)</li>`;
    };

    $side.innerHTML = `
        <h3>Your Course</h3>
        <div class="cs-meta">
            <b>${esc(c.name || 'Course title')}</b>
            <span class="cs-badge">
                ${c.size === 'full' ? 'Full Skill' : c.size === 'half' ? 'Half Skill' : 'Part of Skill'}
            </span>
            <span>${countLessons()} Lessons</span>
        </div>
        <ul class="cs-tree">${c.items.map(node).join('')}</ul>`;
}


// ============================================================
// 4) الأحداث (Events) - نستخدم "تفويض الأحداث":
//    مستمع واحد على document بدل مستمع لكل زر، لأن الأزرار
//    تُعاد صناعتها مع كل render().
// ============================================================

// (أ) الكتابة في أي حقل له data-path ← نحفظ القيمة في state مباشرة.
//     لا نستدعي render() هنا حتى لا يفقد الحقل التركيز أثناء الكتابة؛
//     نحدّث المعاينة الجانبية فقط.
document.addEventListener('input', e => {
    const path = e.target.dataset.path;
    if (!path || e.target.type === 'radio') return;
    setPath(path, e.target.value);
    renderSide();
});

// (ب) اختيار الإجابة الصحيحة (radio) ← نخزن رقم الخيار كرقم
document.addEventListener('change', e => {
    if (e.target.type === 'radio' && e.target.dataset.path) {
        setPath(e.target.dataset.path, Number(e.target.value));
    }
});

// (ج) النقر على أي عنصر له data-action
document.addEventListener('click', e => {
    const el = e.target.closest('[data-action]');
    if (el) handleAction(el.dataset.action, el);
});

function openEditor(mode, index = null) {
    // عند التعديل ننسخ العنصر (structuredClone) حتى لا يتغير الأصل قبل الضغط على Save
    const data = index === null
        ? { lesson: newLesson, chapter: newChapter, exam: newExam }[mode]()
        : structuredClone(state.course.items[index]);
    state.editor = { mode, index, data, sub: null, subIndex: null };
    render();
}

function handleAction(action, el) {
    const e = state.editor;
    const i = Number(el.dataset.i);   // رقم العنصر المضغوط (إن وجد)

    switch (action) {
        // ----- الشاشة الرئيسية -----
        case 'skill-size': state.course.size = el.dataset.size; render(); break;
        case 'size':  state.course.size = el.dataset.size; render(); break;
        case 'new-lesson':  openEditor('lesson');  break;
        case 'new-chapter': openEditor('chapter'); break;
        case 'new-exam':    openEditor('exam');    break;
        case 'edit-final': state.editor = {mode:'final',index:null,data:structuredClone(state.course.finalExam),sub:null,subIndex:null}; render(); break;
        case 'edit':        openEditor(state.course.items[i].type, i); break;
        case 'delete':
            if (confirm('Delete this item?')) { state.course.items.splice(i, 1); render(); }
            break;
        case 'publish':     publish(); break;

        // ----- أزرار المحررات المشتركة -----
        case 'cancel':      state.editor = null; render(); break;
        case 'save-editor': {
            const err = validateEditor();
            if (err) return alert(err);
            if (e.mode === 'final') { state.course.finalExam = e.data; state.editor = null; render(); break; }
            if (e.mode === 'lesson') e.data.keyPoints = e.data.keyPoints.map(k => k.trim()).filter(Boolean);
            // عنصر جديد ← push ، عنصر موجود ← استبدال مكانه
            if (e.index === null) state.course.items.push(e.data);
            else state.course.items[e.index] = e.data;
            state.editor = null;
            render();
            break;
        }

        // ----- نقاط الدرس الرئيسية (Key points) -----
        case 'add-kp': {
            getPath(el.dataset.path).keyPoints.push('');
            render();
            // نعيد التركيز لآخر حقل مضاف
            const inputs = $main.querySelectorAll(`[data-path^="${el.dataset.path}.keyPoints."]`);
            inputs[inputs.length - 1].focus();
            break;
        }
        case 'del-kp': getPath(el.dataset.path).keyPoints.splice(i, 1); render(); break;

        // ----- دروس داخل الفصل -----
        case 'new-sub':         e.sub = newLesson(); e.subIndex = null; render(); break;
        case 'edit-chap-lesson': e.sub = structuredClone(e.data.lessons[i]); e.subIndex = i; render(); break;
        case 'del-chap-lesson':  e.data.lessons.splice(i, 1); render(); break;
        case 'cancel-sub':       e.sub = null; e.subIndex = null; render(); break;
        case 'save-sub': {
            if (!e.sub.title.trim()) return alert('Enter a lesson name');
            e.sub.keyPoints = e.sub.keyPoints.map(k => k.trim()).filter(Boolean);
            if (e.subIndex === null) e.data.lessons.push(e.sub);
            else e.data.lessons[e.subIndex] = e.sub;
            e.sub = null; e.subIndex = null;
            render();
            break;
        }

        // ----- الامتحان -----
        case 'q-type': {
            // تبديل نوع سؤال واحد فقط (دون المساس ببقية الأسئلة)
            const q = e.data.questions[i];
            if (q.type === el.dataset.t) break;          // نفس النوع
            const converted = newQuestion(el.dataset.t); // نبدأ من قالب نظيف
            converted.text = q.text;                     // نحافظ على نص السؤال
            e.data.questions[i] = converted;
            render();
            break;
        }
        case 'add-question':
            e.data.questions.push(newQuestion('mcq'));   // افتراضي: MCQ
            render();
            break;
        case 'del-question': e.data.questions.splice(i, 1); render(); break;
    }
}

// التحقق قبل حفظ أي محرر؛ يرجع نص الخطأ أو '' إذا كان كل شيء سليماً
function validateEditor() {
    const { mode, data, sub } = state.editor;
    if (!data.title.trim()) return 'Please enter a title';
    if (mode === 'chapter') {
        if (sub) return 'Save or cancel the lesson you are editing first';
        if (data.lessons.length === 0) return 'Add at least one lesson to the chapter';
    }
    if (mode === 'exam' || mode === 'final') {
        if (data.questions.length === 0) return 'Add at least one question';
        for (const q of data.questions) {
            if (!q.text.trim()) return 'Fill in every question text';
            // للأسئلة من نوع mcq: يجب أن تكون كل الخيارات مملوءة
            if (q.type === 'mcq' && q.options.some(o => !String(o).trim()))
                return 'Fill in all options for multiple-choice questions';
            // للأسئلة من نوع tf: الخيارات ثابتة (True/False) فلا حاجة للتحقق
        }
    }
    return '';
}


async function publish() {
    const c = state.course;

    if (!c.name.trim()) {
        return alert('Enter the skill name');
    }

    if (countLessons() === 0) {
        return alert('Add at least one lesson');
    }

    for (const q of c.finalExam.questions) {
        if (!q.text.trim()) return alert('Complete all final exam question texts');
        if (q.type === 'mcq' && q.options.some(o => !String(o).trim()))
            return alert('Complete all options for multiple-choice questions');
        // أسئلة tf: لا حاجة للتحقق من الخيارات (ثابتة)
    }
    if (c.finalExam.questions.some(q => !q.text.trim() || q.options.some(o => !String(o).trim()))) return alert('Complete all final exam questions and options');
    // قراءة الكلمات المفتاحية من الحقل
    const keywordsInput = document.getElementById('skill-keywords-input');
    if (keywordsInput) {
        c.keywords = keywordsInput.value;
    }
    const res = await fetch('/skills/create', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(c)
    });

    const data = await res.json();

    if (data.ok) {
        location.href = '/home';
    } else {
        alert(data.error || 'Something went wrong');
    }
}

render();
