# Changelog

## 2.0.0

### Breaking changes

- The CLI asks for confirmation before converting in-place. Add `--yes` to scripts.
- Existing files are no longer overwritten in the output directory. Name clashes get a suffix (`a_1.jpg`).
- Multi-page, animated and 32-bit images are skipped and reported as failed.
- Capture date, camera, GPS location and RGB colour profiles are now kept. Remove location data before publishing photos if it is private.

### Fixed

- Images with the same name (`a.png`, `a.tiff`) no longer overwrite each other.
- A failed save no longer damages the original.
- EXIF rotation is applied, 16-bit greyscale no longer turns white, and colour-key transparency is kept.
- ICC profiles are found next to the binary.
- CMYK images converted with `--colorspace` now embed the sRGB profile (#2, reported fix in #12).
- An empty input field in the GUI no longer means the current directory, and closing during a conversion asks first.
- Earlier results are not converted again when the output directory is inside the input one.
- `--max-megapixels` is enforced exactly.

### Changed

- Dependencies are locked with uv, and `PySide6-Essentials` replaces `PySide6`.
- The project page is generated from the README.
- Releases are published only after all builds pass, with SHA-256 checksums.
- Dependencies and GitHub Actions wait 7 days after release before being updated.
- `--colorspace` uses the CMYK profile embedded in an image before `USWebCoatedSWOP.icc`, and no longer needs `sRGB.icc`. It reports files converted without a profile.
