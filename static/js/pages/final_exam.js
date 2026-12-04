document.getElementById('start-final-btn').addEventListener('click', function() {
                document.getElementById('final-intro').style.display = 'none';
                document.getElementById('final-form').style.display = 'block';
                window.scrollTo({ top: document.getElementById('final-form').offsetTop - 50, behavior: 'smooth' });
            });

const form=document.getElementById('final-form');if(form)form.addEventListener('submit',async e=>{e.preventDefault();const answers={};form.querySelectorAll('input[type=radio]:checked').forEach(x=>{answers[x.name.slice(1)]=x.value});const btn=form.querySelector('button');btn.disabled=true;try{const r=await fetch(form.dataset.submitUrl,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({token:document.getElementById('exam-token').value,answers})});const d=await r.json();if(!r.ok||!d.ok)throw new Error(d.error||'Could not submit');document.getElementById('result').textContent=`Your score: ${d.score}%. ${d.passed?'You passed!':'You did not pass. You can try again within your daily limit.'}`;if(d.passed)setTimeout(()=>location.href=d.certificate_url,1200);}catch(err){document.getElementById('result').textContent=err.message;btn.disabled=false;}});
