"""A self-contained Bedrock debug page served by the backend itself.

Why an HTML page and not only the React panel: the panel only exists after the
frontend is rebuilt and redeployed. When the API/backend is already on the new
commit but the deployed bundle is not, the operator sees the *old* chat with no
debugger at all. This page needs nothing but the backend URL, so it works
against exactly the process that answers the chat.

It renders no secrets: the JSON endpoint it calls returns names, lengths and
SHA-256 fingerprints only. The page's own JavaScript carries the user's JWT
(from localStorage, or pasted) to the same-origin API.
"""

from __future__ import annotations

HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>WireUp · AWS Bedrock debug</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body { margin: 0; background: #0f1012; color: #e6e7ea;
         font: 13px/1.5 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
  .wrap { max-width: 1040px; margin: 0 auto; padding: 24px 16px 64px; }
  h1 { font-size: 18px; margin: 0 0 4px; font-family: system-ui, sans-serif; }
  .sub { color: #6b6e76; margin: 0 0 16px; }
  .row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 12px; }
  button { background: #1e2024; color: #e6e7ea; border: 1px solid #33353b;
           border-radius: 8px; padding: 6px 10px; font: inherit; cursor: pointer; }
  button:hover { background: #26282d; }
  button.primary { background: #fff; color: #000; border-color: #fff; }
  input { background: #151619; color: #e6e7ea; border: 1px solid #33353b;
          border-radius: 8px; padding: 6px 8px; font: inherit; min-width: 280px; }
  .pill { display: inline-block; border-radius: 999px; padding: 4px 10px; font-size: 12px; }
  .ok { background: #0f2e1d; color: #8ee0b0; border: 1px solid #1f5c3a; }
  .bad { background: #33141a; color: #ff9fb0; border: 1px solid #6b2534; }
  .warn { background: #33290f; color: #ffd48a; border: 1px solid #6b5425; }
  section { border: 1px solid #28292e; background: #151619; border-radius: 12px;
            padding: 12px 14px; margin: 12px 0; }
  section h2 { font-size: 12px; text-transform: uppercase; letter-spacing: .06em;
               color: #8f929a; margin: 0 0 8px; font-family: system-ui, sans-serif; }
  table { width: 100%; border-collapse: collapse; }
  td, th { text-align: left; padding: 3px 6px; border-bottom: 1px solid #232429;
           vertical-align: top; font-size: 12px; }
  th { color: #6b6e76; font-weight: 500; }
  code { color: #c9cdd2; }
  ul { margin: 0; padding-left: 18px; }
  li { margin: 3px 0; }
  .muted { color: #6b6e76; }
  .err { color: #ff9fb0; }
  pre { white-space: pre-wrap; word-break: break-word; background: #111216;
        border: 1px solid #28292e; border-radius: 8px; padding: 10px; max-height: 420px;
        overflow: auto; font-size: 11px; }
  .kv { display: grid; grid-template-columns: 220px 1fr; gap: 2px 12px; }
  .kv span:first-child { color: #6b6e76; }
</style>
</head>
<body>
<div class="wrap">
  <h1>AWS Bedrock debug</h1>
  <p class="sub">Everything the backend process answering the chat can see. Names, lengths and
  fingerprints only — never a secret value.</p>

  <div class="row">
    <span id="verdict" class="pill warn">reading…</span>
    <button id="refresh">Refresh</button>
    <button id="probe">Test live call</button>
    <button id="copy">Copy JSON</button>
  </div>

  <div class="row">
    <input id="token" type="password" placeholder="Paste your WireUp auth token (Bearer JWT)" autocomplete="off" />
    <span class="muted">prefilled from localStorage when this origin is signed in</span>
  </div>

  <div id="out"></div>
</div>
<script>
(() => {
  const tokenInput = document.getElementById('token');
  const out = document.getElementById('out');
  const verdict = document.getElementById('verdict');
  let report = null;

  try { tokenInput.value = localStorage.getItem('wireup_auth_token') || ''; } catch (e) {}

  const esc = value => String(value == null ? '' : value)
    .replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
  const kv = obj => Object.entries(obj || {})
    .map(([k, v]) => `<span>${esc(k)}</span><span>${esc(typeof v === 'object' ? JSON.stringify(v) : v)}</span>`)
    .join('');

  async function load(probe) {
    verdict.className = 'pill warn';
    verdict.textContent = probe ? 'testing…' : 'reading…';
    const headers = { 'content-type': 'application/json' };
    const token = tokenInput.value.trim();
    if (token) headers.Authorization = 'Bearer ' + token.replace(/^Bearer\\s+/i, '');
    try {
      const response = await fetch('/api/agent/bedrock/diagnostics' + (probe ? '?probe=1' : ''),
                                   { headers });
      const text = await response.text();
      if (!response.ok) {
        verdict.className = 'pill bad';
        verdict.textContent = 'HTTP ' + response.status;
        out.innerHTML = `<section><h2>Request failed</h2><p class="err">${esc(text.slice(0, 800))}</p>
          <p class="muted">401/403 means the token is missing or expired — sign in on this origin
          and reload, or paste a fresh token above.</p></section>`;
        return;
      }
      report = JSON.parse(text);
      render(report);
    } catch (error) {
      verdict.className = 'pill bad';
      verdict.textContent = 'error';
      out.innerHTML = `<section><h2>Request failed</h2><p class="err">${esc(error)}</p></section>`;
    }
  }

  function render(data) {
    const ok = data.configured && !(data.probe && data.probe.ok === false);
    verdict.className = 'pill ' + (data.configured ? 'ok' : 'bad');
    verdict.textContent = data.configured
      ? `configured · ${data.region} · ${data.auth}`
      : 'NOT configured';

    const issues = (data.issues || []).map(issue => `
      <li><strong class="${(issue.severity === 'error') ? 'err' : ''}">${esc(issue.message)}</strong>
        ${issue.fix ? `<div class="muted">fix: ${esc(issue.fix)}</div>` : ''}
        <div class="muted">${esc(issue.code)}</div></li>`).join('');

    const rows = (data.variables || []).map(row => `
      <tr><td><code>${esc(row.field)}</code></td>
          <td>${row.present ? `<span class="ok-pill">set (${row.length})</span>` : '<span class="err">missing</span>'}</td>
          <td>${esc(row.source || '—')}</td>
          <td class="muted">${esc(row.fingerprint || '')}${row.normalised ? ' · normalised' : ''}</td>
          <td class="muted">${esc((row.aliases || []).join(' / '))}</td></tr>`).join('');

    const probe = data.probe ? `
      <section><h2>Live call</h2>
        <p class="${data.probe.ok ? '' : 'err'}"><strong>${data.probe.ok ? 'OK' : 'FAILED'}</strong>
        · ${esc(data.probe.model || '')} · ${esc(data.probe.transport || '')}
        · ${esc(data.probe.elapsed_ms || 0)} ms</p>
        ${data.probe.reply ? `<p>reply: <code>${esc(data.probe.reply)}</code></p>` : ''}
        ${data.probe.error ? `<p class="err">${esc(data.probe.error)}</p>` : ''}
        ${data.probe.error_code ? `<p>code: <code>${esc(data.probe.error_code)}</code></p>` : ''}
        ${data.probe.http_status ? `<p>HTTP: <code>${esc(data.probe.http_status)}</code></p>` : ''}
        ${data.probe.request_id ? `<p>request id: <code>${esc(data.probe.request_id)}</code></p>` : ''}
      </section>` : '';

    out.innerHTML = `
      ${data.region_advice ? `<section><h2>Region / model</h2><p class="warn-box">${esc(data.region_advice)}</p></section>` : ''}
      <section><h2>Verdict</h2>
        <div class="kv">
          ${kv({
            configured: data.configured,
            reason: data.reason || '—',
            region: data.region || '—',
            'region source': data.region_source || '—',
            auth: data.auth || '—',
            'auth source': data.auth_source || '—',
            service: data.service || '—',
            'credential shape': data.credential_shape_suspicious ? 'unusual (see notes)' : 'looks standard',
            via: data.via || '—',
          })}
        </div>
      </section>
      ${issues ? `<section><h2>Issues &amp; fixes</h2><ul>${issues}</ul></section>` : ''}
      <section><h2>Variables</h2>
        <table><thead><tr><th>field</th><th>state</th><th>source</th><th>fingerprint</th><th>accepted names</th></tr></thead>
        <tbody>${rows}</tbody></table>
      </section>
      ${probe}
      <section><h2>Sources</h2><div class="kv">
        ${kv({ 'env files': (data.sources?.env_files || []).map(f => f.path).join(', ') || 'none found',
               'runtime file': data.sources?.runtime_file?.path || '—',
               'runtime set': (data.sources?.runtime_file?.fields || []).join(', ') || '—',
               'secrets json': data.sources?.secrets_json?.present ? data.sources.secrets_json.variable : 'not set',
               'boto3 chain': data.credential_chain?.method || data.credential_chain?.error || 'unknown' })}
      </div></section>
      <section><h2>Process / deploy</h2><div class="kv">${kv(data.runtime || {})}</div></section>
      ${(data.notes || []).length ? `<section><h2>Notes</h2><ul>${data.notes.map(n => `<li>${esc(n)}</li>`).join('')}</ul></section>` : ''}
      ${(data.unknown_variables || []).length ? `<section><h2>Unrecognised AWS variables (typos?)</h2><ul>${
        data.unknown_variables.map(v => `<li>${esc(v.name)} — ${v.empty ? 'empty' : v.length + ' chars'}</li>`).join('')}</ul></section>` : ''}
      <section><h2>Where to plug keys in</h2><ul>${(data.hints || []).map(h => `<li>${esc(h)}</li>`).join('')}</ul></section>
      <section><h2>Raw JSON (safe to paste — no secrets)</h2>
        <pre id="raw">${esc(JSON.stringify(data, null, 2))}</pre></section>`;
  }

  document.getElementById('refresh').onclick = () => load(false);
  document.getElementById('probe').onclick = () => load(true);
  document.getElementById('copy').onclick = async () => {
    if (!report) return;
    try { await navigator.clipboard.writeText(JSON.stringify(report, null, 2)); } catch (e) {}
  };
  load(false);
})();
</script>
</body>
</html>
"""


def debug_page() -> str:
    return HTML
