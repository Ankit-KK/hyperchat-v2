"""Notification texts, buttons and escaping (legacy layout, D8).

Every piece of donor text (name, message) is escaped for its target: Telegram HTML (parse_mode HTML) and Discord
markdown; Discord messages also carry allowed_mentions limited to the moderators the bot means to ping, so donor
text can never ping @everyone, a role or a user. A pending donation's message and AI prompt are shown whole up to
WHOLE characters, the most checkout stores; a longer one is cut and sent without Approve (no_approve). The message of a
donation that needs no approval is cut to 200 (Telegram) / 900 (Discord) characters.
Link buttons use only allow-listed objects of this environment's bucket (app.obs.media rules / Phase 6 keys), as a
signed GET valid LINK_SECONDS (never the stored URL, never logged), and the dashboard URL built from
HYPERCHAT_FRONTEND_URL.
A pending donation whose text is hidden says that there is one, and its Approve is stored as approve_hidden
(button_action).
A pending donation with a file that has no link says so and is sent without Approve too.
"""

import html
import logging
import re
from datetime import datetime
from decimal import Decimal
from urllib.parse import quote

from app.bots.permissions import APPROVE_HIDDEN
from app.core.errors import ApiError
from app.core.timezones import IST
from app.obs.media import choose
from app.payments import rules as payment_rules
from app.storage.r2 import LINK_SECONDS, ObjectStore, StorageError

CURRENCY = {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£", "AED": "د.إ", "AUD": "A$"}
TELEGRAM_EXCERPT, DISCORD_EXCERPT = 200, 900
WHOLE = payment_rules.MESSAGE_MAX  # 500: all escaped and cut it is 1003, within a Discord field's 1024
log = logging.getLogger("hyperchat.bots")
MAX_BUTTON_URL = 512  # Discord's link button limit: a longer one would get the whole message refused
_MD = re.compile(r"([\\*_~`|>#\[\]()<@!:-])")
LABELS = {"approve": "Approved", "reject": "Rejected", "hide_message": "Message hidden", "ban_donor": "Donor banned"}
EMOJI = {"approve": "✅", "reject": "❌", "hide_message": "🙈", "ban_donor": "🚫"}
BUTTON = {"approve": "✅ Approve", "reject": "❌ Reject", "hide_message": "🙈 Hide Msg", "ban_donor": "🚫 Ban"}


def esc_html(text) -> str:
    return html.escape(str(text if text is not None else ""), quote=False)


def esc_md(text) -> str:
    return _MD.sub(r"\\\1", str(text if text is not None else ""))


def excerpt(text: str | None, limit: int) -> str:
    text = text or ""
    return text[:limit] + ("..." if len(text) > limit else "")


def amount(d: dict) -> str:
    value = Decimal(str(d["amount"]))
    shown = f"{value:.0f}" if value == value.to_integral_value() else f"{value:.2f}"
    currency = d.get("currency") or "INR"
    return f"{CURRENCY.get(currency, currency)}{shown} {currency}"


def when(value: datetime) -> str:
    return value.astimezone(IST).strftime("%d/%m/%Y, %I:%M:%S %p")


# kind -> (link button, column)
FILES = {"voice": ("🎵 Listen Voice", "voice_message_url"), "media": ("📎 View Media", "media_url"),
         "hypersound": ("🔊 Listen HyperSound", "hypersound_url")}
AI_SOUND = {"sfx": "AI sound effect", "music": "AI music"}
UNOPENED = "Could not be opened"
HIDDEN = "Hidden, not shown here"
NO_FILE = "A file could not be opened, so there is no Approve button here. Try the dashboard."
TOO_LONG = "The text is too long to be shown whole, so there is no Approve button here. Use the dashboard."


def files(d: dict) -> list[str]:
    """The kinds of file this donation carries. A HyperSound only while it is held (a banned donor's): otherwise it is
    always auto-approved, and its message stays as it was."""
    return [kind for kind, (_, column) in FILES.items()
            if d.get(column) and (kind != "hypersound" or d["moderation_status"] == "pending")]


def unopened(d: dict, link_buttons: list[tuple[str, str]]) -> list[str]:
    labels = [label for label, _ in link_buttons]
    return [kind for kind in files(d) if FILES[kind][0] not in labels]


def no_approve(d: dict, link_buttons: list[tuple[str, str]]) -> str | None:
    """Why a pending donation's message carries no Approve: something to review is not shown in it. None: all is."""
    if d["moderation_status"] != "pending":
        return None
    if unopened(d, link_buttons):
        return NO_FILE
    texts = (d.get("message") if d.get("message_visible", True) else None, d.get("ai_prompt") if d.get("ai_kind") else None)
    return TOO_LONG if any(len(text or "") > WHOLE for text in texts) else None


def text_hidden(d: dict) -> bool:
    """Whether a pending donation has a message that this notification does not show."""
    return d["moderation_status"] == "pending" and bool(d.get("message")) and not d.get("message_visible", True)


def button_action(action: str, d: dict) -> str:
    """The action to store for a button of the message built from this same read `d`."""
    return APPROVE_HIDDEN if action == "approve" and text_hidden(d) else action


def shown_message(d: dict, limit: int) -> str:
    return excerpt(d["message"], WHOLE if d["moderation_status"] == "pending" else limit)


def can_offer(action: str, d: dict, link_buttons: list[tuple[str, str]]) -> bool:
    """Whether the message may carry this button, whoever receives it (their permissions are checked besides)."""
    if action == "hide_message":
        return bool(d.get("message"))
    return action != "approve" or no_approve(d, link_buttons) is None


def links(d: dict, public_base: str | None, frontend_url: str,
          store: ObjectStore | None = None) -> list[tuple[str, str]]:
    """(label, url) link buttons: a file only when it is this creator's (or a library HyperSound) in this environment's
    bucket and can be signed; the dashboard always."""
    out = []
    for kind in files(d):
        label, column = FILES[kind]
        url = d[column]
        if not (public_base and store):
            continue
        try:
            if kind != "hypersound":
                payment_rules.upload_key(url, public_base, d["streamer_slug"], kind)
            elif not choose({"id": d["id"], "streamer_id": d["streamer_id"], column: url}, public_base,
                            d["streamer_slug"]):
                continue
            signed = store.presign_get(url, expires_in=LINK_SECONDS)
        except ApiError:
            continue
        except StorageError as exc:
            log.warning("media button not signed", extra={"reason": str(exc)[:64]})
            continue
        if len(signed) <= MAX_BUTTON_URL:
            out.append((label, signed))
    # The dashboard host's root, with the creator: "/dashboard/..." is the frontend's internal path segment (404)
    out.append(("📊 Dashboard", f"{frontend_url.rstrip('/')}/?streamer={quote(d['streamer_slug'], safe='')}"))
    return out


def telegram_text(d: dict, link_buttons: list[tuple[str, str]] = ()) -> str:
    pending, missing = d["moderation_status"] == "pending", unopened(d, link_buttons)
    lines = ["🎁 <b>New Donation - Needs Approval</b> 🎁" if pending else "🎁 <b>New Donation Received!</b> 🎁", "",
             f"💰 <b>Amount:</b> {esc_html(amount(d))}", f"👤 <b>From:</b> {esc_html(d['donor_name'])}",
             f"📅 <b>Time:</b> {esc_html(when(d['created_at']))}"]
    if d.get("message") and d.get("message_visible", True):
        lines.append(f"💬 <b>Message:</b> {esc_html(shown_message(d, TELEGRAM_EXCERPT))}")
    elif text_hidden(d):
        lines.append(f"💬 <b>Message:</b> {HIDDEN}")
    if d.get("voice_message_url"):
        lines.append(f"🎵 <b>Voice:</b> {UNOPENED if 'voice' in missing else 'Linked'}")
    if d.get("media_url"):
        kind = esc_html((d.get("media_type") or "media").capitalize())
        lines.append(f"📎 <b>Media:</b> {kind}{f': {UNOPENED}' if 'media' in missing else ' attached'}")
    if "hypersound" in files(d):
        lines.append(f"🔊 <b>HyperSound:</b> {UNOPENED if 'hypersound' in missing else 'Linked'}")
    if pending and d.get("ai_kind"):  # it is all there is to review before approval
        lines.append(f"🤖 <b>{AI_SOUND[d['ai_kind']]}, prompt:</b> {esc_html(excerpt(d['ai_prompt'], WHOLE))}")
    if reason := no_approve(d, link_buttons):
        lines += ["", f"⚠️ {reason}"]
    lines += ["", "⏳ <i>Pending Approval</i>" if pending else "✅ <i>Auto-Approved</i>"]
    return "\n".join(lines)


def telegram_keyboard(actions: dict[str, str], link_buttons: list[tuple[str, str]]) -> list:
    """actions: action -> callback_data ("m:<id>"), already filtered by the moderator's permissions."""
    keyboard = []
    for group in (("approve", "reject"), ("hide_message", "ban_donor")):
        row = [{"text": BUTTON[a], "callback_data": actions[a]} for a in group if a in actions]
        if row:
            keyboard.append(row)
    keyboard += [[{"text": label, "url": url}] for label, url in link_buttons]
    return keyboard


def discord_payload(d: dict, actions: dict[str, str], link_buttons: list[tuple[str, str]],
                    mention_ids: list[str]) -> dict:
    pending, missing = d["moderation_status"] == "pending", unopened(d, link_buttons)
    fields = [{"name": "💰 Amount", "value": esc_md(amount(d)), "inline": True},
              {"name": "👤 From", "value": esc_md(d["donor_name"])[:1024] or "-", "inline": True},
              {"name": "📅 Time", "value": when(d["created_at"]), "inline": True}]
    if d.get("message") and d.get("message_visible", True):
        fields.append({"name": "💬 Message", "value": esc_md(shown_message(d, DISCORD_EXCERPT))[:1024],
                       "inline": False})
    elif text_hidden(d):
        fields.append({"name": "💬 Message", "value": HIDDEN, "inline": False})
    if d.get("voice_message_url"):
        fields.append({"name": "🎵 Voice", "value": UNOPENED if "voice" in missing else "Linked", "inline": True})
    if d.get("media_url"):
        kind = (d.get("media_type") or "media").capitalize()
        fields.append({"name": "📎 Media", "value": f"{kind}: {UNOPENED}" if "media" in missing else f"{kind} attached",
                       "inline": True})
    if "hypersound" in files(d):
        fields.append({"name": "🔊 HyperSound", "value": UNOPENED if "hypersound" in missing else "Linked",
                       "inline": True})
    if pending and d.get("ai_kind"):
        fields.append({"name": f"🤖 {AI_SOUND[d['ai_kind']]}, prompt", "value": esc_md(excerpt(d["ai_prompt"], WHOLE)),
                       "inline": False})
    if reason := no_approve(d, link_buttons):
        fields.append({"name": "⚠️ No Approve button", "value": reason, "inline": False})
    embed = {"title": "🎁 New Donation - Needs Approval" if pending else "🎁 New Donation Received!",
             "color": 0xFFA500 if pending else 0x00FF00, "fields": fields,
             "footer": {"text": "⏳ Pending Approval" if pending else "✅ Auto-Approved"}}
    components = []
    styles = {"approve": 3, "reject": 4, "hide_message": 2, "ban_donor": 4}
    for group in (("approve", "reject"), ("hide_message", "ban_donor")):
        row = [{"type": 2, "style": styles[a], "label": BUTTON[a], "custom_id": actions[a]}
               for a in group if a in actions]
        if row:
            components.append({"type": 1, "components": row})
    for label, url in link_buttons:
        components.append({"type": 1, "components": [{"type": 2, "style": 5, "label": label, "url": url}]})
    mentions = mention_ids[:5] if pending else []
    payload = {"embeds": [embed], "components": components,
               "allowed_mentions": {"parse": [], "users": mentions}}
    if mentions:
        payload["content"] = " ".join(f"<@{m}>" for m in mentions) + " 🎟️ Action needed:"
    return payload


def result_line(action: str, applied: bool, moderator_name: str, new_status: str) -> str:
    if not applied:
        return f"ℹ️ No change (already {new_status.replace('_', ' ')})"
    return f"{EMOJI[action]} {LABELS[action]} by {moderator_name}"
