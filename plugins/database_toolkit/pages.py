"""Trusted page handlers for the Database Toolkit plugin.

The core app calls the ``render_*``, ``api_database``, ``db_status`` and
``home_widget`` handlers declared in ``plugin.json``. All database work is done
by ``database_core`` through fixed argv lists with ``shell=False``. Form values
only select an engine, a saved item or a validated identifier; they never
become an OS command or a filesystem path.
"""

from __future__ import annotations

import html
import importlib.util
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

_spec = importlib.util.spec_from_file_location("zbc_database_core", HERE / "database_core.py")
if _spec is None or _spec.loader is None:
    raise RuntimeError("Cannot load database_core.py")
database_core = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(database_core)

try:
    import scheduler as _scheduler
except ImportError:  # standalone import without the core app on sys.path
    _scheduler = None

SCHEDULER_JOBS = {
    "db_backup": {
        "label": "Database backup",
        "description": "Back up all enabled database schemas with the configured concurrency limits.",
        "handler": "scheduled_backup",
        "default_config": {"managed_by": "database_toolkit"},
    }
}


def scheduled_backup(config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Handler invoked by the core scheduler for the ``db_backup`` job type."""
    return database_core.scheduled_backup(config)


def _e(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _field(query: dict[str, list[str]] | None, name: str, default: str = "") -> str:
    values = (query or {}).get(name) or []
    return str(values[0]) if values else default


def _checked(value: Any) -> str:
    return " checked" if value else ""


def _ok(message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": True, "message": message, **extra}


def _fail(message: str) -> dict[str, Any]:
    return {"ok": False, "message": message}


def _intro(title: str, text: str, buttons: str = "") -> str:
    return (
        '<div class="mb-4 flex flex-wrap items-center justify-between gap-2">'
        f'<div><h2 class="text-xl font-semibold">{_e(title)}</h2>'
        f'<p class="text-sm text-base-content/60">{_e(text)}</p></div>{buttons}</div>'
    )


def _daemon_banner() -> str:
    state = database_core.daemon_state()
    if state["state"] == "running":
        return ""
    return (
        '<div role="alert" class="alert alert-warning text-sm mb-4">'
        f'<span>{_e(state["message"])} Database engines need a running Docker daemon. '
        'Use the <a class="link" href="/docker/containers">Docker Toolkit</a> to start it.</span>'
        "</div>"
    )


def _dependency_banner(settings: dict[str, Any]) -> str:
    active = [key for key, cfg in settings["engines"].items() if cfg.get("enabled")]
    if not active:
        return ""
    return (
        '<div role="status" class="alert alert-info text-sm mb-4">'
        "<span>These containers are deployed and managed here; you do not need to "
        "control them from Docker Toolkit. Their Compose projects are marked "
        "<code>zerrkit.managed_by: database_toolkit</code>.</span></div>"
    )


def _script() -> str:
    """Shared AJAX helpers. Plain string so JavaScript braces stay untouched."""
    return """
<script>
(function () {
  var ENDPOINT = '/api/database';
  function params(fields) {
    var body = new URLSearchParams();
    Object.keys(fields).forEach(function (key) {
      if (fields[key] !== undefined && fields[key] !== null) body.append(key, fields[key]);
    });
    return body;
  }
  function toast(message, ok) {
    if (window.zbcToast) window.zbcToast(message, ok);
    else console.log((ok ? 'OK: ' : 'Error: ') + message);
  }
  window.zbcDbPost = function (fields, reload) {
    fetch(ENDPOINT, {method: 'POST', body: params(fields)})
      .then(function (r) { return r.json(); })
      .then(function (data) {
        toast(data.message || (data.ok ? 'Done' : 'Failed'), !!data.ok);
        if (data.ok && reload) setTimeout(function () { location.reload(); }, 400);
      })
      .catch(function () { toast('Request failed', false); });
  };
  window.zbcDbForm = function (form, action) {
    var fields = {action: action};
    new FormData(form).forEach(function (value, key) { fields[key] = value; });
    window.zbcDbPost(fields, true);
  };
  window.zbcDbLog = function (fields) {
    fetch(ENDPOINT, {method: 'POST', body: params(fields)})
      .then(function (r) { return r.json(); })
      .then(function (data) {
        var pre = document.getElementById('zbc-db-log-text');
        var dialog = document.getElementById('zbc-db-log-dialog');
        if (pre) pre.textContent = data.ok ? (data.output || 'No output.') : (data.message || 'Failed.');
        if (dialog && typeof dialog.showModal === 'function') dialog.showModal();
        else toast(data.message || 'Done', !!data.ok);
      })
      .catch(function () { toast('Request failed', false); });
  };
  document.addEventListener('click', function (event) {
    var button = event.target.closest('[data-confirm]');
    if (button && !window.confirm(button.dataset.confirm)) event.preventDefault();
  });
})();
</script>
"""


def _log_dialog() -> str:
    return (
        '<dialog id="zbc-db-log-dialog" class="modal">'
        '<div class="modal-box max-w-4xl"><h3 class="font-semibold mb-2">Engine log</h3>'
        '<pre id="zbc-db-log-text" class="max-h-96 overflow-auto whitespace-pre-wrap '
        'rounded-box bg-base-200 p-3 text-xs"></pre>'
        '<div class="modal-action"><form method="dialog"><button class="btn btn-sm">Close</button></form></div>'
        "</div></dialog>"
    )


# --- Engines -----------------------------------------------------------------------

def render_engines(query: dict[str, list[str]]) -> dict[str, str]:
    settings = database_core.load_settings()
    content = _intro(
        "Database engines",
        "Deploy and control one Docker container per enabled database engine.",
    )
    content += _daemon_banner() + _dependency_banner(settings)
    cards: list[str] = []
    for key, info in database_core.ENGINES.items():
        cfg = settings["engines"][key]
        state = database_core.container_state(key)
        schemas = [item for item in settings["schemas"] if item.get("engine") == key]
        status_badge = (
            '<span class="badge badge-sm badge-soft badge-success">Running</span>'
            if state["running"] else
            '<span class="badge badge-sm badge-soft badge-ghost">Stopped</span>'
        )
        enabled_badge = (
            '<span class="badge badge-sm badge-soft badge-info">Enabled</span>'
            if cfg.get("enabled") else
            '<span class="badge badge-sm badge-soft badge-ghost">Disabled</span>'
        )
        actions = (
            f'<button type="button" class="btn btn-sm btn-primary" onclick="zbcDbPost({{action: \'engine_action\', engine: \'{key}\', op: \'deploy\'}}, true)">Deploy / update</button>'
            f'<button type="button" class="btn btn-sm" onclick="zbcDbPost({{action: \'engine_action\', engine: \'{key}\', op: \'start\'}}, true)">Start</button>'
            f'<button type="button" class="btn btn-sm" onclick="zbcDbPost({{action: \'engine_action\', engine: \'{key}\', op: \'stop\'}}, true)">Stop</button>'
            f'<button type="button" class="btn btn-sm" onclick="zbcDbPost({{action: \'engine_action\', engine: \'{key}\', op: \'restart\'}}, true)">Restart</button>'
            f'<button type="button" class="btn btn-sm" onclick="zbcDbLog({{action: \'engine_action\', engine: \'{key}\', op: \'logs\'}})">Logs</button>'
            f'<button type="button" class="btn btn-sm btn-error" data-confirm="Remove the {_e(info["label"])} container? Named volumes are kept." onclick="zbcDbPost({{action: \'engine_action\', engine: \'{key}\', op: \'remove\'}}, true)">Remove</button>'
        )
        cards.append(f"""      <section class="card card-border bg-base-100">
        <form id="db-engine-{key}" class="card-body gap-3">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <h3 class="card-title text-base">{_e(info['label'])}</h3>
            <div class="flex flex-wrap gap-1">{enabled_badge}{status_badge}</div>
          </div>
          <div class="grid gap-3 sm:grid-cols-3">
            <label class="form-control"><span class="label-text">Host port</span>
              <input class="input input-sm w-full" type="number" name="port" min="1" max="65535" value="{_e(cfg.get('port') or info['port'])}"></label>
            <label class="form-control"><span class="label-text">Root password</span>
              <input class="input input-sm w-full" type="password" name="password" autocomplete="off" placeholder="{'saved (leave blank to keep)' if cfg.get('password') else 'set a password'}"></label>
            <label class="form-control"><span class="label-text">Image</span>
              <input class="input input-sm w-full" type="text" name="image" maxlength="120" value="{_e(cfg.get('image') or info['image'])}"></label>
          </div>
          <div class="flex flex-wrap items-center gap-4">
            <label class="flex items-center gap-2 text-sm"><input class="checkbox checkbox-sm" type="checkbox" name="enabled"{_checked(cfg.get('enabled'))}> Enabled</label>
            <label class="flex items-center gap-2 text-sm"><input class="checkbox checkbox-sm" type="checkbox" name="backup_enabled"{_checked(cfg.get('backup_enabled'))}> Backups</label>
            <label class="flex items-center gap-2 text-sm">Max concurrent backups
              <select class="select select-sm" name="max_concurrent">
              {''.join(f'<option value="{n}"{" selected" if n == int(cfg.get("max_concurrent") or 1) else ""}>{n}</option>' for n in range(1, 9))}
              </select></label>
            <span class="text-xs text-base-content/60">{len(schemas)} schema(s) · {_e(database_core.human_size(sum(database_core.schema_size(key, str(s.get('name')), cfg) for s in schemas)))}</span>
          </div>
          <div class="card-actions flex-wrap gap-2">
            <button type="button" class="btn btn-sm btn-primary" onclick="zbcDbForm(document.getElementById('db-engine-{key}'), 'save_engine')">Save settings</button>
            {actions}
          </div>
        </form>
      </section>""")
    content += '<section class="grid grid-cols-1 gap-4 mb-4">' + "\n".join(cards) + "</section>"
    content += (
        '<p class="text-sm text-base-content/60">'
        "Containers use a named volume and labels so they can be redeployed from this page "
        "without losing data. Passwords are stored locally in the plugin data folder and "
        "shown only as masked fields.</p>"
    )
    content += _log_dialog() + _script()
    return {"{{ENGINES}}": content}


# --- Schemas -----------------------------------------------------------------------

def _engine_tabs(settings: dict[str, Any], selected: str) -> str:
    links = ['<a class="btn btn-sm btn-ghost" href="/database/schemas">All</a>']
    for key, info in database_core.ENGINES.items():
        active = "btn-active" if key == selected else ""
        links.append(
            f'<a class="btn btn-sm {active}" href="/database/schemas?engine={key}">'
            f'{_e(info["label"])}</a>'
        )
    return '<div class="join mb-4">' + "".join(links) + "</div>"


def render_schemas(query: dict[str, list[str]]) -> dict[str, str]:
    settings = database_core.load_settings()
    selected = _field(query, "engine")
    if selected not in database_core.ENGINES:
        selected = ""
    edit_id = _field(query, "edit")
    content = _intro(
        "Schemas and users",
        "Create, update and remove schemas and their users on each engine.",
    )
    content += _daemon_banner() + _engine_tabs(settings, selected)
    records = [item for item in settings["schemas"]
               if not selected or item.get("engine") == selected]
    cards: list[str] = []
    for record in records:
        engine = str(record.get("engine") or "")
        label = database_core.ENGINES.get(engine, {}).get("label", engine)
        size = database_core.schema_size(
            engine, str(record.get("name")), settings["engines"].get(engine, {})
        )
        backup_badge = (
            '<span class="badge badge-sm badge-soft badge-success">Backups on</span>'
            if record.get("backup_enabled") else
            '<span class="badge badge-sm badge-soft badge-ghost">Backups off</span>'
        )
        identifier = _e(record.get("id") or "")
        database = _e(record.get("name") or "")
        cards.append(f"""      <article class="card card-border bg-base-100">
        <div class="card-body gap-2">
          <div class="flex flex-wrap items-start justify-between gap-2">
            <div><h3 class="card-title text-base">{database}</h3>
              <p class="text-xs text-base-content/60">{_e(label)} · user <code>{_e(record.get('user') or '')}</code></p></div>
            <div class="flex flex-wrap gap-1"><span class="badge badge-sm badge-soft badge-info">{_e(database_core.human_size(size))}</span>{backup_badge}</div>
          </div>
          <div class="card-actions flex-wrap gap-2">
            <a class="btn btn-sm btn-ghost" href="/database/schemas?engine={_e(engine)}&edit={identifier}">Edit</a>
            <button type="button" class="btn btn-sm" onclick="zbcDbPost({{action: 'run_backup', engine: '{_e(engine)}', schema: '{database}'}}, false)">Back up now</button>
            <button type="button" class="btn btn-sm btn-error" data-confirm="Drop database {database} and its user?" onclick="zbcDbPost({{action: 'delete_schema', id: '{identifier}', drop: '1'}}, true)">Delete</button>
          </div>
        </div>
      </article>""")
    content += '<section class="grid grid-cols-1 gap-4 mb-4">' + (
        "\n".join(cards) or (
            '<article class="card card-border bg-base-100"><div class="card-body">'
            '<p class="text-sm text-base-content/60">No schemas registered yet. Add one below.</p>'
            '</div></article>'
        )
    ) + "</section>"
    editing = next((item for item in settings["schemas"]
                    if item.get("id") == edit_id), None)
    record = editing or {}
    options = "\n".join(
        f'<option value="{key}"{" selected" if key == record.get("engine") == selected or (not record and key == selected) else ""}>'
        f'{_e(info["label"])}</option>'
        for key, info in database_core.ENGINES.items()
    )
    content += f"""      <details class="collapse collapse-arrow bg-base-100"{" open" if editing else ""}>
        <summary class="collapse-title font-medium">{'Edit schema' if editing else 'Add schema'}</summary>
        <div class="collapse-content">
          <form id="db-schema-form" class="grid gap-3 py-2">
            <input type="hidden" name="id" value="{_e(record.get('id') or '')}">
            <div class="grid gap-3 sm:grid-cols-3">
              <label class="form-control"><span class="label-text">Engine</span>
                <select class="select select-sm w-full" name="engine">{options}</select></label>
              <label class="form-control"><span class="label-text">Schema / database</span>
                <input class="input input-sm w-full" type="text" name="schema" maxlength="64" required value="{_e(record.get('name') or '')}" placeholder="appdb"></label>
              <label class="form-control"><span class="label-text">User</span>
                <input class="input input-sm w-full" type="text" name="user" maxlength="64" value="{_e(record.get('user') or '')}" placeholder="appuser"></label>
            </div>
            <label class="form-control"><span class="label-text">User password</span>
              <input class="input input-sm w-full" type="password" name="password" autocomplete="off" placeholder="{'saved (leave blank to keep)' if record else 'generated if blank'}"></label>
            <label class="flex items-center gap-2 text-sm"><input class="checkbox checkbox-sm" type="checkbox" name="backup_enabled"{_checked(record.get('backup_enabled'))}> Include in scheduled backups</label>
            <div class="card-actions">
              <button type="button" class="btn btn-sm btn-primary" onclick="zbcDbForm(document.getElementById('db-schema-form'), '{'update_schema' if editing else 'create_schema'}')">{'Save changes' if editing else 'Create schema'}</button>
              <a class="btn btn-sm btn-ghost" href="/database/schemas">Cancel</a>
            </div>
          </form>
        </div>
      </details>"""
    content += (
        '<p class="mt-4 text-xs text-base-content/60">'
        "Names use letters, digits and underscores. Deleting a record without "
        "<code>Drop database</code> removes it only from this toolkit.</p>"
    )
    content += _script()
    content += (
        '<script>window.zbcDbDropSchema = function (id, name) {'
        "zbcDbPost({action: 'delete_schema', id: id}, true); };</script>"
    )
    return {"{{SCHEMAS}}": content}


# --- SQL executor ------------------------------------------------------------------

def _saved_query_options(settings: dict[str, Any], selected: str) -> str:
    options = ['<option value="">Choose a saved query…</option>']
    for item in settings["queries"]:
        identifier = _e(item.get("id") or "")
        name = _e(item.get("name") or "")
        options.append(
            f'<option value="{identifier}"{" selected" if identifier == selected else ""}>{name}</option>'
        )
    return "\n".join(options)


def render_sql(query: dict[str, list[str]]) -> dict[str, str]:
    settings = database_core.load_settings()
    selected_query = _field(query, "query")
    record = next((item for item in settings["queries"]
                   if item.get("id") == selected_query), None)
    content = _intro(
        "SQL executor",
        "Run a statement against a managed schema, lint it first and save useful queries for reuse.",
    )
    content += _daemon_banner()
    engines = database_core.ENGINES
    engine_options = "\n".join(
        f'<option value="{key}"{" selected" if key == (record or {}).get("engine") else ""}>'
        f'{_e(info["label"])}</option>'
        for key, info in engines.items()
    )
    schema_options: list[str] = ['<option value="">Choose a schema…</option>']
    for item in settings["schemas"]:
        name = str(item.get("name") or "")
        schema_options.append(
            f'<option value="{_e(name)}"{" selected" if name == (record or {}).get("schema") else ""}>'
            f'{_e(engines.get(str(item.get("engine")), {}).get("label", ""))} / {_e(name)}</option>'
        )
    content += f"""    <div class="grid gap-4 lg:grid-cols-3">
      <section class="card card-border bg-base-100 lg:col-span-2">
        <form id="db-sql-form" class="card-body gap-3">
          <div class="grid gap-3 sm:grid-cols-2">
            <label class="form-control"><span class="label-text">Engine</span>
              <select class="select select-sm w-full" name="engine">{engine_options}</select></label>
            <label class="form-control"><span class="label-text">Schema</span>
              <select class="select select-sm w-full" name="schema">{''.join(schema_options)}</select></label>
          </div>
          <label class="form-control"><span class="label-text">SQL</span>
            <textarea class="textarea w-full font-mono text-sm" name="sql" id="db-sql-text" rows="12" spellcheck="false" placeholder="SELECT * FROM information_schema.tables;">{_e((record or {}).get('sql') or '')}</textarea></label>
          <div class="flex flex-wrap items-center gap-2">
            <button type="button" class="btn btn-sm btn-primary" onclick="zbcDbSqlAction('execute_sql')">Run SQL</button>
            <button type="button" class="btn btn-sm" onclick="zbcDbSqlAction('run_lint')">Lint only</button>
            <button type="button" class="btn btn-sm btn-ghost" onclick="zbcDbPost({{action: 'save_query', id: '{_e((record or {}).get('id') or '')}', name: document.getElementById('db-query-name').value, engine: document.querySelector('#db-sql-form [name=engine]').value, schema: document.querySelector('#db-sql-form [name=schema]').value, sql: document.getElementById('db-sql-text').value}}, true)">Save query</button>
          </div>
        </form>
      </section>
      <section class="card card-border bg-base-100">
        <div class="card-body gap-3">
          <h3 class="card-title text-base">Saved queries</h3>
          <select class="select select-sm w-full" id="db-query-picker" onchange="zbcDbLoadQuery()">
            {_saved_query_options(settings, selected_query)}
          </select>
          <label class="form-control"><span class="label-text">Name for saving</span>
            <input class="input input-sm w-full" id="db-query-name" type="text" maxlength="80" value="{_e((record or {}).get('name') or '')}" placeholder="Top tables"></label>
          <button type="button" class="btn btn-sm btn-error" onclick="zbcDbPost({{action: 'delete_query', id: document.getElementById('db-query-picker').value}}, true)">Delete selected query</button>
          <h3 class="card-title text-base mt-2">Lint / result</h3>
          <ul id="db-lint-list" class="text-xs space-y-1"></ul>
          <pre id="db-sql-output" class="max-h-72 overflow-auto whitespace-pre-wrap rounded-box bg-base-200 p-3 text-xs"></pre>
        </div>
      </section>
    </div>"""
    content += _script()
    content += """
<script>
(function () {
  window.zbcDbLoadQuery = function () {
    var id = document.getElementById('db-query-picker').value;
    if (id) location.href = '/database/sql?query=' + encodeURIComponent(id);
  };
  window.zbcDbSqlAction = function (action) {
    var form = document.getElementById('db-sql-form');
    var fields = {action: action};
    new FormData(form).forEach(function (value, key) { fields[key] = value; });
    fetch('/api/database', {method: 'POST', body: new URLSearchParams(fields)})
      .then(function (r) { return r.json(); })
      .then(function (data) {
        var list = document.getElementById('db-lint-list');
        var pre = document.getElementById('db-sql-output');
        if (list) {
          list.innerHTML = '';
          (data.issues || []).forEach(function (issue) {
            var li = document.createElement('li');
            li.className = issue.level === 'error' ? 'text-error' : 'text-warning';
            li.textContent = issue.level + ': ' + issue.message;
            list.appendChild(li);
          });
        }
        if (pre) pre.textContent = data.output || data.message || '';
        if (window.zbcToast) window.zbcToast(data.message || 'Done', !!data.ok);
      })
      .catch(function () { if (window.zbcToast) window.zbcToast('Request failed', false); });
  };
  var text = document.getElementById('db-sql-text');
  if (text) text.addEventListener('input', function () {
    fetch('/api/database', {method: 'POST', body: new URLSearchParams({action: 'run_lint', sql: text.value})})
      .then(function (r) { return r.json(); })
      .then(function (data) {
        var list = document.getElementById('db-lint-list');
        if (!list) return;
        list.innerHTML = '';
        (data.issues || []).forEach(function (issue) {
          var li = document.createElement('li');
          li.className = issue.level === 'error' ? 'text-error' : 'text-warning';
          li.textContent = issue.level + ': ' + issue.message;
          list.appendChild(li);
        });
      }).catch(function () {});
  });
})();
</script>"""
    return {"{{SQL}}": content}


# --- Backups -----------------------------------------------------------------------

def render_backups(query: dict[str, list[str]]) -> dict[str, str]:
    settings = database_core.load_settings()
    content = _intro(
        "Database backups",
        "Run backups on demand, restore a point and schedule them through the app scheduler.",
    )
    content += _daemon_banner()
    job_note = "No scheduler job yet; saving backup settings creates one."
    if _scheduler is not None:
        job = _scheduler.find_managed_job(
            job_type="db_backup", owner="database_toolkit"
        )
        if job:
            job_note = (
                f'Scheduler job <a class="link" href="/scheduler/{_e(job["id"])}/edit">'
                f'{_e(job["name"])}</a> runs {_e(_scheduler.format_interval(int(job["interval_seconds"])))}.'
            )
    interval_options = "\n".join(
        f'<option value="{seconds}"{" selected" if seconds == settings["backup_interval"] else ""}>'
        f'{_e(_scheduler.format_interval(seconds) if _scheduler else str(seconds) + "s")}</option>'
        for seconds in database_core.BACKUP_INTERVALS
    )
    content += f"""    <section class="card card-border bg-base-100 mb-4">
      <form id="db-backup-settings" class="card-body gap-3">
        <h3 class="card-title text-base">Backup schedule</h3>
        <div class="grid gap-3 sm:grid-cols-2">
          <label class="form-control"><span class="label-text">Interval</span>
            <select class="select select-sm w-full" name="backup_interval">{interval_options}</select></label>
          <p class="text-xs text-base-content/60 self-end">{job_note}</p>
        </div>
        <div class="card-actions">
          <button type="button" class="btn btn-sm btn-primary" onclick="zbcDbForm(document.getElementById('db-backup-settings'), 'save_backup_settings')">Save schedule</button>
          <button type="button" class="btn btn-sm" onclick="zbcDbPost({{action: 'run_scheduled'}}, false)">Run all backups now</button>
        </div>
      </form>
    </section>"""
    rows: list[str] = []
    for record in settings["backups"][:100]:
        identifier = _e(record.get("id") or "")
        engine = str(record.get("engine") or "")
        label = database_core.ENGINES.get(engine, {}).get("label", engine)
        rows.append(f"""        <article class="card card-border bg-base-100">
          <div class="card-body gap-2">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div><h3 class="card-title text-base">{_e(record.get('schema') or '')}</h3>
                <p class="text-xs text-base-content/60">{_e(label)} · {_e(record.get('created_at') or '')} · {_e(record.get('source') or 'manual')}</p></div>
              <span class="badge badge-sm badge-soft badge-info">{_e(database_core.human_size(int(record.get('size') or 0)))}</span>
            </div>
            <div class="card-actions flex-wrap gap-2">
              <button type="button" class="btn btn-sm btn-error" data-confirm="Restore this backup? Current data will be overwritten." onclick="zbcDbPost({{action: 'restore_backup', id: '{identifier}'}}, false)">Restore</button>
              <button type="button" class="btn btn-sm btn-ghost" data-confirm="Delete this backup file?" onclick="zbcDbPost({{action: 'delete_backup', id: '{identifier}'}}, true)">Delete</button>
            </div>
          </div>
        </article>""")
    content += '<section class="grid grid-cols-1 gap-4">' + (
        "\n".join(rows) or (
            '<article class="card card-border bg-base-100"><div class="card-body">'
            '<p class="text-sm text-base-content/60">No backups yet. Turn on backups for a schema on the Engines/Schemas pages, then run one above.</p>'
            '</div></article>'
        )
    ) + "</section>"
    content += (
        '<p class="mt-4 text-xs text-base-content/60">'
        "Backups are written under the plugin data folder so marketplace updates keep them. "
        "A managed scheduler job runs every configured interval and respects each engine's "
        "concurrent-backup limit.</p>"
    )
    content += _script()
    return {"{{BACKUPS}}": content}


# --- JSON bridge and widget --------------------------------------------------------

def api_database(query: dict[str, list[str]] | None = None) -> dict[str, Any]:
    action = _field(query, "action")
    settings = database_core.load_settings()

    if action in ("run_lint", "lint_sql"):
        issues = database_core.lint_sql(_field(query, "sql"))
        return _ok(
            "; ".join(item["message"] for item in issues) if issues else "No issues found.",
            issues=issues,
        )

    if action == "execute_sql":
        ok, output = database_core.execute_sql(
            settings, _field(query, "engine"), _field(query, "schema"),
            _field(query, "sql"),
        )
        issues = database_core.lint_sql(_field(query, "sql"))
        return _ok(
            "SQL executed." if ok else (output[:300] or "SQL failed."),
            ok=ok, output=output, issues=issues,
        )

    if action == "save_engine":
        engine = _field(query, "engine")
        try:
            engine = database_core._engine(engine)
        except ValueError as exc:
            return _fail(str(exc))
        cfg = settings["engines"][engine]
        try:
            cfg["port"] = int(_field(query, "port", str(cfg["port"])))
            cfg["password"] = database_core._password(
                _field(query, "password"), str(cfg.get("password") or "")
            )
        except (ValueError, TypeError) as exc:
            return _fail(str(exc))
        if not 1 <= cfg["port"] <= 65535:
            return _fail("Port must be between 1 and 65535.")
        image = _field(query, "image").strip()
        if image:
            if not re_image(image):
                return _fail("Image must be a simple name such as postgres:16.")
            cfg["image"] = image
        cfg["enabled"] = _field(query, "enabled") in ("1", "true", "on", "yes")
        cfg["backup_enabled"] = _field(query, "backup_enabled") in ("1", "true", "on", "yes")
        try:
            cfg["max_concurrent"] = int(_field(query, "max_concurrent", "1"))
        except ValueError:
            cfg["max_concurrent"] = 1
        database_core.save_settings(settings)
        return _ok(f"Saved {database_core.ENGINES[engine]['label']} settings.")

    if action == "engine_action":
        engine = _field(query, "engine")
        try:
            engine = database_core._engine(engine)
        except ValueError as exc:
            return _fail(str(exc))
        ok, output = database_core.engine_action(
            engine, _field(query, "op"), settings["engines"][engine]
        )
        return _ok(output[:300] or "Done.", ok=ok, output=output[:8000])

    if action == "create_schema":
        try:
            ok, message = database_core.create_schema(
                settings, _field(query, "engine"), _field(query, "schema"),
                _field(query, "user"), _field(query, "password"),
            )
        except ValueError as exc:
            return _fail(str(exc))
        return _ok(message, ok=ok)

    if action == "update_schema":
        try:
            ok, message = database_core.update_schema(
                settings, _field(query, "id"), _field(query, "password"),
                _field(query, "backup_enabled") in ("1", "true", "on", "yes")
                if "backup_enabled" in (query or {}) else None,
            )
        except ValueError as exc:
            return _fail(str(exc))
        return _ok(message, ok=ok)

    if action == "delete_schema":
        try:
            ok, message = database_core.delete_schema(
                settings, _field(query, "id"), _field(query, "drop") == "1"
            )
        except ValueError as exc:
            return _fail(str(exc))
        return _ok(message, ok=ok)

    if action == "save_query":
        try:
            ok, message = database_core.save_query(
                settings, _field(query, "id"), _field(query, "name"),
                _field(query, "engine"), _field(query, "schema"), _field(query, "sql"),
            )
        except ValueError as exc:
            return _fail(str(exc))
        return _ok(message, ok=ok)

    if action == "delete_query":
        result = database_core.delete_query(settings, _field(query, "id"))
        return _ok(result["message"], ok=result["ok"])

    if action == "run_backup":
        try:
            result = database_core.run_backup(
                settings, _field(query, "engine"), _field(query, "schema")
            )
        except ValueError as exc:
            return _fail(str(exc))
        return _ok(result["message"], ok=result["ok"])

    if action == "run_scheduled":
        result = database_core.scheduled_backup()
        return _ok(result["message"], ok=result["ok"], lines=result.get("lines", []))

    if action == "restore_backup":
        try:
            result = database_core.restore_backup(settings, _field(query, "id"))
        except ValueError as exc:
            return _fail(str(exc))
        return _ok(result["message"], ok=result["ok"])

    if action == "delete_backup":
        result = database_core.delete_backup(settings, _field(query, "id"))
        return _ok(result["message"], ok=result["ok"])

    if action == "save_backup_settings":
        try:
            interval = int(_field(query, "backup_interval", "86400"))
        except ValueError:
            return _fail("Invalid backup interval.")
        if interval not in database_core.BACKUP_INTERVALS:
            return _fail("Choose a listed backup interval.")
        settings["backup_interval"] = interval
        database_core.save_settings(settings)
        if _scheduler is not None:
            _scheduler.ensure_job(
                job_type="db_backup", name="Database backups",
                interval_seconds=interval,
                config={"managed_by": "database_toolkit"},
                owner="database_toolkit",
            )
        return _ok("Saved the backup schedule.")

    return _fail("Unknown action.")


def re_image(value: str) -> bool:
    import re
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,110}", value))


def db_status(query: dict[str, list[str]] | None = None) -> dict[str, Any]:
    return database_core.status()


def home_widget(query: dict[str, list[str]] | None = None) -> dict[str, str]:
    state = database_core.status()
    badges: list[str] = []
    for engine in state["engines"]:
        kind = "badge-success" if engine["running"] else "badge-ghost"
        badges.append(
            f'<div class="flex flex-wrap items-center justify-between gap-2 border-b border-base-200 py-1">'
            f'<span class="text-sm">{_e(engine["label"])} <span class="badge badge-xs badge-soft {kind}">'
            f'{"running" if engine["running"] else "stopped"}</span></span>'
            f'<span class="text-xs text-base-content/60"><strong data-role="db-schemas-{_e(engine["key"])}">{int(engine["schema_count"])}</strong> schemas · '
            f'<span data-role="db-size-{_e(engine["key"])}">{_e(engine["size"])}</span></span></div>'
        )
    content = f"""      <article class="card card-border bg-base-100 min-w-0" data-db-widget>
        <div class="card-body gap-2">
          <div class="flex flex-wrap items-start justify-between gap-2">
            <div><h3 class="card-title text-base">Database Toolkit</h3>
              <p class="text-xs text-base-content/60">Schemas and storage per engine</p></div>
            <span class="badge badge-sm badge-soft badge-info" data-role="db-daemon">{_e(state['daemon'])}</span>
          </div>
          <div class="text-sm">
            {''.join(badges) or '<p class="text-xs text-base-content/60">No engines enabled yet.</p>'}
          </div>
          <div class="flex items-baseline gap-2">
            <span class="text-3xl font-semibold" data-role="db-total">{int(state['total_schemas'])}</span>
            <span class="text-sm text-base-content/60">schemas · <span data-role="db-total-size">{_e(state['total_size'])}</span></span>
          </div>
          <p class="text-xs text-base-content/60" data-role="db-backups">{int(state['backup_count'])} backups · {_e(state['backup_size'])}</p>
          <div class="card-actions justify-end">
            <a class="btn btn-sm btn-ghost" href="/database/engines">Manage databases</a>
          </div>
        </div>
      </article>
      <script>
      (function () {{
        var card = document.querySelector('[data-db-widget]');
        if (!card || card.dataset.wired) return;
        card.dataset.wired = '1';
        function set(role, value) {{
          var node = card.querySelector('[data-role="' + role + '"]');
          if (node) node.textContent = value;
        }}
        function refresh() {{
          fetch('/api/database/status', {{cache: 'no-store'}})
            .then(function (r) {{ return r.json(); }})
            .then(function (data) {{
              if (!data.ok) return;
              set('db-total', String(data.total_schemas));
              set('db-total-size', data.total_size || '0 B');
              set('db-daemon', data.daemon || 'unknown');
              set('db-backups', String(data.backup_count) + ' backups · ' + (data.backup_size || '0 B'));
              (data.engines || []).forEach(function (engine) {{
                set('db-schemas-' + engine.key, String(engine.schema_count));
                set('db-size-' + engine.key, engine.size || '0 B');
              }});
            }})
            .catch(function () {{ /* keep last known values offline */ }});
        }}
        setInterval(refresh, 5000);
      }})();
      </script>"""
    return {"{{DB_WIDGET}}": content}
