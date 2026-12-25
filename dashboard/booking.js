'use strict';
const byId = id => document.getElementById(id);
const form = byId('booking-form');
let monitor = null, online = false, opening = false, loaded = false, saving = false;
let savedPreferences = '';
const currentPreferences = () => JSON.stringify(Object.fromEntries(new FormData(form)));
function feedback(id, message) {byId(id).textContent=message;byId(id).hidden=!message;}
function renderSession() {
  const winner=monitor?.proxies.find(row=>row.mode==='possible_slots');
  const fresh=online&&monitor&&!monitor.stale;
  const available=fresh&&monitor.possibleSlot&&monitor.processAlive&&winner?.browserAlive;
  byId('open-session').disabled=!available||opening;
  byId('session-status').textContent=!online?'Connection unavailable':monitor.possibleSlot?'Possible appointment detected':
    !monitor.processAlive||monitor.pausedByUser?'Monitor stopped':!fresh?'Waiting for a fresh report':'Monitor running';
  if (monitor) byId('storage-info').textContent=monitor.preferencesShared?'Shared across your connected computers.':'Saved on this computer.';
  byId('open-session').hidden=!monitor?.possibleSlot;
  document.querySelector('.session-details').hidden=!monitor?.possibleSlot;
  byId('session-status').classList.toggle('ready',!!available);
  byId('session-description').textContent=!online?'The dashboard is offline.':monitor.possibleSlot?
    (available?'Review the available times in the preserved browser.':'Check the preserved Chrome window for the saved result.'):
    !monitor.processAlive||monitor.pausedByUser?'Start the monitor to check availability, or book directly on ICP.':
    !fresh?'Waiting for the next monitor report.':'No appointment has been found yet.';
  const evidence=online&&monitor?.possibleSlot?monitor.bookingEvidence:null;
  if(evidence) {
    const details=[evidence.summary];
    if(evidence.dates.length)details.push(`Offered dates: ${evidence.dates.join(', ')}.`);
    if(evidence.times.length)details.push(`Offered times in Spain: ${evidence.times.join(', ')}.`);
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
  updateForm();
  setTimeout(poll,3000);
}
async function loadPreferences() {
  try {
    const response=await fetch('/api/booking',{cache:'no-store',signal:AbortSignal.timeout(5000)});
    if(!response.ok)throw Error();
    const {preferences}=await response.json();
    for(const [name,value] of Object.entries(preferences))if(form.elements.namedItem(name))form.elements.namedItem(name).value=value;
    for (const field of form.querySelectorAll('fieldset, textarea')) field.disabled = false;
    loaded=true;
    savedPreferences=currentPreferences();
    byId('save-state').textContent='Preferences loaded';
    updateForm();
  } catch {byId('save-state').textContent='Could not load preferences. Reload to try again.';}
}
function updateForm(){
  byId('office-count').textContent=byId('offices').value.length+' / 240';
  byId('save-preferences').disabled=!loaded||saving||!online||currentPreferences()===savedPreferences;
}
form.addEventListener('input',()=>{
  const changed=currentPreferences()!==savedPreferences;
  byId('save-state').textContent=changed?'Unsaved changes':'Preferences unchanged';
  feedback('form-feedback','');
  for(const field of form.querySelectorAll('[aria-invalid]'))field.removeAttribute('aria-invalid');
  updateForm();
});
form.addEventListener('submit',async event=>{
  event.preventDefault();if(!loaded||!online||saving)return;
  const preferences=Object.fromEntries(new FormData(form));
  for(const [start,end,label] of [['dateFrom','dateTo','date'],['timeFrom','timeTo','time']]){
    if(preferences[start]&&preferences[end]&&preferences[start]>preferences[end]){
      byId(end).setAttribute('aria-invalid','true');
      feedback('form-feedback','Choose an end '+label+' on or after the start '+label+'.');
      byId(end).focus();
      return;
    }
  }
  saving=true;byId('save-preferences').disabled=true;
  try {
    const response=await fetch('/api/booking',{method:'POST',headers:{'Content-Type':'application/json','X-Dashboard-Token':monitor.controlToken},body:JSON.stringify(preferences),signal:AbortSignal.timeout(5000)});
    const result=await response.json();
    if(response.ok){
      savedPreferences=JSON.stringify(preferences);
      feedback('form-feedback','');
      byId('save-state').textContent=currentPreferences()!==savedPreferences?'Unsaved changes':monitor.preferencesShared?'Saved to Supabase':'Saved on this computer';
    }else{
      feedback('form-feedback',result.message);
      byId('save-state').textContent='Not saved';
    }
  } catch {feedback('form-feedback','Could not confirm the save. Reload to check saved preferences before retrying.');byId('save-state').textContent='Save not confirmed';}
  finally {saving=false;updateForm();}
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
