"""HTTP handlers for the Bookmarks plugin.

Pages: ``/bookmarks/list``, ``/bookmarks/settings`` and the ``/api/bookmarks``
JSON bridge. The bridge accepts fixed action names only; form values select a
validated action or setting, never a command. AI keys and the Spider API key
stay in the core (AI Manager and Settings) and are read from there.
"""

from __future__ import annotations

import html
import importlib.util
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
UNCATEGORIZED_FILTER = "__uncategorized__"
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
_spec = importlib.util.spec_from_file_location("zbc_bookmarks_core", HERE / "bookmarks_core.py")
if _spec is None or _spec.loader is None:
    raise RuntimeError("Cannot load bookmarks_core.py")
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


def _icon_html(entry: dict[str, Any]) -> str:
    kind = entry.get("icon_type")
    value = str(entry.get("icon") or "")
    if kind in {"url", "file"} and value:
        return (
            f'<img src="{_e(value)}" alt="" loading="lazy" '
            'class="size-9 shrink-0 rounded border border-base-300 object-contain">'
        )
    if kind == "css" and value:
        return (
            f'<span class="grid size-9 shrink-0 place-items-center rounded bg-base-300 text-base">'
            f'<i class="{_e(value)}" aria-hidden="true"></i></span>'
        )
    letter = _e((entry.get("title") or "?").strip()[:1].upper())
    return (
        '<span class="grid size-9 shrink-0 place-items-center rounded bg-base-300 '
        f'text-sm font-semibold">{letter}</span>'
    )


def _bookmark_card(entry: dict[str, Any]) -> str:
    bookmark_id = _e(entry["id"])
    category = str(entry.get("category") or "")
    category_badge = (
        f'<span class="badge badge-soft badge-primary">{_e(category)}</span>'
        if category else ""
    )
    tags = "".join(
        f'<span class="badge badge-soft badge-ghost">{_e(tag)}</span>'
        for tag in entry["tags"]
    )
    description = (
        f'<p class="text-sm text-base-content/80">{_e(entry["description"])}</p>'
        if entry["description"] else ""
    )
    updated = _e(str(entry["updated_at"]).replace("T", " ")[:16])
    created = _e(str(entry["created_at"]).replace("T", " ")[:16])
    return f"""
    <article class="card card-border bg-base-100 min-w-0" data-bookmark="{bookmark_id}">
      <div class="card-body gap-3 p-4">
        <div class="flex flex-wrap items-start gap-3">
          {_icon_html(entry)}
          <div class="min-w-0 flex-1">
            <h3 class="truncate font-semibold">
              <a class="link link-hover" href="{_e(entry["url"])}" target="_blank"
                 rel="noopener noreferrer">{_e(entry["title"])}</a>
            </h3>
            <p class="break-all text-xs text-base-content/60">{_e(entry["url"])}</p>
            <div class="mt-1 flex flex-wrap gap-1">{category_badge}{tags}</div>
          </div>
          <div class="flex shrink-0 flex-wrap gap-1">
            <button type="button" class="btn btn-xs" data-bookmark-edit="{bookmark_id}">Edit</button>
            <button type="button" class="btn btn-xs btn-error btn-outline"
                    data-bookmark-delete="{bookmark_id}">Delete</button>
          </div>
        </div>
        {description}
        <p class="text-xs text-base-content/60">
          Created <span title="{created}">{created}</span>
          &middot; Updated <span title="{updated}">{updated}</span>
        </p>
      </div>
    </article>"""


def _tag_filter(query: dict[str, list[str]], tags: list[tuple[str, int]]) -> str:
    if not tags:
        return '<p class="text-sm opacity-70">No tags yet.</p>'
    selected = {str(value).casefold() for value in (query.get("tag") or []) if str(value).strip()}
    boxes = []
    for tag, count in tags:
        checked = " checked" if tag.casefold() in selected else ""
        safe = _e(tag)
        boxes.append(
            '<label class="label cursor-pointer justify-start gap-2 py-1">'
            f'<input type="checkbox" class="checkbox checkbox-xs" name="tag" value="{safe}"'
            f' data-bm-tag{checked}>'
            f'<span class="label-text text-sm">{safe}</span>'
            f'<span class="badge badge-soft badge-ghost badge-xs">{count}</span></label>'
        )
    return (
        '<div class="flex flex-wrap gap-x-4 gap-y-1">' + "".join(boxes) + "</div>"
    )


_LIST_SCRIPT = """
<script>
(function () {
  const $ = (id) => document.getElementById(id);
  const dialog = $('bm-dialog');
  const defaultFetchStatus = $('bm-fetch-status') ? $('bm-fetch-status').textContent : '';
  const notify = (message, bad) => {
    if (window.zbcToast) { window.zbcToast(message, bad ? 'error' : 'success'); return; }
    alert(message);
  };
  function openDialog() {
    if (!dialog) return;
    if (typeof dialog.showModal === 'function') {
      if (!dialog.open) dialog.showModal();
    } else {
      dialog.setAttribute('open', '');
    }
  }
  function closeDialog() {
    if (!dialog) return;
    if (typeof dialog.close === 'function') dialog.close();
    else dialog.removeAttribute('open');
  }
  async function api(fields) {
    const response = await fetch('/api/bookmarks', {
      method: 'POST',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
      body: new URLSearchParams(fields)
    });
    return response.json();
  }
  function syncIconField() {
    const type = $('bm-icon-type').value;
    const value = $('bm-icon').value.trim();
    if (type === 'none') {
      $('bm-icon').value = '';
    } else if (type === 'css' && value.indexOf('data:image/') === 0) {
      $('bm-icon').value = '';
    } else if (type === 'url' && value && !/^https?:/i.test(value)) {
      $('bm-icon').value = '';
    }
    $('bm-icon').classList.toggle('hidden', type === 'none' || type === 'file');
    $('bm-icon-file').classList.toggle('hidden', type !== 'file');
    $('bm-icon').placeholder = type === 'css' ? 'fa-solid fa-bookmark' : 'https://example.com/icon.png';
    const preview = $('bm-icon-preview');
    preview.textContent = '';
    const current = $('bm-icon').value.trim();
    if (!current || type === 'none') return;
    if (type === 'css') {
      const icon = document.createElement('i');
      icon.className = current;
      preview.appendChild(icon);
      const label = document.createElement('span');
      label.className = 'text-xs opacity-70';
      label.textContent = current;
      preview.appendChild(label);
      return;
    }
    const image = document.createElement('img');
    image.src = current;
    image.alt = 'Icon preview';
    image.className = 'size-9 rounded border border-base-300 object-contain';
    preview.appendChild(image);
  }
  function fill(data) {
    if (data.title) $('bm-title').value = data.title;
    if (data.description !== undefined) $('bm-description').value = data.description || '';
    if (data.category !== undefined) $('bm-category').value = data.category || '';
    if (data.tags) $('bm-tags').value = Array.isArray(data.tags) ? data.tags.join(', ') : data.tags;
    if (data.icon_type) {
      $('bm-icon-type').value = data.icon_type;
      $('bm-icon').value = data.icon || '';
    }
    syncIconField();
  }
  function clearForm() {
    $('bm-id').value = '';
    $('bm-url').value = '';
    $('bm-title').value = '';
    $('bm-description').value = '';
    $('bm-category').value = '';
    $('bm-tags').value = '';
    $('bm-icon-type').value = 'none';
    $('bm-icon').value = '';
    $('bm-icon-file').value = '';
    $('bm-form-title').textContent = 'New bookmark';
    $('bm-fetch-status').textContent = defaultFetchStatus;
    syncIconField();
  }
  async function fetchData(action, label) {
    const url = $('bm-url').value.trim();
    if (!url) { notify('Enter a URL first.', true); $('bm-url').focus(); return; }
    const status = $('bm-fetch-status');
    status.textContent = 'Fetching ' + label + '\u2026';
    const result = await api({ action: action, url: url });
    if (!result.ok) {
      status.textContent = result.error || 'Fetch failed.';
      notify(result.error || 'Fetch failed.', true);
      return;
    }
    fill(result.data);
    const origin = action === 'fetch_ai' ? 'the AI model' : 'page metadata';
    const source = result.source || result.page_source;
    let text = 'Filled from ' + origin + (source ? ' (' + source + ')' : '');
    if (result.warning) text += ' \u2014 ' + result.warning;
    status.textContent = text;
  }
  $('bm-icon-type').addEventListener('change', syncIconField);
  $('bm-icon').addEventListener('input', syncIconField);
  $('bm-icon-file').addEventListener('change', function () {
    const file = this.files && this.files[0];
    if (!file) return;
    if (file.size > 200 * 1024) {
      notify('Choose an image under 200 KB.', true);
      this.value = '';
      return;
    }
    const reader = new FileReader();
    reader.onload = function () {
      $('bm-icon-type').value = 'file';
      $('bm-icon').value = String(reader.result || '');
      syncIconField();
    };
    reader.readAsDataURL(file);
  });
  $('bm-new').addEventListener('click', function () {
    clearForm();
    openDialog();
    $('bm-url').focus();
  });
  document.querySelectorAll('[data-bm-close]').forEach(function (button) {
    button.addEventListener('click', closeDialog);
  });
  $('bm-clear').addEventListener('click', clearForm);
  $('bm-fetch').addEventListener('click', function () { fetchData('fetch_metadata', 'metadata'); });
  const aiButton = $('bm-fetch-ai');
  if (aiButton && !aiButton.disabled) {
    aiButton.addEventListener('click', function () { fetchData('fetch_ai', 'AI metadata'); });
  }
  $('bm-form').addEventListener('submit', async function (event) {
    event.preventDefault();
    const result = await api({
      action: 'save',
      id: $('bm-id').value,
      url: $('bm-url').value,
      title: $('bm-title').value,
      description: $('bm-description').value,
      category: $('bm-category').value,
      tags: $('bm-tags').value,
      icon_type: $('bm-icon-type').value,
      icon: $('bm-icon').value
    });
    notify(result.message || (result.ok ? 'Saved.' : 'Could not save.'), !result.ok);
    if (result.ok) {
      closeDialog();
      location.reload();
    }
  });
  document.querySelectorAll('[data-bookmark-edit]').forEach(function (button) {
    button.addEventListener('click', async function () {
      const result = await api({ action: 'get', id: button.dataset.bookmarkEdit });
      if (!result.ok) { notify(result.message || 'Bookmark not found.', true); return; }
      const item = result.bookmark;
      clearForm();
      $('bm-id').value = item.id;
      $('bm-url').value = item.url;
      $('bm-title').value = item.title;
      $('bm-description').value = item.description;
      $('bm-category').value = item.category || '';
      $('bm-tags').value = item.tags.join(', ');
      $('bm-icon-type').value = item.icon_type;
      $('bm-icon').value = item.icon;
      $('bm-form-title').textContent = 'Edit bookmark';
      $('bm-fetch-status').textContent = 'Editing an existing bookmark.';
      syncIconField();
      openDialog();
    });
  });
  document.querySelectorAll('[data-bookmark-delete]').forEach(function (button) {
    button.addEventListener('click', async function () {
      if (!confirm('Delete this bookmark?')) return;
      const result = await api({ action: 'delete', id: button.dataset.bookmarkDelete });
      notify(result.message || 'Deleted.', !result.ok);
      if (result.ok) location.reload();
    });
  });
  ['bm-sort', 'bm-dir', 'bm-filter-category'].forEach(function (id) {
    const element = $(id);
    if (element) element.addEventListener('change', function () { $('bm-filter-form').submit(); });
  });
  document.querySelectorAll('[data-bm-tag]').forEach(function (box) {
    box.addEventListener('change', function () { $('bm-filter-form').submit(); });
  });
  syncIconField();
})();
</script>
"""


def render_list(query: dict[str, list[str]]) -> dict[str, str]:
    settings = core.load_settings()
    entries = core.load_bookmarks()
    index = core.ensure_index(entries)
    q = _field(query, "q").strip()
    sort = _field(query, "sort", "updated")
    direction = _field(query, "dir", "desc")
    selected_tags = [str(tag).strip() for tag in (query.get("tag") or []) if str(tag).strip()]
    selected_category = _field(query, "category").strip()

    filtered = entries
    if selected_tags:
        required = {tag.casefold() for tag in selected_tags}
        filtered = [
            entry for entry in filtered
            if required <= {tag.casefold() for tag in entry["tags"]}
        ]
    if selected_category:
        if selected_category == UNCATEGORIZED_FILTER:
            filtered = [entry for entry in filtered if not entry.get("category")]
        else:
            wanted = selected_category.casefold()
            filtered = [
                entry for entry in filtered
                if str(entry.get("category") or "").casefold() == wanted
            ]
    if q:
        order = core.search(q, filtered, index)
        lookup = {entry["id"]: entry for entry in filtered}
        filtered = [lookup[bookmark_id] for bookmark_id in order if bookmark_id in lookup]
    else:
        filtered = core.sort_entries(filtered, sort, direction)

    ai_ready = core.ai_ready()
    ai_state = core.load_settings()
    provider_state = core.ai_provider_state(ai_state["ai_provider"])
    if ai_ready:
        ai_hint = (
            f'AI fetch uses {provider_state["label"]} / '
            f"{ai_state['ai_model']}."
        )
        ai_disabled = ""
        ai_title = ai_hint
    elif not provider_state["has_key"]:
        ai_hint = "AI fetch is disabled: add an API key in the AI Manager first."
        ai_disabled = " disabled"
        ai_title = ai_hint
    else:
        ai_hint = "AI fetch is disabled: choose a model in Bookmarks \u2192 Settings."
        ai_disabled = " disabled"
        ai_title = ai_hint

    sort_options = "".join(
        f'<option value="{value}"{" selected" if value == sort else ""}>{label}</option>'
        for value, label in (
            ("updated", "Last updated"),
            ("created", "Date created"),
            ("title", "Name"),
        )
    )
    dir_options = "".join(
        f'<option value="{value}"{" selected" if value == direction else ""}>{label}</option>'
        for value, label in (("desc", "Descending"), ("asc", "Ascending"))
    )

    categories = core.all_categories(entries)
    uncategorized = sum(1 for entry in entries if not entry.get("category"))
    category_choices = ['<option value="">All categories</option>']
    for label, count in categories:
        selected = (
            " selected"
            if selected_category
            and selected_category != UNCATEGORIZED_FILTER
            and selected_category.casefold() == label.casefold()
            else ""
        )
        category_choices.append(
            f'<option value="{_e(label)}"{selected}>{_e(label)} ({count})</option>'
        )
    if uncategorized:
        selected = " selected" if selected_category == UNCATEGORIZED_FILTER else ""
        category_choices.append(
            f'<option value="{UNCATEGORIZED_FILTER}"{selected}>Uncategorized ({uncategorized})</option>'
        )
    category_options = "".join(category_choices)
    category_datalist = "".join(
        f'<option value="{_e(label)}"></option>' for label, _ in categories
    )

    if not entries:
        cards = (
            '<p class="text-sm opacity-70">No bookmarks yet. Use New bookmark to add the first one.</p>'
        )
    elif not filtered:
        cards = '<p class="text-sm opacity-70">No bookmarks match this search, category or tag filter.</p>'
    else:
        cards = "".join(_bookmark_card(entry) for entry in filtered)

    summary = f"{len(filtered)} of {len(entries)} bookmarks"
    if q:
        summary += f' matching "{q}"'
    if selected_category:
        if selected_category == UNCATEGORIZED_FILTER:
            summary += " in Uncategorized"
        else:
            summary += f' in category "{selected_category}"'
    if selected_tags:
        summary += " with tags " + ", ".join(selected_tags)

    markup = f"""
<div class="space-y-6">
  <div class="flex flex-wrap items-center justify-between gap-2">
    <div>
      <h1 class="text-2xl font-semibold">Bookmarks</h1>
      <p class="text-sm text-base-content/60">Save important links with their tags, description and icon.</p>
    </div>
    <div class="flex flex-wrap gap-2">
      <button class="btn btn-sm btn-primary" type="button" id="bm-new">New bookmark</button>
      <a class="btn btn-sm" href="/bookmarks/list">Refresh</a>
      <a class="btn btn-sm" href="/bookmarks/settings">Settings</a>
    </div>
  </div>

  <section class="card bg-base-100 border border-base-300">
    <div class="card-body gap-3">
      <form method="get" action="/bookmarks/list" id="bm-filter-form" class="space-y-3">
        <div class="flex flex-wrap items-end gap-2">
          <label class="form-control min-w-56 flex-1">
            <span class="label-text">Search</span>
            <input class="input input-sm w-full" type="search" name="q" value="{_e(q)}"
                   placeholder="Title, description, URL or tag">
          </label>
          <label class="form-control">
            <span class="label-text">Category</span>
            <select class="select select-sm w-full" id="bm-filter-category" name="category">{category_options}</select>
          </label>
          <label class="form-control">
            <span class="label-text">Sort by</span>
            <select class="select select-sm w-full" id="bm-sort" name="sort">{sort_options}</select>
          </label>
          <label class="form-control">
            <span class="label-text">Order</span>
            <select class="select select-sm w-full" id="bm-dir" name="dir">{dir_options}</select>
          </label>
          <button class="btn btn-sm btn-primary" type="submit">Search</button>
          <a class="btn btn-sm btn-ghost" href="/bookmarks/list">Reset</a>
        </div>
        <details class="rounded-box border border-base-300 bg-base-200/40 p-3"{" open" if selected_tags else ""}>
          <summary class="cursor-pointer text-sm font-medium">Filter by tags (all selected)</summary>
          <div class="mt-2">{_tag_filter(query, core.all_tags())}</div>
        </details>
      </form>
      <p class="text-xs text-base-content/60">{_e(summary)}</p>
    </div>
  </section>

  <section class="space-y-3">{cards}</section>

  <dialog id="bm-dialog" class="modal">
    <div class="modal-box max-w-3xl">
      <div class="mb-2 flex items-center justify-between gap-2">
        <h2 class="card-title text-lg" id="bm-form-title">New bookmark</h2>
        <button class="btn btn-sm btn-ghost" type="button" data-bm-close aria-label="Close">Close</button>
      </div>
      <form id="bm-form" class="grid gap-3">
        <input type="hidden" id="bm-id" value="">
        <div class="grid gap-3">
          <label class="form-control">
            <span class="label-text">URL</span>
            <div class="flex flex-wrap gap-2">
              <input class="input input-sm min-w-56 flex-1" id="bm-url" type="url"
                     placeholder="https://example.com/article" maxlength="2048" required>
              <button class="btn btn-sm btn-outline" type="button" id="bm-fetch">Fetch data</button>
              <button class="btn btn-sm btn-outline" type="button" id="bm-fetch-ai"
                      title="{_e(ai_title)}"{ai_disabled}>Fetch data via AI</button>
            </div>
            <span class="label-text-alt" id="bm-fetch-status">{_e(ai_hint)}</span>
          </label>
          <label class="form-control">
            <span class="label-text">Title</span>
            <input class="input input-sm w-full" id="bm-title" maxlength="200"
                   placeholder="Shown in the list">
          </label>
          <label class="form-control">
            <span class="label-text">Short description</span>
            <textarea class="textarea textarea-bordered w-full" id="bm-description" rows="3"
                      maxlength="2000" placeholder="What this link is about"></textarea>
          </label>
          <label class="form-control">
            <span class="label-text">Category</span>
            <input class="input input-sm w-full" id="bm-category" list="bm-category-list"
                   maxlength="40" placeholder="e.g. Developer Tools">
            <datalist id="bm-category-list">{category_datalist}</datalist>
            <span class="label-text-alt">Optional. AI fetch picks the closest existing category or proposes a new one (max {core.MAX_CATEGORIES}).</span>
          </label>
          <label class="form-control">
            <span class="label-text">Tags (comma-separated, used for filtering and search)</span>
            <input class="input input-sm w-full" id="bm-tags"
                   placeholder="python, docs, homelab" maxlength="800">
          </label>
          <div class="grid gap-2 md:grid-cols-2">
            <label class="form-control">
              <span class="label-text">Icon</span>
              <select class="select select-sm w-full" id="bm-icon-type">
                <option value="none">None</option>
                <option value="url">Image URL</option>
                <option value="css">CSS class</option>
                <option value="file">Upload file</option>
              </select>
            </label>
            <label class="form-control">
              <span class="label-text">Icon value</span>
              <input class="input input-sm w-full" id="bm-icon"
                     placeholder="https://example.com/icon.png" maxlength="300000">
              <input class="input input-sm w-full" id="bm-icon-file" type="file"
                     accept="image/png,image/jpeg,image/gif,image/webp,image/svg+xml">
            </label>
          </div>
          <div class="flex items-center gap-2">
            <span class="text-xs text-base-content/60">Preview:</span>
            <span id="bm-icon-preview" class="flex items-center gap-2"></span>
          </div>
        </div>
        <div class="modal-action">
          <button class="btn btn-sm" type="button" id="bm-clear">Clear form</button>
          <button class="btn btn-primary btn-sm" type="submit">Save bookmark</button>
        </div>
        <p class="text-xs text-base-content/60">
          Saved state lives in <code>runtime/plugin_data/bookmarks/</code>, outside the
          plugin folder, so updates keep it.
        </p>
      </form>
    </div>
    <form method="dialog" class="modal-backdrop"><button type="submit">close</button></form>
  </dialog>
</div>
{_LIST_SCRIPT}"""
    return {"{{BOOKMARKS}}": markup}


def _model_options(models: list[dict[str, Any]], current: str) -> str:
    ordered = sorted(models, key=lambda model: str(model.get("name") or "").casefold())
    seen = {str(model.get("id")) for model in ordered}
    if current and current not in seen:
        ordered.append({"id": current, "name": current, "input": None, "output": None})
    # A few hundred entries keep the page light while covering every current
    # chat model; typing a model id by hand still works for the rest.
    options = []
    for model in ordered[:600]:
        model_id = str(model.get("id") or "")
        if not model_id:
            continue
        label = str(model.get("name") or model_id)
        if model.get("input") is not None or model.get("output") is not None:
            label += f" \u2014 {_price(model.get('input'))} / {_price(model.get('output'))}"
        options.append(
            f'<option value="{_e(model_id)}" label="{_e(label)}"></option>'
        )
    return "".join(options)


def _suggestion_rows(suggestions: list[dict[str, Any]]) -> str:
    if not suggestions:
        return (
            '<p class="text-xs text-base-content/60">No priced models are available '
            "yet. Save a key in the AI Manager, then reload this page.</p>"
        )
    rows = []
    for item in suggestions:
        model = item["model"]
        model_id = str(model.get("id") or "")
        rows.append(
            '<tr class="border-b border-base-300">'
            f'<td class="whitespace-nowrap"><span class="badge badge-soft badge-info">{_e(item["label"])}</span></td>'
            f'<td class="break-all text-xs"><code>{_e(model_id)}</code>'
            f'<br><span class="text-base-content/60">{_e(item["note"])}</span></td>'
            f'<td class="whitespace-nowrap text-right">{_price(model.get("input"))}</td>'
            f'<td class="whitespace-nowrap text-right">{_price(model.get("output"))}</td>'
            f'<td class="whitespace-nowrap text-right">{core.format_fetch_cost(item["cost"])}</td>'
            f'<td class="text-right"><button type="button" class="btn btn-xs" '
            f'data-bm-use-model="{_e(model_id)}">Use</button></td>'
            "</tr>"
        )
    return (
        '<div class="overflow-x-auto rounded-box border border-base-300">'
        '<table class="table table-sm w-full"><thead><tr>'
        "<th>Tier</th><th>Model</th><th class=\"text-right\">Input /M</th>"
        "<th class=\"text-right\">Output /M</th><th class=\"text-right\">\u2248 per fetch</th><th></th>"
        "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>"
    )


_SETTINGS_SCRIPT = """
<script>
(function () {
  const $ = (id) => document.getElementById(id);
  const notify = (message, bad) => {
    if (window.zbcToast) { window.zbcToast(message, bad ? 'error' : 'success'); return; }
    alert(message);
  };
  const provider = $('bm-ai-provider');
  if (provider) {
    provider.addEventListener('change', function () {
      const value = encodeURIComponent(provider.value);
      location.href = '/bookmarks/settings?provider=' + value;
    });
  }
  const form = $('bm-ai-form');
  if (form) {
    form.addEventListener('submit', async function (event) {
      event.preventDefault();
      const response = await fetch('/api/bookmarks', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: new URLSearchParams(new FormData(form))
      });
      const result = await response.json();
      notify(result.message || (result.ok ? 'Saved.' : 'Could not save settings.'), !result.ok);
      if (result.ok) location.reload();
    });
  }
  document.querySelectorAll('[data-bm-use-model]').forEach(function (button) {
    button.addEventListener('click', function () {
      const input = $('bm-ai-model');
      if (!input) return;
      input.value = button.dataset.bmUseModel;
      input.focus();
      notify('Model selected. Save settings to use it.');
    });
  });
  const compile = $('bm-compile');
  if (compile) {
    compile.addEventListener('click', async function () {
      compile.disabled = true;
      const status = $('bm-index-status');
      status.textContent = 'Compiling\u2026';
      try {
        const response = await fetch('/api/bookmarks', {
          method: 'POST',
          headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
          body: new URLSearchParams({ action: 'compile_index' })
        });
        const result = await response.json();
        if (!result.ok) {
          status.textContent = result.message || 'Compilation failed.';
          notify(result.message || 'Compilation failed.', true);
          return;
        }
        status.textContent = 'Indexed ' + result.count + ' bookmarks, ' + result.terms +
          ' terms, ' + Math.round(result.bytes / 1024) + ' KB at ' + result.built_at + '.';
        notify('Search index compiled.');
      } finally {
        compile.disabled = false;
      }
    });
  }
})();
</script>
"""


def render_settings(query: dict[str, list[str]]) -> dict[str, str]:
    state = core.load_settings()
    provider_list = core.providers()
    display_provider = _field(query, "provider") or state["ai_provider"]
    if display_provider not in {item["key"] for item in provider_list}:
        display_provider = state["ai_provider"]
    provider_state = core.ai_provider_state(display_provider)
    catalogue = core.model_catalogue(display_provider) if provider_state["has_key"] else {
        "ok": False, "error": "No key saved for this provider in the AI Manager.", "models": [],
    }
    models = catalogue.get("models") or []
    spider = core.spider_state()
    use_spider = bool(state["use_spider"])

    provider_options = "".join(
        f'<option value="{_e(item["key"])}"'
        f'{" selected" if item["key"] == display_provider else ""}>{_e(item["label"])}</option>'
        for item in provider_list
    )
    if provider_state["has_key"]:
        ai_key_status = (
            '<span class="badge badge-soft badge-success">Key saved '
            f'{_e(provider_state["masked_key"])}</span>'
        )
    else:
        ai_key_status = (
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
                f"{_price(current_model.get('output'))} out per million tokens, "
                f"\u2248 {core.format_fetch_cost(core.estimate_cost(current_model, core.MAX_AI_CHARS))} per fetch"
            )
    else:
        model_status = '<span class="text-warning">No model selected</span>'
    endpoint_note = (
        f'<p class="text-xs text-base-content/60">Endpoint from AI Manager: '
        f'<code>{_e(provider_state["base_url"])}</code></p>'
        if provider_state["base_url"] else ""
    )

    content_chars = (
        int(spider.get("max_chars") or core.MAX_AI_CHARS)
        if use_spider and spider.get("configured") else core.MAX_AI_CHARS
    )
    suggestions = core.suggest_models(models, content_chars)
    catalogue_note = ""
    if not catalogue.get("ok"):
        catalogue_note = (
            '<p class="text-xs text-base-content/60">Model catalogue unavailable: '
            f'{_e(catalogue.get("error") or "unknown error")}</p>'
        )
    elif catalogue.get("cached"):
        catalogue_note = (
            f'<p class="text-xs text-base-content/60">{len(models)} models from the '
            f'AI Manager catalogue (cached at {_e(catalogue.get("fetched_at") or "")}).</p>'
        )
    else:
        catalogue_note = (
            f'<p class="text-xs text-base-content/60">{len(models)} models from the '
            f'AI Manager catalogue at {_e(catalogue.get("fetched_at") or "")}.</p>'
        )

    if spider.get("configured"):
        spider_status = (
            f'<span class="badge badge-soft badge-success">Configured '
            f'{_e(spider.get("masked_key"))}</span>'
        )
        spider_disabled = ""
    else:
        spider_status = (
            '<span class="badge badge-soft badge-ghost">Not configured</span> '
            '<a class="link text-xs" href="/settings">Configure Spider in Settings</a>'
        )
        spider_disabled = " disabled"

    index = core.ensure_index()
    try:
        index_size = core.INDEX_FILE.stat().st_size
    except OSError:
        index_size = 0

    estimate_note = (
        f"One fetch sends about {core.AI_INPUT_TOKEN_ESTIMATE + max(content_chars, 0) // 4:,} "
        f"input tokens (system prompt, URL and up to {content_chars:,} characters of page "
        f"content) and about {core.AI_OUTPUT_TOKEN_ESTIMATE} output tokens including a "
        "reasoning reserve for thinking models. Actual usage "
        "and prices come from the provider and may differ."
    )

    markup = f"""
<div class="space-y-6">
  <div class="flex flex-wrap items-center justify-between gap-2">
    <div>
      <h1 class="text-2xl font-semibold">Bookmarks settings</h1>
      <p class="text-sm text-base-content/60">AI metadata, Spider scraping and the search index.</p>
    </div>
    <a class="btn btn-sm" href="/bookmarks/list">Back to list</a>
  </div>

  <section class="card bg-base-100 border border-base-300">
    <div class="card-body gap-3">
      <h2 class="card-title text-lg">AI metadata</h2>
      <p class="text-sm text-base-content/60">
        The endpoint and API key come from the core AI Manager; only the provider and
        model are stored here. Leave the model blank to keep "Fetch data via AI" disabled.
      </p>
      <p class="text-xs">Status: {ai_key_status} &middot; Model: {model_status}</p>
      {endpoint_note}
      <form method="post" action="/api/bookmarks" id="bm-ai-form" class="grid gap-3">
        <input type="hidden" name="action" value="save_settings">
        <div class="grid gap-2 md:grid-cols-2">
          <label class="form-control">
            <span class="label-text">Provider</span>
            <select class="select select-sm w-full" id="bm-ai-provider" name="ai_provider">
              {provider_options}
            </select>
          </label>
          <label class="form-control">
            <span class="label-text">Model id</span>
            <input class="input input-sm w-full font-mono" id="bm-ai-model" name="ai_model"
                   list="bm-model-list" value="{_e(state["ai_model"])}"
                   placeholder="openai/gpt-4o-mini" maxlength="140">
            <datalist id="bm-model-list">{_model_options(models, state["ai_model"])}</datalist>
          </label>
        </div>
        {catalogue_note}
        <label class="label cursor-pointer justify-start gap-2">
          <input type="checkbox" class="checkbox checkbox-sm" name="use_spider" value="1"
                 {"checked" if use_spider else ""}{spider_disabled}>
          <span class="label-text">Scrape pages through the Spider API when fetching data</span>
        </label>
        <p class="text-xs text-base-content/60">Spider status: {spider_status}</p>
        <button class="btn btn-sm btn-primary w-fit" type="submit">Save AI settings</button>
      </form>
      <div class="rounded-box border border-base-300 bg-base-200/40 p-3">
        <h3 class="text-sm font-semibold">Suggested models and approximate cost</h3>
        <p class="mb-2 text-xs text-base-content/60">
          The AI fetch sends the page text once and asks for a title, description,
          3\u20136 tags and a category. Prices are per million tokens from the AI Manager.
        </p>
        {_suggestion_rows(suggestions)}
        <p class="mt-2 text-xs text-base-content/60">{_e(estimate_note)}</p>
      </div>
    </div>
  </section>

  <section class="card bg-base-100 border border-base-300">
    <div class="card-body gap-3">
      <h2 class="card-title text-lg">Scraping</h2>
      <p class="text-sm text-base-content/60">
        With Spider configured, "Fetch data" and "Fetch data via AI" can render
        JavaScript pages and pass bot checks. Without it, the plugin reads the page
        with a plain HTTP request.
      </p>
      <p class="text-xs">Spider: {spider_status}</p>
      <p class="text-xs text-base-content/60">
        The Spider key and its defaults (return format, timeout, readability, cache and
        content limit) are managed once in the core
        <a class="link" href="/settings">Settings</a>.
      </p>
    </div>
  </section>

  <section class="card bg-base-100 border border-base-300">
    <div class="card-body gap-3">
      <h2 class="card-title text-lg">Search index</h2>
      <p class="text-sm text-base-content/60">
        Searching uses a compiled index of titles, descriptions, tags and URLs. It is
        rebuilt automatically when a bookmark is added, edited or deleted; compile it
        again here after restoring files by hand.
      </p>
      <p class="text-xs">
        Indexed <strong>{index.get("count", 0)}</strong> bookmarks,
        <strong>{len(index.get("terms") or {})}</strong> terms,
        <strong>{max(1, round(index_size / 1024)) if index_size else 0} KB</strong>,
        built <strong>{_e(index.get("built_at") or "never")}</strong>.
      </p>
      <div class="flex flex-wrap items-center gap-2">
        <button class="btn btn-sm" type="button" id="bm-compile">Compile search index</button>
        <span class="text-xs text-base-content/60" id="bm-index-status"></span>
      </div>
    </div>
  </section>
</div>
{_SETTINGS_SCRIPT}"""
    return {"{{SETTINGS}}": markup}


def api_bookmarks(query: dict[str, list[str]] | None) -> dict[str, Any]:
    """JSON bridge: fixed action names only, form values are validated."""
    action = _field(query, "action")
    if action == "list":
        entries = core.load_bookmarks()
        index = core.ensure_index(entries)
        tags = [str(value).strip() for value in (query or {}).get("tag", []) if str(value).strip()]
        filtered = entries
        if tags:
            required = {tag.casefold() for tag in tags}
            filtered = [
                entry for entry in filtered
                if required <= {tag.casefold() for tag in entry["tags"]}
            ]
        category = _field(query, "category").strip()
        if category:
            if category == UNCATEGORIZED_FILTER:
                filtered = [entry for entry in filtered if not entry.get("category")]
            else:
                wanted = category.casefold()
                filtered = [
                    entry for entry in filtered
                    if str(entry.get("category") or "").casefold() == wanted
                ]
        text = _field(query, "q").strip()
        if text:
            order = core.search(text, filtered, index)
            lookup = {entry["id"]: entry for entry in filtered}
            filtered = [lookup[bookmark_id] for bookmark_id in order if bookmark_id in lookup]
        else:
            filtered = core.sort_entries(
                filtered, _field(query, "sort", "updated"), _field(query, "dir", "desc")
            )
        return {"ok": True, "bookmarks": filtered, "total": len(entries)}
    if action == "get":
        entry = core.find(_field(query, "id"))
        if entry is None:
            return {"ok": False, "message": "Bookmark not found."}
        return {"ok": True, "bookmark": entry}
    if action == "save":
        try:
            entry = core.upsert({
                "url": _field(query, "url"),
                "title": _field(query, "title"),
                "description": _field(query, "description"),
                "category": _field(query, "category"),
                "tags": _field(query, "tags"),
                "icon_type": _field(query, "icon_type", "none"),
                "icon": query.get("icon", [""])[0] if query else "",
            }, previous=_field(query, "id"))
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}
        return {
            "ok": True,
            "bookmark": entry,
            "message": f"Saved bookmark {entry['title']}.",
        }
    if action == "delete":
        bookmark_id = _field(query, "id")
        if not core.delete(bookmark_id):
            return {"ok": False, "message": "Bookmark not found."}
        return {"ok": True, "message": "Bookmark deleted."}
    if action == "fetch_metadata":
        state = core.load_settings()
        return core.fetch_metadata(
            _field(query, "url"), use_spider=bool(state["use_spider"])
        )
    if action == "fetch_ai":
        return core.ai_fetch(_field(query, "url"))
    if action == "compile_index":
        return core.compile_index()
    if action == "save_settings":
        try:
            state = core.save_settings(
                _field(query, "ai_provider", "openrouter"),
                _field(query, "ai_model"),
                _field(query, "use_spider").strip().lower() in {"1", "true", "yes", "on"},
            )
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}
        return {
            "ok": True,
            "message": "Saved Bookmarks AI settings.",
            "settings": state,
            "ai_ready": core.ai_ready(),
        }
    if action == "status":
        state = core.load_settings()
        spider = core.spider_state()
        return {
            "ok": True,
            "ai_ready": core.ai_ready(),
            "ai_provider": state["ai_provider"],
            "ai_model": state["ai_model"],
            "spider_configured": bool(spider.get("configured")),
            "bookmarks": len(core.load_bookmarks()),
        }
    return {"ok": False, "message": "Unknown action."}
