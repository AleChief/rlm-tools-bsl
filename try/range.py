"""git grep и git_search с диапазоном кириллицы: без rlm и через rlm, при разных локалях."""
import os, subprocess as sp, sys, tempfile
from pathlib import Path
box = Path(tempfile.mkdtemp()); (box / "CommonModules/Цены/Ext").mkdir(parents=True)
(box / "CommonModules/Цены/Ext/Module.bsl").write_text("Процедура Пересчитать() Экспорт\n\tЦены.Пересчитать();\nКонецПроцедуры\n", encoding="utf-8-sig")
(box / "Configuration.xml").write_text('<?xml version="1.0" encoding="UTF-8"?>\n<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses"/>\n', encoding="utf-8")
git = lambda *a, env=None: sp.run(["git", "-C", str(box), "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.quotepath=false", *a], capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)
git("init", "-q"); git("add", "-A"); print("commit", git("commit", "-qm", "t").returncode)
print(sys.platform, git("--version").stdout.strip(), {k: v for k, v in os.environ.items() if k.startswith(("LC_", "LANG"))})
for loc in (None, "C", "C.UTF-8", "en_US.UTF-8", "ru_RU.UTF-8"):
    env = dict(os.environ) if loc is None else {**{k: v for k, v in os.environ.items() if not k.startswith(("LC_", "LANG"))}, "LC_ALL": loc}
    for how, pat in (("-E", "Пере[а-я]+"), ("-E", "Пере[а-яА-ЯёЁ]+"), ("-E", "Пере[[:alpha:]]+"), ("-E", "Пере.+"), ("-P", "Пере[а-я]+")):
        r = git("grep", "-n", how, "-e", pat, env=env); print("===", loc or "как есть", how, pat, "код", r.returncode, "строк", len(r.stdout.splitlines()), r.stderr.strip()[:160])
from rlm_tools_bsl.bsl_index import _git_grep
for pat, rx in (("Пере[а-я]+", True), ("Пере[[:alpha:]]+", True), ("Пере", False)):
    why = {}; rows = _git_grep(str(box), pat, regex=rx, err=why); print("=== rlm", pat, "строк", None if rows is None else len(rows), str(why)[:300])
