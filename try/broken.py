"""Сканер против испорченного сервера: возвращает ли он обещанный код.

  python broken.py СЦЕНАРИЙ КОРЕНЬ_РЕПОЗИТОРИЯ --base first/1.53.0/report.json [--out out] [--cache cache] [--fast]
  python broken.py --list

Сценарий base готовит отчёт исправной версии, с которым сравниваются остальные. Сервер портится по-настоящему: между
сканером и сервером стоит посредник (этот же файл с ключом --proxy). --fast оставляет
один стенд и часть проверок; отчёт base нужен из такого же прогона.
Код 0 - сценарий дал ожидаемый код возврата по ожидаемой причине, 1 - нет.
"""
from __future__ import annotations

import argparse, json, os, re, runpy, shutil, signal, socket, subprocess, sys, tempfile, threading, time
from pathlib import Path

RELEASE = "1.53.0"
KILL_AT = 60  # на каком вызове сервер основного стенда падает или замолкает
# сценарий: (код, ключи сканера, что должно быть названо в итоге: id остановки, причина падения или строка журнала)
CASES = {
    "base": ("*", [], ""),
    "same": (0, [], ""),
    "killed_once": (2, [], "cf/home"),
    "hung": (2, [], "cf/home"),
    "slow": (2, [], "время прогона вышло"),
    "no_start": (2, [], "server.start"),
    "edt_down": (2, [], "edt/home: посредник: сервер не запускается"),
    "index_once": (2, [], "update.body.cf.plain"),
    "http_once": (1, [], "http.alive"),
    "param": (1, [], "schema.rlm_start.effort"),
    "helper_param": (1, [], "schema.find_attributes.object_name"),
    "enum": (1, [], "schema.rlm_execute.detail_level"),
    "enum_null": (1, [], "schema.rlm_help.category"),
    "list_new": (0, [], "rlm_start.effort: появился список значений"),
    "list_lost": (1, [], "schema.rlm_start.effort"),
    "tool": (1, [], "schema.rlm_help"),
    "helper": (1, [], "schema.find_path"),
    "type": (1, [], "schema.rlm_start.max_llm_calls"),
    "field": (1, [], "field.find_path._meta.max_depth"),
    "empty": (1, [], "field.find_exports.[].params[]"),
    "wrong": (1, [], "fact.enum"),
    "stranger": (1, [], "names.search_objects"),
    "owner": (1, [], "rows.search_methods"),
    "extra": (1, [], "whole.plan"),
    "filter_lost": (1, [], "rows.git_search"),
    "summary_lost": (1, [], "rows.grep_summary"),
    "ref_lost": (1, [], "ref.Constant.ОсновнойСклад.все"),
    "usage_twice": (1, [], "usage.Catalog.Договоры"),
    "order": (1, [], "rows.find_module"),
    "alien_row": (1, [], "rows.find_register_writers"),
    "alien_flow": (1, [], "whole.flow.empty"),
    "null": (1, [], "field.analyze_subsystem.subsystems[].name"),
    "field_rare": (1, [], "field.find_module.[].form_name"),
    "enum_values": (1, [], "rows.get_object_full_structure"),
    "flag": (1, [], "server.flag"),
    "flag_error": (1, [], "server.flag"),
    "mark_gone": (0, [], ""),
    "new_empty": (0, [], ""),
    "new_rows": (0, [], ""),
    "noise": (1, [], "server.stdout"),
    "param_once": (0, [], "Нестабильно, в одном прогоне из двух  schema.rlm_start.effort"),
    "field_once": (0, [], "Нестабильно, в одном прогоне из двух  field.find_path._meta.max_depth"),
    "accepted": (0, [], "Принято намеренно  schema.rlm_start.effort"),
    "accepted_other": (1, [], "call.cf find_attributes()"),
    "no_version": (3, ["--baseline", "0.0.1"], "Сравнить не с чем"),
    "no_network": (3, ["--baseline", ""], "Сравнить не с чем"),
    "previous": (0, ["--baseline", "1.52.0"], "По сравнению с 1.52.0: отвалилось 0"),
    "previous_once": (0, ["--baseline", RELEASE], "прогонов 3"),
    "blind": (3, [], "Проверки замечают испорченную выгрузку"),
    "old_blind": (3, [], f"Отчёт прошлой версии {RELEASE} неполный"),
    "scanner_bug": (4, [], "нет такого ключа"),
    "bad_key": (4, ["--nope"], "unrecognized arguments"),
    "bad_baseline": (4, ["--baseline", "missing.json"], "нет файла"),
    "bad_source": (4, ["--source", "."], "нет файла pyproject.toml"),
    "bad_release": (4, ["--release", "0.0.1"], "Не удалось поставить"),
}
# что посредник портит и только ли в первом прогоне
SPOILS = {"killed_once", "hung", "slow", "no_start", "edt_down", "http_once", "param", "helper_param", "enum", "tool", "helper", "type", "field", "empty", "wrong", "stranger", "owner", "extra", "filter_lost", "summary_lost", "ref_lost", "usage_twice", "order", "alien_row", "alien_flow", "null", "field_rare", "enum_values", "flag", "flag_error", "mark_gone", "new_empty", "new_rows", "noise", "param_once", "field_once", "accepted", "enum_null", "list_new", "list_lost", "accepted_other"}
# помощники, чьи ответы он портит
SPOILED = {"find_path", "find_exports", "find_enum_values", "search_objects", "search_methods", "find_exchange_plan_content", "find_attributes", "git_search", "grep_summary", "find_references_to_object", "find_code_usages", "find_module", "find_register_writers", "analyze_document_flow", "analyze_subsystem", "get_object_full_structure"}


# ─────────────────────────── посредник ───────────────────────────


def spoil(name: str, method: str, helper: str, answer: dict) -> None:
    """Правит ответ сервера на месте."""
    if method == "tools/list":
        tools = answer["result"]["tools"]
        by = {t["name"]: t["inputSchema"]["properties"] for t in tools}
        if name in ("param", "param_once", "accepted"):
            del by["rlm_start"]["effort"]
        if name == "type":
            s = by["rlm_start"]["max_llm_calls"]
            for x in s.get("anyOf") or [s]:
                if x.get("type") == "integer":
                    x["type"] = "string"
        if name == "enum":
            s = by["rlm_execute"]["detail_level"]
            for x in s.get("anyOf") or [s]:
                if "enum" in x:
                    x["enum"] = [v for v in x["enum"] if v != "usage"]
        if name == "enum_null":  # список внутри anyOf, рядом с null
            next(x for x in by["rlm_help"]["category"]["anyOf"] if "enum" in x)["enum"].remove("navigation")
        if name in ("list_new", "list_lost"):  # max прошлая версия приняла
            by["rlm_start"]["effort"]["enum"] = ["auto", "low", "medium", "high"] + ["max"] * (name == "list_new")
        if name == "tool":
            answer["result"]["tools"] = [t for t in tools if t["name"] != "rlm_help"]
    content = (answer.get("result") or {}).get("content")
    if not content or method != "tools/call":
        return
    try:
        v = json.loads(content[0]["text"])
    except ValueError:
        return
    if helper == "rlm_start" and "available_functions" in v:
        rows = v["available_functions"]
        if name == "helper":
            rows = [x for x in rows if not x.startswith("find_path(")]
        if name in ("helper_param", "accepted_other"):
            rows = [re.sub(r", object_name=''", "", x) if x.startswith("find_attributes(") else x for x in rows]
        v["available_functions"] = rows
    elif name == "accepted_other" and helper == "find_attributes":  # параметр убран намеренно, но сломан и вызов без него
        v["stdout"] = "!TypeError: посредник: помощник сломан\n"
    elif name in ("flag", "flag_error") and helper == "rlm_projects" and "projects" in v and "error" not in v:
        if name == "flag":
            answer["result"]["isError"] = True
        else:
            v["error"] = "посредник: лишний error"
    elif helper in SPOILED and v.get("stdout"):
        try:
            x = json.loads(v["stdout"])
        except ValueError:
            return
        if name in ("field", "field_once") and helper == "find_path":
            (x.get("_meta") or {}).pop("max_depth", None)
        if name == "empty" and helper == "find_exports":
            for row in x:
                row["params"] = []
        if name == "wrong" and helper == "find_enum_values":
            for row in x.get("values", []):
                row["synonym"] = row["name"]
        if name == "stranger" and helper == "search_objects" and x and isinstance(x, list):  # к верным строкам - ещё одна
            x.append({**x[0], "object_name": "НетТакого"})
        if name == "owner" and helper == "search_methods" and isinstance(x, list):  # у каждой строки чужой владелец
            for row in x:
                row["owner"] = "extension:Чужое"
        if name == "extra" and helper == "find_exchange_plan_content" and x and isinstance(x, list):  # объект есть, но не в плане
            x.append({"ref": "Catalog.Склады", "auto_record": False})
        if name == "filter_lost" and helper == "git_search" and x.get("results"):  # счётчик поправлен вместе с потерей
            x["results"].pop()
            x["returned"] -= 1
        if name == "summary_lost" and helper == "grep_summary" and "\n" in x:
            x = x[: x.rindex("\n")]
        if name == "ref_lost" and helper == "find_references_to_object" and x.get("references"):  # оба счётчика поправлены
            kind = x["references"].pop()["kind"]
            x["total"] -= 1
            x["by_kind"][kind] -= 1
            x["by_kind"] = {k: n for k, n in x["by_kind"].items() if n}
        if name == "usage_twice" and helper == "find_code_usages" and len(x.get("usages", [])) > 1:  # вместо второй - первая
            x["usages"][1] = {**x["usages"][0], "kind": x["usages"][1]["kind"]}
        if name == "order" and helper == "find_module" and isinstance(x, list):
            x.reverse()
        if name == "alien_row" and helper == "find_register_writers" and x.get("register") == "ЦеныНоменклатуры":
            x["writers"].append({"document": "ЗаказПокупателя", "source": "code", "file": "Documents/ЗаказПокупателя/Ext/ObjectModule.bsl"})
            x["total_writers"] += 1
        if name == "alien_flow" and helper == "analyze_document_flow" and x.get("document") == "Оплата":  # регистр другого документа
            moves = x["register_movements"]
            moves["declared_registers"].append("AccumulationRegister.ТоварыНаСкладах")
            moves["declared_total"], moves["declared_by_kind"] = 1, {"AccumulationRegister": 1}
        if name == "null" and helper == "analyze_subsystem":
            for row in x.get("subsystems", []):
                row["name"] = None
        if name == "field_rare" and helper == "find_module":  # поле есть только в ответах, чей текст не сохранён
            for row in x:
                row["form_name"] = None
        if name == "enum_values" and x and "enum_values_for_typed_refs" in x:
            if x.get("object_name") == "ЦеныНоменклатуры":
                x["enum_values_for_typed_refs"] = {}
        if name == "mark_gone" and helper == "find_path":  # пометка о пределе исчезла вместе с пределом
            (x.get("_meta") or {}).pop("visited_cap", None)
        if name == "new_empty" and isinstance(x, dict) and helper not in ("find_enum_values",):  # поля, которых не было
            x |= {"notes": [], "extra": {}, "has_new": False}
        if name == "new_rows" and helper == "find_attributes" and isinstance(x, list):  # признак учёта стал виден
            mine = {(row["category"], row["attr_name"]): row for row in x if row["object_name"] == "Хозрасчетный"}
            if ("AccountingRegisters", "Организация") in mine and ("ChartsOfAccounts", "Комментарий") in mine:  # без отбора
                like = mine["ChartsOfAccounts", "Комментарий"]
                flag = {"attr_name": "Количественный", "attr_synonym": "Количественный", "attr_kind": "accounting_flag"}
                x.append({**like, **flag, "attr_type": ["xs:boolean" if like["attr_type"][0][:3] == "xs:" else "Boolean"]})
        v["stdout"] = json.dumps(x, ensure_ascii=False) + "\n"
    else:
        return
    content[0]["text"] = json.dumps(v, ensure_ascii=False)


def relay(real: list[str]) -> int:
    """HTTP: на третьем соединении (health, initialize, чужой Origin) сервер убит."""
    port = int(real[-1])
    with socket.socket() as k:
        k.bind(("127.0.0.1", 0))
        inner = k.getsockname()[1]
    p = subprocess.Popen([*real[:-1], str(inner)])
    signal.signal(signal.SIGTERM, lambda *_: (p.kill(), os._exit(0)))
    while True:  # слушать начинаем, когда сервер готов: иначе первые соединения уйдут на ожидание
        try:
            socket.create_connection(("127.0.0.1", inner), 1).close()
            break
        except OSError:
            time.sleep(0.2)
    s = socket.socket()
    s.bind(("127.0.0.1", port))
    s.listen(20)
    for n in range(1, 1000):
        a, _ = s.accept()
        if n == 3:
            p.kill()
            p.wait()
            print("посредник: сервер HTTP убит", file=sys.stderr, flush=True)
            os._exit(1)
        b = socket.create_connection(("127.0.0.1", inner))

        def pump(x: socket.socket, y: socket.socket) -> None:
            try:
                while data := x.recv(65536):
                    y.sendall(data)
                y.shutdown(socket.SHUT_WR)
            except OSError:
                pass

        for x, y in ((a, b), (b, a)):
            threading.Thread(target=pump, args=(x, y), daemon=True).start()
    return 0


def proxy(name: str, run: int, real: list[str]) -> int:
    first, place = run == 1, Path.cwd().parent
    main = place.name == "cf" and place.parent.name != "bad"
    if name == "no_start" or name == "edt_down" and place.name == "edt":
        print("посредник: сервер не запускается", file=sys.stderr)
        return 1
    if "--transport" in real:
        return relay(real)
    if name in ("param_once", "field_once", "killed_once") and not first:
        return subprocess.call(real)
    p = subprocess.Popen(real, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    asked: dict[int, tuple[str, str]] = {}

    def up() -> None:
        for n, line in enumerate(sys.stdin.buffer, 1):
            if name == "killed_once" and main and n == KILL_AT:
                print("посредник: сервер убит", file=sys.stderr, flush=True)
                p.kill()
                return
            if name == "hung" and main and n >= KILL_AT:
                continue  # сервер жив, но на вызовы больше не отвечает
            m = json.loads(line)
            if "id" in m:
                a = m.get("params", {})
                code = re.match(r"_show\(lambda: (\w+)\(", (a.get("arguments") or {}).get("code") or "")
                asked[m["id"]] = m["method"], code[1] if code else a.get("name", "")
            try:
                p.stdin.write(line)
                p.stdin.flush()
            except OSError:
                return
        p.stdin.close()

    threading.Thread(target=up, daemon=True).start()
    if name == "noise":
        print("DEBUG: сервер запущен", flush=True)
    for line in p.stdout:
        m = json.loads(line)
        if "id" in m and "method" not in m:
            spoil(name, *asked.pop(m["id"], ("", "")), m)
        if name == "slow":
            time.sleep(1.5)
        sys.stdout.buffer.write(json.dumps(m, ensure_ascii=False).encode() + b"\n")
        sys.stdout.buffer.flush()
    code = p.wait()
    os._exit(1 if name == "killed_once" and main else code)


# ─────────────────────────── сканер ───────────────────────────


def scan(name: str, root: Path, box: Path, base: str, out: Path, cache: Path, fast: bool) -> int:
    """Прогон сканера из копии: рабочая копия не меняется, даже когда портится accepted_changes.json."""
    code = box / "release_scan"
    shutil.copytree(root / "tests/release_scan", code, ignore=shutil.ignore_patterns("cache", "results", "__pycache__"))
    sys.path.insert(0, str(code))
    from rlmmap import checks, index_checks, release, report, selftest, server_checks, stands
    from rlmmap.server import Server

    runs, build, real = {"n": 0}, stands.build, stands.serve

    def counted(*a, **k):
        runs["n"] += 1
        if name == "slow":  # настоящий предел 15-30 минут, здесь важно только поведение
            Server.until = time.monotonic() + 60
        if name == "previous_once" and runs["n"] == 2:
            raise RuntimeError("проба: прошлая версия не запустилась")
        return build(*a, **k)

    stands.build = counted
    if name in SPOILS:

        def through(venv, *a):
            if "--transport" in a and (name != "http_once" or runs["n"] != 1):
                return real(venv, *a)  # посредника остановят сигналом, а сервер за ним остался бы работать
            return [sys.executable, "-X", "utf8", __file__, "--proxy", name, str(runs["n"]), *real(venv, *a)]

        stands.serve = server_checks.serve = through
    if fast:  # один стенд, несколько разделов и одна правка индекса: прогон вчетверо короче, коды те же
        stands.STANDS = {k: v for k, v in stands.STANDS.items() if k == "cf" or name == "edt_down" and k == "edt"}
        checks.STEPS = (checks.base, checks.facts, checks.objects, checks.whole, checks.known_names)
        index_checks.CASES = [c._replace(both=False) for c in index_checks.CASES if c.key == "body"]
        index_checks.MODES = {"plain": index_checks.MODES["plain"]}
        server_checks.run = server_checks.neighbours = lambda *a: None
        if name != "blind":
            selftest.damage = lambda *a: None
    if name == "index_once":
        run = index_checks.command

        def fell(argv, env, cwd):
            if runs["n"] == 1 and argv[2] == "update" and "body-plain-cf" in argv[3]:
                argv = [sys.executable, "-c", "import os; os.abort()"]
            return run(argv, env, cwd)

        index_checks.command = fell
    if name == "blind":  # испорченная выгрузка подменена исправной
        selftest.DAMAGE = {k: (x, x) for k, (x, _) in selftest.DAMAGE.items()}
    if name == "old_blind":  # самопроверка не прошла только в сохранённом отчёте прошлой версии
        old = json.loads(Path(base).read_text(encoding="utf-8"))
        for c in old["checks"]:
            c["status"] = "fail" if c["cause"] == "scanner" else c["status"]
        base = str(box / "old.json")
        Path(base).write_text(json.dumps(old), encoding="utf-8")
    if name == "scanner_bug":
        report.build = lambda *a: {}["нет такого ключа"]
    if name == "no_network":
        release.PYPI = "http://127.0.0.1:9/json"
        release.time = type("T", (), {"sleep": staticmethod(lambda s: None)})
    if name.startswith("accepted"):
        entry = {"id": CASES["helper_param" if name == "accepted_other" else "param"][2], "baseline": RELEASE, "reason": "проба"}
        (code / "accepted_changes.json").write_text(json.dumps([entry]), encoding="utf-8")
    argv = ["--release", RELEASE, "--baseline", base or "no", "--out", str(out), "--cache", str(cache)]
    for key, value in zip(*[iter(CASES[name][1])] * 2):
        i = argv.index(key) if key in argv else len(argv)
        argv[i : i + 2] = [key, value] if value else []
    if name == "bad_source":
        argv = ["--source", str(box), "--cache", str(cache)]
    sys.argv = [str(code / "scan.py"), *(argv if len(CASES[name][1]) != 1 else CASES[name][1])]
    try:
        runpy.run_path(sys.argv[0], run_name="__main__")
    except SystemExit as exc:
        return exc.code
    finally:
        print(f"прогонов {runs['n']}", flush=True)
    return 0


def proof(name: str, code: int, base: dict, rep: dict, log: str) -> list[str]:
    """Чем доказан код: названа именно та поломка, и в прошлой версии эта проверка проходила."""
    want, word = CASES[name][0], CASES[name][2]
    out = [] if want in (code, "*") else [f"код {code}, ждали {want}"]
    verdict = rep.get("verdict") or {}
    if word and word not in log and word not in verdict.get("stops", {}) and word not in verdict.get("down", []):
        out.append(f"в итоге не названо: {word}")
    if want == 1:
        was = {c["id"]: c["status"] for c in base["checks"]}
        have = {f"field.{t}.{f}" for t, x in base["fields"].items() for had in x.values() for f in had}
        for i in rep["verdict"]["stops"]:
            t, _, p = i.removeprefix("schema.").partition(".")
            fine = t in base["schema"] and (not p or p in base["schema"][t]["params"]) if i.startswith("schema.") else i in have if i.startswith("field.") else was.get(i) == "pass"
            if i.startswith("call."):
                fine = i[5:] not in base["refused"]
            print(f"  останавливает {i}: {rep['verdict']['stops'][i]}; в прошлой версии {'было в порядке' if fine else 'НЕ БЫЛО в порядке'}")
            if not fine:
                out.append(f"{i} и раньше не проходила")
            if name == "accepted_other" and "object_name=" in i:
                out.append(f"{i}: отказ вызвала сама принятая правка")
    if want == 2:
        print("  упало:", rep["verdict"]["down"])
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("name", choices=CASES)
    ap.add_argument("root", type=Path)
    ap.add_argument("--base", default="")
    ap.add_argument("--out", type=Path, default=Path("out"))
    ap.add_argument("--cache", type=Path, default=Path("cache"))
    ap.add_argument("--fast", action="store_true")
    a = ap.parse_args()
    base = str(Path(a.base).resolve()) if a.base else ""
    out, started = (a.out / a.name).resolve(), time.monotonic()
    shutil.rmtree(out, ignore_errors=True)  # готовый отчёт прошлой пробы сканер взял бы вместо прогона
    out.mkdir(parents=True)
    log = out / "scan.log"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, open(log, "w", encoding="utf-8") as f:
        sys.stdout.flush()
        keep = os.dup(1), os.dup(2)
        os.dup2(f.fileno(), 1), os.dup2(f.fileno(), 2)
        try:
            code = scan(a.name, a.root.resolve(), Path(tmp).resolve(), base, out, a.cache.resolve(), a.fast)
        finally:
            sys.stdout.flush(), sys.stderr.flush()
            os.dup2(keep[0], 1), os.dup2(keep[1], 2)
    text, path = log.read_text(encoding="utf-8", errors="replace"), out / RELEASE / "report.json"
    rep = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    bad = proof(a.name, code, json.loads(Path(base).read_text(encoding="utf-8")) if base else {}, rep, text)
    if bad or a.name == "base":
        print("\n".join(x[:300] for x in text.splitlines() if not re.match(r" +(ошибка|мелочь|улучшение)", x)))
    for x in re.findall(r"(?m)^(?:Версия|Проверено не всё|Нестабильно|Принято).*", text):
        print(" ", x[:300])
    print(f"=== {a.name}: код {code}, ждали {CASES[a.name][0]}, {time.monotonic() - started:.0f} с: {'; '.join(bad) or 'как ожидалось'}", flush=True)
    return bool(bad)


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    if sys.argv[1:2] == ["--proxy"]:
        sys.exit(proxy(sys.argv[2], int(sys.argv[3]), sys.argv[4:]))
    if sys.argv[1:2] == ["--list"]:
        sys.exit(print("\n".join(CASES)))
    sys.exit(main())
