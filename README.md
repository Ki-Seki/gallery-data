# The Kiseki Gallery: photos

The photos of [The Kiseki Gallery](https://ki-seki.github.io/gallery/), a shuffled pile of photo prints: drag the top one away to see the next, click it to look closer.

The page itself is part of the blog ([Ki-Seki/ki-seki.github.io](https://github.com/Ki-Seki/ki-seki.github.io): `content/gallery`, `layouts/gallery`, `assets/js/gallery.js`). This repo holds the photos, optimizes them and publishes them with their manifest at https://ki-seki.github.io/gallery-data/, where the page reads them.

## Adding photos

1. On GitHub, open [`photos/`](photos) → **Add file → Upload files**, drop the photos in, commit.
2. That's it. The workflow then:
   - turns each photo upright, scales the long edge down to 2400 px and re-encodes it as a progressive JPEG, keeping its EXIF (camera, lens, exposure, date, GPS)
   - removes duplicates: a photo that looks the same as one already in the gallery (re-upload, other name, HEIC vs JPEG, recompressed export, light edit) is deleted, and the copy that was there first stays
   - writes a 960 px WebP thumbnail to `thumbs/`
   - rebuilds `photos.json`, commits the result back, and deploys to GitHub Pages

JPEG, PNG, HEIC, WebP, TIFF and AVIF all work. Photos uploaded to the repo root by mistake get moved into `photos/`.

**Removing a photo**: delete it from `photos/`; its thumbnail and manifest entry go with it.

> The web uploader takes files up to 25 MB. For bigger ones (a 40 MB edit export, say), use `git push` (100 MB limit), or run the script locally first so the full-size original never enters git history.

## In the viewer

- `prev` / `next`, arrow keys, swipe, or click the left / right half of the photo
- `close`, `Esc`, the Back button, or pull the photo down to put it back on the pile
- zoom with the scroll wheel, a trackpad or touch pinch, a double click / double tap, `+` / `-` / `0`, or the `－ ＋` buttons; drag to pan
- `info` (or `i`) shows the EXIF details and a map link when the photo has a location

## Running the script locally

```bash
pip install -r scripts/requirements.txt
python scripts/process.py
```

The page shows new photos once the workflow has deployed them.

## Layout

```
photos/               photos (upload here; optimized in place)
thumbs/               generated thumbnails
photos.json           generated manifest, read by the page
index.html            sends a visitor of this site on to the gallery
scripts/process.py    optimize, dedupe, thumbnail, manifest
.github/workflows/    run the script, commit, deploy
```

Tunables (`MAX_EDGE`, `QUALITY`, `THUMB_EDGE`, `DUP_BITS`, …) sit at the top of `scripts/process.py`.

## Acknowledgements

The look and feel of the page (the four-column bar along the bottom, the `0001 / 0045` counter, the `－ ＋` controls, the prev / next cursor label) is borrowed from [Bridget](https://github.com/Sped0n/bridget) by [Sped0n](https://github.com/Sped0n), a minimal Hugo theme for photographers and the theme of this gallery's previous version. Thank you!
