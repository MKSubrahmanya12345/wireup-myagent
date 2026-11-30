"""Deliberately plain single-page chat UI (no framework, no extra controls)."""

PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>agent</title>
<style>
:root{color-scheme:dark;font:15px/1.55 ui-sans-serif,system-ui,-apple-system,sans-serif}
*{box-sizing:border-box}body{margin:0;background:#0e0e10;color:#ededed;display:flex;
height:100vh;flex-direction:column}#log{flex:1;overflow:auto;padding:22px;max-width:860px;
width:100%;margin:auto}#log>div{margin:0 0 14px;white-space:pre-wrap;overflow-wrap:anywhere}
.user{color:#a8c7fa}.assistant{color:#e8e8e8}.tool{color:#7b7b7b;font-size:12px}
.tool[data-pending="1"]{color:#a8c7fa}.tool[data-phase="done"]{color:#8fbf9f}
.tool[data-phase="failed"]{color:#ffb4bc}.tool[data-phase="stopped"]{color:#c9a86a}
#bar{display:flex;border-top:1px solid #2a2a2e;padding:10px;max-width:860px;width:100%;margin:auto}
input{flex:1;background:#18181b;border:1px solid #333;border-radius:8px;color:#fff;
padding:10px 12px;font:inherit;outline:none}input:focus{border-color:#666}
button{background:#28282c;color:#ddd;border:1px solid #444;border-radius:8px;margin-left:8px;
padding:8px 14px;font:inherit;cursor:pointer}button:disabled{opacity:.45;cursor:default}
button.stop{background:#3a2428;color:#ffb4bc;border-color:#5b333a}
#top{position:fixed;top:10px;right:14px;z-index:2;font-size:12px;display:flex;gap:12px;align-items:center}
#top a,#top button{color:#8fa8c7;text-decoration:none;background:none;border:0;padding:0;margin:0;font-size:12px;cursor:pointer}
#who{color:#9a9aa0}#log{padding-top:42px}
</style>
</head>
<body>
<div id="top"><span id="who"></span><a id="admin" class="hidden" href="/admin">admin</a><button id="signout" type="button">sign out</button></div>
<div id="log"></div>
<div id="bar"><input id="text" autofocus placeholder="message" autocomplete="off"><button id="send">send</button><button id="stop" class="stop" disabled>stop</button></div>
<script>
const log=document.getElementById('log'),input=document.getElementById('text');
const sendBtn=document.getElementById('send'),stopBtn=document.getElementById('stop');
const who=document.getElementById('who');
let session=sessionStorage.getItem('session')||'',busy=false,controller=null,stopped=false;
function toLogin(){location.replace('/login?next='+encodeURIComponent(location.pathname+location.search))}
async function authFetch(url,options={}){
  const response=await fetch(url,Object.assign({},options,{credentials:'include'}));
  if(response.status===401){toLogin();throw new Error('sign in required')}
  return response;
}
const LABELS={
  wireup_status:'Checking status',wireup_list_projects:'Listing projects',
  wireup_select_project:'Selecting project',wireup_create_project:'Creating project',
  wireup_read_project:'Reading project',wireup_search_components:'Searching components',
  wireup_add_component:'Adding component',wireup_modify_component:'Updating component',
  wireup_remove_component:'Removing component',wireup_set_board:'Setting board',
  wireup_connect_wire:'Connecting wire',wireup_wire_circuit:'Wiring circuit',
  wireup_remove_wire:'Removing wire',wireup_validate_circuit:'Validating circuit',
  wireup_analyze_preflight:'Checking power and pins',wireup_generate_bom:'Generating parts list',
  wireup_generate_firmware:'Generating firmware',wireup_read_firmware:'Reading firmware',
  wireup_edit_firmware:'Editing firmware',wireup_read_compiler_errors:'Reading compiler errors',
  wireup_run_simulation:'Running simulation',wireup_stop_simulation:'Stopping simulation',
  wireup_read_serial:'Reading serial data',wireup_send_serial:'Sending serial data',
  wireup_verify_behavior:'Verifying behavior',
  read:'Reading file',write:'Writing file',edit:'Editing file',glob:'Finding files',
  grep:'Searching files',shell:'Running command',execute:'Running tool script'
};
function label(name){
  if(LABELS[name])return LABELS[name];
  const base=String(name||'tool').replace(/^wireup_/,'').replace(/[_-]+/g,' ').trim();
  return base ? base.charAt(0).toUpperCase()+base.slice(1) : 'Tool';
}
function add(text,cls){
  const d=document.createElement('div');d.className=cls;d.textContent=text;
  log.appendChild(d);log.scrollTop=log.scrollHeight;return d;
}
function setBusy(value){busy=value;sendBtn.disabled=value;stopBtn.disabled=!value}
function finishTools(phase){
  document.querySelectorAll('.tool[data-pending="1"]').forEach(el=>{
    el.textContent=label(el.dataset.name)+' — '+phase;
    el.dataset.pending='';el.dataset.phase=phase;
  });
}
function noteStopped(){
  if(stopped)return;
  stopped=true;finishTools('stopped');add('Agent stopped','tool');
}
function stop(){
  if(!busy)return;
  if(controller)controller.abort();
  noteStopped();
  authFetch('/api/session/'+session+'/interrupt',{method:'POST'}).catch(()=>{});
}
async function send(){
  if(busy||!input.value.trim())return;
  const value=input.value;input.value='';setBusy(true);stopped=false;
  controller=new AbortController();add(value,'user');
  const line=add('','assistant');
  try{
    const res=await authFetch('/api/chat',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({message:value,session_id:session}),signal:controller.signal});
    if(!res.ok||!res.body)throw new Error('Agent replied HTTP '+res.status+' — '+(await res.text()));
    const reader=res.body.getReader(),decoder=new TextDecoder();let buffer='';
    for(;;){const chunkResult=await reader.read();if(chunkResult.done)break;
      buffer+=decoder.decode(chunkResult.value,{stream:true});
      let index;while((index=buffer.indexOf('\\n'))>=0){
        const raw=buffer.slice(0,index);buffer=buffer.slice(index+1);
        if(!raw.startsWith('data: '))continue;
        const event=JSON.parse(raw.slice(6));
        if(event.session_id)session=event.session_id,sessionStorage.setItem('session',session);
        if(event.type==='token')line.textContent+=event.text;
        if(event.type==='done'&&!line.textContent&&!stopped&&event.text)line.textContent=event.text;
        if(event.type==='tool_start'){
          const name=event.name||'tool';const tool=add(label(name)+' — running','tool');
          tool.dataset.name=name;tool.dataset.pending='1';
        }
        if(event.type==='tool_end'){
          const name=event.name||'tool';
          const tool=[...document.querySelectorAll('.tool[data-pending="1"]')]
            .find(el=>el.dataset.name===name);
          if(tool){
            const phase=event.ok===false?'failed':'done';
            tool.textContent=label(name)+' — '+phase;
            tool.dataset.pending='';tool.dataset.phase=phase;
          }
        }
        if(event.type==='cancelled')noteStopped();
        if(event.type==='question'){
          const q=(event.questions||[]).map(x=>x.question||x.header||'').join('\\n');
          const answer=prompt(q||'answer');
          authFetch('/api/session/'+session+'/answer',{method:'POST',
            headers:{'Content-Type':'application/json'},body:JSON.stringify({answer:answer||''})});
        }
        if(event.type==='error')add(event.error,'tool');
      }
    }
  }catch(error){if(!stopped&&error.message!=='sign in required')add(String(error),'tool')}
  finally{controller=null;setBusy(false)}
}
sendBtn.onclick=send;
stopBtn.onclick=stop;
input.addEventListener('keydown',event=>{if(event.key==='Enter')send()});
document.getElementById('signout').onclick=async()=>{
  await fetch('/api/logout',{method:'POST',credentials:'include'}).catch(()=>{});
  sessionStorage.removeItem('session');toLogin();
};
(async()=>{
  try{
    const response=await fetch('/api/me',{credentials:'include'});
    if(!response.ok)return toLogin();
    const me=await response.json();
    who.textContent=me.email;
    if(me.admin)document.getElementById('admin').classList.remove('hidden');
  }catch(error){toLogin()}
})();
</script>
</body>
</html>
"""
