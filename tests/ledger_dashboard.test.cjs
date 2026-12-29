const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const script=fs.readFileSync(path.join(__dirname,'../static/ledger/app.js'),'utf8');
const html=fs.readFileSync(path.join(__dirname,'../static/ledger/index.html'),'utf8');
const section=(rows,extra={})=>({state:'available',has_more:false,limit:100,rows,...extra});
const fixture={schema_version:1,generated_utc:'2026-12-28T14:52:34+00:00',operations:section([
  {po:'CF25/PO1',supplier:'<img src=x onerror=alert(1)>',reference:'ACC-PINV-2026-00001',status:'Submitted',amount_jod:'1857.00'},
  {po:'CF25/PO2',supplier:'Supplier',reference:'ACC-PINV-2026-00002',status:'Submitted',amount_jod:'1113.22'}
],{submitted_count:2,submitted_total_jod:'2970.22'}),
batches:section([{batch_id:'a'.repeat(32),status:'Ready',expired:true,recorded_submitted_count:0,planned_count:2,planned_total_jod:'2970.22',cap_jod:'3000.00'}],{limit:50}),
notifications:section([{po:'CF25/PO1',reference:'ACC-PINV-2026-00001',status:'Accepted'}]),
supplier_groups:section([]),recoveries:section([],{state:'not_initialized'})};
const scanFixture={schema_version:1,scan_id:'b'.repeat(32),expires_in_seconds:900,state:'available',limit:20,scanned_rows:3,rows:[
  {po:'CF25/PO3',supplier:'<img src=x onerror=alert(1)>',status:'Candidate',net_jod:'40.10',po_value_jod:'100.00',invoice_value_jod:'200.00',gross_jod:'50.10',adjusted_jod:'10.00',balance_payable_jod:'0.00'},
  {po:'CF25/PO4',supplier:'Other',status:'Candidate',net_jod:'20.00'}
],total_potential_jod:'60.10',generated_utc:'2026-12-28T15:00:00+00:00'};

async function page(){
  class Element {
    constructor(){this.children=[];this.value='';this.hidden=false;this.dataset={};this.disabled=false;
      this.className='';this.textContent='';this.innerHTML='';this.open=false;this.classes=new Set();
      this.classList={toggle:c=>this.classes.has(c)?this.classes.delete(c):this.classes.add(c)};}
    append(p){this.children.push(p);}
    focus(){}
    showModal(){this.open=true;}
    close(){this.open=false;}
  }
  const elements=Object.fromEntries([...html.matchAll(/id="([^"]+)"/g)].map(m=>[m[1],new Element()]));
  for(const id of ['modal-close','select-page','plan-cap','plan-error','save-plan','batch-action','batch-confirm','review-error','execute-ack']) elements[id]=new Element();
  const root=new Element(),calls=[],responses={
    '/api/ledgermind/overview':{code:200,data:fixture},
    '/api/ledgermind/candidates':{code:200,data:scanFixture}
  };
  let theme='light';
  const context={
    document:{getElementById:id=>elements[id],documentElement:root,createElement:()=>new Element(),querySelectorAll:()=>[]},
    localStorage:{getItem:()=>theme,setItem:(_,v)=>{theme=v;}},
    fetch:async(url,options)=>{calls.push({url,options});const response=responses[url];return {ok:response?.code>=200&&response?.code<300,json:async()=>response.data};},
    AbortController,setTimeout,clearTimeout
  };
  vm.runInNewContext(script,context);
  await new Promise(r=>setImmediate(r));
  const event=(key,value)=>({target:{closest:()=>({dataset:{[key]:value}})}});
  return {elements,root,calls,responses,tab:key=>elements.views.onclick(event('view',key)),
    filter:key=>elements.seg.onclick(event('filter',key)),search:value=>{elements.q.value=value;elements.q.oninput();},
    row:i=>elements.rows.onclick(event('info',String(i))),scan:()=>elements.ref.onclick(),refresh:()=>elements.refresh.onclick(),
    batchAction:()=>elements['batch-action'].onclick(),
    confirm:value=>{elements['batch-confirm'].value=value;return elements['batch-action'].onclick();},
    choose:(i,checked=true)=>elements.rows.onchange({target:{closest:()=>({dataset:{select:String(i)},checked})}}),
    choosePage:(checked=true)=>elements.head.onchange({target:{id:'select-page',checked}}),
    plan:()=>elements['plan-selected'].onclick(),
    save:cap=>{elements['plan-cap'].value=cap;return elements['save-plan'].onclick();},
    theme:()=>theme,ask:q=>{elements.box.value=q;elements['ask-form'].onsubmit({preventDefault(){}});}};
}
test('initial view loads history only; no fake candidate totals',async()=>{
  const p=await page(),e=p.elements;
  assert.equal(p.calls.length,1);
  assert.equal(p.calls[0].url,'/api/ledgermind/overview');
  assert.match(e.kpi.innerHTML,/JOD 2,970\.22/);
  assert.match(e.rows.innerHTML,/Scan Now to view/);
  assert.doesNotMatch(e.kpi.innerHTML,/JOD 60\.10/);
  assert.equal(p.calls[0].options.headers['X-Local-Chat'],'1');
});
test('scan uses GET only and preserves escaped source values',async()=>{
  const p=await page(),e=p.elements;
  await p.scan();
  assert.equal(p.calls[1].url,'/api/ledgermind/candidates');
  for(const call of p.calls){assert.equal(call.options.method,'GET');assert.equal(call.options.cache,'no-store');}
  assert.match(e.kpi.innerHTML,/JOD 60\.10/);
  assert.match(e.rows.innerHTML,/CF25\/PO3/);
  assert.match(e.rows.innerHTML,/&lt;img/);
  assert.doesNotMatch(e.rows.innerHTML,/<img src=x/);
  assert.doesNotMatch(e.rows.innerHTML,/data-process|data-retry/);
});
test('search filters displayed candidates without changing subtotal; detail drawer is read-only',async()=>{
  const p=await page(),e=p.elements;
  await p.scan();
  p.search('CF25/PO3');
  assert.match(e.rows.innerHTML,/CF25\/PO3/);
  assert.doesNotMatch(e.rows.innerHTML,/CF25\/PO4/);
  assert.match(e.kpi.innerHTML,/JOD 60\.10/);
  p.row(0);
  assert.equal(e.d.open,true);
  assert.match(e.d.innerHTML,/Existing adjustments/);
  assert.match(e.d.innerHTML,/Candidate only/);
  assert.doesNotMatch(e.d.innerHTML,/<img src=x/);
  assert.equal(p.calls.length,2);
});
test('history tabs show saved states and expiry without changing candidates',async()=>{
  const p=await page(),e=p.elements;
  p.tab('operations');
  assert.match(e.rows.innerHTML,/ACC-PINV-2026-00001/);
  assert.match(e.rows.innerHTML,/&lt;img/);
  p.tab('batches');assert.match(e.rows.innerHTML,/Ready \(expired\)/);
  p.tab('notifications');assert.match(e.rows.innerHTML,/Accepted/);
  p.tab('recoveries');assert.match(e.rows.innerHTML,/not initialized/);
  assert.equal(p.calls.length,1);
});
test('refresh and scan failures clear stale results for their own scope',async()=>{
  const p=await page(),e=p.elements;
  await p.scan();
  p.responses['/api/ledgermind/candidates']={code:503,data:{}};
  await p.scan();assert.doesNotMatch(e.kpi.innerHTML,/JOD 60\.10/);
  assert.match(e.rows.innerHTML,/Scan unavailable/);
  assert.match(e.kpi.innerHTML,/JOD 2,970\.22/);
  p.responses['/api/ledgermind/overview']={code:503,data:{}};
  await p.refresh();assert.doesNotMatch(e.kpi.innerHTML,/JOD 2,970\.22/);
  assert.equal(e.notice.hidden,false);
});
test('assistant answers exact local summaries and never calls model or action endpoint',async()=>{
  const p=await page(),e=p.elements;
  e.fab.onclick();
  assert.equal(e.ai.hidden,false);
  p.ask('What is the net potential recovery?');
  assert.match(e.chat.children.at(-1).textContent,/Scan Now/);
  await p.scan();p.ask('What is the net potential recovery?');
  assert.match(e.chat.children.at(-1).textContent,/JOD 60\.10/);
  p.ask('Submit a debit note');assert.match(e.chat.children.at(-1).textContent,/full AI chat/);
  assert.equal(p.calls.length,2);
  e['close-ai'].onclick();assert.equal(e.ai.hidden,true);
});
test('theme toggle persists shared preference',async()=>{
  const p=await page();p.elements.theme.onclick();
  assert.equal(p.root.dataset.theme,'dark');assert.equal(p.theme(),'dark');
  p.elements.theme.onclick();assert.equal(p.root.dataset.theme,'light');
});

test('exact selection dock shows integer-cent total and filtered hidden selections',async()=>{
  const p=await page(),e=p.elements;
  await p.scan();assert.equal(e.dock.hidden,true);
  p.choosePage();assert.equal(e.dock.hidden,false);
  assert.match(e['selection-count'].textContent,/2 POs selected/);
  assert.match(e['selection-total'].textContent,/60\.10/);
  p.search('CF25/PO4');
  assert.match(e['selection-count'].textContent,/1 not in current view/);
  p.choose(0,false);assert.match(e['selection-total'].textContent,/40\.10/);
  p.tab('batches');assert.equal(e.dock.hidden,true);assert.doesNotMatch(e.rows.innerHTML,/data-select/);
  p.tab('candidates');assert.equal(e.dock.hidden,false);
  e['clear-selection'].onclick();assert.equal(e.dock.hidden,true);
  assert.equal(p.calls.length,2);
});
test('review selection and cap, cancel or reject inadequate cap without POST',async()=>{
  const p=await page(),e=p.elements;
  await p.scan();p.choose(0);p.plan();
  assert.match(e.d.innerHTML,/Plan selected POs/);
  assert.match(e.d.innerHTML,/CF25\/PO3/);
  assert.doesNotMatch(e.d.innerHTML,/<img src=x/);
  assert.equal(p.calls.length,2);
  await p.save('40.09');
  assert.match(e['plan-error'].textContent,/below the selected total/);
  await p.save('1000000.01');
  assert.match(e['plan-error'].textContent,/positive JOD cap/);
  assert.equal(p.calls.length,2);
  e['modal-close'].onclick();assert.equal(e.d.open,false);
  assert.equal(e.dock.hidden,false);
});
test('save exact selected POs only after explicit confirmation, refresh history',async()=>{
  const p=await page(),e=p.elements;
  await p.scan();p.choosePage();p.plan();
  p.responses['/api/ledgermind/plans']={code:201,data:{schema_version:1,batch_id:'c'.repeat(32),
    status:'Planned',execution_authorized:false,selected_count:2,max_total_jod:'100.00',
    total_potential_recovery_jod:'60.10',candidates:scanFixture.rows.map(r=>({
      po:r.po,supplier:r.supplier,supplier_action:'existing',amount_jod:r.net_jod}))}};
  await p.save('100');
  const post=p.calls.filter(c=>c.options.method==='POST');
  assert.equal(post.length,1);
  assert.equal(post[0].url,'/api/ledgermind/plans');
  assert.equal(post[0].options.headers['X-Local-Chat'],'1');
  assert.deepEqual(JSON.parse(post[0].options.body),{scan_id:'b'.repeat(32),
    selected_pos:['CF25/PO3','CF25/PO4'],max_total_jod:'100.00'});
  assert.equal(e['view-title'].textContent,'Batches');
  assert.match(e.notice.textContent,/Saved unapproved plan/);
  assert.match(e.notice.textContent,/No debit notes or emails created/);
  assert.equal(e.dock.hidden,true);
  assert.equal(p.calls.at(-1).url,'/api/ledgermind/overview');
});
test('changed evidence or uncertain save clears selection and never replays',async()=>{
  const p=await page(),e=p.elements;
  await p.scan();p.choose(0);p.plan();
  p.responses['/api/ledgermind/plans']={code:409,data:{error:'Selected source evidence changed. Scan again.'}};
  await p.save('100');
  assert.match(e.notice.textContent,/evidence changed/);
  assert.equal(e.d.open,false);assert.equal(e.dock.hidden,true);
  p.plan();assert.equal(e.d.open,false);
  assert.equal(p.calls.filter(c=>c.options.method==='POST').length,1);
});
test('rescan clears previous selection',async()=>{
  const p=await page(),e=p.elements;
  await p.scan();p.choosePage();assert.equal(e.dock.hidden,false);
  await p.scan();assert.equal(e.dock.hidden,true);
  assert.doesNotMatch(e.rows.innerHTML,/ checked/);
});

const reviewBatchId='a'.repeat(32), reviewUrl='/api/ledgermind/batches/'+reviewBatchId;
const detailFixture={schema_version:1,batch_id:reviewBatchId,status:'Planned',expired:false,
  planned_count:2,planned_total_jod:'2970.22',cap_jod:'3000.00',remaining_cap_jod:'29.78',
  candidates:[{po:'CF25/PO1',supplier:'<img src=x onerror=alert(1)>',supplier_id:'SUP-1',supplier_action:'existing',amount_jod:'1857.00',status:'Planned'},
    {po:'CF25/PO2',supplier:'Supplier',supplier_id:'SUP-2',supplier_action:'existing',amount_jod:'1113.22',status:'Planned'}],
  review_allowed:true,missing_supplier_count:0,execution_authorized:false,blocking_reason:null};
const verificationFixture={schema_version:1,batch_id:reviewBatchId,status:'Verified',
  review_id:'d'.repeat(32),expires_in_seconds:900,execution_authorized:false,total_jod:'2970.22',
  max_total_jod:'3000.00',total_company_currency_inr:'386128.60',
  accounting_configuration:{company:'Company',payable:'Payable',adjustment:'Adjustment',cost_center:'Main',item:'Item',rate:'130'},
  candidates:detailFixture.candidates.map(({po,supplier,supplier_id,amount_jod})=>({po,supplier,supplier_id,amount_jod}))};
async function reviewPage(detail=detailFixture){
  const p=await page();
  p.responses[reviewUrl]={code:200,data:detail};
  p.responses[reviewUrl+'/review']={code:200,data:verificationFixture};
  p.responses[reviewUrl+'/approve']={code:201,data:{schema_version:1,batch_id:reviewBatchId,status:'Ready',
    total_jod:'2970.22',execution_authorized:false,expires_in_seconds:900}};
  p.tab('batches');await p.row(0);return p;
}
test('batch detail loads offline projection and escapes supplier names',async()=>{
  const p=await reviewPage(),e=p.elements;
  assert.equal(p.calls.at(-1).url,reviewUrl);
  assert.equal(p.calls.at(-1).options.method,'GET');
  assert.equal(e.d.open,true);
  assert.match(e.d.innerHTML,/CF25\/PO1/);
  assert.match(e.d.innerHTML,/SUP-1/);
  assert.match(e.d.innerHTML,/Verify batch/);
  assert.doesNotMatch(e.d.innerHTML,/<img src=x/);
  assert.equal(p.calls.filter(c=>c.options.method==='POST').length,0);
});
test('missing supplier displays setup blocker and no approval action',async()=>{
  const detail={...detailFixture,review_allowed:false,missing_supplier_count:1,
    blocking_reason:'Supplier setup is required. Create a new plan.',
    candidates:[{...detailFixture.candidates[0],supplier_id:null,supplier_action:'creation_required'},detailFixture.candidates[1]]};
  const p=await reviewPage(detail),e=p.elements;
  assert.match(e.d.innerHTML,/Setup required/);
  assert.match(e.d.innerHTML,/Supplier setup is required/);
  assert.doesNotMatch(e.d.innerHTML,/Verify batch|Prepare approval/);
  assert.equal(p.calls.length,2);
});
test('live verification displays exact configuration and requires explicit batch confirmation',async()=>{
  const p=await reviewPage(),e=p.elements;
  await p.batchAction();
  assert.equal(p.calls.at(-1).url,reviewUrl+'/review');
  assert.deepEqual(JSON.parse(p.calls.at(-1).options.body),{batch_id:reviewBatchId});
  assert.match(e.d.innerHTML,/Verified accounting configuration/);
  assert.match(e.d.innerHTML,/386,128\.60/);
  assert.match(e.d.innerHTML,/130 INR \/ JOD/);
  assert.match(e.d.innerHTML,/Prepare approval/);
  assert.doesNotMatch(e.d.innerHTML,/<img src=x/);
  const count=p.calls.length;
  await p.confirm('wrong');
  assert.equal(p.calls.length,count);
  assert.match(e['review-error'].textContent,/exact batch ID/);
  await p.confirm(reviewBatchId);
  assert.equal(p.calls.at(-2).url,reviewUrl+'/approve');
  assert.deepEqual(JSON.parse(p.calls.at(-2).options.body),{review_id:'d'.repeat(32),confirm:reviewBatchId});
  assert.match(e.d.innerHTML,/Ready · approval expires/);
  assert.match(e.d.innerHTML,/No debit notes or emails created/);
  assert.equal(p.calls.at(-1).url,'/api/ledgermind/overview');
  assert.equal(p.calls.filter(c=>c.options.method==='POST').length,2);
});
test('changed verification facts never offer approval',async()=>{
  const p=await reviewPage(),e=p.elements;
  p.responses[reviewUrl+'/review'].data={...verificationFixture,total_jod:'3001.00'};
  await p.batchAction();
  assert.match(e.d.innerHTML,/Review blocked/);
  assert.doesNotMatch(e.d.innerHTML,/Prepare approval/);
  assert.equal(p.calls.filter(c=>c.options.method==='POST').length,1);
});
test('approval conflict shows uncertainty and does not replay',async()=>{
  const p=await reviewPage(),e=p.elements;
  await p.batchAction();
  p.responses[reviewUrl+'/approve']={code:409,data:{error:'Verification expired, replaced or used. Review again.'}};
  await p.confirm(reviewBatchId);
  assert.match(e.d.innerHTML,/Approval not confirmed/);
  assert.match(e.d.innerHTML,/No automatic retry/);
  assert.doesNotMatch(e.d.innerHTML,/Prepare approval/);
  assert.equal(p.calls.filter(c=>c.url.endsWith('/approve')).length,1);
});
test('completed batch detail never offers review',async()=>{
  const p=await reviewPage({...detailFixture,status:'Completed',review_allowed:false,
    blocking_reason:'Batch is empty or already attempted. Review is unavailable.'});
  assert.match(p.elements.d.innerHTML,/Completed/);
  assert.doesNotMatch(p.elements.d.innerHTML,/Verify batch|Prepare approval/);
  assert.equal(p.calls.length,2);
});
const executionId='e'.repeat(32);
const completedFixture={...detailFixture,status:'Completed',review_allowed:false,execution_available:false,
  recorded_submitted_count:2,recorded_submitted_total_jod:'2970.22',
  candidates:detailFixture.candidates.map((item,i)=>({...item,status:'Submitted',reference:'ACC-PINV-2026-0000'+(i+1)}))};
async function executionPage(){
  const p=await reviewPage();
  p.responses[reviewUrl+'/approve'].data={...p.responses[reviewUrl+'/approve'].data,execution_available:true,execution_id:executionId};
  p.responses[reviewUrl+'/execute']={code:200,data:completedFixture};
  await p.batchAction();await p.confirm(reviewBatchId);
  return p;
}
test('dedicated approval prepares separate submission confirmation, never posts automatically',async()=>{
  const p=await executionPage(),e=p.elements;
  assert.match(e.d.innerHTML,/Review execution/);
  assert.equal(p.calls.filter(c=>c.url.endsWith('/execute')).length,0);
  await p.batchAction();
  assert.match(e.d.innerHTML,/Submit debit notes/);
  assert.match(e.d.innerHTML,/stop all other chat/i);
  e['execute-ack'].checked=false;
  await p.confirm(reviewBatchId);
  assert.equal(p.calls.filter(c=>c.url.endsWith('/execute')).length,0);
  e['execute-ack'].checked=true;
  await p.confirm('wrong');
  assert.equal(p.calls.filter(c=>c.url.endsWith('/execute')).length,0);
  await p.confirm(reviewBatchId);
  assert.deepEqual(JSON.parse(p.calls.find(c=>c.url.endsWith('/execute')).options.body),
    {confirm:reviewBatchId,execution_id:executionId,workers_stopped:true,authorize_submission:true});
  assert.match(e.d.innerHTML,/Batch Completed/);
  assert.match(e.d.innerHTML,/ACC-PINV-2026-00001/);
  assert.match(e.d.innerHTML,/No email sent/);
  assert.equal(p.calls.filter(c=>c.url.endsWith('/execute')).length,1);
});
test('execution failure does not replay or offer another execution',async()=>{
  const p=await executionPage(),e=p.elements;
  p.responses[reviewUrl+'/execute']={code:503,data:{error:'Execution outcome could not be confirmed.'}};
  await p.batchAction();e['execute-ack'].checked=true;await p.confirm(reviewBatchId);
  assert.match(e.d.innerHTML,/Execution not confirmed/);
  assert.match(e.d.innerHTML,/Do not replay/);
  assert.doesNotMatch(e.d.innerHTML,/Submit debit notes/);
  assert.equal(p.calls.filter(c=>c.url.endsWith('/execute')).length,1);
});
test('Ready from another session offers verification, not execution',async()=>{
  const p=await reviewPage({...detailFixture,status:'Ready',execution_available:false});
  assert.match(p.elements.d.innerHTML,/Verify batch/);
  assert.doesNotMatch(p.elements.d.innerHTML,/Review execution|Submit debit notes/);
});
