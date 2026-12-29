'use strict';
// Local scans, planning, review, dedicated-mode execution and the one-click process job (debit notes + mail).
(() => {
  const $ = id => document.getElementById(id);
  const esc = value => String(value ?? '—').replace(/[&<>"']/g, c =>
    ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'})[c]);
  const text = (id, value) => { $(id).textContent = value; };
  const money = value => {
    if (value === null || value === undefined) return '—';
    const m = /^(-?)(\d+)\.(\d{2})$/.exec(String(value));
    return m ? m[1] + m[2].replace(/\B(?=(\d{3})+(?!\d))/g, ',') + '.' + m[3] : '—';
  };
  const stamp = value => value ? String(value).replace('T',' ').replace(/\.\d+(?=\+00:00$)/,'').replace(/\+00:00$/,'') + ' UTC' : '—';
  const state = r => r.status + (r.expired ? ' (expired)' : '');
  const statusClass = s => ['Submitted','Completed','Accepted'].includes(s) ? 'good' :
    ['Unconfirmed','Stopped','Blocked','Failed'].includes(s) ? 'bad' :
    ['Candidate','Ready','Preview','Preparing','Submitting','Running','Sending','Processing','Creating','Draft received','Draft verified','Draft reconciled'].includes(s) ? 'warn' : 'neutral';
  const statusCell = r => '<span class="pill '+statusClass(r.status)+'">'+esc(state(r))+'</span>';
  const who = (name, i) => '<button type="button" class="who" data-info="'+i+'"><span class="av">'+esc(name?.[0] || '?')+'</span><b>'+esc(name)+'</b></button>';
  const columns = {
    candidates: [['Supplier','supplier','who'],['PO number','po','id'],['PO value (JOD)','po_value_jod','money'],['Invoice value (JOD)','invoice_value_jod','money'],['Net potential recovery (JOD)','net_jod','money'],['Status','status','status']],
    operations: [['Supplier','supplier','who'],['PO number','po','id'],['Debit note','reference','id'],['Potential adjustment (JOD)','amount_jod','money'],['Status','status','status'],['Updated (UTC)','updated','time']],
    batches: [['Batch ID','batch_id','id'],['Status','status','status'],['Submitted / planned',r=>r.recorded_submitted_count+' / '+r.planned_count],['Planned (JOD)','planned_total_jod','money'],['Cap (JOD)','cap_jod','money'],['Updated (UTC)','updated','time']],
    notifications: [['PO number','po','id'],['Debit note','reference','id'],['Status','status','status'],['Updated (UTC)','updated','time']],
    supplier_groups: [['Supplier ID','supplier_id','who'],['Batch ID','batch_id','id'],['Status','status','status'],['Updated (UTC)','updated','time']],
    recoveries: [['Supplier ID','supplier_id','who'],['Batch ID','batch_id','id'],['Original status','original_status'],['Recovery status','status','status'],['Updated (UTC)','updated','time']]
  };
  const views = {candidates:'Overbilling Cases', operations:'Debit note operations', batches:'Batches',
    notifications:'PO notifications', supplier_groups:'Supplier emails', recoveries:'Recovery history'};
  const historical = Object.keys(views).filter(k=>k!=='candidates');
  let snapshot=null, candidates=null, view='candidates', filter='', page=0, historyBusy=false, scanBusy=false;
  let historyError=false, scanError=false, greeted=false;
  const size=20;
  const selected=new Set();
  let planBusy=false, reviewBusy=false, planMessage='', scanExpiry=0;
  let job=null, jobTimer=null, jobOpen=false, starting=false, pollFailed=false;
  const auto=()=>Boolean(snapshot?.auto_process);
  const jobRunning=()=>starting||job?.state==='Running';
  // Integer fils (hundredths of JOD) for the existing two-decimal POC
  // contract; no floating-point sum or cap comparison.
  const cents=value=>{
    const m=/^(\d+)(?:\.(\d{1,2}))?$/.exec(String(value));
    return m?BigInt(m[1])*100n+BigInt((m[2]||'').padEnd(2,'0')):null;
  };
  const decimal=n=>(n/100n)+'.'+String(n%100n).padStart(2,'0');
  let syncing=false;
  const openRows=()=>(candidates?.rows||[]).filter(r=>r.status==='Candidate');
  const selectedRows=()=>openRows().filter(r=>selected.has(r.po));
  const selectedTotal=()=>selectedRows().reduce((total,r)=>total+cents(r.net_jod),0n);
  const selectable=()=>Boolean(candidates?.scan_id)&&Date.now()<scanExpiry&&!planBusy&&!syncing&&!jobRunning();

  const getSection = () => view === 'candidates' ? candidates : snapshot?.[view];
  const rows = () => getSection()?.rows || [];
  const matches = () => rows().filter(r => (!filter || r.status === filter) &&
    Object.values(r).some(v=>String(v??'').toLowerCase().includes($('q').value.trim().toLowerCase())));
  const visible = () => matches().slice(page*size,(page+1)*size);
  function notice() {
    const issues=[];
    if(historyError) issues.push('Records could not be loaded. Please refresh.');
    if(scanError) issues.push('The scan could not be completed. Please try again or contact support.');
    if(snapshot?.execution_mode) issues.push(snapshot.execution_enabled?
      'Dedicated local execution mode · posting enabled, email disabled. Scan and planning unavailable. Stop other workers.':
      'Dedicated execution mode is misconfigured. Execution blocked.');
    if(jobRunning()) issues.push('Processing is running: debit notes and mail. Do not stop the server.');
    if(pollFailed) issues.push('Progress could not be read. The job may still be running.');
    if(planMessage) issues.push(planMessage);
    $('notice').hidden=!issues.length; text('notice',issues.join(' '));
  }
  function card(title,value,subtitle,hero=false,progress=null) {
    const track=progress===null?'':'<progress class="track" max="100" value="'+Math.max(0,Math.min(100,progress))+'" aria-label="Share of displayed records"></progress>';
    return '<div class="k'+(hero?' hero':'')+'"><span class="mute">'+esc(title)+'</span><b>'+esc(value)+'</b>'+track+'<span class="mute">'+esc(subtitle)+'</span></div>';
  }
  const available = s => s?.state === 'available';
  function summary() {
    const ops=snapshot?.operations, notes=snapshot?.notifications, batches=snapshot?.batches;
    const accepted=available(notes)?notes.rows.filter(r=>r.status==='Accepted').length:null;
    $('kpi').innerHTML=
      card('Net Potential Recovery', candidates?'JOD '+money(candidates.total_potential_jod):'—',
        candidates?openRows().length+' case(s) awaiting review':auto()?'Scan to find cases':'Scan to find cases',true)+
      card('Submitted Potential Adjustment',available(ops)?'JOD '+money(ops.submitted_total_jod):'—',
        'Submitted, not yet recovered')+
      card('Debit Notes Submitted',available(ops)?ops.submitted_count:'—',
        available(ops)?'of '+ops.rows.length+' purchase order(s)':'Unavailable',
        false,available(ops)?100*ops.submitted_count/(ops.rows.length||1):null)+
      card('PO Notifications Accepted',accepted??'—',
        (available(batches)?batches.rows.length+' batch(es) · ':'')+'Accepted for sending',
        false,available(notes)?100*accepted/(notes.rows.length||1):null);
  }
  function rowCell(r,[label,key,kind],i) {
    const val=typeof key==='function'?key(r):r[key];
    const contents=kind==='money' ? '<b>'+esc(money(val))+'</b>' : kind==='status' ? statusCell(r) :
      kind==='who' ? who(val,i) : kind==='time' ? esc(stamp(val)) : esc(val);
    return '<td'+(kind==='money'?' class="n"':kind==='id'?' class="id-cell"':'')+'>'+contents+'</td>';
  }
  function description() {
    if(view==='candidates'){
      if(scanBusy) return 'Reviewing your purchase records…';
      if(scanError) return 'The scan could not be completed';
      if(!candidates) return 'Find invoices billed above their purchase order.';
      return openRows().length+' overbilled case(s) awaiting action'+(candidates.truncated?' · more may exist':'');
    }
    if(historyBusy) return 'Loading records…';
    if(historyError) return 'Records unavailable';
    const section=getSection();
    if(!section || section.state==='not_initialized') return 'No records yet';
    return section.has_more?'Latest '+section.limit+' records':section.rows.length+' record(s)';
  }
  // Rotating status line under the page title while work is in progress.
  function statusLine(){
    const el=$('checked');
    const steps=scanBusy?['Supervisor Agent is fetching your purchase records…','This may take a moment…','Supervisor Agent is communicating with the Analyser Agent…','Analyser Agent is comparing invoices with purchase orders…','Analyser Agent is checking for existing debit notes…']:
      syncing?['Supervisor Agent is updating your list…','Selection will be available again shortly…','This may take a moment…']:
      jobRunning()?['Supervisor Agent is processing your selection…','Debit notes are being submitted…','Suppliers are emailed after submission…','This may take a moment…','Please keep the application running…']:null;
    const key=steps?steps[0]:'';
    if(!steps){el.dataset.busy='';el.textContent=description();return;}
    if(el.dataset.busy===key)return;
    el.dataset.busy=key;
    el.innerHTML='<span class="ticker">'+steps.map(t=>'<span>'+esc(t)+'</span>').join('')+'</span>';
  }
  function render() {
    summary(); notice(); text('view-title',views[view]); statusLine();
    $('views').innerHTML=Object.entries(views).map(([key,label])=>'<button type="button" data-view="'+key+'" class="'+(view===key?'on':'')+'" aria-pressed="'+(view===key)+'">'+esc(label)+'</button>').join('');
    const statuses=[...new Set(rows().map(r=>r.status))];
    $('seg').innerHTML=['',...statuses].map(s=>'<button type="button" data-filter="'+esc(s)+'" class="'+(s===filter?'on':'')+'" aria-pressed="'+(s===filter)+'">'+esc(s||'All')+' '+rows().filter(r=>!s||r.status===s).length+'</button>').join('');
    const matching=matches();
    page=Math.max(0,Math.min(page,Math.ceil(matching.length/size)-1));
    const shown=visible(), selectColumn=view==='candidates'&&Boolean(candidates);
    const checkable=selectColumn&&selectable();
    const allChecked=shown.some(r=>r.status==='Candidate')&&shown.every(r=>r.status!=='Candidate'||selected.has(r.po));
    $('head').innerHTML='<tr>'+(selectColumn?'<th class="select-cell" scope="col"><input id="select-page" type="checkbox" aria-label="Select all visible POs"'+(allChecked?' checked':'')+(!checkable||!shown.length?' disabled':'')+'></th>':'')+columns[view].map(([label,,kind])=>'<th scope="col"'+(kind==='money'?' class="n"':'')+'>'+esc(label)+'</th>').join('')+'<th scope="col">Details</th></tr>';
    const message=view==='candidates'&&!candidates ? (scanBusy?'Scanning…':scanError?'Scan unavailable.':'Scan Now to view overbilling candidates.') :
      !getSection()||getSection().state==='not_initialized'?'Recovery records are not initialized yet.':
      rows().length?'No matching records.':'No records in this view.';
    $('rows').innerHTML=shown.map((r,i)=>'<tr>'+(selectColumn?'<td class="select-cell"><input type="checkbox" data-select="'+i+'" aria-label="Select '+esc(r.po)+'"'+(selected.has(r.po)?' checked':'')+(!checkable||r.status!=='Candidate'?' disabled':'')+'></td>':'')+columns[view].map(col=>rowCell(r,col,i)).join('')+
      '<td>'+(r.fresh?'<span class="new">New</span> ':'')+'<button type="button" data-info="'+i+'">View</button></td></tr>').join('')||
      '<tr><td class="empty-row" colspan="'+(columns[view].length+1+Number(selectColumn))+'">'+esc(message)+'</td></tr>';
    text('page-info',(matching.length?page*size+1:0)+'–'+Math.min((page+1)*size,matching.length)+' of '+matching.length+' visible matches');
    $('prev').disabled=page===0;
    $('next').disabled=(page+1)*size>=matching.length;
    $('refresh').disabled=historyBusy;
    $('ref').disabled=scanBusy||planBusy||jobRunning()||Boolean(snapshot?.execution_mode);
    const total=openRows().length;
    $('process-all').hidden=!auto()||view!=='candidates'||!total;
    $('process-all').disabled=!selectable();
    text('process-all','Process all ('+total+')');
    $('show-progress').hidden=!job;
    $('process-selected').hidden=!auto();
    $('plan-selected').hidden=auto();
    const selectedCount=selectedRows().length;
    $('dock').hidden=view!=='candidates'||selectedCount===0;
    const hiddenCount=selectedCount-shown.filter(r=>selected.has(r.po)).length;
    text('selection-count',selectedCount+' PO'+(selectedCount===1?'':'s')+' selected'+(hiddenCount?' · '+hiddenCount+' not in current view':''));
    text('selection-total','JOD '+money(decimal(selectedTotal()))+' potential adjustment');
    $('plan-selected').disabled=!selectable()||!selectedCount;
    $('process-selected').disabled=!selectable()||!selectedCount;
    $('clear-selection').disabled=planBusy;
    if(selectColumn&&$('select-page')) $('select-page').indeterminate=!allChecked&&shown.some(r=>selected.has(r.po));
    document.documentElement.dataset.selection=$('dock').hidden?'none':'active';
    document.documentElement.dataset.executionMode=snapshot?.execution_mode?'dedicated':'normal';
  }
  async function read(path, milliseconds) {
    const controller=new AbortController(), timer=setTimeout(()=>controller.abort(),milliseconds);
    try {
      const response=await fetch(path,{method:'GET',credentials:'same-origin',cache:'no-store',
        headers:{'X-Local-Chat':'1'},signal:controller.signal});
      if(!response.ok) throw Error('Unavailable');
      const result=await response.json();
      if(result.schema_version!==1) throw Error('Unexpected schema');
      return result;
    } finally {clearTimeout(timer);}
  }
  async function refresh() {
    if(historyBusy)return;
    historyBusy=true;historyError=false;snapshot=null;
    if(view!=='candidates'){filter='';page=0;}
    render();
    try {
      const data=await read('/api/ledgermind/overview',20000);
      if(historical.some(k=>!Array.isArray(data[k]?.rows))) throw Error('Unexpected journal data');
      snapshot=data;
    } catch {historyError=true;snapshot=null;}
    finally {historyBusy=false;render();}
    // Resume progress after a page reload.
    if(auto()&&!job) await pollJob();
  }
  async function scan() {
    if(scanBusy||planBusy||jobRunning()||snapshot?.execution_mode)return;
    selected.clear();scanExpiry=0;planMessage='';
    view='candidates';filter='';page=0;$('q').value='';
    scanBusy=true;scanError=false;candidates=null;render();
    try {
      const data=await read(auto()?'/api/ledgermind/eligible':'/api/ledgermind/candidates',auto()?600000:120000);
      if(!Array.isArray(data.rows)||data.rows.some(r=>r.status!=='Candidate'||cents(r.net_jod)===null)
          ||!(/^[a-f0-9]{32}$/.test(data.scan_id))||!Number.isFinite(data.expires_in_seconds)||data.expires_in_seconds<=0) throw Error('Unexpected candidate data');
      candidates=data;scanExpiry=Date.now()+data.expires_in_seconds*1000;
    } catch {scanError=true;candidates=null;}
    finally {scanBusy=false;render();}
  }
  const line=(label,value)=>'<div class="line"><span>'+esc(label)+'</span><span class="n">'+esc(value)+'</span></div>';
  function details(r) {
    if(!r)return;
    jobOpen=false;
    $('d').dataset.fresh='true';if(view==='batches')return openBatch(r);
    const name=r.supplier||r.supplier_id||r.po||r.batch_id;
    let body=columns[view].map(([label,key,kind])=>{
      const value=typeof key==='function'?key(r):r[key];
      return line(label,kind==='money'?money(value):kind==='time'?stamp(value):kind==='status'?state(r):value);
    }).join('');
    if(view==='candidates'){
      body+=line('AP overbilling (JOD)',money(r.gross_jod))+line('Existing adjustments (JOD)',money(r.adjusted_jod))+
        line('Balance payable (JOD)',money(r.balance_payable_jod))+
        '<p class="notice">Invoice reference, supplier identity and exact PO evidence have not been independently reviewed. Candidate only; select POs to save an unapproved plan. No debit note can be created from this screen.</p>';
    } else {
      body+='<p class="notice">Saved record only. Not a current verification or proof of email delivery. No action is authorized by viewing this record.</p>';
    }
    let hero='';
    if(view==='candidates'){
      const max=Math.max(Number(r.po_value_jod),Number(r.invoice_value_jod))||1;
      const bar=(label,v,cls)=>'<div class="cmp '+cls+'"><span>'+label+'</span><b>JOD '+esc(money(v))+'</b><progress max="'+max+'" value="'+Number(v)+'"></progress></div>';
      hero='<div class="gain"><span>Potential recovery</span><b>JOD '+esc(money(r.net_jod))+'</b></div>'+bar('Purchase order',r.po_value_jod,'po')+bar('Invoice',r.invoice_value_jod,'inv');
    }
    $('d').innerHTML='<div class="sh hd"><span class="av big">'+esc(String(name??'?')[0])+'</span><div><h2>'+esc(name)+'</h2><span class="mute">'+esc(r.po||r.batch_id||'')+'</span></div></div><div class="sb">'+hero+body+'</div><div class="sf bar"><button id="modal-close" type="button">Close</button></div>';
    $('modal-close').onclick=()=>$('d').close();
    $('d').showModal();
  }
  // Only exact batch IDs and the server-issued verification ID are sent.
  // The backend never returns the execution bearer token to this UI.
  const batchPath=id=>'/api/ledgermind/batches/'+id;
  const validBatch=id=>typeof id==='string'&&/^[a-f0-9]{32}$/.test(id);
  async function batchRequest(id,action='',payload=null){
    if(!validBatch(id))throw Error('Invalid batch ID.');
    const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),action==='execute'?900000:action?240000:20000);
    try{
      const options={method:action?'POST':'GET',credentials:'same-origin',cache:'no-store',
        headers:{'X-Local-Chat':'1'},signal:controller.signal};
      if(action){options.headers['Content-Type']='application/json';options.body=JSON.stringify(payload);}
      const response=await fetch(batchPath(id)+(action?'/'+action:''),options);
      const result=await response.json();
      if(!response.ok)throw Error(typeof result.error==='string'?result.error:'Batch request could not be confirmed.');
      if(result.schema_version!==1||result.batch_id!==id||result.execution_authorized!==false)throw Error('Unexpected batch response.');
      return result;
    }finally{clearTimeout(timer);}
  }
  function batchDrawer(title,body,action='',handler=null,busy=false){
    $('d').innerHTML='<div class="sh"><h2>'+esc(title)+'</h2></div><div class="sb batch-review-body">'+body+
      '</div><div class="sf bar"><button id="modal-close" type="button"'+(busy?' disabled':'')+'>Close</button>'+
      (action?'<button id="batch-action" type="button" class="p">'+esc(action)+'</button>':'')+'</div>';
    $('modal-close').onclick=()=>$('d').close();
    if(action)$('batch-action').onclick=handler;
    if(!$('d').open)$('d').showModal();
  }
  function memberList(items){
    return '<h3>Selected purchase orders</h3>'+items.map(item=>
      '<div class="review-member"><b>'+esc(item.po)+'</b><span class="mute">'+esc(item.supplier)+'</span>'+
      line('Potential adjustment','JOD '+money(item.amount_jod))+
      line('Supplier record',item.supplier_id||'Setup required')+
      (item.status?line('Recorded status',item.status):'')+
      (item.reference?line('Debit note',item.reference):'')+'</div>').join('');
  }
  function detailBody(detail){
    return line('Batch ID',detail.batch_id)+line('Status',state(detail))+
      line('Selected POs',detail.planned_count)+line('Planned total','JOD '+money(detail.planned_total_jod))+
      line('Maximum amount','JOD '+money(detail.cap_jod))+line('Remaining cap','JOD '+money(detail.remaining_cap_jod))+
      (detail.recorded_submitted_total_jod!==undefined?line('Recorded submitted adjustment','JOD '+money(detail.recorded_submitted_total_jod)):'')+
      memberList(detail.candidates)+
      '<p class="notice">'+esc((detail.status==='Completed'?'Recorded completed batch. Amounts are potential adjustments, not cash recovered.':detail.blocking_reason)||'Saved plan only. Verify live evidence and accounting configuration before preparing approval.')+'</p>';
  }
  async function openBatch(row){
    if(reviewBusy||planBusy||!validBatch(row.batch_id))return;
    reviewBusy=true;
    batchDrawer('Batch details','<p role="status">Reading saved batch…</p>','',null,true);
    try{
      const detail=await batchRequest(row.batch_id);
      if(!Array.isArray(detail.candidates)||detail.candidates.length!==detail.planned_count||
          typeof detail.review_allowed!=='boolean')throw Error('Unexpected batch detail.');
      const canExecute=detail.status==='Ready'&&detail.execution_available===true&&validBatch(detail.execution_id)&&detail.execution_review;
      batchDrawer('Batch details',detailBody(detail),canExecute?'Review execution':detail.review_allowed?'Verify batch':'',
        ()=>canExecute?confirmExecution(detail.execution_review,detail.execution_id):verifyBatch(detail));
    }catch(err){
      batchDrawer('Batch details','<p class="notice" role="alert">'+esc(err.message||'Could not read saved batch.')+'</p>');
    }finally{reviewBusy=false;}
  }
  const exactMoney=value=>{
    const m=/^(\d+)(?:\.(\d+))?$/.exec(String(value));
    return m?m[1].replace(/\B(?=(\d{3})+(?!\d))/g,',')+'.'+(m[2]||'').padEnd(2,'0'):'—';
  };
  function verifiedBody(review,posting=false){
    const c=review.accounting_configuration;
    return line('Batch ID',review.batch_id)+line('Verified total','JOD '+money(review.total_jod))+
      line('Maximum amount','JOD '+money(review.max_total_jod))+
      line('Illustrative INR total','INR '+exactMoney(review.total_company_currency_inr))+
      '<h3>Verified accounting configuration</h3>'+
      line('Company',c.company)+line('Payable account (JOD)',c.payable)+
      line('Adjustment account (INR)',c.adjustment)+line('Cost center',c.cost_center)+
      line('Adjustment item',c.item)+line('Illustrative exchange rate',c.rate+' INR / JOD')+
      memberList(review.candidates)+
      '<p class="notice">Local POC only. These are potential adjustments, not recovered cash. Finance must validate the illustrative exchange rate and accounting treatment. No stock movement, supplier creation or email.'+(posting?'':' No submission during review.')+'</p>';
  }
  async function verifyBatch(detail){
    if(reviewBusy||!detail.review_allowed)return;
    reviewBusy=true;
    batchDrawer('Verifying batch',detailBody(detail)+'<p role="status">Checking the latest evidence, suppliers and accounting details…</p>','',null,true);
    try{
      const review=await batchRequest(detail.batch_id,'review',{batch_id:detail.batch_id});
      if(review.status!=='Verified'||!validBatch(review.review_id)||
          !Number.isFinite(review.expires_in_seconds)||review.expires_in_seconds<=0||
          !Array.isArray(review.candidates)||review.candidates.length!==detail.planned_count||
          review.total_jod!==detail.planned_total_jod||review.max_total_jod!==detail.cap_jod||
          review.candidates.some((r,i)=>r.po!==detail.candidates[i].po||r.supplier!==detail.candidates[i].supplier||
            r.supplier_id!==detail.candidates[i].supplier_id||r.amount_jod!==detail.candidates[i].amount_jod)||
          !review.accounting_configuration)throw Error('Verification no longer matches the displayed plan. Refresh and review again.');
      const expiry=Date.now()+review.expires_in_seconds*1000;
      batchDrawer('Verified batch',verifiedBody(review)+
        '<h3>Prepare approval</h3><p>Verification is valid for '+Math.floor(review.expires_in_seconds/60)+' minutes. Type the exact batch ID below to confirm you reviewed these facts. This saves a time-limited Ready state only; submission requires a separate confirmation in dedicated execution mode.</p>'+
        '<label for="batch-confirm">Confirm batch ID</label><input id="batch-confirm" class="approval-input" maxlength="32" autocomplete="off" spellcheck="false" placeholder="Enter batch ID">'+
        '<div id="review-error" class="notice" role="alert" hidden></div>',
        'Prepare approval',()=>approveBatch(review,expiry));
      $('batch-confirm').focus();
    }catch(err){
      batchDrawer('Review blocked','<p class="notice" role="alert">'+esc(err.message||'Verification could not be confirmed.')+'</p>'+
        '<p>Refresh Batches and inspect current records before reviewing again.</p>');
    }finally{reviewBusy=false;}
  }
  async function approveBatch(review,expiry){
    if(reviewBusy)return;
    const error=message=>{$('review-error').hidden=false;text('review-error',message);};
    if(Date.now()>=expiry){error('Verification expired. Close and verify again.');return;}
    if($('batch-confirm').value.trim()!==review.batch_id){error('Enter the exact batch ID. No approval was saved.');return;}
    reviewBusy=true;
    batchDrawer('Preparing approval',verifiedBody(review)+'<p role="status">Rechecking the verified facts and saving the local approval…</p>','',null,true);
    try{
      const result=await batchRequest(review.batch_id,'approve',{review_id:review.review_id,confirm:review.batch_id});
      if(result.status!=='Ready'||result.total_jod!==review.total_jod||
          !Number.isFinite(result.expires_in_seconds)||result.expires_in_seconds<=0)throw Error('Approval result could not be verified.');
      const canExecute=result.execution_available===true&&validBatch(result.execution_id);
      batchDrawer('Approval prepared',verifiedBody(review)+
        '<p class="notice" role="status">Ready · approval expires in '+Math.floor(result.expires_in_seconds/60)+' minutes. No debit notes or emails created. '+(canExecute?'Separate execution confirmation is required.':'Execution is not available in normal mode.')+'</p>',
        canExecute?'Review execution':'',()=>confirmExecution(review,result.execution_id));
      planMessage='Batch '+review.batch_id+' is Ready for separate execution review; no debit notes or emails created.';
    }catch(err){
      batchDrawer('Approval not confirmed','<p class="notice" role="alert">'+esc(err.message||'Approval could not be confirmed.')+'</p>'+
        '<p>Check the saved batch status before attempting another review. No automatic retry.</p>');
      planMessage='Approval outcome not confirmed. Refresh Batches before reviewing again.';
    }finally{
      reviewBusy=false;await refresh();
    }
  }
  function confirmExecution(review,executionId){
    if(reviewBusy||!validBatch(executionId))return;
    batchDrawer('Confirm batch submission',verifiedBody(review,true)+
      '<h3>Execute in local ERPNext</h3><p>This will create and submit one debit note for each verified PO, sequentially. No email, PDF, supplier creation or stock movement. Stop all other chat and processing workers before proceeding.</p>'+
      '<label for="batch-confirm">Type the exact batch ID again</label><input id="batch-confirm" class="approval-input" maxlength="32" autocomplete="off" spellcheck="false">'+
      '<p><label><input id="execute-ack" type="checkbox"> I stopped other workers and explicitly authorize these local test debit note submissions.</label></p>'+
      '<div id="review-error" class="notice" role="alert" hidden></div>',
      'Submit debit notes',()=>executeBatch(review,executionId));
    $('batch-confirm').focus();
  }
  async function executeBatch(review,executionId){
    if(reviewBusy)return;
    if($('batch-confirm').value!==review.batch_id||!$('execute-ack').checked){
      $('review-error').hidden=false;text('review-error','Enter exact batch ID and confirm stopped workers and submission authorization.');return;
    }
    reviewBusy=true;
    batchDrawer('Executing batch',memberList(review.candidates)+'<p role="status">Creating and verifying submitted debit notes in sequence. Do not close, repeat or start another process. Inspect saved status if the connection is interrupted.</p><p id="execution-progress" role="status">Waiting for the saved execution journal…</p>','',null,true);
    let polling=true,timer;
    async function poll(){
      if(!polling)return;
      try {
        const progress=await batchRequest(review.batch_id);
        if(polling&&$('execution-progress'))text('execution-progress','Saved status: '+state(progress)+' · '+progress.recorded_submitted_count+' / '+progress.planned_count+' recorded submitted.');
      } catch {
        if(polling&&$('execution-progress'))text('execution-progress','Status refresh unavailable; execution may still be running.');
      } finally{if(polling)timer=setTimeout(poll,3000);}
    }
    timer=setTimeout(poll,3000);
    try{
      const result=await batchRequest(review.batch_id,'execute',{confirm:review.batch_id,execution_id:executionId,workers_stopped:true,authorize_submission:true});
      if(!['Completed','Stopped'].includes(result.status)||!Array.isArray(result.candidates))throw Error('Execution outcome could not be verified.');
      batchDrawer('Batch '+result.status,detailBody(result)+'<p class="notice">'+
        (result.status==='Completed'?'Recorded submitted debit notes verified by the execution engine. No email sent.':'Stopped: inspect individual PO operations and ERPNext. Pending items were not attempted. Do not replay.')+'</p>');
      planMessage='Batch '+review.batch_id+' · '+result.status+'. Inspect saved references; no email sent.';
    }catch(err){
      batchDrawer('Execution not confirmed','<p class="notice" role="alert">'+esc(err.message||'Execution outcome uncertain.')+'</p><p>Inspect saved batch status and ERPNext. Do not replay or create another plan for these POs until reconciled.</p>');
      planMessage='Execution outcome not confirmed. Inspect saved batch status and ERPNext; do not replay.';
    }finally{polling=false;clearTimeout(timer);reviewBusy=false;await refresh();}
  }
  function openPlan(){
    if(!selected.size||planBusy)return;
    if(!selectable()){
      planMessage='Scan expired or replaced. Scan again before planning.';
      selected.clear();render();return;
    }
    const items=selectedRows(), total=selectedTotal();
    $('d').innerHTML='<div class="sh"><h2>Plan selected POs</h2></div><div class="sb">'+
      items.map(r=>line(r.po+' · '+r.supplier,'JOD '+money(r.net_jod))).join('')+
      line('Selected total','JOD '+money(decimal(total)))+
      '<label for="plan-cap"><b>Maximum total (JOD)</b></label><input id="plan-cap" class="approval-input" inputmode="decimal" autocomplete="off" maxlength="10" placeholder="Enter maximum amount" />'+
      '<p class="mute">The entire selection must fit within your cap (up to JOD 1,000,000.00). All selected POs will be revalidated. Saving creates only an unapproved local plan; no debit notes, suppliers, PDFs or emails.</p>'+
      '<div id="plan-error" class="notice" role="alert" hidden></div></div>'+
      '<div class="sf bar"><button id="modal-close" type="button">Cancel</button><button id="save-plan" class="p" type="button">Save batch plan</button></div>';
    $('modal-close').onclick=()=>$('d').close();
    $('save-plan').onclick=()=>savePlan(items,total);
    $('d').showModal();
    $('plan-cap').focus();
  }
  async function savePlan(items,total){
    if(planBusy)return;
    const error=message=>{$('plan-error').hidden=false;text('plan-error',message);};
    if(!selectable()){error('Scan expired or replaced. Cancel and scan again.');return;}
    const raw=$('plan-cap').value.trim();
    const cap=/^[0-9]{1,7}(?:\.[0-9]{1,2})?$/.test(raw)?cents(raw):null;
    if(cap===null||cap<=0n||cap>100000000n){error('Enter a positive JOD cap up to 1,000,000.00 with at most two decimal places.');return;}
    if(cap<total){error('The cap is below the selected total. No request was sent.');return;}
    const payload={scan_id:candidates.scan_id,selected_pos:items.map(r=>r.po),max_total_jod:decimal(cap)};
    planBusy=true;planMessage='';$('save-plan').disabled=true;$('modal-close').disabled=true;$('plan-cap').disabled=true;
    $('plan-error').hidden=false;text('plan-error','Revalidating selected POs and saving the local plan…');
    render();
    const controller=new AbortController(), timer=setTimeout(()=>controller.abort(),240000);
    try{
      const response=await fetch('/api/ledgermind/plans',{method:'POST',credentials:'same-origin',cache:'no-store',
        headers:{'X-Local-Chat':'1','Content-Type':'application/json'},body:JSON.stringify(payload),signal:controller.signal});
      const result=await response.json();
      if(!response.ok){
        planMessage=typeof result.error==='string'?result.error:'Plan outcome unavailable. Refresh Batches before scanning again.';
        return;
      }
      if(result.schema_version!==1||result.status!=='Planned'||result.execution_authorized!==false||
          !/^[a-f0-9]{32}$/.test(result.batch_id)||result.selected_count!==items.length||
          result.total_potential_recovery_jod!==decimal(total)||result.max_total_jod!==decimal(cap)||
          !Array.isArray(result.candidates)||result.candidates.length!==items.length||
          result.candidates.some((r,i)=>r.po!==items[i].po||r.supplier!==items[i].supplier||!['existing','creation_required'].includes(r.supplier_action)||cents(r.amount_jod)!==cents(items[i].net_jod))) throw Error('Unexpected plan result');
      const setup=result.candidates.filter(r=>r.supplier_action==='creation_required').length;
      planMessage='Saved unapproved plan '+result.batch_id+' · '+items.length+' POs · JOD '+money(decimal(total))+
        (setup?' · '+setup+' require supplier setup before batch execution.':'.')+' No debit notes or emails created.';
      view='batches';filter='';page=0;$('q').value='';
    }catch{
      planMessage='Plan outcome could not be confirmed. Refresh Batches to check whether it was saved before scanning again.';
    }finally{
      clearTimeout(timer);planBusy=false;selected.clear();candidates=null;scanExpiry=0;
      $('d').close();render();await refresh();
    }
  }
  // One human confirmation, then the server posts debit notes and sends mail.
  function openProcess(all){
    if(!auto()||jobRunning()||reviewBusy)return;
    if(!selectable()){planMessage='PO list expired or replaced. Scan again.';selected.clear();render();return;}
    const items=all?openRows():selectedRows();
    if(!items.length)return;
    const total=items.reduce((sum,r)=>sum+cents(r.net_jod),0n);
    const missing=[...new Set(items.filter(r=>r.supplier_action==='create').map(r=>r.supplier))];
    const affected=items.filter(r=>r.supplier_action==='create').length;
    jobOpen=false;
    $('d').innerHTML='<div class="sh"><h2>Create debit notes and send mail</h2></div><div class="sb">'+
      line('Purchase orders',items.length)+line('Total potential adjustment','JOD '+money(decimal(total)))+
      line('Processed in groups of','20')+line('All mail goes to',candidates.recipient||'Not configured')+
      (missing.length?'<p><label><input id="proc-create" type="checkbox"> Also create '+missing.length+' missing supplier(s): '+esc(missing.join(', '))+'</label></p>'+
        '<p class="mute">If unticked, the '+affected+' PO(s) of these suppliers are skipped.</p>':'')+
      '<p class="notice">This creates and submits real documents and emails their PDFs, one mail per supplier per group. It cannot be undone from here.</p></div>'+
      '<div class="sf bar"><button id="modal-close" type="button">Cancel</button><button id="proc-go" class="p" type="button"'+(candidates.recipient?'':' disabled')+'>Confirm and process '+items.length+'</button></div>';
    $('modal-close').onclick=()=>$('d').close();
    $('proc-go').onclick=()=>startProcess(items.map(r=>r.po),Boolean(missing.length&&$('proc-create').checked));
    if(!$('d').open)$('d').showModal();
  }
  async function startProcess(pos,createSuppliers){
    if(jobRunning()||!selectable())return;
    const scanId=candidates.scan_id;
    starting=true;planMessage='';$('proc-go').disabled=true;render();
    try{
      const response=await fetch('/api/ledgermind/process',{method:'POST',credentials:'same-origin',cache:'no-store',
        headers:{'X-Local-Chat':'1','Content-Type':'application/json'},
        body:JSON.stringify({scan_id:scanId,selected_pos:pos,create_suppliers:createSuppliers,confirm:true})});
      const result=await response.json();
      if(!response.ok){
        planMessage=typeof result.error==='string'?result.error:'Processing did not start.';
        $('d').close();return;
      }
      selected.clear();scanExpiry=0;job=null;jobOpen=true;
      candidates={...candidates,scan_id:null,rows:candidates.rows.map(r=>pos.includes(r.po)?{...r,status:'Processing'}:r)};
      await pollJob();
    }catch{
      planMessage='Could not confirm that processing started. Check progress and Batches before retrying.';
      $('d').close();await pollJob();
    }finally{starting=false;render();}
  }
  async function pollJob(){
    clearTimeout(jobTimer);jobTimer=null;
    const wasRunning=job?.state==='Running'||starting;
    try{
      job=(await read('/api/ledgermind/process',20000)).job;pollFailed=false;
    }catch{
      pollFailed=true;render();
      if(wasRunning)jobTimer=setTimeout(pollJob,3000);
      return;
    }
    if(job&&jobOpen)showJob();
    if(job?.state==='Running')jobTimer=setTimeout(pollJob,2000);
    render();
    if(wasRunning&&job&&job.state!=='Running'){starting=false;await refresh();await sync();}
  }
  const plain=v=>String(v??'').replace(/ERPNext/g,'the accounting system').replace(/Databricks/g,'purchase data');
  // Read-only re-check: processed cases stay visible, newly found ones are added.
  async function sync(){
    if(syncing||scanBusy||!auto()||!candidates||jobRunning())return;
    syncing=true;planMessage='';render();
    try{
      let data;
      for(let attempt=1;;attempt++){
        try{data=await read('/api/ledgermind/eligible',600000);break;}
        catch(error){if(attempt===5)throw error;await new Promise(done=>setTimeout(done,3000));}
      }
      if(!Array.isArray(data.rows)||!data.scan_id||!candidates)return;
      const before=candidates.rows, known=new Set(before.map(r=>r.po)), fresh=new Set(data.rows.map(r=>r.po));
      const finished=new Map((job?.items||[]).map(r=>[r.po,r.status]));
      const kept=before.filter(r=>!fresh.has(r.po)&&(r.status!=='Candidate'||finished.has(r.po)))
        .map(r=>({...r,status:finished.get(r.po)||r.status}));
      candidates={...data,rows:[...data.rows.map(r=>known.has(r.po)?r:{...r,fresh:true}),...kept]};
      scanExpiry=Date.now()+data.expires_in_seconds*1000;
    }catch{planMessage='The list could not be updated. Select Scan Now to check again.';}
    finally{syncing=false;render();}
  }
  if(typeof setInterval==='function')setInterval(()=>{if(!$('d').open)sync();},600000);
  function showJob(){
    if(!job)return;
    jobOpen=true;
    const sig=JSON.stringify(job);
    if($('d').open&&$('d').dataset.sig===sig)return;
    $('d').dataset.sig=sig;
    const running=job.state==='Running', total=job.items.length;
    const count=st=>job.items.filter(r=>r.status===st).length;
    const done=count('Submitted'), sent=job.emails.filter(r=>r.status==='Accepted').length;
    const sending=job.emails.find(r=>r.status==='Sending'), posting=job.items.find(r=>r.status==='Posting');
    const checking=job.items.find(r=>r.status==='Checking');
    const notesOk=done===total, mailOk=job.emails.length>0&&sent===job.emails.length;
    const clean=job.state==='Completed'&&notesOk&&mailOk;
    const step=(st,title,detail)=>'<li class="'+st+'"><i aria-hidden="true">'+({ok:'✓',bad:'✕',now:'',wait:'•'})[st]+'</i><div><b>'+title+'</b><span>'+esc(detail)+'</span></div></li>';
    const failed=job.emails.find(r=>r.error);
    const notes=notesOk?'ok':running?'now':'bad';
    const mail=mailOk?'ok':running?(sending?'now':'wait'):'bad';
    const view='<h3>'+(running?'Processing your request':clean?'Completed successfully':done?'Completed with issues':'Processing was not successful')+'</h3>'+
      '<p class="mute">'+(running?'This may take a moment.':total+' purchase order(s)')+'</p><ul class="results">'+
      step(notes,'Debit note submission',done+' of '+total+' submitted'+(posting?' · creating for '+posting.po:checking?' · checking '+checking.po:''))+
      step(mail,'Email to supplier',sending?'Sending to '+sending.supplier:job.emails.length?sent+' of '+job.emails.length+' sent'+(failed?' · '+plain(failed.error):''):running?'Waiting':'Not sent')+
      step(running?'wait':clean?'ok':'bad','Completion',running?'Waiting':clean?'Everything is done':'Needs your attention')+'</ul>'+
      (job.message?'<p class="notice" role="alert">'+esc(plain(job.message))+'</p>':'');
    const opened=!$('d').open||($('d').querySelector?.('details')?.open??true);
    $('d').innerHTML='<div class="sb live-view">'+view+'<details'+(opened?' open':'')+'><summary>Posting details</summary>'+line('Recipient',job.recipient)+
      job.emails.map(r=>line(r.supplier+' · JOD '+money(r.amount_jod),r.status)).join('')+
      job.items.map(r=>'<div class="review-member post '+(r.status==='Submitted'?'ok':['Skipped','Unconfirmed','Not attempted'].includes(r.status)?'bad':running?'busy':'')+'"><b>'+esc(r.po)+'</b><span class="mute">'+esc(r.supplier)+'</span>'+
        line('JOD '+money(r.amount_jod),({Waiting:'Queued',Checking:'Checking…',Ready:'Ready to post',Posting:'Posting debit note…',Submitted:'✓ Posted'})[r.status]||r.status)+
        (r.reference?line('Debit note',r.reference):'')+(r.note?'<p class="mute">'+esc(plain(r.note))+'</p>':'')+'</div>').join('')+
      '</details></div><div class="sf bar"><button id="modal-close" type="button">'+(running?'Run in background':'Close')+'</button></div>';
    $('modal-close').onclick=()=>{jobOpen=false;$('d').close();};
    if(!$('d').open)$('d').showModal();
  }
  function say(message,kind=''){
    const p=document.createElement('p');p.className=kind;p.textContent=message;
    $('chat').append(p);$('chat').scrollTop=$('chat').scrollHeight;
  }
  function answer(question){
    const q=question.trim().toLowerCase();
    if(q==='what is the net potential recovery?'||q==='net potential recovery')
      return candidates?'The displayed '+candidates.rows.length+' candidates total JOD '+money(candidates.total_potential_jod)+'. This is unapproved potential recovery, not cash recovered.':'Scan Now to load candidate amounts.';
    if(q==='which is the largest recovery case?'||q==='largest recovery case'){
      if(!candidates)return 'Scan Now to load the bounded candidate list.';
      if(!candidates.rows.length)return 'No candidates were returned in the bounded scan.';
      // Ranked report is sorted descending by recovery, with exclusions only.
      const r=candidates.rows[0];return r.supplier+' · '+r.po+' · JOD '+money(r.net_jod)+'. Largest in the displayed scan, not across all records.';
    }
    if(q==='why are candidates not ready?')
      return 'The scan checks ranked report rows and excludes recorded PO operations or matching existing references. Exact evidence, supplier and accounting validation and separate approval are required before processing.';
    if(q==='show processing summary'||q==='processing summary'){
      const ops=snapshot?.operations;
      if(!available(ops))return 'Saved operation journal unavailable. Refresh records first.';
      return ops.submitted_count+' recorded Submitted operations, totaling JOD '+money(ops.submitted_total_jod)+
        ' in the visible window. See Batches, PO notifications and Recovery history for recorded statuses. This does not confirm cash recovery.';
    }
    return 'This panel provides fixed read-only summaries of displayed records. I can answer the suggested questions here. Other requests belong in the full AI chat.';
  }
  function ask(question){if(!question.trim())return;say(question,'me');say(answer(question));}
  function assistant(open){
    $('ai').hidden=!open;$('fab').hidden=open;
    if(open){$('box').focus();if(!greeted){greeted=true;const hour=new Date().getHours();
      say('Good '+(hour<12?'morning':hour<17?'afternoon':'evening')+', Marshad 👋');say('How can I help you today? Pick a question below.');}}
    else $('fab').focus();
  }
  function setTheme(value){
    const theme=value==='dark'?'dark':'light';document.documentElement.dataset.theme=theme;
    text('theme',theme==='dark'?'Light mode':'Dark mode');
    try{localStorage.setItem('theme',theme);}catch{}
  }
  setTheme('light');
  $('theme').onclick=()=>setTheme(document.documentElement.dataset.theme==='dark'?'light':'dark');
  $('views').onclick=e=>{const b=e.target.closest('[data-view]');if(b&&Object.hasOwn(views,b.dataset.view)){view=b.dataset.view;filter='';page=0;$('q').value='';render();}};
  $('seg').onclick=e=>{const b=e.target.closest('[data-filter]');if(b){filter=b.dataset.filter;page=0;render();}};
  $('rows').onclick=e=>{const b=e.target.closest('[data-info]');if(b&&Object.hasOwn(b.dataset,'info')&&!planBusy&&!reviewBusy)return details(visible()[Number(b.dataset.info)]);};
  $('rows').onchange=e=>{
    const box=e.target.closest('[data-select]');
    if(!box||view!=='candidates'||!selectable())return;
    const r=visible()[Number(box.dataset.select)];
    if(!r)return;
    if(box.checked)selected.add(r.po);else selected.delete(r.po);
    render();
  };
  $('head').onchange=e=>{
    if(e.target.id!=='select-page'||view!=='candidates'||!selectable())return;
    for(const r of visible()){if(e.target.checked&&r.status==='Candidate')selected.add(r.po);else selected.delete(r.po);}
    render();
  };
  $('clear-selection').onclick=()=>{if(!planBusy){selected.clear();render();}};
  $('plan-selected').onclick=openPlan;
  $('process-selected').onclick=()=>openProcess(false);
  $('process-all').onclick=()=>openProcess(true);
  $('show-progress').onclick=showJob;
  $('d').oncancel=e=>{if(planBusy||reviewBusy||starting)e.preventDefault();else jobOpen=false;};
  $('q').oninput=()=>{page=0;render();};
  $('prev').onclick=()=>{page--;render();};$('next').onclick=()=>{page++;render();};
  $('refresh').onclick=refresh;$('ref').onclick=scan;
  $('fab').onclick=()=>assistant(true);$('close-ai').onclick=()=>assistant(false);
  $('expand').onclick=()=>$('ai').classList.toggle('wide');
  $('ask-form').onsubmit=e=>{e.preventDefault();ask($('box').value);$('box').value='';};
  document.querySelectorAll('[data-question]').forEach(b=>{b.onclick=()=>ask(b.dataset.question);});
  render();refresh();
})();
