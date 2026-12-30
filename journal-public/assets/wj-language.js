(function(){
 const shelf=document.getElementById('books');
 if(shelf && location.hash==='#books'){
   let active=true;
   const stop=()=>{active=false};
   for(const event of ['wheel','touchstart','keydown','pointerdown'])window.addEventListener(event,stop,{once:true,passive:true});
   const align=()=>{if(active&&location.hash==='#books')shelf.scrollIntoView({block:'start',behavior:'instant'})};
   requestAnimationFrame(align);
   window.addEventListener('load',()=>requestAnimationFrame(align),{once:true});
   setTimeout(align,700);
   setTimeout(align,1900);
 }
 const lang=document.documentElement.lang;
 function sync(){
  document.querySelectorAll('.wj-langs a').forEach(a=>{
    const u=new URL(a.href);
    u.hash=location.hash;
    a.href=u.href;
  });
 }
 sync();window.addEventListener('hashchange',sync);
 document.addEventListener('click',e=>{if(e.target.closest('.wj-langs a'))sync()},true);
 if(lang==='ru')return;
 const de=lang==='de';
 const panel=document.querySelector('#reader-connection');
 if(panel){
  panel.setAttribute('aria-label',de?'Kontakt':'Contact');
  const label=panel.querySelector('small, .reader-eyebrow,span');
  if(label)label.textContent=de?'KONTAKT':'CONTACT';
  panel.querySelector('h2').textContent=de?'Bleiben wir in Kontakt':'Let’s stay in touch';
  panel.querySelector('p').textContent=de?'Fragen zum Artikel? Schreiben Sie uns oder der Person, die Sie eingeladen hat.':'Have a question? Write to us or the person who shared the magazine with you.';
  const a=panel.querySelectorAll('a');
  if(a.length>=2){a[0].textContent=de?'Über VK schreiben':'Contact via VK';a[1].textContent=de?'Zeitrechner (RU)':'Time calculator (RU)'}
  const note=panel.querySelector('.reader-note');
  if(note)note.textContent=de?'Der Chat mit Neona ist auf Russisch verfügbar. Das Magazin ist kostenlos.':'Neona’s chat is available in Russian. The magazine is free.';
 }
 const localize=()=>{const btn=document.querySelector('.neona-open');if(!btn)return false;btn.textContent=de?'Mit Neona sprechen (RU)':'Talk to Neona (RU)';return true};
 if(!localize()){const observer=new MutationObserver(()=>{if(localize())observer.disconnect()});observer.observe(document.body,{childList:true,subtree:true});setTimeout(()=>observer.disconnect(),20000)}
})();