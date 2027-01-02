"""Tests for the file-safety guarantees of the converter."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image, ImageCms
from typer.testing import CliRunner

from batch_image_converter import converter
from batch_image_converter.cli import app
from batch_image_converter.converter import ConversionConfig, convert


def _image(path: Path, size: tuple[int, int] = (20, 10), **kwargs) -> None:
    Image.new("RGB", size, "red").save(path, **kwargs)


def _run(path: Path, output: Path | None = None):
    return convert(ConversionConfig(path=path, output_path=output), log=lambda _: None)


def _names(path: Path) -> list[str]:
    return sorted(p.name for p in path.iterdir())


def test_inplace_name_clash_keeps_every_image(tmp_path: Path) -> None:
    for name in ("a.png", "a.tiff", "a.jpg"):
        _image(tmp_path / name)

    assert _run(tmp_path).converted == 3
    assert _names(tmp_path) == ["a.jpg", "a_1.jpg", "a_2.jpg"]


def test_existing_output_is_not_overwritten(tmp_path: Path) -> None:
    src, out = tmp_path / "in", tmp_path / "out"
    src.mkdir()
    out.mkdir()
    _image(src / "a.png")
    (out / "a.jpg").write_bytes(b"keep")

    _run(src, out)

    assert (out / "a.jpg").read_bytes() == b"keep"
    assert _names(out) == ["a.jpg", "a_1.jpg"]


def test_multipage_image_is_left_alone(tmp_path: Path) -> None:
    _image(tmp_path / "a.tiff", save_all=True, append_images=[Image.new("RGB", (5, 5))])
    before = (tmp_path / "a.tiff").read_bytes()

    assert _run(tmp_path).failed == 1
    assert (tmp_path / "a.tiff").read_bytes() == before
    assert _names(tmp_path) == ["a.tiff"]


def test_exif_rotation_is_applied(tmp_path: Path) -> None:
    exif = Image.Exif()
    exif[0x0112] = 6  # rotate 90 degrees
    _image(tmp_path / "a.jpg", exif=exif)

    _run(tmp_path)

    with Image.open(tmp_path / "a.jpg") as img:
        assert img.size == (10, 20)


def test_failed_save_keeps_original(tmp_path: Path, monkeypatch) -> None:
    _image(tmp_path / "a.jpg")
    before = (tmp_path / "a.jpg").read_bytes()

    def fail(self, target, **kwargs) -> None:
        Path(target).write_bytes(b"partial")
        raise OSError("disk full")

    monkeypatch.setattr(Image.Image, "save", fail)

    assert _run(tmp_path).failed == 1
    assert (tmp_path / "a.jpg").read_bytes() == before
    assert _names(tmp_path) == ["a.jpg"]


def test_cli_needs_confirmation_for_inplace(tmp_path: Path) -> None:
    _image(tmp_path / "a.png")

    for args in ([str(tmp_path)], [str(tmp_path), "-o", str(tmp_path)]):
        assert CliRunner().invoke(app, args, input="\n").exit_code != 0
        assert _names(tmp_path) == ["a.png"]

    assert CliRunner().invoke(app, [str(tmp_path), "--yes"]).exit_code == 0
    assert _names(tmp_path) == ["a.jpg"]


def test_16_bit_and_colour_key_transparency_survive(tmp_path: Path) -> None:
    Image.new("I;16", (4, 4), 25600).save(tmp_path / "deep.png")
    Image.new("L", (4, 4), 0).save(tmp_path / "clear.png", transparency=0)

    assert _run(tmp_path).converted == 2
    with Image.open(tmp_path / "deep.jpg") as img:
        assert abs(img.getpixel((0, 0))[0] - 100) <= 1
    with Image.open(tmp_path / "clear.png") as img:
        assert img.getpixel((0, 0))[3] == 0


@pytest.mark.parametrize("name", ["a.jpg", "a.tiff"])
def test_metadata_is_kept(tmp_path: Path, name: str) -> None:
    exif = Image.Exif()
    exif[272] = "Camera"
    if name == "a.jpg":  # Pillow cannot write these sub-directories to TIFF
        exif[0x8769] = {36867: "2020:01:02 03:04:05"}
        exif[0x8825] = {1: "N"}
    _image(tmp_path / name, exif=exif, icc_profile=b"profile")

    assert _run(tmp_path).converted == 1
    with Image.open(tmp_path / "a.jpg") as img:
        result = img.getexif()
        assert result[272] == "Camera"
        assert img.info["icc_profile"] == b"profile"
        if name == "a.jpg":
            assert result.get_ifd(0x8769)[36867] == "2020:01:02 03:04:05"
            assert result.get_ifd(0x8825)[1] == "N"


def test_output_inside_input_is_not_reconverted(tmp_path: Path) -> None:
    _image(tmp_path / "a.png")

    for _ in range(2):
        assert _run(tmp_path, tmp_path / "out").converted == 1


def test_megapixel_limit_is_exact(tmp_path: Path) -> None:
    _image(tmp_path / "a.png", size=(1100, 1000))
    cfg = ConversionConfig(path=tmp_path, max_megapixels=1)

    assert convert(cfg, log=lambda _: None).failed == 1
    assert _names(tmp_path) == ["a.png"]


def test_cli_prints_bracketed_names(tmp_path: Path) -> None:
    _image(tmp_path / "[red].png")

    result = CliRunner().invoke(app, [str(tmp_path), "--yes"])

    assert result.exit_code == 0
    assert "[red].png" in result.output


@pytest.mark.parametrize(
    ("embedded", "has_swop", "expected"),
    [(b"own", True, b"own"), (None, True, b"swop"), (None, False, None)],
)
def test_cmyk_profile_selection(
    tmp_path: Path, monkeypatch, embedded, has_swop, expected
) -> None:
    src = tmp_path / "in"
    src.mkdir()
    Image.new("CMYK", (4, 4)).save(src / "a.tiff", icc_profile=embedded)
    if has_swop:
        (tmp_path / converter.CMYK_PROFILE).write_bytes(b"swop")

    # Pillow cannot generate a CMYK profile, so stand in for ImageCms
    class Profile:
        def __init__(self, source) -> None:
            if isinstance(source, str):
                self.data = Path(source).read_bytes()
            elif hasattr(source, "getvalue"):
                self.data = source.getvalue()
            else:
                self.data = b"srgb"

        def tobytes(self) -> bytes:
            return self.data

    used: list[bytes] = []
    monkeypatch.setattr(converter, "_icc_dir", lambda: tmp_path)
    monkeypatch.setattr(ImageCms, "ImageCmsProfile", Profile)
    monkeypatch.setattr(
        ImageCms, "buildTransform", lambda source, *a, **k: used.append(source.data)
    )
    monkeypatch.setattr(ImageCms, "applyTransform", lambda img, _: img.convert("RGB"))

    messages: list[str] = []
    cfg = ConversionConfig(path=src, colorspace=True)
    assert convert(cfg, log=messages.append).converted == 1

    assert used == ([expected] if expected else [])
    assert any("no usable CMYK profile" in m for m in messages) is (expected is None)
    with Image.open(src / "a.jpg") as img:
        assert img.info.get("icc_profile") == (b"srgb" if expected else None)
