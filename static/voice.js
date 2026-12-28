const SILENCE_MS=3000

function setupVoice(field,submit){
  if(window.LEDGERMIND_SYNTHETIC_VOICE_DEMO!==true){
    const mic=document.querySelector('#mic'), status=document.querySelector('#voiceStatus')
    const message='Voice input is disabled for confidential business questions. Please type your question.'
    mic.disabled=true
    mic.onclick=()=>{}
    status.textContent=message
    return {notice(text){status.textContent=text},reset(){mic.disabled=true;status.textContent=message},
      configure(){mic.disabled=true;status.textContent=message},listening:false,dictated:false}
  }
  const Recognition=window.SpeechRecognition || window.webkitSpeechRecognition
  const Audio=window.AudioContext || window.webkitAudioContext
  const format=Audio && window.navigator?.mediaDevices?.getUserMedia && window.MediaRecorder &&
    ['audio/webm;codecs=opus','audio/mp4','audio/ogg;codecs=opus'].find(t=>window.MediaRecorder.isTypeSupported(t))
  const mic=document.querySelector('#mic'), status=document.querySelector('#voiceStatus')
  const hint=status.textContent
  const fallback='Type your question or use Windows voice typing (Win + H).'
  let cloud=Boolean(format), active=null, dictated=false, busy=false

  function notice(message){status.textContent=message}
  function reset(on){
    busy=on
    mic.disabled=busy || !(cloud || Recognition)
    if(busy)dictated=false
    notice(cloud ? hint : Recognition ?
      'Browser speech service · Stop manually or pause for 5 seconds.' : 'Browser dictation unavailable. '+fallback)
  }
  function configure(enabled){
    cloud=Boolean(enabled && format)
    if(!active)reset(busy)
  }
  function listening(on){
    field.readOnly=on
    submit.disabled=on || busy
    mic.setAttribute('aria-pressed',String(on))
    mic.setAttribute('aria-label',on?'Stop dictation':'Start dictation')
    mic.classList?.toggle('on',on)
    const label=mic.querySelector('#micT') || mic.querySelector('span')
    if(label)label.textContent=on?'Stop':'Speak'
  }
  function release(s){
    clearTimeout(s.timer)
    clearTimeout(s.restart)
    clearInterval(s.monitor)
    s.stream?.getTracks().forEach(track=>track.stop())
    if(s.audio && s.audio.state!=='closed')s.audio.close().catch(()=>{})
  }
  function update(s,text){
    const value=[s.before.trimEnd(),text.trim()].filter(Boolean).join(' ')
    if(value.length>field.maxLength)return false
    field.value=value
    if(field.tagName==='TEXTAREA')field.dispatchEvent(new Event('input'))
    field.scrollLeft=field.scrollWidth
    return true
  }
  function finish(s,text='',error=''){
    if(active!==s)return
    active=null
    release(s)
    listening(false)
    mic.disabled=false
    if(!error && text && update(s,text)){
      dictated=true
      notice('Review your transcript and document numbers before sending.')
    }else{
      field.value=s.before
      if(field.tagName==='TEXTAREA')field.dispatchEvent(new Event('input'))
      notice(error || (text?'The question is too long. Try a shorter phrase.':'No speech detected. Try again.'))
    }
    field.focus()
  }
  function stop(s){
    if(active!==s || s.stopping)return
    s.stopping=true
    clearTimeout(s.timer)
    clearTimeout(s.restart)
    if(s.recorder?.state==='recording'){
      s.recorder.stop()
      release(s)
      mic.disabled=true
      listening(false)
      submit.disabled=field.readOnly=true
      notice('Transcribing your question…')
    }else if(s.recognition){
      notice('Finishing dictation…')
      s.timer=setTimeout(()=>finish(s,s.text),1500)
      try{s.recognition.stop()}catch{finish(s,s.text)}
    }else finish(s,s.text)
  }
  function arm(s){
    if(active!==s || s.stopping)return
    clearTimeout(s.timer)
    s.timer=setTimeout(()=>stop(s),SILENCE_MS)
  }
  function ready(s){
    notice('Listening… Pause for 3 seconds or press Stop.')
    arm(s)
  }

  async function record(s){
    try{
      s.audio=new Audio()
      const resumed=s.audio.resume()
      const stream=await window.navigator.mediaDevices.getUserMedia({
        audio:{echoCancellation:true,noiseSuppression:true,autoGainControl:true}
      })
      if(active!==s){stream.getTracks().forEach(t=>t.stop());return}
      s.stream=stream
      await resumed
      if(active!==s)return
      const analyser=s.audio.createAnalyser()
      analyser.fftSize=2048
      const band=s.audio.createBiquadFilter()
      band.type='highpass'
      band.frequency.value=100
      s.audio.createMediaStreamSource(stream).connect(band).connect(analyser)
      const samples=new Float32Array(analyser.fftSize)
      const recorder=s.recorder=new window.MediaRecorder(stream,{mimeType:format,audioBitsPerSecond:64000})
      const chunks=[]
      let size=0, heard=false, consecutive=0, noise=0.002
      recorder.ondataavailable=e=>{
        if(active!==s || !e.data.size)return
        size+=e.data.size
        if(size>16*1024*1024){
          finish(s,'','Recording too large. Please dictate a shorter question.')
        }else chunks.push(e.data)
      }
      recorder.onerror=()=>finish(s,'','Recording interrupted. Check your microphone.')
      recorder.onstop=async()=>{
        if(active!==s)return
        release(s)
        if(!heard || !size){finish(s);return}
        try{
          const response=await fetch('/transcribe',{method:'POST',headers:{'X-Local-Chat':'1'},
            body:new Blob(chunks,{type:format})})
          const result=await response.json()
          if(!response.ok)finish(s,'',result.error || 'Transcription failed. Try again.')
          else finish(s,result.text)
        }catch{finish(s,'','Transcription failed. Check the local server and reload.')}
      }
      recorder.start(1000)
      ready(s)
      // Ignore isolated clicks and track the noise floor between spoken phrases.
      s.monitor=setInterval(()=>{
        analyser.getFloatTimeDomainData(samples)
        let energy=0
        for(const sample of samples)energy+=sample*sample
        const rms=Math.sqrt(energy/samples.length)
        if(rms>Math.max(0.006,noise*2.6)){
          if(++consecutive>=2){heard=true;arm(s)}
        }else{
          consecutive=0
          noise=noise*.95+rms*.05
        }
      },50)
    }catch(e){
      finish(s,'',e.name==='NotAllowedError'?'Allow microphone access for this site in your browser and Windows settings.':
        'Could not open your microphone. Check the device and try again. '+fallback)
    }
  }

  function browser(s){
    try{
      const r=s.recognition=new Recognition()
      const prefix=s.text
      const current=()=>active===s && s.recognition===r
      r.lang='en-IN'
      r.continuous=true
      r.interimResults=true
      r.onstart=()=>{if(current() && !s.timer)ready(s)}
      r.onspeechstart=r.onspeechend=()=>{if(current())arm(s)}
      r.onresult=e=>{
        if(!current())return
        arm(s)
        s.text=[prefix,...Array.from(e.results,r=>r[0].transcript.trim())].filter(Boolean).join(' ')
        if(!update(s,s.text)){finish(s,s.text);r.abort()}
      }
      r.onerror=e=>{
        if(!current() || e.error==='no-speech')return
        if(s.stopping){finish(s,s.text);return}
        const message=e.error==='not-allowed'?'Allow microphone access in your browser settings.':
          'Browser speech recognition unavailable.'
        finish(s,'',message+' '+fallback)
      }
      r.onend=()=>{
        if(!current())return
        s.recognition=null
        if(s.stopping)finish(s,s.text)
        else s.restart=setTimeout(()=>{if(active===s)browser(s)},200)
      }
      r.start()
    }catch{finish(s,'','Could not start dictation. '+fallback)}
  }

  reset(false)
  mic.onclick=()=>{
    if(active){stop(active);return}
    if(mic.disabled)return
    const s=active={before:field.value,text:''}
    listening(true)
    notice('Waiting for microphone access…')
    if(cloud)record(s)
    else browser(s)
  }
  window.addEventListener('pagehide',()=>{
    const s=active
    if(!s)return
    finish(s,'','Dictation cancelled.')
    s.recognition?.abort()
  })
  return {notice,reset,configure,get listening(){return Boolean(active)},get dictated(){return dictated}}
}
