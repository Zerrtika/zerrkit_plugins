"""HTTP handlers for the Wiki plugin.

Pages: ``/wiki/pages``, ``/wiki/settings`` and the ``/api/wiki`` JSON bridge.
The bridge accepts fixed action names only. AI keys come from the core AI
Manager; wiki pages live locally or in a configured S3-compatible bucket.
"""

from __future__ import annotations

import html
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
_spec = importlib.util.spec_from_file_location("zbc_wiki_core", HERE / "wiki_core.py")
if _spec is None or _spec.loader is None:
    raise RuntimeError("Cannot load wiki_core.py")
core = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(core)


def _e(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)


def _field(query: dict[str, list[str]] | None, name: str, default: str = "") -> str:
    values = (query or {}).get(name) or []
    return str(values[0]) if values else default


def _price(value: Any) -> str:
    if value is None:
        return "\u2014"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "\u2014"
    if number == 0:
        return "$0"
    return f"${number:,.2f}"


_WIKI_STYLE = """
<style>
  .wiki-render { line-height: 1.65; }
  .wiki-render h1, .wiki-render h2, .wiki-render h3,
  .wiki-render h4, .wiki-render h5, .wiki-render h6 {
    font-weight: 600; line-height: 1.25; margin: 1.2em 0 0.45em;
  }
  .wiki-render h1 { font-size: 1.55rem; }
  .wiki-render h2 { font-size: 1.3rem; border-bottom: 1px solid var(--color-base-300); padding-bottom: 0.2em; }
  .wiki-render h3 { font-size: 1.12rem; }
  .wiki-render h4, .wiki-render h5, .wiki-render h6 { font-size: 1rem; }
  .wiki-render p { margin: 0.55em 0; }
  .wiki-render ul, .wiki-render ol { margin: 0.55em 0 0.55em 1.4em; }
  .wiki-render ul { list-style: disc; }
  .wiki-render ol { list-style: decimal; }
  .wiki-render li { margin: 0.2em 0; }
  .wiki-render code { background: var(--color-base-300); border-radius: 0.25rem; padding: 0.08em 0.3em; font-size: 0.9em; }
  .wiki-render pre code { background: transparent; padding: 0; }
  .wiki-render a { color: var(--color-primary); text-decoration: underline; text-underline-offset: 2px; }
  .wiki-render blockquote { color: var(--color-base-content); opacity: 0.85; }
  .wiki-render table { border-collapse: collapse; width: 100%; font-size: 0.9rem; }
  .wiki-render th, .wiki-render td { border: 1px solid var(--color-base-300); padding: 0.35rem 0.5rem; text-align: left; }
  .wiki-render img { max-width: 100%; }
  .wiki-editor textarea { font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, monospace); }
</style>
"""

_PRESET_SCRIPT = """
const WIKI_PRESETS = {
  readability: "Improve readability: use clear short headings, shorter sentences and lists where they help. Keep every fact, link and code block. Return only the finished Markdown.",
  shorter: "Make this wiki page shorter while keeping every important fact, link and code block. Remove repetition and filler. Return only the finished Markdown.",
  humanizer: "Rewrite this wiki page in a natural human voice. Remove AI-sounding phrases, forced contrasts, staged openers, repeated closers and sales language. Keep every fact and code block. Return only the finished Markdown.",
  adhd: "Reformat this wiki page for a reader with ADHD: lead with the answer or next action, number multi-step work, use short sections and match errors factually. Remove tangents and filler. Keep every fact and code block. Return only the finished Markdown."
};
"""

_EDITOR_SCRIPT = """<script>""" + _PRESET_SCRIPT.replace("const ", "window.") + """
(function () {
  const $ = (id) => document.getElementById(id);
  const notify = (message, bad) => {
    if (window.zbcToast) { window.zbcToast(message, bad ? 'error' : 'success'); return; }
    alert(message);
  };
  async function api(fields) {
    const response = await fetch('/api/wiki', {
      method: 'POST',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
      body: new URLSearchParams(fields)
    });
    return response.json();
  }
  const content = $('wiki-content');
  const preview = $('wiki-preview');
  let timer = null;
  let lastAIOriginal = '';
  function refreshPreview() {
    if (!content || !preview) return;
    api({ action: 'preview', content: content.value }).then(function (result) {
      if (result.ok) preview.innerHTML = result.html;
    }).catch(function () { /* keep the last preview */ });
  }
  function schedulePreview() {
    clearTimeout(timer);
    timer = setTimeout(refreshPreview, 350);
  }
  if (content) content.addEventListener('input', schedulePreview);
  document.querySelectorAll('[data-wiki-preset]').forEach(function (button) {
    button.addEventListener('click', function () {
      const key = button.dataset.wikiPreset;
      const prompt = $('wiki-run-prompt');
      if (prompt && window.WIKI_PRESETS[key]) {
        prompt.value = window.WIKI_PRESETS[key];
        prompt.focus();
      }
    });
  });
  const enhance = $('wiki-enhance');
  if (enhance) {
    enhance.addEventListener('click', async function () {
      if (!content.value.trim()) { notify('Write some Markdown first.', true); return; }
      const status = $('wiki-ai-status');
      enhance.disabled = true;
      status.textContent = 'Enhancing with AI\u2026';
      try {
        const result = await api({
          action: 'enhance',
          content: content.value,
          prompt: $('wiki-run-prompt').value
        });
        if (!result.ok) {
          status.textContent = result.error || 'Enhancement failed.';
          notify(result.error || 'Enhancement failed.', true);
          return;
        }
        lastAIOriginal = content.value;
        content.value = result.content;
        refreshPreview();
        $('wiki-undo-ai').classList.remove('hidden');
        status.textContent = 'Enhanced with ' + result.model + '. The run prompt was not saved.';
        notify('AI result applied.');
      } finally {
        enhance.disabled = false;
      }
    });
  }
  const undo = $('wiki-undo-ai');
  if (undo) {
    undo.addEventListener('click', function () {
      if (lastAIOriginal === '') return;
      content.value = lastAIOriginal;
      lastAIOriginal = '';
      undo.classList.add('hidden');
      refreshPreview();
      $('wiki-ai-status').textContent = 'Restored the text from before the AI edit.';
    });
  }
  const form = $('wiki-form');
  if (form) {
    form.addEventListener('submit', async function (event) {
      event.preventDefault();
      const result = await api({
        action: 'save',
        id: $('wiki-id').value,
        title: $('wiki-title').value,
        content: content.value
      });
      if (!result.ok) { notify(result.message || 'Could not save the page.', true); return; }
      notify(result.warning || result.message || 'Saved.');
      location.href = '/wiki/pages?id=' + encodeURIComponent(result.page.id);
    });
  }
  document.querySelectorAll('[data-wiki-delete]').forEach(function (button) {
    button.addEventListener('click', async function () {
      if (!confirm('Delete this wiki page? This cannot be undone.')) return;
      const result = await api({ action: 'delete', id: button.dataset.wikiDelete });
      notify(result.message || 'Deleted.', !result.ok);
      if (result.ok) location.href = '/wiki/pages';
    });
  });
  schedulePreview();
})();
</script>"""


def _page_link(page: dict[str, Any], selected: bool, q: str) -> str:
    css = "bg-base-200 font-medium" if selected else "hover:bg-base-200"
    query = f"?id={_e(page['id'])}"
    if q:
        query += "&q=" + _e(q)
    updated = _e(str(page["updated_at"]).replace("T", " ")[:16])
    return (
        f'<a class="block rounded-box px-3 py-2 {css}" href="/wiki/pages{query}">'
        f'<span class="block truncate text-sm">{_e(page["title"])}</span>'
        f'<span class="block text-xs opacity-60">{updated}</span></a>'
    )


def _viewer(page: dict[str, Any]) -> str:
    page_id = _e(page["id"])
    created = _e(str(page["created_at"]).replace("T", " ")[:16])
    updated = _e(str(page["updated_at"]).replace("T", " ")[:16])
    return f"""
    <article class="card bg-base-100 border border-base-300">
      <div class="card-body gap-3">
        <div class="flex flex-wrap items-start justify-between gap-2">
          <div>
            <h2 class="text-2xl font-semibold">{_e(page["title"])}</h2>
            <p class="text-xs text-base-content/60">
              Created {created} &middot; Updated {updated}
            </p>
          </div>
          <div class="flex gap-1">
            <a class="btn btn-sm" href="/wiki/pages?mode=edit&amp;id={page_id}">Edit</a>
            <button class="btn btn-sm btn-error btn-outline" type="button"
                    data-wiki-delete="{page_id}">Delete</button>
          </div>
        </div>
        <div class="wiki-render text-sm">{core.render_markdown(page["content"])}</div>
      </div>
    </article>"""


def _empty_state(message: str) -> str:
    return (
        '<div class="card bg-base-100 border border-base-300"><div class="card-body">'
        f'<p class="text-sm opacity-70">{_e(message)}</p>'
        '<a class="btn btn-sm btn-primary w-fit" href="/wiki/pages?mode=new">Create a page</a>'
        "</div></div>"
    )


_VIEW_SCRIPT = """
<script>
(function () {
  const notify = (message, bad) => {
    if (window.zbcToast) { window.zbcToast(message, bad ? 'error' : 'success'); return; }
    alert(message);
  };
  document.querySelectorAll('[data-wiki-delete]').forEach(function (button) {
    button.addEventListener('click', async function () {
      if (!confirm('Delete this wiki page? This cannot be undone.')) return;
      const response = await fetch('/api/wiki', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: new URLSearchParams({ action: 'delete', id: button.dataset.wikiDelete })
      });
      const result = await response.json();
      notify(result.message || 'Deleted.', !result.ok);
      if (result.ok) location.href = '/wiki/pages';
    });
  });
})();
</script>
"""


def _editor(
    page: dict[str, Any] | None,
    settings: dict[str, Any],
    ai_ready: bool,
    provider_state: dict[str, Any],
) -> str:
    page_id = _e(page["id"]) if page else ""
    title = _e(page["title"]) if page else ""
    content = _e(page["content"]) if page else ""
    preview = core.render_markdown(page["content"]) if page else (
        '<p class="opacity-60">The live preview appears here as you type.</p>'
    )
    heading = "Edit page" if page else "New page"
    cancel = (
        f"/wiki/pages?id={page_id}" if page else "/wiki/pages"
    )
    if ai_ready:
        ai_hint = f'AI: {_e(provider_state["label"])} / <code>{_e(settings["ai_model"])}</code>.'
        ai_disabled = ""
        ai_title = ai_hint
    elif not provider_state["has_key"]:
        ai_hint = "AI enhance is disabled: add an API key in the AI Manager first."
        ai_disabled = " disabled"
        ai_title = ai_hint
    else:
        ai_hint = "AI enhance is disabled: choose a model in Wiki \u2192 Settings."
        ai_disabled = " disabled"
        ai_title = ai_hint
    prompt = _e(settings["default_prompt"])
    return f"""
<div class="space-y-4">
  <div class="flex flex-wrap items-center justify-between gap-2">
    <h1 class="text-2xl font-semibold">{heading}</h1>
    <a class="btn btn-sm" href="{cancel}">Cancel</a>
  </div>
  <form id="wiki-form" class="wiki-editor space-y-4">
    <input type="hidden" id="wiki-id" value="{page_id}">
    <label class="form-control">
      <span class="label-text">Title</span>
      <input class="input input-bordered w-full" id="wiki-title" maxlength="200"
             value="{title}" placeholder="Page title" required>
    </label>
    <div class="grid gap-4 lg:grid-cols-2">
      <label class="form-control">
        <span class="label-text">Markdown</span>
        <textarea class="textarea textarea-bordered w-full text-xs" id="wiki-content"
                  rows="24" maxlength="300000" spellcheck="true"
                  placeholder="# Heading&#10;&#10;Write Markdown here...">{content}</textarea>
      </label>
      <div class="form-control">
        <span class="label-text">Live preview</span>
        <div class="min-h-96 overflow-y-auto rounded-box border border-base-300 bg-base-100 p-4">
          <div class="wiki-render text-sm" id="wiki-preview">{preview}</div>
        </div>
      </div>
    </div>
    <section class="card bg-base-100 border border-base-300">
      <div class="card-body gap-3">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <h2 class="card-title text-base">Enhance with AI</h2>
          <span class="text-xs text-base-content/60" id="wiki-ai-status">{ai_hint}</span>
        </div>
        <label class="form-control">
          <span class="label-text">Prompt for this run (not saved; the default prompt stays unchanged)</span>
          <textarea class="textarea textarea-bordered w-full text-xs" id="wiki-run-prompt"
                    rows="4" maxlength="4000">{prompt}</textarea>
        </label>
        <div class="flex flex-wrap gap-1">
          <button class="btn btn-xs" type="button" data-wiki-preset="readability">Improve readability</button>
          <button class="btn btn-xs" type="button" data-wiki-preset="shorter">Make it shorter</button>
          <button class="btn btn-xs" type="button" data-wiki-preset="humanizer">Humanize</button>
          <button class="btn btn-xs" type="button" data-wiki-preset="adhd">ADHD-friendly</button>
        </div>
        <div class="flex flex-wrap gap-2">
          <button class="btn btn-sm btn-secondary" type="button" id="wiki-enhance"
                  title="{_e(ai_title)}"{ai_disabled}>Enhance with AI</button>
          <button class="btn btn-sm hidden" type="button" id="wiki-undo-ai">Undo AI edit</button>
        </div>
        <p class="text-xs text-base-content/60">
          Presets fill the run prompt only. Edit it freely before pressing Enhance;
          nothing in this box is saved to settings. AI edits are limited to
          80,000 characters per run.
        </p>
      </div>
    </section>
    <div class="flex flex-wrap gap-2">
      <button class="btn btn-primary btn-sm" type="submit">Save page</button>
      <a class="btn btn-sm" href="{cancel}">Cancel</a>
    </div>
  </form>
</div>
{_EDITOR_SCRIPT}"""


def render_pages(query: dict[str, list[str]]) -> dict[str, str]:
    mode = _field(query, "mode")
    q = _field(query, "q").strip()
    selected_id = _field(query, "id").strip()
    error = ""
    try:
        pages = core.load_pages()
        index = core.ensure_index(pages)
    except core.StorageError as exc:
        pages, index, error = [], {}, str(exc)
    state = core.settings()
    ai_ready = core.ai_ready()
    provider_state = core.ai_provider_state(state["ai_provider"])

    if mode in {"new", "edit"}:
        try:
            page = core.find_page(selected_id) if mode == "edit" else None
        except core.StorageError as exc:
            return {"{{WIKI}}": _WIKI_STYLE
                    + f'<div class="alert alert-error text-sm">{_e(exc)}</div>'}
        if mode == "edit" and page is None:
            return {
                "{{WIKI}}": _WIKI_STYLE
                + '<div class="alert alert-warning text-sm">That page no longer exists.</div>'
                + _empty_state("Choose another page.")
            }
        return {
            "{{WIKI}}": _WIKI_STYLE
            + _editor(page, state, ai_ready, provider_state)
        }

    visible = pages
    if q:
        order = core.search(q, pages, index)
        lookup = {page["id"]: page for page in pages}
        visible = [lookup[page_id] for page_id in order if page_id in lookup]
    visible = core.sort_pages(visible) if not q else visible
    selected = None
    if selected_id:
        selected = next((page for page in visible if page["id"] == selected_id), None)
    if selected is None and visible:
        selected = visible[0]

    rows = "".join(
        _page_link(page, selected is not None and page["id"] == selected["id"], q)
        for page in visible
    ) or '<p class="px-3 py-2 text-xs opacity-70">No pages match this search.</p>'
    search_note = f"{len(visible)} of {len(pages)} pages" + (f' matching "{q}"' if q else "")
    if error:
        banner = f'<div class="alert alert-error text-sm">{_e(error)}</div>'
    elif state["storage"] == "s3" and not core.public_settings()["s3_configured"]:
        banner = (
            '<div class="alert alert-warning text-sm">S3 storage is selected but not '
            'configured. Open <a class="link" href="/wiki/settings">Settings</a>.</div>'
        )
    else:
        banner = ""
    viewer = _viewer(selected) if selected else _empty_state(
        "No wiki pages yet." if not pages else "No page selected."
    )
    markup = f"""
{_WIKI_STYLE}
<div class="space-y-4">
  <div class="flex flex-wrap items-center justify-between gap-2">
    <div>
      <h1 class="text-2xl font-semibold">Wiki</h1>
      <p class="text-sm text-base-content/60">Markdown documentation with AI-assisted editing.</p>
    </div>
    <div class="flex flex-wrap gap-2">
      <a class="btn btn-sm btn-primary" href="/wiki/pages?mode=new">New page</a>
      <a class="btn btn-sm" href="/wiki/settings">Settings</a>
    </div>
  </div>
  {banner}
  <form method="get" action="/wiki/pages" class="flex flex-wrap items-end gap-2">
    <label class="form-control min-w-56 flex-1">
      <span class="label-text">Search pages</span>
      <input class="input input-sm w-full" type="search" name="q" value="{_e(q)}"
             placeholder="Title, headings or content">
    </label>
    <button class="btn btn-sm btn-primary" type="submit">Search</button>
    <a class="btn btn-sm btn-ghost" href="/wiki/pages">Reset</a>
  </form>
  <p class="text-xs text-base-content/60">{_e(search_note)}</p>
  <div class="grid gap-4 lg:grid-cols-[17rem_1fr]">
    <aside class="card bg-base-100 border border-base-300 h-fit">
      <div class="card-body gap-1 p-2">
        <p class="px-2 py-1 text-xs font-medium uppercase tracking-wide opacity-60">Pages</p>
        <nav class="space-y-0.5">{rows}</nav>
      </div>
    </aside>
    <section class="min-w-0">{viewer}</section>
  </div>
</div>
{_VIEW_SCRIPT}"""
    return {"{{WIKI}}": markup}


def _model_options(models: list[dict[str, Any]], current: str) -> str:
    ordered = sorted(models, key=lambda model: str(model.get("name") or "").casefold())
    seen = {str(model.get("id")) for model in ordered}
    if current and current not in seen:
        ordered.append({"id": current, "name": current, "input": None, "output": None})
    options = []
    for model in ordered[:600]:
        model_id = str(model.get("id") or "")
        if not model_id:
            continue
        label = str(model.get("name") or model_id)
        if model.get("input") is not None or model.get("output") is not None:
            label += f" \u2014 {_price(model.get('input'))} / {_price(model.get('output'))}"
        options.append(f'<option value="{_e(model_id)}" label="{_e(label)}"></option>')
    return "".join(options)


def _suggestion_rows(suggestions: list[dict[str, Any]]) -> str:
    if not suggestions:
        return '<p class="text-xs text-base-content/60">No model hints available.</p>'
    rows = []
    for item in suggestions:
        model = item["model"]
        rows.append(
            '<tr class="border-b border-base-300">'
            f'<td><span class="badge badge-soft badge-info">{_e(item["label"])}</span></td>'
            f'<td class="break-all text-xs"><code>{_e(model.get("id"))}</code>'
            f'<br><span class="text-base-content/60">{_e(item["note"])}</span></td>'
            f'<td class="whitespace-nowrap text-right">{_price(model.get("input"))}</td>'
            f'<td class="whitespace-nowrap text-right">{_price(model.get("output"))}</td>'
            f'<td class="whitespace-nowrap text-right">{core.format_cost(item["cost"])}</td>'
            f'<td class="text-right"><button type="button" class="btn btn-xs" '
            f'data-wiki-use-model="{_e(model.get("id"))}">Use</button></td></tr>'
        )
    return (
        '<div class="overflow-x-auto rounded-box border border-base-300">'
        '<table class="table table-sm w-full"><thead><tr><th>Tier</th><th>Model</th>'
        '<th class="text-right">Input /M</th><th class="text-right">Output /M</th>'
        '<th class="text-right">\u2248 per edit</th><th></th></tr></thead><tbody>'
        + "".join(rows) + "</tbody></table></div>"
    )


_SETTINGS_SCRIPT = """
<script>
(function () {
  const $ = (id) => document.getElementById(id);
  const notify = (message, bad) => {
    if (window.zbcToast) { window.zbcToast(message, bad ? 'error' : 'success'); return; }
    alert(message);
  };
  async function api(fields) {
    const response = await fetch('/api/wiki', {
      method: 'POST',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
      body: new URLSearchParams(fields)
    });
    return response.json();
  }
  function syncStorageFields() {
    const type = $('wiki-storage').value;
    document.querySelectorAll('[data-wiki-s3]').forEach(function (element) {
      element.classList.toggle('hidden', type !== 's3');
    });
  }
  const storage = $('wiki-storage');
  if (storage) {
    storage.addEventListener('change', syncStorageFields);
    syncStorageFields();
  }
  const provider = $('wiki-ai-provider');
  if (provider) {
    provider.addEventListener('change', function () {
      location.href = '/wiki/settings?provider=' + encodeURIComponent(provider.value);
    });
  }
  document.querySelectorAll('[data-wiki-use-model]').forEach(function (button) {
    button.addEventListener('click', function () {
      const input = $('wiki-ai-model');
      if (!input) return;
      input.value = button.dataset.wikiUseModel;
      input.focus();
      notify('Model selected. Save settings to use it.');
    });
  });
  function storageFields() {
    return {
      s3_endpoint: $('wiki-s3-endpoint').value,
      s3_region: $('wiki-s3-region').value,
      s3_bucket: $('wiki-s3-bucket').value,
      s3_access_key: $('wiki-s3-access').value,
      s3_secret_key: $('wiki-s3-secret').value,
      s3_prefix: $('wiki-s3-prefix').value,
      s3_path_style: $('wiki-s3-path').checked ? '1' : '0'
    };
  }
  const test = $('wiki-test-storage');
  if (test) {
    test.addEventListener('click', async function () {
      test.disabled = true;
      const status = $('wiki-storage-status');
      status.textContent = 'Testing storage\u2026';
      try {
        const result = await api({ action: 'test_storage', ...storageFields() });
        status.textContent = result.message || '';
        notify(result.message || 'Storage test finished.', !result.ok);
      } finally {
        test.disabled = false;
      }
    });
  }
  const migrate = $('wiki-migrate');
  if (migrate) {
    migrate.addEventListener('click', async function () {
      if (!confirm('Copy local wiki pages into the configured S3 bucket? This only runs when the bucket has no wiki pages.')) return;
      migrate.disabled = true;
      try {
        const result = await api({ action: 'migrate_storage' });
        notify(result.message || '', !result.ok);
        if (result.ok) location.reload();
      } finally {
        migrate.disabled = false;
      }
    });
  }
  const form = $('wiki-settings-form');
  if (form) {
    form.addEventListener('submit', async function (event) {
      event.preventDefault();
      const payload = {
        action: 'save_settings',
        ai_provider: $('wiki-ai-provider').value,
        ai_model: $('wiki-ai-model').value,
        default_prompt: $('wiki-default-prompt').value,
        storage: $('wiki-storage').value,
        ...storageFields()
      };
      const result = await api(payload);
      notify(result.message || (result.ok ? 'Saved.' : 'Could not save settings.'), !result.ok);
      if (result.ok) location.reload();
    });
  }
  const compile = $('wiki-compile');
  if (compile) {
    compile.addEventListener('click', async function () {
      compile.disabled = true;
      const status = $('wiki-index-status');
      status.textContent = 'Compiling\u2026';
      try {
        const result = await api({ action: 'compile_index' });
        if (!result.ok) {
          status.textContent = result.message || 'Compilation failed.';
          notify(result.message || 'Compilation failed.', true);
          return;
        }
        status.textContent = 'Indexed ' + result.count + ' pages, ' + result.terms +
          ' terms, ' + Math.round(result.bytes / 1024) + ' KB at ' + result.built_at + '.';
        notify('Wiki search index compiled.');
      } finally {
        compile.disabled = false;
      }
    });
  }
})();
</script>
"""


def render_settings(query: dict[str, list[str]]) -> dict[str, str]:
    state = core.public_settings()
    provider_list = core.providers()
    display_provider = _field(query, "provider") or state["ai_provider"]
    if display_provider not in {item["key"] for item in provider_list}:
        display_provider = state["ai_provider"]
    provider_state = core.ai_provider_state(display_provider)
    catalogue = core.model_catalogue(display_provider) if provider_state["has_key"] else {
        "ok": False, "error": "No key saved for this provider in the AI Manager.", "models": [],
    }
    models = catalogue.get("models") or []
    suggestions = core.suggest_models(models, 8000)
    provider_options = "".join(
        f'<option value="{_e(item["key"])}"'
        f'{" selected" if item["key"] == display_provider else ""}>{_e(item["label"])}</option>'
        for item in provider_list
    )
    ai_key_status = (
        f'<span class="badge badge-soft badge-success">Key saved {_e(provider_state["masked_key"])}</span>'
        if provider_state["has_key"] else
        '<span class="badge badge-soft badge-error">No key for this provider</span> '
        '<a class="link text-xs" href="/ai">Open AI Manager</a>'
    )
    current_model = next(
        (model for model in models if str(model.get("id")) == state["ai_model"]), None
    )
    if state["ai_model"]:
        model_status = f"<code>{_e(state['ai_model'])}</code>"
        if current_model is not None:
            model_status += (
                f" \u2014 {_price(current_model.get('input'))} in / "
                f"{_price(current_model.get('output'))} out per million tokens"
            )
    else:
        model_status = '<span class="text-warning">No model selected</span>'
    endpoint_note = (
        f'<p class="text-xs text-base-content/60">Endpoint from AI Manager: '
        f'<code>{_e(provider_state["base_url"])}</code></p>'
        if provider_state["base_url"] else ""
    )
    if catalogue.get("ok"):
        catalogue_note = (
            f'<p class="text-xs text-base-content/60">{len(models)} models from the AI '
            f'Manager catalogue at {_e(catalogue.get("fetched_at") or "")}'
            f'{" (cached)" if catalogue.get("cached") else ""}.</p>'
        )
    else:
        catalogue_note = (
            '<p class="text-xs text-base-content/60">Model catalogue unavailable: '
            f'{_e(catalogue.get("error") or "unknown error")}</p>'
        )
    index_error = ""
    try:
        index = core.ensure_index()
        index_size = len(json.dumps(index, sort_keys=True, ensure_ascii=False).encode("utf-8")) if index else 0
    except core.StorageError as exc:
        index, index_size, index_error = {}, 0, str(exc)
    storage_note = state["storage_label"]
    s3_configured = state["s3_configured"]
    s3_status = (
        '<span class="badge badge-soft badge-success">Configured</span>'
        if s3_configured else
        '<span class="badge badge-soft badge-ghost">Not configured</span>'
    )
    markup = f"""
{_WIKI_STYLE}
<div class="space-y-5">
  <div class="flex flex-wrap items-center justify-between gap-2">
    <div>
      <h1 class="text-2xl font-semibold">Wiki settings</h1>
      <p class="text-sm text-base-content/60">AI editing, page storage and the search index.</p>
    </div>
    <a class="btn btn-sm" href="/wiki/pages">Back to pages</a>
  </div>
  <form id="wiki-settings-form" class="space-y-5">
    <section class="card bg-base-100 border border-base-300">
      <div class="card-body gap-3">
        <h2 class="card-title text-lg">AI editing</h2>
        <p class="text-sm text-base-content/60">
          The endpoint and API key come from the core AI Manager; only the provider,
          model and default prompt are stored here.
        </p>
        <p class="text-xs">Status: {ai_key_status} &middot; Model: {model_status}</p>
        {endpoint_note}
        <div class="grid gap-2 md:grid-cols-2">
          <label class="form-control">
            <span class="label-text">Provider</span>
            <select class="select select-sm w-full" id="wiki-ai-provider" name="ai_provider">
              {provider_options}
            </select>
          </label>
          <label class="form-control">
            <span class="label-text">Model id</span>
            <input class="input input-sm w-full font-mono" id="wiki-ai-model" name="ai_model"
                   list="wiki-model-list" value="{_e(state["ai_model"])}"
                   placeholder="openai/gpt-4o-mini" maxlength="140">
            <datalist id="wiki-model-list">{_model_options(models, state["ai_model"])}</datalist>
          </label>
        </div>
        {catalogue_note}
        <label class="form-control">
          <span class="label-text">Default enhancement prompt (used when a run prompt is blank)</span>
          <textarea class="textarea textarea-bordered w-full text-xs" id="wiki-default-prompt"
                    rows="5" maxlength="4000">{_e(state["default_prompt"])}</textarea>
        </label>
        <div class="rounded-box border border-base-300 bg-base-200/40 p-3">
          <h3 class="text-sm font-semibold">Suggested models and approximate cost</h3>
          <p class="mb-2 text-xs text-base-content/60">
            Cost assumes a typical 8,000-character page: about
            {core.AI_INPUT_TOKEN_ESTIMATE + 8000 // 4:,} input and {8000 // 4:,} output
            tokens per enhancement. Prices come from the AI Manager.
          </p>
          {_suggestion_rows(suggestions)}
        </div>
      </div>
    </section>

    <section class="card bg-base-100 border border-base-300">
      <div class="card-body gap-3">
        <h2 class="card-title text-lg">Page storage</h2>
        <p class="text-sm text-base-content/60">
          Pages and the search index can stay on this machine or live in an
          S3-compatible bucket. Settings and credentials always stay local.
        </p>
        <p class="text-xs">Active: <strong>{_e(storage_note)}</strong></p>
        <div class="grid gap-2 md:grid-cols-2">
          <label class="form-control">
            <span class="label-text">Storage</span>
            <select class="select select-sm w-full" id="wiki-storage" name="storage">
              <option value="local"{" selected" if state["storage"] == "local" else ""}>Local disk</option>
              <option value="s3"{" selected" if state["storage"] == "s3" else ""}>S3-compatible bucket</option>
            </select>
          </label>
          <div class="flex items-end"><span class="text-xs text-base-content/60">
            Local path: <code>runtime/plugin_data/wiki/</code></span></div>
        </div>
        <div class="space-y-2" data-wiki-s3>
          <p class="text-xs">S3 status: {s3_status}</p>
          <div class="grid gap-2 md:grid-cols-2">
            <label class="form-control">
              <span class="label-text">Endpoint</span>
              <input class="input input-sm w-full" id="wiki-s3-endpoint"
                     value="{_e(state["s3_endpoint"])}" placeholder="https://s3.example.com" maxlength="300">
            </label>
            <label class="form-control">
              <span class="label-text">Region</span>
              <input class="input input-sm w-full" id="wiki-s3-region"
                     value="{_e(state["s3_region"])}" placeholder="us-east-1" maxlength="40">
            </label>
            <label class="form-control">
              <span class="label-text">Bucket</span>
              <input class="input input-sm w-full" id="wiki-s3-bucket"
                     value="{_e(state["s3_bucket"])}" placeholder="my-wiki" maxlength="63">
            </label>
            <label class="form-control">
              <span class="label-text">Prefix</span>
              <input class="input input-sm w-full" id="wiki-s3-prefix"
                     value="{_e(state["s3_prefix"])}" placeholder="wiki" maxlength="120">
            </label>
            <label class="form-control">
              <span class="label-text">Access key</span>
              <input class="input input-sm w-full font-mono" id="wiki-s3-access"
                     value="{_e(state["s3_access_key"])}" maxlength="200" autocomplete="off">
            </label>
            <label class="form-control">
              <span class="label-text">Secret key</span>
              <input class="input input-sm w-full font-mono" id="wiki-s3-secret" type="password"
                     placeholder="{_e(state["s3_secret_masked"] or "secret key")}"
                     maxlength="400" autocomplete="new-password">
              <span class="label-text-alt">Leave blank to keep the saved secret.</span>
            </label>
          </div>
          <label class="label cursor-pointer justify-start gap-2">
            <input type="checkbox" class="checkbox checkbox-sm" id="wiki-s3-path"
                   {"checked" if state["s3_path_style"] else ""}>
            <span class="label-text">Path-style addressing (required by most self-hosted gateways)</span>
          </label>
          <div class="flex flex-wrap gap-2">
            <button class="btn btn-sm btn-outline" type="button" id="wiki-test-storage">Test storage</button>
            <button class="btn btn-sm" type="button" id="wiki-migrate">Copy local pages to S3</button>
            <span class="text-xs text-base-content/60" id="wiki-storage-status"></span>
          </div>
          <p class="text-xs text-base-content/60">
            The bucket holds <code>pages.json</code> and <code>index.json</code> under
            the prefix. Use the test button before switching storage. Save settings
            before copying local pages into the bucket.
          </p>
        </div>
        <button class="btn btn-sm btn-primary w-fit" type="submit">Save settings</button>
      </div>
    </section>

    <section class="card bg-base-100 border border-base-300">
      <div class="card-body gap-3">
        <h2 class="card-title text-lg">Search index</h2>
        <p class="text-sm text-base-content/60">
          The pages search uses a compiled index of titles, headings and content. It
          is rebuilt after every save or delete; compile it here after restoring
          files by hand.
        </p>
        <p class="text-xs">
          Indexed <strong>{index.get("count", 0)}</strong> pages,
          <strong>{len(index.get("terms") or {})}</strong> terms,
          <strong>{max(1, round(index_size / 1024)) if index_size else 0} KB</strong>,
          built <strong>{_e(index.get("built_at") or "never")}</strong>.
        </p>
        {f'<p class="text-xs text-error">{_e(index_error)}</p>' if index_error else ""}
        <div class="flex flex-wrap items-center gap-2">
          <button class="btn btn-sm" type="button" id="wiki-compile">Compile search index</button>
          <span class="text-xs text-base-content/60" id="wiki-index-status"></span>
        </div>
      </div>
    </section>
  </form>
</div>
{_SETTINGS_SCRIPT}"""
    return {"{{WIKI}}": markup}


def api_wiki(query: dict[str, list[str]] | None) -> dict[str, Any]:
    action = _field(query, "action")
    try:
        if action == "list":
            pages = core.load_pages()
            index = core.ensure_index(pages)
            text = _field(query, "q").strip()
            if text:
                order = core.search(text, pages, index)
                lookup = {page["id"]: page for page in pages}
                pages = [lookup[page_id] for page_id in order if page_id in lookup]
            else:
                pages = core.sort_pages(pages)
            return {"ok": True, "pages": pages}
        if action == "get":
            page = core.find_page(_field(query, "id"))
            if page is None:
                return {"ok": False, "message": "Page not found."}
            return {"ok": True, "page": page}
        if action == "save":
            page, warning = core.upsert_page({
                "title": _field(query, "title"),
                "content": query.get("content", [""])[0] if query else "",
            }, previous=_field(query, "id"))
            return {
                "ok": True,
                "page": page,
                "warning": warning,
                "message": f"Saved page {page['title']}.",
            }
        if action == "delete":
            if not core.delete_page(_field(query, "id")):
                return {"ok": False, "message": "Page not found."}
            return {"ok": True, "message": "Page deleted."}
        if action == "preview":
            content = query.get("content", [""])[0] if query else ""
            return {"ok": True, "html": core.render_markdown(content)}
        if action == "enhance":
            return core.enhance(
                query.get("content", [""])[0] if query else "",
                _field(query, "prompt"),
            )
        if action == "save_settings":
            state = core.save_settings({
                "ai_provider": _field(query, "ai_provider", "openrouter"),
                "ai_model": _field(query, "ai_model"),
                "default_prompt": query.get("default_prompt", [""])[0] if query else "",
                "storage": _field(query, "storage", "local"),
                "s3_endpoint": _field(query, "s3_endpoint"),
                "s3_region": _field(query, "s3_region"),
                "s3_bucket": _field(query, "s3_bucket"),
                "s3_access_key": _field(query, "s3_access_key"),
                "s3_secret_key": _field(query, "s3_secret_key"),
                "s3_prefix": _field(query, "s3_prefix"),
                "s3_path_style": _field(query, "s3_path_style") in {"1", "true", "yes", "on"},
            })
            return {"ok": True, "message": "Saved Wiki settings.", "settings": {
                key: value for key, value in state.items() if key != "s3_secret_key"
            }}
        if action == "test_storage":
            ok, message = core.test_storage({
                "s3_endpoint": _field(query, "s3_endpoint"),
                "s3_region": _field(query, "s3_region"),
                "s3_bucket": _field(query, "s3_bucket"),
                "s3_access_key": _field(query, "s3_access_key"),
                "s3_secret_key": _field(query, "s3_secret_key"),
                "s3_prefix": _field(query, "s3_prefix"),
                "s3_path_style": _field(query, "s3_path_style") in {"1", "true", "yes", "on"},
            })
            return {"ok": ok, "message": message}
        if action == "migrate_storage":
            ok, message = core.migrate_local_to_s3()
            return {"ok": ok, "message": message}
        if action == "compile_index":
            return core.compile_index()
        if action == "status":
            state = core.public_settings()
            return {
                "ok": True,
                "ai_ready": core.ai_ready(),
                "pages": len(core.load_pages()),
                "storage": state["storage"],
                "s3_configured": state["s3_configured"],
            }
    except (ValueError, core.StorageError) as exc:
        return {"ok": False, "message": str(exc)}
    return {"ok": False, "message": "Unknown action."}
