"""Raw webhook bodies for the shadow-equality test: migration 0052's razorpay_integrity_parse must give exactly
shadow.python_evidence (integrity.parse over razorpay.webhook_json) on every one. The shapes of test_integrity_units,
then the edges where JSON readers usually differ."""

import json

from app.payments.razorpay import MAX_DEPTH
from tests.payments.fakes import integrity_body

EVENTS = ("payment.dispute.created", "payment.dispute.under_review", "payment.dispute.action_required",
          "payment.dispute.won", "payment.dispute.lost", "payment.dispute.closed", "refund.created",
          "refund.processed", "refund.failed")


def _ids(event: str) -> dict:
    return {"ref": "disp_C1" if "dispute" in event else "rfnd_C1", "payment_id": "pay_C1", "order_id": "order_C1"}


def _edit(raw: bytes, path: tuple, value) -> bytes:
    """The body with one value replaced (path into the parsed JSON)."""
    body = json.loads(raw)
    node = body
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    return json.dumps(body).encode()


def _corpus() -> dict[str, bytes]:
    out = {}
    for event in EVENTS:  # every event, default and with each optional field missing or unknown
        kind = "dispute" if "dispute" in event else "refund"
        out[event] = integrity_body(event, **_ids(event))
        out[f"{event} no order"] = integrity_body(event, **{**_ids(event), "order_id": None})
        for key in ("status", "amount", "currency", "phase", "reason_code", "respond_by", "amount_deducted"):
            out[f"{event} -{key}"] = integrity_body(event, **_ids(event), omit=(key,))
        out[f"{event} unknown status"] = integrity_body(event, **_ids(event), status="weird")
        out[f"{event} snapshot"] = integrity_body(event, **_ids(event), amount=2500,
                                                  payment={"amount": 10000, "amount_refunded": 4000})
        base = integrity_body(event, **_ids(event))
        entity = ("payload", kind, "entity")
        for name, value in (("float", 100.0), ("negative", -1), ("bool", True), ("string", "100"), ("null", None),
                            ("zero", 0), ("big", 10**30), ("list", [1])):
            out[f"{event} amount {name}"] = _edit(base, (*entity, "amount"), value)
        for name, value in (("list", ["open"]), ("object", {"a": 1}), ("number", 5)):
            out[f"{event} status {name}"] = _edit(base, (*entity, "status"), value)
            out[f"{event} phase {name}"] = _edit(base, (*entity, "phase"), value)
        for field, value in (("id", ("disp_C1" if kind == "dispute" else "rfnd_C1") + "\n"),
                             ("payment_id", "pay_C1\n"), ("currency", "INR\n"), ("reason_code", "chargeback\n"),
                             ("currency", "inr"), ("currency", "INRR"), ("reason_code", "a" * 101),
                             ("reason_code", "a b"), ("id", "disp_" + "A" * 41), ("payment_id", 7)):
            out[f"{event} {field}={value!r}"] = _edit(base, (*entity, field), value)
        out[f"{event} order newline"] = _edit(base, ("payload", "payment", "entity", "order_id"), "order_C1\n")
        for name, value in (("zero", 0), ("negative", -5), ("2100", 4_102_444_800), ("float", 1.8e9),
                            ("string", "1800000000")):
            out[f"{event} created_at {name}"] = _edit(base, ("created_at",), value)
            out[f"{event} respond_by {name}"] = _edit(base, (*entity, "respond_by"), value)
        for name, payment in (("other id", {"id": "pay_OTHER"}), ("refunded > amount", {"amount_refunded": 20000}),
                              ("zero amount", {"amount": 0}), ("jpy", {"currency": "JPY"}),
                              ("usd mismatch", {"currency": "USD"}), ("refunded float", {"amount_refunded": 1.0}),
                              ("id number", {"id": 5})):
            out[f"{event} payment {name}"] = integrity_body(event, **_ids(event), payment=payment)
    d = integrity_body("payment.dispute.lost", **_ids("payment.dispute.lost"))
    text = d.decode()
    out.update({
        "not an integrity event": _edit(d, ("event",), "payment.captured"),
        "event not a string": _edit(d, ("event",), 5),
        "payload a list": _edit(d, ("payload",), []),
        "entity a string": _edit(d, ("payload", "dispute", "entity"), "x"),
        "top-level list": b"[1, 2]",
        "top-level string": b'"x"',
        "empty object": b"{}",
        "not json": b"{oops",
        "empty body": b"",
        "trailing garbage": d + b" x",
        "1e2 amount": text.replace('"amount": 10000', '"amount": 1e2', 1).encode(),
        "100.0 amount": text.replace('"amount": 10000', '"amount": 100.0', 1).encode(),
        "-0 amount": text.replace('"amount": 10000', '"amount": -0', 1).encode(),
        "1e999 amount": text.replace('"amount": 10000', '"amount": 1e999', 1).encode(),
        "4300-digit amount": text.replace('"amount": 10000', '"amount": ' + "9" * 4300, 1).encode(),
        "4301-digit amount": text.replace('"amount": 10000', '"amount": ' + "9" * 4301, 1).encode(),
        "duplicate keys (last wins)": text.replace('"status": "lost"', '"status": "won", "status": "lost"', 1).encode(),
        "duplicate event key": text.replace('"event": "payment.dispute.lost"',
                                            '"event": "refund.created", "event": "payment.dispute.lost"', 1).encode(),
        "escaped letters": text.replace('"disp_C1"', '"disp_\\u0043\\u0031"', 1).encode(),
        "escaped backslash": text.replace('"chargeback_fraud"', '"a\\\\u0000"', 1).encode(),
        "NUL escape in reason": text.replace('"chargeback_fraud"', '"a\\u0000"', 1).encode(),
        "NUL escape elsewhere": text.replace('"method": "card"', '"method": "c\\u0000"', 1).encode(),
        "unpaired surrogate": text.replace('"method": "card"', '"method": "\\ud800"', 1).encode(),
        "surrogate pair": text.replace('"method": "card"', '"method": "\\ud83d\\ude00"', 1).encode(),
        "astral raw": text.replace('"method": "card"', '"method": "\U0001f600"', 1).encode(),
        "NaN": text.replace('"amount": 10000', '"amount": NaN', 1).encode(),
        "Infinity": text.replace('"amount": 10000', '"amount": Infinity', 1).encode(),
        "BOM": b"\xef\xbb\xbf" + d,
        "UTF-16": text.encode("utf-16"),
        "invalid UTF-8": d.replace(b'"card"', b'"\xff"', 1),
        "raw newline in a string": text.replace('"card"', '"ca\nrd"', 1).encode(),
        "whitespace around": b" \n\t" + d + b" \n",
        # the deepest body webhook_json reads: root 1, payload 2, payment 3, entity 4, then MAX_DEPTH - 4 arrays
        # (a deeper signed body is refused by the route and would be a shadow divergence: Razorpay never sends one)
        f"nested {MAX_DEPTH}": text.replace('"method": "card"', '"method": ' + "[" * (MAX_DEPTH - 4)
                                            + "]" * (MAX_DEPTH - 4), 1).encode(),
    })
    return out


CORPUS = _corpus()
