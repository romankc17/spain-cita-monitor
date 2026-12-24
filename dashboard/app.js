'use strict';
const $ = id => document.getElementById(id);
let data = null, frozenEvents = null, selected = null, filter = 'result', query = '', busy = false, disconnected = false, cityFilter = '', locationDirty = false;
let showDisabled = false;
let proxyProvider = 'all';
const provider = row => row.category || (row.id.startsWith('DI-')?'dataimpulse':row.id.startsWith('OX-')?'oxylabs':row.id.startsWith('FD-')?'floppydata':row.id.startsWith('SX-')?'soax':row.residential?'residential':row.id.startsWith('WS-')?'webshare':'decodo');
const detail = $('detail');
let drawerTrigger = null;
const labels = {not_loaded:'Restart to load',checking:'Checking',cooldown:'Cooling down',waiting:'Waiting for next turn',waiting_for_browser:'Waiting to resume',starting:'Starting browser',stopped:'Stopped',disabled:'Disabled',possible_slots:'Possible slot'};
const time = value => value ? new Date(value).toLocaleTimeString([], {hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false,timeZone:'Europe/Madrid'}) : 'Not yet';
const nepalTime = value => value ? new Date(value).toLocaleTimeString([], {hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false,timeZone:'Asia/Kathmandu'}) : 'Not yet';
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
  return [result.title,result.province,time(result.time)].filter(Boolean).join(' · ');
}
function renderLiveSessions() {
  if(!data)return;
  const list=$('live-sessions'),focused=list.contains(document.activeElement)?document.activeElement.closest('[data-port]')?.dataset.port:null;
  const live=!disconnected&&!data.stale&&data.running&&data.processAlive;
  const checking=data.proxies.filter(row=>row.mode==='checking'),starting=data.proxies.filter(row=>row.mode==='starting');
  const now=Date.now(),prepared=data.proxies.filter(row=>SessionView.menuPrepared(row,now));
  const ready=prepared.filter(row=>SessionView.menuReady(row,now,data.nextPoolTurnAt));
  $('live-subtitle').textContent=live?`${checking.length} checking · ${starting.length} starting · ${ready.length} eligible now · ${prepared.length-ready.length} prepared and waiting`:'Previous results are saved. Live progress will return when monitoring resumes.';
  $('live-freshness').textContent=disconnected?'Connection lost':data.stale?'Stale report':`Report ${reportAge(data.generatedAt).toLowerCase()}`;
  $('live-freshness').classList.toggle('is-stale',disconnected||data.stale);
  const rows=live?data.proxies.filter(row=>['checking','starting','possible_slots'].includes(row.mode)):[];
  if(live&&$('show-ready').checked)rows.push(...prepared);
  const rank={possible_slots:0,checking:1,starting:2,waiting:3};
  rows.sort((a,b)=>(rank[a.mode]-rank[b.mode])||a.label.localeCompare(b.label,undefined,{numeric:true}));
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
    empty.append(el('strong','',live?'Waiting for the next eligible proxy':disconnected?'Dashboard connection lost':data.stale?'Waiting for a fresh monitor report':'Monitoring is stopped'));
    empty.append(el('p','',live?'No form check is in progress. Proxies will start as their cooldowns and the shared schedule allow.':'No live progress is shown until the monitor reports again. Your completed checks remain below.'));
    list.append(empty);
  }
  list.scrollTop=scroll;
  if(focused)list.querySelector(`[data-port="${focused}"]`)?.focus({preventScroll:true});
}
function nextTurn(row) {
  if(disconnected || data.stale || !data.running) return '—';
  if(row.loaded===false) return 'Restart to load';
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
  if(!data)return;
  const live=!disconnected&&data.running&&data.processAlive;
  $('connection').textContent=disconnected?'Dashboard offline':data.stale?'Report is stale':live?'Monitor running':data.processAlive?'Monitor starting':'Monitor stopped';
  $('connection').classList.toggle('live',live);
  $('province').textContent=data.locationMode==='alternate'?'Madrid + Barcelona':data.locationMode;
  document.title=`${$('province').textContent} · Appointment watch`;
  if(!locationDirty)$('location-mode').value=data.locationMode;
  $('apply-location').disabled=busy||disconnected||data.possibleSlot;
  const coverage='Fingerprinting · one saved applicant · any office · without Cl@ve';
  $('location-help').textContent=data.locationMode==='alternate'?coverage+' · Prefers alternating cities when both are ready.':coverage;
  $('completed').textContent=data.completed;
  const activity=data.checkActivity;
  const [latest,previous]=(data.successfulChecks||[]).slice(0,2);
  const resultGap=Date.parse(latest?.time)-Date.parse(previous?.time);
  $('check-activity').textContent=activity?
    `Last check started ${time(activity.lastStartedAt)} · Last result ${time(activity.lastResultAt)}${Number.isFinite(resultGap)?` · Latest result gap ${resultGap/1000}s`:''} · Last 15m: ${activity.startsLast15Minutes} starts, ${activity.resultsLast15Minutes} results${Number.isFinite(activity.latestStartGapSeconds)?` · Latest start gap ${duration(activity.latestStartGapSeconds)}`:''}`:'';
  const enabled = data.proxies.filter(row=>!row.disabled);
  $('successful').textContent=`${enabled.filter(row=>row.checks>0).length} / ${enabled.length}`;
  $('checking').textContent=live?data.proxies.filter(row=>row.mode==='checking').length:'—';
  $('cooldown').textContent=live?data.proxies.filter(row=>row.mode==='cooldown'||(row.retryAt>Date.now()&&row.mode==='waiting_for_browser')).length:'—';
  $('gap').textContent=Math.ceil(data.targetGap||data.gap||30);$('interval').textContent=data.interval||30;
  $('run').disabled=busy||disconnected||data.processAlive||data.possibleSlot;
  $('stop').disabled=busy||disconnected||!data.processAlive||data.possibleSlot;
  $('reset-countdowns').disabled=busy||disconnected||!live||data.stale||data.possibleSlot||!data.countdownResetSupported;
  $('reset-help').textContent=live&&!data.countdownResetSupported?'Restart the monitor once to enable round-robin reset.':'Restarts the round and clears waiting failure cooldowns. Quarantines remain in effect.';
  $('pool-turn').textContent=['round_robin','health_priority','fair_rotation'].includes(data.schedulerMode)&&live&&!data.stale?
    (data.nextPoolTurnAt>Date.now()?`Next start in ${duration((data.nextPoolTurnAt-Date.now())/1000)}`:data.schedulerMode==='fair_rotation'?'Strict round-robin across eligible proxies; each endpoint waits its turn':data.schedulerMode==='health_priority'?'Recent successes get priority; every fifth turn tests another eligible proxy':'Waiting for the next eligible port'):'Scheduling applies after a monitor restart.';
  $('transport-mode').textContent=data.availabilityTransport==='direct_api'?'Direct API checks':data.availabilityTransport==='native_browser'?'Native browser checks':'Direct API on next start';
  $('transport-help').textContent=data.availabilityTransport==='native_browser'?'The browser submits each prepared official form.':'One fast availability request per scheduled turn; fresh browser preparation is still required.';
  const notice=data.possibleSlot?`${data.bookingEvidence?.summary || 'Possible appointment found. Open the preserved browser.'} Nothing has been booked.`:disconnected?'Cannot reach the dashboard server. The appointment monitor runs separately; its current state is unknown.':data.pausedByUser?'Monitoring was stopped from this dashboard. Use Start monitor to resume with saved sessions and cooldowns.':data.stale?'The monitor has not reported recently. These are the last known results; use Start monitor if it has stopped.':live&&data.sitePauseUntil>Date.now()?`ICP rejected access. New checks are paused until ${time(data.sitePauseUntil)} Madrid time.`:data.notLoadedCount?`${data.notLoadedCount} configured proxies are waiting to load. Stop and start the monitor to include them.`:'';
  const message=notice||SessionView.poolNotice(data);
  if($('notice').textContent!==message)$('notice').textContent=message;
  $('notice').hidden=!message;
  $('updated').textContent=data.generatedAt?`Monitor report ${time(data.generatedAt*1000)} Madrid time`:'Waiting for the first monitor report';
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
  const matching=data.proxies.filter(row=>proxyProvider==='all'||provider(row)===proxyProvider);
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
    const message=matching.length?'All matching proxies are disabled. Use Show disabled to review them.':'No proxies match this provider.';
    list.append(el('p','empty',message));
  }
  for(const row of visible){
    const button=el('button',`proxy${selected===row.id?' selected':''}`);button.dataset.port=row.id;button.setAttribute('aria-pressed',String(selected===row.id));
    button.setAttribute('aria-haspopup','dialog');
    button.setAttribute('aria-controls','detail');
    const info=el('div'),name=el('span','port-name');name.append(el('span',`dot ${row.mode}`),document.createTextNode(row.label));
    const state=row.disabled&&row.mode==='checking'?'Disabling after current check':!row.disabled&&row.quarantineUntil>Date.now()?'Quarantined':labels[row.mode]||row.mode;
    const progress=row.mode==='checking'?SessionView.describe(row,{...data,disconnected}).title:state;
    info.append(name,el('span','port-state',`${row.province} / ${progress}${row.queued?' / queued':''}`));
    button.append(info,el('span','port-count',row.checks),el('span','port-next',nextTurn(row)));list.append(button);
    if(focusedPort===row.id)button.focus({preventScroll:true});
  }
  $('clear').hidden=!selected;
  renderDetail();
}
function renderDetail(){
  const row=data?.proxies.find(row=>row.id===selected);
  if(!row){
    if(detail.open)detail.close();
    return;
  }
  $('detail-title').textContent=row.label;$('detail-mode').textContent=row.disabled&&row.mode==='checking'?'Disabling after current check':labels[row.mode];$('detail-message').textContent=`${row.province}: ${row.message}`;
  $('detail-last').textContent=row.lastAvailability?availabilityLabel(row.lastAvailability):'No result in recent history';
  $('detail-report').textContent=row.lastReportAt?time(row.lastReportAt*1000):'Awaiting browser';
  const view=SessionView.describe(row,{...data,disconnected});
  $('detail-mode').textContent=view.title;
  $('detail-progress-title').textContent=view.title;
  $('detail-progress-caption').textContent=view.detail;
  $('detail-journey').replaceChildren();
  if(['checking','ready','prepared'].includes(view.state))$('detail-journey').append(progressRail(view,true));
  $('detail-city').textContent=row.province;
  $('detail-confirmed').textContent=SessionView.stages[view.confirmed]?.page||'Not confirmed for this check';
  $('detail-expected').textContent=SessionView.stages[view.expected]?.page||'—';
  $('detail-browser').textContent=disconnected||data.stale?'Unknown (no fresh report)':row.browserAlive?'Open':'Closed';
  $('detail-transport').textContent=row.availabilityTransport==='direct_api'?'Direct API':row.availabilityTransport==='native_browser'?'Native browser':'Direct API on next monitor start';
  $('detail-next').textContent=nextTurn(row);
  $('detail-failures').textContent=`${row.consecutiveCheckFailures||0}${row.quarantineUntil>Date.now()?' / quarantined':''}`;
  const quarantined=row.quarantineUntil>Date.now();
  $('reset-quarantine').hidden=!quarantined;
  $('reset-quarantine').disabled=busy||disconnected||data.possibleSlot||row.mode==='checking';
  $('check-port').textContent=row.mode==='checking'?'Check in progress':row.queued?'Check queued':'Check this port';
  $('check-port').disabled=busy||disconnected||data.possibleSlot||(!row.loaded&&row.configured===false);
  $('open-proxy').disabled=busy||disconnected||data.possibleSlot||row.configured===false;
  $('open-proxy-help').textContent=quarantined?'Reset quarantine clears this port’s quarantine and failure streak. The normal shared schedule still applies.':'Open browser shows the window. Check queues availability for the next eligible turn.';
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
  const source=frozenEvents?(timeline?frozenEvents.successfulChecks:frozenEvents.events):(timeline?data.successfulChecks||[]:data.events);
  const hiddenProxies=new Set(showDisabled?[]:data.proxies.filter(row=>row.disabled).map(row=>row.id));
  const events=source.filter(event=>
    (event.kind==='slot'||!hiddenProxies.has(event.proxy)) &&
    (!selected||event.proxy===selected) &&
    (!cityFilter||event.province===cityFilter) &&
    (filter==='all'||event.kind===filter||(filter==='result'&&event.kind==='slot')) &&
    `${event.title} ${event.detail} ${event.proxy||''} ${event.province||''}`.toLowerCase().includes(query)
  );
  $('activity-title').textContent=timeline?(filter==='slot'?'Slots found timeline':'Successful checks timeline'):(selected?`Port ${selected} activity`:'Live activity');
  const proxyLabels=new Map(data.proxies.map(row=>[row.id,row.label]));
  $('activity-subtitle').textContent=frozenEvents?'Feed paused. Monitoring continues.':timeline?`${selected?`${proxyLabels.get(selected)||selected}. `:''}Completed checks only; a successful check can find no slots.`:selected?'Events for this proxy session':'Recent events from all ports';
  $('event-count').textContent=`${events.length} ${timeline?'completed checks':'events'}${frozenEvents?' / paused':''}`;
  const stream=$('events'),scroll=stream.scrollTop;stream.replaceChildren();stream.classList.toggle('timeline',timeline);
  stream.setAttribute('aria-label',timeline?'Successful availability checks timeline':'Monitor event log');
  let day=null;
  for(const event of events){
    const eventDay=new Date(event.time).toLocaleDateString([],{weekday:'short',year:'numeric',month:'short',day:'numeric',timeZone:'Europe/Madrid'});
    if(timeline&&day!==eventDay){stream.append(el('h3','timeline-day',eventDay));day=eventDay;}
    const item=el('article',`event ${event.kind}`),timestamp=el('time','',`${time(event.time)} ES`);timestamp.dateTime=event.time;
    timestamp.setAttribute('aria-label',`Spain (Madrid): ${time(event.time)}; Nepal (Kathmandu): ${nepalTime(event.time)}`);
    timestamp.append(el('small','timezone-nepal',`${nepalTime(event.time)} NP`));
    timestamp.append(el('small','',new Date(event.time).toLocaleDateString([],{month:'short',day:'numeric',timeZone:'Europe/Madrid'})));
    const icon=el('span','event-icon',{error:'!',result:'✓',slot:'★',step:'›',start:'↗',system:'·'}[event.kind]||'·');icon.setAttribute('aria-hidden','true');
    const content=el('div'),title=el('div','event-title');title.append(el('span','',event.title));
    if(event.proxy){const label=proxyLabels.get(event.proxy)||event.proxy;const port=el('button','event-port',label);port.dataset.port=event.proxy;port.setAttribute('aria-label',`Filter ${label}`);title.append(port);}
    content.append(title,el('p','',timeline?`${event.province||'City not recorded'} · Check #${event.checkNumber} completed · ${event.detail}`:event.detail));item.append(timestamp,icon,content);stream.append(item);
  }
  if(!events.length){
    const hidden=filter==='result'&&!selected&&!cityFilter&&!query&&source.some(event=>hiddenProxies.has(event.proxy));
    const message=hidden?'Recent results are from disabled proxies. Select Show disabled to see them.':
      filter==='slot'?'No confirmed possible-slot results in recent history.':
      timeline?'No completed checks match this view yet. See Errors for failed attempts.':'No matching events. Try another filter or wait for the next check.';
    stream.append(el('p','empty',message));
  }
  stream.scrollTop=scroll;
}
async function refresh(){
  try{const response=await fetch('/api/status',{cache:'no-store',signal:AbortSignal.timeout(5000)});if(!response.ok)throw Error();data=await response.json();disconnected=false;renderSummary();renderLiveSessions();renderProxies();if(!frozenEvents)renderEvents();}
  catch{disconnected=true;$('connection').textContent='Dashboard offline';$('connection').classList.remove('live');$('run').disabled=true;$('stop').disabled=true;renderSummary();renderLiveSessions();renderDetail();}
  finally{setTimeout(refresh,3000);}
}
async function command(action,port,mode){
  if(busy||!data)return;busy=true;renderSummary();renderDetail();
  try{const response=await fetch('/api/control',{method:'POST',headers:{'Content-Type':'application/json','X-Dashboard-Token':data.controlToken},body:JSON.stringify({action,...(port?{port}:{}),...(mode?{mode}:{})}),signal:AbortSignal.timeout(10000)});const result=await response.json();if(response.ok&&action==='location'){locationDirty=false;data.locationMode=mode;}showFeedback(result.message,port);
    if(response.ok&&action==='reset-countdowns'){
      const stateResponse=await fetch('/api/status',{cache:'no-store',signal:AbortSignal.timeout(5000)});
      if(!stateResponse.ok)throw Error('Status unavailable');
      data=await stateResponse.json();renderProxies();
    }
  }
  catch{showFeedback('Could not confirm the action. Check the live state before retrying.',port);}
  finally{busy=false;renderSummary();renderDetail();}
}
$('location-mode').addEventListener('change',()=>{locationDirty=true;});
$('show-ready').addEventListener('change',renderLiveSessions);
$('reset-countdowns').addEventListener('click',()=>command('reset-countdowns'));
$('apply-location').addEventListener('click',()=>command('location',null,$('location-mode').value));
$('city-filter').addEventListener('change',event=>{cityFilter=event.target.value;renderEvents();});
$('proxy-provider').addEventListener('change',event=>{
  proxyProvider=event.target.value;
  if(selected&&data&&!data.proxies.some(row=>row.id===selected&&(proxyProvider==='all'||provider(row)===proxyProvider)))selected=null;
  renderProxies();renderEvents();
});
$('run').addEventListener('click',()=>command('start'));$('stop').addEventListener('click',()=>command('stop'));$('check-port').addEventListener('click',()=>command('check',selected));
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
setInterval(()=>{if(!data)return;renderSummary();for(const row of data.proxies){const target=document.querySelector(`.proxy[data-port="${row.id}"] .port-next`);if(target)target.textContent=nextTurn(row);}},1000);
refresh();
