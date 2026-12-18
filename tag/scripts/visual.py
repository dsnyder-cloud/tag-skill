"""Local sparse video sampling. Times are relative to the media timeline, in seconds."""
import re
import subprocess
import shutil
import sys
import json
import difflib
import av
import numpy as np
from PIL import Image

W,H = 512,288


def accelerated(path, start, end, rate):
    """Sample evenly spaced frames using VideoToolbox. Fall back on decoder errors."""
    size = W*H
    cmd = ["ffmpeg","-nostdin","-v","error","-protocol_whitelist","file",
           "-hwaccel","videotoolbox","-ss",str(start),"-i",str(path),
           "-t",str(end-start),"-map","0:V:0","-an","-sn","-dn",
           "-vf",f"fps={rate},scale={W}:{H}:flags=fast_bilinear,format=gray",
           "-f","rawvideo","pipe:1"]
    try:
        result = subprocess.run(cmd,capture_output=True,timeout=120,check=True)
    except (OSError,subprocess.SubprocessError):
        return None
    if len(result.stdout)%size or len(result.stdout)<size:
        return None
    return np.frombuffer(result.stdout,np.uint8).reshape(-1,H,W)


def sample(path, start, end, rate=None):
    """Decode keyframes only, or take finer samples in a small candidate window."""
    if sys.platform=="darwin" and rate and 0<(end-start)*rate<=200:
        buffered=accelerated(path,start,end,rate)
        if buffered is not None:
            for i,x in enumerate(buffered):
                yield round(start+(i+.5)/rate,3),x
            return
    with av.open(str(path), options={"protocol_whitelist":"file", "probesize":"3000000"}) as container:
        stream = next((v for v in container.streams.video if not v.disposition.attached_pic & v.disposition), None)
        if stream is None:
            return
        stream.thread_count = 3
        if not rate:
            stream.codec_context.skip_frame = "NONKEY"
        offset = (container.start_time or 0) / av.time_base
        if start > 0:
            container.seek(int((start + offset)/stream.time_base), stream=stream, backward=True)
        due = start
        for frame in container.decode(stream):
            if frame.pts is None:
                continue
            t = float(frame.pts * stream.time_base) - offset
            if t > end:
                break
            if t + .001 < due:
                continue
            due = t + (.45 if not rate else 1/rate - .015)
            yield round(t,3), frame.reformat(width=W,height=H,format="gray",interpolation="FAST_BILINEAR").to_ndarray()



def reader():
    if sys.platform == "darwin" and shutil.which("tag-ocr"):
        return "tag-ocr"
    return shutil.which("tesseract")


def recognize(frames, accurate=False):
    """Local OCR. One Vision process per batch, or a portable Tesseract fallback."""
    tool = reader()
    if not frames or not tool:
        return [[] for _ in frames]
    if len(frames)>64:
        return [line for j in range(0,len(frames),64)
                for line in recognize(frames[j:j+64],accurate)]
    if tool == "tag-ocr":
        cmd = [tool] + (["--accurate"] if accurate else [])
        result = subprocess.run(cmd, input=b"".join(im.tobytes() for im in frames),
                                capture_output=True, check=True, timeout=120)
        lines = [json.loads(line) for line in result.stdout.splitlines()]
        if len(lines) != len(frames):
            raise ValueError("OCR returned incomplete results")
        return lines
    from io import BytesIO
    lines = []
    for frame in frames:
        buf = BytesIO()
        Image.fromarray(frame).save(buf,format="PNG")
        result = subprocess.run([tool,"stdin","stdout","--psm","11"],input=buf.getvalue(),
                                capture_output=True,check=True,timeout=15)
        lines.append(result.stdout.decode(errors="replace").splitlines())
    return lines


def norm(s):
    return "".join(c for c in s.casefold() if c.isalnum())


def logo_lines(data):
    """Read a transparent logo's lettering locally. Light and dark backings cover both ink colours."""
    if not reader():
        return None
    import io
    with Image.open(io.BytesIO(data)) as src:
        logo = src.convert("RGBA")
    box = logo.getchannel("A").getbbox()
    if not box:
        return []
    logo = logo.crop(box)
    scale = min((W-48)/logo.width, (H-48)/logo.height)
    logo = logo.resize((max(1,round(logo.width*scale)),max(1,round(logo.height*scale))), Image.Resampling.LANCZOS)
    frames = []
    for shade in (0, 255, 128):
        frame = Image.new("RGBA", (W,H), (shade,shade,shade,255))
        frame.alpha_composite(logo, ((W-logo.width)//2,(H-logo.height)//2))
        frames.append(np.asarray(frame.convert("L")))
    return max(recognize(frames, accurate=True), key=lambda lines: len(norm("".join(lines))))


def banner_rank(data, title):
    """0 = the banner reads as the title alone, 1 = cannot tell or extra words, 2 = another title."""
    import io
    words = lambda s: norm(re.sub(r"\s*\(\d{4}\)$","",s or "").replace("&"," and "))
    key = words(title)
    if not key or not reader():
        return 1, ""
    try:
        with Image.open(io.BytesIO(data)) as src:
            picture = src.convert("L")
        scale = min(W/picture.width, H/picture.height)
        picture = picture.resize((max(1,round(picture.width*scale)),max(1,round(picture.height*scale))), Image.Resampling.LANCZOS)
        frame = Image.new("L", (W,H), 0)
        frame.paste(picture, ((W-picture.width)//2,(H-picture.height)//2))
        read = " ".join(recognize([np.asarray(frame)], accurate=True)[0])
    except (OSError, ValueError, subprocess.SubprocessError):
        return 1, ""
    text = words(read)
    if len(text) < 4:
        return 1, read
    ratio = difflib.SequenceMatcher(None, key, text, autojunk=False).ratio()
    if ratio >= 0.9:
        return 0, read
    return (2 if len(text) >= 6 and ratio < 0.4 else 1), read


def logo_verdict(data, title):
    """match, mismatch or unknown. Only clearly different readable lettering is a mismatch."""
    words = lambda s: norm(re.sub(r"\s*\(\d{4}\)$","",s or "").replace("&"," and "))
    key = words(title)
    try:
        lines = logo_lines(data)
    except (OSError, ValueError, subprocess.SubprocessError):
        lines = None
    if not key or lines is None:
        return "unknown", ""
    read = " ".join(lines)
    text = words(read)
    if len(text) < 4:
        return "unknown", read
    ratio = difflib.SequenceMatcher(None, key, text, autojunk=False).ratio()
    if key in text or ratio >= 0.75:
        return "match", read
    # Stylized short marks misread easily, so rejection needs a longer, plainly different reading.
    return ("mismatch" if len(text) >= 6 and ratio < 0.4 else "unknown"), read


def names(show, episode):
    keys = set()
    for raw in (show,episode):
        key = norm(re.sub(r"\s*\(\d{4}\)$","",raw or ""))
        if len(key)>=4 and not re.fullmatch(r"(episode|chapter|part|pilot|season|tba|untitled)\d*",key):
            keys.add(key)
    return keys


def title_hit(lines, keys):
    for line in lines + [" ".join(lines)]:
        key = norm(line)
        for target in keys:
            if key == target or (len(target)>=7 and difflib.SequenceMatcher(None,key,target).ratio()>=.87):
                return True
            if len(target)>=4 and key.replace("1","i").replace("0","o")==target:
                return True
    return False


def dark_card(x):
    # Letters concentrated in the center of a black field. Exclude bottom captions.
    if max(x[24:75].mean(),x[212:264].mean())>12:
        return False
    y,col = np.nonzero(x[75:212,24:-24]>48)
    return (120<len(y)<20500 and np.ptp(col)>78 and abs(col.mean()-232)<60
            and abs(y.mean()-68)<38 and np.ptp(y)>8)


def texture(x):
    y=x[24:-24]
    diff=np.abs(np.diff(y.astype(np.int16),axis=1))>32
    return (y<35).mean(), int(diff.sum()), int((diff.sum(1)>7).sum())


def title_candidates(frames, keys):
    if not keys:
        return []
    cards = [dark_card(x) for _,x in frames]
    fast = recognize([x for _,x in frames])
    hits = [i for i,line in enumerate(fast) if title_hit(line,keys)]
    if not hits:
        # Printed chromatic or stylized titles can defeat the quick recognizer.
        indices = [i for i,(_,x) in enumerate(frames)
                   if cards[i] or np.percentile(x[100:188:3,70:442:3],98)>45]
        for j in range(0,len(indices),48):
            batch = indices[j:j+48]
            texts = recognize([frames[i][1] for i in batch],True)
            hits += [i for i,line in zip(batch,texts) if title_hit(line,keys)]
            if hits:
                break
    # Animated lettering often resolves in only a few frames, especially inverted.
    if not hits:
        ix = [i for i,c in enumerate(cards) if c]
        texts = recognize([255-frames[i][1] for i in ix],True)
        hits += [i for i,line in zip(ix,texts) if title_hit(line,keys)]
    return [(frames[i][0], cards[i]) for i in hits]


def blocks(times, gap):
    groups=[]
    for t in times:
        if not groups or t-groups[-1][-1]>gap:
            groups.append([])
        groups[-1].append(t)
    return groups


def intro_at(path, t, dark, keys, limit):
    left,right=max(0,t-(21 if dark else 7)),min(limit,t+(21 if dark else 7))
    seq=list(sample(path,left,right,4))
    if not seq:
        return None
    if dark:
        matching=[a for a,x in seq if dark_card(x)]
    else:
        # OCR corroborated at multiple points. Leave fades outside the skip.
        texts=recognize([x for a,x in seq],True)
        matching=[a for (a,x),lines in zip(seq,texts) if title_hit(lines,keys)]
    for group in blocks(matching,1.4 if dark else .8):
        a,b=group[0],group[-1]+.23
        if not a-.65<=t<=b+.65 or len(group)<8 or not 3<=b-a<=75:
            continue
        if (left>0 and a-left<.12) or right-b<.12:
            continue
        if dark and not any(title_hit(lines,keys) for lines in
                            recognize([x for at,x in seq if abs(at-t)<.75],True)):
            continue
        if not dark and len(group)<(b-a)*2:
            continue
        return round(a,2),round(b,2)
    return None


def detect_intro(path,duration,show,episode="",hint=None):
    keys=names(show,episode)
    if not keys or not reader() or duration < 15:
        return None
    end=min(duration*.48,600)
    if hint and 0<hint<end:
        seq=list(sample(path,max(0,hint-5),min(end,hint+5),2))
        for t,dark in title_candidates(seq,keys)[:1]:
            found=intro_at(path,t,dark,keys,end)
            if found:
                return found
    # Low-resolution sources often have gaps longer than a short title card.
    with av.open(str(path),options={"protocol_whitelist":"file"}) as f:
        if not f.streams.video:
            return None
        stream=f.streams.video[0]
        dense=stream.width<=1920
        # MP4 often indexes every sample. Long gaps favor a single linear read.
        if not dense and len(stream.index_entries)>2:
            times=[]
            for entry in stream.index_entries:
                if entry.timestamp*stream.time_base>170:
                    break
                if entry.is_keyframe:
                    times.append(float(entry.timestamp*stream.time_base))
            dense = len(times)>1 and np.median(np.diff(times))>3.4
    split=min(end,170) if dense else 0
    def check(seq):
        seen=[]
        for t,dark in title_candidates(seq,keys):
            if any(abs(t-old)<5 for old in seen):
                continue
            seen.append(t)
            found=intro_at(path,t,dark,keys,end)
            if found:
                return found
            if len(seen)>=3:
                break
        return None

    for start,stop,rate in [(0,split,1),(split,end,None)]:
        if stop<=start:
            continue
        seq=list(sample(path,start,stop,rate))
        found=check(seq)
        if found:
            return found
        if rate is None:
            # Short cards may fit entirely between keyframes. Read only those
            # holes and cap the extra work for very sparse or damaged streams.
            times=[start]+[t for t,x in seq]+[stop]
            budget=150
            windows=[]
            for a,b in zip(times,times[1:]):
                if b-a<3.4:
                    continue
                if windows and a-windows[-1][1]<4:
                    windows[-1][1]=b
                else:
                    windows.append([a,b])
            for a,b in windows[:10]:
                if budget<=0:
                    break
                width=min(b-a,budget)
                budget-=width
                found=check(list(sample(path,a+.25,a+width,1)))
                if found:
                    return found
    return None


CREDIT_WORDS = re.compile(r"directe[cd]|direc.edby|directorof|writtenby|screenplay|teleplay|producedby|producer|executive|castingby|castinorder|costume|postproduction|editedby|editor|productiondesign|cinematograph|coordinator|supervisor|assistantdirector|specialthanks|visualeffects|soundmix|musicby|photography|makeup|starring|gaffer|bestboy|locationmanager|camer[a4]operator|copyright")


def credit_run(frames):
    features=[texture(x) for _,x in frames]
    indices=[i for i,(black,edges,rows) in enumerate(features) if edges>=140 and rows>=6]
    lines=recognize([frames[i][1] for i in indices],True)
    hits=[]
    roles=[]
    distinct={}
    for i,words in zip(indices,lines):
        black,edges,rows=features[i]
        t=frames[i][0]
        text=norm(" ".join(words))
        role=CREDIT_WORDS.search(text)
        if role:
            roles.append(t)
        if role or (black>.82 and len(text)>=10 and rows>=11 and edges>=320):
            hits.append(t)
            distinct[t]=text
    for group in blocks(hits,9):
        if len(group)<3 or group[-1]-group[0]<5 or len({distinct[t] for t in group})<3:
            continue
        n=sum(t in roles for t in group)
        if n>=2 or (n and len(group)>=5) or (len(group)>=8 and group[-1]-group[0]>=12):
            return group[0]
    return None


def detect_credits(path,duration):
    if not reader():
        return None
    start=max(duration*.52,duration-420)
    if duration-start<12:
        return None
    coarse=list(sample(path,start,duration))
    hit=credit_run(coarse)
    if hit is None:
        # Short rolls can have very few I frames.
        hit=credit_run(list(sample(path,max(start,duration-90),duration,1)))
    if hit is None:
        return None
    nearby=list(sample(path,max(start,hit-25),min(duration,hit+6),2))
    lines=recognize([x for t,x in nearby],True)
    times=[]
    for (t,x),words in zip(nearby,lines):
        black,edges,rows=texture(x)
        text=norm(" ".join(words))
        if CREDIT_WORDS.search(text) or (black>.82 and edges>=320 and rows>=11 and len(text)>=10):
            times.append(t)
    for group in blocks(times,10):
        if len(group)>=3 and sum(t-group[0]<3 for t in group)>=2 and group[0]<=hit+1 and group[-1]>=hit-.8 and duration-group[0]>=5:
            return round(group[0],2)
    return None


STAND_IN_MARK = b"tag-skill:no-fanart"


def stand_in_fanart(size=(1920, 1080)):
    """A plain background for a title no provider has a picture for, saying so in the top right corner. Players that
    hide titles without a background then still show it, and the person sees that one is wanted. JPEG bytes."""
    import io
    from PIL import Image, ImageDraw, ImageFont
    width, height = size
    picture = Image.new("RGB", size, (24, 30, 38))
    draw = ImageDraw.Draw(picture)
    for y in range(height):   # a little lighter towards the top, so it does not read as a blank screen
        shade = 1 - y / height
        draw.line([(0, y), (width, y)], fill=(24 + int(14 * shade), 30 + int(16 * shade), 38 + int(20 * shade)))
    edge, top = round(width * 0.05), round(height * 0.075)
    lines = (("No fanart available", round(height / 21), (236, 240, 244)),
             ("No background picture was found for this title.", round(height / 36), (168, 178, 190)),
             ("Add your own as fanart.jpg in its folder.", round(height / 36), (168, 178, 190)))
    for text, points, colour in lines:
        font = ImageFont.load_default(size=points)
        box = draw.textbbox((0, 0), text, font=font)
        draw.text((width - edge - (box[2] - box[0]), top), text, font=font, fill=colour)
        top += round(points * 1.55)
    out = io.BytesIO()
    picture.save(out, "JPEG", quality=90, comment=STAND_IN_MARK)
    return out.getvalue()


def is_stand_in(path):
    """True for a background this skill made because none existed (the marker sits in the first bytes of the file)."""
    try:
        with open(path, "rb") as handle:
            return STAND_IN_MARK in handle.read(4096)
    except OSError:
        return False
