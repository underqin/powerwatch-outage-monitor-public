import base64
import re
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser


class TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.output, self.hidden = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1
        elif tag in ("p", "br", "div", "tr", "li"):
            self.output.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden:
            self.output.append(data)


def html_text(value):
    parser = TextExtractor()
    parser.feed(value)
    return "".join(parser.output)


def extract_body(part):
    if part.get_content_type() == "message/rfc822":
        return "\n".join("Forwarded subject: " + str(item.get("Subject", "")) + "\n" + extract_body(item)
                         for item in part.get_payload())
    if part.get_content_type() == "multipart/alternative":
        parts = list(part.iter_parts())
        plain = [x for x in parts if x.get_content_type() == "text/plain"]
        return "\n".join(extract_body(x) for x in (plain or parts))
    if part.is_multipart():
        return "\n".join(extract_body(x) for x in part.get_payload())
    if part.get_content_type() not in ("text/plain", "text/html"):
        return ""
    try:
        value = part.get_content()
    except (LookupError, UnicodeError):
        value = (part.get_payload(decode=True) or b"").decode("utf-8", errors="replace")
    return html_text(value) if part.get_content_type() == "text/html" else str(value)


def parse_gmail(data):
    encoded = data["raw"]
    raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    mail = BytesParser(policy=policy.default).parsebytes(raw)
    body = re.sub(r"\n[ \t]*\n(?:[ \t]*\n)+", "\n\n", extract_body(mail)).strip()
    received = datetime.fromtimestamp(int(data["internalDate"]) / 1000, timezone.utc).isoformat()
    # Multiple From headers are invalid and cannot pass a single-sender
    # allowlist. Retain their values for audit rather than silently taking one.
    sender = ', '.join(str(value) for value in mail.get_all('From', []))
    return {"id": data["id"], "thread_id": data.get("threadId", data["id"]),
            "subject": str(mail.get("Subject", "（无主题）")),
            "sender": sender, "received_at": received,
            "body": body, "labels": data.get("labelIds", []), "demo": False}
