import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageCms
from src import main


class ProfileTests(unittest.TestCase):
    def test_converted_jpegs_include_destination_profile(self):
        profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        args = main.parser.parse_args(["--path", ".", "--colorspace"])

        def convert(image):
            rgb = image.convert("RGB")
            rgb.info["icc_profile"] = profile
            return rgb

        with tempfile.TemporaryDirectory() as root, patch.object(
            main, "convert_to_srgb", convert
        ), patch.object(main, "converted_count", 0):
            for extension in (".jpg", ".tif"):
                with self.subTest(extension=extension):
                    source = Path(root, "photo" + extension)
                    Image.new("CMYK", (2, 2)).save(source)
                    main.process_image(args, root, source.name)
                    with Image.open(source.with_suffix(".jpg")) as result:
                        self.assertEqual(result.mode, "RGB")
                        self.assertEqual(result.info.get("icc_profile"), profile)
