'use strict';
const $ = id => document.getElementById(id);
let data = null, frozenEvents = null, selected = null, filter = 'result', query = '', busy = false, disconnected = false, cityFilter = '', locationDirty = false;
let showDisabled = false
let proxyQuery = ''
let lastInventory = ''
let visibleEvents = new Map()
let refreshVersion = 0
const activeMonitor = () => !!data?.processAlive && !data.pausedByUser && !data.sharedPause && !disconnected
const isLive = () => activeMonitor() && data.running && !data.stale
const shortDate = value => new Date(value).toLocaleDateString('en-GB', {day:'numeric',month:'short',timeZone:'Europe/Madrid'})
const localTime = value => value ? shortDate(value) + ', ' + time(value) + ' ES' : '—'

let proxyProvider = 'all';
const provider = row => row.category || (row.id.startsWith('DI-')?'dataimpulse':row.id.startsWith('OX-')?'oxylabs':row.id.startsWith('FD-')?'floppydata':row.id.startsWith('SX-')?'soax':row.residential?'residential':row.id.startsWith('WS-')?'webshare':'decodo');
const detail = $('detail');
let drawerTrigger = null;
const labels = {not_loaded:'Restart to load',checking:'Checking',cooldown:'Cooling down',waiting:'Waiting for next turn',waiting_for_browser:'Waiting to resume',starting:'Starting browser',stopped:'Stopped',disabled:'Disabled',possible_slots:'Possible slot'};
const clock = timeZone => new Intl.DateTimeFormat([], {hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false,timeZone});
const madridClock = clock('Europe/Madrid');
const nepalClock = clock('Asia/Kathmandu');
const eventDayFormat = new Intl.DateTimeFormat([], {weekday:'short',year:'numeric',month:'short',day:'numeric',timeZone:'Europe/Madrid'});
const eventDateFormat = new Intl.DateTimeFormat([], {month:'short',day:'numeric',timeZone:'Europe/Madrid'});
const time = value => value ? madridClock.format(new Date(value)) : 'Not yet';
const nepalTime = value => value ? nepalClock.format(new Date(value)) : 'Not yet';
const el = (tag, className, text) => {const node=document.createElement(tag); if(className)node.className=className;if(text!==undefined)node.textContent=text;return node;};
function duration(seconds) {seconds=Math.max(0,Math.ceil(seconds));return seconds>=60?`${Math.floor(seconds/60)}m ${String(seconds%60).padStart(2,'0')}s`:`${seconds}s`;}
function reportAge(timestamp) {
  if(!timestamp)return 'Awaiting report';
  const seconds=Math.max(0,Math.floor(Date.now()/1000-timestamp));
  return seconds<3?'Just now':`${duration(seconds)} ago`;
}
function progressRail(view, vertical=false) {
  const rail=el('ol',`journey${vertical?' vertical':''}`);
  rail.setAttribute('aria-label','Official form progress');
  for(const [index,stage] of SessionView.stages.entries()) {
    const state=SessionView.stageState(view,index);
    const item=el('li',state);
    if(state==='expected')item.setAttribute('aria-current','step');
    const marker=el('span','journey-marker',state==='confirmed'?'✓':state==='skipped'?'–':String(index+1));marker.setAttribute('aria-hidden','true');
    item.append(marker,el('span','journey-label',state==='skipped'?`${stage.label} (skipped)`:stage.label));
    if(state!=='skipped')item.append(el('span','sr-only',state==='confirmed'?' confirmed':state==='expected'?' expected next':' not reached'));
    rail.append(item);
  }
  return rail;
}
function availabilityLabel(result) {
  return [result.title,result.province,localTime(result.time)].filter(Boolean).join(' · ');
}
function renderLiveSessions() {
  if(!data)return;
  const list=$('live-sessions'),focused=list.contains(document.activeElement)?document.activeElement.closest('[data-port]')?.dataset.port:null;
  const live=isLive()
  const board=$('live-sessions').closest('.live-board')
  board.hidden = !live
  if (board.hidden) return
  const checking=data.proxies.filter(row=>row.mode==='checking'),starting=data.proxies.filter(row=>row.mode==='starting');
  const now=Date.now(),prepared=data.proxies.filter(row=>SessionView.menuPrepared(row,now));
  const ready=prepared.filter(row=>SessionView.menuReady(row,now,data.nextPoolTurnAt));
  $('live-subtitle').textContent=live?`${checking.length} checking · ${starting.length} starting · ${ready.length} eligible now · ${prepared.length-ready.length} prepared and waiting`:'Previous results are saved. Live progress will return when monitoring resumes.';
  $('live-freshness').textContent=disconnected?'Connection lost':data.stale?'Stale report':`Report ${reportAge(data.generatedAt).toLowerCase()}`;
  $('live-freshness').classList.toggle('is-stale',disconnected||data.stale);
  const rows=data.proxies.filter(row=>['checking','starting','possible_slots'].includes(row.mode));
  if(live&&$('show-ready').checked)rows.push(...prepared);
  const rank={possible_slots:0,checking:1,starting:2,waiting:3};
  rows.sort((a,b)=>(rank[a.mode]-rank[b.mode])||a.label.localeCompare(b.label,undefined,{numeric:true}));
  board.querySelector('.live-column-head').hidden = !rows.length
  board.querySelector('.live-foot').hidden = !rows.length
  const scroll=list.scrollTop;list.replaceChildren();
  for(const row of rows){
    const view=SessionView.describe(row,{...data,disconnected}),article=el('article',`live-session ${view.state}`);
    const identity=el('div','live-identity'),button=el('button','session-name',row.label);
    button.dataset.port=row.id;button.setAttribute('aria-haspopup','dialog');button.setAttribute('aria-controls','detail');
    identity.append(button,el('span','session-city',row.province),el('span','session-record',`${row.checks} completed ${row.checks===1?'check':'checks'}`));
    const progress=el('div','session-progress'),heading=el('div','session-task');
    heading.append(el('span',`task-indicator ${view.state}`),el('strong','',view.title));
    progress.append(heading,el('p','session-caption',view.detail));
    if(['checking','ready','prepared'].includes(view.state))progress.append(progressRail(view));
    if(view.state!=='checking')progress.append(el('p','session-wait',view.state==='starting'?'The form flow begins after the browser is ready.':nextTurn(row)));
    if(row.lastAvailability)progress.append(el('p','session-result',`Last result · ${availabilityLabel(row.lastAvailability)}`));
    const meta=el('div','session-meta');meta.append(el('span','report-age',reportAge(row.lastReportAt)),el('small','',row.browserAlive?'Browser open':'Browser not running'));
    const details=el('button','session-details','Details');details.dataset.port=row.id;details.setAttribute('aria-label',`Details for ${row.label}`);details.setAttribute('aria-haspopup','dialog');meta.append(details);
    article.append(identity,progress,meta);list.append(article);
  }
  if(!rows.length){
    const empty=el('div','live-empty');
    const paused = live && data.sitePauseUntil > Date.now();
    empty.append(el('strong','',paused?'ICP cooldown':live?'Waiting for the next eligible proxy':disconnected?'Dashboard connection lost':data.stale?'Waiting for a fresh monitor report':'Monitoring is stopped'));
    empty.append(el('p','',paused?'The monitor will resume automatically when the cooldown ends.':live?'No form check is in progress. Proxies will start as their cooldowns and the shared schedule allow.':'No live progress is shown until the monitor reports again. Your completed checks remain below.'));
    list.append(empty);
  }
  list.scrollTop=scroll;
  if(focused)list.querySelector(`[data-port="${focused}"]`)?.focus({preventScroll:true});
}
function nextTurn(row) {
  if (!isLive()) return row.lastCheck ? shortDate(row.lastCheck) + '\n' + time(row.lastCheck).slice(0, 5) : '—'
  if (row.disabled) return '—'
  if(row.loaded===false) return data.schedulerMode==='single_proxy'?'Outside this run':'Restart to load';
  if(row.mode==='checking') return 'In progress';
  if(['stopped','disabled','possible_slots'].includes(row.mode)) return '—';
  if(row.quarantineUntil>Date.now()) return `Quarantined ${duration((row.quarantineUntil-Date.now())/1000)}`;
  if(row.retryAt>Date.now()) return `Retry in ${duration((row.retryAt-Date.now())/1000)}`;
  if(row.mode==='starting') return 'Starting…';
  if(SessionView.menuPrepared(row)) {
    const due=Math.max(row.checkEligibleAt||0,data.nextPoolTurnAt||0);
    if(due>Date.now()) return `Eligible in ${duration((due-Date.now())/1000)}`;
    if(data.nextProvince&&row.province!==data.nextProvince) return `Prefers ${data.nextProvince} next`;
  }
  if(row.mode==='waiting_for_browser'&&row.browserEligibleAt>Date.now()+1000) return `Ready in ${duration((row.browserEligibleAt-Date.now())/1000)}`;
  if(['round_robin','health_priority','fair_rotation'].includes(data.schedulerMode)) {
    const position=(data.roundRobinOrder||[]).indexOf(row.id);
    return position>=0?`Queue #${position+1}`:'Waiting';
  }
  const due=Math.max(row.retryAt||0,row.browserEligibleAt||0,row.nextCheckAt||0);
  return due>Date.now()?duration((due-Date.now())/1000):'Awaiting turn';
}
function renderSummary() {
  if (!data) return
  const live = isLive()
  const active = activeMonitor()
  const sitePaused = live && data.sitePauseUntil > Date.now()
  const sharedBrowser = data.schedulerMode === 'shared_browser'
  const status = disconnected ? 'Dashboard offline' : data.possibleSlot ? 'Possible appointment' : data.sharedPause ? 'Shared pause' :
    !active ? 'Monitor stopped' : data.stale ? 'Report is stale' : sitePaused ? 'Checks paused' : live ? 'Monitor running' : 'Monitor starting'
  if ($('connection').textContent !== status) $('connection').textContent = status
  $('connection').classList.toggle('live',live && !sitePaused)
  $('connection').classList.toggle('warning',sitePaused || (active && data.stale))
  const city = data.locationMode === 'alternate' ? 'Madrid + Barcelona' : data.locationMode
  if ($('province').textContent !== city) {
    $('province').textContent = city
    document.title = city + ' · Appointment watch'
  }
  if (!locationDirty) $('location-mode').value = data.locationMode
  $('location-mode').disabled = busy || disconnected || data.possibleSlot
  $('apply-location').disabled = $('location-mode').disabled || !locationDirty
  $('location-help').textContent = locationDirty ? 'Apply to change the next check.' : 'TIE fingerprints · Any office · Without Cl@ve'
  $('run').hidden = data.processAlive || data.possibleSlot
  $('stop').hidden = !data.processAlive || data.possibleSlot
  $('run').disabled = busy || disconnected || data.processAlive || data.possibleSlot || data.sharedPause || !data.proxies.some(row=>!row.disabled)
  $('stop').disabled = busy || disconnected || !data.processAlive || data.possibleSlot
  $('pause').hidden = !active && !frozenEvents
  $('pause').disabled = false
  $('turn-label').textContent = live ? 'Next turn' : 'Last check (ES)'
  $('reset-countdowns').disabled = busy || !live || data.possibleSlot || !data.countdownResetSupported
  $('reset-help').textContent = 'Clears failure cooldowns. Quarantines stay in effect.'
  $('reset-pool').disabled = busy || disconnected || data.possibleSlot || data.sharedPause ||
    (data.processAlive && !data.poolResetSupported)
  $('gap').textContent = Math.ceil(data.targetGap || data.gap || 30)
  $('gap-label').textContent = sharedBrowser ? 'minimum between slot checks' : 'minimum between starts'
  $('interval').textContent = sharedBrowser ? (data.maxParallelFlows || data.workers || 5) : (data.interval || 30)
  $('interval-label').textContent = sharedBrowser ? 'parallel Chrome workers' : 's per proxy'
  const wait = duration((data.nextPoolTurnAt-Date.now())/1000)
  $('pool-turn').textContent = !live ? 'Scheduling begins when the monitor starts.' :
    data.proxies.some(row=>row.mode==='checking') ? 'Check in progress' :
    data.nextPoolTurnAt > Date.now() ? (sharedBrowser ? 'Next form eligible in ' : 'Next turn eligible in ')+wait : 'Waiting for the next eligible proxy.'
  $('transport-mode').textContent = data.availabilityTransport === 'native_browser' ? 'Browser checks' : 'Direct API checks'
  const single = live && data.schedulerMode==='single_proxy'
  $('transport-help').textContent = single ? 'One Chrome session · '+data.proxies.find(row=>row.loaded)?.label :
    live && sharedBrowser ? (data.maxParallelFlows||5)+' parallel workers · one Chrome process · a fresh context for each proxy · '+duration(data.postSuccessSeconds||20)+' minimum between successful checks.' : 'Each eligible proxy takes one turn at a time.'
  const enabled = data.proxies.filter(row=>!row.disabled)
  const latest = data.successfulChecks?.[0]
  const activity = data.checkActivity
  $('latest-result').textContent = data.possibleSlot ? 'Possible appointment' :
    latest?.title === 'Cl@ve route offered' ? 'No slots without Cl@ve' : latest?.title || 'No results yet'
  $('latest-time').textContent = latest ? [latest.province,localTime(latest.time)].filter(Boolean).join(' · ') : ''
  $('completed').textContent = data.completed
  $('recent-results').textContent = (activity?.resultsLast15Minutes || 0) + ' in the last 15 min'
  $('successful').textContent = enabled.length
  $('with-results').textContent = enabled.filter(row=>row.checks>0).length + ' with results'
  $('checking-label').textContent = active ? 'Checking now' : 'Disabled proxies'
  $('checking').textContent = live ? data.proxies.filter(row=>row.mode==='checking').length : active ? '—' : data.proxies.length - enabled.length
  $('cooldown').textContent = live ? enabled.filter(row=>row.mode==='cooldown'||row.retryAt>Date.now()||row.quarantineUntil>Date.now()).length+' cooling down' : active ? 'Awaiting report' : data.proxies.length + ' in total'
  $('check-activity').textContent = live && activity?.lastStartedAt ? 'Last start '+time(activity.lastStartedAt)+' ES' +
    (activity.latestStartGapSeconds > 0 ? ' · Last gap '+duration(activity.latestStartGapSeconds) : '') : ''
  const notice = disconnected ? 'Connection lost. Showing the last available data.' :
    data.possibleSlot ? (data.bookingEvidence?.summary || 'A possible appointment is waiting for review.') :
    data.sharedPause ? 'Another computer found a possible appointment. Checks are paused across the shared pool.' :
    !enabled.length ? 'Enable a proxy in Proxies to start monitoring.' :
    active && data.stale ? 'The monitor is running, but its last report is out of date.' :
    sitePaused ? SessionView.poolNotice(data) :
    live && !single && data.notLoadedCount ? data.notLoadedCount+' proxies need a restart to join the pool.' :
    live ? SessionView.poolNotice(data) : ''
  const alert = $('notice')
  if (alert.dataset.message !== notice) {
    alert.dataset.message = notice
    alert.textContent = notice
    if ((data.possibleSlot || data.sharedPause) && !disconnected) {
      const link = el('a','primary',data.possibleSlot ? 'Review appointment' : 'View shared pause')
      link.href = '/booking'
      alert.append(link)
    }
  }
  alert.hidden = !notice
  $('updated').textContent = data.generatedAt ? 'Last report '+localTime(data.generatedAt*1000) : 'Waiting for the first report'
}
function renderProxies(){
  if(!data)return;
  const list=$('proxies');
  const focusedPort=list.contains(document.activeElement)?document.activeElement.dataset.port:null;
  list.replaceChildren();
  const filter=$('proxy-provider');
  if(data.categories&&filter.dataset.catalog!==JSON.stringify(data.categories)){
    filter.dataset.catalog=JSON.stringify(data.categories);
    filter.replaceChildren(new Option('All categories','all'),...Object.entries(data.categories).map(([id,label])=>new Option(label,id)));
    if(!Object.hasOwn(data.categories,proxyProvider))proxyProvider='all';
    filter.value=proxyProvider;
  }
  const matching=data.proxies.filter(row=>(proxyProvider==='all'||provider(row)===proxyProvider) &&
    [row.label,row.id,row.province].join(' ').toLowerCase().includes(proxyQuery))
  const disabledCount=matching.filter(row=>row.disabled).length;
  const visible=matching.filter(row=>showDisabled||!row.disabled).sort((a,b)=>{
    const rank=row=>row.mode==='checking'?0:row.mode==='starting'?1:row.quarantineUntil>Date.now()?4:row.disabled?5:row.browserAlive?2:3;
    return rank(a)-rank(b)||a.label.localeCompare(b.label,undefined,{numeric:true});
  });
  const toggle=$('show-disabled');
  toggle.hidden=disabledCount===0;
  toggle.textContent=`${showDisabled?'Hide':'Show'} disabled (${disabledCount})`;
  toggle.setAttribute('aria-pressed',String(showDisabled));
  if(!detail.open&&!showDisabled&&data.proxies.some(row=>row.id===selected&&row.disabled))selected=null;
  if(!visible.length){
    const message=matching.length?'Matching proxies are disabled. Select Show disabled to view them.':'No matching proxies.';
    list.append(el('p','empty',message));
  }
  for(const row of visible){
    const button=el('button',`proxy${selected===row.id?' selected':''}`);button.dataset.port=row.id;button.setAttribute('aria-pressed',String(selected===row.id));
    button.setAttribute('aria-haspopup','dialog');
    button.setAttribute('aria-controls','detail');
    const info=el('div'),name=el('span','port-name');name.append(el('span',`dot ${!isLive() ? (row.disabled?'disabled':'stopped') : row.mode}`),document.createTextNode(row.label));
    const state=row.disabled&&row.mode==='checking'?'Disabling after current check':!row.disabled&&row.quarantineUntil>Date.now()?'Quarantined':labels[row.mode]||row.mode;
    const progress = row.disabled && !(isLive() && row.mode==='checking') ? 'Disabled' :
      !isLive() ? (disconnected?'Offline':activeMonitor()?'Awaiting report':'Stopped') :
      row.mode==='checking' ? SessionView.describe(row,{...data,disconnected}).title : state
    info.append(name,el('span','port-state',`${row.province} / ${progress}${row.queued?' / queued':''}`));
    button.append(info,el('span','port-count',row.checks),el('span','port-next',nextTurn(row)));list.append(button);
    if(focusedPort===row.id)button.focus({preventScroll:true});
  }
  $('clear').hidden=!selected;
  if (detail.open) renderDetail();
}
function renderDetail(){
  const row=data?.proxies.find(row=>row.id===selected);
  if(!row){
    if(detail.open)detail.close();
    return;
  }
  $('detail-title').textContent=row.label
  $('detail-message').textContent=row.message
  $('detail-message').hidden=!row.message || !isLive()
  $('detail-last').textContent=row.lastAvailability?availabilityLabel(row.lastAvailability):'No result in recent history';
  $('detail-report').textContent = row.lastReportAt ? localTime(row.lastReportAt * 1000) : '—'
  const view=SessionView.describe(row,{...data,disconnected});
  $('detail-mode').textContent=view.title;
  $('detail-progress-caption').closest('section').hidden = !isLive()
  $('confirmed-row').hidden = $('expected-row').hidden = !['checking','ready','prepared'].includes(view.state)
  $('detail-progress-caption').textContent=view.detail;
  $('detail-journey').replaceChildren();
  if(['checking','ready','prepared'].includes(view.state))$('detail-journey').append(progressRail(view,true));
  $('detail-city').textContent=row.province;
  $('detail-confirmed').textContent=SessionView.stages[view.confirmed]?.page||'Not confirmed for this check';
  $('detail-expected').textContent=SessionView.stages[view.expected]?.page||'—';
  $('detail-browser').textContent=disconnected?'Unknown':!data.processAlive?'Closed':data.stale?'Unknown':row.browserAlive?'Open':'Closed';
  $('detail-transport').textContent=row.availabilityTransport==='direct_api'?'Direct API':row.availabilityTransport==='native_browser'?'Browser':'—';
  $('detail-turn-label').textContent = isLive() ? 'Next eligible turn' : 'Last check'
  $('detail-next').textContent = isLive() ? nextTurn(row) : localTime(row.lastCheck)
  $('detail-failures').textContent=`${row.consecutiveCheckFailures||0}${row.quarantineUntil>Date.now()?' / quarantined':''}`;
  const quarantined=row.quarantineUntil>Date.now();
  $('run-single').hidden=data.processAlive||data.possibleSlot||!row.configured||row.disabled;
  $('run-single').disabled=busy||disconnected||data.sharedPause;
  $('reset-quarantine').hidden=!quarantined;
  $('reset-quarantine').disabled=busy||disconnected||data.possibleSlot||row.mode==='checking';
  $('check-port').textContent=isLive()&&row.mode==='checking'?'Check in progress':row.queued?'Check queued':'Queue check';
  $('check-port').disabled=busy||disconnected||data.possibleSlot||data.sharedPause||row.queued||isLive()&&row.mode==='checking'||row.configured===false;
  const waitingForBrowser = isLive() && data.schedulerMode==='shared_browser' && !row.browserAlive;
  $('open-proxy').disabled=busy||disconnected||data.possibleSlot||data.sharedPause||row.configured===false||waitingForBrowser;
  $('open-proxy-help').textContent=waitingForBrowser?'Open Chrome when this proxy takes its turn.':quarantined?'Reset quarantine to clear this proxy’s failure streak.':row.disabled?'Queued checks wait until you enable this proxy.':!activeMonitor()?'Queued checks wait until you start the monitor.':'Queued checks run at the next eligible turn.';
  $('toggle-proxy').textContent=row.disabled?'Enable proxy':'Disable proxy';
  $('toggle-proxy').disabled=busy||disconnected||data.possibleSlot;
}
function selectProxy(trigger){
  selected=trigger.dataset.port;
  if(data?.proxies.some(row=>row.id===selected)&&!detail.open){
    drawerTrigger=trigger;
    $('detail-feedback').hidden=true;
    renderDetail();
    detail.showModal();
  }
  renderProxies();
  renderEvents();
}
function showFeedback(message,port){
  const target=detail.open&&selected===port?$('detail-feedback'):$('feedback');
  target.textContent=message;
  target.hidden=false;
}
function renderEvents(){
  if(!data)return;
  const timeline=filter==='result'||filter==='slot';
  const feed = frozenEvents || data;
  let source = timeline ? feed.successfulChecks || [] : feed.events;
  if (filter === 'result') {
    const failures = feed.events.filter(event => event.resultPageError);
    source = [...source, ...failures].sort((a,b) => Date.parse(b.time) - Date.parse(a.time));
  }
  const proxyLabels=new Map(data.proxies.map(row=>[row.id,row.label]));
  const events=source.filter(event=>
    (!selected||event.proxy===selected) &&
    (!cityFilter||event.province===cityFilter) &&
    (filter==='all'||event.kind===filter||(filter==='result'&&(event.kind==='slot'||event.resultPageError))) &&
    `${event.title} ${event.detail} ${event.proxy||''} ${proxyLabels.get(event.proxy)||''} ${event.province||''}`.toLowerCase().includes(query)
  );
  $('activity-title').textContent = frozenEvents ? 'Activity paused' : 'Activity'
  const unconfirmed = timeline ? events.filter(event => event.resultPageError).length : 0;
  const count = events.length - unconfirmed;
  const noun = timeline ? 'result' : 'event'
  $('event-count').textContent = count + ' ' + noun + (count === 1 ? '' : 's') +
    (unconfirmed ? ' · ' + unconfirmed + ' unconfirmed' : '') + (selected ? ' · ' + (proxyLabels.get(selected) || selected) : '')
  $('clear').hidden = !selected
  $('reset-filters').hidden = !query && !cityFilter && !selected && filter==='result'
  const stream=$('events'),scroll=stream.scrollTop;
  stream.classList.toggle('timeline',timeline);
  stream.setAttribute('aria-label',timeline?'Availability results':'Monitor event log');
  const next = new Map();
  const add = (key, create) => {
    next.set(key, visibleEvents.get(key) || create());
  };
  let day=null;
  for(const event of events){
    const eventDay = timeline && eventDayFormat.format(new Date(event.time));
    if(timeline && day !== eventDay){
      add('day:'+eventDay, () => el('h3','timeline-day',eventDay));
      day=eventDay;
    }
    const label = proxyLabels.get(event.proxy) || event.proxy;
    const key = JSON.stringify([timeline,event.id,event.time,event.kind,event.title,event.detail,event.province,event.checkNumber,label]);
    add(key, () => eventRow(event, label, timeline));
  }
  if(!events.length){
    const message=
      filter==='slot'?'No possible appointments in recent history.':
      timeline?'No completed checks match these filters.':'No matching events. Try another filter.';
    add(message, () => el('p','empty',message));
  }
  for (const [key,node] of visibleEvents) {
    if (!next.has(key)) node.remove();
  }
  let current = stream.firstChild;
  for (const node of next.values()) {
    if (node !== current) stream.insertBefore(node, current);
    current = node.nextSibling;
  }
  visibleEvents = next;
  stream.scrollTop=scroll;
}
function eventRow(event, label, timeline) {
  const np=nepalTime(event.time), es=time(event.time);
  const item=el('article',`event ${event.kind}`),timestamp=el('time','',`${np} NP`);timestamp.dateTime=event.time;
  timestamp.setAttribute('aria-label',`Nepal (Kathmandu): ${np}; Spain (Madrid): ${es}`);
  timestamp.append(el('small','timezone-spain',`${es} ES`));
  timestamp.append(el('small','',eventDateFormat.format(new Date(event.time))));
  const icon=el('span','event-icon',{error:'!',result:'✓',slot:'★',step:'›',start:'↗',system:'·'}[event.kind]||'·');icon.setAttribute('aria-hidden','true');
  const content=el('div'),title=el('div','event-title');title.append(el('span','',event.title));
  if(event.proxy){const port=el('button','event-port',label);port.dataset.port=event.proxy;port.setAttribute('aria-label',`Filter ${label}`);title.append(port);}
  const description = timeline && event.resultPageError
    ? [event.province, 'Availability unconfirmed', event.detail].filter(Boolean).join(' · ')
    : timeline
    ? [event.province, event.checkNumber && 'Check #' + event.checkNumber, event.detail === 'Final availability result' ? '' : event.detail].filter(Boolean).join(' · ')
    : event.detail
  content.append(title, el('p','',description))
  item.append(timestamp,icon,content)
  return item
}
async function loadStatus() {
  const version = ++refreshVersion
  try {
    const response = await fetch('/api/status',{cache:'no-store',signal:AbortSignal.timeout(10000)})
    if (!response.ok) throw Error('Status unavailable')
    const latest = await response.json()
    if (version !== refreshVersion) return
    data = latest
    disconnected = false
    renderSummary()
    renderLiveSessions()
    const inventory = JSON.stringify([data.proxies,data.categories,data.processAlive,data.pausedByUser,data.sharedPause,data.stale,data.running])
    if (inventory !== lastInventory) {
      renderProxies()
      lastInventory = inventory
    } else if (detail.open) renderDetail()
    if (!frozenEvents) renderEvents()
  } catch {
    if (version !== refreshVersion) return
    disconnected = true
    lastInventory = ''
    renderProxies()
    $('connection').textContent = 'Dashboard offline'
    $('connection').classList.remove('live')
    $('run').disabled = $('stop').disabled = true
    $('notice').textContent = 'Cannot reach the dashboard. Retrying shortly.'
    $('notice').hidden = false
    renderSummary()
    renderLiveSessions()
    renderDetail()
  }
}
async function refresh() {
  if (!busy) await loadStatus()
  setTimeout(refresh,3000)
}
async function command(action,port,mode){
  if(busy||!data||disconnected)return;busy=true;refreshVersion++;renderSummary();renderDetail();
  try{const response=await fetch('/api/control',{method:'POST',headers:{'Content-Type':'application/json','X-Dashboard-Token':data.controlToken},body:JSON.stringify({action,...(port?{port}:{}),...(mode?{mode}:{})}),signal:AbortSignal.timeout(10000)});const result=await response.json();if(response.ok&&action==='location'){locationDirty=false;data.locationMode=mode;}showFeedback(result.message,port);
    if(response.ok)await loadStatus()
  }
  catch{showFeedback('Could not confirm the action. Check the live state before retrying.',port);}
  finally{busy=false;renderSummary();renderDetail();}
}
$('location-mode').addEventListener('change',()=>{
  locationDirty = $('location-mode').value !== data?.locationMode
  renderSummary()
})
$('proxy-search').addEventListener('input',event=>{
  proxyQuery = event.target.value.trim().toLowerCase()
  renderProxies()
  $('proxies').scrollTop = 0
})
$('reset-filters').addEventListener('click',()=>{
  selected = null
  cityFilter = query = $('city-filter').value = $('search').value = ''
  filter = 'result'
  for(const item of document.querySelectorAll('[data-filter]'))item.setAttribute('aria-pressed',String(item.dataset.filter===filter))
  renderProxies()
  renderEvents()
  $('events').scrollTop = 0
  $('search').focus()
})
document.addEventListener('keydown',event=>{
  if (event.key==='Escape' && !detail.open) $('run').closest('.header-actions').querySelector('details').open=false
})

$('show-ready').addEventListener('change',renderLiveSessions);
$('reset-countdowns').addEventListener('click',()=>command('reset-countdowns'));
$('reset-pool').addEventListener('click',()=>{
  if (!window.confirm('Reset all proxy check counts to zero and clear proxy cooldowns and quarantines? Active checks will finish normally. ICP pauses and history will be preserved.')) return
  $('reset-pool').closest('details').open = false
  command('reset-pool')
})
$('apply-location').addEventListener('click',()=>command('location',null,$('location-mode').value));
$('city-filter').addEventListener('change',event=>{cityFilter=event.target.value;renderEvents();});
$('proxy-provider').addEventListener('change',event=>{
  proxyProvider=event.target.value;
  if(selected&&data&&!data.proxies.some(row=>row.id===selected&&(proxyProvider==='all'||provider(row)===proxyProvider)))selected=null;
  renderProxies();renderEvents();
});
$('run').addEventListener('click',()=>command('start'));$('stop').addEventListener('click',()=>command('stop'));$('check-port').addEventListener('click',()=>command('check',selected));
$('run-single').addEventListener('click',()=>command('start-single',selected));
$('open-proxy').addEventListener('click',()=>command('open-proxy',selected));
$('reset-quarantine').addEventListener('click',()=>command('reset-quarantine',selected));
$('toggle-proxy').addEventListener('click',()=>{const row=data?.proxies.find(row=>row.id===selected);if(row)command(row.disabled?'enable-proxy':'disable-proxy',row.id);});
document.addEventListener('click',event=>{
  const trigger=event.target.closest('[data-port]');
  if(trigger)selectProxy(trigger);
});
$('close-detail').addEventListener('click',()=>detail.close());
detail.addEventListener('click',event=>{
  if(event.target!==detail)return;
  const bounds=detail.getBoundingClientRect();
  if(event.clientX<bounds.left||event.clientX>bounds.right||event.clientY<bounds.top||event.clientY>bounds.bottom)detail.close();
});
detail.addEventListener('close',()=>{
  if(!showDisabled&&data?.proxies.some(row=>row.id===selected&&row.disabled)){
    selected=null;
    renderProxies();
    renderEvents();
  }
  const identifier=drawerTrigger?.dataset.port;
  const replacement=[...document.querySelectorAll('[data-port]')].find(button=>button.dataset.port===identifier);
  const target=drawerTrigger?.isConnected?drawerTrigger:replacement;
  (target||$('show-disabled')).focus({preventScroll:true});
  drawerTrigger=null;
});
$('clear').addEventListener('click',()=>{selected=null;renderProxies();renderEvents();});
$('show-disabled').addEventListener('click',()=>{showDisabled=!showDisabled;renderProxies();renderEvents();});
$('pause').addEventListener('click',()=>{frozenEvents=frozenEvents?null:{events:[...(data?.events||[])],successfulChecks:[...(data?.successfulChecks||[])]};$('pause').textContent=frozenEvents?'Resume feed':'Pause feed';renderEvents();});
for(const button of document.querySelectorAll('[data-filter]'))button.addEventListener('click',()=>{filter=button.dataset.filter;for(const item of document.querySelectorAll('[data-filter]'))item.setAttribute('aria-pressed',String(item===button));renderEvents();});
$('search').addEventListener('input',event=>{query=event.target.value.toLowerCase().trim();renderEvents();});
setInterval(() => {
  if (!isLive()) return
  renderSummary()
  const rows = new Map(data.proxies.map(row => [row.id, row]))
  for (const button of $('proxies').querySelectorAll('.proxy')) {
    const row = rows.get(button.dataset.port)
    if (row) button.querySelector('.port-next').textContent = nextTurn(row)
  }
}, 1000)
refresh();
