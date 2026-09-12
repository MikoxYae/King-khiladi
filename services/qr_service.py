"""UPI QR code generation for payment orders."""

from datetime import datetime, timezone
from io import BytesIO
import secrets
import string
from urllib.parse import quote

import qrcode


def generate_order_id(prefix: str = "ORD") -> str:
    """Generate VC Gateway order ID: PREFIX + YYMMDD + random 6 chars."""
    clean_prefix = "".join(ch for ch in str(prefix).upper() if ch.isalnum())[:8] or "ORD"
    date_part = datetime.now(timezone.utc).strftime("%y%m%d")
    alphabet = string.ascii_uppercase + string.digits
    random_part = "".join(secrets.choice(alphabet) for _ in range(6))
    return f"{clean_prefix}{date_part}{random_part}"


def build_upi_url(*, upi_id: str, payee_name: str, amount: int, order_id: str) -> str:
    """Build the ``upi://pay`` URI. A pure function -- testable without
    touching image encoding at all."""
    params = {
        "pa": upi_id,
        "pn": payee_name,
        "am": str(amount),
        "cu": "INR",
        "tn": order_id,
        "tr": order_id,
    }
    query = "&".join(f"{key}={quote(str(value), safe='')}" for key, value in params.items())
    return "upi://pay?" + query


def make_qr(*, amount: int, order_id: str, upi_id: str, payee_name: str) -> BytesIO:
    """Render the UPI payment QR code as an in-memory PNG.

    Never writes to disk. ``amount`` must always come from the order's
    immutable database snapshot, never from user/callback input.
    """
    upi_url = build_upi_url(upi_id=upi_id, payee_name=payee_name, amount=amount, order_id=order_id)

    qr = qrcode.QRCode(version=1, box_size=10, border=4)
    qr.add_data(upi_url)
    qr.make(fit=True)
    image = qr.make_image(fill_color="black", back_color="white")

    output = BytesIO()
    output.name = "payment_qr.png"
    try:
        image.save(output, "PNG")
    finally:
        close = getattr(image, "close", None)
        if callable(close):
            close()
    output.seek(0)
    return output
