const typeSel = document.querySelector('select[name="report_type"]');
            const row = document.getElementById('target-row');
            const field = row.querySelector('input');
            function syncTarget() {
                const show = typeSel.value === 'account';
                row.style.display = show ? 'block' : 'none';
                field.required = show;
            }
            typeSel.addEventListener('change', syncTarget);
            syncTarget();
