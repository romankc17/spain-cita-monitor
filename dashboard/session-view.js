'use strict';
const SessionView = (() => {
  const stages = [
    {id:'province', label:'Province', page:'province selection'},
    {id:'procedure', label:'Procedure', page:'procedure selection'},
    {id:'information', label:'Instructions', page:'instructions'},
    {id:'identity', label:'Applicant', page:'applicant form'},
    {id:'menu', label:'Request', page:'appointment request'},
    {id:'result', label:'Result', page:'availability result'},
  ];
  function stageState(view, index) {
    if(index===0&&view.provinceSkipped) return 'skipped';
    if(index<=view.confirmed) return 'confirmed';
    return index===view.expected?'expected':'upcoming';
  }
  function menuPrepared(row, now = Date.now()) {
    return row.mode==='waiting'&&row.browserAlive&&!row.disabled&&row.phase==='menu'&&
      !row.pendingAt&&!row.preparingAt&&row.warmUntil>now&&!(row.retryAt>now)&&!(row.quarantineUntil>now);
  }
  function menuReady(row, now = Date.now(), poolDue = 0) {
    return menuPrepared(row,now)&&Math.max(row.checkEligibleAt||0,poolDue||0)<=now;
  }
  function remaining(deadline, now) {
    const seconds=Math.max(0,Math.ceil((deadline-now)/1000));
    return seconds>=60?`${Math.floor(seconds/60)}m ${String(seconds%60).padStart(2,'0')}s`:`${seconds}s`;
  }
  function poolNotice(data, now = Date.now()) {
    if (!data.running || !data.processAlive || data.stale || data.possibleSlot) return '';
    if (data.sitePauseUntil > now) {
      const restriction = data.events.find(event => event.kind === 'error' &&
        ['Site rate limit (429)', 'Site rejected the request'].includes(event.title));
      const reason = restriction?.title === 'Site rate limit (429)' ? 'ICP rate limit (429)' :
        restriction ? 'ICP rejected a request' : 'ICP cooldown';
      const until = new Date(data.sitePauseUntil);
      const clock = timeZone => until.toLocaleTimeString('en-GB', {timeZone, hour12:false});
      return `${reason}. Checks resume after ${clock('Asia/Kathmandu')} Nepal time (${clock('Europe/Madrid')} Spain time). Current availability is unknown.`;
    }
    const enabled = data.proxies.filter(row => !row.disabled);
    if (!enabled.length) return 'All proxies are disabled. No new checks can start.';
    const loaded = enabled.filter(row => row.loaded !== false);
    if (!loaded.length) return 'No enabled proxy is loaded. Restart the monitor to load the configured proxies.';
    const earliest = Math.min(...loaded.map(row => Math.max(row.retryAt || 0, row.quarantineUntil || 0)));
    if (earliest > now && !loaded.some(row => row.mode === 'checking')) {
      const reason = loaded.length === 1 ? `${loaded[0].label} is ${loaded[0].quarantineUntil > now ? 'quarantined' : 'cooling down'}`
        : 'All enabled, loaded proxies are cooling down';
      const until = new Date(earliest).toLocaleTimeString([], {timeZone:'Asia/Kathmandu',hour12:false});
      return `${reason}. No new checks can start before ${until} Nepal time. Availability is unknown.`;
    }
    const last = Math.max(...loaded.map(row => row.lastCheck || 0));
    const failure = data.events.find(event => event.kind === 'error' && Date.parse(event.time) > Math.max(last, now-600000)
      && loaded.some(row => row.id === event.proxy));
    if (failure) return `Availability unconfirmed. Latest error${failure.province ? ' in '+failure.province : ''} — ${failure.title}. ${failure.detail}`;
    return '';
  }
  function describe(row, context, now = Date.now()) {
    const fresh = !context.disconnected && !context.stale && context.running && context.processAlive;
    const confirmed = row.mode==='checking' ? stages.findIndex(stage=>stage.id===row.confirmedPhase) : -1;
    const provinceSkipped = row.availabilityTransport==='direct_api';
    const nextPhase = provinceSkipped&&row.phase==='province'?'procedure':row.phase;
    const expected = row.mode==='checking' ? stages.findIndex(stage=>stage.id===nextPhase) : -1;
    if(row.mode==='possible_slots') return {state:'found', title:'Possible appointment recorded',
      detail:fresh&&row.browserAlive?'Browser preserved for your review':'Review the recorded result; live browser status is unavailable', confirmed:-1, expected:-1};
    if(!fresh) return {state:'unavailable', title:context.disconnected?'Connection lost':context.pausedByUser?'Monitor stopped':context.stale?'Report is stale':'Monitor stopped',
      detail:'Live progress is unavailable. Previous results are preserved.', confirmed:-1, expected:-1};
    if(row.mode==='checking'&&row.preparingAt) return {state:'checking', title:expected>=0?`Preparing ${stages[expected].page}`:'Preparing appointment menu',
      detail:confirmed>=0?`Last confirmed: ${stages[confirmed].page}. Slot check waits for its scheduled turn.`:'Opening the official forms before the scheduled slot check', confirmed, expected, provinceSkipped};
    if(row.mode==='checking'&&row.availabilityTransport==='direct_api'&&row.phase==='result') {
      const elapsed = row.pendingAt ? Math.max(0, Math.floor((now-row.pendingAt)/1000)) : 0;
      if(elapsed>=30) return {state:'checking', title:'Slow availability response',
        detail:`Waiting ${elapsed}s. Other eligible proxies can check while this request finishes.`, confirmed, expected, provinceSkipped};
      return {state:'checking', title:'Checking with direct API',
        detail:'Waiting for the availability result. No duplicate native submission is sent.', confirmed, expected, provinceSkipped};
    }
    if(row.mode==='checking') return {state:'checking', title:expected>=0?`Opening ${stages[expected].page}`:'Check in progress',
      detail:confirmed>=0?`Last confirmed: ${stages[confirmed].page}`:'Waiting for the first official page', confirmed, expected};
    if(row.disabled) return {state:'disabled', title:'Disabled', detail:'Excluded from future checks', confirmed:-1, expected:-1};
    if(row.mode==='stopped') return {state:'stopped', title:'This browser is stopped', detail:'This session is not checking for appointments', confirmed:-1, expected:-1};
    if(row.loaded===false) return {state:'unavailable', title:'Restart to load this proxy', detail:'This endpoint is not in the current running pool', confirmed:-1, expected:-1};
    if(row.mode==='starting') return {state:'starting', title:'Starting the browser', detail:'Waiting for the extension to report ready', confirmed:-1, expected:-1};
    if(row.quarantineUntil>now) return {state:'quarantine', title:'Temporarily quarantined', detail:'Repeated failed checks. Other proxies continue.', confirmed:-1, expected:-1};
    if(row.mode==='cooldown'||row.retryAt>now) return {state:'cooldown', title:'Cooling down', detail:row.message, confirmed:-1, expected:-1};
    if(menuPrepared(row,now)) {
      const progress={confirmed:4,expected:-1,provinceSkipped};
      if(row.checkEligibleAt>now) return {...progress,state:'prepared',title:'Menu prepared · proxy cooldown',
        detail:`Next allowed check in ${remaining(row.checkEligibleAt,now)}. The page is ready; this proxy's interval has not elapsed.`};
      if(context.nextPoolTurnAt>now) return {...progress,state:'prepared',title:'Menu prepared · waiting for pool turn',
        detail:`This proxy is eligible. The next pool turn is in ${remaining(context.nextPoolTurnAt,now)}.`};
      return {...progress,state:'ready',title:'Eligible to check now',
        detail:'One click remains. Waiting for an available check slot.'};
    }
    return {state:'waiting', title:row.browserAlive?'Ready for its next turn':'Waiting to open a browser',
      detail:row.checks?`${row.checks} completed availability ${row.checks===1?'check':'checks'}`:'No completed availability check yet', confirmed:-1, expected:-1};
  }
  return {stages, describe, stageState, menuPrepared, menuReady, poolNotice};
})();
if(typeof module!=='undefined') module.exports = SessionView;
