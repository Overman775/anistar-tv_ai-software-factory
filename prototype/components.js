// Справочник использует только общие компоненты и стили. Сценарии живут в index.html.
(() => {
'use strict';
const {brand,icon,iconCatalog,button,choice,mediaCard,genreCard,episodeTile,onCardHover,searchField,loginField,togglePasswordVisibility,playerControl,seekControl,seekStep,formatTime,seekOffset,seekLine}=window.AniStarUI;
const $=s=>document.querySelector(s);
const main=$('#main'),nav=$('#kit-nav'),picker=$('#kit-picker'),title=$('#kit-title');
const mobile=matchMedia('(max-width:1023px)');
const heading=(name,info='')=>`<h2>${name}<span>${info}</span></h2>`;
const number=n=>Number(n).toLocaleString('ru',{maximumFractionDigits:1});
const token=name=>getComputedStyle(main).getPropertyValue('--'+name).trim();
const rows=items=>`<dl>${items.map(([name,v])=>`<div><dt>${name}</dt><dd>${v}</dd></div>`).join('')}</dl>`;

function palette(){
  const groups=[
    ['Акцент и текст',[['ink-accent','Акцент'],['ink-primary','Основной текст'],['ink-secondary','Вторичный текст'],['ink-error','Ошибка']]],
    ['Поверхности',[['surface-base','Фон'],['surface-raised','Панель'],['surface-muted','Нейтральная'],['surface-selected','Выбранная']]],
    ['Полупрозрачные слои',[['surface-edge','Внутренний кант'],['overlay-normal','Подложка'],['overlay-active','Подложка в фокусе'],['overlay-caption','Подсказка']]]
  ];
  main.innerHTML='<i hidden></i>';
  const probe=main.querySelector('i');
  function color([name,role]){
    probe.style.backgroundColor=`var(--${name})`;
    const value=getComputedStyle(probe).backgroundColor;
    const [r,g,b,a=1]=value.match(/[\d.]+/g).map(Number);
    const hex=[r,g,b].map(n=>n.toString(16).padStart(2,'0')).join('').toUpperCase();
    return `<div class="swatch"><i style="--swatch:${value}"></i>
      <strong>${role}</strong><code>#${hex}${a<1?' · '+number(parseFloat(token(name).split('/')[1])||a*100)+'%':''}</code></div>`;
  }
  main.innerHTML=groups.map(([name,list])=>`<section>${heading(name)}<div class="colors">${list.map(color).join('')}</div></section>`).join('');
}

function type(){
  const group=(name,items)=>`<section>${heading(name)}${items.map(([role,label])=>
    `<div class="type-row"><span style="font:var(--type-${role})">${label}</span><code></code></div>`
  ).join('')}</section>`;
  main.innerHTML=`<div class="font-head">${heading('Manrope','Кегль / интерлиньяж в px · вес')}
    <div class="weights">${[400,500,600,700,800].map(w=>`<span><b style="font-weight:${w}">Аа</b> ${w}</span>`).join('')}</div></div>
    <div class="type-scale">
      ${group('Заголовки',[['display','Акцентный'],['heading-l','Заголовок L'],['heading-m','Заголовок M'],['heading-s','Заголовок S'],['title','Подзаголовок']])}
      <div>${group('Основной текст',[['body-l','Текст L'],['body-m','Текст M'],['body-s','Текст S']])}
      ${group('Метки',[['label-l','Метка L'],['label-m','Метка M'],['label-s','Метка S']])}</div>
    </div>`;
  for(const span of main.querySelectorAll('.type-row span')){
    const s=getComputedStyle(span);
    span.nextElementSibling.textContent=`${parseFloat(s.fontSize)} / ${Math.round(parseFloat(s.lineHeight))} · ${s.fontWeight}`;
  }
}

function geometry(){
  const measure=document.createElement('i');
  measure.className='base-dimensions';
  measure.style.cssText='position:absolute;visibility:hidden';
  main.append(measure);
  const px=name=>{
    measure.style.width='var(--'+name+')';
    return number(parseFloat(getComputedStyle(measure).width))+' px';
  };
  const set=(prefix,keys)=>rows(keys.map(k=>[k.toUpperCase(),px(prefix+'-'+k)]));
  const gain=key=>'+'+number((Number(token(key))-1)*100)+' %';
  main.innerHTML=`<div class="geometry base-dimensions"><section>${heading('Отступы','Шаг 4 px')}
    <div class="scale">${[1,2,3,4,5,6,8,12,16].map(n=>`<div><code>${px('space-'+n)}</code><i style="width:var(--space-${n})"></i></div>`).join('')}</div></section>
    <section>${heading('Скругление')}
    <div class="radii">${['s','m','l'].map(k=>`<div><i style="border-radius:var(--radius-${k})"></i>${k.toUpperCase()} · ${px('radius-'+k)}</div>`).join('')}<div><i style="border-radius:var(--radius-pill);height:32px;width:58px;margin-block:10px calc(10px + 1em)"></i>Капсула</div></div>
    ${heading('Высота элемента')}${set('control',['s','m','l','xl','xxl'])}</section>
    <section>${heading('Фокус','Рамка / зазор')}
    <div class="contour" aria-hidden="true"><i>S</i><i>M</i></div>
    ${rows([['Контур S',px('focus-width')+' / '+px('focus-gap')],['Контур M',px('focus-wide')+' / '+px('focus-air')],['Вертикальная форма',gain('scale-poster')],['Широкая форма',gain('scale-wide')],['Вход',token('time-in').replace('ms',' мс')],['Выход',token('time-out').replace('ms',' мс')]])}</section></div>`;
}

function icons(){
  const glyphs=iconCatalog().sort((a,b)=>a.name.localeCompare(b.name));
  const sizes=['xs','s','m','l','xl'].map(k=>`<span style="--glyph-size:var(--icon-${k})">${icon('star')}<span></span></span>`).join('');
  main.innerHTML=`<div class="font-head">${heading('Lucide','Сетка 24 × 24 · толщина 2')}<div class="icon-sizes" aria-label="Размеры в пикселях">${sizes}</div></div>`+
    `<ul class="glyphs">${glyphs.map(({name,keys})=>`<li>${icon(keys[0])}<span>${name}</span></li>`).join('')}</ul>`;
  for(const glyph of main.querySelectorAll('.icon-sizes svg'))glyph.nextElementSibling.textContent=Math.round(glyph.getBoundingClientRect().width);
}


function buttons(){
  const states=[['rest','Обычная'],['over','Наведение'],['focused','Фокус'],['selected','Выбор в списке'],['busy','Загрузка'],['off','Недоступна']];
  const sample=([mode,label])=>`<div class="kit-state-item"><span>${label}</span><div class="detail-actions">
    ${mode==='selected'?choice('sample','По дате',true,'active','chosen'):button(mode,mode==='busy'?'Загрузка…':'Подробнее',mode==='busy'?'loading':'chevron-right','btn detail-more',
      `data-state="${mode}" tabindex="-1" ${mode==='off'?'disabled':''}${mode==='busy'?' aria-busy="true"':''}`)}</div></div>`;
  main.innerHTML=`<section>${heading('Варианты')}
    <div class="kit-actions detail-page">
      <div><span>Основная</span>${button('continue','Смотреть','play','btn primary')}</div>
      <div><span>Дополнительная</span><div class="detail-actions detail-favorite-slot">${button('toggle','В избранное','heartPlus','btn save-title','aria-pressed="false"')}</div></div>
      <div><span>Фильтр</span><div class="detail-information">${button('genre','Фэнтези','','btn metadata-chip','aria-pressed="false"')}</div></div>
      <div><span>Опасное действие</span>${button('remove','Убрать','heartMinus','btn danger')}</div>
    </div></section>
    <section>${heading('Состояния')}<div class="kit-button-states detail-page" inert>${states.map(sample).join('')}</div></section>`;
  main.querySelectorAll('[aria-pressed]').forEach(b=>b.onclick=()=>{
    const on=b.getAttribute('aria-pressed')!=='true';
    b.setAttribute('aria-pressed',String(on));
    if(b.dataset.action==='toggle')b.innerHTML=icon(on?'heart':'heartPlus')+'<span>'+(on?'В избранном':'В избранное')+'</span>';
  });
}

function fields(){
  const text=(label,markup)=>`<section>${heading(label)}<div class="tv-login"><div class="login-form">${markup}</div></div></section>`;
  main.innerHTML=`<div class="field-list">
    ${text('Обычное',loginField())}${text('Скрытое значение',loginField(true))}
    ${text('Ошибка',loginField(false,'invalid'))}
    <section>${heading('С очисткой')}<label for="search-query" class="kit-label">Поиск</label><div class="search-page"><div class="search-form">${searchField('Фрирен')}</div></div></section></div>`;
  $('#password').value='Пример';
  $('.password-visibility').onclick=togglePasswordVisibility;
  const field=$('#invalid'),query=$('#search-query'),clear=$('.search-icon-button');
  field.oninput=()=>{
    const empty=!field.value.trim();
    field.setAttribute('aria-invalid',String(empty));$('#invalid-error').textContent=empty?'Введите логин.':'';
  };
  field.oninput();
  query.oninput=()=>clear.disabled=!query.value;
  clear.onclick=()=>{query.value='';query.oninput();query.focus()};
}

function cards(){
  const poster=(id,title,rating,saved=false)=>mediaCard({id,title,rating,saved,image:'assets/'+id+'.jpg',focusKey:id});
  const landscape=([name,file],i)=>genreCard({name,image:'assets/genres/'+file+'.jpg',width:219,height:92},i);
  const tiles=[7,6,5,4].map(n=>episodeTile({id:n===4?'sample':'site-11072'},n,{picker:true,current:n===6,seen:n===5})).join('');
  main.innerHTML=`<div class="kit-samples">
    <section>${heading('Постер','2 ∶ 3')}<div class="search-start"><div class="poster-grid">
      ${poster('site-11072','О моём перерождении в меч 2 сезон',9)}${poster('site-10989','Сюнмао Ли',8.8,true)}</div></div></section>
    <section>${heading('Жанр','219 ∶ 92')}<div class="genre-card-grid">${[['Драма','drama'],['Киберпанк','kiberpank']].map(landscape).join('')}</div></section>
    <section>${heading('Серия','16 ∶ 9')}<div class="episode-card-grid">${tiles}</div></section>
  </div><div class="legend">${icon('heart')} В избранном ${icon('nowPlaying')} Текущая ${icon('check')} Просмотрена</div>`;
}

function player(){
  const tool=(action,label,glyph,cls)=>button(action,label,glyph,'btn player-frame '+cls,'aria-label="'+label+'"');
  main.innerHTML=`<div class="tv-player"><div class="player-chrome">
    <section>${heading('Управление')}<div class="mobile-player-center">
      ${seekControl('rewind')}${playerControl('toggle','Воспроизвести','play','aria-pressed="false"')}
      ${seekControl('forward')}</div></section>
    <section>${heading('Дополнительные действия')}<div class="player-top" inert>
      ${playerControl('back','Назад','back')}${tool('episodes','Серии','episodeList','episodes-control')}
      ${tool('quality','720p','playerSettings','player-quality')}</div></section>
    <section>${heading('Шкала','Позиция и сдвиг')}<div class="track">${seekLine()}</div></section>
  </div></div>`;
  const track=$('.seek-line'),range=$('#timeline'),play=$('[data-action=toggle]');
  const duration=24*60,origin=6*60;
  track.classList.add('show-target');
  track.style.setProperty('--origin',origin/duration);track.style.setProperty('--loaded',.78);
  Object.assign(range,{max:duration,value:11*60,disabled:false,step:seekStep});
  range.oninput=()=>{
    const t=Number(range.value),time=formatTime(t);
    track.style.setProperty('--cursor',t/duration);
    range.setAttribute('aria-valuetext',time+' из '+formatTime(duration));
    $('.seek-time').textContent=time;$('.seek-offset').textContent=seekOffset(t,origin,duration);
  };
  range.oninput();
  for(const [action,delta] of [['rewind',-seekStep],['forward',seekStep]]){
    $('[data-action="'+action+'"]').onclick=()=>{range.value=Number(range.value)+delta;range.oninput()};
  }
  play.onclick=()=>{
    const on=play.getAttribute('aria-pressed')!=='true';
    play.setAttribute('aria-pressed',String(on));play.innerHTML=icon(on?'pause':'play');
    play.setAttribute('aria-label',play.title=on?'Пауза':'Воспроизвести');
  };
}


const pages={palette,type,geometry,icons,buttons,fields,cards,player};
$('#kit-logo').innerHTML=brand();
$('#kit-open').insertAdjacentHTML('beforeend',icon('arrow'));
picker.insertAdjacentHTML('beforeend',icon('arrow'));
function menu(open){
  document.body.classList.toggle('kit-menu-open',open);picker.setAttribute('aria-expanded',String(open));
}
function adapt(){
  main.querySelector('.tv-player')?.classList.toggle('handheld-player',mobile.matches);
}
function show(){
  const link=[...nav.querySelectorAll('a')].find(a=>a.hash===location.hash)||nav.querySelector('a');
  const key=link.hash.slice(1);
  menu(false);
  nav.querySelector('[aria-current]')?.removeAttribute('aria-current');
  link.setAttribute('aria-current','page');
  title.textContent=link.textContent;document.title=link.textContent+' · AniStar TV';
  document.body.classList.toggle('shell',key!=='player');
  main.dataset.page=key;main.className=key==='buttons'?'detail-main':'';
  $('#kit-open').href=key==='player'?'index.html?demo=seek&minutes=24':'index.html';
  pages[key]();adapt();$('.kit-content').scrollTop=0;
}
picker.onclick=()=>menu(picker.getAttribute('aria-expanded')!=='true');
nav.onclick=e=>{if(e.target.closest('a')){menu(false);if(!picker.offsetWidth)return;title.focus()}};
document.addEventListener('click',e=>{if(!e.target.closest('.kit-rail'))menu(false)});
document.addEventListener('keydown',e=>{
  if(e.key==='Escape'&&picker.getAttribute('aria-expanded')==='true'){menu(false);picker.focus()}
  if(nav.contains(e.target)&&['ArrowDown','ArrowUp'].includes(e.key)){
    const links=[...nav.querySelectorAll('a')];
    links[links.indexOf(e.target)+(e.key==='ArrowUp'?-1:1)]?.focus();e.preventDefault();
  }
});
onCardHover(main,tile=>tile.focus({preventScroll:true}));
mobile.addEventListener('change',adapt);
window.addEventListener('hashchange',show);
show();
})();
