"""Read ordinary WebForms POST fields without mutating or replaying requests."""

from email import policy
from email.parser import BytesParser
import re
from urllib.parse import parse_qs


_MAX_POST_BYTES = 2 * 1024 * 1024


def form_fields(content_type: str, raw: bytes | None) -> dict[str, list[str]]:
    if not raw or len(raw) > _MAX_POST_BYTES or re.search(r"[\r\n]", content_type):
        return {}
    form_type = content_type.partition(";")[0].strip().lower()
    try:
        if form_type == "application/x-www-form-urlencoded":
            return parse_qs(raw.decode("utf-8"), keep_blank_values=True, max_num_fields=256)
        if form_type != "multipart/form-data":
            return {}
        message = BytesParser(policy=policy.default).parsebytes(
            b"Content-Type: " + content_type.encode("ascii") + b"\r\n\r\n" + raw
        )
        if not message.is_multipart() or message.defects or message["Content-Type"].defects:
            return {}
        fields: dict[str, list[str]] = {}
        for part in message.iter_parts():
            dispositions = part.get_all("Content-Disposition", [])
            if (part.defects or len(dispositions) != 1 or dispositions[0].defects
                    or part.get("Content-Transfer-Encoding") is not None):
                return {}
            name = part.get_param("name", header="content-disposition")
            value = part.get_payload(decode=True)
            if not isinstance(name, str) or part.get_content_disposition() != "form-data" or value is None:
                return {}
            filename = part.get_filename()
            if filename is not None:
                if filename or value:
                    return {}
                continue
            fields.setdefault(name, []).append(value.decode("utf-8"))
        return fields
    except (UnicodeError, ValueError):
        return {}
