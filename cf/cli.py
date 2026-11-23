"""reelcut - run ClipForge without the browser UI (used by automation such as clip-loop).

    reelcut --input <video file | YouTube URL> --out <dir> [options]

Finds the best moments, renders the top N as reels using the same pipeline as the app, and writes
<out>/manifest.json. Exit codes: 0 = at least one reel rendered, 1 = analysis worked but no reel
rendered, 2 = analysis or input failed.
"""
import argparse
import json
import os
import shutil
import sys

from . import control, pipeline, transcript
from . import render as render_mod

PRESETS = {  # same as the app's preset buttons (static/app.js)
    "viral": dict(teaser=True, intro=True, cut_dead_air=True, punch_zoom=True, progress=True, whoosh=True,
                  normalize=True, hook_mode="auto", ending="cta", caption_style="yellow"),
    "clean": dict(teaser=False, intro=False, cut_dead_air=True, punch_zoom=False, progress=False, whoosh=False,
                  normalize=True, hook_mode="auto", ending="fade", caption_style="clean"),
    "plain": dict(teaser=False, intro=False, cut_dead_air=False, punch_zoom=False, progress=False, whoosh=False,
                  normalize=True, hook_mode="off", ending="fade", caption_style="clean"),
}


def _args(argv):
    a = argparse.ArgumentParser(prog="reelcut", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--input", help="video file on this PC, or a YouTube URL")
    a.add_argument("--analyze-only", action="store_true",
                   help="find candidate clips, write them to manifest.json and stop (no rendering)")
    a.add_argument("--project", help="render clips from an earlier --analyze-only run (its project_id)")
    a.add_argument("--clips", help="comma-separated candidate ids to render (with --project); default: top --max-clips")
    a.add_argument("--source-url", help="YouTube URL of the same video when --input is a file "
                                        "(adds the Most-replayed graph and timestamp comments)")
    a.add_argument("--out", required=True, help="folder for the reels and manifest.json")
    a.add_argument("--max-clips", type=int, default=4)
    a.add_argument("--min-sec", type=float, default=15, help="drop candidate clips shorter than this")
    a.add_argument("--max-sec", type=float, default=60, help="target clip length cap")
    a.add_argument("--preset", choices=sorted(PRESETS), default="viral")
    a.add_argument("--format", choices=sorted(render_mod.FORMATS), default="9:16")
    a.add_argument("--layout", choices=("fill", "zoom", "blur"), default="fill",
                   help="split screen needs a facecam marked in the app, so it's not offered here")
    a.add_argument("--captions", choices=("original", "translated", "off"), default="original")
    a.add_argument("--caption-lang", help="target language code when --captions translated")
    a.add_argument("--spoken-lang", help="language spoken in the video, if known (e.g. en, hi)")
    a.add_argument("--hook", action="append", default=[], metavar="TEXT",
                   help="custom hook text; repeat for clip 1, 2, ... (default: automatic hooks)")
    a.add_argument("--streamer", help="creator to credit in the upload text (overrides app settings)")
    a.add_argument("--streamer-url")
    a.add_argument("--game", help="game or topic for hashtags (overrides app settings)")
    a.add_argument("--extra-hashtags", help="campaign-required hashtags, space separated")
    a.add_argument("--cookies-browser", help="browser to borrow YouTube login from (chrome, edge, firefox)")
    o = a.parse_args(argv)
    if not o.input and not o.project:
        a.error("give --input (new video) or --project (from an earlier --analyze-only run)")
    return o


def main(argv=None):
    o = _args(argv)
    out = os.path.abspath(o.out)
    os.makedirs(out, exist_ok=True)
    control.lower_priority()

    if o.project:
        p = pipeline.get(o.project)
        if not p or p.get("status") != "ready":
            print("reelcut: project %s not found or not analysed" % o.project, file=sys.stderr)
            return 2
    else:
        p = _analyze(o, out)
        if p is None:
            return 2
    candidates = [c for c in p["clips"] if c["end"] - c["start"] >= o.min_sec]
    for c in candidates:  # cap length, keeping the start (the hook)
        c["end"] = min(c["end"], c["start"] + o.max_sec)

    if o.analyze_only:
        # No YouTube captions? Transcribe just the top candidates so the caller can read what's said.
        top = sorted(candidates, key=lambda c: -c["score"])[:max(o.max_clips * 2, 6)]
        for c in top:
            if not c.get("text"):
                try:
                    ws, _ = transcript.whisper_words(p["source"], c["start"], c["end"] - c["start"],
                                                     language=o.spoken_lang)
                    c["text"] = " ".join(w["w"] for w in ws)[:400]
                except Exception as e:
                    print("reelcut: could not transcribe clip %d: %s" % (c["id"], e), file=sys.stderr)
        _write_manifest(out, p, [], candidates=[
            {"id": c["id"], "start": c["start"], "end": c["end"], "score": c["score"],
             "reasons": c.get("reasons"), "text": c.get("text"),
             "top_comments": [t["text"] for t in (c.get("top_comments") or [])][:3]}
            for c in sorted(candidates, key=lambda c: -c["score"])])
        print("reelcut: %d candidates -> %s (render with --project %s --clips ...)"
              % (len(candidates), out, p["id"]), file=sys.stderr)
        print(os.path.join(out, "manifest.json"))
        return 0 if candidates else 1

    if o.clips:
        wanted = [int(x) for x in o.clips.split(",") if x.strip()]
        clips = [c for c in candidates if c["id"] in wanted]
        clips.sort(key=lambda c: wanted.index(c["id"]))  # keep the caller's order so --hook lines up
    else:
        clips = sorted(candidates, key=lambda c: -c["score"])[:o.max_clips]
    if not clips:
        _write_manifest(out, p, [], error="no clip candidates between %s and %s seconds" % (o.min_sec, o.max_sec))
        print("reelcut: no usable clips found", file=sys.stderr)
        return 1
    order = [c["id"] for c in clips]
    return _render(o, out, p, order)


def _analyze(o, out):
    is_file = os.path.isfile(o.input)
    if not is_file and not o.input.startswith(("http://", "https://")):
        print("reelcut: --input is neither an existing file nor a URL: %s" % o.input, file=sys.stderr)
        return None
    target_len = int(max(o.min_sec, min(o.max_sec, 40)))
    settings = {"clip_len": target_len, "num_clips": max(o.max_clips * 3, 10), "max_height": 1080,
                "spoken_lang": o.spoken_lang, "cookies_browser": o.cookies_browser,
                "full_whisper": False, "max_comments": 400}
    p = pipeline.create_project(url=o.source_url if is_file else o.input, settings=settings,
                                local_path=os.path.abspath(o.input) if is_file else None)
    print("reelcut: project %s - analysing..." % p["id"], file=sys.stderr)

    try:
        control.begin(p["id"])
        pipeline._analyze(p)
    except Exception as e:
        p["status"] = "error"
        p["error"] = str(e)
        pipeline.save(p)
        print("reelcut: analysis failed: %s" % e, file=sys.stderr)
        _write_manifest(out, p, [], error=str(e))
        return None
    finally:
        control.end()
    pipeline.save(p)
    return p


def _render(o, out, p, ids):
    opts = dict(PRESETS[o.preset], format=o.format, layout=o.layout, layouts={}, captions=o.captions,
                caption_lang=o.caption_lang, music=None, music_volume=0.18, dub_lang=None, dub_voice=None,
                original_volume=0.15, whisper_lang=o.spoken_lang, whisper_size="base", mymemory_email=None,
                hooks={str(cid): h[:80] for cid, h in zip(ids, o.hook) if h.strip()}, out_dir=out,
                ctx_override={"streamer": o.streamer, "streamer_url": o.streamer_url, "game": o.game,
                              "extra_hashtags": o.extra_hashtags})
    if opts["hooks"]:
        opts["hook_mode"] = "auto"  # hooks you pass always show, even with the plain preset
    for cid in ids:
        p["renders"][str(cid)] = {"status": "queued"}
    print("reelcut: rendering %d reels..." % len(ids), file=sys.stderr)
    try:
        control.begin(p["id"])
        pipeline._render(p, ids, opts)
    finally:
        control.end()
        pipeline.save(p)

    by_id = {c["id"]: c for c in p["clips"]}
    reels = []
    for cid in ids:
        r, c = p["renders"][str(cid)], by_id[cid]
        item = {"id": cid, "start": c["start"], "end": c["end"], "score": c["score"],
                "reasons": c.get("reasons"), "status": r.get("status")}
        if r.get("status") == "done":
            item.update(file=r["file"], duration=r.get("duration"), kit=r.get("kit"),
                        upload_txt=os.path.splitext(r["file"])[0] + "_upload.txt")
        else:
            item["error"] = r.get("error")
        reels.append(item)
    _write_manifest(out, p, reels)
    ok = sum(1 for r in reels if r["status"] == "done")
    print("reelcut: %d/%d reels rendered -> %s" % (ok, len(reels), out), file=sys.stderr)
    print(os.path.join(out, "manifest.json"))
    return 0 if ok else 1


def _write_manifest(out, p, reels, error=None, candidates=None):
    data = {"project_id": p["id"], "title": p.get("title"), "source": p.get("source"), "url": p.get("url"),
            "duration": p.get("duration"), "warnings": p.get("warnings") or [], "error": error, "reels": reels}
    if candidates is not None:
        data["candidates"] = candidates
    with open(os.path.join(out, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    sys.exit(main())
