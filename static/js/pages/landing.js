document.querySelectorAll(".faq-question").forEach(button => {

        button.addEventListener("click", () => {

            const currentItem = button.closest(".faq-item");
            const isOpen = currentItem.classList.contains("active");

            // إغلاق جميع الأسئلة الأخرى
            document.querySelectorAll(".faq-item").forEach(item => {

                item.classList.remove("active");

                const question = item.querySelector(".faq-question");

                question.setAttribute("aria-expanded", "false");

            });

            // فتح السؤال المحدد إذا كان مغلقاً
            if (!isOpen) {

                currentItem.classList.add("active");

                button.setAttribute("aria-expanded", "true");

            }

        });

    });


/* Count-up numbers when they scroll into view */
(function () {
    const nodes = document.querySelectorAll("[data-count]");
    if (!nodes.length) return;
    const reduce = matchMedia("(prefers-reduced-motion: reduce)").matches;
    const run = el => {
        const target = Number(el.dataset.count), suffix = el.dataset.suffix || "";
        if (reduce || target === 0) { el.textContent = target + suffix; return; }
        const start = performance.now(), dur = 1200;
        const tick = now => {
            const p = Math.min((now - start) / dur, 1);
            el.textContent = Math.round(target * (1 - Math.pow(1 - p, 3))) + suffix;
            if (p < 1) requestAnimationFrame(tick);
        };
        requestAnimationFrame(tick);
    };
    if (!("IntersectionObserver" in window)) return;
    const io = new IntersectionObserver(es => es.forEach(e => { if (e.isIntersecting) { run(e.target); io.unobserve(e.target); } }), { threshold: .6 });
    nodes.forEach(n => io.observe(n));
})();
