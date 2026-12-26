import pathlib
import fcntl
import json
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


    def test_source_checks_continue_beside_legacy_full_run(self):
        with tempfile.TemporaryDirectory() as folder:
            path=pathlib.Path(folder)
            target=path/"trailer.mp4"
            target.write_bytes(b"test")
            row={"kind":"movie","status":"candidate","old":[640,360,"h264",90],"version":upgrade.file_version(target)}
            state={"rows":{str(target):row},"inventory_complete":True,"scan_errors":0}
            with (path/"lock").open("a") as full:
                fcntl.flock(full,fcntl.LOCK_EX|fcntl.LOCK_NB)
                with patch.object(upgrade.tag,"STATE",path),patch.object(upgrade,"nfo_for",return_value=path/"movie.nfo"),patch.object(upgrade.trailers,"nfo_link",return_value="https://www.youtube.com/watch?v=abcdefghijk"),patch.object(upgrade,"source_resolution",return_value=((1920,1080),"")) as check,patch.object(upgrade.trailers,"download") as download,patch.object(upgrade.time,"sleep"):
                    upgrade.audit_and_upgrade(state,path/"receipt.json",None,None,True)
                    check.assert_called_once()
                    download.assert_not_called()
            self.assertEqual(row["plan"]["size"],[1920,1080])
            self.assertEqual(upgrade.summary(state)["planned"],1)

    def test_normal_trailers_have_priority_over_ready_upgrade(self):
        with tempfile.TemporaryDirectory() as folder:
            path=pathlib.Path(folder); target=path/"trailer.mp4"; target.write_bytes(b"test")
            row={"kind":"movie","status":"candidate","old":[640,360,"h264",90],"version":upgrade.file_version(target),"plan":{"link":"https://www.youtube.com/watch?v=abcdefghijk","size":[1920,1080],"signed":False}}
            state={"rows":{str(target):row},"inventory_complete":True,"scan_errors":0}
            with (path/"lock-trailer-normal").open("a") as normal:
                fcntl.flock(normal,fcntl.LOCK_EX|fcntl.LOCK_NB)
                with patch.object(upgrade.tag,"STATE",path),patch.object(upgrade.trailers,"download") as download,patch.object(upgrade.time,"sleep"):
                    upgrade.audit_and_upgrade(state,path/"receipt.json",None,None,True)
                    download.assert_not_called()
            self.assertIn("Regular trailer downloads",state["paused"])

    def test_modern_full_scan_does_not_block_verified_upgrade(self):
        with tempfile.TemporaryDirectory() as folder:
            path=pathlib.Path(folder); target=path/"trailer.mp4"; target.write_bytes(b"test")
            row={"kind":"movie","status":"candidate","old":[640,360,"h264",90],"version":upgrade.file_version(target),"plan":{"link":"https://www.youtube.com/watch?v=abcdefghijk","size":[1920,1080],"signed":False}}
            state={"rows":{str(target):row},"inventory_complete":True,"scan_errors":0}
            (path/"progress.json").write_text(json.dumps({"trailer_priority_v2":True}))
            def download(link,work,browser=None):
                p=pathlib.Path(work)/"trailer.mp4";p.write_bytes(b"new");return p,""
            with (path/"lock").open("a") as full:
                fcntl.flock(full,fcntl.LOCK_EX|fcntl.LOCK_NB)
                with patch.object(upgrade.tag,"STATE",path),patch.object(upgrade.trailers,"download",side_effect=download),patch.object(upgrade,"resolution",return_value=(1920,1080,"h264",90)),patch.object(upgrade,"replace_verified",return_value=True) as replace,patch.object(upgrade.time,"sleep"):
                    upgrade.audit_and_upgrade(state,path/"receipt.json",None,None,True)
                    replace.assert_called_once()
            self.assertEqual(row["status"],"upgraded")

if __name__=="__main__":
    unittest.main()
