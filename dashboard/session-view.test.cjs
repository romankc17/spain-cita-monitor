const test = require('node:test');
const assert = require('node:assert/strict');
const {describe, stageState, menuPrepared, menuReady, poolNotice} = require('./session-view.js');
const live = {running:true,processAlive:true,stale:false};

test('a site pause shows the reason and the resume time in both cities', () => {
  const now = Date.UTC(2026,11,16,12,0);
  const data = {...live, sitePauseUntil:now+300000, proxies:[],
    events:[{kind:'error',title:'Site rate limit (429)'}]};
  assert.match(poolNotice(data,now), /ICP rate limit.*17:50:00 Nepal time.*13:05:00 Spain time/);
  assert.doesNotMatch(poolNotice(data,now+300000), /ICP rate limit/);
});

test('pool notice distinguishes disabled sessions, quarantine and recent errors', () => {
  const now = Date.UTC(2026,11,16,12,0);
  const row = {id:'a', label:'Test', disabled:true, quarantineUntil:now+60000};
  const data = {...live, proxies:[row,{id:'b',disabled:true}], events:[
    {kind:'error',proxy:'b',title:'Hidden',time:new Date(now).toISOString()},
    {kind:'error',proxy:'a',title:'Local check setup failed',detail:'No result.',time:new Date(now-5000).toISOString()}
  ]};
  assert.match(poolNotice(data,now), /All proxies are disabled/);
  row.disabled=false;
  assert.match(poolNotice(data,now), /Test is quarantined.*17:46:00 Nepal time/);
  row.quarantineUntil=0;
  assert.match(poolNotice(data,now), /Local check setup failed/);
  assert.equal(poolNotice({...data,possibleSlot:true},now),'');
  assert.equal(poolNotice({...data,stale:true},now),'');
  row.lastCheck=now;
  assert.equal(poolNotice(data,now),'');
});

test('confirmed page and expected next page remain distinct', () => {
  const view = describe({mode:'checking',confirmedPhase:'procedure',phase:'information'},live);
  assert.equal(view.title,'Opening instructions');
  assert.equal(view.detail,'Last confirmed: procedure selection');
  assert.equal(view.confirmed,1);
  assert.equal(view.expected,2);
});
test('a missing page report never marks progress as confirmed', () => {
  const view = describe({mode:'checking',phase:'province'},live);
  assert.equal(view.confirmed,-1);
  assert.equal(view.detail,'Waiting for the first official page');
});
test('stale and disconnected reports cannot appear to be live checks', () => {
  for(const context of [{...live,stale:true},{...live,disconnected:true}]) {
    const view=describe({mode:'checking',confirmedPhase:'identity',phase:'menu'},context);
    assert.equal(view.state,'unavailable');
    assert.equal(view.expected,-1);
    assert.equal(view.confirmed,-1);
  }
});
test('an expired quarantine is not displayed as an active ban', () => {
  assert.equal(describe({mode:'waiting',quarantineUntil:2000},live,1000).state,'quarantine');
  assert.equal(describe({mode:'waiting',quarantineUntil:2000},live,3000).state,'waiting');
});
test('stopped sessions and saved slot reports do not imply a live checking browser', () => {
  assert.equal(describe({mode:'stopped'},live).state,'stopped');
  const result=describe({mode:'possible_slots',browserAlive:false},{...live,stale:true});
  assert.equal(result.title,'Possible appointment recorded');
  assert.match(result.detail,/status is unavailable/);
});

test('preparation shows form progress while the final slot check waits', () => {
  const view=describe({mode:'checking',preparingAt:1000,confirmedPhase:'identity',phase:'menu'},live,2000);
  assert.equal(view.title,'Preparing appointment request');
  assert.match(view.detail,/Slot check waits for its scheduled turn/);
  assert.equal(view.confirmed,3);
});
test('direct API progress distinguishes the fast request from browser preparation', () => {
  const view=describe({mode:'checking',availabilityTransport:'direct_api',confirmedPhase:'menu',phase:'result'},live);
  assert.equal(view.title,'Checking with direct API');
  assert.match(view.detail,/No duplicate native submission/);
  assert.equal(view.confirmed,4);
  assert.equal(view.expected,5);
  assert.equal(stageState(view,0),'skipped');
  assert.equal(stageState(view,1),'confirmed');
});
test('direct preparation starts at Procedure while native preparation can visit Province', () => {
  const row={mode:'checking',preparingAt:1000,phase:'province'};
  const direct=describe({...row,availabilityTransport:'direct_api'},live);
  assert.equal(stageState(direct,0),'skipped');
  assert.equal(stageState(direct,1),'expected');
  assert.equal(stageState(describe(row,live),0),'expected');
});
test('an unanswered request becomes visibly slow at thirty seconds while remaining tracked', () => {
  const row={mode:'checking',availabilityTransport:'direct_api',confirmedPhase:'menu',phase:'result',pendingAt:1000};
  assert.equal(describe(row,live,30999).title,'Checking with direct API');
  const view=describe(row,live,31000);
  assert.equal(view.title,'Slow availability response');
  assert.match(view.detail,/Waiting 30s\. Other eligible proxies can check/);
  assert.equal(view.confirmed,4);
  assert.equal(view.expected,5);
  assert.equal(describe(row,{...live,stale:true},31000).state,'unavailable');
});
test('a fresh prepared menu waits one click before slots without claiming navigation', () => {
  const view=describe({mode:'waiting',browserAlive:true,phase:'menu',warmUntil:3000,availabilityTransport:'direct_api'},live,2000);
  assert.equal(view.state,'ready');
  assert.equal(view.title,'Eligible to check now');
  assert.equal(view.confirmed,4);
  assert.equal(view.expected,-1);
  assert.match(view.detail,/One click remains/);
  assert.equal(stageState(view,0),'skipped');
  assert.equal(stageState(view,4),'confirmed');
  assert.equal(stageState(view,5),'upcoming');
});
test('expired or offline prepared menus never appear ready for a slot check', () => {
  for(const row of [
    {mode:'waiting',browserAlive:true,phase:'menu',warmUntil:1000},
    {mode:'waiting',browserAlive:false,phase:'menu',warmUntil:3000},
  ]) assert.notEqual(describe(row,live,2000).title,'Eligible to check now');
  assert.equal(describe({mode:'waiting',browserAlive:true,phase:'menu',warmUntil:3000},{...live,stale:true},2000).state,'unavailable');
});
test('step five is prepared but not eligible while the per-proxy interval remains', () => {
  const row={mode:'waiting',browserAlive:true,phase:'menu',warmUntil:900000,checkEligibleAt:205000};
  assert.equal(menuPrepared(row,1000),true);
  assert.equal(menuReady(row,1000),false);
  const view=describe(row,live,1000);
  assert.equal(view.state,'prepared');
  assert.match(view.detail,/3m 24s/);
  assert.equal(stageState(view,4),'confirmed');
  assert.equal(menuReady(row,205000),true);
  assert.equal(describe(row,live,205000).state,'ready');
});
test('an eligible proxy still shows the shared scheduling wait', () => {
  const row={mode:'waiting',browserAlive:true,phase:'menu',warmUntil:900000,checkEligibleAt:1000};
  assert.equal(menuReady(row,2000,32000),false);
  const view=describe(row,{...live,nextPoolTurnAt:32000},2000);
  assert.equal(view.state,'prepared');
  assert.match(view.detail,/next pool turn is in 30s/);
  assert.equal(menuReady(row,32000,32000),true);
});
test('an inflight request cannot be counted as an eligible parked menu', () => {
  const row={mode:'waiting',browserAlive:true,phase:'menu',warmUntil:900000,checkEligibleAt:1000,pendingAt:1000};
  assert.equal(menuReady(row,32000),false);
});
