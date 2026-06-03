# Figma Zip Auto-Extract

Silent system-tray watcher. When a `.zip` finishes downloading to your Downloads
folder **and** Windows recorded that it came from figma.com, it is extracted
instantly. Every other zip (game files, etc.) is ignored.

## How origin is detected

Browsers stamp each download with a hidden `Zone.Identifier` stream holding the
source URL. The app reads `yourfile.zip:Zone.Identifier`; if it mentions `figma`,
the zip is extracted. No browser extension or login needed.

## Extraction behavior

- If the zip already wraps its contents in one top-level folder, it is extracted
  in place (you get `Downloads\<that folder>\`, exactly like a manual unzip).
- If the zip holds loose files, they are wrapped in `Downloads\<zipname>\` so
  Downloads stays clean.
- The original `.zip` is kept by default (toggle in the tray menu).

## Run it

Double-click **`start-silent.vbs`** (no console window appears). A blue tray icon
shows up. That's it.

First-time setup, if dependencies are missing:

```
python -m pip install -r requirements.txt
```

## Tray menu

- **Auto-extract: ON/OFF**: master switch
- **Figma downloads only**: when off, extracts every downloaded zip
- **Keep original .zip**: off = delete the zip after extracting
- **Show notifications**: quiet tray balloon on each extract
- **Extract newest Figma zip now**: manual fallback
- **Open Downloads** / **Open activity log**
- **Start at login**: adds/removes a hidden launcher in your Startup folder
- **Quit**

## Auto-update

The packaged `.exe` checks this repo's GitHub Releases on startup. If a newer
release exists, it downloads the new exe, swaps itself, and restarts, no action
needed by the user. There is also a **Check for updates now** item in the tray
menu. Updating is disabled when running from source (`main.py`); it only applies
to the built exe.

## Releasing a new version

CI (`.github/workflows/release.yml`) builds the exe and publishes a Release
whenever you push a version tag. The version is stamped from the tag, so you do
not edit `APP_VERSION` by hand:

```
git commit -am "your change"
git push
git tag v1.0.1
git push origin v1.0.1
```

GitHub Actions builds `FigmaZipAutoExtract.exe`, attaches it to release `v1.0.1`,
and every installed copy updates to it on next launch.

## Files

- `main.py`: the app
- `config.json`: settings (auto-created; editable)
- `activity.log`: what got extracted and when
- `start-silent.vbs`: hidden launcher
