"""Что останавливает выпуск, а что нет. Сервер и сеть не нужны."""

from __future__ import annotations

import contextlib
import copy
import http.client
import io
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import scan  # noqa: E402
from rlmmap import checks, index_checks, model, names, release, report, rows, server, server_checks, stands  # noqa: E402
from rlmmap.lab import Answer, Lab, fields, norm, shape, unread  # noqa: E402
from rlmmap.server import Down, Server, clean_env, command  # noqa: E402
from rlmmap.whole import same, whole  # noqa: E402

HOME = Path.home()  # tests/conftest.py подменяет её на время каждого теста
# В Windows python из venv - посредник: он держит вывод программы открытым и после её завершения.
PYTHON = getattr(sys, "_base_executable", None) or sys.executable
CRASH: dict[str, Any] = {"status": "fail", "cause": "scanner-crash", "actual": "AttributeError"}


def check(cid: str, status: str = "pass", **kw: Any) -> dict:
    head = {"id": cid, "title": cid, "status": status, "tool": None, "param": None, "area": "answer"}
    return {**head, "sev": "major", "cause": cid, "actual": "", **kw}


SELF = ("scanner.damage", "scanner.effects")  # самопроверки сканера


def blind(cid: str, status: str = "fail") -> dict:
    return check(cid, status, cause="scanner", area="source", actual="порча не замечена")


def rep(version: str, *found: dict) -> dict:
    params = {p: {"type": "string", "description": "", "enum": []} for p in ("q", "tz")}
    schema = {"t": {"description": "", "required": ["q"], "params": params}}
    answer = {"tool": "t", "args": {}, "stand": "cf", "answer": "{}", "fields": ["rows", "rows[].line", "rows[].path"]}
    head = {"version": version, "calls": 1, "seconds": 1, "schema": schema, "answers": {"cf t()": answer}}
    return {**head, "checks": [check("server.alive"), *found]}


def twice(first: dict, second: dict, old: dict) -> tuple[set[str], set[str]]:
    """Два прогона против прошлой версии: (что останавливает выпуск, что названо нестабильным)."""
    first = copy.deepcopy(first)
    report.confirm(first, copy.deepcopy(second), old)
    odd = {c["id"] for c in first["checks"] if c.get("flaky")} | {x["id"] for x in first["unstable"]}
    return set(verdict(first, old)[1]), odd


def verdict(new: dict, old: dict | None, accept: tuple = ()) -> tuple[list[str], dict[str, str]]:
    return scan.stops(new, old, report.compare(new, old) if old else None, list(accept))


class Stops(unittest.TestCase):
    def setUp(self) -> None:
        self.old = rep("1.0.0", check("a"), check("b"), check("t.tz.type", tool="t", param="tz"))
        self.new = copy.deepcopy(self.old)
        self.new["version"] = "1.1.0-local"

    def why(self, *accept: dict) -> dict[str, str]:
        return verdict(self.new, self.old, accept)[1]

    def drop(self, cid: str) -> None:
        self.new["checks"] = [c for c in self.new["checks"] if c["id"] != cid]

    def test_same(self) -> None:
        self.assertEqual(self.why(), {})

    def test_regressed(self) -> None:
        self.new["checks"][1]["status"] = "fail"
        self.assertEqual(set(self.why()), {"a"})

    def test_old_failure_does_not_stop(self) -> None:
        for r in (self.old, self.new):
            r["checks"][1]["status"] = "fail"
        self.assertEqual(self.why(), {})

    def test_vanished(self) -> None:
        self.drop("b")
        self.assertEqual(set(self.why()), {"b"})

    def test_skipped_is_not_passed(self) -> None:
        self.new["checks"][2]["status"] = "skip"
        self.new["checks"].append(check("новая", "skip"))
        self.assertEqual(self.why(), {"b": "проверка раньше проходила, а теперь не выполнилась"})

    def test_param_gone_is_named_once(self) -> None:
        del self.new["schema"]["t"]["params"]["tz"]
        self.drop("t.tz.type")
        self.assertEqual(set(self.why()), {"schema.t.tz"})

    def test_tool_gone_is_named_once(self) -> None:
        self.new["schema"] = {}
        self.drop("t.tz.type")
        self.assertEqual(set(self.why()), {"schema.t"})

    def test_type_and_required(self) -> None:
        self.new["schema"]["t"]["params"]["tz"]["type"] = "integer"
        self.new["schema"]["t"]["required"].append("tz")
        self.assertEqual(self.why(), {"schema.t.tz": "изменилось: тип; стал обязательным"})

    def test_requirement_lifted_does_not_stop(self) -> None:
        self.old["checks"].append(check("t.q.required", tool="t", param="q"))
        self.new["schema"]["t"]["required"] = []
        self.assertEqual(self.why(), {})

    def test_new_optional_param_does_not_stop(self) -> None:
        self.new["schema"]["t"]["params"]["extra"] = {"type": "string", "description": "", "enum": []}
        self.assertEqual(self.why(), {})

    def test_enum(self) -> None:
        was, now = (r["schema"]["t"]["params"]["tz"] for r in (self.old, self.new))
        was["enum"], now["enum"] = ["a", "b"], ["a", "b", "c"]
        self.assertEqual(self.why(), {}, "новое значение никому не мешает")
        now["enum"] = ["a"]
        self.assertEqual(self.why(), {"schema.t.tz": "больше не принимает: b"})

    def test_field_gone(self) -> None:
        answer = self.new["answers"]["cf t()"]
        for left, want in (
            (["rows", "rows[].path"], {"field.t.rows[].line"}),
            (["items"], {"field.t.rows"}),
            ([], {"field.t.rows"}),
            (None, set()),  # отказ - дело отдельной проверки
        ):
            answer["fields"] = left
            with self.subTest(left):
                self.assertEqual(set(self.why()), want)

    def test_field_moved_to_another_answer(self) -> None:
        other = {"tool": "t", "args": {"q": "2"}, "stand": "cf", "answer": "{}"}
        for before, after, want in (
            ((["a"], []), ([], ["a"]), set()),
            (([], ["a"]), (["a"], []), set()),
            ((["a"], None), (None, ["a"]), set()),
            ((["a"], []), ([], []), {"field.t.a"}),
        ):
            for r, values in ((self.old, before), (self.new, after)):
                r["answers"] = {f"cf t({n})": {**other, "fields": f} for n, f in enumerate(values)}
            with self.subTest(before=before, after=after):
                self.assertEqual(set(self.why()), want)

    def test_check_broken_by_answer(self) -> None:
        self.new["checks"].append(check("scanner.crash.f.g.1", **CRASH))
        self.assertEqual(set(self.why()), {"scanner.crash.f.g.1"})
        self.assertEqual(verdict(self.new, None), ([], {}), "сравнить не с чем: сломаться она могла и раньше")
        self.old["checks"].append(check("scanner.crash.f.g.1", **CRASH))
        self.assertEqual(self.why(), {}, "сломана и на прошлой версии: дело в сканере")

    def test_source_does_not_stop(self) -> None:
        self.old["checks"] += [check("doc", area="source"), check("gone", area="source")]
        self.new["checks"] += [
            check("doc", "fail", area="source"),
            check("scanner.crash.f.g.1", **CRASH, area="source"),
        ]
        self.assertEqual(self.why(), {})

    def test_accepted(self) -> None:
        del self.new["schema"]["t"]["params"]["tz"]
        self.drop("t.tz.type")
        entry = {"id": "schema.t.tz", "baseline": "1.0.0", "reason": "не нужен"}
        self.assertEqual(self.why(entry), {})
        self.assertEqual(self.new["verdict"]["accepted"], {"schema.t.tz": "не нужен"})
        self.assertEqual(set(self.why({**entry, "baseline": "0.9.0"})), {"schema.t.tz"}, "запись для другой версии")

    def test_server_did_not_start_is_named_alone(self) -> None:
        self.old["checks"].append(check("server.start"))
        self.new.update(schema={}, checks=[check("server.start", "fail")])
        self.assertEqual(verdict(self.new, self.old), (["server.start"], {}))

    def test_both_versions_crashed(self) -> None:
        """Прошлая версия упала так же: сборка всё равно не проверена, публиковать её нельзя."""
        for cid in report.SERVER:
            old, new = (rep(v, check(cid, "fail")) for v in ("1.0.0", "1.1.0"))
            with self.subTest(cid):
                self.assertIn(cid, verdict(new, old)[0])


class TwoRuns(unittest.TestCase):
    def test_flaky_is_marked_and_not_fixed(self) -> None:
        old = rep("1.0.0", check("a"), check("b", "fail"))
        one, two = rep("1.1.0", check("a", "fail"), check("b", "fail")), rep("1.1.0", check("a"), check("b"))
        report.confirm(one, two)
        self.assertEqual({c["id"] for c in one["checks"] if c.get("flaky")}, {"a", "b"})
        diff = report.compare(one, old)
        self.assertEqual((diff["regressed"], diff["fixed"]), ([], []))

    def test_skip_does_not_excuse(self) -> None:
        one, two = rep("1.1.0", check("a", "fail")), rep("1.1.0", check("a", "skip"))
        report.confirm(one, two)
        self.assertEqual({c["id"]: c["status"] for c in one["checks"]}["a"], "fail")

    def test_skipped_then_failed(self) -> None:
        old = rep("1.0.0", check("a"), check("b"))
        one = rep("1.1.0", check("a", "fail"), check("b", "skip"))
        report.confirm(one, rep("1.1.0", check("a"), check("b", "fail")))
        self.assertEqual(set(verdict(one, old)[1]), {"b"}, "шаг не прошёл ни в одном прогоне")

    def test_skipped_twice_stops_and_skipped_once_does_not(self) -> None:
        old, fine, skipped = rep("1.0.0", check("a")), rep("1.1.0", check("a")), rep("1.1.0", check("a", "skip"))
        self.assertEqual(twice(skipped, skipped, old), ({"a"}, set()))
        self.assertEqual(twice(skipped, fine, old), (set(), {"a"}))
        self.assertEqual(twice(fine, skipped, old), (set(), {"a"}))
        gone = rep("1.1.0")
        self.assertEqual(twice(gone, skipped, old), ({"a"}, set()))
        self.assertEqual(twice(gone, fine, old), (set(), {"a"}))

    def test_schema_is_confirmed_by_second_run(self) -> None:
        old = rep("1.0.0")
        old["schema"]["t"]["params"]["tz"]["enum"] = ["a", "b"]

        def gone(s: dict) -> None:
            del s["t"]["params"]["tz"]

        def retyped(s: dict) -> None:
            s["t"]["params"]["tz"]["type"] = "integer"

        def required(s: dict) -> None:
            s["t"]["required"].append("tz")

        def narrowed(s: dict) -> None:
            s["t"]["params"]["tz"]["enum"] = ["a"]

        def added(s: dict) -> None:
            s["t"]["params"]["extra"] = {"type": "string", "description": "", "enum": []}
            s["t"]["required"].append("extra")

        def other(s: dict) -> None:
            s["t"]["params"]["tz"]["enum"] = ["b"]

        for spoil, cid in (
            (gone, "schema.t.tz"),
            (retyped, "schema.t.tz"),
            (required, "schema.t.tz"),
            (narrowed, "schema.t.tz"),
            (added, "schema.t.extra"),
            (dict.clear, "schema.t"),
        ):
            fine, bad = copy.deepcopy(old), copy.deepcopy(old)
            spoil(bad["schema"])
            with self.subTest(spoil.__name__):
                self.assertEqual(twice(bad, bad, old), ({cid}, set()))
                self.assertEqual(twice(bad, fine, old), (set(), {cid}))
                self.assertEqual(twice(fine, bad, old), (set(), {cid}))
        # каждая помеха только в одном прогоне, параметр один и тот же
        for one, two in ((retyped, required), (narrowed, other), (required, gone)):
            first, second = copy.deepcopy(old), copy.deepcopy(old)
            one(first["schema"])
            two(second["schema"])
            with self.subTest(one=one.__name__, two=two.__name__):
                self.assertEqual(twice(first, second, old), (set(), {"schema.t.tz"}))

    def test_corrected_signature_is_not_a_loss(self) -> None:
        """Подпись помощника называла параметр неверно (doc), вызов шёл с верным именем (document). Подпись исправили."""
        old = {**rep("1.0.0"), "used": {"t": ["document", "q"]}}
        old["schema"]["t"]["params"]["doc"] = old["schema"]["t"]["params"].pop("tz")
        new = rep("1.1.0")
        new["schema"]["t"]["params"]["document"] = new["schema"]["t"]["params"].pop("tz")
        new["schema"]["t"]["required"].append("document")
        self.assertEqual(verdict(new, old)[1], {})
        old["used"]["t"] = ["doc", "q"]  # а этот вызов работал
        self.assertEqual(set(verdict(new, old)[1]), {"schema.t.doc", "schema.t.document"})
        tool = [{**r, "schema": {"rlm_t": r["schema"]["t"]}, "used": {"rlm_t": ["document", "q"]}} for r in (new, old)]
        self.assertIn("schema.rlm_t.doc", verdict(*tool)[1], "схема самого инструмента - не текст")

    def test_field_lost_once_is_named(self) -> None:
        old, fine, bad = rep("1.0.0"), rep("1.1.0"), rep("1.1.0")
        bad["answers"]["cf t()"]["fields"] = ["rows", "rows[].path"]
        self.assertEqual(twice(bad, bad, old), ({"field.t.rows[].line"}, set()))
        self.assertEqual(twice(bad, fine, old), (set(), {"field.t.rows[].line"}))
        self.assertEqual(twice(fine, bad, old), (set(), {"field.t.rows[].line"}))

    def test_crash_of_separate_process_stays(self) -> None:
        """Отдельный процесс упал в одном прогоне из двух: повтором это не снимается."""
        old, fine = rep("1.0.0", check("http.alive")), rep("1.1.0", check("http.alive"))
        bad = rep("1.1.0", check("http.alive", "fail", crash=True))
        for first, second in ((bad, fine), (fine, bad)):
            self.assertEqual(twice(first, second, old), ({"http.alive"}, set()))
        self.assertEqual(twice(bad, bad, rep("1.0.0", check("http.alive", "fail"))), (set(), set()), "было и раньше")

    def test_answer_failed_once_takes_fields_from_second_run(self) -> None:
        for first, second, want in ((None, ["a"], ["a"]), (["a"], ["b"], ["a", "b"]), (None, None, None)):
            one, two = rep("1.1.0"), rep("1.1.0")
            one["answers"]["cf t()"]["fields"], two["answers"]["cf t()"]["fields"] = first, second
            report.confirm(one, two)
            self.assertEqual(one["answers"]["cf t()"]["fields"], want)

    def test_broken_once_takes_checks_from_second_run(self) -> None:
        old = rep("1.0.0", check("a"), check("b"))
        one = rep("1.1.0", check("scanner.crash.f.g.1", **CRASH))
        report.confirm(one, rep("1.1.0", check("a"), check("b")))
        self.assertEqual(verdict(one, old)[1], {})

    def test_broken_twice_at_different_lines(self) -> None:
        old, first = rep("1.0.0", check("a")), "scanner.crash.f.norm.1"
        for second, want in (("scanner.crash.f.settle.2", {first}), ("scanner.crash.g.norm.1", set())):
            one = rep("1.1.0", check("a"), check(first, **CRASH))
            report.confirm(one, rep("1.1.0", check("a"), check(second, **CRASH)))
            with self.subTest(second):
                self.assertEqual(set(verdict(one, old)[1]), want)

    def test_server_crash_stays(self) -> None:
        old, full, cut = rep("1.0.0", check("a")), rep("1.1.0", check("a")), rep("1.1.0")
        cut["checks"][0]["status"] = "fail"
        report.crashed(full, cut)
        self.assertEqual(verdict(full, old), (["server.alive"], {}))

    def test_cut_report_is_noticed(self) -> None:
        fine = rep("1.0.0", check("a", "fail"), check("scanner.crash.f.g.1", **CRASH, area="source"))
        self.assertEqual(report.cut(fine), [])
        for c in (check("server.start", "fail"), check("scanner.crash.f.g.1", **CRASH), *map(blind, SELF)):
            self.assertEqual(report.cut(rep("1.0.0", c)), [c["title"]])

    def test_pass_of_a_blind_run_lifts_nothing(self) -> None:
        """В одном из прогонов не прошла самопроверка сканера: его «прошло» сбой другого прогона не снимает."""
        old, good = rep("1.0.0", check("a")), blind(SELF[0], "pass")
        saw, missed = rep("1.1.0", check("a", "fail"), good), rep("1.1.0", check("a"), blind(SELF[0]))
        for first, second in ((saw, missed), (missed, saw)):
            with self.subTest(first["checks"][1]["status"]):
                self.assertEqual(twice(first, second, old)[0], {"a"})

    def test_repeat_did_not_reach_the_broken_check(self) -> None:
        """Проверка сломалась, а во втором прогоне её раздел не выполнялся: повтор ничего не доказал."""
        old, one = rep("1.0.0", check("a")), rep("1.1.0", check("a"), check("scanner.crash.f.g.1", **CRASH))
        self.assertEqual(twice(one, rep("1.1.0", check("a")), old)[0], set())
        self.assertEqual(
            twice(one, rep("1.1.0", check("a"), check("session.ext", "fail")), old)[0], {one["checks"][-1]["id"]}
        )

    def test_summary_names_every_reason(self) -> None:
        old = rep("1.0.0", check("a", tool="t"), check("b"), check("c"))
        new = rep("1.1.0", check("a", "fail", tool="t"), check("c", flaky=True))
        new["unstable"] = [{"id": "schema.t.q", "what": "параметр убран"}]
        diff = report.compare(new, old)
        scan.stops(new, old, diff, [{"id": "b", "baseline": "1.0.0", "reason": "убрана"}])
        text = report.summary(new, diff)
        for part in (
            "отвалилось  t: 1",
            "Принято намеренно  b: убрана",
            "только в одном прогоне из двух: 1. c",
            "в одном прогоне из двух  schema.t.q: параметр убран",
        ):
            self.assertIn(part, text)
        scan.stops(new, old, diff, [])
        self.assertIn("  b: проверка раньше проходила", report.summary(new, diff))


class Codes(unittest.TestCase):
    """Код возврата целиком: прогоны подменены готовыми отчётами."""

    def code(self, runs: list[dict], base: Any, *argv: str) -> int:
        out = io.TextIOWrapper(io.BytesIO())
        with contextlib.ExitStack() as s:
            s.enter_context(mock.patch.object(sys, "argv", ["scan.py", "--release", "1.1.0", *argv]))
            s.enter_context(mock.patch.object(scan.signal, "signal"))
            s.enter_context(mock.patch.object(release, "get", return_value=Path()))
            s.enter_context(mock.patch.object(release, "source", return_value=None))
            s.enter_context(mock.patch.object(scan, "scan", side_effect=runs))
            s.enter_context(mock.patch.object(scan, "previous", side_effect=[base]))
            self.saved = s.enter_context(mock.patch.object(scan, "save", return_value=[]))
            s.enter_context(mock.patch.object(Path, "mkdir"))
            s.enter_context(mock.patch.object(sys, "stdout", out))
            s.enter_context(mock.patch.object(sys, "stderr", out))
            return scan.main()

    def test_every_code(self) -> None:
        fine, bad = rep("1.1.0", check("a")), rep("1.1.0", check("a", "fail"))
        fallen = rep("1.1.0", check("server.start", "fail"))
        old = rep("1.0.0", check("a"))
        for name, runs, base, want in (
            ("всё в порядке", [fine], old, 0),
            ("отвалилось дважды", [bad, bad], old, 1),
            ("отвалилось один раз", [bad, fine], old, 0),
            ("не выполнилась ни разу", [rep("1.1.0", check("a", "skip"))] * 2, old, 1),
            ("не выполнилась один раз", [rep("1.1.0", check("a", "skip")), fine], old, 0),
            ("упал один раз", [fallen, fine], old, 2),
            ("упал без прошлой версии", [fallen, fallen], release.Unavailable("нет сети"), 2),
            ("прошлой версии нет", [bad], release.Unavailable("нет сети"), 3),
            ("отчёт прошлой версии оборван", [fine], rep("1.0.0", check("a"), check("server.start", "fail")), 3),
            *((f"{i} у новой версии", [rep("1.1.0", blind(i))] * 2, rep("1.0.0", blind(i, "pass")), 3) for i in SELF),
            *((f"{i} у прошлой версии", [rep("1.1.0", blind(i, "pass"))], rep("1.0.0", blind(i)), 3) for i in SELF),
        ):
            with self.subTest(name):
                self.assertEqual(self.code([copy.deepcopy(r) for r in runs], copy.deepcopy(base)), want)

    def test_failed_self_check_is_not_a_regression(self) -> None:
        """Самопроверка сканера не прошла: проверено не всё, но в самой программе ничего не отвалилось."""
        for cid in SELF:
            old, bad, good = (
                rep("1.0.0", blind(cid, "pass")),
                rep("1.1.0", blind(cid)),
                rep("1.1.0", blind(cid, "pass")),
            )
            with self.subTest(cid):
                self.assertEqual(self.code([copy.deepcopy(bad), copy.deepcopy(bad)], old), 3)
                kept, diff = self.saved.call_args.args[:2]
                self.assertEqual((diff["regressed"], diff["appeared"]), ([], []))
                self.assertEqual(report.compare(good, bad)["fixed"], [])
                text = report.summary(kept, diff)
                self.assertIn("Проверено не всё: Не прошла самопроверка сканера: ", text)
                self.assertNotIn("  отвалилось  ", text)
                self.assertEqual(self.code([copy.deepcopy(bad), copy.deepcopy(good)], old), 0, "удачный повтор снимает")
                # прошлой версии нет: сравнение отключено или выпуск недоступен
                alone, away = ("--baseline", "no"), release.Unavailable("нет сети")
                for base, argv, want in ((None, alone, 0), (away, (), 3)):
                    self.assertEqual(self.code([copy.deepcopy(bad), copy.deepcopy(bad)], base, *argv), 3)
                    kept, diff = self.saved.call_args.args[:2]
                    self.assertIn("Не прошла самопроверка сканера: ", report.summary(kept, diff))
                    self.assertEqual(self.code([copy.deepcopy(bad), copy.deepcopy(good)], base, *argv), want)

    def test_same_failure_in_both_is_named(self) -> None:
        """Первый же вызов раздела не прошёл в обеих версиях: остальные проверки раздела ничего не значат."""
        self.assertEqual(report.blocked(rep("1.0.0", check("a", "fail"), check("http.init"))), [])
        for cid, cause in (
            ("http.init", ""),
            ("index.build.edt", ""),
            ("session.ext", ""),
            ("tool.t", "answer-error"),
            ("tool.t.exists", "tool-missing"),
        ):
            new, old = (rep(v, check(cid, "fail", cause=cause)) for v in ("1.1.0", "1.0.0"))
            with self.subTest(cid):
                self.assertEqual(self.code([new], old), 3)

    def test_summary_says_what_was_not_checked(self) -> None:
        self.assertEqual(self.code([rep("1.1.0", check("a"))], release.Unavailable("нет сети")), 3)
        text = report.summary(*self.saved.call_args.args[:2])
        self.assertRegex(text, "(?m)^Проверено не всё: Сравнить не с чем.*нет сети")

    def test_wrong_key_is_not_a_crash(self) -> None:
        argv = [sys.executable, scan.__file__, "--source", str(HERE)]
        self.assertEqual(subprocess.run(argv, capture_output=True, timeout=60).returncode, 4)


class Shape(unittest.TestCase):
    def test_paths(self) -> None:
        value = {"forms": ["a"], "rows": [{"a": 1}, {"b": {"c": None}}], "Имя склада": 1}
        want = {"forms", "forms[]", "rows", "rows[]", "rows[].a", "rows[].b", "rows[].b.c", "*"}
        self.assertEqual(fields(value), want)
        self.assertEqual((shape("Процедура А()"), shape(" ")), (["текст"], []))

    def test_refusal_has_no_shape(self) -> None:
        for raw in ("!KeyError: 'x'", "", '{"error": "нет такого объекта"}', "не JSON"):
            self.assertIsNone(Answer("t", {}, "cf", raw).shape(), raw)

    def test_emptied_list_is_lost(self) -> None:
        def lost(was: Any, now: Any) -> list[str]:
            old, new = rep("1.0.0"), rep("1.1.0")
            old["answers"]["cf t()"]["fields"], new["answers"]["cf t()"]["fields"] = shape(was), shape(now)
            return [f["field"] for f in report.compare(new, old)["fields"]]

        self.assertEqual(lost({"kinds": ["a"]}, {"kinds": []}), ["kinds[]"])
        self.assertEqual(lost([{"a": 1}], []), ["[]"], "вложенное отдельно не называем")
        self.assertEqual(lost({"hints": ["a"], "skipped_files": ["b"]}, {"hints": [], "skipped_files": []}), [])

    def test_machine_paths_are_hidden(self) -> None:
        lab = Lab([])
        lab.add(
            "a", "", False, actual=r'"C:\Users\Имя Фамилия\venv\Lib\site-packages\rlm.py" и /home/u/rlm-map-ab_1/x/s'
        )
        self.assertEqual(lab.checks[0]["actual"], r'"…/site-packages\rlm.py" и ~/s')
        home = str(HOME / "x" / "y")
        for text in (home, json.dumps(home), json.dumps(json.dumps(home))):  # путь бывает и внутри вложенного JSON
            self.assertNotIn(HOME.name, norm(text))

    def test_same_answers_of_two_runs_are_equal(self) -> None:
        def run(name: str, digest: str) -> str:
            root = rf"C:\Temp\rlm-map-{name}\x\m"
            return norm(
                json.dumps(
                    {
                        "path": root + r"\project\main",
                        "db": rf"{root}\home\index\{digest}\a.db",
                        "git_head_commit": digest,
                    }
                )
            )

        self.assertEqual(run("ab12cd", "0123456789ab"), run("zz_9", "ba9876543210"))


class Processes(unittest.TestCase):
    INIT = (
        "for line in sys.stdin:\n    m = json.loads(line)\n"
        "    if m.get('method') == 'initialize': print(json.dumps({'id': m['id'], 'result': {}}), flush=True)\n"
    )

    def setUp(self) -> None:
        self.box, self.lab = Path(tempfile.mkdtemp()), Lab([])
        self.addCleanup(server.remove, self.box)  # Windows отпускает файлы завершённого процесса не сразу

    def program(self, body: str) -> list[str]:
        path = self.box / "program.py"
        path.write_text(f"import json, os, sys, time\n{body}", encoding="utf-8")
        return [PYTHON, str(path)]

    def server(self, body: str) -> contextlib.AbstractContextManager[Server]:
        return self.lab.server(self.program(body), self.box / "home")

    def statuses(self) -> dict[str, str]:
        checks.protocol(self.lab)
        return {c["id"]: c["status"] for c in self.lab.checks}

    def test_hung_server_is_stopped(self) -> None:
        with self.server(self.INIT) as s:
            self.assertIn("silent", s.rpc("x", timeout=0.2))
            self.assertTrue(s.alive(), "один долгий ответ ещё не зависание")
            s.rpc("x", timeout=0.2)
            s.p.wait(5)
            self.assertIn("dead", s.rpc("x", timeout=30))
        self.assertEqual(self.statuses()["server.alive"], "fail")

    def test_no_answer_to_last_call(self) -> None:
        with self.server(self.INIT) as s:
            s.rpc("x", timeout=0.2)
        self.assertIn("нет ответа на последний вызов", self.lab.fallen[0])

    def test_notifications_are_not_an_answer(self) -> None:
        body = (
            self.INIT
            + "    elif 'id' in m:\n        while True: print(json.dumps({'id': m['id']}), '{}', sep='\\n', flush=True)\n"
        )
        with self.server(body) as s:
            self.assertIn("silent", s.rpc("x", timeout=0.5))
            s.p.kill()

    def test_closed_output_is_a_crash(self) -> None:
        with self.server(self.INIT + "    elif 'id' in m: os.close(1); time.sleep(60)\n") as s:
            self.assertIn("dead", s.rpc("x", timeout=30))
        self.assertEqual(len(self.lab.fallen), 1)

    def test_crash_is_remembered(self) -> None:
        with self.server(self.INIT):
            pass
        self.assertEqual(self.lab.fallen, [])
        with self.server(self.INIT + "    elif 'id' in m: sys.exit('сбой внутри')\n") as s:
            self.assertIn("dead", s.rpc("x"))
        self.assertIn("сбой внутри", self.lab.fallen[0])

    def test_crash_at_exit(self) -> None:
        """Упал, когда клиент закрыл ввод: прогон выполнен, но повтором такое не снимается."""
        for ending, crash in (("os.abort()", True), ("sys.exit(1)", None)):
            self.lab = Lab([])
            with self.server(self.INIT + ending + "\n"):
                pass
            self.assertEqual((self.lab.fallen, self.statuses()["server.exit"]), ([], "fail"))
            self.assertEqual([c.get("crash") for c in self.lab.checks if c["id"] == "server.exit"], [crash])

    def test_time_is_over(self) -> None:
        with self.server(self.INIT) as s, mock.patch.object(Server, "until", 0):
            self.assertIn("время прогона вышло", s.rpc("x")["silent"])

    def test_every_answer_in_time_but_the_run_is_too_long(self) -> None:
        for until, want in ((0, "fail"), (float("inf"), "pass")):
            self.lab = Lab([])
            with self.subTest(until), mock.patch.object(Server, "until", until):
                self.assertEqual(self.statuses()["server.alive"], want)

    def test_junk_and_traces_are_noticed(self) -> None:
        trace = "Traceback (most recent call last):\\n  File x\\nKeyError: 'a'\\n"
        body = f"print('[1]', flush=True)\nprint('text', flush=True)\nsys.stderr.write({trace!r})\n".replace(
            "\\\\", "\\"
        )
        with self.server(body + self.INIT) as s:
            self.assertIn("silent", s.rpc("x", timeout=0.2))
            s.late = 0
        got = self.statuses()
        self.assertEqual(
            [got[f"server.{x}"] for x in ("alive", "exit", "stdout", "log")], ["pass", "pass", "fail", "fail"]
        )

    def test_cancelled(self) -> None:
        with mock.patch.object(Server, "until", 0), mock.patch.object(Server, "cancelled", False):
            with self.server(self.INIT) as s:
                Server.cancel()
                s.p.wait(5)
                self.assertRaises(Down, Server, self.program(self.INIT), self.box / "next")

    def test_command_line(self) -> None:
        def run(body: str) -> subprocess.CompletedProcess:
            return command(self.program(body), clean_env(self.box / "home"), self.box)

        self.assertEqual(run("print(1)").stdout, "1\n")
        self.assertEqual(run("sys.exit(1)").returncode, 1, "отказ - ещё не падение")
        for until, body, word in (
            (0, "", "не запускалась"),
            (time.monotonic() + 1, "time.sleep(60)", "не завершилась"),
            (float("inf"), "os.abort()", "упала"),
        ):
            self.lab = Lab([])
            with self.subTest(word), mock.patch.object(Server, "until", until):
                checks.guard(self.lab, lambda _, body=body: run(body))
            self.assertIn(word, self.lab.fallen[0])
            self.assertEqual(self.lab.checks, [])

    def test_index_command_crashed(self) -> None:
        """Падение в одной из многих правок останавливает выпуск, а отказ с кодом 1 - обычный сбой проверки."""
        case = index_checks.CASES[:1]
        for body, fallen in (("os.abort()", True), ("sys.exit(1)", False)):
            self.lab, argv = Lab([]), self.program(body)
            with (
                self.subTest(body),
                mock.patch.object(index_checks, "CASES", case),
                mock.patch.object(index_checks, "command", lambda a, env, cwd: command(argv, env, cwd)),
                mock.patch.object(index_checks.shutil, "which", return_value=None),
            ):
                index_checks.run(self.lab, self.box, self.box / "i")
            self.assertEqual((bool(self.lab.fallen), bool(self.lab.checks)), (fallen, not fallen))

    def web(self, body: str) -> dict[str, str]:
        self.lab, argv = Lab([]), self.program(body)
        with mock.patch.object(server_checks, "serve", lambda venv, *a: [*argv, a[-1]]):
            server_checks.web(self.lab, self.box, self.box / "w")
        return {c["id"]: c["status"] for c in self.lab.checks}

    def http(self) -> dict:
        return next(c for c in self.lab.checks if c["id"] == "http.alive")

    def test_http_waits_no_longer_than_the_run(self) -> None:
        begin = time.monotonic()
        bind = "import socket\ns = socket.socket(); s.bind(('127.0.0.1', int(sys.argv[1]))); s.listen(50); time.sleep(60)\n"
        with mock.patch.object(Server, "until", begin + 3):
            self.assertEqual(self.web(bind)["http.alive"], "fail")
        self.assertIn("не начал отвечать", self.http()["actual"])
        self.assertNotIn("crash", self.http(), "запуск бывает долгим и у исправного сервера: решает повтор")
        self.assertLess(time.monotonic() - begin, 25)

    def test_http_server_died(self) -> None:
        got = self.web("sys.exit('порт не открыть')\n")
        self.assertEqual((got["http.health"], got["http.alive"], self.http().get("crash")), ("fail", "fail", True))
        self.assertIn("порт не открыть", self.http()["actual"])

    def test_http_foreign_host_accepted(self) -> None:
        body = (
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "class H(BaseHTTPRequestHandler):\n"
            "    def do_GET(self): self.send_response(200); self.end_headers(); self.wfile.write(REPLY)\n"
            "    def do_POST(self): self.rfile.read(int(self.headers['Content-Length'])); self.do_GET()\n"
            "HTTPServer(('127.0.0.1', int(sys.argv[1])), H).serve_forever()\n"
        )
        for reply, init in ({"id": 1, "result": {}}, "pass"), ({}, "fail"), ({"method": "notifications/x"}, "fail"):
            got = self.web(f"REPLY = {json.dumps(reply).encode()!r}\n{body}")
            with self.subTest(reply):
                self.assertEqual(
                    [got[f"http.{x}"] for x in ("health", "init", "origin", "host", "alive")],
                    ["pass", init, "fail", "fail", "pass"],
                )
            self.assertEqual(self.lab.fallen, [])

    def test_http_answer_by_one_byte(self) -> None:
        """Сервер присылает ответ по байту: каждый байт приходит в срок, а весь ответ - нет."""
        body = (
            "import socket, threading\n"
            "def drip(c):\n    c.recv(9999)\n    for b in b'HTTP/1.1 200 OK\\r\\nX: ' + b'x' * 60: c.send(bytes([b])); time.sleep(0.3)\n"
            "s = socket.socket(); s.bind(('127.0.0.1', int(sys.argv[1]))); s.listen(50)\n"
            "while True: threading.Thread(target=drip, args=(s.accept()[0],), daemon=True).start()\n"
        )
        begin = time.monotonic()
        with mock.patch.object(Server, "until", begin + 3):
            self.assertEqual(self.web(body)["http.health"], "fail")
        self.assertLess(time.monotonic() - begin, 25)

    def test_own_settings_are_dropped(self) -> None:
        foreign = {"RLM_LLM_API_KEY": "x", "OPENAI_API_KEY": "x", "https_proxy": "http://localhost", "GIT_DIR": "x"}
        with mock.patch.dict("os.environ", foreign):
            env = clean_env(self.box / "home")
        self.assertFalse(set(foreign) & set(env))
        self.assertTrue(env["RLM_INDEX_DIR"].startswith(str(self.box)))

    def test_own_git_hooks_do_not_run(self) -> None:
        hook, stand = self.box / "hooks/pre-commit", self.box / "stand"
        stands.write(self.box, {"hooks/pre-commit": "#!/bin/sh\nexit 1\n", "stand/a.bsl": "А = 1;"})
        hook.chmod(0o755)
        own = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": str(hook.parent)}
        with mock.patch.dict("os.environ", own):
            stands.commit(stand)

    def test_stand_does_not_depend_on_home_git_files(self) -> None:
        """attributes и ignore из домашней папки git читает и без настроек: модули станут двоичными или не попадут в коммит."""
        stand, module = self.box / "stand", "CommonModules/Цены/Ext/Module.bsl"
        text = {"home/git/attributes": "*.bsl binary\n", "home/git/ignore": "*.bsl\n", f"stand/{module}": "А = 1;\n"}
        stands.write(self.box, text)
        with mock.patch.dict(
            "os.environ", {"XDG_CONFIG_HOME": str(self.box / "home"), "GIT_DIR": str(self.box / "чужой")}
        ):
            stands.commit(stand)
            env = clean_env(self.box)  # с ним работает и сам сервер
            found = subprocess.run(["git", "grep", "-n", "А = 1", "HEAD"], cwd=stand, env=env, capture_output=True)
        self.assertIn(":1:А = 1;", found.stdout.decode())
        self.assertFalse((self.box / "чужой").exists())

    def test_only_main_stand_is_required(self) -> None:
        for bad in ("cf", "ext"):

            class Stand(mock.Mock):
                def open(self, _: Path) -> None:
                    if self.name == bad:
                        raise Down("упал")
                    self.built, self.session = None, mock.Mock(id="1", start={})

            def make(name: str, *_: Any) -> Stand:
                s = Stand()
                s.name = name
                return s

            self.lab = Lab([])
            with self.subTest(bad), mock.patch.object(stands, "Stand", make):
                if bad == "cf":
                    self.assertRaises(Down, stands.build, self.lab, self.box, self.box)
                else:
                    stands.build(self.lab, self.box, self.box)
                    self.assertEqual((len(self.lab.fallen), len(self.lab.stands)), (1, 4))


class Releases(unittest.TestCase):
    def test_failure_is_unavailable(self) -> None:
        for exc in (OSError("нет сети"), http.client.IncompleteRead(b"")):
            with self.subTest(exc), mock.patch("urllib.request.urlopen", side_effect=exc), mock.patch("time.sleep"):
                self.assertRaises(release.Unavailable, release.fetch, "https://example.invalid/")
        with mock.patch.object(release, "fetch", return_value=b"<html>"):
            self.assertRaises(release.Unavailable, release.published)

    def test_baseline(self) -> None:
        file, gone = {"yanked": False}, {"yanked": True}
        found = {"1.9.0": [file], "1.10.0": [file], "1.11.0": [gone], "1.12.0": [], "1.13.0rc1": [file]}
        with mock.patch.object(release, "fetch", return_value=json.dumps({"releases": found}).encode()):
            self.assertEqual(release.published(), "1.10.0", "отозванный, пустой и предварительный не годятся")
            self.assertEqual(release.published("1.10.0"), "1.9.0")
            self.assertEqual(release.published("1.10.0", same=True), "1.10.0", "своя сборка между выпусками")
            self.assertRaises(release.Unavailable, release.published, "1.9.0")

    def by_version(self, runs: list[dict], ready: str = "", seconds: float = 1) -> dict:
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as s:
            if ready:
                (Path(tmp) / "1.0.0").mkdir()
                (Path(tmp) / "1.0.0/report.json").write_text(ready, encoding="utf-8")
            s.enter_context(mock.patch.object(scan, "scan", side_effect=runs))
            s.enter_context(mock.patch.object(scan, "save"))
            s.enter_context(mock.patch.object(release, "get"))
            s.enter_context(mock.patch.object(release, "source"))
            s.enter_context(mock.patch("time.monotonic", side_effect=[0, seconds]))
            s.enter_context(mock.patch("builtins.print"))
            return scan.by_version("1.0.0", mock.Mock(out=Path(tmp), fresh=False))

    def test_previous_release_is_repeated_once(self) -> None:
        cut, full = rep("1.0.0", check("server.start", "fail")), rep("1.0.0", check("a"))
        self.assertIs(self.by_version([cut, full]), full)
        self.assertIs(self.by_version([cut], seconds=scan.LIMIT), cut, "зависшую версию второй раз не ждём")
        for ready in ('{"checks": [', "{}", json.dumps(cut), *(json.dumps(rep("1.0.0", blind(i))) for i in SELF)):
            self.assertIs(self.by_version([full], ready), full)
        self.assertEqual(self.by_version([], json.dumps(full)), full)


class Files(unittest.TestCase):
    def test_lists_are_readable(self) -> None:
        scan.accepted()
        for e in scan.known():
            self.assertTrue(
                e["url"].startswith(release.REPO + "/issues/") and e["title"] and (e.keys() & {"checks", "causes"})
            )

    def test_page_is_built(self) -> None:
        old, new = rep("1.0.0", check("a")), rep("1.1.0", check("a", "fail"))
        for r in (old, new):
            r.update(version_line="", platform="", date="", python="3.12", static={})
        diff = report.compare(new, old)
        scan.stops(new, old, diff, [])
        with tempfile.TemporaryDirectory() as tmp:
            report.html(new, diff, Path(tmp) / "map.html")
            page = (Path(tmp) / "map.html").read_text(encoding="utf-8")
        self.assertNotIn("/*DATA*/null", page)
        self.assertIn('"stops":{"a"', page)
        for line in page.splitlines():
            if "ничего не отвалилось" in line.lower():
                self.assertIn("GAPS.length?", line, "проверено не всё: эта фраза неуместна на любой вкладке")

    def test_names_of_the_answer_are_checked(self) -> None:
        """Имя, файл или строка, которых в эталоне нет, не должны потеряться среди верных."""
        right = {"category": "Documents", "object_name": "ЗаказПокупателя", "file": "Documents/ЗаказПокупателя.xml"}
        call = {"path": checks.CALLS, "line": 2}
        self.assertEqual(rows.strangers([right, call, {"used_in": "Document.ЗаказПокупателя.Attribute.Склад"}]), [])
        for wrong in (
            {**right, "category": "Catalogs"},
            {**right, "object_name": "НетТакого"},
            {**right, "file": "Catalogs/Контрагенты.xml"},
            {"module_path": "CommonModules/НетТакого/Ext/Module.bsl"},
            {**call, "line": 9999},
            {"used_in": "Document.НетТакого.Attribute.Склад"},
            {"source_kind": "ScheduledJob", "source_name": "НетТакого"},
            {**right, "file": ""},
            {**right, "file": "Documents.ЗаказПокупателя"},
            {**right, "category": None},
            {"used_in": ""},
            {**call, "line": "2"},
            {"file": right["file"], "attr_name": "НетТакого"},
        ):
            with self.subTest(wrong):
                self.assertTrue(rows.strangers({"rows": [right, wrong]}))

    def test_every_field_and_number_is_checked(self) -> None:
        """Верная строка находится и тогда, когда у всех строк чужой владелец, есть повтор или неверно число над списком."""
        method = {
            "name": "Курс",
            "type": "Функция",
            "is_export": True,
            "line": 16,
            "end_line": 18,
            "params": ["Валюта"],
        }
        found = {**method, "module_path": checks.PRICES, "object_name": "Цены", "owner": "main"}
        caller = {
            "file": checks.CALLS,
            "caller_name": "ДваРаза",
            "caller_is_export": True,
            "line": 6,
            "module_type": "Module",
        }
        issue = {
            "file": checks.CALLS,
            "line": 25,
            "caller": "МенеджерСправочника",
            "expression": "Справочники.Договоры.Подобрать();",
            "kind": "manager",
        }
        total = {
            "issues": [issue],
            "total": 1,
            "returned": 1,
            "has_more": False,
            "truncated": False,
            "by_kind": {"manager": 1},
        }
        sums = {
            "files_matched": 1,
            "occurrences": 9,
            "top": [{"file": checks.CALLS, "count": 9}],
            "groups": [{"key": "CommonModules", "count": 9}],
        }
        field = {"name": "Контрагент", "synonym": "Покупатель", "type": ["CatalogRef.Контрагенты"]}
        event = {"name": "ПередЗаписьюЦен", "event": "BeforeWrite", "file": "EventSubscriptions/ПередЗаписьюЦен.xml"}
        event |= {
            "handler": "CommonModule.ОбщегоНазначения.ПриЗаписиСправочника",
            "handler_module": "ОбщегоНазначения",
            "handler_procedure": "ПриЗаписиСправочника",
        }
        order = {
            "category": "Documents",
            "object_name": "ЗаказПокупателя",
            "forms": ["ФормаДокумента", "ФормаСписка"],
            "posting": "Allow",
        }
        writer = {
            "name": "ТоварыНаСкладах",
            "lines": [11, 13],
            "file": "Documents/ЗаказПокупателя/Ext/ObjectModule.bsl",
        }
        flags = {"module_name": "Цены", "global": False, "server": True, "file": "CommonModules/Цены.xml"}
        for right, changes in (
            (
                found,
                (
                    {"owner": "extension:Доработки"},
                    {"object_name": "Запуск"},
                    {"line": 17},
                    {"end_line": 17},
                    {"is_export": False},
                    {"params": []},
                    {"type": "Процедура"},
                ),
            ),
            (caller, ({"caller_name": "Прямо"}, {"caller_is_export": False}, {"module_type": "ObjectModule"})),
            (issue, ({"caller": "Прямо"}, {"expression": "Цены.Курс();"})),
            (
                total,
                (
                    {"total": 2},
                    {"returned": 2},
                    {"has_more": True},
                    {"by_kind": {"metadata": 1}},
                    {"issues": [issue, issue]},
                ),
            ),
            (sums, ({"occurrences": 10}, {"files_matched": 2})),
            (field, ({"synonym": "Склад"}, {"type": ["CatalogRef.Склады"]})),
            (event, ({"event": "OnWrite"}, {"handler_module": "Цены"}, {"handler": "CommonModule.Цены.Курс"})),
            (order, ({"forms": ["ФормаДокумента"]}, {"forms": [*order["forms"], "ФормаОтчета"]}, {"posting": "Deny"})),
            (flags, ({"global": True}, {"server": False})),
            (writer, ({"lines": [11]}, {"lines": [11, 12]}, {"name": "Хозрасчетный"})),
        ):
            self.assertEqual(rows.odd([right]), [])
            for wrong in changes:
                with self.subTest(wrong):
                    self.assertTrue(rows.odd([{**right, **wrong}]))

    def test_list_is_compared_whole(self) -> None:
        """Лишняя строка с существующим именем и потерянная строка видны, когда весь список известен."""
        paths = ["Catalogs/Контрагенты/Ext/ManagerModule.bsl", "Catalogs/Контрагенты/Ext/ObjectModule.bsl"]
        plan = [
            {"ref": "Catalog.Контрагенты", "auto_record": True},
            {"ref": "Document.ЗаказПокупателя", "auto_record": False},
        ]
        plan.append({"ref": "Constant.ОсновнойСклад", "auto_record": False})
        mask = {"pattern": "Catalogs/Контрагенты/Ext/*.bsl"}
        for got, ok in ((paths, True), (paths[:1], False), ([*paths, checks.PRICES], False)):
            self.assertEqual(not rows.partial(Answer("glob_files", mask, "cf", json.dumps(got))), ok)
        for got, ok in (
            (plan, True),
            (plan[:2], False),
            ([*plan, {"ref": "Catalog.Склады", "auto_record": True}], False),
        ):
            lab = Lab([])
            lab.schema = {"find_exchange_plan_content": {}}
            lab.call = lambda tool, args, got=got: Answer(tool, args, "cf", json.dumps(got))
            whole(lab)
            self.assertEqual([(c["id"], c["status"] == "pass") for c in lab.checks], [("whole.plan", ok)])
        # новое поле - не ошибка, а другое значение, потерянное поле и лишняя строка - ошибка
        for got, ok in (({"a": 1, "b": 2}, True), ({"a": 2}, False), ({"b": 1}, False), (1, False)):
            self.assertEqual(same([got], [{"a": 1}]), ok, got)
        self.assertFalse(same([{"a": 1}, {"a": 1}], [{"a": 1}]))

    def test_answer_of_another_shape_is_a_failed_check(self) -> None:
        """Поле пропало или сменило вид: не прошла проверка ответа, а не сломался сканер."""
        lab = Lab([])
        lab.calls["x"] = Answer("find_path", {}, "cf", '{"found": true, "path": [{}], "depth": 1}')
        rows.known_names(lab)
        self.assertEqual(
            {c["id"]: c["status"] for c in lab.checks}, {"names.find_path": "pass", "rows.find_path": "fail"}
        )

    def test_odd_signature_is_not_skipped(self) -> None:
        """Помощник или параметр из непонятной подписи выпал бы из проверок молча."""
        fine = "find_path(from_name, to_name='', limit=50) -> {found}  # путь"
        self.assertEqual(unread(fine), "")
        self.assertEqual(unread("find_all()"), "")
        for odd in ("find_enum_values(enum_name(str|list)) -> {name}", "find_path: путь", "f(a, -> {}) -> []"):
            with self.subTest(odd):
                self.assertNotEqual(unread(odd), "")
                lab = Lab([])
                stand = mock.Mock()
                stand.server.rpc.return_value, stand.session.start = {}, {"available_functions": [fine, odd]}
                lab.stands["cf"] = stand
                lab.learn()
                self.assertEqual([c["status"] for c in lab.checks], ["fail"])
                self.assertIn(odd, lab.checks[0]["actual"])

    def test_wrong_rows_do_not_hide_behind_right_ones(self) -> None:
        """Верная строка есть, рядом неверная о том же: проверка обязана не пройти, а без неверной - пройти."""
        goods = {"object_name": "Номенклатура", "category": "Catalogs", "synonym": "Номенклатура", "owner": "main"}
        module = {"path": checks.PRICES, "category": "CommonModules", "object_name": "Цены", "form_name": None}
        price = {"file": checks.PRICES, "line": 11}
        fields = [{"name": x[0]} for x in next(o for o in model.OBJECTS if o.name == "Договоры").attrs]
        uses = {"path": checks.USES, "kind": "manager", "line": 5}
        link = {"used_in": "FunctionalOption.ВестиСклады.Location", "path": "FunctionalOptions/ВестиСклады.xml"}
        for step, cid, tool, wrap, right, wrong in (
            (
                checks.objects,
                "kind.Catalog.поиск.Номенклатура",
                "search_objects",
                None,
                [goods],
                {**goods, "synonym": "Товар"},
            ),
            (
                checks.objects,
                "kind.Catalog.структура.Договоры",
                "get_object_full_structure",
                "attributes",
                fields,
                {"name": "НетТакого"},
            ),
            (
                checks.modules,
                f"module.{names.path(checks.PRICES)}.поиск",
                "find_module",
                None,
                [module],
                {**module, "object_name": "Чужой"},
            ),
            (
                checks.modules,
                f"definition.{names.path(checks.PRICES)}.Пересчитать",
                "find_definition",
                "definitions",
                [price],
                {**price, "line": 1},
            ),
            (
                checks.references,
                "usage.Constant.ОсновнойСклад",
                "find_code_usages",
                "usages",
                [uses],
                {**uses, "path": checks.CALLS, "line": 2},
            ),
            (
                checks.references,
                "ref.Constant.ОсновнойСклад.лишние",
                "find_references_to_object",
                "references",
                [link],
                {**link, "path": "Roles/Менеджер.xml"},
            ),
        ):
            for reply_rows, want in ((right, "pass"), ([*right, wrong], "fail"), ([wrong, *right], "fail")):
                value, lab = {wrap: reply_rows} if wrap else reply_rows, Lab([])
                reply = lambda name, args=None, *_, tool=tool, value=value, **__: Answer(  # noqa: E731
                    name, args or {}, "cf", json.dumps(value if name == tool else [])
                )
                with mock.patch.object(lab, "call", reply):
                    step(lab)
                with self.subTest(cid, rows=len(reply_rows), first=reply_rows[0] is wrong):
                    self.assertEqual(next(c["status"] for c in lab.checks if c["id"] == cid), want)

    def test_program_path(self) -> None:
        self.assertTrue(server.program(Path("v"), "python").startswith("v"))


if __name__ == "__main__":
    unittest.main()
