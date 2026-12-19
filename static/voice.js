function setupVoice(field, submit){
  const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition
  const mic = document.querySelector('#mic')
  const status = document.querySelector('#voiceStatus')
  const hint = status.textContent
  const fallback = 'Type your question or use Windows voice typing (Win + H).'
  let active = null, dictated = false

  function notice(message){ status.textContent = message }
  function reset(busy){
    mic.disabled = busy || !Recognition
    if(busy) dictated = false
    notice(Recognition ? hint : 'Browser dictation unavailable. ' + fallback)
  }
  function listening(on){
    field.readOnly = on
    submit.disabled = on
    mic.setAttribute('aria-pressed', String(on))
    mic.setAttribute('aria-label', on ? 'Stop dictation' : 'Start dictation')
    mic.querySelector('span').textContent = on ? 'Stop' : 'Speak'
  }
  reset(false)
  mic.onclick = () => {
    if(active){
      notice('Finishing dictation…')
      active.stop()
      return
    }
    const before = field.value
    let recognition, transcript = '', timer
    function finish(error){
      if(active !== recognition) return
      clearTimeout(timer)
      active = null
      listening(false)
      field.focus()
      if(error || !transcript){
        field.value = before
        notice(error || 'No speech detected. Try again.')
        return
      }
      dictated = true
      field.scrollLeft = field.scrollWidth
      notice('Review the transcript and check any document numbers before sending.')
    }
    try {
      recognition = new Recognition()
      active = recognition
      recognition.lang = 'en-IN'
      recognition.continuous = false
      recognition.interimResults = true
      recognition.onstart = () => {
        if(active === recognition) notice('Listening… Speak now, then pause or press Stop.')
      }
      recognition.onresult = event => {
        if(active !== recognition) return
        transcript = Array.from(event.results, result => result[0].transcript).join(' ').trim()
        const text = [before.trimEnd(), transcript].filter(Boolean).join(' ')
        if(text.length > field.maxLength){
          finish('The question is too long. Try a shorter phrase.')
          recognition.abort()
        }else field.value = text
      }
      recognition.onerror = event => {
        const errors = {
          'not-allowed': 'Allow microphone access in your browser settings.',
          'service-not-allowed': 'The browser blocked speech recognition.',
          'audio-capture': 'Check that your microphone is connected and enabled.',
          'network': 'Speech service unavailable. Check your connection.',
          'no-speech': 'No speech detected. Try again.'
        }
        finish((errors[event.error] || 'Dictation interrupted.') + ' ' + fallback)
      }
      recognition.onend = () => finish()
      listening(true)
      notice('Waiting for microphone access…')
      recognition.start()
      timer = setTimeout(() => {
        if(active === recognition){
          finish('Dictation timed out. Try again.')
          recognition.abort()
        }
      }, 60000)
    }catch{
      active = null
      listening(false)
      notice('Could not start dictation. ' + fallback)
    }
  }
  window.addEventListener('pagehide', () => active?.abort())
  return {notice, reset, get listening(){return Boolean(active)}, get dictated(){return dictated}}
}
