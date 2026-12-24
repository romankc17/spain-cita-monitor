'use strict';
const byId = id => document.getElementById(id);
const form = byId('booking-form');
let monitor = null, online = false, opening = false, loaded = false, saving = false;
function feedback(id, message) {byId(id).textContent=message;byId(id).hidden=!message;}
function renderSession() {
  const winner=monitor?.proxies.find(row=>row.mode==='possible_slots');
  const fresh=online&&monitor&&!monitor.stale;
  const available=fresh&&monitor.possibleSlot&&monitor.processAlive&&winner?.browserAlive;
  byId('open-session').disabled=!available||opening;
  byId('session-status').textContent=!online?'Connection unavailable':!fresh?'Waiting for a fresh report':monitor.possibleSlot?'Possible appointment detected':monitor.running?'Monitor is checking':'Monitor is stopped';
  byId('session-status').classList.toggle('ready',!!available);
  byId('session-description').textContent=!fresh?'Current availability is unknown. Check the monitor before continuing.':monitor.possibleSlot?(available?'Open the preserved browser to inspect this opportunity. Availability can change before confirmation.':'A saved possible-slot result needs review. Its live browser could not be verified; inspect Chrome for Testing manually.'):'No possible appointment is currently reported. You can save preferences or start a manual booking below.';
  const evidence=online&&monitor?.possibleSlot?monitor.bookingEvidence:null;
  if(evidence) {
    const details=[evidence.summary];
    if(evidence.dates.length)details.push(`Offered dates: ${evidence.dates.join(', ')}.`);
    if(evidence.times.length)details.push(`Offered times in Madrid: ${evidence.times.join(', ')}.`);
    if(!available)details.push('The preserved browser could not be verified.');
    if(monitor.slotAlert?.state==='queued')details.push('Email delivery is queued.');
    if(monitor.slotAlert?.state==='sent')details.push('Email was sent.');
    byId('session-description').textContent=details.join(' ');
  }
  byId('session-city').textContent=winner?.province||'—';
  byId('session-port').textContent=winner?.id||'—';
  const detected=evidence?.observedAt?evidence.observedAt*1000:winner?.lastCheck;
  byId('session-time').textContent=detected?new Date(detected).toLocaleString([], {hour12:false,timeZone:'Europe/Madrid',timeZoneName:'short'}):'—';
  byId('official-link').hidden=!!monitor?.possibleSlot;
  document.querySelector('.manual-start').hidden=!!monitor?.possibleSlot;
}
async function poll() {
  try {const response=await fetch('/api/status',{cache:'no-store',signal:AbortSignal.timeout(5000)});if(!response.ok)throw Error();monitor=await response.json();online=true;}
  catch {online=false;}
  renderSession();
  byId('save-preferences').disabled=!loaded||saving||!online;
  setTimeout(poll,3000);
}
async function loadPreferences() {
  try {
    const response=await fetch('/api/booking',{cache:'no-store',signal:AbortSignal.timeout(5000)});
    if(!response.ok)throw Error();
    const {preferences}=await response.json();
    for(const [name,value] of Object.entries(preferences))if(form.elements.namedItem(name))form.elements.namedItem(name).value=value;
    loaded=true;byId('save-state').textContent='Preferences loaded';
    byId('save-preferences').disabled=!online;
  } catch {byId('save-state').textContent='Could not load preferences. Reload to try again.';}
}
form.addEventListener('input',()=>{byId('save-state').textContent='Unsaved changes';});
form.addEventListener('submit',async event=>{
  event.preventDefault();if(!loaded||!online||saving)return;
  const preferences=Object.fromEntries(new FormData(form));
  if((preferences.dateFrom&&preferences.dateTo&&preferences.dateFrom>preferences.dateTo)||(preferences.timeFrom&&preferences.timeTo&&preferences.timeFrom>preferences.timeTo)) {
    feedback('form-feedback','The end of each range must follow its start.');return;
  }
  saving=true;byId('save-preferences').disabled=true;
  try {
    const response=await fetch('/api/booking',{method:'POST',headers:{'Content-Type':'application/json','X-Dashboard-Token':monitor.controlToken},body:JSON.stringify(preferences),signal:AbortSignal.timeout(5000)});
    const result=await response.json();feedback('form-feedback',result.message);
    byId('save-state').textContent=response.ok?'Saved on this computer':'Not saved';
  } catch {feedback('form-feedback','Could not confirm the save. Reload to check saved preferences before retrying.');byId('save-state').textContent='Save not confirmed';}
  finally {saving=false;byId('save-preferences').disabled=!online;}
});
byId('open-session').addEventListener('click',async()=>{
  if(opening||!online||!monitor?.possibleSlot)return;opening=true;renderSession();
  try {
    const response=await fetch('/api/control',{method:'POST',headers:{'Content-Type':'application/json','X-Dashboard-Token':monitor.controlToken},body:JSON.stringify({action:'booking-browser'}),signal:AbortSignal.timeout(12000)});
    const result=await response.json();feedback('session-feedback',result.message);
  } catch {feedback('session-feedback','Could not open the browser. Check the preserved Chrome for Testing window manually.');}
  finally {opening=false;renderSession();}
});
poll();loadPreferences();
