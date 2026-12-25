const menu=document.querySelector('.menu'),nav=document.querySelector('.nav-links');menu?.addEventListener('click',()=>{const open=menu.getAttribute('aria-expanded')!=='true';menu.setAttribute('aria-expanded',String(open));menu.setAttribute('aria-label',open?'Close menu':'Open menu');nav.classList.toggle('open',open)});const form=document.getElementById('contact-form'),status=document.getElementById('form-status');if(form){const preset=new URLSearchParams(location.search).get('inquiry');if(preset&&[...form.inquiryType.options].some(o=>o.value===preset))form.inquiryType.value=preset;form.addEventListener('submit',async e=>{e.preventDefault();if(!form.reportValidity())return;const button=form.querySelector('button[type=submit]');button.disabled=true;button.textContent='Saving…';status.className='form-status';status.textContent='';try{const values=Object.fromEntries(new FormData(form));const response=await fetch('/api/contact',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(values)});const result=await response.json();if(!response.ok)throw new Error(result.error||'Your inquiry could not be saved. Please try again.');status.classList.add('success');status.textContent='Thank you. Your inquiry has been saved for review. Reference: '+result.id;form.reset()}catch(error){status.classList.add('error');status.textContent=error.message||'Unable to save your inquiry. Please try again.'}finally{button.disabled=false;button.textContent='Submit'}})}
const teamSize=document.getElementById('team-size');
if(teamSize){
 let billing='monthly';
 const summary=document.getElementById('team-summary'),teamError=document.getElementById('team-error'),demo=document.getElementById('pricing-demo'),enterpriseURL=demo.dataset.enterpriseUrl||demo.href;
 function updatePricing(){
  const raw=teamSize.value.trim(),size=Number(raw),valid=raw!==''&&teamSize.validity.valid&&Number.isInteger(size)&&size>=1&&size<=100000;
  const invalid=raw!==''&&!valid;
  teamSize.setAttribute('aria-invalid',String(invalid));teamError.hidden=!invalid;
  document.getElementById('price-period').textContent=billing==='annual'?'Your annual price':'Your monthly price';
  summary.textContent=valid?`Request ${billing} pricing for ${size.toLocaleString()} team ${size===1?'member':'members'}.`:invalid?'Check your team size to continue.':'Enter your team size to get started.';
  const params=new URLSearchParams();
  if(valid){params.set('team',String(size));params.set('billing',billing)}
  demo.href=enterpriseURL+(params.size?'?'+params.toString():'');
 }
 teamSize.addEventListener('input',updatePricing);
 document.querySelectorAll('[data-billing]').forEach(button=>button.addEventListener('click',()=>{billing=button.dataset.billing;document.querySelectorAll('[data-billing]').forEach(other=>{const selected=other===button;other.classList.toggle('selected',selected);other.setAttribute('aria-pressed',String(selected))});updatePricing()}));
 updatePricing();
}
if(form){const params=new URLSearchParams(location.search),size=Number(params.get('team')),billing=params.get('billing');if(Number.isInteger(size)&&size>0&&size<=100000&&['monthly','annual'].includes(billing))form.message.value=`I’d like a demo and ${billing} pricing for a team of ${size.toLocaleString()}.\n\nProject details: `;}
document.querySelectorAll('[data-carousel]').forEach(carousel=>{
 const track=carousel.querySelector('[data-carousel-track]'),prev=carousel.querySelector('[data-carousel-prev]'),next=carousel.querySelector('[data-carousel-next]'),count=carousel.querySelector('.carousel-count');
 if(!track||!prev||!next)return;
 const cards=[...track.children];
 const update=()=>{const step=cards[0]?.getBoundingClientRect().width+(parseFloat(getComputedStyle(track).columnGap)||0)||1;const index=Math.min(cards.length,Math.max(1,Math.round(track.scrollLeft/step)+1));if(count)count.innerHTML=String(index).padStart(2,'0')+' <i>/ '+String(cards.length).padStart(2,'0')+'</i>';prev.disabled=track.scrollLeft<4;next.disabled=track.scrollLeft+track.clientWidth>=track.scrollWidth-4};
 prev.addEventListener('click',()=>track.scrollBy({left:-track.clientWidth*.82,behavior:'smooth'}));
 next.addEventListener('click',()=>track.scrollBy({left:track.clientWidth*.82,behavior:'smooth'}));
 track.addEventListener('scroll',update,{passive:true});
 window.addEventListener('resize',update,{passive:true});
 update();
});

// Keep the glass navigation compact and legible as visitors move through the page.
const siteHeader=document.querySelector('.nav');
if(siteHeader){
 const updateHeader=()=>siteHeader.classList.toggle('is-scrolled',window.scrollY>24);
 window.addEventListener('scroll',updateHeader,{passive:true});
 updateHeader();
}

// Reveal page sections and content cards softly as they enter the viewport.
const revealTargets=document.querySelectorAll('.page-intro,.compact-section > article,.section,.workflow,.statement,.viewer-demo-copy,.viewer-demo,.platform-viewer-showcase,.software-story,.feature-showcase,.feature-card,.page-end,.cta,.client-card,.price-card,.package-card,.capability,.audience,.two-column > article,.capture-shot,.software-preview,.capture-split:not(.capture-light) .section-intro,.capture-split:not(.capture-light) .capture-copy');
const reducePageMotion=window.matchMedia('(prefers-reduced-motion: reduce)').matches;
if(revealTargets.length&&!reducePageMotion&&'IntersectionObserver'in window){
 const revealObserver=new IntersectionObserver(entries=>entries.forEach(entry=>{if(entry.isIntersecting){entry.target.classList.add('is-visible');revealObserver.unobserve(entry.target)}}),{threshold:.08,rootMargin:'0px 0px -5% 0px'});
 revealTargets.forEach((element,index)=>{element.classList.add('motion-reveal');if(element.matches('.viewer-demo-section .viewer-demo'))void getComputedStyle(element).opacity;element.style.setProperty('--reveal-delay',`${Math.min(index%5*60,240)}ms`);revealObserver.observe(element)});
}

// Animated visitor walkthrough: enter the code, move into the viewer, select a route, show its media.
const viewerDemo=document.querySelector('[data-viewer-demo]');
if(viewerDemo){
 // Sign-in, then the visitor clicks through the real live demo: a small circle pops up on
 // the spot to click next (the flight route, View linked flight, then the video).
 const frame=viewerDemo.querySelector('[data-demo-frame]'),access=viewerDemo.querySelector('[data-demo-access]'),enterButton=viewerDemo.querySelector('[data-demo-enter]'),viewer=viewerDemo.querySelector('[data-demo-viewer]'),letters=[...viewerDemo.querySelectorAll('[data-demo-letter]')],status=viewerDemo.querySelector('[data-demo-status]'),replayButton=viewerDemo.querySelector('[data-demo-replay]'),code='DEMO';
 const images=[...viewerDemo.querySelectorAll('[data-step-img]')],video=viewerDemo.querySelector('[data-step-video]'),hotspot=viewerDemo.querySelector('[data-step-hotspot]'),hint=viewerDemo.querySelector('[data-step-hint]');
 // Click areas as percentages of the window (left, top, width, height), the circle's spot inside it, and the hint.
 const steps=[
  {area:[47.7,30.3,12.9,3.2],dot:[97,50],label:'Click the flight route',aria:'Click the North elevation sweep flight route'},
  {area:[42.2,26.9,11,2.9],dot:[99,50],label:'View the linked flight',aria:'Click View linked flight'},
  {area:[32.15,27.15,35.69,33.68],dot:[50,50],label:'Play the flight video',aria:'Play the flight video'}];
 const reducedMotion=window.matchMedia('(prefers-reduced-motion: reduce)').matches;
 let timers=[],step=0;const later=(fn,ms)=>timers.push(setTimeout(fn,ms));const clear=()=>{timers.forEach(clearTimeout);timers=[]};
 const say=text=>{if(status)status.textContent=text};
 const showStep=n=>{step=n;images.forEach((img,i)=>img.hidden=i!==Math.min(n,2));const s=steps[n];
  if(!s){hotspot.hidden=true;return}
  const [l,t,w,h]=s.area;Object.assign(hotspot.style,{left:l+'%',top:t+'%',width:w+'%',height:h+'%'});hotspot.style.setProperty('--dot-x',s.dot[0]+'%');hotspot.style.setProperty('--dot-y',s.dot[1]+'%');
  hotspot.setAttribute('aria-label',s.aria);hint.textContent=s.label;hotspot.hidden=false;hotspot.classList.remove('is-popping');void hotspot.offsetWidth;hotspot.classList.add('is-popping');say(s.label)};
 const reset=()=>{clear();frame.classList.remove('demo-map-active','demo-clicking');access.hidden=false;viewer.hidden=true;if(video){video.pause();video.hidden=true;try{video.currentTime=0}catch(e){}}hotspot.hidden=true;if(replayButton)replayButton.hidden=true;letters.forEach(letter=>letter.textContent='');say('Waiting for project code…')};
 const showViewer=()=>{clear();viewer.hidden=false;frame.classList.add('demo-map-active');later(()=>access.hidden=true,650);showStep(0)};
 hotspot?.addEventListener('click',()=>{
  if(step<2){showStep(step+1);return}
  hotspot.hidden=true;video.hidden=false;const play=video.play();if(play&&play.catch)play.catch(()=>{});say('Playing the flight video');
 });
 video?.addEventListener('click',()=>{if(video.paused)video.play();else video.pause()});
 video?.addEventListener('ended',()=>{if(replayButton)replayButton.hidden=false;later(runDemo,reducedMotion?0:1800)});
 const runDemo=()=>{reset();say('Entering the example access code…');letters.forEach((letter,index)=>later(()=>{letter.textContent=code[index];if(index===code.length-1)say('Code entered · click Open project to continue')},reducedMotion?0:650+index*250))};
 enterButton?.addEventListener('click',showViewer);
 replayButton?.addEventListener('click',runDemo);
 if('IntersectionObserver'in window){const observer=new IntersectionObserver(entries=>{if(entries.some(entry=>entry.isIntersecting)){runDemo();observer.disconnect()}},{threshold:.35});observer.observe(viewerDemo)}else runDemo();
}
// Platform site-view demo: animate a cursor to a capture date and open its video card.
const platformDemo=document.querySelector('[data-platform-demo]');
if(platformDemo){
 const canvas=platformDemo.querySelector('.platform-map-canvas'),dateButton=platformDemo.querySelector('[data-platform-date]'),modal=platformDemo.querySelector('[data-platform-modal]'),closeButton=platformDemo.querySelector('[data-platform-close]'),environmentButton=platformDemo.querySelector('[data-platform-environment]'),environmentLayer=platformDemo.querySelector('[data-platform-environment-layer]'),reducedMotion=window.matchMedia('(prefers-reduced-motion: reduce)').matches;
 environmentButton?.addEventListener('click',()=>{const open=environmentButton.getAttribute('aria-pressed')!=='true';environmentButton.setAttribute('aria-pressed',String(open));environmentLayer.hidden=!open;canvas.classList.toggle('environment-active',open)});
 let timer,observer;
 const openVideo=()=>{canvas.classList.remove('demo-running');canvas.classList.add('demo-modal-open');modal.hidden=false;dateButton.setAttribute('aria-expanded','true');if(!reducedMotion)timer=setTimeout(()=>{closeVideo();runDateDemo()},3800)};
 const closeVideo=()=>{clearTimeout(timer);canvas.classList.remove('demo-modal-open');modal.hidden=true;dateButton.setAttribute('aria-expanded','false')};
 const runDateDemo=()=>{if(reducedMotion)return;closeVideo();canvas.classList.remove('demo-running');void canvas.offsetWidth;canvas.classList.add('demo-running');timer=setTimeout(()=>dateButton.click(),1770)};
 dateButton.addEventListener('click',openVideo);closeButton.addEventListener('click',()=>{closeVideo();if(!reducedMotion)timer=setTimeout(runDateDemo,1200)});
 if(!reducedMotion){if('IntersectionObserver'in window){observer=new IntersectionObserver(entries=>{if(entries.some(entry=>entry.isIntersecting)){runDateDemo();observer.disconnect()}},{threshold:.35});observer.observe(platformDemo)}else runDateDemo()}
}

/* Cookie consent banner — shown once per visitor, remembered in localStorage.
   Choice is exposed on <html data-cookie-consent="all|essential"> and window.cookieConsent
   so any future analytics can gate on it. */
(function(){
  var KEY='civ-cookie-consent';
  var saved=null; try{saved=localStorage.getItem(KEY)}catch(e){}
  if(saved){document.documentElement.setAttribute('data-cookie-consent',saved);window.cookieConsent=saved;return;}
  function build(){
    if(document.querySelector('.cookie-bar'))return;
    var bar=document.createElement('div');
    bar.className='cookie-bar';
    bar.setAttribute('role','dialog');
    bar.setAttribute('aria-label','Cookie consent');
    bar.setAttribute('aria-live','polite');
    bar.innerHTML='<div class="cookie-bar-inner"><p class="cookie-bar-text"><b>We use cookies.</b> Some keep this site working; others help us see how it’s used. Accept all, or keep only the essential ones.</p><div class="cookie-bar-actions"><button type="button" class="cookie-btn cookie-btn-ghost" data-cookie="essential">Essential only</button><button type="button" class="cookie-btn cookie-btn-primary" data-cookie="all">Accept all cookies</button></div></div>';
    document.body.appendChild(bar);
    requestAnimationFrame(function(){bar.classList.add('is-in')});
    function choose(v){
      try{localStorage.setItem(KEY,v)}catch(e){}
      document.documentElement.setAttribute('data-cookie-consent',v);
      window.cookieConsent=v;
      bar.classList.remove('is-in');
      setTimeout(function(){if(bar.parentNode)bar.parentNode.removeChild(bar)},320);
    }
    var btns=bar.querySelectorAll('[data-cookie]');
    for(var i=0;i<btns.length;i++){(function(b){b.addEventListener('click',function(){choose(b.getAttribute('data-cookie'))})})(btns[i]);}
  }
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',build);else build();
})();

// Sound on/off for the walkthrough video (Home and Solutions).
document.querySelectorAll('.home-action-sound').forEach(b=>{const v=document.getElementById('home-action-vid')||document.getElementById('sol-action-vid');if(!v)return;b.addEventListener('click',()=>{v.muted=!v.muted;const on=!v.muted;b.setAttribute('aria-pressed',String(on));b.setAttribute('aria-label',on?'Turn sound off':'Turn sound on');const tx=b.querySelector('.home-action-sound-tx');if(tx)tx.textContent=on?'Sound on':'Sound off';if(on){const pr=v.play();if(pr&&pr.catch)pr.catch(()=>{});}});});
// Typed headline: letters appear one by one; the full text keeps its space from the start
// (no layout shift), screen readers get the whole sentence, and reduced-motion users see it at once.
(()=>{const h=document.querySelector('[data-typewriter]');if(!h||matchMedia('(prefers-reduced-motion: reduce)').matches)return;
const original=h.innerHTML,sr=document.createElement('span'),live=document.createElement('span'),caret=document.createElement('span');
sr.className='tw-sr';const plain=h.cloneNode(true);plain.querySelectorAll('br').forEach(b=>b.replaceWith(' '));sr.textContent=plain.textContent;live.setAttribute('aria-hidden','true');caret.className='tw-caret';caret.setAttribute('aria-hidden','true');
const chars=[];const build=(from,into)=>from.childNodes.forEach(n=>{if(n.nodeName==='BR'){into.append(document.createElement('br'));chars.push(null);return}
if(n.nodeType===1){const copy=n.cloneNode(false);into.append(copy);build(n,copy);return}
for(const c of n.textContent){const s=document.createElement('span');s.className='tw-ch';s.textContent=c;into.append(s);chars.push(s)}});build(h,live);
h.replaceChildren(sr,live);h.classList.add('tw-on');live.prepend(caret);
let i=0;const step=()=>{if(i>=chars.length){caret.classList.add('tw-done');setTimeout(()=>{h.classList.remove('tw-on');h.innerHTML=original},1800);return}
const c=chars[i++];if(c){c.classList.add('tw-shown');c.after(caret)}setTimeout(step,c?(c.textContent===' '?70:42+Math.random()*38):260)};
setTimeout(step,350)})();
// Header adapts to what's behind it: dark glass over the black sections, light glass elsewhere.
(()=>{const nav=document.querySelector('.nav');if(!nav)return;const dark='.capture-split,.capture-security,.footer,.home-hero,.home-action';let queued=false;
const check=()=>{queued=false;const y=nav.getBoundingClientRect().bottom+2;const hit=document.elementsFromPoint(innerWidth/2,y).find(e=>!nav.contains(e));nav.classList.toggle('on-dark',!!hit?.closest(dark))};
const queue=()=>{if(!queued){queued=true;requestAnimationFrame(check)}};addEventListener('scroll',queue,{passive:true});addEventListener('resize',queue);check()})();
// Header hides while scrolling down and slides back on any scroll up; always shown near the top,
// while the phone menu is open, or when it holds keyboard focus.
(()=>{const nav=document.querySelector('.nav');if(!nav)return;let last=scrollY,down=0,up=0,queued=false;
// Distances add up per direction, so small scroll nudges (images loading, layout settling) are ignored.
const update=()=>{queued=false;const y=Math.max(0,scrollY),d=y-last;last=y;
if(d>0){down+=d;up=0}else if(d<0){up-=d;down=0}
const open=nav.querySelector('.nav-links.open')||nav.contains(document.activeElement);
if(y<nav.offsetHeight*1.5||open||up>30)nav.classList.remove('nav-hidden');else if(down>12)nav.classList.add('nav-hidden')};
addEventListener('scroll',()=>{if(!queued){queued=true;requestAnimationFrame(update)}},{passive:true});
nav.addEventListener('focusin',()=>nav.classList.remove('nav-hidden'))})();
// Home: pin the top section (once its bottom reaches the screen bottom) and let the page slide over it.
(()=>{const hero=document.querySelector('.home-hero'),rest=document.querySelector('.home-rest');if(!hero||!rest)return;
const size=()=>{const start=document.querySelector('.nav')?.offsetHeight||0;hero.style.setProperty('--hero-stick',Math.min(start,innerHeight-hero.offsetHeight)+'px')};
size();addEventListener('resize',size);if(window.ResizeObserver)new ResizeObserver(size).observe(hero);
// Once the page has slid fully over the pinned hero, hide it, so a slow repaint can never let it show through.
let pending=false;const cover=()=>{pending=false;hero.classList.toggle('is-covered',rest.getBoundingClientRect().top<=0)};
addEventListener('scroll',()=>{if(!pending){pending=true;requestAnimationFrame(cover)}},{passive:true});addEventListener('resize',cover);cover()})();

// Field-service animations: pause off-screen; show a finished still frame for reduced motion.
(()=>{const svgs=[...document.querySelectorAll('svg.bp-anim')];if(!svgs.length)return;
const still=window.matchMedia('(prefers-reduced-motion: reduce)').matches;
svgs.forEach(s=>{if(still&&s.setCurrentTime){s.setCurrentTime(Number(s.dataset.still)||0);s.pauseAnimations()}});
if(still||!('IntersectionObserver'in window))return;
// Run only while on screen, and hold still while the page is scrolling so scrolling stays smooth.
const visible=new Set();let scrolling=false,idle;
const io=new IntersectionObserver(es=>es.forEach(e=>{if(e.isIntersecting){visible.add(e.target);if(!scrolling)e.target.unpauseAnimations()}else{visible.delete(e.target);e.target.pauseAnimations()}}),{rootMargin:'80px'});
svgs.forEach(s=>{s.pauseAnimations();io.observe(s)});
addEventListener('scroll',()=>{if(!scrolling){scrolling=true;visible.forEach(s=>s.pauseAnimations())}clearTimeout(idle);idle=setTimeout(()=>{scrolling=false;visible.forEach(s=>s.unpauseAnimations())},180)},{passive:true});})();

// Home: field services carousel (swipe, arrows, dots). Controls show only when cards overflow.
document.querySelectorAll('[data-carousel]').forEach(root=>{const track=root.querySelector('[data-carousel-track]'),controls=root.querySelector('[data-carousel-controls]');if(!track||!controls)return;
const slides=[...track.children],dots=[...root.querySelectorAll('[data-carousel-dot]')],prev=root.querySelector('[data-carousel-prev]'),next=root.querySelector('[data-carousel-next]');
const step=()=>slides.length>1?slides[1].offsetLeft-slides[0].offsetLeft:track.clientWidth;
const update=()=>{const over=track.scrollWidth-track.clientWidth>4;controls.hidden=!over;if(!over)return;
const max=track.scrollWidth-track.clientWidth,i=track.scrollLeft>=max-4?slides.length-1:Math.round(track.scrollLeft/step());
dots.forEach((d,k)=>d.setAttribute('aria-current',String(k===i)));prev.disabled=track.scrollLeft<=4;next.disabled=track.scrollLeft>=max-4;};
prev.addEventListener('click',()=>track.scrollBy({left:-step()}));next.addEventListener('click',()=>track.scrollBy({left:step()}));
dots.forEach((d,k)=>d.addEventListener('click',()=>track.scrollTo({left:slides[k].offsetLeft-slides[0].offsetLeft})));
let raf;track.addEventListener('scroll',()=>{cancelAnimationFrame(raf);raf=requestAnimationFrame(update)},{passive:true});window.addEventListener('resize',update);update();});

// Home: documentation savings estimate (all figures come from the visitor's own inputs).
document.querySelectorAll('[data-calc]').forEach(form=>{const $=s=>form.querySelector(s),val=id=>Number($('#'+id).value);
const money=n=>'$'+Math.round(n).toLocaleString('en-US'),num=n=>Math.round(n).toLocaleString('en-US');
const label=(el)=>{const v=Number(el.value),u=el.dataset.unit;return u==='$'?'$'+v+'/h':u==='%'?v+'%':(v%1?v.toFixed(1):v)+' '+(v===1?u.replace(/s$/,''):u)};
const update=()=>{form.querySelectorAll('input[type=range]').forEach(el=>{el.style.setProperty('--fill',((el.value-el.min)/(el.max-el.min)*100)+'%');const o=form.querySelector(`[data-out="${el.id}"]`);if(o)o.textContent=label(el)});
const months=val('calc-months'),perMonth=val('calc-visits')*val('calc-people')*val('calc-hours')+val('calc-search'),pct=val('calc-pct')/100,rate=val('calc-rate');
const nowH=perMonth*months,savedH=nowH*pct,civH=nowH-savedH;
const set=(k,t)=>{const e=form.querySelector(`[data-res="${k}"]`);if(e)e.textContent=t};
set('total',money(savedH*rate));set('monthly',money(perMonth*pct*rate));set('hours',num(savedH));set('days',num(savedH/8));set('now',num(nowH)+' h');set('civ',num(civH)+' h');
form.querySelector('[data-bar="now"]').style.width='100%';form.querySelector('[data-bar="civ"]').style.width=(nowH?civH/nowH*100:0)+'%'};
form.addEventListener('input',update);update();});
document.querySelectorAll('[data-svc-tabs]').forEach(root=>{const tabs=[...root.querySelectorAll('[role="tab"]')];
const show=(t,focus)=>{tabs.forEach(x=>{const on=x===t;x.setAttribute('aria-selected',on);x.tabIndex=on?0:-1;document.getElementById(x.getAttribute('aria-controls')).hidden=!on});if(focus)t.focus();t.scrollIntoView({block:'nearest',inline:'nearest'})};
tabs.forEach((t,i)=>{t.addEventListener('click',()=>{show(t);history.replaceState(null,'','#'+t.getAttribute('aria-controls'))});t.addEventListener('keydown',e=>{let j=null;if(e.key==='ArrowRight')j=(i+1)%tabs.length;else if(e.key==='ArrowLeft')j=(i-1+tabs.length)%tabs.length;else if(e.key==='Home')j=0;else if(e.key==='End')j=tabs.length-1;if(j!==null){e.preventDefault();show(tabs[j],true)}})});
const fromHash=()=>{const t=tabs.find(x=>'#'+x.getAttribute('aria-controls')===location.hash);if(t){show(t);root.scrollIntoView({block:'start'})}};fromHash();addEventListener('hashchange',fromHash);});;document.querySelectorAll('.nav-drop').forEach(d=>{const b=d.querySelector('.nav-drop-toggle');const set=o=>{d.classList.toggle('open',o);b.setAttribute('aria-expanded',String(o))};b.addEventListener('click',e=>{e.stopPropagation();set(!d.classList.contains('open'))});d.addEventListener('pointerleave',e=>{if(e.pointerType==='mouse')set(false)});d.addEventListener('keydown',e=>{if(e.key==='Escape'){set(false);b.focus()}});document.addEventListener('click',e=>{if(!d.contains(e.target))set(false)})});;document.querySelectorAll('[data-year]').forEach(e=>{e.textContent=String(new Date().getFullYear())});(()=>{const f=document.getElementById('contact-form');if(!f)return;const ind=new URLSearchParams(location.search).get('industry');if(ind&&f.message&&!f.message.value){f.message.value='Industry: '+ind.slice(0,80)+'\n\n'}})();
