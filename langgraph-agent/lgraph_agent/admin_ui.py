"""Small dependency-free admin page for managing agent email/password accounts."""

ADMIN_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>agent admin</title>
<style>
:root{color-scheme:dark;font:14px/1.5 ui-sans-serif,system-ui,-apple-system,sans-serif}
*{box-sizing:border-box}body{margin:0;background:#0e0e10;color:#ededed;padding:28px}
main{max-width:900px;margin:auto}h1{font-size:20px;margin:0 0 6px}h2{font-size:15px;margin:26px 0 10px}
p.sub{color:#9a9aa0;margin:0 0 22px}.card{background:#17171a;border:1px solid #2a2a2e;border-radius:10px;padding:16px}
label{display:block;color:#a8a8ae;margin:0 0 5px}input{width:100%;background:#101012;border:1px solid #333;
border-radius:7px;color:#fff;padding:9px 10px;font:inherit;outline:none}input:focus{border-color:#777}
.row{display:flex;gap:10px;align-items:flex-end;flex-wrap:wrap}.row>div{flex:1;min-width:180px}
button{background:#28282c;color:#ddd;border:1px solid #444;border-radius:7px;padding:8px 12px;font:inherit;cursor:pointer}
button.primary{background:#2d5fa8;border-color:#4378c7;color:#fff}button.danger{background:#3a2428;color:#ffb4bc;border-color:#5b333a}
button:disabled{opacity:.45;cursor:default}.hidden{display:none!important}
.error{color:#ffb4bc;margin-top:10px}.notice{color:#8fbf9f;margin-top:10px}
table{width:100%;border-collapse:collapse;margin-top:12px}th,td{text-align:left;padding:9px 8px;border-bottom:1px solid #2a2a2e;vertical-align:middle}
th{color:#9a9aa0;font-weight:500;font-size:12px;text-transform:uppercase;letter-spacing:.04em}
td.actions{white-space:nowrap}td.actions button{padding:5px 8px;margin-right:5px;font-size:12px}
code{font:12px ui-monospace,SFMono-Regular,Menlo,monospace}
.badge{font-size:11px;padding:2px 7px;border-radius:99px;background:#203020;color:#9fd0a5}
.badge.off{background:#3a2428;color:#ffb4bc}.badge.admin{background:#203048;color:#a8c7fa}
a{color:#a8c7fa}
</style>
</head>
<body>
<main>
<h1>WireUp agent — accounts</h1>
<p class="sub">Only these email accounts can use the agent and WireUp tools. <a href="/">chat UI</a></p>

<section id="forbidden" class="card hidden">
  <p>This account is not an administrator. <a href="/">Return to the agent</a>.</p>
</section>

<section id="panel" class="hidden">
  <div class="card">
    <h2>Add a person</h2>
    <form id="add-form">
      <div class="row">
        <div><label for="email">Email</label><input id="email" type="email" required placeholder="person@example.com"></div>
        <div><label for="name">Display name (optional)</label><input id="name" placeholder="Ada"></div>
        <div><label for="password">Password</label><input id="password" type="password" minlength="8" required autocomplete="new-password"></div>
        <button class="primary" type="submit">Create account</button>
      </div>
      <div id="add-error" class="error hidden"></div>
      <div id="add-notice" class="notice hidden"></div>
    </form>
  </div>

  <h2>Accounts</h2>
  <div class="card">
    <table><thead><tr><th>Email</th><th>Name</th><th>Status</th><th>Last sign in</th><th>Actions</th></tr></thead>
    <tbody id="rows"><tr><td colspan="5">Loading…</td></tr></tbody></table>
    <div id="list-error" class="error hidden"></div>
  </div>
</section>
</main>
<script>
const $=id=>document.getElementById(id);
function showError(id,message){const el=$(id);el.textContent=message||'';el.classList.toggle('hidden',!message)}
function esc(value){return String(value||'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
async function api(path,options={}){
  const response=await fetch(path,Object.assign({},options,{credentials:'include',
    headers:Object.assign({'Content-Type':'application/json'},options.headers||{})}));
  if(response.status===401){location.replace('/login?next='+encodeURIComponent(location.pathname));throw new Error('Sign in again.')}
  let data={};try{data=await response.json()}catch(e){}
  if(!response.ok)throw new Error(data.detail||('HTTP '+response.status));
  return data;
}
async function refresh(){
  try{
    const data=await api('/api/admin/users');
    $('rows').innerHTML=data.users.map(user=>{
      const status=user.admin?'<span class="badge admin">admin</span>':
        (user.active?'<span class="badge">active</span>':'<span class="badge off">disabled</span>');
      const toggle=user.admin?'':
        '<button data-action="toggle" data-id="'+user.id+'" data-active="'+(user.active?'1':'0')+'">'+
        (user.active?'Disable':'Enable')+'</button>';
      const reset=user.admin?'':'<button data-action="reset" data-id="'+user.id+'" data-email="'+esc(user.email)+'">Reset password</button>';
      const remove=user.admin?'':'<button class="danger" data-action="remove" data-id="'+user.id+'">Remove</button>';
      return '<tr><td><code>'+esc(user.email)+'</code></td><td>'+esc(user.name)+'</td><td>'+status+'</td>'+
        '<td>'+esc(user.last_login_at||'never')+'</td><td class="actions">'+reset+toggle+remove+'</td></tr>';
    }).join('')||'<tr><td colspan="5">No accounts yet.</td></tr>';
    showError('list-error','');
  }catch(error){showError('list-error',error.message)}
}
$('add-form').onsubmit=async event=>{
  event.preventDefault();showError('add-error','');showError('add-notice','');
  try{
    await api('/api/admin/users',{method:'POST',body:JSON.stringify({
      email:$('email').value.trim(),name:$('name').value,password:$('password').value})});
    $('email').value='';$('name').value='';$('password').value='';
    showError('add-notice','Account created. '+($('email').value||'')+' can now sign in.');
    $('add-notice').textContent='Account created. The person can sign in with that email and password.';
    $('add-notice').classList.remove('hidden');
    await refresh();
  }catch(error){showError('add-error',error.message)}
};
$('rows').onclick=async event=>{
  const button=event.target.closest('button[data-action]');if(!button)return;
  const id=button.dataset.id,action=button.dataset.action;
  try{
    if(action==='reset'){
      const password=prompt('New password for '+button.dataset.email+' (at least 8 characters)');
      if(!password)return;
      await api('/api/admin/users/'+encodeURIComponent(id)+'/password',{method:'POST',
        body:JSON.stringify({password:password})});
    }else if(action==='toggle'){
      await api('/api/admin/users/'+encodeURIComponent(id),{method:'PATCH',
        body:JSON.stringify({active:button.dataset.active!=='1'})});
    }else if(action==='remove'){
      if(!confirm('Remove this account?'))return;
      await api('/api/admin/users/'+encodeURIComponent(id),{method:'DELETE'});
    }
    await refresh();
  }catch(error){showError('list-error',error.message)}
};
(async()=>{
  try{
    const me=await api('/api/me');
    if(!me.admin){$('forbidden').classList.remove('hidden');return}
    $('panel').classList.remove('hidden');await refresh();
  }catch(error){
    if(error.message!=='Sign in again.')showError('list-error',error.message);
  }
})();
</script>
</body>
</html>
"""
