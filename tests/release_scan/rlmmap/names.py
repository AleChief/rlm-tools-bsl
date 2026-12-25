"""Один вид ответов для CF и EDT, для индекса и живого чтения: различаются только пути, запись типов и служебные ключи."""

from __future__ import annotations

import json
import re
from typing import Any

TYPES = {
    "xs:string": "String",
    "xs:decimal": "Number",
    "xs:boolean": "Boolean",
    "xs:dateTime": "Date",
    "DateTime": "Date",
}
# Ключи о том, откуда взят ответ, а не о самой конфигурации.
SERVICE = {
    "_meta",
    "source",
    "hint",
    "index_used",
    "rank",
    "id",
    "source_module_id",
    "extension_root",
    "extension_path",
    "line_text",
    "context",
    "partial",
    "total_documents_scanned",
    "scanned_files",
    "score",
    "elapsed_ms",
    "path_kind",
    "edge_exact",
    "exact_rows",
    "fallback_rows",
    "exact_available",
    "target_exact",
    "target_key",
    "to_key",
    "case_sensitive",
    "total_exact",
    "declared",
    "source_file",
    "fallback_reason",
}


def path(p: str) -> str:
    p = p.replace("\\", "/").replace("../../ext/src/", "../ext/")
    p = p.replace("/Ext/Form/", "/").replace("/Ext/", "/")
    p = re.sub(r"(^|/)(\w+)/\2\.mdo$", r"\1\2.xml", p)
    return (
        p.replace("Form.form", "Form.xml").replace("Rights.rights", "Rights.xml").replace("Content.xml", "").rstrip("/")
    )


def _xml_line(v: dict[str, Any]) -> bool:
    """Номер строки в файле описателя: у .xml и .mdo он разный."""
    return str(v.get("path") or v.get("file") or "").endswith((".xml", ".mdo", ".rights", ".form")) or "used_in" in v


def value(v: Any) -> Any:
    if isinstance(v, str):
        if re.search(r"\.(bsl|mdo|xml|form|rights|dcs|mxlx?|txt)$", v):
            return path(v)
        if "\n" in v:
            return re.sub(r"[\w./]+\.bsl", lambda g: path(g[0]), v)
        v = re.sub(r"^(cfg|v8|xs|v8ui|xr):(?=[A-Z])", "", v)
        return TYPES.get(v, v)
    if isinstance(v, dict):
        return {
            re.sub(r"^cfg:", "", k): value(x)
            for k, x in v.items()
            if k not in SERVICE
            and not (k == "line" and _xml_line(v))
            and k != "lines"
            and not (k in ("path", "file") and _xml_line(v))
        }
    if isinstance(v, list):
        return sorted((value(x) for x in v), key=lambda x: json.dumps(x, ensure_ascii=False, sort_keys=True))
    return v


def delta(a: Any, b: Any, at: str = "", out: list[str] | None = None) -> list[str]:
    """Чем второй ответ отличается от первого, по-человечески."""
    out = [] if out is None else out
    s = lambda x: json.dumps(x, ensure_ascii=False)[:160]  # noqa: E731
    if len(out) > 7 or a == b:
        return out
    if isinstance(a, dict) and isinstance(b, dict):
        for k in list(dict.fromkeys([*a, *b])):
            if k not in a or k not in b:
                out.append(f"{at}{k}: " + (f"нет, должно быть {s(a[k])}" if k in a else f"лишнее {s(b[k])}"))
            else:
                delta(a[k], b[k], f"{at}{k}.", out)
    elif isinstance(a, list) and isinstance(b, list):
        x, y = (
            [json.dumps(i, ensure_ascii=False, sort_keys=True) for i in a],
            [json.dumps(i, ensure_ascii=False, sort_keys=True) for i in b],
        )
        lost, extra = [json.loads(i) for i in x if i not in y], [json.loads(i) for i in y if i not in x]
        if len(lost) == len(extra) and lost and all(isinstance(i, dict) for i in lost + extra):
            for p, q in zip(lost, extra):
                name = next(
                    (
                        str(p[k])
                        for k in (
                            "name",
                            "element",
                            "form_name",
                            "attr_name",
                            "item_name",
                            "caller_name",
                            "used_in",
                            "module_path",
                            "path",
                            "file",
                        )
                        if p.get(k)
                    ),
                    "",
                )
                delta(p, q, f"{at}{name}.", out)
        else:
            out.extend(
                [f"{at.rstrip('.')}: пропало {s(i)}" for i in lost[:4]]
                + [f"{at.rstrip('.')}: лишнее {s(i)}" for i in extra[:4]]
            )
    else:
        out.append(f"{at.rstrip('.')}: {s(a)} → {s(b)}")
    return out
