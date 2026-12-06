# The Kiseki Gallery: photos

The photos of [The Kiseki Gallery](https://ki-seki.github.io/gallery/), a pile of photo prints, the newest on top: drag the top one away to see the next, click it to look closer, `shuffle` to mix them.

The page itself is part of the blog ([Ki-Seki/ki-seki.github.io](https://github.com/Ki-Seki/ki-seki.github.io): `content/gallery`, `layouts/gallery`, `assets/js/gallery.js`). This repo holds the photos, optimizes them and publishes them with their manifest at https://ki-seki.github.io/gallery-data/, where the page reads them.

## Adding photos

1. On GitHub, open [`photos/`](photos) → **Add file → Upload files**, drop the photos in, commit.
2. That's it. The workflow then:
   - turns each photo upright, scales the long edge down to 2400 px and re-encodes it as a progressive JPEG, keeping all of its EXIF (camera, lens, exposure, date, GPS, down to the maker's notes and serial numbers), the original's XMP, and a note of what re-encoding would lose: how large the original was, and what its Content Credentials said (what made it, whose it is, who signed it)
   - keeps what an HDR photo and a live photo carry besides the picture: the gain map goes back behind the downsized picture (the result is an Ultra HDR JPEG again, brighter on a screen that can show it), and the few seconds of video are saved to `live/`
   - removes duplicates: a photo that looks the same as one already in the gallery (re-upload, other name, HEIC vs JPEG, recompressed export, light edit) is deleted, and the copy that was there first stays. The exception is a copy that has more of the photo than the gallery's (the original where the gallery had a smaller copy, its gain map, its video, its credentials): it takes that one's place, under the same name. So a photo is upgraded by uploading its original again.
   - writes a 960 px WebP thumbnail to `thumbs/`
   - rebuilds `photos.json`, commits the result back, and deploys to GitHub Pages

JPEG, PNG, HEIC, WebP, TIFF and AVIF all work. Photos uploaded to the repo root by mistake get moved into `photos/`.

A photo keeps its file's name, which is also its link (`/gallery/#name`). Only what cannot stand in a link as it is becomes a `-`: spaces, the characters a URL treats specially, and everything outside plain ASCII (Chinese, say).

**Removing a photo**: delete it from `photos/`; its thumbnail, its video and its manifest entry go with it.

> The web uploader takes files up to 25 MB. For bigger ones (a 40 MB edit export, say), use `git push` (100 MB limit), or run the script locally first so the full-size original never enters git history.

## In the viewer

- `prev` / `next`, arrow keys, swipe, or click the left / right half of the photo
- `close`, `Esc`, the Back button, or pull the photo down to put it back on the pile
- zoom with the scroll wheel, a trackpad or touch pinch, a double click / double tap, `+` / `-` / `0`, or the `－ ＋` buttons; drag to pan
- `info` (or `i`) shows the EXIF details and a map link when the photo has a location
- `live` (or `l`) plays a live photo's video, with its sound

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
live/                 the videos of live photos, taken out of the originals
photos.json           generated manifest, read by the page: the photos newest first, by the moment each was taken (time zones counted)
index.html            sends a visitor of this site on to the gallery
scripts/process.py    optimize, dedupe, thumbnail, manifest
scripts/credentials.py  reads the Content Credentials an original carries
scripts/container.py  takes a camera file apart: picture, gain map, video
.github/workflows/    run the script, commit, deploy
```

Tunables (`MAX_EDGE`, `QUALITY`, `THUMB_EDGE`, `DUP_BITS`, …) sit at the top of `scripts/process.py`.

## Acknowledgements

The look and feel of the page (the four-column bar along the bottom, the `0001 / 0045` counter, the `－ ＋` controls, the prev / next cursor label) is borrowed from [Bridget](https://github.com/Sped0n/bridget) by [Sped0n](https://github.com/Sped0n), a minimal Hugo theme for photographers and the theme of this gallery's previous version. Thank you!
