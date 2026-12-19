const form=document.querySelector('form'), input=form.querySelector('textarea')
const messages=document.querySelector('#messages'), main=document.querySelector('main')
let busy=false, pendingId=null
let thread
const modeLabel=document.querySelector('#usage')
if(modeLabel)fetch('/mode').then(res=>res.json()).then(data=>{
  modeLabel.textContent=data.transcription?'Groq usage':'Keyword mode'
  modeLabel.title=data.mode
  voice.configure(data.transcription)
}).catch(()=>{modeLabel.textContent='Mode unavailable'})
const voice=setupVoice(input,form.querySelector('.primary'))
function add(parent,tag,text='',cls=''){
  const el=document.createElement(tag)
  el.textContent=text
  el.className=cls
  parent.append(el)
  return el
}
// Model output is untrusted. Only create known elements and text nodes.
function inline(parent,text){
  for(const part of text.split(/(\*\*[^*\n]+\*\*|`[^`\n]+`)/g)){
    if(part.startsWith('**') && part.endsWith('**') && part.length>4)add(parent,'strong',part.slice(2,-2))
    else if(part.startsWith('`') && part.endsWith('`') && part.length>2)add(parent,'code',part.slice(1,-1))
    else parent.append(part)
  }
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
      const code=[]
      while(++i<lines.length && !lines[i].trim().startsWith('```'))code.push(lines[i])
      add(root,'pre',code.join('\n'))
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
    }else inline(add(root,'p'),line)
  }
}
function working(box,body){
  const q=body.question || ''
  const label=body.reset?'Clearing chat':body.email_id?'Processing email decision':
    body.decision==='approve'?'Verifying the draft request':body.decision?'Recording your decision':
    /^show top po cases/i.test(q)?'Looking up purchase orders':
    /^review poc draft/i.test(q)?'Checking Databricks and ERPNext':
    /^show debit notes/i.test(q)?'Checking ERPNext':'Working on your question'
  const status=add(box,'div','','working')
  status.setAttribute('role','status')
  add(status,'span',label)
  for(let i=0;i<3;i++)add(status,'i').setAttribute('aria-hidden','true')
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
          const review=add(add(tr,'td'),'button',value)
          review.onclick=()=>send({question:'Review '+value},'Review '+value)
          const link=r.drafts?.[value]
          if(link && /^https?:\/\//i.test(link)){
            const open=add(review.parentElement,'a','Open in ERPNext')
            open.href=link
            open.target='_blank'
            open.rel='noopener noreferrer'
          }else if(r.poc && !archived){
            const draft=add(review.parentElement,'button','Review POC draft','primary')
            draft.onclick=()=>send({question:'Review POC draft '+value},'Review POC draft for '+value)
          }
          if(/^(CF25|ACC-PINV-|MAT-PRE-)/i.test(value)){
            const match=add(review.parentElement,'button',value.startsWith('CF25')?'Check ERPNext':'Check Databricks')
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
    add(box,'b','Supplier email preview · internal test only')
    add(box,'p',[r.preview.address || 'Sending disabled',r.preview.subject,r.preview.body].join('\n'))
    if(r.email_id){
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
}
async function send(body,label){
  if(busy || voice.listening)return
  busy=true
  document.body.classList.add('chatting')
  const start=performance.now()
  thread ||= crypto.randomUUID()
  body.thread=thread
  form.querySelector('.primary').disabled=true
  voice.reset(true)
  pendingId=null
  document.querySelectorAll('article .row button').forEach(b=>b.disabled=true)
  input.value=''
  input.style.height=''
  add(messages,'p',label,'user')
  const box=add(messages,'article')
  working(box,body)
  main.scrollTop=main.scrollHeight
  try{
    const res=await fetch('/chat',{method:'POST',headers:{'Content-Type':'application/json','X-Local-Chat':'1'},body:JSON.stringify(body)})
    if(!res.ok)throw Error()
    const result=await res.json()
    if(body.reset){
      thread=crypto.randomUUID()
      messages.replaceChildren()
      document.body.classList.remove('chatting')
      main.scrollTop=0
    }
    else show(box,{...result,elapsed:((performance.now()-start)/1000).toFixed(1)})
  }catch{
    box.textContent='Connection interrupted. Reload the page and check ERPNext before retrying.'
  }finally{
    busy=false
    form.querySelector('.primary').disabled=false
    voice.reset(false)
    if(!body.reset)box.scrollIntoView({block:'nearest'})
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
