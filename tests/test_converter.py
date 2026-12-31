"""Tests for the file-safety guarantees of the converter."""

from __future__ import annotations

from pathlib import Path

from PIL import Image
from typer.testing import CliRunner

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
