const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')

function page(supported=true,confidential=false){
  let recognition
  let now=0,id=0
  const timers=new Map()
  function tick(ms){
    const end=now+ms
    while(timers.size){
      const [key,next]=[...timers].sort((a,b)=>a[1].at-b[1].at)[0]
      if(next.at>end)break
      timers.delete(key)
      now=next.at
      next.fn()
    }
    now=end
  }
  class Speech {
    start(){ recognition=this; this.onstart() }
    stop(){ this.onend() }
    speak(transcript){ this.onresult({results:[[{transcript}]]}) }
  }
  const input={value:'',maxLength:500,focus(){}}, submit={}, status={textContent:'Privacy notice'}
  const mic={setAttribute(){},querySelector(){return {}}}
  const form={querySelector:s=>s==='textarea'?input:submit}
  const frame={src:'',removeAttribute(name){if(name==='src')this.src=''}}
  const dialog={open:false,addEventListener(name,callback){if(name==='close')this.onclose=callback},
    showModal(){this.open=true},close(){this.open=false;this.onclose?.()}}
  const closePdf={}
  const revoked=[]
  const elements={'#mic':mic,'#voiceStatus':status,'#pdfPreview':dialog,
    '#pdfFrame':frame,'#closePdfPreview':closePdf,form,input}
  const context=vm.createContext({
    window:{webkitSpeechRecognition:supported?Speech:null,LEDGERMIND_SYNTHETIC_VOICE_DEMO:!confidential,
      addEventListener(){},location:{href:'http://127.0.0.1:8941/'}},
    document:{querySelector:s=>elements[s],querySelectorAll:()=>[],documentElement:{dataset:{}}},
    URL:{createObjectURL(){return 'blob:pdf-preview'},revokeObjectURL(url){revoked.push(url)}},
    addEventListener(){},matchMedia(){return {matches:false}},
    setTimeout(fn,ms){timers.set(++id,{fn,at:now+ms});return id},
    clearTimeout(key){timers.delete(key)},clearInterval(){}
  })
  for(const file of ['voice','chat']){
    vm.runInContext(fs.readFileSync('static/'+file+'.js','utf8'),context)
  }
  return {input,mic,status,submit,form,context,tick,dialog,frame,closePdf,revoked,
    get current(){return recognition},start(){mic.onclick();return recognition}}
}

test('appends editable speech, stops without sending and ignores late events',()=>{
  const p=page()
  p.input.value='Show'
  const mic=p.start()
  assert.equal(p.submit.disabled,true)
  mic.speak('all'); mic.speak('all invoices')
  p.mic.onclick()
  mic.speak('late')
  assert.equal(p.input.value,'Show all invoices')
  assert.equal(p.input.readOnly,false)
  assert.equal(p.submit.disabled,false)
})
test('permission errors preserve existing text',()=>{
  const p=page()
  p.input.value='Review'
  const mic=p.start()
  mic.speak('test'); mic.onerror({error:'not-allowed'}); mic.onend()
  assert.equal(p.input.value,'Review')
  assert.match(p.status.textContent,/Allow microphone/)
})
test('unsupported browser keeps typing available',()=>{
  const p=page(false)
  assert.ok(p.mic.disabled)
  assert.match(p.status.textContent,/Win/)
})
test('voice cannot authorize a draft',()=>{
  const p=page()
  vm.runInContext("pendingId='test';send=()=>{throw Error('unexpected request')}",p.context)
  const mic=p.start()
  mic.speak('approve'); p.tick(5000)
  p.form.onsubmit({preventDefault(){}})
  assert.match(p.status.textContent,/button/)
})

test('continuous speech resets three-second silence and survives browser endpointing',()=>{
  const p=page()
  const first=p.start()
  assert.equal(first.continuous,true)
  p.tick(2500)
  first.speak('show')
  first.onend()
  p.tick(2000)
  assert.notEqual(p.current,first)
  p.current.speak('orders')
  p.tick(2999)
  assert.equal(p.submit.disabled,true)
  p.tick(1)
  assert.equal(p.submit.disabled,false)
  assert.equal(p.input.value,'show orders')
})

test('confidential mode disables browser and cloud transcription',()=>{
  const p=page(true,true)
  assert.equal(p.mic.disabled,true)
  assert.match(p.status.textContent,/confidential business questions/)
  assert.equal(p.start(),undefined)
  assert.equal(p.input.readOnly,undefined)
})

test('PDF preview closes back to the same chat without navigating away',async()=>{
  const p=page(false)
  p.context.fetch=async()=>({ok:true,blob:async()=>({type:'application/pdf'})})
  vm.runInContext("thread='thread-1'",p.context)
  const button={disabled:false,textContent:'View PDF attachment'}
  await p.context.viewPdfAttachment('email-id',button)
  assert.equal(p.dialog.open,true)
  assert.equal(p.frame.src,'blob:pdf-preview')
  assert.equal(p.context.window.location.href,'http://127.0.0.1:8941/')
  p.closePdf.onclick()
  assert.equal(p.dialog.open,false)
  assert.equal(p.frame.src,'')
  assert.deepEqual(p.revoked,['blob:pdf-preview'])
})

test('formats answers safely and shows an agent activity timeline',()=>{
  const {context}=page(false)
  const tags=[]
  context.document.createElement=localName=>{
    tags.push(localName)
    return {localName,dataset:{},append(){},setAttribute(){},replaceChildren(){},classList:{contains(){return false}}}
  }
  const box={append(){}}
  context.renderAnswer(box,'## Result\n- **One**\n- Two\n| A | B |\n| --- | --- |\n| 1 | 2 |\n*Emphasis* [Docs](https://example.com) [Bad](javascript:alert(1))\n> Quote\n---\n```js\nlet x=1\n```\n<img src=x>')
  for(const tag of ['h2','ul','strong','em','a','table','th','td','blockquote','hr','pre','code'])assert.ok(tags.includes(tag))
  assert.equal(tags.filter(t=>t==='a').length,1)
  assert.ok(!tags.includes('img'))
  context.working(box)
  assert.ok(tags.includes('ul'))
  assert.ok(tags.includes('li'))
  assert.ok(tags.includes('i'))
})

test('shows a compact draft-created card before email preparation',()=>{
  const {context}=page(false)
  const tags=[],texts=[]
  context.document.createElement=localName=>{
    tags.push(localName)
    return {localName,dataset:{},append(){},setAttribute(){},replaceChildren(){},
      set textContent(value){texts.push(value)},classList:{contains(){return false}}}
  }
  context.renderDraftCreated({append(){}},{reference:'ACC-PINV-2026-00018',
    po:'CF25/PO47167',supplier:'Example supplier',amount:'JOD 2,124.00'})
  assert.ok(tags.includes('dl'))
  assert.ok(texts.includes('Debit note draft created'))
  assert.ok(texts.includes('Would you like me to prepare an editable email for review?'))
})

test('email receipt reports acceptance without claiming inbox delivery',()=>{
  const {context}=page(false)
  const texts=[]
  context.document.createElement=localName=>({localName,dataset:{},append(){},setAttribute(){},replaceChildren(){},
    set textContent(value){texts.push(value)},classList:{contains(){return false}}})
  context.renderEmailResult({append(){}},{recipient:'test@example.com',
    submitted_utc:'2026-12-21 10:00 UTC',subject:'Review',draft_ref:'DN1'})
  assert.ok(texts.includes('Accepted by Microsoft'))
  assert.ok(texts.includes('Delivery unverified'))
  assert.ok(!texts.includes('Test email submitted'))
})
