"""Health cards use live receipts and bounded GETs, never media operations."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

from PIL import Image
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tag" / "scripts"))
import health_card as card
import tag


class HealthCardTests(unittest.TestCase):
    def test_probes_fail_safely_and_do_not_expose_error(self):
        t = types.SimpleNamespace(manager_get=Mock(side_effect=OSError("private-token")))
        self.assertEqual(card.probe(t, "sonarr", True, True), {"state": "Unavailable"})
        t.manager_get.assert_called_once_with("sonarr", "/api/v3/queue?pageSize=1000", timeout=3)
        self.assertEqual(card.probe(t, "sonarr", False, False), {"state": "Not configured"})
        self.assertEqual(card.probe(t, "sonarr", True, False), {"state": "Key unavailable"})

    def test_known_counts_and_truncated_queue(self):
        t = types.SimpleNamespace(manager_get=Mock(return_value={"totalRecords": 3, "records": [
            {"trackedDownloadState":"importPending"}, {"trackedDownloadState":"importBlocked"},
            {"trackedDownloadState":"downloading"}]}))
        self.assertEqual(card.probe(t,"sonarr",True,True),
                         {"state":"Online","queue":3,"pending":2,"blocked":1})
        t.manager_get.return_value["totalRecords"]=1001
        self.assertEqual(card.probe(t,"sonarr",True,True),{"state":"Online","queue":1001})

    def test_sab_space_and_warning_count_separate(self):
        t = types.SimpleNamespace(sabnzbd_get=Mock(return_value={"queue":{
            "noofslots":"2","diskspace1":"38707.2","diskspace2":"38707.2","have_warnings":"2"}}),
            mend=tag.mend)
        result=card.probe(t,"sabnzbd",True,True)
        self.assertEqual(result,{"state":"Online","queue":2,"warnings":2,"free_gib":38707.2})
        t.sabnzbd_get.assert_called_once_with("queue",limit=1,timeout=3)

    def test_render_active_and_missing_data(self):
        p={"running":False,"listener":{"running":True},
           "markers_behind":{"running":True,"total":951,"done":950,"created":452,
               "episodes":{"need_markers":1330,"done":1083,"estimate_minutes":236}},
           "photos":{"stage":"finished","done":4172,"created":0},
           "metadata":[{"total":3,"existing":2,"created":1}]}
        m={key:{"state":"Online","queue":0} for key in ("sonarr","radarr","sabnzbd")}
        q={"queued":16,"retrying":0,"waiting":0,"deferred":0}
        self.assertEqual(card.headline(p,m,q),("Processing",card.BLUE))
        self.assertIsNone(card.ratio(None,9))
        self.assertIsNone(card.ratio(0,0))
        self.assertEqual(card.render(p,m,q,{"upkeep":True}).width,1000)
        m["radarr"]={"state":"Unavailable"}
        self.assertEqual(card.headline(p,m,q),("Check connections",card.AMBER))
        self.assertEqual(card.render({},m,{},{}).width,1000)

    def test_launcher_uses_read_only_path_even_without_config(self):
        with tempfile.TemporaryDirectory(dir=tag.BASE/".runtime"/"tmp") as folder:
            directory=Path(folder)
            state=directory/"state"
            state.mkdir()
            out=directory/"status.png"
            config=state/"local.json"
            config.write_text("{}")
            env={**os.environ,"TAG_STATE_DIR":str(state)}
            response=subprocess.run([str(tag.BASE/"run"),"health-card","--output",str(out)],
                                    env=env,capture_output=True,text=True,check=True,timeout=10)
            self.assertEqual(json.loads(response.stdout)["action"],"health-card")
            with Image.open(out) as image:
                self.assertEqual(image.format,"PNG")
                self.assertEqual(image.width,1000)
                image.verify()
            self.assertEqual(config.read_text(),"{}")
            self.assertEqual(list(state.iterdir()),[config])
            bad=subprocess.run([str(tag.BASE/"run"),"health-card","--output",str(directory/"no.txt")],
                              env=env,capture_output=True,text=True,timeout=10)
            self.assertNotEqual(bad.returncode,0)
            self.assertFalse((directory/"no.txt").exists())


if __name__ == "__main__":
    unittest.main()
