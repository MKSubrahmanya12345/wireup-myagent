"""Dependency-free email/password sign-in page for the hosted agent."""

LOGIN_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>agent sign in</title>
<style>
:root{color-scheme:dark;font:15px/1.55 ui-sans-serif,system-ui,-apple-system,sans-serif}
*{box-sizing:border-box}body{margin:0;background:#0e0e10;color:#ededed;display:flex;
align-items:center;justify-content:center;min-height:100vh;padding:22px}
main{width:100%;max-width:380px;background:#17171a;border:1px solid #2a2a2e;border-radius:12px;padding:24px}
h1{font-size:20px;margin:0 0 4px}p{color:#9a9aa0;margin:0 0 20px;font-size:13px}
label{display:block;color:#a8a8ae;margin:14px 0 6px;font-size:13px}
input{width:100%;background:#101012;border:1px solid #333;border-radius:8px;color:#fff;
padding:10px 12px;font:inherit;outline:none}input:focus{border-color:#777}
button{width:100%;margin-top:20px;background:#2d5fa8;border:1px solid #4378c7;color:#fff;
border-radius:8px;padding:10px 12px;font:inherit;cursor:pointer}button:disabled{opacity:.5;cursor:default}
.error{color:#ffb4bc;font-size:13px;margin-top:14px;min-height:20px}
</style>
</head>
<body>
<main>
<h1>WireUp agent</h1>
<p>Sign in with the email and password your administrator gave you.</p>
<form id="login">
<label for="email">Email</label>
<input id="email" type="email" autocomplete="username" required autofocus>
<label for="password">Password</label>
<input id="password" type="password" autocomplete="current-password" required>
<button type="submit">Sign in</button>
<div id="error" class="error" role="alert"></div>
</form>
</main>
<script>
const $ = id => document.getElementById(id);
$('login').onsubmit = async event => {
  event.preventDefault();
  $('error').textContent = '';
  const button = event.target.querySelector('button');
  button.disabled = true;
  try{
    const response = await fetch('/api/login', {
      method:'POST', credentials:'include', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({
        email:$('email').value.trim(),
        password:$('password').value,
        next:new URLSearchParams(location.search).get('next') || '/'
      })
    });
    const data = await response.json().catch(()=>({}));
    if(!response.ok) throw new Error(data.detail || ('HTTP '+response.status));
    location.replace(data.redirect_to || '/');
  }catch(error){
    $('error').textContent = error.message || 'Sign in failed';
    button.disabled = false;
  }
};
</script>
</body>
</html>
"""
