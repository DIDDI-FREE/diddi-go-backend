"""Mobile money numbers sent to DiddiPay (ticket 229)."""

from __future__ import annotations

import re

from app_base.core.error_codes import ErrorCode
from app_base.core.errors import ApiError

_E164 = re.compile(r"^\+[1-9]\d{7,14}$")
# Spaces (normal and no-break), dashes, dots and brackets typed in a number.
_PHONE_SEPARATORS = str.maketrans("", "", " -.() ")


def e164_phone(phone: str, *, field: str = "customer_phone") -> str:
    """A mobile money number in E.164 (`+2250700000000`), as DiddiPay requires (ticket 229).

    Spaces, dashes, dots and brackets are dropped; `00` becomes `+`. Without a `+`, a 10-digit
    Ivorian number (`0700000000`) gets `+225`, and `225...` (13 digits) gets its `+`.
    Anything else: 422 `INVALID_PHONE_FORMAT`, before anything is created.
    """
    value = phone.strip().translate(_PHONE_SEPARATORS)
    if value.startswith("00"):
        value = "+" + value[2:]
    if not value.startswith("+") and value.isdigit():
        if len(value) == 10 and value.startswith("0"):
            value = "+225" + value
        elif len(value) == 13 and value.startswith("225"):
            value = "+" + value
    if not _E164.match(value):
        raise ApiError(
            422,
            ErrorCode.INVALID_PHONE_FORMAT,
            "Le numero mobile money doit etre au format international, par exemple +2250700000000.",
            {"field": field},
        )
    return value
