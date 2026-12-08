"""HTTP and WebSocket handlers for SSH Toolkit."""

from __future__ import annotations

import asyncio
import html
import importlib.util
import json
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("zbc_ssh_core", HERE / "ssh_core.py")
core = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(core)


def _e(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)


def _field(query: dict[str, list[str]] | None, name: str, default: str = "") -> str:
    values = (query or {}).get(name) or []
    return str(values[0]) if values else default


def _connection(name: str) -> dict[str, Any] | None:
    for item in core.load_connections():
        if item["name"] == name:
            return item
    return None


def _rows() -> str:
    entries = core.load_connections()
    if not entries:
        return '<p class="text-sm opacity-70">No connections saved yet.</p>'
    parts = ['<div class="overflow-x-auto"><table class="table table-sm w-full">',
             '<thead><tr><th>Name</th><th>Host</th><th>User</th><th>Auth</th><th></th></tr></thead><tbody>']
    for item in entries:
        name = _e(item["name"])
        auth = _e(item["auth_source"])
        if item["auth_source"] == "credential":
            auth += f' ({_e(item["credential"])})'
        parts.append(
            '<tr class="border-b border-base-300">'
            f'<td class="font-mono">{name}</td>'
            f'<td class="font-mono">{_e(item["host"])}:{item["port"]}</td>'
            f'<td>{_e(item["username"]) or "—"}</td><td>{auth}</td>'
            '<td class="flex flex-wrap gap-1">'
            f'<a class="btn btn-xs btn-primary" href="/ssh/terminal?connection={name}">Open</a>'
            f'<button class="btn btn-xs" data-ssh-edit="{name}">Edit</button>'
            f'<button class="btn btn-xs btn-error" data-ssh-delete="{name}">Delete</button>'
            '</td></tr>'
        )
    parts.append('</tbody></table></div>')
    return "".join(parts)


def render_connections(query: dict[str, list[str]]) -> dict[str, str]:
    choices = core.credential_choices()
    options = '<option value="">None</option>' + "".join(
        f'<option value="{_e(item["name"])}">{_e(item["name"])}'
        f'{" (" + _e(item["username"]) + ")" if item["username"] else ""}</option>'
        for item in choices
    )
    markup = f"""
<div class="space-y-6">
  <div class="flex items-center justify-between flex-wrap gap-2">
    <div><h1 class="text-2xl font-semibold">SSH Toolkit</h1>
      <p class="text-sm opacity-70">Save connections and open persistent browser terminals.</p></div>
    <div class="flex gap-2">
      <a class="btn btn-sm" href="/ssh/settings">Terminal settings</a>
      <a class="btn btn-sm" href="/ssh/terminal">Open terminal</a>
    </div>
  </div>
  <section class="card bg-base-100 border border-base-300"><div class="card-body gap-3">
    <h2 class="card-title text-lg">Saved connections</h2>{_rows()}
  </div></section>
  <section class="card bg-base-100 border border-base-300"><div class="card-body gap-3">
    <h2 class="card-title text-lg">Add or update a connection</h2>
    <form id="ssh-form" class="grid gap-3 md:grid-cols-2">
      <label class="form-control"><span class="label-text">Name</span>
        <input class="input input-bordered w-full" id="ssh-name" required></label>
      <label class="form-control"><span class="label-text">Host</span>
        <input class="input input-bordered w-full" id="ssh-host" required placeholder="server.example.com"></label>
      <label class="form-control"><span class="label-text">Port</span>
        <input class="input input-bordered w-full" type="number" id="ssh-port" value="22" min="1" max="65535"></label>
      <label class="form-control"><span class="label-text">Username</span>
        <input class="input input-bordered w-full" id="ssh-user" placeholder="optional"></label>
      <label class="form-control md:col-span-2"><span class="label-text">Auth source</span>
        <select class="select select-bordered w-full" id="ssh-source">
          <option value="none">None (agent / ssh config)</option>
          <option value="credential">Saved credential (Credentials Toolkit)</option>
          <option value="password">Password</option>
          <option value="key">Private key</option>
        </select></label>
      <label class="form-control md:col-span-2" id="ssh-credential-row"><span class="label-text">Credential</span>
        <select class="select select-bordered w-full" id="ssh-credential">{options}</select></label>
      <label class="form-control md:col-span-2 hidden" id="ssh-password-row"><span class="label-text">Password</span>
        <input class="input input-bordered w-full" type="password" id="ssh-password"></label>
      <label class="form-control md:col-span-2 hidden" id="ssh-key-row"><span class="label-text">Private key</span>
        <textarea class="textarea textarea-bordered w-full font-mono text-xs" id="ssh-key" rows="4"></textarea></label>
      <div class="md:col-span-2 flex gap-2">
        <button class="btn btn-primary btn-sm" type="submit">Save connection</button>
        <button class="btn btn-sm" type="button" id="ssh-clear">Clear</button>
      </div>
    </form>
  </div></section>
</div>
<script>
(function () {{
  const $ = (id) => document.getElementById(id);
  const notify = (message, bad) => {{
    if (window.zbcToast) {{ window.zbcToast(message, bad ? 'error' : 'success'); return; }}
    alert(message);
  }};
  async function post(fields) {{
    const response = await fetch('/api/ssh', {{ method: 'POST', body: new URLSearchParams(fields) }});
    return response.json();
  }}
  function syncRows() {{
    const source = $('ssh-source').value;
    $('ssh-credential-row').classList.toggle('hidden', source !== 'credential');
    $('ssh-password-row').classList.toggle('hidden', source !== 'password');
    $('ssh-key-row').classList.toggle('hidden', source !== 'key');
  }}
  $('ssh-source').addEventListener('change', syncRows);
  syncRows();
  function clearForm() {{
    ['ssh-name','ssh-host','ssh-user','ssh-password','ssh-key'].forEach(id => $(id).value = '');
    $('ssh-port').value = '22'; $('ssh-source').value = 'none'; $('ssh-credential').value = '';
    syncRows();
  }}
  $('ssh-clear').addEventListener('click', clearForm);
  $('ssh-form').addEventListener('submit', async (event) => {{
    event.preventDefault();
    const result = await post({{
      action: 'save', name: $('ssh-name').value, host: $('ssh-host').value,
      port: $('ssh-port').value, username: $('ssh-user').value,
      auth_source: $('ssh-source').value, credential: $('ssh-credential').value,
      password: $('ssh-password').value, key: $('ssh-key').value
    }});
    notify(result.message || 'Saved', !result.ok);
    if (result.ok) {{ clearForm(); location.reload(); }}
  }});
  document.querySelectorAll('[data-ssh-delete]').forEach((button) => button.addEventListener('click', async () => {{
    if (!confirm('Delete connection ' + button.dataset.sshDelete + '?')) return;
    const result = await post({{ action: 'delete', name: button.dataset.sshDelete }});
    notify(result.message || 'Deleted', !result.ok);
    if (result.ok) location.reload();
  }}));
  document.querySelectorAll('[data-ssh-edit]').forEach((button) => button.addEventListener('click', async () => {{
    const result = await post({{ action: 'get', name: button.dataset.sshEdit }});
    if (!result.ok) {{ notify(result.message, true); return; }}
    const item = result.connection;
    $('ssh-name').value = item.name; $('ssh-host').value = item.host;
    $('ssh-port').value = item.port; $('ssh-user').value = item.username || '';
    $('ssh-source').value = item.auth_source; $('ssh-credential').value = item.credential || '';
    $('ssh-password').value = item.password || ''; $('ssh-key').value = item.key || '';
    syncRows(); $('ssh-name').scrollIntoView({{ behavior: 'smooth' }});
  }}));
}})();
</script>
"""
    return {"{{CONNECTIONS}}": markup}


TERMINAL_JS = r"""
(function () {
  const $ = (id) => document.getElementById(id);
  const params = new URLSearchParams(location.search);
  const SESSIONS_KEY = 'zbc_ssh_sessions';
  const validSid = (s) => /^[A-Za-z0-9_-]{8,80}$/.test(s || '');
  const newSid = () => 's' + Math.random().toString(36).slice(2) + Math.random().toString(36).slice(2);
  let sessions = [];
  try { sessions = JSON.parse(localStorage.getItem(SESSIONS_KEY) || '[]'); } catch (e) { sessions = []; }
  if (!Array.isArray(sessions)) sessions = [];
  sessions = sessions.filter((s) => s && validSid(s.sid) && s.name);
  let connection = params.get('connection') || '';
  let sid = params.get('sid') || localStorage.getItem('zbc_ssh_session') || '';
  if (!validSid(sid)) sid = '';
  if (sid && connection && !sessions.some((s) => s.sid === sid)) sessions.push({ sid, name: connection });
  if (!sid && sessions.length) { sid = sessions[sessions.length - 1].sid; connection = sessions[sessions.length - 1].name; }
  const saveSessions = () => localStorage.setItem(SESSIONS_KEY, JSON.stringify(sessions));
  saveSessions();
  const term = $('ssh-screen');
  const input = $('ssh-input');
  // A 75% container centred in the space the drawer leaves available.
  function fitTerminal() {
    const page = $('ssh-terminal-page');
    const main = document.querySelector('main');
    const side = document.querySelector('.drawer-side > div');
    const content = document.querySelector('.drawer-content');
    if (!page || !main || !content) return;
    const sideVisible = side && getComputedStyle(side).visibility !== 'hidden';
    const sideW = sideVisible ? side.getBoundingClientRect().width : 0;
    const left = Math.max(content.getBoundingClientRect().left, sideW) + 16;
    const right = content.getBoundingClientRect().right - 16;
    const width = Math.max(320, Math.round((right - left) * 0.75));
    page.style.width = width + 'px';
    page.style.marginLeft = Math.round(left + (right - left - width) / 2 - (main.getBoundingClientRect().left + 16)) + 'px';
  }
  fitTerminal();
  addEventListener('resize', fitTerminal);
  document.getElementById('app-drawer')?.addEventListener('change', () => setTimeout(fitTerminal, 10));
  function renderTabs() {
    const box = $('ssh-tabs');
    box.textContent = '';
    sessions.forEach((s) => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'btn btn-xs' + (s.sid === sid ? ' btn-active' : '');
      b.textContent = (s.name || 'session') + ' · ' + s.sid.slice(0, 6);
      b.addEventListener('click', () => switchSession(s.sid));
      box.appendChild(b);
    });
    $('ssh-title').textContent = 'SSH Terminal — ' + (connection || 'no session');
    $('ssh-session-id').textContent = sid ? sid.slice(0, 12) : '—';
  }
  function switchSession(target) {
    const item = sessions.find((s) => s.sid === target);
    if (!item) return;
    sid = item.sid;
    connection = item.name;
    localStorage.setItem('zbc_ssh_session', sid);
    history.replaceState(null, '', '/ssh/terminal?sid=' + encodeURIComponent(sid) +
      '&connection=' + encodeURIComponent(connection));
    renderTabs();
    reset();
    if (socket) { socket.onclose = null; socket.close(); }
    connect();
    input.focus();
  }
  async function loadConnections() {
    const select = $('ssh-connection');
    try {
      const response = await fetch('/api/ssh', { method: 'POST',
        body: new URLSearchParams({ action: 'list' }) });
      const data = await response.json();
      (data.connections || []).forEach((item) => {
        const option = document.createElement('option');
        option.value = item.name;
        option.textContent = item.name;
        select.appendChild(option);
      });
    } catch (e) { /* the terminal still works for existing sessions */ }
    if (connection) select.value = connection;
  }
  $('ssh-new').addEventListener('click', () => {
    const name = $('ssh-connection').value;
    if (!name) { write('\r\n\x1b[31mSelect a saved connection first.\x1b[0m\r\n'); return; }
    const next = newSid();
    sessions.push({ sid: next, name });
    saveSessions();
    renderTabs();
    switchSession(next);
  });
  let cols = 100, rows = 26;
  let screen = [], cursorRow = 0, cursorCol = 0;
  let historyText = [];
  const HISTORY_MAX = 5000;
  let fg = '', bg = '', bold = false, underline = false;
  function cell() { return { ch: ' ', cls: '', style: '' }; }
  function reset() {
    screen = Array.from({ length: rows }, () => Array.from({ length: cols }, cell));
    historyText = [];
    cursorRow = 0; cursorCol = 0; fg = ''; bg = ''; bold = false; underline = false;
  }
  function scrollUp() {
    historyText.push(screen[0].map((item) => item.ch).join('').replace(/\s+$/, ''));
    if (historyText.length > HISTORY_MAX) historyText.shift();
    screen.shift();
    screen.push(Array.from({ length: cols }, cell));
    cursorRow = rows - 1;
  }
  function classOf() {
    let cls = (fg && !fg.startsWith('#') ? ' t-' + fg : '') +
              (bg && !bg.startsWith('#') ? ' b-' + bg : '');
    if (bold) cls += ' t-bold';
    if (underline) cls += ' t-underline';
    let style = '';
    if (fg.startsWith('#')) style += 'color:' + fg + ';';
    if (bg.startsWith('#')) style += 'background:' + bg + ';';
    return { cls: cls.trim(), style: style };
  }
  function put(ch) {
    if (cursorRow < 0) cursorRow = 0;
    while (cursorRow >= rows) scrollUp();
    if (cursorCol >= cols) { cursorCol = 0; cursorRow++; }
    const s = classOf();
    screen[cursorRow][cursorCol] = { ch: ch, cls: s.cls, style: s.style };
    cursorCol++;
  }
  const colors = ['black','red','green','yellow','blue','magenta','cyan','white'];
  function xterm256(n) {
    if (n < 16) return colors[n % 8];
    if (n < 232) {
      const c = n - 16, r = Math.floor(c / 36), g = Math.floor((c % 36) / 6), b = c % 6;
      const v = (x) => x ? x * 51 : 0;
      return '#' + [v(r), v(g), v(b)].map((x) => x.toString(16).padStart(2, '0')).join('');
    }
    const v = (n - 232) * 10 + 8;
    return '#' + v.toString(16).padStart(2, '0').repeat(3);
  }
  function sgr(values) {
    const nums = values.length ? values.map(Number) : [0];
    for (let i = 0; i < nums.length; i++) {
      const n = nums[i];
      if (n === 0) { fg = ''; bg = ''; bold = false; underline = false; }
      else if (n === 1) bold = true;
      else if (n === 4) underline = true;
      else if (n >= 30 && n <= 37) fg = colors[n - 30];
      else if (n >= 90 && n <= 97) fg = 'bright-' + colors[n - 90];
      else if (n >= 40 && n <= 47) bg = colors[n - 40];
      else if (n >= 100 && n <= 107) bg = 'bright-' + colors[n - 100];
      else if (n === 38 && nums[i + 1] === 5) { fg = xterm256(nums[i + 2]); i += 2; }
      else if (n === 48 && nums[i + 1] === 5) { bg = xterm256(nums[i + 2]); i += 2; }
      else if (n === 38 && nums[i + 1] === 2) {
        fg = '#' + [nums[i + 2], nums[i + 3], nums[i + 4]]
          .map((v) => Math.max(0, Math.min(255, v || 0)).toString(16).padStart(2, '0')).join('');
        i += 4;
      }
      else if (n === 48 && nums[i + 1] === 2) {
        bg = '#' + [nums[i + 2], nums[i + 3], nums[i + 4]]
          .map((v) => Math.max(0, Math.min(255, v || 0)).toString(16).padStart(2, '0')).join('');
        i += 4;
      }
      else if (n === 39) fg = '';
      else if (n === 49) bg = '';
    }
  }
  function esc(sequence, final) {
    const raw = sequence.slice(2, -1);
    if (final === 'm') { sgr(raw.split(';').filter(Boolean)); return; }
    if (final === '?' || raw.startsWith('?')) return;
    const parts = raw.split(';');
    const args = parts.map(v => (v === '' ? 1 : parseInt(v, 10) || 1));
    // CSI K/J default to 0, not 1; shells rely on bare ESC[K clearing to EOL.
    const first = parts[0] === '' ? ((final === 'K' || final === 'J') ? 0 : 1)
                                  : (parseInt(parts[0], 10) || 1);
    if (final === 'A') cursorRow = Math.max(0, cursorRow - first);
    else if (final === 'B') cursorRow = Math.min(rows - 1, cursorRow + first);
    else if (final === 'C') cursorCol = Math.min(cols - 1, cursorCol + first);
    else if (final === 'D') cursorCol = Math.max(0, cursorCol - first);
    else if (final === 'H' || final === 'f') {
      cursorRow = Math.max(0, (args[0] || 1) - 1);
      cursorCol = Math.max(0, (args[1] || 1) - 1);
    } else if (final === 'G') {
      cursorCol = Math.min(cols - 1, Math.max(0, first - 1));
    } else if (final === 'd') {
      cursorRow = Math.min(rows - 1, Math.max(0, first - 1));
    } else if (final === 'E') {
      cursorRow = Math.min(rows - 1, cursorRow + first); cursorCol = 0;
    } else if (final === 'F') {
      cursorRow = Math.max(0, cursorRow - first); cursorCol = 0;
    } else if (final === 'J') {
      if (first === 2) reset();
      else if (first === 1) {
        for (let r = 0; r <= cursorRow; r++) screen[r] = Array.from({ length: cols }, cell);
      } else {
        for (let c = cursorCol; c < cols; c++) screen[cursorRow][c] = cell();
        for (let r = cursorRow + 1; r < rows; r++) screen[r] = Array.from({ length: cols }, cell);
      }
    } else if (final === 'K') {
      // 0 = cursor to end of line, 1 = start of line to cursor, 2 = whole line.
      const from = first === 2 ? 0 : (first === 1 ? 0 : cursorCol);
      const to = first === 1 ? cursorCol + 1 : cols;
      for (let c = Math.max(0, from); c < to; c++) screen[cursorRow][c] = cell();
    }
  }
  let pending = '';
  // Shells such as fish ask the terminal for its identity (DA/DSR/XTGETTCAP)
  // and wait up to 10s for a reply. Reply with a minimal xterm-like answer so
  // the query never leaks onto the screen and no compatibility warning shows.
  function answerQuery(seq, final) {
    if (final === 'n') return '\x1b[' + (cursorRow + 1) + ';' + (cursorCol + 1) + 'R';
    if (final === 'c') return '\x1b[?62;1;2;6;9;15;22c';
    if (final === 'q') return '\x1b[>1;10;0q';
    return '';
  }
  function answerString(seq, kind) {
    if (kind === 'P' && seq.startsWith('+q')) {
      // XTGETTCAP expects DCS 0 + r ST for "no capabilities". A bare "+r..."
      // reply is invalid and fish reads it back as typed text (the
      // "Unsupported use of '='" error). This form ends the query cleanly.
      return '\x1bP0+r\x1b\\';
    }
    if (kind === ']' && /^1337;/.test(seq)) return '\x1b\\';
    return '';
  }
  function write(text) {
    let s = pending + text;
    pending = '';
    let i = 0;
    while (i < s.length) {
      const ch = s[i];
      if (ch === '\x1b') {
        const next = s[i + 1];
        if (next === undefined) { pending = s.slice(i); break; }
        if (next === '[') {
          let j = i + 2;
          while (j < s.length && !/[A-Za-z@~]/.test(s[j])) j++;
          if (j >= s.length) { pending = s.slice(i); break; }
          const seq = s.slice(i, j + 1), final = s[j];
          const answer = answerQuery(seq, final);
          if (answer) send({ type: 'input', text: answer });
          else esc(seq, final);
          i = j + 1; continue;
        }
        if (next === ']' || next === 'P' || next === 'X' || next === '^' || next === '_') {
          let j = i + 2;
          while (j < s.length && s[j] !== '\x07' &&
                 !(s[j] === '\x1b' && s[j + 1] === '\\')) j++;
          if (j >= s.length) { pending = s.slice(i); break; }
          const seq = s.slice(i + 2, j);
          const answer = answerString(seq, next);
          if (answer) send({ type: 'input', text: answer });
          i = j + (s[j] === '\x07' ? 1 : 2); continue;
        }
        i += 2; continue;
      }
      if (ch === '\r') { cursorCol = 0; i++; continue; }
      if (ch === '\n') { cursorRow++; i++; continue; }
      if (ch === '\b') { cursorCol = Math.max(0, cursorCol - 1); i++; continue; }
      if (ch === '\t') { cursorCol = Math.min(cols - 1, (Math.floor(cursorCol / 8) + 1) * 8); i++; continue; }
      put(ch); i++;
    }
    render();
  }
  function htmlOf() {
    const lines = screen.map((line, r) => {
      let out = '', attr = '';
      let last = r === cursorRow ? cursorCol : -1;
      for (let c = 0; c < line.length; c++) {
        if (line[c].ch !== ' ') last = Math.max(last, c);
      }
      for (let c = 0; c <= last; c++) {
        const item = line[c] || cell();
        const next = (item.cls ? ' class="' + item.cls + '"' : '') +
                     (item.style ? ' style="' + item.style + '"' : '');
        if (next !== attr) {
          if (out) out += '</span>';
          attr = next;
          out += attr ? '<span' + attr + '>' : '';
        }
        const ch = item.ch || ' ';
        const escaped = ch === '&' ? '&amp;' : ch === '<' ? '&lt;' : ch === '>' ? '&gt;' : ch;
        if (r === cursorRow && c === cursorCol) {
          // A native-style block cursor. It inherits the cell's colour and
          // inverts it, blinking via CSS so no repaint is needed to animate.
          if (attr) { out += '</span>'; attr = ''; }
          const cursorStyle = item.style
            ? ' style="' + item.style + ';background:#d0d0d0;color:#000"'
            : '';
          out += '<span class="ssh-cursor"' + cursorStyle + '>' + escaped + '</span>';
        } else out += escaped;
      }
      if (attr) out += '</span>';
      return out;
    });
    // Drop trailing blank rows but keep the cursor's row.
    while (lines.length > 1 && !lines[lines.length - 1] &&
           lines.length - 1 !== cursorRow) lines.pop();
    return lines.join('\n');
  }
  let deferredRender = false, renderQueued = false;
  function renderNow() {
    renderQueued = false;
    // Replacing innerHTML drops the user's selection, so defer the repaint
    // until they finish selecting and the selection is cleared.
    if (window.getSelection().toString()) { deferredRender = true; return; }
    term.innerHTML = '<div class="ssh-lines">' + htmlOf() + '</div>';
    term.scrollTop = term.scrollHeight;
  }
  function render() {
    // Coalesce bursts of output into one paint per animation frame.
    if (!renderQueued) { renderQueued = true; requestAnimationFrame(renderNow); }
    updateCursor();
  }
  function updateCursor() {
    const el = $('ssh-cursor');
    if (el) el.textContent = 'Ln ' + (cursorRow + 1 + historyText.length) +
      ', Col ' + (cursorCol + 1);
  }
  document.addEventListener('selectionchange', () => {
    if (deferredRender && !window.getSelection().toString()) {
      deferredRender = false;
      render();
    }
  });
  function send(obj) {
    if (socket && socket.readyState === 1) socket.send(JSON.stringify(obj));
  }
  let socket = null;
  function connect() {
    if (!sid || !connection) {
      $('ssh-state').textContent = 'No session';
      write('\r\n\x1b[33mSelect a connection and press New session.\x1b[0m\r\n');
      return;
    }
    const scheme = location.protocol === 'https:' ? 'wss:' : 'ws:';
    socket = new WebSocket(scheme + '//' + location.host +
      '/ws/plugin/ssh_toolkit/terminal?sid=' + encodeURIComponent(sid) +
      '&connection=' + encodeURIComponent(connection));
    socket.onopen = () => { $('ssh-state').textContent = 'Connected'; resize(); input.focus(); };
    socket.onclose = () => {
      $('ssh-state').textContent = 'Disconnected';
      write('\r\n\x1b[33m[WebSocket closed — the session stays alive. Reconnecting...]\x1b[0m\r\n');
      setTimeout(connect, 1500);
    };
    socket.onmessage = (event) => {
      let frame;
      try { frame = JSON.parse(event.data); } catch (e) { return; }
      if (frame.type === 'out') write(frame.text || '');
      else if (frame.type === 'error') write('\r\n\x1b[31m' + (frame.message || 'Error') + '\x1b[0m\r\n');
      else if (frame.type === 'ended') $('ssh-state').textContent = 'Session ended';
    };
  }
  function reflow(nrows, ncols) {
    const all = historyText.concat(screen.map((line) =>
      line.map((item) => item.ch).join('').replace(/\s+$/, '')));
    const keep = all.slice(-nrows);
    historyText = all.length > nrows ? all.slice(0, all.length - nrows) : [];
    rows = nrows; cols = ncols;
    screen = Array.from({ length: rows }, () => Array.from({ length: cols }, cell));
    keep.forEach((line, r) => {
      for (let c = 0; c < line.length && c < cols; c++) {
        screen[r][c] = { ch: line[c], cls: '', style: '' };
      }
    });
    cursorRow = Math.max(0, Math.min(keep.length - 1, rows - 1));
    cursorCol = 0;
    render();
  }
  function resize() {
    const width = Math.max(40, Math.floor(term.clientWidth / 8.4));
    const height = Math.max(12, Math.floor(term.clientHeight / 16));
    if (width !== cols || height !== rows) reflow(height, width);
    send({ type: 'resize', rows: rows, cols: cols });
  }
  input.addEventListener('keydown', (event) => {
    let data = null;
    if (event.ctrlKey && !event.altKey && !event.metaKey) {
      const key = event.key.toLowerCase();
      if (key === 'c') data = '\x03';
      else if (key === 'd') data = '\x04';
      else if (key === 'a') data = '\x01';
      else if (key === 'e') data = '\x05';
      else if (key === 'z') data = '\x1a';
      else if (key === 'v') {
        event.preventDefault();
        if (navigator.clipboard && navigator.clipboard.readText) {
          navigator.clipboard.readText().then(text => send({ type: 'input', text: text }))
            .catch(() => write('\r\n\x1b[31mClipboard blocked — use the Paste button.\x1b[0m\r\n'));
        }
        return;
      } else if (key === 'l') data = '\x0c';
    } else if (event.key === 'Tab') data = '\t';
    else if (event.key === 'Enter') data = '\r';
    else if (event.key === 'Backspace') data = '\x7f';
    else if (event.key === 'Delete') data = '\x1b[3~';
    else if (event.key === 'ArrowUp') data = '\x1b[A';
    else if (event.key === 'ArrowDown') data = '\x1b[B';
    else if (event.key === 'ArrowRight') data = '\x1b[C';
    else if (event.key === 'ArrowLeft') data = '\x1b[D';
    else if (event.key === 'Home') data = '\x1b[H';
    else if (event.key === 'End') data = '\x1b[F';
    else if (event.key === 'PageUp') data = '\x1b[5~';
    else if (event.key === 'PageDown') data = '\x1b[6~';
    else if (event.key.length === 1 && !event.metaKey && !event.altKey) data = event.key;
    if (data !== null) { event.preventDefault(); send({ type: 'input', text: data }); }
  });
  input.addEventListener('paste', (event) => {
    event.preventDefault();
    const text = event.clipboardData ? event.clipboardData.getData('text') : '';
    if (text) send({ type: 'input', text: text });
  });
  term.addEventListener('mouseup', () => { selection = window.getSelection().toString(); });
  // Keep typing available without stealing a text selection: focus the hidden
  // input on the next keypress, in the capture phase so this same keydown still
  // reaches the input's own handler.
  document.addEventListener('keydown', (event) => {
    if (document.activeElement !== input && !event.ctrlKey &&
        !event.metaKey && !event.altKey) input.focus();
  }, true);
  let selection = '';
  $('ssh-copy').addEventListener('click', async () => {
    const visible = screen.map((line) => line.map((item) => item.ch).join('').replace(/\s+$/, ''));
    const text = selection || window.getSelection().toString() ||
      historyText.concat(visible).join('\n');
    try { await navigator.clipboard.writeText(text); } catch (e) { /* selection remains */ }
  });
  $('ssh-paste').addEventListener('click', async () => {
    try {
      const text = await navigator.clipboard.readText();
      if (text) send({ type: 'input', text: text });
    } catch (e) { write('\r\n\x1b[31mClipboard blocked by the browser.\x1b[0m\r\n'); }
  });
  $('ssh-reset').addEventListener('click', () => {
    if (confirm('Reset the local terminal view? The SSH session keeps running.')) reset();
  });
  $('ssh-kill').addEventListener('click', async () => {
    if (!sid || !confirm('End this SSH session?')) return;
    const ended = sid;
    try {
      const response = await fetch('/api/ssh', { method: 'POST',
        body: new URLSearchParams({ action: 'kill', sid: ended }) });
      const result = await response.json();
      if (window.zbcToast) window.zbcToast(result.message || 'Session ended', !result.ok);
    } catch (e) { /* the local session list is still cleared below */ }
    sessions = sessions.filter((s) => s.sid !== ended);
    saveSessions();
    const next = sessions[sessions.length - 1];
    if (socket) { socket.onclose = null; socket.close(); }
    if (next) switchSession(next.sid);
    else {
      sid = ''; connection = '';
      localStorage.setItem('zbc_ssh_session', '');
      history.replaceState(null, '', '/ssh/terminal');
      renderTabs(); reset(); $('ssh-state').textContent = 'No session';
    }
  });
  window.addEventListener('resize', resize);
  renderTabs();
  loadConnections();
  reset();
  if (sid && connection) connect(); else $('ssh-state').textContent = 'No session';
  input.focus();
})();
"""


def render_terminal(query: dict[str, list[str]]) -> dict[str, str]:
    name = _field(query, "connection")
    connection = _connection(name)
    label = _e(name or "unattached shell")
    s = core.load_settings()
    palette = core.THEMES[s["theme"]]["colors"]
    variables = [
        ("--zbc-ssh-bg", s["background"] or core.THEMES[s["theme"]]["background"]),
        ("--zbc-ssh-fg", s["foreground"] or core.THEMES[s["theme"]]["foreground"]),
        ("--zbc-ssh-cursor", s["cursor"] or core.THEMES[s["theme"]]["cursor"]),
        ("--zbc-ssh-font", s["font_family"]),
        ("--zbc-ssh-size", f'{s["font_size"]}px'),
    ]
    variables += [(f"--zbc-ssh-c{i}", color) for i, color in enumerate(palette)]
    css_vars = "".join(f"{key}:{_e(value)};" for key, value in variables)
    markup = f"""
<div id="ssh-terminal-page" class="mx-auto flex flex-col gap-2" style="height:75vh;min-height:320px;{css_vars}">
  <div class="flex items-center justify-between flex-wrap gap-2">
    <h1 class="text-xl font-semibold" id="ssh-title">SSH Terminal — {label}</h1>
    <div class="flex items-center gap-2">
      <span class="badge badge-outline" id="ssh-state">Connecting…</span>
      <span class="text-xs opacity-60" id="ssh-cursor" title="Cursor row:column">Ln 1, Col 1</span>
      <span class="text-xs opacity-60">Session <span id="ssh-session-id" class="font-mono"></span></span>
      <button class="btn btn-xs" type="button" id="ssh-copy">Copy</button>
      <button class="btn btn-xs" type="button" id="ssh-paste">Paste</button>
      <button class="btn btn-xs" type="button" id="ssh-reset">Reset view</button>
      <button class="btn btn-xs btn-error" type="button" id="ssh-kill">End session</button>
    </div>
  </div>
  <div class="flex flex-wrap items-center gap-1" id="ssh-tabs"></div>
  <div class="flex flex-wrap items-center gap-2">
    <select class="select select-bordered select-xs" id="ssh-connection" aria-label="Connection for a new session"></select>
    <button class="btn btn-xs btn-primary" type="button" id="ssh-new">New session</button>
  </div>
  <div class="flex-1 min-h-0 bg-neutral-950 text-neutral-100 rounded p-2 overflow-y-auto overflow-x-hidden font-mono text-sm ssh-term"
       id="ssh-screen" aria-label="SSH terminal output"></div>
  <textarea id="ssh-input" class="ssh-input" aria-label="SSH keyboard input" autocomplete="off"
            autocapitalize="off" spellcheck="false"></textarea>
  <p class="text-xs opacity-60">Tab completion, Ctrl+C / Ctrl+D / Ctrl+A / Ctrl+V, arrow keys and paste are forwarded to the remote shell.
    The session lives on the panel, so refreshing this tab or signing in again reattaches to it.</p>
</div>
<style>
/* Theme variables come from /ssh/settings; fitTerminal() sets the size. */
.ssh-term {{ display: flex; flex-direction: column; overflow-x: hidden;
  background: var(--zbc-ssh-bg, #000); color: var(--zbc-ssh-fg, #f8f9fa);
  font-family: var(--zbc-ssh-font, monospace); font-size: var(--zbc-ssh-size, 14px); }}
.ssh-lines {{ line-height: 1.15; white-space: pre; tab-size: 8; margin-top: auto; user-select: text; }}
.ssh-cursor {{ background: var(--zbc-ssh-cursor, #d0d0d0); color: #000;
  animation: ssh-blink 1.06s step-end infinite; }}
@keyframes ssh-blink {{ 50% {{ background: transparent; color: inherit; }} }}
.ssh-term .t-black {{ color: var(--zbc-ssh-c0); }} .ssh-term .t-red {{ color: var(--zbc-ssh-c1); }}
.ssh-term .t-green {{ color: var(--zbc-ssh-c2); }} .ssh-term .t-yellow {{ color: var(--zbc-ssh-c3); }}
.ssh-term .t-blue {{ color: var(--zbc-ssh-c4); }} .ssh-term .t-magenta {{ color: var(--zbc-ssh-c5); }}
.ssh-term .t-cyan {{ color: var(--zbc-ssh-c6); }} .ssh-term .t-white {{ color: var(--zbc-ssh-c7); }}
.ssh-term .b-black {{ background: var(--zbc-ssh-c0); }} .ssh-term .b-red {{ background: var(--zbc-ssh-c1); }}
.ssh-term .b-green {{ background: var(--zbc-ssh-c2); }} .ssh-term .b-yellow {{ background: var(--zbc-ssh-c3); }}
.ssh-term .b-blue {{ background: var(--zbc-ssh-c4); }} .ssh-term .b-magenta {{ background: var(--zbc-ssh-c5); }}
.ssh-term .b-cyan {{ background: var(--zbc-ssh-c6); }} .ssh-term .b-white {{ background: var(--zbc-ssh-c7); color: #000; }}
.ssh-term .t-bright-black {{ color: var(--zbc-ssh-c8); }} .ssh-term .t-bright-red {{ color: var(--zbc-ssh-c9); }}
.ssh-term .t-bright-green {{ color: var(--zbc-ssh-c10); }} .ssh-term .t-bright-yellow {{ color: var(--zbc-ssh-c11); }}
.ssh-term .t-bright-blue {{ color: var(--zbc-ssh-c12); }} .ssh-term .t-bright-magenta {{ color: var(--zbc-ssh-c13); }}
.ssh-term .t-bright-cyan {{ color: var(--zbc-ssh-c14); }} .ssh-term .t-bright-white {{ color: var(--zbc-ssh-c15); }}
.ssh-term .b-bright-black {{ background: var(--zbc-ssh-c8); }} .ssh-term .b-bright-red {{ background: var(--zbc-ssh-c9); }}
.ssh-term .b-bright-green {{ background: var(--zbc-ssh-c10); }} .ssh-term .b-bright-yellow {{ background: var(--zbc-ssh-c11); }}
.ssh-term .b-bright-blue {{ background: var(--zbc-ssh-c12); }} .ssh-term .b-bright-magenta {{ background: var(--zbc-ssh-c13); }}
.ssh-term .b-bright-cyan {{ background: var(--zbc-ssh-c14); }} .ssh-term .b-bright-white {{ background: var(--zbc-ssh-c15); color: #000; }}
.ssh-term .t-bold {{ font-weight: 700; }} .ssh-term .t-underline {{ text-decoration: underline; }}
.ssh-input {{ position: absolute; opacity: 0; width: 1px; height: 1px; left: -9999px; }}
</style>
<script>
{TERMINAL_JS}
</script>
"""
    return {"{{TERMINAL}}": markup}


def api_ssh(query: dict[str, list[str]] | None) -> dict[str, Any]:
    action = _field(query, "action")
    if action == "list":
        return {"ok": True, "connections": [
            {k: v for k, v in item.items() if k not in {"password", "key"}}
            for item in core.load_connections()
        ]}
    if action == "get":
        item = _connection(_field(query, "name"))
        if item is None:
            return {"ok": False, "message": "Connection not found."}
        return {"ok": True, "connection": item}
    if action == "save":
        # The JSON-page bridge hands handlers a dict of lists (form fields), so
        # flatten to plain strings before core validation. Passing the raw dict
        # makes _clean() stringify the list into "['name']", which fails NAME_RE.
        fields = {key: _field(query, key) for key in (query or {})}
        item, error = core.validate_connection(fields)
        if error or item is None:
            return {"ok": False, "message": error}
        entries = [entry for entry in core.load_connections() if entry["name"] != item["name"]]
        if len(entries) >= core.MAX_ENTRIES:
            return {"ok": False, "message": "Connection limit reached."}
        entries.append(item)
        entries.sort(key=lambda entry: entry["name"].lower())
        core.save_connections(entries)
        return {"ok": True, "message": f"Saved connection {item['name']}."}
    if action == "delete":
        name = _field(query, "name")
        entries = core.load_connections()
        kept = [entry for entry in entries if entry["name"] != name]
        if len(kept) == len(entries):
            return {"ok": False, "message": "Connection not found."}
        core.save_connections(kept)
        return {"ok": True, "message": f"Deleted connection {name}."}
    if action == "kill":
        sid = _field(query, "sid")
        ended = core.close_session(sid)
        return {"ok": ended,
                "message": "Session ended." if ended else "Session not found."}
    return {"ok": False, "message": "Unknown action."}


def api_ssh_credentials(query: dict[str, list[str]] | None) -> dict[str, Any]:
    choices = core.credential_choices()
    return {"ok": True, "available": bool(choices), "credentials": choices}


def api_ssh_settings(query: dict[str, list[str]] | None) -> dict[str, Any]:
    action = _field(query, "action", "get")
    if action == "get":
        return {"ok": True, "settings": core.load_settings(), "themes": list(core.THEMES),
                "fonts": list(core.FONT_FAMILIES)}
    if action == "reset":
        data, error = core.save_settings(dict(core.DEFAULT_SETTINGS))
        return ({"ok": True, "settings": data, "message": "Settings reset."} if data
                else {"ok": False, "message": error})
    if action == "save":
        fields = {key: _field(query, key) for key in (query or {})}
        data, error = core.save_settings(fields)
        if data is None:
            return {"ok": False, "message": error}
        return {"ok": True, "settings": data,
                "message": "Settings saved. New sessions use them immediately."}
    return {"ok": False, "message": "Unknown action."}


def render_settings(query: dict[str, list[str]] | None = None) -> dict[str, str]:
    s = core.load_settings()
    themes = "".join(
        f'<option value="{_e(name)}"{" selected" if name == s["theme"] else ""}>'
        f'{_e(name.title())}</option>' for name in core.THEMES
    )
    fonts = "".join(
        f'<option value="{_e(name)}"{" selected" if name == s["font_family"] else ""}>'
        f'{_e(name)}</option>' for name in core.FONT_FAMILIES
    )
    shells = "".join(
        f'<option value="{_e(value)}"{" selected" if s["shell"] == value else ""}>'
        f'{_e(label)}</option>'
        for value, label in (("", "Remote login shell (default)"), ("fish", "fish"),
                             ("bash -l", "bash (login)"), ("zsh -l", "zsh (login)"),
                             ("custom", "Custom command…"))
    )
    markup = f"""
<div class="space-y-6">
  <div><h1 class="text-2xl font-semibold">SSH terminal settings</h1>
    <p class="text-sm opacity-70">Defaults for new terminal sessions. Saved under
    <code>runtime/plugin_data/ssh_toolkit/</code>.</p></div>
  <section class="card bg-base-100 border border-base-300"><div class="card-body gap-3">
    <h2 class="card-title text-lg">Session</h2>
    <label class="form-control"><span class="label-text">Default shell on the remote host</span>
      <select class="select select-bordered w-full" id="ssh-set-shell">{shells}</select></label>
    <label class="form-control hidden" id="ssh-custom-shell-row"><span class="label-text">Custom shell command</span>
      <input class="input input-bordered w-full" id="ssh-set-shell-custom" value="{_e(s['shell'])}"
             placeholder="fish" maxlength="80"></label>
    <p class="text-xs opacity-60">The command is passed as a fixed argument to ssh, never through a shell.</p>
  </div></section>
  <section class="card bg-base-100 border border-base-300"><div class="card-body gap-3">
    <h2 class="card-title text-lg">Theme</h2>
    <div class="grid gap-3 md:grid-cols-2">
      <label class="form-control"><span class="label-text">Colour theme</span>
        <select class="select select-bordered w-full" id="ssh-set-theme">{themes}</select></label>
      <label class="form-control"><span class="label-text">Font family</span>
        <select class="select select-bordered w-full" id="ssh-set-font">{fonts}</select></label>
      <label class="form-control"><span class="label-text">Font size (10–24 px)</span>
        <input class="input input-bordered w-full" type="number" id="ssh-set-size"
               value="{s['font_size']}" min="10" max="24"></label>
    </div>
    <div class="grid gap-3 md:grid-cols-3">
      <label class="form-control"><span class="label-text">Background (#rrggbb, blank = theme)</span>
        <input class="input input-bordered w-full" id="ssh-set-bg" value="{_e(s['background'])}" placeholder="#000000"></label>
      <label class="form-control"><span class="label-text">Foreground (#rrggbb, blank = theme)</span>
        <input class="input input-bordered w-full" id="ssh-set-fg" value="{_e(s['foreground'])}" placeholder="#f8f9fa"></label>
      <label class="form-control"><span class="label-text">Cursor (#rrggbb, blank = theme)</span>
        <input class="input input-bordered w-full" id="ssh-set-cursor" value="{_e(s['cursor'])}" placeholder="#d0d0d0"></label>
    </div>
  </div></section>
  <div class="flex flex-wrap gap-2">
    <button class="btn btn-primary btn-sm" type="button" id="ssh-set-save">Save settings</button>
    <button class="btn btn-sm" type="button" id="ssh-set-reset">Reset to defaults</button>
  </div>
</div>
<script>
(function () {{
  const $ = (id) => document.getElementById(id);
  const notify = (message, bad) => {{
    if (window.zbcToast) {{ window.zbcToast(message, bad ? 'error' : 'success'); return; }}
    alert(message);
  }};
  const shell = $('ssh-set-shell');
  function syncShell() {{
    $('ssh-custom-shell-row').classList.toggle('hidden', shell.value !== 'custom');
  }}
  shell.addEventListener('change', syncShell);
  syncShell();
  async function post(fields) {{
    const response = await fetch('/api/ssh/settings', {{ method: 'POST',
      body: new URLSearchParams(fields) }});
    return response.json();
  }}
  function currentShell() {{
    return shell.value === 'custom' ? $('ssh-set-shell-custom').value : shell.value;
  }}
  $('ssh-set-save').addEventListener('click', async () => {{
    const result = await post({{ action: 'save', shell: currentShell(),
      theme: $('ssh-set-theme').value, font_family: $('ssh-set-font').value,
      font_size: $('ssh-set-size').value, background: $('ssh-set-bg').value,
      foreground: $('ssh-set-fg').value, cursor: $('ssh-set-cursor').value }});
    notify(result.message || 'Saved', !result.ok);
  }});
  $('ssh-set-reset').addEventListener('click', async () => {{
    if (!confirm('Reset SSH terminal settings to defaults?')) return;
    const result = await post({{ action: 'reset' }});
    notify(result.message || 'Reset', !result.ok);
    if (result.ok) location.reload();
  }});
}})();
</script>
"""
    return {"{{SSH_SETTINGS}}": markup}


async def ws_handler(request: Any, ws: Any, path: str) -> None:
    """Core WebSocket bridge: one ssh process per session id, many tabs."""
    # Sanic's RequestParameters.get() already returns the first value as a
    # string. Indexing it with [0] takes only its first character, which made
    # every named connection (and every session id) look invalid.
    get_arg = getattr(request.args, "get", None)
    sid = str(get_arg("sid", "") if callable(get_arg) else "")
    name = str(get_arg("connection", "") if callable(get_arg) else "")
    connection = _connection(name)
    if connection is None:
        await ws.send(json.dumps({"type": "error", "message": "Select a saved connection first."}))
        return
    session, error = await asyncio.to_thread(core.open_session, sid, connection)
    if session is None:
        await ws.send(json.dumps({"type": "error", "message": error}))
        return
    cursor = 0
    # Output is pushed by the session reader thread instead of polled every
    # 100ms, which adds up to 100ms of latency to every keystroke's echo.
    loop = asyncio.get_running_loop()
    wakeup = asyncio.Event()

    def notify() -> None:
        loop.call_soon_threadsafe(wakeup.set)

    add_listener = getattr(session, "add_listener", None)
    remove_listener = getattr(session, "remove_listener", None)
    if callable(add_listener):
        add_listener(notify)
    # Sanic's WebSocket recv() cannot be cancelled and restarted: wait_for()
    # leaves an async get in progress, so the next recv() raises
    # "Called get() on Websocket frame assembler while asynchronous get is
    # already in progress" and the socket closes ~0.1s after connecting. Keep
    # one long-lived recv task and only cancel short sleep/wait tasks.
    recv_task = asyncio.ensure_future(ws.recv())
    try:
        await ws.send(json.dumps({"type": "ready", "name": connection["name"]}))
        while True:
            wakeup.clear()
            chunk, alive = session.snapshot(cursor)
            cursor += len(chunk)
            if chunk:
                text = chunk.decode("utf-8", "replace")
                await ws.send(json.dumps({"type": "out", "text": text}))
                if not session.password_sent:
                    session.maybe_answer_prompt(text)
            if not alive:
                await ws.send(json.dumps({"type": "ended"}))
                break
            wake_task = asyncio.ensure_future(wakeup.wait())
            # A slow heartbeat keeps the loop alive when a session is quiet.
            tick = asyncio.ensure_future(asyncio.sleep(1.0))
            done, _ = await asyncio.wait(
                {recv_task, wake_task, tick}, return_when=asyncio.FIRST_COMPLETED
            )
            for pending in (wake_task, tick):
                if pending not in done:
                    pending.cancel()
            if recv_task not in done:
                continue
            message = recv_task.result()
            recv_task = asyncio.ensure_future(ws.recv())
            if message is None:
                break
            if isinstance(message, bytes):
                message = message.decode("utf-8", "replace")
            try:
                frame = json.loads(message)
            except (TypeError, ValueError):
                continue
            kind = str(frame.get("type") or "")
            if kind == "input":
                text = str(frame.get("text") or "")[:8000]
                await asyncio.to_thread(session.write, text.encode("utf-8", "replace"))
            elif kind == "resize":
                try:
                    rows, cols = int(frame.get("rows", 24)), int(frame.get("cols", 80))
                except (TypeError, ValueError):
                    continue
                await asyncio.to_thread(session.resize, rows, cols)
    except Exception:
        # Browser disconnects are normal; the SSH process intentionally survives.
        return
    finally:
        if callable(remove_listener):
            remove_listener(notify)
        if not recv_task.done():
            recv_task.cancel()
