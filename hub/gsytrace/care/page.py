"""Browser view for a caregiver on the trusted demonstration LAN."""
_PAGE = """<!doctype html>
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
</style></head><body><main><h1>Care Alerts</h1><p>Living room</p>
<!-- pairing form --><p id="status" role="status"></p>
<section id="alerts"></section>
</main><script>
'use strict';
const form=document.querySelector('#pair'), input=document.querySelector('#token');
const status=document.querySelector('#status'), alerts=document.querySelector('#alerts');
const cards=new Map();
let token='', timer, generation=0, active=null;
function headers(){return form ? {Authorization:'Bearer '+token} : {}}
function stopClip(){
  if(!active)return;
  const {controller,video,url,card}=active;
  active=null;
  if(controller)controller.abort();
  video.pause();video.removeAttribute('src');video.load();video.remove();
  if(url)URL.revokeObjectURL(url);
  card.message.textContent='';card.play.hidden=false;
}
async function playClip(card){
  stopClip();
  const video=document.createElement('video');
  video.controls=true;video.playsInline=true;
  const session={card,video,controller:null,url:null};
  active=session;card.play.hidden=true;card.message.textContent='Loading recording…';
  const failed=()=>{
    if(active===session){stopClip();card.message.textContent='Recording unavailable. Tap to retry.'}
  };
  video.addEventListener('loadeddata',()=>{
    if(active===session)card.message.textContent=card.complete?'':'Some footage is missing from this recording.';
  },{once:true});
  video.addEventListener('error',failed,{once:true});
  card.node.append(video);
  const path='/api/care/clip/'+encodeURIComponent(card.id);
  try{
    if(form){
      // The paired LAN endpoint requires a bearer header on the request.
      session.controller=new AbortController();
      const response=await fetch(path,{headers:headers(),cache:'no-store',signal:session.controller.signal});
      if(!response.ok)throw new Error();
      const blob=await response.blob();
      if(active!==session)return;
      session.url=URL.createObjectURL(blob);video.src=session.url;
    }else{
      // The family gateway authenticates native media requests, including byte ranges.
      video.src=path;
    }
    await video.play();
  }catch(error){
    // Browsers that require another gesture expose their own Play control.
    if(error.name!=='NotAllowedError')failed();
  }
}
function element(tag,text){const node=document.createElement(tag);node.textContent=text;return node}
async function request(){
  const options={headers:headers(),cache:'no-store'};
  const retryMessage='Connection interrupted or the alert changed. Resyncing…';
  const response=await fetch('/api/care/family',options).catch(()=>{throw new Error(retryMessage)});
  if(response.status===401||response.status===403){token='';stopClip();cards.clear();alerts.replaceChildren();
    if(!form)throw new Error('Family alerts temporarily unavailable.');
    form.hidden=false;
    throw new Error('Please re-enter the caregiver pairing code.')}
  if(!response.ok)throw new Error(retryMessage);
  return response.json().catch(()=>{throw new Error(retryMessage)});
}
function display(events){
  const seen=new Set();
  let previous=null;
  for(const event of events){
    const title={test:'Test alert',fall:'Possible fall',absence:'No one detected for an extended period'}[event.source];
    if(!title)continue;
    seen.add(event.id);
    let card=cards.get(event.id);
    if(!card){
      const node=document.createElement('article');
      const date=new Date(event.created_ms);
      const when=element('time',date.toLocaleString('en'));when.dateTime=date.toISOString();
      const play=element('button','Play recording'), message=element('p','');
      play.hidden=true;
      node.append(element('h2',title),when,message,play);
      card={id:event.id,node,play,message};cards.set(event.id,card);
      play.onclick=()=>playClip(card);
    }
    const before=previous ? previous.nextElementSibling : alerts.firstElementChild;
    if(card.node!==before)alerts.insertBefore(card.node,before);
    previous=card.node;
    const clip=event.clip?.status || '';
    if(card.clip!==clip || card.complete!==event.clip?.complete){
      if(active?.card===card && clip!=='ready')stopClip();
      card.clip=clip;card.complete=event.clip?.complete;
      card.play.hidden=clip!=='ready' || active?.card===card;
      if(active?.card!==card)
        card.message.textContent=clip==='queued'?'Preparing video…':clip==='unavailable'?'Recording unavailable.':'';
    }
  }
  for(const [id,card] of cards){
    if(seen.has(id))continue;
    if(active?.card===card)stopClip();
    card.node.remove();cards.delete(id);
  }
  status.textContent=events.length ? '' : 'No reported alerts';
}
async function refresh(){
  clearTimeout(timer);const version=++generation;
  try{const data=await request();if(version!==generation)return;if(form)form.hidden=true;display(data.events)}
  catch(error){if(version===generation)status.textContent=error.message}
  finally{if(version===generation&&(!form||token))timer=setTimeout(refresh,1500)}
}
if(form)form.onsubmit=e=>{e.preventDefault();stopClip();token=input.value.trim();input.value='';refresh()};
else refresh();
</script></body></html>"""

_PAIR_FORM = '<form id="pair"><label for="token">Caregiver pairing code</label><input id="token" type="password" required autocomplete="off">\n<button>Connect</button></form>'
CARE_PAGE = _PAGE.replace("<!-- pairing form -->", _PAIR_FORM)
PUBLIC_CARE_PAGE = _PAGE.replace("<!-- pairing form -->", "")
