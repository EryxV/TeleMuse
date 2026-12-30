"""Offline tests for the media fix + features upgrade.

Covers: GIF/animation precedence in the hook jq, animation/sticker
fetch kinds + magic, widened document allowlist with MIME-derived
extensions (never a guessed .txt), media index + lookups, doc-extract
(txt/pdf/docx/xlsx), media-frames, album grouping, reply-to context,
media ack is 👀 only (no status text), outbound typed sends,
mechanical export buttons with archive revalidation, and media_kind
metrics. No network: helper downloads are stubbed, state is temp dirs.
"""
import argparse
import base64
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
OWNER = 111222333


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


MF = load("media_fetch_media", ROOT / "bin/media-fetch.py")
DOCX = load("doc_extract", ROOT / "bin/doc-extract.py")
FRAMES = load("media_frames", ROOT / "bin/media-frames.py")
ROUTER = load("tg_router_media", ROOT / "bin/router.py")
STATUS = load("tg_status_media", ROOT / "bin/status.py")
ARCHIVE = load("sent_archive_media", ROOT / "bin/sent_archive.py")
MECH = load("tg_mechanical_media", ROOT / "bin/mechanical.py")
REPLY = load("tg_reply_media", ROOT / "bin/reply.py")
HELPER = load("tg_helper_media",
              ROOT / "custom-connectors/custom.telegram-bot/bin/telegram_bot.py")
HOOK = (ROOT / "hooks/telegram-bridge.template.sh").read_text()

GIF = b"GIF89a" + b"\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32
WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"\x00" * 16
OGG = b"OggS" + b"\x00" * 32


def hook_messages(fixture):
    m = re.search(r'messages="\$\(printf .*?jq -c --arg bot "\$BOT_USERNAME" '
                  r"'(.*?)'\)\"", HOOK, re.S)
    assert m, "hook jq program not found"
    r = subprocess.run(["jq", "-c", "--arg", "bot", "TestBot",
                        m.group(1)], input=json.dumps(fixture),
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def msg(mid, **kw):
    base = {"message_id": mid, "date": 100 + mid,
            "chat": {"id": OWNER, "type": "private"},
            "from": {"id": OWNER}}
    base.update(kw)
    return {"update_id": mid, "message": base}


class HookMediaExtraction(unittest.TestCase):
    def test_gif_animation_wins_over_document(self):
        rows = hook_messages({"result": [msg(10,
            animation={"file_id": "anim1", "file_name": "x.gif",
                       "mime_type": "video/mp4", "width": 320,
                       "height": 240, "duration": 2, "file_size": 123,
                       "thumbnail": {"file_id": "th1"}},
            document={"file_id": "doc1", "file_name": "x.gif",
                      "mime_type": "video/mp4"}, caption="گیف")]})
        row = rows[0]
        self.assertEqual(row["media_kind"], "animation")
        self.assertEqual(row["media_file_id"], "anim1")
        self.assertEqual(row["media_mime_type"], "video/mp4")
        self.assertEqual(row["media_file_size"], 123)
        self.assertEqual(row["media_duration"], 2)
        self.assertEqual(row["thumbnail_file_id"], "th1")
        self.assertTrue(row["has_media"])

    def test_precedence_order(self):
        cases = [
            ({"photo": [{"file_id": "p"}], "animation": {"file_id": "a"}}, "photo"),
            ({"video": {"file_id": "v"}, "document": {"file_id": "d"}}, "video"),
            ({"voice": {"file_id": "v"}, "audio": {"file_id": "a"}}, "voice"),
            ({"sticker": {"file_id": "s"}, "document": {"file_id": "d"}}, "sticker"),
            ({"document": {"file_id": "d"}}, "document"),
            ({"text": "سلام"}, "text"),
        ]
        for i, (fields, kind) in enumerate(cases):
            rows = hook_messages({"result": [msg(20 + i, **fields)]})
            self.assertEqual(rows[0]["media_kind"], kind, fields)

    def test_album_annotation_and_caption(self):
        rows = hook_messages({"result": [
            msg(11, media_group_id="g1", photo=[{"file_id": "p1"}]),
            msg(12, media_group_id="g1", photo=[{"file_id": "p2"}],
                caption="آلبوم"),
            msg(13, text="تنها"),
        ]})
        self.assertEqual([r["album_size"] for r in rows], [2, 2, 1])
        self.assertEqual([r["album_index"] for r in rows], [0, 1, 0])
        self.assertEqual(rows[0]["album_caption"], "آلبوم")
        self.assertTrue(rows[0]["is_album"])
        self.assertFalse(rows[2]["is_album"])

    def test_reply_to_media_and_quote(self):
        rows = hook_messages({"result": [msg(14, text="این چیه؟",
            quote={"text": "نقل" * 400},
            reply_to_message={"message_id": 10,
                              "animation": {"file_id": "anim1"},
                              "document": {"file_id": "doc1",
                                           "file_name": "x.gif",
                                           "mime_type": "video/mp4"}})]})
        row = rows[0]
        self.assertEqual(row["reply_to_media_kind"], "animation")
        self.assertEqual(row["reply_to_media_file_id"], "anim1")
        self.assertEqual(row["reply_to_file_ids"]["document"], "doc1")
        self.assertEqual(len(row["quote_text"]), 1000)

    def test_sticker_flags(self):
        rows = hook_messages({"result": [msg(15, sticker={
            "file_id": "st1", "emoji": "😀", "is_animated": True,
            "is_video": False, "width": 512, "height": 512,
            "thumbnail": {"file_id": "stth"}})]})
        self.assertEqual(rows[0]["media_kind"], "sticker")
        self.assertTrue(rows[0]["sticker_is_animated"])
        self.assertEqual(rows[0]["thumbnail_file_id"], "stth")


class SafeFilename(unittest.TestCase):
    def test_animation_and_sticker_kinds(self):
        self.assertEqual(MF._safe_filename("x.gif", "animation", 1)[1], ".gif")
        self.assertEqual(MF._safe_filename("x.mp4", "animation", 1)[1], ".mp4")
        self.assertEqual(MF._safe_filename("", "animation", 1,
                                           mime="image/gif")[1], ".gif")
        self.assertEqual(MF._safe_filename("s.webp", "sticker", 1)[1], ".webp")
        self.assertEqual(MF._safe_filename("s.webm", "sticker", 1)[1], ".webm")
        self.assertIsNone(MF._safe_filename("", "sticker", 1)[0])

    def test_document_widened_but_archives_blocked(self):
        for name in ("a.gif", "a.webp", "a.mp4", "a.mov", "a.mp3", "a.ogg",
                     "a.opus", "a.heic", "a.epub", "a.rtf", "a.odt",
                     "a.doc", "a.xls", "a.ppt"):
            self.assertIsNotNone(
                MF._safe_filename(name, "document", 1)[0], name)
        for name in ("a.zip", "a.tar.gz", "a.exe", "a.html", "a.sh",
                     "a.svg", "a.js"):
            self.assertIsNone(MF._safe_filename(name, "document", 1)[0], name)

    def test_document_extension_from_mime_never_guessed_txt(self):
        name, ext = MF._safe_filename("", "document", 7,
                                      mime="application/pdf")
        self.assertEqual(ext, ".pdf")
        self.assertTrue(name.endswith(".pdf"))
        name, ext = MF._safe_filename("noext", "document", 7,
                                      mime="image/gif")
        self.assertEqual(ext, ".gif")
        name, ext = MF._safe_filename("", "document", 7)
        self.assertIsNone(name)
        self.assertEqual(ext, "unknown_type")
        # remote file_path extension is the last honest fallback
        name, ext = MF._safe_filename("", "document", 7,
                                      remote_path="documents/file_1.mp4")
        self.assertEqual(ext, ".mp4")
        # a blocked name stays blocked even with a benign MIME
        self.assertIsNone(MF._safe_filename(
            "evil.exe", "document", 7, mime="application/pdf")[0])


class MagicNewTypes(unittest.TestCase):
    def check(self, data, ext):
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / f"f{ext}"
            p.write_bytes(data)
            return MF._magic_ok(str(p), ext)

    def test_magic(self):
        self.assertTrue(self.check(GIF, ".gif"))
        self.assertTrue(self.check(MP4, ".mp4"))
        self.assertTrue(self.check(WEBP, ".webp"))
        self.assertTrue(self.check(OGG, ".opus"))
        self.assertTrue(self.check(b"\x00\x00\x00\x18ftypheic" + b"\0" * 8,
                                   ".heic"))
        self.assertTrue(self.check(b"PK\x03\x04" + b"\0" * 16, ".epub"))
        self.assertTrue(self.check(b"PK\x03\x04" + b"\0" * 16, ".odt"))
        self.assertTrue(self.check(
            b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 8, ".doc"))
        self.assertTrue(self.check(b"{\\rtf1 hello}", ".rtf"))
        self.assertFalse(self.check(b"<html>evil</html>", ".gif"))
        self.assertFalse(self.check(GIF, ".mp4"))


STUB_HELPER = '''
import base64, json, os, sys
with open(os.path.join(os.path.dirname(__file__), "map.json")) as _fh:
    data = json.load(_fh)
cmd = sys.argv[1]
fid = sys.argv[sys.argv.index("--file-id") + 1]
entry = data[fid]
if cmd == "get-file":
    print(json.dumps({"ok": True, "result": {
        "file_size": entry.get("file_size", 10),
        "file_path": entry.get("file_path", "")}}))
elif cmd == "download-file":
    out = sys.argv[sys.argv.index("--out") + 1]
    open(out, "wb").write(base64.b64decode(entry["b64"]))
    print(json.dumps({"ok": True}))
'''


class MediaFetchIntegration(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="mf-test-")
        self.media = os.path.join(self.td, "media")
        os.makedirs(os.path.join(self.td, "queue"))
        self.helper = os.path.join(self.td, "stub.py")
        pathlib.Path(self.helper).write_text(STUB_HELPER)
        self.map = {}
        pathlib.Path(self.td, "map.json").write_text("{}")

    def tearDown(self):
        shutil.rmtree(self.td, ignore_errors=True)

    def add(self, fid, data, file_path=""):
        self.map[fid] = {"b64": base64.b64encode(data).decode(),
                         "file_path": file_path, "file_size": len(data)}
        pathlib.Path(self.td, "map.json").write_text(json.dumps(self.map))

    def fetch(self, *argv):
        r = subprocess.run(
            [sys.executable, str(ROOT / "bin/media-fetch.py"),
             "--media-dir", self.media, "--helper", self.helper,
             "--config", os.path.join(self.td, "nope.json")] + list(argv),
            capture_output=True, text=True)
        return r.returncode, json.loads(r.stdout)

    def test_animation_fetch_index_and_lookup(self):
        self.add("anim1", MP4, "animations/file_1.mp4")
        rc, out = self.fetch("--kind", "animation", "--file-id", "anim1",
                             "--message-id", "10", "--file-name", "x.gif",
                             "--mime", "video/mp4")
        self.assertEqual(rc, 0, out)
        self.assertTrue(out["local_path"].endswith(".mp4"))  # mime beats .gif name
        self.assertTrue(os.path.isfile(out["local_path"]))
        self.assertEqual(oct(os.stat(out["local_path"]).st_mode)[-3:], "600")
        rc, look = self.fetch("--lookup-message-id", "10")
        self.assertEqual(rc, 0)
        self.assertEqual(look["kind"], "animation")
        self.assertEqual(look["local_path"],
                         os.path.realpath(out["local_path"]))
        rc, look = self.fetch("--lookup-name", "x.gif")
        self.assertEqual(rc, 0)
        # outcome was logged, not invisible
        events = pathlib.Path(self.td, "queue/media-events.jsonl").read_text()
        self.assertIn('"media_fetch"', events)
        self.assertIn('"animation"', events)

    def test_sticker_webp_and_tgs_honest_error(self):
        self.add("st1", WEBP, "stickers/file_1.webp")
        rc, out = self.fetch("--kind", "sticker", "--file-id", "st1",
                             "--message-id", "11")
        self.assertEqual(rc, 0, out)
        self.assertTrue(out["local_path"].endswith(".webp"))
        rc, out = self.fetch("--kind", "sticker", "--file-id", "st2",
                             "--message-id", "12", "--file-name", "s.tgs",
                             "--thumbnail-file-id", "th9")
        self.assertEqual(rc, 2)
        self.assertEqual(out["error"], "tgs_sticker_not_renderable")
        self.assertEqual(out["thumbnail_file_id"], "th9")

    def test_document_gif_and_nameless_mime(self):
        self.add("doc1", GIF, "documents/file_1.gif")
        rc, out = self.fetch("--kind", "document", "--file-id", "doc1",
                             "--message-id", "13", "--file-name", "fun.gif",
                             "--mime", "image/gif")
        self.assertEqual(rc, 0, out)
        self.add("doc2", b"%PDF-1.4 fake", "documents/file_2")
        rc, out = self.fetch("--kind", "document", "--file-id", "doc2",
                             "--message-id", "14",
                             "--mime", "application/pdf")
        self.assertEqual(rc, 0, out)
        self.assertTrue(out["local_path"].endswith(".pdf"))
        rc, out = self.fetch("--kind", "document", "--file-id", "doc2",
                             "--message-id", "15")
        self.assertEqual(rc, 2)
        self.assertIn("unknown_document_type", out["error"])

    def test_lookup_rejects_path_outside_media_root(self):
        os.makedirs(self.media, exist_ok=True)
        idx = {"entries": {"99": {"kind": "photo",
                                  "local_path": "/etc/hostname",
                                  "file_name": "x", "ts": time.time()}}}
        pathlib.Path(self.media, "media-index.json").write_text(
            json.dumps(idx))
        self.assertIsNone(MF.lookup_index(self.media, message_id="99"))

    def test_index_cap(self):
        os.makedirs(self.media, exist_ok=True)
        f = pathlib.Path(self.media, "a.jpg")
        f.write_bytes(b"x")
        for i in range(MF.INDEX_CAP + 5):
            MF.record_index(self.media, i, "photo", str(f))
        entries = MF._load_index(self.media)
        self.assertEqual(len(entries), MF.INDEX_CAP)
        mode = oct(os.stat(os.path.join(
            self.media, "media-index.json")).st_mode)[-3:]
        self.assertEqual(mode, "600")


class DocExtract(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="doc-test-")
        self.media = pathlib.Path(self.td) / "media"
        self.media.mkdir()

    def tearDown(self):
        shutil.rmtree(self.td, ignore_errors=True)

    def put(self, name, data):
        p = self.media / name
        if isinstance(data, bytes):
            p.write_bytes(data)
        else:
            p.write_text(data, encoding="utf-8")
        return str(p)

    def test_txt_bounded(self):
        out = DOCX.extract(self.put("a.txt", "سلام " * 5000),
                           media_dir=str(self.media), max_chars=1000)
        self.assertTrue(out["ok"])
        self.assertEqual(out["chars"], 1000)
        self.assertTrue(out["truncated"])
        self.assertIn("سلام", pathlib.Path(out["text_path"]).read_text())

    def test_pdf(self):
        if not shutil.which("pdftotext"):
            self.skipTest("optional binary not installed: pdftotext")
        stream = b"BT /F1 24 Tf 72 720 Td (Hello TeleMuse) Tj ET"
        pdf = (b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
               b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
               b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]"
               b"/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>endobj\n"
               b"4 0 obj<</Length " + str(len(stream)).encode() +
               b">>stream\n" + stream + b"\nendstream endobj\n"
               b"5 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>endobj\n"
               b"trailer<</Root 1 0 R>>\n%%EOF")
        out = DOCX.extract(self.put("a.pdf", pdf),
                           media_dir=str(self.media))
        self.assertIn("Hello TeleMuse",
                      pathlib.Path(out["text_path"]).read_text())

    def test_docx_and_xlsx(self):
        try:
            import docx
            import openpyxl
        except ImportError as exc:
            self.skipTest(f"optional dependency not installed: {exc.name}")
        d = docx.Document()
        d.add_paragraph("متن سند آزمایشی")
        path = str(self.media / "a.docx")
        d.save(path)
        out = DOCX.extract(path, media_dir=str(self.media))
        self.assertIn("متن سند", pathlib.Path(out["text_path"]).read_text())
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["نام", "نمره"])
        ws.append(["مالک", 20])
        path = str(self.media / "a.xlsx")
        wb.save(path)
        out = DOCX.extract(path, media_dir=str(self.media))
        text = pathlib.Path(out["text_path"]).read_text()
        self.assertIn("مالک", text)

    def test_outside_root_and_unsupported_rejected(self):
        outside = pathlib.Path(self.td) / "outside.txt"
        outside.write_text("x")
        with self.assertRaises(ValueError):
            DOCX.extract(str(outside), media_dir=str(self.media))
        with self.assertRaises(ValueError):
            DOCX.extract(self.put("a.zip", b"PK\x03\x04"),
                         media_dir=str(self.media))


class MediaFrames(unittest.TestCase):
    def test_frames_from_tiny_mp4(self):
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg unavailable")
        with tempfile.TemporaryDirectory() as td:
            media = pathlib.Path(td) / "media"
            media.mkdir()
            src = media / "clip.mp4"
            subprocess.run(
                ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi",
                 "-i", "testsrc=duration=2:size=160x120:rate=10",
                 "-pix_fmt", "yuv420p", str(src)],
                check=True, capture_output=True, timeout=60)
            out = FRAMES.extract_frames(str(src), media_dir=str(media),
                                        count=3)
            self.assertTrue(out["ok"])
            self.assertLessEqual(len(out["frames"]), 3)
            for frame in out["frames"]:
                self.assertTrue(os.path.isfile(frame))
                self.assertEqual(pathlib.Path(frame).read_bytes()[:3],
                                 b"\xff\xd8\xff")
            with self.assertRaises(ValueError):
                FRAMES.extract_frames(str(media / "x.txt"),
                                      media_dir=str(media))

    def test_timestamps(self):
        self.assertEqual(FRAMES.frame_timestamps(10, 3), [1.0, 5.0, 9.0])
        self.assertEqual(FRAMES.frame_timestamps(None, 3), [0.0])


class RouterAlbumExport(unittest.TestCase):
    def test_annotate_albums(self):
        msgs = [{"message_id": 1, "media_group_id": "g", "caption": ""},
                {"message_id": 2, "media_group_id": "g", "caption": "کپشن"},
                {"message_id": 3, "media_group_id": ""}]
        ROUTER.annotate_albums(msgs)
        self.assertEqual([m["album_size"] for m in msgs], [2, 2, 1])
        self.assertEqual(msgs[0]["album_caption"], "کپشن")

    def test_mechanical_callback_actions(self):
        self.assertEqual(ROUTER._mechanical_callback("export_md:abc123"),
                         "export_md")
        self.assertEqual(ROUTER._mechanical_callback("export_file:abc123"),
                         "export_file")
        self.assertIsNone(ROUTER._mechanical_callback("export_md"))
        self.assertIsNone(ROUTER._mechanical_callback("doc_translate"))


def make_base():
    tmp = tempfile.mkdtemp(prefix="tgbridge-media-")
    base = pathlib.Path(tmp)
    (base / "queue").mkdir()
    (base / "state").mkdir()
    (base / "media").mkdir()
    cfg = {"bot_username": "TestBot",
           "security": {"dm_only": True, "owner_id": OWNER,
                        "allowed_group_ids": []},
           "polling": {"allowed_updates": ["message", "callback_query"]}}
    (base / "config.json").write_text(json.dumps(cfg))
    return base


class MediaAckOnly(unittest.TestCase):
    def test_media_gets_reaction_not_status_text(self):
        base = make_base()
        calls = []
        STATUS.do_ack(str(base), OWNER, 42,
                      runner=lambda argv: calls.append(list(argv)) or {"ok": True})
        self.assertNotIn("send-message", [c[0] for c in calls])
        self.assertIn("react", [c[0] for c in calls])

class SentArchiveExport(unittest.TestCase):
    def test_archive_roundtrip_hash_and_expiry(self):
        base = make_base()
        eid = ARCHIVE.create(str(base), OWNER, "متن پاسخ بلند")
        entry = ARCHIVE.load_valid(str(base), eid, OWNER)
        self.assertEqual(entry["text"], "متن پاسخ بلند")
        self.assertIsNone(ARCHIVE.load_valid(str(base), eid, 999))
        self.assertIsNone(ARCHIVE.load_valid(
            str(base), eid, OWNER, now=time.time() + ARCHIVE.TTL_SECS + 1))
        # tampered text fails hash revalidation
        path = ARCHIVE.archive_path(str(base))
        data = json.loads(pathlib.Path(path).read_text())
        data["entries"][eid]["text"] = "دستکاری"
        pathlib.Path(path).write_text(json.dumps(data))
        self.assertIsNone(ARCHIVE.load_valid(str(base), eid, OWNER))
        mode = oct(os.stat(path).st_mode)[-3:]
        self.assertEqual(mode, "600")

    def test_mechanical_export_sends_file_with_fresh_buttons(self):
        base = make_base()
        eid = ARCHIVE.create(str(base), OWNER, "# پاسخ\nمتن کامل")
        calls = []
        def runner(argv, timeout=30):
            calls.append(argv)
            return 0, {"ok": True, "result": {"message_id": 555}}
        args = argparse.Namespace(
            command="export_md", chat_id=OWNER, message_id=50,
            callback_id="cb1", action=f"export_md:{eid}", text="",
            tg_date=None, landed_at=None)
        rc, out = MECH.do_mechanical(args, base_dir=str(base), runner=runner)
        self.assertEqual(rc, 0, out)
        self.assertTrue(out["export_path"].endswith(".md"))
        self.assertEqual(pathlib.Path(out["export_path"]).read_text(),
                         "# پاسخ\nمتن کامل")
        send = [c for c in calls if "send-file" in c][0]
        buttons = json.loads(send[send.index("--buttons-json") + 1])
        actions = [b["action"] for row in buttons for b in row]
        self.assertIn(f"export_file:{eid}", actions)
        self.assertIn(f"export_md:{eid}", actions)

    def test_mechanical_export_expired_is_honest(self):
        base = make_base()
        calls = []
        def runner(argv, timeout=30):
            calls.append(argv)
            return 0, {"ok": True, "result": {"message_id": 556}}
        args = argparse.Namespace(
            command="export_file", chat_id=OWNER, message_id=50,
            callback_id="cb2", action="export_file:doesnotexist1",
            text="", tg_date=None, landed_at=None)
        rc, out = MECH.do_mechanical(args, base_dir=str(base), runner=runner)
        self.assertEqual(rc, 1)
        texts = " ".join(" ".join(c) for c in calls)
        self.assertIn("منقضی", texts)


class ReplyExportButtons(unittest.TestCase):
    def test_export_buttons_archive_and_media_kind_metric(self):
        base = make_base()
        calls = []
        def runner(argv, timeout=120):
            calls.append(list(argv))
            if "send-message" in argv or "send-rich" in argv:
                return 0, {"ok": True, "result": {"message_id": 99}}, ""
            return 0, {"ok": True}, ""
        args = argparse.Namespace(
            chat_id=OWNER, message_id=42, batch_ids="b1",
            text="پاسخ بلند " * 50, user_text="[GIF]", buttons_json=None,
            callback_id=None, callback_message_id=None, tg_date=1000.0,
            landed_at=1001.0, woken_at=1002.0, rich=False, quote=False,
            export_buttons=True, media_kind="animation",
            messages_json=json.dumps([{
                "message_id": 42, "user_text": "[GIF]",
                "media_kind": "animation", "tg_date": 1000.0,
                "landed_at": 1001.0, "woken_at": 1002.0}]))
        rc, out = REPLY.do_reply(args, base_dir=str(base), runner=runner)
        self.assertEqual(rc, 0, out)
        eid = out["export_entry_id"]
        entry = ARCHIVE.load_valid(str(base), eid, OWNER)
        self.assertEqual(entry["message_ids"], [99])
        send = [c for c in calls if "send-message" in c][0]
        buttons = json.loads(send[send.index("--buttons-json") + 1])
        actions = [b["action"] for row in buttons for b in row]
        self.assertIn(f"export_md:{eid}", actions)
        metric = [c for c in calls if "metrics.py" in " ".join(c)][0]
        self.assertIn("--media-kind", metric)
        self.assertEqual(metric[metric.index("--media-kind") + 1],
                         "animation")


class OutboundKinds(unittest.TestCase):
    def put(self, td, name, data):
        p = pathlib.Path(td) / name
        p.write_bytes(data)
        return str(p)

    def test_validate_outbound_kind(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(HELPER.validate_outbound_kind(
                self.put(td, "a.gif", GIF), "animation"), ".gif")
            self.assertEqual(HELPER.validate_outbound_kind(
                self.put(td, "s.webp", WEBP), "sticker"), ".webp")
            self.assertEqual(HELPER.validate_outbound_kind(
                self.put(td, "v.ogg", OGG), "voice"), ".ogg")
            with self.assertRaises(SystemExit):
                HELPER.validate_outbound_kind(
                    self.put(td, "fake.gif", b"<html>"), "animation")
            with self.assertRaises(SystemExit):
                HELPER.validate_outbound_kind(
                    self.put(td, "v.mp3", b"ID3" + b"\0" * 8), "voice")
            with self.assertRaises(SystemExit):
                HELPER.validate_outbound_kind(
                    self.put(td, "a.exe", b"MZ" + b"\0" * 8), "animation")

    def test_upload_with_buttons_binds_token(self):
        with tempfile.TemporaryDirectory() as td:
            path = self.put(td, "a.gif", GIF)
            captured = {}
            orig = (HELPER.validate_send_path, HELPER.require_owner_chat,
                    HELPER.call_multipart, HELPER.build_inline_keyboard,
                    HELPER.bind_callback_message)
            try:
                HELPER.validate_send_path = lambda p: p
                HELPER.require_owner_chat = lambda c: None
                HELPER.build_inline_keyboard = lambda cid, rows, **kw: (
                    {"inline_keyboard": [[{"text": "✅",
                                           "callback_data": "cb1:x"}]]},
                    ["tok1"])
                HELPER.bind_callback_message = lambda tokens, mid: \
                    captured.update(bound=(tokens, mid))
                def fake_multipart(method, fields, field, fp, file_bytes=None):
                    captured.update(method=method, fields=fields, field=field)
                    return {"ok": True, "result": {"message_id": 321}}
                HELPER.call_multipart = fake_multipart
                res = HELPER.upload_file(
                    "sendAnimation", "animation", OWNER, path, "کپشن",
                    buttons=[[{"text": "✅ رسید", "action": "ok"}]],
                    kind="animation")
            finally:
                (HELPER.validate_send_path, HELPER.require_owner_chat,
                 HELPER.call_multipart, HELPER.build_inline_keyboard,
                 HELPER.bind_callback_message) = orig
            self.assertTrue(res["ok"])
            self.assertEqual(captured["method"], "sendAnimation")
            self.assertIn("reply_markup", captured["fields"])
            self.assertEqual(captured["bound"], (["tok1"], 321))


class MetricsMediaKind(unittest.TestCase):
    def test_record_media_kind(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "metrics.jsonl")
            r = subprocess.run(
                [sys.executable, str(ROOT / "bin/metrics.py"),
                 "--metrics-file", path, "record", "--chat-id", str(OWNER),
                 "--message-id", "42", "--media-kind", "animation",
                 "--tg-date", "1000", "--landed-at", "1001",
                 "--woken-at", "1002", "--replied-at", "1010"],
                capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            row = json.loads(pathlib.Path(path).read_text().strip())
            self.assertEqual(row["media_kind"], "animation")


class PromptRecipe(unittest.TestCase):
    def test_worker_prompt_has_media_recipe(self):
        tpl = json.loads((ROOT / "hooks/telegram-bridge.template.json")
                         .read_text())
        prompt = tpl["prompt"]
        for needle in ("media-fetch.py", "--stdin-json",
                       "media-frames.py", "doc-extract.py", "[GIF]",
                       "[فایل:", "همیشه با reply.py جواب بده",
                       "doc_summary_more", "--export-buttons",
                       "send-animation-file", "آلبوم", "reply_to_media"):
            self.assertIn(needle, prompt)
        self.assertNotIn("/new", prompt)


if __name__ == "__main__":
    unittest.main()
