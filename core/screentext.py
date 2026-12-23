"""
core/screentext.py — read the text in a picture on this computer, on a Mac.

macOS carries its own text reader (the Vision framework). It is exact, takes
well under a second, reads Hindi among 30 languages, works offline and sends the
picture nowhere. Reading whose chat is open used to need a cloud model, and on a
day when every one of them answered "503" no message could be sent.
"""
from __future__ import annotations

import difflib
import io
import platform
from dataclasses import dataclass


@dataclass
class Line:
    """One line of text, with its box as fractions of the picture (0-1)."""
    text: str
    left: float
    top: float
    right: float
    bottom: float

    @property
    def height(self) -> float:
        return self.bottom - self.top


def available() -> bool:
    if platform.system() != "Darwin":
        return False
    try:
        import Vision  # noqa: F401
        return True
    except Exception:
        return False


def warm() -> None:
    """Load the reader. The first reading in a process takes up to half a minute,
    later ones a fraction of a second, so it is done once ahead of need."""
    if available():
        from PIL import Image, ImageDraw
        image = Image.new("RGB", (640, 120), "white")
        ImageDraw.Draw(image).text((20, 40), "Hello, this is a line of text", fill="black",
                                   font_size=28)
        read(image)
        read(image, hindi=True)


def find(image, want: str) -> list[Line] | None:
    """Every place in the picture that shows `want`: the box of those words alone,
    with the whole line as its text. A menu bar is read as one line ("Home
    Pricing Help"), and the middle of that line is not "Help"."""
    words = " ".join(want.split())
    if not words:
        return []
    return read(image, hindi=any("\u0900" <= c <= "\u097f" for c in words), _want=words)


def read(image, hindi: bool = False, _want: str = "") -> list[Line] | None:
    """Every line of text in a PIL image, top to bottom. None when it cannot be
    read here, which is different from [] (read, and there is no text). `hindi`
    when Devanagari is expected: a few such words in an English window are
    otherwise read as Latin or Cyrillic look-alikes."""
    if not available():
        return None
    try:
        import objc
        import Vision
        from Foundation import NSData
        with objc.autorelease_pool():
            buf = io.BytesIO()
            image.convert("RGB").save(buf, "PNG", compress_level=1)
            data = buf.getvalue()
            handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(
                NSData.dataWithBytes_length_(data, len(data)), None)
            request = Vision.VNRecognizeTextRequest.alloc().init()
            request.setRecognitionLevel_(0)                 # accurate
            # Names are not dictionary words: "correcting" them changes them.
            request.setUsesLanguageCorrection_(False)
            # Of a list, only the first language's script is read (and Latin): with
            # English first, a Hindi name came out as "ЗІН7".
            if hindi:
                request.setRecognitionLanguages_(["hi-IN", "en-US"])
            else:
                request.setAutomaticallyDetectsLanguage_(True)
            done = handler.performRequests_error_([request], None)
            if not (done[0] if isinstance(done, tuple) else done):
                return None
            out = []
            for seen in request.results() or []:
                best = seen.topCandidates_(1)
                if not best:
                    continue
                b = seen.boundingBox()
                if _want:
                    text = str(best[0].string())
                    at = text.lower().find(_want.lower())
                    if at < 0:
                        # One letter read wrongly in a long name is still that name.
                        if len(_want) < 5 or difflib.SequenceMatcher(
                                None, text.lower(), _want.lower()).ratio() < 0.88:
                            continue
                    elif len(text) > len(_want):
                        # Counted the way macOS counts, in UTF-16 units.
                        units = lambda s: len(s.encode("utf-16-le")) // 2   # noqa: E731
                        part, _err = best[0].boundingBoxForRange_error_(
                            (units(text[:at]), units(text[at:at + len(_want)])), None)
                        if part is not None:
                            b = part.boundingBox()
                out.append(Line(str(best[0].string()), b.origin.x,
                                1 - b.origin.y - b.size.height,
                                b.origin.x + b.size.width, 1 - b.origin.y))
        return sorted(out, key=lambda l: (round(l.top, 2), l.left))
    except Exception as e:
        print(f"[ScreenText] could not read: {type(e).__name__}: {e}")
        return None
