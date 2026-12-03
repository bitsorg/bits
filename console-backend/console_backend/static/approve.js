'use strict';
// Same-origin backend (this page is served BY the backend), so fetches are relative
// and need no bearer — the passkey assertion is the authorization.
const $ = id => document.getElementById(id);
// Three modes: ?approve=<id> signs a manifest (/sign/cli); ?preapprove=<id>
// pre-approves a build for later signing by the manifests CI (/preapprove/cli);
// ?store=<id> gives `bits login` a store token (/store/cli).
const params = new URLSearchParams(location.search);
const PRE = params.has('preapprove');
const STORE = !PRE && params.has('store');
const reqId = PRE ? params.get('preapprove') : STORE ? params.get('store') : params.get('approve');
const API = PRE ? '/preapprove/cli/' : STORE ? '/store/cli/' : '/sign/cli/';
const SEC = PRE ? 'preSec' : STORE ? 'storeSec' : 'reqSec';

const log = (msg, cls) => {
  const line = document.createElement('div');
  if (cls) line.className = cls;
  line.textContent = new Date().toLocaleTimeString() + '  ' + msg;
  $('log').appendChild(line); $('log').scrollTop = $('log').scrollHeight;
};
const setStatus = (msg, cls) => { $('status').textContent = msg; $('status').className = cls || ''; };
const errText = async r => { try { return (await r.json()).detail || r.statusText; }
                             catch (e) { return r.statusText; } };

// base64url <-> ArrayBuffer, and WebAuthn assertion packing (standard).
const b64urlToBuf = s => {
  s = s.replace(/-/g, '+').replace(/_/g, '/'); s += '='.repeat((4 - s.length % 4) % 4);
  const bin = atob(s), buf = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) buf[i] = bin.charCodeAt(i);
  return buf.buffer;
};
const bufToB64url = buf => {
  const bytes = new Uint8Array(buf); let bin = '';
  for (const b of bytes) bin += String.fromCharCode(b);
  return btoa(bin).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
};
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
  (pk.allowCredentials || []).forEach(c => c.id = b64urlToBuf(c.id));
  return pk;
}

let REQ = null;
// Where the request came from and when, as the backend saw it: not the terminal's word.
const showSeen = (id, seen) => {
  const s = seen || {};
  $(id).textContent = (s.address || '(unknown)')
    + (s.asked_ms ? ', at ' + new Date(s.asked_ms).toLocaleTimeString() : '');
};
async function load() {
  if (!window.PublicKeyCredential) { setStatus('This browser has no passkey (WebAuthn) support.', 'err'); return; }
  if (!reqId) { setStatus('No request id in the link.', 'err'); return; }
  let r;
  if (PRE) { document.title = 'bits — approve build'; $('title').textContent = 'Approve build signing'; }
  if (STORE) { document.title = 'bits — login'; $('title').textContent = 'Approve a bits login'; }
  try { r = await fetch(API + encodeURIComponent(reqId)); }
  catch (e) { setStatus('Cannot reach the signing backend. On CERN Wi-Fi/VPN?', 'err'); return; }
  if (!r.ok) { setStatus('Cannot load request: ' + await errText(r), 'err'); return; }
  const req = await r.json();
  if (req.status !== 'pending') {
    const done = ['signed', 'approved', 'delivered'].includes(req.status);
    setStatus('This request is ' + req.status + '.', done ? 'ok' : 'err'); return;
  }
  REQ = req;
  if (PRE) { showPre(req); return; }
  if (STORE) { showStore(req); return; }
  $('groups').textContent = (req.groups || []).join(', ') || '(none)';
  $('digest').textContent = req.digest;
  $('manifest').textContent = req.manifest;
  showSeen('signSeen', req.seen);
  setStatus('Ready to approve.', '');
  $('reqSec').classList.remove('hidden');
}

function showStore(req) {
  if (req.group) {
    $('storeGroup').textContent = req.group;
    $('storeHours').textContent = String(req.hours);
  } else {                       // a console session only
    $('storeWhat').classList.add('hidden'); $('storeGroupLine').classList.add('hidden');
    $('storeBtn').textContent = 'Log the terminal in';
  }
  $('sessionHours').textContent = String(req.session_hours);
  const rb = req.requested_by || {};
  $('storeFrom').textContent = [rb.user, rb.host].filter(Boolean).join(' @ ') || '(not given)';
  showSeen('storeSeen', req.seen);
  setStatus('Ready to approve.', '');
  $('storeSec').classList.remove('hidden');
}

function showPre(req) {
  $('preBuild').textContent = req.build_id;
  $('preGroups').textContent = (req.groups || []).join(', ');
  const rb = req.requested_by || {};
  $('preFrom').textContent = [rb.user, rb.host].filter(Boolean).join(' @ ') || '(not given)';
  showSeen('preSeen', req.seen);
  const ups = req.uploads || [];
  if (ups.length) {
    $('preUploadList').textContent = ups.map(u => `${u.package} ${u.version} (${u.arch}): uploaded by ${u.by}`).join('\n');
    $('preUploads').classList.remove('hidden');
  }
  if (req.uploads_unknown > 0) {
    $('preUnknown').textContent = `${req.uploads_unknown} package(s) kept from the store, which does not say who uploaded them.`;
    $('preUnknown').classList.remove('hidden');
  }
  const box = $('preArchs');
  for (const [arch, pkgs] of Object.entries(req.architectures || {})) {
    const d = document.createElement('details');
    const s = document.createElement('summary');
    s.textContent = arch + ' — ' + pkgs.length + ' package(s)';
    const pre = document.createElement('pre');
    pre.textContent = pkgs.join('\n');
    d.append(s, pre); box.appendChild(d);
  }
  setStatus('Ready to approve.', '');
  $('preSec').classList.remove('hidden');
}

async function approve() {
  const btn = $(PRE ? 'preBtn' : STORE ? 'storeBtn' : 'approveBtn'); btn.disabled = true;
  try {
    log('Approve with your passkey…');
    // Decode a FRESH copy each attempt: decodeRequestOptions rewrites challenge/
    // allowCredentials from base64url strings into ArrayBuffers in place, so reusing
    // REQ.publicKey on a retry would feed buffers back in and throw.
    // The code the terminal printed, typed here: the page is never told it.
    const typed = $(PRE ? 'preCode' : STORE ? 'storeCode' : 'signCode').value.trim();
    if (!typed) { log('Type the code your terminal shows first.', 'err'); btn.disabled = false; return; }
    const pk = decodeRequestOptions(JSON.parse(JSON.stringify(REQ.publicKey)));
    const asr = await navigator.credentials.get({ publicKey: pk });
    const r = await fetch(API + encodeURIComponent(reqId) + '/approve',
      { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ assertion: packAssertion(asr), code: typed }) });
    if (!r.ok) {
      log('Approve failed: ' + await errText(r), 'err');
      const st = (await (await fetch(API + encodeURIComponent(reqId))).json()).status || 'expired';
      if (st === 'pending') btn.disabled = false; else setStatus('This request is ' + st + '.', 'err');
      return;
    }
    log(PRE ? 'Pre-approved ✓ — the terminal will continue.' : STORE ? 'Approved ✓ — the terminal will pick up its token.'
        : 'Signed ✓ — the terminal will pick it up.', 'ok');
    setStatus((PRE ? 'Pre-approved' : STORE ? 'Approved' : 'Signed') + ' ✓ — you can close this.', 'ok');
    $(SEC).classList.add('hidden');
  } catch (e) { log('Approve error: ' + e, 'err'); btn.disabled = false; }
}

load();

// No inline handlers: the page's policy allows scripts from this origin only.
for (const id of ['approveBtn', 'storeBtn', 'preBtn']) $(id).addEventListener('click', approve);
