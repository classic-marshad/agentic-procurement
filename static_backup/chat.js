const form=document.querySelector('form'), input=form.querySelector('textarea')
const messages=document.querySelector('#messages'), main=document.querySelector('main')
let busy=false, pendingId=null
let thread
const modeLabel=document.querySelector('#modeLabel')
if(modeLabel)fetch('/mode').then(res=>res.json()).then(data=>{
  modeLabel.textContent=data.transcription?'Groq configured':'Keyword mode'
  modeLabel.title=data.mode
  document.querySelector('.status-dot')?.classList.toggle('offline',!data.transcription)
  voice.configure(data.transcription)
}).catch(()=>{modeLabel.textContent='Connection unavailable';document.querySelector('.status-dot')?.classList.add('offline')})
const voice=setupVoice(input,form.querySelector('.primary'))
const sendButton=form.querySelector('.primary'), jump=document.querySelector('#jumpLatest')
const nearBottom=()=>main && main.scrollHeight-main.scrollTop-main.clientHeight<130
const updateJump=()=>{if(jump)jump.hidden=nearBottom() || !document.body.classList.contains('chatting')}
if(main?.addEventListener)main.addEventListener('scroll',updateJump,{passive:true})
if(jump)jump.onclick=()=>main.scrollTo({top:main.scrollHeight,behavior:'smooth'})
function syncSubmit(){sendButton.disabled=busy || voice.listening || !input.value.trim()}
input.addEventListener?.('input',syncSubmit)
function setChatTitle(value){const title=document.querySelector('#chatTitle');if(title)title.textContent=value || 'New chat'}
function add(parent,tag,text='',cls=''){
  const el=document.createElement(tag)
  el.textContent=text
  el.className=cls
  parent.append(el)
  return el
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
function renderAnswer(parent,text){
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
      const table=add(add(root,'div','','grid'),'table')
      const row=(s,tag)=>{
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
function working(box){
  const status=add(box,'div','','agent-progress')
  status.setAttribute('role','status')
  status.setAttribute('aria-live','polite')
  const head=add(status,'div','','agent-progress-head')
  add(head,'span','','agent-orbit').setAttribute('aria-hidden','true')
  add(head,'span','Agent activity')
  add(status,'div','','agent-progress-line').setAttribute('aria-hidden','true')
  const steps=add(status,'ol','','agent-progress-steps')
  add(steps,'li','Connecting to the local agent')
  return steps
}
function watchProgress(requestId,steps){
  let stopped=false,timer
  async function poll(){
    if(stopped)return
    try{
      const response=await fetch('/chat/progress/'+requestId,{headers:{'X-Local-Chat':'1'},cache:'no-store'})
      if(response.ok){
        const data=await response.json()
        if(!stopped && Array.isArray(data.steps) && data.steps.length){
          steps.replaceChildren()
          for(const step of data.steps.slice(-5))add(steps,'li',step)
          if(nearBottom())main.scrollTop=main.scrollHeight
        }
      }
    }catch{}
    if(!stopped)timer=setTimeout(poll,900)
  }
  timer=setTimeout(poll,300)
  return ()=>{stopped=true;clearTimeout(timer)}
}
function show(box,r,archived=false){
  box.replaceChildren()
  const unsure=r.uncertain || r.rows?.length===0 && r.tool!=='draft_totals'
  box.classList.toggle('uncertain',Boolean(unsure))
  add(box,'b',unsure?'Limited information':r.source || 'Procurement')
  if(unsure && r.source)add(box,'small',' · '+r.source)
  if(r.tool)add(box,'small',' · '+r.tool)
  if(r.elapsed)add(box,'small',' · '+r.elapsed+' s')
  if(r.summary){
    renderAnswer(box,r.summary)
    const evidence=add(box,'details')
    add(evidence,'summary','Source details')
    add(evidence,'p',r.text)
  }else if(r.ai)renderAnswer(box,r.text)
  else add(box,'p',r.text)
  if(r.warning)add(box,'p',r.warning)
  if(r.rows?.length){
    const table=add(add(box,'div','','grid'),'table')
    const head=add(table,'tr')
    r.columns.forEach(c=>add(head,'th',c))
    for(const row of r.rows){
      const tr=add(table,'tr')
      row.forEach((value,i)=>{
        if(i===0 && r.selectable){
          const cell=add(tr,'td')
          const review=add(cell,'button',value)
          review.onclick=()=>send({question:'Review '+value},'Review '+value)
          const actions=add(cell,'div','','cell-actions')
          const link=r.drafts?.[value]
          if(link && /^https?:\/\//i.test(link)){
            const open=add(actions,'a','Open ERPNext')
            open.href=link
            open.target='_blank'
            open.rel='noopener noreferrer'
          }else if(r.poc && !archived){
            const draft=add(actions,'button','Review POC draft','primary')
            draft.onclick=()=>send({question:'Review POC draft '+value},'Review POC draft for '+value)
          }
          if(/^(CF25|ACC-PINV-|MAT-PRE-)/i.test(value)){
            const match=add(actions,'button',value.startsWith('CF25')?'Check ERPNext':'Check Databricks')
            match.onclick=()=>send({question:'Show corresponding data for '+value},match.textContent+' · '+value)
          }
        }else add(tr,'td',value)
      })
    }
  }
  if(r.next_page){
    const next=add(box,'button','Next cases ›')
    next.onclick=()=>send({question:'Show top PO cases page '+r.next_page},'PO cases · page '+r.next_page)
  }
  if(r.link && /^https?:\/\//i.test(r.link)){
    const a=add(box,'a','Open in ERPNext ↗')
    a.href=r.link
    a.target='_blank'
    a.rel='noopener noreferrer'
  }
  if(r.prepare && !archived){
    const btn=add(box,'button','Create a debit note','primary')
    btn.onclick=()=>send({question:'Create a debit note for '+r.prepare},'Create a debit note for '+r.prepare)
  }
  if(r.preview){
    const preview=add(box,'details')
    preview.open=true
    add(preview,'summary','Supplier email preview · internal test only')
    add(preview,'p',[r.preview.address || 'Sending disabled',r.preview.subject,r.preview.body].join('\n\n'))
    if(r.preview.attachment)add(preview,'p','PDF attachment · '+r.preview.attachment)
    if(r.preview.address && !r.email_id){
      const compose=add(preview,'a','Open in email app ↗')
      const {address,subject,body}=r.preview
      compose.href='mailto:'+encodeURIComponent(address).replace('%40','@')+
        '?subject='+encodeURIComponent(subject)+'&body='+encodeURIComponent(body.replace(/\n/g,'\r\n'))
      add(preview,'small',' Review the recipient and press Send in your email app.')
    }
    if(r.email_id){
      if(r.preview.attachment){
        const file=add(preview,'button','View PDF attachment')
        file.onclick=async()=>{
          try{
            const res=await fetch('/email-attachment/'+encodeURIComponent(r.email_id)+
              '?thread='+encodeURIComponent(thread),{headers:{'X-Local-Chat':'1'},cache:'no-store'})
            if(!res.ok)throw Error()
            const url=URL.createObjectURL(await res.blob())
            const tab=window.open(url,'_blank','noopener')
            if(!tab)window.location.href=url
            setTimeout(()=>URL.revokeObjectURL(url),60000)
          }catch{file.textContent='PDF unavailable · review the draft again'}
        }
      }
      if(r.mail_provider==='Outlook')add(preview,'small','Microsoft may ask you to sign in with the test address. Only that mailbox will receive the message.')
      const group=add(box,'div','','row')
      for(const decision of ['approve','reject']){
        const btn=add(group,'button',decision==='approve'?'Send internal test email':'Discard email')
        btn.onclick=()=>send({decision,email_id:r.email_id},btn.textContent)
      }
    }
  }
  if(r.id && !archived){
    pendingId=r.id
    const group=add(box,'div','','row')
    for(const decision of ['approve','reject']){
      const btn=add(group,'button',decision==='approve'?'Approve draft':'Reject',decision==='approve'?'primary':'')
      btn.onclick=()=>send({decision,id:r.id},btn.textContent)
    }
  }
  if(r.text || r.summary){
    const copy=add(box,'button','Copy response','copy-response')
    copy.type='button'
    copy.title='Copy response text'
    copy.onclick=()=>copyText(r.summary || r.text,copy,'Copy response')
  }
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
  document.querySelectorAll('article .row button').forEach(b=>b.disabled=true)
  input.value=''
  input.style.height=''
  add(messages,'p',label,'user')
  const box=add(messages,'article')
  const stopProgress=watchProgress(body.request_id,working(box))
  main.scrollTop=main.scrollHeight
  if(body.question && !body.reset && document.querySelector('#chatTitle')?.textContent==='New chat')setChatTitle(label.slice(0,70))
  if(typeof closeSidebar==='function' && window.matchMedia('(max-width:820px)').matches)closeSidebar()
  try{
    const res=await fetch('/chat',{method:'POST',headers:{'Content-Type':'application/json','X-Local-Chat':'1'},body:JSON.stringify(body)})
    if(!res.ok)throw Error()
    const result=await res.json()
    if(body.reset){
      thread=crypto.randomUUID()
      messages.replaceChildren()
      document.body.classList.remove('chatting')
      main.scrollTop=0
      setChatTitle('New chat')
    }
    else{
      const follow=nearBottom()
      show(box,{...result,elapsed:((performance.now()-start)/1000).toFixed(1)})
      if(follow)main.scrollTop=main.scrollHeight
    }
    if(typeof refreshChats==='function')refreshChats()
  }catch{
    box.textContent='Connection interrupted. Check the local server and try again. Verify ERPNext before repeating any approval.'
    if(body.question && !body.reset){
      const retry=add(box,'button','Retry question','retry-request')
      retry.type='button'
      retry.onclick=()=>send({question:body.question},label)
    }
  }finally{
    stopProgress()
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
