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

## Files

- `main.py`: the app
- `config.json`: settings (auto-created; editable)
- `activity.log`: what got extracted and when
- `start-silent.vbs`: hidden launcher
