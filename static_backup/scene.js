// Static vector curves, animated as groups to keep the composer responsive.
function drawShape(parent,tag,attrs){
  const shape=document.createElementNS('http://www.w3.org/2000/svg',tag)
  for(const [key,value] of Object.entries(attrs))shape.setAttribute(key,value)
  document.getElementById(parent).append(shape)
}
for(let n=0;n<44;n++){
  drawShape('waves','path',{d:`M-100 ${210+6*n} C230 ${75+11*n} 270 ${710-4*n} 690 460 S1190 ${32+13*n} 1540 ${405-5*n}`})
}
for(let n=0;n<26;n++){
  drawShape('threads','ellipse',{rx:49,ry:25,transform:`rotate(${n*6.92})`})
}
