"""Browser view for a caregiver on the trusted demonstration LAN."""
CARE_PAGE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>GsyTrace 家属提醒</title><style>
*{box-sizing:border-box}body{margin:0;background:#f2f5f3;color:#17392e;font:17px/1.55 system-ui,sans-serif}
main{max-width:38rem;margin:0 auto;padding:clamp(22px,6vw,52px) 20px}
h1{font-size:2rem;margin:0 0 .6rem}h2{font-size:1.2rem;margin:0 0 .45rem}
p{margin:.45rem 0}button,input{font:inherit;min-height:48px;border-radius:8px}
input{max-width:100%;width:100%;padding:0 .6rem;border:1px solid #839c90}
button{border:0;background:#175541;color:white;font-weight:600;padding:0 1rem;margin-top:.65rem}
button:disabled{opacity:.65}article,form{background:white;border:1px solid #cddbd4;border-radius:12px;padding:18px;margin:14px 0}
article[data-state=notified]{border-left:5px solid #ad581d}time,.detail{font-size:.92rem;color:#415c50}
video{display:block;width:100%;aspect-ratio:16/9;background:#17221f;border-radius:8px}
</style></head><body><main><h1>家属提醒</h1>
<form id="pair"><label for="token">家属配对码</label><input id="token" type="password" required autocomplete="off">
<button>连接</button></form><p id="status" role="status"></p>
<section id="clip-player" aria-labelledby="clip-title" hidden>
<h2 id="clip-title">事件录像</h2><p id="clip-status" role="status"></p>
<video id="clip-video" controls playsinline></video><button id="close-player">关闭回放</button>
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
  clipRequest=request;player.hidden=false;clipStatus.textContent='正在读取录像';
  try{
    const response=await fetch('/api/care/clip/'+encodeURIComponent(event.id),{
      headers:{Authorization:'Bearer '+token},cache:'no-store',signal:request.signal});
    if(!response.ok)throw new Error('录像暂时无法播放。');
    const blob=await response.blob();
    if(clipRequest!==request)return;
    videoUrl=URL.createObjectURL(blob);
    video.src=videoUrl;
    clipStatus.textContent=event.clip.complete?'': '片段不完整，部分时段的画面缺失。';
    video.play().catch(()=>{});
  }catch(error){
    if(clipRequest===request)clipStatus.textContent='录像暂时无法播放。';
  }
}
function element(tag,text){const node=document.createElement(tag);node.textContent=text;return node}
async function request(body){
  const options={headers:{Authorization:'Bearer '+token},cache:'no-store'};
  if(body){options.method='POST';options.headers['Content-Type']='application/json';options.body=JSON.stringify(body)}
  const response=await fetch('/api/care/family',options);
  if(response.status===401||response.status===403){token='';stopClip();form.hidden=false;alerts.replaceChildren();
    throw new Error('请重新输入家属配对码。')}
  if(!response.ok)throw new Error('连接中断或事件已更新，正在重新同步。');
  return response.json();
}
function display(events){
  const nodes=[];
  for(const event of events){
    const card=document.createElement('article');card.dataset.state=event.state;
    const title={test:'测试事件',fall:'疑似跌倒',absence:'长时间未检测到人'}[event.source];
    if(!title)continue;
    card.append(element('h2',title));
    card.append(element('p','客厅 · '+(event.state==='acknowledged'?'已接手':'待接手')));
    const date=new Date(event.created_ms);const when=element('time',date.toLocaleString());when.dateTime=date.toISOString();card.append(when);
    if(event.state==='notified'){
      const row=document.createElement('div'), button=element('button','我来处理');
      button.onclick=async()=>{
        button.disabled=true;clearTimeout(timer);++generation;
        try{await request({id:event.id,action:'ack'})}
        catch(error){status.textContent=error.message}
        if(token)await refresh();
      };row.append(button);card.append(row);
    }
    if(event.clip?.status==='ready'){
      const play=element('button','播放事件录像');
      play.onclick=()=>playClip(event);
      card.append(play);
    }else if(event.clip?.status==='queued'){
      card.append(element('p','录像尚未上传，可稍后查看。'));
    }else if(event.clip?.status==='unavailable'){
      card.append(element('p','采集板没有可上传的事件录像。'));
    }
    nodes.push(card);
  }
  alerts.replaceChildren(...nodes);
  status.textContent=events.some(event=>event.state==='notified')?'有提醒待接手':'暂无待接手提醒';
}
async function refresh(){
  clearTimeout(timer);const version=++generation;
  try{const data=await request();if(version!==generation)return;form.hidden=true;display(data.events)}
  catch(error){if(version===generation)status.textContent=error.message}
  finally{if(version===generation&&token)timer=setTimeout(refresh,1500)}
}
form.onsubmit=e=>{e.preventDefault();stopClip();token=input.value.trim();input.value='';refresh()};
</script></body></html>"""
