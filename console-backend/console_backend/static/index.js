// ---- base64url / base64 helpers ------------------------------------------------
const b64urlToBuf = s => {
  s = s.replace(/-/g, '+').replace(/_/g, '/');
  s += '='.repeat((4 - s.length % 4) % 4);
  const bin = atob(s), buf = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) buf[i] = bin.charCodeAt(i);
  return buf.buffer;
};
const bufToB64url = buf => {
  const bytes = new Uint8Array(buf); let bin = '';
  for (const b of bytes) bin += String.fromCharCode(b);
  return btoa(bin).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
};

const log = (msg, cls) => {
  const el = document.getElementById('log');
  const line = document.createElement('div');
  if (cls) line.className = cls;
  line.textContent = new Date().toLocaleTimeString() + '  ' + msg;
  el.appendChild(line); el.scrollTop = el.scrollHeight;
};
const errText = async r => { try { return (await r.json()).detail || r.statusText; }
                             catch (e) { return r.statusText; } };

// ---- WebAuthn response packers -------------------------------------------------
function packAttestation(cred) {
  return { id: cred.id, rawId: bufToB64url(cred.rawId), type: cred.type,
    response: { clientDataJSON: bufToB64url(cred.response.clientDataJSON),
                attestationObject: bufToB64url(cred.response.attestationObject) } };
}
function packAssertion(asr) {
  const r = asr.response;
  const out = { id: asr.id, rawId: bufToB64url(asr.rawId), type: asr.type,
    response: { clientDataJSON: bufToB64url(r.clientDataJSON),
                authenticatorData: bufToB64url(r.authenticatorData),
                signature: bufToB64url(r.signature) } };
  if (r.userHandle) out.response.userHandle = bufToB64url(r.userHandle);
  return out;
}
function decodeRequestOptions(pk) {
  pk.challenge = b64urlToBuf(pk.challenge);
  if (pk.user) pk.user.id = b64urlToBuf(pk.user.id);
  (pk.excludeCredentials || []).forEach(c => c.id = b64urlToBuf(c.id));
  (pk.allowCredentials || []).forEach(c => c.id = b64urlToBuf(c.id));
  return pk;
}

// ---- session ------------------------------------------------------------------
let ME = null;
async function refreshMe() {
  const r = await fetch('/me');
  if (r.status === 401) { ME = null; renderSession(); return; }
  ME = await r.json(); renderSession();
  loadCliRequest();
}
function renderSession() {
  const inn = !!ME;
  document.getElementById('loginBtn').classList.toggle('hidden', inn);
  document.getElementById('logoutBtn').classList.toggle('hidden', !inn);
  ['enrollSec'].forEach(id => document.getElementById(id).classList.toggle('hidden', !inn));
  document.getElementById('grantSec').classList.toggle('hidden', !(inn && ME.overall_admin));
  if (!inn) { document.getElementById('whoami').textContent = 'Not signed in';
              document.getElementById('roles').textContent = '';
              document.getElementById('cliApproveSec').classList.add('hidden'); return; }
  document.getElementById('whoami').textContent = ME.user;
  document.getElementById('roles').textContent =
    (ME.overall_admin ? 'bits-admin' : 'admin: ' + (ME.admin_groups.join(', ') || 'none'));
  document.getElementById('enrollHint').textContent =
    'Adding another passkey requires step-up with an existing one; your first '
    + 'needs a bits-admin grant.';
}
async function logout() { await fetch('/logout', { method: 'POST' }); await refreshMe(); log('Signed out'); }

// ---- enrolment ----------------------------------------------------------------
async function enroll() {
  const btn = document.getElementById('enrollBtn'); btn.disabled = true;
  try {
    log('Enrol: requesting options…');
    const r = await fetch('/webauthn/register/begin', { method: 'POST' });
    if (!r.ok) { log('Enrol denied: ' + await errText(r), 'err'); return; }
    const opts = await r.json();
    const cred = await navigator.credentials.create({ publicKey: decodeRequestOptions(opts.publicKey) });
    const payload = { attestation: packAttestation(cred) };
    if (opts.stepup) {
      log('Step-up: approve with an existing passkey…');
      const su = await navigator.credentials.get({ publicKey: decodeRequestOptions(opts.stepup) });
      payload.stepup = packAssertion(su);
    }
    const f = await fetch('/webauthn/register/finish',
      { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
    if (!f.ok) { log('Enrol failed: ' + await errText(f), 'err'); return; }
    log('Passkey enrolled ✓', 'ok');
  } catch (e) { log('Enrol error: ' + e, 'err'); }
  finally { btn.disabled = false; }
}

// ---- grant --------------------------------------------------------------------
async function grant() {
  const user = document.getElementById('grantUser').value.trim();
  if (!user) return;
  const r = await fetch('/webauthn/grant',
    { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ user }) });
  log(r.ok ? ('Granted first-passkey enrolment to ' + user + ' ✓') : ('Grant failed: ' + await errText(r)),
      r.ok ? 'ok' : 'err');
}

// ---- CLI cross-device approval ------------------------------------------------
let CLI_REQ = null;
const cliReqId = () => new URLSearchParams(location.search).get('approve');
async function loadCliRequest() {
  const id = cliReqId(); if (!id || !ME) return;
  const sec = document.getElementById('cliApproveSec');
  const info = document.getElementById('cliInfo'), btn = document.getElementById('cliApproveBtn');
  sec.classList.remove('hidden');
  const r = await fetch('/sign/cli/' + encodeURIComponent(id));
  if (!r.ok) { info.textContent = 'Cannot load request: ' + await errText(r); btn.disabled = true; return; }
  const req = await r.json();
  if (req.status !== 'pending') { info.textContent = 'This request is ' + req.status + '.'; btn.disabled = true; return; }
  CLI_REQ = req; btn.disabled = false;
  info.textContent = 'groups: ' + req.groups.join(', ') + '  •  digest ' + req.digest.slice(0, 16) + '…';
  document.getElementById('cliManifest').textContent = req.manifest;
}
async function cliApprove() {
  const id = cliReqId(); const btn = document.getElementById('cliApproveBtn'); btn.disabled = true;
  try {
    const asr = await navigator.credentials.get({ publicKey: decodeRequestOptions(CLI_REQ.publicKey) });
    const r = await fetch('/sign/cli/' + encodeURIComponent(id) + '/approve',
      { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ assertion: packAssertion(asr) }) });
    if (!r.ok) { log('CLI approve failed: ' + await errText(r), 'err'); btn.disabled = false; return; }
    log('CLI request signed ✓ — the terminal will pick it up.', 'ok');
    document.getElementById('cliInfo').textContent = 'Signed ✓ — you can close this.';
  } catch (e) { log('CLI approve error: ' + e, 'err'); btn.disabled = false; }
}

if (!window.PublicKeyCredential) log('This browser has no WebAuthn support.', 'err');
refreshMe();

// No inline handlers: the page's policy allows scripts from this origin only.
const onClick = (id, fn) => document.getElementById(id).addEventListener('click', fn);
onClick('loginBtn', () => { location = '/login'; });
onClick('logoutBtn', logout);
onClick('enrollBtn', enroll);
onClick('grantBtn', grant);
onClick('cliApproveBtn', cliApprove);
