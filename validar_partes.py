"""
Confere contra o Qlik SÓ o que foi extraído na última execução (ultima_execucao.json):
  - tabela inteira  -> soma de cada campo numérico e preenchidos de cada campo, sem filtro
  - meses (diário)  -> o mesmo, restrito aos meses baixados ({1<[campo]={"=Floor(..)>=x and Floor(..)<=y"}>})
Mesma regra do validar_qlik.py (que confere tudo). Saída: 0 = tudo bate; 1 = divergência.

    python validar_partes.py
"""
import datetime as dt, json, os, sys
import pyarrow.compute as pc, pyarrow.dataset as ds

PASTA = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PASTA)
from qlik_engine import QlikApp  # noqa: E402
from extrair_qlik import APPS, DESTINO, EPOCH  # noqa: E402

REL = os.path.join(PASTA, "validacao.txt")


def serial(d):
    return (d - dt.date(1970, 1, 1)).days + EPOCH


def agrega(a, expr):
    hc = {"qInfo": {"qType": "valida"}, "qHyperCubeDef": {
        "qMeasures": [{"qDef": {"qDef": expr}}],
        "qInitialDataFetch": [{"qTop": 0, "qLeft": 0, "qWidth": 1, "qHeight": 1}]}}
    r = a.call(a.doc, "CreateSessionObject", [hc])
    lay = a.call(r["qReturn"]["qHandle"], "GetLayout")["qLayout"]["qHyperCube"]
    a.call(a.doc, "DestroySessionObject", [r["qReturn"]["qGenericId"]])
    n = lay["qDataPages"][0]["qMatrix"][0][0].get("qNum")
    return float(n) if isinstance(n, (int, float)) else 0.0


def conjunto(campo, mes):
    ini = dt.date.fromisoformat(mes + "-01")
    fim = (ini.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
    return '{1<[%s]={"=Floor([%s])>=%d and Floor([%s])<=%d"}>}' % (campo, campo, serial(ini), campo, serial(fim))


def main():
    ex = json.load(open(os.path.join(PASTA, "ultima_execucao.json"), encoding="utf-8"))
    cat = json.load(open(os.path.join(DESTINO, "_catalogo.json"), encoding="utf-8"))
    rel, div, conf = [], 0, 0
    por_app = {}
    for b, e in ex["tabelas"].items():
        por_app.setdefault(e["app"], []).append(b)
    for nome_app, bases in por_app.items():
        a = QlikApp(APPS[nome_app])
        r = a.call(a.doc, "GetTablesAndKeys", [{"qcx": 1000, "qcy": 1000}, {"qcx": 0, "qcy": 0}, 30, True, False])
        meta = {t["qName"]: t for t in r["qtr"]}
        for b in bases:
            e, info = ex["tabelas"][b], cat[b]
            t = meta[e["qlik"]]
            if e["meses"]:  # diário: cada mês baixado é conferido sozinho
                fatias = [(m, os.path.join(DESTINO, b, m + ".parquet"), conjunto(e["particao"], m)) for m in e["meses"]]
            else:
                alvo = os.path.join(DESTINO, b) if e["particao"] else os.path.join(DESTINO, b + ".parquet")
                fatias = [("inteira", alvo, "{1}")]
            for rotulo, alvo, cj in fatias:
                tab = ds.dataset(alvo, format="parquet").to_table()
                for f in t["qFields"]:
                    c = f["qName"]
                    if "$key" in (f.get("qTags") or []):
                        continue
                    tipo = info["campos"].get(c)
                    if tipo in ("decimal", "data", "datahora"):
                        q_nn = int(agrega(a, f"NumericCount({cj}[{c}])"))
                    elif cj == "{1}":
                        q_nn = f.get("qnNonNulls", 0)
                    else:
                        q_nn = int(agrega(a, f"Count({cj}[{c}])"))
                    e_nn = tab.num_rows - tab[c].null_count
                    conf += 1
                    if q_nn != e_nn:
                        div += 1
                        rel.append(f"DIVERG {b}[{rotulo}].{c}: preenchidos Qlik {q_nn:,} x extraído {e_nn:,}")
                    if tipo == "decimal":
                        q = agrega(a, f"Sum({cj}[{c}])")
                        s = pc.sum(tab[c]).as_py() or 0.0
                        conf += 1
                        if abs(q - s) > max(0.05, abs(q) * 1e-9):
                            div += 1
                            rel.append(f"DIVERG {b}[{rotulo}].{c}: soma Qlik {q:,.4f} x extraído {s:,.4f}")
                rel.append(f"ok     {b}[{rotulo}]: {tab.num_rows:,} linhas")
        a.close()
    cab = [f"Validação {dt.datetime.now():%d/%m/%Y %H:%M} ({ex['modo']}) — {conf} conferências, {div} divergências", ""]
    open(REL, "w", encoding="utf-8").write("\n".join(cab + rel) + "\n")
    # no log (que pode ser público) só o nome do campo com problema, nunca valores
    print("\n".join(cab + [l.split(":")[0] for l in rel if l.startswith("DIVERG")]))
    sys.exit(1 if div else 0)


if __name__ == "__main__":
    main()
