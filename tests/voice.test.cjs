const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')

function page(supported=true){
  let recognition
  class Speech {
    start(){ recognition=this; this.onstart() }
    stop(){ this.onend() }
    speak(transcript){ this.onresult({results:[[{transcript}]]}) }
  }
  const input={value:'',maxLength:500,focus(){}}, submit={}, status={textContent:'Privacy notice'}
  const mic={setAttribute(){},querySelector(){return {}}}
  const form={querySelector:s=>s==='input'?input:submit}
  const elements={'#mic':mic,'#voiceStatus':status,form,input}
  const context=vm.createContext({
    window:{webkitSpeechRecognition:supported?Speech:null,addEventListener(){}},
    document:{querySelector:s=>elements[s],querySelectorAll:()=>[]},
    setTimeout:()=>1,clearTimeout(){}
  })
  for(const file of ['voice','chat']){
    vm.runInContext(fs.readFileSync('static/'+file+'.js','utf8'),context)
  }
  return {input,mic,status,submit,form,context,start(){mic.onclick();return recognition}}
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
  mic.speak('approve'); mic.onend()
  p.form.onsubmit({preventDefault(){}})
  assert.match(p.status.textContent,/button/)
})
