import io
import json
import os
import shlex
import sqlite3
import time
import types
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from xml.etree import ElementTree as ET
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"tag"/"scripts"))
import tag
from PIL import Image

class Fixture(unittest.TestCase):
    def setUp(self):
        base=tag.BASE
        tmp=base.parents[1]/"tmp" if base.name=="tag-skill" and base.parent.name=="projects" and (base.parents[1]/"tmp").exists() else None
        self.tmp=tempfile.TemporaryDirectory(dir=tmp)
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name).resolve()
        self.movies=self.root/"movies"
        self.tv=self.root/"series"
        self.title=self.movies/"Test (2000)"
        self.title.mkdir(parents=True)
        self.season=self.tv/"Example"/"Season 1"
        self.season.mkdir(parents=True)
        self.video=self.title/"Film.mkv"
        self.video.write_bytes(b"fixture")
        os.utime(self.video,(1,1))
        self.roots={"movie":str(self.movies),"tv":str(self.tv)}
        state=self.root/"state"
        state.mkdir()
        pp=patch.multiple(tag,STATE=state,CONFIG=state/"local.json")
        pp.start()
        self.addCleanup(pp.stop)

    def cli(self,*args):
        with patch.object(sys,"argv",["tag",*args]):
            return tag.main()

    def test_photo_index_increments_and_uses_media_sidecars(self):
        first=self.root/"phone"
        second=self.root/"camera"
        first.mkdir()
        second.mkdir()
        nested=first/"@creator"/"nested"
        nested.mkdir(parents=True)
        path=nested/"portrait.JPG"
        exif=Image.Exif()
        exif[274]=6
        Image.new("RGB",(1000,500),"orange").save(path,exif=exif)
        original=path.read_bytes()
        os.utime(path,(1,1))
        other=second/"other.png"
        Image.new("RGBA",(30,80),"red").save(other)
        os.utime(other,(1,1))
        (first/"outside").symlink_to(second,target_is_directory=True)
        (first/".ignored").mkdir()
        (first/".ignored"/"copy.jpg").write_bytes(original)
        for name in ("@eaDir", "@Recycle", "#recycle"):
            (first/name).mkdir()
            (first/name/"skip.jpg").write_bytes(original)
            os.utime(first/name/"skip.jpg",(1,1))
        fresh=first/"fresh.jpg"
        fresh.write_bytes(original)
        result=self.cli("photos","--folder",str(first),"--folder",str(second),"--save")
        self.assertEqual(result["summary"],dict(indexed=3,created=2,existing=0,deferred=1,issues=0))
        adjacent=nested/".portrait.JPG.jpg"
        with Image.open(adjacent) as image:
            self.assertEqual(image.format,"JPEG")
            self.assertEqual(image.size,(480,960))
            self.assertFalse(image.getexif())
        stamp=adjacent.stat().st_mtime_ns
        self.assertEqual(path.read_bytes(),original)
        self.assertEqual(self.cli("settings")["photo_folders"],[str(first),str(second)])
        result=self.cli("photos")
        self.assertEqual(result["summary"]["existing"],2)
        self.assertEqual(result["summary"]["created"],0)
        self.assertEqual(adjacent.stat().st_mtime_ns,stamp)
        other.unlink()
        self.cli("photos")
        with sqlite3.connect(result["catalog"]) as db:
            self.assertEqual(db.execute("SELECT path, thumbnail, status FROM photos ORDER BY path").fetchall(),
                             [("@creator/nested/portrait.JPG","@creator/nested/.portrait.JPG.jpg","ready"),("fresh.jpg",None,"deferred")])
        self.assertTrue((second/".other.png.jpg").exists())  # never remove a sidecar

    def test_photos_ask_about_each_file_only_once_a_day(self):
        folder=self.root/"pictures"
        folder.mkdir()
        path=folder/"a.png"
        Image.new("RGB",(100,100),"green").save(path)
        os.utime(path,(1,1))
        catalog=self.cli("photos","--folder",str(folder))["catalog"]
        def row():
            with sqlite3.connect(catalog) as db:
                return db.execute("SELECT mtime_ns,status FROM photos").fetchall()
        os.utime(path,(5,5))
        self.assertEqual(self.cli("photos","--folder",str(folder))["summary"]["existing"],1)
        self.assertEqual(row(),[(10**9,"ready")])  # answered from the catalog
        with sqlite3.connect(catalog) as db:
            db.execute("UPDATE full_checks SET at=at-90000")
        self.cli("photos","--folder",str(folder))
        self.assertEqual(row(),[(5*10**9,"ready")])  # the daily look at every file
        (folder/".a.png.jpg").unlink()
        new=folder/"b.png"
        Image.new("RGB",(100,100),"blue").save(new)
        os.utime(new,(1,1))
        self.assertEqual(self.cli("photos","--folder",str(folder))["summary"]["created"],2)  # never waits for the daily look

    def test_photos_never_overwrite_unusable_sidecar_or_follow_links(self):
        folder=self.root/"pictures"
        folder.mkdir()
        path=folder/"a.png"
        Image.new("RGB",(100,100),"green").save(path)
        os.utime(path,(1,1))
        sidecar=folder/".a.png.jpg"
        sidecar.symlink_to(self.video)
        outcome=self.cli("photos","--folder",str(folder))
        self.assertEqual(outcome["summary"]["created"],0)
        self.assertEqual(outcome["summary"]["issues"],1)
        self.assertTrue(sidecar.is_symlink())
        self.assertEqual(self.video.read_bytes(),b"fixture")

    def test_setup(self):
        self.assertTrue(self.cli()["setup_required"])
        self.cli("configure","--movies",str(self.movies),"--default","audit")
        self.assertEqual(self.cli()["summary"]["movie"],1)
        out=self.cli("audit","--tv",str(self.tv))
        self.assertEqual(out["summary"]["movie"],0)
        self.assertEqual(self.cli()["roots"],{"movie":str(self.movies)})
        self.assertEqual(list(self.title.iterdir()),[self.video])

    def test_paths(self):
        (self.movies/"linked").symlink_to(self.tv)
        for roots in [{"tv":str(self.movies/"linked")},{"tv":str(self.root/"missing")},
                      {"movie":str(self.movies),"tv":str(self.title)}]:
            with self.assertRaises(ValueError):
                tag.check_roots(roots)
        out=tag.execute({"movie":str(self.movies)},"audit")
        self.assertEqual(len(out["titles"]),1)
        self.assertEqual(len(out["titles"][0]["missing"]),4)

    @unittest.skipUnless(sys.platform=="darwin","macOS exclusive rename")
    def test_no_hardlinks(self):
        with patch.object(os,"link",side_effect=PermissionError(1,"Unsupported")):
            fd=os.open(self.title,os.O_RDONLY)
            try:
                tmp=self.title/"tmp"
                tmp.write_bytes(b"new")
                tag.e.publish_new("tmp","a",fd)
                tmp.write_bytes(b"other")
                with self.assertRaises(FileExistsError):
                    tag.e.publish_new("tmp","a",fd)
                self.assertEqual((self.title/"a").read_bytes(),b"new")
            finally:
                os.close(fd)

    @unittest.skipUnless(sys.platform=="darwin","macOS SMB fallback")
    def test_smb_exclusive(self):
        import errno
        with patch.object(os,"link",side_effect=OSError(errno.ENOTSUP,"SMB")), \
                patch("ctypes.CDLL") as libc, patch("ctypes.get_errno",return_value=errno.ENOTSUP):
            libc.return_value.renameatx_np.return_value=-1
            fd=os.open(self.title,os.O_RDONLY)
            try:
                tmp=self.title/"tmp"
                tmp.write_bytes(b"new")
                tag.e.publish_new("tmp","a",fd)
                tmp.write_bytes(b"other")
                with self.assertRaises(FileExistsError):
                    tag.e.publish_new("tmp","a",fd)
                self.assertEqual((self.title/"a").read_bytes(),b"new")
            finally:
                os.close(fd)

    def test_target(self):
        for target in ("", " ", "relative", "short-id"):
            with self.assertRaises(ValueError):
                tag.execute(self.roots,"fill",target)
        result=tag.execute(self.roots,"audit",str(self.title))
        self.assertEqual(len(result["titles"]),1)

    def test_logo(self):
        png=self.root/"new.png"
        im=Image.new("RGBA",(520,300))
        im.paste("white",(50,100,470,200))
        im.save(png)
        args=("install-logo","--movies",str(self.movies),"--target",str(self.title),"--source",str(png))
        self.assertEqual(self.cli(*args)["summary"]["created"],1)
        self.assertEqual(self.cli(*args)["titles"][0]["logo"],"preserved")
        tag.validate(self.title/"clearlogo.png")
        Image.new("RGB",(40,40)).save(png)
        with self.assertRaises(ValueError):
            tag.logo_bytes(png.read_bytes())

    def test_logo_lettering(self):
        import visual as v
        if not v.reader():
            self.skipTest("OCR not installed")
        from PIL import ImageDraw, ImageFont
        def png(text):
            im=Image.new("RGBA",(800,310))
            ImageDraw.Draw(im).text((400,155),text,fill="white",font=ImageFont.load_default(size=64),anchor="mm")
            buf=io.BytesIO()
            im.save(buf,"PNG")
            return buf.getvalue()
        self.assertEqual(v.logo_verdict(png("SEVEN SISTERS"),"Test (2000)")[0],"mismatch")
        self.assertEqual(v.logo_verdict(png("TEST"),"Test (2000)")[0],"match")
        self.assertEqual(v.logo_verdict(png("Mork and Mindy"),"Mork & Mindy")[0],"match")
        self.assertEqual(v.logo_verdict(png("XQ"),"Test (2000)")[0],"unknown")
        (self.title/"movie.nfo").write_text("<movie><title>Test</title><uniqueid type=\"tmdb\">1</uniqueid></movie>")
        wrong,right=png("SEVEN SISTERS"),png("TEST")
        art=[dict(url="https://assets.fanart.tv/fanart/a.png",lang="en"),dict(url="https://assets.fanart.tv/fanart/b.png",lang="en")]
        with patch.object(tag.e.Services,"artwork",return_value=art), \
             patch.object(tag.e.Services,"download",side_effect=lambda url:wrong if url.endswith("a.png") else right), \
             patch.object(tag.e.Services,"tmdb_images",return_value={}):
            row=tag.execute({"movie":str(self.movies)},"logos")["titles"][0]
        self.assertEqual(row["logo"],"fanart.tv",row)
        self.assertEqual(row["logo_rejected"][0]["read"],"SEVEN SISTERS",row)
        self.assertEqual(v.logo_verdict((self.title/"clearlogo.png").read_bytes(),"Test")[0],"match")

    def test_fanart(self):
        branded=dict(id="es",lang="es",width=2880,height=1620,likes=50)
        clean=dict(id="clean",lang="",width=1920,height=1080,likes=0)
        self.assertEqual(tag.e.sort_fanart([branded,clean]),[clean])
        self.assertEqual(tag.e.sort_fanart([branded]),[])
        self.assertEqual(len(tag.e.sort_art([branded,clean],"poster")),2)

    def test_new_nfo_timestamp(self):
        app=tag.Library(root=self.movies,tv_root=False,data_dir=tag.STATE,auto_fetch=False)
        self.addCleanup(app.close)
        app.created={}
        app.resolved={}
        app.enrich=False
        app.scan()
        m=app._all()[0]
        with patch.object(app,"nfo_lookup",return_value={"fields":{"title":"Test","year":"2000"}}):
            self.assertTrue(app.auto_nfo(m["id"],"title"))
        p=self.title/"movie.nfo"
        args=(self.movies,self.title.name,p.name,"movie")
        opened=app.details_open(*args,0)
        os.utime(p,(123,123))
        self.assertTrue(app.details_write(m,*args,opened,{"plot":"Verified"},"test",0))
        self.assertIn("Verified",p.read_text())
        p.write_text("<movie><title>Personal edit</title></movie>")
        self.assertIsNone(app.details_open(*args,10000000))

    def test_ambiguity(self):
        self.assertIsNone(tag.e.select_match(dict(title="Test"),[dict(title="Test",popularity=p) for p in [1,100]]))

    def test_same_name_by_seasons(self):
        video=self.season.parent/"Season 72"/"Example S72E01.mkv"
        video.parent.mkdir()
        video.write_bytes(b"fixture")
        os.utime(video,(1,1))
        both=[dict(tvdb_id=1,title="Example",year=1990),dict(tvdb_id=2,title="Example",year=2024)]
        series=lambda n:{"seasons":[{"number":k,"type":{"type":"official"}} for k in range(1,73 if n==1 else 3)]}
        with tag.contextlib.closing(tag.Library(root=self.movies,tv_root=self.tv,data_dir=tag.STATE,auto_fetch=False)) as app, \
             patch.object(tag.e.Services,"matches",return_value=both), \
             patch.object(tag.e.Services,"tvdb_series",side_effect=series):
            app.resolved={}
            app.scan()
            m=[x for x in app._all() if x.get("media_type")=="tv"][0]
            self.assertEqual(app.resolve(m),(1,"seasons"))
            app.resolved={}
            video.rename(self.season/"Example S01E01.mkv")
            video.parent.rmdir()
            with self.assertRaises(tag.e.TagError):
                app.resolve(m)

    def test_search_shorter_title(self):
        asked=[]
        def tvdb(self_,path):
            asked.append(path)
            return [] if "for+You" in path or path.endswith("for&type=series") else [dict(tvdb_id=7,name="Have I Got News for You",year=1990),dict(tvdb_id=8,name="Have I Got News for You (US)",year=2024)]
        s=tag.services()
        m=dict(title="Have I Got News for You",media_type="tv",year=None)
        with patch.object(tag.e.Services,"tvdb",tvdb), patch.object(tag.e.Services,"tvdb_key",new="k"):
            self.assertEqual(tag.e.select_match(m,s.provider_matches(m))["tvdb_id"],7,asked)
        self.assertEqual(len(asked),3,asked)

    def test_banner_lettering(self):
        import visual as v
        if not v.reader():
            self.skipTest("OCR not installed")
        from PIL import ImageDraw, ImageFont
        def jpg(text):
            im=Image.new("RGB",(758,140))
            ImageDraw.Draw(im).text((379,70),text,fill="white",font=ImageFont.load_default(size=44),anchor="mm")
            buf=io.BytesIO()
            im.save(buf,"JPEG")
            return buf.getvalue()
        self.assertEqual(v.banner_rank(jpg("EXAMPLE"),"Example")[0],0)
        self.assertEqual(v.banner_rank(jpg("A BIT MORE EXAMPLE"),"Example")[0],1)
        self.assertEqual(v.banner_rank(jpg("SEVEN SISTERS"),"Example")[0],2)
        video=self.season/"Example S01E01.mkv"
        video.write_bytes(b"fixture")
        os.utime(video,(1,1))
        pictures={"a":jpg("SEVEN SISTERS"),"b":jpg("A BIT MORE EXAMPLE"),"c":jpg("EXAMPLE")}
        with tag.contextlib.closing(tag.Library(root=self.movies,tv_root=self.tv,data_dir=tag.STATE,auto_fetch=False)) as app, \
             patch.object(tag.e.App,"art_options",return_value={"candidates":[dict(url=k) for k in "abc"],"sources":{}}), \
             patch.object(tag.e.Services,"download_fanart",side_effect=lambda url:pictures[url]):
            app.resolved={}
            app.art_rejected={}
            app.scan()
            m=[x for x in app._all() if x.get("media_type")=="tv"][0]
            self.assertIs(app.auto_art(m["id"],"banner"),True)
            self.assertEqual(app.art_rejected[m["id"]][0]["read"],"SEVEN SISTERS")
        self.assertEqual(v.banner_rank((self.season.parent/"banner.jpg").read_bytes(),"Example")[0],0)

    def test_kinds_turned_off_are_not_filled_or_reported(self):
        video=self.season/"Example S01E01.mkv"
        video.write_bytes(b"fixture")
        os.utime(video,(1,1))
        def run(skip):
            asked=[]
            with tag.contextlib.closing(tag.Library(root=self.movies,tv_root=self.tv,data_dir=tag.STATE,auto_fetch=False)) as app, \
                 patch.object(tag.Library,"auto_art",side_effect=lambda *a,**k:asked.append(a[1]) or True), \
                 patch.object(tag.e.App,"auto_nfo",side_effect=lambda *a,**k:asked.append("nfo") or True):
                app.skip=frozenset(skip)
                app.scan()
                m=[x for x in app._all() if x.get("media_type")=="tv"][0]
                app.fill(m)
                names=sorted(str(p.relative_to(self.season.parent)) for p in tag.inventory(app,m)[1])
            return set(asked),names
        asked,names=run(())
        self.assertEqual(asked,{"nfo","poster","fanart","banner","season-poster","season-banner","thumb"})
        self.assertIn("banner.jpg",names)
        self.assertIn("season01-banner.jpg",names)
        asked,names=run(("banner","poster","season-poster"))
        self.assertEqual(asked,{"nfo","fanart","thumb"})
        self.assertEqual(names,["Season 1/Example S01E01-thumb.jpg","Season 1/Example S01E01.edl","Season 1/Example S01E01.nfo",
                                "clearlogo.png","fanart.jpg","tvshow.nfo"])
        asked,names=run(tag.FILL_KINDS)
        self.assertEqual((asked,names),(set(),[]))

    def test_kinds_setting(self):
        self.assertTrue(all(row["fill"] for row in self.cli("kinds")["kinds"].values() if not row.get("optional")))
        shown=self.cli("kinds","--off","banner","--off","poster")["kinds"]
        self.assertEqual([k for k,row in shown.items() if not row["fill"] and not row.get("optional")],["poster","banner"])
        self.cli("configure","--movies",str(self.movies),"--default","audit")
        self.assertEqual(json.loads(tag.CONFIG.read_text())["skip"],["poster","banner"])
        os.utime(self.title,(1,1))
        self.assertEqual(self.cli("audit")["titles"][0]["missing"],["fanart.jpg","clearlogo.png","movie.nfo"])
        self.assertEqual(self.cli("audit")["titles"][0].get("unchanged"),True)
        self.cli("kinds","--on","poster")
        row=self.cli("audit")["titles"][0]
        self.assertEqual((row["missing"],row.get("unchanged")),(["poster.jpg","fanart.jpg","clearlogo.png","movie.nfo"],None))

    def test_listener_fills_first_and_marks_later(self):
        import listen
        now=[1000.0]
        ran,events=[],[]
        class Later:
            result=None
            def start(self,folder): events.append(("start",folder))
            def poll(self): return self.result
            def stop(self): events.append(("stop",))
        later=Later()
        shows=[str(self.tv/name) for name in ("Example","Other")]
        (self.tv/"Other").mkdir()
        worker=listen.Listener(tag.STATE,lambda:self.roots,lambda folder:ran.append(folder) or ("done","2 files made"),lambda since:[],
                               clock=lambda:now[0],later=later,busy=lambda:busy[0])
        busy=[False]
        worker.step()
        worker.add(shows[0]); worker.add(str(self.title))
        now[0]+=listen.SETTLE+1
        worker.step(); worker.step()
        self.assertEqual(sorted(ran),sorted([shows[0],str(self.title)]))            # details for both straight away
        self.assertEqual(list(worker.data["queue"]),[listen.MARKERS+shows[0]])       # a film has no markers
        self.assertIsNone(worker.step())
        self.assertEqual(events,[("start",shows[0])])
        worker.add(shows[1],delay=0)                                                 # an import arrives while markers are made
        self.assertEqual(worker.step(),(shows[1],"done"))
        self.assertEqual((events[-1],ran[-1]),(("start",shows[0]),shows[1]))         # another show: the markers carry on
        self.assertIsNone(worker.step())
        busy[0]=True                                                                 # someone starts a run (trailers, a full run)
        self.assertIsNone(worker.step())
        self.assertEqual((events[-1],worker.marking),(("stop",),None))               # markers stand back at once
        self.assertIsNone(worker.step())
        self.assertEqual(events[-1],("stop",))                                       # and do not start again while it works
        self.assertIn(listen.MARKERS+shows[0],worker.data["queue"])
        busy[0]=False
        self.assertIsNone(worker.step())
        self.assertEqual(events[-1],("start",shows[0]))                              # afterwards they carry on
        later.result=("done","3 files made")
        worker.step()
        self.assertEqual((events[-1],list(worker.data["queue"])),(("start",shows[1]),[listen.MARKERS+shows[1]]))
        worker.step()
        self.assertEqual(worker.data["queue"],{})
        self.assertIn("markers done: "+shows[0]+" (3 files made)",worker.data["log"][-2])

    def test_import_is_retried_when_a_service_is_away(self):
        import listen
        launcher=self.root/"fake-run"
        launcher.write_text("#!/bin/sh\necho '{\"titles\":[{\"created\":[],\"issues\":[\"Could not reach the artwork service (example.org: timed out). Tag will retry later.\"]}]}'\n")
        launcher.chmod(0o755)
        outcome,detail=listen.run_tag(launcher)(str(self.title))
        self.assertEqual(outcome,"later")
        self.assertIn("example.org",detail)

    def test_transient_import_survives_retry_limit_and_listener_restart(self):
        import listen
        now=[100000.0]
        answers=["later"]
        folder=str(self.title)
        notifications=[]
        def run(_):
            return (answers[0], "No route to host. Tag will retry later." if answers[0]=="later" else "1 files made")
        def worker():
            return listen.Listener(tag.STATE,lambda:self.roots,run,lambda since:[],clock=lambda:now[0],
                                   shares=lambda:{},notify=lambda text:notifications.append(text) or True)
        first=worker()
        first.add(folder,delay=0)
        for i in range(listen.TRIES+5):
            self.assertEqual(first.step(),(folder,"later"))
            self.assertIn(folder,first.data["queue"])
            self.assertNotIn(folder,first.data["handled"])
            now[0]+=listen.RETRY+1
        self.assertEqual(sum("keep retrying" in n for n in notifications),1)
        second=worker()
        self.assertIn(folder,second.data["queue"])
        answers[0]="done"
        self.assertEqual(second.step(),(folder,"done"))
        self.assertNotIn(folder,second.data["queue"])
        self.assertIn(folder,second.data["handled"])

    def test_manager_outage_retries_without_advancing_watermark(self):
        import listen
        now=[10000.0]
        attempts=[]; care=[]; fail=[True]
        def imports(since):
            attempts.append(since)
            if fail[0]:raise OSError("No route to host")
            return []
        worker=listen.Listener(tag.STATE,lambda:self.roots,lambda folder:("done",""),imports,
            clock=lambda:now[0],shares=lambda:{},heal=lambda:care.append(now[0]) or [])
        worker.data["seen"]=5000
        worker.step()
        self.assertEqual(worker.data["seen"],5000)
        now[0]+=listen.RETRY+1
        worker.tick=now[0]-5
        worker.step()
        self.assertEqual(attempts,[4940,4940])
        self.assertEqual(len(care),1)
        fail[0]=False
        now[0]+=listen.RETRY+1
        worker.tick=now[0]-5
        worker.step()
        self.assertEqual(len(attempts),3)
        self.assertEqual(worker.data["seen"],now[0])
        self.assertEqual(worker.data["managers_away"],0)
        self.assertEqual(len(care),2)

    def test_failed_alert_delivery_retries_without_six_hour_suppression(self):
        import listen
        now=[100000.0]; calls=[]; results=[False,True]
        worker=listen.Listener(tag.STATE,lambda:self.roots,lambda folder:("done",""),lambda since:[],
            clock=lambda:now[0],notify=lambda text:calls.append(text) or results.pop(0),shares=lambda:{})
        worker.alert("nas","Unavailable")
        self.assertNotIn("nas",worker.data["alerts"])
        worker.alert("nas","Unavailable")
        self.assertEqual(len(calls),1)
        now[0]+=listen.RETRY+1
        worker.alert("nas","Unavailable")
        self.assertEqual(len(calls),2)
        self.assertIn("nas",worker.data["alerts"])
        now[0]+=listen.RETRY+1
        worker.alert("nas","Unavailable")
        self.assertEqual(len(calls),2)

    def test_sustained_manager_upkeep_error_alerts_and_resets(self):
        import listen
        now=[100000.0]; sent=[]; result=[{"sonarr":{"problem":"Connection timed out"},"radarr":{"health":[]}}]
        worker=listen.Listener(tag.STATE,lambda:self.roots,lambda folder:("done",""),lambda since:[],
            clock=lambda:now[0],notify=lambda text:sent.append(text) or True,
            upkeep=lambda:result[0],shares=lambda:{})
        for _ in range(listen.TRIES):
            worker.look_after()
            now[0]+=listen.RETRY+1
        self.assertEqual(sum("Sonarr check has a sustained problem" in x for x in sent),1)
        worker.look_after()
        self.assertEqual(len(sent),1)
        result[0]={"sonarr":{"health":[]},"radarr":{"health":[]}}
        worker.look_after()
        self.assertNotIn("sonarr-check",worker.data["health_checks"])
        result[0]={"sonarr":{"problem":"Connection timed out"},"radarr":{"health":[]}}
        for _ in range(listen.TRIES):
            worker.look_after();now[0]+=listen.RETRY+1
        self.assertEqual(len(sent),2)

    def test_restricted_inbox_leave_defers_notification_to_listener(self):
        import listen,inbox
        now=[time.time()]
        folder=str(self.title)
        inbox.rows(tag.STATE,[{"path":folder,"logo":"needs artwork","created":[]}])
        item_id=inbox.key("logo",folder)
        tag.CONFIG.write_text(json.dumps({"auto":{"notify":"example transport"}}))
        with patch.dict(os.environ,{"TAG_INBOX_DEFER_NOTIFY":"1"}),patch.object(tag.care,"alert") as direct:
            result=self.cli("inbox","--leave",item_id,"--why","Review needed")
            self.assertEqual(len(result["for_the_person"]),1)
            direct.assert_not_called()
        pending=inbox.pending_notifications(tag.STATE)
        self.assertEqual(len(pending),1)
        sent=[]
        worker=listen.Listener(tag.STATE,lambda:self.roots,lambda folder:("done",""),lambda since:[],
            clock=lambda:now[0],settings=lambda:{"notify":"existing command"},notify=lambda text:sent.append(text) or True,
            shares=lambda:{})
        worker.notify_deferred()
        self.assertEqual(len(sent),1)
        self.assertIn("Open Tag inbox",sent[0])
        self.assertNotIn("Review needed",sent[0])
        self.assertEqual(inbox.pending_notifications(tag.STATE),[])
        worker.notify_deferred()
        self.assertEqual(len(sent),1)

    def test_service_request_tries_again(self):
        import engine,urllib.error
        calls=[]
        class Web(engine.Services):
            def __init__(self): self.stop_event=None
            def pause(self,seconds): pass
            def fetch(self,opener,request,limit):
                calls.append(1)
                if len(calls)<3: raise urllib.error.URLError("timed out")
                return b"ok"
        self.assertEqual(Web().request("https://example.org/a"),b"ok")
        class Down(Web):
            def fetch(self,opener,request,limit): raise urllib.error.URLError("timed out")
        with self.assertRaises(engine.TagError) as caught: Down().request("https://example.org/a")
        self.assertIn("example.org: timed out",str(caught.exception))

    def test_release_notes_are_not_details(self):
        notes=self.title/"Film.nfo"
        notes.write_text("Title: Test (2000)\n\nGeneral\nFormat : Matroska\n")
        self.cli("configure","--movies",str(self.movies),"--default","audit")
        self.assertIn("movie.nfo",self.cli("audit")["titles"][0]["missing"])
        notes.write_text("<movie><title>Test</title></movie>")
        os.utime(self.title,(2,2))
        missing=self.cli("audit")["titles"][0]["missing"]
        self.assertFalse([name for name in missing if name.endswith(".nfo")])

    def test_progress_report(self):
        self.assertFalse(tag.progress_report()["running"])
        tag.execute({"movie":str(self.movies)},"audit")
        report=tag.progress_report()
        self.assertEqual((report["stage"],report["done"],report["total"],report["running"]),("finished",1,1,False),report)
        self.assertEqual(report["percent"],100.0)
        self.assertNotIn("pid",report)
        note=tag.Progress("fill",{"movie":str(self.movies)},None)
        note.write(force=True,stage="working",total=3)
        note.title({"path":str(self.title),"created":["poster.jpg"],"issues":[]})
        report=tag.progress_report()
        self.assertEqual((report["stage"],report["done"],report["created"]),("stopped before finishing",1,1),report)
        self.assertEqual(Path(report["created_list"]).read_text(),str(self.title/"poster.jpg")+"\n")

    def test_thumbs(self):
        if not all(tag.shutil.which(t) for t in ("ffmpeg","ffprobe")):
            self.skipTest("ffmpeg not installed")
        clips=Path(self.movies).parent/"clips"
        (clips/"@creator"/"sub").mkdir(parents=True)
        (clips/"@eaDir").mkdir()
        (clips/"@Recycle").mkdir()
        (clips/".hidden").mkdir()
        (clips/"#recycle").mkdir()
        def video(path,size):
            # two seconds of black, then a test picture
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i",f"color=black:s={size}:d=2:r=10","-f","lavfi","-i",f"testsrc2=s={size}:d=18:r=10",
                            "-filter_complex","[0][1]concat=n=2","-g","10","-pix_fmt","yuv420p",str(path)],check=True)
            os.utime(path,(1000,1000))
        video(clips/"wide.mp4","640x360")
        video(clips/"@creator"/"sub"/"tall.mp4","360x640")
        # a vertical clip stored in a wide frame with non-square pixels
        subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=s=540x360:d=10:r=10","-vf","setsar=3/8","-g","10","-pix_fmt","yuv420p",
                        str(clips/"squeezed.mp4")],check=True)
        os.utime(clips/"squeezed.mp4",(1000,1000))
        frame=tag.thumb_frame(clips/"squeezed.mp4",1)
        self.assertLess(abs(frame.width/frame.height-9/16),0.02,frame.size)
        (clips/"squeezed.mp4").unlink()
        for skipped in (clips/".hidden"/"a.mp4",clips/"#recycle"/"b.mp4",clips/"@eaDir"/"c.mp4",clips/"@Recycle"/"d.mp4",clips/"._wide.mp4"):
            skipped.write_bytes(b"x")
            os.utime(skipped,(1000,1000))
        (clips/"new.mp4").write_bytes(b"still copying")
        (clips/"broken.mp4").write_bytes(b"not a video")
        os.utime(clips/"broken.mp4",(1000,1000))
        report=tag.thumbs([str(clips)])
        self.assertEqual(report["summary"]["created"],2,report)
        self.assertEqual([Path(x[0]).name for x in report["failed"]],["broken.mp4"],report)
        self.assertEqual(report["folders"][0]["too_new"],1,report)
        for picture in (clips/".wide.mp4.jpg",clips/"@creator"/"sub"/".tall.mp4.jpg"):
            with Image.open(picture) as im:
                self.assertEqual((im.size,im.format),((960,540),"JPEG"))
                self.assertGreater(sum(im.convert("L").resize((16,9)).tobytes())/144,24)  # not the black opening
            self.assertLessEqual(picture.stat().st_size,tag.THUMB_LIMIT)
        self.assertEqual(sorted(p.name for p in clips.rglob("*.jpg")),[".tall.mp4.jpg",".wide.mp4.jpg"])
        self.assertFalse(list(clips.rglob("*.tmp")))
        kept=(clips/".wide.mp4.jpg").read_bytes()
        again=tag.thumbs([str(clips)])
        self.assertEqual((again["summary"]["created"],again["summary"]["already"]),(0,2),again)
        self.assertEqual((clips/".wide.mp4.jpg").read_bytes(),kept)
        self.assertEqual(tag.progress_report("-thumbs")["stage"],"finished")

    def test_thumb_catalog_update_even_with_existing_artwork(self):
        first=self.root/"clips"
        second=self.root/"downloads"
        first.mkdir()
        second.mkdir()
        tag.CONFIG.write_text(json.dumps({"auto":{"after_run":"/bin/echo refresh"}}))
        def add(root,name,old=True,art=True):
            video=root/name
            video.write_bytes(b"fixture")
            if old:
                os.utime(video,(1,1))
            if art:
                (root/tag.thumb_name(name)).write_bytes(b"picture")
            return video
        add(first,"first.mp4")
        with patch.object(tag.care,"after_run",return_value=True) as hook:
            out=tag.thumbs([str(first),str(second)])
            self.assertEqual(out["summary"]["new_videos"],1)
            hook.assert_called_once_with("/bin/echo refresh",str(first))
            hook.reset_mock()
            self.assertEqual(tag.thumbs([str(first),str(second)])["summary"]["new_videos"],0)
            hook.assert_not_called()
            fresh=add(second,"new.mp4",old=False)
            self.assertEqual(tag.thumbs([str(first),str(second)])["summary"]["new_videos"],0)
            hook.assert_not_called()
            os.utime(fresh,(1,1))
            out=tag.thumbs([str(first),str(second)])
            self.assertEqual(out["summary"]["created"],0)
            self.assertEqual(out["summary"]["new_videos"],1)
            hook.assert_called_once_with("/bin/echo refresh",str(second))
            hook.reset_mock()
            add(first,"broken.mp4",art=False)
            with patch.object(tag,"thumb_bytes",side_effect=ValueError("fixture failure")):
                out=tag.thumbs([str(first),str(second)])
            self.assertEqual(out["summary"]["issues"],1)
            self.assertEqual(out["summary"]["new_videos"],1)
            hook.assert_called_once_with("/bin/echo refresh",str(first))

    def test_bare_run_also_makes_saved_thumbs(self):
        clips=Path(self.movies).parent/"clips"
        clips.mkdir()
        tag.CONFIG.write_text(json.dumps({"roots":{"movie":str(self.movies)},"default":"audit","thumb_folders":[str(clips)]}))
        made={"action":"thumbs"}
        with patch.object(sys,"argv",["tag"]), patch.object(tag,"thumbs",return_value=made) as run:
            self.assertIs(tag.main()["thumbs"],made)
            run.assert_called_once_with([str(clips)])
        with patch.object(sys,"argv",["tag","audit"]), patch.object(tag,"thumbs") as run:
            self.assertNotIn("thumbs",tag.main())
            run.assert_not_called()

    def test_complete_does_markers_last(self):
        video=self.season/"Example S01E01.mkv"
        video.write_bytes(b"fixture")
        os.utime(video,(1,1))
        roots={"movie":str(self.movies),"tv":str(self.tv)}
        order=[]
        def fake(app,m,step,source):
            order.append((step,m["media_type"]))
            return {"id":m["id"],"path":str(app.item_root(m)/m["folder"]),"type":m["media_type"],"issues":[step+" note"],"seasons":0,"videos":1,
                    "missing":[],"created":[step+".file"],"seconds":1.0}
        with patch.object(tag,"process",side_effect=fake):
            report=tag.execute(roots,"complete",between=lambda report:order.append(("thumbs",None)))
        self.assertEqual([x[0] for x in order],["fill","fill","thumbs","markers","markers"],order)
        self.assertEqual(len(report["titles"]),2)
        self.assertEqual(report["titles"][0]["created"],["fill.file","markers.file"])
        self.assertEqual(report["titles"][0]["issues"],["fill note","markers note"])
        self.assertEqual(report["summary"]["created"],4)
        order.clear()
        with patch.object(tag,"process",side_effect=fake):
            tag.execute(roots,"fill",between=lambda report:order.append(("thumbs",None)))
        self.assertEqual([x[0] for x in order],["fill","fill","thumbs"])

    def test_stop_request_ends_before_next_title(self):
        video=self.season/"Example S01E01.mkv"
        video.write_bytes(b"fixture")
        os.utime(video,(1,1))
        roots={"movie":str(self.movies),"tv":str(self.tv)}
        tag.execute(roots,"audit")
        kept=json.loads(next(tag.STATE.glob("*/checked.json")).read_text())
        calls=[]
        def fake(app,m,step,source):
            calls.append(m["folder"])
            (tag.STATE/"stop-request").write_text("now")
            return {"id":m["id"],"path":str(app.item_root(m)/m["folder"]),"type":m["media_type"],"issues":[],"seasons":0,"videos":1,
                    "missing":["x"],"created":[],"seconds":0.0}
        with patch.object(tag,"process",side_effect=fake):
            report=tag.execute(roots,"audit",full=True)
        self.assertEqual(len(calls),1)
        self.assertIn("stopped",report)
        self.assertEqual(json.loads(next(tag.STATE.glob("*/checked.json")).read_text()),kept)
        (tag.STATE/"stop-request").unlink()

    def test_remove_lists_first_and_only_takes_tags_files(self):
        show=self.season.parent
        video=self.season/"Example S01E01.mkv"
        video.write_bytes(b"video")
        movie_video=next(p for p in self.title.iterdir() if p.suffix==".mkv")
        ours={"banner":[show/"banner.jpg",show/"season01-banner.jpg",show/"season-specials-banner.jpg"],
              "fanart":[show/"fanart.jpg",self.title/"fanart.jpg"],
              "nfo":[show/"tvshow.nfo",self.title/"movie.nfo",video.with_suffix(".nfo")],
              "episode-thumb":[self.season/"Example S01E01-thumb.jpg"],
              "markers":[video.with_suffix(".edl")]}
        others=[show/"poster.jpg",show/"season01-poster.jpg",show/"clearlogo.png",show/"holiday.jpg",show/"notes.nfo",
                self.season/"banner.jpg",self.season/"other-thumb.jpg",self.title/"banner.jpg",show/".banner.jpg"]
        for path in [x for group in ours.values() for x in group]+others:
            path.write_bytes(b"x"*10)
        roots={"movie":str(self.movies),"tv":str(self.tv)}
        every=sorted(p for root in (self.movies,self.tv) for p in Path(root).rglob("*") if p.is_file())
        listed=tag.remove(roots,["banner","fanart"])
        self.assertEqual((listed["found"],listed["removed"],listed["confirmed"]),(5,0,False),listed)
        self.assertEqual(listed["kinds"]["banner"]["files"],3)
        self.assertEqual(sorted(p for root in (self.movies,self.tv) for p in Path(root).rglob("*") if p.is_file()),every)
        done=tag.remove(roots,["banner","fanart"],confirm=True)
        self.assertEqual((done["removed"],done["failed"]),(5,[]),done)
        self.assertEqual(sorted(Path(done["removed_list"]).read_text().split("\n")[:-1]),sorted(str(p) for p in ours["banner"]+ours["fanart"]))
        gone=set(ours["banner"]+ours["fanart"])
        self.assertEqual(sorted(p for root in (self.movies,self.tv) for p in Path(root).rglob("*") if p.is_file()),[p for p in every if p not in gone])
        only=tag.remove(roots,["nfo","episode-thumb","markers"],target=str(show),confirm=True)
        self.assertEqual(only["removed"],4,only)
        self.assertTrue((self.title/"movie.nfo").exists())
        for path in others+[video,movie_video]:
            self.assertTrue(path.exists(),path)
        with self.assertRaises(ValueError):
            tag.remove(roots,["videos"])

    def test_remove_video_thumbs(self):
        clips=Path(self.movies).parent/"clips"
        clips.mkdir()
        for name in ("a.mp4",".a.mp4.jpg",".b.mp4.jpg",".notes.jpg","cover.jpg"):
            (clips/name).write_bytes(b"x")
        for folder in (clips/"@creator",clips/"@eaDir"):
            folder.mkdir()
            (folder/"nested.mp4").write_bytes(b"x")
            (folder/".nested.mp4.jpg").write_bytes(b"x")
        preview=tag.remove({},["video-thumb"],folders=[str(clips)])
        self.assertEqual(preview["found"],2)
        report=tag.remove({},["video-thumb"],folders=[str(clips)],confirm=True)
        self.assertEqual(report["removed"],2,report)
        self.assertEqual(sorted(p.name for p in clips.iterdir() if p.is_file()),[".b.mp4.jpg",".notes.jpg","a.mp4","cover.jpg"])
        self.assertFalse((clips/"@creator"/".nested.mp4.jpg").exists())
        self.assertTrue((clips/"@eaDir"/".nested.mp4.jpg").exists())

    def test_listener_queues_runs_and_catches_up(self):
        import listen
        roots={"movie":str(self.movies),"tv":str(self.tv)}
        self.assertEqual(listen.hook_folder(roots,{"eventType":"Download","series":{"path":"/data/media/TV Shows/Example"}}),str(self.tv/"Example"))
        self.assertEqual(listen.hook_folder(roots,{"eventType":"Download","movie":{"folderPath":"D:\\Films\\Test (2000)"}}),str(self.title))
        for message in ({"eventType":"Test","series":{"path":"/x/Example"}},{"eventType":"Download","series":{"path":"/x/.."}},
                        {"eventType":"Download","movie":{"folderPath":""}},[],{"eventType":"Download"}):
            self.assertIsNone(listen.hook_folder(roots,message))
        now=[1000.0]
        ran,answers,imported=[],[],[]
        def run(folder):
            ran.append(folder)
            return answers.pop(0) if answers else ("done","1 files made")
        worker=listen.Listener(tag.STATE,lambda:roots,run,lambda since:list(imported),clock=lambda:now[0])
        self.assertIsNone(worker.step())           # first look: nothing from history
        worker.add(str(self.title))
        worker.add(str(self.title))
        self.assertIsNone(worker.step())           # still settling
        now[0]+=listen.SETTLE+1
        answers.append(("later","busy"))
        self.assertEqual(worker.step(),(str(self.title),"later"))
        self.assertIsNone(worker.step())
        self.assertEqual(listen.status(tag.STATE)["waiting"],"busy")
        now[0]+=listen.RETRY+1
        self.assertEqual(worker.step(),(str(self.title),"done"))
        self.assertEqual((ran,worker.data["queue"]),([str(self.title)]*2,{}))
        imported+=[("movie","/data/media/Movies/Test (2000)",now[0]-5000),("tv","/data/media/TV Shows/Example",now[0]-10)]
        now[0]+=listen.CATCH_UP+1                  # the hourly look finds the show; the movie was already handled
        worker.step()
        self.assertEqual(list(worker.data["queue"]),[str(self.tv/"Example")])
        again=listen.Listener(tag.STATE,lambda:roots,run,lambda since:[],clock=lambda:now[0])
        self.assertEqual(list(again.data["queue"]),[str(self.tv/"Example")])   # the queue survives a restart

    def test_listener_webhook_needs_the_token(self):
        import listen,threading,urllib.request,urllib.error,http.server
        secret=listen.token(None,tag.STATE)
        self.assertEqual(secret,listen.token(None,tag.STATE))
        self.assertEqual(oct((tag.STATE/"webhook_token").stat().st_mode)[-3:],"600")
        worker=listen.Listener(tag.STATE,lambda:self.roots,lambda folder:("done",""),lambda since:[])
        server=http.server.ThreadingHTTPServer(("127.0.0.1",0),worker.handler(secret))
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        def post(path,body):
            request=urllib.request.Request("http://127.0.0.1:%d%s"%(server.server_address[1],path),data=json.dumps(body).encode(),method="POST")
            try:
                with urllib.request.urlopen(request,timeout=5) as answer:
                    return answer.status,json.loads(answer.read())
            except urllib.error.HTTPError as err:
                return err.code,None
        message={"eventType":"Download","movie":{"folderPath":"/movies/Test (2000)"}}
        self.assertEqual(post("/tag/wrong",message)[0],404)
        self.assertEqual(worker.data["queue"],{})
        self.assertEqual(post("/tag/"+secret,{"eventType":"Test"}),(200,{"ok":True,"queued":False}))
        self.assertEqual(post("/tag/"+secret,message),(200,{"ok":True,"queued":True}))
        self.assertEqual(list(worker.data["queue"]),[str(self.title)])

    def test_managers_and_setup(self):
        first=self.cli("setup")
        self.assertEqual((first["first_run"],first["interviewed"]),(True,False))
        self.assertIn("folders",first["still_to_ask"])
        self.cli("configure","--movies",str(self.movies),"--default","audit")
        keys=self.root/"keys"
        keys.mkdir()
        (keys/"sonarr_api_key").write_text("abc\n")
        with patch.dict(os.environ,{"TAG_KEYS_DIR":str(keys)}):
            self.assertEqual(tag.managers(),{})
            report=self.cli("managers","--sonarr","http://127.0.0.1:9/","--radarr","http://127.0.0.1:9")["managers"]
            self.assertEqual(tag.managers(),{"sonarr":("http://127.0.0.1:9","abc")})
            self.assertEqual((report["sonarr"]["connected"],report["radarr"]["key_found"]),(False,False))
            self.assertEqual(tag.services().sonarr_key,"abc")
            self.cli("managers","--radarr","off")
            rows=[{"eventType":"downloadFolderImported","date":"2026-12-17T03:27:06Z","series":{"path":"/tv/Example"}},
                  {"eventType":"grabbed","date":"2026-12-17T03:27:06Z","series":{"path":"/tv/Other"}}]
            with patch.object(tag,"manager_get",return_value=rows) as asked:
                self.assertEqual(tag.manager_imports(0),[("tv","/tv/Example",1797478026.0)])
                self.assertIn("date=1970-01-01T00%3A00%3A00Z",asked.call_args[0][1])
        self.cli("configure","--movies",str(self.movies),"--default","audit")
        self.assertEqual(json.loads(tag.CONFIG.read_text())["managers"],{"sonarr":"http://127.0.0.1:9"})
        self.assertEqual(self.cli("setup","--done")["still_to_ask"],[])

    def test_upcoming(self):
        import datetime
        zone=datetime.timezone(datetime.timedelta(hours=-5))
        now=datetime.datetime(2026,12,17,9,0,tzinfo=zone)
        asked=[]
        def get(name,path):
            asked.append((name,path))
            if name=="sonarr":
                return [{"airDateUtc":"2026-12-19T01:00:00Z","seasonNumber":2,"episodeNumber":8,"title":"Late","hasFile":False,"monitored":True,
                         "series":{"title":"Example","network":"CBS"}},{"title":"no date"}]
            return [{"title":"Film","year":2026,"physicalRelease":"2026-12-28T00:00:00Z","inCinemas":"2026-01-01T00:00:00Z","hasFile":True},
                    {"title":"Old","digitalRelease":"2026-01-01T00:00:00Z"}]
        with patch.object(tag,"managers",return_value={"sonarr":("u","k"),"radarr":("u","k")}),patch.object(tag,"manager_get",side_effect=get):
            report=tag.upcoming(31,now)
        self.assertEqual((report["from"],report["to"]),("2026-12-17","2027-01-16"))
        self.assertIn("start=2026-12-17T05%3A00%3A00Z",asked[0][1])
        self.assertEqual(report["tv"],[{"when":"2026-12-18 20:00","day":"Friday","show":"Example","episode":"S02E08","title":"Late",
                                       "network":"CBS","in_library":False,"monitored":True}])
        self.assertEqual(report["movies"],[{"movie":"Film","year":2026,"releases":{"disc":"2026-12-27"},"in_library":True,"monitored":False}])
        self.assertIn("setup_required",tag.upcoming(1,now))

    def test_sabnzbd_activity_separates_free_space_from_warning_count(self):
        q={"diskspace1":"4096.25","diskspace2":"8192.5","have_warnings":"2"}
        with patch.object(tag,"managers",return_value={"sonarr":("u","k")}), \
             patch.object(tag.mend,"look",return_value={"database_locked_errors":0}), \
             patch.object(tag,"sabnzbd",return_value=("u","k")), \
             patch.object(tag,"sabnzbd_get",side_effect=[{"queue":q},{}]):
            sab=self.cli("activity")["sabnzbd"]
        self.assertEqual(sab["incomplete_downloads_free_gib"],4096.25)
        self.assertEqual(sab["completed_downloads_free_gib"],8192.5)
        self.assertEqual(sab["warning_count"],2)
        self.assertNotIn("free_gb",sab)
        for q in ({},{"diskspace1":"nan","diskspace2":"-1","have_warnings":"unknown"}):
            self.assertEqual(tag.mend.sabnzbd_metrics(q),{
                "incomplete_downloads_free_gib":None,"completed_downloads_free_gib":None,"warning_count":None})
        self.assertEqual(tag.mend.sabnzbd_metrics({"diskspace1":"0","diskspace2":0,"have_warnings":"0"}),{
            "incomplete_downloads_free_gib":0.0,"completed_downloads_free_gib":0.0,"warning_count":0})

    def test_downloads(self):
        now=1797500000.0
        def get(name,path):
            if "/queue" in path:
                return {"records":[{"series":{"title":"Example"},"episode":{"seasonNumber":1,"episodeNumber":2},"size":200,"sizeleft":50,
                                    "trackedDownloadState":"downloading","timeleft":"00:05:00","downloadClient":"SABnzbd"}]}
            return [{"eventType":"downloadFolderImported","date":"2026-12-17T03:27:06Z","series":{"title":"Example"},"data":{"downloadClientName":"SABnzbd"}},
                    {"eventType":"downloadFailed","date":"2026-12-17T02:00:00Z","sourceTitle":"Example.S01E03","data":{"message":"Aborted"}},
                    {"eventType":"grabbed","date":"2026-12-17T01:00:00Z"}]
        def sab(mode,**query):
            if mode=="queue":
                return {"queue":{"status":"Downloading","paused":False,"kbpersec":"20480.0","sizeleft":"1 GB","timeleft":"0:01:00","noofslots":1,
                                 "diskspace1":"100.04","diskspace2":"2048.09","have_warnings":"3","slots":[{"filename":"Manual","status":"Downloading","percentage":"10","timeleft":"0:01:00","cat":"*"}]}}
            return {"history":{"day_size":"1 G","slots":[{"name":"Bad","status":"Failed","fail_message":"no","completed":now-60,"category":"tv"},
                                                         {"name":"Good","status":"Completed","completed":now-60},{"name":"Old","status":"Failed","completed":now-9e6}]}}
        with patch.object(tag,"managers",return_value={"sonarr":("u","k")}),patch.object(tag,"manager_get",side_effect=get), \
             patch.object(tag,"sabnzbd",return_value=("u","k")),patch.object(tag,"sabnzbd_get",side_effect=sab):
            report=tag.downloads(2,now)
        self.assertEqual(report["now"],[{"what":"Example S01E02","from":"sonarr","status":"downloading","percent":75,"time_left":"00:05:00","client":"SABnzbd","problem":None}])
        self.assertEqual((len(report["imported"]),report["failed"][0]["reason"],report["failed"][0]["release"]),(1,"Aborted","Example.S01E03"))
        self.assertEqual(report["sabnzbd"]["incomplete_downloads_free_gib"],100.04)
        self.assertEqual(report["sabnzbd"]["completed_downloads_free_gib"],2048.09)
        self.assertEqual(report["sabnzbd"]["warning_count"],3)
        self.assertNotIn("free_gb",report["sabnzbd"])
        self.assertEqual((report["sabnzbd"]["speed_mb_per_second"],report["sabnzbd"]["finished"],[x["name"] for x in report["sabnzbd"]["failed"]]),(20.0,1,["Bad"]))
        with patch.object(tag,"sabnzbd",return_value=("u","k")),self.assertRaises(ValueError):
            tag.sabnzbd_get("pause")
        self.assertIn("setup_required",tag.downloads(1,now))

    def test_tidy_and_health(self):
        import more
        old=time.time()-600
        def make(path,data=b"x"*10):
            path.write_bytes(data)
            os.utime(path,(old,old))
            return path
        new=make(self.season/"Example - S01E01 - Pilot WEBDL-2160p.mkv")
        stale="Example - S01E01 - Pilot HDTV-720p"
        gone="Example - S01E02 - Gone HDTV-720p"
        for name in (stale+".nfo",stale+"-thumb.jpg",stale+".edl",gone+".nfo",gone+".edl","notes.txt","season.nfo"):
            make(self.season/name)
        make(self.season/(new.stem+".edl"))
        os.utime(self.video,(old,old))
        make(self.title/"Film.nfo")
        make(self.title/"Old Film.nfo")
        make(self.title/"Old Film.edl")
        make(self.title/"Film sample.mkv")
        (self.movies/"Empty (2001)").mkdir()
        make(self.season/"Example - S02E01 - Wrong.mkv",b"")
        listed=more.tidy(tag,self.roots)
        self.assertEqual((listed["carry_over"],listed["remove"],listed["done"]),(2,5,0),listed)
        self.assertTrue((self.season/(stale+".nfo")).exists())
        done=more.tidy(tag,self.roots,confirm=True)
        self.assertEqual((done["done"],done["failed"]),(7,[]),done)
        names=sorted(p.name for p in self.season.iterdir())
        self.assertEqual(names,sorted([new.name,new.stem+".nfo",new.stem+"-thumb.jpg",new.stem+".edl","notes.txt","season.nfo","Example - S02E01 - Wrong.mkv"]))
        self.assertEqual(sorted(p.name for p in self.title.iterdir()),["Film sample.mkv","Film.mkv","Film.nfo"])
        self.assertEqual(more.tidy(tag,self.roots)["summary"]["found"],0)
        report=more.health(tag,self.roots)["findings"]
        self.assertEqual({k:v["count"] for k,v in report.items() if v["count"]},
                         {"empty_videos":1,"very_small_videos":2,"folders_without_videos":1,"samples_and_trailers":1,"episodes_in_the_wrong_season_folder":1})

    def test_library_news_and_request(self):
        import more
        movies=[{"title":"Dune","year":2021,"tmdbId":1,"hasFile":True,"monitored":True,"sizeOnDisk":3e9,"path":"/m/Test (2000)","qualityProfileId":5,
                 "movieFile":{"relativePath":"Film.mkv","size":3e9,"dateAdded":"2026-12-16T00:00:00Z","quality":{"quality":{"resolution":2160}},
                              "mediaInfo":{"subtitles":"","videoDynamicRangeType":"HDR10"}}},
                {"title":"Wanted","year":2026,"tmdbId":3,"hasFile":False,"monitored":True,"isAvailable":True,"qualityProfileId":5}]
        shows=[{"id":7,"title":"Example","ended":False,"path":"/t/Example","qualityProfileId":5,"statistics":{"episodeFileCount":1,"episodeCount":3,"sizeOnDisk":1e9}}]
        files=[{"relativePath":"Season 1/Example S01E01.mkv","quality":{"quality":{"resolution":1080}},"mediaInfo":{"subtitles":"spa"}}]
        posted=[]
        def get(name,path):
            if "lookup" in path:
                return [{"title":"Dune","year":2021,"tmdbId":1,"id":10},{"title":"Dune Two","year":2024,"tmdbId":2}] if name=="radarr" else [{"title":"New Show","year":2022,"tvdbId":9}]
            if "qualityprofile" in path: return [{"id":5,"name":"Best"},{"id":8,"name":"4K Only"}]
            if "rootfolder" in path: return [{"path":"/data"}]
            if "episodefile" in path: return files
            if "collection" in path: return [{"title":"Dune Collection","movies":[{"tmdbId":1,"title":"Dune","year":2021},{"tmdbId":2,"title":"Dune Two","year":2024,"status":"released"}]}]
            return movies if name=="radarr" else shows
        connected={"sonarr":("u","k"),"radarr":("u","k")}
        with patch.object(tag,"managers",return_value=connected),patch.object(tag,"manager_get",side_effect=get), \
             patch.object(tag,"manager_imports",return_value=[("tv","/t/Example",time.time())]), \
             patch.object(more,"manager_post",side_effect=lambda t,name,path,body:posted.append((name,path,body)) or {"title":body.get("title"),"path":"/data/x","name":body.get("name")}):
            ask=lambda about,**k:more.library(tag,about,roots=self.roots,**k)
            self.assertEqual((ask("summary")["movies"],ask("summary")["movies_in_4k"],ask("summary")["episodes"]),(1,1,1))
            self.assertEqual(ask("4k")["movies"][0]["hdr"],"HDR10")
            self.assertEqual((ask("incomplete")["shows"][0]["missing"],ask("incomplete")["movies"][0]["movie"]),(2,"Wanted"))
            self.assertEqual(ask("collections")["collections"][0]["missing"][0]["movie"],"Dune Two")
            self.assertEqual(ask("largest")["largest"][0]["title"],"Dune")
            self.assertEqual(ask("recent",days=30)["shows"],[{"show":"Example","episodes_imported":1}])
            subs=ask("subtitles")
            self.assertEqual((len(subs["movies_without"]),subs["shows_without"][0]["episodes_without"]),(1,1))
            (self.title/"Film.en.srt").write_text("1")
            self.assertEqual(ask("subtitles")["movies_without"],[])
            self.assertEqual(ask("subtitles",language="spa")["shows_without"],[])
            (tag.STATE/"journal.log").write_text("%d\t/tv/Example/Season 1/a.edl\n%d\t/tv/Example/fanart.jpg\n1\t/old/x.nfo\n"%(time.time(),time.time()))
            told=more.news(tag,7)
            self.assertEqual((told["tag_made"]["files"],told["tag_made"]["by_kind"],told["arrived"]["shows"]),(2,{"markers":1,"artwork":1},[{"show":"Example","episodes":1}]))
            found=more.request(tag,find="dune",kind="movie")
            self.assertEqual([(m["title"],m["already_there"]) for m in found["matches"]],[("Dune",True),("Dune Two",False)])
            self.assertEqual(self.cli("request","--find","dune","--type","movie","--confirm")["confirmed"],False)
            plan=more.request(tag,tmdb=2)
            self.assertEqual((plan["would_use"]["quality_profile"],posted),("Best",[]))
            more.request(tag,tmdb=2,profile="4k only",confirm=True)
            self.assertEqual((posted[0][0],posted[0][1],posted[0][2]["qualityProfileId"],posted[0][2]["rootFolderPath"]),("radarr","/api/v3/movie",8,"/data"))
            self.assertIn("Already there",more.request(tag,tmdb=1,confirm=True)["note"])
            more.request(tag,tmdb=1,search=True,confirm=True)
            self.assertEqual(posted[1][2],{"name":"MoviesSearch","movieIds":[10]})
            more.request(tag,tvdb=9,confirm=True)
            self.assertEqual((posted[2][1],posted[2][2]["addOptions"]["monitor"]),("/api/v3/series","all"))
            self.assertEqual(len(posted),3)

    def test_settled_episodes_do_not_wait_for_arriving_ones(self):
        old=time.time()-600
        ready,arriving=self.season/"Example S01E01.mkv",self.season/"Example S01E02.mkv"
        for video in (ready,arriving):
            video.write_bytes(b"fixture")
        os.utime(ready,(old,old))
        with tag.contextlib.closing(tag.Library(root=self.movies,tv_root=self.tv,data_dir=tag.STATE,auto_fetch=False)) as app, \
             patch.object(tag.Library,"resolve",return_value=(1,"test")),patch.object(tag.Library,"fill",return_value=([],[],[])) as fill, \
             patch.object(tag,"logo"):
            app.scan()
            m=[x for x in app._all() if x.get("media_type")=="tv"][0]
            row=tag.process(app,m,"fill",None)
            self.assertTrue(fill.called)                                   # the settled episode is worked on now
            self.assertEqual((row["unsettled"],row["issues"]),(1,[]))
            self.assertIn("Season 1/Example S01E01.nfo",row["missing"])
            self.assertFalse(any("S01E02" in name for name in row["missing"]))
            os.utime(ready,None)                                           # nothing has settled: wait as before
            row=tag.process(app,m,"fill",None)
            self.assertTrue(any("retry after it settles" in issue for issue in row["issues"]))

    def test_listener_keeps_a_busy_show_moving(self):
        import listen
        now=[1000.0]
        ran,events=[],[]
        class Later:
            def start(self,folder): events.append(("start",folder))
            def poll(self): return None
            def stop(self): events.append(("stop",))
        answers={}
        show,other=str(self.tv/"Example"),str(self.tv/"Other")
        (self.tv/"Other").mkdir()
        def run(folder):
            ran.append(folder)
            return answers.get(folder,("done","2 files made"))
        worker=listen.Listener(tag.STATE,lambda:self.roots,run,lambda since:[],clock=lambda:now[0],later=Later())
        worker.step()
        worker.add(show)
        now[0]+=60
        worker.add(show)                                                   # another episode: the show's turn is not pushed back
        now[0]+=listen.SETTLE-59
        answers[show]=("done","2 files made; 1 episode(s) "+listen.STILL)
        self.assertEqual(worker.step(),(show,"done"))
        self.assertEqual(worker.data["queue"][show]["due"],now[0]+listen.SETTLE)   # back for the episode still being copied
        answers.pop(show)
        now[0]+=listen.SETTLE+1
        worker.step()
        self.assertIsNone(worker.step())
        self.assertEqual(events,[("start",show)])
        worker.add(other,delay=0)                                          # another show's import leaves the markers running
        self.assertEqual(worker.step(),(other,"done"))
        self.assertEqual(events,[("start",show)])
        worker.add(show,delay=0)                                           # the same show's import pauses them
        worker.step()
        self.assertEqual(events[-1],("stop",))

    def test_release_notes_beside_episodes_are_set_aside(self):
        old=time.time()-600
        video=self.season/"Example S01E03.mkv"
        video.write_bytes(b"fixture")
        os.utime(video,(old,old))
        notes=video.with_suffix(".nfo")
        notes.write_text("Complete name : Example.S01E03.1080p\nFormat : Matroska\n")
        (self.tv/"Example"/"tvshow.nfo").write_text("Example release group notes\n")
        with tag.contextlib.closing(tag.Library(root=self.movies,tv_root=self.tv,data_dir=tag.STATE,auto_fetch=False)) as app, \
             patch.object(tag.Library,"resolve",return_value=(1,"test")),patch.object(tag.Library,"fill",return_value=([],[],[])) as fill, \
             patch.object(tag,"logo"):
            app.scan()
            m=[x for x in app._all() if x.get("media_type")=="tv"][0]
            audit=tag.process(app,m,"audit",None)
            self.assertTrue(notes.is_file())                      # a check changes nothing
            self.assertTrue(any("notes, not details" in issue for issue in audit["issues"]))
            row=tag.process(app,m,"fill",None)
        self.assertTrue(fill.called)
        self.assertFalse(notes.exists())
        self.assertIn("Matroska",(self.season/"Example S01E03.release.txt").read_text())
        self.assertTrue((self.tv/"Example"/"tvshow.release.txt").is_file())
        self.assertIn("Season 1/Example S01E03.nfo",row["missing"])
        self.assertIn("tvshow.nfo",row["missing"])
        self.assertEqual(len(row["notes"]),2)

    def test_double_episode_titles_are_still_filled(self):
        old=time.time()-600
        for name in ("Example S01E01-E02.mkv","Example S01E03.mkv"):
            (self.season/name).write_bytes(b"fixture")
            os.utime(self.season/name,(old,old))
        with tag.contextlib.closing(tag.Library(root=self.movies,tv_root=self.tv,data_dir=tag.STATE,auto_fetch=False)) as app, \
             patch.object(tag.Library,"resolve",return_value=(1,"test")),patch.object(tag.Library,"fill",return_value=([],[],[])) as fill, \
             patch.object(tag,"logo"):
            app.scan()
            m=[x for x in app._all() if x.get("media_type")=="tv"][0]
            names=[p.name for p in tag.inventory(app,m)[1]]
            self.assertIn("Example S01E03.edl",names)
            self.assertNotIn("Example S01E01-E02.edl",names)
            self.assertIn("Example S01E01-E02.nfo",names)
            row=tag.process(app,m,"fill",None)
        self.assertEqual((fill.call_count,row["issues"],len(row["notes"])),(1,[],1))

    def test_top_up_match_and_markers_from_the_app(self):
        (self.title/"movie.nfo").write_text("<movie><title>Test</title></movie>")
        for p in (self.title/"movie.nfo",self.title):
            os.utime(p,(time.time()-600,time.time()-600))
        seen=[]
        def work(app,m,mode,source):
            seen.append((mode,bool(app.top_up_now),m.get("override"),app.adopt_edl))
            return dict(id=m["id"],path=str(self.title),type="movie",issues=[],seasons=0,videos=1,missing=[],created=[],seconds=0.0)
        roots={"movie":str(self.movies)}
        with patch.object(tag,"process",side_effect=work):
            tag.execute(roots,"fill",auto={"top_up":True,"adopt_markers":True})
            tag.execute(roots,"fill",auto={"top_up":True})
            tag.execute(roots,"fill")
            self.assertEqual(seen,[("fill",True,None,True)])          # due once, then not again until its re-check time
            matched=tag.execute(roots,"fill",str(self.title),match=603)
            self.assertEqual((matched["matched"]["number"],seen[-1][2]),(603,603))
            tag.execute(roots,"fill",full=True)
            self.assertEqual(seen[-1][2],603)                          # the choice is remembered
            with self.assertRaises(ValueError):
                tag.execute(roots,"fill",str(self.title)+"x",match=1)
        edl=self.season/"Example S01E01.edl"
        edl.write_text("12.50\t71.00\t3\n")
        self.assertEqual(tag.tag_edl_lines(edl),1)
        edl.write_text("12.50\t71.00\t3\n1300.00\t1400.25\t3\n")
        self.assertEqual(tag.tag_edl_lines(edl),2)
        for other in ("12.5\t71.0\t3\n","12.50\t71.00\t0\n","12.50 71.00 3\n","12.50\t71.00\t3"):
            edl.write_text(other)
            self.assertEqual(tag.tag_edl_lines(edl),0)
        edl.write_text("12.50\t71.00\t3\n")
        with tag.contextlib.closing(tag.Library(root=self.movies,tv_root=self.tv,data_dir=tag.STATE,auto_fetch=False)) as app:
            self.assertFalse(app.edl_is_ours(edl,{}))
            app.adopt_edl=True
            self.assertTrue(app.edl_is_ours(edl,{}))
            self.assertFalse(app.edl_is_ours(edl,{"written":"1.00\t2.00\t3\n"}))
            video=self.season/"Example S01E01.mkv"
            video.write_bytes(b"fixture")
            self.assertEqual(app.intro_work(video,time.time()),{"intro":True,"credits":True})
            app.adopt_edl=False
            self.assertIsNone(app.intro_work(video,time.time()))

    def test_movie_critic_rating_add_only(self):
        import engine
        text = '<movie><title>Example</title><rating>8.2</rating><ratings><rating name="imdb" max="10" default="true"><value>8.2</value><votes>25</votes></rating></ratings><plot>Keep me</plot></movie>'
        self.assertIn(engine.RT_RATING, engine.nfo_missing(text, "movie"))
        result, added = engine.complete_nfo(text, "movie", {engine.RT_RATING: 97})
        self.assertEqual(added, [engine.RT_RATING])
        root = ET.fromstring(result)
        self.assertEqual(root.findtext("rating"), "8.2")
        self.assertEqual(root.findtext("plot"), "Keep me")
        self.assertEqual(root.find("ratings/rating[@name='imdb']").get("default"), "true")
        self.assertEqual(root.findtext("ratings/rating[@name='imdb']/votes"), "25")
        critic = root.find("ratings/rating[@name='tomatometerallcritics']")
        self.assertEqual((critic.get("max"), critic.findtext("value"), critic.get("default")), ("100", "97", None))
        self.assertEqual(engine.complete_nfo(result, "movie", {engine.RT_RATING: 99}), (result, []))
        self.assertEqual(engine.add_critic_rating(text, 0), (text, False))
        self.assertEqual(engine.add_critic_rating(text, 101), (text, False))
        self.assertEqual(engine.complete_nfo(text, "movie", {engine.RT_RATING: 97}, skip=[engine.RT_RATING]), (text, []))
        plain = '<movie><title>Example</title><rating>8.2</rating></movie>'
        new, ok = engine.add_critic_rating(plain, 100)
        self.assertTrue(ok)
        self.assertEqual(ET.fromstring(new).findtext("rating"), "8.2")
        self.assertEqual(ET.fromstring(new).findtext("ratings/rating/value"), "100")

    def test_new_movie_keeps_critic_when_prefer_imdb(self):
        import engine
        services = types.SimpleNamespace(imdb_ready=lambda: True, imdb_rating=lambda ident: [{"name": "imdb", "value": 8.2, "votes": 100}])
        ratings = [{"name": "imdb", "value": 8.0}, {"name": "themoviedb", "value": 7.4}, {"name": engine.RT_RATING, "value": 97, "max": 100}]
        details = {"uniqueid:imdb": "tt1234567", "rating": ratings, engine.RT_RATING: 97}
        out = tag.Library.prefer_imdb(types.SimpleNamespace(services=services), details)
        self.assertEqual([r["name"] for r in out["rating"]], ["imdb", "themoviedb", engine.RT_RATING])
        self.assertEqual(out["rating"][0]["value"], 8.2)
        text = '<movie><title>Example</title></movie>'
        result, added = engine.complete_nfo(text, "movie", out)
        root = ET.fromstring(result)
        self.assertEqual(root.findtext("rating"), "8.2")
        self.assertEqual(len(root.findall("ratings/rating[@name='tomatometerallcritics']")), 1)
        self.assertEqual(root.findtext("ratings/rating[@name='tomatometerallcritics']/value"), "97")

    def test_show_country_is_added(self):
        """A show's details get the country it was made in: only added, and a country that is there is left as it is."""
        import engine
        class Web:
            def __init__(self, data): self.data = data
            def tmdb_complete(self, path, more): return self.data
            def radarr_movies(self, kind): return []
            def trailer(self, *a): return ""
        show = lambda data: engine.App.show_details(types.SimpleNamespace(services=Web(data)), 1, 2, trailer=False)
        self.assertEqual(show({"id": 1, "production_countries": [{"iso_3166_1": "GB", "name": "United Kingdom"}], "origin_country": ["US"]})["country[]"], ["United Kingdom"])
        self.assertEqual(show({"id": 1, "production_countries": [], "origin_country": ["GB", "ZZ"]})["country[]"], ["United Kingdom"])
        self.assertEqual(show({"id": 1})["country[]"], [])
        text = "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<tvshow>\n  <title>Example</title>\n  <genre>Comedy</genre>\n</tvshow>\n"
        self.assertIn("country[]", engine.nfo_missing(text, "tvshow"))
        result, added = engine.complete_nfo(text, "tvshow", {"country[]": ["United Kingdom"]})
        self.assertEqual((added, "<country>United Kingdom</country>" in result, "<genre>Comedy</genre>" in result), (["country[]"], True, True))
        again, added = engine.complete_nfo(result.replace("United Kingdom", "Ireland"), "tvshow", {"country[]": ["United Kingdom"]})
        self.assertEqual((added, "Ireland" in again, "United Kingdom" in again), ([], True, False))

    def test_details_counted_as_done(self):
        (self.title/"movie.nfo").write_text("<movie><title>Test</title></movie>")
        roots={"movie":str(self.movies)}
        tag.execute(roots,"audit")
        def items():
            key=tag.hashlib.sha256(json.dumps(roots,sort_keys=True).encode()).hexdigest()[:20]
            with tag.contextlib.closing(tag.Library(root=self.movies,tv_root=False,data_dir=tag.STATE/key,auto_fetch=False)) as app:
                return [m for m in app._all() if m.get("active")]
        self.assertTrue(tag.details_due(items()[0],time.time()))
        self.assertEqual(tag.details_done(roots),1)
        self.assertFalse(tag.details_due(items()[0],time.time()))
        self.assertTrue(tag.details_due(items()[0],time.time()+8*86400))

    def test_kept_copies_replace_and_auto(self):
        from PIL import Image as Picture
        poster=self.title/"poster.jpg"
        Picture.new("RGB",(40,60),"red").save(poster)
        original=poster.read_bytes()
        done=tag.remove(self.roots,["poster"],confirm=True)
        self.assertFalse(poster.exists())
        name=done["kept"]["set"]
        self.assertEqual([(x["set"],x["files"]) for x in tag.kept()["sets"]],[(name,1)])
        self.assertEqual(tag.kept(restore=name)["restored"],1)
        self.assertEqual(poster.read_bytes(),original)
        self.assertEqual(tag.kept(restore=name),{"action":"kept","restored":0,"left_alone":1,"note":tag.kept(restore=name)["note"]})
        self.assertIn("would_delete",tag.kept(delete=name))
        tag.kept(delete=name,confirm=True)
        self.assertEqual(tag.kept()["sets"],[])
        self.assertNotIn("kept",tag.remove(self.roots,["poster"],confirm=True,keep=False))
        Picture.new("RGB",(40,60),"red").save(poster)
        self.cli("configure","--movies",str(self.movies),"--default","audit")
        new=self.root/"new.png"
        Picture.new("RGB",(50,75),"blue").save(new)
        listed=self.cli("replace","--target",str(self.title),"--kind","poster","--source",str(new))
        self.assertEqual((listed["found"],poster.read_bytes()==original),(1,True))
        os.utime(self.video,(time.time()-600,time.time()-600))
        made=self.cli("replace","--target",str(self.title),"--kind","poster","--source",str(new),"--confirm")
        self.assertEqual((made["removed"],made["titles"][0]["picture"]),(1,"installed"))
        with Picture.open(poster) as now:
            self.assertEqual((now.format,now.size),("JPEG",(50,75)))
        self.assertEqual(len(tag.kept()["sets"]),1)
        off={"quiet":"off","alerts":"off","daily_summary":False,"after_run":"off","announce":"off","assistant":"off","upkeep":False,"replace_problems":False,"trailers_per_run":40,"trailer_sign_in":"off"}
        self.assertEqual(self.cli("auto")["auto"],{"tidy":False,"top_up":False,"adopt_markers":False,"full_run_hours":0,**off})
        self.cli("tidy","--auto","on")
        saved=self.cli("auto","--top-up","on","--adopt-markers","on","--full-run-hours","24")["auto"]
        self.assertEqual(saved,{"tidy":True,"top_up":True,"adopt_markers":True,"full_run_hours":24,**off})
        more=self.cli("auto","--quiet","22:00-07:00","--notify","echo","--daily-summary","on")["auto"]
        self.assertEqual((more["quiet"],more["alerts"],more["daily_summary"]),("22:00-07:00","on",True))
        self.assertEqual(self.cli("auto","--quiet","off","--notify","off")["auto"]["quiet"],"off")
        self.assertEqual(self.cli("auto","--after-run","/bin/echo look")["auto"]["after_run"],"on")
        started=[]
        self.assertTrue(tag.care.after_run("/bin/echo look",start=lambda argv,**how:started.append((argv,how["start_new_session"]))))
        self.assertEqual(started,[(["/bin/echo","look"],True)])                        # as given, nothing added, not waited for
        told=[]
        tag.care.after_run("/bin/echo look","/library/One Title",start=lambda argv,**how:told.append(how["env"].get("TAG_TARGET")))
        tag.care.after_run("/bin/echo look",start=lambda argv,**how:told.append(how["env"].get("TAG_TARGET")))
        self.assertEqual(told,["/library/One Title",None])                             # a run for one title says which; a run of everything doesn't
        self.assertFalse(tag.care.after_run("/no/such/command"))                       # a missing command never stops a run
        self.assertIsNone(tag.care.after_run(None))
        self.assertEqual(self.cli("auto","--after-run","off")["auto"]["after_run"],"off")
        self.assertEqual(self.cli("auto","--announce","/bin/echo")["auto"]["announce"],"on")
        self.assertEqual(self.cli("auto","--announce","off")["auto"]["announce"],"off")
        self.assertEqual(self.cli_error("auto","--quiet","25:00-07:00"),2)
        self.cli("configure","--movies",str(self.movies),"--default","audit")
        self.assertEqual(json.loads(tag.CONFIG.read_text())["auto"]["full_run_hours"],24)

    def test_listener_regular_full_run(self):
        import listen
        now=[1000.0]
        ran=[]
        hours=[2]
        worker=listen.Listener(tag.STATE,lambda:self.roots,lambda folder:ran.append(folder) or ("done",""),lambda since:[],
                               clock=lambda:now[0],settings=lambda:{"full_run_hours":hours[0]})
        worker.step()
        now[0]+=3600
        worker.step()
        self.assertEqual(ran,[])
        now[0]+=3700
        worker.step()
        self.assertEqual(ran,[listen.FULL])
        worker.step()
        now[0]+=3600
        worker.step()
        self.assertEqual(ran,[listen.FULL])
        hours[0]=0
        now[0]+=99999
        worker.step()
        self.assertEqual(ran,[listen.FULL])

    def test_priority_run_beside_a_full_run(self):
        import fcntl
        (self.title/"movie.nfo").write_text("<movie><title>Test</title></movie>")
        roots={"movie":str(self.movies)}
        tag.execute(roots,"audit")
        key=tag.hashlib.sha256(json.dumps(roots,sort_keys=True).encode()).hexdigest()[:20]
        folders=tag.STATE/key/"folders.json"
        before=folders.read_bytes()
        (tag.STATE/"progress.json").write_text('{"mine":1}')
        with patch.object(tag,"SIDE",True):
            report=tag.execute(roots,"audit",str(self.title))
        self.assertEqual(len(report["titles"]),1)
        self.assertEqual(folders.read_bytes(),before)                      # the shared scan memory is left alone
        self.assertEqual((tag.STATE/"progress.json").read_text(),'{"mine":1}')   # and so is the full run's progress
        self.assertEqual(json.loads((tag.STATE/"progress-priority.json").read_text())["target"],str(self.title))
        self.assertEqual(self.cli_error("fill","--priority"),2)
        # a run for one title does not read the other titles' folders again
        other=self.movies/"Other (2001)"
        other.mkdir()
        (other/"Other (2001).mkv").write_bytes(b"fixture")
        os.utime(other/"Other (2001).mkv",(time.time()-600,time.time()-600))
        os.utime(other,(time.time()-600,time.time()-600))
        tag.execute(roots,"audit")
        (other/"note.txt").write_text("changed")           # the other folder changes
        real=tag.e.folder_mark
        read=[]
        with patch.object(tag.e,"folder_mark",side_effect=lambda f:(read.append(Path(f).name),real(f))[1]):
            one=tag.execute(roots,"audit",str(self.title))
        self.assertEqual(len(one["titles"]),1)
        self.assertNotIn(other.name,read)
        with patch.object(tag.e,"folder_mark",side_effect=lambda f:(read.append(Path(f).name),real(f))[1]):
            tag.execute(roots,"audit")
        self.assertIn(other.name,read)                      # the whole-library run still looks

    def cli_error(self,*args):
        with patch.object(sys,"argv",["tag",*args]),patch.object(sys,"stderr",io.StringIO()):
            try:
                tag.main()
            except SystemExit as stop:
                return stop.code

    def test_quiet_hours_kept_cleanup_and_undo(self):
        import care
        at=lambda h,m:time.mktime((2026,12,17,h,m,30,0,0,-1))
        self.assertIsNone(care.quiet_until("22:00-07:00",at(12,0)))
        self.assertEqual(care.quiet_until("22:00-07:00",at(23,0)),at(23,0)-30+8*3600)
        self.assertEqual(care.quiet_until("22:00-07:00",at(6,59)),at(6,59)-30+60)
        self.assertEqual(care.quiet_until("09:00-17:00",at(16,0)),at(16,0)-30+3600)
        self.assertIsNone(care.quiet_until("09:00-17:00",at(17,0)))
        self.assertIsNone(care.quiet_until("nonsense",at(12,0)))
        self.assertTrue(care.alert(__import__("shlex").quote(sys.executable)+" -c pass","hello"))
        self.assertFalse(care.alert("/nonexistent/tool","hello"))
        self.assertIsNone(care.alert(None,"hello"))
        # kept copies: ages, and clearing the old ones
        poster=self.title/"poster.jpg"
        poster.write_bytes(b"x"*10)
        name=tag.remove(self.roots,["poster"],confirm=True)["kept"]["set"]
        self.assertEqual(tag.kept()["sets"][0]["days_old"],0)
        self.assertEqual(tag.kept(older_than=30)["would_delete"],[])
        old=time.time()-40*86400
        os.utime(tag.STATE/"kept"/name/"manifest.json",(old,old))
        self.assertEqual([r["set"] for r in tag.kept(older_than=30)["would_delete"]],[name])
        self.assertEqual(len(tag.kept()["sets"]),1)
        self.assertEqual([r["set"] for r in tag.kept(older_than=30,confirm=True)["deleted"]],[name])
        self.assertEqual(tag.kept()["sets"],[])
        # undo: what one run made goes to the kept copies
        made=[self.title/"fanart.jpg",self.season/"Example S01E01-thumb.jpg"]
        for p in made:
            p.write_bytes(b"made")
        video=self.title/"Test (2000).mkv"
        (tag.STATE/"journal.log").write_text("100\t%s\n5000\t#run fill\t\n5001\t%s\n5002\t%s\n5003\t%s\n5004\t/elsewhere/x.jpg\n"%(self.title/"old.jpg",made[0],made[1],self.video))
        listed=care.undo(tag,self.roots,[])
        self.assertEqual([(r["what"],r["files"]) for r in listed["runs"]],[("earlier",1),("fill",4)])
        run=listed["runs"][1]["run"]
        look=care.undo(tag,self.roots,[],run)
        self.assertEqual((look["found"],look["outside_the_saved_folders"],made[0].exists()),(2,2,True))
        done=care.undo(tag,self.roots,[],run,confirm=True)
        self.assertEqual((done["removed"],made[0].exists(),made[1].exists(),self.video.exists()),(2,False,False,True))
        self.assertEqual(tag.kept(restore=done["kept"]["set"])["restored"],2)
        self.assertEqual(made[0].read_bytes(),b"made")
        self.assertIn("runs",self.cli("undo"))

    def test_run_saves_as_it_goes_and_estimates(self):
        roots={"movie":str(self.movies)}
        key=tag.hashlib.sha256(json.dumps(roots,sort_keys=True).encode()).hexdigest()[:20]
        seen=[]
        def work(app,m,mode,source):
            seen.append((tag.STATE/key/"folders.json").is_file())   # already saved before the first title is worked on
            return dict(id=m["id"],path=str(self.title),type="movie",issues=[],seasons=0,videos=1,missing=[],created=[],updated=["a.edl"],seconds=0.0)
        with patch.object(tag,"process",side_effect=work):
            report=tag.execute(roots,"fill")
        self.assertEqual((seen,report["summary"]["markers_updated"]),([True],1))
        file,_=tag.progress_paths()
        data=json.loads(file.read_text())
        self.assertEqual(data["rewritten"],1)
        data.update(stage="markers",episodes={"total":100,"done":20,"began":time.time()-1200})
        file.write_text(json.dumps(data))
        import fcntl
        with (tag.STATE/"lock").open("a") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            shown=tag.progress_report()["episodes"]
        self.assertEqual((shown["left"],shown["percent"],shown["estimate_minutes"],shown["estimate"]),(80,20.0,80,"about 1 h 20 min"))
        self.assertNotIn("estimate",tag.progress_report()["episodes"])

    def test_listener_looks_after_itself(self):
        import listen
        now=[time.time()]
        sent,ran,mounted,joined=[],[],{},[]
        answers={}
        def run(folder):
            ran.append(folder)
            return answers.get(folder,("done",""))
        command=["cmd"]
        worker=listen.Listener(tag.STATE,lambda:{"movie":"/Volumes/Share/Movies"},run,lambda since:[],clock=lambda:now[0],
                               settings=lambda:{"notify":command[0],"daily_summary":False},notify=lambda text:sent.append(text) or True,
                               heal=lambda:["sonarr"],shares=lambda:dict(mounted),reconnect=lambda address:joined.append(address) or True)
        mounted["/Volumes/Share"]="smb://nas/Share"
        connected=[True]
        watch=patch.object(listen.os.path,"ismount",side_effect=lambda place:connected[0])
        watch.start()
        self.addCleanup(watch.stop)
        worker.step()
        self.assertEqual(worker.data["shares"],{"/Volumes/Share":"smb://nas/Share"})
        self.assertTrue(any("updated the webhook in sonarr" in line for line in worker.data["log"]))
        self.assertEqual(len(sent),1)                       # the one-time test of the alert command
        self.assertIn("alerts are on",sent[0])
        now[0]+=3700
        worker.step()
        self.assertEqual(len(sent),1)
        # the share goes away: Tag connects it again and carries on
        folder="/Volumes/Share/Movies/A (2000)"
        answers[folder]=("later",listen.AWAY)
        connected[0]=False
        worker.add(folder,delay=0)
        worker.step()
        self.assertEqual((joined,ran.count(folder)),(["smb://nas/Share"],2))
        # still away after 15 minutes: one alert, not one per try
        now[0]+=1000
        worker.data["queue"][folder]["due"]=0
        worker.step()
        now[0]+=400
        worker.data["queue"][folder]["due"]=0
        worker.step()
        self.assertEqual(sum("share has been away" in text for text in sent),1)
        # an import that fails for good is reported
        answers[folder]=("failed","broken file")
        worker.data["queue"][folder]["due"]=0
        worker.step()
        self.assertTrue(any("could not handle an import" in text and "broken file" in text for text in sent))
        # the regular run does not hold up the listener
        launcher=self.root/"fake-run"
        launcher.write_text("#!/bin/sh\nsleep 3\necho '{}'\n")
        launcher.chmod(0o755)
        began=time.time()
        self.assertEqual(listen.run_tag(launcher,state=tag.STATE)(listen.FULL),("done","started"))
        self.assertLess(time.time()-began,2)
        import fcntl
        with (tag.STATE/"lock").open("a") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            self.assertEqual(listen.run_tag(launcher,state=tag.STATE)(listen.FULL)[1],"skipped: a run was already going")
        # the webhook is corrected only where it is Tag's own
        import care
        calls=[]
        fake=types.SimpleNamespace(managers=lambda:{"sonarr":("http://127.0.0.1:9","k")},
            manager_get=lambda name,path:[{"id":2,"fields":[{"name":"url","value":"http://10.9.9.9:8793/tag/SECRET"}]},
                                          {"id":3,"fields":[{"name":"url","value":"http://other/hook"}]}])
        class Answer:
            def __enter__(self): return self
            def __exit__(self,*a): return False
            def read(self): return b"{}"
        def opened(request,timeout=0):
            calls.append((request.get_method(),request.full_url,json.loads(request.data)))
            return Answer()
        with patch.object(care.urllib.request,"urlopen",side_effect=opened):
            self.assertEqual(care.heal(fake,"SECRET",8793),["sonarr"])
            self.assertEqual((calls[0][0],calls[0][1],calls[0][2]["fields"][0]["value"]),("PUT","http://127.0.0.1:9/api/v3/notification/2?forceSave=true","http://127.0.0.1:8793/tag/SECRET"))
            fake.manager_get=lambda name,path:[{"id":2,"fields":[{"name":"url","value":"http://127.0.0.1:8793/tag/SECRET"}]}]
            self.assertEqual(care.heal(fake,"SECRET",8793),[])
        self.assertEqual(len(calls),1)

    def test_audit_remembers_checked_files(self):
        Image.new("RGB",(40,60)).save(self.title/"poster.jpg")
        (self.title/"movie.nfo").write_text("<movie><title>Test</title></movie>")
        roots={"movie":str(self.movies)}
        with patch.object(tag,"validate",wraps=tag.validate) as check:
            tag.execute(roots,"audit")
            self.assertEqual(check.call_count,2)
            self.assertEqual(tag.execute(roots,"audit")["summary"]["issues"],0)
            self.assertEqual(check.call_count,2)
            (self.title/"movie.nfo").write_text("<wrong/>")
            row=tag.execute(roots,"audit")["titles"][0]
            self.assertEqual(check.call_count,3)
            self.assertEqual(len(row["issues"]),1,row)
            self.assertEqual(len(tag.execute(roots,"audit")["titles"][0]["issues"]),1)
            self.assertEqual(check.call_count,4)

    def test_nfo_with_trailing_links(self):
        p=self.title/"movie.nfo"
        p.write_text("<movie><title>Test</title></movie>\nhttps://www.themoviedb.org/movie/170\nhttps://www.imdb.com/title/tt0289043")
        tag.validate(p)
        for text in ("<movie><title>Test</title></movie>\nnotes","<movie><title>A & B</title></movie>\nhttps://x.test/1"):
            p.write_text(text)
            with self.assertRaises(ET.ParseError):
                tag.validate(p)
        p.write_text("General\nUnique ID : 1")
        with self.assertRaisesRegex(ValueError,"notes, not details"):
            tag.validate(p)

    def test_unchanged_folders_are_skipped(self):
        Image.new("RGB",(40,60)).save(self.title/"poster.jpg")
        video=self.season/"Example S01E01.mkv"
        video.write_bytes(b"fixture")
        for p in (video,self.title,self.season,self.season.parent):
            os.utime(p,(1,1))
        with patch.object(tag,"process",wraps=tag.process) as work:
            first=tag.execute(self.roots,"audit")
            self.assertEqual(work.call_count,2)
            second=tag.execute(self.roots,"audit")
            self.assertEqual(work.call_count,2)
            self.assertTrue(all(row["unchanged"] for row in second["titles"]))
            self.assertEqual([row["missing"] for row in first["titles"]],[row["missing"] for row in second["titles"]])
            tag.execute(self.roots,"audit",full=True)
            self.assertEqual(work.call_count,4)
            (self.title/"movie.nfo").write_text("<movie><title>Test</title></movie>")
            os.utime(self.title,(2,2))
            third=tag.execute(self.roots,"audit")
            self.assertEqual(work.call_count,5)
            row=[r for r in third["titles"] if r["type"]=="movie"][0]
            self.assertNotIn("movie.nfo",row["missing"])

    def test_fast_does_not_poison_full_cache(self):
        with tag.contextlib.closing(tag.Library(root=self.movies,tv_root=self.tv,data_dir=tag.STATE)) as app:
            app.fast=True
            with patch.object(tag.e,"episode_print",side_effect=[[1],[2]]) as intro:
                self.assertEqual(app.intro_print(self.video),[1])
                self.assertEqual(intro.call_args.kwargs["seconds"],240)
                app.fast=False
                self.assertEqual(app.intro_print(self.video),[2])
                self.assertEqual(intro.call_args.kwargs["seconds"],600)
                app.fast=True
                self.assertEqual(app.intro_print(self.video),[2])
                self.assertEqual(intro.call_count,2)
            with patch.object(tag.e,"tail_print",return_value=([4],1050)) as tail:
                self.assertEqual(app.intro_print(self.video,True,1200),([4],1050))
                self.assertEqual(tail.call_args.kwargs["seconds"],150)

    def test_visual_gaps_and_repeat(self):
        import visual
        p=self.season/"Example S01E01.mkv"
        p.write_bytes(b"fixture")
        os.utime(p,(1,1))
        with patch.object(tag.e,"video_duration",return_value=1200), \
             patch.object(visual,"detect_intro",return_value=(40,44.5)) as intro, \
             patch.object(visual,"detect_credits",return_value=1160) as credits:
            result=tag.execute({"tv":str(self.tv)},"markers")
            self.assertEqual(result["summary"]["created"],1,result)
            self.assertEqual(p.with_suffix(".edl").read_text(),"40.00\t44.50\t3\n1160.00\t1200.00\t3\n")
            tag.execute({"tv":str(self.tv)},"markers")
            intro.assert_called_once()
            credits.assert_called_once()

    def test_visual_negative(self):
        import visual as v
        import numpy as np
        self.assertFalse(v.title_hit(["Episode 1","BBC"],v.names("Example","Episode 1")))
        self.assertTrue(v.title_hit(["Example"],v.names("Example (2023)","Pilot")))
        black=np.zeros((v.H,v.W),dtype=np.uint8)
        self.assertFalse(v.dark_card(black))
        self.assertIsNone(v.credit_run([(t,black) for t in range(20)]))

    def test_static_card_is_not_credits(self):
        import visual as v
        import numpy as np
        x=np.zeros((v.H,v.W),dtype=np.uint8)
        x[80:135,100:280:3]=255
        with patch.object(v,"recognize",return_value=[["Produced by Example"]]*12):
            self.assertIsNone(v.credit_run([(t,x) for t in range(12)]))

    def test_partial_markers(self):
        import visual as v
        p=self.season/"Example S01E01.mkv"
        p.write_bytes(b"fixture")
        os.utime(p,(1,1))
        (self.season.parent/"tvshow.nfo").write_text('<tvshow><uniqueid type="tvdb">12345</uniqueid></tvshow>')
        answer={"intro":{"start":10,"end":28,"source":"TheIntroDB"}}
        with patch.object(tag.e.Services,"intro_lookup",return_value=answer), \
             patch.object(tag.e,"video_duration",return_value=1200), \
             patch.object(v,"detect_intro",side_effect=AssertionError("already resolved")), \
             patch.object(v,"detect_credits",return_value=1160):
            result=tag.execute({"tv":str(self.tv)},"markers",fast=True)
            self.assertEqual(result["summary"]["created"],1,result)
            self.assertEqual(result["titles"][0]["detection"][0]["credits"],"visual")
            self.assertEqual(result["titles"][0]["detection"][0]["intro"],"TheIntroDB")

    def test_retry_asks_only_the_databases(self):
        # A video that was listened to and looked at gives the same answer next week. Only the databases are
        # asked again, until the video or one of its neighbours changes.
        import visual as v
        import random
        for i in range(1,4):
            p=self.season/("Example S01E0%d.mkv"%i)
            p.write_bytes(b"fixture")
            os.utime(p,(1,1))
        (self.season.parent/"tvshow.nfo").write_text('<tvshow><uniqueid type="tvdb">12345</uniqueid></tvshow>')
        heard,looked,asked=[],[],[]
        def prints(self,video,tail=False,duration=None):
            heard.append(video.name)
            rng=random.Random(video.name+str(tail))
            values=[rng.getrandbits(32) for _ in range(4800)]
            return (values,600) if tail else values
        def look(video,*rest):
            looked.append(Path(video).name)
        answers={}
        def lookup(self,tvdb,imdb,season,episode,want_intro=True,want_credits=True):
            asked.append(episode)
            return answers.get(episode)
        clock=[time.time()]
        real=time.time
        def run():
            del heard[:],looked[:],asked[:]
            with patch.object(tag.Library,"intro_print",prints), patch.object(tag.e,"video_duration",return_value=1200), \
                 patch.object(tag.e.Services,"intro_lookup",lookup), patch.object(v,"detect_intro",side_effect=look), \
                 patch.object(v,"detect_credits",side_effect=look), patch.object(tag.time,"time",lambda:clock[0]+real()-began):
                return tag.execute({"tv":str(self.tv)},"markers")
        began=real()
        result=run()
        self.assertEqual(result["summary"]["created"],0,result)
        self.assertEqual(sorted(asked),[1,2,3])
        self.assertTrue(heard)
        self.assertEqual(len(looked),6)                               # intro and credits of three episodes
        run()                                                         # not due yet: nothing at all
        self.assertEqual((heard,looked,asked),([],[],[]))
        clock[0]+=tag.e.INTRO_RECHECK+60
        result=run()                                                  # a week on: the databases only
        self.assertEqual(sorted(asked),[1,2,3])
        self.assertEqual((heard,looked),([],[]))
        self.assertEqual(len(result["titles"][0]["detection"]),3)
        clock[0]+=tag.e.INTRO_RECHECK+60
        answers[2]={"intro":{"start":10,"end":28,"source":"TheIntroDB"}}
        result=run()                                                  # a database has learnt one meanwhile
        self.assertEqual((heard,looked),([],[]))
        self.assertEqual(result["summary"]["created"],1,result)
        self.assertEqual((self.season/"Example S01E02.edl").read_text(),"10.00\t28.00\t3\n")
        clock[0]+=tag.e.INTRO_RECHECK+60
        new=self.season/"Example S01E04.mkv"                          # a new neighbour: listen and look again
        new.write_bytes(b"fixture")
        os.utime(new,(1,1))
        run()
        self.assertIn("Example S01E01.mkv",heard)
        self.assertIn("Example S01E03.mkv",looked)
        clock[0]+=tag.e.INTRO_RECHECK+60
        run()
        self.assertEqual((heard,looked),([],[]))
        clock[0]+=tag.e.INTRO_RECHECK+60
        with patch.object(tag.e,"LOCAL_ANALYSIS",tag.e.LOCAL_ANALYSIS+1):   # Tag itself listens differently now
            run()
        self.assertTrue(heard and looked)

    def test_real_visual_fallback(self):
        import visual as v
        if not v.reader():
            self.skipTest("OCR not installed")
        from PIL import ImageDraw, ImageFont
        font=ImageFont.load_default(size=34)
        p=self.season/"Example S01E01.mkv"
        data=[]
        for t in range(75):
            im=Image.new("L",(512,288),110 if t<54 else 0)
            draw=ImageDraw.Draw(im)
            if 9<=t<14:
                draw.rectangle((0,0,512,288),fill=0)
                draw.text((256,144),"Example",fill=255,font=font,anchor="mm")
            if t>=54:
                draw.text((256,110),["Produced by","Directed by","Casting by"][t//3%3],fill=255,font=font,anchor="mm")
                draw.text((256,164),"Alice Winters",fill=255,font=font,anchor="mm")
            data.append(im.tobytes())
        subprocess.run(["ffmpeg","-v","error","-f","rawvideo","-pixel_format","gray","-video_size","512x288","-framerate","1","-i","pipe:0","-vf","fps=4","-c:v","ffv1","-g","4",str(p)],input=b"".join(data),check=True)
        os.utime(p,(1,1))
        result=tag.execute({"tv":str(self.tv)},"markers")
        self.assertEqual(result["summary"]["created"],1,result)
        times=p.with_suffix(".edl").read_text().splitlines()
        self.assertEqual(len(times),2,result)
        for row,expected in zip(times,[(9,14),(54,75)]):
            for value,goal in zip(row.split(),expected):
                self.assertAlmostEqual(float(value),goal,delta=1)

    def test_real_pipeline(self):
        season=self.season
        for i in range(1,4):
            v=season/('Demo S01E0%d.mkv'%i)
            parts=[(10,40+i),(35,7),(70,20+i),(20,2)]
            import random
            clips=[]
            for dur,seed in parts:
                rng=random.Random(seed)
                for j in range(dur*2):
                    clips.append("anoisesrc=d=0.5:r=11025:seed=%d,bandpass=f=%d:w=%d:t=h"%(rng.randrange(1,999999),rng.randrange(200,4200),rng.randrange(200,1400)))
            filters=';'.join(c+'[a%d]'%j for j,c in enumerate(clips))+';'+''.join('[a%d]'%j for j in range(len(clips)))+'concat=n=%d:a=1:v=0'%len(clips)
            subprocess.run(['ffmpeg','-loglevel','error','-filter_threads','1','-f','lavfi','-i',filters,'-c:a','flac',str(v)],check=True)
            os.utime(v,(1,1))

        result=tag.execute({"tv":str(self.tv)},"markers")
        self.assertEqual(result["summary"]["created"],3,result)
        for path in season.glob("*.edl"):
            segments=[list(map(float,line.split())) for line in path.read_text().splitlines()]
            self.assertEqual(len(segments),2)
            for actual,expected in zip(segments[0][:2]+segments[1][:2],[10,45,115,135]):
                self.assertAlmostEqual(actual,expected,delta=3)

    def test_detection(self):
        # Non-musical synthetic noise. Exercise the actual probe, decoder and fingerprint binary.
        video=self.season/"Example S01E01.mkv"
        subprocess.run(["ffmpeg","-loglevel","error","-f","lavfi","-i","anoisesrc=d=42:seed=54","-c:a","flac",str(video)],check=True)
        duration=tag.e.video_duration(video,self.root)
        self.assertAlmostEqual(duration,42,delta=0.5)
        self.assertGreater(len(tag.e.episode_print(video,self.root)),100)
        self.assertGreater(len(tag.e.tail_print(video,duration,self.root)[0]),100)
        for i in range(1,5):
            v=self.season/f"Example S01E0{i}.mkv"
            if i>1: v.write_bytes(b"fixture")
            os.utime(v,(1,1))
        old=v.with_suffix(".edl")
        old.write_text("1\t3\t3\n")
        import random
        def series(seed,n):
            rng=random.Random(seed)
            return [rng.getrandbits(32) for _ in range(n)]
        def prints(self,v,tail=False,duration=None):
            values=series(v.name,4800)
            if tail:
                values[-300:]=series("outro",300)
                return values,600
            a=int(v.stem[-1])*150
            values[a:a+350]=series("intro",350)
            return values
        with patch.object(tag.Library,"intro_print",prints), patch.object(tag.e,"video_duration",return_value=1200):
            result=tag.execute({"tv":str(self.tv)},"markers")
            self.assertEqual(result["summary"]["created"],3,result)
            self.assertEqual(len(video.with_suffix(".edl").read_text().splitlines()),2)
            self.assertEqual(old.read_text(),"1\t3\t3\n")
            self.assertEqual(tag.execute({"tv":str(self.tv)},"markers")["summary"]["created"],0)

class Upkeep(unittest.TestCase):
    setUp=Fixture.setUp
    cli=Fixture.cli

    """Sonarr/Radarr Activity: what is repaired by itself, what is left to judge, and the three one-item actions."""
    def apps(self,queue,files=None,movies=None,logs=(),gone=None):
        import mend,urllib.error
        gone=gone or {}
        sent=[]
        movies=movies or {}
        def call(t,name,path,method="GET",body=None):
            if method!="GET":
                sent.append((name,method,path,body))
                if method=="DELETE" and path.split("?")[0] in gone:      # an entry the app no longer has
                    raise urllib.error.HTTPError("http://x"+path,gone[path.split("?")[0]],"refused",None,None)
                return {}
            if path=="/system/status": return {"version":"1","startTime":"2026-01-01T00:00:00Z"}
            if path=="/health": return []
            if path=="/config/host": return {"logLevel":"debug"}
            if path.startswith("/log"): return {"records":list(logs) if "page=1&" in path else []}
            if path.startswith("/queue"): return {"records":queue}
            if path.startswith("/manualimport"): return (files or {}).get(path.split("downloadId=")[1].split("&")[0],[])
            if path.startswith("/movie/"): return movies[int(path.rsplit("/",1)[1])]
            if path=="/movie": return list(movies.values())
            raise AssertionError(path)
        for target,value in ((tag,"managers"),):
            pp=patch.object(target,value,return_value={"radarr":("http://x","KEY")}); pp.start(); self.addCleanup(pp.stop)
        for name,value in (("call",call),):
            pp=patch.object(mend,name,value); pp.start(); self.addCleanup(pp.stop)
        pp=patch.object(tag,"sabnzbd",return_value=None); pp.start(); self.addCleanup(pp.stop)
        return mend,sent

    def row(self,id,download,title,movie,status="completed",state="importBlocked",said="matched to movie by ID. Manual Import required."):
        return {"id":id,"downloadId":download,"title":title,"movieId":movie,"status":status,"trackedDownloadState":state,
                "trackedDownloadStatus":"warning","statusMessages":[{"title":title,"messages":[said]}]}

    def film_file(self,movie,name="film.mkv",rejections=()):
        return {"path":"/d/"+name,"quality":{},"languages":[],"movie":{"id":movie},"rejections":list(rejections)}

    def test_name_check(self):
        import mend
        film=lambda title,year,*other:{"title":title,"year":year,"alternateTitles":[{"title":o} for o in other]}
        for release,title,same in (("Friday.The.13Th.2009.2009.1080p.WEB-DL",film("Friday the 13th",2009),True),
                                   ("Nightmare.On.Elm.Street.1984.Uncut.2160p",film("A Nightmare on Elm Street",1984),True),
                                   ("Jason.X.2002.2160p",film("Jason X",2001),True),
                                   ("The.Texas.Chainsaw.Massacre.2.1986.1080p",film("The Texas Chainsaw Massacre Part 2",1986),True),
                                   ("Blade.Runner.2049.2017.2160p",film("Blade Runner 2049",2017),True),
                                   ("Some.Story.Part.I.2010.MULTi",film("Some Story: Part 1",2010),True),
                                   ("Mad.Max.3.Beyond.Thunderdome.1985",film("Mad Max Beyond Thunderdome",1985,"Mad Max 3: Beyond Thunderdome"),True),
                                   ("One.Of.The.Good.Ones.2026.1080p",film("The Chronicles of Riddick",2004),False),
                                   ("Prevenge.2017.1080p",film("Revenge",2017),False),
                                   ("Terminator.2.Judgment.Day.1997.2160p",film("Terminator 2: Judgment Day",1991),False)):
            self.assertEqual(mend.name_matches("radarr",release,title),same,release)
        self.assertTrue(mend.name_matches("sonarr","Richard.Hammonds.How.to.Build.a.Planet.S01E02.720p",{"title":"How to Build a Planet (2013)"}))
        self.assertFalse(mend.name_matches("sonarr","Another.Show.S01E02.720p",{"title":"How to Build a Planet"}))

    def test_safe_repairs_only(self):
        movies={1:{"id":1,"title":"Jason X","year":2001,"hasFile":False},2:{"id":2,"title":"Revenge","year":2017,"hasFile":False},
                3:{"id":3,"title":"Here Already","year":2000,"hasFile":True}}
        queue=[self.row(11,"A","Jason.X.2002.2160p.WEB-DL",1),self.row(12,"B","Prevenge.2017.1080p.WEB-DL",2),
               self.row(13,"C","Here.Already.2000.1080p",3,state="importPending"),
               self.row(14,"D","Gone.2001.1080p",None,status="failed",state="failed",said="Download wasn't grabbed by Radarr, skipping"),
               self.row(15,"E","Still.Coming.2020",1,status="downloading",state="downloading")]
        files={"A":[self.film_file(1),self.film_file(1,"sample.mkv",[{"reason":"Sample"}])],"B":[self.film_file(2)],"C":[]}
        logs=[{"time":"2999-01-01T00:00:00Z","message":"database is locked","logger":"x"}]
        mend,sent=self.apps(queue,files,movies,logs)
        look=self.cli("activity")
        self.assertEqual(sent,[])                                  # looking changes nothing
        part=look["radarr"]
        self.assertEqual((part["left_over"],part["dead"],part["blocked_sure"]),(["Here.Already.2000.1080p"],["Gone.2001.1080p"],["Jason.X.2002.2160p.WEB-DL"]))
        self.assertEqual([(x["id"],x["name_matches"],x["app_is_sure"]) for x in part["needs_attention"]],[("B",False,True)])
        self.assertEqual((look["repairs"],look["needs_attention"],part["database_locked_errors"]),(3,True,1))
        self.assertEqual(len(look["advice"]),2)                    # the locked database and the debug log level
        self.cli("activity","--confirm")
        imported=[b for n,m,p,b in sent if p=="/command" and b["name"]=="ManualImport"]
        self.assertEqual([[f["path"] for f in b["files"]] for b in imported],[["/d/film.mkv"]])    # the sample stays behind, the wrong film is not imported
        removed=[(p,b) for n,m,p,b in sent if m=="DELETE"]
        self.assertEqual([p.split("?")[0] for p,b in removed],["/queue/13","/queue/14"])      # one at a time, never in bulk
        self.assertTrue(all("blocklist=false" in p and b is None for p,b in removed))

    def test_entry_already_gone(self):
        """One entry the app no longer has must not stop the others from being removed (the app refuses a whole bulk request)."""
        movies={3:{"id":3,"title":"Here Already","year":2000,"hasFile":True}}
        queue=[self.row(13,"C","Here.Already.2000.1080p",3,state="importPending"),
               self.row(14,"D","Gone.2001.1080p",None,status="failed",state="failed",said="Download wasn't grabbed by Radarr, skipping"),
               self.row(16,"F","Also.Gone.2002.1080p",None,status="failed",state="failed",said="Download wasn't grabbed by Radarr, skipping")]
        mend,sent=self.apps(queue,{"C":[]},movies,gone={"/queue/13":404})
        done=self.cli("activity","--confirm")
        self.assertNotIn("problem",done["radarr"])
        self.assertEqual([p.split("?")[0] for n,m,p,b in sent if m=="DELETE"],["/queue/13","/queue/14","/queue/16"])
        self.assertIn("RefreshMonitoredDownloads",[b["name"] for n,m,p,b in sent if p=="/command"])
        del sent[:]
        mend,sent=self.apps(queue,{"C":[]},movies,gone={"/queue/13":500})       # any other refusal is still a problem
        self.assertIn("problem",self.cli("activity","--confirm")["radarr"])

    def test_one_download_or_file(self):
        movies={2:{"id":2,"title":"Revenge","year":2017,"hasFile":False},
                4:{"id":4,"title":"Broken","year":1999,"hasFile":True,"monitored":False,"path":"/data/media/Movies/Broken (1999)",
                   "movieFile":{"id":77,"relativePath":"Broken (1999).mkv","size":5e9}}}
        mend,sent=self.apps([self.row(12,"B","Prevenge.2017.1080p.WEB-DL",2)],{"B":[self.film_file(2)]},movies)
        for args in (("--reject","B"),("--import","B"),("--redownload","/Volumes/Media/Movies/Broken (1999)/Broken (1999).mkv")):
            self.assertIn("would_do",self.cli("activity",*args)["one"])
        self.assertEqual(sent,[])                                  # nothing without --confirm
        self.cli("activity","--reject","B","--confirm")
        self.assertIn("blocklist=true",sent[0][2])
        self.assertEqual(sent[1][3],{"name":"MoviesSearch","movieIds":[2]})
        del sent[:]
        self.cli("activity","--redownload","/Volumes/Media/Movies/Broken (1999)/Broken (1999).mkv","--confirm")
        self.assertEqual([(m,p) for n,m,p,b in sent],[("DELETE","/moviefile/77"),("PUT","/movie/4"),("POST","/command")])
        self.assertTrue(sent[1][3]["monitored"])
        with self.assertRaises(ValueError):
            self.cli("activity","--redownload","/Volumes/Media/Movies/Unknown (1990)/Unknown.mkv")
        with self.assertRaises(ValueError):
            self.cli("activity","--import","NOPE")

    def test_air_year_unknown_series_exact_recovery_and_rejections(self):
        import mend
        series={"id":5,"title":"Example Show","year":2001}
        ep={"id":41,"seriesId":5,"seasonNumber":22,"episodeNumber":3,"airDate":"2023-02-01","hasFile":False}
        row={"id":21,"downloadId":"d","title":"Example.Show.2023.S22E03.1080p","status":"completed",
             "trackedDownloadState":"importBlocked","trackedDownloadStatus":"warning"}
        f={"path":"/downloads/Example.Show.2023.S22E03.1080p.mkv","size":2000000,"quality":{"quality":{"id":1}},
           "languages":[{"id":1}],"rejections":[{"reason":"Unknown Series"}]}
        def check(r=row,v=f,ss=None,ee=None):
            cache={"series":[series] if ss is None else ss,5:[ep] if ee is None else ee}
            return mend.year_named_episode(tag,[r],[v],[v],cache)
        self.assertEqual(check()["episodeIds"],[41])
        self.assertEqual(check()["seriesId"],5)
        self.assertIsNone(check(r={**row,"seriesId":6}))
        self.assertIsNone(check(v={**f,"path":"/downloads/Other.Show.2023.S22E03.1080p.mkv"}))
        self.assertIsNone(check(v={**f,"rejections":[{"reason":"Unknown Series"},{"reason":"Wrong episode"}]}))
        self.assertIsNone(check(v={**f,"series":{"id":6}}))
        self.assertIsNone(check(ss=[series,{**series,"id":6}]))
        self.assertIsNone(check(ee=[{**ep,"airDate":"2022-02-01"}]))
        self.assertIsNone(check(ee=[{**ep,"hasFile":True}]))
        self.assertIsNone(check(ee=[{**ep,"episodeNumber":4}]))
        self.assertIsNone(check(ss=[{**series,"year":2023}]))

        sent=[]; commands=[]
        def call(t,name,path,method="GET",body=None):
            if method!="GET":
                sent.append((method,path,body));return {"id":77}
            if path in ("/system/status","/config/host"):return {}
            if path=="/health":return []
            if path.startswith("/log"):return {"records":[]}
            if path.startswith("/queue"):return {"records":[row]}
            if path.startswith("/manualimport"):return [f]
            if path=="/series":return [series]
            if path=="/episode?seriesId=5":return [ep]
            if path=="/command":return commands
            raise AssertionError(path)
        with patch.object(mend,"call",side_effect=call):
            preview=mend.look(tag,"sonarr",False)
            self.assertEqual(preview["blocked_sure"],[row["title"]])
            self.assertEqual(sent,[])
            commands.append({"status":"started"})
            self.assertEqual(len(mend.look(tag,"sonarr",True)["retry_pending"]),1)
            self.assertEqual(sent,[])
            commands.clear()
            self.assertEqual(mend.look(tag,"sonarr",True)["blocked_sure"],[row["title"]])
            self.assertEqual(len(sent),1)
            self.assertEqual(sent[0][2]["files"][0]["episodeIds"],[41])

    def test_partially_imported_pack_requires_every_exact_missing_episode(self):
        import mend
        series={"id":5,"title":"Example Show","year":2001}
        release="Example Show [2001] S07 1080p"
        eps=[{"id":i,"seriesId":5,"seasonNumber":7,"episodeNumber":i,"hasFile":i==1,"title":title}
             for i,title in enumerate(("First Day","Second Day","Third Day"),1)]
        group=[{"episodeId":e["id"],"seriesId":5,"downloadId":"d","status":"completed","title":release} for e in eps]
        fs=[{"series":series,"episodes":[e],"path":"/downloads/Example.Show.S07E%02d.%s.1080p.mkv"%(e["episodeNumber"],e["title"].replace(" ",".")),
             "quality":{"quality":{"id":1}},"languages":[{"id":1}],"size":2000000,
             "rejections":[{"reason":"Episode 7x%02d was not found in the grabbed release: %s"%(e["episodeNumber"],release)}]}
            for e in eps[1:]]
        def check(files=fs,rows=group,records=eps):
            return mend.verified_season_pack(tag,rows,files,files,series,{5:records})
        self.assertEqual([i["episodeIds"] for i in check()],[[2],[3]])
        self.assertIsNone(check(files=fs[:1]))
        self.assertIsNone(check(files=[fs[0],fs[0]]))
        self.assertIsNone(check(files=[fs[0],{**fs[1],"path":"/downloads/Example.Show.S07E03.Wrong.Title.1080p.mkv"}]))
        self.assertIsNone(check(files=[fs[0],{**fs[1],"rejections":[{"reason":"Different episode"}]}]))
        self.assertIsNone(check(records=[eps[0],eps[1],{**eps[2],"hasFile":True}]))
        self.assertIsNone(check(rows=[group[0],{**group[1],"seriesId":9},group[2]]))
        self.assertIsNone(check(files=[fs[0],{**fs[1],"size":0}]))

    def test_sonarr_missing_database_record_requests_only_targeted_rescan(self):
        import mend
        tag.save_config({"roots":self.roots})
        f=self.season/"Example - S01E01.mkv"
        with f.open("wb") as h:
            h.truncate(2*1024*1024)
        os.utime(f,(1,1))
        row={"id":21,"downloadId":"download-A","title":"Example.S01E01.1080p","seriesId":5,"episodeId":41,
             "status":"completed","trackedDownloadState":"importBlocked","trackedDownloadStatus":"warning",
             "statusMessages":[{"messages":["Failed to import episode"]}]}
        owner={"id":5,"title":"Example","path":"/remote/TV/Example"}
        ep={"id":41,"seriesId":5,"hasFile":False,"seasonNumber":1,"episodeNumber":1}
        commands=[];sent=[]
        def call(t,name,path,method="GET",body=None):
            if method!="GET":
                sent.append((method,path,body)); return {"id":77}
            if path=="/system/status":return {}
            if path=="/health":return []
            if path=="/config/host":return {"logLevel":"info"}
            if path.startswith("/log"):return {"records":[]}
            if path.startswith("/queue"):return {"records":[row]}
            if path.startswith("/manualimport"):return []
            if path=="/series/5":return owner
            if path=="/episode/41":return ep
            if path=="/command":return commands
            raise AssertionError(path)
        with patch.object(mend,"call",side_effect=call),patch.object(tag,"managers",return_value={"sonarr":("http://test","key")}),patch.object(tag,"sabnzbd",return_value=None):
            preview=self.cli("activity")["sonarr"]
            self.assertEqual(len(preview["rescan_pending"]),1)
            self.assertEqual(preview["needs_attention"],[])
            self.assertEqual(sent,[])
            applied=self.cli("activity","--confirm")["sonarr"]
            self.assertEqual(applied["rescan_started"],{"series_id":5,"command_id":77})
            self.assertEqual(sent,[("POST","/command",{"name":"RescanSeries","seriesId":5})])
            commands.append({"name":"RescanSeries","status":"started","body":{"seriesId":5}})
            self.cli("activity","--confirm")
            self.assertEqual(len(sent),1)
            ep["hasFile"]=True
            self.cli("activity","--confirm")
            self.assertTrue(any(m=="DELETE" and "blocklist=false" in p for m,p,b in sent))
            self.assertTrue(f.exists())
            # Incorrect or missing file cannot trigger a rescan.
            ep["hasFile"]=False
            f.unlink()
            self.assertEqual(self.cli("activity")["sonarr"]["rescan_pending"],[])
            self.assertEqual(len(self.cli("activity")["sonarr"]["needs_attention"]),1)

    def test_download_preview_error_waits_for_retry(self):
        import mend,urllib.error
        row=self.row(11,"A","Example.2000",1)
        mend,sent=self.apps([row],movies={1:{"id":1,"title":"Example","year":2000,"hasFile":False}})
        original=mend.call
        def call(t,name,path,method="GET",body=None):
            if path.startswith("/manualimport"):
                raise urllib.error.HTTPError("http://test",502,"busy",None,None)
            return original(t,name,path,method,body)
        with patch.object(mend,"call",side_effect=call):
            part=self.cli("activity","--confirm")["radarr"]
        self.assertEqual(len(part["retry_pending"]),1)
        self.assertEqual(part["needs_attention"],[])
        self.assertEqual(sent,[])

    def test_download_deferral_is_owned_by_scheduled_upkeep(self):
        import inbox
        tag.save_config({"auto":{"upkeep":True,"notify":"example transport"}})
        inbox.downloads(tag.STATE,{"sonarr":{"needs_attention":[{"id":"A","release":"Example"}]}})
        item=inbox.key("download","A")
        with patch.dict(os.environ,{"TAG_INBOX_DEFER_NOTIFY":"1"}),patch.object(tag.care,"alert") as direct:
            result=self.cli("inbox","--leave",item,"--why","Sonarr preview HTTP 502")
            self.assertEqual(len(result["for_the_person"]),1)
            direct.assert_not_called()
        self.assertEqual(inbox.pending_notifications(tag.STATE),[])

    def test_upkeep_setting_and_listener(self):
        tag.save_config({"roots":self.roots,"default":"audit","managers":{"radarr":"http://x"}})
        self.assertIn("app_upkeep",self.cli("setup")["still_to_ask"])
        self.assertTrue(self.cli("auto","--upkeep","on","--replace-problems","on")["auto"]["upkeep"])
        setup=self.cli("setup")
        self.assertNotIn("app_upkeep",setup["still_to_ask"])
        self.assertEqual(setup["saved"]["app_upkeep"],{"upkeep":True,"replace_problems":True})
        import listen
        told=[]
        report={"repairs":2,"radarr":{"needs_attention":[{"release":"Prevenge.2017"}]}}
        now=[time.time()]
        listener=listen.Listener(self.root/"state",lambda:self.roots,lambda folder:None,lambda since:[],settings=lambda:{"upkeep":True,"notify":"x"},
                                 notify=lambda text:told.append(text) or True,shares=lambda:{},upkeep=lambda:report,clock=lambda:now[0])
        listener.data["hello"]="x"
        listener.care(); listener.care()
        self.assertEqual(len([x for x in told if "need a look" in x]),0)
        for _ in range(2):
            now[0]+=listen.RETRY+1
            listener.care()
        self.assertEqual(len([x for x in told if "need a look" in x]),1)       # one alert after three spaced checks
        now[0]+=listen.RETRY+1
        listener.care()
        self.assertEqual(len([x for x in told if "need a look" in x]),1)
        self.assertTrue(any("upkeep: 2 repair" in line for line in listener.data["log"]))

class StandInFanart(unittest.TestCase):
    setUp=Fixture.setUp

    def test_no_background_anywhere_gets_a_plain_one_until_a_real_one_turns_up(self):
        place=str(self.title)
        picture=self.title/"fanart.jpg"
        buffer=io.BytesIO()
        Image.new("RGB",(1920,1080),(200,10,10)).save(buffer,"JPEG")
        real=buffer.getvalue()
        offers={"candidates":[],"sources":{"TMDB":{}}}
        with tag.contextlib.closing(tag.Library(root=self.movies,tv_root=False,data_dir=tag.STATE,auto_fetch=False)) as app, \
             patch.object(tag.e.App,"art_options",side_effect=lambda *a,**k:offers), \
             patch.object(tag.e.Services,"download_fanart",return_value=real):
            app.scan()
            m=app._all()[0]
            self.assertIs(app.auto_art(m["id"],"fanart"),True)
            self.assertTrue(tag.visual.is_stand_in(picture))
            with Image.open(picture) as made:
                self.assertEqual(made.size,(1920,1080))
            self.assertEqual(list(tag.stand_ins()),[place])
            known=tag.stand_ins()
            self.assertFalse(tag.replace_stand_in(app,m,place,known,now=known[place]+60))       # asked once a day at most
            self.assertFalse(tag.replace_stand_in(app,m,place,known,now=known[place]+90000))    # still nothing to be had
            offers["candidates"]=[{"id":"x","url":"https://image.tmdb.org/x.jpg"}]
            self.assertTrue(tag.replace_stand_in(app,m,place,known,now=known[place]+90000))
            self.assertEqual(picture.read_bytes(),real)
            self.assertEqual(tag.stand_ins(),{})
            # A picture the person put in themselves is theirs: the record is dropped and nothing is replaced.
            picture.write_bytes(tag.visual.stand_in_fanart())
            tag.stand_ins(add={place:0})
            picture.write_bytes(real)
            self.assertFalse(tag.replace_stand_in(app,m,place,tag.stand_ins(),now=10**10))
            self.assertEqual(tag.stand_ins(),{})
            # A provider that could not be asked is an error, not "none": no plain picture then.
            picture.unlink()
            app.get(m["id"])
            with patch.object(tag.e.App,"auto_art",side_effect=tag.e.TagError("down",503)):
                with self.assertRaises(tag.e.TagError):
                    app.auto_art(m["id"],"fanart")
            self.assertFalse(picture.exists())

class Trailers(unittest.TestCase):
    setUp=Fixture.setUp
    cli=Fixture.cli

    def test_trailer_ranking_prefers_official_red_band_then_hd(self):
        import engine
        def row(key, name, size, official=True):
            return dict(key=key, name=name, size=size, official=official, site="YouTube", type="Trailer")
        regular = row("abcdefghijk", "Official Trailer", 480)
        hd = row("abcdefghijL", "Official Trailer HD", 1080)
        red = row("abcdefghijM", "Official Red-Band Trailer", 720)
        unofficial = row("abcdefghijN", "Redband Trailer", 1080, False)
        videos = {"results": [regular, hd, unofficial, red]}
        base = "https://www.youtube.com/watch?v="
        self.assertEqual(engine.tmdb_videos(videos), [red["key"], hd["key"], regular["key"], unofficial["key"]])
        self.assertEqual(engine.preferred_trailer_link(videos, base+regular["key"]), base+red["key"])
        self.assertEqual(engine.preferred_trailer_link({"results":[regular,hd]}, base+regular["key"]), base+hd["key"])
        self.assertEqual(engine.preferred_trailer_link({"results":[regular,hd]}, base+"12345678901"), base+"12345678901")

    def test_download_high_resolution_source_converts_incompatible_codecs(self):
        import trailers
        calls = []
        with tempfile.TemporaryDirectory() as work:
            def run(command, **kwargs):
                calls.append(command)
                if command[0] == "yt-dlp":
                    (Path(work)/"source.mkv").write_bytes(b"source")
                else:
                    Path(command[-1]).write_bytes(b"compatible")
                return types.SimpleNamespace(returncode=0, stderr="", stdout="")
            with patch.object(trailers, "tools", return_value=("yt-dlp",None)), patch.object(trailers, "probe", return_value=("vp9","opus",100)):
                made, why = trailers.download("https://youtu.be/abcdefghijk", work, run=run)
            self.assertEqual(why, "")
            self.assertEqual(made.read_bytes(), b"compatible")
            self.assertNotIn("avc1", calls[0][calls[0].index("-f")+1])
            self.assertIn("height", calls[0][calls[0].index("-S")+1])
            self.assertIn("libx264", calls[1])
            self.assertIn("aac", calls[1])

    def test_unavailable_redband_falls_back_to_original_link(self):
        import trailers
        calls=[]
        def get(link,work):
            calls.append(link)
            if link.endswith("redband1234"):
                return None,"Video unavailable"
            made=Path(work)/"trailer.mp4"; made.write_bytes(b"video")
            return made,""
        with patch.object(trailers,"tools",return_value=("yt-dlp",None)):
            titles=self.titles(1)
            out=trailers.fetch(titles,tag.STATE,sleep=lambda _:None,get=get,check=lambda p:("h264","aac",100),
                               prefer=lambda nfo,link:"https://www.youtube.com/watch?v=redband1234")
            self.assertEqual(len(out["saved"]),1)
            self.assertEqual(calls,["https://www.youtube.com/watch?v=redband1234","https://www.youtube.com/watch?v=RDwYC3W-Fm0"])
            self.assertIn("RDwYC3W-Fm0",titles[0][1].read_text())

    def test_only_video_site_links_are_followed(self):
        import trailers
        yt="https://www.youtube.com/watch?v=RDwYC3W-Fmc"
        for text in ("plugin://plugin.video.youtube/play/?video_id=RDwYC3W-Fmc","plugin://plugin.video.youtube/?action=play_video&videoid=RDwYC3W-Fmc",
                     "https://www.youtube.com/watch?v=RDwYC3W-Fmc&t=3","https://youtu.be/RDwYC3W-Fmc","https://www.youtube.com/embed/RDwYC3W-Fmc"):
            self.assertEqual(trailers.video_link(text),yt,text)
        self.assertEqual(trailers.video_link("https://player.vimeo.com/video/123456789"),"https://vimeo.com/123456789")
        for text in ("","plugin://plugin.video.youtube/play/?video_id=","https://example.com/watch?v=RDwYC3W-Fmc","file:///etc/passwd",
                     "https://youtube.com.evil.example/watch?v=RDwYC3W-Fmc","--exec rm","https://user:pw@youtube.com/watch?v=RDwYC3W-Fmc"):
            self.assertIsNone(trailers.video_link(text),text)

    def titles(self,count):
        out=[]
        for i in range(count):
            folder=self.movies/("Film %d (2000)"%i)
            folder.mkdir()
            (folder/"movie.nfo").write_text("<movie><title>x</title><trailer>https://youtu.be/RDwYC3W-Fm%d</trailer></movie>"%i)
            out.append((folder,folder/"movie.nfo"))
        return out

    def test_fetch_saves_once_and_remembers(self):
        import trailers
        asked=[]
        def get(link,work):
            asked.append(link)
            if link.endswith("1"):
                return None,"Video unavailable"
            made=Path(work)/"trailer.mp4"; made.write_bytes(b"video")
            return made,""
        run=lambda titles,limit=None,clock=1000:trailers.fetch(titles,tag.STATE,limit,sleep=lambda s:None,get=get,check=lambda p:("h264","aac",120.0),now=lambda:clock)
        with patch.object(trailers,"tools",return_value=("yt-dlp",None)):
            titles=self.titles(4)
            (titles[2][0]/"Film 2 (2000)-trailer.mkv").write_bytes(b"theirs")      # the person's own trailer counts
            titles[3][1].write_text("<movie><title>x</title></movie>")            # no link
            first=run(titles)
            self.assertEqual([Path(p).parent.name for p in first["saved"]],["Film 0 (2000)"])
            self.assertEqual([r["title"] for r in first["not_available"]],["Film 1 (2000)"])
            self.assertEqual((titles[0][0]/"trailer.mp4").read_bytes(),b"video")
            self.assertFalse((titles[2][0]/"trailer.mp4").exists())
            self.assertEqual(len(asked),2)
            self.assertEqual([x.name for x in titles[0][0].iterdir() if x.name.startswith(".")],[])    # no part file left
            run(titles)
            self.assertEqual(len(asked),2)                         # nothing asked again the next day
            run(titles,clock=1000+8*86400)
            self.assertEqual(len(asked),3)                         # the missing one is tried again after a week
            more=self.titles(0)
            extra=[]
            for i in (5,6,7):
                folder=self.movies/("More %d (2001)"%i); folder.mkdir()
                (folder/"movie.nfo").write_text("<movie><trailer>https://youtu.be/RDwYC3W-Fm%d</trailer></movie>"%i)
                extra.append((folder,folder/"movie.nfo"))
            capped=run(extra,limit=2)
            self.assertEqual((len(capped["saved"]),capped["waiting"]),(2,1))
        with patch.object(trailers,"tools",return_value=(None,None)):
            self.assertIn("trailer-tools",trailers.fetch(titles,tag.STATE)["setup_required"])

    def test_sign_in_is_used_only_when_chosen_and_needed(self):
        import trailers
        calls=[]
        def get(link,work,browser=None):
            calls.append(browser)
            if browser is None and len([c for c in calls if c is None])>1:
                return None,"Sign in to confirm you're not a bot"
            made=Path(work)/"trailer.mp4"; made.write_bytes(b"video")
            return made,""
        run=lambda titles,browser:trailers.fetch(titles,tag.STATE,sleep=lambda s:None,get=get,check=lambda p:("h264","aac",120.0),browser=browser)
        with patch.object(trailers,"tools",return_value=("yt-dlp",None)):
            out=run(self.titles(5),"chrome")
        # first one plain; then two refused and retried signed in; after that signed in from the start
        self.assertEqual(calls,[None,None,"chrome",None,"chrome","chrome","chrome"])
        self.assertEqual((len(out["saved"]),out["signed_in"],out["not_available"]),(5,4,[]))
        self.assertIn("--cookies-from-browser",str(trailers.download.__code__.co_consts))
        captured=[]
        fake=lambda command,**k:captured.append(command) or types.SimpleNamespace(returncode=1,stderr="ERROR: no",stdout="")
        with patch.object(trailers,"tools",return_value=("yt-dlp",None)):
            trailers.download("https://youtu.be/x",str(self.movies),run=fake,browser="not-a-browser; rm")
            trailers.download("https://youtu.be/x",str(self.movies),run=fake,browser="chrome")
        self.assertNotIn("--cookies-from-browser",captured[0])
        self.assertEqual(captured[1][captured[1].index("--cookies-from-browser")+1],"chrome")
        self.assertEqual(self.cli("auto","--trailer-sign-in","chrome")["auto"]["trailer_sign_in"],"chrome")
        self.assertEqual(self.cli("auto","--trailer-sign-in","off")["auto"]["trailer_sign_in"],"off")

    def test_browser_denial_pauses_and_retries_without_weekly_cache(self):
        import trailers
        now = [10000]
        blocked = [True]
        calls = []
        def get(link, work, browser=None):
            calls.append(browser)
            if not browser:
                return None, "Sign in to confirm you're not a bot"
            if blocked[0]:
                return None, "could not find chrome cookies database"
            made = Path(work) / "trailer.mp4"
            made.write_bytes(b"video")
            return made, ""
        titles = self.titles(3)
        memory = tag.STATE / "trailers.json"
        memory.write_text(json.dumps({str(titles[0][0]): {"nfo": str(titles[0][1].stat().st_mtime_ns),
                  "tried": now[0] - 1000, "why": "could not find chrome cookies database"}}))
        def run():
            return trailers.fetch(titles, tag.STATE, sleep=lambda _:None, get=get,
                                  check=lambda p:("h264","aac",120), now=lambda:now[0], browser="chrome")
        with patch.object(trailers, "tools", return_value=("yt-dlp",None)):
            self.assertEqual(trailers.health(tag.STATE)["browser_retry_pending"],1)
            self.assertIn("paused", run())
            self.assertEqual(calls, [None,"chrome"])
            self.assertEqual(trailers.health(tag.STATE)["attempts"],1)
            self.assertIn("paused", run())
            self.assertEqual(len(calls),2)
            now[0] += trailers.ACCESS_RETRY + 1
            blocked[0] = False
            self.assertEqual(len(run()["saved"]),3)
            health = trailers.health(tag.STATE)
            self.assertNotIn("problem", health)
            self.assertEqual(health["browser_retry_pending"],0)
            self.assertEqual(health["saved"],3)

    def test_three_refusals_pause_the_rest(self):
        import trailers
        asked=[]
        def get(link,work):
            asked.append(link)
            return None,"Sign in to confirm you're not a bot"
        with patch.object(trailers,"tools",return_value=("yt-dlp",None)):
            titles=self.titles(5)
            out=trailers.fetch(titles,tag.STATE,sleep=lambda s:None,get=get,check=None)
            self.assertIn("paused",out)
            self.assertEqual(len(asked),3)
            trailers.fetch(titles[:1],tag.STATE,sleep=lambda s:None,get=get,check=None)
            self.assertEqual(len(asked),4)                         # refused is not "missing": asked again next run

    def test_kind_is_optional_and_runs_after_details(self):
        import trailers
        kinds=self.cli("kinds")["kinds"]
        self.assertEqual((kinds["trailer"]["fill"],kinds["fanart"]["fill"]),(False,True))
        tag.save_config({"roots":{"movie":str(self.movies)},"default":"fill"})
        self.assertIn("trailers",self.cli("setup")["still_to_ask"])
        self.assertTrue(self.cli("kinds","--on","trailer")["kinds"]["trailer"]["fill"])
        self.assertNotIn("trailers",self.cli("setup")["still_to_ask"])
        self.assertEqual(self.cli("setup")["saved"]["optional_kinds_on"],["trailer"])
        (self.title/"movie.nfo").write_text("<movie><title>Test</title><trailer>https://youtu.be/RDwYC3W-Fmc</trailer></movie>")
        def get(link,work):
            made=Path(work)/"trailer.mp4"; made.write_bytes(b"video")
            return made,""
        real=trailers.fetch
        with patch.object(trailers,"tools",return_value=("yt-dlp",None)), \
             patch.object(trailers,"fetch",side_effect=lambda *a,**k:real(*a,sleep=lambda s:None,get=get,check=lambda p:("h264","aac",100.0))):
            out=self.cli("trailers","--movies",str(self.movies))
        self.assertEqual(out["trailers"]["saved"],1)
        self.assertEqual(out["summary"]["created"],1)
        self.assertTrue((self.title/"trailer.mp4").exists())
        self.assertIn("<trailer>https://youtu.be/RDwYC3W-Fmc</trailer>",(self.title/"movie.nfo").read_text())      # the link stays
        listed=self.cli("remove","--kind","trailer","--movies",str(self.movies))
        self.assertIn("trailer.mp4",json.dumps(listed))
        self.assertEqual(self.cli("audit","--movies",str(self.movies))["summary"]["movie"],1)                     # still one movie, not two videos

class MarkersLast(unittest.TestCase):
    setUp=Fixture.setUp

    def test_a_run_hands_the_library_back_before_markers(self):
        import fcntl,threading,listen
        class Record:
            data={}
            moved=None
            def move(self,kind,note): self.moved=kind
            def write(self,force=False,**changes): self.data.update(changes)
        saved=[]
        record=Record()
        lock=(tag.STATE/"lock").open("a")
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)                               # a full run holds the library
        try:
            with patch.multiple(tag,MAIN_LOCK=lock,LANE=None,SIDE=False,KIND=""):
                self.assertFalse(tag.free("lock"))
                self.assertTrue(tag.step_aside(record,lambda:saved.append(1)))       # ...until it reaches markers
                self.assertEqual((record.moved,tag.KIND,tag.SIDE,saved),("-markers","-markers",True,[1]))
                self.assertTrue(tag.free("lock"))                                    # now anything can start at once
                self.assertFalse(tag.free("lock-markers"))
                self.assertTrue(listen.running(tag.STATE,"lock-markers"))            # and the listener leaves markers to it
                self.assertFalse(listen.running(tag.STATE))
                # Another run starts: the marker work stands back until it has ended.
                other=(tag.STATE/"lock").open("a")
                tag.claim(other)
                done=[]
                waiting=threading.Thread(target=lambda:(tag.stand_back(record),done.append(1)))
                nap=time.sleep
                with patch.object(tag.time,"sleep",lambda s:nap(0.02)):
                    waiting.start()
                    nap(0.2)
                    self.assertEqual((done,"paused" in record.data),([],True))
                    other.close()
                    waiting.join(5)
                self.assertEqual((done,"paused" in record.data),([1],False))
                tag.LANE.close()
            with patch.multiple(tag,MAIN_LOCK=lock,LANE=None,SIDE=False,KIND=""), patch.object(tag,"claim",side_effect=OSError(35,"busy")):
                self.assertFalse(tag.step_aside(record,lambda:None))                 # markers already being made elsewhere: skipped
        finally:
            lock.close()

    def test_an_old_stop_does_not_end_a_new_run(self):
        (tag.STATE/"stop-request").write_text("x")
        with patch.object(tag,"BEGAN",time.time()+60):
            self.assertFalse(tag.stop_requested())
        with patch.object(tag,"BEGAN",time.time()-60):
            self.assertTrue(tag.stop_requested())

    def test_trailers_and_markers_commands_do_not_take_the_library(self):
        import fcntl,subprocess
        launcher=Path(tag.__file__).resolve().parents[2]/"run"
        env={**os.environ,"TAG_STATE_DIR":str(tag.STATE)}
        if "TAG_STATE_DIR" not in Path(tag.__file__).read_text():
            self.skipTest("no state folder override")
        with (tag.STATE/"lock").open("a") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            for action in ("trailers","markers"):
                done=subprocess.run([str(launcher),action,"--movies",str(self.movies)],capture_output=True,text=True,env=env)
                self.assertNotIn("temporarily unavailable",done.stderr,action)
                self.assertEqual(json.loads(done.stdout)["action"],action)
            done=subprocess.run([str(launcher),"audit","--movies",str(self.movies)],capture_output=True,text=True,env=env)
            self.assertIn("Resource temporarily unavailable",done.stderr)          # an ordinary run still takes turns


class ListenerStart(unittest.TestCase):
    setUp=Fixture.setUp

    def test_plain_run_starts_a_set_up_listener_unless_paused(self):
        calls=[]
        ok=lambda:calls.append(1) or types.SimpleNamespace(returncode=0,stdout="",stderr="")
        plist=self.root/"listener.plist"
        with patch.object(tag,"LISTENER_PLIST",plist),patch.object(sys,"platform","darwin"):
            self.assertIsNone(tag.wake_listener(ok))                    # never set up: nothing starts
            plist.write_text("x")
            with patch.object(tag.listen,"status",return_value={"running":True}):
                self.assertIsNone(tag.wake_listener(ok))                # already running
            with patch.object(tag.listen,"status",return_value={"running":False}):
                (tag.STATE/"listener-paused").write_text("2026-01-01 10:00:00")
                self.assertIn("paused",tag.wake_listener(ok))           # paused on purpose: left alone
                self.assertEqual(calls,[])
                (tag.STATE/"listener-paused").unlink()
                self.assertEqual(tag.wake_listener(ok),"was not running; started")
                self.assertEqual(calls,[1])
                bad=lambda:types.SimpleNamespace(returncode=1,stdout="",stderr="Bad request")
                self.assertIn("could not be started (Bad request)",tag.wake_listener(bad))


class Inbox(unittest.TestCase):
    """What the listener cannot settle waits in the inbox for any assistant; the listener may start one."""
    setUp=Fixture.setUp
    cli=Fixture.cli

    def report(self,*downloads,problem=None):
        return {"radarr":{"problem":problem} if problem else {"needs_attention":[{"id":d,"release":"Some.Film.2001.1080p","state":"importBlocked",
                "why":"Manual Import required.","matched_to":"Some Film (2001)"} for d in downloads]}}

    def test_downloads_come_and_go_with_the_apps(self):
        import inbox
        self.assertEqual(inbox.downloads(tag.STATE,self.report("A","B"),now=100),2)
        self.assertEqual(inbox.downloads(tag.STATE,self.report("A","B"),now=200),0)          # the same ones are not new again
        out=self.cli("inbox")
        self.assertEqual([(row["kind"],row["about"],row["in"]) for row in out["waiting"]],[("download","A","radarr"),("download","B","radarr")])
        self.assertTrue(any("the person decides" in step for step in out["waiting"][0]["how"]))   # no standing yes: no reject
        self.cli("auto","--replace-problems","on")
        self.assertTrue(any("--reject A --confirm" in step for step in self.cli("inbox")["waiting"][0]["how"]))
        inbox.downloads(tag.STATE,self.report(problem="no answer"),now=300)                    # the app is away: nothing is forgotten
        self.assertEqual(len(self.cli("inbox")["waiting"]),2)
        inbox.downloads(tag.STATE,self.report("B"),now=400)                                    # A was settled in the app
        self.assertEqual([row["about"] for row in self.cli("inbox")["waiting"]],["B"])
        with patch.object(tag,"managers",return_value={"radarr":("http://x","KEY")}),patch.object(tag.mend,"activity",return_value={"one":{}}):
            self.cli("activity","--reject","B")                                                  # only looked at: it stays
            self.assertEqual(len(self.cli("inbox")["waiting"]),1)
            self.cli("activity","--reject","B","--confirm")
        self.assertEqual(self.cli("inbox")["waiting"],[])

    def test_logos_and_pictures_from_a_run_nobody_watched(self):
        import inbox,visual
        (self.title/"fanart.jpg").write_bytes(b"picture")
        plain=self.tv/"Example"
        (plain/"fanart.jpg").write_bytes(visual.STAND_IN_MARK)
        rows=[{"path":str(self.title),"created":["fanart.jpg","poster.jpg"],"logo":"needs artwork","references":["poster.jpg"]},
              {"path":str(plain),"created":["fanart.jpg","clearlogo.png"],"logo":"fanart.tv","logo_check":"lettering not confirmed"},
              {"path":str(self.root/"other"),"created":[],"logo":"review provider failure"}]
        self.assertEqual(inbox.rows(tag.STATE,rows,now=100),3)
        self.assertEqual(inbox.rows(tag.STATE,rows,now=200),0)
        out=self.cli("inbox")["waiting"]
        self.assertEqual(sorted((row["kind"],row["about"]) for row in out),sorted([("logo",str(self.title)),("look",str(self.title/"fanart.jpg")),
                                                                                    ("look",str(plain/"clearlogo.png"))]))   # Tag's plain background needs no look
        look=next(row for row in out if row["about"].endswith("fanart.jpg"))
        self.assertIn("./run inbox --settled "+look["id"],look["how"][1])
        self.assertEqual(self.cli("inbox","--settled",look["id"])["waiting"].__len__(),2)
        (self.title/"clearlogo.png").write_bytes(b"logo")                                      # a logo that is there settles its item
        self.assertEqual([row["kind"] for row in self.cli("inbox")["waiting"]],["look"])
        with self.assertRaises(SystemExit):
            self.cli("inbox","--settled","nope")

    def test_set_aside_for_the_person(self):
        import inbox
        inbox.downloads(tag.STATE,self.report("A"),now=100)
        item=self.cli("inbox")["waiting"][0]["id"]
        with self.assertRaises(SystemExit):
            self.cli("inbox","--leave",item)                                                    # a reason is required
        sent=[]
        self.cli("auto","--notify","/bin/echo")
        with patch.object(tag.care,"alert",lambda command,text:sent.append((command,text))):
            out=self.cli("inbox","--leave",item,"--why","Two films share this name")
        self.assertEqual((out["waiting"],out["for_the_person"][0]["why"]),([],"Two films share this name"))
        self.assertIn("Two films share this name",sent[0][1])
        self.assertEqual(inbox.to_offer(tag.STATE,now=10**9),[])                               # no assistant is started for it again
        self.assertEqual(inbox.counts(tag.STATE),{"waiting":0,"for_the_person":1,"see":"./run inbox"})
        inbox.downloads(tag.STATE,self.report("A"),now=500)                                    # still in the app: still set aside
        self.assertEqual(len(self.cli("inbox")["for_the_person"]),1)

    def test_listener_starts_the_assistant_only_for_something_new(self):
        import inbox,listen
        now=[1000.0]
        started=[]
        class Job:
            code=None
            def poll(self): return self.code
            def kill(self): self.code=-9
            def wait(self): pass
        job=Job()
        command=["/usr/bin/true --flag"]
        helper=inbox.Assistant(tag.BASE,tag.STATE,lambda:command[0],clock=lambda:now[0],start=lambda argv:started.append(argv) or job)
        report=[self.report()]
        worker=listen.Listener(tag.STATE,lambda:self.roots,lambda folder:("done",""),lambda since:[],clock=lambda:now[0],
                               settings=lambda:{"upkeep":True},upkeep=lambda:report[0],helper=helper,shares=lambda:{})
        worker.step()
        self.assertEqual(started,[])                                                            # an empty inbox starts nobody
        report[0]=self.report("A","B")
        now[0]+=listen.CATCH_UP+1
        worker.step()
        self.assertEqual(len(started),1)
        self.assertEqual(started[0][:2],["/usr/bin/true","--flag"])
        self.assertIn("2 item(s)",started[0][2])                                                # the request is the last argument
        now[0]+=listen.CATCH_UP+1
        worker.step()
        self.assertEqual(len(started),1)                                                        # still working: one at a time
        job.code=0
        now[0]+=listen.CATCH_UP+1
        worker.step()
        self.assertEqual(len(started),1)                                                        # the same items, the same day: not again
        self.assertTrue(any("assistant ended; 2 item(s) still waiting" in line for line in worker.data["log"]))
        report[0]=self.report("A","B","C")
        now[0]+=listen.CATCH_UP+1
        worker.step()
        self.assertEqual(len(started),2)
        self.assertIn("1 item(s)",started[1][2])                                                # only the new one counts
        job.code=1
        for day in range(5):                                                                    # never more than three times for one item
            now[0]+=86400+1
            worker.step(); job.code=1
        self.assertEqual(len(started),4)
        command[0]=None
        report[0]=self.report("A","B","C","D")
        now[0]+=86400+1
        worker.step()
        self.assertEqual(len(started),4)                                                        # no assistant named: the inbox just waits
        self.assertEqual(len(self.cli("inbox")["waiting"]),4)

    def test_assistant_runs_a_real_command_and_is_stopped_when_it_hangs(self):
        import inbox
        now=[0.0]
        script=self.root/"helper.sh"
        script.write_text('#!/bin/sh\nprintf "%s" "$2" > "$1"\n')
        script.chmod(0o755)
        helper=inbox.Assistant(self.root,tag.STATE,lambda:"%s %s"%(shlex.quote(str(script)),shlex.quote(str(self.root/"asked.txt"))),clock=lambda:now[0])
        self.assertTrue(helper.ready())
        helper.start(3)
        self.assertFalse(helper.ready())
        helper.job.wait()
        self.assertEqual(helper.poll(),"ended")
        self.assertEqual((self.root/"asked.txt").read_text(),inbox.PROMPT%3)
        script.write_text("#!/bin/sh\nexec sleep 600\n")
        helper.start(1)
        self.assertIsNone(helper.poll())
        now[0]+=inbox.RUN_LIMIT+1
        self.assertIn("stopped after 2 hours",helper.poll())
        self.assertTrue(helper.ready())

    def test_an_import_handled_by_the_listener_feeds_the_inbox(self):
        import listen
        launcher=self.root/"run"
        launcher.write_text("#!/bin/sh\ncat <<'END'\n"+json.dumps({"titles":[{"path":str(self.title),"type":"movie","created":["movie.nfo"],"issues":[],"logo":"needs artwork","references":[]}]})+"\nEND\n")
        launcher.chmod(0o755)
        self.assertEqual(listen.run_tag(launcher,state=tag.STATE)(str(self.title)),("done","1 files made"))
        self.assertEqual([(row["kind"],row["about"]) for row in self.cli("inbox")["waiting"]],[("logo",str(self.title))])
        # Announced once it is whole: the person's command gets one line. Not with a problem, and not when nothing was made.
        said=self.root/"said.txt"
        teller=self.root/"tell"
        teller.write_text("#!/bin/sh\nprintf '%s\\n' \"$1\" >> '"+str(said)+"'\n")
        teller.chmod(0o755)
        import shlex
        how=lambda:{"announce":shlex.quote(str(teller))}
        run=listen.run_tag(launcher,settings=how,state=tag.STATE)
        self.assertEqual(run(str(self.title))[0],"done")
        self.assertEqual(said.read_text(),"Added: "+self.title.name+"\n")
        launcher.write_text("#!/bin/sh\ncat <<'END'\n"+json.dumps({"titles":[{"path":str(self.title),"created":[],"issues":[]}]})+"\nEND\n")
        listen.run_tag(launcher,settings=how,state=tag.STATE)(str(self.title))
        show=self.season.parent
        launcher.write_text("#!/bin/sh\ncat <<'END'\n"+json.dumps({"titles":[{"path":str(show),"type":"tv","created":["Show - S02E03 - Name.nfo","Show - S02E04 - Name.nfo"],"issues":[]}]})+"\nEND\n")
        run(str(show))
        self.assertEqual(said.read_text().splitlines()[1:],["Show updated: "+show.name])
        run(str(show))   # the same title again, soon after: its next episode is not announced
        self.assertEqual(len(said.read_text().splitlines()),2)

    def test_progress_and_settings_show_it(self):
        import inbox
        with self.assertRaises(SystemExit):
            self.cli("auto","--assistant","not-a-full-path --x")
        self.assertEqual(self.cli("auto","--assistant","/bin/echo hello")["auto"]["assistant"],"/bin/echo hello")
        self.assertEqual(self.cli("auto","--assistant","off")["auto"]["assistant"],"off")
        self.assertIsNone(inbox.counts(tag.STATE))
        inbox.downloads(tag.STATE,self.report("A"),now=100)
        env={**os.environ,"TAG_STATE_DIR":str(tag.STATE)}
        done=subprocess.run([sys.executable,"-B",str(tag.BASE/"tag"/"scripts"/"tag.py"),"progress"],capture_output=True,text=True,env=env)
        self.assertEqual(json.loads(done.stdout)["inbox"],{"waiting":1,"for_the_person":0,"see":"./run inbox"})

if __name__=="__main__":
    unittest.main()
