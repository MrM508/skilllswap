document.querySelectorAll('.like-btn').forEach(btn => {
    btn.addEventListener('click', function() {
        const postId = this.getAttribute('data-id');
        fetch(`/community/post/${postId}/like`, { method: 'POST' })
            .then(res => res.json())
            .then(data => {
                if(data.ok) {
                    this.classList.toggle('liked', data.liked);
                    // تحديث عداد اللايكات
                    const stats = this.closest('.feed-card').querySelector('.post-stats span:first-child');
                    if(stats) stats.innerText = `👍 ${data.likes_count} Likes`;
                }
            });
    });
});
