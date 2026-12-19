const panel=document.querySelector('#panel'), panelBody=document.querySelector('#panelBody')
document.querySelector('#closePanel').onclick=()=>panel.close()
input.oninput=()=>{
  input.style.height='auto'
  input.style.height=Math.min(input.scrollHeight,160)+'px'
}
input.onkeydown=e=>{
  if(e.key==='Enter' && !e.shiftKey && !e.isComposing){
    e.preventDefault()
    if(!busy && !voice.listening)form.requestSubmit()
  }
}
async function readPanel(url,method='GET'){
  const response=await fetch(url,{method,headers:{'X-Local-Chat':'1'},cache:'no-store'})
  if(!response.ok)throw Error()
  return response.json()
}
async function openPanel(title,render){
  if(busy || voice.listening)return
  document.querySelector('#panelTitle').textContent=title
  panelBody.textContent='Loading…'
  if(!panel.open)panel.showModal()
  try{await render()}catch{panelBody.textContent='Unable to load this panel. Reload the page and try again.'}
}
document.querySelector('#usage').onclick=()=>openPanel('Groq usage',async()=>{
  const data=await readPanel('/mode')
  const q=data.quota
  panelBody.replaceChildren()
  add(panelBody,'b',data.mode)
  if(!q.updated)add(panelBody,'p','Waiting for the first model response since the server started.')
  for(const [key,label] of [['requests','Daily requests'],['tokens','Tokens per minute']]){
    const left=q['remaining_'+key], total=q['limit_'+key]
    if(!total || left==null)continue
    add(panelBody,'p',label+' · '+left.toLocaleString()+' of '+total.toLocaleString()+' remaining')
    const meter=add(panelBody,'progress')
    meter.max=total
    meter.value=left
    meter.setAttribute('aria-label',label+' remaining')
  }
  if(q.updated)add(panelBody,'small','Last chat response · '+new Date(q.updated*1000).toLocaleString())
  add(panelBody,'p','These are the latest limits reported by Groq for chat. Voice transcription has separate limits.')
  const link=add(panelBody,'a','View account limits ↗')
  link.href='https://console.groq.com/keys'
  link.target='_blank'
  link.rel='noopener noreferrer'
})
function listChats(){
  return openPanel('Chats',async()=>{
    const data=await readPanel('/history')
    panelBody.replaceChildren()
    add(panelBody,'p','Saved on this computer for this browser. Past replies are snapshots. Approvals expire.')
    if(!data.chats.length)add(panelBody,'small','Your next conversation will appear here.')
    for(const chat of data.chats){
      const row=add(panelBody,'div','','historyRow')
      const open=add(row,'button',chat.title)
      add(open,'small',new Date(chat.updated.replace(' ','T')+'Z').toLocaleString())
      open.onclick=()=>openPanel('Chats',async()=>{
        const saved=await readPanel('/history/'+chat.id)
        thread=chat.id
        pendingId=null
        messages.replaceChildren()
        input.value=''
        input.oninput()
        document.body.classList.add('chatting')
        for(const t of saved.turns){
          add(messages,'p',t.question,'user')
          show(add(messages,'article'),t.reply,true)
        }
        panel.close()
        main.scrollTop=main.scrollHeight
        input.focus()
      })
      const remove=add(row,'button','Delete')
      remove.onclick=async()=>{
        if(!confirm('Delete this saved chat? ERPNext records will stay unchanged.'))return
        try{
          await readPanel('/history/'+chat.id,'DELETE')
          if(thread===chat.id){
            thread=undefined
            pendingId=null
            document.body.classList.remove('chatting')
            messages.replaceChildren()
          }
          listChats()
        }catch{remove.textContent='Retry delete'}
      }
    }
  })
}
document.querySelector('#history').onclick=listChats
