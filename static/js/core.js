/* Site-wide helpers: CSRF for fetch(), HTML escaping, declarative data-* behaviours,
   scroll-reveal animations. Loaded on every page (CSP: script-src 'self'). */
(function () {
    "use strict";

    // ---- CSRF: attach the token to every same-origin non-GET fetch()
    const meta = document.querySelector('meta[name="csrf-token"]');
    const token = meta ? meta.content : "";
    const nativeFetch = window.fetch;
    window.fetch = function (input, init) {
        init = init || {};
        const method = (init.method || (input && input.method) || "GET").toUpperCase();
        const url = typeof input === "string" ? input : (input && input.url) || "";
        const sameOrigin = url.startsWith("/") || url.startsWith(location.origin);
        if (token && method !== "GET" && method !== "HEAD" && sameOrigin) {
            const headers = new Headers(init.headers || (typeof input !== "string" ? input.headers : undefined) || {});
            headers.set("X-CSRFToken", token);
            init.headers = headers;
        }
        return nativeFetch.call(this, input, init);
    };

    // ---- safe text -> HTML
    const ESC = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
    window.escapeHtml = v => String(v == null ? "" : v).replace(/[&<>"']/g, c => ESC[c]);

    // ---- declarative behaviours
    document.addEventListener("submit", e => {
        const msg = e.target.dataset && e.target.dataset.confirm;
        if (msg && !window.confirm(msg)) e.preventDefault();
    });
    document.addEventListener("click", e => {
        const t = e.target.closest("[data-print],[data-dismiss],[data-focus]");
        if (!t) return;
        if (t.hasAttribute("data-print")) window.print();
        else if (t.hasAttribute("data-dismiss")) dismiss(t.parentElement);
        else { const el = document.getElementById(t.dataset.focus); if (el) el.focus(); }
    });

    function dismiss(el) {
        if (!el) return;
        el.classList.add("is-leaving");
        setTimeout(() => el.remove(), 250);
    }


    // ---- mobile navigation toggle
    function setupNav() {
        const btn = document.querySelector(".nav-toggle");
        const nav = document.getElementById("site-nav");
        if (!btn || !nav) return;
        const set = open => {
            nav.classList.toggle("is-open", open);
            btn.setAttribute("aria-expanded", String(open));
        };
        btn.addEventListener("click", () => set(!nav.classList.contains("is-open")));
        document.addEventListener("keydown", e => { if (e.key === "Escape") { set(false); btn.focus(); } });
        nav.addEventListener("click", e => { if (e.target.closest("a")) set(false); });
    }

    function ready() {
        setupNav();
        // flash toasts: auto-dismiss
        document.querySelectorAll(".flash-toast").forEach(t => setTimeout(() => dismiss(t), 6000));

        // scroll reveal
        const items = document.querySelectorAll("[data-reveal], .recommended-card, .quick-card, .history-card, .feed-card, .dash-card, .learning-item, .manage-skill-card");
        if (!("IntersectionObserver" in window) || matchMedia("(prefers-reduced-motion: reduce)").matches) return;
        const io = new IntersectionObserver(entries => entries.forEach(en => {
            if (en.isIntersecting) { en.target.classList.add("in-view"); io.unobserve(en.target); }
        }), { rootMargin: "0px 0px -40px 0px", threshold: 0.05 });
        items.forEach((el, i) => {
            el.classList.add("reveal");
            el.style.setProperty("--reveal-delay", Math.min(i % 6, 5) * 50 + "ms");
            io.observe(el);
        });
    }
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", ready); else ready();
})();
