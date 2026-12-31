// Одно движение для пульта, мыши и сенсорного экрана.
// Рисуем выбор локально. Видеодекодер получает только законченную команду.
(() => {
'use strict';
const {seekStep:STEP,formatTime:fmt,seekOffset}=window.AniStarUI;
const HOLD=310, MOVE=165, GROUP=160, ECHO=410;
const limit=(v,max)=>Math.min(max,Math.max(0,v));
const keys=['ArrowLeft','ArrowRight'];
const leaveButton='button:is([data-action="back"],[data-action="previous"],[data-action="next"])';
const okKeys=['Enter',' ','Select','Accept'];
const skipButton='button:is([data-action="rewind"],[data-action="forward"])';
const direction=button=>button.dataset.action==='rewind'?-1:1;

// Интеграл smoothstep. Скорость плавно меняется между участками пути,
// а пройденное расстояние не зависит от частоты экрана или повторов клавиши.
function rampArea(t,delay,rise){
  const run=Math.max(0,t-delay),u=Math.min(1,run/rise);
  return rise*u*u*u*(1-u/2)+Math.max(0,run-rise);
}
function travel(elapsed,duration){
  const t=Math.max(0,(elapsed-HOLD)/1000);
  const peak=Math.min(duration*.15,900),normal=Math.min(180,peak);
  const low=Math.min(8,normal*.4),ramp=.24;
  const start=low*(t<ramp?t*t/(2*ramp):t-ramp/2);
  // Первые секунды подходят для пропуска заставки. При долгом удержании
  // увеличиваем скорость пропорционально длине выпуска (до 15% шкалы/с).
  const rise=3.3+Math.min(duration/450,3.2);
  return start+(normal-low)*rampArea(t,.35,rise)+(peak-normal)*rampArea(t,2.5,4.35);
}

function attach({root,video,track=video,available,reveal,idle,reduced}){
  const get=selector=>root.querySelector(selector);
  const line=get('.seek-line'),range=get('#timeline'),clock=get('#position'),total=get('#duration');
  const targetTime=get('.seek-time'),offset=get('.seek-offset');
  const listeners=new AbortController();
  const listen=(el,event,fn,options)=>el.addEventListener(event,fn,{...options,signal:listeners.signal});
  let draft=null,echo=null,animation=0,shown=0,duration=0,tipTimer,commitTimer,arm=null;
  let inFlight=null,queued=null,buffer=0,destroyed=false;
  const sourcePosition=()=>queued??inFlight??track.currentTime;
  const bounded=value=>limit(value,duration);
  const ready=()=>!destroyed&&duration>0&&available();
  const active=()=>!!(draft||arm);
  const setText=(node,text)=>{if(node.textContent!==text)node.textContent=text;};

  function syncMetadata(){
    duration=Number.isFinite(track.duration)?track.duration:0;
    range.max=duration||1;
    range.disabled=!duration;
    range.removeAttribute('aria-valuetext');
    line.classList.toggle('long-track',duration>=600);
    setText(total,' / '+(duration?fmt(duration):'—:—'));
    readBuffer();
    sync();
  }
  function readBuffer(){
    // Реальная загруженная часть не обязана доходить до указателя.
    buffer=0;
    const parts=video.buffered,t=video.currentTime;
    for(let i=0;i<parts.length;i++){
      if(parts.start(i)<=t&&parts.end(i)>=t){
        buffer=parts.end(i)+(track.offset||0);
        break;
      }
    }
    line.style.setProperty('--loaded',duration?limit(buffer/duration,1):0);
  }
  function paint(value){
    shown=bounded(value);
    const at=duration?shown/duration:0;
    line.style.setProperty('--cursor',at);
    // Шаг известен сразу. Во время короткого доезда бегунка обе подписи
    // уже показывают цель, а не перебирают промежуточные секунды.
    const target=draft?.value??shown,time=fmt(target,duration>=3600);
    range.value=target;
    if(clock.textContent!==time||!range.hasAttribute('aria-valuetext')){
      setText(clock,time);
      range.setAttribute('aria-valuetext',time+' из '+fmt(duration));
    }
    if(!draft&&!echo)return;
    setText(targetTime,time);
    if(!draft)return;
    setText(offset,seekOffset(target,draft.origin,duration));
  }
  function advance(now){
    const d=draft;
    if(!d)return sourcePosition();
    if(d.direct)return d.value;
    const elapsed=Math.max(0,now-d.start);
    if(d.held&&d.dir&&elapsed+d.lead>=HOLD){
      d.value=bounded(d.step+d.dir*travel(elapsed+d.lead,duration));
      if(!d.button&&!d.scrubbing){
        d.scrubbing=true;root.classList.add('scrubbing-line');
      }
    }
    if(reduced.matches||elapsed>=MOVE)return d.value;
    const u=elapsed/MOVE;
    return d.from+(d.value-d.from)*(1-(1-u)**3);
  }
  function frame(){
    animation=0;
    if(destroyed||document.hidden||root.classList.contains('controls-hidden')||root.closest('[inert]'))return;
    const now=performance.now();
    paint(advance(now));
    if(!draft){
      if(!video.paused&&video.readyState>=3)sync();
      return;
    }
    const tween=!reduced.matches&&now-draft.start<MOVE;
    const towardEnd=draft.dir>0?duration:0;
    if(!draft.direct&&(tween||draft.held&&draft.dir&&draft.value!==towardEnd))sync();
  }
  function sync(){
    if(!animation&&!destroyed)animation=requestAnimationFrame(frame);
  }

  // Пока декодер занят, запоминаем лишь новую конечную позицию. Она же
  // становится базой следующего шага, даже если старый seek ещё не завершён.
  function apply(value){
    if(Math.abs(sourcePosition()-value)<.001)return;
    if(inFlight!==null){queued=value;return;}
    inFlight=value;
    track.currentTime=value;
  }
  function onSeeked(){
    if(video.seeking)return;
    const next=queued;
    inFlight=null;queued=null;
    if(next!==null)apply(next);
    readBuffer();sync();
  }

  function disarm(){
    clearTimeout(arm?.timer);arm=null;
  }
  function dismiss(){
    clearTimeout(tipTimer);echo=null;
    line.classList.remove('show-target');
  }
  function finish(commit,feedback=false){
    disarm();
    clearTimeout(commitTimer);
    const done=draft;
    draft=null;
    root.classList.remove('scrubbing-line');
    if(done){
      if(done.button)done.button.classList.remove('is-stepping');
      if(done.control?.hasPointerCapture(done.pointer))done.control.releasePointerCapture(done.pointer);
      const undone=done.groupable&&Math.abs(done.value-done.base)<.001;
      if(commit&&!undone)apply(done.value);
    }
    if(feedback&&done){
      echo={origin:done.origin,value:done.value,relative:done.groupable};
      tipTimer=setTimeout(dismiss,ECHO);
    }else dismiss();
    sync();
    idle();
  }
  // Короткие подтверждённые нажатия не теряются при переходе к другой кнопке.
  function interrupt(){
    if(active())finish(!!draft&&!draft.held);
    else dismiss();
  }
  function start({dir=0,value,button=null,key=null,pointer=null,control=null,x=null,lead=0}){
    if(!ready())return;
    const now=performance.now();
    clearTimeout(commitTimer);clearTimeout(tipTimer);disarm();
    // Пока подсказка видна, следующая стрелка продолжает серию от
    // последней цели, даже если видео уже успело немного продвинуться.
    const carry=dir&&echo?.relative?echo:null;
    const base=draft?.value??carry?.value??sourcePosition();
    const origin=draft?.origin??carry?.origin??base,from=draft||carry?shown:base;
    echo=null;
    const step=bounded(dir?base+dir*STEP:value);
    // При развороте на ходу новое направление уже распознано. Вновь
    // разгоняемся от малой скорости без второй паузы для распознавания.
    if(dir&&draft?.held&&draft.dir===-dir&&now-draft.start+draft.lead>=HOLD)lead=HOLD;
    if(draft?.button!==button)draft?.button?.classList.remove('is-stepping');
    draft={dir,button,key,pointer,control,x,origin,from,step,value:step,base:draft?.base??base,
      start:now,lead,direct:false,held:true};
    button?.classList.add('is-stepping');
    reveal();
    if(button)root.classList.remove('scrubbing-line');
    line.style.setProperty('--origin',bounded(origin)/duration);
    paint(advance(now));
    line.classList.add('show-target');
    sync();
  }
  function release(){
    if(!draft?.held)return;
    const d=draft;
    const elapsed=performance.now()-d.start;
    d.held=false;
    d.groupable=!!d.dir&&elapsed+d.lead<HOLD;
    // После разворота не трогаем декодер ради сдвига на долю секунды.
    // Точную позицию пальца и попадание в начало или конец сохраняем.
    if(video.paused&&d.dir&&d.value>0&&d.value<duration&&Math.abs(d.value-d.base)<.2)d.value=d.base;
    d.button?.classList.remove('is-stepping');
    // Близкие нажатия складываются. Перетаскивание и разгон фиксируем
    // сразу, у короткого перехода даём закончиться только самому движению.
    const delay=d.groupable?GROUP:d.direct||reduced.matches?0:MOVE-elapsed;
    const commit=()=>{
      if(draft!==d)return;
      paint(d.value);finish(true,true);
    };
    if(delay>0)commitTimer=setTimeout(commit,delay);
    else commit();
  }
  function nudge(dir){
    if(!ready())return;
    start({dir});release();
  }
  function keydown(event){
    if(!ready())return;
    const code=event.key,el=document.activeElement;
    const arrow=keys.includes(code);
    const skip=okKeys.includes(code)&&el?.matches(skipButton);
    const onTrack=el===range||el===root;
    if((arrow&&onTrack)||skip){
      event.preventDefault();event.stopImmediatePropagation();
      if(event.repeat||draft?.key===code&&draft.held||draft?.pointer!=null&&draft.held)return;
      if(el===root){reveal();range.focus({preventScroll:true});}
      start({dir:skip?direction(el):code==='ArrowLeft'?-1:1,key:code,button:skip?el:null});
      return;
    }
    if(arm&&event.repeat&&arm.code===code){
      event.preventDefault();event.stopImmediatePropagation();return;
    }
    const back=['Escape','BrowserBack','Backspace'].includes(code);
    if(back||okKeys.includes(code)&&el?.matches(leaveButton)){
      if(back&&draft?.held){event.preventDefault();event.stopImmediatePropagation();}
      deactivate();return;
    }
    interrupt();
  }
  // На видимых круглых кнопках короткая стрелка передвигает фокус.
  // Если продолжать держать её, можно мотать прямо из центра экрана.
  function armArrow(code,button){
    if(!ready()||!button?.matches(skipButton))return;
    disarm();
    arm={code,button,timer:setTimeout(()=>{
      if(!ready()||document.activeElement!==button){disarm();idle();return;}
      disarm();range.focus({preventScroll:true});
      start({dir:direction(button),key:code,lead:HOLD});
    },HOLD)};
  }
  function keyup(event){
    if(arm?.code===event.key){disarm();idle();}
    if(!draft?.held||draft.key!==event.key)return;
    event.preventDefault();event.stopImmediatePropagation();
    release();
  }
  function focusout(event){
    if((arm&&arm.button===event.target)||(draft?.held&&draft.key))interrupt();
  }

  // Сама линия и весь прозрачный слой ввода имеют одну систему координат.
  // Не отдаём браузеру параллельную перемотку на каждый input / pointermove.
  function timeAt(x,rect){
    return bounded((x-rect.left)*duration/rect.width);
  }
  function down(event){
    if(!ready()||!event.isPrimary||event.button!==0)return;
    const control=event.target.closest('#timeline,'+skipButton);
    if(!control){
      if(event.target.closest(leaveButton))deactivate();
      else if(arm||draft?.held||event.target.closest('button'))interrupt();
      return;
    }
    event.preventDefault();
    if(draft?.held)interrupt();
    const focusTarget=root.classList.contains('handheld-player')?root:control;
    focusTarget.focus({preventScroll:true});
    control.setPointerCapture(event.pointerId);
    const args={pointer:event.pointerId,control,x:event.clientX};
    if(control===range){
      const rect=range.getBoundingClientRect();
      start({...args,value:timeAt(event.clientX,rect)});
      draft.rect=rect;
    }else start({...args,dir:direction(control),button:control});
  }
  function drag(event){
    if(!draft?.held||draft.pointer!==event.pointerId||!draft.rect)return;
    if(!draft.direct&&Math.abs(event.clientX-draft.x)<2)return;
    if(!draft.direct)root.classList.add('scrubbing-line');
    draft.direct=true;
    draft.value=timeAt(event.clientX,draft.rect);
    sync();
  }
  function up(event){
    if(!draft?.held||draft.pointer!==event.pointerId)return;
    drag(event);
    release();
  }
  function lost(event){
    if(draft?.held&&draft.pointer===event.pointerId)interrupt();
  }
  function deactivate(){
    if(arm||draft)finish(false);
    else dismiss();
  }
  function resetSource(){
    inFlight=null;queued=null;
    deactivate();
    syncMetadata();
  }
  function dispose(){
    destroyed=true;
    listeners.abort();
    disarm();dismiss();clearTimeout(commitTimer);
    cancelAnimationFrame(animation);
    draft=null;queued=null;inFlight=null;
  }
  listen(root,'pointerdown',down);
  listen(root,'pointermove',drag);
  listen(root,'pointerup',up);
  listen(root,'lostpointercapture',lost);
  listen(root,'pointercancel',lost);
  listen(root,'contextmenu',event=>{
    if(event.target.closest('#timeline,'+skipButton))event.preventDefault();
  });
  listen(root,'focusout',focusout);
  listen(window,'keyup',keyup,{capture:true});
  listen(window,'blur',deactivate);
  listen(range,'input',()=>{
    if(!ready()||draft?.held)return;
    start({value:Number(range.value)});release();
  });
  listen(video,'emptied',resetSource);
  listen(video,'error',resetSource);
  listen(video,'seeked',onSeeked);
  listen(video,'progress',readBuffer);
  for(const event of ['durationchange','loadedmetadata'])listen(video,event,syncMetadata);
  for(const event of ['playing','pause','timeupdate','ended'])listen(video,event,sync);
  syncMetadata();
  return {active,keydown,armArrow,nudge,sync,interrupt,deactivate,dispose};
}
window.AniStarSeek=Object.freeze({attach});
})();
