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
  offer: 'Choosing the earliest available appointment.',
  selected: 'An appointment time is selected. Type the CAPTCHA in the original ICP tab; the form submits automatically.',
  confirming: 'Confirmation page prepared. Confirming the selected appointment on ICP.',
  sms: 'SMS verification code needed. Enter the code from the SMS here or let your SMS webhook deliver it.',
  receipt: 'Reading the confirmed appointment reference from ICP.',
  booked: 'Appointment confirmed on ICP. Save your justificante number and confirmation.',
  manual: 'Automatic preparation stopped. Check the original ICP tab for a verification code request or a changed form.',
}
const currentPreferences = () => JSON.stringify(Object.fromEntries(new FormData(form)));
function feedback(id, message) {byId(id).textContent=message;byId(id).hidden=!message;}
function renderSession() {
  const winner=monitor?.proxies.find(row=>row.mode==='possible_slots');
  const fresh=online&&monitor&&!monitor.stale;
  const available=fresh&&monitor.possibleSlot&&monitor.processAlive&&monitor.bookingTabOpen;
  const evidence=online&&monitor?.possibleSlot?monitor.bookingEvidence:null;
  const guide = byId('finish-guide')
  if (monitor?.possibleSlot && !guide.dataset.detected) {
    guide.open = true
    guide.dataset.detected = 'true'
  } else if (!monitor?.possibleSlot) {
    delete guide.dataset.detected
  }
  byId('open-session').disabled=!available||opening;
  byId('shared-pause').hidden = !monitor?.sharedPause
  byId('release-pause').disabled = !online || opening || !monitor?.pauseVersion
  const status = !online?'Connection unavailable':monitor.possibleSlot ?
    (monitor.bookingStage === 'booked' ? 'Booked' : monitor.bookingStage === 'sms' ? 'SMS code needed' :
      monitor.bookingStage === 'selected' ? 'Ready for review' : 'Review required') :
    monitor.sharedPause ? 'Shared pause' : !monitor.processAlive||monitor.pausedByUser?'Monitor stopped':!fresh?'Waiting for a fresh report':'Monitor running';
  if (byId('session-status').textContent !== status) byId('session-status').textContent = status
  if (monitor) byId('storage-info').textContent=monitor.preferencesShared?'Shared across your connected computers.':'Saved on this computer.';
  byId('open-session').hidden=!monitor?.possibleSlot;
  document.querySelector('.session-details').hidden=!monitor?.possibleSlot;
  byId('sms-form').hidden = monitor?.bookingStage !== 'sms';
  byId('session-status').classList.toggle('ready',!!available);
  let description = !online ? 'The dashboard is offline.' :
    monitor.sharedPause ? 'Another computer found a possible appointment. Open Booking on that computer to review its ICP tab.' :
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
    if (monitor.bookingStage === 'booked' && monitor.bookingReference) details.push('Justificante: ' + monitor.bookingReference + '.')
    if (!monitor.bookingStage || monitor.bookingStage === 'manual') details.push('Confirm on ICP to finish booking.')
    if (!available) details.push('The original ICP tab could not be verified. Check Chrome on this computer.')
    description = details.join(' ')
  }
  byId('session-description').textContent = description
  byId('session-city').textContent=winner?.province||'—';
  byId('session-port').textContent=winner?.id||'—';
  const detected=evidence?.observedAt?evidence.observedAt*1000:winner?.lastCheck;
  byId('session-time').textContent=detected?new Date(detected).toLocaleString([], {hour12:false,timeZone:'Europe/Madrid',timeZoneName:'short'}):'—';
  document.querySelector('.manual-start').hidden=!!(monitor?.possibleSlot || monitor?.sharedPause);
  byId('check-guide').hidden=!!(monitor?.possibleSlot || monitor?.sharedPause);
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
  byId('preparation').hidden = !monitor?.preferencesShared || !!monitor?.possibleSlot || !!monitor?.sharedPause
  byId('armed').hidden = !armed
  prepareForm.hidden = armed
  byId('arm').disabled = byId('disarm').disabled = !loaded || saving || !online || !!monitor?.possibleSlot
}
form.addEventListener('input',()=>{
  const changed=currentPreferences()!==savedPreferences;
  byId('save-state').textContent=changed?'Unsaved changes':'Preferences unchanged';
  feedback('form-feedback','');
  updateForm();
});
async function savePreferences(action) {
  if (!loaded || !online || saving) return
  const preferences = action === 'disarm' ? JSON.parse(savedPreferences) : Object.fromEntries(new FormData(form))
  const payload = action === 'arm' ? {preferences, contact: Object.fromEntries(new FormData(prepareForm))} : preferences
  const feedbackId = action === 'save' ? 'form-feedback' : 'preparation-feedback'
  feedback(feedbackId, '')
  saving=true;updateForm();
  try {
    const response=await fetch('/api/booking',{method:'POST',headers:{'Content-Type':'application/json','X-Dashboard-Token':monitor.controlToken},body:JSON.stringify(payload),signal:AbortSignal.timeout(10000)});
    const result=await response.json();
    if(response.ok){
      savedPreferences=JSON.stringify(preferences);
      armed = result.armed === true
      prepareForm.reset()
      feedback('preparation-feedback', '')
      feedback('form-feedback','');
      byId('save-state').textContent=currentPreferences()!==savedPreferences?'Unsaved changes':monitor.preferencesShared?'Saved in the local database':'Saved on this computer';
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
async function sessionAction(payload) {
  if(opening||!online)return;
  opening=true;renderSession();
  try {
    const response=await fetch('/api/control',{method:'POST',headers:{'Content-Type':'application/json','X-Dashboard-Token':monitor.controlToken},body:JSON.stringify(payload),signal:AbortSignal.timeout(12000)});
    const result=await response.json();feedback('session-feedback',result.message);
    if (response.ok && payload.action === 'release-slot-pause') monitor.sharedPause = false
    if (!response.ok && payload.action === 'booking-browser') monitor.bookingTabOpen = false
  } catch {feedback('session-feedback','Could not verify the request. Refresh the Booking page to check the current status.');}
  finally {opening=false;renderSession();}
}
byId('sms-form').addEventListener('submit', async event => {
  event.preventDefault();
  const code = byId('sms-code').value.trim();
  feedback('sms-feedback', '');
  if (!/^[A-Za-z0-9]{4,12}$/.test(code)) {
    feedback('sms-feedback', 'Enter the 4–12 character code from the SMS.');
    return;
  }
  try {
    const response = await fetch('/api/sms-code',{method:'POST',headers:{'Content-Type':'application/json','X-Dashboard-Token':monitor.controlToken},body:JSON.stringify({code}),signal:AbortSignal.timeout(10000)});
    const result = await response.json();
    if (response.ok) {
      byId('sms-code').value = '';
      feedback('sms-feedback', result.message || 'SMS code sent to the original ICP tab.');
    } else {
      feedback('sms-feedback', result.message || 'Could not save the SMS code.');
    }
  } catch {feedback('sms-feedback', 'Could not send the SMS code. Try again.');}
})
byId('open-session').addEventListener('click',()=>sessionAction({action:'booking-browser'}))
byId('release-pause').addEventListener('click',()=>{
  if (monitor?.pauseVersion && window.confirm('Resume checks on other running computers? The original booking tab will stay open.')) {
    sessionAction({action:'release-slot-pause',mode:monitor.pauseVersion})
  }
})
poll();loadPreferences();
