const panel=document.querySelector('#panel'), panelBody=document.querySelector('#panelBody')
const sidebar=document.querySelector('#sidebar'), menu=document.querySelector('#menu')
const conversationList=document.querySelector('#conversationList'), chatSearch=document.querySelector('#chatSearch')
const chatPane=document.querySelector('.chat-pane'), sidebarScrim=document.querySelector('#sidebarScrim')
let savedChats=[]
try{document.body.classList.toggle('sidebar-collapsed',localStorage.getItem('sidebar-collapsed')==='1')}catch{}

function syncSidebarAccess(){
  const mobile=window.matchMedia('(max-width:820px)').matches
  if(!mobile)document.body.classList.remove('sidebar-open')
  const open=mobile?document.body.classList.contains('sidebar-open'):
    !document.body.classList.contains('sidebar-collapsed')
  sidebar.inert=!open
  chatPane.inert=mobile && open
  sidebarScrim.inert=!(mobile && open)
  menu?.setAttribute('aria-expanded',String(open))
  menu?.setAttribute('aria-label',open?'Hide conversations':'Show conversations')
  menu.title=open?'Hide conversations':'Show conversations'
}
function closeSidebar(){
  if(window.matchMedia('(max-width:820px)').matches)document.body.classList.remove('sidebar-open')
  else{
    document.body.classList.add('sidebar-collapsed')
    try{localStorage.setItem('sidebar-collapsed','1')}catch{}
  }
  syncSidebarAccess()
  menu?.focus()
}
function openSidebar(){
  if(window.matchMedia('(max-width:820px)').matches)document.body.classList.add('sidebar-open')
  else{
    document.body.classList.remove('sidebar-collapsed')
    try{localStorage.setItem('sidebar-collapsed','0')}catch{}
  }
  syncSidebarAccess()
  if(window.matchMedia('(max-width:820px)').matches)document.querySelector('#sidebarClose')?.focus()
}
if(menu)menu.onclick=()=>menu.getAttribute('aria-expanded')==='true'?closeSidebar():openSidebar()
document.querySelector('#sidebarClose')?.addEventListener('click',closeSidebar)
document.querySelector('#sidebarScrim')?.addEventListener('click',closeSidebar)
document.addEventListener('keydown',e=>{if(e.key==='Escape' && document.body.classList.contains('sidebar-open'))closeSidebar()})
window.addEventListener('resize',syncSidebarAccess)
syncSidebarAccess()

input.oninput=()=>{
  input.style.height='auto'
  input.style.height=Math.min(input.scrollHeight,168)+'px'
  syncSubmit()
}
input.onkeydown=e=>{
  if(e.key==='Enter' && !e.shiftKey && !e.isComposing){
    e.preventDefault()
    if(!busy && !voice.listening && input.value.trim())form.requestSubmit()
  }
}

async function readPanel(url,method='GET'){
  const response=await fetch(url,{method,headers:{'X-Local-Chat':'1'},cache:'no-store'})
  if(!response.ok)throw Error('Request failed')
  return response.json()
}

function groupName(updated){
  const date=new Date(updated.replace(' ','T')+'Z')
  const today=new Date()
  today.setHours(0,0,0,0)
  const age=(today-date)/86400000
  if(age<0)return 'Today'
  if(age<7)return 'Previous 7 days'
  if(age<30)return 'Previous 30 days'
  return 'Older'
}

function renderChats(){
  if(!conversationList)return
  conversationList.replaceChildren()
  const term=(chatSearch?.value || '').trim().toLocaleLowerCase()
  const visible=savedChats.filter(chat=>chat.title.toLocaleLowerCase().includes(term))
  if(!visible.length){
    add(conversationList,'p',term?'No chats match your search.':'Your conversations will appear here.','history-empty')
    return
  }
  let lastGroup=''
  for(const chat of visible){
    const group=groupName(chat.updated)
    if(group!==lastGroup){add(conversationList,'div',group,'history-group');lastGroup=group}
    const row=add(conversationList,'div','','history-item')
    if(chat.id===thread)row.classList.add('active')
    const open=add(row,'button',chat.title,'history-open')
    open.type='button'
    open.title=chat.title
    open.setAttribute('aria-label','Open chat: '+chat.title)
    open.onclick=async()=>{
      if(busy || voice.listening)return
      open.disabled=true
      try{
        const saved=await readPanel('/history/'+encodeURIComponent(chat.id))
        thread=chat.id
        pendingId=null
        UI.hideBar()
        UI.resetPanel()
        UI.setState('idle')
        messages.replaceChildren()
        input.value=''
        input.dispatchEvent(new Event('input'))
        document.body.classList.toggle('chatting',saved.turns.length>0)
        setChatTitle(chat.title.slice(0,70))
        for(const turn of saved.turns){
          add(messages,'p',turn.question,'user')
          show(add(messages,'article'),turn.reply,true)
        }
        renderChats()
        if(window.matchMedia('(max-width:820px)').matches)closeSidebar()
        main.scrollTop=main.scrollHeight
        input.focus()
      }catch{
        open.textContent='Could not open · retry'
        open.disabled=false
      }
    }
    const remove=add(row,'button','×','history-delete')
    remove.type='button'
    remove.title='Delete '+chat.title
    remove.setAttribute('aria-label','Delete chat: '+chat.title)
    remove.onclick=async()=>{
      if(busy || voice.listening)return
      if(!confirm('Delete this saved chat? Saved purchase records will stay unchanged.'))return
      remove.disabled=true
      try{
        await readPanel('/history/'+encodeURIComponent(chat.id),'DELETE')
        if(thread===chat.id){
          thread=undefined
          pendingId=null
          UI.hideBar()
          UI.resetPanel()
          UI.setState('idle')
          messages.replaceChildren()
          document.body.classList.remove('chatting')
          setChatTitle('New conversation')
        }
        await refreshChats()
      }catch{remove.textContent='Retry';remove.disabled=false}
    }
  }
}

async function refreshChats(){
  if(!conversationList)return
  try{
    const data=await readPanel('/history')
    savedChats=data.chats || []
    renderChats()
  }catch{
    conversationList.replaceChildren()
    add(conversationList,'p','Could not load chats. Reload to try again.','history-empty')
  }
}
chatSearch?.addEventListener('input',renderChats)
refreshChats()

document.querySelector('#closePanel').onclick=()=>panel.close()
async function openPanel(title,render){
  if(busy || voice.listening)return
  document.querySelector('#panelTitle').textContent=title
  panelBody.textContent='Loading…'
  if(!panel.open)panel.showModal()
  try{await render()}catch{panelBody.textContent='Unable to load this panel. Reload the page and try again.'}
}
document.querySelector('#usage').onclick=()=>openPanel('Groq usage',async()=>{
  const data=await readPanel('/mode')
  const quota=data.quota || {}
  panelBody.replaceChildren()
  add(panelBody,'b',data.mode)
  if(!quota.updated)add(panelBody,'p','Waiting for the first model response since the server started.')
  for(const [key,label] of [['requests','Daily requests'],['tokens','Tokens per minute']]){
    const left=quota['remaining_'+key], total=quota['limit_'+key]
    if(!total || left==null)continue
    add(panelBody,'p',label+' · '+left.toLocaleString()+' of '+total.toLocaleString()+' remaining')
    const meter=add(panelBody,'progress')
    meter.max=total
    meter.value=left
    meter.setAttribute('aria-label',label+' remaining')
  }
  if(quota.updated)add(panelBody,'small','Last chat response · '+new Date(quota.updated*1000).toLocaleString())
  add(panelBody,'p','These are the latest limits reported by Groq for chat. Voice transcription has separate limits.')
  const link=add(panelBody,'a','View account limits ↗')
  link.href='https://console.groq.com/keys'
  link.target='_blank'
  link.rel='noopener noreferrer'
})
