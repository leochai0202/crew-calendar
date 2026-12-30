"""Disposable observer for the authorized single run; no dialog interaction."""
import base64
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

RECIPIENT = serialization.load_der_public_key(base64.b64decode(
    "MIIBojANBgkqhkiG9w0BAQEFAAOCAY8AMIIBigKCAYEAsCGRpZ7ts7SMW23UcuXb7bEF/t0jhQdiM1FTZnkvgjqqtdVojAN/5aJf/BqmRN9J7kX5j8sxt4hO9lgPTvC7tFhO6KqoDikVM1TC5VHq0Zogs4ZYpYsI4hV+QzYIizBmL45bd7LuXfFAbJSw3XaiFVAU5+iU8GoabjEoYZ3qfJYY9cIvq/fTcq22wQr0CJb4oTwnF6kqgDRruxWjHUASs5QOO6ASkuFVe5R1HmY1YMt8yVJBzaY8wOmPaqfoV9VzMNEooZVapHurkRiqv7x3y3Z4WXye9dNvVirHgqBR5PVZtpkXV4gVegRMAOLCImOWKkj7uATOtm1RBttpIDF0x37x1pYrIQzze1/IbX6bUqh7NVd+lAyDIvfK1nItWP1ZFEQZgp9de3yR5Z6jKeW1g7ivXTNyZfwR2qrSwAn1n7hmVt5RE+ylLV7NpxykIYEWuV08oDfHu7dFxf2CMizOrQiMCHk3iVh8ZZcAqmCwH7AgnLOMZhPBzM0E5/9OzE6FAgMBAAE="
))
DEST = Path(__file__).resolve().with_name("dialog.sealed")


def seal(png):
    key = AESGCM.generate_key(bit_length=256)
    nonce = os.urandom(12)
    header = RECIPIENT.encrypt(key, padding.OAEP(
        mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
    return header + nonce + AESGCM(key).encrypt(nonce, png, None)


def preserve(page):
    if DEST.exists() or urlsplit(page.url).netloc != "cas.9cair.com":
        return
    # Allow the already visible dialog to finish painting. No input or clicks.
    page.wait_for_timeout(850)
    if urlsplit(page.url).netloc != "cas.9cair.com":
        return
    masks = []
    for frame in page.frames:
        masks.append(frame.locator("input:not([type=button]):not([type=submit]):visible, textarea:visible, [contenteditable=true]:visible, [id*=qrcode i]:visible, [class*=qrcode i]:visible"))
        masks.append(frame.get_by_text(re.compile(r"@|\d{5,}|(?:\*|•){3,}")))
    for selector in (".ajc-dialog", "[role=dialog]", "dialog[open]", "#shu-mei-outer", "#err1"):
        for frame in page.frames:
            for item in frame.locator(selector).all():
                box = item.bounding_box(timeout=600)
                if not box or not item.is_visible() or box["width"] < 10 or box["height"] < 10:
                    continue
                if box["width"] > 1050 or box["height"] > 900:
                    # Full-screen backdrop: crop only the largest dialog child.
                    index = item.evaluate("""el => Array.from(el.querySelectorAll('*'))
                        .map((node,i) => ({i,r:node.getBoundingClientRect()}))
                        .filter(({r}) => r.width >= 150 && r.width <= 900 &&
                                r.height >= 70 && r.height <= 850)
                        .sort((a,b) => b.r.width*b.r.height - a.r.width*a.r.height)[0]?.i""")
                    if index is None:
                        continue
                    item = item.locator("*").nth(index)
                    inner = item.bounding_box(timeout=600)
                    if not inner or inner["width"] > 900 or inner["height"] > 850:
                        continue
                png = item.screenshot(type="png", mask=masks, mask_color="#222222", timeout=4000)
                with DEST.open("xb") as f:
                    f.write(seal(png))
                return


if __name__ == "__main__":
    import password_email_auth as auth
    import crew_calendar_email_entry as entry
    original = auth._visible_restriction

    def observe(page):
        verdict = original(page)
        if verdict:
            try:
                preserve(page)
            except Exception:
                pass  # Capture failure must never alter the original stop decision.
        return verdict

    if os.environ.get("CREW_EMAIL_ONLY") != "1":
        raise SystemExit(4)
    auth._visible_restriction = observe
    raise SystemExit(entry.run())
