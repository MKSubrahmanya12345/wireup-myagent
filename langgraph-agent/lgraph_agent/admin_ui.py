"""Small dependency-free admin page for managing the agent allowlist."""

ADMIN_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>agent admin</title>
<style>
:root{color-scheme:dark;font:14px/1.5 ui-sans-serif,system-ui,-apple-system,sans-serif}
*{box-sizing:border-box}body{margin:0;background:#0e0e10;color:#ededed;padding:28px}
main{max-width:860px;margin:auto}h1{font-size:20px;margin:0 0 6px}h2{font-size:15px;margin:26px 0 10px}
p.sub{color:#9a9aa0;margin:0 0 22px}.card{background:#17171a;border:1px solid #2a2a2e;border-radius:10px;padding:16px}
label{display:block;color:#a8a8ae;margin:0 0 5px}input{width:100%;background:#101012;border:1px solid #333;
border-radius:7px;color:#fff;padding:9px 10px;font:inherit;outline:none}input:focus{border-color:#777}
.row{display:flex;gap:10px;align-items:flex-end;flex-wrap:wrap}.row>div{flex:1;min-width:190px}
button{background:#28282c;color:#ddd;border:1px solid #444;border-radius:7px;padding:8px 12px;font:inherit;cursor:pointer}
button.primary{background:#2d5fa8;border-color:#4378c7;color:#fff}button.danger{background:#3a2428;color:#ffb4bc;border-color:#5b333a}
button:disabled{opacity:.45;cursor:default}.hidden{display:none!important}
.error{color:#ffb4bc;margin-top:10px}.notice{color:#8fbf9f;margin-top:10px}
table{width:100%;border-collapse:collapse;margin-top:12px}th,td{text-align:left;padding:9px 8px;border-bottom:1px solid #2a2a2e;vertical-align:middle}
th{color:#9a9aa0;font-weight:500;font-size:12px;text-transform:uppercase;letter-spacing:.04em}
td.actions{white-space:nowrap}td.actions button{padding:5px 8px;margin-right:5px;font-size:12px}
code,textarea{font:12px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace}textarea{width:100%;height:110px;
background:#101012;border:1px solid #333;border-radius:7px;color:#a8c7fa;padding:10px;resize:vertical}
.badge{font-size:11px;padding:2px 7px;border-radius:99px;background:#203020;color:#9fd0a5}
.badge.off{background:#3a2428;color:#ffb4bc}a{color:#a8c7fa}
</style>
</head>
<body>
<main>
  <h1>WireUp agent — access control</h1>
  <p class="sub">Only people on this list can use the hosted agent. <a href="/">chat UI</a></p>

  <section id="login" class="card">
    <form id="login-form">
      <label for="password">Admin password</label>
      <div class="row"><div><input id="password" type="password" autocomplete="current-password" required></div>
      <button class="primary" type="submit">Sign in</button></div>
      <div id="login-error" class="error hidden"></div>
    </form>
  </section>

  <section id="panel" class="hidden">
    <div class="card">
      <h2>Add a person</h2>
      <form id="add-form">
        <div class="row">
          <div><label for="identity">Email or username</label><input id="identity" required placeholder="person@example.com"></div>
          <div><label for="name">Display name (optional)</label><input id="name" placeholder="Ada"></div>
          <button class="primary" type="submit">Allow and generate token</button>
        </div>
        <div id="add-error" class="error hidden"></div>
      </form>
      <div id="new-token" class="hidden">
        <p class="notice">Copy this token now. It is shown only once.</p>
        <textarea id="token-value" readonly></textarea>
      </div>
    </div>

    <h2>Allowed people</h2>
    <div class="card">
      <table><thead><tr><th>Identity</th><th>Name</th><th>Status</th><th>Last used</th><th>Actions</th></tr></thead>
      <tbody id="rows"><tr><td colspan="5">Loading…</td></tr></tbody></table>
      <div id="list-error" class="error hidden"></div>
    </div>
  </section>
</main>
<script>
const KEY='wireup-agent-admin-token';
let token=localStorage.getItem(KEY)||'';
const $=id=>document.getElementById(id);
function showError(id,message){const el=$(id);el.textContent=message||'';el.classList.toggle('hidden',!message)}
function authHeaders(extra={}){return token?Object.assign({'Authorization':'Bearer '+token},extra):extra}
async function api(path,options={}){
  const res=await fetch(path,Object.assign({},options,{headers:authHeaders(options.headers||{})}));
  if(res.status===401){token='';localStorage.removeItem(KEY);showPanel(false);throw new Error('Session expired; sign in again.')}
  let data={};try{data=await res.json()}catch(e){}
  if(!res.ok)throw new Error(data.detail||('HTTP '+res.status));
  return data;
}
function showPanel(visible){$('login').classList.toggle('hidden',visible);$('panel').classList.toggle('hidden',!visible)}
async function refresh(){
  try{
    const data=await api('/api/admin/allowlist');
    const rows=data.users.map(user=>{
      const status=user.active?'<span class="badge">allowed</span>':'<span class="badge off">revoked</span>';
      const toggle=user.active?'Revoke':'Restore';
      return '<tr><td><code>'+esc(user.identity)+'</code></td><td>'+esc(user.name||'')+'</td><td>'+status+'</td>'+
        '<td>'+esc(user.last_used_at||'never')+'</td><td class="actions">'+
        '<button data-action="rotate" data-id="'+user.id+'">New token</button>'+
        '<button data-action="toggle" data-id="'+user.id+'" data-active="'+(user.active?'1':'0')+'">'+toggle+'</button>'+
        '<button class="danger" data-action="remove" data-id="'+user.id+'">Remove</button></td></tr>';
    }).join('');
    $('rows').innerHTML=rows||'<tr><td colspan="5">No one is allowed yet.</td></tr>';
    showError('list-error','');
  }catch(error){showError('list-error',error.message)}
}
function esc(value){return String(value).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
$('login-form').onsubmit=async event=>{
  event.preventDefault();showError('login-error','');
  try{
    const res=await fetch('/api/admin/login',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({password:$('password').value})});
    const data=await res.json();
    if(!res.ok)throw new Error(data.detail||('HTTP '+res.status));
    token=data.token||'';localStorage.setItem(KEY,token);$('password').value='';showPanel(true);await refresh();
  }catch(error){showError('login-error',error.message)}
};
$('add-form').onsubmit=async event=>{
  event.preventDefault();showError('add-error','');
  try{
    const data=await api('/api/admin/allowlist',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({identity:$('identity').value,name:$('name').value})});
    $('token-value').value=data.token||'';$('new-token').classList.remove('hidden');
    $('identity').value='';$('name').value='';await refresh();
  }catch(error){showError('add-error',error.message)}
};
$('rows').onclick=async event=>{
  const button=event.target.closest('button[data-action]');if(!button)return;
  const id=button.dataset.id,action=button.dataset.action;
  try{
    if(action==='rotate'){
      const data=await api('/api/admin/allowlist/'+encodeURIComponent(id)+'/rotate',{method:'POST'});
      $('token-value').value=data.token||'';$('new-token').classList.remove('hidden');
    }else if(action==='toggle'){
      const next=button.dataset.active!=='1';
      await api('/api/admin/allowlist/'+encodeURIComponent(id),{method:'PATCH',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({active:next})});
    }else if(action==='remove'){
      await api('/api/admin/allowlist/'+encodeURIComponent(id),{method:'DELETE'});
    }
    await refresh();
  }catch(error){showError('list-error',error.message)}
};
(async()=>{
  if(!token)return showPanel(false);
  try{await api('/api/admin/session');showPanel(true);await refresh()}
  catch(error){showPanel(false)}
})();
</script>
</body>
</html>
"""
