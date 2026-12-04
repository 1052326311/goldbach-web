# Modular Frontend & Standalone CLI Sources

`deploy/site.js`, `deploy/site.css`, and `tools/goldbach.py` are distributed as single files for zero extra HTTP roundtrips and standalone CLI downloads (`/downloads/goldbach-cli/goldbach.py`).

Edit the small focused source modules instead of editing the assembled files directly:

- `deploy/src/js/*.js` → assembles into `deploy/site.js`
- `deploy/src/css/*.css` → assembles into `deploy/site.css`
- `tools/cli/*.py` → assembles into `tools/goldbach.py`

After editing any module, run:

```bash
python3 tools/build_assets.py
```

`sh ops/check.sh` runs `python3 tools/build_assets.py --check` to ensure the assembled outputs never drift from modular sources.
