(() => {
'use strict';
const $=s=>document.querySelector(s);
const data=[
{id:'frieren',title:'Провожающая в последний путь Фрирен',year:2023,episodes:28,genre:['Фэнтези','Приключения','Драма'],h:318,desc:'После победы над королём демонов эльфийская волшебница Фрирен отправляется в новое путешествие. Для неё прошли лишь мгновения, а для её спутников — целая жизнь. Теперь ей предстоит понять людей и ценность времени рядом с ними.'},
{id:'jujutsu',title:'Магическая битва',year:2020,episodes:24,genre:['Экшен','Сверхъестественное'],h:318,desc:'Юдзи Итадори оказывается в мире проклятий и становится учеником Токийского магического колледжа. Вместе с новыми друзьями он учится защищать людей от невидимых угроз.'},
{id:'demon',title:'Клинок, рассекающий демонов',year:2019,episodes:26,genre:['Экшен','Фэнтези'],h:314,desc:'Тандзиро отправляется на поиски способа вернуть своей сестре Нэдзуко человеческий облик. Его путь лежит через мир охотников на демонов.'},
{id:'chainsaw',title:'Человек-бензопила',year:2022,episodes:12,genre:['Экшен','Сверхъестественное'],h:319,desc:'Дэндзи мечтает о простой жизни, но договор с демоном-бензопилой Почитой меняет его судьбу. Теперь он работает в особом подразделении охотников на демонов.'},
{id:'attack',title:'Атака титанов',year:2013,episodes:25,genre:['Экшен','Драма'],h:350,desc:'Остатки человечества укрываются за огромными стенами. Когда привычная жизнь рушится, Эрен Йегер и его друзья решают узнать, что скрывается за ними.'},
{id:'spy',title:'Семья шпиона',year:2022,episodes:12,genre:['Комедия','Экшен'],h:320,desc:'Для секретной миссии шпиону Лойду Форджеру нужна семья. Он ещё не знает, что его новая дочь читает мысли, а жена скрывает собственную тайну.'}
];
// Локальная карточка связанного сезона: доступна через порядок просмотра,
// не добавляется в главную выдачу. Данные и постер взяты со страницы /10686-.html.
const relatedTitles=[{id:'frieren2',sourceId:'10686',title:'Провожающая в последний путь Фрирен 2 сезон',year:2026,episodes:10,genre:['Приключения','Сёнен','Фэнтези','Драма'],w:400,h:572,desc:'Продолжение путешествия Фрирен и её спутников.',rating:8.9,director:'Китагава Томоя',voiceover:'Русская озвучка',seriesInfo:'(10 эп.), 25 мин.'},...(window.ANISTAR_CATALOG_SNAPSHOT.relatedTitles||[])];
// Дополнительные реальные тайтлы: локальный снимок каталога, подключённый до app.js.
// Curate the demo without editing the captured site response.
const catalogPages=window.ANISTAR_CATALOG_SNAPSHOT.pages.map(page=>({
  ...page,items:page.items.filter(a=>!a.categories?.includes('Хентай'))
}));
const siteCatalogItems=catalogPages.flatMap(page=>page.items);
// Общая разметка приложения и живых примеров в components.html.
const {icon,esc,brand,button,choice,playerControl,seekControl,seekStep,seekLine,searchField,loginField,togglePasswordVisibility,releaseLine,releaseNotice,displayTitle,mediaCard,favoriteRibbon,genreCard,episodeTile,onCardHover}=window.AniStarUI;
const read=(k,d)=>{try{return JSON.parse(localStorage.getItem(k))??d}catch{return d}};
let fav=new Set(),watched=new Set();
function saveFavorites(){
  if(!nativeAccount())return;
  try{localStorage.setItem('anistar-native-favorites:'+nativeState.user,JSON.stringify([...fav]));}catch{}
}
let route={name:'home'},history=[],playing=false,quality='HD',toastTimer,lastContent='card-site-11072',returnFromSheet=null,held=null;
const app=$('#app');
// Локальные сценарии прототипа. Интерфейс проектируем для следующей версии приложения.
// Данные, статусы входа и просмотра имитируются. Технические логи скрыты.
const nativeState={detailCache:new Set(),detailStatus:'ready',debugTools:false,access:read('anistar-native-access',null)==='account'?'account':null,user:read('anistar-native-user',''),destination:'home',loginReturn:null,loginDestination:null,startupStage:'site',events:[],logOpen:false,refreshing:false};
function nativeAccount(){return nativeState.access==='account';}
function nativeHistoryKey(){return 'anistar-search-history-v2:'+(nativeAccount()?'account:'+nativeState.user:'guest');}
function nativeLoadHistory(){
  const entries=read(nativeHistoryKey(),[]),same=s=>s.trim().toLocaleLowerCase('ru').replace(/ё/g,'е'),seen=new Set();
  recentSearches=Array.isArray(entries)?entries.filter(x=>{if(typeof x!=='string'||!x.trim()||[...x].length>120||seen.has(same(x)))return false;seen.add(same(x));return true;}).map(x=>x.trim()).slice(0,8):[];
}
function nativeLog(message){nativeState.events.push(new Date().toLocaleTimeString('ru-RU')+'  INFO  '+message);nativeState.events=nativeState.events.slice(-200);}
function entryArt(){
  const records=catalogPages.flatMap(page=>page.items);
  const columns=[[3,0,4,6],[5,1,2,8],[10,7,11,13]];
  return `<div class="entry-art" aria-hidden="true"><div class="entry-posters">${columns.map(column=>
    `<div>${column.map(i=>records[i]).filter(Boolean).map(a=>
      `<img src="assets/${esc(a.id)}.jpg" width="${a.w}" height="${a.h}" alt="">`).join('')}</div>`
  ).join('')}</div></div>`;
}
function nativeIntro(){
  return `<main class="native-intro" tabindex="-1">${entryArt()}<section class="native-intro-brand">${brand()}</section>
    <section class="native-intro-actions"><h1>Что будем смотреть?</h1>
    <p>Войдите, чтобы сохранять аниме в избранном и отмечать просмотренные серии.</p>
    <div class="od-stack">${button('sign-in','Войти в аккаунт','','btn primary','data-focus="intro-sign-in"')}${button('enter-guest','Смотреть без входа','','btn','data-focus="intro-guest"')}</div></section></main>`;
}
function nativeStartup(){
  if(nativeState.startupError)return `<main class="native-startup"><img src="assets/anistar-logo.png" width="1254" height="1254" alt=""><div class="catalog-feedback" role="alert"><h1>${nativeState.startupStage==='site'?'Не удалось подключиться к AniStar':'Не удалось проверить сессию'}</h1><p>${esc(nativeState.startupError)}</p>${button('startup-retry','Попробовать снова','refresh','btn primary')}</div></main>`;
  return `<main class="native-startup" tabindex="-1" data-focus="startup-surface"><img src="assets/anistar-logo.png" width="1254" height="1254" alt=""><h1>AniStar TV</h1><span class="native-spinner" aria-hidden="true">${icon('loading')}</span><p role="status">${nativeState.startupStage==='site'?'Проверяем доступность AniStar…':'Проверяем сохранённую сессию…'}</p></main>`;
}
function nativeBeginStartup(){
  // StartupScreen checks are fixtures, not real mirror/network/session verification.
  if(nativeState.startupBusy)return;
  nativeState.startupBusy=true;nativeState.startupError=null;
  route={name:'startup'};nativeState.startupStage='site';render();
  setTimeout(()=>{
    if(route.name!=='startup'){nativeState.startupBusy=false;return;}
    if(nativeState.failStartup){nativeState.startupBusy=false;nativeState.startupError='Проверьте подключение и попробуйте снова.';render('startup-retry');return;}
    nativeState.startupStage='session';render();
    setTimeout(()=>{nativeState.startupBusy=false;if(route.name!=='startup')return;route={name:nativeState.access?'home':'intro'};nativeLoadHistory();if(nativeAccount()){fav=new Set(read('anistar-native-favorites:'+nativeState.user,['frieren','spy']));watched=new Set(read('anistar-native-viewing:'+nativeState.user,[]));}render();nativeLog('Приложение готово');},450);
  },450);
}
function requestNativeLogin(destination=null){
  nativeState.loginDestination=destination;
  nativeState.loginReturn={route,key:$('.overlay')?returnFromSheet:currentKey(),scroll:(route.name==='search'?$('#search-body'):$('#main'))?.scrollTop||0};
  closeSheet(false);go({name:'login'},false);
}
function cancelNativeLogin(){
  const previous=nativeState.loginReturn;nativeState.loginReturn=null;nativeState.loginDestination=null;
  route=previous?.route||{name:'intro'};
  if(route.name==='detail'&&nativeState.detailCache.has(route.id))nativeState.detailStatus='ready';
  render(previous?.key,previous?.scroll||0);
  if(route.name==='detail'&&nativeState.detailStatus==='loading')nativeLoadDetail(route.id);
}
function completeNativeAccess(access,user=''){
  const requested=nativeState.loginDestination;
  const frame=nativeState.loginReturn,previous=frame?.route;
  const resume=requested?.favorite||(previous?.name==='detail'?previous.id:null);
  // Сохраняем только публичную часть пути. Личные данные, результаты поиска,
  // запросы и состояния плеера не переносим между гостем и аккаунтом.
  const renewed=frame?.key==='session-login';
  const keepPublic=access==='account'&&(nativeState.access==='guest'||renewed)&&
    !!frame&&[...history,frame].every(h=>['home','genres','browse','detail'].includes(h.route.name));
  const section=keepPublic&&nativeState.destination==='genres'?'genres':'home';
  const trail=keepPublic?history:[];
  const offsets=nativeState.rootScroll||{};
  nativeState.rootScroll=keepPublic?{home:offsets.home,genres:offsets.genres}:{};
  nativeState.detailCache.clear();
  nativeState.access=access;nativeState.user=user;
  if(renewed)demoCases.delete('expired');
  // AuthController: guest lives only in this process. Never persist it as a saved session.
  // Demo account stores only a name/access marker; never credentials or server cookies.
  try{if(access==='account'){localStorage.setItem('anistar-native-access',JSON.stringify(access));localStorage.setItem('anistar-native-user',JSON.stringify(user));}else{localStorage.removeItem('anistar-native-access');localStorage.removeItem('anistar-native-user');}}catch{}
  nativeLoadHistory();nativeResetSearchContext();
  fav=new Set(access==='account'?read('anistar-native-favorites:'+user,['frieren','spy']):[]);
  watched=new Set(access==='account'?read('anistar-native-viewing:'+user,[]):[]);
  nativeState.loginReturn=null;nativeState.loginDestination=null;
  nativeState.destination=section;history=trail;route={name:section};
  for(const entry of trail){
    if(['home','genres'].includes(entry.route.name)&&entry.key)tvSectionFocus.set(entry.route.name,entry.key);
  }
  if(access==='account'&&resume&&item(resume)){
    if(keepPublic&&previous.name!=='detail'){
      history.push({...frame,key:'card-'+resume});
      if(previous.name==='home')selectedCatalogId=resume;
      if(previous.name==='browse')previous.selectedId=resume;
    }else if(!keepPublic){
      if(homeFeed.items.some(a=>a.id===resume))selectedCatalogId=resume;
      history.push({route,key:'card-'+selectedCatalogId,scroll:0});
    }
    // Само добавление всегда остаётся явным действием после успешного входа.
    route={name:'detail',id:resume,focusFavorite:!!requested?.favorite,
      firstEpisodes:previous?.firstEpisodes};
    nativeState.detailStatus='loading';render();nativeLoadDetail(resume);
  }else if(access==='account'&&requested==='favorites')activateSection('favorites');
  else if(keepPublic){
    route=previous;
    const key=isCompactUI()?'':route.name==='genres'?lastContent:
      homeSelection()?'card-'+homeSelection().id:'';
    render(key,frame.scroll);
    if(tvCatalogRoute()&&document.activeElement?.matches('.home-poster-card'))revealHomeCard(document.activeElement,true);
  }else render();
  nativeLog(access==='account'?'Вход в аккаунт выполнен':'Включён гостевой доступ');
}
function nativeSignOut(){
  nativeState.detailCache.clear();fav=new Set();watched=new Set();nativeState.loginDestination=null;
  closeSheet(false);nativeState.access=null;nativeState.user='';nativeState.loginReturn=null;
  try{localStorage.removeItem('anistar-native-access');localStorage.removeItem('anistar-native-user');}catch{}
  nativeLoadHistory();nativeResetSearchContext();history=[];route={name:'intro'};render();nativeLog('Выход из аккаунта');
}
function nativeQualitySheet(){
  const option=q=>{
    const selected=quality===q;
    return choice('set-native-quality',q==='HD'?'HD · 720p':'SD · 360p',selected,q,'quality-'+q);
  };
  sheet('Качество видео',['HD','SD'].map(option).join(''),{quality:true,showClose:true});
  returnFromSheet='quality';focus('quality-'+quality,true);
}
// Переключение разделов отменяет перенос фокуса. Уже запрошенная страница
// остаётся общей для того же поиска. Новое подтверждение, очистка и смена
// пользователя меняют поколение отдельно и не принимают старый ответ.
function leaveSearchSection(){
  searchState.advanceFrom=null;
}
async function nativeMoreSearch(retry=false){
  const state=searchState;
  if(route.name!=='search'||state.status!=='ready'||!state.hasNext||state.loadingMore||state.moreError&&!retry)return;
  const generation=state.requestId;
  const before=state.items.length;
  if(retry){
    const last=state.items.at(-1);
    if(last&&currentKey()==='search-more'){
      focus('card-'+last.id);
      state.advanceFrom=currentKey();
    }
  }
  state.loadingMore=true;state.moreError=false;
  const tail=$('.native-search-tail');
  if(tail)tail.innerHTML=tvCatalogRoute()?tvSearchTail():'<p role="status">Загружаем…</p>';
  $('.home-grid-wrap')?.setAttribute('aria-busy','true');
  await new Promise(resolve=>setTimeout(resolve,450));
  if(generation!==state.requestId)return;
  state.loadingMore=false;
  if(normalizeSearch(state.query)==='сбой страницы'&&!retry)state.moreError=true;
  else{
    state.items=state.allItems.slice(0,before+CATALOG_PAGE_SIZE);
    state.hasNext=state.items.length<state.allItems.length;
  }
  const advance=state.advanceFrom;state.advanceFrom=null;
  if(route.name!=='search')return;
  const grid=$('.search-results [data-grid]'),end=$('.native-search-tail');
  if(!grid||!end)return;
  // Append siblings. Replacing the whole section would drop focus, scroll,
  // the current IME selection and the inspector's in-progress transition.
  const more=state.items.slice(before);
  if(tvCatalogRoute())end.insertAdjacentHTML('beforebegin',more.map(homeCard).join(''));
  else grid.insertAdjacentHTML('beforeend',more.map(a=>card(a)).join(''));
  end.innerHTML=tvCatalogRoute()?tvSearchTail():mobileSearchTail();
  $('.home-grid-wrap')?.setAttribute('aria-busy','false');
  grid.classList.toggle('short-rail',!state.hasNext&&state.items.length<=6);
  if(!state.hasNext||state.moreError)$('#search-sentinel')?.remove();
  setupCatalogObserver();
  if(more.length&&advance&&currentKey()===advance&&!$('.overlay'))focus('card-'+more[0].id);
}
function mobileSearchTail(){
  if(searchState.moreError)return `<p role="alert">Не удалось загрузить следующую страницу.</p>${button('search-more','Повторить загрузку','refresh','btn')}`;
  return searchState.loadingMore?'<p role="status">Загружаем…</p>':'';
}
function nativeLogs(){
  const content=nativeState.events.join('\n');
  return `<section class="native-logs"><header class="native-log-header">${button('back','Назад','back','btn icon','data-focus="logs-back" aria-label="Назад"')}<h1>Логи</h1><div class="od-row">${button('refresh-logs','Обновить','refresh','btn icon','aria-label="Обновить логи"')}${nativeState.logOpen?button('share-logs','Поделиться логом','share','btn icon','aria-label="Поделиться логом"'):''}</div></header><div class="od-field native-log-select"><label for="log-file">Файл лога</label><select id="log-file" data-focus="log-file"><option value="">Выберите файл</option><option value="session" ${nativeState.logOpen?'selected':''}>prototype-session.log</option></select></div>${nativeState.logOpen?`<pre class="native-log-content" tabindex="0" data-focus="log-content">${esc(content||'Нет записей')}</pre><div class="native-log-scroll od-row">${button('log-top','В начало','up','btn')}${button('log-bottom','В конец','down','btn')}</div>`:`<div class="catalog-feedback">${icon('file')}<h2>${nativeState.events.length?'Выберите файл':'Создайте несколько логов'}</h2>${nativeState.events.length?'<p>Содержимое выбранного лога появится здесь.</p>':''}</div>`}</section>`;
}
async function nativeRefreshCurrent(){
  if(nativeState.refreshing||$('.overlay')||route.name==='detail'&&nativeState.detailStatus==='loading')return;
  nativeState.refreshing=true;
  const origin=route,key=currentKey(),scroll=$('#main')?.scrollTop||0;
  const node=document.createElement('div');node.className='native-refresh';node.setAttribute('role','status');node.innerHTML=icon('loading')+'<span>Обновляем…</span>';$('#main')?.prepend(node);
  await new Promise(resolve=>setTimeout(resolve,500));nativeState.refreshing=false;
  if(route!==origin)return;
  node.remove();
  if($('.overlay'))return;
  render(key,scroll);nativeLog('Содержимое обновлено');
}
document.addEventListener('keydown',e=>{
  // В сортировке горизонтальные стрелки не закрывают панель и не меняют черновик.
  if($('.overlay .browse-sort-draft')&&['ArrowLeft','ArrowRight'].includes(e.key)){
    e.preventDefault();e.stopImmediatePropagation();
  }
},true);
document.addEventListener('change',e=>{if(e.target.id==='log-file'){nativeState.logOpen=!!e.target.value;render(nativeState.logOpen?'log-content':'log-file');}});
document.addEventListener('scroll',e=>{if(route.name==='search'&&isCompactUI()&&e.target.id==='search-body'){searchState.scroll=e.target.scrollTop;if(e.target.scrollHeight-e.target.scrollTop-e.target.clientHeight<400)void nativeMoreSearch();}},{capture:true,passive:true});
let nativePull=null;
document.addEventListener('pointerdown',e=>{if(e.pointerType==='touch'&&isCompactUI()&&['home','favorites','browse','detail','genres'].includes(route.name)&&$('#main')?.scrollTop===0&&!$('.overlay'))nativePull={x:e.clientX,y:e.clientY};},{passive:true});
document.addEventListener('pointerup',e=>{if(nativePull&&e.clientY-nativePull.y>80&&Math.abs(e.clientX-nativePull.x)<50)void nativeRefreshCurrent();nativePull=null;},{passive:true});
document.addEventListener('pointercancel',()=>nativePull=null);
document.addEventListener('click',async e=>{
  const b=e.target.closest('[data-action]');if(!b||b.disabled)return;
  const action=b.dataset.action;
  const handled=['sign-in','enter-guest','cancel-login','confirm-signout','logs','description-toggle','quality','set-native-quality','refresh-episodes','search-more','refresh-logs','share-logs','log-top','log-bottom','favorite','previous','next'];
  if(!handled.includes(action))return;e.preventDefault();e.stopImmediatePropagation();
  if(action==='sign-in'){requestNativeLogin(b.dataset.id?{favorite:b.dataset.id}:null);return;}
  if(action==='enter-guest'){completeNativeAccess('guest');return;}
  if(action==='cancel-login'){cancelNativeLogin();return;}
  if(action==='confirm-signout'){nativeSignOut();return;}
  if(action==='logs'){const key=returnFromSheet||currentKey();closeSheet(false);focus(key,true);go({name:'logs'});return;}
  if(action==='description-toggle'){
    route.storyOpen=!route.storyOpen;
    const section=b.closest('.detail-description');
    section.classList.toggle('is-expanded',route.storyOpen);
    b.setAttribute('aria-expanded',String(route.storyOpen));
    b.textContent=route.storyOpen?'Свернуть':'Читать дальше';
    section.scrollIntoView({block:'start',behavior:'instant'});
    return;
  }
  if(action==='previous'||action==='next'){const n=nativeAdjacentEpisode(item(route.id),Number(route.episode),action);if(n!==null)selectPlayerEpisode(n);return;}
  if(action==='quality'){nativeQualitySheet();return;}
  if(action==='set-native-quality'){
    if(quality===b.dataset.value){closeSheet();return;}
    quality=b.dataset.value;
    closeSheet(true,()=>{
      const control=$('[data-action="quality"]');
      if(!control)return;
      control.querySelector('span').textContent=quality;
      control.setAttribute('aria-label','Качество: '+quality);
    });
    nativeLog('Выбрано качество '+quality);
    return;
  }
  if(action==='refresh-episodes'){void nativeRefreshCurrent();return;}
  if(action==='search-more'){void nativeMoreSearch(true);return;}
  if(action==='refresh-logs'){nativeLog('Журнал обновлён');render('log-file');return;}
  if(action==='log-top'||action==='log-bottom'){const content=$('.native-log-content');if(content)content.scrollTop=action==='log-top'?0:content.scrollHeight;return;}
  if(action==='share-logs'){try{if(navigator.share)await navigator.share({title:'AniStar TV — логи',text:nativeState.events.join('\n')});else if(navigator.clipboard)await navigator.clipboard.writeText(nativeState.events.join('\n'));toast(navigator.share?'':'Лог скопирован');}catch{toast('Не удалось поделиться логом.');}return;}
  if(action==='favorite')void changeFavorite(b.dataset.id,b);
},true);

// SearchScreen/SearchBloc/SearchRules now exist in Flutter. Native parity 2026-11-11.
// HTML uses local fixtures for the same states; real HTTP/auth remain in Flutter.
const searchState={draft:'',query:'',validation:'',status:'idle',items:[],allItems:[],selectedId:null,requestId:0,scroll:0,advanceFrom:null};
let recentSearches=[];
const normalizeSearch=text=>String(text).toLocaleLowerCase('ru').replace(/ё/g,'е').replace(/[^\p{L}\p{N}]+/gu,' ').trim();
function persistSearchHistory(){try{localStorage.setItem(nativeHistoryKey(),JSON.stringify(recentSearches));}catch{}}
function rememberSearch(query){const same=s=>s.trim().toLocaleLowerCase('ru').replace(/ё/g,'е');recentSearches=[query,...recentSearches.filter(x=>same(x)!==same(query))].slice(0,8);persistSearchHistory();}
async function searchCatalog(query,retry=false){
  // SearchRepository в HTML заменён локальной fixture. Сеть/POST парсер не вызываются.
  await new Promise(resolve=>setTimeout(resolve,500));
  const q=normalizeSearch(query);
  if((q==='ошибка'||q==='offline')&&!retry)throw new Error('Не удалось загрузить результаты. Попробуйте ещё раз.');
  const all=Array.from(new Map([...data,...siteCatalogItems,...relatedTitles].map(a=>[a.id,catalogRecord(a)])).values());
  if(q==='демо'||q==='demo'||q==='сбой страницы'||retry&&(q==='ошибка'||q==='offline'))return all;
  const aliases={frieren:'frieren',jujutsu:'jujutsu',demon:'demon',chainsaw:'chainsaw',attack:'attack',spy:'spy'};
  // Локальный поиск по русскому и оригинальному названию, независимо от ё/е,
  // регистра, знаков и порядка слов. Минимум 4 символа, как в SearchRules.
  const terms=q.split(/\s+/).filter(Boolean);
  if(!terms.length)return [];
  return all.filter(a=>{
    const legacyAliases=Object.entries(aliases).filter(([id])=>a.id.startsWith(id)).map(([,alias])=>alias);
    const text=normalizeSearch([a.title,a.originalTitle,...legacyAliases].filter(Boolean).join(' '));
    return terms.every(term=>text.includes(term));
  });
}
function searchMessage(title,copy,action,label,ic='search'){
  return `<div class="search-feedback catalog-feedback od-stack">${icon(ic)}<h2>${esc(title)}</h2>${copy?`<p>${esc(copy)}</p>`:''}${action?`<div class="catalog-feedback-actions od-cluster">${button(action,label,action==='search-retry'?'refresh':'search','btn')}</div>`:''}</div>`;
}
function searchBody(){
  if(searchState.status==='loading'&&tvCatalogRoute())return loadingCatalogStage('Ищем аниме…');
  if(searchState.status==='loading')return `<p class="search-status" role="status">Ищем аниме…</p>${catalogSkeleton()}`;
  if(searchState.status==='error')return searchMessage('Поиск недоступен',searchState.error||'Не удалось загрузить результаты. Попробуйте ещё раз.','search-retry','Повторить','alert');
  if(searchState.status==='ready'){
    if(!searchState.items.length)return searchMessage('Ничего не найдено','Проверьте написание или попробуйте другое название.','search-edit','Изменить запрос');
    const label=`Результаты для «${searchState.query}»`;
    if(tvCatalogRoute())return tvCatalogScreen(label,'search-results');
    return `<p class="search-status" role="status">${esc(label)}</p>
      <section class="search-results home-catalog"><div class="home-grid-wrap">${grid(searchState.items)}</div></section>
      <div class="native-search-tail">${mobileSearchTail()}</div>
      ${searchState.hasNext&&!searchState.moreError?'<div id="search-sentinel" aria-hidden="true"></div>':''}`;
  }
  const tv=!isCompactUI();
  // Местная подборка для демо. В приложении берём до шести уже загруженных карточек.
  const picks=[homeFeed.items[0],item('frieren'),homeFeed.items[1],item('spy'),item('chainsaw'),item('demon')]
    .filter(Boolean).slice(0,tv&&!recentSearches.length?5:6);
  const suggestions=`<section class="search-picks"><h2>Можно посмотреть</h2><div class="od-grid poster-grid" data-grid>${picks.map(a=>card(a)).join('')}</div></section>`;
  const historyList=`<div class="search-history"><div class="search-history-heading od-row"><h2 class="od-fill">Последние запросы</h2><button type="button" class="btn" data-action="search-clear-history" data-focus="search-clear-history">${tv?'Очистить всё':'Очистить'}</button></div><div class="od-stack history-track">${recentSearches.map((q,i)=>`<div class="search-history-row od-row"><button type="button" class="search-recent od-fill" data-action="search-recent" data-index="${i}" data-focus="search-recent-${i}"><span class="${tv?'od-truncate':'od-clamp-2'}" title="${esc(q)}">${esc(q)}</span></button><button type="button" class="btn search-icon-button od-fixed" data-action="search-remove-history" data-index="${i}" data-focus="search-remove-${i}" aria-label="Удалить запрос ${esc(q)}">${icon('close')}</button></div>`).join('')}</div></div>`;
  if(!tv)return (recentSearches.length?historyList:'')+(picks.length?suggestions:'');
  return `<div class="search-start">${recentSearches.length?historyList:''}${suggestions}</div>`;
}
// SearchField / UI Kit: видимая подсказка внутри поля — placeholder.
// В пустом поле подсказка остаётся видимой и при фокусе. У поля есть отдельное доступное имя.
// Крестик внутри поля справа (Flutter suffixIcon) очищает ввод; Back — отдельная навигация.
// TV SearchFocus / для будущих ИИ: два разных режима, НЕ геометрический поиск
// ближайшей кнопки. Navigation: поле → очистка → «Найти» (и обратно).
// Если поле пустое, disabled-очистку пропускать. Вниз из формы — к результатам
// или истории; вверх из первого ряда карточек — в поле; влево из поля — в меню.
// Editing включается OK/Enter или кликом: стрелки принадлежат курсору/системной
// IME и НЕ вызывают spatial(). Back завершает ввод, сохраняя запрос; следующий
// Back переводит фокус в левое меню. Ещё Back возвращает к предыдущему экрану.
// Во Flutter: FocusNode/FocusTraversalPolicy + Shortcuts/Actions; OK вызывает
// requestKeyboard, Back сначала отдаётся IME. Не перехватывать D-pad самой IME.
// HTML readonly здесь моделирует navigation, это НЕ замена нативной ТВ-клавиатуры.
// На телефоне поле всегда редактируемо: эти перехваты только для TV-layout.
let searchEditing=false,searchInputNode=null;
function syncSearchInputMode(){
  const input=$('#search-query');
  // Resize/появление экранной клавиатуры не завершают уже начатый ввод.
  // Новый узел означает новый экран; compact всегда использует обычное поле.
  if(input!==searchInputNode||isCompactUI())searchEditing=false;
  // Keep the HTML field editable for paste/autofill as well as typing.
  // TV editing/navigation is a logical key mode, not a browser readonly lock.
  searchInputNode=input;if(input)input.readOnly=false;
}
function beginSearchEditing(){
  const input=$('#search-query');if(!input||isCompactUI())return;
  searchEditing=true;input.readOnly=false;input.focus({preventScroll:true});
}
function endSearchEditing(){
  searchEditing=false;
  const input=$('#search-query');if(input)input.readOnly=false;
}
// Пульт показывает запись целиком вместе с крестиком. Встроенный WebKit
// рисует системную полосу поверх текста, поэтому горизонтальная прокрутка своя.
document.addEventListener('focusin',event=>{
  const entry=event.target.closest('.search-start .search-history-row');
  if(entry)entry.scrollIntoView({inline:'nearest',block:'nearest',behavior:'instant'});
});
document.addEventListener('wheel',event=>{
  const track=event.target.closest('.search-start .history-track');
  if(!track||event.ctrlKey||track.scrollWidth<=track.clientWidth)return;
  const before=track.scrollLeft;
  track.scrollLeft+=(event.deltaX||event.deltaY)*(event.deltaMode===1?24:1);
  if(before!==track.scrollLeft)event.preventDefault();
},{passive:false});
function focusSearchBody(){
  if(currentKey()==='search-submit'&&focus('search-clear-history'))return;
  if(searchState.status==='ready'&&searchState.selectedId&&focus('card-'+searchState.selectedId))return;
  const target=$('#search-body [data-action="search-recent"], #search-body .anime-card, #search-body [data-action="search-retry"], #search-body [data-action="search-edit"]');
  if(target)focus(target.dataset.focus);
}
document.addEventListener('click',e=>{if(e.target.id==='search-query'&&!isCompactUI())beginSearchEditing();});
document.addEventListener('focusout',e=>{if(e.target.id==='search-query')endSearchEditing();});
document.addEventListener('keydown',e=>{
  if(route.name!=='search'||isCompactUI()||$('.overlay'))return;
  const active=document.activeElement,key=e.key,query=active?.id==='search-query';
  const consume=()=>{e.preventDefault();e.stopImmediatePropagation();cancelRemotePress();};
  // Не подтверждать промежуточный составной символ как запрос (IME/composition).
  if(query&&(e.isComposing||e.keyCode===229)){e.stopImmediatePropagation();return;}
  if(query&&searchEditing){
    if(key==='ArrowDown'){consume();endSearchEditing();focusSearchBody();return;}
    if(key==='ArrowLeft'&&!active.value){consume();endSearchEditing();focus('nav-search');return;}
    if(key==='ArrowRight'&&!active.value){consume();endSearchEditing();focus('search-submit');return;}
    if(['Escape','BrowserBack'].includes(key)){consume();endSearchEditing();return;}
    if(['Enter','Select','Accept'].includes(key)){consume();endSearchEditing();void runSearch();return;}
    // Нативное редактирование и IME получают стрелки без preventDefault.
    if(key.startsWith('Arrow'))e.stopImmediatePropagation();
    return;
  }
  if(['Escape','BrowserBack'].includes(key)||(key==='Backspace'&&!query)){
    consume();back();return; // Тот же корневой контракт, что у остальных разделов.
  }
  if(query&&['Enter','Select','Accept'].includes(key)){consume();if(active.value.trim()&&active.value.trim()!==searchState.query)void runSearch();else beginSearchEditing();return;}
  // Физическая клавиатура также может начать ввод без лишнего Enter.
  if(query&&!e.ctrlKey&&!e.metaKey&&!e.altKey&&(key.length===1||key==='Backspace')){beginSearchEditing();return;}
  if(!key.startsWith('Arrow'))return;
  const clear=$('[data-action="search-clear"]');
  if(active?.closest('#search-form')){
    consume();const current=active.dataset.focus;
    if(key==='ArrowDown'){focusSearchBody();return;}
    if(key==='ArrowUp'){if(!query)focus('search-query');return;}
    if(key==='ArrowLeft')focus(current==='search-query'?'nav-search':current==='search-clear'?'search-query':clear&&!clear.disabled?'search-clear':'search-query');
    if(key==='ArrowRight'&&current!=='search-submit')focus(query&&clear&&!clear.disabled?'search-clear':'search-submit');
    return;
  }
  // У истории два горизонтальных уровня действий. По вертикали выбираем
  // ближайший постер, пропуская элементы за пределами прокрученного ряда.
  const row=active?.closest('.search-history-row');
  const picks=$('.search-start .search-picks');
  const nearestVisible=selector=>{
    const r=active.getBoundingClientRect(),x=r.x+r.width/2;
    const bounds=$('#search-body').getBoundingClientRect();
    const candidates=[...document.querySelectorAll(selector)].map(el=>{
      const box=el.getBoundingClientRect(),center=box.x+box.width/2;
      return {el,center,d:Math.abs(center-x)};
    }).filter(item=>item.center>=bounds.left&&item.center<=bounds.right);
    const target=candidates.sort((a,b)=>a.d-b.d)[0]?.el;
    return target&&focus(target.dataset.focus);
  };
  if(active?.dataset.focus==='search-clear-history'){
    consume();
    if(key==='ArrowUp')focus('search-submit');
    if(key==='ArrowLeft'||key==='ArrowDown')nearestVisible('.history-track .search-recent')||focus('search-recent-0');
    return;
  }
  if(row){
    consume();
    const i=Number(active.dataset.index),remove=active.dataset.action==='search-remove-history';
    if(key==='ArrowLeft')focus(remove?'search-recent-'+i:i?'search-remove-'+(i-1):'nav-search');
    if(key==='ArrowRight')focus(!remove?'search-remove-'+i:i+1<recentSearches.length?'search-recent-'+(i+1):'search-clear-history');
    if(key==='ArrowUp')focus(remove?'search-clear-history':'search-query');
    if(key==='ArrowDown')nearestVisible('.search-picks .anime-card');
    return;
  }
  if(picks?.contains(active)&&key==='ArrowUp'){
    consume();
    if(!nearestVisible('.history-track .search-recent'))focus('search-query');
    return;
  }
  if(active?.closest('#search-body')&&!active.closest('[data-grid], .home-feature, .home-poster-rail')){
    consume();if(key==='ArrowUp')focus('search-query');else if(key==='ArrowLeft')focus('nav-search');else if(key==='ArrowDown')focusSearchBody();
  }
},true);

function search(){
  return `<section class="search-page" aria-labelledby="search-title"><h1 class="section-title search-title" id="search-title">Поиск</h1><form id="search-form" class="search-form" role="search">${searchField(searchState.draft,searchState.validation)}<button type="button" class="btn primary search-submit" data-action="search-submit" data-focus="search-submit">${icon('search')}<span>Найти</span></button></form><div id="search-body" tabindex="-1" aria-busy="${searchState.status==='loading'}">${searchBody()}</div></section>`;
}
function syncSearchBody(){
  if(route.name!=='search'||!$('#search-body'))return;
  cancelInspectorUpdate();cancelInspectorAnimations();
  cancelHomeRailMove();
  const body=$('#search-body');body.innerHTML=searchBody();body.setAttribute('aria-busy',String(searchState.status==='loading'));
  if(tvCatalogRoute()&&$('.home-poster-rail'))$('.home-poster-rail').scrollLeft=tvRailOffset();
  setupCatalogObserver();
}
function finishSearchInput(){
  // Результаты и история на телефоне не требуют повторного открытия клавиатуры.
  if(isCompactUI())$('#search-body')?.focus({preventScroll:true});
  else focus('search-query',true);
}
function clearRecentQueries(){
  recentSearches=[];persistSearchHistory();syncSearchBody();finishSearchInput();
}
function resetSearch(){
  searchState.requestId++;Object.assign(searchState,{draft:'',query:'',validation:'',status:'idle',items:[],allItems:[],advanceFrom:null,scroll:0,selectedId:null,hasNext:false,loadingMore:false,moreError:false});
  const input=$('#search-query');if(input){input.value='';input.removeAttribute('aria-invalid');}
  if($('#search-input-error'))$('#search-input-error').textContent='';
  if($('[data-action="search-clear"]'))$('[data-action="search-clear"]').disabled=true;
  syncSearchBody();focus('search-query');
}
async function runSearch(value=$('#search-query')?.value??searchState.draft,retry=false){
  const query=String(value).trim(),length=[...query].length,input=$('#search-query');
  if(!query){resetSearch();return;}
  if(!retry&&searchState.query===query){
    if(searchState.status==='loading'){
      if(isCompactUI())finishSearchInput();
      return;
    }
    if(searchState.status==='ready'){
      endSearchEditing();
      if(isCompactUI())finishSearchInput();
      else if(tvCatalogRoute())focusSearchBody();
      return;
    }
  }
  const requestId=++searchState.requestId,origin=route;
  searchState.railOffset=0;
  endSearchEditing();
  if(input)input.value=query;
  const message=length<4?'Введите не менее 4 символов.':length>120?'Введите не более 120 символов.':'';
  $('#search-input-error').textContent=message;input?.setAttribute('aria-invalid',String(!!message));
  Object.assign(searchState,{scroll:0,draft:query,query,validation:message,status:message?'idle':'loading',items:[],allItems:[],selectedId:null,advanceFrom:null,hasNext:false,loadingMore:false,moreError:false,error:''});
  if($('[data-action="search-clear"]'))$('[data-action="search-clear"]').disabled=!query;
  if(message)focus('search-query',true);else finishSearchInput();
  if($('#main'))$('#main').scrollTop=0;
  if($('#search-body'))$('#search-body').scrollTop=0;
  syncSearchBody();
  if(message)return;
  rememberSearch(query);
  try{
    const items=await searchCatalog(query,retry);if(requestId!==searchState.requestId)return;
    const firstSize=normalizeSearch(query)==='сбой страницы'?4:CATALOG_PAGE_SIZE;
    searchState.allItems=items;searchState.items=items.slice(0,firstSize);
    searchState.hasNext=items.length>firstSize;searchState.status='ready';searchState.selectedId=items[0]?.id;
  }catch(error){if(requestId!==searchState.requestId)return;searchState.status='error';searchState.error=error.message;}
  if(route.name!=='search')return;
  if(searchState.status==='error'&&searchState.draft.trim()!==query)searchState.status='idle';
  const keepFocus=origin===route&&currentKey()==='search-query'&&searchState.draft===query&&!searchEditing&&!$('.overlay');
  syncSearchBody();
  // После подтверждения с пульта первый результат готов к открытию по OK.
  // Не менять фокус при новом вводе или уходе в меню, а на телефоне оставить управление браузеру.
  if(keepFocus&&tvCatalogRoute()&&searchState.status==='ready'&&searchState.items.length){
    focus('card-'+searchState.items[0].id,true);
  }else if(keepFocus)focus('search-query',true);
}
// История локальная, максимум 8 запросов, без фиктивных подсказок. Хранить только
// запросы, не личные данные. Удаление одного пункта и всей истории доступны касанием
// и пультом. Возврат из detail не меняет историю и не очищает поисковое поле.
document.addEventListener('submit',e=>{if(e.target.id==='search-form'){e.preventDefault();void runSearch($('#search-query')?.value??searchState.draft);}});
document.addEventListener('input',e=>{
  if(e.target.id!=='search-query')return;
  searchState.draft=e.target.value;
  $('[data-action="search-clear"]').disabled=!e.target.value;
  searchState.validation='';
  e.target.removeAttribute('aria-invalid');$('#search-input-error').textContent='';
  if(!searchState.draft.trim()&&(searchState.status!=='idle'||searchState.query)){
    resetSearch();return;
  }
  if(searchState.status==='error'&&searchState.draft.trim()!==searchState.query){
    searchState.status='idle';syncSearchBody();
  }
});
document.addEventListener('click',e=>{
  const b=e.target.closest('[data-action]');if(!b||b.disabled||b.closest('.overlay'))return;
  switch(b.dataset.action){
    // Прямое действие кнопки: клик/касание/OK не зависят от default submit
    // HTML-формы в контейнере превью. type=button исключает второй запуск.
    // IME Search/Enter отдельно обрабатывает submit этой же формы.
    // Всегда читать фактическое поле: внешняя клавиатура/автозаполнение могут
    // изменить value без input. Во Flutter все способы ведут в один onSearch.
    case 'search-submit':void runSearch($('#search-query')?.value??searchState.draft);break;
    case 'search-clear':resetSearch();break;
    case 'search-edit':focus('search-query');beginSearchEditing();$('#search-query')?.select();break;
    case 'search-retry':{
      const draft=$('#search-query').value.trim();
      void runSearch(draft,draft===searchState.query);break;
    }
    case 'search-recent':if(recentSearches[Number(b.dataset.index)])void runSearch(recentSearches[Number(b.dataset.index)]);break;
    case 'search-remove-history':{
      const index=Number(b.dataset.index);
      recentSearches.splice(index,1);persistSearchHistory();syncSearchBody();
      if(!focus('search-recent-'+Math.min(index,recentSearches.length-1)))finishSearchInput();
      break;
    }
    case 'search-clear-history':
      sheet('Очистить историю поиска?',button('close','Отмена')+button('confirm-clear-history','Очистить всё','','btn danger'),{profile:true,showClose:false});
      focus('close',true);break;
  }
});

// UI Kit / AppMotion — общий слой анимации прототипа, переиспользовать на новых экранах.
// Источник кривых: Flutter Curves.easeOutCubic (вход) и Curves.easeInCubic (выход),
// переведённые в CSS cubic-bezier. Длительности — настройки этого прототипа, не Flutter defaults.
// Подход выбран по запросу пользователя с опорой на Impeccable: движение объясняет
// фокус и открытие/закрытие панели; без линейного движения и декоративных пружин.
// Источник значений — --motion-* в app.css; JS читает их, а CSS использует напрямую.
// Это общие правила для будущего переноса во Flutter, не импорт из Flutter-кода.
// MediaCard использует их на главной, в избранном, выдаче жанра и самих карточках жанров.
// Левое меню и правая панель используют одинаковые menuEnter/menuExit и enter/exit.
// Для новых JS-переходов вызывайте animateUI(), не создавайте локальные easing/duration.
// prefers-reduced-motion обязателен: animateUI() пропускает движение, CSS отключает transitions.
const reducedMotion=window.matchMedia('(prefers-reduced-motion: reduce)');
// AdaptiveLayout / UI Kit: это breakpoint HTML-прототипа, НЕ определение платформы Flutter.
// До 1024 CSS перестраивает тот же UI для касаний; >=1024 исходный ТВ-layout неизменен.
// В нативном приложении различать TV/handheld через возможности платформы + constraints,
// не превращать малое разрешение телевизора в телефон. Данные и действия общие.
const compactLayout=window.matchMedia('(max-width: 1023px)');
const phoneLayout=window.matchMedia('(max-width: 767px)');
const isCompactUI=()=>compactLayout.matches;
let playerFullscreenOwned=false,playerOrientationLocked=false,playerRotationBusy=false;

const motionStyle=getComputedStyle(document.documentElement);
// Цвет browser chrome также берём из AppColors, не дублируем значение в HTML.
document.querySelector('meta[name="theme-color"]')?.setAttribute('content',motionStyle.getPropertyValue('--color-base-bg').trim());
const motion={inspectorDelay:parseFloat(motionStyle.getPropertyValue('--motion-inspector-delay'))||150,
  fast:parseFloat(motionStyle.getPropertyValue('--motion-fast'))||160,
  standard:parseFloat(motionStyle.getPropertyValue('--motion-standard'))||240,
  menuEnter:parseFloat(motionStyle.getPropertyValue('--motion-menu-enter'))||240,
  menuExit:parseFloat(motionStyle.getPropertyValue('--motion-menu-exit'))||156,
  scrimOpacity:parseFloat(motionStyle.getPropertyValue('--motion-scrim-opacity'))||0.44,
  page:parseFloat(motionStyle.getPropertyValue('--motion-page'))||280,
  reverse:parseFloat(motionStyle.getPropertyValue('--motion-reverse'))||200,
  enter:motionStyle.getPropertyValue('--motion-enter').trim()||'cubic-bezier(0.215,0.61,0.355,1)',
  exit:motionStyle.getPropertyValue('--motion-exit').trim()||'cubic-bezier(0.55,0.055,0.675,0.19)'};
let menuExpanded=false,renderedRoute='',inspectorMotions=[],inspectorTransitions=[],inspectorUpdateTimer=null,pendingInspectorId=null;
function animateUI(el,frames,duration,easing=motion.enter){
  if(!el||reducedMotion.matches||typeof el.animate!=='function')return null;
  return el.animate(frames,{duration,easing,fill:'none'});
}
function setMenuExpanded(open){
  menuExpanded=!!open;
  const sidebar=$('.sidebar');
  sidebar?.classList.toggle('is-expanded',menuExpanded);
  sidebar?.closest('.shell')?.classList.toggle('menu-is-open',menuExpanded);
}
function syncMenuFocus(){setMenuExpanded(!isCompactUI()&&!!document.activeElement?.closest('.sidebar'));}
// Постер скрыт внутри TV-подробностей: общего Hero между каталогом и сериалом нет.
// Переход к сериалу и обратно мгновенный. На TV так же открывается выдача.
function animateRoute(previous){
  if(route.name==='intro'&&previous.startsWith('startup:')){
    for(const [i,column] of [...document.querySelectorAll('.entry-posters>div')].entries()){
      animateUI(column,[{opacity:.45,transform:`translateY(${i%2?-28:24}px)`},{opacity:1,transform:'none'}],motion.page*2.6);
    }
    animateUI($('.native-intro-actions'),[{opacity:.4,transform:'translateY(10px)'},{opacity:1,transform:'none'}],motion.page);
    return;
  }
  const current=route.name+':'+(route.id||(route.filterType?route.filterType+':'+route.genre:route.genre)||'');
  if(!previous||previous===current||route.name==='detail'||
     (previous.startsWith('detail:')&&route.name!=='player')||
     (!isCompactUI()&&route.name==='browse'))return;
  const el=$('#main')||$('.player')||$('.login');
  animateUI(el,[{opacity:0},{opacity:1}],motion.fast);
}
reducedMotion.addEventListener('change',e=>{
  if(e.matches)(document.getAnimations?.()||[]).forEach(a=>{try{a.finish()}catch{a.cancel()}});
});

const byId=new Map([...data,...siteCatalogItems,...relatedTitles].map(a=>[a.id,a]));
const item=id=>byId.get(id);
const poster=a=>`<img class="od-media" src="assets/${a.id}.jpg" width="${a.w||225}" height="${a.h}" alt="Постер аниме «${esc(displayTitle(a.title))}»">`;
// UI Kit / AccountSummary — информация о профиле, НЕ кнопка и не пункт навигации.
// Для будущих ИИ: аватар — ОДИН квадрат .account-picture, без «квадрата в квадрате».
// Инициалы строго по центру; при наличии фото оно занимает весь квадрат с object-fit:cover
// и тем же скруглением углов. Не добавлять вокруг фото padding, рамку или вторую подложку.
// .account-summary — прозрачный контейнер; имя в раскрытом меню располагается рядом.
// Использовать общие цвета меню и токены --account-avatar-size/--account-radius из app.css.
// TODO при подключении аккаунта: передать реальные displayName и avatarUrl из профиля.
// Фото загружается по avatarUrl; при отсутствии URL или ошибке загрузки видны инициалы.
// initials необязательны: если сервер их не отдаёт, вычисляем из имени пользователя.
const accountProfile={displayName:'Демо-аккаунт',initials:'AK',avatarUrl:null};
function accountSummary(profile){
  const name=profile.displayName?.trim()||'Аккаунт';
  const initials=profile.initials||name.split(/\s+/u).slice(0,2).map(part=>Array.from(part)[0]).join('').toLocaleUpperCase('ru');
  return `<div class="avatar account-summary" role="group" aria-label="${esc(name)}"><b class="account-picture" aria-hidden="true"><span class="account-initials">${esc(initials)}</span>${profile.avatarUrl?`<img data-account-photo src="${esc(profile.avatarUrl)}" width="48" height="48" alt="" decoding="async">`:''}</b><span class="account-name od-truncate">${esc(name)}</span></div>`;
}
// Ошибка фото возвращает инициалы, не оставляя битую картинку. Capture нужен для error img.
document.addEventListener('error',event=>{if(event.target.matches?.('[data-account-photo]'))event.target.remove();},true);
function menu(){
  const routes=[['home','Главная','home'],['search','Поиск','search'],...(nativeAccount()?[['favorites','Избранное','heart']]:[]),['genres','Жанры','grid']];
  const signed=nativeAccount();
  const avatar=signed?`<b class="tv-avatar" aria-hidden="true">${esc([...nativeState.user].slice(0,2).join('').toUpperCase())}</b>`:icon('login');
  const account=signed?'Профиль':'Войти';
  const active=['browse','detail'].includes(route.name)?nativeState.destination:route.name;
  return `<aside class="sidebar ${menuExpanded?'is-expanded':''}" aria-label="Основная навигация">
    <div class="menu-inner">${brand()}<nav class="menu">
      ${routes.map(([n,t,ic])=>`<button type="button" data-action="nav" data-name="${n}" data-focus="nav-${n}" aria-label="${t}" ${active===n?'aria-current="page"':''}>${icon(ic)}<span>${t}</span></button>`).join('')}
      ${nativeState.debugTools&&!signed?button('logs','Открыть логи','file','','data-focus="nav-logs"'):''}
      <button type="button" class="tv-profile" data-action="${signed?'account':'sign-in'}" data-focus="nav-account" aria-label="${signed?'Профиль '+esc(nativeState.user):account}">
        ${avatar}<span class="tv-account-label"><strong>${account}</strong>${signed?`<small class="od-truncate">${esc(nativeState.user)}</small>`:''}</span>
      </button>
    </nav></div>
  </aside>`;
}
// AdaptiveNavigation: одна route и одна история для ТВ и телефона, без копии приложения.
// Скрытая навигация inert; одинаковые focus keys допустимы только у взаимоисключающих
// вариантов. focus() ниже выбирает видимый элемент. Логотип телефона НЕ запускает exit.
function compactHeader(){
  const nested=['detail','browse','logs'].includes(route.name);
  const label=route.name==='browse'?route.genre:route.name==='detail'?displayTitle(item(route.id).title):({home:'Главная',search:'Поиск',favorites:'Избранное',genres:'Жанры',logs:'Логи'})[route.name]||'AniStar';
  // Content owns long titles; the mobile bar must not repeat them.
  const contentTitle=['detail','browse'].includes(route.name);
  return `<header class="compact-header" aria-label="${contentTitle?'Навигация':esc(label)}">${nested?button('back','Назад','back','btn compact-back','aria-label="Назад"'):brand()}${contentTitle?'':`<h1 class="compact-heading ${nested?'compact-context-heading':''}"><span class="compact-heading-text">${esc(label)}</span></h1>`}<button type="button" class="btn compact-account" data-action="${nativeAccount()?'account':'sign-in'}" data-focus="compact-account" aria-label="${nativeAccount()?'Аккаунт: '+esc(nativeState.user):'Войти'}">${icon(nativeAccount()?'user':'login')}</button></header>`;
}
function compactNavigation(){
  const current=['home','favorites','genres','search'].includes(route.name)?route.name:nativeState.destination;
  return `<nav class="compact-nav" aria-label="Основная навигация">${[['home','Главная','home'],['search','Поиск','search'],...(nativeAccount()?[['favorites','Избранное','heart']]:[]),['genres','Жанры','grid']].map(([name,label,ic])=>`<button type="button" data-action="nav" data-name="${name}" data-focus="nav-${name}" ${current===name?'aria-current="page"':''}>${icon(ic)}<span>${label}</span></button>`).join('')}</nav>`;
}
function openAccount(){
  if(!nativeAccount()){requestNativeLogin();return;}
  if(!isCompactUI()){
    const info=accountSummary({displayName:nativeState.user,initials:[...nativeState.user].slice(0,2).join('').toUpperCase()});
    sheet('Профиль',`<div class="tv-profile-summary">${info}</div>
      ${button('close','Вернуться','back','btn','data-focus="profile-back"')}
      ${nativeState.debugTools?button('logs','Открыть логи','file','btn'):''}
      ${button('signout','Выйти из аккаунта','logout','btn')}`,{profile:true,showClose:false});
    focus('profile-back',true);
    return;
  }
  sheet('Аккаунт',`<div class="compact-profile">${accountSummary({displayName:nativeState.user,initials:nativeState.user.slice(0,2).toUpperCase(),avatarUrl:null})}</div>${button('signout','Выйти из аккаунта','logout','btn')}${nativeState.debugTools?button('logs','Открыть логи','file','btn'):''}`,{showClose:false});
}
function syncAdaptiveLayout(){
  const compact=isCompactUI();
  syncSearchInputMode();
  syncDetailDisclosureLayout();
  syncStory();
  arrangePlayerControls();
  const sidebar=$('.sidebar');if(sidebar)sidebar.inert=compact;
  for(const node of document.querySelectorAll('.compact-header,.compact-nav'))node.inert=!compact;
  syncCompactHeader();
  syncMenuFocus();
  const main=$('#main'),inspector=$('#catalog-inspector');
  if(main)main.style.setProperty('--catalog-sticky-offset',compact?'16px':((inspector?.offsetHeight||0)+24)+'px');
  // Поворот/resize НЕ вызывает render(): пароль, позиция видео, скролл и запросы живут дальше.
  const active=document.activeElement;
  if(active&&active!==document.body&&!active.getClientRects().length){
    if($('.overlay'))focusables($('.overlay'))[0]?.focus({preventScroll:true});else if(main)main.focus({preventScroll:true});else $('.tv-player')?.focus({preventScroll:true});
  }
}
// FloatingHeader / UI Kit — источник: Flutter
// features/home/presentation/mobile/mobile_home_shell.dart, _onScroll/_showHeader.
// Вниз скрывает header; вверх/начало списка показывает. Короткий список не скрывает.
// Здесь тот же контракт применяется к home/favorites/genres/browse/detail, не player/login.
// Для будущих ИИ: скролл только #main активного экрана; панели и вложенные списки
// не управляют шапкой. При переходе показывать её заново, не наследовать hidden.
// Flutter использует TweenAnimationBuilder + ClipRect/Align(heightFactor) с AppMotion.fast.
// HTML: sticky header внутри scroll-контейнера и transform/opacity. Высота списка
// не анимируется и не меняется при hidden: нет циклов resize/scroll и пустой полосы.
// Sticky занимает своё место в начале normal flow; прокрутка уносит это место сама.
// Скрытый header inert + aria-hidden: аналог ExcludeFocus/ExcludeSemantics/IgnorePointer.
// Keyboard и reduced motion держат header видимым. Нижняя навигация не скрывается.
// На TV header возвращается в shell и остаётся скрыт CSS; TV inspector не затронут.
let compactChrome=null,compactChromeFrame=0,compactChromeObserver=null;
function setCompactHeaderVisible(visible){
  const state=compactChrome;if(!state)return;
  state.visible=visible;
  if(!visible&&state.header.contains(document.activeElement))state.main.focus({preventScroll:true});
  state.header.classList.toggle('is-scroll-hidden',!visible);
  state.header.inert=!visible;
  if(visible)state.header.removeAttribute('aria-hidden');else state.header.setAttribute('aria-hidden','true');
  state.main.style.setProperty('--compact-scroll-padding',visible?(state.height+16)+'px':'16px');
}
function syncCompactHeader(){
  cancelAnimationFrame(compactChromeFrame);compactChromeFrame=0;
  compactChromeObserver?.disconnect();compactChromeObserver=null;compactChrome=null;
  const shell=$('.shell'),header=$('.compact-header'),main=$('#main');
  if(!shell||!header||!main)return;
  header.classList.remove('is-scroll-hidden');header.removeAttribute('aria-hidden');
  main.style.removeProperty('--compact-scroll-padding');
  if(!isCompactUI()){
    shell.insertBefore(header,shell.querySelector('.menu-scrim'));
    header.inert=true;return;
  }
  // Перемещается тот же DOM-узел: нет копии title/account/back и дублирующих обработчиков.
  main.prepend(header);header.inert=false;
  compactChrome={main,header,lastY:Math.max(0,main.scrollTop),distance:0,direction:0,height:header.offsetHeight,visible:true,keyboard:false};
  const measure=()=>{
    if(compactChrome?.header!==header)return;
    compactChrome.height=header.offsetHeight;
    main.style.setProperty('--compact-scroll-padding',compactChrome.visible?(compactChrome.height+16)+'px':'16px');
  };
  measure();
  if(typeof ResizeObserver!=='undefined'){compactChromeObserver=new ResizeObserver(measure);compactChromeObserver.observe(header);}
}
function updateCompactHeaderFromScroll(){
  compactChromeFrame=0;
  const state=compactChrome;
  if(!state||!isCompactUI()||!state.main.isConnected)return;
  const y=Math.max(0,state.main.scrollTop),delta=y-state.lastY;
  state.lastY=y;
  // Не реагировать на открытие панели, фокус с клавиатуры или незначительную прокрутку.
  if($('.overlay')||state.keyboard||reducedMotion.matches){state.distance=0;setCompactHeaderVisible(true);return;}
  if(y<=16||state.main.scrollHeight-state.main.clientHeight<=state.height+16){
    state.distance=0;state.direction=0;setCompactHeaderVisible(true);return;
  }
  if(Math.abs(delta)<1)return;
  const direction=Math.sign(delta);
  state.distance=direction===state.direction?state.distance+Math.abs(delta):Math.abs(delta);
  state.direction=direction;
  if(state.distance<8)return;
  if(direction<0)setCompactHeaderVisible(true);
  else if(y>state.height+16)setCompactHeaderVisible(false);
  state.distance=0;
}
document.addEventListener('scroll',event=>{
  if(event.target!==compactChrome?.main||compactChromeFrame)return;
  // Один read/update за кадр; без render(), поиска карточек или пересоздания списка.
  compactChromeFrame=requestAnimationFrame(updateCompactHeaderFromScroll);
},{capture:true,passive:true});
document.addEventListener('keydown',event=>{
  if(!compactChrome||!isCompactUI()||event.key==='Escape')return;
  compactChrome.keyboard=true;setCompactHeaderVisible(true);
},true);
document.addEventListener('pointerdown',()=>{if(compactChrome)compactChrome.keyboard=false;},{capture:true,passive:true});
document.addEventListener('wheel',()=>{if(compactChrome)compactChrome.keyboard=false;},{passive:true});
reducedMotion.addEventListener('change',()=>{if(compactChrome)setCompactHeaderVisible(true);});
compactLayout.addEventListener('change',()=>{
  // Swap only the home content. Account forms, player, overlays and shared data survive resize.
  const main=$('#main');
  if(route.name==='home'&&main){
    const key=currentKey();
    if(main.classList.contains('home-stage'))homeRailScroll=$('.home-poster-rail')?.scrollLeft||0;
    else homeMobileScroll=main.scrollTop;
    cancelHomeRailMove();cancelInspectorUpdate();cancelInspectorAnimations();
    main.innerHTML=home();
    main.classList.toggle('home-stage',!isCompactUI());
    main.scrollTop=isCompactUI()?homeMobileScroll:0;
    if($('.home-poster-rail'))$('.home-poster-rail').scrollLeft=homeRailScroll;
    if(!$('.overlay')&&!focus(key,true))main.focus({preventScroll:true});
    syncAdaptiveLayout();setupCatalogObserver();
    return;
  }
  if(['browse','favorites','search'].includes(route.name)&&main){const key=currentKey();cancelHomeRailMove();render(key);return;}
  if(route.name==='detail'&&nativeState.detailStatus==='ready'){
    render(isCompactUI()?'':currentKey(),main?.scrollTop||0);return;
  }
  syncAdaptiveLayout();
});
phoneLayout.addEventListener('change',()=>{cancelInspectorUpdate();cancelInspectorAnimations();});
// Источник информации на телефоне — полная карточка; hover/TV-inspector не нужен.
// Ничего не удаляем из данных и не запускаем параллельный мобильный парсер.
function top(title,back=false){return `<header class="topbar">${back?button('back','Назад','back','back-btn'):`<strong>${title}</strong>`}<div class="right"><span>AniStar TV</span></div></header>`;}
// Expanded projection proposed for the site's catalog HTML. These are demo records,
// not a live snapshot. Optional ratings, release/update labels and voiceovers stay null
// unless supplied by a source; planned episode totals are never treated as availability.
const catalogRatings={frieren:9.2,jujutsu:9.5,demon:9.7,attack:9.7,spy:9.5};
// Additional fields transcribed from AniStar pages; unknown fields remain absent.
const catalogDetails={
  frieren:{author:'Канэхито Ямада',manga:'Провожающая в последний путь Фрирен',metadataSource:'https://anistar.org/9576-provozhayuschaya-v-posledniy-put-friren-sousou-no-frieren.html',watchOrder:[{"label": "Провожающая в последний путь Фрирен [TB-1]", "url": "https://v31.astar.bz/9576-.html"}, {"label": "Провожающая в последний путь Фрирен [TB-2]", "url": "https://v31.astar.bz/10686-.html"}],categories:['Аниме','Сёнен','Драма','Приключения','Фэнтези'],genres:['Приключения','Сёнен','Фэнтези','Драма'],voiceover:'Русская озвучка',director:'Кэйитиро Сайто',seriesInfo:'ТВ (28 эп.), 25 мин.',updateText:'Добавлена 28 (заключительная) серия с русской озвучкой',publishedAt:'22-03-2024, 19:05',publishedISO:'2024-03-22T19:05:00'},
  jujutsu:{categories:['Аниме','Демоны','Экшен','Сверхъестественное','Школа','Сёнен','Ужасы'],voiceover:'Русская озвучка',director:'Пак Сон Ху',seriesInfo:'ТВ (24 эп.), 25 мин.'},
  spy:{author:'Тацуя Эндо',manga:'Семья шпиона',metadataSource:'https://anistar.org/8643-semya-shpiona-spy-x-family.html',categories:['Аниме','Экшен','Сёнен','Комедия'],voiceover:'Русская озвучка',director:'Кадзухиро Фурухаси',seriesInfo:'ТВ (25 эп.), 25 мин.',updateText:'Добавлена 25 (заключительная) серия с русской озвучкой',publishedAt:'24.12.2022, 20:22',publishedISO:'2022-12-24T20:22:00'},
  attack:{categories:['Аниме','Приключения','Фантастика'],voiceover:'Русская озвучка',seriesInfo:'ТВ (25 эп.), 25 мин.'}
};
// Старые демонстрационные тайтлы остаются доступны через избранное и поиск.
const legacyCatalogRecords=data.map(a=>({...a,posterUri:'assets/'+a.id+'.jpg',rating:catalogRatings[a.id]??null,genres:[...a.genre],description:a.desc,seriesInfo:'ТВ · '+a.episodes+' эпизодов',...(catalogDetails[a.id]||{})}));
// Это локальный снимок, не живой API. Новые серии не выводятся из счётчика эпизодов.
const CATALOG_PAGE_SIZE=window.ANISTAR_CATALOG_SNAPSHOT.pageSize;
const homeFeed={items:[],page:0,hasNext:true,loading:false,error:null};
let homeRailScroll=0,homeMobileScroll=0,homeRailMotion=null;
let selectedCatalogId=catalogPages[0].items[0]?.id,selectedFavoritesId=null,catalogObserver=null,pendingCatalogFocus=null,inspectorResizeObserver=null;
function catalogRecord(a){return homeFeed.items.find(x=>x.id===a.id)||catalogPages.flatMap(p=>p.items).find(x=>x.id===a.id)||legacyCatalogRecords.find(x=>x.id===a.id)||(a.id==='frieren2'?{...a,watchOrder:catalogDetails.frieren.watchOrder}:a);}
// Постер и жанр используют mediaCard(), страница и панель плеера — episode().
// Общая геометрия, фокус и состояние нажатия определены в cards.css (.media-tile).
// Shared poster component: stable title ID, rating and current-account favorite status.
function card(a,{tvHome=false}={}){
  // Favorites already conveys this status; suppress the ribbon in both layouts.
  const saved=route.name!=='favorites'&&nativeAccount()&&fav.has(a.id);
  return mediaCard({title:a.title,image:'assets/'+a.id+'.jpg',imageWidth:a.w||225,imageHeight:a.h,id:a.id,focusKey:'card-'+a.id,saved,rating:catalogRecord(a).rating,cardClass:tvHome?'home-poster-card':'',selected:tvHome&&a.id===selectedInspectorId()});
}
function grid(items){return `<div class="od-grid poster-grid" data-grid>${items.map(a=>card(a)).join('')}</div>`;}
// Loading повторяет геометрию постера: подписи у MediaCard внутри картинки.
// Не возвращать внешние полоски-подписи, иначе выдача скачет при загрузке.
function catalogSkeleton(){return `<div class="od-grid poster-grid home-grid" aria-hidden="true">${Array.from({length:4},()=>'<div class="catalog-skeleton"><div class="skeleton-poster"></div></div>').join('')}</div>`;}
// UI Kit / CatalogSort: общий механизм для CatalogFilter года/жанра/режиссёра.
// Источник Flutter: catalog_sort_sheet.dart + CatalogSortCriterion + CatalogSort.
// Фильтр задаёт состав каталога (path), сортировка — criterion/ascending. В production
// передавать оба в AnistarCatalogRepository/AnistarCatalogSort и заново грузить page 1.
// Сортировать только загруженную страницу большого каталога вместо запроса НЕЛЬЗЯ:
// местная сортировка ниже нужна только маленькой локальной подборке прототипа.
// В макете сортируем маленький снимок. При переносе отправляем только
// подтверждённые сайтом фильтр и сортировку, см. DESIGN-HANDOFF.md.
// Visits / comments are absent from the local snapshot.
const sortCriteria=[['date','По дате'],['popularity','По рейтингу'],['title','По алфавиту']];
let browseSortDraft=null,browseSortOrigin=null;
function currentBrowseSort(){return route.sort||{criterion:'date',ascending:false};}
function openCatalogFilter(type,value,path){
  // Повторное OK на том же фильтре возвращает в выдачу, не добавляя ещё один экран.
  const same=path&&route.filterPath?path===route.filterPath:
    (route.filterType||'genre')===type&&normalizeSearch(route.genre||'')===normalizeSearch(value);
  if(route.name==='browse'&&same){
    const id=homeSelection()?.id;
    if(id)focus('card-'+id);
    return;
  }
  go({name:'browse',filterType:type,genre:value,filterPath:path});
}
function filteredCatalogRecords(){
  const records=[...siteCatalogItems,...data,...relatedTitles].map(catalogRecord);
  if(route.filterType==='year')return records.filter(a=>String(a.year)===route.genre);
  if(route.filterType==='director')return records.filter(a=>a.director===route.genre);
  if(['author','manga'].includes(route.filterType))return records.filter(a=>a[route.filterType]===route.genre);
  const filter=siteGenres.find(g=>g.name===route.genre)?.filter||route.genre;
  // Источники смешивают регистр и латинскую e в «Фэнтeзи»; подписи не меняем.
  const genreKey=value=>normalizeSearch(value).replace(/e/g,'е');
  return records.filter(a=>(a.genres||[]).some(genre=>genreKey(genre)===genreKey(filter)));
}
function sortValue(record,criterion){
  if(criterion==='title')return record.title;
  if(criterion==='date'){
    // The snapshot preserves the site's newest-first order. Relative dates
    // are labels, not machine-readable timestamps.
    const index=siteCatalogItems.findIndex(a=>a.id===record.id);
    return index>=0?siteCatalogItems.length-index:null;
  }
  return criterion==='popularity'?scoreOf(record):null;
}
function canSortBy(criterion){
  return ['date','popularity','title'].includes(criterion);
}
function sortedBrowseRecords(records){
  const settings=currentBrowseSort(),sign=settings.ascending?1:-1;
  return records.map((record,index)=>({record,index})).sort((a,b)=>{
    const av=sortValue(a.record,settings.criterion),bv=sortValue(b.record,settings.criterion);
    if(av===null&&bv===null)return a.index-b.index;
    if(av===null)return 1;if(bv===null)return -1;
    const comparison=typeof av==='number'?av-bv:String(av).localeCompare(String(bv),'ru',{numeric:true,sensitivity:'base'});
    return sign*comparison||a.index-b.index;
  }).map(entry=>entry.record);
}
function browseSortDirection(settings){
  return settings.criterion==='date'?(settings.ascending?'Сначала старые':'Сначала новые'):settings.criterion==='title'?(settings.ascending?'А → Я':'Я → А'):(settings.ascending?'По возрастанию':'По убыванию');
}
function browseSortLabel(){const settings=currentBrowseSort();return sortCriteria.find(([key])=>key===settings.criterion)[1]+' · '+browseSortDirection(settings);}
function browseSortControl(){
  // Every existing catalog-filter entry uses the same compact label/control row.
  return `<div class="catalog-filter-row" role="group" aria-label="Фильтр каталога"><span class="catalog-filter-label">Фильтр</span>${button('browse-sort',browseSortLabel(),'filter','btn browse-sort-button',`aria-label="Фильтр, сортировка: ${esc(browseSortLabel())}" aria-haspopup="dialog" ${genreSessionExpired()?'disabled':''}`)}</div>`;
}
function browseSortPanel(){
  const draft=browseSortDraft;
  return `<div class="sort-criteria od-stack" role="group" aria-label="Сортировать">${sortCriteria.map(([key,label])=>choice('draft-sort-criterion',label,draft.criterion===key,key,'criterion-'+key,!canSortBy(key))).join('')}</div><h3 class="sort-order-title" id="sort-order-title">Порядок</h3><div class="od-stack" role="group" aria-labelledby="sort-order-title">${[false,true].map(ascending=>choice('draft-sort-direction',browseSortDirection({...draft,ascending}),draft.ascending===ascending,ascending,'direction-'+ascending)).join('')}</div><div class="sort-panel-actions od-stack">${button('apply-browse-sort','Применить','','btn primary')}${button('close','Отмена','','btn')}</div>`;
}
function openBrowseSort(){
  if(route.name!=='browse'||genreSessionExpired())return;
  browseSortDraft={...currentBrowseSort()};browseSortOrigin=route;
  sheet('Сортировка','<div id="browse-sort-draft" class="browse-sort-draft">'+browseSortPanel()+'</div>',{sort:true,showClose:true});
  focus('criterion-'+browseSortDraft.criterion,true);
}
function changeBrowseSortDraft(action,value){
  if(!browseSortDraft||route!==browseSortOrigin)return;
  if(action==='draft-sort-criterion'){if(!canSortBy(value))return;browseSortDraft.criterion=value;}
  else browseSortDraft.ascending=value==='true';
  const panel=$('#browse-sort-draft');if(!panel)return;
  panel.innerHTML=browseSortPanel();
  focus((action==='draft-sort-criterion'?'criterion-':'direction-')+value,true);
}
function applyBrowseSort(){
  if(!browseSortDraft||route!==browseSortOrigin)return;
  const origin=route,previous=currentBrowseSort();
  if(previous.criterion===browseSortDraft.criterion&&previous.ascending===browseSortDraft.ascending){
    closeSheet();
    return;
  }
  delete route.filterReturnFocus;
  route.sort={...browseSortDraft};
  // Как Flutter _chooseSort(): сохранять фильтр, сбросить выдачу к началу,
  // оставить фокус на сортировке. Отмена/Back не меняют применённые настройки.
  route.selectedId=null;route.railOffset=0;
  closeSheet(true,()=>{if(route===origin)render('browse-sort',0);});
}
let favoritesOffset=0;
let restoringTvCatalogFocus=false;
function tvCatalogRoute(){return !isCompactUI()&&['home','browse','favorites','search'].includes(route.name);}
function tvRailOffset(){
  if(route.name==='home')return homeRailScroll;
  if(route.name==='favorites')return favoritesOffset;
  return (route.name==='search'?searchState:route).railOffset||0;
}
function rememberTvRailOffset(value){
  if(route.name==='home')homeRailScroll=value;
  else if(route.name==='favorites')favoritesOffset=value;
  else (route.name==='search'?searchState:route).railOffset=value;
}
function activeCatalogItems(){
  if(route.name==='search')return searchState.items;
  if(route.name==='favorites')return [...data,...siteCatalogItems,...relatedTitles].filter(a=>fav.has(a.id)).map(catalogRecord);
  if(route.name==='browse')return sortedBrowseRecords(filteredCatalogRecords());
  return homeFeed.items;
}
function selectedInspectorId(){if(route.name==='search')return searchState.selectedId;return route.name==='favorites'?selectedFavoritesId:route.name==='browse'?route.selectedId:selectedCatalogId;}
function selectInspectorId(id){if(route.name==='search'){searchState.selectedId=id;return;}if(route.name==='favorites')selectedFavoritesId=id;else if(route.name==='browse')route.selectedId=id;else selectedCatalogId=id;}
// Общий заголовок для избранного и выбранного жанра. Главная остаётся без заголовка раздела.
function catalogSectionHeading(){return route.name==='favorites'?'<h1 id="favorites-title" class="section-title">Избранное</h1>':route.name==='browse'?`<div class="browse-heading"><h1 id="browse-title" class="section-title">${esc(route.genre)}</h1>${browseSortControl()}</div>`:'';}
// UI Kit / AnimeTitle: .anime-title общий с detail(); меняется только уровень h1/h2.
// В списках текст ограничен двумя строками, на экране тайтла показывается полностью.
// Обновление из HTML сайта, без API: брать .reason.textContent и .date-icon.textContent
// соответствующего тайтла; trim() допустим только для внешних пробелов.
// Дата остаётся строкой сайта. Подпись о выпуске сокращаем только для показа.
// Никогда не использовать текст публикации или общее число эпизодов для запуска.
function publicationText(c,messageClass,dateClass){
  return `${c.updateText?`<p class="${messageClass}">${esc(c.updateText)}</p>`:''}${c.publishedAt?`<span class="${dateClass}">${esc(c.publishedAt)}</span>`:''}`;
}
// TV: общая композиция для каталога, поиска, избранного и выдачи жанра.
function homeSelection(){const items=activeCatalogItems();return items.find(a=>a.id===selectedInspectorId())||items[0];}
// Same renderer as mobile; TV adds only sizing/selection through a modifier.
function homeCard(a){return card({...item(a.id),...a},{tvHome:true});}
function homeMetadataFilters(c,a){
  // На главной только жанры: без подписи слева и без внутренних скроллеров.
  // Остальные метаданные и фильтры остаются на полной странице сериала.
  return `<div class="home-feature-tags od-cluster" role="group" aria-label="Жанры">${(c.genres||a.genre||[]).map((genre,i)=>metadataFilter(c,'genre',genre,'home-filter-genre-'+i)).join('')}</div>`;
}
const homeDescriptionOriginals=new WeakMap();
function homeDescriptionText(c){
  return (c.description||c.desc||'').trim();
}
function titleSize(title){
  const length=Array.from(title).length;
  return length>78?'title-long':length>41?'title-medium':'';
}
function scoreOf(c){
  return Number.isFinite(c.rating)&&c.rating>=0&&c.rating<=10?c.rating:null;
}
function syncHomeDescriptionLines(){
  if(!tvCatalogRoute())return;
  const description=$('.home-feature-description');if(!description)return;
  const text=description.querySelector('.home-description-text');if(!text)return;
  if(!homeDescriptionOriginals.has(text))homeDescriptionOriginals.set(text,text.textContent);
  const full=homeDescriptionOriginals.get(text);
  text.textContent=full;description.removeAttribute('aria-label');
  description.dataset.truncated='false';
  const lineHeight=parseFloat(getComputedStyle(description).lineHeight);
  const available=description.getBoundingClientRect().height;
  if(!lineHeight)return;
  if(available+.5<lineHeight){text.textContent='';description.setAttribute('aria-label',full);return;}
  // Размер берём из реальной свободной области, а не из количества символов.
  // Округляем вниз до целых строк; при resize всегда восстанавливаем исходник.
  const limit=Math.floor((available+.5)/lineHeight)*lineHeight;
  if(text.scrollHeight<=limit+1)return;
  // Двоичный подбор гарантирует видимое многоточие и в браузерах, где
  // -webkit-line-clamp обрезает текст без ellipsis при растянутой grid-строке.
  const words=full.trim().split(/\s+/),units=words.length>1?words:Array.from(full);
  const join=words.length>1?' ':'';
  let low=0,high=units.length;
  while(low<high){
    const mid=Math.ceil((low+high)/2);
    text.textContent=units.slice(0,mid).join(join).trimEnd()+'…';
    if(text.scrollHeight<=limit+1)low=mid;else high=mid-1;
  }
  text.textContent=units.slice(0,low).join(join).trimEnd()+'…';
  description.dataset.truncated='true';description.setAttribute('aria-label',full);
}
// После загрузки локального шрифта ширина букв может измениться.
document.fonts?.ready.then(()=>syncHomeDescriptionLines());

function selectHomeCard(id){
  document.querySelectorAll('.home-poster-card').forEach(card=>card.classList.toggle('is-selected',card.dataset.id===id));
}
function favoriteState(id){
  const busy=pendingFavorites.has(id),saved=fav.has(id);
  return {busy,saved,label:busy?'Сохраняем…':saved?'В избранном':'В избранное',
    glyph:busy?'loading':saved?'heart':'heartPlus',hint:busy?'Сохраняем…':saved?'Убрать из избранного':'Добавить в избранное'};
}
function favoriteControl(id){
  if(!nativeAccount())return '';
  const {busy,saved,label,glyph,hint}=favoriteState(id);
  const key='favorite-toggle';
  return button('favorite-toggle',label,glyph,'btn save-title',`data-focus="${key}" data-id="${esc(id)}" aria-label="${hint}" title="${hint}" aria-pressed="${saved}" aria-busy="${busy}" aria-disabled="${busy}"`);
}
function audioVariant(c){
  const value=(c.voiceover||'').trim();
  return /^русская озвучка$/i.test(value)?'':value;
}
function detailFormat(c){
  // Прогнозы вида «>12 эп.» не уточняют доступность серий.
  return (c.seriesInfo||'').replace(/\(?>\d+\s*эп\.?\)?/gi,'')
    .replace(/\(?(\d+)\s*эп(?:изод(?:ов|а)?)?\.?\)?/gi,(_,digits)=>{
      const n=Number(digits),last=n%10;
      const word=n%100>=11&&n%100<=14?'серий':last===1?'серия':last>=2&&last<=4?'серии':'серий';
      return digits+' '+word;
    }).replace(/^[,\s]+/,'').replace(/\s*,\s*/g,' · ').replace(/^ТВ\s+(?=\d)/,'ТВ · ').trim();
}
function catalogFacts(c){
  const raw=c.seriesInfo||'';
  const type=/фильм/i.test(raw)?'Фильм':/^ТВ/i.test(raw)?'ТВ':null;
  const length=raw.match(/\d+\s*мин\.?/i)?.[0];
  return [c.year,type,length,audioVariant(c)].filter(Boolean);
}
// TV 16:9: нижняя лента закреплена grid-строкой экрана; верхний блок занимает остаток.
// Обновление, заголовок, факты и сюжет меняются вместе. Жанры остаются над лентой.
// Смена фокуса анимирует только opacity; высоту hero и координату ленты не анимировать.
function homeInspectorContent(){
  const c=homeSelection();
  if(!c)return `<div class="home-preview-empty od-stack"><span class="eyebrow">Главная</span><h2>Выбирайте, что смотреть</h2><p>Подборка появится после загрузки каталога.</p></div>`;
  const a=item(c.id),rating=scoreOf(c);
  const descriptionText=homeDescriptionText(c);
  return `<div class="home-feature-backdrop" aria-hidden="true" data-art="${esc(c.id)}"><img class="home-backdrop-image" decoding="async" src="assets/${esc(c.id)}.jpg" width="${a.w||225}" height="${a.h||350}" alt=""></div>
  <div class="home-feature-copy od-stack ${descriptionText?'':'no-synopsis'}">
    ${tvRelease(c)}
    <h2 class="anime-title ${titleSize(c.title)}">${esc(displayTitle(c.title))}</h2>
    <div class="home-feature-facts od-cluster">
      ${rating!==null?`<span class="home-feature-rating od-row" aria-label="Рейтинг ${rating.toFixed(1).replace('.',',')} из 10">${icon('star')}<strong>${rating.toFixed(1).replace('.',',')}</strong></span>`:''}
      ${catalogFacts(c).map(value=>`<span class="fact">${esc(value)}</span>`).join('')}
    </div>
    <p class="home-feature-description"${descriptionText?'':' aria-hidden="true"'}><span class="home-description-text">${esc(descriptionText)}</span></p>
    ${homeMetadataFilters(c,a)}
  </div>`;
}
function unavailableNotice(){
  return `<div class="tv-release unavailable-notice">${icon('info')}Список серий недоступен</div>`;
}
function tvRelease(c){
  // Факт публикации не гарантирует воспроизведение. Приоритет есть только
  // у уже известного результата этой сессии, без подгрузки на фокусе.
  if(nativeState.detailCache.has(c.id)&&Array.isArray(c.episodeRecords)&&!c.episodeRecords.length){
    return unavailableNotice();
  }
  return releaseLine(c);
}
// One request owns both layers. Late decodes must not replace a newer selection.
let inspectorGeneration=0;
function updateHomeInspector(id){
  selectHomeCard(id);
  if(!activeCatalogItems().some(a=>a.id===id)||pendingInspectorId===id)return;
  cancelInspectorUpdate();
  if(selectedInspectorId()===id)return;
  const el=$('#catalog-inspector'),origin=route,generation=inspectorGeneration;
  if(!el)return;
  pendingInspectorId=id;
  const commit=()=>{
    if(generation!==inspectorGeneration||route!==origin||!el.isConnected||pendingInspectorId!==id)return;
    cancelInspectorAnimations();
    const outgoing=[...el.children];
    selectInspectorId(id);pendingInspectorId=null;
    el.innerHTML=homeInspectorContent();
    syncHomeDescriptionLines();
    if(reducedMotion.matches||typeof el.animate!=='function')return;
    // The background remains anchored to the viewport. The two copies share a grid cell.
    const incoming=[...el.children];
    for(const node of outgoing){
      node.setAttribute('inert','');
      node.setAttribute('aria-hidden','true');
      node.style.pointerEvents='none';
      for(const child of node.querySelectorAll('[id],[data-action],[data-focus]')){
        child.removeAttribute('id');child.removeAttribute('data-action');child.removeAttribute('data-focus');
      }
      el.append(node);
    }
    const finish=()=>outgoing.forEach(node=>node.remove());
    inspectorTransitions.push(finish);
    // Фон перетекает непрерывно. У заголовков фазы не пересекаются,
    // чтобы при смене тайтла зритель не видел двойную надпись.
    const animations=[
      ...outgoing.map(node=>node.matches('.home-feature-copy')
        ?animateUI(node,[{opacity:1},{opacity:0,offset:.37},{opacity:0}],220,'linear')
        :animateUI(node,[{opacity:1},{opacity:0}],220)),
      ...incoming.map(node=>node.matches('.home-feature-copy')
        ?animateUI(node,[{opacity:0},{opacity:0,offset:.37,easing:motion.enter},{opacity:1}],220,'linear')
        :animateUI(node,[{opacity:0},{opacity:1}],220))
    ].filter(Boolean);
    inspectorMotions.push(...animations);
    Promise.all(animations.map(animation=>animation.finished)).then(finish,finish);
  };
  if(reducedMotion.matches){commit();return;}
  inspectorUpdateTimer=setTimeout(()=>{
    inspectorUpdateTimer=null;
    const poster=el.closest('.tv-catalog-stage')?.querySelector('.home-poster-card.is-selected img');
    if(poster?.decode)poster.decode().then(commit,commit);
    else commit();
  },motion.inspectorDelay);
}
function homeLoadingCards(firstPage=false){
  const nextPage=catalogPages[homeFeed.page];
  const count=firstPage?CATALOG_PAGE_SIZE:(nextPage?.items.length??CATALOG_PAGE_SIZE);
  // Одна заглушка на каждую запись следующего ответа; единая геометрия TV-кадра 2:3.
  return `<div class="home-loading-cards od-row" aria-hidden="true">${Array.from({length:count},()=>'<div class="home-loading-card od-stack"><div class="skeleton-poster"></div></div>').join('')}</div>${!firstPage&&homeFeed.loading?`<span class="sr-only" role="status">Загружаем следующую страницу: ${count} аниме…</span>`:''}`;
}
// TV infinite scroll: только реальная видимость первого незагруженного слота,
// без rootMargin-предзагрузки. Фокус/первый шаг вправо сами по себе не являются запросом.
function observeHomeLoadingEdge(){
  catalogObserver?.disconnect();catalogObserver=null;
  const rail=$('.home-poster-rail'),placeholder=rail?.querySelector('.home-loading-card');
  if(!rail||!placeholder||typeof IntersectionObserver==='undefined')return;
  catalogObserver=new IntersectionObserver(entries=>{
    if(entries.some(entry=>entry.isIntersecting))maybeLoadCatalog();
  },{root:rail,rootMargin:'0px',threshold:0});
  catalogObserver.observe(placeholder);
}
function onHomeRailScroll(event){
  rememberTvRailOffset(event.currentTarget.scrollLeft);
  if(route.name==='search')maybeLoadTvSearch();else maybeLoadCatalog();
}

function tvSearchTail(){
  if(searchState.moreError)return `<div class="home-rail-error od-stack" role="alert"><p>Страница не загрузилась</p>${button('search-more','Повторить','refresh','btn')}</div>`;
  if(!searchState.hasNext)return '';
  const remaining=Math.min(CATALOG_PAGE_SIZE,searchState.allItems.length-searchState.items.length);
  return `<div class="home-loading-cards od-row" aria-hidden="true">${Array.from({length:remaining},()=>'<div class="home-loading-card"><div class="skeleton-poster"></div></div>').join('')}</div>${searchState.loadingMore?'<span class="sr-only" role="status">Загружаем результаты…</span>':''}`;
}
function maybeLoadTvSearch(){
  if(route.name!=='search'||!tvCatalogRoute()||!searchState.hasNext||searchState.loadingMore||searchState.moreError)return;
  const rail=$('.home-poster-rail'),slot=rail?.querySelector('.home-loading-card');if(!slot)return;
  const r=rail.getBoundingClientRect(),s=slot.getBoundingClientRect();
  if(Math.min(r.right,s.right)>Math.max(r.left,s.left)&&Math.min(r.bottom,s.bottom)>Math.max(r.top,s.top))void nativeMoreSearch();
}
function homeRailMarkup(){
  const tail=route.name==='home'?`<div id="catalog-pagination" class="catalog-pagination">${paginationContent()}</div><span id="catalog-sentinel" aria-hidden="true"></span>`:route.name==='search'?`<div class="native-search-tail">${tvSearchTail()}</div>`:'';
  const items=activeCatalogItems();
  const short=items.length<=(route.name==='search'?6:5)&&!(route.name==='search'&&searchState.hasNext);
  return `<div class="home-poster-rail od-rail${short?' short-rail':''}" data-grid aria-label="Аниме"><span class="sr-only">Влево и вправо — выбор аниме, OK — открыть сериал</span>${items.map(homeCard).join('')}${tail}</div>`;
}
function tvCatalogScreen(label,extraClass=''){
  const items=activeCatalogItems(),chosen=homeSelection();
  if(chosen&&!items.some(a=>a.id===selectedInspectorId()))selectInspectorId(chosen.id);
  const toolbar=route.name==='browse'?`<div class="tv-catalog-tools">${browseSortControl()}</div>`:'';
  return `<section class="catalog home-catalog home-redesign tv-catalog-stage ${extraClass}" aria-label="${esc(label)}"><section id="catalog-inspector" class="catalog-inspector home-feature ${toolbar?'has-toolbar':''}" aria-label="О выбранном аниме">${homeInspectorContent()}</section>${toolbar}<section class="home-shelf"><header class="home-shelf-header od-row"><h1>${esc(label)}</h1></header><div class="home-grid-wrap" aria-busy="${route.name==='home'?homeFeed.loading:route.name==='search'?searchState.loadingMore:false}">${homeRailMarkup()}</div></section></section>`;
}
// TV PageView: no debounce on focus or rail movement. Only inspector data waits.
// One continuous animation retargets from the current position on every keypress;
// repeated focus notifications never cancel/restart the scroll or build a queue.
function cancelHomeRailMove(){
  if(homeRailMotion)cancelAnimationFrame(homeRailMotion.frame);
  homeRailMotion=null;
}
function revealHomeCard(card,immediate=false){
  const rail=card?.closest('.home-poster-rail'),slot=card?.closest('.native-media-item');
  if(!rail||!slot||isCompactUI())return;
  const inset=parseFloat(getComputedStyle(rail).paddingLeft)||0;
  const requested=slot.getBoundingClientRect().left-rail.getBoundingClientRect().left+rail.scrollLeft-inset;
  const target=Math.max(0,Math.min(requested,Math.max(0,rail.scrollWidth-rail.clientWidth)));
  if(immediate||reducedMotion.matches){cancelHomeRailMove();rail.scrollLeft=target;rememberTvRailOffset(rail.scrollLeft);return;}
  const step=slot.getBoundingClientRect().width+(parseFloat(getComputedStyle(rail).columnGap)||0);
  if(homeRailMotion?.rail===rail){homeRailMotion.target=target;homeRailMotion.step=step;return;}
  cancelHomeRailMove();
  if(Math.abs(target-rail.scrollLeft)<0.5)return;
  const response=parseFloat(getComputedStyle(rail).getPropertyValue('--home-rail-response'))||64;
  const state={rail,target,step,origin:route,lastTime:performance.now(),frame:0};
  homeRailMotion=state;
  const tick=now=>{
    if(homeRailMotion!==state)return;
    if(route!==state.origin||!rail.isConnected||isCompactUI()){cancelHomeRailMove();return;}
    const remaining=state.target-rail.scrollLeft;
    const dt=Math.max(0,now-state.lastTime);state.lastTime=now;
    // CatalogRailMotion: one interval in 64 ms, accelerate only when behind.
    const distance=Math.abs(remaining),extra=Math.max(0,distance-state.step);
    const movement=(state.step+5*extra)*Math.min(1,dt/response);
    if(reducedMotion.matches||distance<1||movement>=distance){
      rail.scrollLeft=state.target;rememberTvRailOffset(rail.scrollLeft);homeRailMotion=null;return;
    }
    rail.scrollLeft+=Math.sign(remaining)*movement;
    rememberTvRailOffset(rail.scrollLeft);
    state.frame=requestAnimationFrame(tick);
  };
  state.frame=requestAnimationFrame(tick);
}

window.addEventListener('resize',()=>{
  if(!tvCatalogRoute())return;
  const card=$('.home-poster-rail .home-poster-card.is-selected');
  if(card)revealHomeCard(card,true);
},{passive:true});

function inspectorContent(){
  if(route.name==='home')return homeInspectorContent();
  const items=activeCatalogItems();
  const selectedId=selectedInspectorId();
  const c=items.find(x=>x.id===selectedId)||items[0];
  if(!c)return '';
  selectInspectorId(c.id);
  const rating=typeof c.rating==='number'&&Number.isFinite(c.rating)&&c.rating>=0&&c.rating<=10?c.rating:null;
  const facts=[c.year,...(c.genres||[]).slice(0,2)].filter(Boolean);
  return `${catalogSectionHeading()}<div class="inspector-copy od-stack"><h2 class="anime-title od-clamp-2">${esc(displayTitle(c.title))}</h2><div class="inspector-category-row od-row">${rating!==null?`<span class="inspector-rating" aria-label="Рейтинг ${rating.toFixed(1).replace('.',',')} из 10">${icon('star')}<strong>${rating.toFixed(1).replace('.',',')}</strong><span>/ 10</span></span>`:''}<span class="inspector-categories od-clamp-2">${facts.map(esc).join(' · ')}</span></div>${c.description?`<p class="inspector-description od-clamp-2">${esc(c.description)}</p>`:''}</div>${c.updateText||c.publishedAt?`<aside class="inspector-news od-stack" aria-label="Последнее обновление">${publicationText(c,'episode-news','publication-date')}</aside>`:''}`;
}
// TV uses the paired background/text transition above. The compact inspector
// retains its own text-only transition and shares cancellation on navigation.
function cancelInspectorUpdate(){
  inspectorGeneration++;
  clearTimeout(inspectorUpdateTimer);inspectorUpdateTimer=null;pendingInspectorId=null;
}
function cancelInspectorAnimations(){
  inspectorMotions.forEach(animation=>animation?.cancel());inspectorMotions=[];
  inspectorTransitions.forEach(finish=>finish());inspectorTransitions=[];
}
function updateInspector(id){
  if(tvCatalogRoute()){updateHomeInspector(id);return;}
  if(isCompactUI())return; // На телефоне нет hover-панели и скрытых CrossFade-анимаций.
  if(!['home','favorites','browse','search'].includes(route.name)||!activeCatalogItems().some(a=>a.id===id))return;
  if(pendingInspectorId===id)return;
  cancelInspectorUpdate();
  // Повторный pointerover от дочерних узлов той же карточки НЕ обрывает fade.
  if(selectedInspectorId()===id)return;
  cancelInspectorAnimations();
  const el=$('#catalog-inspector'),origin=route;
  if(!el)return;
  const commit=()=>{
    inspectorUpdateTimer=null;pendingInspectorId=null;
    if(route!==origin||!el.isConnected||!activeCatalogItems().some(a=>a.id===id))return;
    const selectors=['.inspector-copy','.inspector-news'];
    const previous=selectors.map(selector=>el.querySelector(selector));
    selectInspectorId(id);
    el.innerHTML=inspectorContent();
    if(reducedMotion.matches)return;
    selectors.forEach((selector,index)=>{
      const incoming=el.querySelector(selector),outgoing=previous[index];
      if(!incoming&&!outgoing)return;
      const layer=document.createElement('div');
      layer.className='inspector-transition';
      if(incoming)incoming.replaceWith(layer);else el.append(layer);
      if(outgoing){outgoing.setAttribute('aria-hidden','true');outgoing.inert=true;layer.append(outgoing);}
      if(incoming)layer.append(incoming);
      let finished=false;
      const finish=()=>{
        if(finished)return;finished=true;
        if(incoming)layer.replaceWith(incoming);else layer.remove();
      };
      inspectorTransitions.push(finish);
      // linear здесь только общая шкала времени; видимые изменения идут по
      // общим нелинейным кривым внутри соответствующих половин перехода.
      const exit=animateUI(outgoing,[{opacity:1,offset:0,easing:motion.exit},{opacity:0,offset:0.5},{opacity:0,offset:1}],motion.page,'linear');
      if(exit)exit.effect.updateTiming({fill:'forwards'});
      const enter=animateUI(incoming,[{opacity:0,offset:0},{opacity:0,offset:0.5,easing:motion.enter},{opacity:1,offset:1}],motion.page,'linear');
      const animations=[exit,enter].filter(Boolean);
      inspectorMotions.push(...animations);
      Promise.all(animations.map(animation=>animation.finished.catch(()=>{}))).then(finish);
    });
  };
  if(reducedMotion.matches){commit();return;}
  pendingInspectorId=id;
  inspectorUpdateTimer=setTimeout(commit,motion.inspectorDelay);
}

function paginationContent(){
  if(route.name==='home'&&!isCompactUI()){
    if(homeFeed.error)return `<div class="home-rail-error od-stack" role="alert"><p>Не удалось загрузить аниме.</p>${button('retry-catalog','Повторить','refresh','btn','data-focus="retry-catalog"')}</div>`;
    if(homeFeed.loading||homeFeed.hasNext)return homeLoadingCards();
    return '';
  }
  if(homeFeed.loading)return '<p role="status" class="catalog-status">Загружаем следующую страницу…</p>';
  if(homeFeed.error)return `<div class="catalog-error compact" role="alert"><p>Не удалось загрузить следующую страницу. Открытые аниме остаются доступны.</p>${button('retry-catalog','Повторить','refresh')}</div>`;
  if(!homeFeed.hasNext)return '';
  return '';
}
function home(){
  if(isCompactUI()){
    let content=homeFeed.items.length?grid(homeFeed.items):catalogSkeleton();
    if(!homeFeed.items.length&&homeFeed.error)content=`<div class="catalog-error" role="alert"><h2>Не удалось загрузить каталог</h2><p>Попробуй ещё раз или вернись позже.</p>${button('retry-catalog','Повторить','refresh','btn primary')}</div>`;
    return `<section class="catalog home-catalog mobile-home-catalog" aria-labelledby="catalog-title"><h1 id="catalog-title" class="sr-only">Главная — каталог аниме</h1><div class="home-grid-wrap" aria-busy="${homeFeed.loading}">${content}</div><div id="catalog-pagination" class="catalog-pagination">${paginationContent()}</div><div id="catalog-sentinel" aria-hidden="true"></div></section>`;
  }
  return tvCatalogScreen('Новинки');
}
function syncCatalogStatus(){
  const el=$('#catalog-pagination');if(el)el.innerHTML=paginationContent();
  $('.home-grid-wrap')?.setAttribute('aria-busy',String(homeFeed.loading));
  if(route.name==='home'&&!isCompactUI())observeHomeLoadingEdge();
}
function setupCatalogObserver(){
  catalogObserver?.disconnect();catalogObserver=null;inspectorResizeObserver?.disconnect();inspectorResizeObserver=null;
  if(!['home','favorites','browse','search'].includes(route.name))return;
  const main=$('#main'),sentinel=$('#catalog-sentinel')||$('#search-sentinel'),inspector=$('#catalog-inspector');
  if(main&&inspector){
    const reserve=()=>{main.style.setProperty('--catalog-sticky-offset',isCompactUI()?'16px':(inspector.offsetHeight+24)+'px');syncHomeDescriptionLines();};
    reserve();
    if(typeof ResizeObserver!=='undefined'){inspectorResizeObserver=new ResizeObserver(reserve);inspectorResizeObserver.observe(inspector);}
  }
  if(route.name==='search'&&sentinel&&isCompactUI()&&typeof IntersectionObserver!=='undefined'){
    catalogObserver=new IntersectionObserver(entries=>{
      if(sentinel.isConnected&&entries.some(e=>e.isIntersecting))void nativeMoreSearch();
    },{root:$('#search-body'),rootMargin:'0px 0px 400px 0px'});
    catalogObserver.observe(sentinel);
  }
  if(tvCatalogRoute()){
    const rail=$('.home-poster-rail');
    if(rail){rail.addEventListener('scroll',onHomeRailScroll,{passive:true});}
    if(route.name==='search'){
      const slot=rail?.querySelector('.home-loading-card');
      if(slot&&typeof IntersectionObserver!=='undefined'){catalogObserver=new IntersectionObserver(entries=>{if(entries.some(e=>e.isIntersecting))maybeLoadTvSearch();},{root:rail,threshold:0});catalogObserver.observe(slot);}
    }else if(route.name==='home')observeHomeLoadingEdge();
    return;
  }
  if(route.name!=='home')return;
  if(isCompactUI()){
    if(main)main.addEventListener('scroll',()=>{
      if(main.scrollHeight-main.scrollTop-main.clientHeight<400)maybeLoadCatalog();
    },{passive:true});
    if(main&&sentinel&&typeof IntersectionObserver!=='undefined'){
      catalogObserver=new IntersectionObserver(entries=>{if(entries.some(e=>e.isIntersecting))maybeLoadCatalog();},{root:main,rootMargin:'0px 0px 400px 0px'});
      catalogObserver.observe(sentinel);
    }
    return;
  }
  const rail=$('.home-poster-rail');
  if(rail){
    rail.removeEventListener('scroll',onHomeRailScroll);
    rail.addEventListener('scroll',onHomeRailScroll,{passive:true});
  }
  observeHomeLoadingEdge();
}
function maybeLoadCatalog(){
  if(route.name!=='home'||!homeFeed.hasNext||homeFeed.loading||homeFeed.error)return;
  if(!isCompactUI()&&homeFeed.items.length){
    const rail=$('.home-poster-rail'),placeholder=rail?.querySelector('.home-loading-card');
    if(!rail||!placeholder)return;
    const viewport=rail.getBoundingClientRect(),slot=placeholder.getBoundingClientRect();
    // Даже часть пустой карточки должна уже войти в настоящий viewport ленты.
    const visibleWidth=Math.min(slot.right,viewport.right)-Math.max(slot.left,viewport.left);
    const visibleHeight=Math.min(slot.bottom,viewport.bottom)-Math.max(slot.top,viewport.top);
    if(visibleWidth<1||visibleHeight<1)return;
    // Реальная порция достаточно длинная: отдельная проверка номера выбранной
    // карточки не нужна. Запрос определяется видимостью первого скелетона,
    // без упреждающего rootMargin и без прежних ограничений короткой демоподборки.
  }
  void loadCatalog();
}

async function loadCatalog(){
  if(homeFeed.loading||(!homeFeed.hasNext&&!homeFeed.error))return;
  homeFeed.loading=true;homeFeed.error=null;syncCatalogStatus();
  try{
    // Replace this local asynchronous adapter with getPage(page) in the Flutter app.
    const loadDelay=route.name==='home'&&!isCompactUI()?1100:450;
    const next=await new Promise((resolve,reject)=>setTimeout(()=>{
      const page=catalogPages[homeFeed.page];
      if(!page||!Array.isArray(page.items))reject(new Error('Catalog page is unavailable'));
      else resolve(page);
    },loadDelay));
    const seen=new Set(homeFeed.items.map(a=>a.id));
    const added=next.items.filter(a=>{
      if(seen.has(a.id))return false;
      seen.add(a.id);return true;
    });
    homeFeed.items.push(...added);homeFeed.page=next.page;homeFeed.hasNext=next.hasNext;homeFeed.loading=false;
    if(route.name==='home'){
      const grid=$('.home-grid-wrap [data-grid]');
      if(grid){
        if(isCompactUI())grid.insertAdjacentHTML('beforeend',added.map(card).join(''));
        else $('#catalog-pagination').insertAdjacentHTML('beforebegin',added.map(homeCard).join(''));
      }
      else{const wrap=$('.home-grid-wrap');if(wrap)wrap.innerHTML=gridMarkupForLoaded();}
      syncCatalogStatus();
      const pending=pendingCatalogFocus;pendingCatalogFocus=null;
      if(pending&&currentKey()===pending.origin&&added.length){
        const cells=[...document.querySelectorAll('.home-grid-wrap .anime-card')];
        const origin=cells.findIndex(el=>el.dataset.focus===pending.origin);
        const target=cells[Math.min(origin+pending.cols,cells.length-1)];
        if(target)focus(target.dataset.focus);
      }else if(currentKey()==='retry-catalog'&&added.length){focus('card-'+added[0].id);}
    }
  }catch(error){
    homeFeed.loading=false;homeFeed.error=error instanceof Error?error.message:'Не удалось загрузить каталог';
    pendingCatalogFocus=null;
    if(route.name==='home'){syncCatalogStatus();toast('Следующая страница не загрузилась. Доступна кнопка повтора.');}
  }
}
function gridMarkupForLoaded(){return route.name==='home'&&!isCompactUI()?homeRailMarkup():grid(homeFeed.items);}
function empty(){return `<div class="empty"><span class="empty-symbol">${icon('heartOff')}</span><h1>Избранное пусто</h1><p>Добавьте сериал с главной страницы или из его карточки.</p><div class="actions">${button('home','Перейти на главную','grid','btn primary')}</div></div>`;}
// Для будущих ИИ: дизайн заполненного «Избранного» идентичен главной.
// Визуальные отличия: заголовок «Избранное» над информацией об аниме и отсутствие сердечек.
// Не возвращайте сердечки на постеры в этом разделе: принадлежность к избранному уже очевидна.
// Сохраняйте общими grid/card, inspectorContent, стили home-shell/home-main,
// обновление информации при выборе постера, фокус и анимации; не создавайте отдельный дизайн.
// Отличается только источник списка: здесь сохранённые аниме, на главной — лента каталога.
function favorites(){
  const items=activeCatalogItems();
  if(tvCatalogRoute()&&items.length)return tvCatalogScreen('Избранное','favorites-catalog');
  return `<section class="catalog home-catalog favorites-catalog" aria-labelledby="favorites-title">${items.length?`<section id="catalog-inspector" class="catalog-inspector od-row-top" aria-label="О выбранном аниме">${inspectorContent()}</section><div class="home-grid-wrap">${grid(items)}</div>`:`<header class="section-header"><h1 id="favorites-title" class="section-title">Избранное</h1></header>${empty()}`}</section>`;
}
// Жанры и изображения: https://v31.astar.bz/thriller/, блок .block-janrs («Показать жанры»).
// source — исходная картинка; route — адрес категории сайта (не выводить из названия:
// /thriller/ у сайта означает «Боевики», а /horror/ — «Триллер»).
// Все изображения сохранены локально без изменения размера, исходная геометрия 219×92.
// filter связывает названия сайта с жанрами локальной подборки; это не полный каталог сайта.
const siteGenres=[
  {
    "name": "Боевики",
    "route": "/thriller/",
    "source": "https://v31.astar.bz/uploads/cat/boevik.jpg",
    "image": "assets/genres/boevik.jpg",
    "width": 219,
    "height": 92,
    "filter": "Экшен"
  },
  {
    "name": "Вампиры",
    "route": "/vampires/",
    "source": "https://v31.astar.bz/uploads/cat/vampiry.jpg",
    "image": "assets/genres/vampiry.jpg",
    "width": 219,
    "height": 92,
    "filter": "Вампиры"
  },
  {
    "name": "Детектив",
    "route": "/detective/",
    "source": "https://v31.astar.bz/uploads/cat/detektiv.jpg",
    "image": "assets/genres/detektiv.jpg",
    "width": 219,
    "height": 92,
    "filter": "Детектив"
  },
  {
    "name": "Драма",
    "route": "/drama/",
    "source": "https://v31.astar.bz/uploads/cat/drama.jpg",
    "image": "assets/genres/drama.jpg",
    "width": 219,
    "height": 92,
    "filter": "Драма"
  },
  {
    "name": "История",
    "route": "/history/",
    "source": "https://v31.astar.bz/uploads/cat/istoriya.jpg",
    "image": "assets/genres/istoriya.jpg",
    "width": 219,
    "height": 92,
    "filter": "История"
  },
  {
    "name": "Киберпанк",
    "route": "/cyberpunk/",
    "source": "https://v31.astar.bz/uploads/cat/kiberpank.jpg",
    "image": "assets/genres/kiberpank.jpg",
    "width": 219,
    "height": 92,
    "filter": "Киберпанк"
  },
  {
    "name": "Комедия",
    "route": "/comedy/",
    "source": "https://v31.astar.bz/uploads/cat/komediya.jpg",
    "image": "assets/genres/komediya.jpg",
    "width": 219,
    "height": 92,
    "filter": "Комедия"
  },
  {
    "name": "Махо-седзе",
    "route": "/maho-shoujo/",
    "source": "https://v31.astar.bz/uploads/cat/maho_sedze.jpg",
    "image": "assets/genres/maho_sedze.jpg",
    "width": 219,
    "height": 92,
    "filter": "Махо-седзе"
  },
  {
    "name": "Меха",
    "route": "/fur/",
    "source": "https://v31.astar.bz/uploads/cat/maho.jpg",
    "image": "assets/genres/maho.jpg",
    "width": 219,
    "height": 92,
    "filter": "Меха"
  },
  {
    "name": "Пародии",
    "route": "/parodies/",
    "source": "https://v31.astar.bz/uploads/cat/parodii.jpg",
    "image": "assets/genres/parodii.jpg",
    "width": 219,
    "height": 92,
    "filter": "Пародии"
  },
  {
    "name": "Сёнен",
    "route": "/senen/",
    "source": "https://v31.astar.bz/uploads/cat/senen.jpg",
    "image": "assets/genres/senen.jpg",
    "width": 219,
    "height": 92,
    "filter": "Сёнен"
  },
  {
    "name": "Спорт",
    "route": "/sports/",
    "source": "https://v31.astar.bz/uploads/cat/sport.jpg",
    "image": "assets/genres/sport.jpg",
    "width": 219,
    "height": 92,
    "filter": "Спорт"
  },
  {
    "name": "Мистика",
    "route": "/mysticism/",
    "source": "https://v31.astar.bz/uploads/cat/mistika.jpg",
    "image": "assets/genres/mistika.jpg",
    "width": 219,
    "height": 92,
    "filter": "Сверхъестественное"
  },
  {
    "name": "Музыкальное",
    "route": "/music/",
    "source": "https://v31.astar.bz/uploads/cat/musik.jpg",
    "image": "assets/genres/musik.jpg",
    "width": 219,
    "height": 92,
    "filter": "Музыкальное"
  },
  {
    "name": "Повседневность",
    "route": "/everyday-life/",
    "source": "https://v31.astar.bz/uploads/cat/povsednrvnost.jpg",
    "image": "assets/genres/povsednrvnost.jpg",
    "width": 219,
    "height": 92,
    "filter": "Повседневность"
  },
  {
    "name": "Приключения",
    "route": "/adventures/",
    "source": "https://v31.astar.bz/uploads/cat/priklucheniya.jpg",
    "image": "assets/genres/priklucheniya.jpg",
    "width": 219,
    "height": 92,
    "filter": "Приключения"
  },
  {
    "name": "Романтика",
    "route": "/romance/",
    "source": "https://v31.astar.bz/uploads/cat/romantika.jpg",
    "image": "assets/genres/romantika.jpg",
    "width": 219,
    "height": 92,
    "filter": "Романтика"
  },
  {
    "name": "Cедзе",
    "route": "/shoujo/",
    "source": "https://v31.astar.bz/uploads/cat/sedze.jpg",
    "image": "assets/genres/sedze.jpg",
    "width": 219,
    "height": 92,
    "filter": "Cедзе"
  },
  {
    "name": "Сёнен-ай",
    "route": "/senen-ay/",
    "source": "https://v31.astar.bz/uploads/cat/senen_ay.jpg",
    "image": "assets/genres/senen_ay.jpg",
    "width": 219,
    "height": 92,
    "filter": "Сёнен-ай"
  },
  {
    "name": "Триллер",
    "route": "/horror/",
    "source": "https://v31.astar.bz/uploads/cat/triller.jpg",
    "image": "assets/genres/triller.jpg",
    "width": 219,
    "height": 92,
    "filter": "Триллер"
  },
  {
    "name": "Ужасы",
    "route": "/horor/",
    "source": "https://v31.astar.bz/uploads/cat/uzhasy.jpg",
    "image": "assets/genres/uzhasy.jpg",
    "width": 219,
    "height": 92,
    "filter": "Ужасы"
  },
  {
    "name": "Фантастика",
    "route": "/fantasy/",
    "source": "https://v31.astar.bz/uploads/cat/fantastika.jpg",
    "image": "assets/genres/fantastika.jpg",
    "width": 219,
    "height": 92,
    "filter": "Фантастика"
  },
  {
    "name": "Фэнтeзи",
    "route": "/fentezi/",
    "source": "https://v31.astar.bz/uploads/cat/fentesy.jpg",
    "image": "assets/genres/fentesy.jpg",
    "width": 219,
    "height": 92,
    "filter": "Фэнтези"
  },
  {
    "name": "Школа",
    "route": "/school/",
    "source": "https://v31.astar.bz/uploads/cat/school.jpg",
    "image": "assets/genres/school.jpg",
    "width": 219,
    "height": 92,
    "filter": "Школа"
  },
  {
    "name": "Эччи",
    "route": "/echchi-erotic/",
    "source": "https://v31.astar.bz/uploads/cat/echi.jpg",
    "image": "assets/genres/echi.jpg",
    "width": 219,
    "height": 92,
    "filter": "Эччи"
  }
];
function genres(){
  return `<section class="catalog home-catalog genres-catalog" aria-labelledby="genres-title">
    <header class="section-header"><h1 id="genres-title" class="section-title">Жанры</h1></header>
    <div class="od-grid genre-card-grid" data-grid>${siteGenres.map(genreCard).join('')}</div>
  </section>`;
}
// Отдельные демонстрационные состояния ошибки, пустого списка и истечения сессии.
function genreCatalogError(){return demoCases.has('catalog-error')&&route.name==='browse'&&(!route.filterType||route.filterType==='genre')&&route.genre==='Вампиры'&&!route.retried;}
function catalogFeedback(failed){
  const loading=failed&&!!route.catalogRetrying,fromGenres=history.at(-1)?.route.name==='genres';
  const action=failed
    ?button('retry-genre',loading?'Загружаем…':'Повторить',loading?'loading':'refresh','btn primary',`aria-disabled="${loading}" aria-busy="${loading}"`)
    :button('back',fromGenres?'К жанрам':'Вернуться','back','btn primary','data-focus="browse-back"');
  return `<div class="catalog-feedback" ${failed?'role="alert"':'role="status"'} aria-busy="${loading}">
    ${icon(loading?'loading':failed?'alert':'grid')}
    <h2>${loading?'Загружаем…':failed?'Не удалось загрузить аниме':'Пока ничего нет'}</h2>
    <p>${loading?'':failed?'Проверьте подключение и попробуйте снова.':fromGenres?'Попробуйте выбрать другой жанр.':'По этому фильтру нет результатов.'}</p>
    <div class="catalog-feedback-actions od-cluster">${action}</div></div>`;
}
function retryGenreCatalog(){
  if(!genreCatalogError()||route.catalogRetrying)return;
  const origin=route;route.catalogRetrying=true;render(tvCatalogRoute()?'':'retry-genre');
  setTimeout(()=>{
    origin.catalogRetrying=false;origin.retried=true;
    if(route!==origin)return;
    const key=currentKey();
    if($('.overlay')){
      const stage=$('#main>.tv-catalog-stage.browse-catalog');
      if(stage)stage.outerHTML=browse();
      return;
    }
    render(key.startsWith('nav-')?key:'');
  },800);
}
function chooseAnotherGenre(){
  if(history[history.length-1]?.route.name==='genres')back();else go({name:'genres'});
}
// ВРЕМЕННЫЙ СЦЕНАРИЙ для будущих ИИ: «Жанры» → «Драма» показывает истёкшую сессию.
// Это НЕ реальный ответ сайта и не обычная ошибка каталога. В production убрать
// привязку к жанру: состояние должно приходить из AuthController/AuthRepository.expired.
// Использовать единое событие истечения сессии, не показывать несколько экранов
// из параллельных запросов. Не удалять избранное и историю, не считать 403 всегда
// истёкшей сессией: брать категорию ошибки из существующего клиента AniStar.
// «Войти снова» открывает общую login(); Back возвращает к жанрам. После успешного
// реального входа можно повторить исходный запрос с восстановлением контекста.
// В HTML вход имитируется; в Flutter использовать AuthController и его маршрутизацию.
function genreSessionExpired(){return demoCases.has('expired')&&nativeAccount()&&route.name==='browse'&&(!route.filterType||route.filterType==='genre')&&route.genre==='Драма';}
function sessionExpiredFeedback(){
  return `<div class="catalog-feedback" role="alert">${icon('user')}<h2>Сессия истекла</h2><p>Войдите в аккаунт снова, чтобы продолжить.</p><div class="catalog-feedback-actions od-cluster">${button('session-login','Войти снова','user','btn primary')}${button('choose-genres','К жанрам','','btn')}</div></div>`;
}
function loadingCatalogStage(label,withSort=false){
  return `<section class="catalog home-catalog home-redesign tv-catalog-stage ${withSort?'browse-catalog':'search-results'}" aria-label="${esc(label)}">
    <div class="tv-browse-placeholders" aria-hidden="true" inert>
      <div class="native-skeleton-line"></div><div class="native-skeleton-line"></div><div class="native-skeleton-line"></div>
    </div>
    ${withSort?`<div class="tv-catalog-tools" inert>${browseSortControl()}</div>`:''}
    <section class="home-shelf" aria-busy="true">
      <header class="home-shelf-header od-row"><h1>${esc(label)}</h1></header>
      <div class="home-poster-rail od-rail" inert>${homeLoadingCards(true)}</div>
    </section>
    <span class="sr-only" role="status">${withSort?'Загружаем каталог…':esc(label)}</span>
  </section>`;
}
function browse(){
  if(tvCatalogRoute()&&route.catalogRetrying)return loadingCatalogStage(route.genre,true);
  const items=activeCatalogItems(),failed=genreCatalogError(),expired=genreSessionExpired();
  if(tvCatalogRoute()&&!failed&&!expired&&items.length)return tvCatalogScreen(route.genre,'browse-catalog');
  return `<section class="catalog home-catalog browse-catalog ${expired||failed||!items.length?'catalog-state-page':''}" aria-labelledby="browse-title">${!expired&&!failed&&items.length?`<section id="catalog-inspector" class="catalog-inspector od-row-top" aria-label="О выбранном аниме">${inspectorContent()}</section><div class="home-grid-wrap">${grid(items)}</div>`:`<header class="section-header"><h1 id="browse-title" class="section-title">${esc(route.genre)}</h1></header>${expired?sessionExpiredFeedback():catalogFeedback(failed)}`}</section>`;
}
// Для запуска, истории и перехода к соседям важен номер, а не индекс в сетке.
function episodeNumbersDescending(a){
  // Только старые демонстрационные карточки без записей используют счётчик для макета списка.
  const supplied=Array.isArray(a.episodeRecords)?a.episodeRecords.map(e=>e.number):a.episodeNumbers;
  const numbers=Array.isArray(supplied)?supplied:Array.from({length:Math.max(0,Number(a.episodes)||0)},(_,i)=>i+1);
  return [...new Set(numbers.filter(n=>Number.isFinite(n)&&n>0))].sort((a,b)=>b-a);
}
// Один источник номера, подписи и отметки просмотра для страницы аниме и плеера.
function episodeWatched(a,n){
  return nativeAccount()&&(a.episodeRecords?.find(e=>e.number===n)?.isWatched||watched.has(a.id+':'+n));
}
function episode(a,n,picker=false){
  return episodeTile(a,n,{
    picker,current:picker&&n===Number(route.episode),seen:episodeWatched(a,n)
  });
}
// Если источник дал маршрут, значение — фильтр, доступный с пульта.
// Остальные метаданные показываем как текст и пропускаем при навигации.
// Прототип фильтрует локальные записи. При подключении парсера передавать реальные
// ссылки фильтров из сайта, а не конструировать адрес режиссёра/года по подписи.
// Проверенный пример источника (карточка Фрирен, 22.10.2026):
// https://v31.astar.bz/9576-provozhayuschaya-v-posledniy-put-friren-sousou-no-frieren.html
// Метаданные находятся в .news_text ul.head > li: подпись поля в <b>, фильтры в <a href>.
// • Год выпуска «2023» → /filter/year/2023/ (аниме за выбранный год).
// • Жанр «Драма» → /filter/janrs/%C4%F0%E0%EC%E0/ (аниме того же жанра).
// • Режиссёр «Кэйитиро Сайто» →
//   /filter/director/%CA%FD%E9%E8%F2%E8%F0%EE+%D1%E0%E9%F2%EE/ (работы режиссёра).
// Важно: janrs — фактическое написание пути на сайте. Проценты в этих href кодируют
// Windows-1251, а пробелы могут быть «+»: сохранять href, не пересобирать через UTF-8.
// Каждый жанр — самостоятельный фильтр; нажатие открывает отдельную выдачу,
// а не включает несколько условий сразу. После Back восстанавливать кнопку и прокрутку.
// Дополнительно на этой карточке есть ссылки /filter/manga/ и /filter/author/:
// TV-главная поддерживает эти фильтры для записей с подтверждёнными полями author/manga.
// «Озвучка» и «Серии» в проверенной карточке — обычный текст без ссылки:
// не делать их фильтрами только из-за соседства с активными полями.
// Для парсера хранить type, value/label и исходный sourceUrl для каждого фильтра;
// относительный href разрешать относительно адреса карточки, не привязывать к v31 навсегда.
// Иконка Lucide list-filter слева — единая подсказка: это фильтр, а не статичная подпись.
// Сохранять её у года, жанра и режиссёра вместе с текстом и фокусом ТВ-пульта.
// Год/каждый жанр/режиссёр в карточке — именно CatalogFilter, а не сортировка.
// Они открывают browse с filterType/value, где доступна одна и та же CatalogSort.
// Сохранять исходный href как CatalogFilter.path и применять сортировку вместе с ним,
// не сбрасывать выбранный жанр/режиссёра/год при смене criterion/ascending.
// Один renderer metadataFilter() и один класс .metadata-chip для ВСЕХ типов фильтров.
// Не заводить отдельные стили кнопок года, жанра или режиссёра.
function metadataFilter(c,type,value,key){
  const field=type==='genre'?'janrs':type;
  const label=esc(value);
  // В снимке имя и роль должны совпасть с реальной ссылкой. Для набора
  // ручных примеров оставляем только явно заданные локальные связи.
  const source=c.sourceFilters?.find(filter=>
    normalizeSearch(filter.label)===normalizeSearch(value)&&filter.sourceUrl?.includes('/filter/'+field+'/'));
  const path=source?.sourceUrl.match(/\/filter\/[^?#]+/)?.[0]||'';
  if(!path&&c.id.startsWith('site-'))return `<span class="metadata-text">${label}</span>`;
  return button('filter',label,'','btn metadata-chip',`data-filter-type="${esc(type)}" data-filter-path="${esc(path)}" data-filter-value="${esc(value)}" data-focus="${esc(key)}" aria-label="${esc('Показать аниме: '+value)}"`);
}
// Для будущих ИИ: в полной карточке избранное переключается прямым запросом,
// БЕЗ правой панели. Панель favoriteSheet — отдельный сценарий долгого нажатия
// на постер каталога. Не объединять эти действия при переносе во Flutter.
// Состояние, текст и Lucide-иконку менять только после успешного ответа;
// при ошибке сохранять прежнее состояние и разрешать повтор. Сейчас запрос имитируется.
const pendingFavorites=new Set();
// The longest label reserves the same amount of space before and after loading.
function detailFavoriteSlot(action=''){
  if(!nativeAccount())return '';
  return `<span class="detail-favorite-slot"><span class="btn ${action?'detail-favorite-reserve':'detail-skeleton'}" aria-hidden="true" inert>${icon('heart')}<span>В избранном</span></span>${action}</span>`;
}
function syncDetailFavorite(id){
  const b=document.querySelector('[data-action="favorite-toggle"]');
  if(!b||b.dataset.id!==id)return;
  const {busy,saved,label,glyph,hint}=favoriteState(id);
  b.innerHTML=icon(glyph)+'<span>'+label+'</span>';
  b.title=hint;b.setAttribute('aria-label',hint);
  b.setAttribute('aria-pressed',String(saved));
  b.setAttribute('aria-busy',String(busy));
  b.setAttribute('aria-disabled',String(busy));
}
// Независимо от того, открыта ли панель, один запрос принадлежит аккаунту и тайтлу.
// В живой версии меняем статус только после подтверждения источником.
async function changeFavorite(id,action){
  if(!nativeAccount()){requestNativeLogin({favorite:id});return;}
  if(pendingFavorites.has(id)||!item(id))return;
  const scope=fav,adding=!scope.has(id);
  pendingFavorites.add(id);
  syncDetailFavorite(id);
  if(action){
    action.setAttribute('aria-busy','true');action.setAttribute('aria-disabled','true');
    action.innerHTML=icon('loading')+'<span>Сохраняем…</span>';
  }
  await new Promise(resolve=>setTimeout(resolve,600));
  if(fav!==scope||!nativeAccount())return;
  pendingFavorites.delete(id);
  const index=route.name==='favorites'?activeCatalogItems().findIndex(a=>a.id===id):-1;
  adding?fav.add(id):fav.delete(id);
  saveFavorites();syncDetailFavorite(id);
  nativeLog('Избранное обновлено');
  const pending=$('.favorite-panel button[data-action="favorite"]');
  const update=()=>{
    if(route.name==='favorites')restoreFavoriteSelection(index);
    else syncFavoriteRibbon(id);
    if(route.name!=='player')toast(adding?'Добавлено в избранное':'Удалено из избранного',adding?'heart':'heartMinus');
  };
  if(pending?.dataset.id===id&&!pending.closest('[data-closing]'))closeSheet(true,update);
  else if(route.name==='favorites'&&$('.overlay'))route.favoriteRefresh={index};
  else update();
}
function restoreFavoriteSelection(index){
  const items=activeCatalogItems(),key=currentKey(),scroll=$('#main')?.scrollTop||0;
  const selected=items.find(a=>'card-'+a.id===key)||items.find(a=>a.id===selectedFavoritesId)||
    items[Math.min(Math.max(0,index),items.length-1)];
  selectInspectorId(selected?.id||null);
  const target=key.startsWith('nav-')?key:selected?'card-'+selected.id:'home';
  if(!selected)rememberTvRailOffset(0);
  render(target,scroll);
  if(tvCatalogRoute()&&document.activeElement?.matches('.home-poster-card'))revealHomeCard(document.activeElement,true);
}
function syncFavoriteRibbon(id){
  for(const poster of document.querySelectorAll('.poster-card[data-action="detail"]')){
    if(poster.dataset.id!==id)continue;
    const slot=poster.querySelector('.poster-wrap');
    const saved=route.name!=='favorites'&&nativeAccount()&&fav.has(id);
    const label=poster.getAttribute('aria-label').replace(/\. В избранном$/,'');
    poster.setAttribute('aria-label',label+(saved?'. В избранном':''));
    if(!saved){slot.querySelector('.media-card-favorite')?.remove();continue;}
    if(!slot.querySelector('.media-card-favorite')){
      slot.insertAdjacentHTML('beforeend',favoriteRibbon());
      animateUI(slot.querySelector('.media-card-favorite'),[{transform:'translateY(-65%)',opacity:0},{transform:'translateY(0)',opacity:1}],240);
    }
  }
}
function detailFilters(a,c){
  const genres=c.genres||a.genre||[];
  const extra=(type,label,value)=>value?`<div class="detail-filter-row"><span class="detail-filter-label" id="detail-${type}-label">${label}</span><div class="od-cluster" role="group" aria-labelledby="detail-${type}-label">${metadataFilter(c,type,value,'detail-'+type)}</div></div>`:'';
  return `<div class="detail-filters od-stack">${genres.length?`<div class="detail-filter-row"><span class="detail-filter-label" id="detail-genres-label">Жанры</span><div class="od-cluster" role="group" aria-labelledby="detail-genres-label">${genres.map((g,i)=>metadataFilter(c,'genre',g,'detail-genre-'+i)).join('')}</div></div>`:''}${extra('director','Режиссёр',c.director)}${extra('author','Автор',c.author)}${extra('manga','Манга',c.manga)}</div>`;
}

// Название тайтла расположено над постером и информацией; размер --home-title,
// как у выбранного аниме в информационной панели главной. Не возвращать display-размер.
// Публикация: сообщение о серии и дата идут отдельным блоком НИЖЕ описания.
// Для будущих ИИ/парсера: брать готовый текст даты из .date-icon на странице тайтла.
// Пример Фрирен: «22-03-2024, 19:05». Сохранять строку в publishedAt как есть.
// НЕ использовать Date/DateTime, локализацию, часовые пояса, «сегодня/вчера» или
// собственный пересчёт/форматирование. Это дата публикации сайта, не дата выхода серии.
// Выводить текст безопасно через esc(); отсутствующую дату скрывать, не вычислять.
function detailPublication(c){
  if(!c.updateText&&!c.publishedAt)return '';
  return `<aside class="detail-update od-stack" aria-label="Обновление и публикация">${publicationText({...c,updateText:releaseNotice(c)},'detail-publication-message','detail-publication-date')}</aside>`;
}
// Постер находится внутри раскрываемых сведений; переход Hero отключён.
// UI Kit: ссылки франшизы идут ПОСЛЕ описания, публикации и сведений, ПЕРЕД сериями.
// Нет ссылок — нет заголовка, пустой секции или лишнего отступа. Фокус обязателен.
// Пункты могут быть сезонами, частями, OVA/ONA, спецвыпусками и фильмами.
// Всегда показывать исходный label сайта целиком: НЕ сокращать ТВ-N до «N сезон».
// Пример /10911-.html: «Блич [ТВ-2] Часть 1» … «Блич [ТВ-2] Часть 4» —
// прежнее сокращение делало четыре разных пункта одинаковыми «2 сезон».
// Исходные label/url и порядок DOM сохранять; не определять формат по догадке.
// «Открыто» — только отметка текущей страницы по стабильному ID, не статус просмотра.
// Она не меняет историю эпизодов, не отправляет запрос и не создаёт повторный переход.
// Если ID неизвестен, не отмечать ни один пункт; не сравнивать названия.
// В Flutter переходить через загрузчик полной карточки по sourceUrl, не открывать браузер.
function detailWatchOrder(c){
  // Связанные сезоны: компактные chip-кнопки по содержимому, source order и Wrap.
  // Known source IDs resolve across catalog and related details; unknown parts stay text,
  // matching native canOpen=false, until their native repository data is connected.
  const links=(c.watchOrder||[]).filter(entry=>entry.label&&/^https?:\/\//i.test(entry.url));
  if(!links.length)return '';
  const sourceId=c.sourceId||(route.id==='frieren'?'9576':'');
  return `<section class="detail-watch-order" aria-labelledby="watch-order-title"><h2 id="watch-order-title">Смотреть также</h2><ol class="watch-order-list od-cluster">${links.map((entry,i)=>{
    let pageId;
    try{pageId=new URL(entry.url).pathname.match(/^\/(\d+)(?:-|\.html|\/|$)/)?.[1]}catch{return ''}
    const current=!!sourceId&&!!pageId&&pageId===String(sourceId);
    const id=pageId==='9576'?'frieren':[...siteCatalogItems,...relatedTitles].find(a=>String(a.sourceId)===pageId)?.id;
    const label=esc(entry.label)+(current?' · Открыто':'');
    if(current)return `<li><span class="native-watch-order-unavailable is-current" aria-current="page">${label}</span></li>`;
    return `<li>${id?button('detail',label,'','btn watch-order-link',`data-id="${esc(id)}" data-focus="watch-order-${i}"`):`<p class="native-watch-order-unavailable">${label}</p>`}</li>`;
  }).join('')}</ol></section>`;
}
// На странице сериала нет «следующей серии»: запуск только из карточек выпусков.
// TV disclosure хранится в route, поэтому возврат из фильтра сохраняет раскрытие.
// Mobile and TV retain independent disclosure state when viewport mode changes.
const detailDisclosureOpen=()=>!!route[isCompactUI()?'mobileDetailsOpen':'detailsOpen'];
let detailDisclosureMotion=null;
function cancelDetailDisclosureMotion(){
  detailDisclosureMotion?.cancel();detailDisclosureMotion=null;
  $('#detail-information')?.classList.remove('is-animating');
}
function syncDetailDisclosureLayout(){
  const panel=$('#detail-information'),toggle=$('[data-action="detail-disclosure-toggle"]');
  if(!panel||!toggle)return;
  cancelDetailDisclosureMotion();
  const visible=detailDisclosureOpen();
  toggle.hidden=false;
  if(!visible&&panel.contains(document.activeElement))toggle.focus({preventScroll:true});
  panel.hidden=!visible;panel.inert=!visible;panel.toggleAttribute('inert',!visible);
  toggle.setAttribute('aria-expanded',String(visible));
  toggle.querySelector('span').textContent=toggle.getAttribute('aria-expanded')==='true'?'Свернуть':'Об аниме';
}
function syncStory(){
  const story=$('.detail-information:not([hidden]) .detail-description');
  if(!story)return;
  const text=story.querySelector('p'),toggle=story.querySelector('.native-description-toggle');
  const mobile=isCompactUI();
  toggle.hidden=!mobile||(!route.storyOpen&&text.scrollHeight<=text.clientHeight+2);
  story.tabIndex=!mobile&&(story.offsetHeight>innerHeight*.22||!!$('.no-playlist'))?0:-1;
}
function moveStory(direction){
  const main=$('#main'),story=$('.detail-description');
  const {top,bottom}=story.getBoundingClientRect();
  const limit=main.clientHeight*.09;
  const remainder=direction>0?bottom+limit-main.clientHeight:limit-top;
  if(remainder<2)return false;
  main.scrollTop+=direction*Math.min(remainder,main.clientHeight*.75);
  return true;
}
function toggleDetailDisclosure(open=!detailDisclosureOpen()){
  if(route.name!=='detail')return;
  const panel=$('#detail-information'),toggle=$('[data-action="detail-disclosure-toggle"]');
  if(!panel||!toggle)return;
  // Capture the current animated size before cancellation: rapid toggles reverse
  // from the visible height, rather than snapping to the fully open/closed state.
  const startHeight=panel.hidden?0:panel.getBoundingClientRect().height;
  const startOpacity=panel.hidden?0:Number(getComputedStyle(panel).opacity);
  cancelDetailDisclosureMotion();route[isCompactUI()?'mobileDetailsOpen':'detailsOpen']=!!open;
  toggle.setAttribute('aria-expanded',String(!!open));
  toggle.querySelector('span').textContent=toggle.getAttribute('aria-expanded')==='true'?'Свернуть':'Об аниме';
  // Закрываемая область сразу покидает фокус; анимация не оставляет невидимых кнопок.
  if(!open&&panel.contains(document.activeElement))focus('detail-more',true);
  panel.hidden=false;panel.inert=!open;panel.toggleAttribute('inert',!open);
  // The content is already in the local snapshot. Reveal it without a fake request
  // or skeleton flash. Animate measured height so the episode grid moves smoothly.
  if(open)syncStory();
  const endHeight=open?panel.scrollHeight:0;
  panel.classList.add('is-animating');
  const animation=animateUI(panel,[
    {height:startHeight+'px',opacity:startOpacity},
    {height:endHeight+'px',opacity:open?1:0}
  ],open?motion.page:motion.reverse,motion.enter);
  if(!animation){panel.hidden=!open;panel.classList.remove('is-animating');return;}
  detailDisclosureMotion=animation;
  animation.finished.then(()=>{
    if(detailDisclosureMotion!==animation||!panel.isConnected)return;
    detailDisclosureMotion=null;panel.hidden=!detailDisclosureOpen();
    panel.classList.remove('is-animating');
    // No fixed height remains: wrapping, font scaling and mobile stay natural.
  }).catch(()=>{});
}
// Разворачиваем полученный список локально. Самый ранний выпуск может быть далеко не первым.
// Descending numbers also handle gaps; explicit history keys take precedence in render().
function episodeList(a){
  const list=episodeNumbersDescending(a);
  return route.firstEpisodes?list.reverse():list;
}
function episodeOrderButton(){
  const first=!!route.firstEpisodes;
  return button('episode-order',first?'С начала списка':'С конца списка',first?'up':'down','btn episode-order',
    `aria-label="Серии. ${first?'С начала списка. Показать с конца':'С конца списка. Показать с начала'}"`);
}
function toggleEpisodeOrder(){
  if(route.name!=='detail')return;
  const grid=$('.episode-card-grid'),control=$('.episode-order');
  if(!grid||!control)return;
  route.firstEpisodes=!route.firstEpisodes;
  for(const card of [...grid.children].reverse())grid.append(card);
  control.outerHTML=episodeOrderButton();
  if(!isCompactUI())focus('episode-order');
  if(!reducedMotion.matches)animateUI(grid,[{opacity:.55,transform:'translateY(5px)'},{opacity:1,transform:'none'}],motion.fast);
}
function detailInitialFocus(){
  if(nativeState.detailStatus==='error')return 'retry-detail';
  const first=episodeList(item(route.id))[0];
  if(first!==undefined)return 'episode-'+first;
  if(nativeAccount())return 'favorite-toggle';
  return $('.detail-information [data-action="filter"]')?.dataset.focus||'return-from-empty';
}
function detail(){
  const a=item(route.id);
  if(nativeState.detailStatus==='loading')return nativeDetailLoading(a);
  if(nativeState.detailStatus==='error')return nativeDetailError(a);
  const c=catalogRecord(a),numbers=episodeList(a);
  const seen=numbers.filter(n=>episodeWatched(a,n)).length;
  const rating=scoreOf(c);
  const description=homeDescriptionText(c)||a.desc;
  // При пустом плейлисте полезнее сразу показать сведения. Back возвращает в каталог.
  const infoOnly=!numbers.length;
  const visible=infoOnly||detailDisclosureOpen();
  const topBack=infoOnly&&!nativeAccount()&&!isCompactUI()&&!c.sourceFilters?.length;
  return `<div class="detail-page${infoOnly?' no-playlist':''}" data-art="${esc(a.id)}" style="--series-art:url(assets/${esc(a.id)}.jpg)">
    ${infoOnly?unavailableNotice():tvRelease(c)}
    <h1 id="anime-title" class="anime-title detail-title ${titleSize(a.title)}">${esc(displayTitle(a.title))}</h1>
        <div class="actions detail-actions" ${infoOnly&&!nativeAccount()&&!topBack?'hidden':''}>
          ${topBack?button('back','Вернуться','back','btn','data-focus="return-from-empty"'):infoOnly?'':button('detail-disclosure-toggle',visible?'Свернуть':'Об аниме','chevron-right','btn detail-more',`data-focus="detail-more" aria-controls="detail-information" aria-expanded="${visible}"`)}
          ${detailFavoriteSlot(favoriteControl(a.id))}
        </div>
        <section id="detail-information" class="detail-information od-stack" role="region" aria-label="Подробная информация о сериале" ${visible?'':'hidden inert'}>
    <section class="detail-intro" aria-labelledby="anime-title">
      <div class="detail-poster">${poster(a)}</div>
      <div class="detail-overview od-stack">
        ${rating!==null?`<div class="detail-filter-row detail-rating-row"><span class="detail-filter-label">Рейтинг</span><div class="od-cluster"><span class="detail-rating native-rating" aria-label="Рейтинг ${rating.toFixed(1).replace('.',',')} из 10">${icon('star')}<strong>${rating.toFixed(1).replace('.',',')}</strong><span class="detail-rating-scale">/ 10</span></span></div></div>`:''}
        ${a.year?`<div class="detail-filter-row"><span class="detail-filter-label" id="detail-year-label">Год</span><div class="od-cluster" role="group" aria-labelledby="detail-year-label">${metadataFilter(c,'year',String(a.year),'detail-year')}</div></div>`:''}
        ${[["Формат",detailFormat(c)],["Озвучка",audioVariant(c)]].filter(([,text])=>text).map(([caption,text])=>`<div class="detail-filter-row detail-format"><span class="detail-filter-label">${caption}</span><span>${esc(text)}</span></div>`).join('')}
        ${detailFilters(a,c)}
      </div>
    </section>
          ${description?`<section class="detail-description ${route.storyOpen?'is-expanded':''}" aria-labelledby="description-title" data-focus="story" tabindex="-1">
            <h2 id="description-title">Сюжет</h2><p>${esc(description)}</p>
            <button type="button" class="native-description-toggle touch-only" data-action="description-toggle" data-id="${a.id}" data-focus="description-toggle" aria-expanded="${!!route.storyOpen}">${route.storyOpen?'Свернуть':'Читать дальше'}</button>
          </section>`:''}
          ${detailPublication(c)}
    ${detailWatchOrder(c)}
    </section>
    ${numbers.length?`<section class="detail-episodes" aria-label="Выпуски">
      <div class="section-head"><h2 id="episodes-title">Серии</h2>
        ${seen?`<span class="tv-seen">${icon('check')}Просмотрено ${seen} из ${numbers.length}</span>`:''}
        ${numbers.length>1?episodeOrderButton():''}
      </div>
      <div class="od-grid episode-card-grid" data-grid>${numbers.map(n=>episode(a,n)).join('')}</div>
    </section>`:topBack||isCompactUI()?'':`<section class="detail-episodes"><div class="catalog-feedback episode-empty">
      ${button('back','Вернуться','back','btn','data-focus="return-from-empty"')}
    </div></section>`}
  </div>`;
}
// TV Login / UI Kit: общий AppColors, AppMotion, радиусы controls и Lucide AppIcon.
// ТВ — основной сценарий: форма в безопасной области, крупный текст и явный фокус.
// Во Flutter OK на TextField открывает системную ТВ-клавиатуру; не рисовать свою
// клавиатуру в HTML. Up/Down перемещают фокус, Left/Right редактируют текст.
// Кнопка глаза меняет только видимость пароля; не перестраивать форму, не терять ввод.
// Важно: авторизация пока локальная имитация. Учётные данные НЕ отправлять/сохранять
// и не выводить в консоль. Подключение реального AuthRepository — отдельная работа.
// Технические пояснения остаются здесь, не возвращать их в пользовательский экран.
function login(){
  return `<main class="login tv-login">
    ${entryArt()}<section class="login-copy" aria-label="AniStar TV">${brand()}</section>
    <form class="login-form" id="login" novalidate autocomplete="off" aria-labelledby="login-title">
      <h1 id="login-title">Вход в аккаунт</h1>
      <p class="login-note">Для демо придумайте логин и пароль.</p>
      ${loginField()}
      ${loginField(true)}
      <div id="auth-error" class="auth-feedback" role="alert"></div>
      <div class="login-actions od-stack">
        <button class="btn primary" type="submit" data-action="login-submit" data-focus="login-submit">Войти</button>
        ${button('cancel-login','Отмена','','btn login-guest','data-focus="login-guest"')}
      </div>
    </form>
  </main>`;
}
// Однозначные вертикальные переходы пульта. Глаз доступен вправо в конце пароля
// или через Tab; в остальном стрелки Left/Right продолжают редактировать поле.
document.addEventListener('keydown',e=>{
  if(route.name!=='login'||$('.overlay'))return;
  const key=currentKey(),rows=['username','password','login-submit','login-guest'];
  if(e.key==='ArrowUp'||e.key==='ArrowDown'){
    const index=key==='toggle-password'?1:rows.indexOf(key);
    if(index<0)return;
    e.preventDefault();e.stopImmediatePropagation();
    focus(rows[Math.max(0,Math.min(rows.length-1,index+(e.key==='ArrowUp'?-1:1)))],true);
  }else if(e.key==='ArrowRight'&&key==='password'&&document.activeElement.selectionEnd===document.activeElement.value.length){
    e.preventDefault();e.stopImmediatePropagation();focus('toggle-password',true);
  }else if(e.key==='ArrowLeft'&&key==='toggle-password'){
    e.preventDefault();e.stopImmediatePropagation();focus('password',true);
  }
},true);

// TV Player / UI Kit. Компоновка из Flutter PlayerOverlay:
// lib/packages/features/player/presentation/widgets/player_overlay.dart.
// Панели серий и качества открываются из шапки. В центре — просмотр и перемотка.
// PlayerOverlay: актуальная Flutter-компоновка содержит Back-иконку и на ТВ.
// 4 секунды — таймер исходного Flutter player_screen.dart. На паузе/в панели
// управление не скрывать. Скрытые кнопки исключать из фокуса, OK/стрелки возвращают UI.
// Один тихий локальный WebM для макета. Привязываем только по выбору серии.
// В production этим управляет PlaybackSession. Смена качества здесь визуальная.
let playerControlsTimer=null,playerControlsVisible=true,playerTransportKey='toggle';
let playerSeek=null,mediaEpisodeKey='';
const testVideo=document.createElement('video');
testVideo.className='player-video';
testVideo.playsInline=true;testVideo.tabIndex=-1;testVideo.preload='none';
testVideo.setAttribute('aria-label','Демонстрационное видео — поезд в сумерках');
const demoClip='assets/night-rail.webm';
const demoCases=new Set(new URLSearchParams(location.search).getAll('demo'));
const previewMinutes=Number(new URLSearchParams(location.search).get('minutes'));
let demoTrack=null;
// Только в витрине и по прямой демо-ссылке. Повторяем один локальный WebM,
// чтобы оценивать длинные выпуски без второй копии видео и внешних запросов.
// В обычном просмотре шкала всегда берёт длительность из самого файла.
function repeatedClip(video,seconds){
  let offset=0;
  return {
    get offset(){return offset;},
    get duration(){return video.duration?seconds:0;},
    get currentTime(){return offset+video.currentTime;},
    set currentTime(value){
      const span=video.duration;
      offset=Math.max(0,Math.min(seconds-span,Math.floor(value/span)*span));
      video.currentTime=value-offset;
    },
    advance(){
      const next=offset+video.duration;
      if(next>=seconds)return false;
      this.currentTime=next;
      return true;
    }
  };
}
nativeState.failStartup=demoCases.has('startup-error');
nativeState.failDetail=demoCases.has('detail-error');
let attemptedPlayback=false;
let mediaState='ready',mediaFailureText='',simulatedVideoFailure=false,mediaStateTimer=null;
// Временное ожидание сегмента не мешает выбрать другую позицию.
function playerInteractive(){return mediaState==='ready'||mediaState==='buffering';}
function renderPlaybackFeedback(){
  const main=$('.tv-player'),stage=$('#playback-feedback');
  if(route.name!=='player'||!main||!stage)return;
  const failed=mediaState==='error',busy=mediaState==='loading';
  main.classList.toggle('has-video-error',failed);
  main.dataset.mediaState=mediaState;
  const center=main.querySelector('.mobile-player-center');
  if((busy||mediaState==='buffering')&&!playerControlsVisible)showPlayerControls(false);
  if(center){center.inert=failed||busy||!playerControlsVisible;center.setAttribute('aria-hidden',String(failed||busy||!playerControlsVisible));}
  stage.setAttribute('aria-busy',String(busy));
  stage.innerHTML=failed?`<section class="playback-feedback playback-failure" role="alert" aria-labelledby="video-error-title">${icon('alert')}<h2 id="video-error-title">Не удалось загрузить видео</h2><p>${esc(mediaFailureText)}</p>${button('retry-video','Повторить','refresh','btn primary')}</section>`:busy?`<div class="playback-feedback playback-wait" role="status">${icon('loading')}<p>Загружаем видео…</p></div>`:'';
  const controls=main.querySelector('.playback');
  if(controls){controls.inert=failed||!playerControlsVisible;controls.inert?controls.setAttribute('aria-hidden','true'):controls.removeAttribute('aria-hidden');}
  if(failed){clearTimeout(playerControlsTimer);showPlayerControls(false);focus('retry-video',true);}
}
function setMediaState(next,message=''){
  clearTimeout(mediaStateTimer);mediaStateTimer=null;
  if(simulatedVideoFailure&&next!=='error')return;
  mediaState=next;mediaFailureText=message;
  if(!playerInteractive())playerSeek?.deactivate();
  if(next!=='ready')clearTimeout(playerControlsTimer);
  renderPlaybackFeedback();
  if(next==='ready'){
    if(!isCompactUI()&&playerControlsVisible&&!$('.overlay')&&
      (document.activeElement===document.body||document.activeElement?.matches('.tv-player')))focus('toggle',true);
    armPlayerControls();
  }
}
function scheduleMediaWait(next){
  if(route.name!=='player'||simulatedVideoFailure||mediaState==='error')return;
  clearTimeout(mediaStateTimer);
  mediaStateTimer=setTimeout(()=>{if(route.name==='player'&&!simulatedVideoFailure){if(testVideo.paused){allowPausedStart();return;}setMediaState(next);}},300);
}
function retryVideo(){
  if(route.name!=='player'||mediaState!=='error')return;
  simulatedVideoFailure=false;
  setMediaState('loading');
  if(!testVideo.hasAttribute('src')||testVideo.error)testVideo.src=demoClip;
  if(isCompactUI())focus('player-surface',true);
  toggleMedia();
}
function reportMediaFailure(error){
  if(route.name!=='player'||simulatedVideoFailure)return;
  const code=testVideo.error?.code;
  if(error?.name==='AbortError'||code===1)return;
  playing=false;syncMediaButton();showPlayerControls();
  let message;
  if(error?.name==='NotAllowedError')message='Браузер не разрешил запуск. Нажмите «Повторить», чтобы запустить видео.';
  else if(code===2)message='Проверьте подключение к интернету и попробуйте ещё раз.';
  else if(code===3)message='Не удалось прочитать видео. Попробуйте загрузить его ещё раз.';
  else if(code===4||error?.name==='NotSupportedError')message='Источник недоступен или формат не поддерживается. Попробуйте ещё раз.';
  else message='Не удалось начать воспроизведение. Попробуйте ещё раз.';
  testVideo.pause();setMediaState('error',message);
}
function syncMediaButton(){
  if(route.name!=='player')return;
  const b=document.querySelector('[data-action="toggle"]');if(!b)return;
  const label=playing?'Пауза':'Воспроизвести';
  b.innerHTML=icon(playing?'pause':'play')+`<span class="sr-only">${label}</span>`;
  b.setAttribute('aria-label',label);b.setAttribute('title',label);b.setAttribute('aria-pressed',String(playing));
}
function mountTestVideo(){
  if(route.name!=='player'){
    releasePlayerOrientation();clearTimeout(mediaStateTimer);mediaEpisodeKey='';
    demoTrack=null;testVideo.pause();return;
  }
  const key=route.id+':'+route.episode;
  const changed=mediaEpisodeKey!==key;
  if(changed){
    demoTrack=demoCases.has('seek')&&[24,60].includes(previewMinutes)?repeatedClip(testVideo,previewMinutes*60):null;
    playerTransportKey=centerKey='toggle';
    clearTimeout(mediaStateTimer);
    mediaEpisodeKey=key;
    simulatedVideoFailure=demoCases.has('video-error')&&!attemptedPlayback;
    attemptedPlayback=true;
    mediaState=simulatedVideoFailure?'error':testVideo.readyState>=2?'ready':'loading';
    mediaFailureText=simulatedVideoFailure?'Повторите попытку или выберите другую серию.':'';
    if(testVideo.readyState)testVideo.currentTime=0;
  }
  const host=$('.tv-player');if(host&&!host.contains(testVideo))host.prepend(testVideo);
  playerSeek=window.AniStarSeek.attach({
    root:host,video:testVideo,track:demoTrack||testVideo,reduced:reducedMotion,
    available:()=>route.name==='player'&&playerInteractive()&&!app.inert,
    reveal:()=>{cancelPlayerTap();showPlayerControls(false);},idle:armPlayerControls
  });
  syncMediaButton();renderPlaybackFeedback();
  if(simulatedVideoFailure){testVideo.pause();return;}
  // Прямая ссылка из handoff. Обычный запуск серии всегда начинается с нуля.
  if(changed&&demoCases.delete('seek')){
    const preview=route;
    testVideo.addEventListener('loadedmetadata',()=>{
      if(route!==preview||!Number.isFinite(testVideo.duration))return;
      const track=demoTrack||testVideo;
      track.currentTime=track.duration/2;
      if(!isCompactUI()&&!app.inert)focus('timeline',true);
    },{once:true});
    testVideo.preload='auto';
    testVideo.src=demoClip;
    return;
  }
  if(!testVideo.hasAttribute('src')||testVideo.error)testVideo.src=demoClip;
  if(changed&&testVideo.paused)toggleMedia();
}
function toggleMedia(){
  if(route.name!=='player'||simulatedVideoFailure||mediaState==='error')return;
  if(!testVideo.paused){testVideo.pause();return;}
  if(testVideo.ended)(demoTrack||testVideo).currentTime=0;
  if(testVideo.readyState<2)scheduleMediaWait('loading');
  const key=mediaEpisodeKey;
  testVideo.play().catch(error=>{if(key===mediaEpisodeKey)reportMediaFailure(error);});
}
// Некоторые WebView до первого нажатия отдают только метаданные.
 // Не прячем кнопку запуска в ожидании canplay при остановленном видео.
function allowPausedStart(){
  clearTimeout(mediaStateTimer);
  mediaStateTimer=setTimeout(()=>{
    if(route.name==='player'&&testVideo.paused&&mediaState==='loading'&&!testVideo.error)setMediaState('ready');
  },1200);
}
testVideo.addEventListener('loadedmetadata',()=>{
  if(route.name==='player'&&testVideo.paused&&mediaState==='loading')setMediaState('ready');
});
testVideo.addEventListener('play',()=>{if(route.name!=='player'||simulatedVideoFailure){testVideo.pause();return;}playing=true;syncMediaButton();armPlayerControls();});
testVideo.addEventListener('pause',()=>{if(!testVideo.paused)return;playing=false;syncMediaButton();if(route.name==='player'){if(mediaState==='buffering')setMediaState('ready');showPlayerControls();}});
testVideo.addEventListener('ended',()=>{
  if(route.name==='player'&&demoTrack?.advance()){toggleMedia();return;}
  playing=false;syncMediaButton();showPlayerControls();
});
testVideo.addEventListener('error',()=>reportMediaFailure(testVideo.error));
testVideo.addEventListener('loadstart',()=>scheduleMediaWait('loading'));
testVideo.addEventListener('waiting',()=>scheduleMediaWait(testVideo.currentTime>0?'buffering':'loading'));
testVideo.addEventListener('stalled',()=>{if(playing)scheduleMediaWait('buffering');});
testVideo.addEventListener('canplay',()=>{if(route.name==='player')setMediaState('ready');});
testVideo.addEventListener('playing',()=>{if(route.name==='player')setMediaState('ready');});
// Один набор кнопок для пульта и касаний. При повороте видео остаётся в DOM.
function player(){
  const a=item(route.id),n=Number(route.episode);
  const name=a.episodeRecords?.find(e=>e.number===n)?.title?.trim();
  const caption=name&&name.toLowerCase()!=='серия '+n?' · '+name:'';
  const adjacent=(key,label)=>{
    const other=nativeAdjacentEpisode(a,n,key);
    if(other===null)return '';
    return button(key,'Серия '+other,key,'btn player-control adjacent-episode player-frame',`aria-label="${label}, ${other}"`);
  };
  return `<main class="player tv-player" tabindex="-1" data-focus="player-surface" aria-label="Видеоплеер">
    <div class="player-chrome">
      <header class="player-top">
        ${button('back','К сериям','back','btn player-back player-frame','aria-label="К сериям" title="К сериям"')}
        <div class="od-field">
          <h1 class="player-title" title="${esc(displayTitle(a.title))}">${esc(displayTitle(a.title))}</h1>
          <span class="player-episode">Серия ${n}${esc(caption)}</span>
        </div>
        <div class="mobile-player-tools" role="group" aria-label="Серия и качество">
          ${button('episodes','Серии','episodeList','btn player-control episodes-control player-frame','aria-label="Выбрать серию"')}
          ${button('quality',quality,'playerSettings','btn player-quality player-frame',`aria-label="Качество: ${quality}" title="Качество видео"`)}
        </div>
        ${button('rotate-player','Повернуть экран','rotateScreen','btn touch-only player-rotate player-frame','aria-label="Повернуть экран"')}
      </header>
      <div class="mobile-player-center" role="group" aria-label="Воспроизведение и перемотка">
        ${seekControl('rewind')}
        ${playerControl('toggle',playing?'Пауза':'Воспроизвести',playing?'pause':'play',`aria-pressed="${playing}"`)}
        ${seekControl('forward')}
      </div>
      <div id="playback-feedback" class="player-stage" aria-live="polite"></div>
      <section class="playback" aria-label="Управление воспроизведением">
        ${seekLine()}
        <div class="controls"><div class="transport player-transport">
          <div class="player-time od-nowrap" aria-label="Время воспроизведения"><span id="position">0:00</span><span class="player-time-total" id="duration"> / —:—</span><span class="buffer-wait" role="status">${icon('loading')}<span>Буферизация…</span></span></div>
          ${adjacent('previous','Предыдущая серия')}${adjacent('next','Следующая серия')}
        </div></div>
      </section>
    </div>
  </main>`;
}
function arrangePlayerControls(){
  const main=$('.tv-player'),handheld=!!main&&(isCompactUI()||playerFullscreenOwned);
  document.body.classList.toggle('handheld-playback',handheld);
  main?.classList.toggle('handheld-player',handheld);
  if(main)syncRotateLabel();
  const picker=$('.overlay:not([data-closing]) .episode-picker');
  if(main&&picker&&handheld===!!picker.closest('.episode-panel')){
    const selected=currentKey();
    openPlayerEpisodes();
    if(selected.startsWith('episode-'))focus(selected);
  }
}
function syncRotateLabel(){
  const button=$('[data-action="rotate-player"]');if(!button)return;
  const landscape=window.matchMedia('(orientation: landscape)').matches;
  const label=landscape?'Повернуть вертикально':'Повернуть горизонтально';
  button.setAttribute('aria-label',label);button.setAttribute('title',label);
  button.disabled=playerRotationBusy;
}
// Flutter: _rotateScreen() в screens/player_screen.dart использует
// SystemChrome.setPreferredOrientations(portraitUp / landscapeLeft, landscapeRight).
// onRotate передаётся только mobile (_isTv ? null : _rotateScreen).
// WEB: screen.orientation.lock обычно требует fullscreen и поддерживается не везде.
// Используем только реальный API, НЕ имитируем поворот CSS rotate/пересозданием плеера.
// Если превью/браузер запрещает API, сохраняем видео и предлагаем повернуть устройство.
// Полноэкранный режим запрашивается у documentElement: общие панели не исчезают
// за fullscreen-элементом. При выходе из плеера освобождаем только свой lock/fullscreen.
async function rotatePlayer(){
  if(route.name!=='player'||!$('.handheld-player')||playerRotationBusy)return;
  if(typeof screen.orientation?.lock!=='function'){
    toast('Поверните устройство вручную — браузер не поддерживает поворот кнопкой.');return;
  }
  const landscape=window.matchMedia('(orientation: landscape)').matches;
  const origin=route;
  playerRotationBusy=true;syncRotateLabel();
  try{
    if(!document.fullscreenElement){
      if(!document.documentElement.requestFullscreen)throw new Error('Fullscreen unavailable');
      // Удерживаем handheld-layout при изменении ширины fullscreen; роль не становится ТВ.
      playerFullscreenOwned=true;
      await document.documentElement.requestFullscreen();
    }
    if(route!==origin||route.name!=='player'){releasePlayerOrientation();return;}
    await screen.orientation.lock(landscape?'portrait-primary':'landscape');
    playerOrientationLocked=true;
    if(route!==origin||route.name!=='player'){releasePlayerOrientation();return;}
    showPlayerControls(false);
  }catch{
    releasePlayerOrientation();
    if(route===origin)toast('Не удалось повернуть экран. Поверните устройство вручную.');
  }finally{
    playerRotationBusy=false;arrangePlayerControls();syncRotateLabel();
  }
}
function releasePlayerOrientation(){
  if(playerOrientationLocked){try{screen.orientation?.unlock();}catch{}playerOrientationLocked=false;}
  const exit=playerFullscreenOwned&&document.fullscreenElement;
  playerFullscreenOwned=false;
  if(exit)document.exitFullscreen?.().catch(()=>{});
}
document.addEventListener('fullscreenchange',()=>{
  if(!document.fullscreenElement){
    if(playerOrientationLocked){try{screen.orientation?.unlock();}catch{}playerOrientationLocked=false;}
    // В процессе requestFullscreen fullscreenElement ещё может быть пустым.
    if(!playerRotationBusy)playerFullscreenOwned=false;
  }
  arrangePlayerControls();
});
// При повороте сохраняем текущую строку даже если изменилась высота панели.
let layoutFrame=0;
window.addEventListener('resize',()=>{
  if(route.name==='player')syncRotateLabel();
  if(!['player','detail'].includes(route.name))return;
  cancelAnimationFrame(layoutFrame);
  layoutFrame=requestAnimationFrame(()=>{
    const active=document.activeElement;
    if(route.name==='detail')syncStory();
    const card=active?.closest('[data-episode]')||$('.episode-picker [aria-current="step"]');
    if(card&&!card.closest('[inert]'))card.scrollIntoView({block:'nearest',inline:'nearest',behavior:'instant'});
  });
},{passive:true});
function armPlayerControls(){
  clearTimeout(playerControlsTimer);
  if(route.name!=='player'||!playing||!playerControlsVisible||playerSeek?.active()||mediaState!=='ready'||document.hidden||$('.overlay'))return;
  playerControlsTimer=setTimeout(hidePlayerControls,4000);
}
function hidePlayerControls(){
  if(route.name!=='player'||!playing||playerSeek?.active()||mediaState!=='ready'||document.hidden||$('.overlay'))return;
  playerTransportKey=document.activeElement?.closest('.player-chrome')?currentKey():playerTransportKey;
  playerControlsVisible=false;
  const main=$('.tv-player');if(!main)return;
  for(const region of main.querySelectorAll('.player-top,.mobile-player-center,.playback')){region.inert=true;region.setAttribute('aria-hidden','true');}
  main.classList.add('controls-hidden');main.focus({preventScroll:true});
}
function showPlayerControls(restore=true){
  if(route.name!=='player')return;
  const wasHidden=!playerControlsVisible;playerControlsVisible=true;playerSeek?.sync();
  const main=$('.tv-player');if(!main)return;
  main.classList.remove('controls-hidden');
  for(const region of main.querySelectorAll('.player-top,.mobile-player-center,.playback')){region.inert=false;region.removeAttribute('aria-hidden');}
  const center=main.querySelector('.mobile-player-center');if(center)center.inert=!playerInteractive();
  if(mediaState==='error'){const playback=main.querySelector('.playback');playback.inert=true;playback.setAttribute('aria-hidden','true');}
  if(wasHidden&&restore&&!focus(playerTransportKey,true))focus('toggle',true);
  armPlayerControls();
}
// Ряды соответствуют экрану. Выбор в центре сохраняется при переходе к шкале.
let centerKey='toggle';
document.addEventListener('keydown',e=>{
  if(route.name!=='player'||$('.overlay'))return;
  playerSeek?.keydown(e);
  if(e.defaultPrevented||$('.handheld-player'))return;
  const ok=['Enter',' ','Select','Accept'].includes(e.key),arrow=e.key.startsWith('Arrow');
  const media=['MediaPlay','MediaPause','MediaPlayPause'].includes(e.key);
  if(!ok&&!arrow&&!media&&e.key!=='Tab')return;
  const consume=()=>{e.preventDefault();e.stopImmediatePropagation();cancelRemotePress();};
  if(media||(ok&&(!playerControlsVisible||document.activeElement?.matches('#timeline,.tv-player,[data-action="toggle"]')))){
    consume();
    if(e.repeat||!playerInteractive())return;
    // На скрытом видео OK всегда управляет воспроизведением. Не активировать
    // прежний Back или переход серии повторным нажатием.
    if(!playerControlsVisible){showPlayerControls(false);focus('toggle',true);}
    if((e.key==='MediaPlay'&&!testVideo.paused)||(e.key==='MediaPause'&&testVideo.paused))return;
    toggleMedia();return;
  }
  if(!playerControlsVisible){
    consume();showPlayerControls(false);
    focus(e.key==='ArrowDown'?'timeline':e.key==='ArrowUp'?'episodes':'toggle',true);return;
  }
  armPlayerControls();
  if(!arrow)return;
  consume();
  const rows=[['back','episodes','quality'],mediaState==='error'?['retry-video']:['rewind','toggle','forward'],['timeline'],['previous','next']]
    .map(keys=>keys.filter(k=>{
      const node=document.querySelector(`.tv-player [data-focus="${k}"]`);
      return node&&!node.disabled&&!node.closest('[inert]')&&node.getClientRects().length&&getComputedStyle(node).visibility==='visible';
    })).filter(row=>row.length);
  const key=currentKey(),i=rows.findIndex(r=>r.includes(key));
  if(i<0){focus('toggle',true)||focus('retry-video',true)||focus('back',true);return;}
  const row=rows[i],col=row.indexOf(key);
  if(row.includes('toggle'))centerKey=key;
  if(e.key==='ArrowLeft'||e.key==='ArrowRight'){
    const target=row[col+(e.key==='ArrowLeft'?-1:1)];
    if(target)focus(target,true);
    if(!e.repeat&&row.includes('toggle')&&(!target||key==='toggle')){
      playerSeek?.armArrow(e.key,document.activeElement);
    }
    return;
  }
  const next=rows[i+(e.key==='ArrowUp'?-1:1)];
  if(!next)return;
  const target=next.includes('toggle')?centerKey:next.includes('episodes')?
    (key==='rewind'?'back':key==='forward'?'quality':'episodes'):next[0];
  focus(target,true);
},true);
document.addEventListener('pointermove',e=>{
  if(route.name!=='player'||e.pointerType!=='mouse'||!e.target.closest('.tv-player')||$('.overlay')||playerSeek?.active())return;
  showPlayerControls();
  const target=e.target.closest('.tv-player:not(.handheld-player) .player-frame');
  if(target&&!e.buttons&&target!==document.activeElement)target.focus({preventScroll:true});
});
document.addEventListener('click',e=>{
  if(route.name==='player'&&!$('.overlay')&&e.target.closest('.tv-player:not(.handheld-player)')&&!e.target.closest('button,input'))showPlayerControls();
});
let playerTap=null;
function cancelPlayerTap(){clearTimeout(playerTap?.timer);playerTap=null;}
document.addEventListener('pointerdown',e=>{
  if(e.target.closest('.tv-player button,.seek-line'))cancelPlayerTap();
});
document.addEventListener('pointerup',e=>{
  if(!e.target.closest('.handheld-player')||e.target.closest('button,input,.playback,.player-top')||
    !playerInteractive()||$('.overlay'))return;
  const now=performance.now(),side=e.clientX/innerWidth;
  const delta=side<.4?-seekStep:side>.6?seekStep:0;
  if(delta&&playerTap?.delta===delta&&now-playerTap.time<320&&Math.hypot(e.clientX-playerTap.x,e.clientY-playerTap.y)<64){
    playerSeek?.nudge(Math.sign(delta));
    playerTap={time:now,x:e.clientX,y:e.clientY,delta,timer:setTimeout(cancelPlayerTap,320)};
    return;
  }
  cancelPlayerTap();
  const hide=playerControlsVisible&&playing;
  if(!hide)showPlayerControls(false);
  if(!delta){if(hide)hidePlayerControls();return;}
  playerTap={time:now,x:e.clientX,y:e.clientY,delta,timer:setTimeout(()=>{
    if(hide&&!$('.overlay'))hidePlayerControls();playerTap=null;
  },320)};
});
document.addEventListener('pointercancel',cancelPlayerTap);
document.addEventListener('visibilitychange',()=>{
  if(document.hidden){
    playerSeek?.deactivate();cancelPlayerTap();clearTimeout(playerControlsTimer);
    if(route.name==='player')testVideo.pause();
  }
});

// Выбирать видимый вариант навигации: скрытый sidebar не получает фокус на телефоне.
function focus(key,prevent=false){const el=[...document.querySelectorAll('[data-focus]')].find(b=>b.dataset.focus===key&&!b.disabled&&!b.closest('[inert],[hidden]')&&b.getClientRects().length&&getComputedStyle(b).visibility!=='hidden');if(el){const restoring=restoringTvCatalogFocus;restoringTvCatalogFocus=prevent&&!!el.closest('.home-poster-rail');el.focus({preventScroll:true});restoringTvCatalogFocus=restoring;if(!prevent){if(el.closest('.home-poster-rail'))revealHomeCard(el);else el.scrollIntoView({block:'nearest',inline:'nearest',behavior:'instant'});}return true}return false;}
function currentKey(){return document.activeElement?.dataset.focus||''}
function render(key='',scroll=0){
  if(nativeState.lastRoute!==route.name)$('.toast')?.remove();
  cancelPlayerTap();playerSeek?.dispose();playerSeek=null;
  cancelDetailDisclosureMotion();
  cancelHomeRailMove();
  clearTimeout(playerControlsTimer);playerControlsVisible=true;cancelInspectorUpdate();cancelInspectorAnimations();
  const previousRoute=renderedRoute;closeSheet(false);
  const view=({home,favorites,genres,browse,detail,login,player,search,intro:nativeIntro,startup:nativeStartup,logs:nativeLogs}[route.name]||nativeRouteError)();
  const standalone=['intro','startup','login','player'].includes(route.name);
  app.innerHTML=standalone?view:route.name==='logs'?`<main class="native-logs-route home-shell" id="main" tabindex="-1">${view}</main>`:`<div class="shell home-shell ${menuExpanded?'menu-is-open':''}">${menu()}${compactHeader()}<div class="menu-scrim" aria-hidden="true"></div><main class="main home-main ${tvCatalogRoute()?'home-stage ':''}${route.name==='favorites'?'favorites-main':route.name==='genres'?'genres-main':route.name==='detail'?'detail-main':''}" id="main" tabindex="-1">${view}</main>${compactNavigation()}</div>`;
  if(tvCatalogRoute()&&$('.home-poster-rail'))$('.home-poster-rail').scrollLeft=tvRailOffset();
  const initial=route.name==='intro'?'intro-sign-in':route.name==='startup'?'startup-surface':route.name==='search'?'search-query':route.name==='detail'?detailInitialFocus():route.name==='player'?'toggle':route.name==='login'?'username':route.name==='genres'?'genre-0':route.name==='logs'?'log-file':'card-'+(['favorites','browse'].includes(route.name)?activeCatalogItems()[0]?.id||'':homeFeed.items[0]?.id||'');
  syncAdaptiveLayout();if($('#main'))$('#main').scrollTop=route.name==='search'?0:scroll;if(route.name==='search'&&$('#search-body'))$('#search-body').scrollTop=scroll||searchState.scroll||0;
  if(route.name==='detail'&&nativeState.detailStatus==='loading'&&!key){$('#main')?.focus({preventScroll:true});}
  else if(isCompactUI()&&!key){($('#main')||$('.tv-player')||$('main'))?.focus({preventScroll:true});}
  else if(!focus(key||initial,!!scroll||!!key&&tvCatalogRoute())){const target=focusables(app).find(n=>!n.closest('.sidebar'));target?.focus({preventScroll:true});}
  if(route.name==='detail'&&!key&&$('.no-playlist')&&currentKey()!=='return-from-empty')$('#main').scrollTop=0;
  if(route.name==='browse'&&route.catalogRetrying&&tvCatalogRoute())$('#main')?.focus({preventScroll:true});
  else if(route.name==='browse'&&!key&&!isCompactUI()&&(genreCatalogError()||!activeCatalogItems().length))
    focus(genreCatalogError()?'retry-genre':'browse-back',true);
  if(genreSessionExpired())focus('session-login',true);
  mountTestVideo();armPlayerControls();setupCatalogObserver();syncMenuFocus();animateRoute(previousRoute);renderedRoute=route.name+':'+(route.id||(route.filterType?route.filterType+':'+route.genre:route.genre)||'');
  nativeState.lastRoute=route.name;
}
// Меню меняет раздел только по OK. Фокус храним отдельно от анимированного
// описания, чтобы быстрый выход из ленты не возвращал предыдущий постер.
const tvSectionFocus=new Map();
function returnToContent(){
  const main=$('#main');
  if(!main)return;
  const saved=focusables(main).find(el=>el.dataset.focus===lastContent);
  if(saved&&focus(lastContent,true))return;
  if(route.name==='detail'&&nativeState.detailStatus!=='loading'&&focus(detailInitialFocus()))return;
  if(route.name==='search'&&focus('search-query'))return;
  const selected=main.querySelector('.home-poster-card.is-selected');
  (selected||focusables(main)[0]||main).focus({preventScroll:true});
}
function saveRootScroll(){
  const offset=(route.name==='search'?$('#search-body'):$('#main'))?.scrollTop||0;
  if(isCompactUI()&&['home','genres','favorites','search'].includes(route.name)){
    nativeState.rootScroll??={};
    nativeState.rootScroll[route.name]=offset;
  }
  return offset;
}
function activateSection(name){
  if(!['home','favorites','genres','search'].includes(name))return;
  if(name==='favorites'&&!nativeAccount()){requestNativeLogin(name);return;}
  // Confirming the current section closes the rail without resetting its selection.
  if(!isCompactUI()&&name===route.name&&document.activeElement?.closest('.sidebar')){
    returnToContent();return;
  }
  saveRootScroll();
  const restoreScroll=isCompactUI()?nativeState.rootScroll?.[name]||0:0;
  if(name!=='search'&&nativeState.destination==='search')leaveSearchSection();
  const newSearch=name==='search'&&route.name!=='search';
  history=[];playing=false;nativeState.destination=name;route={name};
  const savedKey=tvSectionFocus.get(name);
  if(!isCompactUI()&&['home','favorites'].includes(name)&&savedKey){
    const match=activeCatalogItems().find(a=>'card-'+a.id===savedKey);
    if(match)selectInspectorId(match.id);
  }
  let target='nav-'+name;
  if(name==='search')target='search-query';
  else if(name==='genres')target=savedKey||'genre-0';
  else if(name==='home'||name==='favorites'){
    const selected=homeSelection();
    target=selected?'card-'+selected.id:name==='favorites'?'home':homeFeed.error?'retry-catalog':target;
  }
  render(isCompactUI()?'':target,restoreScroll);
  if(!isCompactUI()){
    const active=document.activeElement;
    if(active.closest('.home-poster-rail'))revealHomeCard(active,true);
    else if(active.closest('.genre-card-grid'))active.scrollIntoView({block:'nearest'});
  }
  // SearchScreen.openKeyboardOnEntry: новый вход открывает IME, повтор активного
  // раздела/возврат из detail — нет. Web может лишь сфокусировать input; ОС решает IME.
  const searchOrigin=route;
  if(newSearch)requestAnimationFrame(()=>{if(route===searchOrigin&&route.name==='search'&&
    !$('.overlay')&&(document.activeElement===$('#main')||document.activeElement===$('#search-query'))){const input=$('#search-query');if(input){searchEditing=!isCompactUI();input.readOnly=false;input.focus({preventScroll:true});}}});
}
function go(next,push=true){
  // При быстром OK фон ещё может показывать предыдущий постер. Возврат всегда к открытому.
  if(tvCatalogRoute()&&next.name==='detail'&&document.activeElement?.closest('.home-poster-rail')){
    selectInspectorId(next.id);
    revealHomeCard(document.activeElement,true);
  }
  const sourceKey=currentKey(),sourceScroll=saveRootScroll();
  const mutate=()=>{
    if(push)history.push({route:{...route},key:sourceKey,scroll:sourceScroll,
      index:route.name==='favorites'?activeCatalogItems().findIndex(a=>'card-'+a.id===sourceKey):-1});
    playing=false;route=next;
    if(next.name==='detail')nativeState.detailStatus=nativeState.detailCache.has(next.id)?'ready':'loading';
    render();if(next.name==='detail'&&nativeState.detailStatus==='loading')nativeLoadDetail(next.id);
  };
  mutate();
}
function back(){
  if($('.overlay')){closeSheet();return;}
  if(route.name==='startup')return;
  if(route.name==='intro')return;
  if(route.name==='login'){cancelNativeLogin();return;}
  if(!isCompactUI()&&['detail','browse'].includes(route.name)&&document.activeElement?.closest('.sidebar')){
    returnToContent();return;
  }
  if(route.name==='detail'&&!isCompactUI()&&route.detailsOpen&&$('[data-focus=detail-more]')){toggleDetailDisclosure(false);focus('detail-more');$('#main').scrollTop=0;return;}
  if(!isCompactUI()&&['home','favorites','genres','search'].includes(route.name)){
    if(!document.activeElement?.closest('.sidebar')){focus('nav-'+route.name);return;}
    if(route.name!=='home')activateSection('home');else appExitSheet();return;
  }
  if(document.activeElement?.closest('.sidebar')){returnToContent();return;}
  if(isCompactUI()&&['home','search','genres','favorites'].includes(route.name)){
    if(route.name==='search'&&document.activeElement===$('#search-query')){
      document.activeElement.blur();return;
    }
    if(route.name==='home')appExitSheet();else activateSection('home');
    return;
  }
  const old=history.pop();
  const restore=()=>{
    playing=false;route=old?.route||{name:'home'};
    // Detail status belongs to the restored title, not the child route just left.
    if(route.name==='detail')nativeState.detailStatus=nativeState.detailCache.has(route.id)?'ready':'loading';
    let key=old?.key;
    if(route.name==='favorites'&&old?.index>=0){
      const items=activeCatalogItems();
      const selection=items.find(a=>'card-'+a.id===key)||items[Math.min(old.index,items.length-1)];
      selectInspectorId(selection?.id||null);
      key=selection?'card-'+selection.id:'home';
    }
    render(key,old?.scroll||0);
    if(tvCatalogRoute()&&document.activeElement?.matches('.home-poster-card'))revealHomeCard(document.activeElement,true);
    if(route.name==='detail'&&nativeState.detailStatus==='loading')nativeLoadDetail(route.id);
  };
  restore();
}
function toast(message,glyph='info'){
  $('.toast')?.remove();clearTimeout(toastTimer);
  const el=document.createElement('div');
  el.className='toast';el.setAttribute('role','status');
  el.innerHTML=icon(glyph)+`<span>${esc(message)}</span>`;
  document.body.append(el);
  toastTimer=setTimeout(()=>el.remove(),glyph==='info'?3200:2000);
}
function closeSheet(restore=true,onClosed=null){
  const el=$('.overlay');if(!el)return;
  if(el.dataset.closing==='true'&&restore)return;
  const target=returnFromSheet||lastContent;
  const finish=()=>{
    if(!el.isConnected)return;
    el.remove();app.inert=false;playerSeek?.sync();armPlayerControls();
    if(restore&&route.favoriteRefresh){
      const {index}=route.favoriteRefresh;delete route.favoriteRefresh;restoreFavoriteSelection(index);return;
    }
    if(restore&&route.showDetailsOnClose){
      delete route.showDetailsOnClose;render(target,$('#main')?.scrollTop||0);onClosed?.();return;
    }
    if(restore){if(!focus(target))document.querySelector('#main button:not(:disabled),.sidebar button,.player button,.login input')?.focus();syncMenuFocus();}
    onClosed?.();
  };
  if(!restore||reducedMotion.matches){(el.getAnimations?.({subtree:true})||[]).forEach(a=>a.cancel());finish();return;}
  el.dataset.closing='true';
  const panel=el.querySelector('.side-sheet'),scrim=el.querySelector('.panel-scrim'),state=getComputedStyle(panel),opacity=getComputedStyle(scrim).opacity;
  const transform=state.transform==='none'?'translate(0,0)':state.transform;
  const destination=isCompactUI()&&phoneLayout.matches?'translateY(100%)':panel.matches('.episode-panel')?'translateX(115%)':'translateX(100%)';
  (el.getAnimations?.({subtree:true})||[]).forEach(a=>a.cancel());
  animateUI(scrim,[{opacity},{opacity:0}],motion.menuExit,motion.exit);
  const animation=animateUI(panel,[{transform},{transform:destination}],motion.menuExit,motion.exit);
  if(animation)animation.finished.then(finish,()=>{if(el.isConnected&&el.dataset.closing==='true')finish()});else finish();
}
function sheet(title,content,options={}){
  $('.toast')?.remove();
  playerSeek?.interrupt();clearTimeout(playerControlsTimer);
  const target=$('.overlay')?returnFromSheet:currentKey();closeSheet(false);returnFromSheet=target;
  const el=document.createElement('div');el.className='overlay';
  if(route.name!=='player')el.classList.add('app-controls');
  if(options.episodes)el.classList.add('episode-overlay');
  if(options.quality)el.classList.add('quality-overlay');
  if(options.sort)el.classList.add('sort-overlay');
  const menuStyle=getComputedStyle($('.sidebar')||document.documentElement);
  el.style.setProperty('--menu-bg',menuStyle.getPropertyValue('--menu-bg').trim()||motionStyle.getPropertyValue('--color-menu-bg-base').trim());
  el.style.setProperty('--menu-control-focus',menuStyle.getPropertyValue('--menu-control-focus').trim()||motionStyle.getPropertyValue('--color-control-focus').trim());
  // TvSideSheet/AppActionSheet: header stays outside the scrollable body.
  // Episode/quality current-item scrolling must not scroll the title offscreen.
  if(options.favorite&&!isCompactUI())content+=button('close','Отмена','','btn','data-focus="cancel-favorite"');
  el.innerHTML=`<div class="panel-scrim" aria-hidden="true"></div><section class="side-sheet ${options.favorite?'favorite-panel':options.profile?'profile-panel':''}" role="dialog" aria-modal="true" aria-labelledby="sheet-title"><div class="sheet-head"><h2 id="sheet-title">${esc(title)}</h2><button type="button" class="btn icon sheet-dismiss${options.showClose===false?' touch-only':''}" data-action="close" data-focus="sheet-dismiss" aria-label="Закрыть панель">${icon('close')}<span>Закрыть</span></button></div><div class="native-sheet-body">${content}</div></section>`;
  if(options.favorite){
    const cover=document.createElement('img');
    cover.src='assets/'+options.favorite+'.jpg';cover.className='favorite-cover';cover.alt='';
    el.querySelector('.sheet-head').prepend(cover);
  }
  if(options.episodes){
    const panel=el.querySelector('.side-sheet');
    panel.classList.add('episode-panel');
    const name=document.createElement('p');
    name.className='picker-title';
    name.textContent=displayTitle(item(route.id).title);
    panel.querySelector('.sheet-head').after(name);
    panel.append(options.episodes);
  }
  document.body.append(el);app.inert=true;
  el.addEventListener('click',e=>{if(e.target===el||e.target.matches('.panel-scrim'))closeSheet();});
  animateUI(el.querySelector('.panel-scrim'),[{opacity:0},{opacity:motion.scrimOpacity}],motion.menuEnter);
  const panel=el.querySelector('.side-sheet'),entrance=isCompactUI()&&phoneLayout.matches?'translateY(100%)':panel.matches('.episode-panel')?'translateX(115%)':'translateX(100%)';
  animateUI(panel,[{transform:entrance},{transform:'translate(0,0)'}],motion.menuEnter);
  const initial=el.querySelector('.episode-picker [aria-current="step"]')||el.querySelector('button:not(:disabled):not([data-action="close"])')||el.querySelector('button:not(:disabled)');
  if(initial?.matches('[data-episode]')){
    initial.focus({preventScroll:true});
    initial.scrollIntoView({block:'center',inline:'nearest',behavior:'instant'});
    // Край затемняется только там, где список действительно продолжается.
    const list=initial.closest('.native-sheet-body');
    const edge=()=>{
      list.classList.toggle('more-above',list.scrollTop>1);
      list.classList.toggle('more-below',list.scrollTop+list.clientHeight<list.scrollHeight-1);
    };
    edge();
    list.addEventListener('scroll',edge,{passive:true});
  }else initial?.focus();
}
// Для будущих ИИ: это ТВ-панель по долгому нажатию на карточку.
// На ТВ НЕ показывать крестик (showClose:false): закрытие пультом Back/Escape/влево.
// При адаптации под телефон/сенсорный интерфейс добавить крестик справа вверху
// В HTML крестик .touch-only включается адаптивным CSS; во Flutter выбирать по
// возможностям платформы, не по одному разрешению телевизора. Это общий renderer sheet().
function favoriteSheet(id){
  if(!id||!item(id)||$('.overlay'))return;
  if(currentKey()!=='card-'+id)focus('card-'+id,true);
  if(tvCatalogRoute()&&document.activeElement?.closest('.home-poster-rail')){
    cancelInspectorUpdate();cancelInspectorAnimations();
    selectInspectorId(id);
    const inspector=$('#catalog-inspector');
    if(inspector){inspector.innerHTML=homeInspectorContent();syncHomeDescriptionLines();}
  }
  const attrs=`data-id="${esc(id)}"`,options={favorite:id,showClose:false};
  if(!nativeAccount()){
    sheet(displayTitle(item(id).title),`<p class="sheet-copy">Войдите, чтобы сохранить аниме в избранном.</p>${button('sign-in','Войти','login','btn primary',attrs)}`,options);
    return;
  }
  const {saved,busy}=favoriteState(id);
  const label=busy?'Сохраняем…':saved?'Убрать из избранного':'В избранное';
  const glyph=busy?'loading':saved?'heartMinus':'heartPlus';
  sheet(displayTitle(item(id).title),button('favorite',label,glyph,'btn favorite-action',attrs+` aria-busy="${busy}" aria-disabled="${busy}"`),options);
}
// Для будущих ИИ: те же правила закрытия, что у favoriteSheet.
// ТВ: без крестика; «Остаться» или Back закрывает панель, «Выйти» подтверждает выход.
// Телефон/сенсорная версия: дополнительно нужен крестик в правом верхнем углу
// (showClose:true). Не удалять «Остаться» при добавлении крестика.
// TODO для будущих ИИ: подключить appExitSheet() к нативному запросу закрытия.
// Само подтверждение реализовано в прототипе, закрытие процесса пока имитируется.
// Перед закрытием показывать подтверждение, переиспользуя оформление sheet(),
// кнопки и AppMotion окна signoutSheet, а не создавая новый вариант дизайна.
// Текст: «Выйти из приложения?». Действия: «Выйти» и «Остаться».
// Начальный фокус — «Остаться»; отказ или Back закрывает только диалог и возвращает
// фокус на прежний элемент. Подтверждение закрывает приложение через API платформы.
// Не путать с выходом из аккаунта: сессию и избранное при закрытии сохранять.
// На ТВ крестика нет; в сенсорной версии — справа сверху, как в окне выхода из аккаунта.
// Подключать к запросу закрытия на корневом экране; обычный Back из вложенных экранов
// должен продолжать возвращать назад, не вызывая подтверждение закрытия приложения.
// Это задача для нативного приложения; не заменять её browser beforeunload/window.close.
// Только прототип: подтверждение показывает результат, НЕ закрывает окно браузера
// и НЕ выходит из аккаунта. Во Flutter после подтверждения вызвать API платформы.
function appExitSheet(){
  sheet('Выйти из приложения?',`${button('confirm-app-exit','Выйти','logout','btn danger')}${button('close','Остаться')}`,{showClose:false,profile:!isCompactUI()});
  focus('close',true);
}
function signoutSheet(){
  sheet('Выйти из аккаунта?',`${button('confirm-signout','Выйти','logout','btn danger')}${button('close','Остаться')}`,{showClose:false,profile:!isCompactUI()});
  // Как в подтверждении закрытия: безопасное действие получает первый фокус.
  // Во Flutter переиспользовать ConfirmDialog UI Kit с initialFocus на «Остаться».
  focus('close',true);
}

// Текущая серия и перемещаемый фокус независимы. Выбор текущей закрывает
// панель без перемотки. Переключение выпуска не добавляет шаг в историю Back.
function openPlayerEpisodes(){
  const a=item(route.id),numbers=episodeList(a);
  const tv=!isCompactUI()&&!playerFullscreenOwned;
  const cards=numbers.map(n=>episode(a,n,true)).join('');
  let summary=null;
  if(tv){
    const count=numbers.filter(n=>episodeWatched(a,n)).length;
    summary=document.createElement('div');
    summary.className='picker-summary';
    summary.innerHTML=`<span>${icon('nowPlaying')}В плеере · Серия ${Number(route.episode)}</span>
      ${count?`<span data-count aria-label="Просмотрено ${count} из ${numbers.length}">${icon('check')}${count} из ${numbers.length}</span>`:''}`;
  }
  const dense=tv&&numbers.length>12&&!numbers.some(n=>n>=100);
  sheet('Выбрать серию',`<div class="od-grid episode-picker${dense?' dense-picker':''}" data-grid>${cards}</div>`,{episodes:summary,showClose:tv});
  returnFromSheet='episodes';
}
function moveEpisodeFocus(panel,active,key){
  const grid=panel.querySelector('.episode-picker');
  const cards=[...grid.querySelectorAll('[data-episode]')];
  const cols=nativeGridColumns(grid),i=cards.indexOf(active);
  const dismiss=panel.querySelector('.sheet-dismiss');
  if(active===dismiss){
    if(key==='ArrowDown')focus(panel.dataset.lastTile||cards[0]?.dataset.focus);
    else if(key==='ArrowLeft')closeSheet();
    return;
  }
  if(i<0)return;
  const col=i%cols;
  let next=i;
  if(key==='ArrowLeft'){
    if(!col){closeSheet();return;}
    next--;
  }else if(key==='ArrowRight'&&col+1<cols)next++;
  else if(key==='ArrowUp'){
    if(i<cols){
      panel.dataset.lastTile=active.dataset.focus;
      dismiss.focus({preventScroll:true});return;
    }
    next-=cols;
  }else if(key==='ArrowDown'&&i-col+cols<cards.length)next=Math.min(i+cols,cards.length-1);
  if(next!==i&&cards[next])focus(cards[next].dataset.focus);
}
function selectPlayerEpisode(n){
  n=Number(n);const a=item(route.id);
  if(route.name!=='player'||!episodeNumbersDescending(a).includes(n))return;
  if(n===Number(route.episode)){closeSheet();return;}
  testVideo.pause();route.episode=n;
  const previous=history[history.length-1];if(previous?.route.name==='detail'){previous.key='episode-'+n;previous.scroll=0;}
  render(isCompactUI()?'player-surface':'toggle');
}
function play(id,n){
  const episode=Number(n);if(!episodeNumbersDescending(item(id)).includes(episode))return;
  quality='HD';
  go({name:'player',id,episode,firstEpisodes:route.firstEpisodes});
  const previous=history[history.length-1];if(previous?.route.name==='detail'){previous.key='episode-'+episode;previous.scroll=0;}
}
document.addEventListener('focusin',e=>{
  syncMenuFocus();
  if(e.target.closest('#main')&&e.target.dataset.focus)lastContent=e.target.dataset.focus;
  if(searchState.advanceFrom!==currentKey())searchState.advanceFrom=null;
  if(pendingCatalogFocus?.origin!==currentKey())pendingCatalogFocus=null;
  if(!isCompactUI()&&['home','favorites','genres'].includes(route.name)&&
     e.target.matches('.home-poster-rail .anime-card,.genre-card-grid .anime-card')){
    tvSectionFocus.set(route.name,e.target.dataset.focus);
  }
  const card=e.target.closest('.home-grid-wrap .anime-card');
  if(!card){
    if(tvCatalogRoute()&&pendingInspectorId&&$('#catalog-inspector')){
      // A quick Back or menu hop should not leave one poster under another title.
      selectInspectorId(pendingInspectorId);
      $('#catalog-inspector').innerHTML=homeInspectorContent();
      syncHomeDescriptionLines();
    }
    cancelInspectorUpdate();cancelInspectorAnimations();
  }
  if(card&&['home','favorites','browse','search'].includes(route.name)){
    updateInspector(card.dataset.id);
    if(route.name!=='home'&&!tvCatalogRoute())return;
    const grid=card.closest('[data-grid]'),cells=[...grid.querySelectorAll('.anime-card')];
    if(!isCompactUI()&&!restoringTvCatalogFocus&&!pointingAtCard)revealHomeCard(card);
    if(isCompactUI()){
      const threshold=getComputedStyle(grid).gridTemplateColumns.split(' ').length*2;
      if(cells.indexOf(card)>=cells.length-threshold)maybeLoadCatalog();
    }
  }
});
document.addEventListener('focusout',()=>queueMicrotask(syncMenuFocus));
// OK открывает карточку под указателем. Открытое меню и панель сохраняют фокус.
let pointingAtCard=false;
onCardHover(document,card=>{
  if($('.overlay')&&!card.closest('.overlay'))return;
  if(document.activeElement?.closest('.sidebar'))return;
  pointingAtCard=true;
  try{card.focus({preventScroll:true});}finally{pointingAtCard=false;}
});
document.addEventListener('click',e=>{
  if(e.target.closest('.overlay[data-closing="true"]'))return;
  if(e.target.matches('.menu-scrim')){returnToContent();syncMenuFocus();return;}
  const b=e.target.closest('[data-action]');
  if(!b||b.disabled||b.getAttribute('aria-disabled')==='true')return;
  const {action,id}=b.dataset;
  switch(action){
    case 'episode-order':toggleEpisodeOrder();break;
    case 'detail-disclosure-toggle':toggleDetailDisclosure();break;
    case 'rotate-player':void rotatePlayer();break;
    case 'account':openAccount();break;
    case 'confirm-clear-history':closeSheet(false);clearRecentQueries();break;
    case 'browse-sort':openBrowseSort();break;
    case 'draft-sort-criterion':case 'draft-sort-direction':changeBrowseSortDraft(action,b.dataset.value);break;
    case 'apply-browse-sort':applyBrowseSort();break;
    case 'session-login':requestNativeLogin();break;
    case 'app-exit':appExitSheet();break;
    case 'confirm-app-exit':closeSheet();toast('Выход подтверждён');break;
    case 'retry-genre':retryGenreCatalog();break;
    case 'choose-genres':chooseAnotherGenre();break;
    case 'retry-video':retryVideo();break;
    case 'toggle-password':togglePasswordVisibility();break;
    case 'nav':activateSection(b.dataset.name);break;
    case 'home':activateSection('home');break;
    case 'retry-catalog':void loadCatalog();break;
    case 'detail':go({name:'detail',id});break;
    case 'genre':go({name:'browse',genre:b.dataset.genre});break;
    case 'filter':openCatalogFilter(b.dataset.filterType,b.dataset.filterValue,b.dataset.filterPath);break;
    case 'back':back();break;
    case 'close':closeSheet();break;
    case 'favorite-toggle':void changeFavorite(id);break;
    case 'play':play(id,b.dataset.episode||1);break;
    case 'signout':signoutSheet();break;
    case 'toggle':toggleMedia();break;
    case 'rewind':case 'forward':
      // После удержания Chrome может прислать touch-click с detail=0.
      // Касание и мышь уже обработаны на pointerup. Остаётся активация
      // без указателя, например через средство доступности.
      if(!e.detail&&!e.pointerType&&!e.sourceCapabilities?.firesTouchEvents){
        playerSeek?.nudge(action==='rewind'?-1:1);
      }
      break;
    case 'episodes':openPlayerEpisodes();break;
    case 'select-player-episode':selectPlayerEpisode(b.dataset.episode);break;
  }
});
function focusables(root){return [...root.querySelectorAll('button:not(:disabled),input,select,textarea,a[href],[tabindex="0"]')].filter(x=>!x.closest('[inert],[hidden]')&&x.getClientRects().length)}
function spatial(key){const overlay=$('.overlay'),active=document.activeElement,root=overlay||app;
  const picker=overlay?.querySelector('.episode-panel');
  if(picker){moveEpisodeFocus(picker,active,key);return;}
  if(overlay&&key==='ArrowLeft'){closeSheet();return}if(active?.matches('input:not([type=range])')){if(key==='ArrowLeft'||key==='ArrowRight')return;}if(active?.matches('input[type=range]')&&(key==='ArrowLeft'||key==='ArrowRight'))return;if(active?.closest('.sidebar')){if(key==='ArrowRight'){returnToContent();return}const list=focusables($('.sidebar')),index=list.indexOf(active);if(key==='ArrowUp')list[Math.max(0,index-1)]?.focus();if(key==='ArrowDown')list[Math.min(list.length-1,index+1)]?.focus();return;}if(!overlay&&route.name==='search'&&key==='ArrowDown'&&active?.closest('#search-form')){const first=$('.search-results [data-grid] button,[data-action=search-recent],[data-action=search-retry],[data-action=search-edit]');if(first){first.focus();first.scrollIntoView({block:'nearest'});}return;}if(!overlay&&tvCatalogRoute()){
  const rail=$('.home-poster-rail'),cells=rail?[...rail.querySelectorAll('.anime-card')]:[],index=cells.indexOf(active);
  const reachCatalogFilter=()=>{
    if(route.name!=='browse')return false;
    const target=$('[data-focus="browse-sort"]');if(!target||target.disabled)return false;
    route.filterReturnFocus=currentKey();return focus('browse-sort');
  };
  if(active?.matches('.catalog-feedback-actions .btn')&&route.name==='browse'&&!genreSessionExpired()){
    if(key==='ArrowLeft')focus('nav-'+nativeState.destination);
    return;
  }
  if(active?.closest('.search-picks')){
    const choices=[...active.closest('.search-picks').querySelectorAll('.anime-card')];
    const i=choices.indexOf(active);
    if(key==='ArrowLeft')focus(i>0?choices[i-1].dataset.focus:'nav-search');
    if(key==='ArrowRight'&&choices[i+1])focus(choices[i+1].dataset.focus);
    return;
  }
  if(index>=0){
    if(key==='ArrowLeft'){if(index===0)focus('nav-'+(route.name==='browse'?nativeState.destination:route.name));else focus(cells[index-1].dataset.focus);return;}
    if(key==='ArrowRight'){if(index+1<cells.length)focus(cells[index+1].dataset.focus);else if(route.name==='search'){if(searchState.moreError)focus('search-more');else if(searchState.hasNext){searchState.advanceFrom=currentKey();maybeLoadTvSearch();}}else if(route.name==='home'&&homeFeed.error)focus('retry-catalog');else if(route.name==='home'&&homeFeed.hasNext){pendingCatalogFocus={origin:currentKey(),cols:1};maybeLoadCatalog();}return;}
    if(key==='ArrowUp'){
      // В короткой выдаче постер остаётся на месте. Ищем ближайший к нему жанр.
      // Синхронизируем выбор до перехода к жанрам, в том числе во время анимации.
      cancelInspectorUpdate();cancelInspectorAnimations();
      selectInspectorId(active.dataset.id);
      const inspector=$('#catalog-inspector');if(inspector){inspector.innerHTML=homeInspectorContent();syncHomeDescriptionLines();}
      if(!inspector)return;
      const tags=[...inspector.querySelectorAll('[data-action="filter"]')];
      const bottom=tags.at(-1)?.offsetTop;
      const row=tags.filter(tag=>tag.offsetTop===bottom);
      if(active.closest('.short-rail')){
        const center=node=>{const r=node.getBoundingClientRect();return r.left+r.width/2;};
        const x=center(active);
        row.sort((a,b)=>Math.abs(center(a)-x)-Math.abs(center(b)-x));
      }
      const nearest=row[0];
      if(nearest)focus(nearest.dataset.focus);
      else if(route.name==='search')focus('search-query');
      else reachCatalogFilter();
      return;
    }
    if(key==='ArrowDown')return;
  }
  if(active?.matches('.home-feature [data-action="filter"]')){
    const filters=[...document.querySelectorAll('.home-feature [data-action="filter"]')],i=filters.indexOf(active);
    if(key==='ArrowLeft'){if(i>0)focus(filters[i-1].dataset.focus);else focus('nav-'+(route.name==='browse'?nativeState.destination:route.name));return;}
    if(key==='ArrowRight'){if(i+1<filters.length)focus(filters[i+1].dataset.focus);else reachCatalogFilter();return;}
    if(key==='ArrowUp'&&i===0){if(!reachCatalogFilter()&&route.name==='search')focus('search-query');return;}
    const box=active.getBoundingClientRect(),center=box.x+box.width/2,sign=key==='ArrowUp'?-1:1;
    const next=filters.filter(el=>el!==active).map(el=>{const r=el.getBoundingClientRect();return {el,dy:(r.y-box.y)*sign,dx:Math.abs(r.x+r.width/2-center)};}).filter(v=>v.dy>8).sort((a,b)=>a.dy-b.dy||a.dx-b.dx)[0];
    if(next)focus(next.el.dataset.focus);else if(key==='ArrowUp'){if(route.name==='search')focus('search-query');else reachCatalogFilter();}else if(key==='ArrowDown')focus('card-'+homeSelection()?.id);
    return;
  }
  if(currentKey()==='browse-sort'){
    if(key==='ArrowLeft'){
      const lastGenre=[...document.querySelectorAll('.home-feature [data-action="filter"]')].at(-1);
      if(!focus(route.filterReturnFocus)&&!focus(lastGenre?.dataset.focus))focus('card-'+homeSelection()?.id);
    }else if(key==='ArrowDown')focus('card-'+homeSelection()?.id);
    return;
  }
  if(currentKey()==='search-more'&&(key==='ArrowLeft'||key==='ArrowUp')){focus(cells.at(-1)?.dataset.focus);return;}
  if(currentKey()==='retry-catalog'&&(key==='ArrowLeft'||key==='ArrowUp')){focus(cells.at(-1)?.dataset.focus);return;}
}
const grid=active?.closest('[data-grid]');if(grid){const cells=[...grid.children].map(n=>n.matches('.anime-card')?n:n.querySelector('.anime-card')).filter(Boolean),index=cells.indexOf(active),cols=getComputedStyle(grid).gridTemplateColumns.split(' ').length;if(key==='ArrowLeft'&&index%cols===0){focus('nav-'+(route.name==='browse'?'genres':['home','search','favorites','genres'].includes(route.name)?route.name:'home'));return}if(key==='ArrowRight'&&(index%cols===cols-1||index===cells.length-1))return;if(key==='ArrowLeft'){cells[index-1]?.focus();return}if(key==='ArrowRight'){cells[index+1]?.focus();return}if(key==='ArrowDown'){if(index+cols<cells.length){cells[index+cols].focus();cells[index+cols].scrollIntoView({block:'nearest'})}else if(index-index%cols+cols<cells.length){focus(cells.at(-1).dataset.focus);}else if(route.name==='home'){if(homeFeed.error)focus('retry-catalog');else if(homeFeed.hasNext){pendingCatalogFocus={origin:currentKey(),cols};maybeLoadCatalog();}}return}if(key==='ArrowUp'&&index>=cols){cells[index-cols].focus();cells[index-cols].scrollIntoView({block:'nearest'});return}if(key==='ArrowUp'&&route.name==='search'){focus('search-query');return;}if(key==='ArrowUp'&&route.name==='home')return;if(key==='ArrowUp'&&route.name==='favorites')return;if(key==='ArrowUp'&&route.name==='detail'){focus('detail-more');return}if(key==='ArrowUp'&&route.name==='browse'){focus('browse-sort',true);return;}}
const r=active.getBoundingClientRect(),x=r.x+r.width/2,y=r.y+r.height/2,horizontal=key==='ArrowLeft'||key==='ArrowRight',sign=key==='ArrowLeft'||key==='ArrowUp'?-1:1;const candidates=focusables(root).filter(el=>el!==active&&(!el.closest('.sidebar')||key==='ArrowLeft')).map(el=>{const b=el.getBoundingClientRect(),dx=b.x+b.width/2-x,dy=b.y+b.height/2-y,forward=(horizontal?dx:dy)*sign,cross=Math.abs(horizontal?dy:dx);return {el,forward,score:forward+cross*2}}).filter(v=>v.forward>8).sort((a,b)=>a.score-b.score);if(candidates[0]){candidates[0].el.focus({preventScroll:true});candidates[0].el.scrollIntoView({block:'nearest',inline:'nearest'})}}
// Пульт вызывает click программно на отпускании. Показываем отклик сразу,
// не задерживая выбор и не перехватывая удержание OK на постере.
function pressTVButton(control){
  if(!control||isCompactUI()||route.name==='player'||reducedMotion.matches||
    !control.matches('button:is(.btn,.sheet-option,.search-recent,.menu button):enabled')||
    control.getAttribute('aria-disabled')==='true')return;
  const style=getComputedStyle(control);
  const duration=parseFloat(style.getPropertyValue('--tv-press-time'));
  if(!duration)return;
  const menuButton=control.closest('.menu');
  const rest=menuButton?{filter:'brightness(1)'}:{scale:'1'};
  const pressed=menuButton?{filter:'brightness(.86)'}:{scale:'.96'};
  // Отдельное свойство scale не сбрасывает анимацию фокуса на transform.
  animateUI(control,[{...rest,easing:'ease-out'},{...pressed,offset:.36,easing:motion.enter},rest],duration,'linear');
}
document.addEventListener('pointerdown',e=>{
  if(e.isPrimary&&e.button===0)pressTVButton(e.target.closest('button'));
});
// Обратная связь появляется только при удержании, короткий OK не мигает.
function startCardHold(card,touch=false){
  card.classList.add('is-holding');
  card.style.setProperty('--hold-time',touch?'440ms':'390ms');
}
function stopCardHold(card){
  card?.classList.remove('is-holding');card?.style.removeProperty('--hold-time');
}
function cancelRemotePress(){
  clearTimeout(held?.timer);stopCardHold(held?.target);held=null;
}
document.addEventListener('keydown',e=>{if($('.overlay[data-closing="true"]')){e.preventDefault();return;}if(['Escape','BrowserBack'].includes(e.key)||e.key==='Backspace'&&!e.target.matches('input')){e.preventDefault();cancelRemotePress();back();return}if(e.target.matches('select,textarea'))return;if(e.key.startsWith('Arrow')){if(e.target.matches('input:not([type=range])')&&['ArrowLeft','ArrowRight'].includes(e.key))return;e.preventDefault();spatial(e.key);return}if(e.key==='Tab'&&$('.overlay')){const list=focusables($('.overlay')),i=list.indexOf(document.activeElement);e.preventDefault();list[(i+(e.shiftKey?-1:1)+list.length)%list.length]?.focus();return}if(['Enter',' ','Select','Accept'].includes(e.key)&&!e.target.matches('input:not([type=range])')){e.preventDefault();const b=document.activeElement;if(held||e.repeat)return;
  held={key:e.key,target:b,long:false};
  pressTVButton(b);
  if(b.matches('.anime-card[data-action="detail"]')){
    const press=held;startCardHold(b);
    press.timer=setTimeout(()=>{
      if(held!==press||document.activeElement!==b||!b.isConnected)return;
      press.long=true;stopCardHold(b);favoriteSheet(b.dataset.id);
    },550);
  }
}});
document.addEventListener('keyup',e=>{if(!held||e.key!==held.key)return;e.preventDefault();const state=held;cancelRemotePress();if(!state.long&&state.target===document.activeElement)state.target.click()});
window.addEventListener('blur',()=>{cancelRemotePress();cancelTouchCardPress();});
document.addEventListener('focusout',e=>{if(held?.target===e.target&&!held.long)cancelRemotePress();});
// Touch / MediaCard: long press открывает ТО ЖЕ favoriteSheet, что удержание OK.
// Перемещение пальца отменяет жест: прокрутка никогда не добавляет в избранное.
// Не использовать preventDefault на pointerdown и не захватывать pointer для списка.
// Для Flutter перенести в общий MediaCard.onLongPress, не копировать по каталогам.
let touchCardPress=null,suppressedCardClick=null;
function cancelTouchCardPress(){clearTimeout(touchCardPress?.timer);stopCardHold(touchCardPress?.card);touchCardPress=null;}
document.addEventListener('pointerdown',e=>{
  if(e.pointerType!=='touch'||!isCompactUI()||$('.overlay'))return;
  const card=e.target.closest('.ui-media-card[data-action="detail"]');if(!card)return;
  cancelTouchCardPress();
  startCardHold(card,true);
  const press={card,pointerId:e.pointerId,x:e.clientX,y:e.clientY,timer:null};
  press.timer=setTimeout(()=>{
    if(touchCardPress!==press||!card.isConnected)return;
    suppressedCardClick={card,until:Date.now()+800};cancelTouchCardPress();
    favoriteSheet(card.dataset.id);
  },600);
  touchCardPress=press;
},{passive:true});
document.addEventListener('pointermove',e=>{
  if(touchCardPress&&e.pointerId===touchCardPress.pointerId&&Math.hypot(e.clientX-touchCardPress.x,e.clientY-touchCardPress.y)>10)cancelTouchCardPress();
},{passive:true});
document.addEventListener('pointerup',cancelTouchCardPress,{passive:true});
document.addEventListener('pointercancel',cancelTouchCardPress,{passive:true});
document.addEventListener('scroll',cancelTouchCardPress,{passive:true,capture:true});
document.addEventListener('click',e=>{
  if(suppressedCardClick&&Date.now()<suppressedCardClick.until&&suppressedCardClick.card.contains(e.target)){
    e.preventDefault();e.stopImmediatePropagation();suppressedCardClick=null;
  }
},true);
document.addEventListener('contextmenu',e=>{const card=e.target.closest('.ui-media-card[data-action="detail"]');if(card){e.preventDefault();cancelTouchCardPress();if(!$('.overlay'))favoriteSheet(card.dataset.id)}});
function validate(input){const el=$('#'+input.id+'-error');if(!el)return true;const valid=input.id==='username'?!!input.value.trim():!!input.value;el.textContent=valid?'':input.id==='username'?'Введите логин.':'Введите пароль.';input.setAttribute('aria-invalid',!valid);return valid;}
document.addEventListener('input',e=>{
  if(!e.target.matches('#username,#password'))return;
  if(e.target.getAttribute('aria-invalid')==='true')validate(e.target);
  $('#auth-error').textContent='';
});
function submitNativeLogin(form=$('#login')){
  if(!form||route.name!=='login'||!form.isConnected)return;
  if(form.dataset.submitting==='true')return;
  const errors=[$('#username'),$('#password')].filter(x=>!validate(x));
  const authFeedback=$('#auth-error');authFeedback.textContent='';
  if(errors.length){errors[0].focus();return;}
  const account=$('#username').value.trim(),submittedLogin=account.toLowerCase();
  for(const input of form.querySelectorAll('input'))input.readOnly=true;
  form.dataset.submitting='true';form.setAttribute('aria-busy','true');
  const b=form.querySelector('[data-action="login-submit"]');
  b.textContent='Входим…';b.setAttribute('aria-disabled','true');b.setAttribute('aria-busy','true');
  // Локальная задержка вместо запроса. Не показывать успешный вход при ответе сервера
  // с ошибкой: при интеграции восстановить кнопку и вывести понятное сообщение.
  setTimeout(()=>{
    if(!form.isConnected||route.name!=='login')return;
    // Flutter login_screen.dart: Failure.message под паролем, liveRegion=true.
    // anistar_errors.dart разделяет connection/timeout/server/request. Не путать
    // отказ авторизации с пустыми полями. Неверные credentials очищают только пароль;
    // сетевые/серверные ошибки сохраняют оба поля, как LoginScreen во Flutter.
    // Прототип: error / offline / server — локальные сценарии, на сервер не отправляются.
    const failures={error:'Неверный логин или пароль.',offline:'Нет соединения. Проверьте сеть и повторите вход.',server:'Сервис временно недоступен. Попробуйте войти позже.'};
    const failure=Object.hasOwn(failures,submittedLogin)?failures[submittedLogin]:null;
    if(failure){
      form.dataset.submitting='false';form.removeAttribute('aria-busy');
      for(const input of form.querySelectorAll('input'))input.readOnly=false;
      b.textContent='Войти';b.removeAttribute('aria-disabled');b.removeAttribute('aria-busy');
      authFeedback.innerHTML=icon('alert')+`<p>${esc(failure)}</p>`;
      if(submittedLogin==='error')$('#password').value='';
      focus('password');return;
    }
    form.reset();completeNativeAccess('account',account);
  },600);
}
// The demo must not depend on a preview host allowing native form submission.
// Click, remote OK, input Enter and IME submit share one guarded local action.
document.addEventListener('click',e=>{
  const target=e.target.closest('[data-action="login-submit"]');
  if(!target||route.name!=='login')return;
  e.preventDefault();e.stopImmediatePropagation();submitNativeLogin(target.closest('form'));
},true);
document.addEventListener('submit',e=>{
  if(e.target.id!=='login')return;
  e.preventDefault();submitNativeLogin(e.target);
});
document.addEventListener('keydown',e=>{
  if(route.name!=='login'||$('.overlay')||e.key!=='Enter'||e.isComposing||e.keyCode===229||!e.target.matches('#username,#password'))return;
  e.preventDefault();e.stopImmediatePropagation();
  if(e.target.id==='username'){
    if(validate(e.target))focus('password');
    return;
  }
  submitNativeLogin();
},true);

function nativeDetailLoading(a){
  // Render the same title, button metrics and grid as the collapsed screen.
  const placeholder=(glyph,label,extra='')=>`<span class="btn detail-skeleton ${extra}">${icon(glyph)}<span>${label}</span></span>`;
  const favorite=detailFavoriteSlot();
  return `<div class="detail-page" data-art="${esc(a.id)}" style="--series-art:url(assets/${esc(a.id)}.jpg)" aria-busy="true">
    ${tvRelease(catalogRecord(a))}
    <h1 class="anime-title detail-title ${titleSize(a.title)}">${esc(displayTitle(a.title))}</h1>
    <div class="actions detail-actions" aria-hidden="true" inert>
      ${placeholder('chevron-right','Об аниме','detail-more')}${favorite}
    </div>
    <section class="detail-episodes">
      <div class="section-head"><h2>Серии</h2><span class="detail-skeleton episode-order" aria-hidden="true"></span></div>
      <span class="sr-only" role="status">Загружаем серии…</span>
      <div class="od-grid episode-card-grid episode-loading" aria-hidden="true" inert>
        ${'<div class="episode-placeholder detail-skeleton"></div>'.repeat(4)}
      </div>
    </section>
  </div>`;
}
function nativeDetailError(a){return `<div class="catalog-feedback" role="alert">${icon('alert')}<h2>Не удалось загрузить аниме</h2><p>Проверьте подключение и попробуйте ещё раз.</p>${button('retry-detail','Повторить','refresh','btn primary',`data-id="${a.id}"`)}</div>`;}
// Один незавершённый ответ на тайтл в текущем контексте. Вход и возврат
// могут временно скрыть экран и снова показать его до готовности данных.
const loadingDetails=new Map();
function nativeLoadDetail(id){
  nativeState.detailStatus='loading';
  if(loadingDetails.has(id))return;
  const request=setTimeout(()=>{
    if(loadingDetails.get(id)!==request)return;
    loadingDetails.delete(id);
    const status=nativeState.failDetail?'error':'ready';
    if(status==='ready')nativeState.detailCache.add(id);
    if(route.name!=='detail'||route.id!==id)return;
    nativeState.detailStatus=status;
    const key=currentKey(),scroll=$('#main')?.scrollTop||0;
    const target=key.startsWith('nav-')?key:status==='error'?'retry-detail':
      route.focusFavorite?'favorite-toggle':key;
    delete route.focusFavorite;
    if($('.overlay')){route.showDetailsOnClose=true;return;}
    render(target,scroll);
  },450);
  loadingDetails.set(id,request);
}
function nativeGridColumns(grid){
  const value=getComputedStyle(grid).gridTemplateColumns;
  return /^\d/.test(value)?value.split(' ').filter(Boolean).length:parseInt(getComputedStyle(grid).getPropertyValue('--od-cols'))||1;
}

// One simulated confirmation per account and episode, only after playback.
const pendingViews=new Set();
testVideo.addEventListener('playing',()=>{
  if(route.name!=='player'||!nativeAccount()||simulatedVideoFailure||testVideo.paused)return;
  const {id,episode:n}=route,scope=watched,key=id+':'+n;
  if(pendingViews.has(key)||episodeWatched(item(id),n))return;
  pendingViews.add(key);
  setTimeout(()=>{
    if(watched!==scope||!nativeAccount())return;
    pendingViews.delete(key);
    watched.add(key);
    try{localStorage.setItem('anistar-native-viewing:'+nativeState.user,JSON.stringify([...watched]));}catch{}
    // Update marks in place, including an already-open picker. Do not remount video.
    if(route.id!==id)return;
    const card=document.querySelector(`[data-episode="${n}"]`);
    if(card){
      // Сохранить DOM изображения и фокус при подтверждении просмотра.
      card.classList.add('is-watched');
      card.setAttribute('aria-label',card.getAttribute('aria-label')+', просмотрено');
      if(!card.querySelector('.ep-seen'))card.insertAdjacentHTML('beforeend',`<span class="ep-seen" aria-hidden="true">${icon('check')}</span>`);
    }
    const numbers=episodeNumbersDescending(item(id));
    const count=numbers.filter(k=>episodeWatched(item(id),k)).length;
    const summary=$('.picker-summary');
    if(summary){
      summary.querySelector('[data-count]')?.remove();
      summary.insertAdjacentHTML('beforeend',`<span data-count aria-label="Просмотрено ${count} из ${numbers.length}">${icon('check')}${count} из ${numbers.length}</span>`);
    }
    const head=$('.detail-episodes .section-head');
    if(head){
      head.querySelector('.tv-seen')?.remove();
      head.querySelector('h2').insertAdjacentHTML('afterend',`<span class="tv-seen">${icon('check')}Просмотрено ${count} из ${numbers.length}</span>`);
    }
  },260);
});
document.addEventListener('click',e=>{const b=e.target.closest('[data-action]');if(!b)return;if(b.dataset.action==='startup-retry'){e.preventDefault();e.stopImmediatePropagation();nativeState.failStartup=false;nativeBeginStartup();}else if(b.dataset.action==='retry-detail'){e.preventDefault();e.stopImmediatePropagation();nativeState.failDetail=false;nativeState.detailCache.delete(route.id);nativeState.detailStatus='loading';render();nativeLoadDetail(route.id);}},true);
document.addEventListener('keydown',e=>{
 if($('.overlay'))return;
 if(route.name==='detail'&&!isCompactUI()){
   const active=document.activeElement,key=currentKey();
   const filters=[...document.querySelectorAll('.detail-information [data-action="filter"]')].filter(n=>!n.closest('[hidden],[inert]'));
   const parts=[...document.querySelectorAll('.watch-order-list button')].filter(n=>!n.closest('[hidden],[inert]'));
   const cards=[...document.querySelectorAll('.episode-card-grid .anime-card')];
   const more=$('[data-focus="detail-more"],.detail-actions [data-focus="return-from-empty"]'),favorite=$('.detail-actions [data-action="favorite-toggle"]');
   const emptyAction=$('.detail-episodes .catalog-feedback button'),order=$('.episode-order');
   const index=cards.indexOf(active),filter=filters.indexOf(active),part=parts.indexOf(active);
   const columns=cards.length?nativeGridColumns(cards[0].closest('[data-grid]')):3;
   const story=$('.detail-information:not([hidden]):not([inert]) .detail-description[tabindex="0"]');
   const beyondStory=parts[0]||cards[0]||emptyAction;
   const lower=story||beyondStory;
   const aboveStory=filters.at(-1)||more||favorite;
   const upper=story||aboveStory;
   const consume=target=>{
     e.preventDefault();e.stopImmediatePropagation();
     if(!target)return;
     if(detailDisclosureMotion){syncDetailDisclosureLayout();syncStory();}
     const main=$('#main');
     focus(typeof target==='string'?target:target.dataset.focus);
     if(target===more||target===favorite||(!more&&!favorite&&target===filters[0]))main.scrollTop=0;
     else if(target===story){
       const box=story.getBoundingClientRect();
       if(box.height>main.clientHeight*.82){
         main.scrollTop+=e.key==='ArrowUp'?box.bottom-main.clientHeight*.91:box.top-main.clientHeight*.09;
       }
     }else if(target===emptyAction)main.scrollTop=main.scrollHeight;
   };
   // Wrap navigation uses visual rows, not an assumed count of chips per row.
   const vertical=(nodes,direction)=>{
     const r=active.getBoundingClientRect(),sign=direction==='ArrowUp'?-1:1;
     return nodes.filter(n=>n!==active).map(node=>{const q=node.getBoundingClientRect();return {node,dy:(q.top-r.top)*sign,dx:Math.abs(q.left+q.width/2-r.left-r.width/2)};}).filter(n=>n.dy>8).sort((a,b)=>a.dy-b.dy||a.dx-b.dx)[0]?.node;
   };
   if(e.key==='ArrowLeft'&&(active===more||filter===0||index>=0&&index%columns===0))consume('nav-'+nativeState.destination);
   else if(active===story&&e.key.startsWith('Arrow')){
     if(e.key==='ArrowLeft')consume('nav-'+nativeState.destination);
     else if(e.key==='ArrowRight')consume();
     else if(moveStory(e.key==='ArrowUp'?-1:1))consume();
     else consume(e.key==='ArrowUp'?aboveStory:beyondStory);
   }
   else if(active===order&&e.key.startsWith('Arrow')){
     if(e.key==='ArrowDown')consume(cards[0]);
     else if(e.key==='ArrowRight')consume(order);
     else consume(parts.at(-1)||story||filters.at(-1)||favorite||more);
   }
   else if(active===more&&e.key==='ArrowRight')consume(favorite||filters[0]||order||more);
   else if(active===favorite&&e.key==='ArrowRight')consume(filters[0]||order||active);
   else if(active===favorite&&e.key==='ArrowLeft')consume(more||'nav-'+nativeState.destination);
   else if((active===more||active===favorite)&&e.key==='ArrowUp')consume(active);
   else if((active===more||active===favorite)&&e.key==='ArrowDown')consume(filters[0]||lower||active);
   else if(filter>=0&&['ArrowLeft','ArrowRight'].includes(e.key))consume(filters[Math.max(0,Math.min(filters.length-1,filter+(e.key==='ArrowRight'?1:-1)))]);
   else if(filter>=0&&e.key==='ArrowUp')consume(vertical(filters,e.key)||more||favorite||active);
   else if(filter>=0&&e.key==='ArrowDown')consume(vertical(filters,e.key)||lower||active);
   else if(part>=0&&['ArrowLeft','ArrowRight','ArrowUp','ArrowDown'].includes(e.key)){
     if(e.key==='ArrowLeft')consume(parts[part-1]||'nav-'+nativeState.destination);
     else if(e.key==='ArrowRight')consume(parts[part+1]||active);
     else consume(vertical(parts,e.key)||(e.key==='ArrowUp'?upper:(cards[0]||emptyAction||active)));
   }
   else if(index>=0&&index<columns&&e.key==='ArrowUp'){
     const target=order&&index===Math.min(columns,cards.length)-1?order:parts.at(-1)||upper;
     consume(target);
   }
   else if(active===emptyAction&&e.key==='ArrowUp')consume(parts.at(-1)||upper||favorite||active);
   else if(active===emptyAction&&e.key==='ArrowLeft')consume('nav-'+nativeState.destination);
 }
 if(route.name==='search'&&!isCompactUI()&&e.key==='ArrowDown'){
  const active=document.activeElement,grid=active?.closest('.search-results [data-grid]');
  if(grid&&!grid.matches('.home-poster-rail')){const cells=[...grid.querySelectorAll('.anime-card')],i=cells.indexOf(active);if(i+nativeGridColumns(grid)>=cells.length&&searchState.hasNext){e.preventDefault();e.stopImmediatePropagation();if(searchState.moreError)focus('search-more');else void nativeMoreSearch();}}
 }
 if(route.name==='search'&&currentKey()==='search-more'&&e.key==='ArrowUp'){e.preventDefault();e.stopImmediatePropagation();const cards=[...document.querySelectorAll('#search-body .anime-card')];focus(cards.at(-1)?.dataset.focus);}
 if(route.name==='logs'&&currentKey()==='log-content'&&['ArrowUp','ArrowDown'].includes(e.key)){e.preventDefault();e.stopImmediatePropagation();document.activeElement.scrollTop+=e.key==='ArrowDown'?80:-80;}
},true);

function nativeRouteError(){return `<div class="catalog-feedback" role="alert">${icon('alert')}<h2>Не удалось открыть страницу</h2><p>Вернитесь на главную и выберите аниме заново.</p>${button('home','На главную','home','btn primary')}</div>`;}
function nativeResetSearchContext(){
  tvSectionFocus.clear();pendingViews.clear();pendingFavorites.clear();loadingDetails.clear();
  selectedFavoritesId=null;favoritesOffset=0;searchState.railOffset=0;
  // SearchBloc/history repositories are rebuilt when guest/account context changes.
  const generation=searchState.requestId+1;
  searchState.scroll=0;searchState.advanceFrom=null;
  Object.assign(searchState,{draft:'',query:'',validation:'',items:[],allItems:[],selectedId:null,status:'idle',hasNext:false,loadingMore:false,moreError:false,error:'',requestId:generation});
}
function nativeAdjacentEpisode(a,current,direction){
  const ordered=episodeNumbersDescending(a).sort((x,y)=>x-y);
  return direction==='next'?ordered.find(n=>n>current)??null:ordered.filter(n=>n<current).at(-1)??null;
}
homeFeed.items=[...catalogPages[0].items];
homeFeed.page=1;
homeFeed.hasNext=catalogPages[0].hasNext;
function previewPlayer(){
  // Изолированный гостевой просмотр. Не менять вход и отметки демо-аккаунта.
  const id='site-11072',episode=6;
  nativeState.access='guest';nativeState.user='';nativeLoadHistory();
  nativeState.detailCache.add(id);
  history=[{route:{name:'home'},key:'card-'+id,scroll:0},
    {route:{name:'detail',id},key:'episode-'+episode,scroll:0}];
  route={name:'player',id,episode};
  render();
}

if(demoCases.has('seek'))previewPlayer();
else nativeBeginStartup();

})();
