/* =====================================================================
   Procurement AI — chat.js
   Your original backend logic (/chat, /chat/progress, /mode, approvals,
   email preview, markdown renderer) is unchanged. Only the UI layer is new:
   robot states, agent panel, run card, sticky approval bar.
   ===================================================================== */

/* ---------- UI layer (robot, panel, theme, approval bar) ---------- */
const UI=(()=>{
  const q=s=>document.querySelector(s), qa=s=>[...document.querySelectorAll(s)]
  const ROBOT=`<svg class="robot" viewBox="0 0 120 130" role="img" aria-label="Agent robot">
<ellipse class="shadow" cx="60" cy="124" rx="26" ry="4"/>
<g class="ring"><circle cx="60" cy="68" r="56" fill="none" stroke="url(#gRing)" stroke-width="2" stroke-dasharray="5 11" stroke-linecap="round"/></g>
<g class="dots"><circle cx="92" cy="20" r="2.6"/><circle cx="101" cy="20" r="2.6"/><circle cx="110" cy="20" r="2.6"/></g>
<g class="float">
 <line class="stem" x1="60" y1="31" x2="60" y2="16"/><circle class="ball" cx="60" cy="11" r="5"/>
 <rect class="ear" x="10" y="52" width="10" height="24" rx="5"/><rect class="ear" x="100" y="52" width="10" height="24" rx="5"/>
 <rect class="head" x="18" y="30" width="84" height="66" rx="27"/>
 <rect class="screen" x="28" y="40" width="64" height="46" rx="19"/>
 <g class="look">
  <g class="eyes"><rect class="eye" x="41" y="53" width="11" height="17" rx="5.5"/><rect class="eye" x="68" y="53" width="11" height="17" rx="5.5"/></g>
  <g class="happy"><path d="M40 66q6.5-10 13 0"/><path d="M67 66q6.5-10 13 0"/></g>
  <g class="xx"><path d="M41 55l11 14M52 55 41 69"/><path d="M68 55l11 14M79 55 68 69"/></g>
  <path class="mouth" d="M52 77q8 5 16 0"/>
 </g>
 <rect class="body" x="37" y="99" width="46" height="19" rx="9.5"/><circle class="chest" cx="60" cy="108.5" r="3"/>
</g></svg>`
  const LABEL={idle:['Ready','Waiting for your request'],thinking:['Thinking…','Understanding your request'],
    working:['Agent working','Checking connected sources'],waiting:['Needs your approval','Nothing happens until you decide'],
    success:['Done','Task completed safely'],error:['Something failed','Check the details and retry'],
    listening:['Listening…','Auto-stops after 5s of silence']}
  qa('[data-robot]').forEach(e=>e.innerHTML=ROBOT)
  const live=new Set([q('#bigBot'),q('#heroBot')].filter(Boolean))
  function setState(s,sub){
    live.forEach(el=>{el.dataset.state=s;if(s!=='idle')el.querySelector('.look')?.removeAttribute('transform')})
    const l=q('#stl'),t=q('#sts')
    if(l)l.textContent=LABEL[s][0]
    if(t)t.textContent=sub||LABEL[s][1]
  }
  function avatar(state='idle'){
    const s=document.createElement('span')
    s.className='rw avatar';s.dataset.state=state;s.innerHTML=ROBOT
    return s
  }
  /* renders a list of step strings into <ul class="steps"> or <ul class="tl"> */
  function steps(ul,list,done=false){
    if(!ul)return
    const timeline=ul.classList.contains('tl')
    ul.replaceChildren()
    list.forEach((text,i)=>{
      const li=document.createElement('li'),d=document.createElement('span'),t=document.createElement('span')
      d.className='d';t.className='t';t.textContent=activityText(text)
      if(!done && i===list.length-1)li.className='cur'
      else if(!timeline)d.textContent='✓'
      li.append(d,t);ul.append(li)
    })
  }
  function resetPanel(){const tl=q('#tl');if(tl)tl.innerHTML='<li class="empty">No activity yet</li>'}
  /* sticky approval bar above the composer */
  const bar=q('#abar'),yes=q('#abarYes'),no=q('#abarNo')
  function showBar(text,yesLabel,noLabel,onYes,onNo){
    if(!bar)return
    q('#abarText').textContent=text;yes.textContent=yesLabel;no.textContent=noLabel
    yes.onclick=onYes;no.onclick=onNo;bar.classList.add('show')
  }
  function hideBar(){if(!bar)return;bar.classList.remove('show');yes.onclick=no.onclick=null}
  /* eyes follow the cursor while idle */
  addEventListener('pointermove',e=>{
    qa('.rw[data-state=idle]:not(.avatar) .look').forEach(l=>{
      const r=l.closest('svg').getBoundingClientRect()
      const dx=(e.clientX-(r.left+r.width/2))/innerWidth,dy=(e.clientY-(r.top+r.height/2))/innerHeight
      l.setAttribute('transform',`translate(${(dx*14).toFixed(1)} ${(dy*8).toFixed(1)})`)
    })
  })
  /* theme + panel toggle */
  const root=document.documentElement
  let saved;try{saved=localStorage.getItem('theme')}catch{}
  root.dataset.theme=saved||'light'
  q('#theme')?.addEventListener('click',()=>{
    root.dataset.theme=root.dataset.theme==='dark'?'light':'dark'
    try{localStorage.setItem('theme',root.dataset.theme)}catch{}
  })
  const agentPanel=q('.panel'),panelButton=q('#ptoggle'),appShell=q('#app')
  const smallScreen=matchMedia('(max-width:820px)')
  const closeAgentPanel=agentPanel?document.createElement('button'):null
  if(closeAgentPanel){
    closeAgentPanel.type='button'
    closeAgentPanel.className='agent-panel-close'
    closeAgentPanel.textContent='×'
    closeAgentPanel.setAttribute('aria-label','Close agent panel')
    agentPanel.prepend(closeAgentPanel)
  }
  function panelOpen(){return appShell?(smallScreen.matches?appShell.classList.contains('panel-open'):!appShell.classList.contains('nopanel')):false}
  function setPanelOpen(open){
    if(!appShell || !agentPanel || !panelButton)return
    const chatPane=q('.chat-pane')
    if(smallScreen.matches){
      appShell.classList.toggle('panel-open',open)
      appShell.classList.remove('nopanel')
      if(chatPane)chatPane.inert=open
    }else{
      appShell.classList.toggle('nopanel',!open)
      appShell.classList.remove('panel-open')
      if(chatPane)chatPane.inert=false
    }
    agentPanel.inert=!open
    panelButton.setAttribute('aria-expanded',String(open))
    panelButton.setAttribute('aria-label',open?'Hide agent panel':'Show agent panel')
    panelButton.title=open?'Hide agent panel':'Show agent panel'
  }
  setPanelOpen(!smallScreen.matches)
  panelButton?.addEventListener('click',()=>{
    if(smallScreen.matches && !panelOpen() && typeof closeSidebar==='function')closeSidebar()
    setPanelOpen(!panelOpen())
    if(smallScreen.matches && panelOpen())closeAgentPanel?.focus()
  })
  closeAgentPanel?.addEventListener('click',()=>{setPanelOpen(false);panelButton.focus()})
  smallScreen.addEventListener?.('change',()=>setPanelOpen(!smallScreen.matches))
  addEventListener('pointerdown',e=>{
    if(smallScreen.matches && panelOpen() && !agentPanel.contains(e.target) && !panelButton.contains(e.target))setPanelOpen(false)
  })
  addEventListener('keydown',e=>{
    if(e.key==='Escape' && smallScreen.matches && panelOpen()){setPanelOpen(false);panelButton.focus()}
  })
  function openAgentPanel(){if(!smallScreen.matches)setPanelOpen(true)}
  /* sidebar toggle — only if history.js does not already own it */
  addEventListener('DOMContentLoaded',()=>{
    if(typeof closeSidebar==='function')return
    q('#menu')?.addEventListener('click',()=>{
      innerWidth<=820?document.body.classList.toggle('sidebar-open'):document.body.classList.toggle('sidebar-collapsed')
    })
    q('#scrim')?.addEventListener('click',()=>document.body.classList.remove('sidebar-open'))
  })
  return {ROBOT,live,setState,avatar,steps,resetPanel,showBar,hideBar,openAgentPanel}
})()

/* ---------- original app logic ---------- */
const form=document.querySelector('form'), input=form.querySelector('textarea')
const messages=document.querySelector('#messages'), main=document.querySelector('#feed')
let busy=false, pendingId=null
let thread
const sendButton=form.querySelector('.primary'), jump=document.querySelector('#jumpLatest')
const voice=typeof setupVoice==='function'?setupVoice(input,sendButton):
  {listening:false,dictated:false,configure(){},reset(){},notice(m){const s=document.querySelector('#voiceStatus');if(s)s.textContent=m}}
const modeLabel=document.querySelector('#modeLabel')
if(modeLabel)fetch('/mode').then(res=>res.json()).then(data=>{
  modeLabel.textContent=data.transcription?'':'Keyword mode'
  modeLabel.title=data.mode
  const modelStatus=document.querySelector('#modelStatus')
  if(modelStatus)modelStatus.textContent=data.transcription?'configured':'not configured'
  document.querySelector('.status-dot')?.classList.toggle('offline',!data.transcription)
  voice.configure(data.transcription)
}).catch(()=>{
  modeLabel.textContent='Connection unavailable'
  const modelStatus=document.querySelector('#modelStatus')
  if(modelStatus)modelStatus.textContent='unavailable'
  document.querySelector('.status-dot')?.classList.add('offline')
})
const nearBottom=()=>main && main.scrollHeight-main.scrollTop-main.clientHeight<130
const updateJump=()=>{if(jump)jump.hidden=nearBottom() || !document.body.classList.contains('chatting')}
if(main?.addEventListener)main.addEventListener('scroll',updateJump,{passive:true})
if(jump)jump.onclick=()=>main.scrollTo({top:main.scrollHeight,behavior:'smooth'})
function syncSubmit(){sendButton.disabled=busy || voice.listening || !input.value.trim()}
const autosize=()=>{input.style.height='auto';input.style.height=Math.min(input.scrollHeight,150)+'px'}
input.addEventListener?.('input',()=>{autosize();syncSubmit()})
input.addEventListener?.('keydown',e=>{
  if(e.key==='Enter' && !e.shiftKey && !e.isComposing && !e.defaultPrevented){e.preventDefault();form.requestSubmit()}
})
/* voice.js toggles aria-pressed on the mic button: mirror it on the robot */
const micButton=form.querySelector('.mic-button')
if(micButton && window.MutationObserver)new MutationObserver(()=>{
  if(!busy)UI.setState(micButton.getAttribute('aria-pressed')==='true'?'listening':'idle')
}).observe(micButton,{attributes:true,attributeFilter:['aria-pressed']})
function setChatTitle(value){const title=document.querySelector('#chatTitle');if(title)title.textContent=value || 'New conversation'}
function add(parent,tag,text='',cls=''){
  const el=document.createElement(tag)
  el.textContent=text
  el.className=cls
  parent.append(el)
  return el
}
function businessText(value){
  return String(value ?? '')
    .replace(/```[\s\S]*?```/g,'The request was checked against the available purchasing records.')
    .replace(/\b(?:dbw_[\w]+\.)?platinum\.[\w.]+\b/gi,'purchasing records')
    .replace(/\bvw_[\w]+\b/gi,'purchasing records')
    .replace(/\b(?:openai\/)?gpt-oss-\d+b\b/gi,'AI assistant')
    .replace(/\bGroq\b/gi,'AI assistant')
    .replace(/\bDatabricks\b/gi,'purchasing records')
    .replace(/\bERPNext\b/gi,'purchase system')
    .replace(/\b(?:standalone )?POC debit note draft\b/gi,'debit note draft')
    .replace(/\b(?:standalone )?POC draft\b/gi,'debit note draft')
    .replace(/\bPOC\b(?![-/])/gi,'demonstration')
    .replace(/\b(?:query_dataset|list_invoices|list_purchase_orders|create_debit_note)\b/gi,'record lookup')
    .replace(/\b(?:ConnectionError|ServerOperationError|ModelError|HTTP \d{3})\b/gi,'service issue')
    .replace(/\b(?:[a-z][a-z0-9]*_){2,}[a-z0-9]+\b/gi,'record field')
}
function activityText(value){
  const step=String(value ?? '')
  if(/connecting to the local agent/i.test(step))return 'Starting your request'
  if(/choosing the next procurement step/i.test(step))return 'Understanding your request'
  if(/asking Groq|choose tools|compose an answer/i.test(step))return 'Preparing your answer'
  return businessText(step)
}
const OVERBILLING_COLUMNS=['po_number','supplier_name','buyer_name','po_total_qty',
  'po_total_value_JOD','invoice_value_JOD','AP_Value_JOD','paid_value_JOD',
  'overbilled_JOD','debit_note_already_raised_JOD','net_potential_recovery_JOD',
  'balance_payable_JOD']
function businessColumn(value){
  const label=String(value ?? '')
  if(OVERBILLING_COLUMNS.includes(label))return label
  if(/^vw_|^dbw_/i.test(label))return 'Purchasing record'
  return businessText(label.replaceAll('_',' '))
}
const pdfDialog=document.querySelector('#pdfPreview')
const pdfFrame=document.querySelector('#pdfFrame')
let pdfUrl=null
function releasePdf(){
  if(pdfFrame)pdfFrame.removeAttribute('src')
  if(pdfUrl){URL.revokeObjectURL(pdfUrl);pdfUrl=null}
}
if(pdfDialog){
  pdfDialog.addEventListener('close',releasePdf)
  document.querySelector('#closePdfPreview').onclick=()=>pdfDialog.close()
}
async function viewPdfAttachment(token,button){
  button.disabled=true
  try{
    const res=await fetch('/email-attachment/'+encodeURIComponent(token)+
      '?thread='+encodeURIComponent(thread),{headers:{'X-Local-Chat':'1'},cache:'no-store'})
    if(!res.ok)throw Error('PDF request failed')
    const pdf=await res.blob()
    if(pdf.type!=='application/pdf' || !pdfDialog || !pdfFrame)throw Error('PDF viewer unavailable')
    releasePdf()
    pdfUrl=URL.createObjectURL(pdf)
    pdfFrame.src=pdfUrl
    pdfDialog.showModal()
  }catch{
    if(!pdfDialog?.open)releasePdf()
    button.textContent='PDF unavailable · review the draft again'
  }finally{button.disabled=false}
}
async function copyText(value,button,label){
  try{
    if(navigator.clipboard?.writeText)await navigator.clipboard.writeText(value)
    else{
      const temporary=document.createElement('textarea')
      temporary.value=value
      temporary.style.position='fixed'
      temporary.style.opacity='0'
      document.body.append(temporary)
      temporary.select()
      let copied=false
      try{copied=document.execCommand('copy')}finally{temporary.remove()}
      if(!copied)throw Error('Clipboard unavailable')
    }
    button.textContent='Copied'
    setTimeout(()=>button.textContent=label,1800)
  }catch{button.textContent='Copy unavailable'}
}
// Model output is untrusted. Only create known elements and text nodes.
function inline(parent,text){
  const marks=/(\[[^\]\n]+\]\(https?:\/\/[^\s)]+\)|\*\*[^*\n]+\*\*|\*[^*\n]+\*|`[^`\n]+`)/g
  let cursor=0,match
  while((match=marks.exec(text))){
    if(match.index>cursor)parent.append(text.slice(cursor,match.index))
    const part=match[0]
    if(part.startsWith('**'))add(parent,'strong',part.slice(2,-2))
    else if(part.startsWith('*'))add(parent,'em',part.slice(1,-1))
    else if(part.startsWith('`'))add(parent,'code',part.slice(1,-1))
    else{
      const link=part.match(/^\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)$/)
      const anchor=add(parent,'a',link[1])
      anchor.href=link[2]
      anchor.target='_blank'
      anchor.rel='noopener noreferrer'
    }
    cursor=marks.lastIndex
  }
  if(cursor<text.length)parent.append(text.slice(cursor))
}
function renderAnswer(parent,text,skipTables=false){
  const root=add(parent,'div','','answer')
  const lines=text.split(/\r?\n/)
  const cells=line=>line.trim().replace(/^\||\|$/g,'').split('|').map(s=>s.trim())
  let list
  for(let i=0;i<lines.length;i++){
    const line=lines[i].trim()
    const item=line.match(/^([-*+]|\d+[.)])\s+(.+)/)
    if(item){
      const tag=/^\d/.test(item[1])?'ol':'ul'
      if(list?.localName!==tag)list=add(root,tag)
      inline(add(list,'li'),item[2])
      continue
    }
    list=null
    if(!line)continue
    if(line.startsWith('```')){
      const language=line.slice(3).trim().slice(0,24)
      const code=[]
      while(++i<lines.length && !lines[i].trim().startsWith('```'))code.push(lines[i])
      const head=add(root,'div','','code-head')
      add(head,'span',language || 'Code')
      const copy=add(head,'button','Copy code')
      copy.type='button'
      copy.onclick=()=>copyText(code.join('\n'),copy,'Copy code')
      add(add(root,'pre'),'code',code.join('\n'))
    }else if(line.includes('|') && lines[i+1]?.includes('|') && cells(lines[i+1]).every(v=>/^:?-{3,}:?$/.test(v))){
      const table=skipTables?null:add(add(root,'div','','grid'),'table')
      const row=(s,tag)=>{
        if(!table)return
        const tr=add(table,'tr')
        for(const cell of cells(s))inline(add(tr,tag),cell)
      }
      row(line,'th')
      i++
      while(lines[i+1]?.includes('|'))row(lines[++i],'td')
    }else if(/^#{1,6}\s/.test(line)){
      inline(add(root,line.startsWith('###')?'h3':'h2'),line.replace(/^#+\s+/,''))
    }else if(/^>\s?/.test(line)){
      inline(add(root,'blockquote'),line.replace(/^>\s?/,''))
    }else if(/^(?:-{3,}|\*{3,})$/.test(line)){
      add(root,'hr')
    }else inline(add(root,'p'),line)
  }
}
function renderReview(parent,review){
  const card=add(parent,'div','','card ask review-card')
  const head=add(card,'div','','ch')
  add(head,'h3','Review debit note draft')
  add(head,'span','Approval required','chip warn')
  add(head,'span','Unposted draft','chip info')
  const facts=add(card,'dl','','kv')
  for(const [label,value] of [
    ['Purchase order',review.po],['Supplier',review.supplier],
    ['Overbilled',review.overbilled],['Prior adjustments',review.prior_adjustments],
    ['Proposed recovery',review.recovery]
  ]){
    add(facts,'dt',label)
    add(facts,'dd',value,label==='Proposed recovery'?'big':'')
  }
  add(card,'p',businessText(review.supplier_action),'review-supplier')
  const setup=add(card,'details','','review-setup')
  add(setup,'summary','Draft details')
  const list=add(setup,'ul')
  for(const detail of [
    'Company: '+review.company,
    'Accounting item: '+review.demo_item,
    'Illustrative conversion: '+review.conversion_rate,
    'No linked purchase order or invoice in the purchase system. This draft has not been posted, and no email has been sent.'
  ])add(list,'li',detail)
}
function renderEmailResult(parent,result){
  const card=add(parent,'div','','card ok email-result')
  const head=add(card,'div','','ch')
  add(head,'h3','Email request accepted')
  add(head,'span','Accepted by Microsoft','chip ok')
  add(card,'p','Microsoft accepted the email request.')
  add(card,'p','Delivery unverified')
  const details=add(card,'details')
  add(details,'summary','Message details')
  add(details,'p','Inbox delivery is not confirmed. Check the recipient mailbox before sending again to avoid a duplicate.')
  const facts=add(details,'dl','','kv')
  for(const [label,value] of [
    ['Recipient',result.recipient],['Accepted',result.submitted_utc],
    ['Subject',result.subject],['Debit note',result.draft_ref],
    ['Attachment',result.attachment]
  ])if(value){add(facts,'dt',label);add(facts,'dd',value)}
}
function renderDraftCreated(parent,draft){
  const card=add(parent,'div','','card ok draft-created')
  const head=add(card,'div','','ch')
  add(head,'h3','Debit note draft created')
  add(head,'span','Unposted','chip ok')
  const facts=add(card,'dl','','kv')
  for(const [label,value] of [
    ['Draft',draft.reference],['Purchase order',draft.po],
    ['Supplier',draft.supplier],['Potential recovery',draft.amount]
  ]){add(facts,'dt',label);add(facts,'dd',value)}
  add(card,'p','The draft is saved in the purchase system. No email has been sent.')
  add(card,'p','Would you like me to prepare an editable email for review?')
}
/* run card: activity title + progress bar + live steps */
function working(box){
  const status=add(box,'div','','run')
  status.setAttribute('role','status')
  status.setAttribute('aria-live','polite')
  const head=add(status,'div','','run-h')
  add(head,'span','Working on your request','shim')
  add(add(status,'div','','bar'),'i').setAttribute('aria-hidden','true')
  const steps=add(status,'ul','','steps')
  UI.steps(steps,['Starting your request'])
  return steps
}
function watchProgress(requestId,steps){
  let stopped=false,timer,seen=[]
  const started=performance.now()
  async function read(){
    try{
      const response=await fetch('/chat/progress/'+requestId,{headers:{'X-Local-Chat':'1'},cache:'no-store'})
      if(response.ok){
        const data=await response.json()
        if(!stopped && Array.isArray(data.steps) && data.steps.length){
          seen=data.steps.slice(-5)
          UI.steps(steps,seen)
          UI.steps(document.querySelector('#tl'),seen)
          UI.setState('working',activityText(seen.at(-1))+' · '+((performance.now()-started)/1000).toFixed(0)+'s')
          if(nearBottom())main.scrollTop=main.scrollHeight
        }
      }
    }catch{}
  }
  async function poll(){
    if(stopped)return
    await read()
    if(!stopped)timer=setTimeout(poll,900)
  }
  timer=setTimeout(poll,300)
  const stop=()=>{stopped=true;clearTimeout(timer)}
  stop.list=()=>seen
  stop.capture=read
  return stop
}
function settle(r,unsure){
  if(r.id || r.email_id){UI.setState('waiting');return}
  if(r.error){UI.setState('error');return}
  if(unsure){UI.setState('idle','Limited information · please check the purchase record');return}
  UI.setState('success')
  setTimeout(()=>{if(!busy)UI.setState('idle')},2400)
}
function currentOverbillingColumns(r){
  if(r.columns?.length===18 && r.columns[0]==='PO' &&
     r.columns[1]==='Net potential JOD' && r.columns[5]==='PO value (source)'){
    const positions=[0,2,3,4,6,9,13,14,15,16,1,17]
    return {...r,columns:OVERBILLING_COLUMNS,
      rows:r.rows?.map(row=>positions.map(i=>row[i]))}
  }
  if(r.columns?.length===12 && r.columns[0]==='PO' &&
     r.columns[1]==='Supplier' && r.columns[10]==='Net potential JOD'){
    return {...r,columns:OVERBILLING_COLUMNS}
  }
  return r
}
function show(box,r,archived=false,trace=null){
  r=currentOverbillingColumns(r)
  // history.js may hand us an old-style <article>; turn it into the new message layout
  if(box.tagName==='ARTICLE'){
    box.className='m-agent'
    box.replaceChildren()
    box.append(UI.avatar())
    box=add(box,'div','','body')
  }
  box.replaceChildren()
  const unsure=r.error || r.uncertain || r.rows?.length===0 && r.tool!=='draft_totals'
  box.closest('.m-agent')?.classList.toggle('uncertain',Boolean(unsure))
  const who=add(box,'div','','who')
  add(who,'b','Agent')
  const meta=[r.error?'Request interrupted':unsure?'Limited information':'',
              r.elapsed?r.elapsed+' s':''].filter(Boolean)
  add(who,'small',meta.join(' · '))
  if(trace?.length>1){
    const t=add(box,'details','','trace')
    if(r.error)t.classList.add('failed')
    add(t,'summary',r.error?'Request stopped after '+trace.length+' steps':'✓ Completed '+trace.length+' steps')
    const ul=add(t,'ul')
    trace.forEach(s=>add(ul,'li',activityText(s)))
  }
  if(r.draft_created)renderDraftCreated(box,r.draft_created)
  else if(r.review?.kind==='poc_draft')renderReview(box,r.review)
  else if(r.email_result?.status==='accepted' || r.email_result?.status==='submitted')renderEmailResult(box,r.email_result)
  else if(r.summary){
    renderAnswer(box,businessText(r.summary),Boolean(r.rows?.length))
    const evidence=add(box,'details','','ev')
    add(evidence,'summary','How this was assessed')
    add(evidence,'p',businessText(r.text))
  }else if(r.ai)renderAnswer(box,businessText(r.text))
  else add(box,'p',businessText(r.text),'lead')
  if(r.warning)add(box,'p',businessText(r.warning),'note')
  if(r.rows?.length){
    const table=add(add(box,'div','','grid'),'table')
    const head=add(table,'tr')
    r.columns.forEach(c=>{
      const cell=add(head,'th',businessColumn(c))
      if(OVERBILLING_COLUMNS.includes(c))cell.classList.add('field-name')
    })
    for(const row of r.rows){
      const tr=add(table,'tr')
      row.forEach((value,i)=>{
        if(i===0 && r.selectable){
          const cell=add(tr,'td')
          const review=add(cell,'button',value,'mini')
          review.type='button'
          review.onclick=()=>send({question:'Review '+value},'Review '+value)
          const actions=add(cell,'div','','cell-actions')
          const link=r.drafts?.[value]
          if(link && /^https?:\/\//i.test(link)){
            const open=add(actions,'a','Open purchase record','mini')
            open.href=link
            open.target='_blank'
            open.rel='noopener noreferrer'
          }else if(r.poc && !archived){
            const draft=add(actions,'button','Create debit note','mini pri')
            draft.type='button'
            draft.onclick=()=>send({question:'Review POC draft '+value},'Review debit note draft for '+value)
          }
          if(/^(CF25|ACC-PINV-|MAT-PRE-)/i.test(value)){
            const match=add(actions,'button',value.startsWith('CF25')?'Check linked records':'Check purchase details','mini')
            match.type='button'
            match.onclick=()=>send({question:'Show corresponding data for '+value},match.textContent+' · '+value)
          }
        }else add(tr,'td',businessText(value))
      })
    }
  }
  if(r.next_page){
    const next=add(box,'button','Next cases ›','btn')
    next.type='button'
    next.onclick=()=>send({question:'Show top PO cases page '+r.next_page},'PO cases · page '+r.next_page)
  }
  if(r.link && /^https?:\/\//i.test(r.link)){
    const a=add(box,'a','Open purchase record ↗','btn')
    a.href=r.link
    a.target='_blank'
    a.rel='noopener noreferrer'
  }
  if(r.prepare && !archived){
    const btn=add(box,'button','Create a debit note','btn pri')
    btn.type='button'
    btn.onclick=()=>send({question:'Create a debit note for '+r.prepare},'Create a debit note for '+r.prepare)
  }
  if(r.email_offer && r.draft_ref && !archived){
    const prepare=add(box,'button','Prepare supplier email draft','btn pri')
    prepare.type='button'
    prepare.onclick=()=>send({question:'Prepare supplier email for '+r.draft_ref},
      'Prepare supplier email for '+r.draft_ref)
    const later=add(box,'button','Not now','btn ghost')
    later.type='button'
    later.onclick=()=>{
      prepare.remove()
      later.remove()
      add(box,'small','Email draft skipped. You can request it later using the debit note number.')
    }
  }
  if(r.preview){
    const preview=add(box,'details','','preview')
    preview.open=true
    add(preview,'summary','Supplier email preview · internal test only')
    const mail=add(preview,'div','','mail')
    const to=add(mail,'div','','row')
    add(to,'span','To')
    add(to,'b',r.preview.address || 'Sending disabled')
    let subjectInput,bodyInput
    if(r.email_id && !archived){
      const subjectLabel=add(mail,'label','Subject','mail-label')
      subjectInput=add(subjectLabel,'input','','mail-input')
      subjectInput.type='text'
      subjectInput.value=r.preview.subject
      subjectInput.maxLength=180
      const bodyLabel=add(mail,'label','Message','mail-label')
      bodyInput=add(bodyLabel,'textarea','','mail-body')
      bodyInput.value=r.preview.body
      bodyInput.maxLength=3000
      if(r.draft_ref){
        const improve=add(preview,'button','Improve wording with AI','mini')
        improve.type='button'
        const undo=add(preview,'button','Undo AI change','mini')
        undo.type='button'
        undo.hidden=true
        const feedback=add(preview,'small','Review any AI changes before sending.')
        let beforeAi=''
        undo.onclick=()=>{
          bodyInput.value=beforeAi
          undo.hidden=true
          feedback.textContent='Previous wording restored. Nothing has been sent.'
        }
        improve.onclick=async()=>{
          improve.disabled=true
          feedback.textContent='Improving wording...'
          try{
            const current=bodyInput.value
            const res=await fetch('/email-improve',{method:'POST',
              headers:{'Content-Type':'application/json','X-Local-Chat':'1'},
              body:JSON.stringify({thread,email_id:r.email_id,subject:subjectInput.value,body:bodyInput.value})})
            const data=await res.json()
            if(!res.ok)throw Error(data.error || 'Could not improve this email')
            if(data.body!==current){
              beforeAi=current
              bodyInput.value=data.body
              undo.hidden=false
              feedback.textContent='AI improved the wording. Review it before sending, or undo the change.'
            }else feedback.textContent='AI found no wording changes to suggest. You can still edit the message.'
          }catch(error){feedback.textContent=error.message || 'Could not improve this email. Your edits are unchanged.'}
          finally{improve.disabled=false}
        }
      }
    }else{
      const subject=add(mail,'div','','row')
      add(subject,'span','Subject')
      add(subject,'b',r.preview.subject)
      add(mail,'p',r.preview.body)
    }
    if(r.preview.attachment)add(preview,'p','PDF attachment · '+r.preview.attachment)
    if(r.preview.address && !r.email_id){
      const compose=add(preview,'a','Open in email app ↗')
      const {address,subject,body}=r.preview
      compose.href='mailto:'+encodeURIComponent(address).replace('%40','@')+
        '?subject='+encodeURIComponent(subject)+'&body='+encodeURIComponent(body.replace(/\n/g,'\r\n'))
      add(preview,'small',' Review the recipient and press Send in your email app.')
    }
    if(r.email_id && !archived){
      if(r.preview.attachment){
        const file=add(preview,'button','View PDF attachment','mini')
        file.type='button'
        file.onclick=()=>viewPdfAttachment(r.email_id,file)
      }
      if(r.mail_provider==='Outlook')add(preview,'small','Microsoft may ask you to sign in with the test address. Only that mailbox will receive the message.')
      UI.showBar('Send the mail? Nothing goes to the supplier.',
        'Send mail','Discard mail',
        ()=>send({decision:'approve',email_id:r.email_id,
          subject:subjectInput.value,body:bodyInput.value},'Send mail'),
        ()=>send({decision:'reject',email_id:r.email_id},'Discard mail'))
    }
  }
  if(r.id && !archived){
    pendingId=r.id
    UI.showBar('Approve or reject this draft?','Approve draft','Reject',
      ()=>send({decision:'approve',id:r.id},'Approve draft'),
      ()=>send({decision:'reject',id:r.id},'Reject'))
  }
  if(!archived)settle(r,unsure)
}
async function send(body,label){
  if(busy || voice.listening)return
  busy=true
  document.body.classList.add('chatting')
  const start=performance.now()
  thread ||= crypto.randomUUID()
  body.thread=thread
  body.request_id=crypto.randomUUID()
  sendButton.disabled=true
  voice.reset(true)
  pendingId=null
  UI.hideBar()
  document.querySelectorAll('.acts button').forEach(b=>b.disabled=true)
  input.value=''
  input.style.height=''
  add(messages,'p',label,'m-user')
  const row=add(messages,'div','','m-agent')
  const avatar=UI.avatar('thinking')
  row.append(avatar)
  const box=add(row,'div','','body')
  UI.live.add(avatar)
  UI.setState('thinking')
  UI.resetPanel()
  if(body.reset)UI.openAgentPanel()
  const stopProgress=watchProgress(body.request_id,working(box))
  main.scrollTop=main.scrollHeight
  if(body.question && !body.reset && document.querySelector('#chatTitle')?.textContent==='New conversation')setChatTitle(label.slice(0,70))
  if(typeof closeSidebar==='function' && window.matchMedia('(max-width:820px)').matches)closeSidebar()
  try{
    const res=await fetch('/chat',{method:'POST',headers:{'Content-Type':'application/json','X-Local-Chat':'1'},body:JSON.stringify(body)})
    if(!res.ok)throw Error()
    const result=await res.json()
    await stopProgress.capture()
    if(body.reset){
      thread=crypto.randomUUID()
      messages.replaceChildren()
      document.body.classList.remove('chatting')
      main.scrollTop=0
      setChatTitle('New conversation')
      UI.setState('idle')
    }
    else{
      const follow=nearBottom()
      show(box,{...result,elapsed:((performance.now()-start)/1000).toFixed(1)},false,stopProgress.list())
      if(follow)main.scrollTop=main.scrollHeight
    }
    if(typeof refreshChats==='function')refreshChats()
  }catch{
    box.replaceChildren()
    const who=add(box,'div','','who')
    add(who,'b','Agent')
    const card=add(box,'div','','card')
    add(card,'p','The connection was interrupted. Please try again. Check the purchase record before repeating an approval.')
    if(body.question && !body.reset){
      const retry=add(card,'button','Retry question','btn retry-request')
      retry.type='button'
      retry.onclick=()=>send({question:body.question},label)
    }
    UI.setState('error')
    setTimeout(()=>{if(!busy)UI.setState('idle')},3500)
  }finally{
    stopProgress()
    if(stopProgress.list().length)UI.steps(document.querySelector('#tl'),stopProgress.list(),true)
    UI.live.delete(avatar)
    if(box._mini)UI.live.delete(box._mini)
    avatar.dataset.state='idle'
    busy=false
    voice.reset(false)
    syncSubmit()
    updateJump()
    input.focus()
  }
}
form.onsubmit=e=>{
  e.preventDefault()
  const question=input.value.trim(), decision=question.toLowerCase()
  if(pendingId && voice.dictated && ['approve','reject'].includes(decision)){
    voice.notice('Use the Approve draft or Reject button to confirm your decision.')
    return
  }
  if(pendingId && ['approve','reject'].includes(decision))send({decision,id:pendingId},question)
  else if(question)send({question},question)
}
document.querySelectorAll('[data-question]').forEach(b=>b.onclick=()=>send(
  {question:b.dataset.question,reset:b.id==='reset'},b.dataset.question))
