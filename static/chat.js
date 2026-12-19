const form=document.querySelector('form'), input=form.querySelector('input')
const messages=document.querySelector('#messages'), main=document.querySelector('main')
let busy=false, pendingId=null
const voice=setupVoice(input,form.querySelector('.primary'))
function add(parent,tag,text='',cls=''){
  const el=document.createElement(tag)
  el.textContent=text
  el.className=cls
  parent.append(el)
  return el
}
function show(box,r){
  box.replaceChildren()
  add(box,'b',r.source || 'Procurement')
  add(box,'p',r.text)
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
        }else add(tr,'td',value)
      })
    }
  }
  if(r.link && /^https?:\/\//i.test(r.link)){
    const a=add(box,'a','Open in ERPNext ↗')
    a.href=r.link
    a.target='_blank'
    a.rel='noopener noreferrer'
  }
  if(r.prepare){
    const btn=add(box,'button','Create a debit note','primary')
    btn.onclick=()=>send({question:'Create a debit note for '+r.prepare},'Create a debit note for '+r.prepare)
  }
  if(r.id){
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
  voice.reset(true)
  pendingId=null
  document.querySelectorAll('article .row button').forEach(b=>b.disabled=true)
  input.value=''
  add(messages,'p',label,'user')
  const box=add(messages,'article','Checking records…')
  main.scrollTop=main.scrollHeight
  try{
    const res=await fetch('/chat',{method:'POST',headers:{'Content-Type':'application/json','X-Local-Chat':'1'},body:JSON.stringify(body)})
    if(!res.ok)throw Error()
    show(box,await res.json())
  }catch{
    box.textContent='Connection interrupted. Reload the page and check ERPNext before retrying.'
  }finally{
    busy=false
    voice.reset(false)
    main.scrollTop=main.scrollHeight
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
document.querySelectorAll('nav button').forEach(b=>b.onclick=()=>send({question:b.textContent},b.textContent))
