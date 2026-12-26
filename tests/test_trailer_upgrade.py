import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch
import types

sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"tag"/"scripts"))
import trailer_upgrade as upgrade

class UpgradeTests(unittest.TestCase):
    def test_only_higher_real_resolution(self):
        self.assertTrue(upgrade.better((1920,1080),(1280,720)))
        self.assertFalse(upgrade.better((1280,720),(1280,720)))
        self.assertFalse(upgrade.better((960,1080),(1280,720)))

    def test_preserve_original_on_no_improvement_or_changed_destination(self):
        with tempfile.TemporaryDirectory() as folder:
            target=pathlib.Path(folder)/"trailer.mp4"
            made=pathlib.Path(folder)/"new.mp4"
            target.write_bytes(b"original"); made.write_bytes(b"new")
            version=upgrade.file_version(target)
            old=(640,360,"h264",90.)
            self.assertFalse(upgrade.replace_verified(target,made,version,old,inspect=lambda p:old))
            self.assertEqual(target.read_bytes(),b"original")
            target.write_bytes(b"changed externally")
            self.assertFalse(upgrade.replace_verified(target,made,version,old,inspect=lambda p:(1920,1080,"h264",90.)))
            self.assertEqual(target.read_bytes(),b"changed externally")
            self.assertEqual(len(list(pathlib.Path(folder).iterdir())),2)

    def test_verified_atomic_replacement(self):
        with tempfile.TemporaryDirectory() as folder:
            target=pathlib.Path(folder)/"trailer.mp4"
            made=pathlib.Path(folder)/"new.mp4"
            target.write_bytes(b"original"); made.write_bytes(b"HD")
            self.assertTrue(upgrade.replace_verified(target,made,upgrade.file_version(target),(640,360,"h264",90),inspect=lambda p:(1920,1080,"h264",90)))
            self.assertEqual(target.read_bytes(),b"HD")
            self.assertEqual(len(list(pathlib.Path(folder).iterdir())),2)

    def test_metadata_only_quality_check(self):
        with patch.object(upgrade.trailers,"tools",return_value=("yt-dlp",None)):
            calls=[]
            def run(c,**kw):
                calls.append(c)
                return types.SimpleNamespace(returncode=0,stdout="1920,1080,120\n",stderr="")
            size,why=upgrade.source_resolution("https://youtu.be/abcdefghijk",run=run)
            self.assertEqual(size,(1920,1080))
            self.assertIn("--skip-download",calls[0])
            self.assertIn("--simulate",calls[0])
            self.assertNotIn("--cookies-from-browser",calls[0])

if __name__=="__main__":
    unittest.main()
