# zerrkit plugins

Extensions for [ZerrKit - Power User Toolkit](https://github.com/Zerrtika/ZerrKit),
a modular toolkit for power users with a growing number of extensions/plugins.
This repository is its marketplace: it holds the published catalog, extension
sources and ready-to-install archives shown on the toolkit's
`/plugins/marketplace` page. Nothing is built in, so this is where
SimpleReverseProxy, System Monitor, Docker Toolkit, Reverse Proxy Toolkit,
DDNS Toolkit, Networking Toolkit, Database Toolkit, Linux-only Firewall Toolkit,
Credentials Toolkit, Bookmarks, Wiki, SSH Toolkit and the optional Windows toolkit
(Win11GamingToolkit) live.

## What is here

- `marketplace.json` — the catalog: each plugin's key, name, description,
  version, archive path and supported platforms.
- `archives/*.zip` — installable plugin archives referenced by the catalog.
- `plugins/<key>/` — plugin source: `plugin.json` plus service code, or
  `pages.py` and templates for dashboard plugins.

## Published plugins

| Plugin | Version | Platforms |
| --- | --- | --- |
| SimpleReverseProxy | 0.0.3 | Windows, macOS, Linux |
| System Monitor | 0.0.3 | Windows, macOS, Linux |
| Docker Toolkit | 0.0.19 | Windows, macOS, Linux |
| Reverse Proxy Toolkit | 0.1.4 | Windows, macOS, Linux |
| DDNS Toolkit | 0.0.8 | Windows, macOS, Linux |
| Networking Toolkit | 0.0.1 | Windows, macOS, Linux |
| Database Toolkit | 0.0.1 | Windows, macOS, Linux |
| Firewall Toolkit | 0.0.1 | Linux only |
| Credentials Toolkit | 0.1.0 | Windows, macOS, Linux |
| Bookmarks | 0.1.3 | Windows, macOS, Linux |
| Wiki | 0.1.0 | Windows, macOS, Linux |
| SSH Toolkit | 0.2.1 | Windows, macOS, Linux |
| Win11GamingToolkit | 0.0.2 | Windows only |

Versions come from `marketplace.json` and each `plugin.json`; check those files
for the authoritative values. Reverse Proxy Toolkit and Database Toolkit declare
a dependency on Docker Toolkit, and SSH Toolkit can use Credentials Toolkit as an
optional auth source. Dependencies are enforced by the core at install and
enable time.

## Install a plugin

Run the control panel, open `/plugins/marketplace` and choose **Install**.
Alternatively, download an archive and upload it at `/plugins/install`.

## Add or update a plugin

1. Add `plugins/<key>/` with a valid `plugin.json` (see the
   [toolkit extension guide](https://github.com/Zerrtika/ZerrKit/blob/main/docs/plugins.md)).
2. Zip the folder's contents so `plugin.json` sits at the archive root, and save
   it under `archives/`.
3. Add or update the entry in `marketplace.json`, pointing `zip` at
   `archives/<name>.zip`. Bump `version` so installed users see an update.
4. Open a pull request with the plugin source, archive and catalog entry.
   Contributions are reviewed before they are published; follow the
   [toolkit extension guide](https://github.com/Zerrtika/ZerrKit/blob/main/docs/plugins.md)
   (`zerrkit/docs/plugins.md`) for the manifest format and rules.

## Support the creator

- Ko-fi: <https://ko-fi.com/zerrtika>
- Star the project: <https://github.com/Zerrtika/ZerrKit>
- Other donation options are listed in the
  [app README](https://github.com/Zerrtika/ZerrKit#support-the-creator).

## Credits

- Plugins in this repository are authored by the ZerrKit project unless a
  plugin folder says otherwise.
