/* A single opt-in Neona chat widget for public Agency W sites.
 * No login, cookies, analytics, internal partner APIs or secret tokens.
 */
(function () {
  'use strict';
  if (window.__agencyWPublicNeonaLoaded) return;
  window.__agencyWPublicNeonaLoaded = true;
  var API = 'https://instagram-webhook-zeuv.onrender.com/public/neona/chat';
  var IDENTITY = 'https://instagram-webhook-zeuv.onrender.com/public/neona/identity';
  var APPOINTMENT = 'https://instagram-webhook-zeuv.onrender.com/public/neona/appointment';
  var PRIVACY = '/privacy.html#chat';
  var VOICE = 'https://instagram-webhook-zeuv.onrender.com/public/neona/voice';
  var MAIL = 'mailto:polesski.immobilien@gmail.com?subject=' + encodeURIComponent('Вопрос после знакомства с Агентством W');
  var history = [];
  var busy = false;
  var voiceBusy = false;
  var cancelActiveVoice = null;
  var ui = null;
  var session = '';
  var ownerName = '';
  var identityLoading = null;
  function referralCode() {
    // Never use another invitation from a previous page in this tab.
    const all=new URL(location.href).searchParams.getAll('ref');
    return !all.length?'':all.length===1&&/^W[1-9][0-9]{4,14}$/.test(all[0])?all[0]:'invalid';
  }
  function calculatedTime() {
    var result = document.getElementById('result');
    var share=document.getElementById('share-calc');
    if (!share || !share.checked || !result || result.style.display !== 'block') return null;
    var fields = ['m','c','s','a','r'];
    var weekly = 0, max = -1, title = '', tasks = [];
    fields.forEach(function(id){
      var element = document.getElementById(id);
      if(!element) return;
      var val = Math.max(0,Math.min(100, Number(element.value)||0));
      weekly += val;
      tasks.push({id:id,hours:val});
      if(val>max){max=val;title=element.closest('.field').querySelector('label').textContent.trim();}
    });
    return {weekly_hours:Number(weekly.toFixed(1)),
            monthly_hours:Number((weekly*4.33).toFixed(1)),top_task:title,tasks:tasks};
  }
  async function ensureIdentity() {
    if(session) return session;
    if(identityLoading) return identityLoading;
    identityLoading = (async function(){
      var query = referralCode();
      var url = IDENTITY + (query ? '?ref=' + encodeURIComponent(query):'');
      var response=await fetch(url,{mode:'cors',credentials:'omit',cache:'no-store'});
      var data=await response.json();
      if(!response.ok || !data.session)throw Error(data.error||'Не удалось определить владельца.');
      session=data.session;ownerName=data.owner_name||'Агентство W';
      if(ui) {
        try{presentHost(data)}catch(_){/* Optional media cannot block booking. */}
        ui.title.textContent='Неона · Агентство W';
        var first=ui.log.firstElementChild;
        if(first&&first.classList.contains('from-neona'))
          first.textContent=data.owner_intro||
            ('Здравствуйте! Я Неона, ИИ-секретарь-референт Агентства W. Встречу с вами проведёт '+ownerName+'.');
      }
      return session;
    })();
    try{return await identityLoading;}finally{identityLoading=null;}
  }

  function node(tag, className, textValue) {
    var e = document.createElement(tag);
    if (className) e.className = className;
    if (textValue !== undefined) e.textContent = textValue;
    return e;
  }
  // Booking is a separate, consent-based action. Free text never confirms it.
  function bookingIntent(message, previous) {
    var s=message.toLowerCase().replace(/ё/g,'е').trim();
    if(/(?:^|[\s,])(как проходит|как будет|что будет|сколько длится|не |нет(?:[.!?,\s]|$)|потом|позже|отмен|передум|отказ|стоп|уже запис|перенес|перенос|зачем|сколько стоит|неудобно)/.test(s))return false;
    var invited=/(?:встреч|созвон|записаться|выбрать время|удобн.*время).{0,85}\?\s*$/i.test(previous);
    return /(?:хочу|можно|давайте|готов[аы]?|соглас[а-я]*|нужна|помогите|прошу|могу|желаю|пора|как мне|как можно)[^.!?]{0,48}(?:записать|записаться|встреч|встретиться|созвон|поговорить с|пообщаться с)|(?:^|\s)(?:запиши(?:те)? меня|записаться|назнач(?:ить|ьте|ь) встреч|договори(?:ться|мся) о встреч|созвонимся|когда (?:можно )?встрети)|^встреча[.!]?$/i.test(s)
      || (invited && /^(?:да|хочу|можно|конечно|с удовольствием|давайте|соглас[а-я]*|готов[аы]?|хорошо|удобно|завтра|сегодня|онлайн|zoom|зум|в \d)(?:[.!?,\s]|$)/.test(s));
  }
  function showBooking(message){
    if(voiceBusy){ui.err.textContent='Сначала завершите голосовой ввод.';return;}
    if(busy && !message){ui.err.textContent='Дождитесь ответа Неоны или повторите чуть позже.';return;}
    ui.log.hidden=true;ui.foot.hidden=true;ui.booking.hidden=false;
    ui.booking.scrollTop=0;
    ui.bookTitle.textContent='Когда вам удобно встретиться онлайн?';
    var f=ui.fields;
    if(message){
      ui.invalidate();
      f.date.value='';f.time.value='';
      var s=message.toLowerCase();
      if(/берлин|герман/.test(s))f.timezone.value='Europe/Berlin';
      else if(/моск|мск/.test(s))f.timezone.value='Europe/Moscow';
      if(/телеграм|telegram/.test(s))f.format.value='Telegram';
      else if(/ватсап|whatsapp/.test(s))f.format.value='WhatsApp';
      else if(/зум|zoom/.test(s))f.format.value='Zoom';
      var t=s.match(/(?:^|\s)([01]?\d|2[0-3]):([0-5]\d)(?!\d)/);
      if(t)f.time.value=t[1].padStart(2,'0')+':'+t[2];
      if(/сегодня|завтра/.test(s)){
        var parts=new Intl.DateTimeFormat('sv-SE',{timeZone:f.timezone.value,year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date());
        var when=new Date(parts+'T12:00Z');
        when.setUTCDate(when.getUTCDate()+(/послезавтра/.test(s)?2:/завтра/.test(s)?1:0));
        f.date.value=when.toISOString().slice(0,10);
      }
    }
    ui.bookTitle.focus({preventScroll:true});
    ensureIdentity().then(function(){ui.bookTitle.textContent='Когда вам удобно встретиться онлайн? Ваш собеседник — '+ownerName+'.';}).catch(function(e){ui.meetingStatus.textContent=e.message;});
  }
  function hideBooking(){
    ui.invalidate();ui.booking.hidden=true;ui.log.hidden=false;ui.foot.hidden=false;
    ui.input.focus({preventScroll:true});
  }
  function addMessage(role, text) {
    var p = node('p', 'neona-chat-msg ' + (role === 'user' ? 'from-user' : 'from-neona'), text);
    ui.log.appendChild(p);
    ui.log.scrollTop = role==='user' ? ui.log.scrollHeight : Math.max(0,p.offsetTop-14);
  }
  // A chat click must always restore the conversation, even after closing the calendar.
  var chatRevision = 0;
  /** @param {boolean} meeting Open the host's calendar directly only on explicit request. */
  function openPanel(meeting) {
    chatRevision++;
    if (!meeting) {
      ui.booking.hidden = true;
      ui.log.hidden = false;
      ui.foot.hidden = false;
    }
    ui.panel.hidden = false;
    ui.open.setAttribute('aria-expanded', 'true');
    if (meeting && ui.booking.hidden) showBooking('');
    if (!ui.booking.hidden) ui.bookTitle.focus();
    else ui.close.focus({preventScroll:true});
    ensureIdentity().catch(function(e){ui.err.textContent=e.message||'Связь временно недоступна.';});
  }
  function openChat() { openPanel(false); }
  function closeChat() {
    chatRevision++;
    if (typeof cancelActiveVoice === 'function') cancelActiveVoice();
    ui.panel.hidden = true;
    ui.open.setAttribute('aria-expanded', 'false');
    ui.open.focus({preventScroll:true});
  }
  // A single verified session supplies both the public card and the booking form.
  function presentHost(data) {
    const header=document.querySelector('body > header'),main=document.querySelector('main');
    if(!header||!main||document.getElementById('wj-host'))return;
    const nav=header.querySelector('nav'),card=data.card||{},name=ownerName;
    const style=node('style');
    style.textContent=`
    .wj-header{display:flex;align-items:center;justify-content:space-between;gap:12px}
    .wj-top{display:flex;align-items:center;gap:10px;text-align:left;background:none;border:none;padding:2px;cursor:pointer;color:#fff4db;font:600 15px/1.35 system-ui}
    .wj-top span:not(.wj-face){max-width:145px;overflow-wrap:anywhere}
    .wj-top small,.wj-label{display:block;color:#e3ba64;font:600 11px/1.5 system-ui;letter-spacing:.1em;text-transform:uppercase}
    .wj-face{display:inline-grid;place-items:center;overflow:hidden;border:1.5px solid #e6bf74;box-shadow:0 0 0 3px #caa86222;background:#13334a;color:#ffdd97;flex:none;border-radius:50%;font:24px Georgia,serif;width:64px;height:64px}
    .wj-face img{width:100%;height:100%;border-radius:inherit;object-fit:cover;display:block;min-height:0;min-width:0}
    .wj-top:hover .wj-face{box-shadow:0 0 0 4px #daa95766}
    nav.wj-header{max-width:1340px;gap:14px}
    #wj-host{scroll-margin-top:185px;display:flex;align-items:center;justify-content:center;gap:clamp(28px,5vw,70px);margin:0 auto;padding:clamp(38px,6vw,80px) 24px;max-width:1060px;border-bottom:1px solid #caaa6040;color:#fffcf4;text-align:left}
    #wj-host .wj-face{width:clamp(170px,21vw,246px);height:auto;aspect-ratio:4/5;box-shadow:0 0 0 7px #061325,0 0 0 8px #dbb66a55}
    #wj-host .wj-info{max-width:620px;min-width:0;overflow-wrap:anywhere}
    #wj-host h2{margin:8px 0 12px;color:#fffbef;font:normal clamp(32px,4vw,48px)/1.13 Georgia,serif}
    #wj-host p{color:#d8e4ed;white-space:pre-line;font:17px/1.65 system-ui;margin:12px 0}
    #wj-host .wj-links{display:flex;flex-wrap:wrap;gap:7px 20px;margin-top:16px}
    #wj-host a{font:16px system-ui;color:#f6cb78;text-decoration:underline;text-underline-offset:4px}
    #wj-host video,#wj-host audio{display:block;width:100%;max-width:480px;max-height:380px;margin:12px auto 16px;border-radius:14px}
    .wj-meet{font:700 16px system-ui;color:#07192d;background:linear-gradient(110deg,#ffe2a5,#edbf68);border:0;border-radius:28px;padding:14px 22px;cursor:pointer;margin-top:20px}
    #agency-w-neona .wj-face{float:left;width:48px;height:48px;margin:0 13px 10px 0;font-size:18px}
    #agency-w-neona .neona-booking form{clear:both}
    @media(max-width:1190px){nav.wj-header .links{order:3;flex:1 0 100%;justify-content:center;gap:8px 16px}nav.wj-header{flex-wrap:wrap;padding:9px 18px;gap:9px}}
    @media(max-width:680px){#wj-host{flex-direction:column;text-align:center;padding:40px 15px;scroll-margin-top:205px}#wj-host .wj-links{justify-content:center}.wj-top .wj-caption{display:none}.wj-top .wj-face{width:49px;height:49px;font-size:19px}.wj-header .brand{gap:7px}.wj-header .brand img{width:44px;height:44px}.wj-header .brand small{font-size:9px}.wj-header .brand b{font-size:16px}.wj-header .links a{font-size:12px}.wj-header .links .btn{padding:5px 10px}}
    `;
    style.textContent+=`
    .wj-top button.wj-caption{cursor:pointer;background:transparent;color:inherit;text-align:left;font:inherit;border:0;padding:0;max-width:145px;overflow-wrap:anywhere}
    .wj-top .wj-avatar{display:flex;position:relative;text-decoration:none}
    .wj-plus{position:absolute;bottom:-1px;right:-2px;border-radius:50%;width:23px;height:23px;color:#0b1c2b;background:#ffda8a;display:grid;place-items:center;font:700 19px/1 system-ui;box-shadow:0 0 0 2px #091c30}
    #wj-host a.wj-portrait{display:flex;text-decoration:none;flex:none}
    #wj-host .wj-portrait .wj-face{display:flex;flex-direction:column;justify-content:center;gap:18px;background:radial-gradient(ellipse at 50% 33%,#20405e,#08172a);transition:box-shadow .2s}
    #wj-host .wj-portrait:hover .wj-face{box-shadow:0 0 0 7px #061325,0 0 0 8px #dbb66a,0 0 35px #dbb66a35}
    .wj-camera{position:relative;width:49px;height:34px;border:2px solid currentColor;border-radius:7px;display:grid;place-items:center}
    .wj-camera:before,.wj-camera:after{content:'';border:2px solid currentColor}
    .wj-camera:before{position:absolute;top:-9px;width:20px;height:6px;border-bottom:0;border-radius:5px 5px 0 0}
    .wj-camera:after{width:15px;height:15px;border-radius:50%}
    .wj-upload-label{font:600 16px system-ui}
    #wj-host .wj-tools{margin:16px 0 4px;color:#c1d0df;font:14px/1.5 system-ui}
    #wj-host .wj-tools summary{cursor:pointer;color:#ecd194}
    #wj-host .wj-actions{display:flex;flex-wrap:wrap;gap:8px;margin:12px 0}
    #wj-host a.wj-tool{font:600 14px/1.4 system-ui;text-decoration:none;border:1px solid #b5985a;border-radius:24px;padding:11px 15px}
    #wj-host a.wj-tool:hover{background:#ffde9a;color:#061325}
    #wj-host .wj-tools small{font-size:13px}
    @media(max-width:680px){#wj-host .wj-actions{justify-content:center}.wj-top button.wj-caption{display:none}}
    `;
    document.head.append(style);
    function face(large){
      const f=node('span','wj-face');
      const initials=name.trim().split(/\s+/).slice(0,2).map(s=>s[0]).join('').toUpperCase();
      if(card.photo&&card.photo.startsWith('data:image/jpeg;base64,')){
        const img=node('img');img.alt=large?name:'';img.onerror=()=>{f.textContent=initials};img.src=card.photo;f.append(img);
      }else f.textContent=initials;
      return f;
    }
    const bar=nav||header;bar.classList.add('wj-header');
    // The URL selects a tool, never the identity that may write the card.
    function edit(part,label,cls){
      const link=node('a',cls||'wj-tool',label);
      const url=new URL('https://agency-w-web.onrender.com/');
      url.searchParams.set('journal_card',part);
      if(referralCode())url.searchParams.set('invitation',referralCode());
      link.href=url.href;link.rel='noopener noreferrer nofollow';link.target='_blank';
      link.title='Открыть свой редактор в кабинете Агентства W';
      return link;
    }
    const group=node('div','wj-top'),top=node('button','wj-caption'),avatar=edit('photo','','wj-avatar');
    top.type='button';top.setAttribute('aria-label','Вас приглашает '+name+'. Познакомиться');
    top.append(node('small','','Вас приглашает'),name);
    avatar.setAttribute('aria-label','Загрузить фото в мою визитку');
    avatar.append(face(false),node('span','wj-plus',card.photo?'✎':'+'));
    group.append(top,avatar);bar.append(group);
    const host=node('section'),info=node('div','wj-info');
    host.id='wj-host';host.tabIndex=-1;host.setAttribute('aria-label','Знакомство с '+name);
    const portrait=edit('photo','','wj-portrait');
    portrait.setAttribute('aria-label',card.photo?'Заменить своё фото':'Загрузить фото');
    const oval=face(true);
    if(!card.photo){
      oval.replaceChildren(node('span','wj-camera',''),node('span','wj-upload-label','Загрузить фото'));
    }
    portrait.append(oval);
    host.append(portrait);
    info.append(node('span','wj-label','Давайте познакомимся'),node('h2','',name));
    info.append(node('span','wj-label','Почему я здесь'));
    if(card.story)info.append(node('p','',card.story));
    function player(src,kind){
      if(!src||!src.startsWith('https://'))return;
      const media=node(kind==='video'?'video':'audio');
      media.controls=true;media.preload='none';media.playsInline=true;
      media.setAttribute('aria-label',kind==='video'?'Видеообращение':'Аудиообращение');
      media.onerror=()=>media.replaceWith(node('p','','Запись недоступна. Обновите страницу или выберите время встречи.'));
      media.src=src;info.append(media);
    }
    player(card.media,card.kind);player(card.video,'video');
    const controls=node('details','wj-tools');
    controls.open=!card.display_name;
    controls.append(node('summary','','Моя визитка'));
    const actions=node('div','wj-actions');
    actions.append(edit('story','Рассказать о себе'),edit('audio','Загрузить аудио'),edit('video','Загрузить видео'));
    controls.append(actions,node('small','','Редактор откроется в новом окне. Изменить можно только свою визитку.'));
    info.append(controls);
    if(!card.story&&!card.media&&!card.video)info.append(node('p','','На личной встрече обсудим, какие дела вы хотели бы передать помощнику.'));
    const links=node('div','wj-links');
    function contact(text,href){const a=node('a','',text);a.href=href;a.target='_blank';a.rel='noopener noreferrer';links.append(a)}
    if(card.tg)contact('Telegram','https://t.me/'+encodeURIComponent(card.tg));
    if(card.wa)contact('WhatsApp','https://wa.me/'+card.wa.replace(/\D/g,''));
    if(card.email)contact('Написать письмо','mailto:'+card.email);
    if(links.childElementCount)info.append(links);
    const meet=node('button','wj-meet','Познакомиться лично →');meet.type='button';
    meet.addEventListener('click',()=>openPanel(true));
    info.append(meet);host.append(info);
    const calc=main.querySelector('section.calculator'),end=main.querySelector('#reader-connection');
    if(calc)calc.after(host);else if(end)end.before(host);else main.append(host);
    top.addEventListener('click',()=>{host.focus({preventScroll:true});host.scrollIntoView({block:'center'})});
    ui.bookTitle.before(face(false));
  }
  function build() {
    if (document.getElementById('agency-w-neona')) return;
    var css = node('style');
    css.textContent = [
      '#agency-w-neona{position:fixed;bottom:20px;right:20px;z-index:2147483000;font:15px/1.45 system-ui,-apple-system,Arial,sans-serif;color:#122841}',
      '#agency-w-neona *{box-sizing:border-box}',
      '#agency-w-neona .neona-open{width:auto;display:block;margin-left:auto;background:#edc773;color:#102640;border:1px solid #caa654;border-radius:30px;padding:12px 19px;font-size:15px;font-weight:750;cursor:pointer;box-shadow:0 8px 28px #0007}',
      '#agency-w-neona .neona-panel{width:min(380px,calc(100vw - 24px));height:min(570px,calc(100dvh - 85px));max-height:570px;background:#fff;border:1px solid #cda755;border-radius:15px;box-shadow:0 18px 80px #0009;display:flex;flex-direction:column;overflow:hidden;margin-bottom:10px}',
      '#agency-w-neona .neona-panel[hidden]{display:none}',
      '#agency-w-neona .neona-head{display:flex;justify-content:space-between;align-items:center;padding:13px 15px;background:#0b2845;color:#fff;gap:8px}',
      '#agency-w-neona .neona-head strong{font-size:16px;color:#f4cc80}',
      '#agency-w-neona .neona-close{width:auto;display:inline-block;background:transparent;color:white;border:1px solid #718da9;border-radius:7px;padding:3px 9px;font-size:21px;cursor:pointer}',
      '#agency-w-neona .neona-log{flex:1;overflow:auto;padding:15px;background:#f6f7fa;min-height:0}',
      '#agency-w-neona .neona-chat-msg{max-width:92%;white-space:pre-wrap;overflow-wrap:anywhere;margin:0 0 12px;padding:10px 12px;border-radius:11px;font-size:14px;line-height:1.5;color:#152a42;background:#e7edf2}',
      '#agency-w-neona .neona-chat-msg.from-user{margin-left:auto;background:#163858;color:#fff}',
      '#agency-w-neona .neona-foot{padding:10px 13px 12px;border-top:1px solid #d5dce6;background:#fff}',
      '#agency-w-neona textarea{display:block;width:100%;height:62px;max-height:100px;resize:vertical;border:1px solid #8b9aaa;border-radius:8px;padding:9px;color:#162d45;background:white;font:14px/1.4 system-ui,Arial,sans-serif;text-align:left}',
      '#agency-w-neona .neona-actions{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;margin-top:8px;gap:7px}',
      '#agency-w-neona .neona-send{width:auto;display:inline-block;padding:8px 13px;border:0;border-radius:7px;background:#0e3556;color:white;font-weight:650;font-size:14px;cursor:pointer}',
      '#agency-w-neona .neona-send:disabled{opacity:.5;cursor:wait}',
      '#agency-w-neona .neona-contact{color:#125483;font-size:13px;text-decoration:underline}',
      '#agency-w-neona .neona-consent{display:flex;gap:7px;align-items:flex-start;margin:8px 0;color:#394e63;font-size:12px;line-height:1.35}',
      '#agency-w-neona .neona-consent input{width:15px;height:15px;margin:1px 0 0;flex:0 0 15px}',
      '#agency-w-neona .neona-note{margin:7px 0 0;color:#5a6b7a;font-size:11px}',
      '#agency-w-neona .neona-note a{color:#155b8e;text-decoration:underline}',
      '#agency-w-neona .neona-error{color:#a12626;font-size:12px;min-height:16px;margin:4px 0 0}',
      '#agency-w-neona .neona-voice-row{display:flex;align-items:center;flex-wrap:wrap;gap:9px;margin:8px 0 3px}',
      '#agency-w-neona .neona-mic{display:inline-block;width:auto;border:1px solid #c5a55b;border-radius:8px;background:#fff9e9;color:#153450;padding:8px 11px;font-size:14px;font-weight:700;cursor:pointer}',
      '#agency-w-neona .neona-mic.recording{background:#def7e8;color:#12653b;border-color:#36a466}',
      '#agency-w-neona .neona-mic:disabled{opacity:.55;cursor:wait}',
      '#agency-w-neona .neona-cancel-voice{display:inline-block;width:auto;border:1px solid #a2aeb9;border-radius:8px;background:#fff;color:#243f59;padding:8px 10px;font-size:13px;cursor:pointer}',
      '#agency-w-neona .neona-cancel-voice[hidden]{display:none}',
      '#agency-w-neona .neona-voice-status{font-size:12px;line-height:1.3;color:#405369;flex:1 1 100%}',
      '#agency-w-neona .neona-voice-status.error{color:#a12626}',
      '#agency-w-neona .neona-book{flex:1 1 100%;order:-1;display:block;width:100%;font-size:13px;border:1px solid #a88548;border-radius:7px;background:#fff9ec;color:#17324f;padding:8px 11px;cursor:pointer;font-weight:700}',
      '#agency-w-neona .neona-booking{padding:12px;border-top:1px solid #d3c198;background:#fcf7ec;overflow:auto;max-height:325px}',
      '#agency-w-neona .neona-booking[hidden]{display:none}',
      '#agency-w-neona .neona-booking strong{display:block;font-size:15px;margin-bottom:7px}',
      '#agency-w-neona .neona-booking label{display:block;margin:6px 0;font-size:12px;color:#28415a}',
      '#agency-w-neona .neona-booking input,#agency-w-neona .neona-booking select{display:block;width:100%;font:14px system-ui,Arial;padding:7px;margin-top:3px;background:white;border:1px solid #a9b9c8;border-radius:6px;color:#132e47;text-align:left}',
      '#agency-w-neona .neona-booking .neona-consent input{display:inline-block;width:15px;margin:0 6px 0 0}',
      '#agency-w-neona .neona-booking button{padding:8px 11px;border-radius:7px;border:1px solid #17406a;background:#17406a;color:white;font-weight:650;font-size:13px;cursor:pointer;margin:8px 7px 0 0}',
      '#agency-w-neona .neona-booking button:disabled{opacity:.6;cursor:wait}',
      '#agency-w-neona .neona-booking .neona-cancel{background:#fff;color:#17406a}',
      '.neona-result-box{background:#102d47;border:1px solid #e9bd64;border-radius:12px;padding:17px;margin:16px 0;color:#fff}',
      '.neona-result-box p{margin:8px 0 12px;line-height:1.5;color:#e4e9f0}',
      '.neona-result-box button{display:block;width:100%;padding:12px;border:0;border-radius:9px;background:#f2d18d;color:#082239;font-size:16px;font-weight:750;cursor:pointer}',
      '@media(max-width:500px){#agency-w-neona{right:12px;bottom:12px}#agency-w-neona .neona-panel{height:min(530px,calc(100dvh - 78px))}}'
    ].join('\n');
    css.textContent+="#agency-w-neona .neona-panel{width:min(660px,calc(100vw - 40px));height:calc(100dvh - 40px);max-height:960px;margin:0;text-align:left}\n#agency-w-neona .neona-panel:not([hidden])+.neona-open,#agency-w-neona [hidden],#agency-w-neona .neona-error:empty,#agency-w-neona .neona-voice-status:empty{display:none!important}\n#agency-w-neona .neona-head{padding:10px 14px;flex-shrink:0}\n#agency-w-neona .neona-copy{margin-left:auto;background:transparent;color:#fff;cursor:pointer;width:auto;font:500 14px system-ui;border:1px solid #7990a5;border-radius:8px;padding:8px}\n#agency-w-neona .neona-log{overscroll-behavior:contain;overflow-anchor:none;position:relative;text-align:left;scroll-behavior:auto}\n#agency-w-neona .neona-chat-msg{user-select:text;-webkit-user-select:text;font:400 17px/1.55 system-ui;max-width:96%;padding:12px 15px}\n#agency-w-neona .neona-foot{padding:10px 14px;max-height:44%;overflow:auto;overscroll-behavior:contain;flex-shrink:0}\n#agency-w-neona .neona-foot textarea{font-size:16px;height:48px;min-height:44px;margin:0}\n#agency-w-neona .neona-consent{font-size:13px;margin:7px 0}\n#agency-w-neona .neona-actions{display:flex;gap:8px;align-items:stretch;flex-wrap:wrap}\n#agency-w-neona .neona-book,#agency-w-neona .neona-send,#agency-w-neona .neona-mic{width:auto;flex:1 1 auto;padding:10px 6px;font:600 15px/1.3 system-ui;margin:0;order:0}\n#agency-w-neona .neona-mic{flex:0 0 auto;padding-inline:12px}\n#agency-w-neona .neona-foot details{margin-top:5px;border:0;padding:0}\n#agency-w-neona .neona-foot summary{cursor:pointer;color:#285476;font:400 13px/1.6 system-ui}\n#agency-w-neona .neona-note{font-size:13px}\n#agency-w-neona .neona-voice-row{margin:0}\n#agency-w-neona .neona-voice-status{font-size:14px;padding-top:5px}\n#agency-w-neona .neona-error{font-size:15px;margin-top:8px}\n#agency-w-neona .neona-booking{max-height:none;flex:1;overflow:auto;overscroll-behavior:contain;padding:22px;background:#fff}\n#agency-w-neona .neona-booking strong{font:600 21px/1.35 system-ui}\n#agency-w-neona .neona-booking form{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}\n#agency-w-neona .neona-booking form>*{grid-column:1/-1}\n#agency-w-neona .neona-booking form label:not(.neona-consent){grid-column:auto}\n#agency-w-neona .neona-booking label{margin:3px 0;font:400 15px/1.4 system-ui}\n#agency-w-neona .neona-booking input,#agency-w-neona .neona-booking select{font-size:16px;padding:10px;min-width:0}\n#agency-w-neona .neona-booking button{width:100%;margin:0;padding:12px;font-size:16px}\n#agency-w-neona .neona-booking .neona-consent input{padding:0}\n@media(max-width:700px),(max-height:570px){\n#agency-w-neona .neona-panel{position:fixed;inset:0;width:100vw;height:100dvh;max-height:none;border:0;border-radius:0;padding-bottom:env(safe-area-inset-bottom)}\n#agency-w-neona .neona-head{padding:8px 10px}\n#agency-w-neona .neona-head strong{font-size:14px}\n#agency-w-neona .neona-copy{font-size:13px;padding:7px}\n#agency-w-neona .neona-log{padding:10px}\n#agency-w-neona .neona-foot{padding:8px 10px}\n#agency-w-neona .neona-actions{gap:5px}\n#agency-w-neona .neona-actions button{font-size:14px}\n#agency-w-neona .neona-booking{padding:14px}\n}\n@media(max-width:490px){#agency-w-neona .neona-booking form{grid-template-columns:minmax(0,1fr)}}\n";
    document.head.appendChild(css);
    var root = node('div');
    root.id = 'agency-w-neona';
    var panel = node('section', 'neona-panel');
    panel.id = 'neona-chat-panel';
    panel.hidden = true;
    panel.setAttribute('aria-label', 'Разговор с ИИ-секретарём Неоной');
    var head = node('div', 'neona-head');
    var title = node('strong', '', 'Неона · Агентство W');
    var close = node('button', 'neona-close', '×');
    close.type = 'button'; close.title = 'Закрыть чат'; close.setAttribute('aria-label', 'Закрыть чат');
    var copy=node('button','neona-copy','Копировать');
    copy.type='button';copy.title='Скопировать весь разговор';copy.setAttribute('aria-label',copy.title);
    copy.addEventListener('click',async function(){
      var text=Array.from(log.children).map(function(m){return (m.classList.contains('from-user')?'Вы — ':'Неона — ')+m.textContent;}).join('\n\n');
      try{await navigator.clipboard.writeText(text);copy.textContent='Скопировано';}
      catch(e){var range=document.createRange();range.selectNodeContents(log);var selection=window.getSelection();selection.removeAllRanges();selection.addRange(range);copy.textContent='Текст выделен';}
      setTimeout(function(){copy.textContent='Копировать';},2300);
    });
    head.append(title,copy,close);
    var log = node('div', 'neona-log');
    log.setAttribute('aria-live', 'polite');
    var foot = node('div', 'neona-foot');
    var input = node('textarea');
    input.maxLength = 1200;
    input.placeholder = 'Ваш вопрос Неоне...';
    input.setAttribute('aria-label', 'Ваш вопрос Неоне');
    var consent = node('label', 'neona-consent');
    var check = node('input');
    check.type = 'checkbox'; check.required = true;
    consent.append(check, node('span', '', 'Разрешаю передать вопрос, контекст беседы и при записи голос в OpenAI для ответа и расшифровки.'));
    var voiceRow=node('div','neona-voice-row');
    var mic=node('button','neona-mic','🎙 Голос');
    mic.type='button';mic.setAttribute('aria-label','Записать голосовой вопрос Неоне');
    var cancelVoice=node('button','neona-cancel-voice','Отменить запись');
    cancelVoice.type='button';cancelVoice.hidden=true;
    var voiceStatus=node('span','neona-voice-status','');
    voiceStatus.setAttribute('role','status');voiceStatus.setAttribute('aria-live','polite');
    voiceRow.append(cancelVoice,voiceStatus);
    var actions = node('div', 'neona-actions');
    var email = node('a', 'neona-contact', 'Связаться с Агентством');
    email.href = MAIL;
    var send = node('button', 'neona-send', 'Отправить');
    send.type = 'button';
    var bookButton=node('button','neona-book','Онлайн-встреча');
    bookButton.type='button';
    actions.append(mic,bookButton,send);
    var err = node('p', 'neona-error');
    err.setAttribute('role','status');
    var note = node('p', 'neona-note');
    note.append('Не отправляйте личные или платёжные данные. ', (function () {
      var a=node('a','','Конфиденциальность');a.href=PRIVACY;a.target='_blank';a.rel='noopener noreferrer';return a;
    })());
    var extra=node('details');
    extra.append(node('summary','','Контакты и конфиденциальность'),email,note);
    foot.append(input,actions,voiceRow,err,consent,extra);
    var booking = node('div','neona-booking');
    booking.hidden = true;
    var bookTitle=node('strong','','Запись на встречу');
    bookTitle.tabIndex=-1;
    var form=node('form');
    form.setAttribute('autocomplete','on');
    
    var schema=[
      ['name','Ваше имя','text','Например, Анна'],
      ['email','Email для связи по встрече','email',''],
      ['date','Дата','date',''],
      ['time','Время начала','time','']
    ];
    var fields={};
    schema.forEach(function(item){
      var label=node('label','',item[1]);
      var inputField=node('input');
      inputField.type=item[2];inputField.name=item[0];inputField.required=true;
      inputField.placeholder=item[3];inputField.maxLength=item[0]==='name'?80:120;
      
      
      fields[item[0]]=inputField;label.appendChild(inputField);form.appendChild(label);
    });
    function selectField(name,labelText,items,defaultValue){
      var label=node('label','',labelText);
      var sel=node('select');sel.name=name;
      items.forEach(function(item){
        var option=node('option','',item[1]);option.value=item[0];sel.append(option);
      });
      sel.value=defaultValue;fields[name]=sel;label.appendChild(sel);form.appendChild(label);
    }
    selectField('timezone','Часовой пояс',[['Europe/Moscow','Москва (МСК)'],['Europe/Berlin','Германия / Берлин'],['Asia/Almaty','Алматы'],['Europe/London','Лондон'],['Asia/Tashkent','Ташкент'],['Asia/Tbilisi','Тбилиси'],['Asia/Yerevan','Ереван'],['America/New_York','Нью-Йорк']], 'Europe/Moscow');
    selectField('format','Формат встречи',[['Zoom','Zoom'],['Telegram','Telegram'],['WhatsApp','WhatsApp']],'Zoom');
    var meetingConsent=node('label','neona-consent');
    var consentCheck=node('input');consentCheck.type='checkbox';consentCheck.required=true;
    meetingConsent.append(consentCheck,node('span','','Разрешаю проверить время и после подтверждения передать имя, email и детали встречи пригласившему для записи в календарь.'));
    form.prepend(fields.date.parentElement,fields.time.parentElement,fields.timezone.parentElement,fields.format.parentElement);
    form.appendChild(meetingConsent);
    function privacyLink(hash,title){
      var link=node('a','',title);
      link.href='/privacy.html#'+hash;
      link.target='_blank';link.rel='noopener noreferrer';
      link.style.cssText='display:block;font:13px/1.5 system-ui;color:#155578;text-decoration:underline;margin-bottom:5px';
      return link;
    }
    form.appendChild(privacyLink('meeting','Кто получит данные и как отменить встречу'));
    consent.after(privacyLink('chat','Обработка данных и отзыв согласия'));
    check.addEventListener('change',function(){
      if(!check.checked && cancelActiveVoice)cancelActiveVoice();
    });
    var meetingStatus=node('p','neona-error');meetingStatus.setAttribute('role','status');
    var checkButton=node('button','','Проверить время');checkButton.type='submit';
    var confirmButton=node('button','','Подтвердить запись');confirmButton.type='button';confirmButton.hidden=true;
    var cancelButton=node('button','neona-cancel','Вернуться к переписке');cancelButton.type='button';
    form.append(meetingStatus,checkButton,confirmButton,cancelButton);
    booking.append(bookTitle,node('p','','30 минут · с 10:00 до 20:00 МСК. Выберите время в своём часовом поясе минимум за час, в пределах 30 дней.'),form);
    panel.append(head,log,booking,foot);
    var open = node('button', 'neona-open', '💬 Поговорить с Неоной');
    open.id = 'neona-w-open'; open.type = 'button';
    open.setAttribute('aria-controls','neona-chat-panel');
    open.setAttribute('aria-expanded','false');
    root.append(panel, open);
    document.body.appendChild(root);
    ui = { panel:panel, open:open, close:close, log:log, input:input, consent:check, send:send, err:err,
           title:title, mic:mic, cancelVoice:cancelVoice, voiceStatus:voiceStatus,
           foot:foot,bookTitle:bookTitle,invalidate:invalidate,booking:booking, fields:fields, meetingStatus:meetingStatus,
           checkButton:checkButton,confirmButton:confirmButton,meetingConsent:consentCheck };
    // Opt-in recording only. The audio is sent for transcription after Stop,
    // but never posted to the chat until the visitor reviews the text and
    // presses the existing Send button.
    var recorder=null;
    var stream=null;
    var recordTimeout=null;
    var speechAbort=null;
    var cancelled=false;
    var startedAt=0;
    function stopTracks(){
      if(stream){stream.getTracks().forEach(function(t){t.stop();});stream=null;}
      if(recordTimeout){clearTimeout(recordTimeout);recordTimeout=null;}
    }
    function voiceState(message,error){
      voiceStatus.textContent=message;
      voiceStatus.classList.toggle('error',!!error);
    }
    function finishVoiceUi(){
      voiceBusy=false;
      mic.disabled=false;
      mic.textContent='🎙 Голос';
      mic.classList.remove('recording');
      mic.setAttribute('aria-label','Записать голосовой вопрос Неоне');
      cancelVoice.hidden=true;
      if(!busy)send.disabled=false;
    }
    function stopRecording(shouldCancel){
      if(!recorder||recorder.state==='inactive'){
        if(shouldCancel && speechAbort){speechAbort.abort();speechAbort=null;voiceState('Распознавание отменено.');finishVoiceUi();}
        return;
      }
      cancelled=!!shouldCancel;
      try{recorder.stop();}catch(_){stopTracks();finishVoiceUi();}
      if(!shouldCancel){voiceState('Расшифровываю запись...');mic.disabled=true;}
    }
    cancelActiveVoice=function(){stopRecording(true);stopTracks();};
    async function startVoice(){
      if(voiceBusy||busy)return;
      if(!check.checked){
        ui.err.textContent='Отметьте согласие на обработку голосового сообщения.';
        check.focus();return;
      }
      if(!navigator.mediaDevices||!navigator.mediaDevices.getUserMedia||typeof window.MediaRecorder==='undefined'){
        voiceState('В этом браузере запись не поддерживается. Используйте Chrome или Safari с доступом к микрофону.',true);return;
      }
      var preferred=['audio/webm;codecs=opus','audio/mp4','audio/webm','audio/ogg'];
      var selected=preferred.find(function(t){return MediaRecorder.isTypeSupported(t);});
      if(!selected){voiceState('Браузер не поддерживает доступный формат записи.',true);return;}
      ui.err.textContent='';
      voiceBusy=true;
      mic.disabled=true;
      try{
        await ensureIdentity();
        if(!check.checked){finishVoiceUi();return;}
        stream=await navigator.mediaDevices.getUserMedia({
          audio:{echoCancellation:true,noiseSuppression:true,channelCount:1}
        });
        if(!check.checked){stopTracks();finishVoiceUi();return;}
        // A tab can be closed while a permission prompt is still open.
        if(ui.panel.hidden){stopTracks();finishVoiceUi();return;}
        cancelled=false;
        var mime=selected.split(';',1)[0];
        var chunks=[];
        recorder=new MediaRecorder(stream,{mimeType:selected,audioBitsPerSecond:32000});
        recorder.ondataavailable=function(e){if(e.data&&e.data.size)chunks.push(e.data);};
        recorder.onerror=function(){
          cancelled=true;stopTracks();voiceState('Ошибка записи. Попробуйте ещё раз.',true);finishVoiceUi();
        };
        recorder.onstop=async function(){
          stopTracks();
          recorder=null;
          if(cancelled||!check.checked){voiceState('Запись отменена.');finishVoiceUi();return;}
          var blob=new Blob(chunks,{type:mime});
          chunks=[];
          if(blob.size<512||blob.size>1500000){
            voiceState('Запись слишком короткая или длинная. Допустимо до 30 секунд.',true);
            finishVoiceUi();return;
          }
          mic.disabled=true;
          try{
            speechAbort=new AbortController();
            var timeout=setTimeout(function(){if(speechAbort)speechAbort.abort();},30000);
            var response, data;
            try {
              response=await fetch(VOICE,{
                method:'POST',mode:'cors',credentials:'omit',
                headers:{'Content-Type':mime,'X-Neona-Session':session},
                body:blob,signal:speechAbort.signal
              });
              data=await response.json();
            } finally {clearTimeout(timeout);}
            if(!response.ok||!data.text)throw new Error(data.error||'Речь не распознана.');
            var prefix=input.value.trim();
            input.value=(prefix?prefix+' ':'')+data.text;
            input.value=input.value.slice(0,input.maxLength);
            voiceState('Готово! Проверьте текст и нажмите «Отправить».');
            input.focus();
          }catch(e){
            voiceState(e.name==='AbortError'?'Распознавание отменено или превысило время ожидания.':
              (e.message||'Не удалось распознать речь.'),true);
          }finally{speechAbort=null;finishVoiceUi();}
        };
        recorder.start();
        startedAt=Date.now();
        mic.textContent='Стоп';
        mic.setAttribute('aria-label','Остановить запись и расшифровать');
        mic.classList.add('recording');
        mic.disabled=false;
        cancelVoice.hidden=false;
        send.disabled=true;
        voiceState('🟢 Идёт запись. Нажмите «Остановить». Максимум 30 секунд.');
        recordTimeout=setTimeout(function(){
          if(recorder&&recorder.state==='recording')stopRecording(false);
        },30000);
      }catch(e){
        stopTracks();
        voiceState(e.name==='NotAllowedError'?'Разрешите доступ к микрофону в браузере и попробуйте ещё раз.':
          'Не удалось запустить микрофон.',true);
        finishVoiceUi();
      }
    }
    mic.addEventListener('click',function(){
      if(recorder&&recorder.state==='recording')stopRecording(false);
      else if(!voiceBusy)startVoice();
    });
    cancelVoice.addEventListener('click',function(){stopRecording(true);});
    document.addEventListener('visibilitychange',function(){
      if(document.hidden&&recorder&&recorder.state==='recording')stopRecording(true);
    });
    window.addEventListener('pagehide',function(){cancelActiveVoice();});
    if(!navigator.mediaDevices||!navigator.mediaDevices.getUserMedia||typeof window.MediaRecorder==='undefined'){
      mic.disabled=true;
      voiceState('На этом устройстве микрофон недоступен. Можно написать вопрос.');
    }
    var offer='',revision=0;
    function invalidate(){
      revision++;offer='';confirmButton.hidden=true;checkButton.hidden=false;meetingStatus.textContent='';
    }
    form.addEventListener('input',invalidate);
    form.addEventListener('change',invalidate);
    bookButton.addEventListener('click',function(){showBooking('');});
    cancelButton.addEventListener('click',hideBooking);
    form.addEventListener('submit',async function(e){
      e.preventDefault();meetingStatus.textContent='';
      if(!consentCheck.checked){meetingStatus.textContent='Нужно согласие на организацию встречи.';return;}
      if(checkButton.disabled||confirmButton.disabled)return;var version=revision;checkButton.disabled=true;
      confirmButton.hidden=true;offer='';
      try {
        await ensureIdentity();
        if(!consentCheck.checked){meetingStatus.textContent='Согласие отозвано.';return;}
        var payload={action:'check',session:session,form:{
          name:fields.name.value.trim(),email:fields.email.value.trim(),
          date:fields.date.value,time:fields.time.value,
          timezone:fields.timezone.value,format:fields.format.value
        },consent:true};
        var response=await fetch(APPOINTMENT,{method:'POST',mode:'cors',credentials:'omit',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
        var data=await response.json();
        if(version!==revision)return;
        if(!response.ok||!data.offer)throw Error(data.error||'Календарь пока недоступен.');
        offer=data.offer;
        meetingStatus.style.color='#145628';
        meetingStatus.textContent='Время свободно. '+data.owner_name+' · '+data.slot+' · '+fields.format.value+'. Подтвердите запись.';checkButton.hidden=true;
        confirmButton.hidden=false;
      }catch(e){meetingStatus.style.color='#a12626';meetingStatus.textContent=e.message||'Не удалось проверить время.';}
      finally{checkButton.disabled=false;if(version===revision)meetingStatus.scrollIntoView({block:'nearest'});}
    });
    confirmButton.addEventListener('click',async function(){
      if(!offer||!consentCheck.checked||confirmButton.disabled)return;
      Array.from(form.elements).forEach(function(e){e.disabled=true;});
      confirmButton.disabled=true;meetingStatus.textContent='Записываю встречу...';
      try{
        await ensureIdentity();
        if(!consentCheck.checked){meetingStatus.textContent='Согласие отозвано.';return;}
        var response=await fetch(APPOINTMENT,{method:'POST',mode:'cors',credentials:'omit',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:'confirm',session:session,offer:offer,consent:true})});
        var data=await response.json();
        if(!response.ok||!data.booked)throw Error(data.error||'Нет подтверждения календаря.');
        var message='Встреча подтверждена. Ваш собеседник — '+data.owner_name+'. '+data.slot+'. Формат: '+data.format+'. Запись внесена в календарь.';
        form.reset();hideBooking();addMessage('assistant',message);
      }catch(e){invalidate();meetingStatus.style.color='#a12626';meetingStatus.textContent=e.message||'Не удалось получить подтверждение. Перед повтором уточните запись у организатора.';}
      finally{Array.from(form.elements).forEach(function(e){e.disabled=false;});}
    });
    addMessage('assistant', 'Здравствуйте! Я Неона, ИИ-секретарь-референт Агентства W. Могу рассказать, как наша команда освобождает время для важных дел, и помочь организовать встречу.');
    open.addEventListener('click',function(){panel.hidden?openChat():closeChat();});
    close.addEventListener('click',closeChat);
    document.addEventListener('keydown',function(e){if(e.key==='Escape'&&!panel.hidden)closeChat();});
    send.addEventListener('click',sendMessage);
    input.addEventListener('keydown',function(e){if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();sendMessage();}});
    ensureIdentity().catch(function(){
      if(referralCode()){
        const warn=node('p','','Не удалось подтвердить приглашение. Проверьте ссылку перед записью.');
        warn.style.cssText='padding:12px 20px;text-align:center;color:#ffdf99';
        document.querySelector('main')?.prepend(warn);
      }
    });
    if (document.getElementById('result')) {
      var box = node('div', 'neona-result-box');
      var heading = node('strong', '', 'Хотите вернуть часть этих часов?');
      var text = node('p', '', 'Спросите Неону, какие задачи вы можете делегировать ИИ. Бесплатно и без регистрации.');
      var button = node('button', '', '💬 Поговорить с Неоной');
      button.type='button';button.addEventListener('click',openChat);
      box.append(heading,text,button);
      var result = document.getElementById('result');
      var journal = result.querySelector('.journal-invite');
      result.insertBefore(box,journal||null);
    }
  }
  async function sendMessage() {
    if (!ui || busy || voiceBusy) return;
    var msg = ui.input.value.trim();
    if (!msg) { ui.err.textContent='Напишите вопрос.'; return; }
    if (!ui.consent.checked) { ui.err.textContent='Для ответа нужно согласие на обработку сообщения.'; return; }
    ui.err.textContent='';
    busy=true;ui.send.disabled=true;ui.send.textContent='Отвечаю...';
    if(window.matchMedia?.('(pointer:coarse)').matches)ui.input.blur();
    addMessage('user',msg);ui.input.value='';
    var requestRevision=chatRevision;
    var context=history.slice(-8);
    if(bookingIntent(msg,ui.log.children[ui.log.children.length-2]?.textContent||'')){
      busy=false;ui.send.disabled=false;ui.send.textContent='Отправить';
      showBooking(msg);return;
    }
    try {
      var ctrl=new AbortController();
      var timer=setTimeout(function(){ctrl.abort();},25000);
      var response;
      try {
        await ensureIdentity();
        if(!ui.consent.checked){ui.input.value=msg;return;}
        response=await fetch(API,{method:'POST',mode:'cors',credentials:'omit',headers:{'Content-Type':'application/json'},body:JSON.stringify({
          message:msg,history:context,session:session,ref:referralCode(),calc:calculatedTime()
        }),signal:ctrl.signal});
      } finally {clearTimeout(timer);}
      var data=await response.json();
      if(!response.ok||!data.reply)throw Error(data.error||'Не удалось получить ответ.');
      if(data.session) session=data.session;
      // The calendar identity remains the one returned by the verification request.
      // A delayed reply may update history, but must not switch a reopened chat to booking.
      if(requestRevision===chatRevision && !ui.panel.hidden && data.reply.includes('Нажмите «Записаться на встречу»')){showBooking(msg);return;}
      if(/офф?лайн|очно или|передам|придут все детали|встреч[ау].{0,30}(?:подтверждена|назначена|записана|передан)|записал[аи]? вас|записаться на встречу»/i.test(data.reply))
        data.reply='Встречи проходят онлайн в Zoom, Telegram или WhatsApp. Чтобы выбрать удобное время и проверить календарь, нажмите «Онлайн-встреча».';
      addMessage('assistant',data.reply);
      history.push({role:'user',content:msg},{role:'assistant',content:data.reply});
      history=history.slice(-8);
    } catch(e) {
      addMessage('assistant','Неона пока не может ответить. Можно попробовать ещё раз или связаться с Агентством по ссылке ниже.');
      ui.err.textContent=e.name==='AbortError'?'Ответ занял слишком много времени.':(e.message||'Ошибка связи.');
    } finally {
      busy=false;ui.send.disabled=false;ui.send.textContent='Отправить';if(!ui.panel.hidden&&ui.booking.hidden&&window.matchMedia?.('(pointer:fine)').matches)ui.input.focus({preventScroll:true});
    }
  }
  if (document.readyState==='loading')document.addEventListener('DOMContentLoaded',build,{once:true});
  else build();
})();