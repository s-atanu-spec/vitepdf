# -*- coding: utf-8 -*-
"""
VitePDF operations added in version 1.2: mixed merge, image output
(compress, convert, resize, black and white), hidden-data removal, repair,
PDF to JPG, split, rotate, password, organize pages, blank PDF, screen capture.

Every job has the same shape:  job(files, option, report, status).
Windows hand their answers over in PARAMS before the job starts.

Created by Atanu Sarkar. Made with Claude.
"""

import io
import json
import struct
import time
import traceback
from pathlib import Path

import vp_core as core
from vp_core import (KB, LADDER, LOW_LEVEL, OPT_LEVEL, PRESETS, SourceImage,
                     _encode_jpeg, _find_level, _finish, _lower_first, _opener,
                     _pikepdf, _pil, _reason, _release, compress_pdf, fmt_size,
                     images_to_pdf, log, unique_path, write_file)
from vp_core import Skip

PARAMS = {}                                 # filled by a window before its job runs

PAPER = {"A4": (595.276, 841.890), "Letter": (612.0, 792.0), "Legal": (612.0, 1008.0)}


def is_pdf(f):
    return Path(f).suffix.lower() == ".pdf"


def _steps(files, status, verb):
    """Yield each file, updating the progress text and honouring Cancel."""
    for i, f in enumerate(files, 1):
        if status.get("cancel"):
            return
        status["text"] = "%s %d of %d" % (verb, i, len(files))
        status["name"] = f.name
        yield f


def _fail(report, f, what, e):
    log("%s failed:\n%s" % (what, traceback.format_exc()))
    report.fail("%s: could not be %s (%s)." % (f.name, what, _reason(e)))


def _save(report, folder, stem, ext, data):
    out = write_file(unique_path(folder, stem, ext), data)
    report.outputs.append(out)
    return out


# --------------------------------------------------------------------------
# Settings: presets and recently used sizes
# --------------------------------------------------------------------------

def _settings_path():
    return core.data_dir() / "settings.json"


def load_settings():
    data = {"presets": [None, None], "recent": []}
    try:
        got = json.loads(_settings_path().read_text(encoding="utf-8"))
        if isinstance(got, dict):
            data.update(got)
    except Exception:
        pass
    presets = [p if isinstance(p, dict) else None for p in list(data.get("presets") or [])[:2]]
    data["presets"] = presets + [None] * (2 - len(presets))
    data["recent"] = [r for r in list(data.get("recent") or []) if isinstance(r, list) and len(r) == 2][:3]
    return data


def save_settings(data):
    tmp = _settings_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    tmp.replace(_settings_path())


def remember_size(amount, unit):
    data = load_settings()
    entry = [float(amount), unit.upper()]
    data["recent"] = ([entry] + [r for r in data["recent"] if r != entry])[:3]
    save_settings(data)


def preset_label(i):
    p = load_settings()["presets"][i]
    return (p.get("name") or "Preset %d" % (i + 1)) if p else "Preset %d" % (i + 1)


# --------------------------------------------------------------------------
# Hidden data: lossless clean-up of JPG, PNG and PDF
# --------------------------------------------------------------------------

def _orientation_exif(o):
    tiff = (struct.pack("<2sHI", b"II", 42, 8) + struct.pack("<H", 1) +
            struct.pack("<HHIHH", 0x0112, 3, 1, o, 0) + struct.pack("<I", 0))
    body = b"Exif\x00\x00" + tiff
    return b"\xff\xe1" + struct.pack(">H", len(body) + 2) + body


def strip_jpeg(data, orientation=None):
    """Remove comments, EXIF, XMP and anything after the picture, without
    touching a single pixel. Colour profile and orientation are kept."""
    if data[:2] != b"\xff\xd8":
        raise ValueError("not a JPEG")
    out = [b"\xff\xd8"]
    if orientation and orientation != 1:
        out.append(_orientation_exif(orientation))
    pos, n = 2, len(data)
    while pos + 4 <= n:
        if data[pos] != 0xFF:
            raise ValueError("damaged JPEG")
        marker = data[pos + 1]
        if marker == 0xFF:                  # padding
            pos += 1
            continue
        if marker == 0xD9:                  # end of picture: drop whatever follows
            out.append(b"\xff\xd9")
            return b"".join(out)
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:
            out.append(data[pos:pos + 2])
            pos += 2
            continue
        length = struct.unpack(">H", data[pos + 2:pos + 4])[0]
        seg = data[pos:pos + 2 + length]
        keep = True
        if 0xE1 <= marker <= 0xEF or marker == 0xFE:
            keep = ((marker == 0xE2 and seg[4:16] == b"ICC_PROFILE\x00") or
                    (marker == 0xEE and seg[4:9] == b"Adobe"))
        elif marker == 0xE0 and seg[4:9] == b"JFXX\x00":
            keep = False                    # embedded thumbnail
        if keep:
            out.append(seg)
        pos += 2 + length
        if marker == 0xDA:                  # scan data runs up to the next real marker
            start = pos
            while True:
                pos = data.find(b"\xff", pos)
                if pos < 0 or pos + 1 >= n:
                    out.append(data[start:])
                    return b"".join(out)
                nxt = data[pos + 1]
                if nxt == 0x00 or nxt == 0xFF or 0xD0 <= nxt <= 0xD7:
                    pos += 2 if nxt != 0xFF else 1
                    continue
                break
            out.append(data[start:pos])
    out.append(data[pos:])
    return b"".join(out)


_PNG_KEEP = {b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS", b"gAMA", b"cHRM", b"sRGB",
             b"iCCP", b"sBIT", b"bKGD", b"pHYs", b"acTL", b"fcTL", b"fdAT"}


def strip_png(data):
    """Remove text notes, EXIF, time stamps and anything after the picture."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    out = [data[:8]]
    pos = 8
    while pos + 12 <= len(data):
        length, ctype = struct.unpack(">I4s", data[pos:pos + 8])
        chunk = data[pos:pos + 12 + length]
        pos += 12 + length
        if ctype in _PNG_KEEP:
            out.append(chunk)
        if ctype == b"IEND":
            break
    return b"".join(out)


_RISKY_ACTIONS = ("/JavaScript", "/Launch", "/ImportData", "/SubmitForm", "/GoToR", "/GoToE", "/Rendition")


def clean_pdf(pdf):
    """Remove document information, scripts, attachments and private
    application data. Returns how many things were removed."""
    pikepdf = _pikepdf()
    count = [0]

    def drop(obj, key):
        try:
            if obj is not None and key in obj:
                del obj[key]
                count[0] += 1
        except Exception:
            pass

    def risky(action):
        try:
            return action is not None and str(action.get("/S")) in _RISKY_ACTIONS
        except Exception:
            return False

    # The library's own sweeps first: they walk the whole document, including
    # attachments fixed to a page and scripts on form fields.
    try:
        from pikepdf import sanitize
        for name in ("remove_attachments", "remove_javascript", "remove_private_app_data",
                     "remove_thumbnails", "remove_collection"):
            try:
                getattr(sanitize, name)(pdf)
            except Exception:
                log("clean-up step %s failed:\n%s" % (name, traceback.format_exc()))
    except ImportError:
        pass
    root = pdf.Root
    for key in ("/Metadata", "/PieceInfo", "/AA", "/Collection"):
        drop(root, key)
    if str(root.get("/PageMode")) == "/UseAttachments":
        drop(root, "/PageMode")
    if risky(root.get("/OpenAction")):
        drop(root, "/OpenAction")
    names = root.get("/Names")
    for key in ("/JavaScript", "/EmbeddedFiles"):
        drop(names, key)
    try:
        for key in list(pdf.docinfo.keys()):
            del pdf.docinfo[key]
            count[0] += 1
    except Exception:
        pass
    acro = root.get("/AcroForm")
    drop(acro, "/XFA")
    seen, images = set(), []
    for page in pdf.pages:
        obj = page.obj
        for key in ("/AA", "/PieceInfo", "/Metadata", "/Thumb"):
            drop(obj, key)
        try:
            # A file fixed to the page with a paper-clip note.
            annots = obj.get("/Annots")
            if annots is not None:
                def attached(a):
                    if str(a.get("/Subtype")) == "/FileAttachment":
                        return True
                    parent = a.get("/Parent")       # the pop-up note of such a paper clip
                    return parent is not None and str(parent.get("/Subtype")) == "/FileAttachment"
                kept = [a for a in annots if not attached(a)]
                if len(kept) != len(annots):
                    count[0] += len(annots) - len(kept)
                    obj.Annots = pikepdf.Array(kept)
        except Exception:
            log("page attachments could not be removed:\n" + traceback.format_exc())
        try:
            for annot in (obj.get("/Annots") or []):
                drop(annot, "/AA")
                if risky(annot.get("/A")):
                    drop(annot, "/A")
        except Exception:
            pass
        core._walk_images(core._page_resources(obj), seen, images)
    for img in images:
        drop(img, "/Metadata")
        try:
            if core._filters(img) == ["/DCTDecode"]:
                raw = img.read_raw_bytes()
                new = strip_jpeg(raw)
                if len(new) < len(raw):
                    img.write(new, filter=pikepdf.Name.DCTDecode)
                    count[0] += 1
        except Exception:
            pass
    return count[0]


def clean_leftovers(data):
    """Open a cleaned PDF again and name anything that is still inside."""
    pikepdf = _pikepdf()
    left = set()
    try:
        with pikepdf.open(io.BytesIO(data)) as pdf:
            try:
                if len(pdf.attachments):
                    left.add("attachments")
            except Exception:
                pass
            names = pdf.Root.get("/Names")
            if names is not None:
                if "/EmbeddedFiles" in names:
                    left.add("attachments")
                if "/JavaScript" in names:
                    left.add("scripts")
            try:
                if len(pdf.docinfo.keys()):
                    left.add("document information")
            except Exception:
                pass
            if "/Metadata" in pdf.Root:
                left.add("document information")
            for obj in pdf.objects:
                try:
                    if not isinstance(obj, pikepdf.Dictionary):
                        continue
                    if str(obj.get("/Subtype")) == "/FileAttachment" or \
                            str(obj.get("/Type")) == "/Filespec" and "/EF" in obj:
                        left.add("attachments")
                    if str(obj.get("/S")) == "/JavaScript" or "/JS" in obj:
                        left.add("scripts")
                except Exception:
                    pass
    except Exception:
        log("the cleaned copy could not be re-checked:\n" + traceback.format_exc())
        left.add("the copy could not be re-checked")
    return sorted(left)


# --------------------------------------------------------------------------
# Merge: pictures and PDFs together
# --------------------------------------------------------------------------

def job_merge(files, preset, report, status):
    pikepdf = _pikepdf()
    status["text"] = "Merging %d files" % len(files)
    blobs, used = [], []
    for f in files:
        if status.get("cancel"):
            return
        status["name"] = f.name
        try:
            if is_pdf(f):
                core.check_size(f)
                data = (f.read_bytes(), core.password_for(f))
                core.open_pdf(data[0], data[1]).close()
            else:
                item = SourceImage(f)
                data = images_to_pdf([item], "original")[0]
                _release([item])
            blobs.append(data)
            used.append(f)
        except Exception as e:
            log("merge failed for one file:\n%s" % traceback.format_exc())
            report.fail("%s: skipped (%s)." % (f.name, _reason(e)))
    if not blobs:
        return
    status["name"] = ""
    data, fits, low = compress_pdf(_opener(blobs), preset)
    _finish(report, data, fits, low, preset, used[0].parent, used[0].stem + "_merged",
            "Merged PDF (%d files)" % len(used))


# --------------------------------------------------------------------------
# Pictures that stay pictures
# --------------------------------------------------------------------------

def _jpeg(item, cap, quality, gray=False, fast=False):
    return _encode_jpeg(item.base(), cap, quality, gray, fast=fast, icc=item.icc)[0]


def _open_plain(path):
    """The picture upright, with its transparency kept."""
    Image = _pil()
    from PIL import ImageOps
    im = Image.open(io.BytesIO(Path(path).read_bytes()))
    im.load()
    im = ImageOps.exif_transpose(im)
    if im.mode not in ("1", "L", "LA", "P", "RGB", "RGBA"):
        im = im.convert("RGB")
    return im


def _png_bytes(im, level=6):
    buf = io.BytesIO()
    im.save(buf, "PNG", compress_level=level)
    return buf.getvalue()


def job_img_compress(files, preset, report, status):
    info = PRESETS[preset]
    limit = info["limit"]
    for f in _steps(files, status, "Compressing"):
        try:
            item = SourceImage(f)
            if limit is None:
                if item.format == "PNG" and not core.FORCE_GRAY:
                    data = _png_bytes(_open_plain(f), 9)
                    ext, enough = ".png", len(data) <= 0.95 * item.file_len
                else:
                    cap, q, _g = LADDER[OPT_LEVEL]
                    data = _jpeg(item, cap, q)
                    ext = ".jpg"
                    enough = item.kind != "jpeg" or core.FORCE_GRAY or len(data) <= 0.8 * item.file_len
                _release([item])
                if not enough:
                    report.info("%s: already optimized. No smaller version is possible "
                                "without visible loss." % f.name)
                    continue
                _finish(report, data, True, False, preset, f.parent, f.stem, f.name, ext=ext)
                continue
            if item.file_len <= limit and not core.FORCE_GRAY:
                report.info("%s: already %s (%s). No new file needed."
                            % (f.name, _lower_first(info["label"]), fmt_size(item.file_len)))
                continue
            if item.format == "PNG" and not core.FORCE_GRAY:
                data = _png_bytes(_open_plain(f), 9)
                if len(data) <= limit:
                    _release([item])
                    _finish(report, data, True, False, preset, f.parent, f.stem, f.name, ext=".png")
                    continue

            def evaluate(k):
                cap, q, gray = LADDER[k]
                d = _jpeg(item, cap, q, gray, fast=True)
                return len(d), d

            levels = list(range(len(LADDER)))
            pos, data, fits = _find_level(levels, evaluate, limit, first=OPT_LEVEL)
            _release([item])
            _finish(report, data, fits, fits and pos >= LOW_LEVEL, preset, f.parent, f.stem,
                    f.name, ext=".jpg")
        except Exception as e:
            _fail(report, f, "compressed", e)


def job_img_convert(files, target, report, status):
    for f in _steps(files, status, "Converting"):
        try:
            item = SourceImage(f)
            if target == "jpg":
                if item.format in ("JPEG", "MPO"):
                    report.info("%s: is already a JPG." % f.name)
                    continue
                data = _jpeg(item, None, 92)
                _release([item])
            else:
                if item.format == "PNG":
                    report.info("%s: is already a PNG." % f.name)
                    continue
                data = _png_bytes(_open_plain(f))
            _save(report, f.parent, f.stem, "." + target, data)
        except Exception as e:
            _fail(report, f, "converted", e)


def job_img_bw(files, _option, report, status):
    for f in _steps(files, status, "Converting"):
        try:
            item = SourceImage(f)
            if item.format == "PNG":
                im = _open_plain(f)
                data = _png_bytes(im.convert("LA" if "A" in im.getbands() or "transparency" in im.info else "L"))
                ext = ".png"
            else:
                data = _encode_jpeg(item.base(), None, 90, True)[0]
                ext = ".jpg"
                _release([item])
            _save(report, f.parent, f.stem + "_bw", ext, data)
        except Exception as e:
            _fail(report, f, "converted", e)


def job_img_clean(files, _option, report, status):
    for f in _steps(files, status, "Cleaning"):
        try:
            item = SourceImage(f)
            raw = f.read_bytes()
            if item.format in ("JPEG", "MPO"):
                if item.jpeg_len:
                    raw = raw[:item.jpeg_len]
                data, ext = strip_jpeg(raw, item.orientation), ".jpg"
            elif item.format == "PNG":
                data, ext = strip_png(raw), ".png"
            else:
                report.fail("%s: hidden data can be removed from JPG and PNG. Use "
                               "Convert to JPG for this file; that removes it as well." % f.name)
                continue
            if data == f.read_bytes():
                report.info("%s: has no hidden data. No new file needed." % f.name)
                continue
            _save(report, f.parent, f.stem + "_clean", ext, data)
        except Exception as e:
            _fail(report, f, "cleaned", e)


def job_img_repair(files, _option, report, status):
    Image = _pil()
    from PIL import ImageFile
    for f in _steps(files, status, "Repairing"):
        raw = f.read_bytes()
        try:
            im = Image.open(io.BytesIO(raw))
            im.load()
            report.info("%s: opens without errors. No repair needed." % f.name)
            continue
        except Exception:
            pass
        ImageFile.LOAD_TRUNCATED_IMAGES = True
        try:
            im = Image.open(io.BytesIO(raw))
            fmt = im.format
            im.load()
            if fmt == "PNG":
                data, ext = _png_bytes(im), ".png"
            else:
                buf = io.BytesIO()
                core._flatten(im).save(buf, "JPEG", quality=95)
                data, ext = buf.getvalue(), ".jpg"
            out = _save(report, f.parent, f.stem + "_repaired", ext, data)
            report.warning("%s: repaired as %s. Part of the picture was missing and shows as a "
                           "plain area. Check the result." % (f.name, out.name))
        except Exception as e:
            _fail(report, f, "repaired", e)
        finally:
            ImageFile.LOAD_TRUNCATED_IMAGES = False


def job_img_resize(files, _option, report, status):
    Image = _pil()
    from PIL import ImageOps
    w, h = int(PARAMS["width"]), int(PARAMS["height"])
    crop = PARAMS.get("mode", "crop") == "crop"
    limit = PARAMS.get("limit")             # bytes or None
    for f in _steps(files, status, "Resizing"):
        try:
            item = SourceImage(f)
            im = item.base()
            if im.mode == "CMYK":
                im = im.convert("RGB")
            if crop:
                out = ImageOps.fit(im, (w, h), Image.LANCZOS, centering=(0.5, 0.5))
            else:
                out = ImageOps.pad(im, (w, h), Image.LANCZOS,
                                   color=(255 if im.mode == "L" else (255, 255, 255)))
            _release([item])
            fits = True
            if limit:
                qualities = list(range(95, 14, -5))

                def evaluate(q):
                    d = _encode_jpeg(out, None, q, False, fast=True, icc=item.icc)[0]
                    return len(d), d

                _pos, data, fits = _find_level(qualities, evaluate, limit)
            else:
                data = _encode_jpeg(out, None, 92, False, icc=item.icc)[0]
            saved = _save(report, f.parent, "%s_%dx%d" % (f.stem, w, h), ".jpg", data)
            if not fits:
                report.warning("%s: resized, but could not get under %s. Saved at %s (%s)."
                               % (f.name, fmt_size(limit), fmt_size(len(data)), saved.name))
        except Exception as e:
            _fail(report, f, "resized", e)


# --------------------------------------------------------------------------
# PDF jobs
# --------------------------------------------------------------------------

def render_page(doc, index, dpi=200, max_side=6000):
    """One PDF page as an RGB picture."""
    page = doc[index]
    w, h = page.get_size()
    scale = dpi / 72.0
    longest = max(w, h) * scale
    if longest > max_side:
        scale *= max_side / longest
    return page.render(scale=scale).to_pil().convert("RGB")


def open_for_render(path_or_bytes, password=None):
    import pypdfium2 as pdfium
    if isinstance(path_or_bytes, bytes):
        data = path_or_bytes
    else:
        core.check_size(path_or_bytes)
        data = Path(path_or_bytes).read_bytes()
        password = password or core.password_for(path_or_bytes)
    doc = pdfium.PdfDocument(data, password=password)
    if len(doc) > core.MAX_PAGES:
        raise core.TooBig("the PDF has more than %d pages" % core.MAX_PAGES)
    try:
        doc.init_forms()          # without this, values typed into form fields are not drawn
    except Exception:
        log("form rendering is not available:\n" + traceback.format_exc())
    return doc


def job_pdf_tojpg(files, preset, report, status):
    info = PRESETS.get(preset, {"limit": None, "label": "Best quality", "suffix": ""})
    limit = info["limit"]
    for f in _steps(files, status, "Converting"):
        try:
            doc = open_for_render(f)
            n = len(doc)
            for i in range(n):
                if status.get("cancel"):
                    return
                status["name"] = "%s, page %d of %d" % (f.name, i + 1, n)
                im = render_page(doc, i, 300 if preset == "best" else 200)
                stem = f.stem if n == 1 else "%s_page%02d" % (f.stem, i + 1)
                if limit is None:
                    data = _encode_jpeg(im, None, 95 if preset == "best" else 85, False)[0]
                    _save(report, f.parent, stem + info["suffix"], ".jpg", data)
                    continue

                def evaluate(k, im=im):
                    cap, q, gray = LADDER[k]
                    d = _encode_jpeg(im, cap, q, gray, fast=True)[0]
                    return len(d), d

                levels = list(range(len(LADDER)))
                pos, data, fits = _find_level(levels, evaluate, limit, first=OPT_LEVEL)
                _finish(report, data, fits, fits and pos >= LOW_LEVEL, preset, f.parent, stem,
                        "%s page %d" % (f.name, i + 1), ext=".jpg")
        except Exception as e:
            _fail(report, f, "converted", e)


def _open_pdf(f, password=None):
    return core.open_pdf(f, password)


def _pdf_bytes(pdf, **kw):
    pikepdf = _pikepdf()
    buf = io.BytesIO()
    pdf.save(buf, compress_streams=True,
             object_stream_mode=pikepdf.ObjectStreamMode.generate, **kw)
    return buf.getvalue()


def job_pdf_split(files, _option, report, status):
    pikepdf = _pikepdf()
    for f in _steps(files, status, "Splitting"):
        try:
            src = _open_pdf(f)
            n = len(src.pages)
            if n < 2:
                report.info("%s: has only one page." % f.name)
                continue
            for i in range(n):
                dst = pikepdf.new()
                core.copy_pages(dst, src, [i])
                core.carry_form(dst, src)
                _save(report, f.parent, "%s_page%02d" % (f.stem, i + 1), ".pdf", _pdf_bytes(dst))
        except Exception as e:
            _fail(report, f, "split", e)


def job_pdf_rotate(files, direction, report, status):
    angle = 90 if direction == "right" else -90
    for f in _steps(files, status, "Rotating"):
        try:
            pdf = _open_pdf(f)
            for page in pdf.pages:
                page.rotate(angle, relative=True)
            _save(report, f.parent, f.stem + "_rotated", ".pdf", _pdf_bytes(pdf))
        except Exception as e:
            _fail(report, f, "rotated", e)


def job_pdf_bw(files, _option, report, status):
    core.FORCE_GRAY = True
    for f in _steps(files, status, "Converting"):
        try:
            if not core._pdf_images(_open_pdf(f)):
                report.info("%s: has no pictures to convert. Coloured text and drawings "
                            "are not changed." % f.name)
                continue
            data = compress_pdf(_opener([str(f)]), "optimized")[0]
            _save(report, f.parent, f.stem + "_bw", ".pdf", data)
        except Exception as e:
            _fail(report, f, "converted", e)


def job_pdf_clean(files, _option, report, status):
    for f in _steps(files, status, "Cleaning"):
        try:
            pdf = _open_pdf(f)
            clean_pdf(pdf)
            try:
                pdf.remove_unreferenced_resources()
            except Exception:
                pass
            data = _pdf_bytes(pdf)
            left = clean_leftovers(data)
            out = _save(report, f.parent, f.stem + "_clean", ".pdf", data)
            if left:
                report.warning("%s: saved, but some hidden data could not be removed (%s). "
                               "Check the copy before you share it." % (out.name, ", ".join(left)))
        except Exception as e:
            _fail(report, f, "cleaned", e)


def job_pdf_repair(files, _option, report, status):
    for f in _steps(files, status, "Repairing"):
        try:
            pdf = _open_pdf(f)
            try:
                problems = pdf.check_pdf_syntax()
            except Exception:
                problems = ["?"]
            if not problems:
                report.info("%s: opens without errors. No repair needed." % f.name)
                continue
            _save(report, f.parent, f.stem + "_repaired", ".pdf", _pdf_bytes(pdf))
        except Exception as e:
            _fail(report, f, "repaired", e)


def job_pdf_password(files, _option, report, status):
    pikepdf = _pikepdf()
    add = PARAMS.get("mode", "add") == "add"
    password = PARAMS.get("password") or ""
    if add and len(password) < 4:
        for f in files:
            report.fail("%s: no protected copy was made. A password needs at least 4 characters."
                        % f.name)
        return
    for f in _steps(files, status, "Protecting" if add else "Unlocking"):
        try:
            if add:
                pdf = _open_pdf(f)
                data = _pdf_bytes(pdf, encryption=pikepdf.Encryption(user=password, owner=password, R=6))
                _save(report, f.parent, f.stem + "_protected", ".pdf", data)
            else:
                try:
                    pdf = _open_pdf(f)          # restrictions only: opens without a password
                    if not pdf.is_encrypted:
                        report.info("%s: has no password." % f.name)
                        continue
                except pikepdf.PasswordError:
                    pdf = _open_pdf(f, password)
                _save(report, f.parent, f.stem + "_unlocked", ".pdf", _pdf_bytes(pdf))
        except pikepdf.PasswordError:
            report.fail("%s: that password is not correct." % f.name)
        except Exception as e:
            _fail(report, f, "saved", e)


def crop_box(mediabox, rotation, frac):
    """Turn a rectangle drawn on the upright page (fractions, origin top
    left) into PDF page coordinates."""
    x0, y0, x1, y1 = [float(v) for v in mediabox]
    w, h = x1 - x0, y1 - y0
    u0, v0, u1, v1 = frac
    pts = []
    for u, v in ((u0, v0), (u1, v1)):
        r = rotation % 360
        if r == 0:
            fx, fy = u, 1 - v
        elif r == 90:
            fx, fy = v, u
        elif r == 180:
            fx, fy = 1 - u, v
        else:
            fx, fy = 1 - v, 1 - u
        pts.append((x0 + fx * w, y0 + fy * h))
    xs, ys = sorted(p[0] for p in pts), sorted(p[1] for p in pts)
    return [xs[0], ys[0], xs[1], ys[1]]


MM = 72.0 / 25.4


def clean_cuts(image, slice_px, look_back=0.2):
    """Where to cut a tall page picture into pieces of at most slice_px rows: at an empty
    band between lines when one lies in the last part of the piece, otherwise at the limit.
    -> [row, ...] ending with the picture's height."""
    Image = _pil()
    h = image.height
    ink = image.convert("L").point(lambda v: 255 if v < 244 else 0).resize((1, h), Image.BOX)
    empty = [v == 0 for v in ink.tobytes()]
    cuts, pos = [], 0
    slice_px = max(8, int(slice_px))
    while h - pos > slice_px:
        limit = pos + slice_px
        best = None
        row = limit
        low = limit - max(4, int(slice_px * look_back))
        while row > low:
            if empty[row - 1]:
                end = row
                while row > low and empty[row - 1]:
                    row -= 1
                best = (row + end) // 2 if end < limit or row > low else end
                break
            row -= 1
        cut = best if best and best > pos + 4 else limit
        cuts.append(cut)
        pos = cut
    cuts.append(h)
    return cuts


def place_on_paper(dst, one, paper="A4", margin_mm=10, split=False):
    """Draw the single page of the PDF `one` onto fresh pages of dst.

    paper: "keep" (the page's own size) or a name from PAPER. The page is made smaller to
    fit inside the margins, never larger. With split, a page too tall for the paper is
    continued on further pages, cut between lines where possible.
    -> number of pages added. Links and form fields of the page are not carried over."""
    pikepdf = _pikepdf()
    page = one.pages[0]
    x0, y0, x1, y1 = [float(v) for v in page.trimbox]
    pw, ph = x1 - x0, y1 - y0
    if int(page.obj.get("/Rotate", 0)) % 180:
        pw, ph = ph, pw
    m = max(0.0, min(float(margin_mm), 60.0)) * MM
    if paper == "keep" or paper not in PAPER:
        W, H = pw, ph
    else:
        W, H = PAPER[paper]
        if pw > ph * 1.15 and not split:
            W, H = H, W                                   # a wide page goes on wide paper
    cw, ch = W - 2 * m, H - 2 * m
    if cw < 36 or ch < 36:
        raise Skip("the margin is too large for this paper")
    formx = dst.copy_foreign(page.as_form_xobject())

    def add(scale, left, top, clip):
        new = dst.add_blank_page(page_size=(W, H))
        name = new.add_resource(formx, pikepdf.Name.XObject)
        rect = pikepdf.Rectangle(left, top - ph * scale, left + pw * scale, top)
        draw = new.calc_form_xobject_placement(formx, name, rect, allow_shrink=True, allow_expand=True)
        new.contents_add(b"q %.3f %.3f %.3f %.3f re W n\n" % clip + draw + b"\nQ\n")

    wide = min(cw / pw, 1.0)
    if not split or ph * wide <= ch + 0.5:
        s = min(cw / pw, ch / ph, 1.0)
        add(s, m + (cw - pw * s) / 2.0, H - m - (ch - ph * s) / 2.0, (m, m, cw, ch))
        return 1
    s = wide
    buf = io.BytesIO()
    one.save(buf)
    shot = render_page(open_for_render(buf.getvalue()), 0, dpi=48, max_side=20000)
    per = shot.height / ph                                # picture rows per PDF point
    cuts = clean_cuts(shot, int(ch / s * per))
    pos = 0
    for cut in cuts[:400]:
        a, b = pos / per, min(cut / per, ph)              # this piece, in points from the top
        piece = (b - a) * s
        add(s, m + (cw - pw * s) / 2.0, H - m + a * s, (m, H - m - piece, cw, piece))
        pos = cut
    return min(len(cuts), 400)


def job_pdf_organize(files, _option, report, status):
    """PARAMS: pages = [{index | blank | image, rotate, crop, selected, paper}],
    mode = one | selected | each. paper = {"size", "margin", "split"}."""
    pikepdf = _pikepdf()
    f = files[0]
    status["text"] = "Saving pages"
    status["name"] = f.name
    try:
        src = _open_pdf(f, PARAMS.get("password"))
        entries = PARAMS["pages"]
        mode = PARAMS.get("mode", "one")
        if mode == "selected":
            entries = [e for e in entries if e.get("selected")]
        if not entries:
            report.info("No pages to save.")
            return

        notes = set()

        def shape(page, e):
            if e.get("rotate"):
                page.rotate(int(e["rotate"]), relative=True)
            if e.get("crop"):
                total = int(page.obj.get("/Rotate", 0))
                box = crop_box(page.mediabox, total, e["crop"])
                page.obj.MediaBox = box
                page.obj.CropBox = box

        def build(part):
            dst = pikepdf.new()
            held = []                                 # helper documents stay open until the save
            try:
                for e in part:
                    paper = e.get("paper")
                    if "index" in e and not paper:
                        shape(core.copy_pages(dst, src, [e["index"]])[0], e)
                        continue
                    if e.get("blank") and not paper:
                        dst.add_blank_page(page_size=tuple(e["blank"]))
                        continue
                    if "index" in e:
                        one = pikepdf.new()
                        one.pages.append(src.pages[e["index"]])
                        if one.pages[0].obj.get("/Annots"):
                            notes.add("links")
                            del one.pages[0].obj["/Annots"]
                    elif e.get("blank"):
                        one = pikepdf.new()
                        one.add_blank_page(page_size=tuple(e["blank"]))
                    else:
                        item = SourceImage(Path(e["image"]))
                        one = pikepdf.open(io.BytesIO(images_to_pdf([item], "original")[0]))
                        _release([item])
                    held.append(one)
                    shape(one.pages[0], e)
                    if paper:
                        place_on_paper(dst, one, paper.get("size", "A4"), paper.get("margin", 10),
                                       bool(paper.get("split")))
                    else:
                        dst.pages.append(one.pages[0])
                core.carry_form(dst, src)
                return _pdf_bytes(dst)
            finally:
                for one in held:
                    try:
                        one.close()
                    except Exception:
                        pass

        if mode == "each":
            for n, e in enumerate(entries, 1):
                _save(report, f.parent, "%s_page%02d" % (f.stem, n), ".pdf", build([e]))
        else:
            stem = f.stem + ("_pages" if mode == "selected" else "_organized")
            _save(report, f.parent, stem, ".pdf", build(entries))
        if notes:
            report.info("Pages put on new paper are drawn again: their links and form fields are not "
                        "carried over. Text can still be selected.")
    except Skip as e:
        report.fail("%s: not saved, %s." % (f.name, e))
    except Exception as e:
        _fail(report, f, "saved", e)


# --------------------------------------------------------------------------
# No file selected: blank PDF and screen capture
# --------------------------------------------------------------------------

def make_blank(folder, size="A4", landscape=False, pages=1):
    pikepdf = _pikepdf()
    w, h = PAPER.get(size, PAPER["A4"])
    if landscape:
        w, h = h, w
    pdf = pikepdf.new()
    for _ in range(max(1, min(int(pages), 500))):
        pdf.add_blank_page(page_size=(w, h))
    pdf.docinfo["/Producer"] = "%s %s" % (core.APP_NAME, core.VERSION)
    out = write_file(unique_path(folder, "Blank %s%s" % (size, " landscape" if landscape else "")),
                     _pdf_bytes(pdf))
    return out


def picture_to_pdf(im):
    """Screen pixels as a lossless one-page PDF."""
    if im.mode not in ("RGB", "L"):
        im = im.convert("RGB")
    payload = core._png_payload(_png_bytes(im))
    pw, ph = im.size[0] * 72.0 / 96.0, im.size[1] * 72.0 / 96.0
    box = core.A4_PT if ph >= pw else (core.A4_PT[1], core.A4_PT[0])
    s = min(1.0, box[0] / pw, box[1] / ph)
    return core.build_image_pdf([(payload, (pw * s, ph * s))])


def save_capture(folder, im):
    out = write_file(unique_path(folder, "vitepdf-capture"),
                     picture_to_pdf(im))
    return out


# --------------------------------------------------------------------------
# Stitch pictures, saved emails and Markdown files
# --------------------------------------------------------------------------

STITCH_MAX_SIDE = 30000          # longest side of a stitched picture, in pixels


def stitch(images, direction="h", fit="scale"):
    """Join pictures side by side ("h") or top to bottom ("v").
    fit "scale": every picture is brought to the smallest height (or width), so nothing is
    enlarged. fit "pad": sizes are kept and the gaps are filled with white."""
    Image = _pil()
    if len(images) < 2:
        raise ValueError("two or more pictures are needed")
    across = direction == "h"
    ims = []
    if fit == "scale":
        target = min((im.height if across else im.width) for im in images)
        for im in images:
            w, h = im.size
            if across and h != target:
                im = im.resize((max(1, round(w * target / h)), target), Image.LANCZOS)
            elif not across and w != target:
                im = im.resize((target, max(1, round(h * target / w))), Image.LANCZOS)
            ims.append(im)
    else:
        ims = list(images)
    total = sum((im.width if across else im.height) for im in ims)
    other = max((im.height if across else im.width) for im in ims)
    if total > STITCH_MAX_SIDE or other > STITCH_MAX_SIDE or total * other > 250_000_000:
        raise Skip("the stitched picture would be too large")
    out = Image.new("RGB", (total, other) if across else (other, total), (255, 255, 255))
    pos = 0
    for im in ims:
        if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
            im = im.convert("RGBA")
            mask = im.split()[3]
        else:
            mask = None
        rgb = im.convert("RGB")
        if across:
            out.paste(rgb, (pos, (other - im.height) // 2), mask)
            pos += im.width
        else:
            out.paste(rgb, ((other - im.width) // 2, pos), mask)
            pos += im.height
    return out


def job_img_stitch(files, option, report, status):
    """option: "h:scale", "h:pad", "v:scale" or "v:pad"."""
    direction, _sep, fit = (option or "h:scale").partition(":")
    direction = "v" if direction == "v" else "h"
    fit = "pad" if fit == "pad" else "scale"
    if len(files) < 2:
        report.info("Select two or more pictures, then choose Stitch pictures.")
        return
    status["text"] = "Stitching %d pictures" % len(files)
    status["name"] = files[0].name
    try:
        images, lossless = [], True
        for f in files:
            if status.get("cancel"):
                return
            item = SourceImage(f)                     # the usual checks: size, format, pixels
            if item.format in ("JPEG", "MPO") or f.suffix.lower() in (".heic", ".heif"):
                lossless = False
            _release([item])
            images.append(_open_plain(f))
        out = stitch(images, direction, fit)
        if lossless:
            data, ext = _png_bytes(out), ".png"
        else:
            buf = io.BytesIO()
            out.save(buf, "JPEG", quality=95, subsampling=0, optimize=True)
            data, ext = buf.getvalue(), ".jpg"
        _save(report, files[0].parent, files[0].stem + " stitched", ext, data)
    except Skip as e:
        report.fail("Stitch: not done, %s." % e)
    except Exception as e:
        _fail(report, files[0], "stitched", e)


def job_eml(files, option, report, status):
    """option: "a4" or "long". Offline: nothing is fetched from the internet."""
    import vp_eml
    long = option == "long"
    header = bool(load_settings().get("eml_header", True))
    outside = locked = 0
    for f in _steps(files, status, "Converting"):
        try:
            data, counts = vp_eml.email_to_pdf(Path(f).read_bytes(), long=long, header=header)
            _save(report, f.parent, f.stem + (" (long page)" if counts.get("long") else ""), ".pdf", data)
            outside += counts.get("outside", 0)
            locked += counts.get("att_pdf_locked", 0)
            if long and not counts.get("long"):
                report.info("%s: saved with A4 pages (one long page was not possible)." % f.name)
        except vp_eml.Problem as e:
            report.fail("%s: %s" % (f.name, e))
        except Exception as e:
            _fail(report, f, "converted", e)
    if locked:
        report.info("%d attached PDF%s password protected and could not be added. The page header names %s."
                    % (locked, " is" if locked == 1 else "s are", "it" if locked == 1 else "them"))
    if outside:
        log("eml: %d picture(s) kept on the internet were left out" % outside)


def job_md(files, _option, report, status):
    import vp_eml
    for f in _steps(files, status, "Converting"):
        try:
            data, _counts = vp_eml.markdown_to_pdf(Path(f).read_bytes(), title=f.stem, base_dir=f.parent)
            _save(report, f.parent, f.stem, ".pdf", data)
        except vp_eml.Problem as e:
            report.fail("%s: %s" % (f.name, e))
        except Exception as e:
            _fail(report, f, "converted", e)
