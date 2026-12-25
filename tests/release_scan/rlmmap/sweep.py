"""Все ответы раздела сразу: в каждом сверяются имена, файлы, поля, списки и числа."""

from __future__ import annotations

from .flaws import mend
from .lab import Answer, Lab
from .rows import PATHS, as_cf, odd, partial, strangers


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
    for a in lab.calls.values():
        if a.stand in ("cf", "cf-live", "edt"):  # и отказ с пояснениями тоже
            near = found.setdefault("edt." * (a.stand == "edt") + a.tool, [[], []])
            for bad, x in zip(near, look(a)):
                bad += [(a, i) for i in x]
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
