"""Core image conversion logic - no I/O besides filesystem operations."""

from __future__ import annotations

import dataclasses
import io
import os
import shutil
import sys
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable

from PIL import Image, ImageCms, ImageOps

from .constants import FILTER_MAP, FILETYPE, CMYK_PROFILE, SRGB_PROFILE


@dataclasses.dataclass(frozen=True)
class ConversionConfig:
    path: Path
    output_path: Path | None = None  # None = in-place
    dpi: int = 72
    size: int = 1000
    filter: int = 0
    quality: int = 80
    max_megapixels: float = 0.0
    colorspace: bool = False
    optimize: bool = True


@dataclasses.dataclass
class ConversionResult:
    converted: int = 0
    errors: list[str] = dataclasses.field(default_factory=list)
    elapsed: float = 0.0

    @property
    def failed(self) -> int:
        return len(self.errors)


# ── ICC helpers ────────────────────────────────────────────────────────────────


def _icc_dir() -> Path:
    """Return directory to search for ICC profiles (next to binary, or working dir)."""
    # Nuitka defines __compiled__ and does not set sys.frozen
    if "__compiled__" in globals():
        return Path(__compiled__.containing_dir)  # type: ignore[name-defined]  # noqa: F821
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path.cwd()


def _to_rgb(img: Image.Image) -> Image.Image:
    """
    Convert CMYK to sRGB using ICC profiles if available, else simple convert.

    The source profile is the one embedded in the image, then CMYK_PROFILE.
    The result carries an icc_profile only if an ICC transform was applied.
    """
    sources: list[io.BytesIO | str] = []
    if img.info.get("icc_profile"):
        sources.append(io.BytesIO(img.info["icc_profile"]))
    cmyk = _icc_dir() / CMYK_PROFILE
    if cmyk.exists():
        sources.append(str(cmyk))

    srgb = _icc_dir() / SRGB_PROFILE
    for source in sources:
        try:
            target = ImageCms.ImageCmsProfile(
                str(srgb) if srgb.exists() else ImageCms.createProfile("sRGB")
            )
            transform = ImageCms.buildTransform(
                ImageCms.ImageCmsProfile(source),
                target,
                "CMYK",
                "RGB",
                renderingIntent=ImageCms.Intent.PERCEPTUAL,
            )
            rgb = ImageCms.applyTransform(img, transform)
            # Tag the result with the profile its colours were converted to
            rgb.info["icc_profile"] = target.tobytes()
            return rgb
        except Exception:  # noqa: BLE001
            continue
    rgb = img.convert("RGB")
    rgb.info.pop("icc_profile", None)  # the CMYK profile no longer applies
    return rgb


# ── Format selection ───────────────────────────────────────────────────────────


def _has_transparency(img: Image.Image) -> bool:
    """Return True if the image contains any fully or partially transparent pixel."""
    mode = img.mode
    if mode == "RGBA":
        return img.getextrema()[3][0] < 255
    if mode == "LA":
        return img.getextrema()[1][0] < 255
    if mode == "PA" or "transparency" in img.info:
        # Palette or colour-key transparency - check coverage via RGBA conversion
        rgba = img.convert("RGBA")
        return rgba.getextrema()[3][0] < 255
    return False


# ── Metadata ───────────────────────────────────────────────────────────────────

# Description, make, model, date, artist, copyright
_EXIF_TAGS = (270, 271, 272, 306, 315, 33432)


def _exif_bytes(img: Image.Image, dpi: int) -> bytes:
    """Copy the descriptive EXIF data (incl. capture date and GPS) to a new block."""
    source = img.getexif()
    exif = Image.Exif()
    for tag in _EXIF_TAGS:
        if tag in source:
            exif[tag] = source[tag]
    for pointer in (0x8769, 0x8825):  # Exif and GPS sub-directories
        values = dict(source.get_ifd(pointer))
        values.pop(0x927C, None)  # MakerNote: offsets break when moved
        values.pop(0xA005, None)  # Interop pointer
        if values:
            exif[pointer] = values
    if not exif:
        return b""
    # Keep the EXIF resolution consistent with the requested DPI
    exif[282] = exif[283] = dpi
    exif[296] = 2  # inches
    return exif.tobytes()


# ── Path helpers ───────────────────────────────────────────────────────────────


def is_inplace(path: Path, output_path: Path | None) -> bool:
    """Return True if converting would write into the input directory itself."""
    if output_path is None:
        return True
    if output_path.exists() and path.exists():
        return output_path.samefile(path)
    return output_path.resolve() == path.resolve()


def _is_inplace(cfg: ConversionConfig) -> bool:
    return is_inplace(cfg.path, cfg.output_path)


def _same_file(a: Path, b: Path) -> bool:
    return a.exists() and b.exists() and a.samefile(b)


def _claim_path(
    cfg: ConversionConfig, src: Path, out: Path, claimed: set[str], lock: threading.Lock
) -> Path:
    """
    Reserve a destination that does not overwrite any other file.

    Only an in-place conversion may replace a file, and only its own source.
    Clashes get a numeric suffix: a.jpg, a_1.jpg, a_2.jpg, ...
    """
    candidate = out
    number = 0
    with lock:
        while str(candidate).lower() in claimed or (
            os.path.lexists(candidate)
            and not (_is_inplace(cfg) and _same_file(candidate, src))
        ):
            number += 1
            candidate = out.with_name(f"{out.stem}_{number}{out.suffix}")
        claimed.add(str(candidate).lower())
    return candidate


def _out_path(cfg: ConversionConfig, src: Path, suffix: str) -> Path:
    """Compute the destination path, preserving the folder hierarchy."""
    if _is_inplace(cfg):
        return src.with_suffix(suffix)
    relative = src.relative_to(cfg.path.resolve())
    return cfg.output_path.resolve() / relative.parent / (src.stem + suffix)


def _save_kwargs(suffix: str, dpi: int, quality: int, optimize: bool) -> dict:
    dpi_pair = (dpi, dpi)
    if suffix == ".jpg":
        return {"dpi": dpi_pair, "quality": quality, "optimize": optimize}
    if suffix == ".png":
        return {"dpi": dpi_pair, "optimize": optimize}
    return {"dpi": dpi_pair}


# ── Per-file worker ────────────────────────────────────────────────────────────


def _process(
    cfg: ConversionConfig,
    src: Path,
    log: Callable[[str], None],
    claimed: set[str],
    lock: threading.Lock,
) -> bool:
    """Process a single image file. Returns True on success."""
    tmp: Path | None = None
    try:
        with Image.open(src) as img:
            # Saving would keep only the first frame. MPO (camera JPEG) is exempt:
            # its first frame is the photo itself.
            if getattr(img, "n_frames", 1) > 1 and img.format != "MPO":
                raise ValueError("skipped, multi-page or animated image")

            if cfg.max_megapixels > 0:
                if img.width * img.height > cfg.max_megapixels * 1_000_000:
                    raise ValueError("skipped, larger than the megapixel limit")

            if img.mode in ("I", "F"):
                raise ValueError("skipped, 32-bit images are not supported")

            # Read metadata first: the rotated copy of a TIFF no longer has it
            exif = _exif_bytes(img, cfg.dpi)

            # Apply the EXIF rotation; the copied metadata has no orientation tag
            img = ImageOps.exif_transpose(img)

            # A CMYK or greyscale profile would be wrong for the RGB output
            icc_profile = (
                img.info.get("icc_profile")
                if img.mode in ("RGB", "RGBA", "P")
                else None
            )

            # Scale 16-bit down to 8-bit; a plain convert() would clip to white
            if img.mode.startswith("I;16"):
                img = img.convert("I").point(lambda v: v * (1 / 256)).convert("L")

            # 1. Normalise CMYK → RGB before any alpha check
            if img.mode == "CMYK":
                if cfg.colorspace:
                    img = _to_rgb(img)
                    icc_profile = img.info.get("icc_profile")
                    if icc_profile is None:
                        log(f"  ! {src.name}: no usable CMYK profile, plain conversion")
                else:
                    img = img.convert("RGB")

            # 2. Choose output format: PNG for images with transparency, JPG otherwise
            if _has_transparency(img):
                if img.mode != "RGBA":
                    img = img.convert("RGBA")
                out_suffix = ".png"
            else:
                if img.mode != "RGB":
                    img = img.convert("RGB")
                out_suffix = ".jpg"

            # 3. Downscale only - never upscale; aspect ratio preserved by thumbnail()
            if max(img.size) > cfg.size:
                img.thumbnail(
                    (cfg.size, cfg.size),
                    resample=FILTER_MAP[cfg.filter],
                )

            # 4. Resolve destination and ensure parent dirs exist
            out = _out_path(cfg, src, out_suffix)
            out.parent.mkdir(parents=True, exist_ok=True)
            out = _claim_path(cfg, src, out, claimed, lock)
            replaces_source = _same_file(out, src)
            if replaces_source and not os.access(src, os.W_OK):
                raise PermissionError("file is read-only")

            # 5. Save with DPI metadata to a temporary file first, so a failed
            #    or interrupted save never damages an existing file
            tmp = out.with_name(f".{uuid.uuid4().hex}.tmp")
            img.save(
                tmp,
                format="PNG" if out_suffix == ".png" else "JPEG",
                exif=exif,
                icc_profile=icc_profile,
                **_save_kwargs(out_suffix, cfg.dpi, cfg.quality, cfg.optimize),
            )

        if replaces_source:
            shutil.copymode(src, tmp)
            # Write through symlinks instead of replacing the link itself
            os.replace(tmp, out.resolve())
        else:
            os.replace(tmp, out)

        # 6. In-place: delete original only when the path changed (format conversion)
        if _is_inplace(cfg) and not replaces_source:
            src.unlink()

        label = f"{src.name} → {out.name}" if out.name != src.name else src.name
        log(f"  ✓ {label}")
        return True

    except Exception as exc:  # noqa: BLE001
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        log(f"  ✗ {src.name}: {exc}")
        return False


# ── Public API ─────────────────────────────────────────────────────────────────


def convert(
    cfg: ConversionConfig,
    log: Callable[[str], None],
    progress: Callable[[int, int], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> ConversionResult:
    """
    Batch-convert all supported images under cfg.path recursively.

    Args:
        cfg: Conversion settings.
        log: Per-line logging callback (thread-safe: Rich/Qt handle the locking).
        progress: Optional callback(completed, total) called after each file.
        is_cancelled: Optional callable; stops processing when it returns True.

    Returns:
        ConversionResult with counters and error list.
    """
    # The limit is checked per file in _process; Pillow's own only warns at 1x
    Image.MAX_IMAGE_PIXELS = None  # type: ignore[assignment]

    input_path = cfg.path.resolve()

    # Skip earlier results when the output directory is inside the input one
    skip: Path | None = None
    if not _is_inplace(cfg):
        output_root = cfg.output_path.resolve()
        if output_root.is_relative_to(input_path):
            skip = output_root

    files = sorted(
        p
        for p in input_path.rglob("*")
        if p.suffix.lower() in FILETYPE
        and p.is_file()
        and not (skip and p.is_relative_to(skip))
    )

    if not files:
        log("No supported images found.")
        return ConversionResult()

    # Pre-create output root so workers only need to create subdirs
    if not _is_inplace(cfg) and cfg.output_path is not None:
        cfg.output_path.resolve().mkdir(parents=True, exist_ok=True)

    log(f"Found {len(files)} image(s) - starting conversion...")
    start = time.perf_counter()
    result = ConversionResult()

    claimed: set[str] = set()
    lock = threading.Lock()

    with ThreadPoolExecutor() as pool:
        futures: dict[Future[bool], Path] = {
            pool.submit(_process, cfg, f, log, claimed, lock): f for f in files
        }
        cancelled = False
        for future in as_completed(futures):
            if not cancelled and is_cancelled and is_cancelled():
                cancelled = True
                for pending in futures:
                    pending.cancel()
                log("Cancelled by user.")
            # Files already being processed still finish and are counted
            if future.cancelled():
                continue
            if future.result():
                result.converted += 1
            else:
                result.errors.append(str(futures[future]))
            if progress:
                progress(result.converted + result.failed, len(files))

    result.elapsed = time.perf_counter() - start
    return result
