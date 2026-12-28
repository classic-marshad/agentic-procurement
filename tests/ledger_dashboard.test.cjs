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
const scanFixture={schema_version:1,state:'available',limit:20,scanned_rows:3,rows:[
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
  elements['modal-close']=new Element();
  const root=new Element(),calls=[],responses={
    '/api/ledgermind/overview':{code:200,data:fixture},
    '/api/ledgermind/candidates':{code:200,data:scanFixture}
  };
  let theme='light';
  const context={
    document:{getElementById:id=>elements[id],documentElement:root,createElement:()=>new Element(),querySelectorAll:()=>[]},
    localStorage:{getItem:()=>theme,setItem:(_,v)=>{theme=v;}},
    fetch:async(url,options)=>{calls.push({url,options});const response=responses[url];return {ok:response?.code===200,json:async()=>response.data};},
    AbortController,setTimeout,clearTimeout
  };
  vm.runInNewContext(script,context);
  await new Promise(r=>setImmediate(r));
  const event=(key,value)=>({target:{closest:()=>({dataset:{[key]:value}})}});
  return {elements,root,calls,responses,tab:key=>elements.views.onclick(event('view',key)),
    filter:key=>elements.seg.onclick(event('filter',key)),search:value=>{elements.q.value=value;elements.q.oninput();},
    row:i=>elements.rows.onclick(event('info',String(i))),scan:()=>elements.ref.onclick(),refresh:()=>elements.refresh.onclick(),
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
