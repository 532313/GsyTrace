"""Browser view for a caregiver on the trusted demonstration LAN."""
CARE_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>GsyTrace Care Alerts</title><style>
*{box-sizing:border-box}body{margin:0;background:#f2f5f3;color:#17392e;font:17px/1.55 system-ui,sans-serif}
main{max-width:38rem;margin:0 auto;padding:clamp(22px,6vw,52px) 20px}
h1{font-size:2rem;margin:0 0 .6rem}h2{font-size:1.2rem;margin:0 0 .45rem}
p{margin:.45rem 0}button,input{font:inherit;min-height:48px;border-radius:8px}
input{max-width:100%;width:100%;padding:0 .6rem;border:1px solid #839c90}
button{border:0;background:#175541;color:white;font-weight:600;padding:0 1rem;margin-top:.65rem}
button:disabled{opacity:.65}article,form{background:white;border:1px solid #cddbd4;border-radius:12px;padding:18px;margin:14px 0}
article[data-state=notified]{border-left:5px solid #ad581d}time,.detail{font-size:.92rem;color:#415c50}
video{display:block;width:100%;aspect-ratio:16/9;background:#17221f;border-radius:8px}
</style></head><body><main><h1>Care Alerts</h1>
<form id="pair"><label for="token">Caregiver pairing code</label><input id="token" type="password" required autocomplete="off">
<button>Connect</button></form><p id="status" role="status"></p>
<section id="clip-player" aria-labelledby="clip-title" hidden>
<h2 id="clip-title">Event Recording</h2><p id="clip-status" role="status"></p>
<video id="clip-video" controls playsinline></video><button id="close-player">Close player</button>
</section><section id="alerts"></section>
</main><script>
'use strict';
const form=document.querySelector('#pair'), input=document.querySelector('#token');
const status=document.querySelector('#status'), alerts=document.querySelector('#alerts');
const player=document.querySelector('#clip-player'), video=document.querySelector('#clip-video');
const clipStatus=document.querySelector('#clip-status'), closePlayer=document.querySelector('#close-player');
let token='', timer, generation=0, videoUrl=null, clipRequest=null;
function stopClip(){
  if(clipRequest)clipRequest.abort();
  clipRequest=null;
  video.pause();video.removeAttribute('src');video.load();
  if(videoUrl)URL.revokeObjectURL(videoUrl);
  videoUrl=null;player.hidden=true;
}
closePlayer.onclick=stopClip;
async function playClip(event){
  stopClip();
  const request=new AbortController();
  clipRequest=request;player.hidden=false;clipStatus.textContent='Loading recording…';
  try{
    const response=await fetch('/api/care/clip/'+encodeURIComponent(event.id),{
      headers:{Authorization:'Bearer '+token},cache:'no-store',signal:request.signal});
    if(!response.ok)throw new Error('The recording is temporarily unavailable.');
    const blob=await response.blob();
    if(clipRequest!==request)return;
    videoUrl=URL.createObjectURL(blob);
    video.src=videoUrl;
    clipStatus.textContent=event.clip.complete?'':'Some footage is missing from this recording.';
    video.play().catch(()=>{});
  }catch(error){
    if(clipRequest===request)clipStatus.textContent='The recording is temporarily unavailable.';
  }
}
function element(tag,text){const node=document.createElement(tag);node.textContent=text;return node}
async function request(body){
  const options={headers:{Authorization:'Bearer '+token},cache:'no-store'};
  if(body){options.method='POST';options.headers['Content-Type']='application/json';options.body=JSON.stringify(body)}
  const retryMessage='Connection interrupted or the alert changed. Resyncing…';
  const response=await fetch('/api/care/family',options).catch(()=>{throw new Error(retryMessage)});
  if(response.status===401||response.status===403){token='';stopClip();form.hidden=false;alerts.replaceChildren();
    throw new Error('Please re-enter the caregiver pairing code.')}
  if(!response.ok)throw new Error(retryMessage);
  return response.json().catch(()=>{throw new Error(retryMessage)});
}
function display(events){
  const nodes=[];
  for(const event of events){
    const card=document.createElement('article');card.dataset.state=event.state;
    const title={test:'Test alert',fall:'Possible fall',absence:'No one detected for an extended period'}[event.source];
    if(!title)continue;
    card.append(element('h2',title));
    card.append(element('p','Living room · '+(event.state==='acknowledged'?'Acknowledged':'Awaiting response')));
    const date=new Date(event.created_ms);const when=element('time',date.toLocaleString('en'));when.dateTime=date.toISOString();card.append(when);
    if(event.state==='notified'){
      const row=document.createElement('div'), button=element('button','I’ll respond');
      button.onclick=async()=>{
        button.disabled=true;clearTimeout(timer);++generation;
        try{await request({id:event.id,action:'ack'})}
        catch(error){status.textContent=error.message}
        if(token)await refresh();
      };row.append(button);card.append(row);
    }
    if(event.clip?.status==='ready'){
      const play=element('button','Play recording');
      play.onclick=()=>playClip(event);
      card.append(play);
    }else if(event.clip?.status==='queued'){
      card.append(element('p','The recording is waiting to upload. Check again later.'));
    }else if(event.clip?.status==='unavailable'){
      card.append(element('p','The camera board has no recording to upload for this event.'));
    }
    nodes.push(card);
  }
  alerts.replaceChildren(...nodes);
  status.textContent=events.some(event=>event.state==='notified')?'Alerts awaiting a response':'No alerts awaiting a response';
}
async function refresh(){
  clearTimeout(timer);const version=++generation;
  try{const data=await request();if(version!==generation)return;form.hidden=true;display(data.events)}
  catch(error){if(version===generation)status.textContent=error.message}
  finally{if(version===generation&&token)timer=setTimeout(refresh,1500)}
}
form.onsubmit=e=>{e.preventDefault();stopClip();token=input.value.trim();input.value='';refresh()};
</script></body></html>"""
