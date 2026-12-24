'use strict';
const $=id=>document.getElementById(id);
const node=(tag,text,className)=>{const item=document.createElement(tag);if(text!==undefined)item.textContent=text;if(className)item.className=className;return item;};
let data=null,offline=false,busy=false,selected=new Set(),focused=null,page=0,history=[],historyPort=null,historyFailed=false,historySequence=0,lastInventoryState='',sortDirection='asc';
const labels={checking:'Checking',cooldown:'Cooling down',waiting:'Waiting',waiting_for_browser:'Waiting for browser',starting:'Starting browser',stopped:'Stopped',disabled:'Disabled',possible_slots:'Possible slot',not_loaded:'Restart to load'};
let categories={decodo:'Decodo ISP',dataimpulse:'DataImpulse',oxylabs:'Oxylabs ISP',oxylabs_mobile:'Oxylabs Mobile',oxylabs_residential:'Oxylabs Residential',floppydata:'FloppyData Residential',soax:'SOAX Residential / Mobile',residential:'Webshare Residential',webshare:'Webshare Proxy Server',other:'Other'};
const provider=row=>row.category|| (row.id.startsWith('DI-')?'dataimpulse':row.id.startsWith('OX-')?'oxylabs':row.id.startsWith('FD-')?'floppydata':row.id.startsWith('SX-')?'soax':row.residential?'residential':row.id.startsWith('WS-')?'webshare':'decodo');
const providerName=row=>categories[provider(row)]||categories.other;
function selectedCategory(){return $('new-category').value==='__new__'?$('new-category-custom').value.trim():$('new-category').value;}
function updateCustomCategory(){const custom=$('new-category').value==='__new__';$('custom-category-field').hidden=!custom;$('new-category-custom').required=custom;}
function renderCategoryOptions(){
 if(data?.categories)categories=data.categories;
 const signature=JSON.stringify(categories);
 if($('provider').dataset.catalog===signature)return;
 $('provider').dataset.catalog=signature;
 for(const id of ['provider','bulk-category','new-category','manage-category']){
  const select=$(id),current=select.value;select.replaceChildren();
  if(id==='provider'){const all=node('option','All categories');all.value='all';select.append(all);}
  if(id==='manage-category')select.add(new Option('Create new category…',''));
  for(const [value,label] of Object.entries(categories)){
   if(id==='manage-category'&&value==='other')continue;
   const option=node('option',label);option.value=value;select.append(option);}
  if(id==='new-category'){const custom=node('option','Create new category…');custom.value='__new__';select.append(custom);}
  if(current&&[...select.options].some(option=>option.value===current))select.value=current;
 }
 updateCustomCategory();
}
const date=value=>value?new Date(value).toLocaleString([],{month:'short',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false,timeZone:'Europe/Madrid',timeZoneName:'short'}):'Not yet';
const nepalDate=value=>value?new Date(value).toLocaleString([],{month:'short',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false,timeZone:'Asia/Kathmandu'}):'Not yet';
function mode(row){if(row.disabled&&!(row.mode==='checking'&&data?.running&&data?.processAlive&&!data?.stale))return 'disabled';if(!row.loaded)return 'not_loaded';if(data?.pausedByUser||!data?.processAlive)return 'stopped';if(data?.stale)return 'stale';if(!data?.running)return 'stopped';return row.mode;}
function matches(){if(!data)return [];const query=$('search').value.trim().toLowerCase(),type=$('provider').value,status=$('status').value;
 const list=data.proxies.filter(row=>(type==='all'||provider(row)===type)&&(!query||(row.label+' '+row.province+' '+providerName(row)).toLowerCase().includes(query))&&
 (status==='all'||status==='enabled'&&!row.disabled||status==='disabled'&&row.disabled||status==='has_results'&&row.checks>0||status==='no_results'&&row.checks===0||mode(row)===status));
 const sort=$('sort').value,direction=sortDirection==='asc'?1:-1;
 return list.sort((a,b)=>{
  const primary=sort==='checks'?a.checks-b.checks:sort==='last'?(a.lastCheck||0)-(b.lastCheck||0):sort==='category'?providerName(a).localeCompare(providerName(b)):a.label.localeCompare(b.label,undefined,{numeric:true});
  return primary*direction||a.label.localeCompare(b.label,undefined,{numeric:true});
 });}
function visibleRows(){const list=matches(),size=Number($('page-size').value);page=Math.max(0,Math.min(page,Math.ceil(list.length/size)-1));return list.slice(page*size,(page+1)*size);}
function defaultDirection(sort){return ['checks','last'].includes(sort)?'desc':'asc';}
function renderSortControls(){for(const th of document.querySelectorAll('[data-column]')){
 const active=th.dataset.column===$('sort').value,button=th.querySelector('.sort-button'),icon=button.querySelector('.sort-icon');
 th.setAttribute('aria-sort',active?(sortDirection==='asc'?'ascending':'descending'):'none');
 icon.textContent=active?(sortDirection==='asc'?'↑':'↓'):'↕';
 const names={name:'proxy',category:'category',checks:'completed checks',last:'last final result'};
 button.setAttribute('aria-label',(active?'Sorted by ':'Sort by ')+names[th.dataset.column]+(active?`; ${sortDirection==='asc'?'ascending':'descending'}. Activate to reverse`:''));
}}
function selectionControls(){const list=matches(),shown=visibleRows(),allShown=shown.length>0&&shown.every(row=>selected.has(row.id));
 $('select-page').checked=allShown;$('select-page').indeterminate=!allShown&&shown.some(row=>selected.has(row.id));$('select-page').disabled=!shown.length||busy;
 $('selection-count').textContent=selected.size?selected.size+' proxies selected':'No proxies selected';
 const matchingIds=new Set(list.map(row=>row.id)),hidden=[...selected].filter(id=>!matchingIds.has(id)).length;
 $('selection-help').textContent=hidden?hidden+' selected proxies are outside the current filters. Bulk actions include every selected proxy.':'Select rows to enable, disable, or categorize several proxies together.';
 $('select-matches').textContent='Select all '+list.length+' matches';$('select-matches').disabled=!list.length||busy;
 $('clear-selection').disabled=!selected.size||busy;
 for(const id of ['bulk-enable','bulk-disable','bulk-category','bulk-categorize','bulk-delete'])$(id).disabled=!selected.size||busy||offline||data?.possibleSlot;
 $('manage-categories').disabled=$('add-proxy').disabled=busy||offline||!data||data?.possibleSlot;
}
function renderSummary(){if(!data)return;const live=data.running&&data.processAlive&&!offline;
 $('connection').textContent=offline?'Dashboard offline':data.pausedByUser||!data.processAlive?'Monitor stopped':data.stale?'Report is stale':live?'Monitor running':'Monitor stopped';$('connection').classList.toggle('live',live);
 $('total').textContent=data.proxies.filter(row=>row.configured).length;$('enabled').textContent=data.proxies.filter(row=>!row.disabled).length;$('disabled').textContent=data.proxies.filter(row=>row.disabled).length;$('residential').textContent=data.proxies.filter(row=>row.residential).length;
 $('updated').textContent='Last report: '+date(data.generatedAt*1000);
 const notice=data.possibleSlot?'A possible slot needs review. Proxy changes are locked to preserve its browser.':
  offline?'Cannot reach the dashboard. Changes are unavailable until it reconnects.':
  data.pausedByUser?'The monitor is stopped. You can manage the pool here without starting checks.':
  live&&data.sitePauseUntil>Date.now()?`ICP rejected access. All new checks are paused until ${date(data.sitePauseUntil)} (${nepalDate(data.sitePauseUntil)} Kathmandu).`:
  data.notLoadedCount?data.notLoadedCount+' configured proxies need a monitor restart before they can join checks.':
  data.stale?'These are saved results. The monitor has not reported recently.':'';
 $('notice').textContent=notice;$('notice').hidden=!notice;
}
function renderRows(){if(!data)return;const rows=$('rows');rows.replaceChildren();const shown=visibleRows(),list=matches();
 for(const row of shown){const tr=node('tr');tr.classList.toggle('active-row',focused===row.id);tr.classList.toggle('selected-row',selected.has(row.id));
  const cell=node('td',undefined,'select-cell'),checkbox=node('input');checkbox.type='checkbox';checkbox.checked=selected.has(row.id);checkbox.disabled=busy;checkbox.setAttribute('aria-label','Select '+row.label);checkbox.addEventListener('change',()=>{checkbox.checked?selected.add(row.id):selected.delete(row.id);tr.classList.toggle('selected-row',checkbox.checked);selectionControls();});cell.append(checkbox);tr.append(cell);
  const identity=node('td'),name=node('button',row.label,'proxy-name');name.addEventListener('click',()=>inspect(row.id));identity.append(name,node('small',row.id,'proxy-type'));tr.append(identity);
  const categoryCell=node('td'),category=node('select',undefined,'row-category');category.setAttribute('aria-label','Category for '+row.label);for(const [value,label] of Object.entries(categories)){const option=node('option',label);option.value=value;category.append(option);}category.value=provider(row);category.disabled=busy||offline||data.possibleSlot;category.addEventListener('change',()=>action('/api/proxies/bulk',{action:'categorize',ports:[row.id],category:category.value}));categoryCell.append(category);tr.append(categoryCell);
  const enabledCell=node('td',undefined,'enabled-cell'),toggle=node('input',undefined,'proxy-toggle');toggle.type='checkbox';toggle.setAttribute('role','switch');toggle.checked=!row.disabled;toggle.disabled=busy||offline||data.possibleSlot;toggle.setAttribute('aria-label',(row.disabled?'Enable ':'Disable ')+row.label);toggle.addEventListener('change',()=>action('/api/control',{action:row.disabled?'enable-proxy':'disable-proxy',port:row.id}));enabledCell.append(toggle);tr.append(enabledCell);
  const current=mode(row),state=node('td');
  state.append(node('span',current==='stale'?'Last report is stale':labels[current]||current,'state '+current));
  if(row.queued)state.append(node('small','Check queued','proxy-type'));
  const failures=row.consecutiveCheckFailures||0;
  if(failures){
    state.append(node('small',`${failures} failed ${failures===1?'attempt':'attempts'} in a row`,'proxy-type'));
    if(row.quarantineUntil>Date.now())state.append(node('small','Quarantined until '+date(row.quarantineUntil),'proxy-type'));
  }
  tr.append(state,node('td',String(row.checks),'numeric'));
  const last=node('td',date(row.lastCheck),'last-result');if(row.lastCheck)last.append(node('small',`${nepalDate(row.lastCheck)} NP`,'nepal-time'));last.append(node('small',row.lastCheck?row.province:'No final result'));tr.append(last);rows.append(tr);
 }
 $('empty').hidden=shown.length>0;$('page-info').textContent=list.length?(page*Number($('page-size').value)+1)+'–'+(page*Number($('page-size').value)+shown.length)+' of '+list.length+' proxies':'0 proxies';
 $('previous').disabled=page===0;$('next').disabled=(page+1)*Number($('page-size').value)>=list.length;renderSortControls();selectionControls();}
function renderDetail(){const row=data?.proxies.find(row=>row.id===focused);$('detail').hidden=!row;$('detail-empty').hidden=!!row;if(!row)return;
 $('detail-provider').textContent=providerName(row);$('detail-name').textContent=row.label;$('detail-state').textContent=(labels[mode(row)]||'Last report is stale')+(row.disabled&&mode(row)==='checking'?' · disabled after current check':'');
 $('detail-checks').textContent=row.checks;$('detail-city').textContent=row.province;$('detail-last').textContent=row.lastCheck?`${date(row.lastCheck)} Madrid · ${nepalDate(row.lastCheck)} Kathmandu`:date(row.lastCheck);$('detail-cooldown').textContent=row.retryAt>Date.now()?date(row.retryAt):'No active cooldown';$('detail-message').textContent=row.message;
 $('toggle').textContent=row.disabled?'Enable proxy':'Disable proxy';$('toggle').disabled=busy||offline||data.possibleSlot;
 $('delete-proxy').disabled=$('edit-credentials').disabled=busy||offline||data.possibleSlot||!row.configured;
 $('check').textContent=row.queued?'Check queued':row.mode==='checking'?'Check in progress':'Queue check';$('check').disabled=busy||offline||data.possibleSlot||(!row.loaded&&!row.configured);
 $('open').disabled=busy||offline||data.possibleSlot||!row.configured;
 const quarantined=row.quarantineUntil>Date.now();$('reset-quarantine').hidden=!quarantined;$('reset-quarantine').disabled=busy||offline||data.possibleSlot||row.mode==='checking';
 $('action-help').textContent=quarantined?'Reset quarantine clears this port’s quarantine and failure streak. The normal shared schedule still applies.':'Open browser shows the window. Check queues availability for the next eligible turn.';
 renderHistory();}
function renderHistory(){const output=$('history');output.replaceChildren();if(!focused)return;
 if(historyPort!==focused){output.append(node('li','Loading recent history…'));return;}
 if(historyFailed){output.append(node('li','History could not be loaded. It will retry on the next refresh.'));return;}
 const kind=$('history-filter').value,events=history.filter(event=>kind==='all'||kind==='result'&&event.completedCheck||event.kind===kind&&kind!=='result');
 if(!events.length){output.append(node('li','No matching events in the retained history.'));return;}
 for(const event of events){const entry=node('li',undefined,event.kind);entry.append(node('strong',event.title));const stamp=node('time',date(event.time));stamp.dateTime=event.time;entry.append(stamp,node('p',(event.province?event.province+' · ':'')+event.detail));output.append(entry);}}
async function loadHistory(){if(!focused)return;const id=focused,sequence=++historySequence;try{const response=await fetch('/api/proxy-history?port='+encodeURIComponent(id),{cache:'no-store',signal:AbortSignal.timeout(5000)});if(!response.ok)throw Error('History unavailable');const payload=await response.json();if(focused!==id||sequence!==historySequence)return;history=payload.events;historyPort=id;historyFailed=false;}catch{if(focused!==id||sequence!==historySequence)return;historyPort=id;historyFailed=true;}renderHistory();}
function inspect(id){focused=id;historyPort=null;renderRows();renderDetail();loadHistory();}
async function load(){try{const response=await fetch('/api/status',{cache:'no-store',signal:AbortSignal.timeout(5000)});if(!response.ok)throw Error('Status unavailable');data=await response.json();data.proxies=data.proxies.filter(row=>row.configured);offline=false;const ids=new Set(data.proxies.map(row=>row.id));selected=new Set([...selected].filter(id=>ids.has(id)));if(focused&&!ids.has(focused))focused=null;}catch{offline=true;}renderCategoryOptions();renderSummary();const inventoryState=JSON.stringify([data?.categories,data?.proxies,data?.running,data?.processAlive,data?.pausedByUser,data?.stale,data?.possibleSlot,offline]);if(inventoryState!==lastInventoryState){lastInventoryState=inventoryState;renderRows();}else selectionControls();renderDetail();}
async function refresh(){if(!busy){await load();await loadHistory();}setTimeout(refresh,5000);}
function updateImportSelection(){
 const file=$('new-proxy-file').files[0],pasted=$('new-proxy-list').value.trim();
 $('manual-proxy-fields').hidden=!!file||!!pasted;$('paste-proxy-fields').hidden=!!file;$('import-selection').hidden=!file;$('import-note').hidden=!file;
 $('import-file-name').textContent=file?file.name:'';$('new-proxy').required=!file&&!pasted;$('save-proxy').textContent=file?'Import proxies':pasted?'Import pasted proxies':'Add proxy';
}
function resetAddForm(){$('add-form').reset();updateImportSelection();updateCustomCategory();}
async function action(endpoint,payload){
 if(busy||offline||!data)return;busy=true;
 const adding=['/api/proxies/add','/api/proxies/import'].includes(endpoint),editing=endpoint==='/api/proxies/credentials',deleting=payload.action==='delete',managing=endpoint==='/api/proxies/categories',dialogError=deleting?'delete-error':managing?'category-error':adding?'add-error':editing?'credential-error':null;
 if(dialogError)$(dialogError).hidden=true;
 $('confirm-delete').disabled=$('save-category').disabled=busy;
 $('add-error').hidden=true;$('credential-error').hidden=true;$('save-proxy').disabled=true;$('save-credentials').disabled=true;renderRows();renderDetail();
 try{
  const response=await fetch(endpoint,{method:'POST',headers:{'Content-Type':'application/json','X-Dashboard-Token':data.controlToken},body:JSON.stringify(payload),signal:AbortSignal.timeout(10000)}),result=await response.json();
  if(dialogError&&!response.ok){$(dialogError).textContent=result.message;$(dialogError).hidden=false;$(dialogError).scrollIntoView({block:'nearest'});}
  else{$('feedback').textContent=result.message;$('feedback').hidden=false;$('feedback').classList.toggle('feedback-error',!response.ok);}
  if(response.ok&&deleting)$('delete-dialog').close();
  if(response.ok&&managing){
   if($('provider').value===payload.current)$('provider').value='all';
   $('categories-dialog').close();
  }
  if(response.ok&&endpoint.endsWith('/bulk'))selected.clear();
  if(response.ok&&adding){$('add-dialog').close();resetAddForm();}
  if(response.ok&&editing){$('credential-dialog').close();$('credential-form').reset();}
 }catch{
  const message='Could not confirm the change. Refresh the list before retrying.',target=dialogError||'feedback';
  $(target).textContent=message;$(target).hidden=false;if(!dialogError)$('feedback').classList.add('feedback-error');
 }finally{
  await load();await loadHistory();busy=false;$('confirm-delete').disabled=$('save-category').disabled=false;$('save-proxy').disabled=false;$('save-credentials').disabled=false;renderRows();renderDetail();
 }
}
for(const id of ['search','provider','status','sort','page-size'])$(id).addEventListener(id==='search'?'input':'change',()=>{page=0;if(id==='sort')sortDirection=defaultDirection($('sort').value);renderRows();});
for(const button of document.querySelectorAll('.sort-button'))button.addEventListener('click',()=>{const sort=button.dataset.sort;sortDirection=sort===$('sort').value?(sortDirection==='asc'?'desc':'asc'):defaultDirection(sort);$('sort').value=sort;page=0;renderRows();});
$('select-page').addEventListener('change',event=>{for(const row of visibleRows())event.target.checked?selected.add(row.id):selected.delete(row.id);renderRows();});
$('select-matches').addEventListener('click',()=>{for(const row of matches())selected.add(row.id);renderRows();});$('clear-selection').addEventListener('click',()=>{selected.clear();renderRows();});
$('previous').addEventListener('click',()=>{page--;renderRows();});$('next').addEventListener('click',()=>{page++;renderRows();});
for(const verb of ['enable','disable'])$('bulk-'+verb).addEventListener('click',()=>action('/api/proxies/bulk',{action:verb,ports:[...selected]}));
$('bulk-categorize').addEventListener('click',()=>action('/api/proxies/bulk',{action:'categorize',ports:[...selected],category:$('bulk-category').value}));
$('add-proxy').addEventListener('click',()=>{$('add-error').hidden=true;$('add-dialog').showModal();$('new-category').focus();});
for(const id of ['close-add','cancel-add'])$(id).addEventListener('click',()=>$('add-dialog').close());
$('add-dialog').addEventListener('click',event=>{if(event.target===$('add-dialog'))$('add-dialog').close();});
$('new-proxy-file').addEventListener('change',()=>{const file=$('new-proxy-file').files[0];$('add-error').hidden=true;if(file&&file.size>1000000){$('new-proxy-file').value='';updateImportSelection();$('add-error').textContent='Choose a proxy list smaller than 1 MB.';$('add-error').hidden=false;return;}updateImportSelection();});
$('new-proxy-list').addEventListener('input',updateImportSelection);
$('create-inline').onclick=()=>{
 $('new-category').value='__new__';
 updateCustomCategory();
 $('new-category-custom').focus();
};
$('new-category').addEventListener('change',()=>{updateCustomCategory();if($('new-category').value==='__new__')$('new-category-custom').focus();});
$('clear-import').addEventListener('click',()=>{$('new-proxy-file').value='';updateImportSelection();$('new-proxy-list').focus();});
$('add-form').addEventListener('submit',async event=>{event.preventDefault();if(busy||offline||!data)return;
 if($('new-category').value==='__new__'&&Object.entries(categories).flat().some(name=>name.toLowerCase()===selectedCategory().toLowerCase())){
  $('add-error').textContent='That category already exists. Select it from the category list.';
  $('add-error').hidden=false;$('add-error').scrollIntoView({block:'nearest'});return;
 }
 const file=$('new-proxy-file').files[0],pasted=$('new-proxy-list').value.trim();if(file){try{const content=await file.text();await action('/api/proxies/import',{content,category:selectedCategory(),enabled:$('new-enabled').checked});}catch{$('add-error').textContent='The selected file could not be read. Choose it again and retry.';$('add-error').hidden=false;}return;}if(pasted){action('/api/proxies/import',{content:pasted,format:$('new-proxy-format').value,category:selectedCategory(),enabled:$('new-enabled').checked});return;}action('/api/proxies/add',{proxy:$('new-proxy').value,category:selectedCategory(),enabled:$('new-enabled').checked,username:$('new-username').value,password:$('new-password').value});});
$('edit-credentials').addEventListener('click',()=>{const row=data?.proxies.find(row=>row.id===focused);if(!row)return;$('credential-name').textContent=row.label;$('credential-error').hidden=true;$('credential-dialog').showModal();$('credential-username').focus();});
for(const id of ['close-credentials','cancel-credentials'])$(id).addEventListener('click',()=>$('credential-dialog').close());
$('credential-dialog').addEventListener('click',event=>{if(event.target===$('credential-dialog'))$('credential-dialog').close();});
$('credential-form').addEventListener('submit',event=>{event.preventDefault();action('/api/proxies/credentials',{port:focused,username:$('credential-username').value,password:$('credential-password').value});});
$('toggle').addEventListener('click',()=>{const row=data?.proxies.find(row=>row.id===focused);if(row)action('/api/control',{action:row.disabled?'enable-proxy':'disable-proxy',port:row.id});});
$('check').addEventListener('click',()=>action('/api/control',{action:'check',port:focused}));$('open').addEventListener('click',()=>action('/api/control',{action:'open-proxy',port:focused}));$('reset-quarantine').addEventListener('click',()=>action('/api/control',{action:'reset-quarantine',port:focused}));$('history-filter').addEventListener('change',renderHistory);
$('export').addEventListener('click',()=>{const records=[['Proxy','Category','Enabled','State','Completed checks','Last final result','City'],...matches().map(row=>[row.label,providerName(row),row.disabled?'No':'Yes',labels[mode(row)]||'Stale',row.checks,row.lastCheck?new Date(row.lastCheck).toISOString():'',row.province])];const csv=records.map(row=>row.map(value=>'"'+String(value).replaceAll('"','""')+'"').join(',')).join('\r\n');const url=URL.createObjectURL(new Blob([csv],{type:'text/csv;charset=utf-8'})),link=node('a');link.href=url;link.download='proxy-inventory.csv';link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);});
function categoryEditor(){
 const current=$('manage-category').value;
 $('category-error').hidden=true;
 $('category-name').value=current?categories[current]:'';
 $('delete-category').hidden=!current;
 $('save-category').textContent=current?'Rename category':'Create category';
}
$('manage-categories').onclick=()=>{
 const current=$('provider').value;
 $('manage-category').value=current==='all'||current==='other'?'':current;
 categoryEditor();
 $('categories-dialog').showModal();
};
$('manage-category').onchange=categoryEditor;
for(const id of ['close-categories','cancel-category'])$(id).onclick=()=>$('categories-dialog').close();
$('categories-form').onsubmit=event=>{
 event.preventDefault();
 const current=$('manage-category').value||null;
 action('/api/proxies/categories',{action:current?'rename':'create',current,name:$('category-name').value.trim()});
};
function confirmDeletion(ports,current=null){
 const ids=new Set(ports);
 const rows=data.proxies.filter(row=>current?provider(row)===current:ids.has(row.id));
 if(!current&&!rows.length)return;
 const count=rows.length===1?'1 proxy':rows.length+' proxies';
 $('delete-title').textContent=current?'Delete “'+categories[current]+'”?':'Delete '+count+'?';
 $('delete-description').textContent=current?count+' will move to Other. No connections or credentials will be removed.':
  'This permanently removes the listed connections and credentials from the configured pool, including selections outside the current filters. History is retained.';
 $('delete-list').replaceChildren(...rows.map(row=>node('li',row.label+' · '+row.id)));
 $('delete-error').hidden=true;
 $('confirm-delete').textContent=current?'Delete category':'Delete '+count;
 $('delete-form').onsubmit=event=>{
  event.preventDefault();
  if(current)action('/api/proxies/categories',{action:'delete',current,name:null});
  else action('/api/proxies/bulk',{action:'delete',ports});
 };
 $('delete-dialog').showModal();
}
$('cancel-delete').onclick=()=>$('delete-dialog').close();
$('delete-category').onclick=()=>confirmDeletion([],$('manage-category').value);
$('delete-proxy').onclick=()=>confirmDeletion([focused]);
$('bulk-delete').onclick=()=>confirmDeletion([...selected]);
refresh();
