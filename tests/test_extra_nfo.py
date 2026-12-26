import json, os, sys, tempfile, time, unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"tag"/"scripts"))
import tag, extra_nfo

class ExtraNfo(unittest.TestCase):
    def test_scan(self):
        with tempfile.TemporaryDirectory(dir=tag.BASE.parents[1]/"tmp" if (tag.BASE.parents[1]/"tmp").is_dir() else None) as tmp:
            base=Path(tmp).resolve()
            root=base/"clips"; nested=root/"@handle"; nested.mkdir(parents=True)
            state=base/"state.json"
            info={"format":{"tags":{"title":"Sample", "actor":"Ada Example", "studio":"Studio", "description":"Original description","date":"2025-01-02"},"duration":"3.5"},"streams":[{"codec_type":"video","width":960,"height":540,"codec_name":"h264"}]}
            for folder in (root/"@eaDir",root/".hidden",root/"#recycle"):
                folder.mkdir();(folder/"skip.mp4").write_bytes(b"x")
            (root/"link").symlink_to(nested,target_is_directory=True)
            for p in (nested/"new.mp4",nested/"existing.mp4",nested/"same.mp4",nested/"same.mkv",nested/"fresh.mp4"):
                p.write_bytes(b"x");os.utime(p,(1,1))
            os.utime(nested/"fresh.mp4",None)
            (nested/"existing.NFO").write_bytes(b"original metadata")
            original=(nested/"new.mp4").stat()
            with patch.object(extra_nfo.subprocess,"run") as probe:
                probe.return_value.returncode=0
                probe.return_value.stdout=json.dumps(info).encode()
                with patch.object(tag.care,"after_run",return_value=True) as hook:
                    r=extra_nfo.scan(root,state,{},0,2,lambda path:hook("refresh",path))
                    self.assertEqual((r["total"],r["existing"],r["created"],r["conflicts"],r["deferred"]),(5,1,1,2,1))
                    hook.assert_called_once_with("refresh",str(root))
                    nfo=ET.parse(nested/"new.nfo").getroot()
                    self.assertEqual(nfo.findtext("title"),"Sample")
                    self.assertEqual(nfo.findtext("actor/name"),"Ada Example")
                    self.assertEqual(nfo.findtext("plot"),"Original description")
                    self.assertEqual(nfo.findtext("premiered"),"2025-01-02")
                    self.assertEqual((nested/"existing.NFO").read_bytes(),b"original metadata")
                    self.assertEqual((nested/"new.mp4").stat().st_mtime_ns,original.st_mtime_ns)
                    hook.reset_mock()
                    r=extra_nfo.scan(root,state,{},0,2,lambda path:hook("refresh",path))
                    self.assertEqual(r["created"],0)
                    hook.assert_not_called()
                    self.assertEqual(probe.call_count,1)
            self.assertFalse(list(root.rglob("*.tmp")))

    def test_inventory_asks_nothing_per_file(self):
        with tempfile.TemporaryDirectory(dir=tag.BASE.parents[1]/"tmp" if (tag.BASE.parents[1]/"tmp").is_dir() else None) as tmp:
            root=Path(tmp).resolve();inner=root/"inner";inner.mkdir()
            for name in ("a.mp4","a.nfo","b.mp4"):(inner/name).touch()
            (root/"link.mp4").symlink_to(inner/"b.mp4")
            with patch.object(Path,"lstat",side_effect=AssertionError("asked")),patch.object(Path,"stat",side_effect=AssertionError("asked")):
                self.assertEqual(extra_nfo.inventory(root),([inner/"b.mp4"],2,1,0,[]))
            self.assertEqual(len(extra_nfo.inventory(root/"missing")[4]),1)

    def test_cli_uses_saved_folders_and_preserves_nfo_switch(self):
        with tempfile.TemporaryDirectory(dir=tag.BASE.parents[1]/"tmp" if (tag.BASE.parents[1]/"tmp").is_dir() else None) as tmp:
            base=Path(tmp).resolve();root=base/"clips";root.mkdir()
            state=base/"state";state.mkdir();config=state/"local.json"
            config.write_text(json.dumps({"thumb_folders":[str(root)]}))
            with patch.multiple(tag,STATE=state,CONFIG=config),patch.object(sys,"argv",["tag","metadata","--limit","12"]),patch.object(extra_nfo,"scan",return_value={"created":0}) as scan:
                self.assertEqual(tag.main()["action"],"metadata")
                self.assertEqual(scan.call_args.args[0],root)
                self.assertEqual(scan.call_args.args[3],12)
                config.write_text(json.dumps({"thumb_folders":[str(root)],"skip":["nfo"]}))
                self.assertEqual(tag.main()["skipped"],"NFO kind is off")
