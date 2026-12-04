document.addEventListener("DOMContentLoaded", function() {
    const chart = document.getElementById('contribution-chart');
    if (!chart) return;

    // قراءة البيانات الحقيقية من الباك اند
    const activityData = JSON.parse(chart.getAttribute('data-activity') || '{}');
    
    // عدد الأسابيع التي نريد عرضها (13 أسبوعاً = 91 يوماً تقريباً)
    const weeksToShow = 13;
    // The server groups activity by UTC day, so build the grid in UTC as well.
    const now = new Date();
    const today = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate()));

    // start on a Sunday so the grid ends with the current week (13 columns)
    const startDate = new Date(today);
    startDate.setUTCDate(today.getUTCDate() - ((weeksToShow - 1) * 7) - today.getUTCDay());

    for (let w = 0; w < weeksToShow; w++) {
        const week = document.createElement('div');
        week.className = 'gh-week';
        
        for (let d = 0; d < 7; d++) {
            const day = document.createElement('div');
            day.className = 'gh-day';
            
            // حساب تاريخ هذا المربع
            const currentDate = new Date(startDate);
            currentDate.setUTCDate(startDate.getUTCDate() + (w * 7) + d);
            
            // تحويل التاريخ إلى صيغة YYYY-MM-DD
            const dateString = currentDate.toISOString().split('T')[0];
            
            // إذا كان التاريخ في المستقبل، اجعله شفافاً
            if (currentDate > today) {
                day.style.opacity = '0.3';
                day.classList.add('level-0');
            } else {
                // جلب عدد الدروس المكتملة في هذا اليوم
                const count = activityData[dateString] || 0;
                
                // تحديد المستوى (Color Intensity) بناءً على العدد
                if (count === 0) day.classList.add('level-0');
                else if (count === 1) day.classList.add('level-1');
                else if (count === 2) day.classList.add('level-2');
                else if (count === 3) day.classList.add('level-3');
                else day.classList.add('level-4');
                
                // إضافة تلميح (Tooltip) يظهر عند وضع الماوس
                day.title = count === 0 ? `No activity on ${dateString}` : `${count} lesson(s) on ${dateString}`;
            }
            
            week.appendChild(day);
        }
        chart.appendChild(week);
    }
});
