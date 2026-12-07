"""HTTP handlers for Credentials Toolkit (loaded by the core app via pages.py)."""

from __future__ import annotations

import html
import importlib.util
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("zbc_credentials_core", HERE / "credentials_core.py")
core = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(core)


def _e(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)


def _field(query: dict[str, list[str]] | None, name: str, default: str = "") -> str:
    values = (query or {}).get(name) or []
    return str(values[0]) if values else default


def _rows() -> str:
    entries = core.listing()
    if not entries:
        return '<p class="text-sm opacity-70">No credentials saved yet.</p>'
    parts = ['<div class="overflow-x-auto"><table class="table table-sm w-full">',
             '<thead><tr><th>Name</th><th>Username</th><th>Password</th><th>Key</th><th></th></tr></thead><tbody>']
    for item in entries:
        name = _e(item["name"])
        key = f'{_e(item["key_type"])}' if item["key_type"] else "—"
        parts.append(
            '<tr class="border-b border-base-300">'
            f'<td class="font-mono">{name}</td>'
            f'<td>{_e(item["username"]) or "—"}</td>'
            f'<td>{"saved" if item["has_password"] else "—"}</td>'
            f'<td>{key}</td>'
            '<td class="flex flex-wrap gap-1">'
            f'<button class="btn btn-xs" data-cred-view="{name}">View</button>'
            f'<button class="btn btn-xs" data-cred-edit="{name}">Edit</button>'
            f'<button class="btn btn-xs btn-error" data-cred-delete="{name}">Delete</button>'
            '</td></tr>'
        )
    parts.append('</tbody></table></div>')
    return "".join(parts)


def render_vault(query: dict[str, list[str]]) -> dict[str, str]:
    table = _rows()
    markup = f"""
<div class="space-y-6">
  <div class="flex items-center justify-between flex-wrap gap-2">
    <div><h1 class="text-2xl font-semibold">Credentials Toolkit</h1>
      <p class="text-sm opacity-70">Save passwords and SSH keys locally for reuse by other toolkits.</p></div>
    <a class="btn btn-sm" href="/credentials/vault">Refresh</a>
  </div>

  <section class="card bg-base-100 border border-base-300">
    <div class="card-body gap-3">
      <h2 class="card-title text-lg">Saved credentials</h2>
      {table}
    </div>
  </section>

  <section class="card bg-base-100 border border-base-300">
    <div class="card-body gap-3">
      <h2 class="card-title text-lg">Add or update a credential</h2>
      <form id="cred-form" class="grid gap-3 md:grid-cols-2">
        <input type="hidden" id="cred-previous" value="">
        <label class="form-control"><span class="label-text">Name</span>
          <input class="input input-bordered w-full" id="cred-name" required placeholder="e.g. homeserver"></label>
        <label class="form-control"><span class="label-text">Username</span>
          <input class="input input-bordered w-full" id="cred-username" placeholder="optional"></label>
        <label class="form-control md:col-span-2"><span class="label-text">Password</span>
          <textarea class="textarea textarea-bordered w-full" id="cred-password" rows="2" placeholder="optional"></textarea></label>
        <label class="form-control"><span class="label-text">Key type</span>
          <select class="select select-bordered w-full" id="cred-key-type">
            <option value="">None</option>
            {''.join(f'<option value="{_e(kind)}">{_e(kind.upper())}</option>' for kind in core.KEY_TYPES)}
          </select></label>
        <label class="form-control"><span class="label-text">Key comment / label</span>
          <input class="input input-bordered w-full" id="cred-key-comment" placeholder="optional"></label>
        <label class="form-control md:col-span-2"><span class="label-text">Private key</span>
          <textarea class="textarea textarea-bordered w-full font-mono text-xs" id="cred-key" rows="4" placeholder="optional — use Generate key below"></textarea></label>
        <div class="md:col-span-2 flex gap-2">
          <button class="btn btn-primary btn-sm" type="submit">Save credential</button>
          <button class="btn btn-sm" type="button" id="cred-clear">Clear form</button>
        </div>
      </form>
    </div>
  </section>

  <section class="card bg-base-100 border border-base-300">
    <div class="card-body gap-3">
      <h2 class="card-title text-lg">Generate</h2>
      <div class="grid gap-3 md:grid-cols-2">
        <div class="space-y-2">
          <label class="form-control"><span class="label-text">Password length</span>
            <input class="input input-bordered w-full" type="number" id="gen-length" value="24" min="8" max="128"></label>
          <label class="label cursor-pointer justify-start gap-2"><input type="checkbox" id="gen-symbols" class="checkbox" checked>
            <span class="label-text">Include symbols</span></label>
          <button class="btn btn-sm" type="button" id="gen-password">Generate password</button>
          <textarea class="textarea textarea-bordered w-full font-mono text-xs" id="gen-password-result" rows="2" readonly></textarea>
        </div>
        <div class="space-y-2">
          <label class="form-control"><span class="label-text">Key type</span>
            <select class="select select-bordered w-full" id="gen-key-type">
              {''.join(f'<option value="{_e(kind)}">{_e(kind.upper())}</option>' for kind in core.KEY_TYPES)}
            </select></label>
          <input class="input input-bordered w-full" id="gen-key-comment" placeholder="comment (optional)">
          <button class="btn btn-sm" type="button" id="gen-key">Generate key</button>
          <textarea class="textarea textarea-bordered w-full font-mono text-xs" id="gen-public-result" rows="2" readonly placeholder="Public key"></textarea>
        </div>
      </div>
      <textarea class="textarea textarea-bordered w-full font-mono text-xs" id="gen-private-result" rows="4" readonly placeholder="Private key"></textarea>
    </div>
  </section>

  <div id="cred-view-panel" class="card bg-base-100 border border-base-300 hidden">
    <div class="card-body"><h2 class="card-title text-lg" id="cred-view-title"></h2>
      <pre class="whitespace-pre-wrap text-xs" id="cred-view-body"></pre></div>
  </div>
</div>
<script>
(function () {{
  const $ = (id) => document.getElementById(id);
  const notify = (message, bad) => {{
    if (window.zbcToast) {{ window.zbcToast(message, bad ? 'error' : 'success'); return; }}
    alert(message);
  }};
  async function post(fields) {{
    const body = new URLSearchParams(fields);
    const response = await fetch('/api/credentials', {{ method: 'POST', body }});
    return response.json();
  }}
  function clearForm() {{
    ['cred-previous','cred-name','cred-username','cred-password','cred-key','cred-key-comment'].forEach(id => $(id).value = '');
    $('cred-key-type').value = '';
  }}
  $('cred-clear').addEventListener('click', clearForm);
  $('cred-form').addEventListener('submit', async (event) => {{
    event.preventDefault();
    const result = await post({{
      action: 'save', previous: $('cred-previous').value, name: $('cred-name').value,
      username: $('cred-username').value, password: $('cred-password').value,
      key_type: $('cred-key-type').value, key: $('cred-key').value
    }});
    notify(result.message || 'Saved', !result.ok);
    if (result.ok) {{ clearForm(); location.reload(); }}
  }});
  document.querySelectorAll('[data-cred-delete]').forEach((button) => button.addEventListener('click', async () => {{
    if (!confirm('Delete credential ' + button.dataset.credDelete + '?')) return;
    const result = await post({{ action: 'delete', name: button.dataset.credDelete }});
    notify(result.message || 'Deleted', !result.ok);
    if (result.ok) location.reload();
  }}));
  document.querySelectorAll('[data-cred-edit]').forEach((button) => button.addEventListener('click', async () => {{
    const result = await post({{ action: 'get', name: button.dataset.credEdit }});
    if (!result.ok) {{ notify(result.message, true); return; }}
    const item = result.credential;
    $('cred-previous').value = item.name; $('cred-name').value = item.name;
    $('cred-username').value = item.username || '';
    $('cred-password').value = item.password || '';
    $('cred-key-type').value = item.key_type || '';
    $('cred-key').value = item.key || '';
    $('cred-key-comment').value = '';
    $('cred-name').scrollIntoView({{ behavior: 'smooth' }});
  }}));
  document.querySelectorAll('[data-cred-view]').forEach((button) => button.addEventListener('click', async () => {{
    const result = await post({{ action: 'get', name: button.dataset.credView }});
    if (!result.ok) {{ notify(result.message, true); return; }}
    const item = result.credential;
    $('cred-view-title').textContent = item.name;
    $('cred-view-body').textContent = 'Username: ' + (item.username || '-') + '\\nPassword: ' +
      (item.password || '-') + '\\nKey type: ' + (item.key_type || '-') + '\\n' + (item.key || '');
    $('cred-view-panel').classList.remove('hidden');
  }}));
  $('gen-password').addEventListener('click', async () => {{
    const result = await post({{ action: 'generate_password', length: $('gen-length').value,
      symbols: $('gen-symbols').checked ? '1' : '0' }});
    if (!result.ok) {{ notify(result.message, true); return; }}
    $('gen-password-result').value = result.value;
  }});
  $('gen-key').addEventListener('click', async () => {{
    const result = await post({{ action: 'generate_key', key_type: $('gen-key-type').value,
      comment: $('gen-key-comment').value }});
    if (!result.ok) {{ notify(result.message, true); return; }}
    $('gen-private-result').value = result.private_key;
    $('gen-public-result').value = result.public_key;
  }});
}})();
</script>
"""
    return {"{{VAULT}}": markup}


def api_credentials(query: dict[str, list[str]] | None) -> dict[str, Any]:
    """JSON bridge for the vault page; actions are fixed names, never commands."""
    action = _field(query, "action")
    if action == "list":
        return {"ok": True, "credentials": core.listing()}
    if action == "get":
        entry = core.find(_field(query, "name"))
        if entry is None:
            return {"ok": False, "message": "Credential not found."}
        return {"ok": True, "credential": entry}
    if action == "save":
        entry, error = core.upsert({
            "name": _field(query, "name"),
            "username": _field(query, "username"),
            "password": _field(query, "password"),
            "key_type": _field(query, "key_type"),
            "key": _field(query, "key"),
        }, previous=_field(query, "previous"))
        if error:
            return {"ok": False, "message": error}
        return {"ok": True, "message": f"Saved credential {entry['name']}."}
    if action == "delete":
        name = _field(query, "name")
        if core.find(name) is None:
            return {"ok": False, "message": "Credential not found."}
        core.delete(name)
        return {"ok": True, "message": f"Deleted credential {name}."}
    if action == "generate_password":
        return {"ok": True, "value": core.generate_password(
            _field(query, "length", "24"), _field(query, "symbols", "1") != "0")}
    if action == "generate_key":
        private, public, error = core.generate_key(
            _field(query, "key_type", "ed25519"), _field(query, "comment"))
        if error:
            return {"ok": False, "message": error}
        return {"ok": True, "private_key": private, "public_key": public}
    return {"ok": False, "message": "Unknown action."}
