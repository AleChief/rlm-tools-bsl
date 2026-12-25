"""Все ответы раздела сразу: в каждом сверяются имена, файлы, поля, списки и числа."""

from __future__ import annotations

import json
import re
from typing import Any

from .flaws import mend
from .lab import Answer, Lab
from .names import FIELDS, WORD
from .rows import LISTS, PATHS, as_cf, odd, partial, strangers

LIMITS = ("limit", "details_limit", "top", "max_files", "max_results", "offset", "posting_calls_offset")
CUT = re.compile(r"^scanned|(returned|truncated|truncated_by|has_more|offset)$")  # зависит от limit по делу


def beyond(part: Any, whole: Any, at: str = "") -> list[str]:
    """Что в урезанном ответе не так, как в полном: каждая запись там есть и показана не больше раз, чем там."""
    if isinstance(part, dict) and isinstance(whole, list):  # с limit вместо списка приходит словарь с ним
        lost = [f"total: {part['total']}, а строк {len(whole)}"] if part.get("total", len(whole)) != len(whole) else []
        return lost + beyond(next((part[k] for k in LISTS if isinstance(part.get(k), list)), None), whole, at)
    if isinstance(part, dict) and isinstance(whole, dict):
        keys = [k for k in part if k in whole and (k in FIELDS or not WORD.fullmatch(k)) and not CUT.search(k)]
        return [x for k in keys for x in beyond(part[k], whole[k], k)]
    if isinstance(part, list) and isinstance(whole, list):
        rest, out = list(whole), []
        for x in part:
            near = next((i for i, y in enumerate(rest) if not beyond(x, y, at)), None)
            if near is None:
                out.append(f"нет в полном ответе или повтор: {json.dumps(x, ensure_ascii=False)[:200]}")
            else:
                del rest[near]
        return out
    same = part == whole or at == "summary" and str(part).startswith(f"{whole} (")  # «… (showing 1, 3 more)»
    return [] if same else [f"{at}: {str(part)[:100]}, а в полном ответе {str(whole)[:100]}"]


def look(a: Answer) -> tuple[list[str], list[str]]:
    """Что в ответе чужое и что в нём неверно."""
    if a.stand == "edt":
        b = Answer(a.tool, as_cf(a.args), a.stand, "")
        b.v = as_cf(mend(a.stand, a.tool, a.v)[0], str(a.args.get("object_ref", "")))
        a = b
    # у этих двух path - каталог: фильтр из вызова и папка расширения
    keys = PATHS[:1] + PATHS[2:] if a.tool in ("count_matches", "detect_extensions") else PATHS
    out: tuple[list[str], list[str]] = [], []
    if a.v is None or a.v == {}:  # ничего не нашлось - это пустой список, а не отсутствие ответа
        if not a.error and a.tool != "read_procedure":  # у него null значит, что метода нет: об этом module.*.тело
            out[1].append(f"вместо ответа {a.raw}")
        return out
    for bad, find in (
        (out[0], lambda: strangers(a.v, keys)),
        (out[1], lambda: odd(a.v, str(a.args.get("path", "")), "top" in a.args) + partial(a)),
    ):
        try:
            bad += find()
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
            # поле пропало или сменило вид: это сбой помощника, а не сканера
            bad.append(f"ответ не разобрать: {type(exc).__name__}: {exc}")
    return out


def known_names(lab: Lab) -> None:
    """Все ответы раздела сразу: чужие имена и неверные поля, списки, числа. У проекта EDT проверки свои."""
    found: dict[str, list[list[tuple[Answer, str]]]] = {}
    for a in list(lab.calls.values()):
        if a.stand in ("cf", "cf-live", "edt"):  # и отказ с пояснениями тоже
            near = found.setdefault("edt." * (a.stand == "edt") + a.tool, [[], []])
            for bad, x in zip(near, look(a)):
                bad += [(a, i) for i in x]
            # наименьший limit по умолчанию - 30: с большим ответ не короче обычного
            cut = [k for k in LIMITS if k in a.args and (k.endswith("offset") or a.args[k] < 30)]
            if cut and not a.error:
                full = lab.call(a.tool, {k: x for k, x in a.args.items() if k not in cut}, a.stand)
                near[1] += [(a, i) for i in ([] if full.error else beyond(a.v, full.v))]
    for name, both in sorted(found.items()):
        tool = name.removeprefix("edt.")
        for kind, title, cause, want, bad in (
            (
                "names",
                "только объекты, файлы и строки эталона",
                "stranger",
                "каждое имя и файл есть в эталоне",
                both[0],
            ),
            ("rows", "поля, списки и числа верны", "row-odd", "всё как в эталоне, без повторов и лишнего", both[1]),
        ):
            lab.add(
                f"{kind}.{name}",
                f"{tool}: в ответах {title}" + " (проект EDT)" * (name != tool),
                not bad,
                tool=tool,
                sev="crit",
                cause=cause,
                call=bad[0][0] if bad else None,
                expected=want,
                actual="; ".join(list(dict.fromkeys(x for _, x in bad))[:12]),
            )
