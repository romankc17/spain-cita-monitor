'use strict';
const byId = id => document.getElementById(id);
const form = byId('booking-form');
let monitor = null, online = false, opening = false, loaded = false, saving = false;
let savedPreferences = '';
let armed = false
const prepareForm = byId('prepare-form')
const bookingMessages = {
  office: 'Choosing an office in the original ICP tab.',
  contact: 'Preparing the contact form in the original ICP tab.',
  offer: 'Checking the offered times against your preferences.',
  selected: 'A matching time is selected. Review it, complete verification and confirm on ICP.',
  manual: 'Automatic preparation stopped. Check the original ICP tab and continue manually.',
}
const currentPreferences = () => JSON.stringify(Object.fromEntries(new FormData(form)));
function feedback(id, message) {byId(id).textContent=message;byId(id).hidden=!message;}
function renderSession() {
  const winner=monitor?.proxies.find(row=>row.mode==='possible_slots');
  const fresh=online&&monitor&&!monitor.stale;
  const available=fresh&&monitor.possibleSlot&&monitor.processAlive&&winner?.browserAlive;
  const evidence=online&&monitor?.possibleSlot?monitor.bookingEvidence:null;
  const guide = byId('finish-guide')
  if (monitor?.possibleSlot && !guide.dataset.detected) {
    guide.open = true
    guide.dataset.detected = 'true'
  } else if (!monitor?.possibleSlot) {
    delete guide.dataset.detected
  }
  byId('open-session').disabled=!available||opening;
  const status = !online?'Connection unavailable':monitor.possibleSlot ?
    (monitor.bookingStage === 'selected' ? 'Ready for review' : 'Review required') :
    !monitor.processAlive||monitor.pausedByUser?'Monitor stopped':!fresh?'Waiting for a fresh report':'Monitor running';
  if (byId('session-status').textContent !== status) byId('session-status').textContent = status
  if (monitor) byId('storage-info').textContent=monitor.preferencesShared?'Shared across your connected computers.':'Saved on this computer.';
  byId('open-session').hidden=!monitor?.possibleSlot;
  document.querySelector('.session-details').hidden=!monitor?.possibleSlot;
  byId('session-status').classList.toggle('ready',!!available);
  let description = !online ? 'The dashboard is offline.' :
    !monitor.processAlive || monitor.pausedByUser ? 'Start the monitor to check availability, or check directly on ICP.' :
    !fresh ? 'Waiting for the next monitor report.' : 'Watching for appointments without Cl@ve.'
  if (online && monitor.possibleSlot) {
    const details = []
    if (bookingMessages[monitor.bookingStage]) {
      details.push(bookingMessages[monitor.bookingStage])
    } else if (evidence?.stage === 'office_selection_available') {
      details.push('ICP offered an office selection. Choose an office to see whether dates are available.')
    } else {
      details.push(evidence?.summary || 'The monitor found a possible appointment.')
    }
    if (!monitor.bookingStage && evidence?.dates.length) details.push('Dates shown: ' + evidence.dates.join(', ') + '.')
    if (!monitor.bookingStage && evidence?.times.length) details.push('Times shown in Spain: ' + evidence.times.join(', ') + '.')
    details.push('Confirm on ICP to finish booking.')
    if (!available) details.push('Check the original Chrome window on the computer that found the result.')
    description = details.join(' ')
  }
  byId('session-description').textContent = description
  byId('session-city').textContent=winner?.province||'—';
  byId('session-port').textContent=winner?.id||'—';
  const detected=evidence?.observedAt?evidence.observedAt*1000:winner?.lastCheck;
  byId('session-time').textContent=detected?new Date(detected).toLocaleString([], {hour12:false,timeZone:'Europe/Madrid',timeZoneName:'short'}):'—';
  document.querySelector('.manual-start').hidden=!!monitor?.possibleSlot;
  byId('check-guide').hidden=!!monitor?.possibleSlot;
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
    const {preferences, armed: enabled}=await response.json();
    armed = enabled === true
    byId('preparation').open = armed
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
  byId('save-preferences').textContent = armed ? 'Save and turn off preparation' : 'Save preferences'
  byId('preparation').hidden = !monitor?.preferencesShared || !!monitor?.possibleSlot
  byId('armed').hidden = !armed
  prepareForm.hidden = armed
  byId('arm').disabled = byId('disarm').disabled = !loaded || saving || !online || !!monitor?.possibleSlot
}
form.addEventListener('input',()=>{
  const changed=currentPreferences()!==savedPreferences;
  byId('save-state').textContent=changed?'Unsaved changes':'Preferences unchanged';
  feedback('form-feedback','');
  for(const field of form.querySelectorAll('[aria-invalid]'))field.removeAttribute('aria-invalid');
  updateForm();
});
async function savePreferences(action) {
  if (!loaded || !online || saving) return
  const preferences = action === 'disarm' ? JSON.parse(savedPreferences) : Object.fromEntries(new FormData(form))
  const payload = action === 'arm' ? {preferences, contact: Object.fromEntries(new FormData(prepareForm))} : preferences
  const feedbackId = action === 'save' ? 'form-feedback' : 'preparation-feedback'
  feedback(feedbackId, '')
  for(const [start,end,label] of [['dateFrom','dateTo','date'],['timeFrom','timeTo','time']]){
    if(preferences[start]&&preferences[end]&&preferences[start]>preferences[end]){
      byId(end).setAttribute('aria-invalid','true');
      feedback('form-feedback','Choose an end '+label+' on or after the start '+label+'.');
      byId(end).focus();
      return;
    }
  }
  saving=true;updateForm();
  try {
    const response=await fetch('/api/booking',{method:'POST',headers:{'Content-Type':'application/json','X-Dashboard-Token':monitor.controlToken},body:JSON.stringify(payload),signal:AbortSignal.timeout(10000)});
    const result=await response.json();
    if(response.ok){
      savedPreferences=JSON.stringify(result.preferences);
      armed = result.armed === true
      prepareForm.reset()
      feedback('preparation-feedback', '')
      feedback('form-feedback','');
      byId('save-state').textContent=currentPreferences()!==savedPreferences?'Unsaved changes':monitor.preferencesShared?'Saved to Supabase':'Saved on this computer';
    }else{
      feedback(feedbackId,result.message);
      byId('save-state').textContent='Not saved';
    }
  } catch {feedback(feedbackId,'Could not confirm the save. Reload to check saved preferences before retrying.');byId('save-state').textContent='Save not confirmed';}
  finally {saving=false;updateForm();}
}
form.addEventListener('submit', event => {
  event.preventDefault()
  savePreferences('save')
})
prepareForm.addEventListener('submit', event => {
  event.preventDefault()
  savePreferences('arm')
})
byId('disarm').addEventListener('click', () => savePreferences('disarm'))
byId('open-session').addEventListener('click',async()=>{
  if(opening||!online||!monitor?.possibleSlot)return;opening=true;renderSession();
  try {
    const response=await fetch('/api/control',{method:'POST',headers:{'Content-Type':'application/json','X-Dashboard-Token':monitor.controlToken},body:JSON.stringify({action:'booking-browser'}),signal:AbortSignal.timeout(12000)});
    const result=await response.json();feedback('session-feedback',result.message);
  } catch {feedback('session-feedback','Could not open the browser. Check the preserved Chrome for Testing window manually.');}
  finally {opening=false;renderSession();}
});
poll();loadPreferences();
