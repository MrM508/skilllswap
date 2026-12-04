document.addEventListener("DOMContentLoaded", function() {
    // 1. التعامل مع تغيير الفلاتر
    const sizeFilter = document.getElementById('size-filter');
    const lessonsFilter = document.getElementById('lessons-filter');
    const hiddenSize = document.getElementById('hidden-size');
    const hiddenLessons = document.getElementById('hidden-lessons');
    const searchForm = document.getElementById('search-form');

    function applyFilters() {
        hiddenSize.value = sizeFilter.value;
        hiddenLessons.value = lessonsFilter.value;
        searchForm.submit(); // إعادة تحميل الصفحة مع الفلاتر الجديدة
    }

    sizeFilter.addEventListener('change', applyFilters);
    lessonsFilter.addEventListener('change', applyFilters);

    // 2. التعامل مع التحميل التدريجي (Infinite Scroll)
    let currentPage = Number(grid.dataset.page) || 1;
    let hasMore = grid.dataset.hasMore === "true";
    let isLoading = false;
    const trigger = document.getElementById('loading-trigger');

    const observer = new IntersectionObserver((entries) => {
        if (entries[0].isIntersecting && hasMore && !isLoading) {
            loadMore();
        }
    }, { rootMargin: "100px" });

    if (hasMore) observer.observe(trigger);

    async function loadMore() {
        isLoading = true;
        trigger.textContent = "Loading...";
        currentPage++;

        const params = new URLSearchParams(window.location.search);
        params.set('page', currentPage);

        try {
            const response = await fetch(`/search?${params.toString()}`, {
                headers: { 'X-Requested-With': 'XMLHttpRequest' }
            });
            const data = await response.json();

            data.skills.forEach(skill => {
                // إنشاء كارت جديد (HTML)
                const card = document.createElement('a');
                card.href = `/skills/${Number(skill.id)}`;
                card.className = 'recommended-card';
                const size = String(skill.skill_size || '');
                const tags = String(skill.keywords || '').split(',')
                    .map(k => k.trim()).filter(Boolean)
                    .map(k => `<span class="keyword-tag">${escapeHtml(k)}</span>`).join('');
                card.innerHTML = `
                    <div class="skill-card-top">
                        <span class="skill-level">${escapeHtml(size.charAt(0).toUpperCase() + size.slice(1))}</span>
                        <span class="skill-card-arrow">↗</span>
                    </div>
                    <div class="skill-card-icon">✦</div>
                    <h3>${escapeHtml(skill.skill_name)}</h3>
                    <p class="skill-description">${escapeHtml(skill.description || 'Discover this skill and explore its learning path.')}</p>
                    ${tags ? `<div class="skill-keywords">${tags}</div>` : ''}
                    <div class="skill-card-footer">
                        <div class="skill-owner">
                            <span class="owner-avatar">${escapeHtml((skill.full_name || '?').charAt(0).toUpperCase())}</span>
                            <span>
                                <small>TEACHER</small>
                                <strong>${escapeHtml(skill.full_name)}</strong>
                            </span>
                        </div>
                        <span class="view-skill">${Number(skill.lessons_count) || 0} Lessons →</span>
                    </div>
                `;
                grid.appendChild(card);
            });

            // تحديث العداد

            hasMore = data.has_more;
            if (!hasMore) {
                trigger.textContent = "No more results to show.";
                observer.unobserve(trigger);
            } else {
                trigger.textContent = "";
            }
        } catch (error) {
            console.error("Error loading more:", error);
            trigger.textContent = "Failed to load more.";
        } finally {
            isLoading = false;
        }
    }
});
